"""V4-15 (P2-01 · CU-03, CU-08): W1 MATRIX_LAST_USE conservation & C022 pure-Python equivalence.

Exercises BOTH:
1. Pure-Python `PythonTileBackend` (`backend_kind == "python"`, zero RTL, zero stub) over real
   wire-packed C017 lifecycle (`TASK_PLAN` -> `TASK_COMMIT` -> `TASK_BIND` -> `TASK_COMMIT_FINAL`
   -> Option A `MATRIX_LAST_USE` with multi-cycle hold -> `RETIRE` -> `TASK_COMPLETION`, plus
   cancel-during-hold dropping uncommitted offers and maintaining channel credit conservation).
2. Full `TileGroup` + `AdmissionCoordinator` + `RetirementCoordinator` integration via
   `TileGroup._poll_boundary_ports()` -> `port.pop_matrix_last_use()` -> `handle_matrix_last_use()`:
   - N=3 early peer admission (Task A 2-pair -> 3-cycle Option A backpressure -> handshake commit
     -> A retains 0 pairs / 4 base terminals while Task B 2-pair admits immediately before A retires).
   - Cancel-during-hold dropping uncommitted MATRIX_LAST_USE and settling full budget atomically.
   - N=4 2-slot physical Context cap (2+2=4 pairs, 8+8=16 terminals, both Tasks lock MATRIX_LAST_USE).
3. Exhaustive R2-B2 `AdmissionCoordinator.handle_matrix_last_use` negative/forged controls:
   - Exact-key duplicate idempotence vs tampered duplicate rejection.
   - Stale / unknown key, pre-ACCEPTED state, wrong tile_id, schema_version != 1,
     release_seq == 0, phase_generation == 0, wrong program_epoch, wrong frame_generation,
     forged granted_pairs=0, forged granted_pairs=1 on 0-pair pure-RVV Task, forged
     granted_pairs=2 on 1-pair Task, forged granted_pairs=2 on N=1 (task_limit=1),
     mismatched released_pairs / released_terminal_credits.
   - Unchanged legacy `cu_budget_snapshot` schema + new `cu_last_use_snapshot` +
     `check_v4_last_use_quota` positive & negative checks.
"""

from __future__ import annotations

from collections import deque
from dataclasses import replace
from functools import partial
from typing import Any

import pytest

from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError
from hardware.coral_nexus.verification.checkers.cu_quota_check import check_v4_last_use_quota
from pipeline_validator.config import HardwareConfig
from pipeline_validator.cosim.admission import AdmissionState
from pipeline_validator.cosim.python_backend import PythonTileBackend
from pipeline_validator.cosim.tile_port import (
  BoundaryMessage,
  CuLastUseReceipt,
  TaskKey,
  TilePort,
  validate_boundary_value,
)
from pipeline_validator.tests.test_c040e_native_services import ServicePort
from pipeline_validator.tests.test_cu_admission import _accept, _hold, _projection, _retire, _start, _target
from pipeline_validator.tests.w1_lifecycle import start
from pipeline_validator.tile import ComputeTile


class _LastUseServicePort(ServicePort):
  """Unit `ServicePort` subclass implementing Option A `pop_matrix_last_use` + hold backpressure."""

  def __init__(self, tile_id: int = 0) -> None:
    super().__init__(tile_id)
    self._lu_pending: deque[CuLastUseReceipt] = deque()
    self._lu_committed: deque[CuLastUseReceipt] = deque()
    self._lu_hold_rem = 0

  def set_last_use_hold_cycles(self, cycles: int) -> None:
    self._lu_hold_rem = cycles

  def offer_matrix_last_use(self, receipt: CuLastUseReceipt) -> None:
    validate_boundary_value(receipt)
    self._lu_pending.append(receipt)

  def drop_uncommitted_for(self, key: TaskKey) -> None:
    self._lu_pending = deque(r for r in self._lu_pending if r.task_key != key)

  def pop_matrix_last_use(self) -> CuLastUseReceipt | None:
    if not self._lu_committed:
      return None
    return self._lu_committed.popleft()

  def step(self, cycle: int, *, freeze_new_work: bool = False) -> None:
    # Drop pending uncommitted offers if a CANCEL_TASK arrived in the outbox.
    for msg, _ in self._outbox:
      if msg.message_type == "CANCEL_TASK":
        f = msg.fields
        k = TaskKey(
          launch_generation=int(f["launch_generation"]),
          root_launch_generation=int(f["root_launch_generation"]),
          dispatch_ordinal=int(f["dispatch_ordinal"]),
          task_id=int(f["task_id"]),
          context_handle=int(f["context_handle"]),
        )
        self.drop_uncommitted_for(k)
    super().step(cycle, freeze_new_work=freeze_new_work)
    if self._lu_pending:
      if self._lu_hold_rem > 0:
        self._lu_hold_rem -= 1
      else:
        self._lu_committed.append(self._lu_pending.popleft())


def _make_python_tile(tile_id: int = 0) -> PythonTileBackend:
  tile = ComputeTile(tile_id, HardwareConfig(), runtime_enabled=True, memory_enabled=True, context_count=2)
  port = PythonTileBackend(tile)
  assert isinstance(port, TilePort)
  assert port.backend_kind == "python"
  return port


def _receipt_for(
  ticket, *, release_seq: int = 1, phase_gen: int = 1, edge_ordinal: int = 10
) -> CuLastUseReceipt:
  assert ticket.cu_budget is not None
  assert ticket.arena_alloc_gen is not None
  pairs = ticket.cu_budget.pairs
  return CuLastUseReceipt(
    schema_version=1,
    task_key=ticket.key,
    tile_id=ticket.tile_id,
    ctx_slot=ticket.ctx_slot,
    ctx_generation=ticket.ctx_generation,
    program_epoch=ticket.cu_budget.program_epoch,
    frame_generation=ticket.arena_alloc_gen,
    phase_generation=phase_gen,
    ticket_key=ticket.txn_id,
    release_seq=release_seq,
    granted_pairs=pairs,
    released_pairs=pairs,
    released_terminal_credits=2 * pairs,
    edge_ordinal=edge_ordinal,
  )


def _stage_reached(ticket: Any, stage: str) -> bool:
  return stage in ticket.stage_seq


def _g2t(msg_type: str, fields: dict[str, Any]) -> BoundaryMessage:
  return BoundaryMessage(message_type=msg_type, channel="CTRL", direction="G2T", fields=fields)


def test_last_use_receipt_is_pure_boundary_value() -> None:
  rec = CuLastUseReceipt(
    schema_version=1,
    task_key=TaskKey(1, 1, 0, 0, 0),
    tile_id=0,
    ctx_slot=0,
    ctx_generation=1,
    program_epoch=7,
    frame_generation=2,
    phase_generation=3,
    ticket_key=1,
    release_seq=1,
    granted_pairs=2,
    released_pairs=2,
    released_terminal_credits=4,
    edge_ordinal=42,
  )
  validate_boundary_value(rec)
  assert rec.to_dict()["released_terminal_credits"] == 4


def test_c022_pure_python_tile_backend_lifecycle_hold_and_cancel() -> None:
  """C022 pure-Python equivalence: PythonTileBackend full C017 lifecycle + Option A hold + cancel."""
  port = _make_python_tile(0)
  key_a = TaskKey(
    launch_generation=1, root_launch_generation=1, dispatch_ordinal=0, task_id=10, context_handle=0
  )
  key_b = TaskKey(
    launch_generation=1, root_launch_generation=1, dispatch_ordinal=1, task_id=11, context_handle=1
  )

  # Drive Task A through C017 TASK_PLAN -> TASK_COMMIT -> TASK_BIND -> TASK_COMMIT_FINAL over wire.
  kf_a = key_a.to_wire_fields()
  port.send(_g2t("TASK_PLAN", {**kf_a, "txn_id": 1, "pool_epoch": 1, "pool_version": 0}))
  port.step(0)
  plan_ack = port.pop_inbound()
  assert (
    plan_ack is not None and plan_ack.message_type == "ACK" and plan_ack.fields["outcome"] == "ACCEPTED"
  )
  port.send(
    _g2t(
      "TASK_COMMIT",
      {
        **kf_a,
        "txn_id": 1,
        "ctx_slot": 0,
        "ctx_generation": 1,
        "pool_version": 0,
        "l1_reserved_bytes": 4096,
        "l1_stripe_bytes": 4096,
      },
    )
  )
  port.step(1)
  msgs = []
  while port.poll_inbound():
    m = port.pop_inbound()
    if m is not None:
      msgs.append(m)
  assert any(m.message_type == "ACK" and m.fields["outcome"] == "HOLD_READY" for m in msgs)
  assert any(m.message_type == "RESOURCE_UPDATE" for m in msgs)

  port.send(
    _g2t(
      "TASK_BIND",
      {
        "program_id": 1,
        "version": 1,
        "package_hash": b"\x11" * 32,
        "program_epoch": 7,
        "txn_id": 1,
        "ctx_slot": 0,
        "ctx_generation": 1,
        "desc_count": 0,
      },
    )
  )
  port.send(_g2t("TASK_COMMIT_FINAL", {**kf_a, "txn_id": 1, "ctx_slot": 0, "ctx_generation": 1}))
  port.step(2)
  msgs2 = []
  while port.poll_inbound():
    m = port.pop_inbound()
    if m is not None:
      msgs2.append(m)
  assert sum(1 for m in msgs2 if m.message_type == "ACK" and m.fields["outcome"] == "ACCEPTED") == 2

  # Offer Option A MATRIX_LAST_USE behind 3-cycle backpressure hold.
  rec_a = CuLastUseReceipt(
    schema_version=1,
    task_key=key_a,
    tile_id=0,
    ctx_slot=0,
    ctx_generation=1,
    program_epoch=7,
    frame_generation=1,
    phase_generation=1,
    ticket_key=1,
    release_seq=1,
    granted_pairs=2,
    released_pairs=2,
    released_terminal_credits=4,
    edge_ordinal=50,
  )
  port.set_last_use_hold_cycles(3)
  port.offer_matrix_last_use(rec_a)
  for cyc in (3, 4, 5):
    port.step(cyc)
    assert port.pop_matrix_last_use() is None, f"must stay held at cycle {cyc}"
  port.step(6)
  popped = port.pop_matrix_last_use()
  assert popped == rec_a
  assert port.pop_matrix_last_use() is None

  # Retire Task A cleanly.
  port.emit_retire_ready(key_a, drain_evidence_seq=1)
  port.step(7)
  assert any(m.message_type == "RETIRE_READY" for m in iter(port.pop_inbound, None))
  port.send(
    _g2t("RETIRE", {**kf_a, "tile_id": 0, "ctx_slot": 0, "ctx_generation": 1, "arena_alloc_gen": 1})
  )
  port.step(8)
  comp = [m for m in iter(port.pop_inbound, None) if m.message_type == "TASK_COMPLETION"]
  assert len(comp) == 1 and comp[0].fields["status"] == "DONE"

  # Task B: cancel-during-hold MUST drop uncommitted offer and never emit receipt.
  kf_b = key_b.to_wire_fields()
  port.send(_g2t("TASK_PLAN", {**kf_b, "txn_id": 2, "pool_epoch": 1, "pool_version": 2}))
  port.send(
    _g2t(
      "TASK_COMMIT",
      {
        **kf_b,
        "txn_id": 2,
        "ctx_slot": 1,
        "ctx_generation": 1,
        "pool_version": 2,
        "l1_reserved_bytes": 4096,
        "l1_stripe_bytes": 4096,
      },
    )
  )
  port.send(_g2t("TASK_COMMIT_FINAL", {**kf_b, "txn_id": 2, "ctx_slot": 1, "ctx_generation": 1}))
  port.step(9)
  while port.pop_inbound() is not None:
    pass
  rec_b = replace(rec_a, task_key=key_b, ctx_slot=1, ticket_key=2, release_seq=2)
  port.set_last_use_hold_cycles(5)
  port.offer_matrix_last_use(rec_b)
  port.step(10)
  assert port.pop_matrix_last_use() is None
  port.send(_g2t("CANCEL_TASK", {**kf_b, "ctx_slot": 1, "ctx_generation": 1}))
  for cyc in range(11, 16):
    port.step(cyc)
    assert port.pop_matrix_last_use() is None
  ready_b = [m for m in iter(port.pop_inbound, None) if m.message_type == "RETIRE_READY"]
  assert len(ready_b) == 1
  port.send(
    _g2t("RETIRE", {**kf_b, "tile_id": 0, "ctx_slot": 1, "ctx_generation": 1, "arena_alloc_gen": 2})
  )
  port.step(16)
  assert port.pop_matrix_last_use() is None
  comp_b = [m for m in iter(port.pop_inbound, None) if m.message_type == "TASK_COMPLETION"]
  assert len(comp_b) == 1 and comp_b[0].fields["status"] == "ERROR"
  assert port.credit_invariant_holds()


def test_group_n3_early_peer_admission_and_backpressure() -> None:
  """TileGroup + AdmissionCoordinator: N=3 2-pair A + 2-pair B with 3-cycle Option A hold."""
  port = _LastUseServicePort(0)
  run = start(participants=1, grids=2, leases=2, ports={0: port}, reads=False)
  adm = run.group.admission
  target = _target("cu_c2_n3")
  progs = tuple(_projection(run, ident, target, 2) for ident in set(run.launch.values()))
  adm.restrict_exec_programs(0, progs)

  # Task A enters HOLD_REQ (2 pairs, 8 terminals); Task B parks at WAIT_CAPACITY (2+2=4 > 3).
  ticket_a = _hold(run, port)
  _accept(run, port, ticket_a)
  run.until(
    lambda: (
      len(adm.tickets) == 2
      and any(
        t.state is AdmissionState.PARENT_PREP and t.wait_reason == "WAIT_CAPACITY"
        for t in adm.tickets.values()
      )
    )
  )
  ticket_b = next(t for t in adm.tickets.values() if t is not ticket_a)

  snap_before = adm.cu_budget_snapshot(0)
  assert snap_before is not None
  assert set(snap_before.keys()) == {
    "tile_id",
    "target_sha256",
    "task_limit",
    "pair_capacity",
    "terminal_capacity",
    "used_pairs",
    "used_terminals",
    "reserves",
    "releases",
    "holders",
    "waiters",
  }
  assert snap_before["used_pairs"] == 2
  assert snap_before["used_terminals"] == 8
  assert len(snap_before["holders"]) == 1 and len(snap_before["waiters"]) == 1

  # Stage MATRIX_LAST_USE behind 3 cycles of Option A backpressure: credits MUST NOT move while held.
  port.set_last_use_hold_cycles(3)
  receipt_a = _receipt_for(ticket_a, release_seq=1, phase_gen=1, edge_ordinal=50)
  port.offer_matrix_last_use(receipt_a)

  for _ in range(3):
    run.tick()
    assert not ticket_a.last_use_locked
    assert ticket_a.cu_budget is not None and ticket_a.cu_budget.pairs == 2
    assert ticket_b.state is AdmissionState.PARENT_PREP

  # Next step commits handshake -> TileGroup polls pop_matrix_last_use() -> Task A releases 2 pairs +
  # 4 terminals (retains 0 pairs / 4 base), waking Task B BEFORE Task A retires!
  run.until(lambda: ticket_a.last_use_locked and ticket_b.state is AdmissionState.HOLD_REQ)
  t_b_held = _hold(run, port)
  assert t_b_held is ticket_b
  from pipeline_validator.tests.test_c040e_native_services import ack, link_accepted, report

  pv = adm._link_pool_version.get(0, 0)
  ack(run, ticket_b, "TASK_COMMIT", "HOLD_READY")
  pv += 1
  report(run, ticket_b, pv, 0)
  for stage in ("TASK_BIND", "TASK_COMMIT_FINAL"):
    run.until(partial(_stage_reached, ticket_b, stage))
    link_accepted(run, port, ticket_b, stage)
    ack(run, ticket_b, stage, "ACCEPTED")
  pv += 1
  report(run, ticket_b, pv, ticket_b.ctx_generation + 1)
  assert ticket_b.accepted
  assert ticket_a.accepted and ticket_a.completed_cycle is None  # A still alive in RVV tail!
  assert ticket_a.cu_budget is not None
  assert ticket_a.cu_budget.pairs == 0
  assert ticket_a.cu_budget.terminal_records == 4
  assert ticket_a.cu_budget.am_payload_bytes == 0

  snap_overlap = adm.cu_budget_snapshot(0)
  assert snap_overlap is not None
  assert snap_overlap["used_pairs"] == 2  # 0 (A) + 2 (B) <= 3
  assert snap_overlap["used_terminals"] == 12  # 4 (A) + 8 (B) <= 14
  assert len(snap_overlap["holders"]) == 2 and len(snap_overlap["waiters"]) == 0
  lu_snap = adm.cu_last_use_snapshot(0)
  assert lu_snap is not None and lu_snap["applied"] == 1 and len(lu_snap["locked_holders"]) == 1

  # Now retire A and B cleanly; final reserves == releases == 2, zero leaked credits.
  _retire(run, port, ticket_a)
  _retire(run, port, ticket_b)
  snap_end = adm.cu_budget_snapshot(0)
  assert snap_end is not None
  assert snap_end["used_pairs"] == 0
  assert snap_end["used_terminals"] == 0
  assert snap_end["holders"] == []
  assert snap_end["reserves"] == snap_end["releases"] == 2


def test_group_cancel_during_hold_drops_uncommitted_and_settles() -> None:
  """Cancel while MATRIX_LAST_USE is held backpressured drops offer and settles full budget at retire."""
  port = _LastUseServicePort(0)
  run = start(participants=1, grids=1, leases=1, ports={0: port})
  adm = run.group.admission
  (ident,) = set(run.launch.values())
  adm.restrict_exec_programs(0, (_projection(run, ident, _target("cu_c2_n3"), 2),))

  ticket = _hold(run, port)
  _accept(run, port, ticket)
  port.set_last_use_hold_cycles(5)
  port.offer_matrix_last_use(_receipt_for(ticket, release_seq=1, phase_gen=1))
  run.tick()
  assert not ticket.last_use_locked

  # Cancel while held: CANCEL_TASK drops uncommitted offer; full budget returns at TASK_COMPLETION.
  adm.cancel_all(run.cycle)
  run.tick()
  _retire(run, port, ticket, status="ERROR")
  assert ticket.completed_cycle is not None
  assert not ticket.last_use_locked
  assert adm.stats["last_use_applied"] == 0
  snap_end = adm.cu_budget_snapshot(0)
  assert snap_end is not None
  assert snap_end["used_pairs"] == 0 and snap_end["used_terminals"] == 0
  assert snap_end["reserves"] == snap_end["releases"] == 1


def test_w1_r2_b2_forged_duplicate_stale_and_zero_pair_controls() -> None:
  """Exhaustive R2-B2 negative & idempotence matrix on AdmissionCoordinator.handle_matrix_last_use."""
  # Case 1: N=3 1-pair Task (task_limit=2, granted=1) — reject forged pairs/creds/epoch/frame
  run, ports = _start(target="cu_c2_n3", pairs=1, grids=1, participants=1)
  adm = run.group.admission
  port = ports[0]
  t1 = _hold(run, port)
  # Pre-ACCEPTED receipt MUST be rejected with zero mutation.
  pre_rec = CuLastUseReceipt(
    schema_version=1,
    task_key=t1.key,
    tile_id=0,
    ctx_slot=t1.ctx_slot,
    ctx_generation=t1.ctx_generation,
    program_epoch=t1.cu_budget.program_epoch,  # type: ignore[union-attr]
    frame_generation=1,
    phase_generation=1,
    ticket_key=t1.txn_id,
    release_seq=1,
    granted_pairs=1,
    released_pairs=1,
    released_terminal_credits=2,
  )
  assert adm.handle_matrix_last_use(0, pre_rec, run.cycle) == "rejected"
  assert not t1.last_use_locked

  _accept(run, port, t1)
  good = _receipt_for(t1, release_seq=7, phase_gen=3)

  forged_cases = [
    replace(good, schema_version=2),
    replace(good, tile_id=1),
    replace(good, release_seq=0),
    replace(good, phase_generation=0),
    replace(good, ticket_key=good.ticket_key + 99),
    replace(good, ctx_slot=1 - good.ctx_slot),
    replace(good, ctx_generation=good.ctx_generation + 1),
    replace(good, program_epoch=good.program_epoch + 1),
    replace(good, frame_generation=good.frame_generation + 1),
    replace(good, granted_pairs=0, released_pairs=0, released_terminal_credits=0),
    replace(good, granted_pairs=2, released_pairs=2, released_terminal_credits=4),  # forged 2 on 1-pair!
    replace(good, released_pairs=0),
    replace(good, released_terminal_credits=4),  # != 2 * released_pairs
  ]
  for bad in forged_cases:
    assert adm.handle_matrix_last_use(0, bad, run.cycle) == "rejected", bad
    assert not t1.last_use_locked
    assert t1.cu_budget is not None and t1.cu_budget.pairs == 1 and t1.cu_budget.terminal_records == 6

  # Unknown/stale task key returns "stale" with zero mutation.
  stale = replace(good, task_key=TaskKey(999, 999, 0, 0, 0))
  assert adm.handle_matrix_last_use(0, stale, run.cycle) == "stale"

  # Valid first apply succeeds.
  assert adm.handle_matrix_last_use(0, good, run.cycle) == "applied"
  assert t1.last_use_locked
  assert t1.cu_budget is not None and t1.cu_budget.pairs == 0 and t1.cu_budget.terminal_records == 4

  # Exact duplicate is idempotent ("duplicate"); tampered duplicate is "rejected"; zero delta on both!
  assert adm.handle_matrix_last_use(0, good, run.cycle) == "duplicate"
  assert adm.handle_matrix_last_use(0, replace(good, release_seq=8), run.cycle) == "rejected"
  assert adm.handle_matrix_last_use(0, replace(good, phase_generation=4), run.cycle) == "rejected"
  assert t1.cu_budget.pairs == 0 and t1.cu_budget.terminal_records == 4

  _retire(run, port, t1)
  snap = adm.cu_budget_snapshot(0)
  assert snap is not None and snap["reserves"] == snap["releases"] == 1
  # Post-retire replay is stale.
  assert adm.handle_matrix_last_use(0, good, run.cycle) == "stale"

  # Case 2: 0-pair pure-RVV Task — forged granted_pairs=1 MUST be rejected!
  run0, ports0 = _start(target="cu_c2_n3", pairs=0, grids=1, participants=1)
  t0 = _hold(run0, ports0[0])
  _accept(run0, ports0[0], t0)
  forged_rvv = replace(_receipt_for(t0), granted_pairs=1, released_pairs=1, released_terminal_credits=2)
  assert run0.group.admission.handle_matrix_last_use(0, forged_rvv, run0.cycle) == "rejected"
  assert not t0.last_use_locked
  assert t0.cu_budget is not None and t0.cu_budget.pairs == 0 and t0.cu_budget.terminal_records == 4
  _retire(run0, ports0[0], t0)

  # Case 3: N=1 (task_limit=1) — forged granted_pairs=2 MUST be rejected!
  run1, ports1 = _start(target="cu_c2_n1", pairs=1, grids=1, participants=1)
  tn1 = _hold(run1, ports1[0])
  _accept(run1, ports1[0], tn1)
  forged_n1 = replace(_receipt_for(tn1), granted_pairs=2, released_pairs=2, released_terminal_credits=4)
  assert run1.group.admission.handle_matrix_last_use(0, forged_n1, run1.cycle) == "rejected"
  assert not tn1.last_use_locked
  _retire(run1, ports1[0], tn1)


def test_w1_n4_two_slot_full_occupancy_cap() -> None:
  """N=4 2-slot cap: 2+2=4 pairs & 8+8=16 terminals, both Tasks lock MATRIX_LAST_USE cleanly."""
  port = _LastUseServicePort(0)
  run = start(participants=1, grids=2, leases=2, ports={0: port}, reads=False)
  adm = run.group.admission
  target = _target("cu_c2_n4")
  progs = tuple(_projection(run, ident, target, 2) for ident in set(run.launch.values()))
  adm.restrict_exec_programs(0, progs)

  # Admit both slots simultaneously (2 + 2 = 4 pairs, 8 + 8 = 16 terminals).
  run.until(
    lambda: len(adm.tickets) == 2 and all(t.state is AdmissionState.HOLD_REQ for t in adm.tickets.values())
  )
  tickets = sorted(adm.tickets.values(), key=lambda t: t.txn_id)
  from pipeline_validator.tests.test_c040e_native_services import ack, link_accepted, report

  pv = adm._link_pool_version.get(0, 0)
  for t in tickets:
    link_accepted(run, port, t, "TASK_COMMIT")
    ack(run, t, "TASK_COMMIT", "HOLD_READY")
    pv += 1
    report(run, t, pv, 0)
  for t in tickets:
    for stage in ("TASK_BIND", "TASK_COMMIT_FINAL"):
      run.until(partial(_stage_reached, t, stage))
      link_accepted(run, port, t, stage)
      ack(run, t, stage, "ACCEPTED")
    pv += 1
    report(run, t, pv, t.ctx_generation + 1)
    assert t.accepted
  snap = adm.cu_budget_snapshot(0)
  assert snap is not None
  assert snap["used_pairs"] == 4 and snap["used_terminals"] == 16
  assert len(snap["holders"]) == 2

  for idx, t in enumerate(tickets, start=1):
    assert (
      adm.handle_matrix_last_use(0, _receipt_for(t, release_seq=idx, phase_gen=1), run.cycle) == "applied"
    )
  snap_after = adm.cu_budget_snapshot(0)
  assert snap_after is not None
  assert snap_after["used_pairs"] == 0 and snap_after["used_terminals"] == 8
  for t in tickets:
    _retire(run, port, t)
  snap_end = adm.cu_budget_snapshot(0)
  assert snap_end is not None and snap_end["reserves"] == snap_end["releases"] == 2


def test_check_v4_last_use_quota_positive_and_negative() -> None:
  def row(seq: int, kind: str, tkey: int, rp: int, fp: int, rt: int, ft: int, lu: int) -> dict:
    return {
      "seq": seq,
      "event_kind": kind,
      "ticket_key": f"0x{tkey:x}",
      "reserved_pairs": rp,
      "free_pairs": fp,
      "reserved_terminals": rt,
      "free_terminals": ft,
      "last_use_locked": lu,
    }

  good_rows = [
    row(0, "group_admit", 1, 2, 1, 8, 6, 0),
    row(1, "tile_matrix_last_use_commit", 1, 0, 3, 4, 10, 1),
    row(2, "group_last_use_receipt", 1, 0, 3, 4, 10, 1),
    row(3, "group_last_use_ack", 1, 0, 3, 4, 10, 1),
    row(4, "group_admit", 2, 2, 1, 12, 2, 0),
    row(5, "group_retire", 1, 2, 1, 8, 6, 1),
    row(6, "group_retire", 2, 0, 3, 0, 14, 0),
  ]
  res = check_v4_last_use_quota(good_rows, instances=3, require_early_overlap=True)
  assert res["early_overlap_pairs"] == [(1, 2)]

  # Whole-Task control (no overlap): require_early_overlap=True must fail; False passes.
  serial_rows = [
    row(0, "group_admit", 1, 2, 1, 8, 6, 0),
    row(1, "group_retire", 1, 0, 3, 0, 14, 0),
    row(2, "group_admit", 2, 2, 1, 8, 6, 0),
    row(3, "group_retire", 2, 0, 3, 0, 14, 0),
  ]
  with pytest.raises(CaptureError):
    check_v4_last_use_quota(serial_rows, instances=3, require_early_overlap=True)
  check_v4_last_use_quota(serial_rows, instances=3, require_early_overlap=False)

  # Broken pair conservation must fail.
  bad_rows = [row(0, "group_admit", 1, 2, 2, 8, 6, 0)]
  with pytest.raises(CaptureError):
    check_v4_last_use_quota(bad_rows, instances=3, require_early_overlap=False)
