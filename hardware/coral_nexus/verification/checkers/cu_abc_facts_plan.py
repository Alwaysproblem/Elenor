"""Route A (A/B/C without D) facts_only pre-registration loader, external witness & study prep.

Preserves frozen W7 v1/v2 contracts untouched: no thresholds, E3 = NOT_EVALUATED, D suspended.
"""

from __future__ import annotations

import hashlib
import json
import stat
import time
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath
from typing import Any
from uuid import uuid4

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
  digest,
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
from pipeline_validator.package import PackageError, parse_strict

PREREG_SCHEMA = "cn_cu_prereg_abc_facts/v1"
PREREG_SHA256 = "ab5a564b7899267e905b16eeafe596da63fa2e56e5d02d11ba3209cb11297de6"
ENROLLMENT_SCHEMA = "cn_cu_abc_facts_enrollment/v1"
WITNESS_SCHEMA = "cn_cu_abc_facts_witness/v1"
INDEX_SCHEMA = "cn_cu_abc_facts_index/v1"
RECEIPT_SCHEMA = "cn_cu_abc_facts_receipt/v2"
GRADER_VERSION = "2.0.0"
PROVENANCE_MODES = frozenset(("pre_launch_witnessed", "archived_recomputable_only"))
DEFAULT_PREREG = H / "verification/matrix/cu_prereg_abc_facts_v1.yaml"
EXPECTED_AGGREGATION = "median_per_row_and_temperature_then_ratio_of_medians"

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
EXPECTED_PIN_PATHS: dict[str, str] = {
  "requirements": "design/coral_nexus_tile/Coral_Nexus_Tile_Compute_Utilization_Requirements.md",
  "observation_v2": "hardware/coral_nexus/verification/contracts/cu_perf_observation_contract_v2.yaml",
  "legacy_perf_contract": "hardware/coral_nexus/verification/contracts/perf_gates_contract_v1.yaml",
  "legacy_prereg": "hardware/coral_nexus/verification/matrix/cu_prereg.yaml",
  "functional_v1": "hardware/coral_nexus/verification/matrix/cu_functional.yaml",
}
EXPECTED_CONFIG_PIN_PATHS: dict[str, str] = {
  "cs1_c2": "hardware/coral_nexus/configs/cs1_c2.yaml",
  "cu_c2_n1": "hardware/coral_nexus/configs/cu_c2_n1.yaml",
  "cu_c2_n2": "hardware/coral_nexus/configs/cu_c2_n2.yaml",
  "cu_c2_n3": "hardware/coral_nexus/configs/cu_c2_n3.yaml",
  "cu_c2_n4": "hardware/coral_nexus/configs/cu_c2_n4.yaml",
}
EXPECTED_EXECUTION_PROVIDERS: dict[str, dict[str, Any]] = {
  "cs1_c2": {"config": "cs1_c2", "vme_native": True, "cu_r5": False, "cu_transport": False},
  "cu_c2_n1": {"config": "cu_c2_n1", "vme_native": False, "cu_r5": False, "cu_transport": False},
  "cu_c2_n2": {"config": "cu_c2_n2", "vme_native": False, "cu_r5": False, "cu_transport": False},
  "cu_c2_n3": {"config": "cu_c2_n3", "vme_native": False, "cu_r5": False, "cu_transport": False},
  "cu_c2_n4": {"config": "cu_c2_n4", "vme_native": False, "cu_r5": False, "cu_transport": False},
  "cu_exec_r5_n1": {"config": "cu_c2_n1", "vme_native": False, "cu_r5": True, "cu_transport": False},
  "cu_exec_r5_n2": {"config": "cu_c2_n2", "vme_native": False, "cu_r5": True, "cu_transport": False},
  "cu_exec_r5_n3": {"config": "cu_c2_n3", "vme_native": False, "cu_r5": True, "cu_transport": False},
}
EXPECTED_AUX_TRANSPORT: dict[str, Any] = {
  "config": "cs1_c2",
  "vme_native": False,
  "cu_r5": False,
  "cu_transport": True,
}
EXPECTED_AUX_STUB = "out/coral_nexus/cache/cn_abi_stub/libcn_cosim_stub.so"
EXPECTED_W6_RELEASE_PINS: dict[str, str] = {
  "cu_dual_chain": "f2ae180808b1081a7ec95847a13418d6b26dacec9045923a8c8bb7703804ebc3",
  "cu_pair_task": "4a118817fdafea9b090303e468755e4c3dddbe742d1440a3f3ddb71a5f2d73f3",
  "cu_pipeline3": "655017aac821cb042ec014c51e1f61e0645c2b76ff2861337e4ddb909092f639",
  "cu_quad": "afff7ef62ce1b75fa1e507c02cd8cbbba111f9467c87f7ad4d6589c3d8f68d67",
}
W6_FUNCTIONAL_RELEASE_PATHS: dict[str, tuple[str, str]] = {
  "dual_chain": ("cu_dual_chain", "packages/cu_dual_chain/release.yaml"),
  "u4a": ("cu_dual_chain", "packages/cu_dual_chain/release.yaml"),
  "pair": ("cu_pair_task", "packages/cu_pair_task/release.yaml"),
  "u4b": ("cu_pair_task", "packages/cu_pair_task/release.yaml"),
  "pipeline3": ("cu_pipeline3", "packages/cu_pipeline3/release.yaml"),
  "u4c": ("cu_pipeline3", "packages/cu_pipeline3/release.yaml"),
  "u4d": ("cu_pipeline3", "packages/cu_pipeline3/release.yaml"),
  "quad": ("cu_quad", "packages/cu_dual_chain/release.yaml"),
  "q4_ctx0_cancel": ("cu_quad", "packages/cu_dual_chain/release.yaml"),
  "q4_ctx1_cancel": ("cu_quad", "packages/cu_dual_chain/release.yaml"),
}
EXPECTED_BUILD_SPECS: dict[str, dict[str, Any]] = {
  "cs1_c2": {
    "target": "cs1_c2",
    "vme_native": True,
    "cu_transport": False,
    "bazel_target": "//sim/cabi:libcn_cosim_vme_c2.so",
    "flag": None,
  },
  "cu_c2_n1": {
    "target": "cu_c2_n1",
    "vme_native": False,
    "cu_transport": False,
    "bazel_target": "//sim/cabi:libcn_cosim_cu_exec_n1.so",
    "flag": "cu_exec_n1",
  },
  "cu_c2_n2": {
    "target": "cu_c2_n2",
    "vme_native": False,
    "cu_transport": False,
    "bazel_target": "//sim/cabi:libcn_cosim_cu_exec_n2.so",
    "flag": "cu_exec_n2",
  },
  "cu_c2_n3": {
    "target": "cu_c2_n3",
    "vme_native": False,
    "cu_transport": False,
    "bazel_target": "//sim/cabi:libcn_cosim_cu_exec_n3.so",
    "flag": "cu_exec_n3",
  },
  "cu_c2_n4": {
    "target": "cu_c2_n4",
    "vme_native": False,
    "cu_transport": False,
    "bazel_target": "//sim/cabi:libcn_cosim_cu_exec_n4.so",
    "flag": "cu_exec_n4",
  },
  "cu_exec_r5_n1": {
    "target": "cu_c2_n1",
    "vme_native": False,
    "cu_transport": False,
    "bazel_target": "//sim/cabi:libcn_cosim_cu_exec_r5_n1.so",
    "flag": "cu_exec_r5_n1",
  },
  "cu_exec_r5_n2": {
    "target": "cu_c2_n2",
    "vme_native": False,
    "cu_transport": False,
    "bazel_target": "//sim/cabi:libcn_cosim_cu_exec_r5_n2.so",
    "flag": "cu_exec_r5_n2",
  },
  "cu_exec_r5_n3": {
    "target": "cu_c2_n3",
    "vme_native": False,
    "cu_transport": False,
    "bazel_target": "//sim/cabi:libcn_cosim_cu_exec_r5_n3.so",
    "flag": "cu_exec_r5_n3",
  },
  "transport": {
    "target": "cs1_c2",
    "vme_native": False,
    "cu_transport": True,
    "bazel_target": "//sim/cabi:libcn_cosim_cu_c2.so",
    "flag": None,
  },
}
_BASE_STREAMS = ["manifest.json", "window.json", "boundary.json", "services.json", "retirements.jsonl"]
_PROBE_SIDECARS = [
  "arch_raw.jsonl",
  "issue_raw.jsonl",
  "probes.txt",
  "rvv_falu_uop.jsonl",
  "rvv_service.jsonl",
  "vme_region_raw.jsonl",
]
EXPECTED_OBSERVABILITY_FAMILIES: dict[str, dict[str, Any]] = {
  "dense_steady": {
    "base_streams": [*_BASE_STREAMS, "edges.jsonl"],
    "n1_pe_sidecar": [
      "dense_steady/B_serial",
      "dense_steady/B_dual_grouped",
      "dense_steady/B_dual_interleaved",
    ],
    "probe_sidecars": [],
  },
  "short_tail": {
    "base_streams": _BASE_STREAMS,
    "cu_edges_rows": [
      "short_tail/B_single",
      "short_tail/B_batch",
      "short_tail/C_single",
      "short_tail/C_batch",
    ],
    "n1_pe_sidecar": ["short_tail/B_single", "short_tail/B_batch"],
    "probe_sidecars": [*_PROBE_SIDECARS, "r5_entry.jsonl"],
  },
  "fused": {
    "base_streams": _BASE_STREAMS,
    "cu_edges_rows": ["fused/B_fused", "fused/C_fused"],
    "n1_pe_sidecar": ["fused/B_fused"],
    "probe_sidecars": _PROBE_SIDECARS,
  },
  "dual_contention": {
    "base_streams": _BASE_STREAMS,
    "cu_edges_rows": [
      "dual_contention/B_ctx0",
      "dual_contention/B_ctx1",
      "dual_contention/B_dual",
      "dual_contention/pool_control_ctx0",
      "dual_contention/pool_control_ctx1",
      "dual_contention/pool_control_dual",
      "dual_contention/C_ctx0",
      "dual_contention/C_ctx1",
      "dual_contention/C_dual",
    ],
    "n1_pe_sidecar": ["dual_contention/B_ctx0", "dual_contention/B_ctx1", "dual_contention/B_dual"],
    "probe_sidecars_legacy_a_only": _PROBE_SIDECARS,
  },
  "rvv_steady": {
    "base_streams": _BASE_STREAMS,
    "cu_edges_rows": [],
    "n1_pe_sidecar": [],
    "probe_sidecars": _PROBE_SIDECARS,
  },
  "ablation": {
    "base_streams": [*_BASE_STREAMS, "edges.jsonl"],
    "n1_pe_sidecar": ["ablation/B_serial", "ablation/B_buffered"],
    "probe_sidecars": [],
  },
}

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


def _exact_int(value: object, expected: int | None = None) -> bool:
  if type(value) is not int:
    return False
  return True if expected is None else value == expected


def _exact_int_list(value: object, expected: list[int]) -> bool:
  return isinstance(value, list) and all(type(v) is int for v in value) and value == expected


def _nonempty_str(value: object) -> bool:
  return isinstance(value, str) and bool(value.strip())


def _walk_no_symlink_regular(path: Path, label: str, *, missing_verdict: str = "input_error") -> Any:
  """Verify every component from / down to path has no symlink and final entry is a regular file."""
  abs_path = Path(path) if path.is_absolute() else Path.cwd() / path
  if ".." in abs_path.parts:
    raise CaptureError("input_error", f"non-canonical parent traversal in {label}: {path}")
  try:
    for parent in reversed(abs_path.parents):
      info = parent.lstat()
      if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise CaptureError("input_error", f"symlinked or non-directory ancestor in {label}: {parent}")
    final = abs_path.lstat()
  except OSError as exc:
    raise CaptureError(missing_verdict, f"missing or unreadable {label}: {path}") from exc
  if stat.S_ISLNK(final.st_mode) or not stat.S_ISREG(final.st_mode):
    raise CaptureError("input_error", f"symlinked or non-regular {label}: {path}")
  return final


def _read_regular_bytes(
  path: Path,
  label: str,
  *,
  seen_inodes: set[tuple[int, int]] | None = None,
  missing_verdict: str = "input_error",
) -> tuple[bytes, str]:
  """Single-read TOCTOU-free file reader with full-path symlink and optional inode-alias checks."""
  info = _walk_no_symlink_regular(path, label, missing_verdict=missing_verdict)
  if seen_inodes is not None:
    inode = (info.st_dev, info.st_ino)
    if inode in seen_inodes:
      raise CaptureError("input_error", f"hardlink-aliased {label}: {path}")
    seen_inodes.add(inode)
  try:
    raw = path.read_bytes()
  except OSError as exc:
    raise CaptureError(missing_verdict, f"unreadable {label}: {path}") from exc
  return raw, hashlib.sha256(raw).hexdigest()


def read_pinned_json(
  path: Path,
  expected_sha256: str | None,
  label: str,
  *,
  seen_inodes: set[tuple[int, int]] | None = None,
  missing_verdict: str = "input_error",
) -> tuple[dict[str, Any], str]:
  """Read a regular non-symlink JSON object once, pin its exact bytes, and parse strictly."""
  raw, actual = _read_regular_bytes(path, label, seen_inodes=seen_inodes, missing_verdict=missing_verdict)
  if expected_sha256 is not None:
    pin = hex_id(expected_sha256, f"{label} sha256")
    if actual != pin:
      raise CaptureError("input_error", f"{label} digest mismatch: {actual} != {pin}")
  try:
    parsed = parse_strict(raw.decode("utf-8"))
  except (UnicodeError, PackageError, ValueError, RecursionError) as exc:
    raise CaptureError("input_error", f"invalid JSON in {label}: {exc}") from exc
  if not isinstance(parsed, dict):
    raise CaptureError("input_error", f"{label} must be a JSON object")
  return parsed, actual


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


def _verify_pin(root: Path, ref: object, label: str, expected_path: str) -> str:
  entry = fields(ref, {"path", "sha256"}, label)
  if entry["path"] != expected_path:
    raise CaptureError(
      "input_error", f"unexpected path for {label}: {entry['path']!r} != {expected_path!r}"
    )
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


def compute_subject_sha256(tree_sha256: str, builds_meta: dict[str, dict[str, Any]]) -> str:
  """Recompute canonical subject_sha256 from verified unified materialization and 8 execution builds."""
  tree = hex_id(tree_sha256, "unified_tree_sha256")
  if set(EXECUTION_PROVIDERS) - set(builds_meta):
    raise CaptureError("input_error", "missing execution providers for subject_sha256 recomputation")
  return digest(
    {
      "tree_sha256": tree,
      "builds": {
        k: hex_id(builds_meta[k]["build_sha256"], f"{k}.build_sha256") for k in EXECUTION_PROVIDERS
      },
    }
  )


def load_prereg(
  path: Path = DEFAULT_PREREG, *, expected_sha256: str = PREREG_SHA256, root: Path = REPO_ROOT
) -> tuple[dict[str, Any], str]:
  """Load and strictly verify the Route A A/B/C facts_only preregistration YAML against laws & pin."""
  expected_pin = hex_id(expected_sha256, "expected_prereg_sha256")
  raw, digest_hex = _read_regular_bytes(path, "cu_prereg_abc_facts_v1.yaml", missing_verdict="input_error")
  try:
    doc = yaml.load(raw, Loader=_StrictYamlLoader)
  except yaml.YAMLError as exc:
    raise CaptureError("input_error", f"invalid YAML in cu_prereg_abc_facts_v1.yaml: {exc}") from exc
  if not isinstance(doc, dict):
    raise CaptureError("input_error", "cu_prereg_abc_facts_v1.yaml must be a YAML mapping")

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
  if not _nonempty_str(archive["branch"]) or not _nonempty_str(archive["tag"]):
    raise CaptureError("input_error", "invalid rvv_archive metadata")
  hex_id(archive["commit"], "rvv_archive commit", 40)

  pins = fields(
    doc["pins"],
    {"requirements", "observation_v2", "legacy_perf_contract", "legacy_prereg", "functional_v1", "configs"},
    "Route A pins",
  )
  for key, exp_path in EXPECTED_PIN_PATHS.items():
    actual = _verify_pin(root, pins[key], f"pins.{key}", exp_path)
    if key == "observation_v2" and actual != obs.CONTRACT_SHA256:
      raise CaptureError(
        "input_error", "observation_v2 pin differs from cu_perf_observation_v2.CONTRACT_SHA256"
      )
    if key == "functional_v1" and actual != functional._MATRIX_SHA:
      raise CaptureError("input_error", "functional_v1 pin differs from cu_gate_functional_v2._MATRIX_SHA")
  cfg_pins = fields(pins["configs"], set(EXPECTED_CONFIG_PIN_PATHS), "pins.configs")
  for cfg_name, exp_cfg_path in EXPECTED_CONFIG_PIN_PATHS.items():
    _verify_pin(root, cfg_pins[cfg_name], f"pins.configs.{cfg_name}", exp_cfg_path)

  providers = fields(doc["providers"], {"execution", "auxiliary_contracts_abi"}, "Route A providers")
  exec_provs = fields(providers["execution"], set(EXECUTION_PROVIDERS), "execution providers")
  for pname, expected_spec in EXPECTED_EXECUTION_PROVIDERS.items():
    entry = fields(
      exec_provs[pname], {"config", "vme_native", "cu_r5", "cu_transport"}, f"providers.execution.{pname}"
    )
    if not same_json(entry, expected_spec):
      raise CaptureError(
        "input_error", f"providers.execution.{pname} differs from expected spec: {entry} != {expected_spec}"
      )
  aux_abi = fields(providers["auxiliary_contracts_abi"], {"transport", "stub"}, "auxiliary_contracts_abi")
  aux_transport = fields(
    aux_abi["transport"],
    {"config", "vme_native", "cu_r5", "cu_transport"},
    "auxiliary_contracts_abi.transport",
  )
  if not same_json(aux_transport, EXPECTED_AUX_TRANSPORT) or aux_abi["stub"] != EXPECTED_AUX_STUB:
    raise CaptureError("input_error", "auxiliary_contracts_abi differs from expected transport/stub config")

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
    not _exact_int(meas["active_comparisons_count"], len(exp_active_c))
    or not _exact_int(meas["suspended_d_comparisons_count"], len(exp_susp_c))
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
  steady_rows = sampling["steady_rows"]
  if (
    sampling["temperatures"] != ["cold", "warm"]
    or not _exact_int_list(sampling["repetition_ids"], [1, 2, 3])
    or sampling["pair"] != ["normal", "passive"]
    or not _exact_int(sampling["total_pairs"], 222)
    or sampling["aggregation"] != EXPECTED_AGGREGATION
    or not _exact_int_list(sampling["steady_block_ids"], list(range(4, 12)))
    or not isinstance(steady_rows, list)
    or len(steady_rows) != len(DENSE_STEADY_ROWS)
    or set(steady_rows) != DENSE_STEADY_ROWS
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
  w6_pins = fields(
    func["w6_release_pins"], set(EXPECTED_W6_RELEASE_PINS), "functional_matrix.w6_release_pins"
  )
  for pin_name, exp_digest in EXPECTED_W6_RELEASE_PINS.items():
    if hex_id(w6_pins[pin_name], f"w6_release_pins.{pin_name}") != exp_digest:
      raise CaptureError(
        "input_error", f"functional_matrix.w6_release_pins.{pin_name} differs from expected W6 pin"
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
  gaps = peak["historical_reference_gaps"]
  if (
    not _exact_int(peak["programs_count"], 16)
    or peak["programs"] != exp_programs
    or not isinstance(gaps, list)
    or not gaps
    or any(not _nonempty_str(g) for g in gaps)
    or len(set(gaps)) != len(gaps)
    or peak["forbid_theoretical_peak_as_measured"] is not True
    or peak["utilization_evaluated"] is not False
  ):
    raise CaptureError(
      "input_error", "Route A peak calibration differs from 16-program non-utilization scope"
    )
  campaigns = fields(peak["campaigns"], {"peak_p", "peak_q"}, "peak_calibration.campaigns")
  if not same_json(campaigns["peak_p"], {"launch_policy": "dispatch_order", "cases": 24}) or not same_json(
    campaigns["peak_q"], {"launch_policy": "after_peer_input", "cases": 24}
  ):
    raise CaptureError("input_error", "Route A peak campaigns must specify both 24-case P and Q policies")

  obs_mat = fields(
    doc["observability_matrix"],
    {"never_sum_overlapping_resource_counts", "workload_families", "archived_historical_diagnostics"},
    "observability_matrix",
  )
  if (
    obs_mat["never_sum_overlapping_resource_counts"] is not True
    or not isinstance(obs_mat["workload_families"], dict)
    or not same_json(obs_mat["workload_families"], EXPECTED_OBSERVABILITY_FAMILIES)
    or not isinstance(obs_mat["archived_historical_diagnostics"], list)
    or not obs_mat["archived_historical_diagnostics"]
    or any(not _nonempty_str(x) for x in obs_mat["archived_historical_diagnostics"])
  ):
    raise CaptureError("input_error", "Route A observability_matrix differs from declared per-family rules")

  if digest_hex != expected_pin:
    raise CaptureError(
      "input_error", f"preregistration bytes differ from external pin: {digest_hex} != {expected_pin}"
    )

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
      if member.is_symlink():
        raise CaptureError("input_error", f"{name}: symlinked build artifact {member.name}")
      if not member.is_file():
        raise CaptureError("INCOMPLETE", f"{name}: missing build artifact {member.name}")
    receipt = json_object(meta_path)
    readback = json_object(readback_path)
    mat = json_object(manifest_path)
    lib_sha = sha(lib_path)
    mat_sha = sha(manifest_path)
    meta_sha = sha(meta_path)
    tree_digest = hex_id(mat.get("work_tree_digest"), f"{name} work_tree_digest")
    spec = EXPECTED_BUILD_SPECS[name]
    flag = spec["flag"]
    flag_ok = True if flag is None else receipt.get(flag) is True
    if (
      receipt.get("schema") != "cn_cosim_build/v1"
      or receipt.get("mutation") is not None
      or receipt.get("target") != spec["target"]
      or receipt.get("vme_native") is not spec["vme_native"]
      or receipt.get("cu_transport") is not spec["cu_transport"]
      or receipt.get("bazel_target") != spec["bazel_target"]
      or not _exact_int(receipt.get("context_count"), 2)
      or not flag_ok
      or receipt.get("library_sha256") != lib_sha
      or receipt.get("materialize_manifest_sha256") != mat_sha
      or receipt.get("provider_readback") != readback
      or readback.get("dlopen") != "ok"
      or receipt.get("image") != image_tag
      or not isinstance(receipt.get("offline"), dict)
      or receipt["offline"].get("network") != "none"
    ):
      raise CaptureError(
        "input_error", f"{name}: invalid build receipt, target/flags, readback, image or offline lock"
      )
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


def bind_abc_trial(
  item: PreparedRow,
  prereg_sha256: str,
  repetition: int,
  *,
  enrollment_sha256: str | None = None,
  launch_nonce: str | None = None,
  subject_sha256: str | None = None,
) -> PreparedRow:
  """Bind Route A prereg, repetition & optional pre-launch witness inside scenario."""
  if type(repetition) is not int or repetition not in (1, 2, 3):
    raise CaptureError("input_error", f"invalid Route A repetition: {repetition!r}")
  pin = hex_id(prereg_sha256, "abc facts prereg")
  pre_launch = (enrollment_sha256, launch_nonce, subject_sha256)
  if any(x is not None for x in pre_launch) and any(x is None for x in pre_launch):
    raise CaptureError(
      "input_error", "pre-launch trial binding requires enrollment, launch_nonce & subject"
    )
  scenario = item.identity["scenario"]
  if (
    item.identity.get("threshold_registration_sha256") is not None
    or "measurement" in item.identity
    or "rvv_trial" in scenario
  ):
    raise CaptureError(
      "input_error", "Route A facts_only trial cannot carry thresholds, measurement or rvv_trial"
    )
  extra: dict[str, Any] = {"abc_facts_registration_sha256": pin, "repetition": repetition}
  if enrollment_sha256 is not None and launch_nonce is not None and subject_sha256 is not None:
    extra["enrollment_sha256"] = hex_id(enrollment_sha256, "enrollment_sha256")
    extra["launch_nonce"] = hex_id(launch_nonce, "launch_nonce", 32)
    extra["subject_sha256"] = hex_id(subject_sha256, "subject_sha256")
  updated = replace(item, identity=item.identity | {"scenario": scenario | extra})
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


def capture_abc_trial(
  item: PreparedRow,
  dest: Path,
  prereg_sha256: str,
  repetition: int,
  *,
  enrollment_sha256: str | None = None,
  launch_nonce: str | None = None,
  subject_sha256: str | None = None,
  normal_nonce: str | None = None,
  passive_nonce: str | None = None,
) -> Path:
  """Capture one fresh normal/passive pair into an empty destination directory."""
  bound = bind_abc_trial(
    item,
    prereg_sha256,
    repetition,
    enrollment_sha256=enrollment_sha256,
    launch_nonce=launch_nonce,
    subject_sha256=subject_sha256,
  )
  capture_pair(bound, dest, normal_nonce=normal_nonce, passive_nonce=passive_nonce)
  return dest


@dataclass(frozen=True, slots=True)
class ExternalWitness:
  provenance: str
  prereg_sha256: str
  batch: str
  launch_nonce: str
  subject_sha256: str
  witness_sha256: str
  enrollment_sha256: str
  close_index_sha256: str
  enrolled_at: int | None
  closed_at: int | None
  enrolled_measurements: dict[tuple[str, str, int], tuple[str, str]]
  enrolled_functional: dict[str, Any]
  enrolled_peaks: dict[str, dict[str, Any]]
  peak_close_reports: dict[str, dict[str, str]]
  index_doc: dict[str, Any]


def _resolve_relative_outside(base_dir: Path, rel: object, forbidden_root: Path, label: str) -> Path:
  if not isinstance(rel, str) or not rel or "\\" in rel or "\x00" in rel:
    raise CaptureError("input_error", f"invalid {label} path")
  posix = PurePosixPath(rel)
  if posix.is_absolute() or not posix.parts or str(posix) != rel or ".." in posix.parts:
    raise CaptureError("input_error", f"{label} must be a canonical relative path: {rel!r}")
  candidate = base_dir / posix
  _walk_no_symlink_regular(candidate, label, missing_verdict="input_error")
  resolved_cand = candidate.resolve()
  if not resolved_cand.is_relative_to(base_dir.resolve()):
    raise CaptureError("input_error", f"{label} escapes witness directory")
  if resolved_cand.is_relative_to(forbidden_root):
    raise CaptureError("input_error", f"{label} must reside outside submitted archive directory")
  return candidate


def verify_external_witness(
  witness_path: Path,
  witness_sha256: str,
  index_path: Path,
  expected_prereg_sha256: str,
  *,
  seen_inodes: set[tuple[int, int]],
  now: int | None = None,
) -> ExternalWitness:
  """Authenticate external witness + external enrollment + closed index outside the submitted tree."""
  if not index_path.exists() and not index_path.is_symlink():
    raise CaptureError("INCOMPLETE", f"missing submitted index: {index_path}")
  _walk_no_symlink_regular(index_path, "Route A index", missing_verdict="INCOMPLETE")
  idx_root = index_path.resolve().parent

  _walk_no_symlink_regular(witness_path, "external witness", missing_verdict="input_error")
  if witness_path.resolve().is_relative_to(idx_root):
    raise CaptureError("input_error", "external witness must reside outside submitted archive directory")

  witness_doc, actual_witness_sha = read_pinned_json(
    witness_path, witness_sha256, "external witness", seen_inodes=seen_inodes, missing_verdict="input_error"
  )
  scan_route_a_policy(witness_doc, allow_null_thresholds=False, verdict="input_error")

  provenance = witness_doc.get("provenance")
  if provenance not in PROVENANCE_MODES:
    raise CaptureError("input_error", f"invalid witness provenance mode: {provenance!r}")
  base_witness_keys = {
    "schema",
    "provenance",
    "prereg_sha256",
    "batch",
    "launch_nonce",
    "subject_sha256",
    "enrollment_path",
    "enrollment_sha256",
    "close_index_sha256",
    "peak_close_reports",
  }
  expected_witness_keys = (
    base_witness_keys | {"enrolled_at", "closed_at"}
    if provenance == "pre_launch_witnessed"
    else base_witness_keys
  )
  fields(witness_doc, expected_witness_keys, "external witness")
  if witness_doc["schema"] != WITNESS_SCHEMA:
    raise CaptureError("input_error", f"unexpected witness schema: {witness_doc['schema']!r}")

  exp_prereg = hex_id(expected_prereg_sha256, "expected_prereg_sha256")
  if hex_id(witness_doc["prereg_sha256"], "witness.prereg_sha256") != exp_prereg:
    raise CaptureError("input_error", "witness prereg_sha256 differs from external prereg pin")
  batch = hex_id(witness_doc["batch"], "witness.batch", 32)
  launch_nonce = hex_id(witness_doc["launch_nonce"], "witness.launch_nonce", 32)
  if batch == launch_nonce:
    raise CaptureError("input_error", "witness batch and launch_nonce must be distinct")
  subject_sha = hex_id(witness_doc["subject_sha256"], "witness.subject_sha256")
  enrollment_sha = hex_id(witness_doc["enrollment_sha256"], "witness.enrollment_sha256")
  close_index_sha = hex_id(witness_doc["close_index_sha256"], "witness.close_index_sha256")

  enrolled_at: int | None = None
  closed_at: int | None = None
  if provenance == "pre_launch_witnessed":
    enrolled_at = witness_doc["enrolled_at"]
    closed_at = witness_doc["closed_at"]
    upper = int(time.time()) if now is None else now
    if (
      not _exact_int(enrolled_at)
      or not _exact_int(closed_at)
      or enrolled_at is None
      or closed_at is None
      or not (0 < enrolled_at < closed_at <= upper)
    ):
      raise CaptureError("input_error", "invalid pre_launch_witnessed enrolled_at/closed_at chronology")

  peak_case_names = {e.name for e in peak_plan.EXPERIMENTS}
  raw_peak_close = fields(witness_doc["peak_close_reports"], {"peak_p", "peak_q"}, "peak_close_reports")
  peak_close_reports: dict[str, dict[str, str]] = {}
  for camp in ("peak_p", "peak_q"):
    camp_map = fields(raw_peak_close[camp], peak_case_names, f"peak_close_reports.{camp}")
    peak_close_reports[camp] = {
      cname: hex_id(camp_map[cname], f"peak_close_reports.{camp}.{cname}")
      for cname in sorted(peak_case_names)
    }

  enrollment_path = _resolve_relative_outside(
    witness_path.parent, witness_doc["enrollment_path"], idx_root, "external enrollment"
  )
  enrollment_doc, actual_enr_sha = read_pinned_json(
    enrollment_path,
    enrollment_sha,
    "external enrollment",
    seen_inodes=seen_inodes,
    missing_verdict="input_error",
  )
  scan_route_a_policy(enrollment_doc, allow_null_thresholds=False, verdict="input_error")
  base_enr_keys = {
    "schema",
    "provenance",
    "prereg_sha256",
    "batch",
    "launch_nonce",
    "subject_sha256",
    "measurements",
    "functional",
    "peak_calibration",
  }
  expected_enr_keys = (
    base_enr_keys | {"enrolled_at"} if provenance == "pre_launch_witnessed" else base_enr_keys
  )
  fields(enrollment_doc, expected_enr_keys, "external enrollment")
  if (
    enrollment_doc["schema"] != ENROLLMENT_SCHEMA
    or enrollment_doc["provenance"] != provenance
    or enrollment_doc["prereg_sha256"] != exp_prereg
    or enrollment_doc["batch"] != batch
    or enrollment_doc["launch_nonce"] != launch_nonce
    or enrollment_doc["subject_sha256"] != subject_sha
  ):
    raise CaptureError("input_error", "external enrollment header differs from external witness")
  if provenance == "pre_launch_witnessed" and (
    not _exact_int(enrollment_doc["enrolled_at"]) or enrollment_doc["enrolled_at"] != enrolled_at
  ):
    raise CaptureError("input_error", "enrollment enrolled_at differs from witness enrolled_at")

  # Validate all 222 enrolled measurement pairs, 24 functional rows & 2x24 peak cases (global uniqueness)
  used_ids: set[str] = {batch, launch_nonce}
  expected_keys = {
    (r, t, rep) for r in expected_non_d_rows() for t in ("cold", "warm") for rep in (1, 2, 3)
  }
  raw_meas = enrollment_doc["measurements"]
  if not isinstance(raw_meas, list):
    raise CaptureError("input_error", "enrollment measurements must be a list")
  enrolled_measurements: dict[tuple[str, str, int], tuple[str, str]] = {}
  for entry in raw_meas:
    fields(entry, {"row", "temperature", "repetition", "normal_run", "passive_run"}, "enrolled measurement")
    row_id, temp, rep = entry["row"], entry["temperature"], entry["repetition"]
    if not isinstance(row_id, str) or temp not in ("cold", "warm") or type(rep) is not int:
      raise CaptureError("input_error", f"invalid enrolled measurement key: {(row_id, temp, rep)!r}")
    key = (row_id, temp, rep)
    if key not in expected_keys or key in enrolled_measurements:
      raise CaptureError("input_error", f"unexpected or duplicate enrolled measurement: {key}")
    normal_run = hex_id(entry["normal_run"], f"enrolled {key} normal_run", 32)
    passive_run = hex_id(entry["passive_run"], f"enrolled {key} passive_run", 32)
    for nonce in (normal_run, passive_run):
      if nonce in used_ids:
        raise CaptureError("input_error", f"reused nonce in external enrollment: {key}")
      used_ids.add(nonce)
    enrolled_measurements[key] = (normal_run, passive_run)
  if enrolled_measurements.keys() != expected_keys:
    raise CaptureError("input_error", "external enrollment missing required measurement pairs")

  floor = functional.requirements()
  raw_func = enrollment_doc["functional"]
  if not isinstance(raw_func, dict) or raw_func.keys() != floor["rows"].keys():
    raise CaptureError("input_error", "external functional enrollment row set differs from 24-row floor")
  func_identity = {
    "batch": batch,
    "subject_sha256": subject_sha,
    "registration_sha256": exp_prereg,
    "launch_nonce": launch_nonce,
  }
  enrolled_functional: dict[str, Any] = {}
  for fname, fspec in floor["rows"].items():
    enrolled_functional[fname] = functional._enroll(fspec, raw_func[fname], func_identity, used_ids)

  raw_peaks = fields(
    enrollment_doc["peak_calibration"], {"peak_p", "peak_q"}, "enrollment peak_calibration"
  )
  enrolled_peaks: dict[str, dict[str, Any]] = {}
  for camp in ("peak_p", "peak_q"):
    camp_doc = fields(raw_peaks[camp], {"batch", "inputs_sha256", "cases"}, f"enrollment peak.{camp}")
    camp_batch = hex_id(camp_doc["batch"], f"enrollment peak.{camp}.batch", 32)
    if camp_batch in used_ids:
      raise CaptureError("input_error", f"reused batch ID in enrollment peak.{camp}")
    used_ids.add(camp_batch)
    camp_inputs_sha = hex_id(camp_doc["inputs_sha256"], f"enrollment peak.{camp}.inputs_sha256")
    camp_cases_raw = fields(camp_doc["cases"], peak_case_names, f"enrollment peak.{camp}.cases")
    camp_cases: dict[str, dict[str, str]] = {}
    for cname in sorted(peak_case_names):
      c_ent = fields(
        camp_cases_raw[cname], {"normal_run", "passive_run"}, f"enrollment peak.{camp}.{cname}"
      )
      n_run = hex_id(c_ent["normal_run"], f"enrollment peak.{camp}.{cname}.normal_run", 32)
      p_run = hex_id(c_ent["passive_run"], f"enrollment peak.{camp}.{cname}.passive_run", 32)
      for nonce in (n_run, p_run):
        if nonce in used_ids:
          raise CaptureError("input_error", f"reused nonce in enrollment peak.{camp}.{cname}")
        used_ids.add(nonce)
      camp_cases[cname] = {"normal_run": n_run, "passive_run": p_run}
    enrolled_peaks[camp] = {"batch": camp_batch, "inputs_sha256": camp_inputs_sha, "cases": camp_cases}

  index_doc, actual_idx_sha = read_pinned_json(
    index_path, close_index_sha, "Route A index", seen_inodes=seen_inodes, missing_verdict="INCOMPLETE"
  )
  return ExternalWitness(
    provenance=provenance,
    prereg_sha256=exp_prereg,
    batch=batch,
    launch_nonce=launch_nonce,
    subject_sha256=subject_sha,
    witness_sha256=actual_witness_sha,
    enrollment_sha256=actual_enr_sha,
    close_index_sha256=actual_idx_sha,
    enrolled_at=enrolled_at,
    closed_at=closed_at,
    enrolled_measurements=enrolled_measurements,
    enrolled_functional=enrolled_functional,
    enrolled_peaks=enrolled_peaks,
    peak_close_reports=peak_close_reports,
    index_doc=index_doc,
  )


def create_pre_launch_enrollment(
  *,
  prereg_sha256: str,
  subject_sha256: str,
  functional_setups: dict[str, str],
  peak_inputs: dict[str, tuple[str, str]],
  out_path: Path,
  enrolled_at: int | None = None,
) -> tuple[dict[str, Any], str]:
  """Create a fresh pre-launch external enrollment document with globally unique nonces."""
  prereg_pin = hex_id(prereg_sha256, "prereg_sha256")
  subj = hex_id(subject_sha256, "subject_sha256")
  ts = int(time.time()) if enrolled_at is None else enrolled_at
  if not _exact_int(ts) or ts <= 0:
    raise CaptureError("input_error", "invalid enrolled_at timestamp")

  used: set[str] = set()

  def fresh_nonce() -> str:
    n = uuid4().hex
    while n in used or not n.strip("0"):
      n = uuid4().hex
    used.add(n)
    return n

  batch = fresh_nonce()
  launch_nonce = fresh_nonce()
  meas = [
    {
      "row": r,
      "temperature": t,
      "repetition": rep,
      "normal_run": fresh_nonce(),
      "passive_run": fresh_nonce(),
    }
    for r in expected_non_d_rows()
    for t in ("cold", "warm")
    for rep in (1, 2, 3)
  ]
  floor = functional.requirements()
  if functional_setups.keys() != floor["rows"].keys():
    raise CaptureError("input_error", "functional_setups must cover all 24 functional rows")
  func_enr = {
    fname: {
      "batch": batch,
      "subject_sha256": subj,
      "registration_sha256": prereg_pin,
      "launch_nonce": launch_nonce,
      "setup_sha256": hex_id(functional_setups[fname], f"{fname}.setup_sha256"),
      "runs": {rk: fresh_nonce() for rk in fspec["runs"]},
    }
    for fname, fspec in floor["rows"].items()
  }
  if set(peak_inputs) != {"peak_p", "peak_q"}:
    raise CaptureError("input_error", "peak_inputs must specify peak_p and peak_q (batch, inputs_sha256)")
  peak_enr: dict[str, Any] = {}
  for camp in ("peak_p", "peak_q"):
    p_batch, p_inputs_sha = peak_inputs[camp]
    p_batch = hex_id(p_batch, f"{camp}.batch", 32)
    if p_batch in used:
      raise CaptureError("input_error", f"duplicate peak batch ID: {camp}")
    used.add(p_batch)
    peak_enr[camp] = {
      "batch": p_batch,
      "inputs_sha256": hex_id(p_inputs_sha, f"{camp}.inputs_sha256"),
      "cases": {
        e.name: {"normal_run": fresh_nonce(), "passive_run": fresh_nonce()} for e in peak_plan.EXPERIMENTS
      },
    }

  doc: dict[str, Any] = {
    "schema": ENROLLMENT_SCHEMA,
    "provenance": "pre_launch_witnessed",
    "enrolled_at": ts,
    "prereg_sha256": prereg_pin,
    "batch": batch,
    "launch_nonce": launch_nonce,
    "subject_sha256": subj,
    "measurements": meas,
    "functional": func_enr,
    "peak_calibration": peak_enr,
  }
  out_path.parent.mkdir(parents=True, exist_ok=True)
  raw = (json.dumps(doc, indent=2, sort_keys=True) + "\n").encode("utf-8")
  out_path.write_bytes(raw)
  return doc, hashlib.sha256(raw).hexdigest()


def export_archive_snapshot_witness(index_path: Path, out_dir: Path) -> tuple[Path, str]:
  """Export an external archived_recomputable_only witness for a historical archive (never pre-launch)."""
  idx_root = index_path.resolve().parent
  out_resolved = out_dir.resolve()
  if out_resolved.is_relative_to(idx_root):
    raise CaptureError("input_error", "external witness output dir must reside outside archive directory")
  index_doc, close_idx_sha = read_pinned_json(
    index_path, None, "Route A index", missing_verdict="INCOMPLETE"
  )
  prereg_sha = hex_id(index_doc["prereg"]["sha256"], "index.prereg.sha256")
  batch = hex_id(index_doc["batch"], "index.batch", 32)
  launch_nonce = hex_id(index_doc["launch_nonce"], "index.launch_nonce", 32)
  subject_sha = hex_id(index_doc["subject_sha256"], "index.subject_sha256")

  meas_enr = [
    {
      "row": e["row"],
      "temperature": e["temperature"],
      "repetition": e["repetition"],
      "normal_run": e["normal_run"],
      "passive_run": e["passive_run"],
    }
    for e in index_doc["measurements"]
  ]
  func_enr = index_doc["functional"]["enrollment"]

  peak_enr: dict[str, Any] = {}
  peak_close_reports: dict[str, dict[str, str]] = {}
  for camp in ("peak_p", "peak_q"):
    cfg = index_doc["peak_calibration"][camp]
    inputs_doc, inputs_sha = read_pinned_json(
      idx_root / cfg["inputs_path"], cfg["inputs_sha256"], f"peak.{camp}.inputs"
    )
    camp_dir = idx_root / cfg["dir"]
    cases_enr: dict[str, dict[str, str]] = {}
    cases_close: dict[str, str] = {}
    for exp in peak_plan.EXPERIMENTS:
      rep_doc, rep_sha = read_pinned_json(camp_dir / exp.name / "report.json", None, f"{camp}/{exp.name}")
      runs = rep_doc["workload"]["runs"]
      cases_enr[exp.name] = {"normal_run": runs["normal"], "passive_run": runs["passive"]}
      cases_close[exp.name] = rep_sha
    peak_enr[camp] = {"batch": inputs_doc["batch"], "inputs_sha256": inputs_sha, "cases": cases_enr}
    peak_close_reports[camp] = cases_close

  out_dir.mkdir(parents=True, exist_ok=True)
  enr_path = out_dir / "enrollment.json"
  enr_doc = {
    "schema": ENROLLMENT_SCHEMA,
    "provenance": "archived_recomputable_only",
    "prereg_sha256": prereg_sha,
    "batch": batch,
    "launch_nonce": launch_nonce,
    "subject_sha256": subject_sha,
    "measurements": meas_enr,
    "functional": func_enr,
    "peak_calibration": peak_enr,
  }
  enr_bytes = (json.dumps(enr_doc, indent=2, sort_keys=True) + "\n").encode("utf-8")
  enr_path.write_bytes(enr_bytes)
  enr_sha = hashlib.sha256(enr_bytes).hexdigest()

  wit_path = out_dir / "witness.json"
  wit_doc = {
    "schema": WITNESS_SCHEMA,
    "provenance": "archived_recomputable_only",
    "prereg_sha256": prereg_sha,
    "batch": batch,
    "launch_nonce": launch_nonce,
    "subject_sha256": subject_sha,
    "enrollment_path": "enrollment.json",
    "enrollment_sha256": enr_sha,
    "close_index_sha256": close_idx_sha,
    "peak_close_reports": peak_close_reports,
  }
  wit_bytes = (json.dumps(wit_doc, indent=2, sort_keys=True) + "\n").encode("utf-8")
  wit_path.write_bytes(wit_bytes)
  return wit_path, hashlib.sha256(wit_bytes).hexdigest()
