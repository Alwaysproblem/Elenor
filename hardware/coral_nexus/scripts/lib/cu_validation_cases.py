"""Batch entry (prepare / run / grade) for Coral Nexus CU validation (T013)."""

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
DEFAULT_FUNCTIONAL = Path("hardware/coral_nexus/verification/matrix/cu_functional.yaml")
CN_SCRIPT = Path("hardware/coral_nexus/scripts/cn.sh")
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
_MISSING_REF_SHA256 = "0" * 64
_PKG_ROOT_RE = re.compile(r"^((?:  )?package_root: ).*$", re.MULTILINE)
_THRESHOLD_KEYS = (
  "minimum_throughput_gain",
  "minimum_effective_mac_utilization",
  "maximum_short_tail_regression",
)


class ValidationCaseError(ValueError):
  """Typed refusal for invalid inputs, drift, or missing approvals."""


def _sha256_file(path: Path) -> str:
  return hashlib.sha256(path.read_bytes()).hexdigest()


def _load_yaml_strict(path: Path, label: str) -> dict[str, Any]:
  if not path.is_file():
    raise ValidationCaseError(f"missing {label}: {path}")
  try:
    doc = yaml.safe_load(path.read_bytes())
  except yaml.YAMLError as exc:
    raise ValidationCaseError(f"invalid YAML in {label}: {exc}") from exc
  if not isinstance(doc, dict):
    raise ValidationCaseError(f"{label} must be a YAML mapping")
  return doc


def _load_json_strict(path: Path, label: str) -> dict[str, Any]:
  if not path.is_file():
    raise ValidationCaseError(f"missing {label}: {path}")
  try:
    doc = json.loads(path.read_bytes())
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


def _verify_pinned_digest(root: Path, rel_path: str, expected: Any, label: str) -> dict[str, str]:
  if not isinstance(expected, str) or not _HEX64.match(expected):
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

  approved = (
    perf_state == "approved"
    and not required_raw
    and all(v is not None for v in threshold_vals.values())
  )
  if approved:
    return {
      "status": "approved",
      "reason": "approval.performance is approved",
      "required": [],
      "thresholds": thresholds_out,
      "workloads_without_formal_program": workloads_without,
    }
  return {
    "status": "refused",
    "reason": f"approval.performance is {perf_state}",
    "required": list(required_raw),
    "thresholds": thresholds_out,
    "workloads_without_formal_program": workloads_without,
  }


def _validate_target(
  variant: str, gate: str, target: str, prereg_variants: dict[str, Any]
) -> None:
  if variant in prereg_variants:
    spec = prereg_variants[variant]
    expected = spec.get("target") if isinstance(spec, dict) else None
    if expected != target:
      raise ValidationCaseError(
        f"row variant {variant!r} requires target {expected!r}, got {target!r}"
      )
    return
  if variant == "N4" and gate in {"N4", "terminal"}:
    return
  raise ValidationCaseError(f"row variant {variant!r} is not registered in cu_prereg.yaml")


def _binding_kernel_name(root: Path, binding_rel: str) -> str:
  doc = _load_yaml_strict(root / binding_rel, f"binding {binding_rel}")
  kernel = doc.get("kernel")
  if not isinstance(kernel, str) or not kernel:
    raise ValidationCaseError(f"binding {binding_rel} missing kernel name")
  return kernel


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

  prereg = _load_yaml_strict(matrix_path, "cu_prereg.yaml")
  if prereg.get("schema") != PREREG_SCHEMA:
    raise ValidationCaseError(f"expected schema {PREREG_SCHEMA!r}, got {prereg.get('schema')!r}")

  pinned_files = _check_prereg_pins(root, prereg)
  registered_workloads = set(_registered_workloads(prereg))
  base_scenario_rel = Path(prereg["base_run"]["scenario"]).as_posix()
  func_path = functional_path if functional_path is not None else (root / DEFAULT_FUNCTIONAL)
  functional = _load_yaml_strict(func_path, "cu_functional.yaml")
  if functional.get("schema") != FUNCTIONAL_SCHEMA:
    raise ValidationCaseError(
      f"expected schema {FUNCTIONAL_SCHEMA!r}, got {functional.get('schema')!r}"
    )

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
    native_vme = bool(item.get("native_vme", False))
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
        f"row {row_id}: must cite registered base_run.scenario {base_scenario_rel!r},"
        f" got {scenario_rel!r}"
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
  if require_performance and performance["status"] != "approved":
    raise ValidationCaseError(f"performance measurement refused: {performance['reason']}")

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
  out_dir.mkdir(parents=True, exist_ok=True)
  _write_json(out_dir / "matrix.json", plan)
  return plan


def _verify_plan_digests(plan: dict[str, Any], root: Path) -> None:
  if plan.get("schema") != PLAN_SCHEMA:
    raise ValidationCaseError(f"expected plan schema {PLAN_SCHEMA!r}, got {plan.get('schema')!r}")

  for key in ("prereg", "functional"):
    ref = plan.get(key)
    if not isinstance(ref, dict) or not isinstance(ref.get("path"), str):
      raise ValidationCaseError(f"plan missing {key} reference")
    _verify_pinned_digest(root, ref["path"], ref.get("sha256"), f"plan.{key}")

  pinned = plan.get("pinned_files", {})
  if isinstance(pinned, dict):
    for name, ref in pinned.items():
      if isinstance(ref, dict) and isinstance(ref.get("path"), str):
        _verify_pinned_digest(root, ref["path"], ref.get("sha256"), f"pinned_files.{name}")

  for build in plan.get("builds", []):
    cfg = build["config"]
    _verify_pinned_digest(root, cfg["path"], cfg["sha256"], f"build.{build['target']}.config")

  for pkg in plan.get("packages", []):
    _verify_pinned_digest(root, pkg["binding"]["path"], pkg["binding"]["sha256"], "package.binding")
    _verify_pinned_digest(root, pkg["config"]["path"], pkg["config"]["sha256"], "package.config")

  for row in plan.get("rows", []):
    _verify_pinned_digest(
      root, row["scenario"]["path"], row["scenario"]["sha256"], f"row.{row['id']}.scenario"
    )
    _verify_pinned_digest(
      root, row["config"]["path"], row["config"]["sha256"], f"row.{row['id']}.config"
    )
    for binding in row["bindings"]:
      _verify_pinned_digest(
        root, binding["path"], binding["sha256"], f"row.{row['id']}.binding"
      )


def _rewrite_package_root(src: Path, dst: Path, new_pkg_root: str) -> str:
  text = src.read_text(encoding="utf-8")
  matches = _PKG_ROOT_RE.findall(text)
  if len(matches) != 1:
    raise ValidationCaseError(
      f"expected exactly 1 package_root line in {src}, found {len(matches)}"
    )
  rewritten = _PKG_ROOT_RE.sub(lambda m: f"{m.group(1)}{new_pkg_root}", text, count=1)
  dst.parent.mkdir(parents=True, exist_ok=True)
  dst.write_text(rewritten, encoding="utf-8")
  return _sha256_file(dst)


def _exec_cmd(
  argv: list[str], *, cwd: Path, env_overrides: dict[str, str] | None = None
) -> dict[str, Any]:
  env = os.environ.copy()
  if env_overrides:
    env.update(env_overrides)
  t0 = time.monotonic()
  proc = subprocess.run(argv, cwd=cwd, env=env, capture_output=True, text=True, check=False)
  duration_s = round(time.monotonic() - t0, 6)
  record: dict[str, Any] = {
    "argv": list(argv),
    "exit_code": proc.returncode,
    "duration_s": duration_s,
  }
  if env_overrides:
    record["env"] = dict(env_overrides)
  return record


def _collect_run_digests(run_dir: Path, sealed_case: str | None) -> dict[str, str]:
  digests: dict[str, str] = {}
  search_dir = (run_dir / sealed_case) if (sealed_case and (run_dir / sealed_case).is_dir()) else run_dir
  for name in ("run_end.json", "report.json", "manifest.json"):
    candidate = search_dir / name
    if candidate.is_file():
      digests[name] = _sha256_file(candidate)
  return digests


def run(plan_arg: Path, out_dir: Path, *, root: Path = REPO_ROOT) -> tuple[int, dict[str, Any]]:
  """Execute builds, packages, scenario copies, and cosim runs from a prepared plan."""
  _require_empty_out(out_dir)
  plan_file = _resolve_plan_file(plan_arg)
  plan = _load_json_strict(plan_file, "matrix.json")
  _verify_plan_digests(plan, root)

  out_dir.mkdir(parents=True, exist_ok=True)
  out_rel_from_root = _rel_posix(out_dir, root)
  cn_rel = CN_SCRIPT.as_posix()

  manifest: dict[str, Any] = {
    "schema": RUNS_SCHEMA,
    "plan": {"path": _rel_posix(plan_file, out_dir), "sha256": _sha256_file(plan_file)},
    "builds": [],
    "packages": [],
    "rows": [],
    "exit_code": 0,
  }

  for build in plan["builds"]:
    build_out_rel = f"{out_rel_from_root}/{build['out']}"
    argv = [cn_rel, "build", "--config", build["config"]["path"], "--out", build_out_rel]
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
    pkg_out_rel = f"{out_rel_from_root}/{pkg['out']}"
    argv = [
      cn_rel,
      "package",
      "--binding",
      pkg["binding"]["path"],
      "--config",
      pkg["config"]["path"],
      "--out",
      pkg_out_rel,
    ]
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

    argv = [
      cn_rel,
      "cosim",
      "--scenario",
      f"{out_rel_from_root}/{row['scenario_copy']}",
      "--backend",
      "rtl",
      "--rtl-tile-mask",
      "0x1",
      "--config",
      row["config"]["path"],
      "--library",
      f"{out_rel_from_root}/{row['library']}",
      "--out",
      f"{out_rel_from_root}/{row['run_dir']}",
    ]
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


def _evaluate_gates(index_path: Path) -> tuple[dict[str, Any], dict[str, int]]:
  root_str = str(REPO_ROOT)
  if root_str not in sys.path:
    sys.path.insert(0, root_str)
  from hardware.coral_nexus.verification import cu_gates

  return cu_gates.evaluate(index_path), cu_gates.EXIT_CODES


def grade(
  plan_arg: Path,
  runs_dir: Path,
  out_dir: Path,
) -> tuple[int, dict[str, Any]]:
  """Build cu_gates index from plan + runs, evaluate via cu_gates, and write report.json."""
  _require_empty_out(out_dir)
  plan_file = _resolve_plan_file(plan_arg)
  plan = _load_json_strict(plan_file, "matrix.json")
  if plan.get("schema") != PLAN_SCHEMA:
    raise ValidationCaseError(f"expected plan schema {PLAN_SCHEMA!r}, got {plan.get('schema')!r}")

  runs_manifest_file = runs_dir / "manifest.json"
  runs_manifest = _load_json_strict(runs_manifest_file, "runs/manifest.json")
  manifest_rows: dict[str, dict[str, Any]] = {
    r["id"]: r
    for r in runs_manifest.get("rows", [])
    if isinstance(r, dict) and isinstance(r.get("id"), str)
  }
  manifest_builds: dict[str, dict[str, Any]] = {
    b["target"]: b
    for b in runs_manifest.get("builds", [])
    if isinstance(b, dict) and isinstance(b.get("target"), str)
  }

  out_dir.mkdir(parents=True, exist_ok=True)
  index_rows: list[dict[str, Any]] = []
  input_rows: list[dict[str, Any]] = []

  for row in plan["rows"]:
    kind = row["kind"]
    run_rel_in_runs = Path(row["run_dir"])
    if kind == "legacy_run":
      sealed_case = row.get("sealed_case")
      if not isinstance(sealed_case, str) or not sealed_case:
        raise ValidationCaseError(f"legacy_run row {row['id']} missing sealed_case in plan")
      run_rel_in_runs = run_rel_in_runs / sealed_case

    m_row = manifest_rows.get(row["id"], {})
    raw_digests = m_row.get("digests")
    m_digests: dict[str, Any] = raw_digests if isinstance(raw_digests, dict) else {}
    raw_scen = m_row.get("scenario_copy")
    m_scen: dict[str, Any] = raw_scen if isinstance(raw_scen, dict) else {}
    m_build = manifest_builds.get(row["target"], {})

    run_dir_abs = runs_dir / run_rel_in_runs
    run_end_abs = run_dir_abs / "run_end.json"
    run_sha = (
      (m_digests.get("run_end.json") or _sha256_file(run_end_abs))
      if run_end_abs.is_file()
      else _MISSING_REF_SHA256
    )

    scen_abs = runs_dir / row["scenario_copy"]
    scen_sha = (
      (m_scen.get("sha256") or _sha256_file(scen_abs))
      if scen_abs.is_file()
      else _MISSING_REF_SHA256
    )

    idx_row: dict[str, Any] = {
      "id": row["id"],
      "configuration": row["configuration"],
      "kind": kind,
      "run": {"path": _rel_posix(run_dir_abs, out_dir), "sha256": run_sha},
      "scenario": {"path": _rel_posix(scen_abs, out_dir), "sha256": scen_sha},
    }
    in_row: dict[str, Any] = {
      "id": row["id"],
      "run_end": {
        "path": _rel_posix(run_end_abs, out_dir),
        "sha256": _sha256_file(run_end_abs) if run_end_abs.is_file() else None,
      },
      "scenario": {
        "path": _rel_posix(scen_abs, out_dir),
        "sha256": _sha256_file(scen_abs) if scen_abs.is_file() else None,
      },
    }
    if kind != "legacy_run":
      lib_abs = runs_dir / row["library"]
      lib_sha = (
        (m_build.get("library_sha256") or _sha256_file(lib_abs))
        if lib_abs.is_file()
        else _MISSING_REF_SHA256
      )
      idx_row["library"] = {"path": _rel_posix(lib_abs, out_dir), "sha256": lib_sha}
      in_row["library"] = {
        "path": _rel_posix(lib_abs, out_dir),
        "sha256": _sha256_file(lib_abs) if lib_abs.is_file() else None,
      }

    index_rows.append(idx_row)
    input_rows.append(in_row)
  index_doc = {
    "schema": GATES_INDEX_SCHEMA,
    "required": list(plan["required_gates"]),
    "rows": index_rows,
  }
  index_path = out_dir / "index.json"
  _write_json(index_path, index_doc)

  gate_result, exit_codes = _evaluate_gates(index_path)

  gate_rows_by_id: dict[str, dict[str, Any]] = {
    r["id"]: r for r in gate_result.get("rows", []) if isinstance(r, dict) and isinstance(r.get("id"), str)
  }

  row_verdicts = {"PASS": 0, "FAIL": 0, "INCOMPLETE": 0, "input_error": 0}
  grade_counts: dict[str, int] = {}
  for g_row in gate_result.get("rows", []):
    verdict = g_row.get("verdict")
    if verdict in row_verdicts:
      row_verdicts[verdict] += 1
    g = str(g_row.get("grade", "N/A"))
    grade_counts[g] = grade_counts.get(g, 0) + 1

  at_map: dict[str, list[dict[str, Any]]] = {}
  for row in plan["rows"]:
    g_row = gate_rows_by_id.get(row["id"], {})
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
    if verdicts == {"PASS"}:
      at_verdict = "PASS"
    elif "FAIL" in verdicts:
      at_verdict = "FAIL"
    elif "input_error" in verdicts:
      at_verdict = "input_error"
    else:
      at_verdict = "INCOMPLETE"
    at_rows[at_id] = {"verdict": at_verdict, "rows": entries}

  perf_out = dict(plan["performance"])
  perf_out["status"] = "not_measured"

  report: dict[str, Any] = {
    "schema": GRADE_SCHEMA,
    "verdict": gate_result["verdict"],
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
  _write_json(out_dir / "report.json", report)
  return exit_codes[gate_result["verdict"]], report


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

  return parser


def main(argv: list[str] | None = None) -> int:
  args = _build_parser().parse_args(argv)
  try:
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
      rc, _ = grade(args.plan, args.runs, args.out)
      return rc
  except ValidationCaseError as exc:
    print(f"error: {exc}", file=sys.stderr)
    return EXIT_INPUT_ERROR
  return EXIT_INPUT_ERROR


if __name__ == "__main__":
  sys.exit(main())
