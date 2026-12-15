"""T006: drive the real Group ticket, parent books and retirement coordinator.

These are W1 unit links and registered unit images, not CU execution claims. The two
T004 table vectors supply the header layout; multi-pair cases change only the Task
budget, not a phase or action count. No workload/scenario is consulted at admission.
"""

from __future__ import annotations

import json
from dataclasses import replace

import pytest
import yaml

from pipeline_validator.cosim.admission import AdmissionProtocolError, AdmissionState
from pipeline_validator.cosim.cu_abi import CuSetupIdentity
from pipeline_validator.cosim.cu_budget import CuCapacity
from pipeline_validator.cosim.cu_exec_projection import CuExecProjection
from pipeline_validator.package.binding_ir import H
from pipeline_validator.tests.test_c040e_native_services import ServicePort, ack, link_accepted, report
from pipeline_validator.tests.test_w1_launch_binding import two_roles_module
from pipeline_validator.tests.w1_lifecycle import start


def _projection(run, identity, target, pairs):
  image = run.group.program_table.image_info(identity)
  setup = CuSetupIdentity(
    identity.program_id,
    identity.version,
    identity.package_hash,
    run.group.program_table.program_epoch(identity, 0),
    image.slot_address,
    image.text_base,
    image.text_bytes,
    image.text_sha256,
    image.text_base,
  )
  contract = json.loads((H / "protocol/cu_exec_n1_candidate.json").read_bytes())
  words = contract["vectors"]["cu_fuse_matmul_relu" if pairs else "cu_affine_frame"]
  words[0][contract["table"]["header"].index("task_pairs")] = pairs
  table = b"".join(word.to_bytes(8, "little") for row in words for word in row)
  return CuExecProjection(setup, bytes.fromhex(target["capabilities_sha256"]), table)


def _target(name):
  return yaml.safe_load((H / f"configs/{name}.yaml").read_bytes())


def _start(*, target="cu_c2_n1", pairs=1, grids=1, participants=1):
  ports = {tile: ServicePort(tile) for tile in range(participants)}
  run = start(participants=participants, grids=grids, leases=grids, ports=ports, reads=False)
  (identity,) = set(run.launch.values())
  projection = _projection(run, identity, _target(target), pairs)
  for tile in ports:
    run.group.admission.restrict_exec_programs(tile, (projection,))
  return run, ports


def _hold(run, port):
  run.until(lambda: any(t.state is AdmissionState.HOLD_REQ for t in run.group.admission.tickets.values()))
  ticket = next(t for t in run.group.admission.tickets.values() if t.state is AdmissionState.HOLD_REQ)
  link_accepted(run, port, ticket, "TASK_COMMIT")
  return ticket


def _accept(run, port, ticket):
  ack(run, ticket, "TASK_COMMIT", "HOLD_READY")
  report(run, ticket, ticket.pool_version + 1, 0)
  for stage in ("TASK_BIND", "TASK_COMMIT_FINAL"):
    run.until(lambda: stage in ticket.stage_seq)
    link_accepted(run, port, ticket, stage)
    ack(run, ticket, stage, "ACCEPTED")
  report(run, ticket, ticket.pool_version + 2, ticket.ctx_generation + 1)
  assert ticket.accepted


def _retire(run, port, ticket, status="DONE"):
  key = ticket.key.to_wire_fields()
  port.emit("PHASE_SIGNAL", {**key, "direction": "input_released"})
  port.emit(
    "RETIRE_READY",
    {**key, "ctx_slot": ticket.ctx_slot, "ctx_generation": ticket.ctx_generation, "drain_evidence_seq": 1},
  )
  run.until(
    lambda: any(
      msg.message_type == "RETIRE"
      and all(msg.fields[k] == v for k, v in key.items())
      and msg.message_seq <= port.g2t_accepted_seq("CTRL")
      for msg in port.sent
    )
  )
  # Neither the phase signal, READY nor the accepted RETIRE is a returned credit.
  assert ticket.cu_budget is not None
  port.emit("TASK_COMPLETION", {**key, "status": status, "first_fault_ref": 0})
  run.until(lambda: ticket.completed_cycle is not None)
  assert ticket.cu_budget is None


@pytest.mark.parametrize(
  ("name", "charges"),
  [
    ("cu_c2_n1", (1, 0)),
    ("cu_c2_n2", (1, 1)),
    ("cu_c2_n3", (2, 1)),
    ("cu_c2_n3_rvv", (1, 2)),
    ("cu_c2_n4", (2, 2)),
  ],
)
def test_full_tile_budget_is_per_task_and_bound_program(name, charges):
  run = start(module=two_roles_module(), ports={0: ServicePort()})
  adm = run.group.admission
  target = _target(name)
  caps = target["capabilities"]
  am = caps["am_banks_and_bytes_per_instance"]
  programs = tuple(_projection(run, i, target, p) for i, p in zip(run.launch.values(), charges, strict=True))
  adm.restrict_exec_programs(0, programs)
  run.until(lambda: run.leases == 2)
  snap = adm.cu_budget_snapshot(0)
  assert snap["target_sha256"] == target["capabilities_sha256"]
  assert snap["used_pairs"] == snap["pair_capacity"] == caps["physical_instance_count"]
  assert snap["used_terminals"] == snap["terminal_capacity"] == caps["action_and_event_budgets"][
    "terminal_capacity"
  ]
  assert snap["reserves"] == 2 and snap["releases"] == 0
  tickets = {ticket.txn_id: ticket for ticket in adm.tickets.values()}
  assert len({holder["owner"]["ctx_slot"] for holder in snap["holders"]}) == 2
  for holder in snap["holders"]:
    ticket = tickets[holder["txn_id"]]
    assert holder["owner"] == {
      "task_key": ticket.key.to_wire_fields(),
      "tile_id": ticket.tile_id,
      "ctx_slot": ticket.ctx_slot,
      "ctx_generation": ticket.ctx_generation,
    }
    image = run.launch[ticket.route.binding.role_id]
    pairs = dict(zip(run.launch.values(), charges, strict=True))[image]
    assert holder["package_hash"] == image.package_hash.hex()
    assert holder["pairs"] == pairs
    assert holder["am_payload_bytes"] == pairs * am["banks"] * am["payload_bytes_per_bank"]
    # T002: read, write, phase, Task, plus one chain per bank. Vector-only still owes terminals.
    assert holder["terminal_records"] == 4 + pairs * am["banks"]


def test_unapproved_or_inconsistent_table_never_arms_the_tile():
  run = start(ports={0: ServicePort()})
  adm = run.group.admission
  (identity,) = run.launch.values()
  target = _target("cu_c2_n2")
  good = _projection(run, identity, target, 1)
  other = _projection(run, identity, _target("cu_c2_n3"), 1)
  excess = _projection(run, identity, target, 2)
  for tile, programs, error in (
    (1, (good,), "CU_EXEC_TILE"),
    (0, (good, good), "CU_EXEC_IDENTITY"),
    (0, (good, other), "CU_EXEC_TARGET"),
    (0, (replace(good, target_sha256=bytes(32)),), "CU_EXEC_TARGET"),
    (0, (replace(good, table_bytes=good.table_bytes[:-1]),), "CU_EXEC_TABLE"),
    (0, (excess,), "CU_TASK_LIMIT"),
  ):
    with pytest.raises(AdmissionProtocolError, match=error):
      adm.restrict_exec_programs(tile, programs)
    assert adm.cu_budget_snapshot(tile) is None and not adm.tickets
  adm.restrict_exec_programs(0, (good,))
  with pytest.raises(AdmissionProtocolError, match="CU_EXEC_MODE_LOCKED"):
    adm.restrict_exec_programs(0, (other,))


def test_missing_terminal_space_blocks_even_with_free_pairs():
  run, ports = _start(target="cu_c2_n3", pairs=2)
  ticket = _hold(run, ports[0])
  snap = run.group.admission.cu_budget_snapshot(0)
  capacity = CuCapacity.for_target(bytes.fromhex(snap["target_sha256"]))
  budget = ticket.cu_budget
  outstanding = capacity.terminal_capacity - budget.terminal_records
  assert capacity.fits(budget, 1, outstanding)
  assert not capacity.fits(budget, 1, outstanding + 1)
  assert not capacity.fits(budget, 2, 0)


def _waiter(run):
  adm = run.group.admission
  run.until(
    lambda: len(adm.tickets) == 2 and all(t.wait_reason or t.parent_held for t in adm.tickets.values())
  )
  holds = [t.txn_id for t in adm.tickets.values() if "TASK_COMMIT" in t.stage_seq]
  assert len(holds) == run.leases == 1, f"T006_CU_W1_OVERBOOK: {holds=}, {run.leases=}"
  (waiting,) = [t for t in adm.tickets.values() if not t.parent_held]
  assert waiting.state is AdmissionState.PARENT_PREP and waiting.wait_reason == "WAIT_CAPACITY"
  assert set(waiting.stage_seq) == {"TASK_PLAN"} and waiting.cu_budget is None
  assert run.group.event_table.get(waiting.route.event_id).participant_refs == 0
  snapshot = adm.cu_budget_snapshot(0)
  (request,) = snapshot["waiters"]
  assert request["owner"] == {
    "task_key": waiting.key.to_wire_fields(),
    "tile_id": waiting.tile_id,
    "ctx_slot": waiting.ctx_slot,
    "ctx_generation": waiting.ctx_generation,
  }
  assert request["state"] == "parent_prep" and request["txn_id"] == waiting.txn_id
  assert snapshot["holders"][0]["txn_id"] != waiting.txn_id
  assert snapshot["used_pairs"] == snapshot["holders"][0]["pairs"]
  assert snapshot["used_terminals"] == snapshot["holders"][0]["terminal_records"]
  return waiting


def test_pending_pair_request_keeps_its_own_program_without_a_charge():
  run = start(module=two_roles_module(), ports={0: ServicePort()})
  adm = run.group.admission
  target = _target("cu_c2_n3")
  adm.restrict_exec_programs(0, tuple(_projection(run, image, target, 2) for image in run.launch.values()))
  waiting = _waiter(run)
  identity = run.launch[waiting.route.binding.role_id]
  snap = adm.cu_budget_snapshot(0)
  (pending,) = snap["waiters"]
  (holder,) = snap["holders"]
  assert pending["program_id"] == identity.program_id != holder["program_id"]
  assert pending["version"] == identity.version
  assert pending["package_hash"] == identity.package_hash.hex()
  assert pending["program_epoch"] == run.group.program_table.program_epoch(identity, 0)
  assert pending["pairs"] == holder["pairs"] == 2 and pending["terminal_records"] == 8
  assert snap["reserves"] == 1 and snap["releases"] == 0 and snap["used_pairs"] == 2
  pending["owner"]["task_key"].clear()
  pending["pairs"] = 0
  run.tick()
  again = adm.cu_budget_snapshot(0)
  assert again["waiters"][0]["owner"]["task_key"] == waiting.key.to_wire_fields()
  assert again["waiters"][0]["pairs"] == 2 and again["reserves"] == 1


@pytest.mark.parametrize(("target", "pairs"), [("cu_c2_n1", 1), ("cu_c2_n3", 2)])
@pytest.mark.parametrize("report_first", [True, False])
def test_capacity_wait_replans_stale_hold_after_retirement(target, pairs, report_first):
  run, ports = _start(target=target, pairs=pairs, grids=2)
  port = ports[0]
  adm = run.group.admission
  first = _hold(run, port)
  _accept(run, port, first)
  second = _waiter(run)
  ack(run, first, "TASK_COMMIT_FINAL", "ACCEPTED")
  before = adm.cu_budget_snapshot(0)
  assert before["reserves"] == 1 and before["used_pairs"] == pairs
  _retire(run, port, first)
  assert _hold(run, port) is second and second.wait_reason is None
  assert not adm.cu_budget_snapshot(0)["waiters"]
  # W1 L_RETIRE advances the pool once beyond FINAL. The parked PLAN still owns its
  # original version, so the endpoint answers STALE, never HOLD_READY, on this attempt.
  retired_version = first.pool_report[0] + 1
  assert second.pool_version < retired_version
  assert second.ctx_slot != first.ctx_slot
  if report_first:
    report(run, second, retired_version, 0)
  ack(run, second, "TASK_COMMIT", "STALE")
  assert second.state is AdmissionState.COMPENSATE and run.leases == 0
  link_accepted(run, port, second, "TICKET_ROLLBACK")
  ack(run, second, "TICKET_ROLLBACK", "COMPENSATED")
  if not report_first:
    run.tick()
    assert adm.tickets[0, second.key] is second and second.cu_budget is not None
    report(run, second, retired_version, 0)
  assert second.cu_budget is None and "TASK_BIND" not in second.stage_seq
  assert adm.cu_budget_snapshot(0)["used_pairs"] == 0
  fresh = _hold(run, port)
  assert fresh.key == second.key and fresh.txn_id != second.txn_id
  assert fresh.pool_version == retired_version
  assert fresh.ctx_slot == first.ctx_slot and fresh.ctx_generation > first.ctx_generation
  _accept(run, port, fresh)
  ack(run, second, "TICKET_ROLLBACK", "COMPENSATED")
  adm.complete(first, run.cycle)  # old local close is idempotent
  after = adm.cu_budget_snapshot(0)
  assert after["reserves"] == 3 and after["releases"] == 2 and after["used_pairs"] == pairs
  assert after["holders"][0]["txn_id"] == fresh.txn_id
  assert not after["waiters"] and after["holders"][0]["owner"]["ctx_generation"] == fresh.ctx_generation
  plans = [m.fields for m in port.sent if m.message_type == "TASK_PLAN"]
  assert [p["txn_id"] for p in plans] == [first.txn_id, second.txn_id, fresh.txn_id]
  assert plans[-1]["pool_version"] == retired_version
  _retire(run, port, fresh)
  run.finish()
  end = adm.cu_budget_snapshot(0)
  assert end["reserves"] == end["releases"] == 3
  assert end["used_pairs"] == end["used_terminals"] == 0 and not end["holders"]


def test_cancel_waiting_two_wide_plan_does_not_return_the_holders_credit():
  run, ports = _start(target="cu_c2_n3", pairs=2, grids=2)
  port = ports[0]
  adm = run.group.admission
  first = _hold(run, port)
  _accept(run, port, first)
  second = _waiter(run)
  adm.cancel(0, second.key, run.cycle)
  adm.cancel(0, second.key, run.cycle)
  link_accepted(run, port, second, "TICKET_ROLLBACK")
  assert set(second.stage_seq) == {"TASK_PLAN", "TICKET_ROLLBACK"}
  assert second.state is AdmissionState.COMPENSATE and second.cu_budget is None
  assert not adm.cu_budget_snapshot(0)["waiters"]
  ack(run, second, "TICKET_ROLLBACK", "COMPENSATED")
  assert second.state is AdmissionState.COMPENSATED
  assert (0, second.key) not in adm.tickets
  live = adm.cu_budget_snapshot(0)
  assert (live["reserves"], live["releases"], live["used_pairs"]) == (1, 0, 2)
  assert [h["txn_id"] for h in live["holders"]] == [first.txn_id]
  assert run.leases == 1
  _retire(run, port, first, "ERROR")
  assert adm.cu_budget_snapshot(0)["releases"] == 1
  assert not adm.tickets and run.leases == 0


def test_mutant_ignoring_live_credits_overbooks_a_real_second_hold(monkeypatch):
  run, ports = _start(target="cu_c2_n3", pairs=2, grids=2)
  _hold(run, ports[0])
  waiting = _waiter(run)
  # Negative control: keep each per-program quota check, drop only the live W1 debits.
  fits = CuCapacity.fits

  def forget_holders(capacity, budget, used_pairs, used_terminals):
    return fits(capacity, budget, 0, 0)

  monkeypatch.setattr(CuCapacity, "fits", forget_holders)
  run.tick()
  assert waiting.state is AdmissionState.HOLD_REQ
  link_accepted(run, ports[0], waiting, "TASK_COMMIT")
  broken = run.group.admission.cu_budget_snapshot(0)
  assert run.leases == 2 and broken["used_pairs"] > broken["pair_capacity"]
  assert broken["used_terminals"] > broken["terminal_capacity"]


@pytest.mark.parametrize("outcome", ["WAIT", "STALE"])
def test_rollback_releases_once_even_when_slot_is_reused(outcome):
  run, ports = _start()
  adm = run.group.admission
  port = ports[0]
  old = _hold(run, port)
  ack(run, old, "TASK_COMMIT", outcome)
  assert old.state is AdmissionState.COMPENSATE and run.leases == 0
  assert adm.cu_budget_snapshot(0)["used_pairs"] == 1
  link_accepted(run, port, old, "TICKET_ROLLBACK")
  ack(run, old, "TICKET_ROLLBACK", "COMPENSATED")
  if outcome == "STALE":
    assert old.cu_budget is not None  # still awaiting the newer pool identity
    report(run, old, old.pool_version + 1, 0)
  assert adm.cu_budget_snapshot(0)["used_pairs"] == 0
  fresh = _hold(run, port)
  assert fresh.key == old.key and fresh.ctx_slot == old.ctx_slot and fresh.txn_id != old.txn_id
  assert fresh.ctx_generation == old.ctx_generation + int(outcome != "STALE")
  before = adm.cu_budget_snapshot(0)
  ack(run, old, "TICKET_ROLLBACK", "COMPENSATED")
  assert adm.cu_budget_snapshot(0) == before and before["releases"] == 1
  _accept(run, port, fresh)
  _retire(run, port, fresh)
  run.finish()


def test_post_final_cancel_keeps_capacity_until_the_failure_terminal():
  run, ports = _start()
  adm = run.group.admission
  ticket = _hold(run, ports[0])
  _accept(run, ports[0], ticket)
  adm.cancel(0, ticket.key, run.cycle)
  adm.cancel(0, ticket.key, run.cycle)
  run.until(lambda: ports[0].accepted("CANCEL_TASK"))
  assert adm.cu_budget_snapshot(0)["holders"][0]["state"] == "cancelling"
  _retire(run, ports[0], ticket, "ERROR")
  snap = adm.cu_budget_snapshot(0)
  assert snap["releases"] == 1 and not snap["holders"] and run.leases == 0


def test_tile_local_holders_and_foreign_rollback_ack():
  run, ports = _start(participants=2)
  adm = run.group.admission
  run.until(lambda: run.leases == 2)
  tickets = {t.tile_id: t for t in adm.tickets.values()}
  for tile in ports:
    snap = adm.cu_budget_snapshot(tile)
    assert snap["used_pairs"] == snap["pair_capacity"] == 1
    assert snap["holders"][0]["owner"]["tile_id"] == tile
  first = tickets[0]
  adm.cancel(0, first.key, run.cycle)
  link_accepted(run, ports[0], first, "TICKET_ROLLBACK")
  with pytest.raises(AdmissionProtocolError, match="owned by tile"):
    ack(run, replace(first, tile_id=1), "TICKET_ROLLBACK", "COMPENSATED")
  assert adm.cu_budget_snapshot(0)["used_pairs"] == adm.cu_budget_snapshot(1)["used_pairs"] == 1
  ack(run, first, "TICKET_ROLLBACK", "COMPENSATED")
  assert adm.cu_budget_snapshot(0)["used_pairs"] == 0 and adm.cu_budget_snapshot(1)["used_pairs"] == 1


def test_unbound_epoch_preserves_t004_hold_then_bind_compensation():
  port = ServicePort()
  run = start(ports={0: port})
  adm = run.group.admission
  (identity,) = run.launch.values()
  p = _projection(run, identity, _target("cu_c2_n1"), 1)
  adm.restrict_exec_programs(0, (replace(p, identity=replace(p.identity, program_epoch=1)),))
  ticket = _hold(run, port)
  assert run.pins == run.leases == 1 and ticket.cu_budget is None
  ack(run, ticket, "TASK_COMMIT", "HOLD_READY")
  run.until(lambda: "TICKET_ROLLBACK" in ticket.stage_seq)
  assert ticket.stage_seq["TICKET_ROLLBACK"] == ticket.stage_seq["TASK_COMMIT"] + 1
  assert run.pins == run.leases == 0 and ticket.state is AdmissionState.COMPENSATE
  link_accepted(run, port, ticket, "TICKET_ROLLBACK")
  ack(run, ticket, "TICKET_ROLLBACK", "COMPENSATED")
  assert not adm.tickets and adm.cu_budget_snapshot(0)["reserves"] == 0
  assert not {"TASK_BIND_DESC", "TASK_BIND", "TASK_COMMIT_FINAL"}.intersection(ticket.stage_seq)
