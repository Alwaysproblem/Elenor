"""Exact CU-08 comparisons over authenticated, independently replayed normal/passive pairs.

No runner summaries, selected trials, stage rates or evidence paths enter this layer.
The signed baselines must match baseline_rules() before submitting the measured facts.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from fractions import Fraction
from itertools import combinations
from operator import ge, le, lt

from hardware.coral_nexus.verification.contracts import (
  cu_perf_observation_v2 as obs,
  cu_perf_work_v2 as work,
)
from hardware.coral_nexus.verification.contracts.cu_perf_observation_v1 import ObservationError

_GAIN = "minimum_throughput_gain"
_FLOOR = "minimum_effective_mac_utilization"
_TAIL = "maximum_short_tail_regression"
_TEMPERATURES = ("cold", "warm")
_VARIANTS = ("A", "B", "pool_control", "C", "D")
_ORDERS = ("grouped", "interleaved")
_CELLS = ("serial", "operand_double_only", "am_double_only", "both_double")
_DENSE = 16 * 16 * 256 * 16
_INTERIOR = 16 * 16 * 256 * 8
_Key = tuple[str, str, int]
_Windows = dict[str, tuple[int, int, int]]


@dataclass(frozen=True, slots=True)
class _Profile:
  variant: str
  work: int
  kind: str

  @property
  def measure(self) -> bool:
    return self.variant != "A" and self.kind != "rvv"

  @property
  def enforce(self) -> bool:
    return self.measure and self.variant in ("C", "D") and self.kind != "structural"

  @property
  def unit(self) -> str:
    return "final_elements" if self.kind in ("fused", "rvv") else "useful_macs"

  @property
  def mode(self) -> str:
    return "BF16-TAIL" if self.kind == "tail" else "BF16-MAC-TK2"

  @property
  def instances(self) -> int:
    return {"B": 1, "pool_control": 2, "C": 3, "D": 3}[self.variant]

  def windows(self) -> dict[str, int]:
    if self.kind == "dense":
      return {"task": _DENSE, "steady": _INTERIOR}
    return {"task": 24576 if self.kind == "fused" else self.work}

  def scope(self) -> dict:
    row = {"variant": self.variant, "unit": self.unit, "work": self.work}
    if self.kind == "rvv":
      return {**row, "mac_exclusion": "pure_RVV_has_no_matrix_work"}
    if self.variant == "A":
      return {**row, "utilization": "N/A", "reason": "legacy_A_has_no_CU_PE_observations"}
    return {
      **row,
      "mode": self.mode,
      "configured_instances": self.instances,
      "useful_macs": self.windows(),
      "utilization": _FLOOR if self.enforce else "report_only",
      "reason": "candidate" if self.enforce else "baseline_or_structural_control",
    }


def _matrix() -> Iterator[tuple[str, _Profile]]:
  # This floor cannot depend on a submitted plan, available captures or callable runner builders.
  yield "dense_steady/B_serial", _Profile("B", _DENSE, "dense")
  yield "dense_steady/C_same_task_pair", _Profile("C", _DENSE, "dense")
  for v in ("B", "pool_control", "C"):
    for order in _ORDERS:
      yield f"dense_steady/{v}_dual_{order}", _Profile(v, _DENSE, "dense")
  for v in ("A", "B", "C"):
    yield f"short_tail/{v}_single", _Profile(v, 660, "tail")
    yield f"short_tail/{v}_batch", _Profile(v, 1320, "tail")
  yield "fused/A_nonfused", _Profile("A", 768, "fused")
  for v in ("B", "C", "D"):
    yield f"fused/{v}_fused", _Profile(v, 768, "fused")
  for v in _VARIANTS:
    for mode in ("ctx0", "ctx1", "dual"):
      yield f"dual_contention/{v}_{mode}", _Profile(v, 16384 if mode == "dual" else 8192, "dual")
  for v in ("C", "D"):
    yield f"rvv_steady/{v}_single", _Profile(v, 4096, "rvv")
    yield f"rvv_steady/{v}_dual", _Profile(v, 8192, "rvv")
  for name in _CELLS:
    yield f"ablation/{name}", _Profile("C", 24192, "structural")
  for name in ("B_serial", "B_buffered"):
    yield f"ablation/{name}", _Profile("B", _DENSE, "dense")


_PROFILES = dict(_matrix())
ROW_IDS: tuple[str, ...] = tuple(_PROFILES)


@dataclass(frozen=True, slots=True)
class _Comparison:
  baseline: str
  candidate: str
  axis: str
  bound: str = "report_only"

  def scope(self) -> dict:
    return {
      "baseline": self.baseline,
      "candidate": self.candidate,
      "axis": self.axis,
      "primary": self.bound,
      "enqueue_through_ack": "strictly_shorter" if self.bound == _GAIN else self.bound,
      "reason": {
        _GAIN: "required_throughput_gain_not_short_tail",
        _TAIL: "short_tail_latency_cap_not_required_gain",
        "report_only": "matched_control_no_required_gain_or_regression_cap",
      }[self.bound],
    }


def _axis(left: str, right: str) -> str:
  if left == "A":
    return "whole_solution_not_single_factor"
  if right == "D":
    return "RVV_service" if left == "C" else "VME_pool_and_RVV_service"
  return "VME_pool_and_quota"


def _comparisons() -> Iterator[_Comparison]:
  yield _Comparison(
    "dense_steady/B_serial", "dense_steady/C_same_task_pair", "same_task_VME_pool_and_quota", _GAIN
  )
  yield _Comparison("ablation/B_serial", "ablation/B_buffered", "matched_split_B_prefetch")
  for cell in _CELLS[1:]:
    yield _Comparison("ablation/serial", f"ablation/{cell}", f"fixed_N3_schedule_{cell}")
  dense = ("B", "pool_control", "C")
  for v in dense:
    yield _Comparison(
      f"dense_steady/{v}_dual_grouped", f"dense_steady/{v}_dual_interleaved", "prefetch_order_only"
    )
  for order in _ORDERS:
    for a, b in combinations(dense, 2):
      yield _Comparison(f"dense_steady/{a}_dual_{order}", f"dense_steady/{b}_dual_{order}", _axis(a, b))
  for scope in ("single", "batch"):
    for a, b in combinations(("A", "B", "C"), 2):
      yield _Comparison(
        f"short_tail/{a}_{scope}",
        f"short_tail/{b}_{scope}",
        _axis(a, b),
        _TAIL if a == "A" else "report_only",
      )
  for a, b in combinations(("A", "B", "C", "D"), 2):
    yield _Comparison(
      "fused/A_nonfused" if a == "A" else f"fused/{a}_fused",
      f"fused/{b}_fused",
      _axis(a, b),
      _GAIN if a == "C" else "report_only",
    )
  for mode in ("single", "dual"):
    yield _Comparison(f"rvv_steady/C_{mode}", f"rvv_steady/D_{mode}", "RVV_service", _GAIN)
  for mode in ("ctx0", "ctx1", "dual"):
    for a, b in combinations(_VARIANTS, 2):
      yield _Comparison(f"dual_contention/{a}_{mode}", f"dual_contention/{b}_{mode}", _axis(a, b))


def baseline_rules() -> dict:
  """Fresh canonical JSON scope for registration, never an approval or a numerical bound."""
  return {
    "schema": "cn_cu_baselines/v2",
    "sampling": {
      "temperatures": list(_TEMPERATURES),
      "repetitions": [1, 2, 3],
      "aggregation": "median_per_row_and_temperature_then_ratio_of_medians",
      "primary": "first_admission_through_last_required_Y_L2_write_ACK_inclusive",
      "queue_guard": "first_enqueue_through_same_ACK_inclusive",
      "steady_block_ids": list(range(4, 12)),
      "stage": "diagnostic_only",
    },
    "rows": {name: profile.scope() for name, profile in _PROFILES.items()},
    "comparisons": [rule.scope() for rule in _comparisons()],
    "contention": {
      "variants": list(_VARIANTS),
      "metric": "median_dual_edges_over_sum_of_each_own_solo_median_edges",
      "reason": "diagnostic_only_not_absolute_gain",
    },
  }


def _ratio(value: Fraction) -> list[int]:
  return [value.numerator, value.denominator]


def _rule(
  row: str,
  temperature: str,
  window: str,
  metric: str,
  value: Fraction,
  comparison: str,
  limit: Fraction,
  baseline: str | None = None,
) -> dict:
  passed = {"ge": ge, "le": le, "lt": lt}[comparison](value, limit)
  return {
    "row": row,
    "temperature": temperature,
    "window": window,
    "metric": metric,
    "value": _ratio(value),
    "comparison": comparison,
    "limit": _ratio(limit),
    "verdict": "PASS" if passed else "FAIL",
    **({"baseline": baseline} if baseline is not None else {}),
  }


def _validate_scope(
  rows: Mapping[str, obs.ComparisonRow],
  thresholds: Mapping[str, Fraction],
  utilization: Mapping[_Key, _Windows],
) -> None:
  if (
    thresholds.keys() != {_GAIN, _FLOOR, _TAIL}
    or any(type(v) is not Fraction or v <= 0 for v in thresholds.values())
    or thresholds[_FLOOR] > 1
  ):
    raise ObservationError("input_error", "expected exactly three positive typed v2 thresholds")
  if rows.keys() - _PROFILES.keys():
    raise ObservationError("input_error", "unexpected performance row")
  for name, row in rows.items():
    if type(row) is not obs.ComparisonRow or row.work != _PROFILES[name].work:
      raise ObservationError("input_error", f"wrong work or unit for {name}")
  missing = _PROFILES.keys() - rows.keys()
  if missing:
    raise ObservationError("INCOMPLETE", f"missing required rows: {sorted(missing)}")
  for key in utilization:
    # A bool or float repetition can otherwise alias a valid dict key such as 1.
    if (
      type(key) is not tuple
      or len(key) != 3
      or key[0] not in _PROFILES
      or not _PROFILES[key[0]].measure
      or key[1] not in _TEMPERATURES
      or type(key[2]) is not int
      or key[2] not in (1, 2, 3)
    ):
      raise ObservationError("input_error", f"unexpected utilization key {key}")


def _utilization(
  profile: _Profile, sample: obs.Sample, utilization: Mapping[_Key, _Windows]
) -> dict[str, dict]:
  key = (sample.row, sample.temperature, sample.repetition)
  if key not in utilization:
    raise ObservationError("INCOMPLETE", f"missing calibrated utilization for {key}")
  facts = utilization[key]
  expected = profile.windows()
  if type(facts) is not dict or facts.keys() - expected.keys():
    raise ObservationError("input_error", f"unexpected utilization scope for {key}")
  if expected.keys() - facts.keys():
    raise ObservationError("INCOMPLETE", f"missing utilization window for {key}")
  # Check the replay's denominator against the registered mode and *all* configured VME,
  # not a live subset, Task quota or observed maximum. This does not replace calibration.
  tm, tk = work._MODES[profile.mode]
  peak = tm * work._TE * tk // work._STRIPS * profile.instances
  result = {}
  for window, required in expected.items():
    raw = facts[window]
    if type(raw) is not tuple or len(raw) != 3 or any(type(x) is not int or x <= 0 for x in raw):
      raise ObservationError("input_error", f"invalid utilization facts for {key}/{window}")
    macs, edges, total_peak = raw
    if macs != required or total_peak != peak or macs > peak * edges:
      raise ObservationError("FAIL", f"work or peak denominator mismatch for {key}/{window}")
    if (window == "task" and edges != sample.edges) or (window == "steady" and edges >= sample.edges):
      raise ObservationError("FAIL", f"wrong utilization window for {key}/{window}")
    result[window] = {
      "useful_macs": macs,
      "edges": edges,
      "total_peak_per_edge": peak,
      "effective_mac_utilization": _ratio(Fraction(macs, edges * peak)),
    }
    if window == "steady":
      result[window]["blocks_per_edge"] = _ratio(Fraction(8, edges))
  return result


def _cell(
  series: obs.Series, utilization: Mapping[_Key, _Windows], floor: Fraction, rules: list[dict]
) -> dict:
  first = series.samples[0]
  profile = _PROFILES[first.row]
  trials = []
  for sample in series.samples:
    trial: dict = {
      "repetition": sample.repetition,
      "normal_run": sample.normal_run,
      "passive_run": sample.passive_run,
      "edges": sample.edges,
      "enqueue_through_ack": sample.enqueue_through_ack,
      "queue_edges": sample.enqueue_through_ack - sample.edges,
      "throughput": _ratio(Fraction(profile.work, sample.edges)),
    }
    if profile.measure:
      trial["utilization"] = _utilization(profile, sample, utilization)
    trials.append(trial)
  cell: dict = {
    "controls_sha256": first.observed.controls_sha256,
    "unit": profile.unit,
    "work": profile.work,
    "samples": trials,
    "median_edges": series.edges,
    "median_enqueue_through_ack": series.enqueue_through_ack,
    "median_queue_edges": sorted(t["queue_edges"] for t in trials)[1],
    "throughput": _ratio(series.throughput),
  }
  if profile.variant == "A":
    cell["utilization"] = {"status": "N/A", "reason": "legacy_A_has_no_CU_PE_observations"}
  elif profile.measure:
    cell["utilization"] = {}
    for window in profile.windows():
      # Numerator and peak are invariant; take the median duration separately for each window.
      values = [t["utilization"][window] for t in trials]
      median = sorted(values, key=lambda v: v["edges"])[1]
      cell["utilization"][window] = median
      if profile.enforce:
        value = Fraction(*median["effective_mac_utilization"])
        rules.append(
          _rule(first.row, first.temperature, window, "effective_mac_utilization", value, "ge", floor)
        )
  return cell


def _change(
  pair: _Comparison,
  temperature: str,
  series: Mapping[tuple[str, str], obs.Series],
  cells: dict,
  thresholds: Mapping[str, Fraction],
  rules: list[dict],
) -> dict:
  a, b = pair.baseline, pair.candidate
  change = obs.compare(series[a, temperature], series[b, temperature])
  left, right = cells[a][temperature], cells[b][temperature]
  primary, queued = change.latency_regression, change.queued_latency_regression
  if pair.bound == _GAIN:
    rules.append(
      _rule(b, temperature, "task", "throughput_gain", change.throughput_gain, "ge", thresholds[_GAIN], a)
    )
    # No second gain threshold. If the entire improvement moved into the queue, it is not a gain.
    rules.append(
      _rule(b, temperature, "enqueue_through_ack", "latency_regression", queued, "lt", Fraction(0), a)
    )
  elif pair.bound == _TAIL:
    for window, value in (("task", primary), ("enqueue_through_ack", queued)):
      rules.append(_rule(b, temperature, window, "latency_regression", value, "le", thresholds[_TAIL], a))
  deltas = {"latency_regression": primary, "queued_latency_regression": queued}
  queue_delta = right["median_queue_edges"] - left["median_queue_edges"]
  if _PROFILES[b].kind == "dense":
    x, y = (cell["utilization"]["steady"]["edges"] for cell in (left, right))
    deltas["steady_latency_regression"] = Fraction(y, x) - 1
  if _PROFILES[a].measure:
    # More physical instances can reduce utilization even when they improve absolute latency.
    for window in left["utilization"]:
      before, after = (
        Fraction(*cell["utilization"][window]["effective_mac_utilization"]) for cell in (left, right)
      )
      deltas[f"{window}_utilization_loss"] = before - after
  losses = [name for name, delta in deltas.items() if delta > 0]
  if queue_delta > 0:
    losses.append("queue_edges")
  return {
    **pair.scope(),
    "temperature": temperature,
    "throughput_gain": _ratio(change.throughput_gain),
    **{name: _ratio(value) for name, value in deltas.items()},
    "queue_delta_edges": queue_delta,
    "losses": losses,
  }


def _contention(series: Mapping[tuple[str, str], obs.Series], variant: str, temperature: str) -> dict:
  solo0, solo1, dual = (
    series[f"dual_contention/{variant}_{mode}", temperature] for mode in ("ctx0", "ctx1", "dual")
  )
  return {
    "solo_edges": [solo0.edges, solo1.edges],
    "dual_edges": dual.edges,
    "dual_throughput": _ratio(dual.throughput),
    "dual_over_sum_of_own_solos": _ratio(Fraction(dual.edges, solo0.edges + solo1.edges)),
  }


def judge(
  *,
  batch: str,
  registration_sha256: str,
  rows: Mapping[str, obs.ComparisonRow],
  samples: Iterable[obs.Sample],
  thresholds: Mapping[str, Fraction],
  utilization: Mapping[_Key, _Windows],
  functional: str,
) -> dict:
  """Return a performance verdict only after eligibility, completeness and identity checks."""
  if functional != "PASS":
    code = functional if functional in ("FAIL", "INCOMPLETE") else "input_error"
    raise ObservationError(code, "functional prerequisites did not pass")
  _validate_scope(rows, thresholds, utilization)
  series = obs.summarize(batch, registration_sha256, rows, samples)
  rules: list[dict] = []
  cells = {
    row: {t: _cell(series[row, t], utilization, thresholds[_FLOOR], rules) for t in _TEMPERATURES}
    for row in ROW_IDS
  }
  changes = [
    _change(pair, t, series, cells, thresholds, rules) for pair in _comparisons() for t in _TEMPERATURES
  ]
  verdict = "PASS" if all(r["verdict"] == "PASS" for r in rules) else "FAIL"
  return {
    "verdict": verdict,
    "e3": verdict,
    "batch": batch,
    "registration_sha256": registration_sha256,
    "functional": functional,
    "thresholds": {k: _ratio(v) for k, v in thresholds.items()},
    "rows": cells,
    "comparisons": changes,
    "contention": {v: {t: _contention(series, v, t) for t in _TEMPERATURES} for v in _VARIANTS},
    "regressions": [
      {k: change[k] for k in ("baseline", "candidate", "temperature", "losses")}
      for change in changes
      if change["losses"]
    ],
    "rules": rules,
  }
