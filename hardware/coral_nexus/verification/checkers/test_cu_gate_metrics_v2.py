"""Analytical edge counts only. No evidence, approval fixtures or candidate thresholds."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator
from dataclasses import replace
from fractions import Fraction
from typing import Any

import pytest

from hardware.coral_nexus.verification.checkers import cu_gate_metrics_v2 as metrics
from hardware.coral_nexus.verification.contracts import cu_perf_observation_v2 as obs
from hardware.coral_nexus.verification.contracts.cu_perf_observation_v1 import ObservationError

_GAIN = "minimum_throughput_gain"
_FLOOR = "minimum_effective_mac_utilization"
_TAIL = "maximum_short_tail_regression"
_DENSE = "dense_steady/C_same_task_pair"
_PURE = "rvv_steady/D_single"
_FUSED = "fused/D_fused"


def _analytical_rows() -> Iterator[tuple[str, int, int, int]]:
  """Independent roster: ID, useful work, duration, aggregate physical peak (0 if unmeasured)."""
  yield "dense_steady/B_serial", 1048576, 49152, 128
  yield _DENSE, 1048576, 32768, 384
  for order in ("grouped", "interleaved"):
    yield f"dense_steady/B_dual_{order}", 1048576, 49152, 128
    yield f"dense_steady/pool_control_dual_{order}", 1048576, 65536, 256
    yield f"dense_steady/C_dual_{order}", 1048576, 32768, 384
  for kind, waves in (("single", 1), ("batch", 2)):
    yield f"short_tail/A_{kind}", waves * 660, waves * 44, 0
    yield f"short_tail/B_{kind}", waves * 660, waves * 55, 48
    yield f"short_tail/C_{kind}", waves * 660, waves * 55, 144
  yield "fused/A_nonfused", 768, 600, 0
  yield "fused/B_fused", 768, 680, 128
  yield "fused/C_fused", 768, 768, 384
  yield _FUSED, 768, 512, 384
  for v, peak, durations in (
    ("A", 0, (125, 150, 300)),
    ("B", 128, (125, 150, 300)),
    ("pool_control", 256, (600, 700, 1400)),
    ("C", 384, (200, 240, 500)),
    ("D", 384, (210, 250, 480)),
  ):
    yield f"dual_contention/{v}_ctx0", 8192, durations[0], peak
    yield f"dual_contention/{v}_ctx1", 8192, durations[1], peak
    yield f"dual_contention/{v}_dual", 16384, durations[2], peak
  for kind, elements in (("single", 4096), ("dual", 8192)):
    yield f"rvv_steady/C_{kind}", elements, 768, 0
    yield f"rvv_steady/D_{kind}", elements, 512, 0
  for i, cell in enumerate(("serial", "operand_double_only", "am_double_only", "both_double")):
    yield f"ablation/{cell}", 24192, 1000 + i, 384
  yield "ablation/B_serial", 1048576, 131072, 128
  yield "ablation/B_buffered", 1048576, 131074, 128


def _batch(number: int = 1) -> dict[str, Any]:
  # All three artificial comparison boundaries are attained exactly. The slower pool, masked
  # ablations and split B schedules are intentionally below the C/D utilization floor.
  batch, registration = f"{number:032x}", "c" * 64
  rows = {}
  samples: list[obs.Sample] = []
  utilization = {}
  for name, amount, edges, peak in _analytical_rows():
    suite = name.partition("/")[0]
    controls = hashlib.sha256(f"{suite}:{amount}".encode()).hexdigest()
    rows[name] = obs.ComparisonRow(controls, amount)
    for temp in ("cold", "warm"):
      for rep in (1, 2, 3):
        n = number * 1000 + 2 * len(samples)
        samples.append(
          obs.Sample(
            batch,
            registration,
            name,
            temp,
            rep,
            f"{n:032x}",
            f"{n + 1:032x}",
            rows[name],
            edges,
            edges,
            "PASS",
          )
        )
        if peak:
          facts = {"task": (24576 if suite == "fused" else amount, edges, peak)}
          if amount == 1048576:
            facts["steady"] = (524288, edges // 2, peak)
          utilization[name, temp, rep] = facts
  return {
    "batch": batch,
    "registration_sha256": registration,
    "rows": rows,
    "samples": samples,
    "thresholds": {_GAIN: Fraction(1, 2), _FLOOR: Fraction(1, 12), _TAIL: Fraction(1, 4)},
    "utilization": utilization,
    "functional": "PASS",
  }


def _durations(
  data: dict[str, Any], row: str, temp: str, edges: tuple[int, int, int], queue: int = 0
) -> None:
  for i, sample in enumerate(data["samples"]):
    if sample.row != row or sample.temperature != temp:
      continue
    duration = edges[sample.repetition - 1]
    data["samples"][i] = replace(sample, edges=duration, enqueue_through_ack=duration + queue)
    facts = data["utilization"].get((row, temp, sample.repetition))
    if facts is not None:
      amount, _, peak = facts["task"]
      facts["task"] = (amount, duration, peak)


def _failed(result: dict) -> list[tuple[str, str, str, str]]:
  return [
    (r["row"], r["temperature"], r["window"], r["metric"])
    for r in result["rules"]
    if r["verdict"] == "FAIL"
  ]


def _reject(data: dict, code: str, reason: str) -> None:
  with pytest.raises(ObservationError, match=reason) as caught:
    metrics.judge(**data)
  assert caught.value.code == code


def test_complete_equalities_retain_absolute_losses_and_correct_denominators() -> None:
  data = _batch()
  data["samples"] = reversed(data["samples"])
  result = metrics.judge(**data)
  assert result["e3"] == result["verdict"] == "PASS"
  assert json.loads(json.dumps(result)) == result
  assert len(result["rows"]) == 43
  assert sum(len(c["samples"]) for r in result["rows"].values() for c in r.values()) == 258
  dense = result["rows"][_DENSE]["warm"]
  assert dense["throughput"] == [32, 1]
  assert dense["utilization"]["task"]["effective_mac_utilization"] == [1, 12]
  assert dense["utilization"]["steady"]["blocks_per_edge"] == [1, 2048]
  faster = next(r for r in result["comparisons"] if r["candidate"] == _DENSE)
  assert faster["throughput_gain"] == [1, 2]
  assert faster["task_utilization_loss"] == [1, 12]
  assert set(faster["losses"]) == {"task_utilization_loss", "steady_utilization_loss"}
  assert result["rows"]["fused/A_nonfused"]["cold"]["utilization"]["status"] == "N/A"
  assert "utilization" not in result["rows"][_PURE]["cold"]
  fused = result["rows"][_FUSED]["warm"]
  assert fused["throughput"] == [3, 2]
  assert fused["utilization"]["task"]["effective_mac_utilization"] == [1, 8]
  assert result["contention"]["C"]["warm"]["dual_over_sum_of_own_solos"] == [25, 22]
  assert result["contention"]["D"]["cold"] == {
    "solo_edges": [210, 250],
    "dual_edges": 480,
    "dual_throughput": [512, 15],
    "dual_over_sum_of_own_solos": [24, 23],
  }
  losses = {(r["baseline"], r["candidate"]) for r in result["regressions"]}
  assert {
    ("fused/A_nonfused", "fused/B_fused"),
    ("fused/B_fused", "fused/C_fused"),
    ("ablation/B_serial", "ablation/B_buffered"),
    ("ablation/serial", "ablation/both_double"),
    ("short_tail/A_single", "short_tail/B_single"),
  } <= losses


def test_only_unsplit_serial_B_is_the_dense_gain_baseline() -> None:
  comparisons = metrics.baseline_rules()["comparisons"]
  gains = {(r["baseline"], r["candidate"]) for r in comparisons if r["primary"] == _GAIN}
  assert gains == {
    ("dense_steady/B_serial", "dense_steady/C_same_task_pair"),
    ("fused/C_fused", "fused/D_fused"),
    ("rvv_steady/C_single", "rvv_steady/D_single"),
    ("rvv_steady/C_dual", "rvv_steady/D_dual"),
  }
  split = [r for r in comparisons if r["candidate"] == "ablation/B_buffered"]
  assert [(r["baseline"], r["primary"], r["enqueue_through_ack"]) for r in split] == [
    ("ablation/B_serial", "report_only", "report_only")
  ]
  data = _batch()
  # The matched dual controls and split B would all clear the gain, but unsplit B does not.
  _durations(data, "dense_steady/B_serial", "cold", (49151,) * 3)
  result = metrics.judge(**data)
  assert _failed(result) == [(_DENSE, "cold", "task", "throughput_gain")]


@pytest.mark.parametrize("field", [_GAIN, _FLOOR, _TAIL])
@pytest.mark.parametrize("step", [-1, 0, 1])
def test_bound_both_sides_without_float_rounding(field: str, step: int) -> None:
  data = _batch()
  data["thresholds"][field] += Fraction(step, 1 << 108)
  result = metrics.judge(**data)
  fails = step < 0 if field == _TAIL else step > 0
  assert result["e3"] == ("FAIL" if fails else "PASS")
  assert bool(_failed(result)) is fails
  if fails:
    expected = {_GAIN: "throughput_gain", _FLOOR: "effective_mac_utilization", _TAIL: "latency_regression"}
    assert {metric for _, _, _, metric in _failed(result)} == {expected[field]}


@pytest.mark.parametrize("row", [_PURE, "rvv_steady/D_dual", _FUSED, _DENSE])
@pytest.mark.parametrize("delta", [-1, 0, 1])
def test_gain_cannot_be_only_a_queue_shift(row: str, delta: int) -> None:
  data = _batch()
  duration = 32768 if row == _DENSE else 512
  _durations(data, row, "warm", (duration,) * 3, duration // 2 + delta)
  result = metrics.judge(**data)
  assert result["e3"] == ("PASS" if delta < 0 else "FAIL")
  expected = [(row, "warm", "enqueue_through_ack", "latency_regression")] if delta >= 0 else []
  assert _failed(result) == expected
  assert any(r["candidate"] == row and "queue_edges" in r["losses"] for r in result["regressions"])


def test_median_then_ratio_not_median_ratio_or_best_trial_or_pooled_temperatures() -> None:
  data = _batch()
  _durations(data, "rvv_steady/C_single", "cold", (600, 750, 1000))
  _durations(data, _PURE, "cold", (400, 600, 550))
  _durations(data, _PURE, "warm", (100, 50, 20))
  result = metrics.judge(**data)
  # The median paired gain would be 1/2, but the authenticated cold medians give 750/550 - 1.
  assert _failed(result) == [(_PURE, "cold", "task", "throughput_gain")]
  assert result["e3"] == "FAIL"
  cold = result["rows"][_PURE]["cold"]
  assert [t["edges"] for t in cold["samples"]] == [400, 600, 550]
  assert cold["median_edges"] == 550
  assert any(r["value"] == [4, 11] and r["verdict"] == "FAIL" for r in result["rules"])


def test_steady_is_a_separate_floor_not_a_replacement_for_task_gain() -> None:
  data = _batch()
  for i in (1, 2, 3):
    data["utilization"][_DENSE, "warm", i]["steady"] = (524288, 16385, 384)
    data["utilization"][_DENSE, "cold", i]["steady"] = (524288, 8192, 384)
  _durations(data, _DENSE, "cold", (32769,) * 3)
  result = metrics.judge(**data)
  assert result["e3"] == "FAIL"
  assert set(_failed(result)) == {
    (_DENSE, "warm", "steady", "effective_mac_utilization"),
    (_DENSE, "cold", "task", "effective_mac_utilization"),
    (_DENSE, "cold", "task", "throughput_gain"),
  }


@pytest.mark.parametrize("row", [f"short_tail/{v}_{w}" for v in ("B", "C") for w in ("single", "batch")])
def test_short_guard_also_catches_excluded_queue(row: str) -> None:
  data = _batch()
  _durations(data, row, "warm", (55 if row.endswith("single") else 110,) * 3, 1)
  result = metrics.judge(**data)
  assert _failed(result) == [(row, "warm", "enqueue_through_ack", "latency_regression")]


@pytest.mark.parametrize("value", [True, 1, 0.5, "1/2", [1, 2], None, Fraction(0), Fraction(-1)])
def test_positive_typed_thresholds_only(value: object) -> None:
  data = _batch()
  data["thresholds"][_GAIN] = value
  _reject(data, "input_error", "typed v2 thresholds")


@pytest.mark.parametrize("change", ["extra", "missing", "over_peak"])
def test_no_threshold_scope_substitution(change: str) -> None:
  data = _batch()
  if change == "extra":
    data["thresholds"]["stage_gain"] = Fraction(1, 2)
  elif change == "missing":
    del data["thresholds"][_TAIL]
  else:
    data["thresholds"][_FLOOR] = Fraction(2)
  _reject(data, "input_error", "typed v2 thresholds")


def test_reduced_self_consistent_roster_and_unknown_variant_are_not_a_new_floor() -> None:
  data = _batch()
  missing = "dual_contention/pool_control_ctx1"
  del data["rows"][missing]
  data["samples"] = [s for s in data["samples"] if s.row != missing]
  data["utilization"] = {k: v for k, v in data["utilization"].items() if k[0] != missing}
  _reject(data, "INCOMPLETE", "missing required rows")
  data["rows"]["dual_contention/N4_ctx1"] = data["rows"]["dual_contention/C_ctx1"]
  _reject(data, "input_error", "unexpected performance row")


def test_even_consistent_sample_and_signed_row_cannot_change_work_or_matching_controls() -> None:
  for row, field, reason in (
    (_PURE, {"work": 8192}, "wrong work"),
    (_FUSED, {"controls_sha256": "f" * 64}, "unmatched comparison"),
  ):
    data = _batch()
    data["rows"][row] = replace(data["rows"][row], **field)
    data["samples"] = [
      replace(s, observed=data["rows"][row]) if s.row == row else s for s in data["samples"]
    ]
    _reject(data, "input_error", reason)


def test_second_complete_batch_cannot_fill_a_hole_even_with_identical_work() -> None:
  first, other = _batch(), _batch(2)
  first["samples"].pop()
  _reject(first, "INCOMPLETE", "missing repetitions")
  first["samples"].append(other["samples"][-1])
  _reject(first, "input_error", "mixed batch")
  first["samples"][-1] = replace(first["samples"][-1], batch=first["batch"], registration_sha256="d" * 64)
  _reject(first, "input_error", "mixed batch or registration")


def test_no_cold_as_warm_or_reused_run_or_runner_selected_fourth_trial() -> None:
  data = _batch()
  samples = data["samples"]
  original = samples[0]
  samples[0] = replace(original, temperature="warm")
  _reject(data, "input_error", "duplicate sample key")
  samples[0] = replace(original, normal_run=samples[-1].passive_run)
  _reject(data, "input_error", "reused run")
  samples[0] = replace(original, repetition=4)
  _reject(data, "input_error", "unexpected or duplicate sample key")


@pytest.mark.parametrize("status", ["FAIL", "INCOMPLETE"])
def test_one_failed_pair_or_functional_gate_blocks_otherwise_passing_batch(status: str) -> None:
  data = _batch()
  data["functional"] = status
  _reject(data, status, "functional prerequisites")
  data["functional"] = "PASS"
  data["samples"][-1] = replace(data["samples"][-1], functional=status)
  _reject(data, status, "ineligible functional result")


@pytest.mark.parametrize(
  "row", [_FUSED, "ablation/B_buffered", "ablation/am_double_only", "short_tail/B_batch"]
)
def test_one_missing_utilization_cannot_be_dropped_even_for_diagnostic_controls(row: str) -> None:
  data = _batch()
  del data["utilization"][row, "warm", 2]
  _reject(data, "INCOMPLETE", "missing calibrated utilization")


@pytest.mark.parametrize(
  "key", [(_PURE, "warm", 1), ("fused/A_nonfused", "cold", 1), (_DENSE, "mixed", 1), (_DENSE, "warm", 4)]
)
def test_extra_utilization_has_no_implicit_applicability(key: tuple[str, str, int]) -> None:
  data = _batch()
  data["utilization"][key] = {"task": (24576, 512, 384)}
  _reject(data, "input_error", "unexpected utilization key")


def test_no_bool_repetition_alias_or_missing_or_additional_window() -> None:
  data = _batch()
  facts = data["utilization"]
  entry = facts.pop((_DENSE, "warm", 1))
  facts[_DENSE, "warm", True] = entry
  _reject(data, "input_error", "unexpected utilization key")
  del facts[_DENSE, "warm", True]
  facts[_DENSE, "warm", 1] = entry
  del entry["steady"]
  _reject(data, "INCOMPLETE", "missing utilization window")
  entry["stage"] = (524288, 8192, 384)
  _reject(data, "input_error", "unexpected utilization scope")


@pytest.mark.parametrize(
  ("window", "value", "code", "reason"),
  [
    ("task", (1048576, 32768, 256), "FAIL", "peak denominator"),
    ("task", (1048576, 32767, 384), "FAIL", "wrong utilization window"),
    ("steady", (1048576, 16384, 384), "FAIL", "work or peak"),
    ("steady", (524288, 32768, 384), "FAIL", "wrong utilization window"),
    ("steady", (524288, 1000, 384), "FAIL", "peak denominator"),
    ("task", (1048576, 32768, 384.0), "input_error", "invalid utilization"),
  ],
)
def test_one_spoofed_nonmedian_trial_is_not_filtered(
  window: str, value: tuple, code: str, reason: str
) -> None:
  data = _batch()
  data["utilization"][_DENSE, "cold", 3][window] = value
  _reject(data, code, reason)
