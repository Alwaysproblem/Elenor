"""One real CU Tile. Scenarios select pinned schedules, never DUT operations or results."""

from __future__ import annotations

import ctypes
import hashlib
import json
import sys
from contextlib import nullcontext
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
from ..package.cu_progress import R5_SELECTION_VERSION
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
from .tile_port import BoundaryMessage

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
    self._b_tickets: dict[int, dict[str, Any]] = {}
    self._b_reply_queue: list[dict[str, Any]] = []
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
    if group._route_sequence != len(self._b_routes):
      for route in group._grid_routes.values():
        if route.ready_seq < len(self._b_routes):
          continue
        trace = group._role_trace[route.event_id]
        if (
          route.ready_seq != len(self._b_routes)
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
    for ticket in group.admission.tickets.values():
      row = self._b_tickets.get(ticket.txn_id)
      if row is None:
        if ticket.created_cycle != cycle or len(self._b_tickets) >= _BOUNDARY_MAX_TICKETS:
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
      "tickets": list(self._b_tickets.values()),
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
          if ticket.last_use_locked:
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
