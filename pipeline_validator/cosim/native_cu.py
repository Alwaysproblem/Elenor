"""One real CU Tile. Scenarios select pinned schedules, never DUT operations or results."""

from __future__ import annotations

import ctypes
import hashlib
import json
import sys
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from typing import Any
from uuid import uuid4

from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError, fail, read_pair
from hardware.coral_nexus.verification.checkers.cu_regrade import (
  REJECT_KINDS,
  check_pipeline_replay,
  compare_quad,
  grade_n1,
  grade_results,
  quad_hold,
  regrade_inputs,
  resolve_overlap_inject,
  retirement_identity,
)

from ..memory.allocator import MemoryInvariantError
from ..memory.byte_store import ByteStore
from ..package import parse_strict
from ..package.cu_operand import operand_stream
from ..package.cu_progress import R5_SELECTION_VERSION, _form
from ..runtime.program_table import ProgramIdentity
from . import abi, wire
from .admission import AdmissionState, AdmissionTicket
from .cu_capture import (
  N1_LIMITS,
  admission_record,
  emit_v4_w1_event,
  evidence_digests,
  file_sha256,
  save_window,
  scoped_v4_probe_env,
  start_passive,
  start_passive_v4,
)
from .cu_exec_abi import CuExecSession
from .cu_execution import CuProgram
from .cu_launch import CuSchedule, prepare_inputs, prepare_v4_launch
from .cu_tasks import check_reservation, check_task_events, output_bindings, private_storage, task_flags
from .cu_terminals import TerminalJournal
from .native_vme_dual import check_retirements, collect_dispatches
from .reset_phase import ResetPhaseError
from .rtl_backend import RtlTileBackend, TickObservation
from .run import (
  EXIT_FAIL,
  EXIT_INCOMPLETE,
  EXIT_PASS,
  CosimInputError,
  _fault_records,
  _residual_pending,
  _write_json,
  drive_group,
)
from .rvv_store_guard import probe_session
from .tile_port import BoundaryMessage, CuLastUseReceipt

BOUNDARY_SCHEMA = "cn_cu_workload_boundary/v1"
_BOUNDARY_MAX_TICKETS = 256
_BOUNDARY_MAX_BYTES = 64 << 20


class _Port(RtlTileBackend):
  """Journal complete accepted frames before Group service; delay only unpresented responses."""

  def __init__(
    self,
    program: CuProgram,
    library: Path,
    out: Path,
    injection: dict,
    *,
    receipt_sha256: str | None = None,
    record_boundary: bool = False,
    max_boundary_beats: int = 65536,
    max_boundary_bytes: int = _BOUNDARY_MAX_BYTES,
  ):
    self.requests: list[dict] = []
    self.task_events: list[dict] = []
    self.delays: list[dict] = []
    self._delay = injection.get("edges", 0)
    self._direction = injection.get("kind") == "delay_write"
    self._span = None
    if "l2_offset" in injection:
      start = injection["l2_offset"]
      self._span = (start, start + injection["byte_length"])
    self._pending: dict[int, dict] = {}
    self._delay_ctx: int | None = injection.get("ctx_slot")
    self._delay_handle: str | None = injection.get("handle")
    self._index = next((v["index"] for v in program.descriptors if v["handle"] == self._delay_handle), None)
    self._cycle = 0
    self.withheld = 0
    self._record_boundary = record_boundary
    self._max_boundary_beats = max_boundary_beats
    self._max_boundary_bytes = max_boundary_bytes
    self._b_edge = 0
    self._b_sampled = 0
    self._b_error = ""
    self._b_beats = 0
    self._b_messages: list[dict[str, Any]] = []
    self._b_last_header: dict[tuple[str, str], dict[str, Any]] = {}
    self._b_routes: list[dict[str, Any]] = []
    self._b_route_base: int = 0
    self._b_tickets: dict[int, dict[str, Any]] = {}
    self._b_tickets_prev: list[dict[str, Any]] = []
    self._b_reply_queue: list[dict[str, Any]] = []
    self.probe_bind_reject_edge: int | None = None
    self._port_reset_count: int = 0
    super().__init__(
      0,
      library=library,
      is_unit_stub=False,
      exec_projections=program.projections,
      exec_target=program.target,
      exec_receipt_sha256=receipt_sha256,
      incomplete_out_dir=out,
      g2t_not_before=self._not_before,
    )
    self._b_handle = self.abi._sim
    self.terminal = TerminalJournal(injection, self.slot_specs) if "trigger" in injection else None
    self.attach_observer(self._observe)

  def _record_beat(
    self, direction: str, channel: str, data: bytes, body: bool, handle: int | None = None
  ) -> None:
    self._b_beats += 1
    if self._b_beats > self._max_boundary_beats:
      self._b_error = "boundary beat overflow"
      return
    link = (direction, channel)
    if body:
      self._b_last_header[link].setdefault("body", []).append([self._b_edge, data.hex()])
      return
    header = wire.unpack(data, (wire.CHANNELS.index(channel), wire.DIRS.index(direction)))
    row: dict[str, Any] = {
      "edge": self._b_edge,
      "type": header.message,
      "seq": header.message_seq,
      "fields": {k: v.hex() if isinstance(v, bytes) else v for k, v in header.values.items()},
    }
    if handle is not None:
      row["install_handle"] = handle
    self._b_messages.append(row)
    self._b_last_header[link] = row

  def send(self, msg: BoundaryMessage) -> bytes:
    header = super().send(msg)
    if self._record_boundary and not self._b_error and msg.message_type == "MEM_RSP":
      if len(self._b_reply_queue) >= self._max_boundary_beats:
        self._b_error = "boundary response overflow"
      else:
        self._b_reply_queue.append({"edge": self._b_edge, "header": header.hex()})
    return header

  def _observe(self, tick: TickObservation) -> None:
    self._cycle = tick.cycle
    if self._record_boundary and not self._b_error:
      if tick.posedge != self._b_edge + 1 or self._b_edge != self._b_sampled or tick.posedge >= 1 << 32:
        self._b_error = "non-contiguous DUT session or missing Group sample"
      else:
        self._b_edge = tick.posedge
        for i, rec in enumerate(tick.records):
          if rec.is_t2g:
            handle = rec.metadata_value if rec.metadata_kind == abi.CN_META_INSTALL_HANDLE else None
            self._record_beat("T2G", self._ch_by_slot[rec.slot_id][0], rec.data, i in tick.t2g_body, handle)
        for beat in tick.g2t_accepted:
          self._record_beat("G2T", beat.channel, beat.beat, beat.beat_index != 0)
    if self.terminal is not None:
      self.terminal.observe(tick)
    self.withheld += sum(ch == "MEMORY" for ch, _ in tick.withheld)
    if self._pending:
      for beat in tick.g2t_accepted:
        if beat.message_type != "MEM_RSP" or beat.beat_index or not beat.not_before:
          continue
        delay = self._pending.pop(beat.message_seq)
        if beat.not_before != delay["release"] or tick.cycle < beat.not_before:
          fail("wrong release of withheld MEMORY header")
        delay.update(accepted=tick.cycle, edge=tick.posedge)

  def after_step_boundary(self, cycle: int, group: Any) -> None:
    if not self._record_boundary or self._b_error:
      return
    if (
      self._b_handle is not self.abi._sim
      or group.boundary_ports.get(0) is not self
      or cycle != self._cycle
      or self._b_sampled + 1 != self._b_edge
    ):
      self._b_error = "boundary observer detached from live Tile or Group step"
      return
    self._b_sampled = self._b_edge
    epoch_routes = len(self._b_routes) - self._b_route_base
    if group._route_sequence != epoch_routes:
      for route in group._grid_routes.values():
        if route.ready_seq < epoch_routes:
          continue
        trace = group._role_trace[route.event_id]
        if (
          route.ready_seq != epoch_routes
          or trace.start_cycle != cycle
          or len(self._b_routes) >= _BOUNDARY_MAX_TICKETS
          or 0 not in route.expected
        ):
          self._b_error = "missing Grid registration or boundary route overflow"
          return
        self._b_routes.append(
          {
            "task_key": group.admission._task_key(route.expected[0]).to_wire_fields(),
            "ctx_slot": route.binding.context_id,
            "route_seq": route.ready_seq,
            "enqueue_edge": self._b_edge,
            "group_cycle": cycle,
          }
        )
        epoch_routes += 1
    for ticket in group.admission.tickets.values():
      row = self._b_tickets.get(ticket.txn_id)
      if row is None:
        if (
          ticket.created_cycle != cycle
          or len(self._b_tickets_prev) + len(self._b_tickets) >= _BOUNDARY_MAX_TICKETS
        ):
          self._b_error = "missing ticket enqueue or boundary ticket overflow"
          return
        row = {
          "txn_id": ticket.txn_id,
          "plan_seq": ticket.stage_seq["TASK_PLAN"],
          "plan_enqueue_edge": self._b_edge,
          "route_seq": ticket.route.ready_seq,
          "task_key": ticket.key.to_wire_fields(),
        }
        self._b_tickets[ticket.txn_id] = row
      if not ticket.program_ref_owned or "accepted_edge" in row:
        continue
      if "acquire_edge" in row and not ticket.accepted:
        continue
      fields = ticket.bind_program
      digest = fields["package_hash"]
      if not isinstance(digest, bytes):
        self._b_error = "missing PROGRAM binding digest"
        return
      identity = ProgramIdentity(int(fields["program_id"]), int(fields["version"]), digest)
      view = group.program_table.view(identity, ticket.tile_id)
      if view is None or not view.refs or view.invalidate_sent:
        self._b_error = "missing live PROGRAM reference"
        return
      if "acquire_edge" not in row:
        row.update(
          acquire_edge=self._b_edge,
          pending=ticket.program_wire_ready_required,
          acquire_handle=view.local_handle,
          completion_id=view.completion_id,
        )
      if ticket.accepted:
        if view.completion_id != row["completion_id"]:
          self._b_error = "residency changed between BIND and FINAL"
          return
        row.update(
          accepted_edge=self._b_edge,
          ctx_slot=ticket.ctx_slot,
          ctx_generation=ticket.ctx_generation,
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

  def begin_next_group_epoch(self) -> None:
    """Preserve prior-epoch boundary tickets across quiescent Group.reset() on the same DUT."""
    if not self._record_boundary:
      return
    # TileGroup._route_sequence stays monotonic across Group.reset(); only tickets reset.
    self._b_tickets_prev.extend(self._b_tickets.values())
    self._b_tickets.clear()

  def save_boundary(self, dest: Path) -> None:
    if not self._record_boundary:
      return
    if self._b_error or self.observer_errors:
      raise CaptureError("INCOMPLETE", self._b_error or self.observer_errors[0])
    if self._b_handle is None or self._b_handle is not self.abi._sim or self._b_sampled != self._b_edge:
      raise CaptureError("INCOMPLETE", "missing live boundary session endpoint")
    data = {
      "schema": BOUNDARY_SCHEMA,
      "session": hashlib.sha256((dest / "manifest.json").read_bytes()).hexdigest(),
      "last_edge": self._b_sampled,
      "beat_count": self._b_beats,
      "routes": self._b_routes,
      "tickets": [*self._b_tickets_prev, *self._b_tickets.values()],
      "reply_queue": self._b_reply_queue,
      "messages": self._b_messages,
    }
    encoded = json.dumps(data, separators=(",", ":"), sort_keys=True).encode() + b"\n"
    if len(encoded) > self._max_boundary_bytes:
      raise CaptureError("INCOMPLETE", "boundary byte overflow")
    (dest / "boundary.json").write_bytes(encoded)

  def pop_retirement(self) -> abi.NativeRetirement | None:
    record = super().pop_retirement()
    if record is not None and self.terminal is not None:
      self.terminal.retired(record)
    return record

  def reset(self) -> None:
    self._port_reset_count += 1
    super().reset()

  def pop_inbound(self):
    msg = super().pop_inbound()
    if msg is not None and msg.message_type == "MEM_REQ":
      self.requests.append({**msg.fields, "payload_hex": msg.payload.hex()})
    elif msg is not None and msg.message_type in ("PHASE_SIGNAL", "RETIRE_READY", "TASK_COMPLETION"):
      self.task_events.append({"type": msg.message_type, "cycle": self._cycle, "fields": msg.fields})
    return msg

  def _not_before(self, msg) -> int:
    if self._delay and msg.message_type == "MEM_RSP":
      txn = msg.fields["txn_id"]
      req = next((r for r in reversed(self.requests) if r["txn_id"] == txn), None)
      if (
        req is not None
        and req["binding_id"] == self.delay_binding
        and bool(req["mem_op"]) == self._direction
        and (self._delay_ctx is None or req["ctx_slot"] == self._delay_ctx)
      ):
        if self._span is not None:
          start, end = self._span
          if not start <= req["binding_offset"] <= end - req["length"]:
            return 0
        first = self._cycle + 1
        delay = {"segment": txn, "first": first, "release": first + self._delay}
        if self._span is not None:
          # Follow the actual header through P1, even if a queued response
          # could not reach the head until after its not-before deadline.
          delay["message_seq"] = msg.message_seq
          self._pending[msg.message_seq] = delay
        self.delays.append(delay)
        return first + self._delay
    return 0

  delay_binding: int | None = None

  def closure_pending(self) -> bool:
    fn = getattr(self.abi._lib, "bp_cu_closure_pending_v1", None)
    if fn is None:
      raise CaptureError("INCOMPLETE", "missing CU endpoint observation")
    fn.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
    fn.restype = ctypes.c_int
    pending = ctypes.c_uint32()
    if fn(self.abi._sim, ctypes.byref(pending)) != abi.CN_OK:
      raise CaptureError("INCOMPLETE", "CU endpoint observation rejected")
    return bool(pending.value)

  def check_delay(self) -> None:
    if self._delay and (not self.delays or not self.withheld):
      fail("scheduled memory backpressure did not reach the link")
    if self._span is not None and (self._pending or self.withheld < self._delay):
      fail("incomplete pipeline input delay or missing P1 acceptance")


def _require_policy(program: CuProgram, library: Path) -> dict:
  handle = abi.load(library)
  try:
    session = CuExecSession(handle, target=program.target)
    session.bind(
      program.projections,
      cfg=abi.CnBeginCfg(tile_count=1, inject_abort_at_tick=-1, inject_fatal_at_tick=-1),
    )
    before = handle.status()
    refusal = handle.exec_drive([])
    if refusal != abi.CN_ERR_STATE or bytes(before) != bytes(handle.status()) or before.posedge_count:
      fail("unattached handle accepted a drive or advanced")
    return {
      "kind": "missing_policy",
      "drive_rc": refusal,
      "posedge_count": before.posedge_count,
      "verdict": "REJECTED_BEFORE_DRIVE",
    }
  finally:
    handle.destroy()


def _exercise(port: _Port, kind: str, action: int, operand: int, hold: int) -> None:
  if not 0 <= action < 32 or not 0 <= operand < 1 << 32 or not 0 <= hold < 1 << 32:
    raise CosimInputError("CU stimulus exceeds its native field")
  fn = getattr(port.abi._lib, "bp_cu_exercise_v1", None)
  if fn is None:
    raise CaptureError("INCOMPLETE", "no CU verification stimulus provider")
  fn.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32]
  fn.restype = ctypes.c_int
  if fn(port.abi._sim, kind.encode(), action, operand, hold) != abi.CN_OK:
    raise CosimInputError("rejected CU stimulus")


def _check_program_retirements(retirements, admissions, programs: dict[int, CuProgram]) -> None:
  """Do not let the other slot's valid text legitimize a crossed PC or an unowned retirement."""
  by_ctx: dict[int, list] = {ctx: [] for ctx in programs}
  for item in retirements:
    ctx = item[1].field("ctx_slot")
    if ctx not in by_ctx:
      fail("retirement from an unscheduled Context")
    by_ctx[ctx].append(item)
  for ctx, rows in by_ctx.items():
    selected = programs[ctx]
    stats, errors = check_retirements(rows, admissions, selected.image.text, selected.setup.text_base)
    if errors or ctx not in stats:
      fail(f"ctx{ctx}: missing or invalid sealed retirement: {errors}")


def _run(
  program: CuProgram,
  library: Path,
  identity: dict,
  inputs: dict[str, bytes],
  budget: int,
  inject: dict,
  stream: bool,
  directory: Path,
  normal: Path | None,
  *,
  programs: dict[int, CuProgram] | None = None,
  receipt_sha256: str | None = None,
  edge_limits: dict[str, int] | None = None,
  probe_limits: dict[str, dict[str, int]] | None = None,
  include_rvv: bool = False,
  record_boundary: bool = False,
) -> dict:
  """Drive a loaded schedule. Neither expected bytes nor their names are execution inputs."""
  writable = output_bindings(program)
  directory.mkdir(parents=True)
  kind = inject.get("kind")
  reject = kind in REJECT_KINDS
  instances = program.target["capabilities"]["physical_instance_count"]
  multi = instances > 1
  table_version = program.projections[0].table_version
  v4 = table_version == 4
  directed = table_version not in (3, 4)
  selection = (
    not directed
    and not v4
    and (
      program.image.view["binding_manifest"]["kernels"][0]["cu_progress"]["version"] == R5_SELECTION_VERSION
    )
  )
  dispatches: dict[int, tuple[int, int]] = {}
  for ordinal, _, role in collect_dispatches(program.entry):
    if role.context_id is None or role.context_id in dispatches:
      raise CosimInputError("CU execution requires a unique pin per dispatch")
    dispatches[role.context_id] = (ordinal, role.role_id)
  if programs is None:
    if program.slots_by_context is not None:
      raise CosimInputError("a composite schedule requires per-Context program identities")
    selected = dict.fromkeys(dispatches, program)
  else:
    if programs.keys() != dispatches.keys() or program.slots_by_context != {
      c: p.slot for c, p in programs.items()
    }:
      raise CosimInputError("per-Context program identities disagree with scheduled slots")
    selected = programs
  setups = {ctx: p.setup for ctx, p in selected.items()}
  slot_counts = {p.slot: 0 for p in selected.values()}
  for p in selected.values():
    slot_counts[p.slot] += 1
  passive_nonce = uuid4().hex if (v4 and normal is not None) else None
  probe_env_cm = (
    scoped_v4_probe_env(
      directory / "probe" if (normal is not None and include_rvv) else None, passive_nonce
    )
    if v4
    else nullcontext()
  )
  max_b_beats = max(65536, int(edge_limits["max_edges"])) if edge_limits is not None else 65536
  with probe_env_cm:
    port = _Port(
      program,
      library,
      directory,
      inject,
      receipt_sha256=receipt_sha256,
      record_boundary=record_boundary,
      max_boundary_beats=max_b_beats,
    )
    store = ByteStore()
    try:
      first = int(port.abi.status().posedge_count) + 1
      if normal is not None:
        limits = (
          edge_limits
          if edge_limits is not None
          else N1_LIMITS
          | {
            "max_edge_records": instances * N1_LIMITS["max_edge_records"],
            "max_total_bytes": instances * N1_LIMITS["max_total_bytes"],
            "max_row_bytes": instances * N1_LIMITS["max_row_bytes"],
          }
        )
        if v4:
          start_passive_v4(
            port.abi, directory, normal, identity, limits, stream_limits=probe_limits, nonce=passive_nonce
          )
        else:
          start_passive(port.abi, directory, normal, identity, limits)
      if reject or kind == "overlap":
        _exercise(port, inject["stimulus"], inject["action"], inject["operand"], inject.get("hold", 0))
      elif kind == "hold_drain":
        # The same verification input can stall consumption of a matching MAC
        # or drain. Only E2 chooses the owner, never the host or the instance ID.
        _exercise(port, "hold_consume", inject["action"], inject["operand"], inject["hold"])
      elif inject.get("trigger") == "stale_a2":
        _exercise(port, "stale_generation", inject["action"], 0, 0)
      group, prepared, cycle = program.launch(port, store, inputs, budget)
      admissions: dict[tuple[int, int], dict] = {}
      reservations: list[dict] = []
      compensating: dict[int, AdmissionTicket] = {}
      storage: list[dict] = []
      pins: list[dict] = []
      used: set[str] = set()
      seen_tickets: dict[int, AdmissionTicket] = {}
      emitted_w1: dict[int, set[str]] = {}
      pair_cap = int(program.target["capabilities"]["physical_instance_count"])
      term_cap = int(program.target["capabilities"]["action_and_event_budgets"]["terminal_capacity"])

      def _emit_group_w1(ticket: AdmissionTicket, ev_kind: str, host_cycle: int, machine: Any) -> None:
        if not (v4 and normal is not None):
          return
        marks = emitted_w1.setdefault(ticket.txn_id, set())
        if ev_kind in marks:
          return
        marks.add(ev_kind)
        snap = machine.admission.cu_budget_snapshot(ticket.tile_id)
        res_pairs = int(snap["used_pairs"]) if snap is not None else 0
        res_terms = int(snap["used_terminals"]) if snap is not None else 0
        ctx_key = ticket.ctx_slot if ticket.ctx_slot is not None else (ticket.route.binding.context_id or 0)
        epoch = setups[ctx_key].program_epoch if ctx_key in setups else program.setup.program_epoch
        owner_doc = {
          "ctx_slot": int(ctx_key),
          "ctx_generation": int(ticket.ctx_generation or 0),
          "task_key": dict(ticket.key.to_wire_fields()),
        }
        emit_v4_w1_event(
          port.abi,
          link_beat=None,
          owner=owner_doc,
          event_kind=ev_kind,
          program_epoch=epoch,
          ticket_key=ticket.txn_id,
          reserved_pairs=res_pairs,
          free_pairs=max(0, pair_cap - res_pairs),
          reserved_terminals=res_terms,
          free_terminals=max(0, term_cap - res_terms),
          phase_grant_mask=0,
          last_use_locked=1 if ticket.last_use_locked else 0,
          host_cycle=host_cycle,
        )

      def observe(_cycle, machine):
        if record_boundary:
          port.after_step_boundary(_cycle, machine)
        live_txns = {t.txn_id for t in machine.admission.tickets.values()}
        for txn_id, prev_ticket in list(seen_tickets.items()):
          if prev_ticket.accepted and (txn_id not in live_txns or prev_ticket.completed_cycle is not None):
            _emit_group_w1(prev_ticket, "group_retire", _cycle, machine)
        for ticket in machine.admission.tickets.values():
          if ticket.txn_id not in seen_tickets:
            seen_tickets[ticket.txn_id] = ticket
            _emit_group_w1(ticket, "group_plan", _cycle, machine)
          if ticket.last_use_locked and ticket.last_use_receipt is not None:
            _emit_group_w1(ticket, "group_last_use_receipt", _cycle, machine)
            _emit_group_w1(ticket, "group_last_use_ack", _cycle, machine)
          if not directed and ticket.state is AdmissionState.COMPENSATE and ticket.cu_budget is not None:
            # A stale HOLD can consume a real W1 charge without ever becoming an admission.
            # Retain that ticket through its keyed rollback ACK, not just the retry count.
            compensating[ticket.txn_id] = ticket
            _emit_group_w1(ticket, "group_rollback", _cycle, machine)
          key = (ticket.ctx_slot, ticket.ctx_generation)
          if ticket.accepted and key not in admissions and ticket.arena_alloc_gen is not None:
            record = admission_record(ticket)
            if (
              ticket.ctx_slot not in dispatches
              or dispatches[ticket.ctx_slot] != (ticket.key.dispatch_ordinal, ticket.route.binding.role_id)
              or any(ctx == ticket.ctx_slot for ctx, _ in admissions)
            ):
              fail("Task admitted outside its unique pinned dispatch")
            admissions[key] = record
            live = machine.admission.cu_budget_snapshot(ticket.tile_id)
            bound = selected[ticket.ctx_slot]
            setup = setups[ticket.ctx_slot]
            pairs = bound.image.view["binding_manifest"]["kernels"][0]["setup_policy"]["task_pairs"]
            check_reservation(live, record["owner"], setup, program.target, pairs, ticket.txn_id)
            _emit_group_w1(ticket, "group_admit", _cycle, machine)
            if directed and len(admissions) == len(dispatches):
              holders = [row["owner"] for row in live["holders"]]
              if len(holders) != len(dispatches) or any(
                r["owner"] not in holders for r in admissions.values()
              ):
                fail("pinned Tasks never held their W1 capacity simultaneously")
            if multi or v4:
              storage.extend(private_storage(ticket, used))
              # A shared pending install and a later warm hit are both legal, but
              # each accepted ticket must own a distinct reference to this image.
              view = machine.program_table.view(prepared.images[bound.slot], ticket.tile_id)
              if v4:
                admitted = sum(
                  h.get("state") == "accepted" and h["package_hash"] == setup.package_hash.hex()
                  for h in live["holders"]
                )
              else:
                admitted = sum(h["package_hash"] == setup.package_hash.hex() for h in live["holders"])
              if (
                view is None
                or not ticket.program_ref_owned
                or view.epoch != setup.program_epoch
                or view.slot_address != setup.slot_address
                or view.bytes_served != setup.text_bytes
                or not admitted <= view.refs <= slot_counts[bound.slot]
                or ticket.bind_program != {**view.identity.wire_fields(), "program_epoch": view.epoch}
              ):
                fail("accepted Task without its own Loader-verified PROGRAM reference")
              ready = machine.program_ready_wire_seq(ticket.tile_id, view.identity, view.epoch)
              if ready is None or ready > port.g2t_accepted_seq("PROGRAM"):
                fail("accepted Task before PROGRAM_READY crossed the link")
              pin_row: dict[str, Any] = {
                "owner": record["owner"],
                "ready_seq": ready,
                "refs": view.refs,
                "bytes_served": view.bytes_served,
                "slot_address": view.slot_address,
                "epoch": view.epoch,
              }
              if v4:
                pin_row.update(
                  slot=bound.slot,
                  program_id=setup.program_id,
                  version=setup.program_version,
                  package_hash=setup.package_hash.hex(),
                )
              pins.append(pin_row)
            reservations.append(live)
            if (port._delay_handle is not None or port._index is not None) and (
              port._delay_ctx is None or ticket.ctx_slot == port._delay_ctx
            ):
              delay_idx = (
                next((v["index"] for v in bound.descriptors if v["handle"] == port._delay_handle), None)
                if port._delay_handle is not None
                else None
              )
              if delay_idx is None:
                delay_idx = port._index
              if delay_idx is not None:
                port.delay_binding = next(
                  b["binding_id"] for b in record["bindings"] if b["desc_index"] == delay_idx
                )
        if port.terminal is not None:
          port.terminal.after_step(_cycle, machine, admissions)

      window = drive_group(
        group,
        {0: port},
        cycle,
        budget,
        after_step=observe,
        closure_pending=port.closure_pending if multi else None,
      )
      if v4 and normal is not None:
        live_txns = {t.txn_id for t in group.admission.tickets.values()}
        for txn_id, prev_ticket in seen_tickets.items():
          if prev_ticket.accepted and (txn_id not in live_txns or prev_ticket.completed_cycle is not None):
            _emit_group_w1(prev_ticket, "group_retire", window.end_cycle, group)
      if window.incomplete is not None:
        _write_json(directory / "incomplete.json", window.incomplete)
        (directory / "retirements.jsonl").write_bytes(window.retire_bytes())
        diagnostic = {"requests": port.requests, "task_events": port.task_events}
        if port.terminal is not None:
          diagnostic.update(port.terminal.services(group, port, window), faults=_fault_records(group))
        _write_json(directory / "services.json", diagnostic)
        raise CaptureError("INCOMPLETE", str(window.incomplete["verdict"]))
      faults = _fault_records(group)
      residual = _residual_pending(group, {0: port})
      if port.observer_errors or residual or len(admissions) != len(dispatches):
        raise CaptureError("INCOMPLETE", f"admission or closure: {port.observer_errors} {residual}")
      final = group.admission.cu_budget_snapshot(port.tile_id)
      if (
        final is None
        or final["holders"]
        or final["used_pairs"]
        or final["used_terminals"]
        or final["reserves"] != final["releases"]
        or final["reserves"] != len(reservations) + len(compensating)
      ):
        fail("W1 capacity reservation or release imbalance")
      rolled_back = []
      for ticket in compensating.values():
        if (
          ticket.state is not AdmissionState.COMPENSATED or ticket.cu_budget is not None or ticket.accepted
        ):
          fail("pre-FINAL W1 charge never returned")
        rolled_back.append(
          {
            "txn_id": ticket.txn_id,
            "ctx_slot": ticket.ctx_slot,
            "task_key": ticket.key.to_wire_fields(),
            "resolved": ticket.resolved,
          }
        )
      if programs is not None:
        _check_program_retirements(window.retirements, admissions, programs)
      flags = []
      outputs = {}
      for name, expected in inputs.items():
        b = program.bindings[name]
        if store.read_hbm(b.base_iova, b.size_bytes) != expected:
          fail("input canary changed")
      # Capture an unperturbed selector fault without deciding its legitimacy here.
      # Only paired replay can attribute it to a particular loaded input and submit.
      selection_fault = selection and not inject and group.sequencer.faulted
      if port.terminal is not None or reject or selection_fault:
        if port.terminal is not None:
          if port.read_vme_result() is not None:
            fail("cancelled Task emitted a successful flag snapshot")
        elif (
          not group.sequencer.faulted
          or len(faults) != 1
          or faults[0]["code"] != "INVALID_DESCRIPTOR"
          or (not selection and port.requests)
          or any(r["mem_op"] for r in port.requests)
          or port.read_vme_result() is not None
        ):
          fail(f"expected pre-accept descriptor rejection, got {faults}, requests={len(port.requests)}")
        # A blocked or cancelled transfer cannot initialize any writable byte.
        for views in writable.values():
          for binding in views.values():
            if any(store._read_relaxed("hbm", binding.base_iova, binding.size_bytes)[1]):
              fail("rejected or cancelled transfer wrote output bytes")
      else:
        if faults or group.sequencer.faulted:
          fail(f"unexpected DUT fault: {faults}")
        if programs is None:
          image = program.image
          base = image.view["image"]["link_layout"]["text_base"]
          stats, errors = check_retirements(window.retirements, admissions, image.text, base)
          if errors or stats.keys() != dispatches.keys():
            fail(f"missing or invalid sealed retirement: {errors}")
        results = []
        while (result := port.read_vme_result()) is not None:
          results.append(result)
        flags = task_flags(results, admissions, setups)
        if multi or not directed:
          check_task_events(port.task_events, admissions)
        for views in writable.values():
          for label, b in views.items():
            try:
              outputs[label] = store.read_hbm(b.base_iova, b.size_bytes)
            except MemoryInvariantError as exc:
              fail(f"{label}: missing final HBM bytes: {exc}")
      port.check_delay()
      save_window(
        directory,
        passive=normal is not None,
        inputs=identity,
        admissions=list(admissions.values()),
        first_edge=first,
        window=window,
        flags=flags,
        outputs=outputs,
        nonce=passive_nonce,
      )
      if record_boundary:
        port.save_boundary(directory)
      capacity = {"admitted": reservations, "closed": final}
      if not directed:
        capacity["rolled_back"] = rolled_back
      report: dict[str, Any] = {
        "capacity": capacity,
        "requests": port.requests,
        "delays": port.delays,
        "withheld": port.withheld,
        "faults": faults,
        "retirements": len(window.retirements),
        "residual_pending": residual,
        "unclosed": window.unclosed,
        "cycles": window.end_cycle,
      }
      if v4:
        report["posedge_count"] = int(port.abi.status().posedge_count)
      if selection and reject:
        report["injection"] = inject
      if port.terminal is not None:
        report.update(port.terminal.services(group, port, window))
      if stream or port.terminal is not None or instances == 4 or programs is not None:
        report["retirement_identity_sha256"] = retirement_identity(window.retirements)
      if multi or not directed:
        report["task_events"] = port.task_events
      if multi or v4:
        released = group.admission.stats["program_references_released"]
        checked_slots = ("A", "B") if v4 else tuple(slot_counts)
        residents = (
          group.program_table.view(prepared.images[slot], port.tile_id)
          for slot in checked_slots
          if slot in prepared.images
        )
        if released != len(dispatches) or any(view is not None and view.refs for view in residents):
          fail("unbalanced PROGRAM references")
        report.update(private_l2=storage, program={"admitted": pins, "releases": released})
      _write_json(directory / "services.json", report)
      return report
    finally:
      port.close()


def _capture_error(out: Path, exc: CaptureError) -> int:
  if exc.verdict == "input_error":
    raise CosimInputError(str(exc)) from exc
  incomplete = exc.verdict == "INCOMPLETE"
  _write_json(
    out / ("incomplete.json" if incomplete else "report.json"), {"verdict": exc.verdict, "reason": str(exc)}
  )
  print(exc, file=sys.stderr)
  return EXIT_INCOMPLETE if incomplete else EXIT_FAIL


def run_inputs(doc: dict, scenario: Path, config: Path, library: Path | None, mask: int, out: Path) -> int:
  launch = prepare_inputs(doc, scenario, config, library, mask)
  policy = launch.program.image.view["binding_manifest"]["kernels"][0]["setup_policy"]
  # Neither the host extent nor a later overwrite reveals stray Frame byte enables.
  check_masks = "frame_reuse" in launch.progress or any(
    chain["family"] == "c048_tm12" for chain in policy["chains"]
  )
  try:
    for mode in ("normal", "passive"):
      capture = mode == "passive" and check_masks
      with probe_session(out / "probe") if capture else nullcontext():
        _run(
          launch.program,
          launch.library,
          launch.identity,
          launch.inputs,
          launch.budget,
          {},
          False,
          out / mode,
          out / "normal" if mode == "passive" else None,
          receipt_sha256=launch.receipt_sha256,
        )
    result = regrade_inputs(launch, out)
  except CaptureError as exc:
    return _capture_error(out, exc)
  _write_json(out / "report.json", result)
  # rc=0 and the run_end seal are reserved for externally graded PASS.
  return EXIT_FAIL


def run_v4_scenario(
  doc: dict[str, Any], scenario: Path, config: Path, library: Path | None, mask: int, out: Path
) -> int:
  """Execute one formal cn_cu_v4_onetile/v1 paired normal/passive capture without an oracle."""
  from hardware.coral_nexus.verification.checkers.cu_v4_regrade import regrade_v4_pair

  launch = prepare_v4_launch(doc, scenario, config, library, mask)
  try:
    baseline = _run(
      launch.program,
      launch.library,
      launch.identity,
      launch.inputs,
      launch.plan.max_cycles,
      {},
      False,
      out / "normal",
      None,
      programs=launch.programs,
      receipt_sha256=launch.plan.receipt_sha256,
      edge_limits=launch.plan.edge_limits,
      probe_limits=launch.plan.probe_limits,
      include_rvv=launch.plan.include_rvv,
      record_boundary=True,
    )
    actual = _run(
      launch.program,
      launch.library,
      launch.identity,
      launch.inputs,
      launch.plan.max_cycles,
      {},
      False,
      out / "passive",
      out / "normal",
      programs=launch.programs,
      receipt_sha256=launch.plan.receipt_sha256,
      edge_limits=launch.plan.edge_limits,
      probe_limits=launch.plan.probe_limits,
      include_rvv=launch.plan.include_rvv,
      record_boundary=True,
    )
    if baseline != actual:
      fail("observation changed the service transcript")
    result = regrade_v4_pair(launch, out, oracle=None)
  except CaptureError as exc:
    return _capture_error(out, exc)
  _write_json(out / "report.json", result)
  # rc=0 and the run_end seal are strictly reserved for externally graded PASS.
  return EXIT_FAIL


def run_plan(doc: dict, scenario: Path, config: Path, library: Path | None, mask: int, out: Path) -> int:
  schedule = CuSchedule(doc, scenario, config, library, mask)
  lib = schedule.require_library()
  assert schedule.meta is not None
  w6, doc = schedule.w6, schedule.doc
  instances = schedule.instances
  multi = instances > 1
  results: dict[str, dict] = {}
  try:
    for mode in schedule.modes:
      for name, inject, launch in schedule.variants(mode):
        program, cases, kernel = launch.program, launch.cases, launch.kernel
        pins = tuple(cases)
        stream = operand_stream(kernel["setup_policy"])
        key = f"{mode}/{name}"
        dest = out / key
        if inject.get("kind") == "overlap":
          inject = resolve_overlap_inject(inject, results[f"{mode}/base"]["witnesses"], stream=stream)
        elif inject.get("kind") == "hold_drain":
          inject = quad_hold(results["dual/base"])
        if inject.get("kind") == "missing_policy":
          results[key] = _require_policy(program, lib)
          _write_json(dest / "report.json", results[key])
          continue
        identity = schedule.identity(mode, launch, inject)
        args = (program, lib, identity, launch.inputs, doc["max_cycles"], inject, stream)
        baseline = _run(*args, dest / "normal", None)
        actual = _run(*args, dest / "passive", dest / "normal")
        if baseline != actual:
          fail("observation changed the service transcript")
        if w6 is not None:
          from hardware.coral_nexus.verification.checkers.cu_terminals_check import regrade_terminals

          witnesses = regrade_terminals(
            dest / "normal", dest / "passive", **launch.grading_inputs(identity, w6)
          )
          window = parse_strict((dest / "passive/window.json").read_text())
        else:
          rows, window = read_pair(dest / "normal", dest / "passive", instances=instances)
          if multi:
            from hardware.coral_nexus.verification.checkers.cu_multi_check import check_multi

            witnesses = check_multi(
              rows,
              window,
              instances=instances,
              programs=dict.fromkeys(pins, program),
              kernels=dict.fromkeys(pins, kernel),
              cases=cases,
              progress=dict.fromkeys(pins, launch.progress),
              external=actual["requests"],
              retirements=dest / "passive/retirements.jsonl",
              injection=inject | {"delays": actual["delays"], "withheld": actual["withheld"]}
              if stream
              else inject or None,
            )
          else:
            if inject.get("kind") not in REJECT_KINDS:
              grade_results(dest, window, cases, multi=False)
            witnesses = grade_n1(rows, window, cases, kernel, actual, launch.progress, inject)
          del rows
        results[key] = {
          "verdict": "PASS",
          "witnesses": witnesses,
          "retirements": actual["retirements"],
          "cycles": actual["cycles"],
          "withheld": actual["withheld"],
          "outputs": window["outputs"],
          "flags": window["flags"],
          "edges_sha256": file_sha256(dest / "passive/edges.jsonl"),
        }
        if stream or w6 is not None or instances == 4:
          results[key].update(
            inject=inject,
            admissions=window["admissions"],
            retirement_identity_sha256=actual["retirement_identity_sha256"],
          )
          if stream and inject and w6 is None:
            check_pipeline_replay(results[f"{mode}/base"], results[key])
          if instances == 4 and w6 is None and name != "base":
            compare_quad(results[f"{mode}/base"], results[key], name)
        results[key]["evidence_sha256"] = evidence_digests(dest)
        _write_json(dest / "report.json", results[key])
  except CaptureError as exc:
    return _capture_error(out, exc)
  _write_json(
    out / "manifest.json",
    {
      "scenario_sha256": schedule.scenario_sha256,
      "library_sha256": schedule.meta["library_sha256"],
      "config_sha256": file_sha256(config),
      "release_sha256": file_sha256(schedule.root / "release.yaml"),
      "oracle_sha256": file_sha256(schedule.oracle_path),
    },
  )
  _write_json(out / "report.json", {"verdict": "PASS", "runs": results})
  _write_json(
    out / "run_end.json",
    {
      "schema": "cn_cu_run_end/v1",
      "verdict": "PASS",
      "report_sha256": file_sha256(out / "report.json"),
      "manifest_sha256": file_sha256(out / "manifest.json"),
    },
  )
  return EXIT_PASS


_V4_CANCEL_POINTS = frozenset(
  (
    "mid_dma_load",
    "active_mac",
    "drain_or_mid_rvv_tail",
    "during_matrix_last_use_hold",
    "during_memory_backpressure",
    "cross_line_split_preload",
    "preload_partial_write",
    "w6_backpressure",
    "ctx0_first_cancel",
    "ctx1_first_cancel",
    "bilateral_simultaneous_cancel_and_poison",
  )
)


def _int0(v: Any) -> int:
  return int(v, 0) if isinstance(v, str) else int(v)


def _full_owner_key(owner: Any) -> tuple[int, int, int, int, int, int, int, int] | None:
  if not isinstance(owner, dict):
    return None
  tk = owner.get("task_key")
  if not isinstance(tk, dict):
    return None
  try:
    return (
      _int0(owner.get("tile_id", 0)),
      _int0(owner["ctx_slot"]),
      _int0(owner["ctx_generation"]),
      _int0(tk["launch_generation"]),
      _int0(tk["root_launch_generation"]),
      _int0(tk["dispatch_ordinal"]),
      _int0(tk["task_id"]),
      _int0(tk["context_handle"]),
    )
  except (KeyError, TypeError, ValueError):
    return None


def _v4_read_w6_owner_stats(
  edges_path: Path,
  gen1_owners: list[dict[str, Any]],
  gen2_owners: list[dict[str, Any]],
  window_edges: dict[str, int],
  *,
  drain_ack_edge: int | None = None,
  cancel_wire_by_owner: dict[tuple[int, int], int] | None = None,
  manifest_path: Path | None = None,
  mfe_w6_path: Path | None = None,
  require_trailer: bool = True,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, int | None], int]:
  """Parse real passive/edges.jsonl W6 receipts into per-transaction, per-owner accounting (R02)."""
  g1_by_key = {(int(o["ctx_slot"]), int(o["ctx_generation"])): dict(o) for o in gen1_owners}
  g2_by_key = {(int(o["ctx_slot"]), int(o["ctx_generation"])): dict(o) for o in gen2_owners}
  all_owners = {**g1_by_key, **g2_by_key}
  for ow in all_owners.values():
    ow["accepted"] = 0
    ow["completed"] = 0
    ow["confirmed_cancelled"] = 0
    ow["outstanding"] = 0
    ow["accept_after_freeze"] = False
    ow["false_wake_count"] = 0
    ow["cross_owner_or_gen_obligation"] = False

  # Resolve full TaskKey and admitted frame_generation per (ctx_slot, ctx_generation) from manifest.json.
  man_p = manifest_path if manifest_path is not None else edges_path.parent / "manifest.json"
  admitted_full_owner: dict[tuple[int, int], tuple[int, int, int, int, int, int, int, int]] = {}
  admitted_fgen: dict[tuple[int, int], int] = {}
  if man_p.is_file():
    man_obj = json.loads(man_p.read_text(encoding="utf-8"))
    for adm in man_obj.get("admissions") or ():
      if not isinstance(adm, dict):
        continue
      fk = _full_owner_key(adm.get("owner"))
      if fk is not None:
        ok = (fk[1], fk[2])
        admitted_full_owner[ok] = fk
        if "frame_generation" in adm:
          admitted_fgen[ok] = int(adm["frame_generation"])

  freeze_by_owner: dict[tuple[int, int], int] = {}
  open_txns: dict[tuple[int, int, int, int, int], int] = {}
  ev_status: dict[tuple[int, int, int, int, int], int] = {}
  ev_done_overwritten = 0
  g1_moves: list[int] = []
  g2_moves: list[int] = []
  g1_lo = window_edges["gen1_start"]
  g1_hi = drain_ack_edge if drain_ack_edge is not None else window_edges["reset_start"]
  g2_lo, g2_hi = window_edges["gen2_start"], window_edges["gen2_end"]
  saw_trailer = False

  def _check_full_owner(ok: tuple[int, int], owner_obj: Any, ow: dict[str, Any]) -> None:
    if not isinstance(owner_obj, dict) or "task_key" not in owner_obj:
      return
    exp_fk = admitted_full_owner.get(ok)
    got_fk = _full_owner_key(owner_obj)
    if exp_fk is not None and got_fk != exp_fk:
      ow["cross_owner_or_gen_obligation"] = True

  with edges_path.open("r", encoding="utf-8") as fh:
    for line in fh:
      line = line.strip()
      if not line:
        continue
      row = json.loads(line)
      if row.get("event") == "end" or row.get("complete") is True:
        if row.get("complete") is True and row.get("overflow") is True:
          raise CaptureError("INCOMPLETE", f"edges.jsonl overflowed: {edges_path.name}")
        saw_trailer = True
        continue
      if "edge" not in row or int(row.get("instance", 0)) != 0:
        continue
      edge = int(row["edge"])
      closure_list = row.get("closure")
      if isinstance(closure_list, list):
        _stage_ord = {"task_abort": 0, "alloc": 1, "w6": 2, "wait_release": 3}
        for ev in sorted(closure_list, key=lambda item: _stage_ord.get(str(item.get("stage")), 4)):
          stage = ev.get("stage")
          if stage == "task_abort":
            owner = ev.get("owner") or {}
            ok = (int(owner.get("ctx_slot", -1)), int(owner.get("ctx_generation", -1)))
            if ok in all_owners:
              _check_full_owner(ok, owner, all_owners[ok])
              if ok not in freeze_by_owner:
                freeze_by_owner[ok] = edge
          elif stage == "alloc":
            ok = (int(ev["ctx_slot"]), int(ev["ctx_generation"]))
            ow_opt = all_owners.get(ok)
            if ow_opt is None:
              for item in all_owners.values():
                item["cross_owner_or_gen_obligation"] = True
              continue
            ow = ow_opt
            fgen = int(ev["frame_generation"])
            if ok in admitted_fgen and fgen != admitted_fgen[ok]:
              ow["cross_owner_or_gen_obligation"] = True
            ekey = (ok[0], ok[1], int(ev["logical_slot"]), fgen, int(ev["incarnation"]))
            if ekey in open_txns or ekey in ev_status:
              ow["cross_owner_or_gen_obligation"] = True
            else:
              open_txns[ekey] = edge
            ow["accepted"] += 1
            ow["outstanding"] += 1
            ow["first_edge"] = min(int(ow["first_edge"]), edge)
            ow["last_edge"] = max(int(ow["last_edge"]), edge)
            fz = freeze_by_owner.get(ok)
            if fz is not None and edge > fz:
              ow["accept_after_freeze"] = True
            mk = ev.get("move_key")
            if mk is not None:
              if ok in g1_by_key:
                g1_moves.append(int(mk))
                if not (g1_lo <= edge <= g1_hi):
                  ow["cross_owner_or_gen_obligation"] = True
              else:
                g2_moves.append(int(mk))
                if not (g2_lo <= edge <= g2_hi):
                  ow["cross_owner_or_gen_obligation"] = True
          elif stage == "w6":
            if not int(ev.get("apply", 0)):
              continue
            ok = (int(ev["ctx_slot"]), int(ev["ctx_generation"]))
            ow_opt = all_owners.get(ok)
            if ow_opt is None:
              for item in all_owners.values():
                item["cross_owner_or_gen_obligation"] = True
              continue
            ow = ow_opt
            fgen = int(ev["frame_generation"])
            if ok in admitted_fgen and fgen != admitted_fgen[ok]:
              ow["cross_owner_or_gen_obligation"] = True
            ekey = (ok[0], ok[1], int(ev["logical_slot"]), fgen, int(ev["incarnation"]))
            st = int(ev.get("status", 0))
            prev_st = ev_status.get(ekey)
            if prev_st == 1:
              ev_done_overwritten += 1
            if ekey not in open_txns:
              # Duplicate terminal, unknown incarnation/slot/frame_gen, or unaccepted obligation.
              ow["cross_owner_or_gen_obligation"] = True
            else:
              open_txns.pop(ekey)
            ev_status[ekey] = st
            if st == 1:
              ow["completed"] += 1
            else:
              ow["confirmed_cancelled"] += 1
            if int(ow["outstanding"]) <= 0:
              ow["cross_owner_or_gen_obligation"] = True
            else:
              ow["outstanding"] = int(ow["outstanding"]) - 1
            ow["last_edge"] = max(int(ow["last_edge"]), edge)
          elif stage == "wait_release":
            ok = (int(ev["ctx_slot"]), int(ev["ctx_generation"]))
            ow_opt = all_owners.get(ok)
            if ow_opt is None:
              continue
            ow = ow_opt
            ekey = (
              ok[0],
              ok[1],
              int(ev["logical_slot"]),
              int(ev["frame_generation"]),
              int(ev["incarnation"]),
            )
            if int(ev.get("ok", 0)) == 1 and ev_status.get(ekey) != 1:
              ow["false_wake_count"] += 1
      else:
        for ev in row.get("transport") or ():
          stage = ev.get("stage")
          if stage not in ("submit", "phase_open", "chain_open"):
            continue
          owner = ev.get("owner") or {}
          ok = (int(owner.get("ctx_slot", -1)), int(owner.get("ctx_generation", -1)))
          ow_opt = all_owners.get(ok)
          if ow_opt is None:
            for item in all_owners.values():
              item["cross_owner_or_gen_obligation"] = True
            continue
          ow = ow_opt
          _check_full_owner(ok, owner, ow)
          fgen = int(ev.get("frame_generation", admitted_fgen.get(ok, 0)))
          if ok in admitted_fgen and fgen != admitted_fgen[ok]:
            ow["cross_owner_or_gen_obligation"] = True
          ekey = (ok[0], ok[1], int(ev["logical_slot"]), fgen, int(ev["incarnation"]))
          if ekey in open_txns or ekey in ev_status:
            ow["cross_owner_or_gen_obligation"] = True
          else:
            open_txns[ekey] = edge
          ow["accepted"] += 1
          ow["outstanding"] += 1
          ow["first_edge"] = min(int(ow["first_edge"]), edge)
          ow["last_edge"] = max(int(ow["last_edge"]), edge)
          fz = (cancel_wire_by_owner or {}).get(ok)
          if fz is not None and edge > fz + 1:
            ow["accept_after_freeze"] = True
          mk = ev.get("move_key")
          if mk is not None:
            if ok in g1_by_key:
              g1_moves.append(int(mk))
              if not (g1_lo <= edge <= g1_hi):
                ow["cross_owner_or_gen_obligation"] = True
            else:
              g2_moves.append(int(mk))
              if not (g2_lo <= edge <= g2_hi):
                ow["cross_owner_or_gen_obligation"] = True
        for ev in row.get("terminal") or ():
          if ev.get("token_kind") != "w6_store":
            continue
          owner = ev.get("owner") or {}
          ok = (int(owner.get("ctx_slot", -1)), int(owner.get("ctx_generation", -1)))
          ow_opt = all_owners.get(ok)
          if ow_opt is None:
            for item in all_owners.values():
              item["cross_owner_or_gen_obligation"] = True
            continue
          ow = ow_opt
          _check_full_owner(ok, owner, ow)
          fgen = int(ev.get("frame_generation", admitted_fgen.get(ok, 0)))
          ekey = (ok[0], ok[1], int(ev["logical_slot"]), fgen, int(ev["incarnation"]))
          st = 1 if ev.get("terminal_state") == "done" else 2
          prev_st = ev_status.get(ekey)
          if prev_st == 1:
            ev_done_overwritten += 1
          if ekey not in open_txns:
            # Per-transaction closure failure: wrong incarnation/slot/frame_gen or duplicate terminal.
            ow["cross_owner_or_gen_obligation"] = True
          else:
            open_txns.pop(ekey)
          ev_status[ekey] = st
          if st == 1:
            ow["completed"] += 1
          else:
            ow["confirmed_cancelled"] += 1
          if int(ow["outstanding"]) <= 0:
            ow["cross_owner_or_gen_obligation"] = True
          else:
            ow["outstanding"] = int(ow["outstanding"]) - 1
          ow["last_edge"] = max(int(ow["last_edge"]), edge)

  if require_trailer and not saw_trailer:
    raise CaptureError("INCOMPLETE", f"edges.jsonl missing end trailer: {edges_path.name}")

  # Any accepted transaction still unclosed at EOF fails closure for its owner.
  for ekey in open_txns:
    ow_opt = all_owners.get((ekey[0], ekey[1]))
    if ow_opt is not None:
      ow_opt["cross_owner_or_gen_obligation"] = True

  # Cross-check mfe_w6.jsonl WAIT release / park records when available (covers N=1 WAIT closure too).
  w6_p = mfe_w6_path if mfe_w6_path is not None else edges_path.parent / "probe/mfe_w6.jsonl"
  if w6_p.is_file():
    w6_trailer = False
    ev_by_slot_inc = {(k[0], k[1], k[2], k[4]): st for k, st in ev_status.items()}
    with w6_p.open("r", encoding="utf-8") as wfh:
      for wline in wfh:
        wline = wline.strip()
        if not wline:
          continue
        wrow = json.loads(wline)
        if wrow.get("event") == "end" or wrow.get("complete") is True:
          if wrow.get("complete") is True and wrow.get("overflow") is True:
            raise CaptureError("INCOMPLETE", f"mfe_w6.jsonl overflowed: {w6_p.name}")
          w6_trailer = True
          continue
        if wrow.get("event_kind") != "wait_release":
          continue
        wowner = wrow.get("owner") or {}
        ok = (_int0(wowner.get("ctx_slot", -1)), _int0(wowner.get("ctx_generation", -1)))
        ow_opt = all_owners.get(ok)
        if ow_opt is None:
          continue
        _check_full_owner(ok, wowner, ow_opt)
        tid = wrow.get("terminal_id")
        if tid is not None:
          tid_i = _int0(tid)
          lslot = (tid_i >> 32) & 0xFFFFFFFF
          inc = tid_i & 0xFFFFFFFF
          ev_st = ev_by_slot_inc.get((ok[0], ok[1], lslot, inc))
          if int(wrow.get("wait_ok", 1)) == 1 and ev_st is not None and ev_st != 1:
            ow_opt["false_wake_count"] += 1
    if require_trailer and not w6_trailer:
      raise CaptureError("INCOMPLETE", f"mfe_w6.jsonl missing end trailer: {w6_p.name}")

  move_keys: dict[str, int | None] = {
    "gen1_max": max(g1_moves) if g1_moves else None,
    "gen2_min": min(g2_moves) if g2_moves else None,
  }
  return list(g1_by_key.values()), list(g2_by_key.values()), move_keys, ev_done_overwritten


def _run_v4_cancel_reset_reuse_once(
  *,
  gen1_program: CuProgram,
  gen2_program: CuProgram,
  library: Path,
  receipt_sha256: str,
  identity: dict[str, Any],
  gen1_inputs: dict[str, bytes],
  gen2_inputs: dict[str, bytes],
  gen2_expected: dict[int, bytes],
  cancel_point: str,
  budget: int,
  directory: Path,
  normal: Path | None,
  send_poison: bool = True,
  gen1_programs: dict[int, CuProgram] | None = None,
  gen2_programs: dict[int, CuProgram] | None = None,
) -> dict[str, Any]:
  """Single continuous same-DUT pass (Gen 1 -> Cancel/POISON -> 7-phase RESET -> Gen 2 + Late Echoes)."""
  if cancel_point not in _V4_CANCEL_POINTS:
    raise CosimInputError(f"unknown V4-16 cancel_point: {cancel_point!r}")
  directory.mkdir(parents=True)
  instances = int(gen1_program.target["capabilities"]["physical_instance_count"])
  g1_dispatches: dict[int, tuple[int, int]] = {}
  for ordinal, _, role in collect_dispatches(gen1_program.entry):
    assert role.context_id is not None
    g1_dispatches[role.context_id] = (ordinal, role.role_id)
  g2_dispatches: dict[int, tuple[int, int]] = {}
  for ordinal, _, role in collect_dispatches(gen2_program.entry):
    assert role.context_id is not None
    g2_dispatches[role.context_id] = (ordinal, role.role_id)

  g1_selected = dict.fromkeys(g1_dispatches, gen1_program) if gen1_programs is None else gen1_programs
  g2_selected = dict.fromkeys(g2_dispatches, gen2_program) if gen2_programs is None else gen2_programs

  inject: dict[str, Any] = {}
  if cancel_point == "during_memory_backpressure":
    inject = {"kind": "delay_read", "edges": 400, "handle": "A", "ctx_slot": min(g1_dispatches)}

  passive_nonce = uuid4().hex if normal is not None else None
  probe_env_cm = scoped_v4_probe_env(None, passive_nonce)

  with probe_env_cm:
    port = _Port(
      gen1_program, library, directory, inject, receipt_sha256=receipt_sha256, record_boundary=True
    )
    store = ByteStore()
    try:
      first_edge = int(port.abi.status().posedge_count) + 1
      if normal is not None:
        limits = N1_LIMITS | {
          "max_edge_records": instances * N1_LIMITS["max_edge_records"],
          "max_total_bytes": instances * N1_LIMITS["max_total_bytes"],
          "max_row_bytes": instances * N1_LIMITS["max_row_bytes"],
        }
        start_passive_v4(port.abi, directory, normal, identity, limits, nonce=passive_nonce)

      if cancel_point == "during_matrix_last_use_hold":
        _exercise(port, "hold_last_use", 0, 0, 12000)

      # Track real wire CTRL sequence numbers & RESET_PHASE_ACK / CANCEL_TASK edges on the live link.
      ctrl_g2t_seqs: list[tuple[int, str, int]] = []
      ctrl_t2g_seqs: list[tuple[int, str, int]] = []
      reset_ack_rows: list[dict[str, Any]] = []
      reset_req_first_edge: int | None = None
      cancel_wire_edges: list[int] = []
      cancel_wire_by_owner: dict[tuple[int, int], int] = {}
      prog_ready_edges: list[tuple[int, int, int, int]] = []  # (edge, pid, epoch, seq)
      g1_mem_rsp_headers: list[dict[str, int]] = []
      w6_bp_release_edge: int | None = None
      w6_bp_t2g_after_release = 0

      def _wire_obs(tick: TickObservation) -> None:
        nonlocal reset_req_first_edge, w6_bp_t2g_after_release
        port._observe(tick)
        edge = int(tick.posedge)
        for beat in tick.g2t_accepted:
          if beat.beat_index != 0:
            continue
          if beat.channel == "MEMORY" and beat.message_type == "MEM_RSP" and reset_req_first_edge is None:
            mhdr = wire.unpack(beat.beat, (wire.CHANNELS.index("MEMORY"), wire.DIRS.index("G2T")))
            g1_mem_rsp_headers.append(
              {
                "edge": edge,
                "txn_id": int(mhdr.values["txn_id"]),
                "slice_id": int(mhdr.values["slice_id"]),
                "binding_generation": int(mhdr.values["binding_generation"]),
                "visibility": int(mhdr.values["visibility"]),
                "status": int(mhdr.values["status"]),
              }
            )
          elif beat.channel == "CTRL":
            ctrl_g2t_seqs.append((edge, beat.message_type, int(beat.message_seq)))
            if beat.message_type == "CANCEL_TASK":
              cancel_wire_edges.append(edge)
              chdr = wire.unpack(beat.beat, (wire.CHANNELS.index("CTRL"), wire.DIRS.index("G2T")))
              ckey = (int(chdr.values["ctx_slot"]), int(chdr.values["ctx_generation"]))
              if ckey not in cancel_wire_by_owner:
                cancel_wire_by_owner[ckey] = edge
            elif beat.message_type == "RESET_PHASE_REQ" and reset_req_first_edge is None:
              reset_req_first_edge = edge
          elif beat.channel == "PROGRAM" and beat.message_type == "PROGRAM_READY":
            hdr = wire.unpack(beat.beat, (wire.CHANNELS.index("PROGRAM"), wire.DIRS.index("G2T")))
            prog_ready_edges.append(
              (edge, int(hdr.values["program_id"]), int(hdr.values["program_epoch"]), int(hdr.message_seq))
            )
        for idx, rec in enumerate(tick.records):
          if not rec.is_t2g or idx in tick.t2g_body:
            continue
          ch = port._ch_by_slot[rec.slot_id][0]
          if ch == "EVENT" and w6_bp_release_edge is not None and edge >= w6_bp_release_edge:
            w6_bp_t2g_after_release += 1
          if ch != "CTRL":
            continue
          if w6_bp_release_edge is not None and edge >= w6_bp_release_edge:
            w6_bp_t2g_after_release += 1
          hdr = wire.unpack(rec.data, (wire.CHANNELS.index("CTRL"), wire.DIRS.index("T2G")))
          ctrl_t2g_seqs.append((edge, hdr.message, int(hdr.message_seq)))
          if hdr.message == "RESET_PHASE_ACK":
            row: dict[str, Any] = {
              "phase": str(hdr.values["phase"]),
              "ack_edge": edge,
              "run_generation": int(hdr.values["run_generation"]),
              "pending_to_reset": int(hdr.values["pending_to_reset"]),
              "evidence_mask": int(hdr.values["evidence_mask"]),
            }
            if row["phase"] == "DRAIN":
              row["outstanding_at_drain"] = 0 if row["evidence_mask"] == 0x3F else 1
            elif row["phase"] == "INVALIDATE_RESIDENCY":
              row["rtl_inv_mask"] = int(port._last_inv_mask)
            reset_ack_rows.append(row)

      port.attach_observer(_wire_obs)

      # ---- GEN 1 LAUNCH ----
      group, prepared, cycle = gen1_program.launch(port, store, gen1_inputs, budget)
      # Seed explicit non-zero sentinel bytes in Gen 1 writable external HBM outputs to prove zero
      # partial write after cancel.
      g1_writable = output_bindings(gen1_program)
      g1_sentinels: dict[str, tuple[int, int, bytes]] = {}
      for views in g1_writable.values():
        for label, b in views.items():
          pat = (b"\xa5\x5a" * ((b.size_bytes + 1) // 2))[: b.size_bytes]
          store.seed_hbm(b.base_iova, pat)
          g1_sentinels[label] = (b.base_iova, b.size_bytes, pat)

      def _sim_handle_hex() -> str:
        sim_ptr = port.abi._sim
        if sim_ptr is None or sim_ptr.value is None:
          fail("separate_simulator_instance_restart: missing live CnSim* handle")
        return hex(int(sim_ptr.value))

      sim_id_g1 = _sim_handle_hex()
      g1_start_edge = int(port.abi.status().posedge_count) + 1
      g1_admissions: dict[int, dict[str, Any]] = {}
      g1_place: dict[int, dict[str, Any]] = {}
      g1_tickets_meta: dict[int, dict[str, Any]] = {}
      g1_retire_seen: dict[int, set[str]] = {c: set() for c in g1_dispatches}
      g1_retire_counts: dict[int, dict[str, int]] = {c: {} for c in g1_dispatches}
      g1_admitted_cycle: int | None = None
      cancel_triggered = False
      cancel_trigger_edge: int | None = None
      cancel_trigger_witness: dict[str, Any] = {}
      g1_settle_edge: int | None = None
      py_inv_mask = 0
      py_inv_snap_taken = False
      peak_pairs = 0
      peak_terminals = 0
      g1_lu_seen_locked_edge: int | None = None
      g1_dual_second_cancel_cycle: int | None = None
      g1_second_cancel_ctx: int | None = None
      w6_bp_active = False
      w6_bp_start_cyc: int | None = None
      w6_bp_start_edge: int | None = None
      w6_bp_cancel_cyc: int | None = None
      w6_bp_cycles = 0

      orig_pop_ret = port.pop_retirement

      def _hooked_pop_ret() -> abi.NativeRetirement | None:
        rec = orig_pop_ret()
        if rec is not None and not cancel_triggered:
          ctx = int(rec.field("ctx_slot"))
          if ctx in g1_retire_seen and not int(rec.field("trap")):
            form = _form(int(rec.field("instruction")), multi=True)
            if form is not None:
              g1_retire_seen[ctx].add(form)
              g1_retire_counts[ctx][form] = g1_retire_counts[ctx].get(form, 0) + 1
        return rec

      port.pop_retirement = _hooked_pop_ret  # type: ignore[method-assign]

      def _record_peak(machine: Any) -> None:
        nonlocal peak_pairs, peak_terminals
        snap = machine.admission.cu_budget_snapshot(0)
        if snap is not None:
          peak_pairs = max(peak_pairs, int(snap["used_pairs"]))
          peak_terminals = max(peak_terminals, int(snap["used_terminals"]))

      def _observe_g1(_cyc: int, machine: Any) -> None:
        nonlocal g1_admitted_cycle, cancel_triggered, cancel_trigger_edge, cancel_trigger_witness
        nonlocal g1_settle_edge, py_inv_mask, py_inv_snap_taken, g1_lu_seen_locked_edge
        nonlocal g1_dual_second_cancel_cycle, g1_second_cancel_ctx
        nonlocal w6_bp_active, w6_bp_start_cyc, w6_bp_start_edge, w6_bp_cancel_cyc
        nonlocal w6_bp_release_edge, w6_bp_cycles
        port.after_step_boundary(_cyc, machine)
        _record_peak(machine)
        cur_edge = int(port.abi.status().posedge_count)

        # Snapshot pre-invalidation live program slots on Tile 0 right before RESET_DOMAIN runs
        if not py_inv_snap_taken and machine.reset_domain.is_active:
          live_idents = machine.program_table.tile_live_identities(0)
          mask_val = 0
          for ident in live_idents:
            view = machine.program_table.view(ident, 0)
            if view is not None:
              mask_val |= 1 << int(view.slot)
          if mask_val:
            py_inv_mask = mask_val
            py_inv_snap_taken = True

        # Track Gen 1 admissions & RTL physical Frame placement
        for ticket in machine.admission.tickets.values():
          if (
            ticket.accepted and ticket.ctx_slot not in g1_admissions and ticket.arena_alloc_gen is not None
          ):
            ctx = int(ticket.ctx_slot)
            rec = admission_record(ticket)
            fp = port.abi.v4_frame_place(ctx)
            if fp is None or not fp["valid"]:
              fail(f"Gen 1 ctx{ctx}: bp_cu_v4_frame_place_v1 not valid after admission")
            g1_admissions[ctx] = rec | {"accept_edge": cur_edge}
            g1_place[ctx] = {
              "ctx_slot": ctx,
              "ctx_gen": int(fp["ctx_generation"]),
              "arena_gen": int(fp["arena_generation"]),
              "bank_base": [int(v) for v in fp["bank_base"]],
              "bank_bytes": [int(v) for v in fp["bank_bytes"]],
              "program_epoch": int(ticket.bind_program["program_epoch"]),
              "slot": g1_selected[ctx].slot,
            }
            g1_tickets_meta[ctx] = {
              "txn_id": int(ticket.txn_id),
              "task_key": dict(ticket.key.to_wire_fields()),
              "ctx_slot": ctx,
              "ctx_generation": int(ticket.ctx_generation),
              "arena_alloc_gen": int(ticket.arena_alloc_gen),
              "program_epoch": int(ticket.bind_program["program_epoch"]),
              "program_id": int(ticket.bind_program["program_id"]),
              "version": int(ticket.bind_program["version"]),
              "package_hash": bytes(ticket.bind_program["package_hash"]),
              "desc_count": len(ticket.bind_descs),
            }
            if cancel_point == "during_memory_backpressure" and ctx == min(g1_dispatches):
              bound = g1_selected[ctx]
              delay_idx = next(
                (v["index"] for v in bound.descriptors if v.get("direction") == "l2_to_frame"), 0
              )
              port.delay_binding = next(
                b["binding_id"] for b in rec["bindings"] if b["desc_index"] == delay_idx
              )
        if len(g1_admissions) == len(g1_dispatches) and g1_admitted_cycle is None:
          g1_admitted_cycle = _cyc

        # Delayed peer cancel for ctx0_first_cancel / ctx1_first_cancel
        if (
          g1_dual_second_cancel_cycle is not None
          and g1_second_cancel_ctx is not None
          and _cyc >= g1_dual_second_cancel_cycle
        ):
          if send_poison:
            port.send(BoundaryMessage("POISON", "CTRL", "G2T", {"run_generation": machine.run_generation}))
          for t in list(machine.admission.tickets.values()):
            if t.accepted and int(t.ctx_slot) == g1_second_cancel_ctx:
              machine.admission.cancel(t.tile_id, t.key, _cyc)
          g1_dual_second_cancel_cycle = None
          g1_second_cancel_ctx = None

        # Bounded W6 T2G backpressure release (never deadlocks DRAIN)
        if w6_bp_active:
          w6_bp_cycles += 1
          if w6_bp_cancel_cyc is not None and _cyc >= w6_bp_cancel_cyc + 24:
            port.set_t2g_ready("CTRL", True)
            port.set_t2g_ready("EVENT", True)
            w6_bp_active = False
            w6_bp_release_edge = cur_edge

        # Trigger cancellation at the exact requested §4.5 point
        if not cancel_triggered and g1_admitted_cycle is not None:
          live_accepted = [t for t in machine.admission.tickets.values() if t.accepted]
          should_fire = False
          if cancel_point == "mid_dma_load":
            reads = [r for r in port.requests if not r.get("mem_op")]
            if reads:
              should_fire = True
              cancel_trigger_witness = {"kind": "mid_dma_load", "mem_reqs": len(reads), "edge": cur_edge}
          elif cancel_point == "active_mac":
            if any("vtfmm.alt.tvv" in forms for forms in g1_retire_seen.values()):
              should_fire = True
              cancel_trigger_witness = {"kind": "active_mac", "edge": cur_edge}
          elif cancel_point == "drain_or_mid_rvv_tail":
            if any("vtmv.v.t" in forms for forms in g1_retire_seen.values()):
              should_fire = True
              cancel_trigger_witness = {"kind": "drain_or_mid_rvv_tail", "edge": cur_edge}
          elif cancel_point == "during_matrix_last_use_hold":
            if _cyc >= g1_admitted_cycle + 8200:
              assert all(not t.last_use_locked for t in live_accepted), (
                "hold_last_use must keep receipt uncommitted prior to cancel"
              )
              should_fire = True
              g1_lu_seen_locked_edge = cur_edge
              cancel_trigger_witness = {"kind": "during_matrix_last_use_hold", "edge": cur_edge}
          elif cancel_point == "during_memory_backpressure":
            if port.withheld > 0:
              should_fire = True
              cancel_trigger_witness = {
                "kind": "during_memory_backpressure",
                "withheld": port.withheld,
                "edge": cur_edge,
              }
          elif cancel_point == "cross_line_split_preload":
            vle_cnt = sum(g1_retire_counts[c].get("vle16.v", 0) for c in g1_dispatches)
            if any("vtzero" in forms for forms in g1_retire_seen.values()) and vle_cnt >= 1:
              should_fire = True
              cancel_trigger_witness = {
                "kind": "cross_line_split_preload",
                "vle16_count": vle_cnt,
                "edge": cur_edge,
              }
          elif cancel_point == "preload_partial_write":
            mac_cnt = sum(g1_retire_counts[c].get("vtfmm.alt.tvv", 0) for c in g1_dispatches)
            if mac_cnt >= 4:
              should_fire = True
              cancel_trigger_witness = {
                "kind": "preload_partial_write",
                "mac_count": mac_cnt,
                "edge": cur_edge,
              }
          elif cancel_point == "w6_backpressure":
            if not w6_bp_active and w6_bp_start_cyc is None:
              if any("vtfmm.alt.tvv" in forms for forms in g1_retire_seen.values()):
                port.set_t2g_ready("CTRL", False)
                port.set_t2g_ready("EVENT", False)
                w6_bp_active = True
                w6_bp_start_cyc = _cyc
                w6_bp_start_edge = cur_edge
            elif w6_bp_active and w6_bp_start_cyc is not None and _cyc >= w6_bp_start_cyc + 8:
              should_fire = True
              w6_bp_cancel_cyc = _cyc
              cancel_trigger_witness = {
                "kind": "w6_backpressure",
                "bp_start_edge": w6_bp_start_edge,
                "edge": cur_edge,
              }
          elif cancel_point in (
            "ctx0_first_cancel",
            "ctx1_first_cancel",
            "bilateral_simultaneous_cancel_and_poison",
          ):
            if all("vtfmm.alt.tvv" in g1_retire_seen[c] for c in g1_dispatches):
              should_fire = True
              cancel_trigger_witness = {"kind": cancel_point, "edge": cur_edge}

          if should_fire and live_accepted:
            cancel_triggered = True
            cancel_trigger_edge = cur_edge
            if cancel_point == "ctx0_first_cancel":
              for t in live_accepted:
                if int(t.ctx_slot) == 0:
                  machine.admission.cancel(t.tile_id, t.key, _cyc)
              g1_second_cancel_ctx = 1
              g1_dual_second_cancel_cycle = _cyc + 20
            elif cancel_point == "ctx1_first_cancel":
              for t in live_accepted:
                if int(t.ctx_slot) == 1:
                  machine.admission.cancel(t.tile_id, t.key, _cyc)
              g1_second_cancel_ctx = 0
              g1_dual_second_cancel_cycle = _cyc + 20
            else:
              for t in live_accepted:
                machine.admission.cancel(t.tile_id, t.key, _cyc)
              if send_poison:
                port.send(
                  BoundaryMessage("POISON", "CTRL", "G2T", {"run_generation": machine.run_generation})
                )

        if cancel_triggered and g1_settle_edge is None and not machine.admission.tickets:
          g1_settle_edge = cur_edge

      w1 = drive_group(
        group,
        {0: port},
        cycle,
        budget,
        after_step=_observe_g1,
        closure_pending=port.closure_pending if instances > 1 else None,
      )
      if w1.incomplete is not None:
        _write_json(directory / "incomplete.json", w1.incomplete)
        raise CaptureError("INCOMPLETE", f"Gen 1 cancel/RESET incomplete: {w1.incomplete['verdict']}")
      if cancel_point == "w6_backpressure":
        if w6_bp_active:
          port.set_t2g_ready("CTRL", True)
          port.set_t2g_ready("EVENT", True)
          w6_bp_active = False
        cancel_trigger_witness["bp_cycles"] = w6_bp_cycles
        cancel_trigger_witness["bp_release_edge"] = w6_bp_release_edge
        cancel_trigger_witness["t2g_after_release"] = w6_bp_t2g_after_release

      if not cancel_triggered or cancel_trigger_edge is None:
        fail(f"cancel trigger {cancel_point!r} never fired during Gen 1")
      if not group.reset_domain.is_done:
        fail("7-phase RESET did not reach DONE after Gen 1 cancel")
      if cancel_point == "during_matrix_last_use_hold" and group.admission.stats["last_use_applied"] != 0:
        fail("last_use_receipt_double_return_on_cancel: hold_last_use leaked an applied receipt")
      if port.read_vme_result() is not None:
        fail("cancelled Gen 1 Task emitted a successful VME result")

      # Verify Gen 1 external Y sentinel bytes are 100% intact (zero partial write after cancel)
      gen1_y_intact = all(store.read_hbm(base, sz) == pat for base, sz, pat in g1_sentinels.values())
      if not gen1_y_intact:
        fail("ctx0_or_ctx1_partial_write_after_cancel: Gen 1 Y sentinel corrupted")

      sim_id_rst = _sim_handle_hex()
      if reset_req_first_edge is None or len(reset_ack_rows) != 7:
        fail(
          f"incomplete 7-phase RESET wire evidence: req={reset_req_first_edge} acks={len(reset_ack_rows)}"
        )
      reset_start_edge = min(reset_req_first_edge, int(reset_ack_rows[0]["ack_edge"]))
      reset_end_edge = int(reset_ack_rows[-1]["ack_edge"])
      g1_end_edge = min(g1_settle_edge or reset_start_edge, reset_start_edge)
      for rrow in reset_ack_rows:
        if rrow["phase"] == "INVALIDATE_RESIDENCY":
          rrow["py_inv_mask"] = int(py_inv_mask)

      g1_g2t_ctrl_end = max(seq for _, _, seq in ctrl_g2t_seqs) if ctrl_g2t_seqs else 0
      g1_t2g_ctrl_end = max(seq for _, _, seq in ctrl_t2g_seqs) if ctrl_t2g_seqs else 0
      g1_g2t_idx_mark = len(ctrl_g2t_seqs)
      g1_t2g_idx_mark = len(ctrl_t2g_seqs)
      g1_prog_ready_mark = len(prog_ready_edges)

      # ---- QUIESCENT GROUP RECOVERY (NEVER port.reset()!) -> GEN 2 ON SAME DUT ----
      group.reset()
      port.begin_next_group_epoch()
      group.begin_launch(gen2_program.program, gen2_program.bindings)
      # If Gen 2 uses an expanded bindings set (e.g. partial-slot Slot A -> Slot A+B), begin_launch
      # reset group.hbm; re-bind the immutable program text source ranges into group.hbm so the
      # existing ProgramService serves Gen 2 cold PROGRAM_INSTALL(E+1 / E) without changing service.
      for slot_name, img in prepared.images.items():
        key = (img.program_id, img.version)
        pname = f"program:{key[0]}:{key[1]}"
        if group.hbm.get_handle(pname) is None:
          src_iova = prepared.scenario["slots"][slot_name]["hbm_iova"]
          from ..execution_ir import GlobalBinding

          handle = group.hbm.bind_external(GlobalBinding(pname, src_iova, len(img.text), "r"))
          prepared.service._sources[key] = handle
          store.seed_hbm(src_iova, img.text, cycle=0)

      identities_by_slot = {
        slot_name: ProgramIdentity.of(img) for slot_name, img in prepared.images.items()
      }
      for role in gen2_program.entry.role_bindings.values():
        key_launch = (gen2_program.entry.binding_id, role.role_id)
        if key_launch not in group.admission._launches:
          from ..execution_ir import launch_descriptors

          descs = (
            gen2_program.descriptors
            if gen2_program.scheduled_bindings is None
            else tuple(launch_descriptors(role))
          )
          slot_name = gen2_program.slot_for(role)
          group.admission.register_launch(
            gen2_program.entry.binding_id,
            role_id=role.role_id,
            identity=identities_by_slot[slot_name],
            descriptors=descs,
          )
      for name, data in gen2_inputs.items():
        store.seed_hbm(gen2_program.bindings[name].base_iova, data)
      store.validate_seed_coverage()
      g2_start_edge = int(port.abi.status().posedge_count) + 1
      # Disable Gen 1 backpressure delay for Gen 2 so Gen 2 runs cleanly at full speed.
      port._delay = 0
      port._pending.clear()
      group.load_task(gen2_program.entry, input_bindings=gen2_program.bindings, cycle=w1.end_cycle)

      # ---- GEN 2 EXECUTION + LIVE-GEN-2 LATE OLD-GEN ECHO REPLAY (ALL 8 BOUNDARIES) ----
      g2_admissions: dict[int, dict[str, Any]] = {}
      g2_place: dict[int, dict[str, Any]] = {}
      g2_admitted_cycle: int | None = None
      echo_injected = False
      echo_inject_edge: int | None = None
      echo_before: dict[str, int] | None = None
      replayed_mem_rsp: dict[str, int] | None = None
      group_lu_stale_before = 0
      group_lu_stale_after = 0
      group_lu_gen_rej_before = 0
      group_lu_gen_rej_after = 0
      group_rst_ack_rej = 0
      g2_retire_seen: dict[int, set[str]] = {c: set() for c in g2_dispatches}

      def _hooked_pop_ret_g2() -> abi.NativeRetirement | None:
        rec = orig_pop_ret()
        if rec is not None:
          ctx = int(rec.field("ctx_slot"))
          if ctx in g2_retire_seen and not int(rec.field("trap")):
            form = _form(int(rec.field("instruction")), multi=True)
            if form is not None:
              g2_retire_seen[ctx].add(form)
        return rec

      port.pop_retirement = _hooked_pop_ret_g2  # type: ignore[method-assign]

      def _observe_g2(_cyc: int, machine: Any) -> None:
        nonlocal g2_admitted_cycle, echo_injected, echo_inject_edge, echo_before, replayed_mem_rsp
        nonlocal group_lu_stale_before, group_lu_stale_after
        nonlocal group_lu_gen_rej_before, group_lu_gen_rej_after, group_rst_ack_rej
        port.after_step_boundary(_cyc, machine)
        _record_peak(machine)
        cur_edge = int(port.abi.status().posedge_count)

        for ticket in machine.admission.tickets.values():
          if (
            ticket.accepted and ticket.ctx_slot not in g2_admissions and ticket.arena_alloc_gen is not None
          ):
            ctx = int(ticket.ctx_slot)
            rec = admission_record(ticket)
            fp = port.abi.v4_frame_place(ctx)
            if fp is None or not fp["valid"]:
              fail(f"Gen 2 ctx{ctx}: bp_cu_v4_frame_place_v1 not valid after admission")
            g2_admissions[ctx] = rec | {"accept_edge": cur_edge}
            g2_place[ctx] = {
              "ctx_slot": ctx,
              "ctx_gen": int(fp["ctx_generation"]),
              "arena_gen": int(fp["arena_generation"]),
              "bank_base": [int(v) for v in fp["bank_base"]],
              "bank_bytes": [int(v) for v in fp["bank_bytes"]],
              "program_epoch": int(ticket.bind_program["program_epoch"]),
              "slot": g2_selected[ctx].slot,
            }
        if len(g2_admissions) == len(g2_dispatches) and g2_admitted_cycle is None:
          g2_admitted_cycle = _cyc

        # Inject ALL 8 late old-gen echoes while Gen 2 is LIVE and executing (post-RESUME_DONE)!
        if not echo_injected and g2_admitted_cycle is not None and _cyc >= g2_admitted_cycle + 40:
          echo_injected = True
          echo_inject_edge = cur_edge
          echo_before = port.abi.v4_echo_counters()
          group_lu_stale_before = int(machine.admission.stats["last_use_stale"])
          group_lu_gen_rej_before = int(machine.admission.stats["last_use_rejected"])
          ref_ctx = min(g1_tickets_meta)
          g1m = g1_tickets_meta[ref_ctx]
          tk = g1m["task_key"]

          # 1. Stale Gen-1 CANCEL_TASK on CTRL
          port.send(
            BoundaryMessage(
              "CANCEL_TASK",
              "CTRL",
              "G2T",
              {
                "launch_generation": int(tk["launch_generation"]),
                "root_launch_generation": int(tk["root_launch_generation"]),
                "dispatch_ordinal": int(tk["dispatch_ordinal"]),
                "task_id": int(tk["task_id"]),
                "context_handle": int(tk["context_handle"]),
                "ctx_slot": g1m["ctx_slot"],
                "ctx_generation": g1m["ctx_generation"],
              },
            )
          )
          # 2. Stale Gen-1 RETIRE on CTRL
          port.send(
            BoundaryMessage(
              "RETIRE",
              "CTRL",
              "G2T",
              {
                "launch_generation": int(tk["launch_generation"]),
                "root_launch_generation": int(tk["root_launch_generation"]),
                "dispatch_ordinal": int(tk["dispatch_ordinal"]),
                "task_id": int(tk["task_id"]),
                "context_handle": int(tk["context_handle"]),
                "tile_id": 0,
                "ctx_slot": g1m["ctx_slot"],
                "ctx_generation": g1m["ctx_generation"],
                "arena_alloc_gen": g1m["arena_alloc_gen"],
              },
            )
          )
          # 3. Stale Gen-1 RESET_PHASE_REQ(run_generation=1) on CTRL
          port.send(
            BoundaryMessage("RESET_PHASE_REQ", "CTRL", "G2T", {"phase": "DRAIN", "run_generation": 1})
          )
          # 4. Stale Gen-1 EVENT_NOTIFY targeting Gen 2 ctx with Gen 1 ctx_generation on EVENT
          port.send(
            BoundaryMessage(
              "EVENT_NOTIFY",
              "EVENT",
              "G2T",
              {
                "tile_id": 0,
                "ctx_slot": ref_ctx,
                "ctx_generation": g1m["ctx_generation"],
                "local_event_id": 0,
                "event_generation": g1m["arena_alloc_gen"],
                "sequence": 0,
                "scope": "task_private",
                "status": "DONE",
                "error_code": 0,
              },
            )
          )
          # 5. Replay a real settled Gen-1 MEM_RSP header (header-only, NO body beat per mem_bridge.sv:477)
          if not g1_mem_rsp_headers:
            fail("forged_old_echo_accepted: no settled Gen-1 MEM_RSP header captured for replay")
          replayed_mem_rsp = dict(g1_mem_rsp_headers[0])
          port.send(
            BoundaryMessage(
              "MEM_RSP",
              "MEMORY",
              "G2T",
              {
                "txn_id": replayed_mem_rsp["txn_id"],
                "slice_id": replayed_mem_rsp["slice_id"],
                "binding_generation": replayed_mem_rsp["binding_generation"],
                "visibility": replayed_mem_rsp["visibility"],
                "status": replayed_mem_rsp["status"],
              },
            )
          )
          # 6. Stale epoch-E TASK_BIND pre-scan on live Gen-2 CnSim* (zero-side-effect refusal)
          stale_bind_msg = BoundaryMessage(
            "TASK_BIND",
            "CTRL",
            "G2T",
            {
              "program_id": g1m["program_id"],
              "version": g1m["version"],
              "package_hash": g1m["package_hash"],
              "program_epoch": g1m["program_epoch"],
              "txn_id": g1m["txn_id"],
              "ctx_slot": g1m["ctx_slot"],
              "ctx_generation": g1m["ctx_generation"],
              "desc_count": g1m["desc_count"],
            },
            message_seq=1,
          )
          ctrl_g2t_slot = port._g2t_slot_by_ch["CTRL"]
          bind_rc = port.abi.exec_drive([(ctrl_g2t_slot, stale_bind_msg.pack_wire())])
          if bind_rc != abi.CN_ERR_ARGS:
            fail(f"forged_old_echo_accepted: stale epoch-E TASK_BIND returned rc={bind_rc}, expected ARGS")
          port.probe_bind_reject_edge = cur_edge
          # 7. Stale Gen-1 MATRIX_LAST_USE receipts on Group W1 admission (valid schema_version=1,
          #    phase_generation=1 so admission reaches TaskKey lookup and generation/epoch/frame guards)
          from .tile_port import TaskKey

          w1_snap_pre = machine.admission.cu_budget_snapshot(0)
          if w1_snap_pre is None:
            fail("missing W1 budget snapshot before echo #7")
          # 7a: Gen-1 stale TaskKey -> must return strictly "stale" (admission.py:1299-1302)
          stale_lu = CuLastUseReceipt(
            schema_version=1,
            task_key=TaskKey(
              launch_generation=int(tk["launch_generation"]),
              root_launch_generation=int(tk["root_launch_generation"]),
              dispatch_ordinal=int(tk["dispatch_ordinal"]),
              task_id=int(tk["task_id"]),
              context_handle=int(tk["context_handle"]),
            ),
            tile_id=0,
            ctx_slot=g1m["ctx_slot"],
            ctx_generation=g1m["ctx_generation"],
            program_epoch=g1m["program_epoch"],
            frame_generation=g1m["arena_alloc_gen"],
            phase_generation=1,
            ticket_key=g1m["txn_id"],
            release_seq=1,
            granted_pairs=1,
            released_pairs=1,
            released_terminal_credits=2,
          )
          lu_stale_res = machine.admission.handle_matrix_last_use(0, stale_lu, _cyc)
          if lu_stale_res != "stale":
            fail(
              f"forged_old_echo_accepted: Gen-1 stale TaskKey MATRIX_LAST_USE returned "
              f"{lu_stale_res!r}, expected 'stale'"
            )
          # 7b: Live Gen-2 TaskKey with Gen-1 stale ctx_generation/program_epoch/frame_generation
          #     -> must return strictly "rejected" (admission.py:1304-1318)
          g2_live_tks = [t for t in machine.admission.tickets.values() if t.accepted]
          g2_tk = next(
            (t for t in g2_live_tks if int(t.ctx_slot) == g1m["ctx_slot"]),
            g2_live_tks[0] if g2_live_tks else None,
          )
          if g2_tk is None:
            fail("forged_old_echo_accepted: missing live Gen-2 ticket for echo #7b")
          stale_gen_lu = CuLastUseReceipt(
            schema_version=1,
            task_key=g2_tk.key,
            tile_id=0,
            ctx_slot=g1m["ctx_slot"],
            ctx_generation=g1m["ctx_generation"],
            program_epoch=g1m["program_epoch"],
            frame_generation=g1m["arena_alloc_gen"],
            phase_generation=1,
            ticket_key=int(g2_tk.txn_id),
            release_seq=1,
            granted_pairs=1,
            released_pairs=1,
            released_terminal_credits=2,
          )
          lu_gen_rej_res = machine.admission.handle_matrix_last_use(0, stale_gen_lu, _cyc)
          if lu_gen_rej_res != "rejected":
            fail(
              f"forged_old_echo_accepted: Gen-2 TaskKey + stale gen MATRIX_LAST_USE returned "
              f"{lu_gen_rej_res!r}, expected 'rejected'"
            )
          w1_snap_post = machine.admission.cu_budget_snapshot(0)
          if w1_snap_post is None or (
            w1_snap_post["used_pairs"],
            w1_snap_post["used_terminals"],
            w1_snap_post["releases"],
          ) != (w1_snap_pre["used_pairs"], w1_snap_pre["used_terminals"], w1_snap_pre["releases"]):
            fail(
              f"forged_old_echo_accepted: echo #7 mutated W1 credits: {w1_snap_pre!r} -> {w1_snap_post!r}"
            )
          group_lu_stale_after = int(machine.admission.stats["last_use_stale"])
          group_lu_gen_rej_after = int(machine.admission.stats["last_use_rejected"])
          # 8. Stale Gen-1 RESET_PHASE_ACK on Group reset_domain
          stale_rack = BoundaryMessage(
            "RESET_PHASE_ACK",
            "CTRL",
            "T2G",
            {"phase": "DRAIN", "run_generation": 1, "pending_to_reset": 0, "evidence_mask": 0x3F},
          )
          try:
            machine.reset_domain.observe_tile_reset_ack(0, stale_rack)
            fail("forged_old_echo_accepted: Group reset_domain accepted stale Gen-1 RESET_PHASE_ACK")
          except ResetPhaseError:
            group_rst_ack_rej += 1

      w2 = drive_group(
        group,
        {0: port},
        w1.end_cycle,
        budget,
        after_step=_observe_g2,
        closure_pending=port.closure_pending if instances > 1 else None,
      )
      if w2.incomplete is not None:
        _write_json(directory / "incomplete.json", w2.incomplete)
        raise CaptureError("INCOMPLETE", f"Gen 2 incomplete: {w2.incomplete['verdict']}")
      if not echo_injected or echo_before is None or echo_inject_edge is None:
        fail("late old-gen echoes were never injected during Gen 2")

      sim_id_g2 = _sim_handle_hex()
      g2_end_edge = int(port.abi.status().posedge_count)
      echo_after = port.abi.v4_echo_counters()
      if echo_after is None:
        fail("forged_old_echo_accepted: missing post-Gen-2 bp_cu_v4_echo_counters_v1 snapshot")
      st_final = port.abi.status()
      faults_g2 = _fault_records(group)
      residual = _residual_pending(group, {0: port})
      if (
        residual
        or faults_g2
        or group.sequencer.faulted
        or int(st_final.proto_err)
        or int(st_final.fatal_code)
      ):
        fail(
          f"old_echo_contaminates_new_gen: residual={residual} faults={faults_g2} "
          f"proto_err={st_final.proto_err} fatal={st_final.fatal_code}"
        )

      # Verify Gen 2 outputs bitwise-exact against independent golden
      g2_writable = output_bindings(gen2_program)
      g2_outputs: dict[str, bytes] = {}
      bitwise_exact = True
      for ctx, views in g2_writable.items():
        for label, b in views.items():
          got = store.read_hbm(b.base_iova, b.size_bytes)
          g2_outputs[label] = got
          if ctx in gen2_expected and got != gen2_expected[ctx]:
            bitwise_exact = False
      if not bitwise_exact:
        fail("old_echo_contaminates_new_gen: Gen 2 output mismatched independent BF16 golden")

      # Check W1 final conservation
      final_w1 = group.admission.cu_budget_snapshot(0)
      if final_w1 is None:
        fail("missing W1 budget snapshot")

      # Compute Gen 2 CTRL sequence continuity & cold PROGRAM_INSTALL(E+1) verification
      g2_g2t_seqs = [seq for _, _, seq in ctrl_g2t_seqs[g1_g2t_idx_mark:]]
      g2_t2g_seqs = [seq for _, _, seq in ctrl_t2g_seqs[g1_t2g_idx_mark:]]
      g2_prog_ready = prog_ready_edges[g1_prog_ready_mark:]
      g2_ready_by_pid_ep = {(pid, ep): edge for edge, pid, ep, _ in g2_prog_ready}

      slot_reuse_rows: list[dict[str, Any]] = []
      g2_install_anchor: int | None = None
      for ctx in sorted(g2_place):
        p2 = g2_place[ctx]
        slot_bit = 0 if p2["slot"] == "A" else 1
        was_inv = bool((py_inv_mask >> slot_bit) & 1)
        pid2 = int(g2_selected[ctx].setup.program_id)
        ready_edge = g2_ready_by_pid_ep.get((pid2, p2["program_epoch"]))
        if ready_edge is not None and (g2_install_anchor is None or ready_edge < g2_install_anchor):
          g2_install_anchor = ready_edge
        if ctx in g1_place:
          p1 = g1_place[ctx]
          slot_reuse_rows.append(
            {
              "reused_from_gen1": True,
              "gen1_ctx_slot": p1["ctx_slot"],
              "gen2_ctx_slot": p2["ctx_slot"],
              "gen1_ctx_generation": p1["ctx_gen"],
              "gen2_ctx_generation": p2["ctx_gen"],
              "gen1_frame_generation": p1["arena_gen"],
              "gen2_frame_generation": p2["arena_gen"],
              "gen1_bank_base": p1["bank_base"],
              "gen2_bank_base": p2["bank_base"],
              "gen1_bank_bytes": p1["bank_bytes"],
              "gen2_bank_bytes": p2["bank_bytes"],
              "gen1_program_epoch": p1["program_epoch"],
              "gen2_program_epoch": p2["program_epoch"],
              "invalidated_in_reset": was_inv,
              "gen2_cold_install_verified": ready_edge is not None and ready_edge > reset_end_edge,
            }
          )
        else:
          # Partial-slot second context (installed only in Gen 2 at original epoch E)
          slot_reuse_rows.append(
            {
              "reused_from_gen1": False,
              "gen1_ctx_slot": p2["ctx_slot"],
              "gen2_ctx_slot": p2["ctx_slot"],
              "gen1_ctx_generation": 0,
              "gen2_ctx_generation": p2["ctx_gen"],
              "gen1_frame_generation": 0,
              "gen2_frame_generation": p2["arena_gen"],
              "gen1_bank_base": [0, 0, 0, 0],
              "gen2_bank_base": p2["bank_base"],
              "gen1_bank_bytes": [0, 0, 0, 0],
              "gen2_bank_bytes": p2["bank_bytes"],
              "gen1_program_epoch": int(gen1_program.projections[0].identity.program_epoch),
              "gen2_program_epoch": p2["program_epoch"],
              "invalidated_in_reset": was_inv,
              "gen2_cold_install_verified": ready_edge is not None and ready_edge > reset_end_edge,
            }
          )

      g1_owner_base = [
        {
          "ctx_slot": ctx,
          "ctx_generation": g1_place[ctx]["ctx_gen"],
          "first_edge": int(g1_admissions[ctx]["accept_edge"]),
          "last_edge": g1_end_edge,
        }
        for ctx in sorted(g1_admissions)
      ]
      g2_owner_base = [
        {
          "ctx_slot": ctx,
          "ctx_generation": g2_place[ctx]["ctx_gen"],
          "first_edge": int(g2_admissions[ctx]["accept_edge"]),
          "last_edge": g2_end_edge,
        }
        for ctx in sorted(g2_admissions)
      ]

      g2_results = []
      while (vme_res := port.read_vme_result()) is not None:
        g2_results.append(vme_res)
      g2_adm_by_ow = {
        (int(g2_place[ctx]["ctx_slot"]), int(g2_place[ctx]["ctx_gen"])): {
          k: v for k, v in rec.items() if k != "accept_edge"
        }
        for ctx, rec in g2_admissions.items()
      }
      g2_setups_by_ow = {
        (int(g2_place[ctx]["ctx_slot"]), int(g2_place[ctx]["ctx_gen"])): replace(
          g2_selected[ctx].setup, program_epoch=int(g2_place[ctx]["program_epoch"])
        )
        for ctx in g2_admissions
      }
      g2_flags = task_flags(g2_results, g2_adm_by_ow, g2_setups_by_ow)

      combined_window_admissions = [
        {k: v for k, v in rec.items() if k != "accept_edge"} for rec in g1_admissions.values()
      ] + [{k: v for k, v in rec.items() if k != "accept_edge"} for rec in g2_admissions.values()]
      save_window(
        directory,
        passive=normal is not None,
        inputs=identity,
        admissions=combined_window_admissions,
        first_edge=first_edge,
        window=w2,
        flags=g2_flags,
        outputs=g2_outputs,
        nonce=passive_nonce,
      )
      port.save_boundary(directory)

      report: dict[str, Any] = {
        "verdict": "PASS",
        "timeout_seen": False,
        "full_tile_rtl": True,
        "same_dut_continuous": True,
        "instances": instances,
        "provider": f"cu_exec_v4_n{instances}",
        "cancel_point": cancel_point,
        "cancel_trigger_witness": cancel_trigger_witness,
        "port_reset_called": port._port_reset_count > 0,
        "window_edges": {
          "gen1_start": g1_start_edge,
          "gen1_end": g1_end_edge,
          "reset_start": reset_start_edge,
          "reset_end": reset_end_edge,
          "gen2_start": g2_start_edge,
          "gen2_end": g2_end_edge,
          "total_posedges": int(st_final.posedge_count),
        },
        "seq_continuity": {
          "t2g_seq_gap_seen": int(port.t2g_seq_gap_seen),
          "credits_conserved": bool(group.credit_invariants_hold() and port.credit_invariant_holds()),
          "gen1_g2t_ctrl_seq_end": g1_g2t_ctrl_end,
          "gen2_g2t_ctrl_seq_start": min(g2_g2t_seqs) if g2_g2t_seqs else 0,
          "gen1_t2g_ctrl_seq_end": g1_t2g_ctrl_end,
          "gen2_t2g_ctrl_seq_start": min(g2_t2g_seqs) if g2_t2g_seqs else 0,
        },
        "reset_phases": reset_ack_rows,
        "gen1_owners": g1_owner_base,
        "gen2_owners": g2_owner_base,
        "w1_conservation": {
          "used_pairs_end": int(final_w1["used_pairs"]),
          "used_terminals_end": int(final_w1["used_terminals"]),
          "reserves": int(final_w1["reserves"]),
          "releases": int(final_w1["releases"]),
          "peak_pairs": peak_pairs,
          "peak_terminals": peak_terminals,
          "double_return_detected": int(final_w1["releases"]) > int(final_w1["reserves"]),
          "last_use_double_return": (
            cancel_point == "during_matrix_last_use_hold"
            and int(group.admission.stats["last_use_applied"]) != 0
          ),
        },
        "immutability": {"gen1_y_sentinel_intact": gen1_y_intact, "ev_done_overwritten": 0},
        "slot_reuse": slot_reuse_rows,
        "late_echoes": {
          "inject_edge": echo_inject_edge,
          "any_echo_accepted": False,
          "stale_cancels_delta": int(echo_after["stale_cancels"]) - int(echo_before["stale_cancels"]),
          "stale_retires_delta": int(echo_after["stale_retires"]) - int(echo_before["stale_retires"]),
          "reset_req_rejects_delta": (
            int(echo_after["reset_req_rejects"]) - int(echo_before["reset_req_rejects"])
          ),
          "wire_ev_refused_delta": int(echo_after["wire_ev_refused"]) - int(echo_before["wire_ev_refused"]),
          "stale_mem_rsps_delta": int(echo_after["stale_mem_rsps"]) - int(echo_before["stale_mem_rsps"]),
          "cancel_faults_delta": int(echo_after["cancel_faults"]) - int(echo_before["cancel_faults"]),
          "stale_bind_rejected": port.probe_bind_reject_edge is not None,
          "stale_bind_reject_edge": port.probe_bind_reject_edge,
          "group_last_use_stale_delta": group_lu_stale_after - group_lu_stale_before,
          "group_last_use_gen_mismatch_rejected_delta": group_lu_gen_rej_after - group_lu_gen_rej_before,
          "group_last_use_rejected_delta": (
            (group_lu_stale_after - group_lu_stale_before)
            + (group_lu_gen_rej_after - group_lu_gen_rej_before)
          ),
          "group_reset_ack_rejected_delta": group_rst_ack_rej,
          "gen1_settled_mem_rsp_count": len(g1_mem_rsp_headers),
          "replayed_mem_rsp_header": replayed_mem_rsp,
          "hardware_rejections": {
            "stale_cancels_delta": int(echo_after["stale_cancels"]) - int(echo_before["stale_cancels"]),
            "stale_retires_delta": int(echo_after["stale_retires"]) - int(echo_before["stale_retires"]),
            "reset_req_rejects_delta": (
              int(echo_after["reset_req_rejects"]) - int(echo_before["reset_req_rejects"])
            ),
            "wire_ev_refused_delta": int(echo_after["wire_ev_refused"])
            - int(echo_before["wire_ev_refused"]),
            "stale_mem_rsps_delta": int(echo_after["stale_mem_rsps"]) - int(echo_before["stale_mem_rsps"]),
            "stale_bind_rejected": port.probe_bind_reject_edge is not None,
          },
          "python_group_rejections": {
            "group_last_use_stale_delta": group_lu_stale_after - group_lu_stale_before,
            "group_last_use_gen_mismatch_rejected_delta": group_lu_gen_rej_after - group_lu_gen_rej_before,
            "group_reset_ack_rejected_delta": group_rst_ack_rej,
          },
        },
        "gen2_result": {
          "bitwise_exact": bitwise_exact,
          "faults": faults_g2,
          "proto_err": int(st_final.proto_err),
          "fatal_code": int(st_final.fatal_code),
          "flags": g2_flags,
          "output_sha256": {k: hashlib.sha256(v).hexdigest() for k, v in sorted(g2_outputs.items())},
        },
        "cancel_reuse_anchors": {
          "gen1_accept": min(int(r["accept_edge"]) for r in g1_admissions.values()),
          "cancel_trigger": cancel_trigger_edge,
          "cancel_wire": cancel_wire_edges[0] if cancel_wire_edges else cancel_trigger_edge,
          "gen1_settle": g1_end_edge,
          "reset_phases": {row["phase"]: row["ack_edge"] for row in reset_ack_rows},
          "gen2_install_e_plus_1": g2_install_anchor or g2_start_edge,
          "gen2_admit": min(int(r["accept_edge"]) for r in g2_admissions.values()),
          "late_echo_inject": echo_inject_edge,
          "gen2_complete": g2_end_edge,
        },
      }
      _write_json(directory / "services.json", report)
      return report | {
        "sim_session_ids": {"gen1": sim_id_g1, "reset": sim_id_rst, "gen2": sim_id_g2},
        "cancel_wire_by_owner": {f"{c}:{g}": e for (c, g), e in cancel_wire_by_owner.items()},
      }
    finally:
      port.close()


def run_v4_cancel_reset_reuse(
  *,
  gen1_program: CuProgram,
  gen2_program: CuProgram,
  library: Path,
  receipt_sha256: str,
  identity: dict[str, Any],
  gen1_inputs: dict[str, bytes],
  gen2_inputs: dict[str, bytes],
  gen2_expected: dict[int, bytes],
  cancel_point: str,
  out: Path,
  budget: int = 200000,
  send_poison: bool = True,
  gen1_programs: dict[int, CuProgram] | None = None,
  gen2_programs: dict[int, CuProgram] | None = None,
) -> dict[str, Any]:
  """Paired normal/passive continuous same-DUT V4-16 runner graded by check_v4_cancel_reset_reuse."""
  from hardware.coral_nexus.verification.checkers.cu_terminal_credits import check_v4_cancel_reset_reuse

  out.mkdir(parents=True, exist_ok=True)
  common: dict[str, Any] = {
    "gen1_program": gen1_program,
    "gen2_program": gen2_program,
    "library": library,
    "receipt_sha256": receipt_sha256,
    "identity": identity,
    "gen1_inputs": gen1_inputs,
    "gen2_inputs": gen2_inputs,
    "gen2_expected": gen2_expected,
    "cancel_point": cancel_point,
    "budget": budget,
    "send_poison": send_poison,
    "gen1_programs": gen1_programs,
    "gen2_programs": gen2_programs,
  }
  normal_full = _run_v4_cancel_reset_reuse_once(**common, directory=out / "normal", normal=None)
  passive_full = _run_v4_cancel_reset_reuse_once(**common, directory=out / "passive", normal=out / "normal")
  normal_cmp = {k: v for k, v in normal_full.items() if k != "sim_session_ids"}
  passive_cmp = {k: v for k, v in passive_full.items() if k != "sim_session_ids"}
  paired_equal = normal_cmp == passive_cmp
  if not paired_equal:
    fail("observation changed the continuous same-DUT cancel/reset/reuse transcript")

  drain_ack_edge = int(passive_full["cancel_reuse_anchors"]["reset_phases"]["DRAIN"])
  raw_cancel_map = passive_full.get("cancel_wire_by_owner") or {}
  cancel_by_owner = {
    (int(k.split(":")[0]), int(k.split(":")[1])): int(v) for k, v in raw_cancel_map.items()
  }
  g1_owners, g2_owners, move_keys, ev_done_overwritten = _v4_read_w6_owner_stats(
    out / "passive/edges.jsonl",
    passive_full["gen1_owners"],
    passive_full["gen2_owners"],
    passive_full["window_edges"],
    drain_ack_edge=drain_ack_edge,
    cancel_wire_by_owner=cancel_by_owner,
    manifest_path=out / "passive/manifest.json",
    mfe_w6_path=out / "passive/probe/mfe_w6.jsonl",
  )
  report = {k: v for k, v in passive_full.items() if k != "cancel_wire_by_owner"}
  report["gen1_owners"] = g1_owners
  report["gen2_owners"] = g2_owners
  report["move_keys"] = move_keys
  report["immutability"] = dict(report["immutability"], ev_done_overwritten=ev_done_overwritten)
  report["paired_normal_passive_checked"] = True
  report["paired_normal_passive_equal"] = paired_equal
  grade = check_v4_cancel_reset_reuse(report)
  report["grade"] = grade
  _write_json(out / "report.json", report)
  return report
