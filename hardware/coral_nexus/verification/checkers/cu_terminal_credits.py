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


_WIRE_RESET_PHASES: tuple[str, ...] = (
  "FREEZE_ISSUE",
  "CANCEL_UNISSUED",
  "DRAIN",
  "MARK_EVENTS",
  "INVALIDATE_RESIDENCY",
  "REBUILD_CREDIT",
  "RESUME_DONE",
)
_DRAIN_FULL_MASK = 0x3F
_REQUIRED_ANCHORS = (
  "gen1_accept",
  "cancel_trigger",
  "cancel_wire",
  "gen1_settle",
  "reset_phases",
  "gen2_install_e_plus_1",
  "gen2_admit",
  "late_echo_inject",
  "gen2_complete",
)


def check_v4_cancel_reset_reuse(report: dict, *, expected_mark_pending: int | None = None) -> dict:
  """V4-16 (AT-07) independent checker for continuous same-DUT cancel -> 7-phase RESET -> reuse.

  Strictly rejects all 13 traceability counterexamples plus R02 self-attestation/WAIT/MARK bypasses:
    bench_only_substitute, two_cold_starts_stitched, timeout_treated_as_reset,
    old_echo_contaminates_new_gen, late_obligation_crosses_owner_or_gen,
    duplicate_credit_return, reset_bypassing_drain, last_use_receipt_double_return_on_cancel,
    unclosed_terminal_credit, false_wake_on_cancelled_event,
    ctx0_or_ctx1_partial_write_after_cancel, forged_old_echo_accepted,
    separate_simulator_instance_restart.
  """
  if not isinstance(report, dict):
    fail("V4-16 report must be a mapping")
  if expected_mark_pending is not None and (
    type(expected_mark_pending) is not int or expected_mark_pending < 0
  ):
    fail(f"invalid expected_mark_pending {expected_mark_pending!r}")
  exp_mark_pending = 0 if expected_mark_pending is None else expected_mark_pending
  if report.get("timeout_seen") or report.get("verdict") == "INCOMPLETE":
    fail("timeout_treated_as_reset: timeout or INCOMPLETE window cannot pass as reset")
  if not report.get("full_tile_rtl") or not report.get("same_dut_continuous"):
    fail("bench_only_substitute: V4-16 requires full-tile continuous same-DUT RTL evidence")
  instances = report.get("instances")
  if isinstance(instances, bool) or not isinstance(instances, int) or not 1 <= instances <= 4:
    fail(f"invalid V4 instances {instances!r}")
  provider = report.get("provider")
  if provider != f"cu_exec_v4_n{instances}":
    fail(f"bench_only_substitute: expected provider cu_exec_v4_n{instances}, got {provider!r}")

  # 1. Single continuous simulator session & strictly monotonic posedge/C017 sequence window
  sim_ids = report.get("sim_session_ids")
  if not isinstance(sim_ids, dict):
    fail("separate_simulator_instance_restart: missing sim_session_ids")
  g1_sim, rst_sim, g2_sim = sim_ids.get("gen1"), sim_ids.get("reset"), sim_ids.get("gen2")
  if not g1_sim or g1_sim != rst_sim or g1_sim != g2_sim:
    fail("separate_simulator_instance_restart: Gen 1, RESET, and Gen 2 must share one simulator handle")
  if report.get("port_reset_called"):
    fail("two_cold_starts_stitched: port.reset() called between Gen 1 and Gen 2")

  edges = report.get("window_edges")
  if not isinstance(edges, dict):
    fail("missing window_edges")
  g1_s = uint(edges, "gen1_start")
  g1_e = uint(edges, "gen1_end")
  rs_s = uint(edges, "reset_start")
  rs_e = uint(edges, "reset_end")
  g2_s = uint(edges, "gen2_start")
  g2_e = uint(edges, "gen2_end")
  total_edges = uint(edges, "total_posedges")
  if not (0 < g1_s < g1_e <= rs_s < rs_e < g2_s < g2_e <= total_edges):
    fail(
      f"two_cold_starts_stitched: non-monotonic continuous posedge timeline "
      f"({g1_s}, {g1_e}, {rs_s}, {rs_e}, {g2_s}, {g2_e}, total={total_edges})"
    )

  seq_cont = report.get("seq_continuity")
  if not isinstance(seq_cont, dict):
    fail("two_cold_starts_stitched: missing seq_continuity")
  if seq_cont.get("t2g_seq_gap_seen", 1) != 0 or not seq_cont.get("credits_conserved"):
    fail("two_cold_starts_stitched: C017 T2G seq gap or unconserved channel credits")
  if not (
    uint(seq_cont, "gen1_g2t_ctrl_seq_end") < uint(seq_cont, "gen2_g2t_ctrl_seq_start")
    and uint(seq_cont, "gen1_t2g_ctrl_seq_end") < uint(seq_cont, "gen2_t2g_ctrl_seq_start")
  ):
    fail("two_cold_starts_stitched: C017 CTRL message_seq reset or non-monotonic across Gen 1 -> Gen 2")

  # 2. Exact 7-phase RESET sequence & DRAIN non-bypassability
  reset_phases = report.get("reset_phases")
  if not isinstance(reset_phases, list) or len(reset_phases) != len(_WIRE_RESET_PHASES):
    fail("reset_bypassing_drain: incomplete 7-phase RESET sequence")
  prev_ack_edge = rs_s - 1
  drain_seen = False
  drain_ack_edge = rs_s
  resume_seen = False
  expected_run_gen: int | None = None
  for expected_phase, row in zip(_WIRE_RESET_PHASES, reset_phases, strict=True):
    if not isinstance(row, dict) or row.get("phase") != expected_phase:
      fail(f"reset_bypassing_drain: expected phase {expected_phase}, got {row!r}")
    ack_edge = uint(row, "ack_edge")
    if ack_edge <= prev_ack_edge or ack_edge > rs_e:
      fail(f"reset_bypassing_drain: out-of-order phase edge for {expected_phase}")
    prev_ack_edge = ack_edge
    rgen = uint(row, "run_generation")
    if rgen < 1:
      fail(f"reset_bypassing_drain: invalid run_generation={rgen} for {expected_phase}")
    if expected_run_gen is None:
      expected_run_gen = rgen
    elif rgen != expected_run_gen:
      fail(
        f"reset_bypassing_drain: run_generation mismatch {rgen} != {expected_run_gen} on {expected_phase}"
      )
    ev_mask = uint(row, "evidence_mask")
    pending_to_reset = uint(row, "pending_to_reset")
    if expected_phase == "DRAIN":
      if ev_mask != _DRAIN_FULL_MASK:
        fail(f"reset_bypassing_drain: DRAIN evidence_mask must be 0x3f, got {row.get('evidence_mask')!r}")
      if uint(row, "outstanding_at_drain") != 0:
        fail("reset_bypassing_drain: non-zero outstanding work at DRAIN")
      if pending_to_reset != 0:
        fail(f"reset_bypassing_drain: DRAIN must have pending_to_reset=0, got {pending_to_reset}")
      drain_seen = True
      drain_ack_edge = ack_edge
    elif expected_phase == "MARK_EVENTS":
      if ev_mask != 0:
        fail(f"reset_bypassing_drain: MARK_EVENTS must have evidence_mask=0, got {ev_mask:#x}")
      if "expected_pending_to_reset" in row:
        fail("reset_bypassing_drain: self-attested MARK_EVENTS expected_pending_to_reset is forbidden")
      if pending_to_reset != exp_mark_pending:
        fail(
          f"reset_bypassing_drain: MARK_EVENTS pending_to_reset={pending_to_reset} != "
          f"expected {exp_mark_pending}"
        )
    elif expected_phase == "INVALIDATE_RESIDENCY":
      if ev_mask != 0 or pending_to_reset != 0:
        fail(f"INVALIDATE_RESIDENCY unexpected mask/pending: {ev_mask:#x}/{pending_to_reset}")
      rtl_mask = uint(row, "rtl_inv_mask")
      py_mask = uint(row, "py_inv_mask")
      if rtl_mask == 0 or rtl_mask != py_mask:
        fail(f"INVALIDATE_RESIDENCY mask mismatch: rtl={rtl_mask:#x} py={py_mask:#x}")
    else:
      if ev_mask != 0 or pending_to_reset != 0:
        fail(
          f"reset_bypassing_drain: {expected_phase} must have zero mask/pending, "
          f"got {ev_mask:#x}/{pending_to_reset}"
        )
      if expected_phase == "RESUME_DONE":
        resume_seen = True
  if not (drain_seen and resume_seen):
    fail("timeout_treated_as_reset: missing DRAIN or RESUME_DONE acknowledgement")

  # 3. Per-owner terminal/action accounting, conservation, and window isolation
  for gen_name, win_lo, win_hi in (("gen1", g1_s, drain_ack_edge), ("gen2", g2_s, g2_e)):
    owners = report.get(f"{gen_name}_owners")
    if not isinstance(owners, list) or not owners:
      fail(f"missing {gen_name}_owners accounting")
    marked_sum = 0
    has_marked_field = False
    for ow in owners:
      accepted = uint(ow, "accepted")
      completed = uint(ow, "completed")
      cancelled = uint(ow, "confirmed_cancelled")
      outstanding = uint(ow, "outstanding")
      if gen_name == "gen2":
        if accepted == 0 or completed == 0:
          fail("unclosed_terminal_credit: vacuous Gen 2 owner with zero accepted/completed actions")
        if cancelled != 0:
          fail("old_echo_contaminates_new_gen: Gen 2 owner has cancelled/error actions")
      if "marked_reset" in ow:
        has_marked_field = True
        marked = uint(ow, "marked_reset")
        if marked > cancelled:
          fail(f"reset_bypassing_drain: {gen_name} marked_reset={marked} > confirmed_cancelled={cancelled}")
        if gen_name == "gen2" and marked != 0:
          fail("old_echo_contaminates_new_gen: Gen 2 owner has non-zero marked_reset")
        marked_sum += marked
      if ow.get("accept_after_freeze"):
        fail(f"{gen_name}: action accepted after freeze")
      if ow.get("missing_abort_count", 0) != 0:
        fail("reset_bypassing_drain: missing closure task_abort for cancelled Gen 1 owner")
      if ow.get("bad_terminal_state_count", 0) != 0:
        fail("late_obligation_crosses_owner_or_gen: terminal state violates freeze boundary")
      if ow.get("terminal_mismatch_count", 0) != 0:
        fail("late_obligation_crosses_owner_or_gen: cross-stream alloc/terminal/closure mismatch")
      if ow.get("false_wake_count", 0) != 0:
        fail("false_wake_on_cancelled_event: parked WAIT woke ok on cancelled/error event")
      if ow.get("bad_wait_state_count", 0) != 0:
        fail("false_wake_on_cancelled_event: invalid or mismatched WAIT release w6_state")
      if ow.get("missing_wait_count", 0) != 0:
        fail("unclosed_terminal_credit: missing WAIT release for completed or parked transaction")
      if ow.get("cross_owner_or_gen_obligation"):
        fail("late_obligation_crosses_owner_or_gen: obligation crossed owner or generation")
      if outstanding != 0:
        fail(f"unclosed_terminal_credit: {gen_name} owner has outstanding={outstanding}")
      if accepted != completed + cancelled + outstanding:
        fail(
          f"unclosed_terminal_credit: {gen_name} conservation mismatch "
          f"accepted={accepted} != {completed}+{cancelled}+{outstanding}"
        )
      first_e = uint(ow, "first_edge")
      last_e = uint(ow, "last_edge")
      if not (win_lo <= first_e <= last_e <= win_hi):
        fail(
          f"late_obligation_crosses_owner_or_gen: {gen_name} edge "
          f"[{first_e},{last_e}] outside [{win_lo},{win_hi}]"
        )
    if gen_name == "gen1" and (has_marked_field or exp_mark_pending > 0) and marked_sum != exp_mark_pending:
      fail(
        f"reset_bypassing_drain: gen1 marked_reset sum={marked_sum} != "
        f"MARK_EVENTS pending_to_reset={exp_mark_pending}"
      )

  # Monotonic move_key across Gen 1 -> Gen 2 (when both recorded)
  mk = report.get("move_keys")
  if isinstance(mk, dict) and mk.get("gen1_max") is not None and mk.get("gen2_min") is not None:
    if uint(mk, "gen2_min") <= uint(mk, "gen1_max"):
      fail("two_cold_starts_stitched: move_key not strictly monotonic across Gen 1 -> Gen 2")

  # W1 budget conservation & zero double credit return (incl. in-flight MATRIX_LAST_USE)
  w1 = report.get("w1_conservation")
  if not isinstance(w1, dict):
    fail("missing w1_conservation")
  if w1.get("double_return_detected"):
    fail("duplicate_credit_return: duplicate W1 or terminal credit return detected")
  if w1.get("last_use_double_return"):
    fail("last_use_receipt_double_return_on_cancel: in-flight MATRIX_LAST_USE double-returned credits")
  if (
    uint(w1, "used_pairs_end") != 0
    or uint(w1, "used_terminals_end") != 0
    or uint(w1, "reserves") != uint(w1, "releases")
    or uint(w1, "peak_pairs") > instances
    or uint(w1, "peak_terminals") > 2 * instances + 8
  ):
    fail(f"duplicate_credit_return: W1 conservation violated: {w1!r}")

  # 4. Persisted-result immutability (Gen 1 Y sentinels + W6 EV_DONE immutability)
  imm = report.get("immutability")
  if not isinstance(imm, dict):
    fail("missing immutability evidence")
  if not imm.get("gen1_y_sentinel_intact"):
    fail("ctx0_or_ctx1_partial_write_after_cancel: Gen 1 external Y sentinel bytes corrupted")
  if uint(imm, "ev_done_overwritten") != 0:
    fail("ctx0_or_ctx1_partial_write_after_cancel: persisted W6 EV_DONE overwritten across cancel/MARK")

  # 5. Same ctx_slot AND exact same physical Frame bank range + cold Gen 2 E+1 install
  reuse = report.get("slot_reuse")
  if not isinstance(reuse, list) or not reuse:
    fail("missing slot_reuse placement records")
  reused_count = 0
  for pair in reuse:
    if pair.get("gen1_ctx_slot") != pair.get("gen2_ctx_slot"):
      fail(f"slot reuse mismatch: {pair!r}")
    reused_from_g1 = bool(pair.get("reused_from_gen1", True))
    if reused_from_g1:
      reused_count += 1
      if uint(pair, "gen2_ctx_generation") <= uint(pair, "gen1_ctx_generation"):
        fail("ctx_generation did not advance on same-slot reuse")
      if uint(pair, "gen2_frame_generation") <= uint(pair, "gen1_frame_generation"):
        fail("frame_generation did not advance on same-slot reuse")
      if pair.get("gen1_bank_base") != pair.get("gen2_bank_base") or pair.get(
        "gen1_bank_bytes"
      ) != pair.get("gen2_bank_bytes"):
        fail(f"physical Frame bank range changed across same-slot reuse: {pair!r}")
    else:
      if uint(pair, "gen2_frame_generation") < 1:
        fail("newly installed Gen 2 context missing valid frame_generation")
    if not pair.get("gen2_bank_bytes") or not any(int(b) > 0 for b in pair["gen2_bank_bytes"]):
      fail("missing non-zero RTL physical Frame bank_bytes")
    if pair.get("invalidated_in_reset"):
      if uint(pair, "gen2_program_epoch") != uint(pair, "gen1_program_epoch") + 1:
        fail(f"invalidated slot did not advance program_epoch by +1: {pair!r}")
      if not pair.get("gen2_cold_install_verified"):
        fail("missing cold PROGRAM_INSTALL(E+1) -> PROGRAM_READY(E+1) verification")
    else:
      if uint(pair, "gen2_program_epoch") != uint(pair, "gen1_program_epoch"):
        fail(f"uninstalled slot unexpectedly advanced program_epoch: {pair!r}")
  if reused_count < 1:
    fail("slot_reuse must include at least one Gen 1 -> Gen 2 same-slot reuse record")

  # 6. Live-Gen-2 late old-gen echo replay & rejection (strictly post-RESUME_DONE, pre-Gen2-end)
  echoes = report.get("late_echoes")
  if not isinstance(echoes, dict):
    fail("forged_old_echo_accepted: missing late_echoes evidence")
  inj_edge = uint(echoes, "inject_edge")
  if not (rs_e < inj_edge and g2_s <= inj_edge < g2_e):
    fail(
      f"reset_bypassing_drain: late echo inject_edge={inj_edge} must lie strictly after "
      f"RESUME_DONE ({rs_e}) and within live Gen 2 [{g2_s}, {g2_e})"
    )
  if echoes.get("any_echo_accepted"):
    fail("forged_old_echo_accepted: settled old-gen echo was accepted by Gen 2")
  for counter_key in (
    "stale_cancels_delta",
    "stale_retires_delta",
    "reset_req_rejects_delta",
    "wire_ev_refused_delta",
    "stale_mem_rsps_delta",
    "group_last_use_rejected_delta",
    "group_reset_ack_rejected_delta",
  ):
    if uint(echoes, counter_key) < 1:
      fail(f"forged_old_echo_accepted: expected {counter_key} >= 1, got {echoes.get(counter_key)!r}")
  if not echoes.get("stale_bind_rejected"):
    fail("forged_old_echo_accepted: stale epoch-E TASK_BIND was not rejected")
  if "replayed_mem_rsp_header" in echoes:
    rmr = echoes.get("replayed_mem_rsp_header")
    if not isinstance(rmr, dict):
      fail(f"forged_old_echo_accepted: invalid settled Gen-1 replayed_mem_rsp_header: {rmr!r}")
    for rk in ("edge", "txn_id", "slice_id", "binding_generation", "visibility", "status"):
      if rk not in rmr:
        fail(f"forged_old_echo_accepted: missing {rk} in replayed_mem_rsp_header: {rmr!r}")
      uint(rmr, rk)
    if (
      int(rmr["txn_id"]) == 0x7FFFEE01
      or int(rmr["binding_generation"]) < 1
      or not (g1_s <= int(rmr["edge"]) < rs_s)
    ):
      fail(f"forged_old_echo_accepted: invalid settled Gen-1 replayed_mem_rsp_header: {rmr!r}")
  if "hardware_rejections" in echoes and "python_group_rejections" in echoes:
    hw_r = echoes["hardware_rejections"]
    py_r = echoes["python_group_rejections"]
    if not isinstance(hw_r, dict) or not isinstance(py_r, dict):
      fail("forged_old_echo_accepted: malformed hardware/python_group rejection split")
    for k in (
      "stale_cancels_delta",
      "stale_retires_delta",
      "reset_req_rejects_delta",
      "wire_ev_refused_delta",
      "stale_mem_rsps_delta",
    ):
      if uint(hw_r, k) != uint(echoes, k):
        fail(f"forged_old_echo_accepted: hardware_rejections[{k}] mismatch")
    for k in (
      "group_last_use_stale_delta",
      "group_last_use_gen_mismatch_rejected_delta",
      "group_reset_ack_rejected_delta",
    ):
      if uint(py_r, k) != uint(echoes, k):
        fail(f"forged_old_echo_accepted: python_group_rejections[{k}] mismatch")

  # 7. Gen 2 clean bitwise-exact completion & paired observation non-interference
  g2_res = report.get("gen2_result")
  if not isinstance(g2_res, dict) or not g2_res.get("bitwise_exact"):
    fail("old_echo_contaminates_new_gen: Gen 2 output is not bitwise-exact")
  if g2_res.get("faults") or g2_res.get("proto_err") or g2_res.get("fatal_code"):
    fail(f"old_echo_contaminates_new_gen: unexpected Gen 2 fault/error: {g2_res!r}")
  if report.get("paired_normal_passive_checked") and not report.get("paired_normal_passive_equal"):
    fail("observation perturbation: normal and passive continuous transcripts diverged")

  anchors = report.get("cancel_reuse_anchors")
  if not isinstance(anchors, dict) or any(k not in anchors for k in _REQUIRED_ANCHORS):
    fail("missing required CANCEL_REUSE bookmark anchors")

  return {
    "verdict": "PASS",
    "instances": instances,
    "provider": provider,
    "reused_slots": reused_count,
    "total_gen2_slots": len(reuse),
    "reset_phases": len(reset_phases),
    "echo_drops": {
      k: int(echoes[k])
      for k in (
        "stale_cancels_delta",
        "stale_retires_delta",
        "reset_req_rejects_delta",
        "wire_ev_refused_delta",
        "stale_mem_rsps_delta",
        "group_last_use_rejected_delta",
        "group_reset_ack_rejected_delta",
      )
    },
  }
