"""V4-26: Strict pre-registration loader, R3 semantic validator, and R8 exact rational formatter.

Enforces:
- `_StrictYamlLoader`: rejects duplicate YAML keys and malformed structures with `input_error`.
- Facts-only authority (`perf_verdict: facts_only`, `threshold_evaluated: false`, `thresholds: null`,
  `e3: NOT_EVALUATED`, `d_variant: suspended`), rejecting any threshold/E3 grant keys anywhere in
  the preregistration document (R3).
- Exact population counts: 55 active sub-rows (54 equal-work + 1 segregated `N4_dual_2x_scale`),
  6 suspended D rows, 76 equal-work comparisons, 5 contention ratios, 60 peak pairs (10 instances x
  3 modes x {peak_p, peak_q}) with locked `peer_gate`, `provider_kind`, `expected_program_epoch`,
  `boundary_limits`, and `stream_limits`.
- R8 exact integer half-even single-rounding `format_exact_rational(Fraction, decimals=4)` with
  zero intermediate `float` conversion.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from fractions import Fraction
from pathlib import Path
from typing import Any, TypeGuard

import yaml

from hardware.coral_nexus.verification.contracts.cu_perf_observation_v1 import ObservationError

PREREG_PATH = Path(__file__).with_name("cu_v4_profile_prereg.yaml")
PREREG_SCHEMA = "cn_cu_v4_profile_prereg/v1"

# Pinned SHA-256 of byte-pinned `cu_v4_profile_prereg.yaml` (locked after Pre-Lock Live RTL Smoke Gate).
PREREG_SHA256 = "7464acb46076b9b4ca6962d3e88384a2f066ff20299bdc452b3c8370a9a1e133"

EXPECTED_ACTIVE_ROWS = 55
EXPECTED_SUSPENDED_D_ROWS = 6
EXPECTED_ACTIVE_COMPARISONS = 76
EXPECTED_PEAK_PAIRS = 60
EXPECTED_MEASUREMENT_PAIRS = EXPECTED_ACTIVE_ROWS * 2 * 3  # 330
EXPECTED_TOTAL_SESSIONS = (EXPECTED_MEASUREMENT_PAIRS + EXPECTED_PEAK_PAIRS) * 2  # 780
EXPECTED_BATCH_LAUNCH_IDS = 4  # batch, launch_nonce, peak_p_batch, peak_q_batch
EXPECTED_DISTINCT_IDS = EXPECTED_TOTAL_SESSIONS + EXPECTED_BATCH_LAUNCH_IDS  # 784

FORBIDDEN_THRESHOLD_KEYS = frozenset(
  {
    "minimum_effective_mac_utilization",
    "minimum_throughput_gain",
    "maximum_latency_regression",
    "e3_verdict",
    "performance_grant",
    "approved_thresholds",
    "candidate_threshold",
    "speedup_threshold",
  }
)

ACTIVE_V6_FREEZE_CANDIDATE_SHA256 = "030b707feed7bce36833448d29dfc9e0136b6e86fe2bc0cfb047fa85c15b64d7"
V5_FREEZE_FILE_SHA256 = "03650e0269f8d0528acb338b23627ab53048f90fa9aeeaf1fceac5a1fdbb7262"


class _StrictYamlLoader(yaml.SafeLoader):
  """YAML SafeLoader that rejects duplicate mapping keys (R3)."""


def _construct_unique_mapping(loader: _StrictYamlLoader, node: yaml.MappingNode) -> dict[Any, Any]:
  mapping: dict[Any, Any] = {}
  for key_node, value_node in node.value:
    key = loader.construct_object(key_node, deep=True)
    if key in mapping:
      raise ObservationError("input_error", f"duplicate YAML key {key!r}")
    mapping[key] = loader.construct_object(value_node, deep=True)
  return mapping


_StrictYamlLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _construct_unique_mapping)


def load_yaml_strict(raw: bytes) -> Any:
  try:
    return yaml.load(raw, Loader=_StrictYamlLoader)
  except ObservationError:
    raise
  except yaml.YAMLError as exc:
    raise ObservationError("input_error", f"malformed YAML: {exc}") from exc


def format_exact_rational(value: Fraction, decimals: int = 4) -> str:
  """Exact integer half-even single-rounding formatter (R8, zero float conversion)."""
  if not isinstance(value, Fraction):
    raise ObservationError("input_error", f"expected Fraction, got {type(value).__name__}")
  if type(decimals) is not int or decimals < 0:
    raise ObservationError("input_error", f"invalid decimals={decimals!r}")
  neg = value < 0
  mag = -value if neg else value
  scale = 10**decimals
  q, rem = divmod(mag.numerator * scale, mag.denominator)
  twice = 2 * rem
  if twice > mag.denominator or (twice == mag.denominator and (q & 1)):
    q += 1
  sign = "-" if (neg and q > 0) else ""
  if decimals == 0:
    return f"{sign}{q}"
  int_part, frac_part = divmod(q, scale)
  return f"{sign}{int_part}.{frac_part:0{decimals}d}"


def _scan_no_thresholds(obj: Any, path: str = "$") -> None:
  if isinstance(obj, Mapping):
    for k, v in obj.items():
      ks = str(k)
      if ks in FORBIDDEN_THRESHOLD_KEYS:
        raise ObservationError("input_error", f"forbidden threshold/grant key {path}.{ks}")
      if ks == "thresholds" and v is not None:
        raise ObservationError(
          "input_error", f"thresholds must be null in facts_only prereg at {path}.{ks}"
        )
      _scan_no_thresholds(v, f"{path}.{ks}")
  elif isinstance(obj, list):
    for i, item in enumerate(obj):
      _scan_no_thresholds(item, f"{path}[{i}]")


_VARIANT_TARGET_PK: dict[str, tuple[str, str]] = {
  "A": ("cs1_c2", "legacy_vme"),
  "B": ("cu_c2_n1", "cu_v4_n1"),
  "pool_control": ("cu_c2_n2", "cu_v4_n2"),
  "C": ("cu_c2_n3", "cu_v4_n3"),
  "N4": ("cu_c2_n4", "cu_v4_n4"),
}
_PEAK_TARGET_SPEC: dict[str, tuple[str, int]] = {
  "cu_c2_n1": ("cu_v4_n1", 1),
  "cu_c2_n2": ("cu_v4_n2", 2),
  "cu_c2_n3": ("cu_v4_n3", 3),
  "cu_c2_n4": ("cu_v4_n4", 4),
}
_PEAK_MODE_SPEC: dict[str, tuple[int, int, int, int, int]] = {
  "BF16-MAC-TK2": (16, 16, 2, 8, 128),
  "BF16-MAC-TK1": (16, 16, 1, 4, 64),
  "BF16-TAIL": (12, 16, 1, 4, 48),
}
_V4_STREAM_KEYS = frozenset({"w4_payload", "w1_budget", "stall_and_am", "uce_issue", "mfe_w6"})


def _is_exact_int(val: Any) -> TypeGuard[int]:
  return type(val) is int


def _require_pos_ints(mapping: Any, fields: tuple[str, ...], label: str) -> None:
  if not isinstance(mapping, dict):
    raise ObservationError("input_error", f"{label} must be a mapping")
  for field in fields:
    v = mapping.get(field)
    if not _is_exact_int(v) or v <= 0:
      raise ObservationError("input_error", f"{label}.{field} must be a positive int, got {v!r}")


def _validate_measurement_row(row: Any, label: str) -> str:
  if not isinstance(row, dict):
    raise ObservationError("input_error", f"{label} must be a mapping")
  rid = row.get("id")
  if not isinstance(rid, str) or not rid:
    raise ObservationError("input_error", f"{label}.id must be a non-empty string")
  workload = row.get("workload")
  if not isinstance(workload, str) or not workload:
    raise ObservationError("input_error", f"{rid}: invalid workload {workload!r}")
  variant = row.get("variant")
  target = row.get("target")
  pk = row.get("provider_kind")
  if not isinstance(variant, str) or variant not in _VARIANT_TARGET_PK:
    raise ObservationError("input_error", f"{rid}: unknown variant {variant!r}")
  exp_target, exp_pk = _VARIANT_TARGET_PK[variant]
  if target != exp_target or pk != exp_pk:
    raise ObservationError(
      "input_error",
      f"{rid}: target/provider_kind ({target!r}, {pk!r}) disagrees with variant {variant!r} "
      f"({exp_target!r}, {exp_pk!r})",
    )
  epoch = row.get("expected_program_epoch")
  if not _is_exact_int(epoch) or epoch < 0:
    raise ObservationError("input_error", f"{rid}: invalid expected_program_epoch {epoch!r}")
  work = row.get("work")
  if not _is_exact_int(work) or work <= 0:
    raise ObservationError("input_error", f"{rid}: work must be a positive int, got {work!r}")
  wu = row.get("work_unit")
  if wu not in ("mac", "element"):
    raise ObservationError("input_error", f"{rid}: invalid work_unit {wu!r}")
  cg = row.get("controls_group")
  if not isinstance(cg, str) or not cg:
    raise ObservationError("input_error", f"{rid}: invalid controls_group {cg!r}")
  se = row.get("steady_exclusions")
  if se is not None:
    if not isinstance(se, list) or len(se) != 2 or not all(_is_exact_int(x) and x > 0 for x in se):
      raise ObservationError("input_error", f"{rid}: invalid steady_exclusions {se!r}")
  return rid


def validate_prereg_doc(doc: Any) -> dict[str, Any]:
  """Validate V4-26 preregistration semantic invariants (R3)."""
  if not isinstance(doc, dict):
    raise ObservationError("input_error", "prereg document must be a mapping")
  _scan_no_thresholds(doc)
  if doc.get("schema") != PREREG_SCHEMA:
    raise ObservationError("input_error", f"unexpected prereg schema {doc.get('schema')!r}")
  auth = doc.get("authority")
  if not isinstance(auth, dict):
    raise ObservationError("input_error", "missing authority section")
  required_auth = {
    "perf_verdict": "facts_only",
    "threshold_evaluated": False,
    "thresholds": None,
    "e3": "NOT_EVALUATED",
    "d_variant": "suspended",
    "forbid_theoretical_peak_as_measured": True,
    "retain_all_regressions": True,
    "never_sum_overlapping_waits": True,
  }
  for k, expected in required_auth.items():
    if auth.get(k) != expected or (isinstance(expected, bool) and type(auth.get(k)) is not bool):
      raise ObservationError("input_error", f"authority.{k} must be {expected!r}, got {auth.get(k)!r}")

  meas = doc.get("measurements")
  if not isinstance(meas, dict):
    raise ObservationError("input_error", "missing measurements section")
  active_rows = meas.get("active_rows")
  scaling_rows = meas.get("scaling_rows")
  suspended_d = meas.get("suspended_d_rows")
  comparisons = meas.get("active_comparisons")
  contention = meas.get("contention_ratios")
  if (
    not isinstance(active_rows, list)
    or not isinstance(scaling_rows, list)
    or not isinstance(suspended_d, list)
    or not isinstance(comparisons, list)
    or not isinstance(contention, list)
  ):
    raise ObservationError("input_error", "malformed measurements lists")
  all_active_ids = [_validate_measurement_row(r, f"active_rows[{i}]") for i, r in enumerate(active_rows)]
  scaling_ids = [_validate_measurement_row(r, f"scaling_rows[{i}]") for i, r in enumerate(scaling_rows)]
  if len(all_active_ids) != len(set(all_active_ids)) or len(scaling_ids) != len(set(scaling_ids)):
    raise ObservationError("input_error", "duplicate active or scaling row id")
  if set(all_active_ids) & set(scaling_ids):
    raise ObservationError(
      "input_error", "scaling_rows must be strictly disjoint from equal-work active_rows"
    )
  if len(all_active_ids) + len(scaling_ids) != EXPECTED_ACTIVE_ROWS:
    raise ObservationError(
      "input_error",
      f"expected {EXPECTED_ACTIVE_ROWS} total active rows, got {len(all_active_ids) + len(scaling_ids)}",
    )
  if len(suspended_d) != EXPECTED_SUSPENDED_D_ROWS:
    raise ObservationError("input_error", f"expected {EXPECTED_SUSPENDED_D_ROWS} suspended D rows")
  if len(comparisons) != EXPECTED_ACTIVE_COMPARISONS:
    raise ObservationError(
      "input_error", f"expected {EXPECTED_ACTIVE_COMPARISONS} active comparisons, got {len(comparisons)}"
    )
  equal_set = set(all_active_ids)
  scaling_set = set(scaling_ids)
  for idx, comp in enumerate(comparisons):
    if not isinstance(comp, dict):
      raise ObservationError("input_error", f"active_comparisons[{idx}] must be a mapping")
    b, c = comp.get("baseline"), comp.get("candidate")
    if b in scaling_set or c in scaling_set:
      raise ObservationError(
        "input_error", f"segregated scaling row cannot enter equal-work compare[{idx}]"
      )
    if b not in equal_set or c not in equal_set or b == c:
      raise ObservationError("input_error", f"invalid comparison pair [{idx}]: {b!r} -> {c!r}")
  # Verify B_serial_vs_buffered alias mapping is explicitly present (CONCERN-5).
  if not any(comp.get("alias") == "B_serial_vs_buffered" for comp in comparisons):
    raise ObservationError("input_error", "missing explicit B_serial_vs_buffered comparison mapping")

  peak = doc.get("peak_diagnosis")
  if not isinstance(peak, dict):
    raise ObservationError("input_error", "missing peak_diagnosis section")
  peak_pairs = peak.get("pairs")
  if not isinstance(peak_pairs, list) or len(peak_pairs) != EXPECTED_PEAK_PAIRS:
    raise ObservationError("input_error", f"expected {EXPECTED_PEAK_PAIRS} peak pairs")
  seen_peaks: set[str] = set()
  for p in peak_pairs:
    if not isinstance(p, dict):
      raise ObservationError("input_error", "peak pair entry must be a mapping")
    pid = p.get("id")
    if not isinstance(pid, str) or pid in seen_peaks:
      raise ObservationError("input_error", f"invalid or duplicate peak pair id {pid!r}")
    seen_peaks.add(pid)
    target = p.get("target")
    pk = p.get("provider_kind")
    if not isinstance(target, str) or target not in _PEAK_TARGET_SPEC:
      raise ObservationError("input_error", f"peak pair {pid}: invalid target {target!r}")
    exp_pk, n_inst = _PEAK_TARGET_SPEC[target]
    if pk != exp_pk:
      raise ObservationError(
        "input_error", f"peak pair {pid}: provider_kind {pk!r} != {exp_pk!r} for target {target!r}"
      )
    inst = p.get("instance")
    if not _is_exact_int(inst) or not (0 <= inst < n_inst):
      raise ObservationError("input_error", f"peak pair {pid}: invalid instance {inst!r} for {target}")
    mode = p.get("mode")
    if not isinstance(mode, str) or mode not in _PEAK_MODE_SPEC:
      raise ObservationError("input_error", f"peak pair {pid}: invalid mode {mode!r}")
    geom = tuple(p.get(gf) for gf in ("m", "tn", "tk", "k", "peak_macs_per_edge"))
    if not all(_is_exact_int(v) for v in geom) or geom != _PEAK_MODE_SPEC[mode]:
      raise ObservationError(
        "input_error", f"peak pair {pid}: geometry {geom!r} != {_PEAK_MODE_SPEC[mode]!r} for {mode}"
      )
    lp = p.get("launch_policy")
    pg = p.get("peer_gate")
    if lp == "peak_p":
      expected_pg = "not_applicable_instance_0" if inst == 0 else "all_programs_ready_then_dispatch_order"
    elif lp == "peak_q":
      expected_pg = (
        "not_applicable_instance_0"
        if inst == 0
        else ("single_chain_peer_dispatch_order" if inst == 1 else "dual_chain_peer_input_released")
      )
    else:
      raise ObservationError("input_error", f"peak pair {pid}: invalid launch_policy {lp!r}")
    if pg != expected_pg:
      raise ObservationError(
        "input_error", f"peak pair {pid}: wrong {lp} peer_gate {pg!r} != {expected_pg!r}"
      )

  sampling = doc.get("sampling")
  if not isinstance(sampling, dict):
    raise ObservationError("input_error", "missing sampling section")
  reps = sampling.get("repetition_ids")
  if (
    sampling.get("temperatures") != ["cold", "warm"]
    or not isinstance(reps, list)
    or not all(_is_exact_int(x) for x in reps)
    or reps != [1, 2, 3]
  ):
    raise ObservationError("input_error", "sampling temperatures/repetitions mismatch")
  if sampling.get("batch_launch_id_fields") != ["batch", "launch_nonce", "peak_p_batch", "peak_q_batch"]:
    raise ObservationError("input_error", "must explicitly name all 4 batch/launch ID fields (R6)")
  for sf, exp_n in (
    ("expected_measurement_pairs", EXPECTED_MEASUREMENT_PAIRS),
    ("expected_peak_pairs", EXPECTED_PEAK_PAIRS),
    ("expected_total_sessions", EXPECTED_TOTAL_SESSIONS),
    ("expected_distinct_ids", EXPECTED_DISTINCT_IDS),
  ):
    sv = sampling.get(sf)
    if not _is_exact_int(sv) or sv != exp_n:
      raise ObservationError("input_error", f"sampling.{sf} must be exact int {exp_n}, got {sv!r}")
  qwr = sampling.get("queue_wait_reduction")
  if (
    not isinstance(qwr, dict)
    or qwr.get("stage1_per_repetition") != ["batch_queue", "max_task_queue", "median_task_queue"]
    or qwr.get("stage2_across_repetitions") != "median_of_3"
  ):
    raise ObservationError("input_error", f"invalid sampling.queue_wait_reduction: {qwr!r}")

  limits = doc.get("limits")
  if not isinstance(limits, dict):
    raise ObservationError("input_error", "missing limits section")
  _require_pos_ints(
    limits.get("boundary"), ("max_beats", "max_tickets", "max_file_bytes"), "limits.boundary"
  )
  _require_pos_ints(
    limits.get("edges"),
    ("max_edges", "max_edge_records", "max_row_bytes", "max_total_bytes"),
    "limits.edges",
  )
  v4_streams = limits.get("v4_streams")
  if not isinstance(v4_streams, dict) or set(v4_streams.keys()) != _V4_STREAM_KEYS:
    raise ObservationError("input_error", "limits.v4_streams must declare exact 5 V4 probe streams")
  for sname in sorted(_V4_STREAM_KEYS):
    _require_pos_ints(
      v4_streams.get(sname),
      ("max_edges", "max_edge_records", "max_row_bytes", "max_total_bytes"),
      f"limits.v4_streams.{sname}",
    )

  storage = doc.get("storage")
  if not isinstance(storage, dict):
    raise ObservationError("input_error", "missing storage section")
  if (
    storage.get("passive_jsonl_compression") != "gzip_lossless_v1"
    or storage.get("deterministic_gzip") is not True
    or storage.get("verify_decompressed_byte_cap_enforced") is not True
  ):
    raise ObservationError("input_error", "invalid storage.passive_jsonl_compression specification")

  return doc


def load_prereg(path: Path = PREREG_PATH, *, verify_pin: bool = True) -> tuple[dict[str, Any], str]:
  try:
    raw = path.read_bytes()
  except OSError as exc:
    raise ObservationError("INCOMPLETE", f"missing preregistration {path}") from exc
  digest = hashlib.sha256(raw).hexdigest()
  if verify_pin and digest != PREREG_SHA256:
    raise ObservationError("input_error", f"prereg digest drift: {digest} != {PREREG_SHA256}")
  doc = validate_prereg_doc(load_yaml_strict(raw))
  return doc, digest
