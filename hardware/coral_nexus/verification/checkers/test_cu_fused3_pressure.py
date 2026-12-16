"""Directed original-C pressure traces, after the pair's instruction and owner joins."""

from __future__ import annotations

import pytest

from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError
from hardware.coral_nexus.verification.checkers.cu_fused3_pressure import (
  _REASONS,
  _scheduler,
  _service,
  _vectors,
  _Window,
)


def _edge(
  edge: int,
  depth: int = 0,
  *,
  push: int = 0,
  issue: int = 0,
  transfer: int = 0,
  grant: int = 0,
  full: int = 0,
  types: tuple[int, int] = (2, 2),
  ready: tuple[int, int] = (15, 15),
) -> dict:
  return {
    "edge": edge,
    "o": push,
    "g": sum((3 | ((push >> lane & 1) << 2)) << (3 * lane) for lane in range(3)),
    "e": int(depth <= 1),
    "v": (1 << min(2, depth)) - 1,
    "t": types,
    "r": ready,
    "p": (1 << issue.bit_count()) - 1,
    "q": issue,
    "u": sum(((transfer >> k & 1) | (0 if full >> k & 1 else 2)) << (2 * k) for k in range(2)),
    "a": grant,
  }


def _pair(
  seq: int, unit: int, issued: int, returned: int, *, gen: int = 0, kind: int = 2, idx: int = 0
) -> list[dict]:
  return [
    {
      "event": event,
      "edge": edge,
      "unit": unit,
      "ctx_slot": 0,
      "ctx_generation": gen,
      "op_seq": seq,
      "rob_entry": 2 * seq + idx,
      "uop_idx": idx,
      "uop_type": kind,
    }
    for event, edge in (("issue", issued), ("return", returned))
  ]


def test_no_skipping_a_stalled_head_or_credit_for_an_unissued_exchange() -> None:
  rows = [
    _edge(1, push=3),
    _edge(2, 2, types=(2, 4), ready=(4, 4)),  # Second ready, but not the head.
    _edge(3, 2, types=(2, 4), ready=(6, 2), issue=1),  # Unit 1 could take the head instead.
    _edge(4, 1, types=(4, 2), ready=(2, 4), issue=2, transfer=1),
    _edge(5, transfer=2, grant=1),
    _edge(6, grant=2),
  ]
  uops = _pair(0, 0, 3, 4) + _pair(1, 1, 4, 5, kind=4)
  retired = {(0, 0): 5, (0, 1): 6}
  w = _Window(1, 6, 6, 0)
  facts = _service(rows, uops, retired, w)
  assert facts["head_wait_edges"] == facts["ready_shortage_edges"] == 1
  assert facts["mapping_loss_edges"] == 1
  assert facts["best_prefix_histogram"] == [4, 1, 1]
  assert facts["push_to_issue_histogram"] == {"2": 1, "3": 1}
  assert facts["unit_issues"] == [1, 1] and facts["dual_issue_edges"] == 0
  rows[1]["p"], rows[1]["q"] = 2, 1
  with pytest.raises(CaptureError, match="no-skip"):
    _service(rows, uops, retired, w)


def test_backlog_streak_uses_old_queue_not_same_edge_push_or_sum_of_bursts() -> None:
  rows = [
    _edge(1, push=7),
    _edge(2, 3, push=3, issue=3),
    _edge(3, 3, issue=3, transfer=3),
    _edge(4, 1, issue=1, transfer=3, grant=3),
    _edge(5, transfer=1, grant=3),
    _edge(6, grant=1),
    _edge(7, push=7),
    _edge(8, 3, issue=3),
    _edge(9, 1, issue=1, transfer=3),
    _edge(10, transfer=1, grant=3),
    _edge(11, grant=1),
  ]
  uops = []
  for seq, (edge, unit) in enumerate(((2, 0), (2, 1), (3, 0), (3, 1), (4, 0), (8, 0), (8, 1), (9, 0))):
    uops.extend(_pair(seq, unit, edge, edge + 1))
  facts = _service(rows, uops, {(0, i): 11 for i in range(8)}, _Window(1, 11, 11, 0))
  assert facts["rs_peak"] == 3 and facts["backlog_gt2_edges"] == 3
  assert facts["longest_backlog_gt2"] == 2 and facts["three_push_edges"] == 2
  assert facts["longest_double_issue"] == 2 and facts["dual_issue_edges"] == 3
  assert facts["falu_uops"] == 8 and facts["same_parent_dual_edges"] == 0


def test_old_fifo_head_wait_is_union_not_ready_low_or_two_unit_sum() -> None:
  rows = [
    _edge(1, push=3),
    _edge(2, 2, push=3, issue=3),
    _edge(3, 2, issue=3, transfer=3),
    _edge(4, transfer=3),  # Two FIFO heads waiting, both units still ready.
    _edge(5, full=3, grant=3),  # No full push, even on an actual grant.
    _edge(6, grant=3),
  ]
  uops = []
  for seq in range(2):
    for unit in range(2):
      uops.extend(_pair(seq, unit, seq + 2, seq + 3, idx=unit))
  retired = {(0, 0): 5, (0, 1): 6}
  w = _Window(1, 6, 6, 0)
  facts = _service(rows, uops, retired, w)
  assert facts["fifo_peak"] == facts["unit_delayed_grants"] == [2, 2]
  assert facts["unit_result_ready_low_edges"] == facts["unit_fifo_wait_edges"] == [1, 1]
  assert facts["unit_result_ready_low_inflight_edges"] == [0, 0]
  assert facts["return_wait_edges"] == 1 and facts["same_parent_dual_edges"] == 2
  assert facts["unit_grants"] == [2, 2]
  with pytest.raises(CaptureError, match="grant after retirement"):
    _service(rows, uops, {**retired, (0, 0): 4}, w)
  rows[2]["a"] = 1
  with pytest.raises(CaptureError, match="older FIFO head"):
    _service(rows, uops, retired, w)


def test_priming_and_post_ack_do_not_extend_service_or_hide_live_work() -> None:
  rows = [
    _edge(1, push=3),
    _edge(2, 2, issue=3),
    _edge(3, transfer=3),
    _edge(4, grant=3),
    _edge(5, push=1),
    _edge(6, 1, issue=1),
    _edge(7, transfer=1),
    _edge(8, grant=1),
    _edge(9),
  ]
  rows[4]["o"] = 7  # Lane 0 pushes, two offered lanes wait on ROB.
  rows[4]["g"] = 0b010_010_111
  uops = _pair(0, 0, 2, 3) + _pair(0, 1, 2, 3, idx=1) + _pair(0, 0, 6, 7, gen=1)
  retired = {(0, 0): 4, (1, 0): 8}
  facts = _service(rows, uops, retired, _Window(5, 8, 9, 1))
  assert facts["unit_issues"] == facts["unit_grants"] == [1, 0]
  assert facts["rob_wait_edges"] == facts["dispatch_stall_edges"] == 1
  assert facts["rs_depth_histogram"][:3] == [3, 1, 0]
  with pytest.raises(CaptureError, match="undrained"):
    _service(rows, uops, retired, _Window(5, 7, 9, 1))


def test_scheduler_wait_intersection_requires_real_dependent_handshakes() -> None:
  load = (5 << 12) | (7 << 7) | 0x03  # lhu x7,0(x0)
  shift = (16 << 20) | (7 << 15) | (1 << 12) | (7 << 7) | 0x13
  rows: list[tuple[dict, dict]] = []
  waits = {f"stall_{name}": 0 for name in _REASONS[1:]}
  for edge, reason in enumerate((5, 7, 0, 5, 5, 0, 5), 1):
    lane = {"valid": 1, "ready": int(edge in (3, 6)), "op_seq": int(edge > 3)}
    lane["inst"] = shift if edge > 3 else load
    sample = {**waits, "wait_reason": reason}
    dense = {"edge": edge, "issue_ctx": 0, "counters": {"ctx": [sample, {}]}, "lanes": [lane]}
    rows.append((dense, {}))
    if edge >= 2 and reason:
      waits[f"stall_{_REASONS[reason]}"] += 1
  facts = _scheduler(rows, _Window(2, 6, 7, 1))
  assert facts["wait_reason"]["operand"] == 2 and facts["wait_reason"]["engine_queue"] == 1
  assert facts["lhu_to_shift_operand_edges"] == 2  # Edges 4 and 5, between the two acceptances.
  assert facts["instructions"] == 2
  rows[5][0]["counters"]["ctx"][0]["wait_reason"] = 5
  with pytest.raises(CaptureError, match="scheduler wait on an accepted issue"):
    _scheduler(rows, _Window(2, 6, 7, 1))
  rows[5][0]["counters"]["ctx"][0]["wait_reason"] = 0
  rows[5][0]["lanes"][0]["inst"] ^= 1 << 15
  with pytest.raises(CaptureError, match="disconnected scalar"):
    _scheduler(rows, _Window(2, 6, 7, 1))


def test_w4_intervals_are_half_open_and_generation_exact() -> None:
  rows: list[dict] = []
  for edge, seq, stage in (
    (1, 1, "request"),
    (3, 1, "response"),
    (5, 1, "request"),
    (6, 2, "request"),
    (7, 1, "held"),
    (8, 1, "response"),
    (10, 2, "response"),
  ):
    beat = {
      "stage": stage,
      "ctx_slot": 0,
      "ctx_generation": int(edge >= 5),
      "op_seq": seq,
      "subop": 0,
      "address": seq * 32,
      "length": 32,
      "write": 0,
      "matched": 1,
      "status": 0,
    }
    rows.append({"edge": edge, "instance": 0, "vector": beat})
  w = _Window(4, 10, 11, 1)
  facts = _vectors(rows, w)
  assert facts["vector_inflight_edges"] == 5 and facts["vector_peak"] == 2
  rows[-1]["vector"]["ctx_generation"] = 0
  with pytest.raises(CaptureError, match="foreign"):
    _vectors(rows, w)
