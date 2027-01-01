"""V4-26: V4-native boundary port, W1 probe hook, and pure-offline boundary replayer.

Leaves frozen Route A `cu_workload_boundary.py` and `cu_workload_boundary_check.py` untouched:
- `V4ProfilePort` subclasses `RtlTileBackend` directly with prereg-locked configurable
  `(max_beats, max_tickets, max_file_bytes)` instance bounds (CONCERN-3.3).
- `V4W1ProbeHook` emits Group-side `group_plan`, `group_admit`, `group_last_use_receipt`,
  `group_last_use_ack`, `group_rollback`, and `group_retire` events into `probe/w1_budget.jsonl`
  via `emit_v4_w1_event()` on every V4 run (CONCERN-3.4).
- `grade_v4_boundary()` replays `boundary.json` purely offline (zero `dlopen`), supports all 9
  V4-26 workloads, pins `expected_program_epoch` explicitly, handles `provider_kind`
  (`legacy_vme` vs `cu_v4_n1..4`), and feeds exact `perf.*` records directly into
  `cu_perf_windows_v2.derive_windows()` for both `(4, 4)` (16-block) and `(8, 8)` (32-block
  `N4_dual_2x_scale`) without hardcoded `// 2` block-to-wave math.
"""

from __future__ import annotations

import ctypes
import hashlib
import json
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from itertools import pairwise
from math import prod
from pathlib import Path
from typing import TYPE_CHECKING, Any

from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError, fail, owner_key, uint
from hardware.coral_nexus.verification.contracts import cu_perf_windows_v2 as perf
from hardware.coral_nexus.verification.contracts.cu_perf_observation_v1 import ObservationError
from pipeline_validator.cosim import abi, wire
from pipeline_validator.cosim.admission import AdmissionState, AdmissionTicket
from pipeline_validator.cosim.cu_capture import emit_v4_w1_event
from pipeline_validator.cosim.memory_service import STATUS_OK, VIS_L2, VIS_NONE
from pipeline_validator.cosim.native_services import L2_SCOPE_EPOCH
from pipeline_validator.cosim.program_service import CHUNK_BYTES
from pipeline_validator.cosim.rtl_backend import RtlTileBackend, TickObservation
from pipeline_validator.cosim.tile_port import MEMORY_BLOB_MAX_BYTES, BoundaryMessage, TaskKey
from pipeline_validator.package import PackageError, parse_strict
from pipeline_validator.package.binding_ir import canonical
from pipeline_validator.runtime.program_table import ProgramIdentity

if TYPE_CHECKING:
  from hardware.coral_nexus.verification.checkers.cu_workload_schedule import WaveSpec
  from pipeline_validator.package import LoadedPackage
  from pipeline_validator.tile_group import TileGroup


SCHEMA = "cn_cu_workload_boundary/v1"
DEFAULT_MAX_BEATS = 262_144
DEFAULT_MAX_TICKETS = 512
DEFAULT_MAX_FILE_BYTES = 256 << 20

V4_WORKLOAD_FAMILIES = frozenset(
  {
    "dense_steady",
    "short_tail",
    "fused",
    "rvv_steady",
    "dual_contention",
    "ablation",
    "control_mfe_prefetch",
    "control_w1_last_use",
    "peak",
  }
)

PROVIDER_KINDS = frozenset({"legacy_vme", "cu_v4_n1", "cu_v4_n2", "cu_v4_n3", "cu_v4_n4"})


@dataclass(frozen=True, slots=True)
class BoundaryLimits:
  max_beats: int = DEFAULT_MAX_BEATS
  max_tickets: int = DEFAULT_MAX_TICKETS
  max_file_bytes: int = DEFAULT_MAX_FILE_BYTES

  def validate(self) -> None:
    for name, val in (
      ("max_beats", self.max_beats),
      ("max_tickets", self.max_tickets),
      ("max_file_bytes", self.max_file_bytes),
    ):
      if type(val) is not int or val <= 0:
        raise CaptureError("input_error", f"invalid boundary limit {name}={val!r}")


class V4ProfilePort(RtlTileBackend):
  """OneTile boundary-observing RTL backend with configurable instance bounds (CONCERN-3.3)."""

  def __init__(
    self,
    library: Path,
    out: Path,
    *,
    record_boundary: bool = True,
    limits: BoundaryLimits | None = None,
    **kwargs: Any,
  ) -> None:
    bound = limits or BoundaryLimits()
    bound.validate()
    self._max_beats = bound.max_beats
    self._max_tickets = bound.max_tickets
    self._max_file_bytes = bound.max_file_bytes
    self.requests: list[dict[str, Any]] = []
    self.task_events: list[dict[str, Any]] = []
    self.admission_edges: list[dict[str, Any]] = []
    self.write_ack_by_owner: dict[tuple[int, int], int] = {}
    self.first_admission_edge: int | None = None
    self.final_l2_ack_edge: int | None = None
    self._write_txn_owner: dict[int, tuple[int, int]] = {}
    self._cycle = 0
    self._record = record_boundary
    self._edge = 0
    self._sampled = 0
    self._error = ""
    self._beats = 0
    self._messages: list[dict[str, Any]] = []
    self._last_header: dict[tuple[str, str], dict[str, Any]] = {}
    self._routes: list[dict[str, Any]] = []
    self._tickets: dict[int, dict[str, Any]] = {}
    self._reply_queue: list[dict[str, Any]] = []
    super().__init__(0, library=library, is_unit_stub=False, incomplete_out_dir=out, **kwargs)
    self._handle = self.abi._sim
    self.attach_observer(self._observe)

  @property
  def beat_count(self) -> int:
    return self._beats

  @property
  def ticket_count(self) -> int:
    return len(self._tickets)

  def _beat(self, direction: str, channel: str, data: bytes, body: bool, handle: int | None = None) -> None:
    self._beats += 1
    if self._beats > self._max_beats:
      self._error = f"boundary beat overflow ({self._beats} > {self._max_beats})"
      return
    link = (direction, channel)
    if body:
      self._last_header[link].setdefault("body", []).append([self._edge, data.hex()])
      return
    header = wire.unpack(data, (wire.CHANNELS.index(channel), wire.DIRS.index(direction)))
    row: dict[str, Any] = {
      "edge": self._edge,
      "type": header.message,
      "seq": header.message_seq,
      "fields": {k: v.hex() if isinstance(v, bytes) else v for k, v in header.values.items()},
    }
    if handle is not None:
      row["install_handle"] = handle
    self._messages.append(row)
    self._last_header[link] = row

  def _observe(self, tick: TickObservation) -> None:
    self._cycle = tick.cycle
    if self._record:
      if self._error:
        return
      if tick.posedge != self._edge + 1 or self._edge != self._sampled or tick.posedge >= 1 << 32:
        self._error = "non-contiguous DUT session or missing Group sample"
        return
      self._edge = tick.posedge
      for i, rec in enumerate(tick.records):
        if rec.is_t2g:
          handle = rec.metadata_value if rec.metadata_kind == abi.CN_META_INSTALL_HANDLE else None
          self._beat("T2G", self._ch_by_slot[rec.slot_id][0], rec.data, i in tick.t2g_body, handle)
    for beat in tick.g2t_accepted:
      if self._record:
        self._beat("G2T", beat.channel, beat.beat, beat.beat_index != 0)
      if beat.beat_index != 0:
        continue
      if beat.message_type == "TASK_COMMIT":
        if self.first_admission_edge is None:
          self.first_admission_edge = tick.posedge
        fields = wire.unpack(beat.beat).values
        self.admission_edges.append(
          {"edge": tick.posedge, "ctx_slot": fields["ctx_slot"], "ctx_generation": fields["ctx_generation"]}
        )
      elif beat.message_type == "MEM_RSP":
        txn = wire.unpack(beat.beat).values["txn_id"]
        if txn in self._write_txn_owner:
          self.write_ack_by_owner[self._write_txn_owner[txn]] = tick.posedge
          self.final_l2_ack_edge = tick.posedge

  def send(self, msg: BoundaryMessage) -> bytes:
    header = super().send(msg)
    if self._record and not self._error and msg.message_type == "MEM_RSP":
      if len(self._reply_queue) >= self._max_beats:
        self._error = "boundary response overflow"
      else:
        self._reply_queue.append({"edge": self._edge, "header": header.hex()})
    return header

  def pop_inbound(self) -> BoundaryMessage | None:
    msg = super().pop_inbound()
    if msg is None or self._error:
      return msg
    if msg.message_type == "MEM_REQ":
      self.requests.append({**msg.fields, "payload_hex": msg.payload.hex()})
      if msg.fields["mem_op"]:
        self._write_txn_owner[msg.fields["txn_id"]] = (msg.fields["ctx_slot"], msg.fields["ctx_generation"])
    elif msg.message_type in ("PHASE_SIGNAL", "RETIRE_READY", "TASK_COMPLETION"):
      self.task_events.append({"type": msg.message_type, "cycle": self._cycle, "fields": msg.fields})
    return msg

  def after_step(self, cycle: int, group: TileGroup) -> None:
    """Sample Grid routes and admission ticket transitions synchronously after Group.step()."""
    if not self._record or self._error:
      return
    if (
      self._handle is not self.abi._sim
      or group.boundary_ports.get(0) is not self
      or cycle != self._cycle
      or self._sampled + 1 != self._edge
    ):
      self._error = "boundary observer detached from live Tile or Group step"
      return
    self._sampled = self._edge
    if group._route_sequence != len(self._routes):
      for route in group._grid_routes.values():
        if route.ready_seq < len(self._routes):
          continue
        trace = group._role_trace[route.event_id]
        if (
          route.ready_seq != len(self._routes)
          or trace.start_cycle != cycle
          or len(self._routes) >= self._max_tickets
          or 0 not in route.expected
        ):
          self._error = "missing Grid registration or boundary route overflow"
          return
        self._routes.append(
          {
            "task_key": group.admission._task_key(route.expected[0]).to_wire_fields(),
            "ctx_slot": route.binding.context_id,
            "route_seq": route.ready_seq,
            "enqueue_edge": self._edge,
            "group_cycle": cycle,
          }
        )
    for ticket in group.admission.tickets.values():
      row = self._tickets.get(ticket.txn_id)
      if row is None:
        if ticket.created_cycle != cycle or len(self._tickets) >= self._max_tickets:
          self._error = "missing ticket enqueue or boundary ticket overflow"
          return
        row = {
          "txn_id": ticket.txn_id,
          "plan_seq": ticket.stage_seq["TASK_PLAN"],
          "plan_enqueue_edge": self._edge,
          "route_seq": ticket.route.ready_seq,
          "task_key": ticket.key.to_wire_fields(),
        }
        self._tickets[ticket.txn_id] = row
      if not ticket.program_ref_owned or "accepted_edge" in row:
        continue
      if "acquire_edge" in row and not ticket.accepted:
        continue
      fields = ticket.bind_program
      digest = fields["package_hash"]
      if not isinstance(digest, bytes):
        self._error = "missing PROGRAM binding digest"
        return
      identity = ProgramIdentity(int(fields["program_id"]), int(fields["version"]), digest)
      view = group.program_table.view(identity, ticket.tile_id)
      if view is None or not view.refs or view.invalidate_sent:
        self._error = "missing live PROGRAM reference"
        return
      if "acquire_edge" not in row:
        row.update(
          acquire_edge=self._edge,
          pending=ticket.program_wire_ready_required,
          acquire_handle=view.local_handle,
          completion_id=view.completion_id,
        )
      if ticket.accepted:
        if view.completion_id != row["completion_id"]:
          self._error = "residency changed between BIND and FINAL"
          return
        row.update(
          accepted_edge=self._edge,
          program_id=view.identity.program_id,
          version=view.identity.version,
          package_hash=view.identity.package_hash.hex(),
          slot=view.slot_address,
          epoch=view.epoch,
          local_handle=view.local_handle,
          ready_seq=group.program_ready_wire_seq(ticket.tile_id, view.identity, view.epoch),
          bindings=[
            {
              "binding_id": bid,
              "generation": handle.generation,
              "allocation_id": handle.allocation_id,
              "backing_id": handle.backing_id,
              "bytes": handle.size_bytes,
            }
            for bid, handle in ticket.memory_bindings.items()
          ],
        )

  def save_boundary(self, dest: Path) -> int:
    if not self._record:
      return 0
    if self._error or self.observer_errors:
      raise CaptureError("INCOMPLETE", self._error or self.observer_errors[0])
    if self._handle is None or self._handle is not self.abi._sim or self._sampled != self._edge:
      raise CaptureError("INCOMPLETE", "missing live boundary session endpoint")
    data = {
      "schema": SCHEMA,
      "session": hashlib.sha256((dest / "manifest.json").read_bytes()).hexdigest(),
      "last_edge": self._sampled,
      "beat_count": self._beats,
      "routes": self._routes,
      "tickets": list(self._tickets.values()),
      "reply_queue": self._reply_queue,
      "messages": self._messages,
    }
    encoded = json.dumps(data, separators=(",", ":"), sort_keys=True).encode() + b"\n"
    if len(encoded) > self._max_file_bytes:
      raise CaptureError("INCOMPLETE", f"boundary byte overflow ({len(encoded)} > {self._max_file_bytes})")
    (dest / "boundary.json").write_bytes(encoded)
    return len(encoded)

  def closure_pending(self) -> bool:
    fn = getattr(self.abi._lib, "bp_cu_closure_pending_v1", None)
    if fn is None:
      return False
    fn.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
    fn.restype = ctypes.c_int
    pending = ctypes.c_uint32()
    if fn(self.abi._sim, ctypes.byref(pending)) != abi.CN_OK:
      raise CaptureError("INCOMPLETE", "CU endpoint observation rejected")
    return bool(pending.value)


class V4W1ProbeHook:
  """Emits Group-side W1 budget events to `probe/w1_budget.jsonl` (mirrors native_cu.py)."""

  def __init__(
    self, port: RtlTileBackend, *, target: Mapping[str, Any], program_epoch: int, enabled: bool
  ) -> None:
    self._port = port
    self._enabled = enabled
    self._epoch = int(program_epoch)
    caps = target.get("capabilities") if enabled else None
    self._pair_cap = int(caps["physical_instance_count"]) if caps else 0
    self._term_cap = int(caps["action_and_event_budgets"]["terminal_capacity"]) if caps else 0
    self._seen_tickets: dict[int, AdmissionTicket] = {}
    self._emitted: dict[int, set[str]] = {}

  def _emit(self, ticket: AdmissionTicket, ev_kind: str, host_cycle: int, machine: TileGroup) -> None:
    if not self._enabled:
      return
    marks = self._emitted.setdefault(ticket.txn_id, set())
    if ev_kind in marks:
      return
    marks.add(ev_kind)
    snap = machine.admission.cu_budget_snapshot(ticket.tile_id)
    res_pairs = int(snap["used_pairs"]) if snap is not None else 0
    res_terms = int(snap["used_terminals"]) if snap is not None else 0
    ctx_key = ticket.ctx_slot if ticket.ctx_slot is not None else (ticket.route.binding.context_id or 0)
    owner_doc = {
      "ctx_slot": int(ctx_key),
      "ctx_generation": int(ticket.ctx_generation or 0),
      "task_key": dict(ticket.key.to_wire_fields()),
    }
    emit_v4_w1_event(
      self._port.abi,
      link_beat=None,
      owner=owner_doc,
      event_kind=ev_kind,
      program_epoch=self._epoch,
      ticket_key=ticket.txn_id,
      reserved_pairs=res_pairs,
      free_pairs=max(0, self._pair_cap - res_pairs),
      reserved_terminals=res_terms,
      free_terminals=max(0, self._term_cap - res_terms),
      phase_grant_mask=0,
      last_use_locked=1 if ticket.last_use_locked else 0,
      host_cycle=host_cycle,
    )

  def observe(self, cycle: int, machine: TileGroup) -> None:
    if not self._enabled:
      return
    live_txns = {t.txn_id for t in machine.admission.tickets.values()}
    for txn_id, prev_ticket in list(self._seen_tickets.items()):
      if prev_ticket.accepted and (txn_id not in live_txns or prev_ticket.completed_cycle is not None):
        self._emit(prev_ticket, "group_retire", cycle, machine)
    for ticket in machine.admission.tickets.values():
      if ticket.txn_id not in self._seen_tickets:
        self._seen_tickets[ticket.txn_id] = ticket
        self._emit(ticket, "group_plan", cycle, machine)
      if ticket.last_use_locked and ticket.last_use_receipt is not None:
        self._emit(ticket, "group_last_use_receipt", cycle, machine)
        self._emit(ticket, "group_last_use_ack", cycle, machine)
      if ticket.state is AdmissionState.COMPENSATE and ticket.cu_budget is not None:
        self._emit(ticket, "group_rollback", cycle, machine)
      if ticket.accepted and ticket.arena_alloc_gen is not None:
        self._emit(ticket, "group_admit", cycle, machine)

  def finalize(self, end_cycle: int, machine: TileGroup) -> None:
    if not self._enabled:
      return
    live_txns = {t.txn_id for t in machine.admission.tickets.values()}
    for txn_id, prev_ticket in self._seen_tickets.items():
      if prev_ticket.accepted and (txn_id not in live_txns or prev_ticket.completed_cycle is not None):
        self._emit(prev_ticket, "group_retire", end_cycle, machine)


@dataclass(frozen=True, slots=True)
class WaveWindowSpec:
  """Lightweight formal wave-roster descriptor shared by boundary/window graders."""

  wave_id: str
  ctx: int
  slot: str
  warmup: bool = False
  dependencies: tuple[str, ...] = ()
  input_from: str | None = None
  blocks: int = 1
  block_sizes: tuple[int, ...] | None = None
  useful_macs: int = 0


def wave_window_spec_from_wave(wave: WaveSpec) -> WaveWindowSpec:
  """Convert a full `WaveSpec` (with oracle case) into a `WaveWindowSpec`."""
  blocks = wave.case.per_block_y or (wave.case.outputs["Y"],)
  return WaveWindowSpec(
    wave_id=wave.wave_id,
    ctx=wave.ctx,
    slot=wave.slot,
    warmup=wave.warmup,
    dependencies=wave.dependencies,
    input_from=wave.input_from,
    blocks=wave.case.blocks,
    block_sizes=tuple(len(b) for b in blocks),
    useful_macs=wave.case.useful_macs,
  )


@dataclass
class _Task:
  wave: WaveSpec
  owner: perf.Owner
  program: perf.Program
  frame: int
  views: list[dict[str, Any]]
  admission: perf.Admission = field(init=False)
  final: int = field(init=False)
  done: int = field(init=False)
  bindings: list[perf.Binding] = field(default_factory=list)
  allocations: list[str] = field(default_factory=list)
  inputs: list[bytes] = field(default_factory=list)
  writes: list[perf.Ack] = field(default_factory=list)
  first_read: int = field(init=False)
  plan_edges: list[int] = field(default_factory=list)
  read_bytes: int = 0
  write_bytes: int = 0


@dataclass
class _ReplayTask:
  wave: WaveWindowSpec
  formal_wave: bool
  owner: perf.Owner
  frame: int
  views: list[dict[str, Any]]
  program: perf.Program | None = None
  admission: perf.Admission | None = None
  route_seq: int = -1
  successful_txn_id: int = -1
  plan_edge: int | None = None
  final: int = 0
  accepted_edge: int = 0
  retire_ready_edge: int | None = None
  retire_edge: int | None = None
  done: int = 0
  completion_status: str = "DONE"
  output_ready_edge: int | None = None
  late_echo_retire_edges: list[int] = field(default_factory=list)
  bindings: list[perf.Binding] = field(default_factory=list)
  allocations: list[str] = field(default_factory=list)
  writes: list[perf.Ack] = field(default_factory=list)
  final_l2_ack_edge_seen: int = -1
  final_l2_ack_msg_index: int | None = None
  first_read: int | None = None
  plan_edges: list[int] = field(default_factory=list)
  read_bytes: int = 0
  write_bytes: int = 0


def _read_boundary_session(
  directory: Path, mode: str, limits: BoundaryLimits
) -> tuple[str, str, dict[str, Any], dict[str, Any], dict[str, Any]]:
  manifest_bytes = (directory / "manifest.json").read_bytes()
  manifest = parse_strict(manifest_bytes.decode())
  window = parse_strict((directory / "window.json").read_text(encoding="utf-8"))
  path = directory / "boundary.json"
  if path.stat().st_size > limits.max_file_bytes:
    raise CaptureError(
      "INCOMPLETE", f"boundary byte overflow ({path.stat().st_size} > {limits.max_file_bytes})"
    )
  journal = parse_strict(path.read_text(encoding="utf-8"))
  session = journal.pop("session")
  nonce = manifest.pop("nonce")
  if (
    journal["schema"] != SCHEMA
    or manifest.pop("mode") != mode
    or type(nonce) is not str
    or not nonce
    or session != hashlib.sha256(manifest_bytes).hexdigest()
  ):
    raise CaptureError("input_error", "wrong boundary schema, mode or session")
  status = window["status"]["0"]
  if (
    window["closed"] is not True
    or window["incomplete"] is not None
    or uint(window, "first_edge") != 1
    or uint(journal, "last_edge", 32) != uint(status, "posedge_count", 32)
    or any(uint(status, k) for k in ("fatal_code", "message_seq_gap_seen", "proto_err", "staged_pending"))
    or uint(status, "setup_committed") != uint(status, "setup_total")
  ):
    raise CaptureError("INCOMPLETE", "unclosed, truncated or interrupted boundary session")
  if canonical(window["admissions"]) != canonical(manifest["admissions"]):
    fail("admitted owners or binding generations differ from manifest")
  return nonce, session, manifest, window, journal


def _pair(
  normal: Path, passive: Path, limits: BoundaryLimits
) -> tuple[dict[str, Any], dict[str, Any], str]:
  runs = [
    _read_boundary_session(normal, "normal", limits),
    _read_boundary_session(passive, "passive", limits),
  ]
  if runs[0][0] == runs[1][0] or canonical(runs[0][2]) != canonical(runs[1][2]):
    raise CaptureError("input_error", "not distinct boundary runs of the same subject")
  if canonical(runs[0][3:]) != canonical(runs[1][3:]):
    fail("normal/passive boundary or window differs")
  return runs[1][4], runs[1][3], runs[1][1]


def _messages(journal: dict[str, Any], limits: BoundaryLimits) -> dict[str, list[dict[str, Any]]]:
  by_type: dict[str, list[dict[str, Any]]] = defaultdict(list)
  sequence: dict[tuple[int, int], int] = defaultdict(int)
  link_end: dict[tuple[int, int], int] = defaultdict(int)
  last = journal["last_edge"]
  beats = previous = 0
  for row in journal["messages"]:
    name, fields = row["type"], row["fields"]
    spec = wire.MESSAGES[wire.MSG_INDEX[name]]
    link = spec["channel"], spec["dir"]
    edge = uint(row, "edge", 32)
    if uint(row, "seq") != sequence[link]:
      raise CaptureError("INCOMPLETE", f"boundary sequence gap on {name}")
    if not previous <= edge <= last or edge <= link_end[link]:
      fail(f"misordered P1 beats on {name}")
    previous = edge
    sequence[link] += 1
    if set(fields) != {f[0] for f in spec["fields"]}:
      raise CaptureError("INCOMPLETE", f"missing or unknown {name} fields")
    for key, kind, _offset, _count, _limit, enum, optional in spec["fields"]:
      value = fields[key]
      if kind == "digest":
        if type(value) is not str or len(value) != 64 or bytes.fromhex(value).hex() != value:
          raise CaptureError("input_error", f"invalid {name}.{key}")
      elif kind == "enum":
        if not (optional and value is None) and value not in wire.ENUMS[enum]:
          fail(f"invalid {name}.{key}")
      else:
        uint(fields, key, 1 if kind == "bool" else 64)
    if ("install_handle" in row) != (name == "PROGRAM_INSTALL_ACK"):
      raise CaptureError("INCOMPLETE", "missing or misplaced PROGRAM_INSTALL_ACK sideband")
    body = row.get("body", [])
    if body and name not in ("MEM_REQ", "MEM_RSP", "PROGRAM_READ_RESP"):
      fail(f"payload on header-only {name}")
    beats += 1 + len(body)
    if beats > limits.max_beats:
      raise CaptureError("INCOMPLETE", f"boundary beat overflow ({beats} > {limits.max_beats})")
    for body_edge, data in body:
      if type(body_edge) is not int or not edge < body_edge <= last or type(data) is not str:
        fail(f"invalid {name} accepted body beat")
      edge = body_edge
    link_end[link] = edge
    by_type[name].append(row)
  if beats != uint(journal, "beat_count"):
    raise CaptureError("INCOMPLETE", "boundary beat count mismatch")
  if by_type["PROGRAM_INVALIDATE"] or by_type["INVALIDATE_ACK"]:
    fail("PROGRAM eviction inside workload session")
  return by_type


def _end(row: dict[str, Any]) -> int:
  return row["body"][-1][0] if row.get("body") else row["edge"]


def _payload(row: dict[str, Any], length: int) -> bytes:
  raw = bytearray()
  for _, data in row.get("body", ()):
    if not data or len(data) % 16 or len(data) > 2 * CHUNK_BYTES or len(raw) >= length:
      fail("extra or malformed boundary payload beat")
    chunk = bytes.fromhex(data)
    if chunk.hex() != data:
      fail("invalid boundary payload encoding")
    raw.extend(chunk)
  if len(raw) < length:
    raise CaptureError("INCOMPLETE", "missing accepted boundary payload bytes")
  if len(raw) != (length + 7) // 8 * 8 or any(raw[length:]):
    fail("wrong boundary payload length or padding")
  return bytes(raw[:length])


def _one(rows: list[dict[str, Any]], what: str) -> dict[str, Any]:
  if not rows:
    raise CaptureError("INCOMPLETE", f"missing {what}")
  if len(rows) != 1:
    fail(f"duplicate {what}")
  return rows[0]


def _identity(p: perf.Program) -> dict[str, Any]:
  return {
    "program_id": p.program_id,
    "version": p.version,
    "package_hash": p.package_hash.hex(),
    "program_epoch": p.epoch,
  }


def _programs(
  packages: Mapping[str, LoadedPackage],
  messages: dict[str, list[dict[str, Any]]],
  session: str,
  expected_program_epoch: int,
) -> tuple[dict[str, perf.Program], dict[perf.Program, perf.Install], dict[perf.Program, int]]:
  if type(expected_program_epoch) is not int or expected_program_epoch < 0:
    raise CaptureError("input_error", f"invalid expected_program_epoch={expected_program_epoch!r}")
  programs: dict[str, perf.Program] = {}
  installs: dict[perf.Program, perf.Install] = {}
  ready_seq: dict[perf.Program, int] = {}
  for slot, package in packages.items():
    (kernel,) = package.view["binding_manifest"]["kernels"]
    pin = kernel["linked_slot"] if "linked_slot" in kernel else kernel["slot_pin"]
    if pin["slot"] != slot or package.view["package_hash"] != package.package_hash:
      raise CaptureError("input_error", "Loader identity differs from workload slot")
    programs[slot] = perf.Program(
      pin["program_id"],
      kernel["kernel_version"],
      bytes.fromhex(package.package_hash),
      package.view["image"]["link_layout"]["text_base"],
      expected_program_epoch,
    )
  names = (
    "PROGRAM_INSTALL",
    "PROGRAM_READ_REQ",
    "PROGRAM_READ_RESP",
    "PROGRAM_INSTALL_ACK",
    "PROGRAM_READY",
  )
  streams: dict[int, dict[str, list[dict[str, Any]]]] = defaultdict(lambda: defaultdict(list))
  for name in names:
    for row in messages[name]:
      streams[row["fields"]["program_id"]][name].append(row)
  if set(streams) - {p.program_id for p in programs.values()}:
    raise CaptureError("input_error", "unregistered PROGRAM identity")
  for slot, p in programs.items():
    stream = streams[p.program_id]
    text = packages[slot].text
    identity = _identity(p)
    for rows in stream.values():
      for row in rows:
        if any(row["fields"][k] != v for k, v in identity.items()):
          raise CaptureError("input_error", f"wrong PROGRAM identity or epoch (expected {p.epoch})")
    start = _one(stream["PROGRAM_INSTALL"], "PROGRAM_INSTALL")
    ack = _one(stream["PROGRAM_INSTALL_ACK"], "PROGRAM_INSTALL_ACK")
    ready = _one(stream["PROGRAM_READY"], "PROGRAM_READY")
    local = uint(ack, "install_handle")
    if (
      start["fields"]["slot"] != p.slot
      or ack["fields"]["installed_len"] != len(text)
      or ack["fields"]["measured_hash"] != hashlib.sha256(text).hexdigest()
      or ready["fields"]["local_handle"] != local
    ):
      fail("PROGRAM slot, measured image or READY handle mismatch")
    requests, responses = stream["PROGRAM_READ_REQ"], stream["PROGRAM_READ_RESP"]
    if len(requests) != len(responses) or len(requests) != (len(text) + CHUNK_BYTES - 1) // CHUNK_BYTES:
      raise CaptureError("INCOMPLETE", "missing PROGRAM request/response or text extent")
    tail = start["edge"]
    for i, (req, rsp) in enumerate(zip(requests, responses, strict=True)):
      chunk = text[i * CHUNK_BYTES : (i + 1) * CHUNK_BYTES]
      if (
        not tail < req["edge"] < rsp["edge"]
        or rsp["fields"]["hbm_chunk_len"] != len(chunk)
        or _payload(rsp, len(chunk)) != chunk
      ):
        fail("PROGRAM chunk order or accepted text differs from Loader")
      tail = _end(rsp)
    if not tail < ack["edge"] < ready["edge"]:
      fail("PROGRAM_INSTALL_ACK/READY before complete text")
    installs[p] = perf.Install(session, p, start["edge"], ready["edge"], local)
    ready_seq[p] = ready["seq"]
  return programs, installs, ready_seq


def _roster(
  waves: Sequence[WaveSpec], window: dict[str, Any], session: str, programs: dict[str, perf.Program]
) -> list[_Task]:
  by_ordinal: dict[int, _Task] = {}
  for row in window["admissions"]:
    tile, ctx, generation, launch, root, ordinal, task_id, handle = owner_key(row["owner"])
    if tile or ordinal >= len(waves) or ordinal in by_ordinal or waves[ordinal].ctx != ctx:
      raise CaptureError("input_error", "wrong wave, Tile or Context owner")
    if (launch, root, task_id, handle) != (0, 0, 0, 0):
      raise CaptureError("input_error", "foreign root or logical TaskKey")
    wave = waves[ordinal]
    owner = perf.Owner(session, (launch, root, ordinal, task_id, handle), ctx, generation)
    by_ordinal[ordinal] = _Task(
      wave, owner, programs[wave.slot], uint(row, "frame_generation"), row["bindings"]
    )
  if len(by_ordinal) != len(waves):
    raise CaptureError("INCOMPLETE", "missing wave admission owner")
  return [by_ordinal[i] for i in range(len(waves))]


def _bindings(
  t: _Task, ticket: dict[str, Any], package: LoadedPackage, source: _Task | None, provider_kind: str
) -> None:
  (kernel,) = package.view["binding_manifest"]["kernels"]
  views = (*kernel["ins"], *kernel["outs"])
  if len(kernel["outs"]) != 1 or len(t.views) != len(views) or len(ticket["bindings"]) != len(views):
    raise CaptureError("input_error", "workload needs one complete descriptor per view and one output")
  if provider_kind == "legacy_vme":
    if "setup_policy" in kernel:
      raise CaptureError("input_error", "legacy_vme row cannot carry CU setup_policy")
  else:
    policy = kernel.get("setup_policy")
    if not isinstance(policy, Mapping) or policy.get("schema") != "cn_cu_setup_policy/v4":
      raise CaptureError("input_error", f"{provider_kind} row requires cn_cu_setup_policy/v4")
  inputs = t.wave.case.inputs
  if source is not None:
    if inputs or len(kernel["ins"]) != 1 or source.wave.warmup != t.wave.warmup:
      raise CaptureError(
        "input_error", "intermediate C cannot be seeded, shared with priming or substituted"
      )
    t.inputs.append(source.wave.case.outputs["Y"])
  else:
    if "setup_policy" in kernel:
      names = [v["name"] for v in kernel["setup_policy"]["bindings"] if v["access"] == "r"]
    else:
      names = [v["handle"].upper() for v in kernel["ins"]]
    keys = [name if name in inputs else f"MAT_{name}" for name in names]
    if set(keys) != set(inputs) or len(keys) != len(inputs):
      raise CaptureError("input_error", "input roster differs from sealed views")
    t.inputs.extend(inputs[k] for k in keys)
  blobs = [*t.inputs, t.wave.case.outputs["Y"]]
  bound = zip(views, t.views, ticket["bindings"], blobs, strict=True)
  regions = {r["name"]: r for r in kernel.get("frame_envelope", {}).get("regions", ())}
  for i, (view, desc, handle, blob) in enumerate(bound):
    read = int(i < len(t.inputs))
    size = len(blob)
    if view["dtype"] != "bf16" or size != 2 * prod(view["shape"]) or not size:
      raise CaptureError("input_error", "workload byte extent differs from sealed BF16 view")
    generation = uint(handle, "generation")
    if (
      uint(handle, "binding_id") != i + 1
      or uint(handle, "bytes") != size
      or not generation
      or any(type(handle[k]) is not str or not handle[k] for k in ("allocation_id", "backing_id"))
    ):
      fail("wrong live L2 allocation identity, generation or extent")
    required = {
      "desc_index": i,
      "binding_id": i + 1,
      "binding_generation": generation,
      "binding_bytes": size,
      "binding_offset": 0,
      "bytes": size,
      "dir_in": read,
      "readable": read,
      "writable": 1 - read,
    }
    if any(uint(desc, k) != v for k, v in required.items()):
      fail("L2 descriptor differs from sealed direction, extent or live generation")
    frame_offset = uint(desc, "frame_offset")
    if "frame_envelope" in kernel:
      if regions[view["actual_view"]]["offset"] != frame_offset:
        fail("Frame offset differs from sealed CU envelope")
    elif "launch_descriptors" in kernel:
      move = kernel["launch_descriptors"][i]
      if move["frame_offset"] != frame_offset or move["handle"] != view["handle"]:
        fail("Frame offset or handle differs from sealed legacy launch")
    t.allocations.append(handle["allocation_id"])
    t.bindings.append(perf.Binding(t.owner, i + 1, generation, handle["backing_id"]))


def _admissions(
  tasks: list[_Task],
  journal: dict[str, Any],
  messages: dict[str, list[dict[str, Any]]],
  packages: Mapping[str, LoadedPackage],
  installs: dict[perf.Program, perf.Install],
  ready_seq: dict[perf.Program, int],
  limits: BoundaryLimits,
  provider_kind: str,
) -> None:
  tickets, routes = journal["tickets"], journal["routes"]
  if len(routes) != len(tasks):
    raise CaptureError("INCOMPLETE", "missing or extra Grid registration")
  previous_edge = previous_cycle = 0
  for seq, route in enumerate(routes):
    edge = uint(route, "enqueue_edge", 32)
    cycle = uint(route, "group_cycle")
    if (
      uint(route, "route_seq") != seq
      or not 0 < edge <= journal["last_edge"]
      or edge < previous_edge
      or cycle < previous_cycle
      or (seq and (cycle == previous_cycle) != (edge == previous_edge))
    ):
      fail("misordered Grid Route registration")
    previous_edge, previous_cycle = edge, cycle
  if len(tickets) > limits.max_tickets:
    raise CaptureError("INCOMPLETE", f"boundary ticket overflow ({len(tickets)} > {limits.max_tickets})")
  by_id = {t.wave.wave_id: t for t in tasks}
  if len(by_id) != len(tasks):
    raise CaptureError("input_error", "duplicate workload wave")
  stages: dict[int, dict[str, list[dict[str, Any]]]] = defaultdict(lambda: defaultdict(list))
  for name in (
    "TASK_PLAN",
    "TASK_COMMIT",
    "TASK_BIND_DESC",
    "TASK_BIND",
    "TASK_COMMIT_FINAL",
    "TICKET_ROLLBACK",
    "ACK",
  ):
    for row in messages[name]:
      f = row["fields"]
      key = name if name != "ACK" else f"ACK:{f['ack_for_message_type']}"
      stages[f["txn_id"]][key].append(row)
  retirement = ("RETIRE_READY", "RETIRE", "TASK_COMPLETION")
  if any(len(messages[name]) != len(tasks) for name in retirement):
    raise CaptureError("INCOMPLETE", "missing or extra retirement owner")
  enrolled: dict[perf.Owner, int] = {}
  live: list[tuple[_Task, dict[str, Any], int]] = []
  completion = {p: i + 1 for i, p in enumerate(sorted(installs, key=lambda p: installs[p].start))}
  for ticket in tickets:
    txn = uint(ticket, "txn_id")
    if txn not in stages:
      raise CaptureError("INCOMPLETE", "ticket missing corresponding control transaction")
    stage = stages.pop(txn)
    ordinal = uint(ticket["task_key"], "dispatch_ordinal")
    if ordinal >= len(tasks):
      raise CaptureError("input_error", "ticket names unregistered task")
    t = tasks[ordinal]
    task_key = TaskKey(*t.owner.task_key).to_wire_fields()
    context = {"ctx_slot": t.owner.ctx_slot, "ctx_generation": t.owner.ctx_generation}
    if canonical(ticket["task_key"]) != canonical(task_key):
      fail("queued owner differs from W1 TaskKey")
    for records in stage.values():
      for row in records:
        f = row["fields"]
        if "dispatch_ordinal" in f and any(f[k] != v for k, v in task_key.items()):
          fail("control transaction changed TaskKey")
        if "ctx_slot" in f and any(f[k] != v for k, v in context.items()):
          fail("control transaction changed owner generation")
    seq = uint(ticket, "route_seq")
    route = routes[seq]
    if (
      canonical(route["task_key"]) != canonical(task_key)
      or uint(route, "ctx_slot") != t.owner.ctx_slot
      or enrolled.setdefault(t.owner, seq) != seq
    ):
      fail("Grid registration and TASK_PLAN owner differ")
    enqueue = uint(ticket, "plan_enqueue_edge", 32)
    if enqueue < route["enqueue_edge"] or (t.plan_edges and enqueue < t.plan_edges[-1]):
      fail("TASK_PLAN predates Grid registration or a prior attempt")
    t.plan_edges.append(enqueue)
    plan = _one(stage.pop("TASK_PLAN", []), "TASK_PLAN")
    plan_ack = _one(stage.pop("ACK:TASK_PLAN", []), "PLAN ACK")
    if not 0 < enqueue < plan["edge"] <= plan_ack["edge"] or uint(ticket, "plan_seq") != plan["seq"]:
      fail("wrong TASK_PLAN enqueue or receipt order")
    if plan_ack["fields"]["outcome"] == "WAIT" and not stage and "acquire_edge" not in ticket:
      continue
    if plan_ack["fields"]["outcome"] != "ACCEPTED":
      fail("unaccepted TASK_PLAN")
    commit = _one(stage.pop("TASK_COMMIT", []), "TASK_COMMIT")
    hold = _one(stage.pop("ACK:TASK_COMMIT", []), "COMMIT ACK")
    if not plan_ack["edge"] < commit["edge"] <= hold["edge"]:
      fail("wrong TASK_COMMIT order")
    if hold["fields"]["outcome"] in ("STALE", "WAIT"):
      rollback = _one(stage.pop("TICKET_ROLLBACK", []), "TICKET_ROLLBACK")
      proof = _one(stage.pop("ACK:TICKET_ROLLBACK", []), "COMPENSATED")
      if (
        stage
        or "acquire_edge" in ticket
        or proof["fields"]["outcome"] != "COMPENSATED"
        or not hold["edge"] < rollback["edge"] <= proof["edge"]
      ):
        fail("uncompensated admission retry")
      continue
    if hold["fields"]["outcome"] != "HOLD_READY":
      fail("admission never received HOLD_READY")
    descs = stage.pop("TASK_BIND_DESC", [])
    bind = _one(stage.pop("TASK_BIND", []), "TASK_BIND")
    bound = _one(stage.pop("ACK:TASK_BIND", []), "BIND ACK")
    final = _one(stage.pop("TASK_COMMIT_FINAL", []), "TASK_COMMIT_FINAL")
    accepted = _one(stage.pop("ACK:TASK_COMMIT_FINAL", []), "FINAL ACK")
    p = t.program
    install = installs[p]
    if stage or bound["fields"]["outcome"] != "ACCEPTED" or accepted["fields"]["outcome"] != "ACCEPTED":
      fail("extra admission stage or rejected BIND/FINAL")
    if (
      not descs
      or not hold["edge"] < descs[0]["edge"] <= descs[-1]["edge"] < bind["edge"] <= bound["edge"]
      or not bound["edge"] <= uint(ticket, "acquire_edge", 32) < final["edge"] <= accepted["edge"]
      or not install.ready < final["edge"]
      or uint(ticket, "accepted_edge", 32) != accepted["edge"]
    ):
      fail("misordered BIND, PROGRAM acquisition or FINAL")
    expected = [dict(d, txn_id=txn, **context) for d in t.views]
    if canonical([r["fields"] for r in descs]) != canonical(expected):
      fail("accepted TASK_BIND_DESC differs from observed admission")
    if bind["fields"] != dict(_identity(p), txn_id=txn, **context, desc_count=len(descs)):
      raise CaptureError("input_error", "TASK_BIND program, epoch or owner differs from Loader")
    if (
      uint(ticket, "slot") != p.slot
      or uint(ticket, "epoch") != p.epoch
      or uint(ticket, "program_id") != p.program_id
      or uint(ticket, "version") != p.version
      or ticket["package_hash"] != p.package_hash.hex()
      or uint(ticket, "completion_id") != completion[p]
      or uint(ticket, "ready_seq") != ready_seq[p]
      or uint(ticket, "local_handle") != install.local_handle
    ):
      raise CaptureError("input_error", "stale PROGRAM reference, epoch, READY sequence or local handle")
    resources = [
      r
      for r in messages["RESOURCE_UPDATE"]
      if commit["edge"] <= r["edge"]
      and r["fields"]["arena_alloc_gen"] == t.frame
      and all(r["fields"][k] == v for k, v in context.items())
      and not r["fields"]["tile_id"]
    ]
    if not resources or not t.frame:
      raise CaptureError("INCOMPLETE", "missing committed Frame generation")
    tail = accepted["edge"]
    for name in retirement:
      r = _one([r for r in messages[name] if r["fields"]["dispatch_ordinal"] == ordinal], name)
      if r["edge"] <= tail:
        fail("out-of-order retirement on control link")
      tail = r["edge"]
      f = r["fields"]
      if any(f[k] != v for k, v in task_key.items()) or (
        name != "TASK_COMPLETION" and any(f[k] != v for k, v in context.items())
      ):
        fail("retirement changed Task owner")
      if name == "RETIRE" and (f["arena_alloc_gen"] != t.frame or f["tile_id"]):
        fail("retirement changed Frame generation")
      if name == "TASK_COMPLETION" and (f["status"] != "DONE" or f["first_fault_ref"]):
        fail("unsuccessful Task terminal")
    t.done = tail
    t.final = final["edge"]
    source = by_id[t.wave.input_from] if t.wave.input_from is not None else None
    _bindings(t, ticket, packages[t.wave.slot], source, provider_kind)
    live.append((t, ticket, commit["edge"]))
  owners = {t.owner for t, _, _ in live}
  if (
    stages
    or len(live) != len(tasks)
    or len(owners) != len(tasks)
    or len(set(enrolled.values())) != len(tasks)
  ):
    raise CaptureError("INCOMPLETE", "unmatched, missing or duplicate admission")
  starters: set[perf.Program] = set()
  for t, ticket, edge in sorted(live, key=lambda item: item[1]["acquire_edge"]):
    p = t.program
    if ticket["pending"] is True and ticket["acquire_handle"] is None:
      kind = "shared" if p in starters else "install"
      starters.add(p)
    elif ticket["pending"] is False and uint(ticket, "acquire_handle") == installs[p].local_handle:
      kind = "hit"
    else:
      fail("PROGRAM acquire handle does not match live residency")
    t.admission = perf.Admission(
      t.owner,
      p,
      routes[enrolled[t.owner]]["enqueue_edge"],
      edge,
      ticket["acquire_edge"],
      kind,
      ticket["local_handle"],
    )
  for t in tasks:
    for dep in t.wave.dependencies:
      if by_id[dep].done > t.admission.queued:
        fail("scheduled dependency not complete before enqueue")


def _transfers(
  tasks: list[_Task], messages: dict[str, list[dict[str, Any]]], queue: list[dict[str, Any]]
) -> list[dict[str, Any]]:
  by_context = {(t.owner.ctx_slot, t.owner.ctx_generation): t for t in tasks}
  by_wave = {t.wave.wave_id: t for t in tasks}
  segments: dict[perf.Binding, list[tuple[int, bytes, int]]] = defaultdict(list)
  responses: dict[tuple[int, int], tuple[int, dict[str, Any]]] = {}
  terminals: dict[tuple[int, int], dict[str, Any]] = {}
  if len(queue) != len(messages["MEM_RSP"]):
    raise CaptureError("INCOMPLETE", "missing queued or accepted MEM_RSP")
  for queued, rsp in zip(queue, messages["MEM_RSP"], strict=True):
    qedge = uint(queued, "edge", 32)
    f = rsp["fields"]
    if queued["header"] != wire.pack("MEM_RSP", f, rsp["seq"]).hex() or not 0 < qedge < rsp["edge"]:
      fail("MEM_RSP transaction differs from actual queued service reply")
    key = f["txn_id"], f["slice_id"]
    if key in responses:
      fail("duplicate MEM_RSP transaction/slice")
    responses[key] = (qedge, rsp)
  for terminal in messages["TERMINAL_ACK"]:
    f = terminal["fields"]
    key = f["txn_id"], f["slice_id"]
    if key in terminals or f["final_state"] != "COMPLETED":
      fail("duplicate or unsuccessful memory terminal")
    terminals[key] = terminal
  for req in messages["MEM_REQ"]:
    f = req["fields"]
    key = f["txn_id"], f["slice_id"]
    t = by_context.get((f["ctx_slot"], f["ctx_generation"]))
    if (
      t is None
      or f["tile_id"]
      or f["arena_alloc_gen"] != t.frame
      or f["scope_epoch"] != L2_SCOPE_EPOCH
      or not 1 <= f["binding_id"] <= len(t.bindings)
    ):
      fail("MEM_REQ has no matching Tile, owner, Frame, scope or binding")
    binding = t.bindings[f["binding_id"] - 1]
    write = binding == t.bindings[-1]
    size, offset = f["length"], f["binding_offset"]
    if (
      f["mem_op"] != int(write)
      or f["binding_generation"] != binding.generation
      or not 0 < size <= MEMORY_BLOB_MAX_BYTES
      or f["slice_count"] != 1
      or f["slice_id"]
    ):
      fail("wrong L2 generation, direction, line or native slice")
    if key not in responses or key not in terminals:
      raise CaptureError("INCOMPLETE", "missing MEM_RSP or terminal for request transaction/slice")
    qedge, rsp = responses.pop(key)
    term = terminals.pop(key)
    reply = rsp["fields"]
    if (
      not t.final < req["edge"] <= _end(req) <= qedge < rsp["edge"] <= _end(rsp) <= term["edge"] <= t.done
      or reply["binding_generation"] != binding.generation
      or reply["status"] != STATUS_OK
      or reply["visibility"] != (VIS_L2 if write else VIS_NONE)
      or term["fields"]["slice_count"] != f["slice_count"]
    ):
      fail("invalid request/ACK order, visibility, generation or terminal")
    if (rsp if write else req).get("body"):
      fail("unexpected data on L2 read request or write ACK")
    blob = _payload(req if write else rsp, size)
    segments[binding].append((offset, blob, req["edge"]))
    if write:
      t.writes.append(perf.Ack(binding, *key, offset, size, rsp["edge"]))
      t.write_bytes += size
    else:
      t.read_bytes += size
  if responses or terminals:
    fail("unmatched MEM_RSP or TERMINAL_ACK")

  seen: set[str] = set()
  allocations: set[str] = set()
  consumers = {t.wave.input_from for t in tasks if t.wave.input_from is not None}
  intermediate: list[dict[str, Any]] = []
  actual: dict[perf.Binding, bytes] = {}
  for t in tasks:
    starts: list[int] = []
    for i, binding in enumerate(t.bindings):
      read = i < len(t.inputs)
      expected = t.inputs[i] if read else t.wave.case.outputs["Y"]
      cursor = 0
      pieces = sorted(segments[binding])
      for offset, data, edge in pieces:
        if offset < cursor or offset + len(data) > len(expected):
          fail("duplicate or out-of-range L2 bytes")
        if offset != cursor:
          raise CaptureError("INCOMPLETE", "gap in required L2 extent")
        cursor += len(data)
        if read:
          starts.append(edge)
      if cursor != len(expected):
        raise CaptureError("INCOMPLETE", "missing L2 request/ACK byte coverage")
      blob = b"".join(data for _, data, _ in pieces)
      if blob != expected:
        fail(f"{t.wave.wave_id}: accepted L2 payload differs from workload bytes")
      if read and t.wave.input_from is not None:
        source = by_wave[t.wave.input_from]
        producer = source.bindings[-1]
        if (
          producer.backing_id != binding.backing_id
          or producer.generation != binding.generation
          or source.allocations[-1] != t.allocations[i]
          or actual.get(producer) != blob
          or not source.writes
        ):
          fail("borrowed C: consumer did not read its producer's actual L2 backing and bytes")
        ack = max(a.edge for a in source.writes)
        ready = _one(
          [
            r
            for r in messages["PHASE_SIGNAL"]
            if r["fields"]["direction"] == "output_ready"
            and r["fields"]["dispatch_ordinal"] == source.owner.task_key[2]
          ],
          "producer C output_ready",
        )
        producer_key = TaskKey(*source.owner.task_key).to_wire_fields()
        if (
          any(ready["fields"][k] != v for k, v in producer_key.items())
          or not ack <= ready["edge"] <= t.admission.queued
        ):
          fail("C dependency missing producer publication after write ACK")
        if ack >= min(starts):
          fail("C read before complete producer write ACK coverage")
        if not t.wave.warmup:
          intermediate.append(
            {
              "output_ready_edge": ready["edge"],
              "read_bytes": t.read_bytes,
              "write_bytes": source.write_bytes,
              "producer": source.wave.wave_id,
              "consumer": t.wave.wave_id,
              "backing_id": binding.backing_id,
              "bytes": len(blob),
              "write_ack_edge": ack,
              "first_read_edge": min(starts),
              "sha256": hashlib.sha256(blob).hexdigest(),
            }
          )
      elif binding.backing_id in seen or t.allocations[i] in allocations:
        fail("undeclared L2 backing alias")
      seen.add(binding.backing_id)
      allocations.add(t.allocations[i])
      if not read and t.wave.wave_id in consumers:
        actual[binding] = blob
    t.first_read = min(starts)
  return intermediate


def _span(first: int, last: int) -> dict[str, int]:
  return {"first_edge": first, "last_edge": last, "edges": last - first + 1}


def _derive(
  tasks: list[_Task],
  installs: dict[perf.Program, perf.Install],
  temperature: str,
  exclusions: tuple[int, int] | None,
) -> tuple[perf.Windows, dict[int, tuple[_Task, int]]]:
  outputs: list[perf.Output] = []
  starts: list[perf.BlockStart] = []
  block_owner: dict[int, tuple[_Task, int]] = {}
  consumed = {t.wave.input_from for t in tasks if t.wave.input_from is not None}
  for t in tasks:
    case = t.wave.case
    blocks = case.per_block_y or (case.outputs["Y"],)
    if len(blocks) != case.blocks or b"".join(blocks) != case.outputs["Y"]:
      raise CaptureError("input_error", "workload block partition differs from signed output")
    if case.blocks <= 0 or case.useful_macs % case.blocks != 0:
      raise CaptureError("input_error", "workload block MAC partition is not exact")
    macs_per_block = case.useful_macs // case.blocks
    offset = 0
    for block in blocks:
      ordinal = len(outputs)
      final = t.wave.wave_id not in consumed
      outputs.append(perf.Output(ordinal, t.bindings[-1], offset, len(block), final))
      block_owner[ordinal] = (t, macs_per_block)
      if final and exclusions is not None:
        starts.append(perf.BlockStart(ordinal, t.owner, t.first_read))
      offset += len(block)
  windows = perf.derive_windows(
    temperature,
    tuple((t.owner, t.program) for t in tasks),
    tuple(outputs),
    tuple(t.admission for t in tasks),
    tuple(installs.values()),
    tuple(a for t in tasks for a in t.writes),
    perf.Steady(*exclusions, tuple(starts)) if exclusions is not None else None,
  )
  return windows, block_owner


def _format_steady_window(
  scope: perf.Windows, block_owner: Mapping[int, tuple[perf.Admission, int]]
) -> dict[str, Any] | None:
  if scope.steady is None:
    return None
  interior = scope.interior
  completion_order = sorted(interior, key=lambda b: scope.blocks[b].last)
  earliest = min(block_owner[b][0].edge for b in interior)
  return {
    **_span(scope.steady.first, scope.steady.last),
    "admission_through_ack": _span(earliest, scope.steady.last),
    "interior_blocks": len(interior),
    "block_ids": list(interior),
    "completion_order": completion_order,
    "intervals": [scope.blocks[b].last - scope.blocks[a].last for a, b in pairwise(completion_order)],
    "blocks": [{"id": i, **_span(block.first, block.last)} for i, block in scope.blocks.items()],
    "useful_macs": sum(block_owner[i][1] for i in interior),
  }


def _report(
  tasks: list[_Task],
  installs: dict[perf.Program, perf.Install],
  intermediate: list[dict[str, Any]],
  temperature: str,
  exclusions: tuple[int, int] | None,
) -> dict[str, Any]:
  measured = [t for t in tasks if not t.wave.warmup]
  priming = [t for t in tasks if t.wave.warmup]
  if not measured or bool(priming) != (temperature == "warm") or temperature not in ("cold", "warm"):
    raise CaptureError("input_error", "temperature requires explicit same-session priming for warm only")
  if priming:
    if tasks[: len(priming)] != priming or max(t.done for t in priming) > min(
      t.admission.queued for t in measured
    ):
      fail("warmup not complete before measured workload enqueue")
    full, _ = _derive(tasks, installs, "cold", None)
    scope, block_owner = _derive(measured, installs, "warm", exclusions)
  else:
    full, block_owner = _derive(measured, installs, "cold", exclusions)
    scope = full
  windows = []
  measured_queue_edges: list[int] = []
  for t in tasks:
    span = full.tasks[t.owner]
    p = t.program
    install = installs[p]
    q_edges = full.queue[t.owner]
    if not t.wave.warmup:
      measured_queue_edges.append(q_edges)
    windows.append(
      {
        "wave_id": t.wave.wave_id,
        "ctx_slot": t.owner.ctx_slot,
        "ctx_generation": t.owner.ctx_generation,
        "warmup": t.wave.warmup,
        "admission_edge": span.first,
        "final_l2_ack_edge": span.last,
        "edges": span.edges,
        "enqueue_edge": t.admission.queued,
        "queue_edges": q_edges,
        "final_edge": t.final,
        "done_edge": t.done,
        "plan_enqueue_edge": t.plan_edges[0],
        "plan_attempt_edges": t.plan_edges,
        "route_to_plan_edges": t.plan_edges[0] - t.admission.queued,
        "blocks": t.wave.case.blocks,
        "useful_macs": t.wave.case.useful_macs,
        "l2_read_bytes": t.read_bytes,
        "l2_write_bytes": t.write_bytes,
        "program": {
          "program_id": p.program_id,
          "version": p.version,
          "package_hash": p.package_hash.hex(),
          "slot": p.slot,
          "epoch": p.epoch,
          "local_handle": install.local_handle,
          "kind": t.admission.kind,
          "acquire_edge": t.admission.acquire,
          "install_edge": install.start,
          "ready_edge": install.ready,
        },
      }
    )
  steady = _format_steady_window(
    scope, {b: (task.admission, macs) for b, (task, macs) in block_owner.items()}
  )
  reads = sum(t.read_bytes for t in measured)
  writes = sum(t.write_bytes for t in measured)
  return {
    "admission_edge": scope.batch.first,
    "final_l2_ack_edge": scope.batch.last,
    "task_window_edges": scope.batch.edges,
    "enqueue_through_ack": scope.batch.last - min(t.admission.queued for t in measured) + 1,
    "measured_queue_edges": measured_queue_edges,
    "total_l2_bytes": reads + writes,
    "l2_read_bytes": reads,
    "l2_write_bytes": writes,
    "total_tasks": len(measured),
    "wave_windows": windows,
    "steady_window": steady,
    "intermediate_transfers": intermediate,
    "intermediate_l2_bytes": sum(row["read_bytes"] + row["write_bytes"] for row in intermediate),
  }


def _wire_cohort_summary(messages: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
  """Compact wire summary of PROGRAM_READY, TASK_COMMIT_FINAL, and PHASE_SIGNAL edges."""
  return {
    "program_ready": [
      {
        "edge": r["edge"],
        "seq": r["seq"],
        "program_id": r["fields"]["program_id"],
        "program_epoch": r["fields"]["program_epoch"],
      }
      for r in messages["PROGRAM_READY"]
    ],
    "task_commit_final": [
      {
        "edge": r["edge"],
        "seq": r["seq"],
        "ctx_slot": r["fields"]["ctx_slot"],
        "ctx_generation": r["fields"]["ctx_generation"],
        "dispatch_ordinal": r["fields"]["dispatch_ordinal"],
        "task_key": {k: r["fields"][k] for k in TaskKey.__dataclass_fields__},
      }
      for r in messages["TASK_COMMIT_FINAL"]
    ],
    "phase_signal": [
      {
        "edge": r["edge"],
        "seq": r["seq"],
        "direction": r["fields"]["direction"],
        "dispatch_ordinal": r["fields"]["dispatch_ordinal"],
        "task_key": {k: r["fields"][k] for k in TaskKey.__dataclass_fields__},
      }
      for r in messages["PHASE_SIGNAL"]
    ],
  }


def grade_v4_boundary(
  normal: Path,
  passive: Path,
  *,
  waves: Sequence[WaveSpec],
  packages: Mapping[str, LoadedPackage],
  workload: str,
  temperature: str,
  expected_program_epoch: int = 0,
  limits: BoundaryLimits | None = None,
  provider_kind: str = "cu_v4_n4",
  steady_exclusions: tuple[int, int] | None = None,
) -> dict[str, Any]:
  """Recover one comparable V4-26 workload window purely offline from actual P1 boundary logs."""
  bound = limits or BoundaryLimits()
  bound.validate()
  if not waves or {w.slot for w in waves} != set(packages):
    raise CaptureError("input_error", "workload must name exactly the selected Loader slots")
  if workload not in V4_WORKLOAD_FAMILIES:
    raise CaptureError("input_error", f"unknown V4-26 workload {workload!r}")
  if provider_kind not in PROVIDER_KINDS:
    raise CaptureError("input_error", f"unknown provider_kind {provider_kind!r}")
  if steady_exclusions is not None:
    measured = [w for w in waves if not w.warmup]
    total_blocks = sum(w.case.blocks for w in measured)
    if (
      workload not in ("dense_steady", "control_mfe_prefetch")
      or steady_exclusions not in ((4, 4), (8, 8))
      or (steady_exclusions == (4, 4) and total_blocks != 16)
      or (steady_exclusions == (8, 8) and total_blocks != 32)
      or any(w.case.blocks != 2 or w.case.useful_macs != 131_072 for w in measured)
      or len({b for w in measured for b in w.case.per_block_y}) != total_blocks
    ):
      raise CaptureError(
        "input_error", "steady window requires exact signed 16-block or 32-block partition"
      )
  try:
    journal, window, session = _pair(normal, passive, bound)
    messages = _messages(journal, bound)
    programs, installs, ready_seq = _programs(packages, messages, session, expected_program_epoch)
    tasks = _roster(waves, window, session, programs)
    _admissions(tasks, journal, messages, packages, installs, ready_seq, bound, provider_kind)
    intermediate = _transfers(tasks, messages, journal["reply_queue"])
    result = _report(tasks, installs, intermediate, temperature, steady_exclusions)
    result["program_bytes"] = (
      sum(r["fields"]["hbm_chunk_len"] for r in messages["PROGRAM_READ_RESP"])
      if temperature == "cold"
      else 0
    )
    result["boundary_beats"] = int(journal["beat_count"])
    result["boundary_tickets"] = len(journal["tickets"])
    result["wire_cohort"] = _wire_cohort_summary(messages)
    result["session"] = session
    return result
  except CaptureError:
    raise
  except ObservationError as exc:
    raise CaptureError(exc.code, exc.detail) from exc
  except (
    OSError,
    PackageError,
    ValueError,
    KeyError,
    TypeError,
    AttributeError,
    IndexError,
    wire.WireError,
  ) as exc:
    raise CaptureError("INCOMPLETE", f"missing or malformed boundary evidence: {exc}") from exc


# ---------------------------------------------------------------------------
# Shared Pure-Boundary Window Replayer (R30/P1: reuses cu_perf_windows_v2)
# ---------------------------------------------------------------------------


def _programs_from_boundary(
  messages: dict[str, list[dict[str, Any]]],
  session: str,
  *,
  expected_program_epoch: int | None,
  allow_multi_epoch: bool = False,
) -> tuple[
  dict[tuple[int, int, str, int], perf.Program], dict[perf.Program, perf.Install], dict[perf.Program, int]
]:
  if expected_program_epoch is not None and (
    type(expected_program_epoch) is not int or expected_program_epoch < 0
  ):
    raise CaptureError("input_error", f"invalid expected_program_epoch={expected_program_epoch!r}")
  names = (
    "PROGRAM_INSTALL",
    "PROGRAM_READ_REQ",
    "PROGRAM_READ_RESP",
    "PROGRAM_INSTALL_ACK",
    "PROGRAM_READY",
  )
  streams: dict[tuple[int, int, str, int], dict[str, list[dict[str, Any]]]] = defaultdict(
    lambda: defaultdict(list)
  )
  for name in names:
    for row in messages[name]:
      f = row["fields"]
      key = (int(f["program_id"]), int(f["version"]), str(f["package_hash"]), int(f["program_epoch"]))
      if expected_program_epoch is not None and key[3] != expected_program_epoch:
        raise CaptureError(
          "input_error", f"wrong PROGRAM epoch {key[3]} (expected {expected_program_epoch})"
        )
      streams[key][name].append(row)
  if not streams:
    raise CaptureError("INCOMPLETE", "missing PROGRAM_INSTALL/READY boundary messages")

  programs_by_key: dict[tuple[int, int, str, int], perf.Program] = {}
  installs: dict[perf.Program, perf.Install] = {}
  ready_seq: dict[perf.Program, int] = {}
  seen_id_ver: set[tuple[int, int]] = set()
  for key, stream in streams.items():
    pid, ver, pkg_hex, epoch = key
    if not allow_multi_epoch and (pid, ver) in seen_id_ver:
      fail("conflicting PROGRAM identity or epoch inside single session")
    seen_id_ver.add((pid, ver))
    start = _one(stream["PROGRAM_INSTALL"], "PROGRAM_INSTALL")
    ack = _one(stream["PROGRAM_INSTALL_ACK"], "PROGRAM_INSTALL_ACK")
    ready = _one(stream["PROGRAM_READY"], "PROGRAM_READY")
    local = uint(ack, "install_handle")
    if ready["fields"]["local_handle"] != local:
      fail("PROGRAM_READY local_handle differs from PROGRAM_INSTALL_ACK")
    requests, responses = stream["PROGRAM_READ_REQ"], stream["PROGRAM_READ_RESP"]
    installed_len = uint(ack["fields"], "installed_len")
    if (
      not installed_len
      or len(requests) != len(responses)
      or len(requests) != (installed_len + CHUNK_BYTES - 1) // CHUNK_BYTES
    ):
      raise CaptureError("INCOMPLETE", "missing PROGRAM request/response or text extent")
    tail = start["edge"]
    text = bytearray()
    for req, rsp in zip(requests, responses, strict=True):
      chunk_len = uint(rsp["fields"], "hbm_chunk_len")
      if not tail < req["edge"] < rsp["edge"] or not 0 < chunk_len <= CHUNK_BYTES:
        fail("PROGRAM chunk order or chunk length invalid")
      text.extend(_payload(rsp, chunk_len))
      tail = _end(rsp)
    if (
      len(text) != installed_len
      or hashlib.sha256(text).hexdigest() != ack["fields"]["measured_hash"]
      or not tail < ack["edge"] < ready["edge"]
    ):
      fail("PROGRAM measured image hash or INSTALL_ACK/READY order mismatch")
    prog = perf.Program(pid, ver, bytes.fromhex(pkg_hex), uint(start["fields"], "slot"), epoch)
    programs_by_key[key] = prog
    installs[prog] = perf.Install(session, prog, start["edge"], ready["edge"], local)
    ready_seq[prog] = ready["seq"]
  return programs_by_key, installs, ready_seq


def _replay_roster(
  waves: Sequence[WaveWindowSpec] | None, window: dict[str, Any], session: str
) -> list[_ReplayTask]:
  admissions = window.get("admissions")
  if not isinstance(admissions, list) or not admissions:
    raise CaptureError("INCOMPLETE", "missing window admissions")
  by_tk: dict[tuple[int, int, int, int, int], _ReplayTask] = {}
  seen_cg: set[tuple[int, int]] = set()
  if waves is not None:
    by_ordinal: dict[int, _ReplayTask] = {}
    for row in admissions:
      tile, ctx, generation, launch, root, ordinal, task_id, handle = owner_key(row["owner"])
      if tile or ordinal >= len(waves) or ordinal in by_ordinal or waves[ordinal].ctx != ctx:
        raise CaptureError("input_error", "wrong wave, Tile or Context owner")
      if (launch, root, task_id, handle) != (0, 0, 0, 0):
        raise CaptureError("input_error", "foreign root or logical TaskKey")
      if (ctx, generation) in seen_cg:
        fail("duplicate (ctx_slot, ctx_generation) in admissions")
      seen_cg.add((ctx, generation))
      wave = waves[ordinal]
      owner = perf.Owner(session, (launch, root, ordinal, task_id, handle), ctx, generation)
      by_ordinal[ordinal] = _ReplayTask(
        wave=wave,
        formal_wave=True,
        owner=owner,
        frame=uint(row, "frame_generation"),
        views=list(row["bindings"]),
      )
    if len(by_ordinal) != len(waves):
      raise CaptureError("INCOMPLETE", "missing wave admission owner")
    return [by_ordinal[i] for i in range(len(waves))]

  ordered: list[tuple[tuple[int, int, int, int, int], _ReplayTask]] = []
  for idx, row in enumerate(admissions):
    tile, ctx, generation, launch, root, ordinal, task_id, handle = owner_key(row["owner"])
    if tile:
      raise CaptureError("input_error", "non-zero Tile owner in oneTile boundary")
    tk = (launch, root, ordinal, task_id, handle)
    if tk in by_tk or (ctx, generation) in seen_cg:
      fail("duplicate TaskKey or (ctx_slot, ctx_generation) in admissions")
    seen_cg.add((ctx, generation))
    owner = perf.Owner(session, tk, ctx, generation)
    w_spec = WaveWindowSpec(wave_id=f"task_{idx}", ctx=ctx, slot="A")
    rt = _ReplayTask(
      wave=w_spec,
      formal_wave=False,
      owner=owner,
      frame=uint(row, "frame_generation"),
      views=list(row["bindings"]),
    )
    by_tk[tk] = rt
    ordered.append((tk, rt))
  ordered.sort(key=lambda item: item[0])
  return [rt for _, rt in ordered]


def _replay_bindings(t: _ReplayTask, ticket: dict[str, Any]) -> None:
  t_binds = ticket.get("bindings")
  if not isinstance(t_binds, list) or len(t_binds) != len(t.views) or not t.views:
    raise CaptureError("input_error", "ticket bindings differ from admission descriptors")
  for i, (desc, handle) in enumerate(zip(t.views, t_binds, strict=True)):
    read = uint(desc, "readable", 1)
    write = uint(desc, "writable", 1)
    dir_in = uint(desc, "dir_in", 1)
    size = uint(desc, "bytes")
    if (read == write) or (dir_in != read) or not size:
      fail("malformed L2 descriptor direction or byte extent")
    generation = uint(handle, "generation")
    if (
      uint(handle, "binding_id") != i + 1
      or uint(handle, "bytes") != size
      or not generation
      or any(type(handle[k]) is not str or not handle[k] for k in ("allocation_id", "backing_id"))
    ):
      fail("wrong live L2 allocation identity, generation or extent")
    required = {
      "desc_index": i,
      "binding_id": i + 1,
      "binding_generation": generation,
      "binding_bytes": size,
      "binding_offset": 0,
      "bytes": size,
      "dir_in": read,
      "readable": read,
      "writable": write,
    }
    if any(uint(desc, k) != v for k, v in required.items()):
      fail("L2 descriptor differs from live binding generation or extent")
    t.allocations.append(handle["allocation_id"])
    t.bindings.append(perf.Binding(t.owner, i + 1, generation, handle["backing_id"]))


def _tk_tuple(fields: dict[str, Any]) -> tuple[int, int, int, int, int]:
  return (
    uint(fields, "launch_generation"),
    uint(fields, "root_launch_generation"),
    uint(fields, "dispatch_ordinal"),
    uint(fields, "task_id"),
    uint(fields, "context_handle"),
  )


def _replay_admissions(
  tasks: list[_ReplayTask],
  journal: dict[str, Any],
  messages: dict[str, list[dict[str, Any]]],
  programs_by_key: Mapping[tuple[int, int, str, int], perf.Program],
  installs: dict[perf.Program, perf.Install],
  ready_seq: dict[perf.Program, int],
  limits: BoundaryLimits,
  *,
  allow_cancel_reset: bool,
) -> None:
  tickets, routes = journal["tickets"], journal["routes"]
  if len(routes) != len(tasks):
    raise CaptureError("INCOMPLETE", "missing or extra Grid registration")
  previous_edge = previous_cycle = 0
  for seq, route in enumerate(routes):
    edge = uint(route, "enqueue_edge", 32)
    cycle = uint(route, "group_cycle")
    if (
      uint(route, "route_seq") != seq
      or not 0 < edge <= journal["last_edge"]
      or edge < previous_edge
      or cycle < previous_cycle
      or (seq and (cycle == previous_cycle) != (edge == previous_edge))
    ):
      fail("misordered Grid Route registration")
    previous_edge, previous_cycle = edge, cycle
  if len(tickets) > limits.max_tickets:
    raise CaptureError("INCOMPLETE", f"boundary ticket overflow ({len(tickets)} > {limits.max_tickets})")
  by_tk = {t.owner.task_key: t for t in tasks}
  by_id = {t.wave.wave_id: t for t in tasks}
  if len(by_tk) != len(tasks) or len(by_id) != len(tasks):
    raise CaptureError("input_error", "duplicate workload task key or wave id")

  stages: dict[int, dict[str, list[dict[str, Any]]]] = defaultdict(lambda: defaultdict(list))
  for name in (
    "TASK_PLAN",
    "TASK_COMMIT",
    "TASK_BIND_DESC",
    "TASK_BIND",
    "TASK_COMMIT_FINAL",
    "TICKET_ROLLBACK",
    "ACK",
  ):
    for row in messages[name]:
      f = row["fields"]
      key = name if name != "ACK" else f"ACK:{f['ack_for_message_type']}"
      stages[f["txn_id"]][key].append(row)

  retirement = ("RETIRE_READY", "RETIRE", "TASK_COMPLETION")
  if not allow_cancel_reset and any(len(messages[name]) != len(tasks) for name in retirement):
    raise CaptureError("INCOMPLETE", "missing or extra retirement owner")
  if allow_cancel_reset and len(messages["TASK_COMPLETION"]) != len(tasks):
    raise CaptureError("INCOMPLETE", "missing or extra TASK_COMPLETION owner")

  enrolled: dict[perf.Owner, int] = {}
  live: list[tuple[_ReplayTask, dict[str, Any], int]] = []
  completion = {p: i + 1 for i, p in enumerate(sorted(installs, key=lambda p: installs[p].start))}
  for ticket in tickets:
    txn = uint(ticket, "txn_id")
    if txn not in stages:
      raise CaptureError("INCOMPLETE", "ticket missing corresponding control transaction")
    stage = stages.pop(txn)
    tk = _tk_tuple(ticket["task_key"])
    t = by_tk.get(tk)
    if t is None:
      raise CaptureError("input_error", "ticket names unregistered task")
    task_key = TaskKey(*t.owner.task_key).to_wire_fields()
    context = {"ctx_slot": t.owner.ctx_slot, "ctx_generation": t.owner.ctx_generation}
    if canonical(ticket["task_key"]) != canonical(task_key):
      fail("queued owner differs from W1 TaskKey")
    for records in stage.values():
      for row in records:
        f = row["fields"]
        if "dispatch_ordinal" in f and any(f[k] != v for k, v in task_key.items()):
          fail("control transaction changed TaskKey")
        if "ctx_slot" in f and any(f[k] != v for k, v in context.items()):
          fail("control transaction changed owner generation")
    seq = uint(ticket, "route_seq")
    if seq >= len(routes):
      fail("ticket route_seq out of range")
    route = routes[seq]
    if (
      canonical(route["task_key"]) != canonical(task_key)
      or uint(route, "ctx_slot") != t.owner.ctx_slot
      or enrolled.setdefault(t.owner, seq) != seq
    ):
      fail("Grid registration and TASK_PLAN owner differ")
    enqueue = uint(ticket, "plan_enqueue_edge", 32)
    if enqueue < route["enqueue_edge"] or (t.plan_edges and enqueue < t.plan_edges[-1]):
      fail("TASK_PLAN predates Grid registration or a prior attempt")
    t.plan_edges.append(enqueue)
    plan = _one(stage.pop("TASK_PLAN", []), "TASK_PLAN")
    plan_ack = _one(stage.pop("ACK:TASK_PLAN", []), "PLAN ACK")
    if not 0 < enqueue < plan["edge"] <= plan_ack["edge"] or uint(ticket, "plan_seq") != plan["seq"]:
      fail("wrong TASK_PLAN enqueue or receipt order")
    if plan_ack["fields"]["outcome"] == "WAIT" and not stage and "acquire_edge" not in ticket:
      continue
    if plan_ack["fields"]["outcome"] != "ACCEPTED":
      fail("unaccepted TASK_PLAN")
    commit = _one(stage.pop("TASK_COMMIT", []), "TASK_COMMIT")
    hold = _one(stage.pop("ACK:TASK_COMMIT", []), "COMMIT ACK")
    if not plan_ack["edge"] < commit["edge"] <= hold["edge"]:
      fail("wrong TASK_COMMIT order")
    if hold["fields"]["outcome"] in ("STALE", "WAIT"):
      rollback = _one(stage.pop("TICKET_ROLLBACK", []), "TICKET_ROLLBACK")
      proof = _one(stage.pop("ACK:TICKET_ROLLBACK", []), "COMPENSATED")
      if (
        stage
        or "acquire_edge" in ticket
        or proof["fields"]["outcome"] != "COMPENSATED"
        or not hold["edge"] < rollback["edge"] <= proof["edge"]
      ):
        fail("uncompensated admission retry")
      continue
    if hold["fields"]["outcome"] != "HOLD_READY":
      fail("admission never received HOLD_READY")
    descs = stage.pop("TASK_BIND_DESC", [])
    bind = _one(stage.pop("TASK_BIND", []), "TASK_BIND")
    bound = _one(stage.pop("ACK:TASK_BIND", []), "BIND ACK")
    final = _one(stage.pop("TASK_COMMIT_FINAL", []), "TASK_COMMIT_FINAL")
    accepted = _one(stage.pop("ACK:TASK_COMMIT_FINAL", []), "FINAL ACK")
    bf = bind["fields"]
    pkey = (int(bf["program_id"]), int(bf["version"]), str(bf["package_hash"]), int(bf["program_epoch"]))
    p = programs_by_key.get(pkey)
    if p is None:
      raise CaptureError("input_error", "TASK_BIND names unregistered PROGRAM install")
    install = installs[p]
    if stage or bound["fields"]["outcome"] != "ACCEPTED" or accepted["fields"]["outcome"] != "ACCEPTED":
      fail("extra admission stage or rejected BIND/FINAL")
    if (
      not descs
      or not hold["edge"] < descs[0]["edge"] <= descs[-1]["edge"] < bind["edge"] <= bound["edge"]
      or not bound["edge"] <= uint(ticket, "acquire_edge", 32) < final["edge"] <= accepted["edge"]
      or not install.ready < final["edge"]
      or uint(ticket, "accepted_edge", 32) != accepted["edge"]
    ):
      fail("misordered BIND, PROGRAM acquisition or FINAL")
    expected = [dict(d, txn_id=txn, **context) for d in t.views]
    if canonical([r["fields"] for r in descs]) != canonical(expected):
      fail("accepted TASK_BIND_DESC differs from observed admission")
    if bf != dict(_identity(p), txn_id=txn, **context, desc_count=len(descs)):
      raise CaptureError("input_error", "TASK_BIND program, epoch or owner differs from install")
    if (
      uint(ticket, "slot") != p.slot
      or uint(ticket, "epoch") != p.epoch
      or uint(ticket, "program_id") != p.program_id
      or uint(ticket, "version") != p.version
      or ticket["package_hash"] != p.package_hash.hex()
      or uint(ticket, "completion_id") != completion[p]
      or uint(ticket, "ready_seq") != ready_seq[p]
      or uint(ticket, "local_handle") != install.local_handle
    ):
      raise CaptureError("input_error", "stale PROGRAM reference, epoch, READY sequence or local handle")
    resources = [
      r
      for r in messages["RESOURCE_UPDATE"]
      if commit["edge"] <= r["edge"]
      and r["fields"]["arena_alloc_gen"] == t.frame
      and all(r["fields"][k] == v for k, v in context.items())
      and not r["fields"]["tile_id"]
    ]
    if not resources or not t.frame:
      raise CaptureError("INCOMPLETE", "missing committed Frame generation")

    comp = _one(
      [r for r in messages["TASK_COMPLETION"] if _tk_tuple(r["fields"]) == t.owner.task_key],
      "TASK_COMPLETION",
    )
    comp_status = str(comp["fields"]["status"])
    if not allow_cancel_reset:
      if comp_status != "DONE" or comp["fields"]["first_fault_ref"]:
        fail("unsuccessful Task terminal")
      rr = _one(
        [r for r in messages["RETIRE_READY"] if _tk_tuple(r["fields"]) == t.owner.task_key], "RETIRE_READY"
      )
      ret = _one([r for r in messages["RETIRE"] if _tk_tuple(r["fields"]) == t.owner.task_key], "RETIRE")
      if not accepted["edge"] < rr["edge"] < ret["edge"] < comp["edge"]:
        fail("out-of-order retirement on control link")
    else:
      if comp_status not in ("DONE", "RESET"):
        fail(f"unexpected Task completion status {comp_status!r}")
      if comp_status == "DONE" and comp["fields"]["first_fault_ref"]:
        fail("faulted DONE Task terminal")
      rr = _one(
        [
          r
          for r in messages["RETIRE_READY"]
          if _tk_tuple(r["fields"]) == t.owner.task_key and accepted["edge"] < r["edge"] < comp["edge"]
        ],
        "RETIRE_READY",
      )
      all_rets = [r for r in messages["RETIRE"] if _tk_tuple(r["fields"]) == t.owner.task_key]
      in_win_rets = [r for r in all_rets if rr["edge"] < r["edge"] < comp["edge"]]
      ret = _one(in_win_rets, "RETIRE")
      late_rets = [r for r in all_rets if r["edge"] > comp["edge"]]
      if len(in_win_rets) + len(late_rets) != len(all_rets):
        fail("out-of-order RETIRE before RETIRE_READY")
      if late_rets and comp_status != "RESET":
        fail("unexpected late-echo RETIRE on DONE task")
      t.late_echo_retire_edges = [int(r["edge"]) for r in late_rets]
    for r_row, r_name in ((rr, "RETIRE_READY"), (ret, "RETIRE")):
      f = r_row["fields"]
      if any(f[k] != v for k, v in context.items()):
        fail(f"{r_name} changed Task owner")
      if r_name == "RETIRE" and (f["arena_alloc_gen"] != t.frame or f["tile_id"]):
        fail("retirement changed Frame generation")

    if t.successful_txn_id >= 0:
      fail("duplicate successful admission ticket for owner")
    t.program = p
    t.route_seq = seq
    t.successful_txn_id = txn
    t.plan_edge = int(plan["edge"])
    t.final = int(final["edge"])
    t.accepted_edge = int(accepted["edge"])
    t.retire_ready_edge = int(rr["edge"])
    t.retire_edge = int(ret["edge"])
    t.done = int(comp["edge"])
    t.completion_status = comp_status
    _replay_bindings(t, ticket)
    live.append((t, ticket, int(commit["edge"])))

  owners = {t.owner for t, _, _ in live}
  if (
    stages
    or len(live) != len(tasks)
    or len(owners) != len(tasks)
    or len(set(enrolled.values())) != len(tasks)
  ):
    raise CaptureError("INCOMPLETE", "unmatched, missing or duplicate admission")
  starters: set[perf.Program] = set()
  for t, ticket, edge in sorted(live, key=lambda item: item[1]["acquire_edge"]):
    assert t.program is not None
    p = t.program
    if ticket["pending"] is True and ticket["acquire_handle"] is None:
      kind = "shared" if p in starters else "install"
      starters.add(p)
    elif ticket["pending"] is False and uint(ticket, "acquire_handle") == installs[p].local_handle:
      kind = "hit"
    else:
      fail("PROGRAM acquire handle does not match live residency")
    t.admission = perf.Admission(
      t.owner,
      p,
      routes[enrolled[t.owner]]["enqueue_edge"],
      edge,
      ticket["acquire_edge"],
      kind,
      ticket["local_handle"],
    )
  for t in tasks:
    assert t.admission is not None
    for dep in t.wave.dependencies:
      if by_id[dep].done > t.admission.queued:
        fail("scheduled dependency not complete before enqueue")


def _replay_transfers(
  tasks: list[_ReplayTask],
  messages: dict[str, list[dict[str, Any]]],
  queue: list[dict[str, Any]],
  msg_index_by_id: Mapping[int, int],
  *,
  allow_cancel_reset: bool,
) -> list[dict[str, Any]]:
  by_context = {(t.owner.ctx_slot, t.owner.ctx_generation): t for t in tasks}
  by_wave = {t.wave.wave_id: t for t in tasks}
  segments: dict[perf.Binding, list[tuple[int, bytes, int]]] = defaultdict(list)
  responses: dict[tuple[int, int], list[tuple[int, dict[str, Any], int]]] = defaultdict(list)
  terminals: dict[tuple[int, int], dict[str, Any]] = {}
  if len(queue) != len(messages["MEM_RSP"]):
    raise CaptureError("INCOMPLETE", "missing queued or accepted MEM_RSP")
  for queued, rsp in zip(queue, messages["MEM_RSP"], strict=True):
    qedge = uint(queued, "edge", 32)
    f = rsp["fields"]
    if queued["header"] != wire.pack("MEM_RSP", f, rsp["seq"]).hex() or not 0 < qedge < rsp["edge"]:
      fail("MEM_RSP transaction differs from actual queued service reply")
    key = (int(f["txn_id"]), int(f["slice_id"]))
    if not allow_cancel_reset and key in responses:
      fail("duplicate MEM_RSP transaction/slice")
    responses[key].append((qedge, rsp, msg_index_by_id[id(rsp)]))
  for terminal in messages["TERMINAL_ACK"]:
    f = terminal["fields"]
    key = (int(f["txn_id"]), int(f["slice_id"]))
    if key in terminals:
      fail("duplicate memory terminal")
    if not allow_cancel_reset and f["final_state"] != "COMPLETED":
      fail("unsuccessful memory terminal")
    if allow_cancel_reset and f["final_state"] not in ("COMPLETED", "ISOLATED"):
      fail(f"unexpected memory terminal state {f['final_state']!r}")
    terminals[key] = terminal

  cancelled_req_done: dict[tuple[int, int], int] = {}
  for req in messages["MEM_REQ"]:
    f = req["fields"]
    key = (int(f["txn_id"]), int(f["slice_id"]))
    t = by_context.get((int(f["ctx_slot"]), int(f["ctx_generation"])))
    if (
      t is None
      or f["tile_id"]
      or f["arena_alloc_gen"] != t.frame
      or f["scope_epoch"] != L2_SCOPE_EPOCH
      or not 1 <= f["binding_id"] <= len(t.bindings)
    ):
      fail("MEM_REQ has no matching Tile, owner, Frame, scope or binding")
    b_idx = int(f["binding_id"]) - 1
    binding = t.bindings[b_idx]
    write = uint(t.views[b_idx], "writable", 1) == 1
    size, offset = int(f["length"]), int(f["binding_offset"])
    if (
      f["mem_op"] != int(write)
      or f["binding_generation"] != binding.generation
      or not 0 < size <= MEMORY_BLOB_MAX_BYTES
      or f["slice_count"] != 1
      or f["slice_id"]
    ):
      fail("wrong L2 generation, direction, line or native slice")
    if key not in terminals:
      raise CaptureError("INCOMPLETE", "missing TERMINAL_ACK for request transaction/slice")
    term = terminals.pop(key)
    cand_rsps = responses.get(key)
    if not cand_rsps:
      raise CaptureError("INCOMPLETE", "missing MEM_RSP for request transaction/slice")
    qedge, rsp, rsp_msg_idx = cand_rsps.pop(0)
    if not cand_rsps:
      responses.pop(key, None)
    reply = rsp["fields"]
    if t.completion_status == "DONE":
      if term["fields"]["final_state"] != "COMPLETED":
        fail("DONE task has non-COMPLETED memory terminal")
      if (
        not t.final < req["edge"] <= _end(req) <= qedge < rsp["edge"] <= _end(rsp) <= term["edge"] <= t.done
        or reply["binding_generation"] != binding.generation
        or reply["status"] != STATUS_OK
        or reply["visibility"] != (VIS_L2 if write else VIS_NONE)
        or term["fields"]["slice_count"] != f["slice_count"]
      ):
        fail("invalid request/ACK order, visibility, generation or terminal")
      if (rsp if write else req).get("body"):
        fail("unexpected data on L2 read request or write ACK")
      blob = _payload(req if write else rsp, size)
      segments[binding].append((offset, blob, int(req["edge"])))
      if write:
        rsp_e = int(rsp["edge"])
        t.writes.append(perf.Ack(binding, *key, offset, size, rsp_e))
        if rsp_e >= t.final_l2_ack_edge_seen:
          t.final_l2_ack_edge_seen = rsp_e
          t.final_l2_ack_msg_index = rsp_msg_idx
        t.write_bytes += size
      else:
        t.read_bytes += size
    else:
      # Cancelled (RESET) task: record completion bound so late-echo MEM_RSP is verified post-RESET.
      cancelled_req_done[key] = t.done
      if not (
        t.final < req["edge"] <= _end(req) <= qedge < rsp["edge"] <= _end(rsp) <= term["edge"] <= t.done
      ):
        fail("invalid cancelled-task request/ACK order")

  if terminals:
    fail("unmatched TERMINAL_ACK")
  for key, leftover in list(responses.items()):
    if not allow_cancel_reset or key not in cancelled_req_done:
      fail("unmatched MEM_RSP")
    reset_done = cancelled_req_done[key]
    for _qedge, rsp, _idx in leftover:
      if int(rsp["edge"]) <= reset_done:
        fail("duplicate MEM_RSP inside active task window")

  # Match PHASE_SIGNAL(output_ready) strictly by full 5-tuple task_key
  out_ready_by_tk: dict[tuple[int, int, int, int, int], int] = {}
  for row in messages["PHASE_SIGNAL"]:
    f = row["fields"]
    if f["direction"] != "output_ready":
      continue
    tk = _tk_tuple(f)
    if tk in out_ready_by_tk:
      fail("duplicate output_ready PHASE_SIGNAL")
    out_ready_by_tk[tk] = int(row["edge"])

  seen: set[str] = set()
  allocations: set[str] = set()
  consumers = {t.wave.input_from for t in tasks if t.wave.input_from is not None}
  intermediate: list[dict[str, Any]] = []
  actual: dict[perf.Binding, bytes] = {}
  for t in tasks:
    if t.completion_status != "DONE":
      if t.owner.task_key in out_ready_by_tk:
        fail("cancelled RESET task emitted output_ready")
      continue
    assert t.admission is not None
    if t.owner.task_key in out_ready_by_tk:
      t.output_ready_edge = out_ready_by_tk[t.owner.task_key]
    starts: list[int] = []
    for i, binding in enumerate(t.bindings):
      read = uint(t.views[i], "readable", 1) == 1
      expected_len = uint(t.views[i], "bytes")
      cursor = 0
      pieces = sorted(segments[binding])
      for offset, data, edge in pieces:
        if offset < cursor or offset + len(data) > expected_len:
          fail("duplicate or out-of-range L2 bytes")
        if offset != cursor:
          raise CaptureError("INCOMPLETE", "gap in required L2 extent")
        cursor += len(data)
        if read:
          starts.append(edge)
      if cursor != expected_len:
        raise CaptureError("INCOMPLETE", "missing L2 request/ACK byte coverage")
      blob = b"".join(data for _, data, _ in pieces)
      if read and t.wave.input_from is not None:
        source = by_wave[t.wave.input_from]
        producer = source.bindings[-1]
        if (
          producer.backing_id != binding.backing_id
          or producer.generation != binding.generation
          or source.allocations[-1] != t.allocations[i]
          or actual.get(producer) != blob
          or not source.writes
        ):
          fail("borrowed C: consumer did not read its producer's actual L2 backing and bytes")
        ack = max(a.edge for a in source.writes)
        ready_edge = out_ready_by_tk.get(source.owner.task_key)
        if ready_edge is None:
          raise CaptureError("INCOMPLETE", "missing producer C output_ready")
        if not ack <= ready_edge <= t.admission.queued:
          fail("C dependency missing producer publication after write ACK")
        if ack >= min(starts):
          fail("C read before complete producer write ACK coverage")
        if not t.wave.warmup:
          intermediate.append(
            {
              "output_ready_edge": ready_edge,
              "read_bytes": t.read_bytes,
              "write_bytes": source.write_bytes,
              "producer": source.wave.wave_id,
              "consumer": t.wave.wave_id,
              "backing_id": binding.backing_id,
              "bytes": len(blob),
              "write_ack_edge": ack,
              "first_read_edge": min(starts),
              "sha256": hashlib.sha256(blob).hexdigest(),
            }
          )
      elif binding.backing_id in seen or t.allocations[i] in allocations:
        fail("undeclared L2 backing alias")
      seen.add(binding.backing_id)
      allocations.add(t.allocations[i])
      if not read and t.wave.wave_id in consumers:
        actual[binding] = blob
    t.first_read = min(starts) if starts else None
  return intermediate


def _derive_replay(
  tasks: list[_ReplayTask],
  installs: dict[perf.Program, perf.Install],
  temperature: str,
  exclusions: tuple[int, int] | None,
) -> tuple[perf.Windows, dict[int, tuple[perf.Admission, int]]]:
  outputs: list[perf.Output] = []
  starts: list[perf.BlockStart] = []
  block_owner: dict[int, tuple[perf.Admission, int]] = {}
  consumed = {t.wave.input_from for t in tasks if t.wave.input_from is not None}
  for t in tasks:
    assert t.admission is not None
    w_indices = [i for i, d in enumerate(t.views) if uint(d, "writable", 1) == 1]
    if not w_indices:
      raise CaptureError("input_error", "completed task has no writable output binding")
    final = t.wave.wave_id not in consumed
    if len(w_indices) == 1 and t.wave.blocks > 1:
      bi = w_indices[0]
      total_bytes = uint(t.views[bi], "bytes")
      if t.wave.block_sizes is not None:
        sizes = t.wave.block_sizes
        if len(sizes) != t.wave.blocks or sum(sizes) != total_bytes:
          raise CaptureError("input_error", "workload block partition differs from output binding bytes")
      else:
        if total_bytes % t.wave.blocks != 0:
          raise CaptureError("input_error", "output binding bytes not evenly divisible by block count")
        sizes = (total_bytes // t.wave.blocks,) * t.wave.blocks
      if t.wave.useful_macs % t.wave.blocks != 0:
        raise CaptureError("input_error", "workload block MAC partition is not exact")
      macs_per_block = t.wave.useful_macs // t.wave.blocks
      offset = 0
      for b_size in sizes:
        ordinal = len(outputs)
        outputs.append(perf.Output(ordinal, t.bindings[bi], offset, b_size, final))
        block_owner[ordinal] = (t.admission, macs_per_block)
        if final and exclusions is not None:
          if t.first_read is None:
            raise CaptureError("INCOMPLETE", "missing first_read edge for steady interior block")
          starts.append(perf.BlockStart(ordinal, t.owner, t.first_read))
        offset += b_size
    else:
      for bi in w_indices:
        b_size = uint(t.views[bi], "bytes")
        ordinal = len(outputs)
        outputs.append(perf.Output(ordinal, t.bindings[bi], 0, b_size, final))
        block_owner[ordinal] = (t.admission, t.wave.useful_macs if len(w_indices) == 1 else 0)
        if final and exclusions is not None:
          if t.first_read is None:
            raise CaptureError("INCOMPLETE", "missing first_read edge for steady interior block")
          starts.append(perf.BlockStart(ordinal, t.owner, t.first_read))
  used_progs = {t.program for t in tasks if t.program is not None}
  active_installs = tuple(installs[p] for p in used_progs)
  windows = perf.derive_windows(
    temperature,
    tuple((t.owner, t.program) for t in tasks if t.program is not None),
    tuple(outputs),
    tuple(t.admission for t in tasks if t.admission is not None),
    active_installs,
    tuple(a for t in tasks for a in t.writes),
    perf.Steady(*exclusions, tuple(starts)) if exclusions is not None else None,
  )
  return windows, block_owner


def replay_v4_boundary_windows(
  passive: Path,
  *,
  normal: Path | None = None,
  waves: Sequence[WaveWindowSpec] | None = None,
  workload: str | None = None,
  temperature: str = "cold",
  expected_program_epoch: int | None = None,
  limits: BoundaryLimits | None = None,
  steady_exclusions: tuple[int, int] | None = None,
  allow_cancel_reset: bool = False,
) -> dict[str, Any]:
  """Shared pure-boundary window replayer backed directly by `cu_perf_windows_v2.derive_windows()`.

  Validates formal `boundary.json` (`routes`, successful `tickets`, `PROGRAM_*`, `reply_queue`,
  `MEM_REQ`/`MEM_RSP`/`TERMINAL_ACK`, `RETIRE_READY`/`RETIRE`/`TASK_COMPLETION`, `PHASE_SIGNAL`)
  and derives measured main, warm-prime excluded, queue, and steady windows strictly from contract
  primitives without filename guessing, `RETIRE`-as-ACK fallback, or summary trust.
  """
  bound = limits or BoundaryLimits()
  bound.validate()
  if temperature not in ("cold", "warm"):
    raise CaptureError("input_error", f"invalid temperature {temperature!r}")
  if workload is not None and workload not in V4_WORKLOAD_FAMILIES:
    raise CaptureError("input_error", f"unknown V4-26 workload {workload!r}")
  if steady_exclusions is not None:
    if waves is None:
      raise CaptureError("input_error", "steady window requires formal wave roster")
    measured_w = [w for w in waves if not w.warmup]
    total_blocks = sum(w.blocks for w in measured_w)
    if (
      workload not in ("dense_steady", "control_mfe_prefetch")
      or steady_exclusions not in ((4, 4), (8, 8))
      or (steady_exclusions == (4, 4) and total_blocks != 16)
      or (steady_exclusions == (8, 8) and total_blocks != 32)
      or any(w.blocks != 2 or w.useful_macs != 131_072 for w in measured_w)
    ):
      raise CaptureError(
        "input_error", "steady window requires exact signed 16-block or 32-block partition"
      )
  try:
    if normal is not None:
      journal, window, session = _pair(normal, passive, bound)
    else:
      _nonce, session, _man, window, journal = _read_boundary_session(passive, "passive", bound)
    msg_index_by_id = {id(row): idx for idx, row in enumerate(journal["messages"])}
    messages = _messages(journal, bound)
    programs_by_key, installs, ready_seq = _programs_from_boundary(
      messages, session, expected_program_epoch=expected_program_epoch, allow_multi_epoch=allow_cancel_reset
    )
    tasks = _replay_roster(waves, window, session)
    _replay_admissions(
      tasks,
      journal,
      messages,
      programs_by_key,
      installs,
      ready_seq,
      bound,
      allow_cancel_reset=allow_cancel_reset,
    )
    intermediate = _replay_transfers(
      tasks, messages, journal["reply_queue"], msg_index_by_id, allow_cancel_reset=allow_cancel_reset
    )

    completed = [t for t in tasks if t.completion_status == "DONE"]
    cancelled = [t for t in tasks if t.completion_status != "DONE"]
    measured = [t for t in completed if not t.wave.warmup]
    priming = [t for t in completed if t.wave.warmup]
    if not measured or bool(priming) != (temperature == "warm"):
      raise CaptureError("input_error", "temperature requires explicit same-session priming for warm only")

    if priming:
      if completed[: len(priming)] != priming or max(t.done for t in priming) > min(
        t.admission.queued for t in measured if t.admission is not None
      ):
        fail("warmup not complete before measured workload enqueue")
      full, _ = _derive_replay(completed, installs, "cold", None)
      scope, block_owner = _derive_replay(measured, installs, "warm", steady_exclusions)
    else:
      full, block_owner = _derive_replay(measured, installs, "cold", steady_exclusions)
      scope = full

    consumed_ids = {t.wave.input_from for t in completed if t.wave.input_from is not None}
    wave_windows: list[dict[str, Any]] = []
    measured_queue_edges: list[int] = []
    for t in tasks:
      assert t.admission is not None and t.program is not None
      p = t.program
      install = installs[p]
      q_edges = t.admission.edge - t.admission.queued
      if t.completion_status == "DONE":
        span = full.tasks[t.owner]
        if not t.wave.warmup:
          measured_queue_edges.append(full.queue[t.owner])
        ack_edge: int | None = span.last
        t_edges: int | None = span.edges
        final_out = t.wave.wave_id not in consumed_ids
      else:
        ack_edge = None
        t_edges = None
        final_out = False
      wave_windows.append(
        {
          "wave_id": t.wave.wave_id if t.formal_wave else None,
          "ctx_slot": t.owner.ctx_slot,
          "ctx_generation": t.owner.ctx_generation,
          "task_key": list(t.owner.task_key),
          "warmup": t.wave.warmup,
          "final_output": final_out,
          "completion_status": t.completion_status,
          "route_seq": t.route_seq,
          "successful_txn_id": t.successful_txn_id,
          "enqueue_edge": t.admission.queued,
          "plan_edge": t.plan_edge,
          "admission_edge": t.admission.edge,
          "queue_edges": q_edges,
          "acquire_edge": t.admission.acquire,
          "final_edge": t.final,
          "accepted_edge": t.accepted_edge,
          "first_read_edge": t.first_read,
          "final_l2_ack_edge": ack_edge,
          "final_l2_ack_msg_index": t.final_l2_ack_msg_index,
          "output_ready_edge": t.output_ready_edge,
          "retire_ready_edge": t.retire_ready_edge,
          "retire_edge": t.retire_edge,
          "done_edge": t.done,
          "late_echo_retire_edges": list(t.late_echo_retire_edges),
          "edges": t_edges,
          "plan_enqueue_edge": t.plan_edges[0],
          "plan_attempt_edges": list(t.plan_edges),
          "route_to_plan_edges": t.plan_edges[0] - t.admission.queued,
          "blocks": t.wave.blocks,
          "useful_macs": t.wave.useful_macs,
          "l2_read_bytes": t.read_bytes,
          "l2_write_bytes": t.write_bytes,
          "program": {
            "program_id": p.program_id,
            "version": p.version,
            "package_hash": p.package_hash.hex(),
            "slot": p.slot,
            "epoch": p.epoch,
            "local_handle": install.local_handle,
            "kind": t.admission.kind,
            "acquire_edge": t.admission.acquire,
            "install_edge": install.start,
            "ready_edge": install.ready,
          },
        }
      )

    steady = _format_steady_window(scope, block_owner)
    warm_prime_excluded_range: list[int] | None = None
    warm_prime_window: dict[str, Any] | None = None
    if priming:
      p_enq = min(t.admission.queued for t in priming if t.admission is not None)
      p_commit = min(full.tasks[t.owner].first for t in priming)
      p_ack = max(full.tasks[t.owner].last for t in priming)
      p_done = max(t.done for t in priming)
      warm_prime_excluded_range = [p_enq, p_done]
      warm_prime_window = {
        **_span(p_commit, p_ack),
        "enqueue_edge": p_enq,
        "done_edge": p_done,
        "excluded_range": warm_prime_excluded_range,
        "wave_ids": [t.wave.wave_id for t in priming],
        "owners": [f"ctx{t.owner.ctx_slot}_gen{t.owner.ctx_generation}" for t in priming],
      }

    reads = sum(t.read_bytes for t in measured)
    writes = sum(t.write_bytes for t in measured)
    first_measured_enqueue = min(t.admission.queued for t in measured if t.admission is not None)
    first_measured_final = min(t.final for t in measured)
    first_session_final = min(t.final for t in tasks)
    return {
      "admission_edge": scope.batch.first,
      "final_l2_ack_edge": scope.batch.last,
      "task_window_edges": scope.batch.edges,
      "first_measured_enqueue_edge": first_measured_enqueue,
      "first_measured_final_edge": first_measured_final,
      "first_session_final_edge": first_session_final,
      "enqueue_through_ack": scope.batch.last - first_measured_enqueue + 1,
      "measured_queue_edges": measured_queue_edges,
      "warm_prime_excluded_range": warm_prime_excluded_range,
      "warm_prime_window": warm_prime_window,
      "total_l2_bytes": reads + writes,
      "l2_read_bytes": reads,
      "l2_write_bytes": writes,
      "total_tasks": len(measured),
      "wave_windows": wave_windows,
      "steady_window": steady,
      "intermediate_transfers": intermediate,
      "intermediate_l2_bytes": sum(row["read_bytes"] + row["write_bytes"] for row in intermediate),
      "cancelled_owners": [f"ctx{t.owner.ctx_slot}_gen{t.owner.ctx_generation}" for t in cancelled],
      "program_bytes": (
        sum(r["fields"]["hbm_chunk_len"] for r in messages["PROGRAM_READ_RESP"])
        if temperature == "cold"
        else 0
      ),
      "boundary_beats": int(journal["beat_count"]),
      "boundary_tickets": len(journal["tickets"]),
      "wire_cohort": _wire_cohort_summary(messages),
      "session": session,
    }
  except CaptureError:
    raise
  except ObservationError as exc:
    raise CaptureError(exc.code, exc.detail) from exc
  except (
    OSError,
    PackageError,
    ValueError,
    KeyError,
    TypeError,
    AttributeError,
    IndexError,
    wire.WireError,
  ) as exc:
    raise CaptureError("INCOMPLETE", f"missing or malformed boundary evidence: {exc}") from exc
