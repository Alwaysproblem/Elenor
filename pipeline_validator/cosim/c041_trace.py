"""C041 G2 trace observer: a passive, read-only `cn_trace/v1` window capture for the oneTile cosim.

The observer is the W7-03 checker input producer for the C041 G2 window. It records what the
boundary and the production Group actually did, keeps every evidence class apart, and seals the
result; it computes no verdict and never touches functional state.

Evidence classes (a checker must never mix them):
  wire   .. P1 handshake facts the C ABI reported: G2T acceptance receipts matched to the exact
           in-flight transmitted beat bytes, T2G beats read from the DUT pins, native retirement
           lanes, and G2T beats that were valid and not ready. Nothing a mere `send` staged is a
           wire fact, and a beat the ABI held off the pins (trusted setup pending) is not either.
  owner  .. the production Group's own tracer calls (retirement coordinator, gate wake, admission,
           lifecycle, scheduler, L2 counters) journaled verbatim with the raw integer cycle. An
           owner `retire_authorized` means the Group SENT the RETIRE; only its wire acceptance
           authorizes anything.
  sample .. post-step snapshots of production Group / TilePort state (link credits, `bp_status`,
           retirement, gate wake, admission tickets, native services, profile generations, L2
           arena, task leases, unclosed L2 objects, program residency refs).
  probe  .. `cn_probe/v1` JSONL written by the simulation-side producer on the actual RTL edge
           (`exec_drained`, `local_reclaim`, `completion_stored`, `l1_ledger`). The observer only
           copies and seals that file; it never derives a record from it.

Record model of `window.json` (cn_trace/v1, `protocol` = logical channel namespace):
  accepted header frame .. kind = message type, dir req (G2T) / resp (T2G), message_seq + identity
  accepted body beat   .. kind BODY_BEAT, raw pin bytes (zero padding included), no message_seq
  G2T valid && !ready  .. kind STALLED_VALID (valid, ready=false, accepted=false), no message_seq
  native retire lane   .. kind RETIRE_RECORD, protocol CTRL / dir resp / port RETIRE_LANE<n>,
                          payload = the 64-byte lane, identity = ContextKey + op fields
  window end marker    .. kind RUN_END (run terminal) or CAPTURE_END (declared capture point)
Typed ABI metadata that cn_trace/v1 has no field for (beat index/count, lane, DUT edge ordinal,
record kind) rides in `wire_meta.jsonl` keyed by `seq`.

On-disk archive (deterministic: sorted keys, no wall-clock, integer cycles as the only time base):
  window.json, wire_meta.jsonl, owner_events.jsonl, samples.jsonl, probes.txt (verbatim copy),
  blobs/<sha256>, final_memory.bin (when supplied), evidence.json (manifest), checker_report.json
  (when `finish(run_checkers=True)`).
"""

from __future__ import annotations

import hashlib
import json
import re
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..config import HardwareConfig
from ..trace import Tracer
from . import abi as cn_abi, wire
from .rtl_backend import G2TAcceptance, RtlTileBackend, TickObservation

ARCHIVE_SCHEMA = "cn_c041_trace_archive/v1"
WINDOW_SCHEMA = "cn_trace/v1"
WINDOW_FILE = "window.json"
WIRE_META_FILE = "wire_meta.jsonl"
OWNER_EVENTS_FILE = "owner_events.jsonl"
SAMPLES_FILE = "samples.jsonl"
PROBES_FILE = "probes.txt"
FINAL_MEMORY_FILE = "final_memory.bin"
EVIDENCE_FILE = "evidence.json"
REPORT_FILE = "checker_report.json"
BLOB_DIR = "blobs"

KIND_BODY = "BODY_BEAT"
KIND_STALL = "STALLED_VALID"
KIND_RETIRE = "RETIRE_RECORD"
KIND_VME_RESULT = "VME_RESULT"
KIND_RUN_END = "RUN_END"
KIND_CAPTURE_END = "CAPTURE_END"

END_RUN_TERMINAL = "run_terminal"
END_CAPTURE_POINT = "declared_capture_point"
# trace_window_contract_v1.yaml: a run-terminal window is a full window; a declared capture point
# is a partial or fault-segment window (the DUT may still hold pending work).
WINDOW_KINDS = {END_RUN_TERMINAL: ("full",), END_CAPTURE_POINT: ("partial", "fault_segment")}
BLOB_KINDS = ("initial_memory", "image_ref", "prefetched_state")
REQUIRED_CONFIG_REFS = ("seed_list", "backpressure_config_ref", "inject_plan_ref", "delay_config_ref")

RECORD_DIR = {"G2T": "req", "T2G": "resp"}
DIR_INDEX = {d: wire.DIRS.index(d) for d in ("G2T", "T2G")}

# Identity fields a record may carry, by name from protocol/cn_protocol_v1.yaml#identity_domains
# and #version_ticket (names read back from the catalog, never copied values).
IDENTITY_FIELDS = frozenset(
  {
    "tile_id",
    "ctx_slot",
    "ctx_generation",
    "launch_generation",
    "root_launch_generation",
    "dispatch_ordinal",
    "task_id",
    "context_handle",
    "op_seq",
    "subop_id",
    "txn_id",
    "seg_idx",
    "seg_last",
    "run_generation",
    "program_epoch",
    "profile_l1_gen",
    "profile_l2_gen",
    "arena_alloc_gen",
    "pool_id",
    "pool_epoch",
    "pool_version",
    "extent_pool_version",
    "profile_mode",
    "profile_generation",
  }
)

EVIDENCE_CLASSES = {
  "wire": "P1 handshake facts reported by the C ABI (acceptance receipts matched to the transmitted "
  "beat bytes, T2G pin bytes, retire lanes, G2T valid&&!ready).",
  "owner": "Production Group tracer calls journaled at their raw integer cycle; what the Group "
  "booked or sent, never what the Tile accepted.",
  "sample": "Post-step snapshots of production Group/TilePort state taken after group.step().",
  "probe": "cn_probe/v1 lines written by the simulation-side producer on the actual RTL edge; "
  "joined to wire records by DUT posedge (edge ordinal).",
}

# L2 pool (`ArenaPool.snapshot()`) keys that carry resource state; per-bank rows ride along whole.
L2_KEYS = (
  "pool_id",
  "profile_mode",
  "profile_generation",
  "pool_version",
  "extent_pool_version",
  "arena_reserved_bytes",
  "allocated_bytes",
  "free_bytes",
  "live_backings",
  "live_arenas",
  "live_views",
  "pending_shared_claims",
  "active_shared_references",
  "pending_release",
  "pin_count",
  "inflight_count",
  "physical_live_backing_bytes",
  "user_spm_capacity_bytes",
)
PROFILE_KEYS = ("initialized", "run_generation", "active_modes", "generations", "issue_gates")
SCHEDULER_KEYS = ("active_contexts", "reserved_l2_bytes", "live_l2_bytes", "contexts")
EVENT_TABLE_KEYS = ("capacity", "reserved", "quota_reserved", "active", "peak_active")

_T_ID = re.compile(r"^T-\d{2}$")
REPO = Path(__file__).resolve().parents[2]


class TraceObserverError(ValueError):
  """A malformed observer request (bad ids, bad end boundary, reuse of an archive directory)."""


@dataclass(frozen=True)
class EndBoundary:
  """`trace_window_contract_v1.yaml#end_boundary`: the run terminal or a declared capture point."""

  type: str
  cycle: int


@dataclass(frozen=True)
class Blob:
  """A parent-supplied blob listed in the window manifest (never a wire payload)."""

  kind: str
  name: str
  data: bytes


@dataclass(frozen=True)
class ArchiveResult:
  dir: Path
  paths: dict[str, Path]
  window_sha256: str
  evidence_sha256: str
  record_count: int
  report: dict[str, Any] | None


def _sha256(data: bytes) -> str:
  return hashlib.sha256(data).hexdigest()


def _dumps(value: Any) -> str:
  """Canonical JSON: sorted keys, no whitespace, integer cycles as the only time base."""
  return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _jsonable(value: Any, counters: list[int]) -> Any:
  """JSON view of production trace/snapshot values; anything else is kept as repr and counted."""
  if value is None or isinstance(value, (bool, int, str)):
    return value
  if isinstance(value, float):
    return value if value == value and value not in (float("inf"), float("-inf")) else repr(value)
  if isinstance(value, (bytes, bytearray, memoryview)):
    return bytes(value).hex()
  if isinstance(value, Mapping):
    return {str(k): _jsonable(v, counters) for k, v in sorted(value.items(), key=lambda kv: str(kv[0]))}
  if isinstance(value, (list, tuple)):
    return [_jsonable(v, counters) for v in value]
  if isinstance(value, (set, frozenset)):
    return sorted(str(_jsonable(v, counters)) for v in value)
  counters[0] += 1
  return repr(value)


def _line(value: Any, counters: list[int]) -> str:
  try:
    return _dumps(_jsonable(value, counters)) + "\n"
  except (TypeError, ValueError) as exc:  # a value json cannot carry is reported, never dropped
    counters[1] += 1
    return _dumps({"unserializable": repr(exc), "repr": repr(value)[:512]}) + "\n"


def _w7():
  """The C016 reference consumer (`seal_window`), loaded by path: one seal definition, no copy."""
  lib = REPO / "hardware" / "coral_nexus" / "scripts" / "lib"
  if str(lib) not in sys.path:
    sys.path.insert(0, str(lib))
  import w7_trace

  return w7_trace


class _TapTracer(Tracer):
  """The production `Tracer`, with every call also journaled at its raw cycle.

  Each method journals first and then delegates unchanged, so the base class receives exactly the
  calls a plain `Tracer` would; the journal never passes through `cycle_to_us`.
  """

  def __init__(
    self,
    journal: Callable[[str, str, str, str, int, Mapping[str, Any] | None, dict[str, Any]], None],
    hw: HardwareConfig,
  ) -> None:
    self._journal = journal
    super().__init__(hw)

  def instant(self, track: str, thread: str, name: str, cycle: int, args: dict | None = None) -> None:
    self._journal("instant", track, thread, name, cycle, args, {})
    super().instant(track, thread, name, cycle, args)

  def complete(
    self,
    track: str,
    thread: str,
    name: str,
    start_cycle: int,
    end_cycle: int,
    args: dict | None = None,
    category: str | None = None,
  ) -> None:
    self._journal("complete", track, thread, name, end_cycle, args, {"start_cycle": start_cycle})
    super().complete(track, thread, name, start_cycle, end_cycle, args, category)

  def counter(
    self, track: str, name: str, cycle: int, value: float, unit: str = "", thread: str | None = None
  ) -> None:
    lane = thread if thread is not None else name
    self._journal("counter", track, lane, name, cycle, None, {"value": value})
    super().counter(track, name, cycle, value, unit, thread)

  def counter_if_changed(
    self, track: str, name: str, cycle: int, value: float, unit: str = "", thread: str | None = None
  ) -> None:
    lane = thread if thread is not None else name
    self._journal("counter_if_changed", track, lane, name, cycle, None, {"value": value})
    super().counter_if_changed(track, name, cycle, value, unit, thread)

  def begin(self, track: str, thread: str, name: str, cycle: int, args: dict | None = None) -> None:
    self._journal("begin", track, thread, name, cycle, args, {})
    super().begin(track, thread, name, cycle, args)

  def end(self, track: str, thread: str, name: str, cycle: int) -> None:
    self._journal("end", track, thread, name, cycle, None, {})
    super().end(track, thread, name, cycle)

  def flow_start(
    self, track: str, thread: str, name: str, cycle: int, key: str, args: dict | None = None
  ) -> None:
    self._journal("flow_start", track, thread, name, cycle, args, {"flow": key})
    super().flow_start(track, thread, name, cycle, key, args)

  def flow_step(
    self, track: str, thread: str, name: str, cycle: int, key: str, args: dict | None = None
  ) -> None:
    self._journal("flow_step", track, thread, name, cycle, args, {"flow": key})
    super().flow_step(track, thread, name, cycle, key, args)

  def flow_end(
    self, track: str, thread: str, name: str, cycle: int, key: str, args: dict | None = None
  ) -> None:
    self._journal("flow_end", track, thread, name, cycle, args, {"flow": key})
    super().flow_end(track, thread, name, cycle, key, args)


class C041TraceObserver:
  """Attach before launch, step with the Group, finish once: a sealed window plus its side evidence.

    obs = C041TraceObserver(out_dir=..., hw=hw, run_id=..., window_id=..., scenario_id=..., t_id="T-01")
    group = TileGroup(hw, tracer=obs.tracer, ...)   # or obs.attach_tracer(group) before the first step
    obs.bind(ports=ports)                           # before the first group.step
    ... done = group.step(cycle); obs.step(cycle, group)
    obs.finish(end=EndBoundary("run_terminal", cycle), window_kind="full", config_refs={...}, ...)

  `t_id` is a real T-matrix row (T-01, T-02, ...), never the card id.
  """

  def __init__(
    self,
    *,
    out_dir: Path,
    hw: HardwareConfig,
    run_id: str,
    window_id: str,
    scenario_id: str,
    t_id: str,
    max_records: int = 5_000_000,
  ) -> None:
    for name, value in (("run_id", run_id), ("window_id", window_id), ("scenario_id", scenario_id)):
      if not isinstance(value, str) or not value.strip():
        raise TraceObserverError(f"{name} must be a non-empty string")
    if not isinstance(t_id, str) or not _T_ID.match(t_id):
      raise TraceObserverError(f"t_id {t_id!r} is not a T-matrix row id such as 'T-01'")
    if isinstance(max_records, bool) or not isinstance(max_records, int) or max_records < 1:
      raise TraceObserverError("max_records must be a positive int")
    self.out_dir = Path(out_dir)
    if (self.out_dir / EVIDENCE_FILE).exists():
      raise TraceObserverError(f"{self.out_dir} already holds a sealed archive: use a fresh directory")
    self.hw = hw
    self.run_id = run_id
    self.window_id = window_id
    self.scenario_id = scenario_id
    self.t_id = t_id
    self._max_records = max_records
    self._records: list[dict[str, Any]] = []
    self._meta: list[dict[str, Any]] = []
    self._blobs: dict[str, bytes] = {}
    self._blob_names: dict[str, str] = {}
    self._owner_events: list[dict[str, Any]] = []
    self._samples: list[dict[str, Any]] = []
    self._counters = [0, 0]  # non-JSON production values, unserializable lines
    self._next_seq = 0
    self._next_r1 = 0
    self._dropped = 0
    self._ticked_cycle: int | None = None
    self._last_tick_by_tile: dict[int, int] = {}
    self._posedge_by_tile: dict[int, int] = {}
    self._cycle_by_edge: dict[int, int] = {}
    self._last_sample_cycle: int | None = None
    self._sample_errors: list[str] = []
    # Heads withheld from the pins by `g2t_not_before`: open [first, last] cycle interval per
    # (tile, channel), then pending until the withheld header itself is accepted.
    self._withheld_open: dict[tuple[int, str], list[int]] = {}
    self._withheld_pending: dict[tuple[int, str], list[int]] = {}
    self._ports: dict[int, RtlTileBackend] = {}
    self._port_info: dict[int, dict[str, Any]] = {}
    self._tracer: _TapTracer | None = None
    self._finished = False

  # ---- attachment -------------------------------------------------------------------------------

  @property
  def tracer(self) -> Tracer:
    """The production `Tracer` to hand to `TileGroup(tracer=...)` before the Group is built."""
    if self._tracer is None:
      self._tracer = _TapTracer(self._owner_call, self.hw)
    return self._tracer

  def attach_tracer(self, group: Any) -> None:
    """Bind the tap into an already-constructed Group whose tracer is still None."""
    if self._finished:
      raise TraceObserverError("the observer is finished")
    if group.tracer is not None and group.tracer is not self._tracer:
      raise TraceObserverError("the Group already carries another tracer; pass observer.tracer instead")
    group.tracer = self.tracer

  def bind(self, ports: Mapping[int, RtlTileBackend]) -> None:
    """Attach the per-tick hook to every RTL TilePort. Call before the first `group.step`."""
    if self._finished:
      raise TraceObserverError("the observer is finished")
    if self._ports:
      raise TraceObserverError("ports are already bound")
    for tile_id, port in sorted(ports.items()):
      if port.tile_id != tile_id:
        raise TraceObserverError(f"port {tile_id} carries tile id {port.tile_id}")
      library = Path(port.abi.path)
      self._port_info[tile_id] = {
        "backend_kind": port.backend_kind,
        "library_path": str(library),
        "library_sha256": _sha256(library.read_bytes()) if library.is_file() else None,
        "gate_notify_consumer": bool(port.gate_notify_consumer),
      }
      self._ports[tile_id] = port

      def _observe(observation: TickObservation, tile: int = tile_id) -> None:
        self.observe_tick(tile, observation)

      port.attach_observer(_observe)

  # ---- wire facts (inside the Tile tick) --------------------------------------------------------

  def _emit(
    self,
    *,
    cycle: int,
    phase: str,
    tile: int,
    protocol: str,
    direction: str,
    port: str,
    valid: bool,
    ready: bool,
    kind: str,
    payload: bytes,
    message_seq: int | None,
    identity: dict[str, Any] | None,
    meta: dict[str, Any],
  ) -> None:
    if self._next_seq >= self._max_records:
      self._dropped += 1
      return
    digest = _sha256(payload)
    seq = self._next_seq
    self._next_seq += 1
    record: dict[str, Any] = {
      "seq": seq,
      "cycle": cycle,
      "phase": phase,
      "protocol": protocol,
      "dir": RECORD_DIR[direction],
      "port": port,
      "valid": valid,
      "ready": ready,
      "accepted": valid and ready,
      "len": len(payload),
      "payload_hash": digest,
      "reliability": "R1",
      "kind": kind,
      "payload_bytes": payload,
      "r1_seq": self._next_r1,
      "t_id": self.t_id,
    }
    self._next_r1 += 1
    if payload:
      record["blob_ref"] = digest
      self._blobs.setdefault(digest, payload)
    if message_seq is not None:
      record["message_seq"] = message_seq
    if identity:
      record["identity"] = identity
    self._records.append(record)
    self._meta.append({"seq": seq, "cycle": cycle, "tile_id": tile, **meta})

  def observe_tick(self, tile: int, observation: TickObservation) -> None:
    """Journal one Tile tick (the per-tick hook target). Idle ticks are journaled too, so the
    tick count and the edge -> cycle map are the window's own record of DUT time."""
    if self._finished:
      raise TraceObserverError("a tick arrived after finish()")
    cycle = observation.cycle
    if tile in self._last_tick_by_tile and cycle <= self._last_tick_by_tile[tile]:
      raise TraceObserverError(
        f"tile {tile} tick cycle {cycle} is not after {self._last_tick_by_tile[tile]}"
      )
    self._last_tick_by_tile[tile] = cycle
    self._ticked_cycle = cycle
    self._posedge_by_tile[tile] = observation.posedge
    prior = self._cycle_by_edge.setdefault(observation.posedge, cycle)
    if prior != cycle:
      raise TraceObserverError(f"edge {observation.posedge} maps to cycles {prior} and {cycle}")
    accepted = len(observation.g2t_accepted) + sum(
      1 for rec in observation.records if rec.kind != cn_abi.CN_REC_G2T_ACCEPT
    )
    self._meta.append(
      {
        "record_kind": "tick",
        "cycle": cycle,
        "tile_id": tile,
        "edge_ordinal": observation.posedge,
        "presented": [channel for channel, _beat in observation.presented],
        "withheld": [channel for channel, _not_before in observation.withheld],
        "accepted": accepted,
      }
    )
    common: dict[str, Any] = {"cycle": cycle, "phase": "P1", "tile": tile}
    accepted_channels = {accept.channel for accept in observation.g2t_accepted}
    g2t_by_channel = {accept.channel: accept for accept in observation.g2t_accepted}
    body_beats = set(observation.t2g_body)
    edge = observation.posedge
    withheld_now = {channel for channel, _not_before in observation.withheld}
    for channel, _not_before in observation.withheld:
      interval = self._withheld_open.setdefault((tile, channel), [cycle, cycle])
      interval[1] = cycle
    for key in [k for k in self._withheld_open if k[0] == tile and k[1] not in withheld_now]:
      # The withheld head reached its release cycle: it is on the pins from this tick on.
      self._withheld_pending[key] = self._withheld_open.pop(key)
    for index, rec in enumerate(observation.records):
      if rec.kind == cn_abi.CN_REC_G2T_ACCEPT:
        channel = self._channel_of(tile, rec.slot_id)
        self._g2t_accepted(common, channel, g2t_by_channel.pop(channel))
      elif rec.kind == cn_abi.CN_REC_T2G_BEAT:
        self._t2g_beat(common, self._channel_of(tile, rec.slot_id), rec, index in body_beats)
      elif rec.kind == cn_abi.CN_REC_RETIRE:
        self._retire_lane(common, rec)
      elif rec.kind == cn_abi.CN_REC_VME_RESULT:
        self._vme_result(common, rec)
      else:  # unknown ABI record kind; keep whatever arrives instead of dropping it
        self._emit(
          **common,
          protocol="DEBUG",
          direction="T2G",
          port=f"tile{tile}.ABI{rec.kind}",
          valid=True,
          ready=True,
          kind=f"ABI_RECORD_{rec.kind}",
          payload=rec.data,
          message_seq=None,
          identity=None,
          meta={"edge_ordinal": edge, "record_kind": "abi_other", "abi_kind": rec.kind},
        )
    for channel, beat in observation.presented:
      if channel in accepted_channels:
        continue
      if channel == "PROGRAM" and observation.program_input_gated:
        continue  # held off the DUT pins by the ABI: not a wire fact
      self._emit(
        **common,
        protocol=channel,
        direction="G2T",
        port=f"tile{tile}.{channel}",
        valid=True,
        ready=False,
        kind=KIND_STALL,
        payload=beat,
        message_seq=None,
        identity=None,
        meta={
          "edge_ordinal": edge,
          "record_kind": "g2t_stall",
          "channel": channel,
          **self._withheld_meta(tile, channel, take=False),
        },
      )

  def _channel_of(self, tile: int, slot_id: int) -> str:
    return str(self._ports[tile].slot_specs[slot_id]["channel"])

  def _withheld_meta(self, tile: int, channel: str, take: bool) -> dict[str, Any]:
    key = (tile, channel)
    interval = self._withheld_pending.get(key)
    if interval is None:
      return {}
    if take:
      del self._withheld_pending[key]
    return {"withheld_cycles": list(interval)}

  def _g2t_accepted(self, common: dict[str, Any], channel: str, accept: G2TAcceptance) -> None:
    edge = self._posedge_by_tile[common["tile"]]
    meta: dict[str, Any] = {
      "tx_not_before": accept.not_before,
      "edge_ordinal": edge,
      "channel": channel,
      "beat_index": accept.beat_index,
      "beat_count": accept.beat_count,
      "tx_message_type": accept.message_type,
      "tx_message_seq": accept.message_seq,
    }
    port = f"tile{common['tile']}.{channel}"
    if accept.beat_index == 0:
      meta.update(self._withheld_meta(common["tile"], channel, take=True))
    if accept.beat_index != 0:
      meta.update(record_kind="g2t_body", message_type=accept.message_type, message_seq=accept.message_seq)
      self._emit(
        **common,
        protocol=channel,
        direction="G2T",
        port=port,
        valid=True,
        ready=True,
        kind=KIND_BODY,
        payload=accept.beat,
        message_seq=None,
        identity=None,
        meta=meta,
      )
      return
    decoded = wire.unpack(accept.beat, port=(wire.CHANNELS.index(channel), DIR_INDEX["G2T"]))
    meta.update(record_kind="g2t_header", message_type=decoded.message, message_seq=decoded.message_seq)
    self._emit(
      **common,
      protocol=channel,
      direction="G2T",
      port=port,
      valid=True,
      ready=True,
      kind=decoded.message,
      payload=accept.beat,
      message_seq=decoded.message_seq,
      identity=self._identity(decoded.values, common["tile"]),
      meta=meta,
    )

  def _t2g_beat(
    self, common: dict[str, Any], channel: str, rec: cn_abi.CollectedRecord, body: bool
  ) -> None:
    meta: dict[str, Any] = {
      "edge_ordinal": self._posedge_by_tile[common["tile"]],
      "channel": channel,
      "metadata_kind": rec.metadata_kind,
      "metadata_value": rec.metadata_value,
    }
    port = f"tile{common['tile']}.{channel}"
    if body:
      meta["record_kind"] = "t2g_body"
      self._emit(
        **common,
        protocol=channel,
        direction="T2G",
        port=port,
        valid=True,
        ready=True,
        kind=KIND_BODY,
        payload=rec.data,
        message_seq=None,
        identity=None,
        meta=meta,
      )
      return
    decoded = wire.unpack(rec.data, port=(wire.CHANNELS.index(channel), DIR_INDEX["T2G"]))
    meta.update(record_kind="t2g_header", message_type=decoded.message, message_seq=decoded.message_seq)
    self._emit(
      **common,
      protocol=channel,
      direction="T2G",
      port=port,
      valid=True,
      ready=True,
      kind=decoded.message,
      payload=rec.data,
      message_seq=decoded.message_seq,
      identity=self._identity(decoded.values, common["tile"]),
      meta=meta,
    )

  def _retire_lane(self, common: dict[str, Any], rec: cn_abi.CollectedRecord) -> None:
    lane = cn_abi.NativeRetirement.parse(rec)
    identity: dict[str, Any] = {"tile_id": common["tile"]}
    for name in ("ctx_slot", "ctx_generation", "op_seq", "subop_id"):
      identity[name] = lane.field(name)
    self._emit(
      **common,
      protocol="CTRL",
      direction="T2G",
      port=f"tile{common['tile']}.RETIRE_LANE{lane.lane}",
      valid=True,
      ready=True,
      kind=KIND_RETIRE,
      payload=rec.data,
      message_seq=None,
      identity=identity,
      meta={
        "edge_ordinal": lane.edge_ordinal,
        "record_kind": "retire_lane",
        "lane": lane.lane,
        "metadata_kind": rec.metadata_kind,
        "metadata_value": rec.metadata_value,
      },
    )

  def _vme_result(self, common: dict[str, Any], rec: cn_abi.CollectedRecord) -> None:
    res = cn_abi.VmeTaskResult.from_record(rec)
    identity: dict[str, Any] = {
      "tile_id": common["tile"],
      "ctx_slot": res.ctx_slot,
      "ctx_generation": res.ctx_generation,
    }
    if res.task_key is not None:
      identity.update(res.task_key.to_wire_fields())
    self._emit(
      **common,
      protocol="CTRL",
      direction="T2G",
      port=f"tile{common['tile']}.VME_RESULT",
      valid=True,
      ready=True,
      kind=KIND_VME_RESULT,
      payload=rec.data,
      message_seq=None,
      identity=identity,
      meta={
        "edge_ordinal": res.edge_ordinal,
        "record_kind": "abi_other",
        "abi_kind": rec.kind,
        "metadata_kind": rec.metadata_kind,
        "metadata_value": rec.metadata_value,
      },
    )

  @staticmethod
  def _identity(values: Mapping[str, Any], tile: int) -> dict[str, Any]:
    identity: dict[str, Any] = {"tile_id": tile}
    for name, value in values.items():
      if name in IDENTITY_FIELDS and name != "tile_id":
        identity[name] = value.hex() if isinstance(value, (bytes, bytearray)) else value
    return identity

  # ---- owner facts (production tracer calls) ---------------------------------------------------

  def _owner_call(
    self,
    method: str,
    track: str,
    thread: str,
    name: str,
    cycle: int,
    args: Mapping[str, Any] | None,
    extra: Mapping[str, Any],
  ) -> None:
    self._owner_events.append(
      {
        "ordinal": len(self._owner_events),
        "cycle": cycle,
        # A call in the stepped cycle before the Tile tick is pre-P0; after it the Group is in P4.
        "position": "p4" if self._ticked_cycle == cycle else "pre_p0",
        "after_seq": self._next_seq - 1,
        "method": method,
        "track": track,
        "thread": thread,
        "name": name,
        "args": dict(args) if args else {},
        **dict(extra),
      }
    )

  # ---- post-step samples -----------------------------------------------------------------------

  def step(self, cycle: int, group: Any = None) -> None:
    """Sample production state right after `group.step(cycle)` returned."""
    if self._finished:
      raise TraceObserverError("the observer is finished")
    if self._last_sample_cycle is not None and cycle < self._last_sample_cycle:
      raise TraceObserverError(f"sample cycle {cycle} precedes {self._last_sample_cycle}")
    if cycle == self._last_sample_cycle:
      return
    self._last_sample_cycle = cycle
    sample: dict[str, Any] = {
      "ordinal": len(self._samples),
      "cycle": cycle,
      "phase": "P4",
      "after_seq": self._next_seq - 1,
      "after_owner_ordinal": len(self._owner_events) - 1,
      "posedge": dict(sorted(self._posedge_by_tile.items())),
      "ports": {
        tile: self._guarded(f"port tile {tile}", _port_sample, port)
        for tile, port in sorted(self._ports.items())
      },
    }
    if group is not None:
      sample["group"] = {key: self._guarded(key, fn, group) for key, fn in _GROUP_SAMPLERS}
    self._samples.append(sample)

  def _guarded(self, what: str, fn: Callable[[Any], Any], target: Any) -> Any:
    try:
      return fn(target)
    except Exception as exc:  # sampling must never change the run; the gap is recorded instead
      if len(self._sample_errors) < 256:
        self._sample_errors.append(f"cycle {self._last_sample_cycle} {what}: {type(exc).__name__}: {exc}")
      return {"sample_error": f"{type(exc).__name__}: {exc}"}

  # ---- seal ------------------------------------------------------------------------------------

  def finish(
    self,
    *,
    end: EndBoundary,
    window_kind: str,
    config_refs: Mapping[str, Any],
    blobs: Sequence[Blob] = (),
    final_memory: bytes | None = None,
    probe_file: Path | None = None,
    run_checkers: bool = False,
    notes: str = "",
  ) -> ArchiveResult:
    """Seal the window, write the archive, and optionally run the C1-C3 checkers on it."""
    if self._finished:
      raise TraceObserverError("finish() was already called")
    self._finished = True
    if end.type not in WINDOW_KINDS:
      raise TraceObserverError(
        f"end boundary type {end.type!r} is neither {END_RUN_TERMINAL} nor {END_CAPTURE_POINT}"
      )
    if window_kind not in WINDOW_KINDS[end.type]:
      raise TraceObserverError(f"window_kind {window_kind!r} is not legal for a {end.type} window")
    if isinstance(end.cycle, bool) or not isinstance(end.cycle, int) or end.cycle < 0:
      raise TraceObserverError("end.cycle must be a non-negative int")
    last_cycle = max([r["cycle"] for r in self._records] + [s["cycle"] for s in self._samples] + [-1])
    if end.cycle < last_cycle:
      raise TraceObserverError(f"end cycle {end.cycle} precedes the last observed cycle {last_cycle}")
    missing = [name for name in REQUIRED_CONFIG_REFS if not config_refs.get(name)]
    if missing:
      raise TraceObserverError(f"config_refs lacks {missing}")
    if not isinstance(config_refs["seed_list"], list) or not config_refs["seed_list"]:
      raise TraceObserverError("config_refs.seed_list must be a non-empty list")
    for blob in blobs:
      if blob.kind not in BLOB_KINDS:
        raise TraceObserverError(f"blob {blob.name!r}: kind {blob.kind!r} is not one of {BLOB_KINDS}")

    # The end marker is an observer-written boundary marker, not a handshake: no valid, no ready.
    self._emit(
      cycle=end.cycle,
      phase="P4",
      tile=-1,
      protocol="CTRL",
      direction="T2G",
      port="GROUP.WINDOW_END",
      valid=False,
      ready=False,
      kind=KIND_RUN_END if end.type == END_RUN_TERMINAL else KIND_CAPTURE_END,
      payload=b"",
      message_seq=None,
      identity=None,
      meta={"edge_ordinal": None, "record_kind": "marker"},
    )

    manifest: list[dict[str, Any]] = [
      {"sha256": digest, "len": len(data), "blob_kind": "payload"}
      for digest, data in sorted(self._blobs.items())
    ]
    listed = {(m["sha256"], m["blob_kind"]) for m in manifest}
    for blob in blobs:
      digest = _sha256(blob.data)
      self._blobs.setdefault(digest, blob.data)
      self._blob_names[digest] = blob.name
      if (digest, blob.kind) not in listed:
        listed.add((digest, blob.kind))
        manifest.append({"sha256": digest, "len": len(blob.data), "blob_kind": blob.kind})
    first_cycle = min(self._cycle_by_edge.values(), default=None)
    first_edge = min(self._posedge_by_tile.values(), default=None)
    window: dict[str, Any] = {
      "schema_ver": WINDOW_SCHEMA,
      "run_id": self.run_id,
      "window_id": self.window_id,
      "scenario_id": self.scenario_id,
      "t_id": self.t_id,
      "window_kind": window_kind,
      "startup_epoch": {
        "includes_startup": bool(first_edge is not None and first_edge <= 1),
        "clock_ref": "TileGroup.step(cycle), integer; DUT time = bp posedge_count (wire_meta edge_ordinal)",
        "first_cycle": first_cycle,
        "first_posedge": first_edge,
      },
      "first_seq": self._records[0]["seq"] if self._records else 0,
      "last_seq": self._records[-1]["seq"] if self._records else -1,
      "record_count": len(self._records),
      "gap_status": "quota" if self._dropped else "none",
      "end_boundary": {"type": end.type, "cycle": end.cycle},
      "blob_manifest": manifest,
      "config_refs": {str(k): v for k, v in sorted(config_refs.items(), key=lambda kv: str(kv[0]))},
      "records": self._records,
    }
    window["seal"] = _w7().seal_window(window)

    # ---- write ---------------------------------------------------------------------------------
    self.out_dir.mkdir(parents=True, exist_ok=True)
    (self.out_dir / BLOB_DIR).mkdir(exist_ok=True)
    paths: dict[str, Path] = {}
    files: dict[str, dict[str, Any]] = {}

    def write(name: str, kind: str, data: bytes) -> None:
      path = self.out_dir / name
      path.write_bytes(data)
      paths[name] = path
      files[name] = {"sha256": _sha256(data), "len": len(data), "kind": kind}

    on_disk = {
      **window,
      "records": [
        {**r, "payload_bytes": r["payload_bytes"].hex() if r["payload_bytes"] is not None else None}
        for r in window["records"]
      ],
    }
    write(WINDOW_FILE, "cs1_log", (_dumps(on_disk) + "\n").encode())
    write(WIRE_META_FILE, "cs1_log", "".join(_line(m, self._counters) for m in self._meta).encode())
    write(
      OWNER_EVENTS_FILE, "owner", "".join(_line(e, self._counters) for e in self._owner_events).encode()
    )
    write(SAMPLES_FILE, "sample", "".join(_line(s, self._counters) for s in self._samples).encode())
    for digest, data in sorted(self._blobs.items()):
      target = self.out_dir / BLOB_DIR / digest
      if not target.exists() or target.read_bytes() != data:
        target.write_bytes(data)
      paths[f"{BLOB_DIR}/{digest}"] = target
    if final_memory is not None:
      write(FINAL_MEMORY_FILE, "final_memory", final_memory)
    probe: dict[str, Any] = {"status": "not_supplied"}
    if probe_file is not None:
      source = Path(probe_file)
      if source.is_file():
        data = source.read_bytes()
        write(PROBES_FILE, "probe", data)
        probe = {"status": "present", "source": str(source), "sha256": files[PROBES_FILE]["sha256"]}
      else:
        probe = {"status": "missing", "source": str(source)}

    kinds = [m["record_kind"] for m in self._meta]
    evidence = {
      "schema": ARCHIVE_SCHEMA,
      "run_id": self.run_id,
      "window_id": self.window_id,
      "scenario_id": self.scenario_id,
      "t_id": self.t_id,
      "window_file": WINDOW_FILE,
      "files": files,
      "blob_manifest": [{**m, "name": self._blob_names.get(m["sha256"], "payload")} for m in manifest],
      "ports": {
        str(tile): {**info, "final_posedge": self._posedge_by_tile.get(tile)}
        for tile, info in sorted(self._port_info.items())
      },
      "backend_kinds": sorted({info["backend_kind"] for info in self._port_info.values()}),
      "cycles": {
        "first_tick": first_cycle,
        "last_tick": max(self._last_tick_by_tile.values(), default=None),
        "end": end.cycle,
      },
      "end_boundary": {"type": end.type, "cycle": end.cycle, "window_kind": window_kind},
      "counts": {
        "records": len(self._records),
        "wire_accepted": sum(kinds.count(k) for k in ("g2t_header", "g2t_body", "t2g_header", "t2g_body")),
        "retire_lanes": kinds.count("retire_lane"),
        "stalled_valid": kinds.count("g2t_stall"),
        "owner_events": len(self._owner_events),
        "samples": len(self._samples),
        "dropped_by_quota": self._dropped,
      },
      "observer": {
        "errors": {str(tile): list(port.observer_errors) for tile, port in sorted(self._ports.items())},
        "sample_errors": list(self._sample_errors),
        "non_json_values": self._counters[0],
        "unserializable_lines": self._counters[1],
        "max_records": self._max_records,
        "withheld_open_at_end": sorted(
          f"tile{tile} {channel} {interval}" for (tile, channel), interval in self._withheld_open.items()
        ),
      },
      "probe": probe,
      "evidence_classes": EVIDENCE_CLASSES,
      "record_model": "pipeline_validator/cosim/c041_trace.py module docstring",
      "notes": notes,
    }
    write(EVIDENCE_FILE, "archive_manifest", (_dumps(evidence) + "\n").encode())

    report: dict[str, Any] | None = None
    if run_checkers:
      checkers = REPO / "hardware" / "coral_nexus" / "verification"
      if str(checkers) not in sys.path:
        sys.path.insert(0, str(checkers))
      from checkers.runner import check_archive

      report = check_archive(self.out_dir, out=self.out_dir / REPORT_FILE)
    return ArchiveResult(
      dir=self.out_dir,
      paths=paths,
      window_sha256=files[WINDOW_FILE]["sha256"],
      evidence_sha256=files[EVIDENCE_FILE]["sha256"],
      record_count=len(self._records),
      report=report,
    )


# ---- production readers used by the samples (read-only; one guarded call each) ---------------------


def _port_sample(port: RtlTileBackend) -> dict[str, Any]:
  snap = port.snapshot()
  return {
    "bp_status": {name: snap[name] for name in _BP_KEYS},
    "g2t_accepted_seq": snap["g2t_accepted_seq"],
    "credits": snap["credits"],
    "fatal_latched": snap["fatal_incomplete"] is not None,
    "credit_conserved": port.credit_invariant_holds(),
  }


_BP_KEYS = (
  "tick_count",
  "posedge_count",
  "fatal_code",
  "proto_err",
  "staged_pending",
  "setup_committed",
  "setup_total",
  "retire_records",
)


def _sample_group(group: Any) -> dict[str, Any]:
  """Production `TileGroup.snapshot()` restricted to resource / wake / reference state."""
  snap = group.snapshot()
  l2 = snap["arenas"]["l2"]
  scheduler = snap["scheduler"]
  events = snap["event_table"]
  return {
    "profile": {key: snap["profile"][key] for key in PROFILE_KEYS},
    "l2": {
      **{key: l2[key] for key in L2_KEYS},
      "user_spm_per_bank": group.l2_sram.profile.user_spm_per_bank,
      "per_bank_occupancy": l2["per_bank_occupancy"],
    },
    "task_leases": snap["task_leases"],
    "scheduler": {key: scheduler[key] for key in SCHEDULER_KEYS},
    "event_table": {key: events[key] for key in EVENT_TABLE_KEYS},
    "pending_context_admissions": snap["pending_context_admissions"],
    "unclosed": group.unclosed_l2_objects(),
    "program_refs": {
      str(tile): {str(slot): row["refs"] for slot, row in sorted(tiles["slots"].items())}
      for tile, tiles in sorted(group.program_table.snapshot()["installed"]["tiles"].items())
    },
  }


def _sample_retirement(group: Any) -> Any:
  return group.retirement.snapshot()


def _sample_gate_wake(group: Any) -> Any:
  return group.gate_wake.snapshot()


def _sample_admission(group: Any) -> dict[str, Any]:
  tickets = []
  ordered = sorted(
    group.admission.tickets.items(),
    key=lambda kv: (kv[0][0], kv[0][1].launch_generation, kv[0][1].dispatch_ordinal, kv[0][1].task_id),
  )
  for (tile_id, key), ticket in ordered:
    tickets.append(
      {
        "tile_id": tile_id,
        **key.to_wire_fields(),
        "txn_id": ticket.txn_id,
        "ctx_slot": ticket.ctx_slot,
        "ctx_generation": ticket.ctx_generation,
        "state": ticket.state.value,
        "accepted": ticket.accepted,
        "arena_alloc_gen": ticket.arena_alloc_gen,
        "pool_version": ticket.pool_version,
        "pool_report": ticket.pool_report,
        "stage_seq": dict(ticket.stage_seq),
        "resolved": dict(ticket.resolved),
        "parent_held": ticket.parent_held,
        "program_ref_owned": ticket.program_ref_owned,
        "cancel_requested": ticket.cancel_requested,
        "completed_cycle": ticket.completed_cycle,
      }
    )
  return {"stats": dict(group.admission.stats), "live": len(tickets), "tickets": tickets}


def _sample_native_services(group: Any) -> dict[str, Any]:
  snap = group.native_services.snapshot()
  return {
    "stats": snap["stats"],
    "deferred": len(snap["deferred"]),
    "faults": snap["faults"],
    "execution_outstanding": bool(group.native_services.execution_outstanding()),
    "memory_outstanding": bool(group.native_services.memory_has_outstanding()),
  }


_GROUP_SAMPLERS: tuple[tuple[str, Callable[[Any], Any]], ...] = (
  ("group", _sample_group),
  ("retirement", _sample_retirement),
  ("gate_wake", _sample_gate_wake),
  ("admission", _sample_admission),
  ("native_services", _sample_native_services),
)
