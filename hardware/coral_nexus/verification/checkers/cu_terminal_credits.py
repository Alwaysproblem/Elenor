"""T035: replay protected Task and action credits in one cold C2 closure window."""

from __future__ import annotations

from hardware.coral_nexus.verification.checkers.cu_closure import (
  _LEDGER,
  _PRODUCER,
  _W6,
  _event_key,
  _one,
  _Trace,
)
from hardware.coral_nexus.verification.checkers.cu_edges_check import fail, owner_key, uint
from hardware.coral_nexus.verification.checkers.cu_execution_check import _missing

# The two local actions share EV_KIND_REGION_DONE, but not a logical token kind.
_KINDS = {"submit": ("move", 1), "phase_open": ("phase", 3), "chain_open": ("chain", 3)}


def _task(trace: _Trace, ctx: int, report: dict) -> dict:
  owner = report["owner"]
  if owner_key(owner)[:2] != (0, ctx) or ctx not in (0, 1):
    fail("foreign terminal Task owner")
  for step in ("start", "finish", "clear"):
    edge, event = _one(trace.by_task(f"task_{step}", ctx), f"Task credit {step}")
    if edge != uint(report, step) or owner_key(event["owner"]) != owner_key(owner):
      fail("Task terminal credit does not match endpoint owner or edge")
  _, retired = _one([(e, r) for e, r in trace.bus["retired"] if r["ctx_slot"] == ctx], "Frame return")
  freeze = report.get("freeze")
  if (
    uint(retired, "ctx_generation") != owner["ctx_generation"]
    or not trace.first <= report["start"] < report["drain"] < report["finish"]
    or not report["finish"] < report["task_completion"] < report["clear"] < trace.last
    or trace.freeze[ctx] != (trace.last + 1 if freeze is None else freeze)
    or (freeze is not None and not report["start"] < freeze <= report["drain"])
  ):
    fail("Task terminal lifetime differs from physical closure")
  return {
    "owner": owner,
    "frame_generation": uint(retired, "frame_generation"),
    "drain_seq": report["drain_seq"],
    "status": report["status"],
    "start": report["start"],
    "freeze": freeze,
    "drain": report["drain"],
    "finish": report["finish"],
    "task_completion": report["task_completion"],
    "clear": report["clear"],
    "actions": [],
  }


def _receipts(trace: _Trace, stage: str) -> dict[tuple, tuple[int, dict]]:
  receipts = {}
  for edge, event in trace.bus[stage]:
    key = _event_key(event)
    if key in receipts:
      fail(f"duplicate compact W6 key at {stage}")
    receipts[key] = edge, event
  return receipts


def _claim(action: dict, task: dict, freeze: int, receipts: dict) -> dict:
  # Join the full transport owner to the Frame returned by this Task. Never infer
  # the event slot from a chain's instance slot or the current phase mapping.
  accepted = uint(action, "accepted")
  tag = uint(action, "move_key", 32)
  if (
    action["stage"] not in _KINDS
    or uint(action, "frame_generation") != task["frame_generation"]
    or not task["start"] < accepted < freeze
  ):
    fail("terminal reservation outside its owner, Frame or execution window")
  token, kind = _KINDS[action["stage"]]
  slot = uint(action, "logical_slot", 5)
  incarnation = uint(action, "incarnation")
  key = _event_key(
    task["owner"]
    | {
      "logical_slot": slot,
      "frame_generation": task["frame_generation"],
      "incarnation": incarnation,
      "scope": 0,
    }
  )
  alloc = receipts["alloc"].pop(key, None)
  store = receipts["w6"].pop(key, None)
  if alloc is None or store is None:
    fail("terminal does not resolve to a unique allocation and durable W6 store")
  reserved, allocation = alloc
  stored, result = store
  done = stored < freeze
  if (
    reserved != accepted
    or uint(allocation, "kind", 2) != kind
    or any(uint(r, "move_key", 32) != tag or uint(r, "producer") != _PRODUCER for r in (allocation, result))
    or not accepted < stored < task["drain"]
    or stored != uint(action, "published")
    or uint(result, "source_mask") != 1
    or not uint(result, "apply", 1)
    or uint(result, "status", 3) != (1 if done else 2)
    or uint(result, "error_code") != (0 if done else 11)
    or action["terminal_state"] != ("done" if done else "error")
  ):
    fail("wrong terminal producer, kind, tag, status or durable store")

  wait = receipts["wait"].pop(key, None)
  release = receipts["wait_release"].pop(key, None)
  if wait is None:
    if release is not None:
      fail("terminal release without its own WAIT")
    if task["freeze"] is None:
      _missing("unconsumed terminal without confirmed cancellation")
    consumer = freeze
    consumption = "cancel_disposal"
  else:
    if release is None:
      _missing("missing keyed WAIT release")
    start, request = wait
    consumer, response = release
    parked = start < stored
    if (
      not accepted < start < freeze
      or uint(request, "park", 1) != parked
      or uint(request, "ok", 1) == parked
      or uint(request, "fail", 1)
      or uint(response, "ok", 1) != done
      or (done and consumer != max(start, stored))
      or (not done and consumer < freeze)
    ):
      fail("premature, foreign or canceled terminal wake")
    consumption = "wait" if done else "cancel_wait"
  returned = max(stored, consumer)
  if returned >= task["drain"]:
    fail("Task drained with an outstanding terminal credit")
  return {
    "move_key": tag,
    "op_seq": uint(action, "op_seq", 32),
    "token_kind": token,
    "w6_kind": kind,
    "producer": allocation["producer"],
    "scope": allocation["scope"],
    "logical_slot": slot,
    "incarnation": incarnation,
    "accepted": accepted,
    "stored": stored,
    "terminal_state": action["terminal_state"],
    "wait": wait[0] if wait else None,
    "wait_release": release[0] if release else None,
    "consumption": consumption,
    "returned": returned,
  }


def _summary(tasks: list[dict], limit: int) -> dict:
  # At a common edge, all reservations see the old occupancy. Application
  # converts a reservation; only then can co-incident consumption return it.
  reserve, store, release = range(3)
  changes: list[tuple[int, int, bool]] = []
  counts = {"accepted": 0, "stored": 0, "returned": 0, "waits": 0, "cancel_waits": 0, "cancel_disposals": 0}
  for task in tasks:
    changes.extend(
      ((task["start"], reserve, True), (task["finish"], store, True), (task["clear"], release, True))
    )
    for claim in task["actions"]:
      counts["waits"] += int(claim["wait"] is not None)
      counts["cancel_waits"] += int(claim["consumption"] == "cancel_wait")
      counts["cancel_disposals"] += int(claim["consumption"] == "cancel_disposal")
      changes.extend(
        (
          (claim["accepted"], reserve, False),
          (claim["stored"], store, False),
          (claim["returned"], release, False),
        )
      )
  pending = [0, 0]  # action, Task
  occupied = [0, 0]
  peak = {"reserved": 0, "occupied": 0, "actions": 0, "tasks": 0, "total": 0, "total_edge": 0}
  for edge, step, task_credit in sorted(changes):
    if not task_credit:
      counts[("accepted", "stored", "returned")[step]] += 1
    if step == reserve:
      pending[task_credit] += 1
    elif step == store:
      pending[task_credit] -= 1
      occupied[task_credit] += 1
    else:
      occupied[task_credit] -= 1
    actions = pending[0] + occupied[0]
    endpoints = pending[1] + occupied[1]
    total = actions + endpoints
    if pending[task_credit] < 0 or occupied[task_credit] < 0:
      fail(f"terminal credit underflow at edge {edge}")
    if actions > limit or endpoints > len(tasks) or total > limit + 2:
      fail(f"terminal credit capacity exceeded at edge {edge}")
    peak["reserved"] = max(peak["reserved"], sum(pending))
    peak["occupied"] = max(peak["occupied"], sum(occupied))
    peak["actions"] = max(peak["actions"], actions)
    peak["tasks"] = max(peak["tasks"], endpoints)
    if total > peak["total"]:
      peak.update(total=total, total_edge=edge)
  if any(pending) or any(occupied):
    fail("unsettled terminal credits at end of window")
  counts["tasks"] = len(tasks)
  return {"counts": counts, "peak": peak, "end": {"reserved": sum(pending), "occupied": sum(occupied)}}


def _occupancy(trace: _Trace, task: dict) -> None:
  """Compare pre-edge W6 presence to the union of (accept, return] intervals."""
  ctx = task["owner"]["ctx_slot"]
  actions = iter(task["actions"])
  claim = next(actions, None)
  through = trace.first - 1
  for edge, state in enumerate(trace.states[ctx], trace.first):
    busy = state["busy"]
    if edge <= through:
      if busy & (_LEDGER | _W6) != (_LEDGER | _W6):
        fail(f"early terminal credit return at edge {edge} ctx{ctx}")
    elif busy & _W6:
      # The ledger projection also includes active phases; only W6 must be empty.
      fail(f"unowned W6 occupancy at edge {edge} ctx{ctx}")
    if claim is not None and edge == claim["accepted"]:
      through = max(through, claim["returned"])
      claim = next(actions, None)


def terminal_credits(trace: _Trace, actions: list[dict], reports: dict, instances: int) -> dict:
  """Join `_lifecycle` and `_w6` evidence; do not count W1 budget promises as action accepts."""
  if (
    type(instances) is not int
    or not 1 <= instances <= 4
    or not reports
    or reports.keys() != trace.freeze.keys()
  ):
    fail("invalid C2 terminal window")
  tasks = {ctx: _task(trace, ctx, reports[ctx]) for ctx in sorted(reports)}
  receipts = {stage: _receipts(trace, stage) for stage in ("alloc", "w6", "wait", "wait_release")}
  slots: dict[tuple[int, int], dict] = {}
  previous = trace.first - 1
  for tag, action in enumerate(actions):
    owner = owner_key(action["owner"])
    ctx = owner[1]
    if ctx not in tasks or owner != owner_key(tasks[ctx]["owner"]):
      fail("foreign TaskKey or Context generation at terminal reservation")
    task = tasks[ctx]
    claim = _claim(action, task, trace.freeze[ctx], receipts)
    accepted = claim["accepted"]
    if claim["move_key"] != tag or accepted <= previous:
      fail("reused, wrapped or out-of-order cold terminal tag")
    previous = accepted
    slot = ctx, claim["logical_slot"]
    prior = slots.get(slot)
    if claim["incarnation"] != (prior["incarnation"] + 1 if prior else 1) or (
      prior and accepted <= prior["returned"]
    ):
      fail("reused, wrapped or still occupied terminal incarnation")
    slots[slot] = claim
    task["actions"].append(claim)
  if any(receipts.values()):
    fail("unowned compact W6 terminal or WAIT receipt")
  limit = 2 * instances + 6
  owners = list(tasks.values())
  for task in owners:
    _occupancy(trace, task)
    task.update(_summary([task], limit))
  return {
    "capacity": {"actions": limit, "tasks": 2, "total": limit + 2},
    **_summary(owners, limit),
    "by_owner": owners,
  }
