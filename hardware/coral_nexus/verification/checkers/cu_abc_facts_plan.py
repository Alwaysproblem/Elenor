"""Route A (A/B/C without D) facts_only pre-registration loader and study preparation.

Preserves frozen W7 v1/v2 contracts untouched: no thresholds, E3 = NOT_EVALUATED, D suspended.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import yaml

from hardware.coral_nexus.scripts.lib.cu_validation_cases import WORKLOAD_SUITES
from hardware.coral_nexus.verification.checkers import (
  cu_ablation_check as ablation,
  cu_gate_functional_v2 as functional,
  cu_gate_metrics_v2 as metrics,
  cu_gate_subject_v2 as subject,
  cu_peak_plan as peak_plan,
)
from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError
from hardware.coral_nexus.verification.checkers.cu_gate_files_v2 import (
  fields,
  hex_id,
  json_object,
  resolve,
  sha,
)
from hardware.coral_nexus.verification.checkers.cu_n1_pe_stream import N1_PE_FILE, n1_pe_bound, with_n1_pe
from hardware.coral_nexus.verification.checkers.cu_regrade import same_json
from hardware.coral_nexus.verification.checkers.cu_workload_plan import WorkloadRow, workload_rows
from hardware.coral_nexus.verification.checkers.cu_workload_run import (
  PreparedRow,
  capture_pair,
  inventory,
  prepare_row,
)
from hardware.coral_nexus.verification.checkers.cu_workloads_check import REPO_ROOT, H
from hardware.coral_nexus.verification.contracts import cu_perf_observation_v2 as obs

PREREG_SCHEMA = "cn_cu_prereg_abc_facts/v1"
INDEX_SCHEMA = "cn_cu_abc_facts_index/v1"
RECEIPT_SCHEMA = "cn_cu_abc_facts_receipt/v1"
DEFAULT_PREREG = H / "verification/matrix/cu_prereg_abc_facts_v1.yaml"

EXECUTION_PROVIDERS: tuple[str, ...] = (
  "cs1_c2",
  "cu_c2_n1",
  "cu_c2_n2",
  "cu_c2_n3",
  "cu_c2_n4",
  "cu_exec_r5_n1",
  "cu_exec_r5_n2",
  "cu_exec_r5_n3",
)
N3_ABLATION_ROWS: frozenset[str] = frozenset(
  ("ablation/serial", "ablation/operand_double_only", "ablation/am_double_only", "ablation/both_double")
)
DENSE_STEADY_ROWS: frozenset[str] = frozenset(
  (
    "dense_steady/B_serial",
    "dense_steady/C_same_task_pair",
    "dense_steady/B_dual_grouped",
    "dense_steady/B_dual_interleaved",
    "dense_steady/pool_control_dual_grouped",
    "dense_steady/pool_control_dual_interleaved",
    "dense_steady/C_dual_grouped",
    "dense_steady/C_dual_interleaved",
    "ablation/B_serial",
    "ablation/B_buffered",
  )
)
SERVICE_KEYS: frozenset[str] = frozenset(
  (
    "arch_retire_rvv_flags",
    "cycles",
    "faults",
    "group_dma",
    "reservations",
    "residual_pending",
    "retirements",
    "task_events",
    "unclosed",
  )
)
FORBIDDEN_THRESHOLD_KEYS: frozenset[str] = frozenset(
  (
    "minimum_throughput_gain",
    "minimum_effective_mac_utilization",
    "maximum_short_tail_regression",
    "pre_registered_threshold",
    "threshold_value",
    "target_threshold",
    "threshold",
  )
)
FORBIDDEN_CLAIMS: frozenset[str] = frozenset(
  (
    "fmax",
    "area",
    "power",
    "ppa",
    "silicon_bandwidth",
    "group_cycles_as_dut_edges",
    "queue_depth_as_service",
    "rtl_cycles",
    "dut_cycles",
    "python_cycles_reported_as_rtl_cycles",
  )
)


class _StrictYamlLoader(yaml.SafeLoader):
  """YAML SafeLoader that rejects duplicate mapping keys."""


def _construct_unique_mapping(
  loader: _StrictYamlLoader, node: yaml.MappingNode, deep: bool = False
) -> dict[Any, Any]:
  mapping: dict[Any, Any] = {}
  for key_node, value_node in node.value:
    key = loader.construct_object(key_node, deep=deep)
    if key in mapping:
      raise yaml.constructor.ConstructorError(
        "while constructing a mapping", node.start_mark, f"found duplicate key {key!r}", key_node.start_mark
      )
    mapping[key] = loader.construct_object(value_node, deep=deep)
  return mapping


_StrictYamlLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _construct_unique_mapping)


def _load_yaml_strict(path: Path, label: str) -> dict[str, Any]:
  if not path.is_file() or path.is_symlink():
    raise CaptureError("input_error", f"missing or symlinked {label}: {path}")
  try:
    doc = yaml.load(path.read_bytes(), Loader=_StrictYamlLoader)
  except (OSError, yaml.YAMLError) as exc:
    raise CaptureError("input_error", f"invalid YAML in {label}: {exc}") from exc
  if not isinstance(doc, dict):
    raise CaptureError("input_error", f"{label} must be a YAML mapping")
  return doc


def policy_violations(obj: object, *, allow_null_thresholds: bool = False) -> list[str]:
  """Dedicated Route A facts_only scanner (allows perf_verdict='facts_only', forbids thresholds/E3)."""
  findings: list[str] = []

  def walk(node: object, loc: str) -> None:
    if isinstance(node, list):
      for idx, item in enumerate(node):
        walk(item, f"{loc}[{idx}]")
      return
    if not isinstance(node, dict):
      return
    for key, val in node.items():
      path = f"{loc}.{key}"
      lk = str(key).lower()
      if lk in FORBIDDEN_CLAIMS:
        findings.append(f"forbidden_claim:{lk} at {path}")
      if lk in ("claim", "claims", "forbidden_claims"):
        items = [val] if isinstance(val, str) else val if isinstance(val, list) else []
        for entry in items:
          if isinstance(entry, str) and entry.lower() in FORBIDDEN_CLAIMS:
            findings.append(f"forbidden_claim:{entry.lower()} at {path}")
      if lk in FORBIDDEN_THRESHOLD_KEYS:
        findings.append(f"forbidden_threshold:{key} at {path}")
      elif lk == "thresholds":
        if not (allow_null_thresholds and val is None):
          findings.append(f"forbidden_thresholds:{val!r} at {path}")
      elif lk == "e3" and val != "NOT_EVALUATED":
        findings.append(f"invalid_e3:{val!r} at {path}")
      elif lk == "perf_verdict" and val != "facts_only":
        findings.append(f"invalid_perf_verdict:{val!r} at {path}")
      elif lk == "threshold_evaluated" and val is not False:
        findings.append(f"invalid_threshold_evaluated:{val!r} at {path}")
      elif lk == "threshold_registration_sha256" and val is not None:
        findings.append(f"forbidden_threshold_registration:{val!r} at {path}")
      elif lk == "route_b_enabled" and val is not False:
        findings.append(f"forbidden_route_b:{val!r} at {path}")
      walk(val, path)

  walk(obj, "$")
  return findings


def scan_route_a_policy(
  obj: object, *, allow_null_thresholds: bool = False, verdict: str = "input_error"
) -> None:
  violations = policy_violations(obj, allow_null_thresholds=allow_null_thresholds)
  if violations:
    raise CaptureError(verdict, f"Route A policy violation: {'; '.join(violations[:4])}")


def _verify_pin(root: Path, ref: object, label: str) -> str:
  entry = fields(ref, {"path", "sha256"}, label)
  expected = hex_id(entry["sha256"], label)
  target = resolve(root, entry["path"])
  actual = sha(target)
  if actual != expected:
    raise CaptureError("input_error", f"pin drift for {label} ({entry['path']}): {actual} != {expected}")
  return actual


def expected_non_d_rows() -> tuple[str, ...]:
  return tuple(r for r in metrics.ROW_IDS if "/D_" not in r)


def expected_suspended_d_rows() -> tuple[str, ...]:
  return tuple(r for r in metrics.ROW_IDS if "/D_" in r)


def expected_n1_pe_rows() -> tuple[str, ...]:
  return tuple(r for r in expected_non_d_rows() if metrics._PROFILES[r].variant == "B")


def expected_comparisons() -> tuple[list[dict[str, str]], list[dict[str, str]]]:
  all_rules = metrics.baseline_rules()["comparisons"]
  active = [
    {"baseline": c["baseline"], "candidate": c["candidate"], "axis": c["axis"]}
    for c in all_rules
    if "/D_" not in c["baseline"] and "/D_" not in c["candidate"]
  ]
  suspended = [
    {"baseline": c["baseline"], "candidate": c["candidate"], "axis": c["axis"]}
    for c in all_rules
    if "/D_" in c["baseline"] or "/D_" in c["candidate"]
  ]
  return active, suspended


def load_prereg(path: Path = DEFAULT_PREREG, *, root: Path = REPO_ROOT) -> tuple[dict[str, Any], str]:
  """Load and verify the Route A A/B/C facts_only preregistration YAML against authoritative laws."""
  doc = _load_yaml_strict(path, "cu_prereg_abc_facts_v1.yaml")
  digest_hex = sha(path)
  scan_route_a_policy(doc, allow_null_thresholds=True, verdict="input_error")
  fields(
    doc,
    {
      "schema",
      "scope",
      "authority",
      "pins",
      "providers",
      "measurements",
      "functional_matrix",
      "peak_calibration",
      "observability_matrix",
    },
    "Route A prereg",
  )
  if doc["schema"] != PREREG_SCHEMA or doc["scope"] != "one_physical_tile_abc_without_d":
    raise CaptureError("input_error", "invalid Route A prereg schema or scope")
  auth = fields(
    doc["authority"],
    {
      "perf_verdict",
      "threshold_evaluated",
      "e3",
      "thresholds",
      "d_variant",
      "route_b_enabled",
      "forbid_theoretical_peak_as_measured",
      "rvv_archive",
    },
    "Route A authority",
  )
  if (
    auth["perf_verdict"] != "facts_only"
    or auth["threshold_evaluated"] is not False
    or auth["e3"] != "NOT_EVALUATED"
    or auth["thresholds"] is not None
    or auth["d_variant"] != "suspended"
    or auth["route_b_enabled"] is not False
    or auth["forbid_theoretical_peak_as_measured"] is not True
  ):
    raise CaptureError("input_error", "Route A authority violates facts_only / E3=NOT_EVALUATED boundary")
  archive = fields(auth["rvv_archive"], {"branch", "tag", "commit"}, "rvv_archive")
  if not isinstance(archive["branch"], str) or not isinstance(archive["tag"], str):
    raise CaptureError("input_error", "invalid rvv_archive metadata")
  hex_id(archive["commit"], "rvv_archive commit", 40)

  pins = fields(
    doc["pins"],
    {"requirements", "observation_v2", "legacy_perf_contract", "legacy_prereg", "functional_v1", "configs"},
    "Route A pins",
  )
  for key in ("requirements", "observation_v2", "legacy_perf_contract", "legacy_prereg", "functional_v1"):
    actual = _verify_pin(root, pins[key], f"pins.{key}")
    if key == "observation_v2" and actual != obs.CONTRACT_SHA256:
      raise CaptureError(
        "input_error", "observation_v2 pin differs from cu_perf_observation_v2.CONTRACT_SHA256"
      )
  cfg_pins = fields(
    pins["configs"], {"cs1_c2", "cu_c2_n1", "cu_c2_n2", "cu_c2_n3", "cu_c2_n4"}, "pins.configs"
  )
  for cfg_name, cfg_ref in cfg_pins.items():
    _verify_pin(root, cfg_ref, f"pins.configs.{cfg_name}")

  providers = fields(doc["providers"], {"execution", "auxiliary_contracts_abi"}, "Route A providers")
  fields(providers["execution"], set(EXECUTION_PROVIDERS), "execution providers")

  meas = fields(
    doc["measurements"],
    {
      "active_rows",
      "suspended_d_rows",
      "n1_pe_rows",
      "active_comparisons_count",
      "suspended_d_comparisons_count",
      "active_comparisons",
      "suspended_d_comparisons",
      "sampling",
    },
    "Route A measurements",
  )
  active_rows = meas["active_rows"]
  suspended_rows = meas["suspended_d_rows"]
  n1_rows = meas["n1_pe_rows"]
  if (
    active_rows != list(expected_non_d_rows())
    or suspended_rows != list(expected_suspended_d_rows())
    or set(active_rows) & set(suspended_rows)
    or set(active_rows) | set(suspended_rows) != set(metrics.ROW_IDS)
    or any("/D_" in r for r in active_rows)
  ):
    raise CaptureError("input_error", "Route A row partition differs from authoritative 37+6=43 W7 v2 rows")
  if n1_rows != list(expected_n1_pe_rows()):
    raise CaptureError("input_error", "Route A n1_pe_rows differs from the 11 B CU rows")

  exp_active_c, exp_susp_c = expected_comparisons()
  if (
    meas["active_comparisons_count"] != len(exp_active_c)
    or meas["suspended_d_comparisons_count"] != len(exp_susp_c)
    or meas["active_comparisons"] != exp_active_c
    or meas["suspended_d_comparisons"] != exp_susp_c
  ):
    raise CaptureError("input_error", "Route A comparisons differ from authoritative 41+17=58 W7 v2 rules")

  sampling = fields(
    meas["sampling"],
    {
      "temperatures",
      "repetition_ids",
      "pair",
      "total_pairs",
      "aggregation",
      "steady_block_ids",
      "steady_rows",
      "retain_all_samples_and_regressions",
    },
    "Route A sampling",
  )
  if (
    sampling["temperatures"] != ["cold", "warm"]
    or sampling["repetition_ids"] != [1, 2, 3]
    or sampling["pair"] != ["normal", "passive"]
    or sampling["total_pairs"] != 222
    or sampling["steady_block_ids"] != list(range(4, 12))
    or set(sampling["steady_rows"]) != DENSE_STEADY_ROWS
    or sampling["retain_all_samples_and_regressions"] is not True
  ):
    raise CaptureError("input_error", "Route A sampling rules differ from W7 v2")

  func = fields(
    doc["functional_matrix"], {"schema", "rows", "ats", "g1_gates", "w6_release_pins"}, "functional_matrix"
  )
  floor = functional.requirements()
  if (
    func["schema"] != floor["schema"]
    or func["rows"] != list(floor["rows"])
    or func["ats"] != sorted(floor["at"])
    or func["g1_gates"] != ["G1", "G1_cu"]
  ):
    raise CaptureError(
      "input_error", "Route A functional matrix differs from authoritative 24-row / 11-AT floor"
    )

  peak = fields(
    doc["peak_calibration"],
    {
      "programs_count",
      "programs",
      "campaigns",
      "historical_reference_gaps",
      "forbid_theoretical_peak_as_measured",
      "utilization_evaluated",
    },
    "peak_calibration",
  )
  exp_programs = [p.name for p in peak_plan.PROGRAMS]
  if (
    peak["programs_count"] != 16
    or peak["programs"] != exp_programs
    or peak["forbid_theoretical_peak_as_measured"] is not True
    or peak["utilization_evaluated"] is not False
  ):
    raise CaptureError(
      "input_error", "Route A peak calibration differs from 16-program non-utilization scope"
    )
  campaigns = fields(peak["campaigns"], {"peak_p", "peak_q"}, "peak_calibration.campaigns")
  if campaigns["peak_p"] != {"launch_policy": "dispatch_order", "cases": 24} or campaigns["peak_q"] != {
    "launch_policy": "after_peer_input",
    "cases": 24,
  }:
    raise CaptureError("input_error", "Route A peak campaigns must specify both 24-case P and Q policies")

  return doc, digest_hex


def active_row_specs(temperature: str) -> dict[str, WorkloadRow]:
  """All 37 non-D rows keyed strictly by canonical ROW_IDS string (suite/row_name)."""
  if temperature not in ("cold", "warm"):
    raise CaptureError("input_error", f"invalid temperature: {temperature!r}")
  rows: dict[str, WorkloadRow] = {}
  for suite in (*WORKLOAD_SUITES, "ablation"):
    plan = ablation.ablation_rows(temperature) if suite == "ablation" else workload_rows(suite, temperature)
    for row in plan:
      key = f"{suite}/{row.name}"
      if key in rows:
        raise CaptureError("input_error", f"duplicate canonical row id: {key}")
      rows[key] = row
  expected = expected_non_d_rows()
  if set(rows) != set(expected):
    raise CaptureError("input_error", "assembled non-D rows differ from authoritative 37 ROW_IDS")
  return {k: rows[k] for k in expected}


def verify_unified_builds(
  builds_dir: Path,
  *,
  expected_tree: str | None = None,
  require_transport: bool = False,
  root: Path = REPO_ROOT,
) -> tuple[str, dict[str, dict[str, Any]]]:
  """Authenticate all 8 execution builds (+ optional transport) against ONE unified work_tree_digest."""
  image_tag = json_object(root / "hardware/coral_nexus/env/image.lock")["tag"]
  names = list(EXECUTION_PROVIDERS) + (["transport"] if require_transport else [])
  trees: set[str] = set()
  builds_meta: dict[str, dict[str, Any]] = {}
  for name in names:
    folder = builds_dir / name
    meta_path = folder / "build_meta.json"
    lib_path = folder / "libcn_cosim.so"
    readback_path = folder / "provider_readback.json"
    manifest_path = folder / "work/materialize_manifest.json"
    for member in (meta_path, lib_path, readback_path, manifest_path):
      if not member.is_file() or member.is_symlink():
        raise CaptureError("INCOMPLETE", f"{name}: missing or symlinked build artifact {member.name}")
    receipt = json_object(meta_path)
    readback = json_object(readback_path)
    mat = json_object(manifest_path)
    lib_sha = sha(lib_path)
    mat_sha = sha(manifest_path)
    meta_sha = sha(meta_path)
    tree_digest = hex_id(mat.get("work_tree_digest"), f"{name} work_tree_digest")
    if (
      receipt.get("schema") != "cn_cosim_build/v1"
      or receipt.get("mutation") is not None
      or receipt.get("library_sha256") != lib_sha
      or receipt.get("materialize_manifest_sha256") != mat_sha
      or receipt.get("provider_readback") != readback
      or readback.get("dlopen") != "ok"
      or receipt.get("image") != image_tag
      or not isinstance(receipt.get("offline"), dict)
      or receipt["offline"].get("network") != "none"
    ):
      raise CaptureError("input_error", f"{name}: invalid build receipt, readback, image or offline lock")
    trees.add(tree_digest)
    builds_meta[name] = {
      "build_sha256": meta_sha,
      "library_sha256": lib_sha,
      "materialize_manifest_sha256": mat_sha,
      "work_tree_digest": tree_digest,
      "target": receipt.get("target"),
    }
  if len(trees) != 1:
    raise CaptureError("input_error", f"builds span multiple materializations: {sorted(trees)}")
  unified_tree = trees.pop()
  if expected_tree is not None and unified_tree != expected_tree:
    raise CaptureError("input_error", f"build tree {unified_tree} != expected {expected_tree}")
  return unified_tree, builds_meta


def bind_abc_trial(item: PreparedRow, prereg_sha256: str, repetition: int) -> PreparedRow:
  """Bind Route A prereg & repetition inside scenario without measurement or threshold keys."""
  if type(repetition) is not int or repetition not in (1, 2, 3):
    raise CaptureError("input_error", f"invalid Route A repetition: {repetition!r}")
  pin = hex_id(prereg_sha256, "abc facts prereg")
  scenario = item.identity["scenario"]
  if (
    item.identity.get("threshold_registration_sha256") is not None
    or "measurement" in item.identity
    or "rvv_trial" in scenario
  ):
    raise CaptureError(
      "input_error", "Route A facts_only trial cannot carry thresholds, measurement or rvv_trial"
    )
  updated = replace(
    item,
    identity=item.identity
    | {"scenario": scenario | {"abc_facts_registration_sha256": pin, "repetition": repetition}},
  )
  if "n1_pe_schema" in updated.identity["scenario"]:
    n1_pe_bound(updated)
  return updated


@dataclass(frozen=True, slots=True)
class AbcStudy:
  tree_sha256: str
  builds_meta: dict[str, dict[str, Any]]
  inputs: dict[str, Any]
  items: dict[tuple[str, str], PreparedRow]
  controls: dict[str, obs.ComparisonRow]


def prepare_abc_study(
  builds_dir: Path,
  packages_dir: Path,
  batch: str,
  prereg_sha256: str,
  *,
  include_n1_pe: bool = True,
  root: Path = REPO_ROOT,
) -> AbcStudy:
  """Prepare all 37 x 2 (cold/warm) A/B/C rows on one unified 8-build tree with cold/warm invariance."""
  hex_id(batch, "Route A batch", 32)
  hex_id(prereg_sha256, "Route A prereg")
  unified_tree, builds_meta = verify_unified_builds(builds_dir, root=root)
  plans = {temp: active_row_specs(temp) for temp in ("cold", "warm")}
  inv = inventory(builds_dir, packages_dir, tuple(plans["cold"].values()))
  if inv["tree_sha256"] != unified_tree:
    raise CaptureError("input_error", "workload inventory tree_sha256 differs from 8-build unified tree")
  for provider, digest_hex in inv["builds"].items():
    if builds_meta[provider]["build_sha256"] != digest_hex:
      raise CaptureError("input_error", f"inventory build digest mismatch for {provider}")

  items: dict[tuple[str, str], PreparedRow] = {}
  controls: dict[str, obs.ComparisonRow] = {}
  n1_set = set(expected_n1_pe_rows())
  cold_programs: dict[str, dict[str, Any]] = {}
  cold_resources: dict[str, dict[str, Any]] = {}

  for temp in ("cold", "warm"):
    plan = plans[temp]
    for row_id, row in plan.items():
      item = prepare_row(row, builds_dir, packages_dir, inv, batch)
      if include_n1_pe and row_id in n1_set:
        item = with_n1_pe(item)
      items[row_id, temp] = item
      current = subject.control(item)
      if controls.setdefault(row_id, current) != current:
        raise CaptureError("input_error", f"inconsistent cold/warm problem for {row_id}")
      prog = subject._programs(item)
      res = subject._resources(item)
      if temp == "cold":
        cold_programs[row_id] = prog
        cold_resources[row_id] = res
      else:
        if not same_json(prog, cold_programs[row_id]):
          raise CaptureError("input_error", f"cold/warm programs differ for {row_id}")
        if not same_json(res, cold_resources[row_id]):
          raise CaptureError("input_error", f"cold/warm resources differ for {row_id}")
    ablation.check_programs(
      {row.name: items[row_id, temp] for row_id, row in plan.items() if row_id.startswith("ablation/")}
    )

  active_comps, _ = expected_comparisons()
  for pair in active_comps:
    if controls[pair["baseline"]] != controls[pair["candidate"]]:
      raise CaptureError("input_error", f"unequal controls for {pair['axis']}")

  return AbcStudy(unified_tree, builds_meta, inv, items, controls)


def required_abc_files(item: PreparedRow) -> set[str]:
  """Exact expected raw files for one normal/passive Route A pair, extending with n1_pe.jsonl for B rows."""
  from hardware.coral_nexus.verification.checkers.cu_gate_samples_v2 import _required_files

  files = set(_required_files(item))
  if n1_pe_bound(item):
    files.add(f"passive/{N1_PE_FILE}")
  return files


def capture_abc_trial(item: PreparedRow, dest: Path, prereg_sha256: str, repetition: int) -> Path:
  """Capture one fresh normal/passive pair into an empty destination directory."""
  bound = bind_abc_trial(item, prereg_sha256, repetition)
  capture_pair(bound, dest)
  return dest
