"""Cross-boundary task-admission coordinator (C035 / W1-04).

Python Tiles keep the verbatim migration of ``TileGroup._step_task_admission``
selection plus ``_commit_route_task``: one atomic commit decision per Tile per
Tick, original wait reasons/fault cutlines/trace timing, ``route.admissions``
authoritative, no ticket or extra per-task state on that path, zero boundary
frames by default.

External Tiles (``group.boundary_ports`` ids only) run a bounded multi-ticket
FSM over C017 CTRL: ``PLAN -> PARENT_PREP -> HOLD_REQ -> HOLD_ACKED ->
BINDING -> BIND_ACKED -> FINAL_COMMIT -> ACCEPTED``. The v6 launch binding
(``TASK_BIND_DESC`` per immutable descriptor, then ``TASK_BIND`` with the sealed
program identity) is delivered between HOLD_READY and FINAL; FINAL is issued
only after the Tile's ACK(``TASK_BIND``, ACCEPTED), so a refused binding is
still compensated pre-FINAL. Keyed ``TICKET_ROLLBACK`` compensates pre-FINAL
failures of a planned transaction. A stale pool snapshot grants no
hold. Re-plan only after compensation and a newer version from the Tile;
the Group never guesses the version or advances the Task generation. Use
``CANCEL_TASK`` + real drain after a FINAL was issued (CANCEL_TASK has no txn
id: no ACK required or trusted; only TASK_COMPLETION via retirement closes).
A pure PLAN WAIT that established no peer ticket closes locally; an
ACK-ambiguous cancel first disambiguates the in-flight PLAN ACK.  A negative
FINAL never rolls back: it drains with parents retained, and an ACK(FAULT) on
a P1-accepted FINAL is the irrevocable acknowledged-failure window
(``ticket.can_retire``; ERROR/TIMEOUT/RESET terminals only, never DONE).

Parent accounting is exact and reversible: PARENT_PREP takes L2 pins, one R
lease slot (cap-checked), and one ``EventTable.acquire_participant`` reference
on the root's already-bound dispatch event (per-root quota reused, never
re-billed); failures unwind in reverse and the ticket is kept until the exact
release proof. CU exec sessions also reserve Task capacity at PARENT_PREP.
These credits stay with the slot until COMPENSATED or actual retirement,
not just until parent unwind, a phase boundary or a cancel request.
ACKs match only a stage this coordinator issued on the SAME
link whose frame crossed ``port.g2t_accepted_seq('CTRL')``; illegal outcomes,
foreign links and forged stages raise ``AdmissionProtocolError`` with zero
effects.  Enqueued CTRL frames drain FIFO under freeze: ``advance`` keeps
sending owed rollbacks/cancels every Tick.
"""

from __future__ import annotations

import enum
from collections import OrderedDict
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from ..execution_ir import TaskIdentity, launch_descriptors
from ..immutable import FrozenMap
from ..memory.allocator import (
  AdmissionFailure,
  AdmissionFailureKind,
  AllocationHandle,
  MemoryInvariantError,
)
from ..runtime.event_table import EventProtocolError
from ..runtime.program_table import ProgramIdentity, ResidencyError, ResidencyState
from . import wire
from .native_services import ServicePacket
from .tile_port import BoundaryMessage, CuLastUseReceipt, TaskKey, wire_message_seq

if TYPE_CHECKING:  # tile_group imports this module at module scope; stay import-cycle free
  from ..tile import TileAdmission
  from ..tile_group import TileGroup, _GridRoute
  from .cu_budget import CuCapacity, CuTaskBudget
  from .cu_exec_projection import CuExecProjection

# Legal ACK outcomes per issued stage (native endpoint contract).  An outcome
# outside a stage's set is malformed and authorizes nothing.
_LEGAL_OUTCOMES: dict[str, frozenset[str]] = {
  "TASK_PLAN": frozenset({"ACCEPTED", "WAIT", "FAULT"}),
  "TASK_COMMIT": frozenset({"HOLD_READY", "WAIT", "FAULT", "STALE"}),
  "TASK_COMMIT_FINAL": frozenset({"ACCEPTED", "WAIT", "FAULT"}),
  "TASK_BIND": frozenset({"ACCEPTED", "FAULT"}),
  "TICKET_ROLLBACK": frozenset({"COMPENSATED", "FAULT", "STALE"}),
}


class AdmissionProtocolError(MemoryInvariantError):
  """A boundary admission response that matches no issued stage; zero effects."""


class AdmissionState(enum.Enum):
  """One admission transaction's bounded FSM (external Tiles)."""

  PLAN = "plan"  # TASK_PLAN outstanding; zero side effects anywhere
  PARENT_PREP = "parent_prep"  # PLAN ACKed; may wait for CU capacity before taking parent resources
  HOLD_REQ = "hold_req"  # TASK_COMMIT outstanding (Tile hold may be establishing)
  HOLD_ACKED = "hold_acked"  # Tile confirmed the local hold; launch binding pending
  BINDING = "binding"  # TASK_BIND_DESC / TASK_BIND frames still owed (v6 launch binding)
  BIND_ACKED = "bind_acked"  # TASK_BIND ACCEPTED; FINAL pending
  FINAL_COMMIT = "final_commit"  # TASK_COMMIT_FINAL issued (irreversible cutline)
  ACCEPTED = "accepted"  # FINAL ACKed ACCEPTED; execution may begin
  COMPENSATE = "compensate"  # parent unwound; TICKET_ROLLBACK owed/outstanding, slot held for ACK
  COMPENSATED = "compensated"  # exact release proof collected; ticket closed
  CANCELLING = "cancelling"  # post-FINAL: CANCEL_TASK/drain; only a real terminal closes


@dataclass(frozen=True)
class _LaunchRegistration:
  identity: ProgramIdentity
  descriptors: tuple[Mapping[str, Any], ...]


@dataclass
class _ExecPrograms:
  capacity: CuCapacity
  budgets: dict[tuple[ProgramIdentity, int], CuTaskBudget]
  reserves: int = 0
  releases: int = 0


@dataclass
class AdmissionTicket:
  """One external admission transaction's live record (bounded: slots x dispatch capacity)."""

  route: _GridRoute
  task: TaskIdentity
  key: TaskKey
  tile_id: int
  txn_id: int
  ctx_slot: int
  ctx_generation: int
  pool_epoch: int
  pool_version: int
  created_cycle: int
  state: AdmissionState = AdmissionState.PLAN
  accepted: bool = False
  arena_alloc_gen: int | None = None  # set only after both HOLD_READY and its resource report
  wait_reason: str | None = None
  cancel_requested: bool = False
  parent_held: bool = False
  stage_seq: dict[str, int] = field(default_factory=dict)  # issued stage -> stamped message_seq
  resolved: dict[str, str] = field(default_factory=dict)  # stage -> first latched outcome
  completed_cycle: int | None = None
  pool_report: tuple[int, int] | None = None  # Tile pool version and slot's observed Arena generation
  # Installation failed after irrevocable authorization: may drain a failure,
  # but never announce Task acceptance or DONE.
  final_fault_acknowledged: bool = False
  wait_gate_epoch: int | None = None
  # v6 launch binding: TASK_BIND_DESC records sent after HOLD_READY (C040a).
  # None until HOLD_READY computes them.
  bind_descs: tuple[dict[str, int], ...] | None = None
  bind_sent: int = 0  # descriptor frames already on the link
  bind_program: dict[str, int | bytes] = field(default_factory=dict)
  memory_bindings: dict[int, AllocationHandle] = field(default_factory=dict)
  # Real PROGRAM lifecycle ownership (C040e). ``program_ref_owned`` means this
  # ticket itself holds exactly one manager reference keyed by ``key``.  A cold
  # install may authorize FINAL only after the actual PROGRAM_READY frame it
  # generated was accepted on this link; a warm hit carries no new frame.
  program_ref_owned: bool = False
  program_wire_ready_required: bool = False
  cu_budget: CuTaskBudget | None = None  # held through keyed rollback or retirement
  last_use_locked: bool = False
  last_use_receipt: CuLastUseReceipt | None = None

  @property
  def can_retire(self) -> bool:
    """RETIRE_READY binds to accepted ownership or the acknowledged-failure
    window; PHASE_SIGNAL and a DONE terminal still require ``accepted``."""
    return self.accepted or self.final_fault_acknowledged


class AdmissionCoordinator:
  """Group-side admission owner for one ``TileGroup`` (Python + external paths)."""

  def __init__(
    self, group: TileGroup, context_count: int, *, pool_epoch: int = 0, pool_version: int = 0
  ) -> None:
    if isinstance(context_count, bool) or not isinstance(context_count, int) or context_count < 1:
      raise ValueError("context_count must be a positive int")
    if isinstance(pool_epoch, bool) or not isinstance(pool_epoch, int) or pool_epoch < 0:
      raise ValueError("pool_epoch must be a non-negative int")
    if isinstance(pool_version, bool) or not isinstance(pool_version, int) or pool_version < 0:
      raise ValueError("pool_version must be a non-negative int")
    self.group = group
    self.context_count = context_count
    # Remote L1 owner's pool identity: fixture-declared initial values; the
    # per-link mirror advances only from a matched HOLD response and resource report.
    self.pool_epoch = pool_epoch
    self.pool_version = pool_version
    self.tickets: dict[tuple[int, TaskKey], AdmissionTicket] = {}
    self._txn_index: dict[int, AdmissionTicket] = {}
    self._slot_owner: dict[int, dict[int, AdmissionTicket]] = {}
    self._slot_generations: dict[int, list[int]] = {}
    self._link_pool_version: dict[int, int] = {}
    self._stale_reports: dict[tuple[int, int], tuple[int, int]] = {}  # one prior retry sample per slot
    # Closed transactions are retained only within the C017 dedup window.
    self._resolved: OrderedDict[int, tuple[int, frozenset[tuple[str, str]]]] = OrderedDict()
    self._next_txn_id = 1
    # C036: event-driven L1 gate wake bookkeeping (no per-tick gate polling). The latch is
    # written only by GateWakeCoordinator.register() on every L1 transition; step() never
    # reads ProfileController. The gate is closed until the controller's first open.
    self._l1_closed = True
    self._l1_gate_parked_epoch: int | None = None
    self._l1_gate_parked_route_seq: int = -1
    # v6 launch registry: (dispatch binding_id, role_id) -> registered launch record. An
    # external Task with no registered launch is a configuration fault, never
    # a silent default.
    self._launches: dict[tuple[str, int], _LaunchRegistration] = {}
    self._exec_programs: dict[int, _ExecPrograms] = {}
    # An optional host scheduling policy can delay an otherwise legal FINAL. It cannot
    # bypass program readiness, change its owner, or block cancellation/cleanup.
    self.final_issue_policy: Callable[[AdmissionTicket, int], bool] | None = None
    self.stats: dict[str, int] = {
      "tickets_accepted": 0,
      "tickets_wait_closed": 0,
      "tickets_faulted": 0,
      "tickets_compensated": 0,
      "tickets_cancelled": 0,
      "tickets_completed": 0,
      "last_use_applied": 0,
      "last_use_duplicates": 0,
      "last_use_rejected": 0,
      "last_use_stale": 0,
      "acks_stale": 0,
      "resource_updates_matched": 0,
      "resource_updates_stale": 0,
      "resource_updates_unmatched": 0,
      "gate_park_events": 0,
      "gate_wake_events": 0,
      "gate_suppressed_ticks": 0,
      "hold_gate_park_events": 0,
      "hold_gate_wake_events": 0,
      "hold_gate_suppressed_ticks": 0,
      "candidate_scans": 0,
      "bind_descs_sent": 0,
      "binds_issued": 0,
      "program_warm_hits": 0,
      "program_cold_installs": 0,
      "program_ready_waits": 0,
      "program_references_released": 0,
    }

  # ---- candidate selection (migrated from TileGroup._step_task_admission) ----

  def note_l1_gate(self, closed: bool) -> None:
    """L1 transition latch: the only input that opens or closes step()."""
    self._l1_closed = closed

  def wake_on_l1_gate(self, gate_epoch: int, cycle: int) -> bool:
    """Record one coalesced L1-gate open wake for step() and gate-parked HOLD tickets."""
    _ = cycle
    woke = False
    if self._l1_gate_parked_epoch is not None and gate_epoch > self._l1_gate_parked_epoch:
      self._l1_gate_parked_epoch = None
      self._l1_gate_parked_route_seq = -1
      self.stats["gate_wake_events"] += 1
      woke = True
    woke_holds = 0
    for ticket in self.tickets.values():
      if ticket.wait_gate_epoch is not None and gate_epoch > ticket.wait_gate_epoch:
        ticket.wait_gate_epoch = None
        if ticket.wait_reason == "WAIT_CONTROL_RESOURCE":
          ticket.wait_reason = None
        if ticket.route.wait_reasons.get(ticket.tile_id) == "WAIT_CONTROL_RESOURCE":
          ticket.route.wait_reasons.pop(ticket.tile_id, None)
        woke_holds += 1
    if woke_holds:
      self.stats["hold_gate_wake_events"] += woke_holds
      woke = True
    return woke

  def clear_gate_wait(self) -> None:
    self._l1_gate_parked_epoch = None
    self._l1_gate_parked_route_seq = -1
    for ticket in self.tickets.values():
      ticket.wait_gate_epoch = None

  def step(self, cycle: int) -> None:
    """Start candidates: one commit decision per Tile per Tick, deterministic."""
    group = self.group
    if self._l1_closed:
      gate_epoch = group.gate_wake.epoch("l1")
      route_seq = group._route_sequence
      if self._l1_gate_parked_epoch == gate_epoch and self._l1_gate_parked_route_seq == route_seq:
        self.stats["gate_suppressed_ticks"] += 1
        return
      self._l1_gate_parked_epoch = gate_epoch
      self._l1_gate_parked_route_seq = route_seq
      self.stats["gate_park_events"] += 1
      for queued_route in group._grid_routes.values():
        if queued_route.sequencer.faulted:
          continue
        for tile_id in queued_route.expected:
          if tile_id in queued_route.admissions or tile_id in queued_route.retired:
            continue
          tile = group.python_tiles_by_id.get(tile_id)
          if tile is None and (tile_id, self._task_key(queued_route.expected[tile_id])) in self.tickets:
            continue
          queued_route.wait_reasons[tile_id] = "WAIT_CONTROL_RESOURCE"
      return
    self._l1_gate_parked_epoch = None
    self._l1_gate_parked_route_seq = -1
    if not group._grid_routes:
      return
    self.stats["candidate_scans"] += 1
    current = group.profile_controller.active_modes["l1"]
    for tile_id in range(group.cfg.num_tiles):
      tile = group.python_tiles_by_id.get(tile_id)
      heads: dict[bool, _GridRoute] = {}
      for queued_route in group._grid_routes.values():
        if (
          queued_route.sequencer.faulted
          or tile_id not in queued_route.expected
          or tile_id in queued_route.admissions
          or tile_id in queued_route.retired
        ):
          continue
        if tile is None and (tile_id, self._task_key(queued_route.expected[tile_id])) in self.tickets:
          continue  # a live external ticket (incl. compensating) owns this task
        same = queued_route.request.requested_l1_mode == current
        heads.setdefault(same, queued_route)
      for same in (True, False):
        route = heads.get(same)
        if route is None:
          continue
        seq = route.sequencer
        assert seq.task is not None and seq.task.resource_contract is not None
        task = route.expected[tile_id]
        key = (seq.task.binding_id, seq.context_launch_generation, tile_id)
        leases = group._task_leases.get(key)
        if leases is not None and len(leases) >= seq.task.resource_contract.requested_contexts_per_tile:
          route.wait_reasons[tile_id] = "WAIT_CONTEXT_LIMIT"
          continue
        if tile is not None:
          candidate = tile.plan_admission(
            route.binding.tile_program, route.grid, route.event_id, task.task_id, route.binding.context_id
          )
          if candidate is None:
            route.wait_reasons[tile_id] = "WAIT_SLOT"
            continue
          if isinstance(candidate, AdmissionFailure):
            if candidate.kind is AdmissionFailureKind.TEMPORARY_CAPACITY:
              assert candidate.wait_reason is not None
              route.wait_reasons[tile_id] = candidate.wait_reason.value
              continue
            seq.mark_fault(candidate.reason)
            group.on_scheduler_fault(seq, candidate.reason, cycle)
            break
          try:
            self._commit_python(route, candidate, task, cycle)
          except (MemoryInvariantError, ValueError) as exc:
            seq.mark_fault(f"Task admission failed: {exc}")
            group.on_scheduler_fault(seq, seq.fault_reason, cycle)
            break
          group._task_leases.setdefault(key, set()).add(task)
          route.admissions[tile_id] = candidate
          route.wait_reasons.pop(tile_id, None)
          group._trace_task_lease("task_lease_acquire", route, task, tile_id, cycle, candidate.context_id)
          break
        if self._start_external(route, task, tile_id, cycle):
          break
        continue

  # ---- Python commit body (migrated verbatim from TileGroup._commit_route_task) ----

  def _commit_python(
    self, route: _GridRoute, admission: TileAdmission, task: TaskIdentity, cycle: int
  ) -> None:
    from ..tile import _TileContextMemory

    group = self.group
    binding, seq, tile = route.binding, route.sequencer, admission.tile
    program = binding.tile_program
    generation = seq.context_launch_generation
    l2_map = {
      index: group._l2_handles[(generation, slot)]
      for (index, _formal), slot in zip(
        ((i, f) for i, f in enumerate(program.formals) if f.space == "l2"), binding.actuals
      )
    }
    global_map = {}
    global_formals = [(i, formal) for i, formal in enumerate(program.formals) if formal.space == "global"]
    if len(global_formals) != len(binding.global_actuals):
      raise MemoryInvariantError("global actual/formal count mismatch")
    for (index, _formal), actual in zip(global_formals, binding.global_actuals):
      view = group._resolve_view(actual, generation, seq.formal_bindings)
      if view is None:
        raise MemoryInvariantError("missing global actual view")
      global_map[index] = view
    tile.commit_admission(admission, program, cycle)
    pinned = False
    try:
      group._pin_grid_l2(route.grid, binding, task, cycle)
      pinned = True
      group.program_table.register(
        program.program_id, program.version, program.program_hash, 0, program.text_bytes
      )
      admission.prepare_cycles = (
        group.program_table.ensure_resident(program.program_id, tile.tile_id, cycle)
        if group.runtime_enabled
        else 0
      )
      memory = _TileContextMemory(
        task_identity=task,
        l2_formal_handles=l2_map,
        global_formal_views=global_map,
        l1_handles=admission.l1_handles,
        l2_resolver=group.l2_sram,
        arena=admission.arena,
        binding_id=route.request.binding_id,
      )
      context = tile.load_program(
        program,
        binding.role_id,
        route.event_id,
        admission.prepare_cycles,
        admission.context_id,
        memory,
        task,
      )
      if context != admission.context_id:
        raise MemoryInvariantError("UCE binding failed after Arena commit")
      admission.bound = True
      group.profile_controller.note_user_issue(("l1",))
    except (MemoryInvariantError, ValueError):
      if pinned:
        group._unpin_task_l2(task, cycle)
      tile.abort_admission(admission, cycle)
      raise
    group._role_l1_handles[route.event_id][tile.tile_id] = admission.l1_handles
    tile.uce._phase_signal_callback = group._on_phase_signal
    for queue_id, queue in group.queues.items():
      tile.bind_stream(queue_id, queue)
    group.pmu.add_cycle("program_cold_load", admission.prepare_cycles)

  # ---- external boundary path ------------------------------------------

  def _start_external(self, route: _GridRoute, task: TaskIdentity, tile_id: int, cycle: int) -> bool:
    """Take ONE new external commit decision; False means a pure finite wait."""
    group = self.group
    port = group.boundary_ports.get(tile_id)
    if port is None:
      raise MemoryInvariantError(f"tile {tile_id} has neither a local ComputeTile nor a boundary port")
    owners = self._slot_owner.setdefault(tile_id, {})
    # Bounded admission-transaction metadata is separate from local Context
    # occupancy: dispatch_capacity bounds live tickets per Tile, context slots
    # bound the Tile-local hold layout.  Nothing L1 is reserved at PLAN.
    if len(owners) >= group.scheduler_config.dispatch_capacity:
      route.wait_reasons[tile_id] = "WAIT_CONTROL_RESOURCE"
      return False
    preferred = route.binding.context_id
    if preferred is not None and not 0 <= preferred < self.context_count:
      self._fault(route, f"tile {tile_id}: authored context id {preferred} is out of range", cycle)
      self.stats["tickets_faulted"] += 1
      return False
    if preferred is not None:
      # Authored slot pinning is strict: an occupied authored slot waits and
      # never falls through to another free slot.
      slot: int | None = preferred
    else:
      slot = next((s for s in range(self.context_count) if s not in owners), None)
    if slot is None or slot in owners:
      route.wait_reasons[tile_id] = "WAIT_SLOT"
      return False
    if not port.outbox_ready("CTRL") or group.gate_wake.has_pending_notify(tile_id, "l1"):
      route.wait_reasons[tile_id] = "WAIT_CONTROL_RESOURCE"
      return False
    ticket = AdmissionTicket(
      route=route,
      task=task,
      key=self._task_key(task),
      tile_id=tile_id,
      txn_id=self._next_txn_id,
      ctx_slot=slot,
      ctx_generation=self._slot_generations.setdefault(tile_id, [0] * self.context_count)[slot],
      pool_epoch=self.pool_epoch,
      pool_version=self._link_pool_version.get(tile_id, self.pool_version),
      created_cycle=cycle,
    )
    self._next_txn_id += 1
    owners[slot] = ticket
    self.tickets[(tile_id, ticket.key)] = ticket
    self._txn_index[ticket.txn_id] = ticket
    self._send_ctrl(
      ticket,
      "TASK_PLAN",
      {"txn_id": ticket.txn_id, "pool_epoch": ticket.pool_epoch, "pool_version": ticket.pool_version},
      cycle,
    )
    route.wait_reasons.pop(tile_id, None)
    return True

  def advance(self, cycle: int) -> None:
    """Progress already-started transactions; runs even while the Group is frozen."""
    finals_authorized: set[int] = set()
    for ticket in tuple(self.tickets.values()):
      if ticket.state is AdmissionState.PARENT_PREP:
        if "TASK_COMMIT" not in ticket.stage_seq:
          if ticket.wait_gate_epoch is not None:
            self.stats["hold_gate_suppressed_ticks"] += 1
            continue
          if self.group.profile_controller.issue_gate_closed("l1"):
            ticket.wait_gate_epoch = self.group.gate_wake.epoch("l1")
            ticket.wait_reason = "WAIT_CONTROL_RESOURCE"
            ticket.route.wait_reasons[ticket.tile_id] = "WAIT_CONTROL_RESOURCE"
            self.stats["hold_gate_park_events"] += 1
            continue
          if self.group.gate_wake.has_pending_notify(ticket.tile_id, "l1"):
            continue
          port = self._port_or_fail(ticket)
          if not ticket.parent_held:
            if not port.outbox_ready("CTRL"):
              continue  # never take parent books while unable to proceed this Tick
            if not self._acquire_parent(ticket, cycle):
              continue  # parked for CU capacity or unwinding through compensation
          if port.outbox_ready("CTRL"):
            layout = ticket.route.binding.tile_program.layout
            assert layout is not None  # checked when the Grid Route was registered
            self._send_ctrl(
              ticket,
              "TASK_COMMIT",
              {
                "txn_id": ticket.txn_id,
                "ctx_slot": ticket.ctx_slot,
                "ctx_generation": ticket.ctx_generation,
                "pool_version": ticket.pool_version,
                "l1_reserved_bytes": layout.reserved_bytes,
                "l1_stripe_bytes": layout.stripe_bytes,
              },
              cycle,
            )
            ticket.state = AdmissionState.HOLD_REQ
      elif ticket.state is AdmissionState.HOLD_ACKED:
        if ticket.bind_descs is None:
          self._build_launch_binding(ticket, cycle)
        if ticket.bind_descs is None:
          continue  # compensation owns a failed binding
        port = self._port_or_fail(ticket)
        while ticket.bind_sent < len(ticket.bind_descs) and port.outbox_ready("CTRL"):
          self._send_ctrl(
            ticket,
            "TASK_BIND_DESC",
            {
              "txn_id": ticket.txn_id,
              "ctx_slot": ticket.ctx_slot,
              "ctx_generation": ticket.ctx_generation,
              **ticket.bind_descs[ticket.bind_sent],
            },
            cycle,
            keyed=False,
          )
          ticket.bind_sent += 1
          self.stats["bind_descs_sent"] += 1
        if ticket.bind_sent == len(ticket.bind_descs) and port.outbox_ready("CTRL"):
          self._send_ctrl(
            ticket,
            "TASK_BIND",
            {
              **ticket.bind_program,
              "txn_id": ticket.txn_id,
              "ctx_slot": ticket.ctx_slot,
              "ctx_generation": ticket.ctx_generation,
              "desc_count": len(ticket.bind_descs),
            },
            cycle,
            keyed=False,
          )
          ticket.state = AdmissionState.BINDING
          self.stats["binds_issued"] += 1
      elif ticket.state is AdmissionState.BIND_ACKED:
        launch = self._launches[(ticket.route.request.binding_id, ticket.route.binding.role_id)]
        if (
          self.group.program_table.program_epoch(launch.identity, ticket.tile_id)
          != ticket.bind_program["program_epoch"]
        ):
          self._begin_compensation(ticket, cycle, fault_reason="program epoch changed before FINAL")
          continue
        if not self._acquire_program(ticket, cycle):
          continue  # retry the busy install port, or let compensation finish
        if not self._program_ready_for_final(ticket):
          self.stats["program_ready_waits"] += 1
          continue  # a cold install must earn wire-visible PROGRAM_READY first
        if self.final_issue_policy is not None and not self.final_issue_policy(ticket, cycle):
          continue
        # FINAL is the one irreversible authorization: at most one per Tile per
        # Tick, even when several holds pile up behind CTRL credit.
        if ticket.tile_id in finals_authorized:
          continue
        port = self._port_or_fail(ticket)
        if port.outbox_ready("CTRL"):
          self._send_ctrl(
            ticket,
            "TASK_COMMIT_FINAL",
            {"txn_id": ticket.txn_id, "ctx_slot": ticket.ctx_slot, "ctx_generation": ticket.ctx_generation},
            cycle,
          )
          ticket.state = AdmissionState.FINAL_COMMIT
          finals_authorized.add(ticket.tile_id)
      elif ticket.state is AdmissionState.COMPENSATE:
        self._send_rollback_if_owed(ticket, cycle)
      elif ticket.state is AdmissionState.CANCELLING:
        self._send_cancel_if_owed(ticket, cycle)

  def handle(self, tile_id: int, msg: BoundaryMessage, cycle: int) -> None:
    """Consume one T2G ACK / RESOURCE_UPDATE from ``tile_id``'s link."""
    if msg.direction != "T2G":
      raise AdmissionProtocolError(f"admission consumes T2G only, got {msg.message_type}/{msg.direction}")
    if msg.message_type == "ACK":
      self._handle_ack(tile_id, msg, cycle)
    elif msg.message_type == "RESOURCE_UPDATE":
      self._handle_resource_update(tile_id, msg, cycle)
    else:
      raise AdmissionProtocolError(f"admission cannot consume {msg.message_type} from tile {tile_id}")

  # ---- inbound ACK resolution -------------------------------------------

  def _handle_ack(self, tile_id: int, msg: BoundaryMessage, cycle: int) -> None:
    try:
      txn_id = int(msg.fields["txn_id"])
      ack_for = str(msg.fields["ack_for_message_type"])
      outcome = msg.fields["outcome"]
      wait_reason = msg.fields.get("wait_reason")
    except (KeyError, TypeError, ValueError) as exc:
      raise AdmissionProtocolError(f"tile {tile_id}: malformed ACK: {exc}") from exc
    # Link validation first, including closed history; nothing mutates before it.
    ticket = self._txn_index.get(txn_id)
    if ticket is None:
      resolved = self._resolved.get(txn_id)
      if resolved is not None and resolved[0] == tile_id and (ack_for, outcome) in resolved[1]:
        self.stats["acks_stale"] += 1  # bounded replay of an already-closed transaction
        return
      raise AdmissionProtocolError(f"tile {tile_id}: ACK for unissued transaction {txn_id} ({ack_for})")
    if ticket.tile_id != tile_id:
      raise AdmissionProtocolError(f"tile {tile_id}: ACK for txn {txn_id} owned by tile {ticket.tile_id}")
    stage_seq = ticket.stage_seq.get(ack_for)
    if stage_seq is None:
      raise AdmissionProtocolError(
        f"tile {tile_id}: ACK for unissued stage {ack_for} of txn {txn_id} in {ticket.state.name}"
      )
    if outcome is None or outcome not in _LEGAL_OUTCOMES.get(ack_for, frozenset()):
      raise AdmissionProtocolError(
        f"tile {tile_id}: txn {txn_id} stage {ack_for} carries illegal outcome {outcome!r}"
      )
    # P1 receipt proof: the link accepted the request frame before its ACK may
    # consume or release anything (forged/early ACK fails closed).
    watermark = self._port_or_fail(ticket).g2t_accepted_seq("CTRL")
    if stage_seq > watermark:
      raise AdmissionProtocolError(
        f"tile {tile_id}: ACK for txn {txn_id} stage {ack_for} was not accepted by the link "
        f"(seq {stage_seq}, accepted watermark {watermark})"
      )

    # Exactly one resolved outcome per issued stage: an identical duplicate is
    # inert; a conflicting re-answer is a protocol error.
    prior = ticket.resolved.get(ack_for)
    if prior is not None:
      if prior == outcome:
        self.stats["acks_stale"] += 1
        return
      raise AdmissionProtocolError(
        f"tile {tile_id}: txn {txn_id} stage {ack_for} re-answered {outcome!r} after {prior!r}"
      )
    ticket.resolved[ack_for] = outcome

    if ack_for == "TASK_PLAN":
      if ticket.state is not AdmissionState.PLAN:
        self.stats["acks_stale"] += 1
        return
      if outcome == "ACCEPTED":
        # A wire-accepted PLAN leaves bounded PLANNED metadata on the Tile:
        # a cancel-requested ticket must compensate it out for real.
        if ticket.cancel_requested:
          self._begin_compensation(ticket, cycle)
        else:
          ticket.state = AdmissionState.PARENT_PREP
      elif outcome == "WAIT":
        # Pure PLAN WAIT established no peer ticket: nothing to roll back.
        self._close_wait(ticket, wait_reason or "WAIT_CONTROL_RESOURCE", cycle)
        if ticket.cancel_requested:
          self._fault_cancelled(ticket, cycle)
      else:  # FAULT: no record was created for this txn, but the pairing broke
        self._fault_and_close(ticket, cycle, f"tile {tile_id}: TASK_PLAN {outcome} for txn {txn_id}")
      return

    if ack_for == "TASK_COMMIT":
      self._confirm_pool_report(ticket)
      if ticket.state is not AdmissionState.HOLD_REQ:
        # Late response under compensation/cancel: the rollback (or the drain)
        # already owns this transaction's Tile-side release.
        self.stats["acks_stale"] += 1
        return
      if outcome == "HOLD_READY":
        ticket.state = AdmissionState.HOLD_ACKED
      elif outcome == "WAIT":
        # No hold was established, but the native PLANNED metadata persists:
        # compensate it out through the exact proof before any fresh retry.
        self._begin_compensation(ticket, cycle, wait_reason=wait_reason or "WAIT_CONTROL_RESOURCE")
      elif outcome == "STALE":
        # The same-generation version report may arrive after either CTRL ACK.
        self._begin_compensation(ticket, cycle, wait_reason="STALE_VERSION")
      else:
        self._begin_compensation(ticket, cycle, fault_reason=f"tile {tile_id}: HOLD fault for {txn_id}")
      return

    if ack_for == "TASK_COMMIT_FINAL":
      # The FIRST valid FINAL outcome latches regardless of a prior cancel: a
      # FAULT under CANCELLING still binds the acknowledged-failure window
      # (can_retire) and initiates the root fail-stop with parents retained,
      # and the stage latch above keeps any later ACCEPTED replay from
      # flipping a fault-bound owner into accepted (or vice versa).
      if ticket.state is AdmissionState.CANCELLING:
        if outcome == "ACCEPTED":
          ticket.accepted = True  # first resolution only; the drain owns the outcome
        elif outcome == "FAULT":
          ticket.final_fault_acknowledged = True
          self._fault(ticket.route, f"tile {tile_id}: TASK_COMMIT_FINAL FAULT for txn {txn_id}", cycle)
          self.stats["tickets_faulted"] += 1
        return  # WAIT (or a latched echo) leaves the drain waiting on the terminal
      if ticket.state is not AdmissionState.FINAL_COMMIT:
        self.stats["acks_stale"] += 1
        return
      if outcome == "ACCEPTED":
        ticket.state = AdmissionState.ACCEPTED
        ticket.accepted = True
        self.stats["tickets_accepted"] += 1
        self._trace(ticket, "admission_accepted", cycle)
      else:
        # No rollback after an issued FINAL: fail closed, parents retained,
        # the Task drains for real; without a genuine terminal this stays
        # INCOMPLETE.
        ticket.state = AdmissionState.CANCELLING
        if outcome == "FAULT":
          ticket.final_fault_acknowledged = True
          self._fault(ticket.route, f"tile {tile_id}: TASK_COMMIT_FINAL FAULT for txn {txn_id}", cycle)
          self.stats["tickets_faulted"] += 1
        self._send_cancel_if_owed(ticket, cycle)
      return

    if ack_for == "TASK_BIND":
      if ticket.state is AdmissionState.BINDING:
        if outcome == "ACCEPTED":
          ticket.state = AdmissionState.BIND_ACKED
        else:  # FAULT: still pre-FINAL; compensate through the exact proof
          self._begin_compensation(
            ticket, cycle, fault_reason=f"tile {tile_id}: TASK_BIND FAULT for txn {txn_id}"
          )
      else:  # late response under compensation/cancel: the rollback owns the release
        self.stats["acks_stale"] += 1
      return

    # ack_for == "TICKET_ROLLBACK"; state must be COMPENSATE here.
    if ticket.state is not AdmissionState.COMPENSATE:
      self.stats["acks_stale"] += 1
      return
    if outcome == "COMPENSATED":
      self._finish_compensation(ticket, cycle)
    else:  # FAULT / STALE: refused rollback keeps every resource held
      self._fault(
        ticket.route,
        f"tile {ticket.tile_id}: TICKET_ROLLBACK {outcome} for txn {ticket.txn_id}; resources stay held",
        cycle,
      )

  def _handle_resource_update(self, tile_id: int, msg: BoundaryMessage, cycle: int) -> None:
    try:
      claimed_tile = int(msg.fields["tile_id"])
      slot = int(msg.fields["ctx_slot"])
      generation = int(msg.fields["ctx_generation"])
      version = int(msg.fields["version"])
      arena_alloc_gen = int(msg.fields["arena_alloc_gen"])
    except (KeyError, TypeError, ValueError) as exc:
      raise AdmissionProtocolError(f"tile {tile_id}: malformed RESOURCE_UPDATE: {exc}") from exc
    if claimed_tile != tile_id:
      raise AdmissionProtocolError(f"RESOURCE_UPDATE claims tile {claimed_tile} on tile {tile_id}'s link")
    ticket = self._slot_owner.get(tile_id, {}).get(slot)
    if ticket is None or ticket.ctx_generation != generation:
      self.stats["resource_updates_unmatched"] += 1
      return
    report = (version, arena_alloc_gen)
    if version < ticket.pool_version or report == self._stale_reports.get((tile_id, slot)):
      # Version-only retries retain their Context generation; a delayed old
      # sample may not install the slot's previous Arena on the new ticket.
      self.stats["resource_updates_stale"] += 1
      return
    # The hold must have crossed P1: the endpoint establishes (and reports)
    # only after the CTRL link accepted TASK_COMMIT, so an earlier update is
    # forged and grants nothing.
    hold_seq = ticket.stage_seq.get("TASK_COMMIT")
    accepted = self._port_or_fail(ticket).g2t_accepted_seq("CTRL")
    if hold_seq is None or hold_seq > accepted:
      raise AdmissionProtocolError(f"tile {tile_id}: RESOURCE_UPDATE precedes its accepted TASK_COMMIT")
    rollback_seq = ticket.stage_seq.get("TICKET_ROLLBACK")
    released = (
      ticket.state is AdmissionState.COMPENSATE
      and rollback_seq is not None
      and rollback_seq <= accepted
      and arena_alloc_gen == 0
    )
    if ticket.pool_report is not None:
      if report == ticket.pool_report:
        self.stats["resource_updates_stale"] += 1
        return
      old_version, old_arena = ticket.pool_report
      final_seq = ticket.stage_seq.get("TASK_COMMIT_FINAL")
      committed = final_seq is not None and final_seq <= accepted and old_arena == 0 and arena_alloc_gen > 0
      if version <= old_version or not (committed or released):
        raise AdmissionProtocolError(f"tile {tile_id}: conflicting resource report for txn {ticket.txn_id}")
    ticket.pool_report = report
    self._confirm_pool_report(ticket)
    if released:
      ticket.arena_alloc_gen = None
      self._link_pool_version[tile_id] = max(self._link_pool_version.get(tile_id, 0), version)
    if ticket.resolved.get("TICKET_ROLLBACK") == "COMPENSATED":
      self._finish_compensation(ticket, cycle)
    self.stats["resource_updates_matched"] += 1

  def _confirm_pool_report(self, ticket: AdmissionTicket) -> None:
    outcome = ticket.resolved.get("TASK_COMMIT")
    if ticket.pool_report is None or outcome not in ("HOLD_READY", "STALE"):
      return
    version, arena = ticket.pool_report
    if outcome == "HOLD_READY":
      # The real ledger owns a held reservation before COMMIT allocates its Arena identity.
      # Zero is a provisional HOLD report, never RETIRE authority.
      ticket.arena_alloc_gen = arena if arena > 0 else None
    elif version == ticket.pool_version:
      ticket.pool_report = None  # STALE alone is not evidence of a newer pool version
      return
    # With STALE, `arena` is the slot's historical allocation generation, not a grant.
    # An earlier valid pair still identifies its own Arena but cannot regress
    # the link watermark if another ticket's CTRL/EVENT pair completed first.
    self._link_pool_version[ticket.tile_id] = max(self._link_pool_version.get(ticket.tile_id, 0), version)

  # ---- parent acquisition / release (exact, reversible) ------------------

  def _requested_cu_budget(self, ticket: AdmissionTicket, programs: _ExecPrograms) -> CuTaskBudget | None:
    """Resolve the current launch and Tile epoch without reserving credit."""
    route = ticket.route
    launch = self._launches.get((route.request.binding_id, route.binding.role_id))
    if launch is None:
      return None
    epoch = self.group.program_table.program_epoch(launch.identity, ticket.tile_id)
    return programs.budgets.get((launch.identity, epoch))

  def _acquire_parent(self, ticket: AdmissionTicket, cycle: int) -> bool:
    """PARENT_PREP: check capacity, then commit all parent obligations together."""
    group = self.group
    route, task = ticket.route, ticket.task
    seq = route.sequencer
    assert seq.task is not None and seq.task.resource_contract is not None
    lease_key = (seq.task.binding_id, seq.context_launch_generation, ticket.tile_id)
    leases = group._task_leases.get(lease_key)
    if leases is not None and len(leases) >= seq.task.resource_contract.requested_contexts_per_tile:
      # R competition: no hold exists yet, but the ACKed PLAN's native
      # metadata does -- compensate it out before a fresh retry may re-plan.
      self._begin_compensation(ticket, cycle, wait_reason="WAIT_CONTEXT_LIMIT")
      return False
    programs = self._exec_programs.get(ticket.tile_id)
    budget = None
    if programs is not None:
      # Invalid/missing launches still reach the T004 pre-BIND refusal after HOLD_READY.
      # They may never spend CU credit, issue a descriptor or authorize a FINAL.
      budget = self._requested_cu_budget(ticket, programs)
      if budget is not None and not programs.capacity.fits(budget, *self._cu_usage(ticket.tile_id)):
        # Keep just the accepted PLAN metadata. No pins, lease, participant or Tile hold;
        # advance retries this same ticket, and a cancel still owes the keyed rollback.
        route.wait_reasons[ticket.tile_id] = ticket.wait_reason = "WAIT_CAPACITY"
        return False
    try:
      group._pin_grid_l2(route.grid, route.binding, task, cycle)
    except (MemoryInvariantError, ValueError) as exc:
      self._begin_compensation(ticket, cycle, fault_reason=f"Task admission failed: {exc}")
      return False
    group._task_leases.setdefault(lease_key, set()).add(task)
    try:
      group.event_table.acquire_participant(
        route.event_id, owner=group.scheduler.event_owner(seq), generation=seq.context_launch_generation
      )
    except EventProtocolError as exc:
      held = group._task_leases.get(lease_key)
      if held is not None:
        held.discard(task)
        if not held:
          del group._task_leases[lease_key]
      group._unpin_task_l2(task, cycle)
      self._begin_compensation(
        ticket, cycle, fault_reason=f"Task admission failed: dispatch participant: {exc}"
      )
      return False
    ticket.parent_held = True
    if programs is not None and budget is not None:
      ticket.cu_budget = budget
      programs.reserves += 1
      if ticket.wait_reason == "WAIT_CAPACITY":
        ticket.wait_reason = None
        route.wait_reasons.pop(ticket.tile_id, None)
    # The R lease is the ledger truth; public acceptance is traced separately
    # at the FINAL ACCEPTED point.
    group._trace_task_lease(
      "task_lease_acquire", route, task, ticket.tile_id, cycle, ticket.ctx_slot, ticket=ticket
    )
    return True

  def _release_parent(self, ticket: AdmissionTicket, cycle: int) -> None:
    """Unwind exactly what PARENT_PREP took, in reverse; idempotent."""
    if not ticket.parent_held:
      return
    group = self.group
    seq = ticket.route.sequencer
    try:
      group.event_table.release_participant(
        ticket.route.event_id,
        owner=group.scheduler.event_owner(seq),
        generation=seq.context_launch_generation,
        cycle=cycle,
      )
    except EventProtocolError as exc:
      raise AdmissionProtocolError(f"txn {ticket.txn_id}: participant release rejected: {exc}") from exc
    lease_key = (ticket.route.request.binding_id, ticket.task.grid.launch_generation, ticket.tile_id)
    leases = group._task_leases.get(lease_key)
    if leases is not None and ticket.task in leases:
      leases.remove(ticket.task)
      if not leases:
        del group._task_leases[lease_key]
    group._unpin_task_l2(ticket.task, cycle)
    group._trace_task_lease(
      "task_lease_release", ticket.route, ticket.task, ticket.tile_id, cycle, ticket.ctx_slot, ticket=ticket
    )
    ticket.parent_held = False

  # ---- cancellation ------------------------------------------------------

  def cancel(self, tile_id: int, key: TaskKey, cycle: int) -> None:
    """Cancel one live ticket; stale/double cancels never disturb a live txn."""
    ticket = self.tickets.get((tile_id, key))
    if ticket is not None:
      self._cancel_ticket(ticket, cycle)

  def cancel_all(self, cycle: int) -> None:
    """Cancel every live ticket in deterministic (tile, txn) order; idempotent."""
    for ticket in tuple(self.tickets.values()):
      self._cancel_ticket(ticket, cycle)

  def _cancel_ticket(self, ticket: AdmissionTicket, cycle: int) -> None:
    if ticket.state is AdmissionState.COMPENSATE:
      ticket.cancel_requested = True
      if ticket.resolved.get("TICKET_ROLLBACK") == "COMPENSATED":
        self._finish_compensation(ticket, cycle)
      return
    if ticket.state in (AdmissionState.CANCELLING, AdmissionState.COMPENSATED):
      return
    if ticket.completed_cycle is not None:
      return
    ticket.cancel_requested = True
    self.stats["tickets_cancelled"] += 1
    if ticket.state is AdmissionState.PLAN:
      # TASK_PLAN ACK still in flight: mark and disambiguate on its ACK (an
      # accepted PLAN leaves native metadata that must be rolled back; a pure
      # WAIT/FAULT leaves nothing and closes locally).
      return
    if ticket.state in (
      AdmissionState.PARENT_PREP,
      AdmissionState.HOLD_REQ,
      AdmissionState.HOLD_ACKED,
      AdmissionState.BINDING,
      AdmissionState.BIND_ACKED,
    ):
      # Pre-FINAL with the PLAN already wire-accepted: unwind the parent now,
      # send the keyed rollback and hold the control slot through the exact
      # COMPENSATED proof; the logical root fault follows the proof.
      self._begin_compensation(ticket, cycle)
      return
    # FINAL_COMMIT / ACCEPTED: the CTRL FIFO holds the FINAL, so the cancel
    # drains for real; success is only the TASK_COMPLETION terminal.
    ticket.state = AdmissionState.CANCELLING
    self._send_cancel_if_owed(ticket, cycle)

  # ---- completion --------------------------------------------------------

  def complete(self, ticket: AdmissionTicket, cycle: int) -> None:
    """Drop one external ticket after the shared parent close (retirement path)."""
    if self.tickets.get((ticket.tile_id, ticket.key)) is not ticket:
      if ticket.state is AdmissionState.COMPENSATED or ticket.completed_cycle is not None:
        return  # legitimately closed through compensation or a prior complete()
      raise AdmissionProtocolError("completion references a vanished non-completed admission ticket")
    if ticket.state not in (AdmissionState.ACCEPTED, AdmissionState.CANCELLING):
      raise AdmissionProtocolError(f"txn {ticket.txn_id} in state {ticket.state.name} cannot complete")
    if ticket.parent_held:
      # Retirement already released the pins/R lease (_finish_route_task);
      # the dispatch participant reference is ours and is released last.
      seq = ticket.route.sequencer
      try:
        self.group.event_table.release_participant(
          ticket.route.event_id,
          owner=self.group.scheduler.event_owner(seq),
          generation=seq.context_launch_generation,
          cycle=cycle,
        )
      except EventProtocolError as exc:
        raise AdmissionProtocolError(f"txn {ticket.txn_id}: participant release rejected: {exc}") from exc
      ticket.parent_held = False
    self._drop(ticket, cycle)
    ticket.completed_cycle = cycle
    self.stats["tickets_completed"] += 1

  # ---- shared helpers ----------------------------------------------------

  @staticmethod
  def _task_key(task: TaskIdentity) -> TaskKey:
    grid = task.grid
    return TaskKey(
      launch_generation=grid.launch_generation,
      root_launch_generation=grid.launch_generation,
      dispatch_ordinal=grid.dispatch_ordinal,
      task_id=task.task_id,
      context_handle=grid.device_slot,
    )

  def _port_or_fail(self, ticket: AdmissionTicket):
    port = self.group.boundary_ports.get(ticket.tile_id)
    if port is None:
      raise MemoryInvariantError(f"tile {ticket.tile_id} lost its boundary port mid-transaction")
    return port

  def _close_wait(self, ticket: AdmissionTicket, wait_reason: str, cycle: int) -> None:
    """Close a ticket on a true WAIT: zero hold anywhere, fresh retry allowed."""
    ticket.wait_reason = wait_reason
    ticket.route.wait_reasons[ticket.tile_id] = wait_reason
    self.stats["tickets_wait_closed"] += 1
    ticket.state = AdmissionState.COMPENSATED
    self._drop(ticket, cycle)

  def _begin_compensation(
    self,
    ticket: AdmissionTicket,
    cycle: int,
    *,
    wait_reason: str | None = None,
    fault_reason: str | None = None,
  ) -> None:
    """Pre-FINAL unwind: parent released now, keyed TICKET_ROLLBACK owed, the
    control slot held through the exact COMPENSATED proof before any retry."""
    self._release_parent(ticket, cycle)
    ticket.wait_gate_epoch = None
    ticket.state = AdmissionState.COMPENSATE
    if wait_reason is not None:
      ticket.wait_reason = wait_reason
      ticket.route.wait_reasons[ticket.tile_id] = wait_reason
    if fault_reason is not None:
      self._fault(ticket.route, fault_reason, cycle)
      self.stats["tickets_faulted"] += 1
    self.stats["tickets_compensated"] += 1
    self._send_rollback_if_owed(ticket, cycle)

  def _finish_compensation(self, ticket: AdmissionTicket, cycle: int) -> None:
    """ACK(COMPENSATED) collected: the exact Tile-side release proof."""
    if (
      ticket.resolved.get("TASK_COMMIT") == "STALE"
      and ticket.pool_report is None
      and not ticket.cancel_requested
      and not ticket.route.sequencer.faulted
    ):
      return  # parent refs are free; retain the control record until a fresh version is known
    ticket.state = AdmissionState.COMPENSATED
    self._drop(ticket, cycle)
    if ticket.cancel_requested:
      self._fault_cancelled(ticket, cycle)

  def _fault_and_close(self, ticket: AdmissionTicket, cycle: int, reason: str) -> None:
    """Close a ticket whose PLAN created nothing on the Tile (never accepted)."""
    self._fault(ticket.route, reason, cycle)
    self.stats["tickets_faulted"] += 1
    ticket.state = AdmissionState.COMPENSATED
    self._drop(ticket, cycle)

  def _fault_cancelled(self, ticket: AdmissionTicket, cycle: int) -> None:
    """After an explicit pre-FINAL cancellation no new acceptance may happen."""
    if not ticket.route.sequencer.faulted:
      self._fault(
        ticket.route,
        f"tile {ticket.tile_id} Task {ticket.task.task_id}: admission cancelled before FINAL",
        cycle,
      )

  def _fault(self, route: _GridRoute, reason: str, cycle: int) -> None:
    seq = route.sequencer
    seq.mark_fault(reason)
    self.group.on_scheduler_fault(seq, reason, cycle)

  def _drop(self, ticket: AdmissionTicket, cycle: int) -> None:
    self._release_program(ticket, cycle)
    self.tickets.pop((ticket.tile_id, ticket.key), None)
    self._txn_index.pop(ticket.txn_id, None)
    owners = self._slot_owner.get(ticket.tile_id)
    if owners is not None and owners.get(ticket.ctx_slot) is ticket:
      del owners[ticket.ctx_slot]
      if ticket.cu_budget is not None:
        self._exec_programs[ticket.tile_id].releases += 1
        ticket.cu_budget = None
      slot_key = (ticket.tile_id, ticket.ctx_slot)
      if ticket.resolved.get("TASK_COMMIT") == "STALE" and ticket.pool_report is not None:
        self._stale_reports[slot_key] = ticket.pool_report  # version drift never occupied this Context
      else:
        self._stale_reports.pop(slot_key, None)
        self._slot_generations[ticket.tile_id][ticket.ctx_slot] += 1
    self._resolved[ticket.txn_id] = (ticket.tile_id, frozenset(ticket.resolved.items()))
    while len(self._resolved) > wire.DEDUP_ENTRIES:
      self._resolved.popitem(last=False)

  def _send_rollback_if_owed(self, ticket: AdmissionTicket, cycle: int) -> None:
    if "TICKET_ROLLBACK" in ticket.stage_seq:
      return
    port = self._port_or_fail(ticket)
    if not port.outbox_ready("CTRL"):
      return
    self._send_ctrl(
      ticket,
      "TICKET_ROLLBACK",
      {"txn_id": ticket.txn_id, "ctx_slot": ticket.ctx_slot, "ctx_generation": ticket.ctx_generation},
      cycle,
    )

  def _send_cancel_if_owed(self, ticket: AdmissionTicket, cycle: int) -> None:
    if "CANCEL_TASK" in ticket.stage_seq:
      return
    port = self._port_or_fail(ticket)
    if not port.outbox_ready("CTRL"):
      return
    # CANCEL_TASK carries the task key and context, no txn id (C017); no ACK is
    # required or trusted -- success arrives only via TASK_COMPLETION.
    self._send_ctrl(
      ticket, "CANCEL_TASK", {"ctx_slot": ticket.ctx_slot, "ctx_generation": ticket.ctx_generation}, cycle
    )

  def _send_ctrl(
    self,
    ticket: AdmissionTicket,
    message_type: str,
    fields: Mapping[str, int | bytes],
    cycle: int,
    *,
    keyed: bool = True,
  ) -> bytes:
    msg = BoundaryMessage(
      message_type=message_type,
      channel="CTRL",
      direction="G2T",
      fields={**(ticket.key.to_wire_fields() if keyed else {}), **fields},
    )
    blob = self._port_or_fail(ticket).send(msg)
    ticket.stage_seq[message_type] = wire_message_seq(blob)
    self._trace(ticket, f"admission_{message_type.lower()}", cycle)
    return blob

  # ---- v6 launch binding ---------------------------------------------------

  def restrict_exec_programs(self, tile: int, programs: tuple[CuExecProjection, ...]) -> None:
    """Install the Group's pre-enqueue *restriction* once, before admission. It grants no DUT entry.

    The exec provider must bind the same projections to its native session and recheck the bytes at
    P0. Checking here as well means an unauthorized BIND does not spend a CTRL sequence or credit:
    the held ticket goes through the ordinary keyed ROLLBACK/COMPENSATED exchange instead.
    """
    if self._next_txn_id != 1 or tile in self._exec_programs:
      raise AdmissionProtocolError("CU_EXEC_MODE_LOCKED: install before the first ticket")
    from .cu_budget import CuCapacity

    if type(tile) is not int or tile not in self.group.boundary_ports:
      raise AdmissionProtocolError("CU_EXEC_TILE: expected an external Tile")
    if not programs:
      raise AdmissionProtocolError("CU_EXEC_IDENTITY: expected Loader program commitments")
    try:
      capacity = CuCapacity.for_target(programs[0].target_sha256)
      if capacity.context_count != self.context_count:
        raise ValueError("CU_EXEC_TARGET: Context count mismatch")
      budgets = {}
      for projection in programs:
        if projection.target_sha256 != capacity.target_sha256:
          raise ValueError("CU_EXEC_TARGET: mixed capability digests on one Tile")
        setup = projection.identity
        identity = ProgramIdentity(setup.program_id, setup.program_version, setup.package_hash)
        key = (identity, setup.program_epoch)
        if key in budgets:
          raise ValueError("CU_EXEC_IDENTITY: expected distinct Loader program commitments")
        budgets[key] = capacity.budget(identity, setup.program_epoch, projection.task_pairs)
    except (ValueError, ResidencyError) as exc:
      raise AdmissionProtocolError(str(exc)) from exc
    self._exec_programs[tile] = _ExecPrograms(capacity, budgets)

  def advance_exec_epochs(self, tile: int, invalidated_epochs: Mapping[ProgramIdentity, int]) -> int:
    """Advance authorized CU exec program epochs in strict lockstep with Phase 4 INVALIDATE_RESIDENCY.

    Fail-closed: requires zero live or closing tickets on `tile`, and every entry in
    `invalidated_epochs` must advance an existing authorized `(identity, old_epoch)` by exact `+1`.
    Old epochs are retired immediately; uninstalled slots are left untouched.
    """
    if not invalidated_epochs:
      return 0
    programs = self._exec_programs.get(tile)
    if programs is None:
      raise AdmissionProtocolError("CU_EXEC_TILE: tile has no exec program table")
    if any(self._slot_owner.get(tile, {}).values()):
      raise AdmissionProtocolError("CU_EXEC_EPOCH_ADVANCE_BUSY: live or closing tickets remain on tile")
    updates: list[tuple[tuple[ProgramIdentity, int], tuple[ProgramIdentity, int], CuTaskBudget]] = []
    for identity, new_epoch in invalidated_epochs.items():
      if isinstance(new_epoch, bool) or not isinstance(new_epoch, int) or new_epoch < 1:
        raise AdmissionProtocolError(f"CU_EXEC_EPOCH_INVALID: {new_epoch!r}")
      old_key = (identity, new_epoch - 1)
      old_budget = programs.budgets.get(old_key)
      if old_budget is None:
        raise AdmissionProtocolError(
          f"CU_EXEC_EPOCH_MISMATCH: missing prior authorized epoch {new_epoch - 1} for {identity!r}"
        )
      new_key = (identity, new_epoch)
      if new_key in programs.budgets:
        raise AdmissionProtocolError(
          f"CU_EXEC_EPOCH_DUPLICATE: epoch {new_epoch} already authorized for {identity!r}"
        )
      updates.append((old_key, new_key, programs.capacity.budget(identity, new_epoch, old_budget.pairs)))
    for old_key, new_key, new_budget in updates:
      del programs.budgets[old_key]
      programs.budgets[new_key] = new_budget
    return len(updates)

  def _cu_usage(self, tile: int) -> tuple[int, int]:
    """The bounded slot owners are the only ledger, including while closing."""
    pairs = terminals = 0
    for ticket in self._slot_owner.get(tile, {}).values():
      if (budget := ticket.cu_budget) is not None:
        pairs += budget.pairs
        terminals += budget.terminal_records
    return pairs, terminals

  def cu_budget_snapshot(self, tile: int) -> dict[str, Any] | None:
    """Detached W1 evidence. Only holders count toward usage; non-CU links return None."""
    programs = self._exec_programs.get(tile)
    if programs is None:
      return None
    capacity = programs.capacity
    pairs, terminals = self._cu_usage(tile)
    holders: list[dict[str, Any]] = []
    waiters: list[dict[str, Any]] = []
    for ticket in self._slot_owner.get(tile, {}).values():
      budget = ticket.cu_budget
      if budget is not None:
        entries = holders
      elif (
        ticket.state is AdmissionState.PARENT_PREP
        and ticket.wait_reason == "WAIT_CAPACITY"
        and not ticket.parent_held
      ):
        # A parked PLAN has no frozen charge. Never infer a demand from a different epoch.
        budget = self._requested_cu_budget(ticket, programs)
        if budget is None:
          continue
        entries = waiters
      else:
        continue
      entries.append(
        {
          "owner": {
            "task_key": ticket.key.to_wire_fields(),
            "tile_id": ticket.tile_id,
            "ctx_slot": ticket.ctx_slot,
            "ctx_generation": ticket.ctx_generation,
          },
          "txn_id": ticket.txn_id,
          "state": ticket.state.value,
          "program_id": budget.identity.program_id,
          "version": budget.identity.version,
          "package_hash": budget.identity.package_hash.hex(),
          "program_epoch": budget.program_epoch,
          "pairs": budget.pairs,
          "am_payload_bytes": budget.am_payload_bytes,
          "terminal_records": budget.terminal_records,
        }
      )
    return {
      "tile_id": tile,
      "target_sha256": capacity.target_sha256.hex(),
      "task_limit": capacity.task_limit,
      "pair_capacity": capacity.pair_capacity,
      "terminal_capacity": capacity.terminal_capacity,
      "used_pairs": pairs,
      "used_terminals": terminals,
      "reserves": programs.reserves,
      "releases": programs.releases,
      "holders": holders,
      "waiters": waiters,
    }

  def handle_matrix_last_use(self, tile_id: int, receipt: CuLastUseReceipt, cycle: int) -> str:
    """Apply one Tile-originated MATRIX_LAST_USE receipt with exact R2-B2 conservation guards.

    Returns one of ``"applied"``, ``"duplicate"``, ``"stale"``, or ``"rejected"``.
    Never raises or mutates credits on duplicate, stale, cancelled, or forged receipts.
    """
    if not isinstance(receipt, CuLastUseReceipt):
      raise TypeError(f"expected CuLastUseReceipt, got {type(receipt).__name__}")
    if receipt.schema_version != 1 or receipt.tile_id != tile_id:
      self.stats["last_use_rejected"] += 1
      return "rejected"
    if receipt.release_seq < 1 or receipt.phase_generation < 1:
      self.stats["last_use_rejected"] += 1
      return "rejected"
    ticket = self.tickets.get((tile_id, receipt.task_key))
    if ticket is None:
      self.stats["last_use_stale"] += 1
      return "stale"
    programs = self._exec_programs.get(tile_id)
    if (
      programs is None
      or ticket.state is not AdmissionState.ACCEPTED
      or not ticket.accepted
      or ticket.cancel_requested
      or ticket.txn_id != receipt.ticket_key
      or ticket.ctx_slot != receipt.ctx_slot
      or ticket.ctx_generation != receipt.ctx_generation
      or ticket.cu_budget is None
      or ticket.cu_budget.program_epoch != receipt.program_epoch
      or ticket.arena_alloc_gen is None
      or ticket.arena_alloc_gen != receipt.frame_generation
    ):
      self.stats["last_use_rejected"] += 1
      return "rejected"

    if ticket.last_use_locked:
      prev = ticket.last_use_receipt
      if (
        prev is not None
        and prev.release_seq == receipt.release_seq
        and prev.phase_generation == receipt.phase_generation
        and prev.granted_pairs == receipt.granted_pairs
        and prev.released_pairs == receipt.released_pairs
        and prev.released_terminal_credits == receipt.released_terminal_credits
        and prev.program_epoch == receipt.program_epoch
        and prev.frame_generation == receipt.frame_generation
      ):
        self.stats["last_use_duplicates"] += 1
        return "duplicate"
      self.stats["last_use_rejected"] += 1
      return "rejected"

    cap = programs.capacity
    if (
      not 1 <= receipt.granted_pairs <= cap.task_limit
      or receipt.released_pairs != receipt.granted_pairs
      or receipt.released_terminal_credits != cap.banks_per_pair * receipt.released_pairs
      or receipt.granted_pairs != ticket.cu_budget.pairs
      or ticket.cu_budget.terminal_records != cap.terminals_per_context + receipt.released_terminal_credits
    ):
      self.stats["last_use_rejected"] += 1
      return "rejected"

    ticket.cu_budget = ticket.cu_budget.after_last_use(cap)
    ticket.last_use_locked = True
    ticket.last_use_receipt = receipt
    self.stats["last_use_applied"] += 1
    self._trace(ticket, "admission_matrix_last_use", cycle)
    return "applied"

  def cu_last_use_snapshot(self, tile: int) -> dict[str, Any] | None:
    """Detached V4-15 MATRIX_LAST_USE snapshot without altering legacy `cu_budget_snapshot`."""
    programs = self._exec_programs.get(tile)
    if programs is None:
      return None
    locked: list[dict[str, Any]] = []
    for ticket in self._slot_owner.get(tile, {}).values():
      if ticket.last_use_locked and ticket.last_use_receipt is not None:
        locked.append(
          {
            "txn_id": ticket.txn_id,
            "ctx_slot": ticket.ctx_slot,
            "ctx_generation": ticket.ctx_generation,
            "receipt": ticket.last_use_receipt.to_dict(),
          }
        )
    return {
      "tile_id": tile,
      "applied": self.stats["last_use_applied"],
      "duplicates": self.stats["last_use_duplicates"],
      "rejected": self.stats["last_use_rejected"],
      "stale": self.stats["last_use_stale"],
      "locked_holders": locked,
    }

  def register_launch(
    self,
    binding_id: str,
    *,
    role_id: int,
    identity: ProgramIdentity,
    descriptors: tuple[Mapping[str, Any], ...] = (),
  ) -> None:
    """Bind a dispatch role to registered image identity and immutable launch metadata.

    Package callers supply Loader-verified metadata. Unit endpoints supply explicit
    fixture images, never a compiled-program hash disguised as a package hash.
    """
    if (
      not binding_id or type(role_id) is not int or role_id < 0 or not isinstance(identity, ProgramIdentity)
    ):
      raise ValueError("launch requires a dispatch binding id, role id and ProgramIdentity")
    self.group.program_table.program_epoch(identity, 0)  # verifies registration, not residency
    frozen = tuple(FrozenMap(dict(entry)) for entry in descriptors)
    required = {"index", "direction", "handle", "bytes", "slot_offset", "frame_offset"}
    for index, entry in enumerate(frozen):
      if set(entry) != required or type(entry["index"]) is not int or entry["index"] != index:
        raise ValueError("launch descriptors require consecutive, fully specified indices")
      if entry["direction"] not in ("l2_to_frame", "frame_to_l2"):
        raise ValueError("invalid launch descriptor direction")
      if not isinstance(entry["handle"], str) or not entry["handle"]:
        raise ValueError("invalid launch descriptor handle")
      for name in ("bytes", "slot_offset", "frame_offset"):
        if type(entry[name]) is not int or not 0 <= entry[name] <= wire.MASK64:
          raise ValueError(f"invalid launch descriptor {name}")
    registration = _LaunchRegistration(identity, frozen)
    key = (binding_id, role_id)
    prior = self._launches.get(key)
    if prior is not None and prior != registration:
      raise ValueError(f"launch binding {binding_id!r} cannot be rebound")
    self._launches[key] = registration

  # ---- real PROGRAM lifecycle (C040e) ---------------------------------------

  def _launch_identity(self, ticket: AdmissionTicket) -> ProgramIdentity:
    launch = self._launches.get((ticket.route.request.binding_id, ticket.route.binding.role_id))
    if launch is None:
      raise MemoryInvariantError(
        f"dispatch binding {ticket.route.request.binding_id!r} has no registered launch"
      )
    return launch.identity

  def _acquire_program(self, ticket: AdmissionTicket, cycle: int) -> bool:
    """Take this ticket's one real program reference after TASK_BIND is accepted.

    Tiles without an attached real PROGRAM service are deliberate module-unit seams: they
    retain the legacy admission behaviour and never claim managed residency.  With a real
    service, acquisition is mandatory and exact.  A WAIT takes no reference and compensates
    the pre-FINAL hold rather than authorizing execution without program text.
    """
    manager = self.group.program_table
    if ticket.program_ref_owned or not manager.has_service(ticket.tile_id):
      return True
    identity = self._launch_identity(ticket)
    try:
      if manager.native_installer_busy_for(identity, ticket.tile_id):
        # Retain BIND_ACKED with no program reference. The retry queues this INSTALL after
        # the preceding READY, never ahead of an owed READ_RESP on the ordered PROGRAM link.
        self.stats["program_ready_waits"] += 1
        return False
      decision = manager.acquire(identity, ticket.tile_id, holder=ticket.key)
    except ResidencyError as exc:
      self._begin_compensation(
        ticket, cycle, fault_reason=f"program acquire rejected before FINAL: {exc.code}"
      )
      return False
    if decision.kind == "hit":
      ticket.program_ref_owned = True
      self.stats["program_warm_hits"] += 1
      return True
    if decision.kind == "pending":
      ticket.program_ref_owned = True
      ticket.program_wire_ready_required = True
      self.stats["program_cold_installs"] += 1
      if decision.outbox:
        self.group._queue_service_packets(
          ServicePacket(message, tile_id=ticket.tile_id) for message in decision.outbox
        )
      return True
    if decision.kind == "wait":
      self._begin_compensation(ticket, cycle, wait_reason=decision.reason or "WAIT_PROGRAM")
      return False
    self._begin_compensation(
      ticket,
      cycle,
      fault_reason=f"program acquire refused before FINAL: {decision.reason or decision.kind}",
    )
    return False

  def _program_ready_for_final(self, ticket: AdmissionTicket) -> bool:
    """True only when execution may legally consume this ticket's program reference.

    A module-unit seam without a real PROGRAM service retains legacy control-only behaviour.
    A warm hit is backed by the manager's ACK-verified resident record; a cold install needs
    the exact PROGRAM_READY frame generated by this install to have crossed P1 on this link.
    Enqueueing or even RESIDENT bookkeeping alone is not authorization.
    """
    manager = self.group.program_table
    if not manager.has_service(ticket.tile_id):
      return True
    if not ticket.program_ref_owned:
      return False
    identity = self._launch_identity(ticket)
    view = manager.view(identity, ticket.tile_id)
    if view is None or view.state is not ResidencyState.RESIDENT or view.refs < 1:
      return False
    epoch = int(ticket.bind_program.get("program_epoch", -1))
    if view.epoch != epoch:
      return False
    if not ticket.program_wire_ready_required:
      return True
    ready_seq = self.group.program_ready_wire_seq(ticket.tile_id, identity, epoch)
    if ready_seq is None:
      return False
    return ready_seq <= self._port_or_fail(ticket).g2t_accepted_seq("PROGRAM")

  def _release_program(self, ticket: AdmissionTicket, cycle: int) -> None:
    """Drop this ticket's exact program reference once, routing any owed invalidation."""
    if not ticket.program_ref_owned:
      return
    manager = self.group.program_table
    identity = self._launch_identity(ticket)
    released = False
    try:
      step = manager.release(identity, ticket.tile_id, holder=ticket.key)
      released = True
    except ResidencyError as exc:
      if not (
        exc.code == "REF_NOT_HELD" and manager.fault_dropped_reference(identity, ticket.tile_id, ticket.key)
      ):
        raise
      step = None
    if step is not None and step.outbox:
      self.group._queue_service_packets(
        ServicePacket(message, tile_id=ticket.tile_id) for message in step.outbox
      )
    ticket.program_ref_owned = False
    ticket.program_wire_ready_required = False
    if released:
      self.stats["program_references_released"] += 1

  def _build_launch_binding(self, ticket: AdmissionTicket, cycle: int) -> None:
    """Resolve descriptors against the live, pinned Group allocations before sending any."""
    route = ticket.route
    launch = self._launches.get((route.request.binding_id, route.binding.role_id))
    try:
      if launch is None:
        raise ValueError(f"dispatch binding {route.request.binding_id!r} has no registered launch")
      template = launch_descriptors(route.binding)
      if tuple(template) != launch.descriptors:
        raise ValueError("launch descriptors disagree with the compiled control plane")
      entries = launch_descriptors(route.binding, logical_task_id=ticket.task.task_id)
      epoch = self.group.program_table.program_epoch(launch.identity, ticket.tile_id)
      exec_programs = self._exec_programs.get(ticket.tile_id)
      if exec_programs is not None and (
        ticket.cu_budget is None
        or ticket.cu_budget is not exec_programs.budgets.get((launch.identity, epoch))
      ):
        raise ValueError("CU_EXEC_BIND_UNAUTHORIZED: program identity is not bound to this exec session")
      if exec_programs is not None:
        # On the CU path binding ordinals mean sealed formal order, not the order a tile program
        # first moved each view. Verify the exact bijection before reserving a wire sequence.
        by_handle = {d["handle"]: d for d in entries}
        if len(by_handle) != len(entries) or set(by_handle) != set(route.binding.actuals):
          raise ValueError("CU_EXEC_BIND_UNAUTHORIZED: live moves are not a bijection onto the CU views")
        entries = [{**by_handle[handle], "index": i} for i, handle in enumerate(route.binding.actuals)]
      layout = route.binding.tile_program.layout
      assert layout is not None
      records: list[dict[str, int]] = []
      bindings: dict[int, AllocationHandle] = {}
      ids: dict[str, int] = {}
      for entry in entries:
        slot = entry["handle"]
        key = (route.sequencer.context_launch_generation, slot)
        allocation = self.group._l2_handles.get(key)
        if allocation is None or slot not in route.binding.actuals:
          raise ValueError(f"launch references an unavailable L2 view {slot!r}")
        permissions = self.group.l2_sram.permissions(allocation)
        readable = slot in route.binding.read_actuals and "r" in permissions
        writable = slot in route.binding.write_actuals and "w" in permissions
        incoming = entry["direction"] == "l2_to_frame"
        if not (readable if incoming else writable):
          raise ValueError(f"launch access is not permitted for {slot!r}")
        offset, size = entry["slot_offset"], entry["bytes"]
        frame_offset = entry["frame_offset"]
        if offset > allocation.size_bytes or size > allocation.size_bytes - offset:
          raise ValueError("launch exceeds live L2 binding")
        if frame_offset > layout.reserved_bytes or size > layout.reserved_bytes - frame_offset:
          raise ValueError("launch exceeds Frame reservation")
        self.group.l2_sram.resolve_segments(allocation, offset, size)
        bid = ids.setdefault(slot, len(ids) + 1)
        bindings[bid] = allocation
        records.append(
          {
            "desc_index": entry["index"],
            "dir_in": int(incoming),
            "binding_id": bid,
            "binding_generation": allocation.generation,
            "binding_offset": offset,
            "binding_bytes": allocation.size_bytes,
            "readable": int(readable),
            "writable": int(writable),
            "frame_offset": frame_offset,
            "bytes": size,
          }
        )
      ticket.memory_bindings = bindings
      ticket.bind_program = {**launch.identity.wire_fields(), "program_epoch": epoch}
      ticket.bind_descs = tuple(records)
    except (KeyError, ValueError, MemoryInvariantError, ResidencyError) as exc:
      self._begin_compensation(ticket, cycle, fault_reason=f"launch binding rejected: {exc}")

  def _trace(self, ticket: AdmissionTicket, event: str, cycle: int) -> None:
    tracer = self.group.tracer
    if tracer is not None:
      tracer.instant(
        f"Tile{ticket.tile_id}",
        "Cosim:Admission",
        event,
        cycle,
        {
          "txn_id": ticket.txn_id,
          "task_id": ticket.key.task_id,
          "ctx_slot": ticket.ctx_slot,
          "ctx_generation": ticket.ctx_generation,
          "state": ticket.state.value,
        },
      )
