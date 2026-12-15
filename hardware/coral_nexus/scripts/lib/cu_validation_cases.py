"""Coral Nexus v1 batch entry and independent W7 workload diagnostics."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parents[4]
DEFAULT_PREREG = Path("hardware/coral_nexus/verification/matrix/cu_prereg.yaml")
DEFAULT_FUNCTIONAL = Path("hardware/coral_nexus/verification/matrix/cu_functional.yaml")
CN_SCRIPT = Path("hardware/coral_nexus/scripts/cn.sh")
WORKLOAD_SUITES = ("dense_steady", "short_tail", "fused", "dual_contention", "rvv_steady")
CONFIGS_DIR = Path("hardware/coral_nexus/configs")
REQUIREMENTS_DOC = Path("design/coral_nexus_tile/Coral_Nexus_Tile_Compute_Utilization_Requirements.md")
LEGACY_PERF_CONTRACT = Path("hardware/coral_nexus/verification/contracts/perf_gates_contract_v1.yaml")
WHEELS_DIR = Path("out/coral_nexus/cache/cosim_wheels")

PREREG_SCHEMA = "cn_cu_prereg/v1"
FUNCTIONAL_SCHEMA = "cn_cu_functional/v1"
PLAN_SCHEMA = "cn_cu_validation_plan/v1"
RUNS_SCHEMA = "cn_cu_validation_runs/v1"
GRADE_SCHEMA = "cn_cu_validation_grade/v1"
GATES_INDEX_SCHEMA = "cn_cu_gates_inputs/v1"
# Mirrors the 需求、反例与责任映射 table of design/coral_nexus_compute_utilization/tasks.md.
AT_ROWS = (
  "AT-01",
  "AT-02",
  "AT-02a",
  "AT-02b",
  "AT-03",
  "AT-04",
  "AT-05",
  "AT-05a",
  "AT-06",
  "AT-07",
  "AT-08",
)

EXIT_INPUT_ERROR = 3
_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_PKG_ROOT_RE = re.compile(r"^((?:  )?package_root: ).*$", re.MULTILINE)
_THRESHOLD_KEYS = (
  "minimum_throughput_gain",
  "minimum_effective_mac_utilization",
  "maximum_short_tail_regression",
)
_SEAL_FILES = ("run_end.json", "report.json", "manifest.json")


class ValidationCaseError(ValueError):
  """Typed refusal for invalid inputs, drift, or missing approvals."""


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


def _no_dup_json_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
  out: dict[str, Any] = {}
  for k, v in pairs:
    if k in out:
      raise ValidationCaseError(f"duplicate JSON key: {k!r}")
    out[k] = v
  return out


def _sha256_file(path: Path) -> str:
  return hashlib.sha256(path.read_bytes()).hexdigest()


def _is_hex64(value: Any) -> bool:
  return isinstance(value, str) and bool(_HEX64.match(value))


def _is_int(value: Any) -> bool:
  return type(value) is int


def _is_nonneg_num(value: Any) -> bool:
  return type(value) in (int, float) and value >= 0


def _load_yaml_strict(path: Path, label: str) -> dict[str, Any]:
  if not path.is_file():
    raise ValidationCaseError(f"missing {label}: {path}")
  try:
    doc = yaml.load(path.read_bytes(), Loader=_StrictYamlLoader)
  except yaml.YAMLError as exc:
    raise ValidationCaseError(f"invalid YAML in {label}: {exc}") from exc
  if not isinstance(doc, dict):
    raise ValidationCaseError(f"{label} must be a YAML mapping")
  return doc


def _load_json_strict(path: Path, label: str) -> dict[str, Any]:
  if not path.is_file():
    raise ValidationCaseError(f"missing {label}: {path}")
  try:
    doc = json.loads(path.read_bytes(), object_pairs_hook=_no_dup_json_pairs)
  except (UnicodeDecodeError, json.JSONDecodeError) as exc:
    raise ValidationCaseError(f"invalid JSON in {label}: {exc}") from exc
  if not isinstance(doc, dict):
    raise ValidationCaseError(f"{label} must be a JSON object")
  return doc


def _write_json(path: Path, doc: Any) -> None:
  path.parent.mkdir(parents=True, exist_ok=True)
  path.write_text(json.dumps(doc, sort_keys=True, indent=2) + "\n", encoding="utf-8")


def _require_empty_out(out_dir: Path) -> None:
  if out_dir.exists():
    if not out_dir.is_dir():
      raise ValidationCaseError(f"output path is not a directory: {out_dir}")
    if any(out_dir.iterdir()):
      raise ValidationCaseError(f"refusing non-empty output directory: {out_dir}")


def _rel_posix(path: Path, base: Path) -> str:
  return Path(os.path.relpath(path.resolve(), start=base.resolve())).as_posix()


def _repo_rel(path: Path, root: Path) -> str:
  try:
    return path.resolve().relative_to(root.resolve()).as_posix()
  except ValueError as exc:
    raise ValidationCaseError(f"path outside repository root: {path}") from exc


def _resolve_plan_file(plan_arg: Path) -> Path:
  if plan_arg.is_dir():
    return plan_arg / "matrix.json"
  return plan_arg


def _require_same_bytes(supplied: Path, authoritative: Path, label: str) -> None:
  if not authoritative.is_file():
    raise ValidationCaseError(f"missing authoritative {label}: {authoritative}")
  if not supplied.is_file():
    raise ValidationCaseError(f"missing {label}: {supplied}")
  if supplied.read_bytes() != authoritative.read_bytes():
    raise ValidationCaseError(f"{label} differs from authoritative {authoritative.name}")


def _verify_pinned_digest(root: Path, rel_path: str, expected: Any, label: str) -> dict[str, str]:
  if not _is_hex64(expected):
    raise ValidationCaseError(f"invalid sha256 for {label}: {expected!r}")
  full = root / rel_path
  if not full.is_file():
    raise ValidationCaseError(f"missing pinned file for {label}: {rel_path}")
  actual = _sha256_file(full)
  if actual != expected:
    raise ValidationCaseError(f"digest drift for {label} ({rel_path}): expected {expected}, got {actual}")
  return {"path": Path(rel_path).as_posix(), "sha256": actual}


def _check_prereg_pins(root: Path, prereg: dict[str, Any]) -> dict[str, dict[str, str]]:
  pinned: dict[str, dict[str, str]] = {}
  pinned["requirements"] = _verify_pinned_digest(
    root, REQUIREMENTS_DOC.as_posix(), prereg.get("requirements_sha256"), "requirements_sha256"
  )
  pinned["legacy_perf_contract"] = _verify_pinned_digest(
    root,
    LEGACY_PERF_CONTRACT.as_posix(),
    prereg.get("legacy_perf_contract_sha256"),
    "legacy_perf_contract_sha256",
  )

  base_run = prereg.get("base_run")
  if not isinstance(base_run, dict):
    raise ValidationCaseError("cu_prereg.yaml missing base_run mapping")
  scenario_rel = base_run.get("scenario")
  oracle_rel = base_run.get("oracle")
  if not isinstance(scenario_rel, str) or not isinstance(oracle_rel, str):
    raise ValidationCaseError("base_run.scenario and base_run.oracle must be strings")
  pinned["base_run_scenario"] = _verify_pinned_digest(
    root, scenario_rel, base_run.get("scenario_sha256"), "base_run.scenario_sha256"
  )
  pinned["base_run_oracle"] = _verify_pinned_digest(
    root, oracle_rel, base_run.get("oracle_sha256"), "base_run.oracle_sha256"
  )

  variants = prereg.get("variants")
  if isinstance(variants, dict) and isinstance(variants.get("A"), dict):
    a_target = variants["A"].get("target")
    if "config_sha256" in base_run and isinstance(a_target, str):
      cfg_rel = (CONFIGS_DIR / f"{a_target}.yaml").as_posix()
      pinned["base_run_config"] = _verify_pinned_digest(
        root, cfg_rel, base_run.get("config_sha256"), "base_run.config_sha256"
      )

  wheels = base_run.get("wheels")
  if isinstance(wheels, dict):
    for wheel_name, expected in sorted(wheels.items()):
      if not _is_hex64(expected):
        raise ValidationCaseError(f"invalid sha256 for base_run.wheels.{wheel_name}: {expected!r}")
      wheel_rel = (WHEELS_DIR / str(wheel_name)).as_posix()
      if (root / wheel_rel).is_file():
        pinned[f"wheel:{wheel_name}"] = _verify_pinned_digest(
          root, wheel_rel, expected, f"base_run.wheels.{wheel_name}"
        )

  return pinned


def _registered_workloads(prereg: dict[str, Any]) -> list[str]:
  workloads = prereg.get("workloads", [])
  if not isinstance(workloads, list):
    raise ValidationCaseError("cu_prereg.yaml workloads must be a list")
  ids = [
    str(item["id"])
    for item in workloads
    if isinstance(item, dict) and isinstance(item.get("id"), str) and item["id"]
  ]
  return sorted(set(ids))


def _build_performance_section(
  prereg: dict[str, Any], cited_by_variant: dict[str, set[str]]
) -> dict[str, Any]:
  """v1 is functional-only: never produce approved or grant performance authority."""
  approval = prereg.get("approval")
  if not isinstance(approval, dict):
    raise ValidationCaseError("cu_prereg.yaml missing approval mapping")
  perf_state = approval.get("performance")
  if not isinstance(perf_state, str) or not perf_state:
    raise ValidationCaseError("approval.performance must be a non-empty string")
  required_raw = approval.get("required_before_candidate_measurement", [])
  if not isinstance(required_raw, list) or not all(isinstance(x, str) for x in required_raw):
    raise ValidationCaseError("approval.required_before_candidate_measurement must be a list of strings")

  threshold_vals = {k: approval.get(k) for k in _THRESHOLD_KEYS}
  thresholds_out: Any = "null" if all(v is None for v in threshold_vals.values()) else threshold_vals

  registered = _registered_workloads(prereg)
  variants = prereg.get("variants")
  if not isinstance(variants, dict):
    raise ValidationCaseError("cu_prereg.yaml missing variants mapping")
  workloads_without: dict[str, list[str]] = {
    str(v): [w for w in registered if w not in cited_by_variant.get(str(v), set())]
    for v in sorted(variants)
  }

  reason = (
    "v1 functional-only entry has no approved performance authority"
    if perf_state == "approved"
    else f"approval.performance is {perf_state}"
  )
  return {
    "status": "refused",
    "reason": reason,
    "required": list(required_raw),
    "thresholds": thresholds_out,
    "workloads_without_formal_program": workloads_without,
  }


def _validate_target(variant: str, gate: str, target: str, prereg_variants: dict[str, Any]) -> None:
  if variant in prereg_variants:
    spec = prereg_variants[variant]
    expected = spec.get("target") if isinstance(spec, dict) else None
    if expected != target:
      raise ValidationCaseError(f"row variant {variant!r} requires target {expected!r}, got {target!r}")
    return
  if variant == "N4" and gate in {"N4", "terminal"}:
    if target != "cu_c2_n4":
      raise ValidationCaseError(f"row variant 'N4' requires target 'cu_c2_n4', got {target!r}")
    return
  raise ValidationCaseError(f"row variant {variant!r} is not registered in cu_prereg.yaml")


def _binding_kernel_name(root: Path, binding_rel: str) -> str:
  doc = _load_yaml_strict(root / binding_rel, f"binding {binding_rel}")
  kernel = doc.get("kernel")
  if not isinstance(kernel, str) or not kernel:
    raise ValidationCaseError(f"binding {binding_rel} missing kernel name")
  return kernel


def _expand_plan(
  matrix_path: Path, func_path: Path, *, root: Path
) -> tuple[dict[str, Any], dict[str, Any]]:
  """Pure deterministic expansion from authoritative prereg + functional sources (no disk writes)."""
  _require_same_bytes(matrix_path, root / DEFAULT_PREREG, "cu_prereg.yaml")
  _require_same_bytes(func_path, root / DEFAULT_FUNCTIONAL, "cu_functional.yaml")

  prereg = _load_yaml_strict(matrix_path, "cu_prereg.yaml")
  if prereg.get("schema") != PREREG_SCHEMA:
    raise ValidationCaseError(f"expected schema {PREREG_SCHEMA!r}, got {prereg.get('schema')!r}")

  pinned_files = _check_prereg_pins(root, prereg)
  registered_workloads = set(_registered_workloads(prereg))
  base_scenario_rel = Path(prereg["base_run"]["scenario"]).as_posix()

  functional = _load_yaml_strict(func_path, "cu_functional.yaml")
  if functional.get("schema") != FUNCTIONAL_SCHEMA:
    raise ValidationCaseError(f"expected schema {FUNCTIONAL_SCHEMA!r}, got {functional.get('schema')!r}")

  required_gates = functional.get("required_gates")
  if not isinstance(required_gates, list) or not all(isinstance(g, str) for g in required_gates):
    raise ValidationCaseError("cu_functional.yaml missing required_gates list")

  raw_rows = functional.get("rows")
  if not isinstance(raw_rows, list) or not raw_rows:
    raise ValidationCaseError("cu_functional.yaml must contain a non-empty rows list")

  prereg_variants = prereg.get("variants")
  if not isinstance(prereg_variants, dict):
    raise ValidationCaseError("cu_prereg.yaml missing variants mapping")

  builds_map: dict[str, dict[str, Any]] = {}
  packages_map: dict[tuple[str, str], dict[str, Any]] = {}
  planned_rows: list[dict[str, Any]] = []
  seen_ids: set[str] = set()
  cited_by_variant: dict[str, set[str]] = {}

  for idx, item in enumerate(raw_rows):
    if not isinstance(item, dict):
      raise ValidationCaseError(f"functional row #{idx} must be a mapping")
    row_id = item.get("id")
    variant = item.get("variant")
    gate = item.get("gate")
    kind = item.get("kind")
    target = item.get("target")
    scenario_rel = item.get("scenario")
    pkg_list = item.get("packages")
    at_list = item.get("at")
    raw_native = item.get("native_vme", False)
    if not isinstance(raw_native, bool):
      raise ValidationCaseError(f"functional row #{idx}: native_vme must be a boolean")
    native_vme = raw_native
    sealed_case = item.get("sealed_case")
    workload = item.get("workload")

    if not all(isinstance(x, str) and x for x in (row_id, variant, gate, kind, target, scenario_rel)):
      raise ValidationCaseError(f"functional row #{idx} has missing/invalid string fields")
    assert isinstance(row_id, str)
    assert isinstance(variant, str)
    assert isinstance(gate, str)
    assert isinstance(kind, str)
    assert isinstance(target, str)
    assert isinstance(scenario_rel, str)

    if row_id in seen_ids:
      raise ValidationCaseError(f"duplicate row id: {row_id}")
    seen_ids.add(row_id)

    if kind not in {"cu_run", "legacy_run"}:
      raise ValidationCaseError(f"row {row_id}: invalid kind {kind!r}")
    if kind == "legacy_run" and (not isinstance(sealed_case, str) or not sealed_case):
      raise ValidationCaseError(f"legacy_run row {row_id} must declare sealed_case")

    if not isinstance(pkg_list, list) or not pkg_list or not all(isinstance(p, str) for p in pkg_list):
      raise ValidationCaseError(f"row {row_id}: packages must be a non-empty list of paths")
    if not isinstance(at_list, list) or not at_list or not all(isinstance(a, str) for a in at_list):
      raise ValidationCaseError(f"row {row_id}: at must be a non-empty list of AT IDs")
    unknown_at = [a for a in at_list if a not in AT_ROWS]
    if unknown_at:
      raise ValidationCaseError(f"row {row_id}: unknown AT row(s): {unknown_at}")
    if workload is not None:
      if not isinstance(workload, str) or workload not in registered_workloads:
        raise ValidationCaseError(f"row {row_id}: unregistered workload {workload!r}")
      cited_by_variant.setdefault(variant, set()).add(workload)
    if row_id.startswith("legacy_base_") and Path(scenario_rel).as_posix() != base_scenario_rel:
      raise ValidationCaseError(
        f"row {row_id}: must cite registered base_run.scenario {base_scenario_rel!r}, got {scenario_rel!r}"
      )

    _validate_target(variant, gate, target, prereg_variants)
    scenario_file = root / scenario_rel
    if not scenario_file.is_file():
      raise ValidationCaseError(f"row {row_id}: missing scenario {scenario_rel}")
    config_rel = (CONFIGS_DIR / f"{target}.yaml").as_posix()
    config_file = root / config_rel
    if not config_file.is_file():
      raise ValidationCaseError(f"row {row_id}: missing config {config_rel}")

    config_ref = {"path": config_rel, "sha256": _sha256_file(config_file)}
    scenario_ref = {"path": Path(scenario_rel).as_posix(), "sha256": _sha256_file(scenario_file)}

    if target not in builds_map:
      builds_map[target] = {
        "target": target,
        "config": config_ref,
        "native_vme": native_vme,
        "out": f"builds/{target}",
        "library": f"builds/{target}/libcn_cosim.so",
      }
    elif builds_map[target]["native_vme"] != native_vme:
      raise ValidationCaseError(f"conflicting native_vme flag for target {target}")

    binding_refs: list[dict[str, str]] = []
    for binding_rel in pkg_list:
      binding_file = root / binding_rel
      if not binding_file.is_file():
        raise ValidationCaseError(f"row {row_id}: missing binding {binding_rel}")
      kernel_name = _binding_kernel_name(root, binding_rel)
      b_ref = {"path": Path(binding_rel).as_posix(), "sha256": _sha256_file(binding_file)}
      binding_refs.append(b_ref)
      pkg_key = (target, b_ref["path"])
      if pkg_key not in packages_map:
        packages_map[pkg_key] = {
          "target": target,
          "binding": b_ref,
          "config": config_ref,
          "kernel": kernel_name,
          "package_root": f"packages/{target}",
          "out": f"packages/{target}/{kernel_name}",
        }

    row_entry: dict[str, Any] = {
      "id": row_id,
      "variant": variant,
      "configuration": gate,
      "kind": kind,
      "target": target,
      "scenario": scenario_ref,
      "bindings": binding_refs,
      "config": config_ref,
      "package_root": f"packages/{target}",
      "scenario_copy": f"scenarios/{row_id}.yaml",
      "run_dir": f"runs/{row_id}",
      "library": f"builds/{target}/libcn_cosim.so",
      "at": list(at_list),
    }
    if sealed_case is not None:
      row_entry["sealed_case"] = sealed_case
    if workload is not None:
      row_entry["workload"] = workload
    planned_rows.append(row_entry)

  performance = _build_performance_section(prereg, cited_by_variant)
  plan: dict[str, Any] = {
    "schema": PLAN_SCHEMA,
    "prereg": {"path": _repo_rel(matrix_path, root), "sha256": _sha256_file(matrix_path)},
    "functional": {"path": _repo_rel(func_path, root), "sha256": _sha256_file(func_path)},
    "pinned_files": pinned_files,
    "required_gates": list(required_gates),
    "builds": [builds_map[k] for k in sorted(builds_map)],
    "packages": [packages_map[k] for k in sorted(packages_map)],
    "rows": planned_rows,
    "performance": performance,
  }
  return plan, prereg


def prepare(
  matrix_path: Path,
  out_dir: Path,
  *,
  functional_path: Path | None = None,
  require_performance: bool = False,
  root: Path = REPO_ROOT,
) -> dict[str, Any]:
  """Validate prereg + functional rows and write deterministic matrix.json."""
  _require_empty_out(out_dir)
  func_path = functional_path if functional_path is not None else (root / DEFAULT_FUNCTIONAL)
  plan, _ = _expand_plan(matrix_path, func_path, root=root)
  if require_performance:
    raise ValidationCaseError(f"performance measurement refused: {plan['performance']['reason']}")
  out_dir.mkdir(parents=True, exist_ok=True)
  _write_json(out_dir / "matrix.json", plan)
  return plan


def _strict_equal(a: Any, b: Any) -> bool:
  if type(a) is not type(b):
    return False
  if isinstance(a, dict):
    return a.keys() == b.keys() and all(_strict_equal(a[k], b[k]) for k in a)
  if isinstance(a, list):
    return len(a) == len(b) and all(_strict_equal(x, y) for x, y in zip(a, b))
  return bool(a == b)


def _authenticate_plan(plan: dict[str, Any], root: Path, *, allow_offline_wheels: bool) -> dict[str, Any]:
  """Authenticate a loaded matrix.json against pure expansion from authoritative root sources."""
  if plan.get("schema") != PLAN_SCHEMA:
    raise ValidationCaseError(f"expected plan schema {PLAN_SCHEMA!r}, got {plan.get('schema')!r}")

  expected, prereg = _expand_plan(root / DEFAULT_PREREG, root / DEFAULT_FUNCTIONAL, root=root)

  if set(plan.keys()) != set(expected.keys()):
    raise ValidationCaseError("plan keys do not match authoritative expansion")

  root_resolved = root.resolve()
  for ref_key in ("prereg", "functional"):
    ref = plan.get(ref_key)
    if not isinstance(ref, dict) or set(ref.keys()) != {"path", "sha256"}:
      raise ValidationCaseError(f"plan.{ref_key} must have path and sha256")
    ref_path = ref["path"]
    if not isinstance(ref_path, str) or not ref_path or ref_path.startswith("/"):
      raise ValidationCaseError(f"plan.{ref_key}.path must be a relative path")
    resolved = (root / ref_path).resolve()
    try:
      rel_norm = resolved.relative_to(root_resolved).as_posix()
    except ValueError as exc:
      raise ValidationCaseError(f"plan.{ref_key}.path escapes repository root: {ref_path!r}") from exc
    if rel_norm != ref_path or not resolved.is_file():
      raise ValidationCaseError(f"plan.{ref_key}.path must resolve to an existing in-root file")
    if (
      ref["sha256"] != expected[ref_key]["sha256"] or _sha256_file(resolved) != expected[ref_key]["sha256"]
    ):
      raise ValidationCaseError(f"plan.{ref_key} sha256 does not match authoritative source")

  plan_pinned = plan.get("pinned_files")
  exp_pinned = expected["pinned_files"]
  if not isinstance(plan_pinned, dict):
    raise ValidationCaseError("plan.pinned_files must be an object")

  if not allow_offline_wheels:
    if not _strict_equal(plan_pinned, exp_pinned):
      raise ValidationCaseError("plan.pinned_files does not match authoritative expansion")
  else:
    wheels = prereg.get("base_run", {}).get("wheels")
    wheels_map: dict[str, str] = wheels if isinstance(wheels, dict) else {}
    for k, v in exp_pinned.items():
      if not _strict_equal(plan_pinned.get(k), v):
        raise ValidationCaseError(f"plan.pinned_files.{k} does not match authoritative expansion")
    for k, v in plan_pinned.items():
      if k in exp_pinned:
        continue
      if isinstance(k, str) and k.startswith("wheel:"):
        wname = k[len("wheel:") :]
        wsha = wheels_map.get(wname)
        expected_ref = {"path": (WHEELS_DIR / wname).as_posix(), "sha256": wsha}
        if wsha is not None and _strict_equal(v, expected_ref):
          continue
      raise ValidationCaseError(f"plan.pinned_files.{k} is not authorized by cu_prereg.yaml")

  for key in ("required_gates", "builds", "packages", "rows", "performance"):
    if not _strict_equal(plan.get(key), expected[key]):
      raise ValidationCaseError(f"plan.{key} does not match authoritative expansion")

  return expected


def _build_argv(out_rel: str, build: dict[str, Any]) -> list[str]:
  return [
    CN_SCRIPT.as_posix(),
    "build",
    "--config",
    build["config"]["path"],
    "--out",
    f"{out_rel}/{build['out']}",
  ]


def _package_argv(out_rel: str, pkg: dict[str, Any]) -> list[str]:
  return [
    CN_SCRIPT.as_posix(),
    "package",
    "--binding",
    pkg["binding"]["path"],
    "--config",
    pkg["config"]["path"],
    "--out",
    f"{out_rel}/{pkg['out']}",
  ]


def _cosim_argv(out_rel: str, row: dict[str, Any]) -> list[str]:
  return [
    CN_SCRIPT.as_posix(),
    "cosim",
    "--scenario",
    f"{out_rel}/{row['scenario_copy']}",
    "--backend",
    "rtl",
    "--rtl-tile-mask",
    "0x1",
    "--config",
    row["config"]["path"],
    "--library",
    f"{out_rel}/{row['library']}",
    "--out",
    f"{out_rel}/{row['run_dir']}",
  ]


def _expected_scenario_bytes(src: Path, new_pkg_root: str) -> bytes:
  text = src.read_text(encoding="utf-8")
  matches = _PKG_ROOT_RE.findall(text)
  if len(matches) != 1:
    raise ValidationCaseError(f"expected exactly 1 package_root line in {src}, found {len(matches)}")
  rewritten = _PKG_ROOT_RE.sub(lambda m: f"{m.group(1)}{new_pkg_root}", text, count=1)
  return rewritten.encode("utf-8")


def _rewrite_package_root(src: Path, dst: Path, new_pkg_root: str) -> str:
  data = _expected_scenario_bytes(src, new_pkg_root)
  dst.parent.mkdir(parents=True, exist_ok=True)
  dst.write_bytes(data)
  return hashlib.sha256(data).hexdigest()


def _exec_cmd(argv: list[str], *, cwd: Path, env_overrides: dict[str, str] | None = None) -> dict[str, Any]:
  env = os.environ.copy()
  env.pop("CN_BUILD_VME_NATIVE", None)
  if env_overrides:
    env.update(env_overrides)
  t0 = time.monotonic()
  proc = subprocess.run(argv, cwd=cwd, env=env, capture_output=True, text=True, check=False)
  duration_s = round(time.monotonic() - t0, 6)
  record: dict[str, Any] = {"argv": list(argv), "exit_code": proc.returncode, "duration_s": duration_s}
  if env_overrides:
    record["env"] = dict(env_overrides)
  return record


def _collect_run_digests(run_dir: Path, sealed_case: str | None) -> dict[str, str]:
  digests: dict[str, str] = {}
  search_dir = (run_dir / sealed_case) if (sealed_case and (run_dir / sealed_case).is_dir()) else run_dir
  for name in _SEAL_FILES:
    candidate = search_dir / name
    if candidate.is_file():
      digests[name] = _sha256_file(candidate)
  return digests


def run(plan_arg: Path, out_dir: Path, *, root: Path = REPO_ROOT) -> tuple[int, dict[str, Any]]:
  """Execute builds, packages, scenario copies, and cosim runs from a prepared plan."""
  _require_empty_out(out_dir)
  plan_file = _resolve_plan_file(plan_arg)
  plan = _load_json_strict(plan_file, "matrix.json")
  _authenticate_plan(plan, root, allow_offline_wheels=False)

  out_dir.mkdir(parents=True, exist_ok=True)
  out_rel_from_root = _rel_posix(out_dir, root)

  manifest: dict[str, Any] = {
    "schema": RUNS_SCHEMA,
    "plan": {"path": _rel_posix(plan_file, out_dir), "sha256": _sha256_file(plan_file)},
    "builds": [],
    "packages": [],
    "rows": [],
    "exit_code": 0,
  }

  for build in plan["builds"]:
    argv = _build_argv(out_rel_from_root, build)
    env_ov = {"CN_BUILD_VME_NATIVE": "1"} if build.get("native_vme") else None
    rec = _exec_cmd(argv, cwd=root, env_overrides=env_ov)
    rec["target"] = build["target"]
    rec["out"] = build["out"]
    lib_path = out_dir / build["library"]
    if lib_path.is_file():
      rec["library_sha256"] = _sha256_file(lib_path)
    manifest["builds"].append(rec)
    if rec["exit_code"] != 0:
      manifest["exit_code"] = rec["exit_code"]
      _write_json(out_dir / "manifest.json", manifest)
      return rec["exit_code"], manifest

  for pkg in plan["packages"]:
    argv = _package_argv(out_rel_from_root, pkg)
    rec = _exec_cmd(argv, cwd=root)
    rec["target"] = pkg["target"]
    rec["kernel"] = pkg["kernel"]
    rec["out"] = pkg["out"]
    manifest["packages"].append(rec)
    if rec["exit_code"] != 0:
      manifest["exit_code"] = rec["exit_code"]
      _write_json(out_dir / "manifest.json", manifest)
      return rec["exit_code"], manifest

  for row in plan["rows"]:
    scen_src = root / row["scenario"]["path"]
    scen_dst = out_dir / row["scenario_copy"]
    pkg_root_rel = f"{out_rel_from_root}/{row['package_root']}"
    scen_sha = _rewrite_package_root(scen_src, scen_dst, pkg_root_rel)

    argv = _cosim_argv(out_rel_from_root, row)
    rec = _exec_cmd(argv, cwd=root)
    rec["id"] = row["id"]
    rec["run_dir"] = row["run_dir"]
    rec["scenario_copy"] = {"path": row["scenario_copy"], "sha256": scen_sha}
    rec["digests"] = _collect_run_digests(out_dir / row["run_dir"], row.get("sealed_case"))
    manifest["rows"].append(rec)
    if rec["exit_code"] != 0:
      manifest["exit_code"] = rec["exit_code"]
      _write_json(out_dir / "manifest.json", manifest)
      return rec["exit_code"], manifest

  _write_json(out_dir / "manifest.json", manifest)
  return 0, manifest


def _validate_runs_manifest(
  runs_manifest: dict[str, Any], plan: dict[str, Any], plan_file: Path, runs_dir: Path, root: Path
) -> tuple[str, dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
  if runs_manifest.get("schema") != RUNS_SCHEMA:
    raise ValidationCaseError(
      f"expected runs manifest schema {RUNS_SCHEMA!r}, got {runs_manifest.get('schema')!r}"
    )

  m_plan = runs_manifest.get("plan")
  if not isinstance(m_plan, dict) or set(m_plan.keys()) != {"path", "sha256"}:
    raise ValidationCaseError("runs/manifest.json missing valid plan reference")
  if m_plan["path"] != _rel_posix(plan_file, runs_dir):
    raise ValidationCaseError(
      f"runs/manifest.json plan.path {m_plan['path']!r} != {_rel_posix(plan_file, runs_dir)!r}"
    )
  if m_plan["sha256"] != _sha256_file(plan_file):
    raise ValidationCaseError("runs/manifest.json plan.sha256 does not match matrix.json")

  overall_rc = runs_manifest.get("exit_code")
  if not _is_int(overall_rc):
    raise ValidationCaseError("runs/manifest.json exit_code must be an integer")

  m_builds = runs_manifest.get("builds")
  m_pkgs = runs_manifest.get("packages")
  m_rows = runs_manifest.get("rows")
  if not (isinstance(m_builds, list) and isinstance(m_pkgs, list) and isinstance(m_rows, list)):
    raise ValidationCaseError("runs/manifest.json builds/packages/rows must be lists")

  plan_builds: list[dict[str, Any]] = plan["builds"]
  plan_pkgs: list[dict[str, Any]] = plan["packages"]
  plan_rows: list[dict[str, Any]] = plan["rows"]

  if len(m_builds) > len(plan_builds) or len(m_pkgs) > len(plan_pkgs) or len(m_rows) > len(plan_rows):
    raise ValidationCaseError("runs/manifest.json contains extra build/package/row records")
  if not m_builds:
    raise ValidationCaseError("runs/manifest.json must contain at least one build record")
  if len(m_builds) < len(plan_builds) and (m_pkgs or m_rows):
    raise ValidationCaseError("runs/manifest.json has packages/rows after incomplete builds")
  if len(m_pkgs) < len(plan_pkgs) and m_rows:
    raise ValidationCaseError("runs/manifest.json has rows after incomplete packages")

  batch_out_rel = _repo_rel(runs_dir, root)
  all_cmds: list[dict[str, Any]] = []
  builds_by_target: dict[str, dict[str, Any]] = {}
  for idx, rec in enumerate(m_builds):
    if not isinstance(rec, dict):
      raise ValidationCaseError(f"runs/manifest.json builds[{idx}] must be an object")
    pb = plan_builds[idx]
    if rec.get("target") != pb["target"] or rec.get("out") != pb["out"]:
      raise ValidationCaseError(f"runs/manifest.json builds[{idx}] target/out mismatch")
    if rec.get("argv") != _build_argv(batch_out_rel, pb):
      raise ValidationCaseError(f"runs/manifest.json builds[{idx}] argv mismatch")
    expected_env = {"CN_BUILD_VME_NATIVE": "1"} if pb.get("native_vme") else None
    actual_env = rec.get("env")
    if expected_env is None and actual_env is not None:
      raise ValidationCaseError(f"runs/manifest.json builds[{idx}] unexpected env {actual_env!r}")
    if expected_env is not None and actual_env != expected_env:
      raise ValidationCaseError(f"runs/manifest.json builds[{idx}] env mismatch: {actual_env!r}")
    if not _is_int(rec.get("exit_code")) or not _is_nonneg_num(rec.get("duration_s")):
      raise ValidationCaseError(f"runs/manifest.json builds[{idx}] invalid exit_code/duration_s")
    if rec["exit_code"] == 0 and not _is_hex64(rec.get("library_sha256")):
      raise ValidationCaseError(f"runs/manifest.json builds[{idx}] missing valid library_sha256")
    builds_by_target[pb["target"]] = rec
    all_cmds.append(rec)

  for idx, rec in enumerate(m_pkgs):
    if not isinstance(rec, dict):
      raise ValidationCaseError(f"runs/manifest.json packages[{idx}] must be an object")
    pp = plan_pkgs[idx]
    if (
      rec.get("target") != pp["target"] or rec.get("kernel") != pp["kernel"] or rec.get("out") != pp["out"]
    ):
      raise ValidationCaseError(f"runs/manifest.json packages[{idx}] identity mismatch")
    if rec.get("argv") != _package_argv(batch_out_rel, pp):
      raise ValidationCaseError(f"runs/manifest.json packages[{idx}] argv mismatch")
    if rec.get("env") is not None:
      raise ValidationCaseError(f"runs/manifest.json packages[{idx}] unexpected env")
    if not _is_int(rec.get("exit_code")) or not _is_nonneg_num(rec.get("duration_s")):
      raise ValidationCaseError(f"runs/manifest.json packages[{idx}] invalid exit_code/duration_s")
    all_cmds.append(rec)

  rows_by_id: dict[str, dict[str, Any]] = {}
  for idx, rec in enumerate(m_rows):
    if not isinstance(rec, dict):
      raise ValidationCaseError(f"runs/manifest.json rows[{idx}] must be an object")
    pr = plan_rows[idx]
    if rec.get("id") != pr["id"] or rec.get("run_dir") != pr["run_dir"]:
      raise ValidationCaseError(f"runs/manifest.json rows[{idx}] identity mismatch")
    if rec.get("argv") != _cosim_argv(batch_out_rel, pr):
      raise ValidationCaseError(f"runs/manifest.json rows[{idx}] argv mismatch")
    if rec.get("env") is not None:
      raise ValidationCaseError(f"runs/manifest.json rows[{idx}] unexpected env")
    if not _is_int(rec.get("exit_code")) or not _is_nonneg_num(rec.get("duration_s")):
      raise ValidationCaseError(f"runs/manifest.json rows[{idx}] invalid exit_code/duration_s")
    scen_ref = rec.get("scenario_copy")
    if (
      not isinstance(scen_ref, dict)
      or scen_ref.get("path") != pr["scenario_copy"]
      or not _is_hex64(scen_ref.get("sha256"))
    ):
      raise ValidationCaseError(f"runs/manifest.json rows[{idx}] invalid scenario_copy")
    digests = rec.get("digests")
    if not isinstance(digests, dict):
      raise ValidationCaseError(f"runs/manifest.json rows[{idx}] digests must be an object")
    if rec["exit_code"] == 0:
      for seal_name in _SEAL_FILES:
        if not _is_hex64(digests.get(seal_name)):
          raise ValidationCaseError(f"runs/manifest.json rows[{idx}] missing valid {seal_name} digest")
    rows_by_id[pr["id"]] = rec
    all_cmds.append(rec)

  if overall_rc == 0:
    if len(m_builds) != len(plan_builds) or len(m_pkgs) != len(plan_pkgs) or len(m_rows) != len(plan_rows):
      raise ValidationCaseError("manifest claims exit_code 0 with missing builds/packages/rows")
    if any(c["exit_code"] != 0 for c in all_cmds):
      raise ValidationCaseError("manifest claims exit_code 0 despite nonzero command")
  else:
    if any(c["exit_code"] != 0 for c in all_cmds[:-1]):
      raise ValidationCaseError("manifest continued executing after a nonzero command")
    if all_cmds[-1]["exit_code"] != overall_rc:
      raise ValidationCaseError("manifest exit_code does not match stopping command exit_code")

  return batch_out_rel, builds_by_target, rows_by_id


def _evaluate_gates(index_path: Path) -> tuple[dict[str, Any], dict[str, int]]:
  root_str = str(REPO_ROOT)
  if root_str not in sys.path:
    sys.path.insert(0, root_str)
  from hardware.coral_nexus.verification import cu_gates

  return cu_gates.evaluate(index_path), cu_gates.EXIT_CODES


def grade(
  plan_arg: Path, runs_dir: Path, out_dir: Path, *, root: Path = REPO_ROOT
) -> tuple[int, dict[str, Any]]:
  """Build cu_gates index from authenticated plan + runs, evaluate via cu_gates, write report.json."""
  _require_empty_out(out_dir)
  plan_file = _resolve_plan_file(plan_arg)
  plan = _load_json_strict(plan_file, "matrix.json")
  _authenticate_plan(plan, root, allow_offline_wheels=True)

  runs_manifest_file = runs_dir / "manifest.json"
  runs_manifest = _load_json_strict(runs_manifest_file, "runs/manifest.json")
  batch_out_rel, manifest_builds, manifest_rows = _validate_runs_manifest(
    runs_manifest, plan, plan_file, runs_dir, root
  )

  out_dir.mkdir(parents=True, exist_ok=True)
  index_rows: list[dict[str, Any]] = []
  input_rows: list[dict[str, Any]] = []
  synthetic_rows: dict[str, dict[str, Any]] = {}
  lib_sha_cache: dict[Path, str | None] = {}
  batch_rc: int = runs_manifest["exit_code"]

  def _cached_lib_sha(lib_path: Path) -> str | None:
    if lib_path not in lib_sha_cache:
      lib_sha_cache[lib_path] = _sha256_file(lib_path) if lib_path.is_file() else None
    return lib_sha_cache[lib_path]

  def _make_unindexed_row(row: dict[str, Any], verdict: str, reason: str) -> dict[str, Any]:
    return {
      "id": row["id"],
      "configuration": row["configuration"],
      "kind": row["kind"],
      "verdict": verdict,
      "grade": "N/A",
      "levels": {"E0": False, "E1": False, "E2": False, "E3": "NOT_EVALUATED"},
      "reasons": [reason],
    }

  for row in plan["rows"]:
    kind = row["kind"]
    run_rel_in_runs = Path(row["run_dir"])
    sealed_case: str | None = None
    if kind == "legacy_run":
      sc = row.get("sealed_case")
      if not isinstance(sc, str) or not sc:
        raise ValidationCaseError(f"legacy_run row {row['id']} missing sealed_case in plan")
      sealed_case = sc
      run_rel_in_runs = run_rel_in_runs / sealed_case

    m_row = manifest_rows.get(row["id"])
    m_build = manifest_builds.get(row["target"])
    row_completed = m_row is not None and m_row["exit_code"] == 0
    build_completed = m_build is not None and m_build["exit_code"] == 0

    run_dir_abs = runs_dir / run_rel_in_runs
    run_end_abs = run_dir_abs / "run_end.json"
    scen_abs = runs_dir / row["scenario_copy"]
    lib_abs = runs_dir / row["library"]

    if m_row is not None and scen_abs.is_file():
      expected_scen_bytes = _expected_scenario_bytes(
        root / row["scenario"]["path"], f"{batch_out_rel}/{row['package_root']}"
      )
      actual_scen_bytes = scen_abs.read_bytes()
      if actual_scen_bytes != expected_scen_bytes:
        raise ValidationCaseError(f"row {row['id']}: scenario copy differs from package_root-only rewrite")
      if hashlib.sha256(actual_scen_bytes).hexdigest() != m_row["scenario_copy"]["sha256"]:
        raise ValidationCaseError(f"row {row['id']}: scenario copy sha256 differs from runs/manifest.json")

    in_row: dict[str, Any] = {
      "id": row["id"],
      "run_end": {
        "path": _rel_posix(run_end_abs, out_dir),
        "sha256": _sha256_file(run_end_abs) if (row_completed and run_end_abs.is_file()) else None,
      },
      "scenario": {
        "path": _rel_posix(scen_abs, out_dir),
        "sha256": _sha256_file(scen_abs) if (m_row is not None and scen_abs.is_file()) else None,
      },
    }
    if kind != "legacy_run":
      in_row["library"] = {
        "path": _rel_posix(lib_abs, out_dir),
        "sha256": _cached_lib_sha(lib_abs) if build_completed else None,
      }
    input_rows.append(in_row)

    if not row_completed:
      if m_row is None:
        synthetic_rows[row["id"]] = _make_unindexed_row(
          row, "INCOMPLETE", f"unexecuted: batch stopped with exit_code {batch_rc}"
        )
      else:
        row_rc = m_row["exit_code"]
        v = "FAIL" if row_rc == 1 else "input_error" if row_rc == 3 else "INCOMPLETE"
        synthetic_rows[row["id"]] = _make_unindexed_row(row, v, f"batch stopped: cosim exited {row_rc}")
      continue

    assert m_row is not None
    digests = m_row["digests"]
    for seal_name in _SEAL_FILES:
      seal_file = run_dir_abs / seal_name
      if seal_file.is_file() and _sha256_file(seal_file) != digests[seal_name]:
        raise ValidationCaseError(f"row {row['id']}: {seal_name} sha256 differs from runs/manifest.json")

    if kind == "legacy_run":
      assert sealed_case is not None
      if not build_completed or m_build is None:
        raise ValidationCaseError(f"row {row['id']}: missing completed build for {row['target']}")
      actual_lib_sha = _cached_lib_sha(lib_abs)
      if actual_lib_sha is not None and actual_lib_sha != m_build["library_sha256"]:
        raise ValidationCaseError(f"row {row['id']}: legacy library sha256 differs from target build")
      case_manifest_file = run_dir_abs / "manifest.json"
      if case_manifest_file.is_file():
        case_manifest = _load_json_strict(case_manifest_file, f"{row['id']}/manifest.json")
        if "mode" in case_manifest:
          if case_manifest["mode"] != sealed_case:
            raise ValidationCaseError(
              f"row {row['id']}: legacy mode {case_manifest['mode']!r} != {sealed_case!r}"
            )
        elif case_manifest.get("case") != sealed_case:
          raise ValidationCaseError(
            f"row {row['id']}: legacy case {case_manifest.get('case')!r} != {sealed_case!r}"
          )
        if case_manifest.get("library_sha256") != m_build["library_sha256"]:
          raise ValidationCaseError(
            f"row {row['id']}: legacy manifest library_sha256 does not match target build"
          )
      if actual_lib_sha is None:
        synthetic_rows[row["id"]] = _make_unindexed_row(
          row, "INCOMPLETE", f"missing_library: {row['library']} absent for legacy_run"
        )
        continue
    elif not build_completed:
      synthetic_rows[row["id"]] = _make_unindexed_row(
        row, "INCOMPLETE", f"unexecuted: build for {row['target']} did not complete"
      )
      continue

    idx_row: dict[str, Any] = {
      "id": row["id"],
      "configuration": row["configuration"],
      "kind": kind,
      "run": {"path": _rel_posix(run_dir_abs, out_dir), "sha256": digests["run_end.json"]},
      "scenario": {"path": _rel_posix(scen_abs, out_dir), "sha256": m_row["scenario_copy"]["sha256"]},
    }
    if kind != "legacy_run":
      assert m_build is not None
      idx_row["library"] = {"path": _rel_posix(lib_abs, out_dir), "sha256": m_build["library_sha256"]}
    index_rows.append(idx_row)

  index_doc = {"schema": GATES_INDEX_SCHEMA, "required": list(plan["required_gates"]), "rows": index_rows}
  index_path = out_dir / "index.json"
  _write_json(index_path, index_doc)

  gate_result, exit_codes = _evaluate_gates(index_path)

  gate_rows_by_id: dict[str, dict[str, Any]] = {
    r["id"]: r for r in gate_result.get("rows", []) if isinstance(r, dict) and isinstance(r.get("id"), str)
  }
  all_rows: list[dict[str, Any]] = []
  ungraded_rows: list[dict[str, Any]] = []
  for row in plan["rows"]:
    rid = row["id"]
    if rid in gate_rows_by_id:
      all_rows.append(gate_rows_by_id[rid])
    else:
      ungraded = synthetic_rows.get(rid) or _make_unindexed_row(row, "INCOMPLETE", "missing gate result")
      all_rows.append(ungraded)
      ungraded_rows.append(ungraded)

  row_verdicts = {"PASS": 0, "FAIL": 0, "INCOMPLETE": 0, "input_error": 0}
  grade_counts: dict[str, int] = {}
  for g_row in all_rows:
    verdict = g_row.get("verdict")
    if verdict in row_verdicts:
      row_verdicts[verdict] += 1
    g = str(g_row.get("grade", "N/A"))
    grade_counts[g] = grade_counts.get(g, 0) + 1

  verdict_rank = {"PASS": 0, "INCOMPLETE": 1, "FAIL": 2, "input_error": 3}
  overall_verdict = str(gate_result["verdict"])
  for g_row in all_rows:
    v = str(g_row.get("verdict", "INCOMPLETE"))
    if verdict_rank.get(v, 1) > verdict_rank.get(overall_verdict, 0):
      overall_verdict = v
  if (batch_rc != 0 or ungraded_rows) and overall_verdict == "PASS":
    overall_verdict = "INCOMPLETE"

  at_map: dict[str, list[dict[str, Any]]] = {}
  all_rows_by_id = {r["id"]: r for r in all_rows}
  for row in plan["rows"]:
    g_row = all_rows_by_id[row["id"]]
    entry = {
      "id": row["id"],
      "verdict": g_row.get("verdict", "INCOMPLETE"),
      "grade": g_row.get("grade", "N/A"),
    }
    for at_id in row["at"]:
      at_map.setdefault(at_id, []).append(entry)

  at_rows: dict[str, dict[str, Any]] = {}
  for at_id in sorted(at_map):
    entries = at_map[at_id]
    verdicts = {e["verdict"] for e in entries}
    if "input_error" in verdicts:
      at_verdict = "input_error"
    elif "FAIL" in verdicts:
      at_verdict = "FAIL"
    elif "INCOMPLETE" in verdicts or verdicts != {"PASS"}:
      at_verdict = "INCOMPLETE"
    else:
      at_verdict = "PASS"
    at_rows[at_id] = {"verdict": at_verdict, "rows": entries}

  perf_out = dict(plan["performance"])
  perf_out["status"] = "not_measured"

  report: dict[str, Any] = {
    "schema": GRADE_SCHEMA,
    "verdict": overall_verdict,
    "gate": gate_result,
    "at_rows": at_rows,
    "at_rows_without_functional_row": [a for a in AT_ROWS if a not in at_rows],
    "denominators": {
      "rows": {**row_verdicts, "total": sum(row_verdicts.values())},
      "grades": dict(sorted(grade_counts.items())),
    },
    "performance": perf_out,
    "inputs": {
      "plan": {"path": _rel_posix(plan_file, out_dir), "sha256": _sha256_file(plan_file)},
      "runs_manifest": {
        "path": _rel_posix(runs_manifest_file, out_dir),
        "sha256": _sha256_file(runs_manifest_file),
      },
      "index": {"path": "index.json", "sha256": _sha256_file(index_path)},
      "rows": input_rows,
    },
  }
  if ungraded_rows:
    report["ungraded_rows"] = ungraded_rows
  _write_json(out_dir / "report.json", report)
  return exit_codes[overall_verdict], report


def _build_parser() -> argparse.ArgumentParser:
  parser = argparse.ArgumentParser(description=__doc__)
  sub = parser.add_subparsers(dest="command", required=True)

  p_prep = sub.add_parser("prepare", help="Validate prereg + functional rows and write matrix.json")
  p_prep.add_argument("--matrix", type=Path, required=True, help="Path to cu_prereg.yaml")
  p_prep.add_argument("--out", type=Path, required=True, help="Fresh plan output directory")
  p_prep.add_argument("--functional", type=Path, default=None, help="Path to cu_functional.yaml")
  p_prep.add_argument(
    "--require-performance",
    action="store_true",
    help="Exit 3 without writing a plan when approval.performance is not approved",
  )
  p_prep.add_argument("--root", type=Path, default=REPO_ROOT, help="Repository root override")

  p_run = sub.add_parser("run", help="Execute builds, packages, and cosim runs from a plan")
  p_run.add_argument("--plan", type=Path, required=True, help="Plan directory or matrix.json")
  p_run.add_argument("--out", type=Path, required=True, help="Fresh runs output directory")
  p_run.add_argument("--root", type=Path, default=REPO_ROOT, help="Repository root override")

  p_grade = sub.add_parser("grade", help="Evaluate runs through cu_gates and write report.json")
  p_grade.add_argument("--plan", type=Path, required=True, help="Plan directory or matrix.json")
  p_grade.add_argument("--runs", type=Path, required=True, help="Runs output directory")
  p_grade.add_argument("--out", type=Path, required=True, help="Fresh grade output directory")
  p_grade.add_argument("--root", type=Path, default=REPO_ROOT, help="Repository root override")

  p_work = sub.add_parser(
    "workloads", help="Capture or regrade the original-hardware W7 v2 diagnostic (not E3)"
  )
  p_work.add_argument(
    "--builds", type=Path, required=True, help="One verified build directory per provider"
  )
  p_work.add_argument("--packages", type=Path, required=True, help="Two-slot releases grouped by target")
  p_work.add_argument(
    "--suite",
    choices=(*WORKLOAD_SUITES, "ablation", "all"),
    default="all",
    help="all selects the five registered workloads; ablation runs the separate N3 and N1 controls",
  )
  p_work.add_argument("--temperature", choices=("cold", "warm"), default="cold")
  provenance = p_work.add_mutually_exclusive_group(required=True)
  provenance.add_argument(
    "--describe", action="store_true", help="Load and derive input pins; no DUT execution"
  )
  provenance.add_argument("--inputs-sha256", help="Externally verified build and release inventory digest")
  p_work.add_argument(
    "--out", type=Path, help="Fresh directory for collection or an existing capture for replay"
  )
  p_work.add_argument("--replay", action="store_true", help="Read-only regrade; never load the DUT")
  return parser


def main(argv: list[str] | None = None) -> int:
  args = _build_parser().parse_args(argv)
  try:
    if args.command == "workloads":
      if str(REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(REPO_ROOT))
      from hardware.coral_nexus.verification.checkers.test_cu_workloads import workloads_main

      return workloads_main(args)
    if args.command == "prepare":
      prepare(
        args.matrix,
        args.out,
        functional_path=args.functional,
        require_performance=args.require_performance,
        root=args.root,
      )
      return 0
    if args.command == "run":
      rc, _ = run(args.plan, args.out, root=args.root)
      return rc
    if args.command == "grade":
      rc, _ = grade(args.plan, args.runs, args.out, root=args.root)
      return rc
  except ValidationCaseError as exc:
    print(f"error: {exc}", file=sys.stderr)
    return EXIT_INPUT_ERROR
  return EXIT_INPUT_ERROR


if __name__ == "__main__":
  sys.exit(main())
