"""RTL / stub TilePort backend driving the 5-phase CN C ABI v2 (`bp_drive -> bp_tick -> bp_collect`).

Responsibilities:
- Implements the full `TilePort` protocol (`send`, `poll_inbound`, `pop_inbound`, `outbox_ready`,
  `step`, `reset`, `credit_invariant_holds`, `snapshot`) with ZERO compute paths on the Python side.
- `send(msg)` packs the message's fixed C017 header through `wire.py`, assigns the monotonic
  per-link `message_seq`, reserves ONE `(channel, "G2T")` credit per logical message, and queues
  header + body beats without advancing ticks. The opaque immutable `msg.payload` rides OUTSIDE
  the packed frame: raw blob body beats, ordered on the same channel, 8-byte aligned and at least
  32 bytes per beat, the final beat zero-padded (padding is neither data nor hash input).
- `step(cycle)` executes `bp_drive -> bp_tick -> bp_collect` once per integer cycle:
  - Holds any unaccepted (`valid && !ready`) G2T beat stable across ticks until the C ABI reports
    its P1 acceptance receipt; header acceptance moves the message's credit in-flight ->
    occupancy, and the final body-beat acceptance returns it. PROGRAM-channel input waits inside
    the ABI until every trusted setup has been handshaken.
  - Reassembles T2G logical messages: a header frame decodes through `wire.unpack`; a
    MEM_REQ WRITE header declares `length` payload bytes that follow as raw body beats on the
    same channel. Non-zero padding, malformed lengths or an undecodable beat raise without
    dropping bytes. A partial received packet keeps its credit and still accepts its own
    remaining body beats even on a capacity-1 link; the final beat acceptance returns the credit.
  - Decodes typed collect records: PROGRAM_INSTALL_ACK carries its ACTUAL install handle as
    typed metadata (`install_handle`, never payload bytes); native retirement lanes surface
    through `poll_retirement`/`pop_retirement` as structurally decoded `NativeRetirement`
    entries with the accepting edge ordinal.
  - Optional `g2t_not_before(msg) -> cycle` (default None) withholds the HEADER of a newly queued
    G2T message from the pins until that absolute Group cycle: sequence number, credit and queue
    position are untouched, a presented beat is never retracted and body beats are never delayed.
    It is a finite transport delay for a held-head witness, never an ACK or a ready override.
  - On `CN_ERR_FATAL_DUT`, freezes further ticks and writes an `INCOMPLETE_FATAL` record with the
    residual pending set — including partial payload state and the setup/retire obligations —
    never fabricating a clean drain.
- Unit-stub sessions carry `backend_kind == "stub"` so `assert_cs1_backend_kind` rejects them for
  any CS1 gate claim; C040 switches `is_unit_stub=False` (`backend_kind == "rtl"`) when linked
  against the real oneTile top. The C040e transport peer is a unit RTL fixture and is likewise
  tagged `"stub"`.
"""

from __future__ import annotations

import json
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import abi as cn_abi, wire
from .cu_exec_abi import bind_exec_session, verify_exec_receipt
from .tile_port import (
  MEM_OP_WRITE,
  MEMORY_BLOB_MAX_BYTES,
  PROGRAM_BLOB_MAX_BYTES,
  BackendKind,
  BoundaryMessage,
  ChannelCreditLedger,
  CuLastUseReceipt,
)

if TYPE_CHECKING:
  from pipeline_validator.package import LoadedPackage

  from .cu_exec_projection import CuExecProjection
  from .program_service import TrustedVmeProgramSetup

# Beats on the wire carry exactly the message bytes: the only padding ever allowed is inside
# the final 64-bit word of a non-word-multiple blob (the RTL consumes those bytes as blob
# data by design). A longer minimum would leak words past the exact-length stream the Tile
# services parse, corrupting the following frame (C040e: a 16-byte final chunk padded to 32
# bytes faulted the install as a spurious zero-type frame).
BEAT_ALIGN_BYTES = 8

# The retiring lane payload of one native retirement record (16 little-endian u32 words).
RETIRE_LANE_BYTES = 64


@dataclass(frozen=True)
class G2TAcceptance:
  """One G2T beat the DUT accepted at P1, with the exact bytes that were on the pins.

  The bytes are the in-flight transmitted beat the C ABI receipt was matched against (never a
  re-pack of the message), so an observer sees what the Tile actually consumed.
  """

  channel: str
  message_type: str
  message_seq: int
  beat_index: int  # 0 = the header frame; >0 = a body beat
  beat_count: int  # header + body beats of the logical message
  beat: bytes
  not_before: int  # first presentation was withheld until this Group cycle (0 = never withheld)


@dataclass(frozen=True)
class TickObservation:
  """Read-only P1 facts of one `step()`, built only for an attached observer.

  `presented` are the G2T beats offered on the pins this tick; every one missing from
  `g2t_accepted` was valid and not ready at P1 (a head withheld by `g2t_not_before` is not on
  the pins and is listed in `withheld` instead). `records` is every typed collect record of the
  tick in collect order (acceptance receipts, T2G beats, retire lanes) and `t2g_body` holds the
  indices of the T2G beats that are blob body beats rather than header frames. Nothing here is
  derived from what the Group merely sent: an acceptance appears only when the C ABI reported
  its P1 receipt.
  """

  cycle: int
  posedge: int  # DUT posedge_count after this tick's edge (the retire lanes' edge ordinal)
  program_input_gated: bool  # bp_tick held PROGRAM input off the DUT pins (trusted setup pending)
  presented: tuple[tuple[str, bytes], ...]
  g2t_accepted: tuple[G2TAcceptance, ...]
  records: tuple[cn_abi.CollectedRecord, ...]
  withheld: tuple[tuple[str, int], ...]
  t2g_body: tuple[int, ...]


def _uint_field(msg: BoundaryMessage, name: str) -> int:
  value = msg.fields.get(name)
  if isinstance(value, bool) or not isinstance(value, int) or value < 0:
    raise cn_abi.CnAbiError("BLOB_FIELD_CORRUPT", f"{msg.message_type}.{name}={value!r}")
  return value


def validate_blob_message(msg: BoundaryMessage, program_blob_max: int = PROGRAM_BLOB_MAX_BYTES) -> int:
  """Enforce the transport payload rules of `msg`; returns the declared payload byte count.

  Header-only messages must carry no payload. MEM_REQ WRITE declares `length`; MEM_RSP read data
  is sized by the receiver's own request, so the transport only bounds it by LINE_BYTES;
  PROGRAM_READ_RESP must carry exactly its declared hbm_chunk_len. Bounds are build-target
  transport caps, never wire-length-derived allocations.
  """
  payload_len = len(msg.payload)
  if msg.message_type not in ("MEM_REQ", "MEM_RSP", "PROGRAM_READ_RESP"):
    if payload_len:
      raise cn_abi.CnAbiError(
        "BLOB_FIELD_CORRUPT", f"{msg.message_type} travels header-only but carries {payload_len} bytes"
      )
    return 0
  if msg.message_type == "MEM_REQ":
    mem_op = _uint_field(msg, "mem_op")
    length = _uint_field(msg, "length")
    if mem_op == MEM_OP_WRITE:
      if length < 1 or length > MEMORY_BLOB_MAX_BYTES:
        raise cn_abi.CnAbiError(
          "BLOB_LENGTH_MALFORMED", f"MEM_REQ WRITE length {length} outside [1, {MEMORY_BLOB_MAX_BYTES}]"
        )
      if payload_len != length:
        raise cn_abi.CnAbiError(
          "BLOB_FIELD_CORRUPT", f"MEM_REQ WRITE length {length} != payload {payload_len}"
        )
      return length
    if payload_len:
      raise cn_abi.CnAbiError("BLOB_FIELD_CORRUPT", "a MEM_REQ read carries no write payload")
    return 0
  if msg.message_type == "MEM_RSP":
    if payload_len > MEMORY_BLOB_MAX_BYTES:
      raise cn_abi.CnAbiError(
        "BLOB_LENGTH_MALFORMED", f"MEM_RSP read data {payload_len} > LINE_BYTES {MEMORY_BLOB_MAX_BYTES}"
      )
    return payload_len
  # PROGRAM_READ_RESP
  declared = _uint_field(msg, "hbm_chunk_len")
  if payload_len == 0:
    if declared:
      raise cn_abi.CnAbiError(
        "BLOB_FIELD_CORRUPT", f"PROGRAM_READ_RESP declares {declared} chunk bytes but carries none"
      )
    return 0
  if payload_len != declared:
    raise cn_abi.CnAbiError(
      "BLOB_FIELD_CORRUPT", f"PROGRAM_READ_RESP hbm_chunk_len {declared} != payload {payload_len}"
    )
  if payload_len > program_blob_max:
    raise cn_abi.CnAbiError(
      "BLOB_LENGTH_MALFORMED", f"PROGRAM_READ_RESP chunk {payload_len} > slot bound {program_blob_max}"
    )
  return declared


def segment_beats(header: bytes, payload: bytes, beat_room: int) -> list[bytes]:
  """Split one logical message into ordered same-channel beats: the exact C017 header frame,
  then raw body beats carrying exactly the payload bytes (8-byte aligned: the only padding is
  inside the final word of a non-word-multiple blob, which the receiver consumes as blob data
  by design). Padding is never data nor hash input."""
  if len(header) % BEAT_ALIGN_BYTES or len(header) > beat_room:
    raise cn_abi.CnAbiError(
      "HEADER_FRAME_CORRUPT",
      f"header of {len(header)} bytes does not fit the beat rules (room {beat_room})",
    )
  if beat_room < BEAT_ALIGN_BYTES or beat_room % BEAT_ALIGN_BYTES:
    raise cn_abi.CnAbiError("BEAT_ROOM_CORRUPT", f"beat room {beat_room}")
  beats = [bytes(header)]
  pos = 0
  n = len(payload)
  while pos < n:
    remaining = n - pos
    take = min(remaining, beat_room)
    if take < remaining and take % BEAT_ALIGN_BYTES != 0:
      take -= take % BEAT_ALIGN_BYTES  # intermediate beats carry full words only
    chunk = payload[pos : pos + take]
    pos += take
    wire_len = ((len(chunk) + BEAT_ALIGN_BYTES - 1) // BEAT_ALIGN_BYTES) * BEAT_ALIGN_BYTES
    if wire_len > beat_room:
      raise cn_abi.CnAbiError(
        "BEAT_SEGMENTATION", f"final beat of {wire_len} bytes exceeds room {beat_room}"
      )
    beats.append(bytes(chunk) + b"\x00" * (wire_len - len(chunk)))
  return beats


def beat_payload_bytes(beat: bytes, remaining: int) -> bytes:
  """Extract payload bytes of one accepted T2G body beat; rejects malformed padding.

  `remaining` is the undeclared-satisfied byte count of the logical message. An intermediate
  beat must be a full-word slice of the payload; the final beat may carry zero padding only.
  """
  n = len(beat)
  if n < BEAT_ALIGN_BYTES or n % BEAT_ALIGN_BYTES:
    raise cn_abi.CnAbiError("BLOB_BEAT_MALFORMED", f"body beat of {n} bytes is not a whole number of words")
  if n <= remaining:
    return beat
  # Final beat: exactly ceil8(remaining) bytes - `remaining` data bytes plus up to one word of
  # zero padding inside the final word. Any longer beat leaks words past the exact-length
  # stream and corrupts the following frame on the Tile side.
  expected = ((remaining + BEAT_ALIGN_BYTES - 1) // BEAT_ALIGN_BYTES) * BEAT_ALIGN_BYTES
  if n != expected:
    raise cn_abi.CnAbiError(
      "BLOB_BEAT_MALFORMED", f"final beat of {n} bytes is not the exact ceil8({remaining}) = {expected}"
    )
  head, pad = beat[:remaining], beat[remaining:]
  if any(pad):
    raise cn_abi.CnAbiError(
      "BLOB_PADDING_NONZERO", f"final beat carries {sum(1 for b in pad if b)} non-zero padding bytes"
    )
  return head


class _OutMessage:
  """One outbound logical message: header + body beats and the credit bookkeeping position."""

  __slots__ = ("beat_index", "beats", "header_accepted", "message", "not_before", "presented")

  def __init__(self, message: BoundaryMessage, beats: list[bytes], not_before: int = 0) -> None:
    self.message = message
    self.beats = beats
    self.beat_index = 0
    self.header_accepted = False
    self.not_before = not_before  # Group cycle the header may first be presented in
    self.presented = False  # once offered, a beat is never retracted

  @property
  def done(self) -> bool:
    return self.beat_index >= len(self.beats)

  def payload_bytes_accepted(self) -> int:
    """Payload bytes whose beats the DUT has accepted (the header beat carries none)."""
    if self.beat_index <= 1:
      return 0
    total = 0
    pos = 0
    payload = self.message.payload
    for idx in range(1, self.beat_index):
      wire_len = len(self.beats[idx])
      remaining = len(payload) - pos
      total += min(wire_len, remaining)
      pos += min(wire_len, remaining)
    return total


class _InMessage:
  """One inbound T2G logical message being reassembled from header + body beats."""

  __slots__ = ("body", "declared", "message")

  def __init__(self, message: BoundaryMessage, declared: int) -> None:
    self.message = message
    self.declared = declared
    self.body = bytearray()

  @property
  def remaining(self) -> int:
    return self.declared - len(self.body)

  @property
  def complete(self) -> bool:
    return len(self.body) >= self.declared


class RtlTileBackend:
  """Full `TilePort` implementation over the eight-entry CN C ABI."""

  def __init__(
    self,
    tile_id: int,
    *,
    library: Path | str = cn_abi.DEFAULT_STUB,
    is_unit_stub: bool = True,
    ready_seed: int = 0,
    inject_fatal_at_tick: int = -1,
    inject_abort_at_tick: int = -1,
    stub_flags: int = 0,
    incomplete_out_dir: Path | None = None,
    channel_capacities: Mapping[str, int] | None = None,
    setups: Sequence[cn_abi.TrustedProgramSetup] = (),
    vme_setups: Sequence[TrustedVmeProgramSetup] = (),
    rvv_companions: Sequence[tuple[LoadedPackage, bytes]] = (),
    exec_projections: Sequence[CuExecProjection] = (),
    exec_target: dict[str, Any] | None = None,
    exec_receipt_sha256: str | None = None,
    program_blob_max: int = PROGRAM_BLOB_MAX_BYTES,
    gate_notify_consumer: bool = True,
    g2t_not_before: Callable[[BoundaryMessage], int] | None = None,
  ) -> None:
    self._tile_id = tile_id
    self._is_unit_stub = is_unit_stub
    self._ready_seed = ready_seed
    self._inject_fatal_at_tick = inject_fatal_at_tick
    self._inject_abort_at_tick = inject_abort_at_tick
    self._stub_flags = stub_flags
    self._incomplete_out_dir = incomplete_out_dir
    self._vme_setups = tuple(vme_setups)
    self._exec_projections = tuple(exec_projections)
    self._exec_target = exec_target
    self._exec_receipt_sha256 = exec_receipt_sha256
    self._exec_bound = False
    if self._exec_projections:
      if is_unit_stub or setups or vme_setups or rvv_companions or tile_id != 0:
        raise cn_abi.CnAbiError("EXEC_SETUP_CONFLICT", "a dedicated oneTile session is required")
      version = self._exec_projections[0].table_version
      if any(p.table_version != version for p in self._exec_projections):
        raise cn_abi.CnAbiError("EXEC_TABLE_VERSION", "mixed execution tables")
      verify_exec_receipt(
        library, target=exec_target, table_version=version, receipt_sha256=exec_receipt_sha256
      )
    elif exec_target is not None or exec_receipt_sha256 is not None:
      raise cn_abi.CnAbiError("EXEC_SETUP_CONFLICT", "an execution target requires bound CU projections")
    if self._vme_setups and setups:
      raise cn_abi.CnAbiError(
        "VME_SETUP_CONFLICT",
        "pass either vme_setups (which derives the v2 setups) or legacy setups, not both",
      )
    self._mixed_native = bool(rvv_companions)
    if self._mixed_native:
      from pipeline_validator.cosim import program_service
      from pipeline_validator.package import decode_policy_words

      if is_unit_stub or tile_id != 0 or len(self._vme_setups) != 1 or len(rvv_companions) != 1:
        raise cn_abi.CnAbiError(
          "VME_SETUP_CONFLICT", "mixed oneTile requires one native VME and one verified RVV companion"
        )
      vme = self._vme_setups[0]
      if not isinstance(vme, program_service.TrustedVmeProgramSetup) or not vme.asm_ranges:
        raise cn_abi.CnAbiError("VME_SETUP_INVALID", "mixed launch requires a native VME carrier")
      policy = decode_policy_words(vme.vme_policy_words)
      if not policy["is_vme"] or not policy["committed"]:
        raise cn_abi.CnAbiError("VME_SETUP_INVALID", "mixed launch requires a native VME policy and ranges")
    if self._vme_setups:
      # The DUT task snapshot carries program_id/version/epoch/slot_address but not the
      # package hash. Two carriers that differ only by hash would both be legal v2 setups
      # (the v2 table dedups on the full five-tuple) yet be indistinguishable at result
      # decode; refuse that ambiguity here instead of silently letting the last one win.
      observed = [(s.program_id, s.version, s.program_epoch, s.slot_address) for s in self._vme_setups]
      if len(set(observed)) != len(observed):
        raise cn_abi.CnAbiError(
          "VME_SETUP_AMBIGUOUS",
          "two vme_setups share program_id/version/program_epoch/slot_address; "
          "the DUT snapshot cannot disambiguate package_hash",
        )
      # The independent CN_VME_NATIVE carriers are bound to the SAME five-tuple that the v2
      # trusted setup table already carries; the v2 projection is derived, never restated.
      derived: list[cn_abi.TrustedProgramSetup] = []
      for setup in self._vme_setups:
        try:
          derived.append(setup.to_c039_setup())
        except (TypeError, ValueError) as exc:
          raise cn_abi.CnAbiError("VME_SETUP_INVALID", str(exc)) from exc
      if self._mixed_native:
        from pipeline_validator.cosim.program_prepare import rvv_companion_setup
        from pipeline_validator.package import PackageError

        try:
          derived.append(rvv_companion_setup(self._vme_setups[0], rvv_companions[0]))
        except (PackageError, TypeError, ValueError) as exc:
          raise cn_abi.CnAbiError("RVV_COMPANION_INVALID", str(exc)) from exc
      self._setups = tuple(derived)
    else:
      self._setups = tuple(setups)
    self._program_blob_max = int(program_blob_max)
    self.gate_notify_consumer = bool(gate_notify_consumer)
    self.g2t_not_before = g2t_not_before
    self.credits = ChannelCreditLedger(channel_capacities)
    self.abi = cn_abi.load(library)
    self._vme_enabled = bool(self._vme_setups)
    self._vme_results: deque[cn_abi.VmeTaskResult] = deque()
    self._result_hashes = {
      (i.program_id, i.program_version, i.program_epoch, i.slot_address): i.package_hash
      for p in self._exec_projections
      for i in (p.identity,)
    }
    self._last_inv_run_gen: int | None = None
    self._last_inv_mask: int = 0
    self._active_slot_epochs: dict[int, int] = {
      int(i.slot_address) // 4096: int(i.program_epoch)
      for p in self._exec_projections
      for i in (p.identity,)
    }
    if self._vme_enabled:
      # Negotiate before allocating a session: a v2-only library must fail closed here.
      self.abi.vme_abi_info()

    self._begin()
    if self._vme_enabled:
      try:
        self._attach_vme()
      except cn_abi.CnAbiError:
        self.abi.destroy()
        raise
    self.slot_specs = self.abi.layout()
    self._g2t_slot_by_ch: dict[str, int] = {}
    self._g2t_slot_len: dict[str, int] = {}
    self._ch_by_slot: dict[int, tuple[str, str, int, int]] = {}
    for spec in self.slot_specs:
      ch = str(spec["channel"])
      d = str(spec["dir"])
      sid = int(spec["slot_id"])
      ch_idx = int(spec["channel_index"])
      dir_idx = int(spec["dir_index"])
      self._ch_by_slot[sid] = (ch, d, ch_idx, dir_idx)
      if d == "G2T":
        self._g2t_slot_by_ch[ch] = sid
        self._g2t_slot_len[ch] = int(spec["len"])

    self._tx_seq: dict[tuple[str, str], int] = {}
    self._g2t_queues: dict[str, deque[_OutMessage]] = {ch: deque() for ch in wire.CHANNELS}
    self._g2t_inflight: dict[str, _OutMessage | None] = dict.fromkeys(wire.CHANNELS, None)
    self._t2g_ready_override: dict[str, int] = {}
    self._t2g_partial: dict[str, _InMessage | None] = dict.fromkeys(wire.CHANNELS, None)
    # T2G transport message_seq continuity (C017: per (tile, channel, direction),
    # contiguous from 0). Mirrors the C driver's seq_gap_seen: a gap or replay is
    # latched, never raised mid-run, and tracking resynchronizes so one mutation
    # fires exactly once.
    self._t2g_expect_seq: dict[str, int] = dict.fromkeys(wire.CHANNELS, 0)
    # First few per-channel gap details for evidence attribution (channel, expected, got);
    # bounded so a broken link can never grow memory unboundedly.
    self.t2g_seq_gaps: list[tuple[str, int, int]] = []
    self.t2g_seq_gap_seen = 0
    self._inbound: deque[BoundaryMessage] = deque()
    self._last_use_receipts: deque[CuLastUseReceipt] = deque()
    self._retirements: deque[cn_abi.NativeRetirement] = deque()
    self._last_step_cycle: int | None = None
    self._last_posedge = int(self.abi.status().posedge_count)
    self.fatal_incomplete: dict[str, Any] | None = None
    # Optional read-only per-tick observer (C041 trace capture). Nothing is journalled and no
    # object is built while none is attached; a failing observer can never alter a step.
    self._observer: Callable[[TickObservation], None] | None = None
    self._obs_g2t: list[G2TAcceptance] = []
    self._obs_records: list[cn_abi.CollectedRecord] = []
    self._obs_t2g_body: list[int] = []
    self._obs_setup_committed = 0
    self.observer_errors: list[str] = []

  def _make_cfg(self) -> cn_abi.CnBeginCfg:
    cfg = cn_abi.CnBeginCfg()
    cfg.abi_version = cn_abi.CN_ABI_VERSION
    cfg.tile_count = 1
    cfg.ready_seed = self._ready_seed & 0xFFFFFFFF
    cfg.inject_fatal_at_tick = self._inject_fatal_at_tick
    cfg.inject_abort_at_tick = self._inject_abort_at_tick
    cfg.trace = 0
    cfg.stub_flags = self._stub_flags & 0xFF
    cfg.tile_id = self._tile_id & 0xFFFFFFFF
    return cfg

  # A freeze NEVER blocks transport here: every already-queued G2T beat (admissions
  # included) keeps draining to the DUT, so a freeze cannot deadlock rollback, cancel,
  # retire or any other committed control reply behind a stalled head-of-line packet.
  # New-admission enforcement during a freeze is the coordinator's job: it simply stops
  # enqueueing new admission work.

  @property
  def tile_id(self) -> int:
    return self._tile_id

  @property
  def backend_kind(self) -> BackendKind:
    return "stub" if self._is_unit_stub else "rtl"

  def g2t_accepted_seq(self, channel: str) -> int:
    """Last G2T message_seq whose HEADER the DUT actually accepted on this link, or -1.

    Pure computation over the credit ledger (never advanced by `send` staging):
    per-channel contiguous numbering gives `next_tx_seq - in_flight - 1`, where
    `in_flight` covers queued AND P1-stalled messages, so a merely-enqueued
    RETIRE/FINAL cannot make a premature ACK or completion look accepted.
    """
    if channel not in wire.CHANNELS:
      raise ValueError(f"unknown channel {channel!r}")
    return self._tx_seq.get((channel, "G2T"), 0) - self.credits.pool(channel, "G2T").in_flight - 1

  def can_accept_context(self, context_id: int | None = None) -> bool:
    _ = context_id
    return self.fatal_incomplete is None and self.outbox_ready("CTRL")

  def outbox_ready(self, channel: str = "CTRL") -> bool:
    return self.credits.pool(channel, "G2T").can_send()

  def set_t2g_ready(self, channel: str, ready: bool) -> None:
    """Control Group-side readiness on a T2G channel to test T2G backpressure."""
    if channel not in wire.CHANNELS:
      raise ValueError(f"unknown channel {channel!r}")
    self._t2g_ready_override[channel] = 1 if ready else 0

  def send(self, msg: BoundaryMessage) -> bytes:
    """Pack `msg`'s header via `wire.py` and enqueue header + blob body beats on its G2T slot
    without advancing simulation. Returns the exact header frame bytes."""
    if self.fatal_incomplete is not None:
      raise cn_abi.CnAbiError("DUT_FATAL_LATCHED", "refusing send after INCOMPLETE_FATAL")
    if not isinstance(msg, BoundaryMessage):
      raise TypeError(f"RtlTileBackend.send requires BoundaryMessage, got {type(msg).__name__}")
    if msg.direction != "G2T":
      raise ValueError(f"RtlTileBackend.send accepts only G2T messages, got {msg.direction}")
    if msg.install_handle is not None:
      raise ValueError("install_handle is typed metadata of inbound PROGRAM_INSTALL_ACK frames only")
    validate_blob_message(msg, self._program_blob_max)
    if self._mixed_native and msg.message_type in ("TASK_BIND", "PROGRAM_INSTALL", "PROGRAM_READY"):
      fields = msg.fields
      if not any(
        fields.get("program_id") == s.program_id
        and fields.get("version") == s.version
        and fields.get("package_hash") == s.package_hash
        and fields.get("program_epoch") == s.program_epoch
        and (msg.message_type != "PROGRAM_INSTALL" or fields.get("slot") == s.slot_address)
        for s in self._setups
      ):
        raise cn_abi.CnAbiError("VME_SETUP_MISMATCH", f"unverified {msg.message_type} program identity")
    link = (msg.channel, "G2T")
    seq = self._tx_seq.get(link, 0)
    stamped = BoundaryMessage(
      message_type=msg.message_type,
      channel=msg.channel,
      direction="G2T",
      fields=msg.fields,
      message_seq=seq,
      op_seq_hint=msg.op_seq_hint,
      payload=msg.payload,
    )
    header = stamped.pack_wire()
    beats = segment_beats(header, msg.payload, self._g2t_slot_len[msg.channel])
    not_before = 0
    if self.g2t_not_before is not None:
      not_before = self.g2t_not_before(stamped)
      if isinstance(not_before, bool) or not isinstance(not_before, int) or not_before < 0:
        raise cn_abi.CnAbiError(
          "NOT_BEFORE_INVALID", f"g2t_not_before returned {not_before!r} for {stamped.message_type}"
        )
    self.credits.pool(msg.channel, "G2T").reserve_on_send()
    self._tx_seq[link] = seq + 1
    self._g2t_queues[msg.channel].append(_OutMessage(stamped, beats, not_before))
    return header

  def poll_inbound(self) -> bool:
    return bool(self._inbound)

  def pop_inbound(self) -> BoundaryMessage | None:
    """Pop the next fully reassembled T2G logical message (payload attached).

    Message credits return at the final body beat's acceptance, not here: popping is pure
    consumption of what the Tile has already completed."""
    if not self._inbound:
      return None
    return self._inbound.popleft()

  def poll_retirement(self) -> bool:
    return bool(self._retirements)

  def pop_retirement(self) -> cn_abi.NativeRetirement | None:
    """Pop the next native retirement lane record (edge ordinal + 16 words), or None."""
    if not self._retirements:
      return None
    return self._retirements.popleft()

  def pop_matrix_last_use(self) -> CuLastUseReceipt | None:
    """Pop the next P1-committed V4 MATRIX_LAST_USE receipt, or None."""
    if not self._last_use_receipts:
      return None
    return self._last_use_receipts.popleft()

  def read_vme_result(self) -> cn_abi.VmeTaskResult | None:
    """Pop the next DUT-latched task snapshot (twin ledgers), or None when none is pending.

    Raises VME_EXTENSION_UNAVAILABLE when this session was not opened with `vme_setups`; a
    v2-only backend never fabricates a ledger value.
    """
    if not (self._vme_enabled or self._exec_bound):
      raise cn_abi.CnAbiError("VME_EXTENSION_UNAVAILABLE", "backend was not opened with vme_setups")
    if not self._vme_results:
      return None
    return self._vme_results.popleft()

  def vme_status(self) -> cn_abi.CnVmeStatus:
    """Read-only extension status (DUT activation bits + real handshake counts)."""
    if not self._vme_enabled:
      raise cn_abi.CnAbiError("VME_EXTENSION_UNAVAILABLE", "backend was not opened with vme_setups")
    return self.abi.vme_status()

  def _attach_vme(self) -> None:
    """Bind the derived carrier pair to the just-created v2 session (no clock advances)."""
    carriers: list[cn_abi.VmeSetup] = []
    for setup in self._vme_setups:
      try:
        carriers.append(setup.to_native_setup())
      except (TypeError, ValueError) as exc:
        raise cn_abi.CnAbiError("VME_RANGE_INVALID", str(exc)) from exc
    self.abi.vme_attach(carriers)
    if self._mixed_native:
      status = self.abi.vme_status()
      if (status.setup_total, status.setup_attached) != (len(self._setups), len(carriers)):
        raise cn_abi.CnAbiError("VME_SETUP_MISMATCH", "mixed v2 setup / VME carrier count mismatch")
      self._mixed_tasks: dict[int, dict[str, Any]] = {}
    # Only attached VME tasks strobe task_flags_valid_o. Never give a companion
    # the authority to publish a twin-ledger snapshot, even in a mixed session.
    self._result_hashes = {
      (s.program_id, s.version, s.program_epoch, s.slot_address): s.package_hash for s in self._vme_setups
    }
    self._vme_results.clear()

  def step(self, cycle: int, *, freeze_new_work: bool = False) -> None:
    """One `bp_drive -> bp_tick -> bp_collect` cycle.

    `freeze_new_work` never blocks transport: every already-queued G2T beat keeps
    draining (no head-of-line blocking behind a stalled admission). The coordinator
    enforces freezes by not enqueueing new work. The DUT fatal path is unchanged.
    """
    if self._last_step_cycle == cycle:
      raise RuntimeError(f"RtlTileBackend(tile={self._tile_id}) stepped twice in cycle {cycle}")
    if self.fatal_incomplete is not None:
      raise cn_abi.CnAbiError("DUT_FATAL_LATCHED", "cannot continue stepping after DUT fatal")
    self._last_step_cycle = cycle

    drive_items: list[tuple[int, bytes | memoryview]] = []
    observer = self._observer
    withheld: list[tuple[str, int]] = []
    for ch in wire.CHANNELS:
      sid = self._g2t_slot_by_ch[ch]
      inflight = self._g2t_inflight[ch]
      if inflight is None and self._g2t_queues[ch]:
        self._g2t_inflight[ch] = self._g2t_queues[ch].popleft()
        inflight = self._g2t_inflight[ch]
      if inflight is not None and not inflight.done:
        # An optional finite delay withholds the HEADER from the pins until `not_before`; a
        # presented beat and every body beat are never delayed or retracted.
        if inflight.beat_index > 0 or inflight.presented or cycle >= inflight.not_before:
          inflight.presented = True
          drive_items.append((sid, inflight.beats[inflight.beat_index]))
          continue
        if observer is not None:
          withheld.append((ch, inflight.not_before))
      drive_items.append((sid, b""))

    for spec in self.slot_specs:
      if spec["dir"] == "T2G":
        ch = str(spec["channel"])
        if ch in self._t2g_ready_override:
          drive_items.append((int(spec["slot_id"]), bytes([self._t2g_ready_override[ch]])))

    drive = self.abi.exec_drive if self._exec_bound else self.abi.drive
    drc = drive(drive_items)
    if drc != cn_abi.CN_OK:
      raise cn_abi.CnAbiError("DRIVE_ERROR", f"rc={drc}")

    trc = self.abi.tick()
    if trc == cn_abi.CN_ERR_RANGE:
      # The fixed collect ring could not hold this tick's whole accepting set: the tick was
      # REFUSED before any edge. Drain the ring once, then perform the refused tick exactly
      # as intended — nothing is clocked twice and nothing is dropped.
      crc, records = self.abi.collect()
      if crc != cn_abi.CN_OK:
        raise cn_abi.CnAbiError("COLLECT_ERROR", f"rc={crc} while draining a full ring")
      self._process_records(records)
      trc = self.abi.tick()
    presented: tuple[tuple[str, bytes], ...] = ()
    program_gated = False
    if self._observer is not None:
      presented = tuple(
        (self._ch_by_slot[sid][0], bytes(data))
        for sid, data in drive_items
        if data and self._ch_by_slot[sid][1] == "G2T"
      )
      # bp_tick keeps PROGRAM input off the DUT pins until the trusted setup table is complete.
      program_gated = self._obs_setup_committed < (len(self._exec_projections) or len(self._setups))

    st = self.abi.status()
    if int(st.posedge_count) != self._last_posedge + 1:
      raise cn_abi.CnAbiError(
        "POSEDGE_INVARIANT", f"expected posedge {self._last_posedge + 1}, got {int(st.posedge_count)}"
      )
    self._last_posedge = int(st.posedge_count)
    if self._observer is not None:
      self._obs_setup_committed = int(st.setup_committed)

    crc, records = self.abi.collect()
    if crc != cn_abi.CN_OK:
      raise cn_abi.CnAbiError("COLLECT_ERROR", f"rc={crc}")
    self._process_records(records)
    if self._exec_bound:
      while (lu := self.abi.pop_v4_last_use()) is not None:
        self._last_use_receipts.append(lu)
    self._notify_observer(cycle, presented, program_gated, tuple(withheld))

    if trc == cn_abi.CN_ERR_FATAL_DUT:
      self._record_incomplete_fatal(cycle, st)
      raise cn_abi.CnAbiError("DUT_FATAL", f"fatal_code={int(st.fatal_code)} at cycle {cycle}")
    if trc != cn_abi.CN_OK:
      raise cn_abi.CnAbiError("TICK_ERROR", f"rc={trc} proto_err={int(st.proto_err)}")

    self.credits.assert_conserved()

  def _process_records(self, records: list[cn_abi.CollectedRecord]) -> None:
    for rec in records:
      if self._observer is not None:
        self._obs_records.append(rec)
      if rec.kind == cn_abi.CN_REC_RETIRE:
        self._retirements.append(cn_abi.NativeRetirement.parse(rec))
        continue
      if rec.kind == cn_abi.CN_REC_VME_RESULT:
        if not (self._vme_enabled or self._exec_bound):
          raise cn_abi.CnAbiError(
            "VME_EXTENSION_UNAVAILABLE", "a v2-only session produced a VME result record"
          )
        result = cn_abi.VmeTaskResult.from_record(rec)
        digest = self._result_hashes.get(
          (result.program_id, result.program_version, result.program_epoch, result.slot_address)
        )
        if digest is None:
          raise cn_abi.CnAbiError(
            "VME_RESULT_IDENTITY_MISMATCH",
            f"no attached setup for ids=({result.program_id},{result.program_version},"
            f"{result.program_epoch},{result.slot_address:#x})",
          )
        if self._mixed_native:
          final = self._mixed_tasks.pop(result.ctx_slot, None)
          if (
            final is None
            or rec.slot_id != result.ctx_slot
            or result.edge_ordinal != self._last_posedge
            or final["ctx_generation"] != result.ctx_generation
            or result.task_key is None
            or not result.task_key.to_wire_fields().items() <= final.items()
          ):
            raise cn_abi.CnAbiError("VME_RESULT_IDENTITY_MISMATCH", "no matching VME Task final")
        self._vme_results.append(replace(result, package_hash=digest))
        continue
      ch, d, ch_idx, dir_idx = self._ch_by_slot[rec.slot_id]
      if rec.kind == cn_abi.CN_REC_G2T_ACCEPT:
        assert d == "G2T"
        self._accept_g2t_beat(ch, rec)
      elif rec.kind == cn_abi.CN_REC_T2G_BEAT:
        assert d == "T2G"
        self._accept_t2g_beat(ch, rec, ch_idx, dir_idx)
      else:
        raise cn_abi.CnAbiError("COLLECT_CORRUPT", f"unknown record kind {rec.kind}")

  def _accept_g2t_beat(self, ch: str, rec: cn_abi.CollectedRecord) -> None:
    inflight = self._g2t_inflight[ch]
    if inflight is None or inflight.done:
      raise cn_abi.CnAbiError(
        "RECEIPT_ORPHAN", f"G2T acceptance on {ch} with no driven beat (byte_len={rec.byte_len})"
      )
    expected = inflight.beats[inflight.beat_index]
    if len(expected) != rec.byte_len:
      raise cn_abi.CnAbiError(
        "BEAT_LEN_MISMATCH", f"G2T {ch}: accepted {rec.byte_len} bytes, drove {len(expected)}"
      )
    if self._observer is not None:
      self._obs_g2t.append(
        G2TAcceptance(
          channel=ch,
          message_type=inflight.message.message_type,
          message_seq=inflight.message.message_seq,
          beat_index=inflight.beat_index,
          beat_count=len(inflight.beats),
          beat=expected,
          not_before=inflight.not_before,
        )
      )
    first_beat = inflight.beat_index == 0
    inflight.beat_index += 1
    if first_beat:
      if self._mixed_native and inflight.message.message_type in ("TASK_BIND", "TASK_COMMIT_FINAL"):
        # BIND carries program identity, FINAL carries TaskKey. Join only the
        # actual accepted headers on context, generation and transaction.
        fields = wire.unpack(expected).values
        slot = fields["ctx_slot"]
        if inflight.message.message_type == "TASK_BIND":
          self._mixed_tasks[slot] = fields
        else:
          bind = self._mixed_tasks.pop(slot, None)
          if (
            bind is None
            or "program_id" not in bind
            or any(bind[k] != fields[k] for k in ("txn_id", "ctx_generation"))
          ):
            raise cn_abi.CnAbiError("VME_SETUP_MISMATCH", "FINAL without matching mixed TASK_BIND")
          if bind["program_id"] == self._vme_setups[0].program_id:
            self._mixed_tasks[slot] = fields
      # First header P1 acceptance moves the logical message in-flight -> occupancy.
      inflight.header_accepted = True
      self.credits.pool(ch, "G2T").accept_into_receiver()
    if inflight.done:
      # Final blob acceptance returns the logical message's credit.
      self.credits.pool(ch, "G2T").consume_and_return()
      self._g2t_inflight[ch] = None

  def _accept_t2g_beat(self, ch: str, rec: cn_abi.CollectedRecord, ch_idx: int, dir_idx: int) -> None:
    partial = self._t2g_partial[ch]
    if partial is not None:
      # A partial received packet keeps its credit and accepts its own remaining body beats;
      # they need no further credit even on a capacity-1 link.
      if self._observer is not None:
        self._obs_t2g_body.append(len(self._obs_records) - 1)
      data = beat_payload_bytes(rec.data, partial.remaining)
      partial.body += data
      if not partial.complete:
        return
      payload = bytes(partial.body)
      message = BoundaryMessage(
        message_type=partial.message.message_type,
        channel=partial.message.channel,
        direction=partial.message.direction,
        fields=partial.message.fields,
        message_seq=partial.message.message_seq,
        payload=payload,
      )
      # Final blob acceptance returns the logical message's credit.
      self.credits.pool(ch, "T2G").consume_and_return()
      self._t2g_partial[ch] = None
      self._inbound.append(message)
      return

    decoded = BoundaryMessage.from_wire(rec.data, expected_port=(ch_idx, dir_idx))
    # C017 T2G message_seq continuity mirror: the header of every NEW logical
    # message must carry the next contiguous per-channel sequence number.
    if decoded.message_seq != self._t2g_expect_seq[ch]:
      self.t2g_seq_gap_seen = 1
      if len(self.t2g_seq_gaps) < 8:
        self.t2g_seq_gaps.append((ch, self._t2g_expect_seq[ch], decoded.message_seq))
    self._t2g_expect_seq[ch] = decoded.message_seq + 1
    # A new logical T2G message: reserve once, header acceptance moves in-flight -> occupancy.
    pool = self.credits.pool(ch, "T2G")
    pool.reserve_on_send()
    pool.accept_into_receiver()

    declared = 0
    if decoded.message_type == "MEM_REQ":
      mem_op = _uint_field(decoded, "mem_op")
      length = _uint_field(decoded, "length")
      if mem_op not in (0, MEM_OP_WRITE):
        pool.consume_and_return()  # exact credit position restored before raising
        raise cn_abi.CnAbiError("BLOB_FIELD_CORRUPT", f"T2G MEM_REQ unknown mem_op {mem_op}")
      if mem_op == MEM_OP_WRITE:
        if length < 1 or length > MEMORY_BLOB_MAX_BYTES:
          pool.consume_and_return()  # exact credit position restored before raising
          raise cn_abi.CnAbiError(
            "BLOB_LENGTH_MALFORMED",
            f"T2G MEM_REQ WRITE length {length} outside [1, {MEMORY_BLOB_MAX_BYTES}]",
          )
        declared = length
    handle = rec.metadata_value if rec.metadata_kind == cn_abi.CN_META_INSTALL_HANDLE else None
    if decoded.message_type != "PROGRAM_INSTALL_ACK" and rec.metadata_kind == cn_abi.CN_META_INSTALL_HANDLE:
      raise cn_abi.CnAbiError(
        "SIDEBAND_MISASSOCIATED", f"install-handle metadata on {decoded.message_type}"
      )
    if declared == 0:
      # Header-only logical message: the header is the final beat, so the credit returns now.
      pool.consume_and_return()
      if handle is not None or decoded.install_handle is not None:
        decoded = BoundaryMessage(
          message_type=decoded.message_type,
          channel=decoded.channel,
          direction=decoded.direction,
          fields=decoded.fields,
          message_seq=decoded.message_seq,
          install_handle=handle,
        )
      if self._exec_bound and decoded.message_type == "RESET_PHASE_ACK":
        rphase = decoded.fields.get("phase")
        if rphase in ("INVALIDATE_RESIDENCY", 4):
          rgen = int(decoded.fields["run_generation"])
          if self._last_inv_run_gen is None or rgen > self._last_inv_run_gen:
            counters = self.abi.v4_echo_counters()
            if counters is not None:
              mask = int(counters["inv_epoch_mask"])
              updated: dict[tuple[int, int, int, int], bytes] = {}
              for (pid, ver, ep, slot_addr), digest in self._result_hashes.items():
                slot = int(slot_addr) // 4096
                if (mask >> slot) & 1:
                  updated[(pid, ver, ep + 1, slot_addr)] = digest
                  self._active_slot_epochs[slot] = ep + 1
                else:
                  updated[(pid, ver, ep, slot_addr)] = digest
              self._result_hashes = updated
              self._last_inv_mask = mask
            self._last_inv_run_gen = rgen
      self._inbound.append(decoded)
      return
    self._t2g_partial[ch] = _InMessage(decoded, declared)

  def _record_incomplete_fatal(self, cycle: int, st: cn_abi.CnStatus) -> None:
    pending: list[dict[str, Any]] = []
    for ch in wire.CHANNELS:
      inflight = self._g2t_inflight[ch]
      if inflight is not None and not inflight.done:
        pending.append(
          {
            "channel": ch,
            "state": "in_flight_unaccepted",
            "message_type": inflight.message.message_type,
            "message_seq": inflight.message.message_seq,
            "payload_bytes": len(inflight.message.payload),
            "payload_bytes_accepted": inflight.payload_bytes_accepted(),
            "payload_hex": inflight.message.payload.hex(),
          }
        )
      for queued in self._g2t_queues[ch]:
        pending.append(
          {
            "channel": ch,
            "state": "queued_outbox",
            "message_type": queued.message.message_type,
            "message_seq": queued.message.message_seq,
            "payload_bytes": len(queued.message.payload),
            "payload_bytes_accepted": 0,
            "payload_hex": queued.message.payload.hex(),
          }
        )
      partial = self._t2g_partial[ch]
      if partial is not None:
        pending.append(
          {
            "channel": ch,
            "state": "t2g_partial_blob",
            "message_type": partial.message.message_type,
            "message_seq": partial.message.message_seq,
            "payload_bytes": partial.declared,
            "payload_bytes_received": len(partial.body),
            "partial_payload_hex": bytes(partial.body).hex(),
          }
        )
    doc = {
      "schema": "cn_incomplete/v2",
      "verdict": "INCOMPLETE_FATAL",
      "tile_id": self._tile_id,
      "backend_kind": self.backend_kind,
      "cycle": cycle,
      "fatal_code": int(st.fatal_code),
      "posedge_count": int(st.posedge_count),
      "setup_total": int(st.setup_total),
      "setup_committed": int(st.setup_committed),
      "retire_records_collected": int(st.retire_records),
      "retire_records_undrained": len(self._retirements),
      "pending_set": pending,
    }
    self.fatal_incomplete = doc
    if self._incomplete_out_dir is not None:
      self._incomplete_out_dir.mkdir(parents=True, exist_ok=True)
      (self._incomplete_out_dir / "incomplete_fatal.json").write_text(
        json.dumps(doc, indent=2, sort_keys=True) + "\n"
      )

  def attach_observer(self, observer: Callable[[TickObservation], None] | None) -> None:
    """Attach (or detach with `None`) a read-only per-tick observer.

    The observer is called once per step after the tick's records were processed and before the
    step returns or raises, so a fatal tick keeps its P1 facts. It must not mutate anything it is
    handed; an exception it raises is recorded in `observer_errors` and never changes the step.
    """
    self._observer = observer
    self._obs_g2t.clear()
    self._obs_records.clear()
    self._obs_t2g_body.clear()

  def _notify_observer(
    self,
    cycle: int,
    presented: tuple[tuple[str, bytes], ...],
    program_gated: bool,
    withheld: tuple[tuple[str, int], ...],
  ) -> None:
    observer = self._observer
    if observer is None:
      return
    observation = TickObservation(
      cycle=cycle,
      posedge=self._last_posedge,
      program_input_gated=program_gated,
      presented=presented,
      g2t_accepted=tuple(self._obs_g2t),
      records=tuple(self._obs_records),
      t2g_body=tuple(self._obs_t2g_body),
      withheld=withheld,
    )
    self._obs_g2t.clear()
    self._obs_records.clear()
    self._obs_t2g_body.clear()
    try:
      observer(observation)
    except Exception as exc:  # observation is evidence, never a participant in the step
      if len(self.observer_errors) < 64:
        self.observer_errors.append(f"cycle {cycle}: {type(exc).__name__}: {exc}")

  def retire_external_events(self, events: set[str] | tuple[str, ...]) -> None:
    _ = events

  def request_cancel(self, cycle: int) -> None:
    _ = cycle

  @property
  def bound_exec_projections(self) -> tuple[CuExecProjection, ...]:
    return self._exec_projections if self._exec_bound else ()

  def _begin(self) -> None:
    if self._exec_projections:
      bind_exec_session(
        self.abi,
        self._exec_projections,
        cfg=self._make_cfg(),
        target=self._exec_target,
        receipt_sha256=self._exec_receipt_sha256,
      )
      self._exec_bound = True
      self._vme_results.clear()
    else:
      self.abi.begin(self._make_cfg(), self._setups)

  def reset(self) -> None:
    self.close()
    self.abi = cn_abi.load(self.abi.path)
    self._begin()
    if self._vme_enabled:
      try:
        self._attach_vme()
      except cn_abi.CnAbiError:
        self.abi.destroy()
        raise
    self.slot_specs = self.abi.layout()
    for q in self._g2t_queues.values():
      q.clear()
    for ch in wire.CHANNELS:
      self._g2t_inflight[ch] = None
      self._t2g_partial[ch] = None
    self._t2g_ready_override.clear()
    self._inbound.clear()
    self._retirements.clear()
    self._tx_seq.clear()
    for ch in wire.CHANNELS:
      self._t2g_expect_seq[ch] = 0
    self.t2g_seq_gap_seen = 0
    self.t2g_seq_gaps.clear()
    self.credits.reset()
    self._last_step_cycle = None
    self._last_posedge = int(self.abi.status().posedge_count)
    self._obs_g2t.clear()
    self._obs_records.clear()
    self._obs_t2g_body.clear()
    self._obs_setup_committed = 0
    self._last_inv_run_gen = None
    self._last_inv_mask = 0
    self._result_hashes = {
      (i.program_id, i.program_version, i.program_epoch, i.slot_address): i.package_hash
      for p in self._exec_projections
      for i in (p.identity,)
    }
    self._active_slot_epochs = {
      int(i.slot_address) // 4096: int(i.program_epoch)
      for p in self._exec_projections
      for i in (p.identity,)
    }
    self.fatal_incomplete = None

  def close(self) -> None:
    self._exec_bound = False
    self.abi.destroy()

  def credit_invariant_holds(self) -> bool:
    return self.credits.conserved()

  def snapshot(self) -> dict[str, Any]:
    st = self.abi.status()
    snap: dict[str, Any] = {
      "tile_id": self._tile_id,
      "backend_kind": self.backend_kind,
      "tick_count": int(st.tick_count),
      "posedge_count": int(st.posedge_count),
      "fatal_code": int(st.fatal_code),
      "proto_err": int(st.proto_err),
      "staged_pending": int(st.staged_pending),
      "setup_total": int(st.setup_total),
      "setup_committed": int(st.setup_committed),
      "retire_records": int(st.retire_records),
      "g2t_accepted_seq": {ch: self.g2t_accepted_seq(ch) for ch in wire.CHANNELS},
      "credits": self.credits.snapshot(),
      "fatal_incomplete": self.fatal_incomplete,
    }
    if self._vme_enabled:
      vst = self.abi.vme_status()
      snap["vme"] = {
        "setup_total": int(vst.setup_total),
        "setup_attached": int(vst.setup_attached),
        "policy_streams_complete": int(vst.policy_streams_complete),
        "range_streams_complete": int(vst.range_streams_complete),
        "policy_words_handshaken": int(vst.policy_words_handshaken),
        "range_beats_handshaken": int(vst.range_beats_handshaken),
        "policy_active": int(vst.policy_active),
        "ranges_active": int(vst.ranges_active),
        "results_observed": int(vst.results_observed),
        "results_pending": len(self._vme_results),
      }
    return snap
