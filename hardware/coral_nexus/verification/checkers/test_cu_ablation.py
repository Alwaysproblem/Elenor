"""Fixed-N and N1 control runner: cu_validation_cases.py workloads --suite ablation."""

from __future__ import annotations

import sys

import pytest

from hardware.coral_nexus.verification.checkers.cu_ablation_activity import _crossings
from hardware.coral_nexus.verification.checkers.cu_ablation_b import _consumer_floor
from hardware.coral_nexus.verification.checkers.cu_ablation_check import (
  ABLATION_CELLS,
  _charges,
  _delta,
  _partition,
  _verify_crossings,
  ablation_rows,
  grade_ablation_suite,
)
from hardware.coral_nexus.verification.checkers.cu_ablation_operands import _half
from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError
from hardware.coral_nexus.verification.checkers.cu_workloads_check import enforce_facts_only


def main(argv: list[str] | None = None) -> int:
  from hardware.coral_nexus.scripts.lib import cu_validation_cases

  return cu_validation_cases.main(
    ["workloads", *(sys.argv[1:] if argv is None else argv), "--suite", "ablation"]
  )


def test_governance_disallows_self_approval_and_partial_denominator() -> None:
  with pytest.raises(CaptureError, match="CU_THRESHOLD_INVENTED"):
    enforce_facts_only(threshold_evaluated=True)
  with pytest.raises(CaptureError, match="CU_DESIGN_AS_MEASURED"):
    enforce_facts_only(design_only=True)
  with pytest.raises(CaptureError, match="incomplete ablation suite"):
    grade_ablation_suite((), {name: {"verdict": "PASS"} for name in ABLATION_CELLS})


def test_masks_and_warm_controls_are_not_the_three_full_fused_blocks() -> None:
  rows = ablation_rows("warm")
  masked = [w for w in rows if w.variant == "C"]
  assert tuple(w.name for w in masked) == ABLATION_CELLS
  for row in masked:
    primer, sample = row.waves
    assert primer.warmup and sample.dependencies == (primer.wave_id,)
    assert row.measured == (sample,) and sample.case == primer.case == masked[0].measured[0].case
    assert sample.case.useful_macs == 16 * (30 * 16 * 3 + 2 * (16 + 12 + 8))
    assert len(set(sample.case.per_block_y)) == 3 and (sample.case.vme_flags, sample.case.rvv_flags) == (
      20,
      1,
    )
  serial, buffered = rows[-2:]
  assert serial.programs != buffered.programs and serial.waves == buffered.waves
  assert sum(w.case.useful_macs for w in buffered.measured) == 16 * 16 * 256 * 16
  assert len({y for w in serial.measured for y in w.case.per_block_y}) == 16
  assert all(w.ctx == 0 and w.slot == "A" for w in serial.waves)


def _points(*edges: int) -> list[dict]:
  return [{"edge": e, "line": (e - 1) * 3 + 2, "row_index": (e - 1) * 3} for e in edges]


def _observed(**groups: list[dict]) -> dict:
  return {
    k: {name: refs for name, refs in groups.items() if "_".join(w[0] for w in name.split("_")) == k}
    for k in ("L_M", "M_D", "L_D", "L_M_D")
  }


@pytest.mark.parametrize(
  ("cell", "missing"),
  [
    ("operand_double_only", "missing L"),
    ("am_double_only", "missing M"),
    ("both_double", "missing triple"),
  ],
)
def test_zero_counters_do_not_establish_an_active_control(cell: str, missing: str) -> None:
  with pytest.raises(CaptureError, match=missing):
    _verify_crossings(cell, {"witnesses": {}, "cross_block_counts": _crossings("serial", _observed())})


def test_handoff_directions_and_the_third_block_are_required() -> None:
  lm = {"L1_M0": _points(9), "L2_M1": _points(10)}
  md = {"M1_D0": _points(10), "M2_D1": _points(11)}
  for cell, wrong in (
    ("serial", {"L1_D0": _points(10)}),
    ("operand_double_only", md),
    ("am_double_only", lm),
    ("both_double", {"L1_M2": _points(10)}),
  ):
    with pytest.raises(CaptureError, match="forbidden"):
      _crossings(cell, _observed(**wrong))
  assert _crossings("operand_double_only", _observed(**lm))["total_cross_L_M"] == 2
  assert _crossings("am_double_only", _observed(**md, L1_D0=_points(12)))["total_cross_M_D"] == 2
  with pytest.raises(CaptureError, match="missing triple"):
    _crossings("both_double", _observed(L2_M1=_points(10), M1_D0=_points(11)))


def test_same_edge_cannot_borrow_another_instance_or_priming_line() -> None:
  names = {name: _points(10) for name in ("L2_M1", "M1_D0", "L2_D0", "L2_M1_D0")}
  row = {
    "admission_edge": 8,
    "final_l2_ack_edge": 15,
    "witnesses": names,
    "cross_block_counts": _crossings("both_double", _observed(**names)),
  }
  _verify_crossings("both_double", row)
  ref = names["M1_D0"][0]
  ref.update(row_index=28, line=30)
  with pytest.raises(CaptureError, match="inconsistent"):
    _verify_crossings("both_double", row)
  names["M1_D0"] = _points(7)
  with pytest.raises(CaptureError, match="edge or line"):
    _verify_crossings("both_double", row)


def test_unparked_wait_can_retire_with_next_submit_but_w6_cannot() -> None:
  # Early prefetch already published while C0 was computing. Serial
  # prefetch instead parks the WAIT until after architectural retirement.
  assert _consumer_floor(published=12, wait_retired=18) == 18
  assert _consumer_floor(published=18, wait_retired=12) == 19
  assert _consumer_floor(published=18, wait_retired=18) == 19


def test_retries_charge_only_after_plan_and_include_compensated_holds() -> None:
  traffic = [
    ("TASK_PLAN", 4),
    ("TASK_PLAN", 7),
    ("TASK_COMMIT", 7),
    ("TICKET_ROLLBACK", 7),
    ("TASK_PLAN", 9),
    ("TASK_COMMIT", 9),
    ("TASK_COMMIT_FINAL", 9),
  ]
  msgs = [{"type": name, "fields": {"txn_id": txn}} for name, txn in traffic]
  assert _charges({"messages": msgs}) == {7: 1, 9: 2}
  with pytest.raises(CaptureError, match="charged the same transaction twice"):
    _charges({"messages": [*msgs, msgs[2]]})


def test_exact_three_phase_boundaries_and_whole_task_regression() -> None:
  row: dict = {
    "admission_edge": 100,
    "final_l2_ack_edge": 120,
    "task_window_edges": 21,
    "enqueue_through_ack": 30,
    "block_edge_spans": {"0": {"L": [105, 107]}, "2": {"D": [110, 114]}},
    "partition": {
      "admission_edge": 100,
      "first_l_edge": 105,
      "last_d_edge": 114,
      "ack_edge": 120,
      "prefix_edges": 5,
      "stage_edges": 10,
      "suffix_edges": 6,
      "total_edges": 21,
    },
  }
  assert sum(_partition("serial", row).values()) == 21
  delta = _delta(row, {"task_window_edges": 20, "enqueue_through_ack": 29})
  assert delta["regression"] and delta["throughput_gain"] == [-1, 21] and delta["delta_task_edges"] == 1
  row["partition"].update(prefix_edges=4, suffix_edges=7)
  with pytest.raises(CaptureError, match="double-counted"):
    _partition("serial", row)


def test_overwrite_on_old_last_response_is_not_safe() -> None:
  with pytest.raises(CaptureError, match="half overwritten"):
    _half({"accepted": 30}, [], 0, {"last_response": 30})


if __name__ == "__main__":
  raise SystemExit(main())
