"""Isolated cancellation invariants and read-only W6 regrading of actual cold pairs.

The small tests exercise queue transitions, not a fabricated execution. Only
regrade_run can produce the paired native mutation receipt.
"""

from __future__ import annotations

from collections.abc import Callable
from copy import deepcopy
from dataclasses import replace
from pathlib import Path

import pytest

from hardware.coral_nexus.verification.checkers.cu_closure import (
  _ADVANCE,
  _CANCEL,
  _DRAINED,
  _FINISH,
  _LATE_CLOSED,
  _LSU_QUIET,
  _MFE,
  _OLD,
  _REUSE,
  _SCALAR_ISOLATE,
  _VECTOR_QUIET,
  _W6,
  _WAKE,
)
from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError, Counts
from hardware.coral_nexus.verification.checkers.cu_multi_program import Chain, Parent
from hardware.coral_nexus.verification.checkers.cu_regrade import authenticate_terminal_case
from hardware.coral_nexus.verification.checkers.cu_terminal_credits import _summary
from hardware.coral_nexus.verification.checkers.cu_terminals_check import (
  TerminalCapture,
  _after_cancel,
  _ClosingPipe,
  _grade,
)
from pipeline_validator.cosim import wire
from pipeline_validator.cosim.tile_port import ContextKey, TaskKey
from pipeline_validator.package.cu_operation import ChainBinding, MatrixParent, PhaseGrant


def _pending_drain() -> tuple[_ClosingPipe, Parent, int]:
  grant = PhaseGrant(TaskKey(1, 1, 3, 4), ContextKey(0, 1, 7), 1, 5, (0,))
  binding = ChainBinding(grant, 0, 1, 0, 0, 0)
  tag = (7 << 45) | (29 << 13) | 1
  parent = Parent(MatrixParent(binding, 29, 12, "drain", "FP32-MAC", 0, 0), 0, 0, 16, 12, 0, tag, checked=2)
  chain = Chain(binding, {"move_key": 5}, ended=10, parents=[parent])
  parent.popped = 1
  pipe = _ClosingPipe(chains={0: chain}, draining=chain)
  pipe.requests.append((tag, 0, 3, 4))
  return pipe, parent, tag


def test_cancel_finishes_the_owed_child_not_the_next_prefetch() -> None:
  pipe, parent, tag = _pending_drain()
  counts = Counts()
  for col in range(4):
    word = {
      "move_key": 5,
      "am_bank": 0,
      "logical_chain": 0,
      "row": 0,
      "column": col,
      "row_beat": col,
      "data": 100 + col,
    }
    row = {"edge": 5 + col, "D": [word], "d_valid": 1}
    pipe.readout(row, True, {tag: parent}, counts)
  assert pipe.chains[0].drain_words[0] == [100, 101, 102, 103]
  assert counts.values["d_fires"] == 4
  with pytest.raises(CaptureError, match="speculative read"):
    pipe.readout({"edge": 9, "d_valid": 1, "D": []}, True, {tag: parent}, counts)


def test_previously_held_prefetch_cannot_be_discarded_at_cancel() -> None:
  pipe, parent, tag = _pending_drain()
  pipe.requests.clear()
  pipe.readout({"edge": 4, "D": [], "d_valid": 1}, False, {tag: parent}, Counts())
  assert pipe.held_row == 0
  with pytest.raises(CaptureError, match="missing owed D"):
    pipe.readout({"edge": 5, "D": [], "d_valid": 0}, True, {tag: parent}, Counts())


@pytest.mark.parametrize("bit", [1, 13, 45])
def test_canceled_drain_rejects_same_child_of_another_parent(bit: int) -> None:
  pipe, parent, tag = _pending_drain()
  other = tag ^ (1 << bit)
  pipe.chains[0].drain_words[0] = [2, 3, 5, 7]
  payload = {"write": 1, "data": [2, 3, 5, 7]}
  reply = {"stage": "drain", "tag": tag, "child": 0, "last": 0, "rob_key": 3, **payload}
  tags = {tag: parent, other: replace(parent, tag=other)}
  with pytest.raises(CaptureError, match="original response key"):
    _after_cancel(5, pipe, [reply | {"tag": other}], tags)
  assert list(pipe.requests) == [(tag, 0, 3, 4)]
  _after_cancel(5, pipe, [reply], tags)
  assert not pipe.requests and list(pipe.drain) == [(tag, 0, 3, 5)]
  wb = {"stage": "writeback", "tag": tag, "rob_key": 3, **payload}
  with pytest.raises(CaptureError, match="original response key"):
    _after_cancel(6, pipe, [wb | {"rob_key": 1}], tags)
  _after_cancel(6, pipe, [wb], tags)
  assert parent.written == 1 and not pipe.drain
  with pytest.raises(CaptureError, match="original response key"):
    _after_cancel(7, pipe, [wb], tags)


def test_cancellation_cannot_publish_a_vmert_still_draining() -> None:
  pipe, _, tag = _pending_drain()
  chain = pipe.chains[0]
  mac = Parent(
    MatrixParent(chain.binding, 29, 12, "mac", "BF16-MAC-TK2", 0), 0, 0, 16, 12, 0, tag, checked=2
  )
  pipe.awaiting_vmert.append(tag)
  _after_cancel(5, pipe, [{"stage": "vmert", "tag": tag}], {tag: mac})
  assert not pipe.awaiting_vmert and not pipe.vmert and not mac.delivered
  for stage in ("commit", "settle", "flags"):
    with pytest.raises(CaptureError, match="after cancel"):
      _after_cancel(6, pipe, [{"stage": stage, "tag": tag}], {tag: mac})


@pytest.mark.parametrize("instances", (1, 2, 3, 4))
def test_occupied_terminal_cannot_fund_a_simultaneous_reservation(instances: int) -> None:
  # Two Tasks keep their own non-lendable reservations. At the limit a
  # producer may commit all pending arrivals but cannot issue another one.
  limit = 2 * instances + 6
  actions = [
    {"accepted": i + 2, "stored": i + 20, "returned": i + 40, "wait": i + 40, "consumption": "wait"}
    for i in range(limit)
  ]
  tasks: list[dict] = [
    {"start": ctx, "finish": 80 + ctx, "clear": 90 + ctx, "actions": actions[ctx::2]} for ctx in (0, 1)
  ]
  extra = {"accepted": 40, "stored": 60, "returned": 70, "wait": 70, "consumption": "wait"}
  tasks[0]["actions"].append(extra)
  with pytest.raises(CaptureError, match="terminal credit capacity exceeded at edge 40"):
    _summary(tasks, limit)
  extra["accepted"] = 41
  result = _summary(tasks, limit)
  assert result["peak"]["total"] == 2 * instances + 8 and result["peak"]["occupied"] == limit
  assert result["end"] == {"reserved": 0, "occupied": 0}


def _mutations(c: TerminalCapture, grade: dict) -> dict:
  """Break one independently observable condition at a time. Never edit the archive."""
  evidence = {}
  rows = c.rows.copy()
  attempt = replace(c, rows=rows)

  def reject(name: str, reason: str, sample: TerminalCapture = attempt, **where) -> None:
    try:
      _grade(sample)
    except CaptureError as exc:
      if exc.verdict not in ("FAIL", "INCOMPLETE") or reason not in str(exc):
        raise AssertionError(f"{name} rejected for wrong reason: {exc}") from exc
      evidence[name] = {**where, "reason": str(exc)}
    else:
      raise AssertionError(f"native closure mutation survived: {name}")

  def change(name: str, index: int, mutate: Callable[[dict], None], reason: str) -> None:
    row = deepcopy(c.rows[index])
    mutate(row)
    rows[index] = row
    try:
      reject(name, reason, edge=row["edge"], instance=row["instance"])
    finally:
      rows[index] = c.rows[index]

  def event(
    name: str,
    stage: str,
    reason: str,
    field: str = "",
    *,
    bus: str = "closure",
    bit: int = 0,
    match: Callable[[dict], bool] | None = None,
    duplicate: bool = False,
  ) -> None:
    for i, row in enumerate(c.rows):
      for j, item in enumerate(row.get(bus, ())):
        if item.get("stage", item.get("token_kind")) != stage or (match and not match(item)):
          continue

        def alter(copy: dict, j: int = j, item: dict = item) -> None:
          if field:
            copy[bus][j][field] ^= 1 << bit
          elif duplicate:
            copy[bus].append(item)
          else:
            del copy[bus][j]

        change(name, i, alter, reason)
        return
    raise AssertionError(f"no authentic source for {name}")

  def failed(item: dict) -> bool:
    return item["status"] == 2

  # The first allocation fires on this edge. In the pre-edge snapshot
  # it cannot yet justify a busy W6 bit, even with other engines busy.
  first = min(grade["terminal_credits"]["by_owner"], key=lambda t: t["actions"][0]["accepted"])
  ctx = first["owner"]["ctx_slot"]
  allocated = first["actions"][0]["accepted"]
  index = next(i for i, r in enumerate(rows) if r["edge"] == allocated and r["instance"] == 0)

  def ghost(row: dict) -> None:
    state = next(e for e in row["closure"] if e["stage"] == "state" and e["ctx_slot"] == ctx)
    assert not state["busy"] & _W6
    state["busy"] |= _W6

  change("phantom_w6_credit", index, ghost, "unowned W6 occupancy")
  event("wrong_token_kind", "alloc", "alloc:", "kind")
  event("foreign_wait_frame", "wait", "foreign, repeated or premature WAIT", "frame_generation", bit=63)
  event("stale_wait_release", "wait_release", "waiter release", "ctx_generation", bit=63)
  borrowed = deepcopy(c.services["capacity"])
  borrowed["admitted"][0]["holders"][0]["terminal_records"] += 1
  reject(
    "borrowed_action_credit", "terminal credit", replace(c, services=c.services | {"capacity": borrowed})
  )

  if grade["instances"] == 4:
    quad = grade["quad"]
    last = grade["instances"] - 1
    route = next(r for r in quad["routes"] if r["instance"] == last)
    fourth_tag = next(
      s["tag"]
      for s in grade["tasks"][route["ctx_slot"]]["settlements"]
      if s["instance"] == last and s["kind"] == "commit"
    )
    event("lost_fourth_failure", "w6", "w6:", match=lambda e: e["move_key"] == route["move_key"])
    event("lost_move_credit", "submit", "descriptor credit", "credit_delta", bus="transport")
    event("false_late_credit", "state", "old-generation", "late_delta")
    event(
      "lost_peer_completion",
      "task_msg",
      "TASK_COMPLETION",
      "fire",
      match=lambda e: e["completion"] and e["fire"] and e["owner"]["ctx_slot"] != quad["target_ctx"],
    )
    event(
      "fourth_return_wrong_tag",
      "settle",
      "matching checked parent",
      "tag",
      bus="pipeline",
      bit=45,
      match=lambda e: e["tag"] == fourth_tag,
    )
    tag_row = next(
      i
      for i, row in enumerate(c.rows)
      if any(e["stage"] == "e2" and e["tag"] == fourth_tag for e in row.get("frontend", ()))
    )

    def fold_route(row: dict) -> None:
      e2 = next(e for e in row["frontend"] if e["stage"] == "e2" and e["tag"] == fourth_tag)
      e2["instance_mask"] = 1 << (last % (grade["instances"] // 2))

    change("fold_fourth_route", tag_row, fold_route, "unauthorized E2")
    target = grade["tasks"][quad["target_ctx"]]
    idx = next(i for i, r in enumerate(c.rows) if not r["instance"] and r["edge"] == target["clear"])

    def early_credit(row: dict) -> None:
      state = next(
        e for e in row["closure"] if e["stage"] == "state" and e["ctx_slot"] == quad["target_ctx"]
      )
      state["busy"] &= ~_OLD
      state["flags"] |= _REUSE

    change("early_endpoint_credit", idx, early_credit, "old endpoint credit")
    # Keep the total unchanged while borrowing a reserved record from the peer.
    capacity = deepcopy(c.services["capacity"])
    a, b = capacity["admitted"][-1]["holders"]
    a["terminal_records"] -= 1
    b["terminal_records"] += 1
    reject(
      "borrowed_terminal_credit",
      "terminal credit",
      replace(c, services=c.services | {"capacity": capacity}),
    )
    # Swap real owner payloads on both the wire and the Group journal,
    # preserving each beat's sequence and time. Both keys are still legal.
    cancel = c.services["cancel"]
    commands = cancel["accepted"]
    swapped = [a | {"fields": b["fields"]} for a, b in zip(commands, reversed(commands), strict=True)]
    changed = c.services["link"].copy()
    replacements = iter(swapped)
    for index, beat in enumerate(changed):
      if not beat["body"] and beat["channel"] == "CTRL" and beat["direction"] == "G2T":
        msg = wire.unpack(bytes.fromhex(beat["hex"]))
        if msg.message == "CANCEL_TASK":
          payload = wire.pack(msg.message, next(replacements)["fields"], msg.message_seq)
          changed[index] = beat | {"hex": payload.hex()}
    services = c.services | {"cancel": cancel | {"accepted": swapped}, "link": changed}
    reject("redirected_cancel", "owner cancel", replace(c, services=services))
    return evidence

  for field in (
    "tile_id",
    "ctx_slot",
    "ctx_generation",
    "logical_slot",
    "frame_generation",
    "incarnation",
    "scope",
    "producer",
    "move_key",
    "source_mask",
    "apply",
    "status",
    "error_code",
  ):
    event(f"wrong_w6_{field}", "w6", "w6:", field, match=failed)
  event("duplicate_applied_terminal", "w6", "w6:", match=failed, duplicate=True)
  event("lost_transport", "offer", "transport and exact applied", match=failed)
  event("transport_not_storage", "offer", "confused transport", "stored", match=failed)
  event("competing_sources", "offer", "collided", "collision", match=failed)
  event("missing_reservation", "alloc", "alloc:")
  event("replayed_prior_success", "w6", "w6:", match=lambda e: e["status"] == 1, duplicate=True)
  event("prior_success_rewritten", "w6", "w6:", "status", match=lambda e: e["status"] == 1)
  event(
    "missing_w6_token", "w6_store", "W6", bus="terminal", match=lambda e: e["terminal_state"] == "error"
  )
  event("missing_phase_ack", "phase_ack", "phase_ack:")
  event("missing_bank_release", "bank_release", "bank_release:")
  event("state_free_wrong_chain", "sf", "E_sf", "logical_chain")
  event("state_free_wrong_instance", "sf", "E_sf", "instance_mask")
  event("missing_state_free", "sf", "E_sf")
  event("wrong_wait_incarnation", "wait_release", "waiter release", "incarnation")
  event("missing_waiter_release", "wait_release", "waiter reference")
  event("false_late_credit", "state", "old-generation", "late_delta")
  event("false_late_total", "state", "old-generation", "late_count")
  event("deleted_state", "state", "dense Context state")
  i = next(
    i for i, r in enumerate(c.rows) if any(e["stage"] == "task_finish" for e in r.get("closure", ()))
  )

  def wrong_owner(row: dict) -> None:
    command = next(e for e in row["closure"] if e["stage"] == "task_finish")
    command["owner"]["ctx_generation"] ^= 1

  change("wrong_task_generation", i, wrong_owner, "foreign Task")
  event("early_task_drain", "task_drain", "closure evidence", "no_old_inflight")
  event("early_task_finish", "task_finish", "closure evidence", "w4_closed")
  event("invented_success", "task_finish", "closure evidence", "status")
  event("wrong_retired_frame", "retired", "closure evidence", "frame_generation")
  event("missing_terminal_clear", "task_clear", "credit clear")
  event(
    "dropped_scalar_isolation",
    "state",
    "credit changed without matching isolation",
    "flags",
    bit=_SCALAR_ISOLATE.bit_length() - 1,
    match=lambda e: bool(e["flags"] & _SCALAR_ISOLATE),
  )
  for flag, name in ((_VECTOR_QUIET, "vector_still_busy"), (_LSU_QUIET, "lsu_still_busy")):
    event(
      name,
      "state",
      "scalar isolation before physical",
      "flags",
      bit=flag.bit_length() - 1,
      match=lambda e: bool(e["flags"] & _SCALAR_ISOLATE),
    )
  event(
    "lost_task_delivery",
    "task_msg",
    "TASK_COMPLETION",
    "fire",
    match=lambda e: bool(e["completion"] and e["fire"]),
  )
  event("wrong_task_drain_seq", "task_msg", "terminal disappeared", "drain_seq")
  event(
    "advance_before_clear",
    "state",
    "generation advance",
    "flags",
    bit=_ADVANCE.bit_length() - 1,
    match=lambda e: bool(e["busy"] & _OLD),
  )
  event(
    "successful_wake_after_cancel",
    "state",
    "spurious wake",
    "flags",
    bit=_WAKE.bit_length() - 1,
    match=lambda e: bool(e["flags"] & _CANCEL),
  )
  event(
    "missing_matrix_obligation",
    "state",
    "E_lc ledger",
    "matrix_count",
    match=lambda e: e["matrix_count"] > 0,
  )
  event("lost_settle_delta", "state", "E_lc ledger", "settle_count", match=lambda e: e["settle_count"] > 0)
  event("stale_e2_generation", "e2", "unauthorized E2", "tag", bus="frontend", bit=45)
  event("unknown_commit", "settle", "matching checked parent", "tag", bus="pipeline", bit=45)
  event("stale_segment", "remote_rsp", "segment owner", "binding_generation", bus="transport")
  if grade["counts"]["isolated_parents"]:
    event("stale_isolation", "isolate", "unaccepted parent", "tag", bit=45)
    event("lost_isolation", "isolate", "E_lc ledger")
  if grade["trigger"] == "first_vtmv":
    event("lost_vtmv_retirement", "rv_done", "E_lc ledger", bus="frontend")
  if grade["counts"].get("l_fires"):
    i = next(i for i, r in enumerate(c.rows) if r["L"])
    change("lost_operand_word", i, lambda r: r["L"].clear(), "missing physical transfer")
  first = grade["tasks"][c.case["inject"]["ctx"]]
  index = next(i for i, r in enumerate(c.rows) if not r["instance"] and r["edge"] == first["released"])
  change("missing_group_release", index, lambda r: r.update(release_mask=0), "group release")

  def busy_at_failure(row: dict) -> None:
    state = next(
      e for e in row["closure"] if e["stage"] == "state" and e["ctx_slot"] == first["owner"]["ctx_slot"]
    )
    state["busy"] |= _MFE
    state["flags"] &= ~(_LATE_CLOSED | _DRAINED | _FINISH | _REUSE)

  change("failure_with_flight", index, busy_at_failure, "E_ft with unsettled")
  i = next(i for i, r in enumerate(c.rows) if any(b and b["terminal_ack"] for b in r["chains"]))
  bank = next(b for b, ch in enumerate(c.rows[i]["chains"]) if ch and ch["terminal_ack"])
  change(
    "missing_chain_ack", i, lambda r: r["chains"][bank].update(terminal_ack=0), "reliable terminal lifetime"
  )
  i = next(i for i, r in enumerate(c.rows) if r["bank_live"])
  change("premature_am_free", i, lambda r: r.update(bank_live=0), "bank freed")
  i = next(i for i, r in enumerate(c.rows) if r["owner"] is None and not r["instance"])
  work = next(r["compute"] for r in c.rows if r["compute"])
  change("work_without_grant", i, lambda r: r.update(compute=work), "ungranted physical work")
  reject("truncated_window", "incomplete physical edge", replace(c, rows=c.rows[:-1]))
  for name, field, value, reason in (
    ("unclosed_credit", "credit_closed", False, "credit"),
    ("residual_owner", "residual_pending", [{"state": "memory_reference"}], "credit"),
    ("missing_ring", "faults", [], "ring"),
    ("no_reset", "reset_done", False, "Group window"),
  ):
    reject(name, reason, replace(c, services=c.services | {field: value}))
  if grade["trigger"] == "stale_a2":
    index = next(i for i, r in enumerate(c.rows) if (r.get("helper") or {}).get("stage") == "fault")
    change(
      "wrong_fault_action",
      index,
      lambda r: r["helper"].update(action=r["helper"]["action"] ^ 1),
      "A2 helper",
    )
  else:
    bad = c.services["cancel"] | {"trigger": None}
    reject(
      "missing_retirement_trigger", "retirement trigger", replace(c, services=c.services | {"cancel": bad})
    )
  for index, beat in enumerate(c.services["link"]):
    if beat["body"]:
      continue
    frame = wire.unpack(bytes.fromhex(beat["hex"]))
    if frame.message == "ACK" and frame.values["ack_for_message_type"] == "TASK_BIND":
      fields = frame.values | {"outcome": "FAULT"}
      changed = c.services["link"].copy()
      changed[index] = beat | {"hex": wire.pack(frame.message, fields, frame.message_seq).hex()}
      reject(
        "unaccepted_binding",
        "unaccepted TASK_BIND",
        replace(c, services=c.services | {"link": changed}),
        edge=beat["edge"],
      )
      break
  else:
    raise AssertionError("missing genuine TASK_BIND ACK")
  # Keep framing, sequence and Group copies consistent while changing the
  # wire authorization. A journal equality check alone cannot catch this.
  changed = c.services["link"].copy()
  for index, beat in enumerate(changed):
    if beat["body"]:
      continue
    frame = wire.unpack(bytes.fromhex(beat["hex"]))
    if frame.message == "RETIRE":
      fields = frame.values | {"arena_alloc_gen": frame.values["arena_alloc_gen"] ^ 1}
      changed[index] = beat | {"hex": wire.pack(frame.message, fields, frame.message_seq).hex()}
      reject(
        "stale_wire_retire",
        "unowned Task drain",
        replace(c, services=c.services | {"link": changed}),
        edge=beat["edge"],
      )
      break
  else:
    raise AssertionError("missing genuine RETIRE")
  for index, beat in enumerate(c.services["link"]):
    if beat["body"] and beat["channel"] == "MEMORY":
      data = bytearray.fromhex(beat["hex"])
      data[0] ^= 1
      changed = c.services["link"].copy()
      changed[index] = beat | {"hex": data.hex()}
      reject(
        "wrong_inbound_data",
        "wire response",
        replace(c, services=c.services | {"link": changed}),
        edge=beat["edge"],
      )
      break
  else:
    raise AssertionError("missing genuine MEMORY response")
  return evidence


def regrade_run(scenario: Path, config: Path, library: Path, dest: Path) -> dict:
  """Rebuild the independent plan, authenticate both runs and sacrifice real observations."""
  capture, graded = authenticate_terminal_case(scenario, config, library, dest)
  grade = graded["witnesses"]
  return {
    "case": grade["case"],
    "counts": grade["counts"],
    "edges_sha256": graded["edges_sha256"],
    "evidence_sha256": graded["evidence_sha256"],
    "mutations": _mutations(capture, grade),
  }
