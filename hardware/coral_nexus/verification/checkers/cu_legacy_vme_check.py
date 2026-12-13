"""Read-only C047 oracle and raw artifact verifier for legacy configuration A VME runs.

Verifies physical ``cs1_c2`` RTL (mask 1) runs from ``native_vme``
(``cn_vme_onetile/v1``) or ``native_vme_dual`` (``cn_vme_dual_onetile/v1``) after
``g2_native_gate.sealed`` verifies ``cn_cosim_run_end/v1``. Calls
``vme_kernel_scenarios.load_cases`` and ``vme_dual_context_scenarios.load_dual_case``
directly with a caller-owned per-``evaluate()`` cache (never retained across calls).
"""

from __future__ import annotations

import hashlib
import re
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any, NoReturn, TypeGuard

import yaml

from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError

H = Path(__file__).resolve().parents[2]
ROOT = H.parents[1]
ORACLE_DIR = H / "verification/oracle"
CS1_C2_CONFIG = H / "configs/cs1_c2.yaml"
SINGLE_SCHEMA, DUAL_SCHEMA = "cn_vme_onetile/v1", "cn_vme_dual_onetile/v1"
SINGLE_KEYS = frozenset({"schema", "oracle_scenario", "package_root", "cases", "max_cycles"})
DUAL_KEYS = frozenset({"schema", "oracle_scenario", "package_root", "case", "modes", "max_cycles"})
DUAL_MODES: dict[str, tuple[int, ...]] = {"ctx0": (0,), "ctx1": (1,), "dual": (0, 1)}
_HEX64 = re.compile(r"[0-9a-f]{64}")


def _err(verdict: str, reason: str) -> NoReturn:
  raise CaptureError(verdict, reason)


def _is_sha(v: Any) -> TypeGuard[str]:
  return isinstance(v, str) and bool(_HEX64.fullmatch(v))


def _is_int(v: Any) -> TypeGuard[int]:
  return type(v) is int


def _sha(data: bytes) -> str:
  return hashlib.sha256(data).hexdigest()


def _read_bytes(path: Path, label: str = "") -> bytes:
  if not path.is_file():
    _err("INCOMPLETE", f"missing_blob: missing {f'{label} ' if label else ''}{path}")
  try:
    return path.read_bytes()
  except OSError as exc:
    raise CaptureError("INCOMPLETE", f"missing_blob: cannot read {path}: {exc}") from exc


def _repo_path(value: Any, label: str, *, must_exist: bool) -> Path:
  if not isinstance(value, str) or not value or Path(value).is_absolute():
    _err("input_error", f"legacy scenario {label} must be a repo-relative path")
  path = (ROOT / value).resolve()
  if not path.is_relative_to(ROOT):
    _err("input_error", f"legacy scenario {label} escapes repository: {value}")
  if must_exist and not path.is_file():
    _err("INCOMPLETE", f"missing_blob: missing {label}: {path}")
  return path


def _req_dict(val: Any, label: str, *, missing: str = "INCOMPLETE") -> Mapping[str, Any]:
  if val is None:
    _err(missing, f"missing {label}")
  if not isinstance(val, dict):
    _err("input_error", f"malformed {label}")
  return val


def _check_sha(val: Any, want: str, label: str, *, missing: str = "INCOMPLETE") -> None:
  if val is None:
    _err(missing, f"missing {label}")
  if not _is_sha(val):
    _err("input_error", f"malformed {label}")
  if val != want:
    _err("FAIL", f"{label} disagrees with raw file or C047 oracle")


def _check_flags(label: str, vme: Any, rvv: Any, role: Any) -> None:
  if vme is None or rvv is None:
    _err("INCOMPLETE", f"{label}: missing flag observation")
  if not (_is_int(vme) and _is_int(rvv)):
    _err("input_error", f"{label}: malformed flags")
  if vme != role.vme_flags_delta or rvv != role.rvv_flags_delta:
    _err("FAIL", f"{label}: flags ({vme}, {rvv}) disagree with C047 oracle")


def _parse_scenario(path: Path) -> tuple[str, dict[str, Any], Path]:
  try:
    doc = yaml.safe_load(_read_bytes(path, "legacy scenario"))
  except (yaml.YAMLError, ValueError) as exc:
    raise CaptureError("input_error", f"malformed legacy scenario YAML: {exc}") from exc
  if not isinstance(doc, dict):
    _err("input_error", "legacy scenario must be a YAML mapping")
  schema, budget = doc.get("schema"), doc.get("max_cycles")
  if schema not in (SINGLE_SCHEMA, DUAL_SCHEMA):
    _err("input_error", f"unsupported legacy VME scenario schema: {schema!r}")
  want_keys = SINGLE_KEYS if schema == SINGLE_SCHEMA else DUAL_KEYS
  if set(doc) != want_keys or not (_is_int(budget) and budget >= 1):
    _err("input_error", f"invalid {schema} scenario fields")
  items = doc["cases"] if schema == SINGLE_SCHEMA else doc["modes"]
  ok = (
    isinstance(items, list)
    and bool(items)
    and all(isinstance(x, str) and (bool(x) if schema == SINGLE_SCHEMA else x in DUAL_MODES) for x in items)
    and len(items) == len(set(items))
  )
  if not ok or (schema == DUAL_SCHEMA and not (isinstance(doc["case"], str) and doc["case"])):
    _err("input_error", f"invalid {schema} cases, case or modes")
  _repo_path(doc["package_root"], "package_root", must_exist=False)
  return schema, doc, _repo_path(doc["oracle_scenario"], "oracle_scenario", must_exist=True)


def _check_provenance(
  manifest: Mapping[str, Any], report: Mapping[str, Any], scen_sha: str, ora_sha: str, cfg_sha: str
) -> str:
  mask = manifest.get("rtl_tile_mask")
  if manifest.get("schema") != "cn_cosim_manifest/v1" or report.get("schema") != "cn_cosim_report/v1":
    _err("input_error", "legacy manifest/report must carry cn_cosim_{manifest,report}/v1")
  if (
    manifest.get("target") != "cs1_c2"
    or manifest.get("backend") != "rtl"
    or not (_is_int(mask) and mask == 1)
  ):
    _err("input_error", "legacy A requires target 'cs1_c2', backend 'rtl' and rtl_tile_mask=1")
  if (
    manifest.get("config_sha256") != cfg_sha
    or manifest.get("scenario_sha256") != scen_sha
    or manifest.get("oracle_sha256") != ora_sha
  ):
    _err("input_error", "legacy manifest config, scenario or oracle digest disagrees with inputs")
  for opt in ("library_sha256", "package_hash", "image_sha256", "policy_sha256", "release_sha256"):
    if opt in manifest and not _is_sha(manifest[opt]):
      _err("input_error", f"malformed legacy manifest {opt}")
  if not isinstance(case := manifest.get("case"), str) or not case:
    _err("input_error", "legacy manifest missing case name")
  if not (_is_int(report.get("cycles")) and report["cycles"] >= 0):
    _err("input_error", "legacy report missing valid integer cycles")
  return case


def _check_closure_and_retirements(run_dir: Path, report: Mapping[str, Any]) -> None:
  for key, expected, req in (
    ("credit_ok", True, True),
    ("seq_closed", True, True),
    ("sequencer_faulted", False, False),
    ("unclosed", [], True),
    ("residual_pending", [], True),
    ("fault_records", [], False),
    ("failures", [], False),
  ):
    if (val := report.get(key)) is None:
      if req:
        _err("INCOMPLETE", f"missing closure observation: {key}")
    elif type(val) is not type(expected):
      _err("input_error", f"malformed closure field: {key}")
    elif val != expected:
      _err("FAIL", f"unclosed or faulted legacy run: {key}={val!r}")
  ret_path = run_dir / "retirements.jsonl"
  raw = _read_bytes(ret_path)
  _check_sha(report.get("retirements_sha256"), _sha(raw), f"retirements.jsonl ({ret_path})")
  if not raw.strip():
    _err("FAIL", f"retirements.jsonl: empty retirement stream ({ret_path})")


def _index_by_ctx(
  items: Any, expected: list[int], label: str, *, key: str = "ctx_slot", need_gen: bool = True
) -> dict[int, Mapping[str, Any]]:
  bad = "input_error" if key == "context" else "FAIL"
  if items is None:
    _err("input_error" if key == "context" else "INCOMPLETE", f"missing {label} in legacy dual run")
  if not isinstance(items, list):
    _err("input_error", f"malformed {label} in legacy dual run")
  out: dict[int, Mapping[str, Any]] = {}
  for item in items:
    if not (
      isinstance(item, dict)
      and _is_int(item.get(key))
      and (not need_gen or _is_int(item.get("ctx_generation")))
    ):
      _err("input_error", f"malformed {label} entry")
    if (slot := item[key]) not in expected or slot in out:
      _err(bad, f"{label}: unexpected or duplicate {key} {slot}")
    out[slot] = item
  if len(items) != len(expected) or set(out) != set(expected):
    _err(bad, f"{label}: entries disagree with expected Contexts {expected}")
  return out


def _check_role(
  ctx: int,
  role: Any,
  out_path: Path,
  m_role: Mapping[str, Any] | None,
  rep_out: Mapping[str, Any],
  rep_role: Mapping[str, Any],
  snap_raw: Any,
  owner: Mapping[str, Any] | None,
  *,
  pkg_hash: Any,
) -> None:
  tag, exp_sha = f"ctx{ctx}", _sha(role.expected_output_bytes)
  raw = _read_bytes(out_path)
  actual_sha = _sha(raw)
  if raw != role.expected_output_bytes or actual_sha != exp_sha:
    _err("FAIL", f"{out_path.name}: raw output bytes differ from C047 oracle")
  holders: list[tuple[str, Mapping[str, Any]]] = (
    [("report", rep_out)] if rep_role is rep_out else [("outputs", rep_out), ("roles", rep_role)]
  )
  if m_role is not None:
    holders.append(("manifest", m_role))
  for name, h in holders:
    _check_sha(
      h.get("expected_output_sha256"),
      exp_sha,
      f"{out_path.name} {name} expected_output_sha256",
      missing="input_error" if name == "manifest" else "INCOMPLETE",
    )
    if name != "manifest":
      _check_sha(h.get("actual_output_sha256"), actual_sha, f"{out_path.name} {name} actual_output_sha256")
  role_holders: list[tuple[str, Mapping[str, Any]]] = [("report", rep_role)]
  if m_role is not None:
    role_holders.append(("manifest", m_role))
  for name, h in role_holders:
    _check_flags(
      f"{tag} {name} expected_flags", h.get("expected_vme_flags"), h.get("expected_rvv_flags"), role
    )
    for key in ("macs", "vtfmm", "expected_vtfmm_steps"):
      if (steps := h.get(key)) is not None:
        if not _is_int(steps):
          _err("input_error", f"{tag}: malformed {key}")
        if steps != role.vtfmm_steps:
          _err("FAIL", f"{tag}: {key} ({steps}) disagrees with C047 oracle")
  if rep_role is not rep_out:
    obs = _req_dict(rep_role.get("observed_flags"), f"{tag} observed_flags")
    _check_flags(f"{tag} observed_flags", obs.get("vme"), obs.get("rvv"), role)
  snap = _req_dict(snap_raw, f"{tag} terminal flags snapshot")
  if snap.get("flags_valid") is not True or snap.get("vme_valid") is not True:
    _err("FAIL", f"{tag}: invalid flags_valid or vme_valid")
  if not _is_int(slot := snap.get("ctx_slot")):
    _err("input_error", f"{tag}: malformed flags ctx_slot")
  if slot != ctx:
    _err("FAIL", f"{tag}: flags ctx_slot {slot} disagrees with expected Context {ctx}")
  _check_flags(f"{tag} terminal flags", snap.get("vme"), snap.get("rvv"), role)
  if pkg_hash and snap.get("package_hash") is not None and snap["package_hash"] != pkg_hash:
    _err("FAIL", f"{tag}: terminal flags package_hash disagrees with manifest")
  if owner is not None:
    if "ctx_generation" in owner and snap.get("ctx_generation") != owner["ctx_generation"]:
      _err("FAIL", f"{tag}: terminal flags ctx_generation disagrees with accepted_tasks")
    owner_key = owner.get("task_key") if m_role is not None else owner.get("task_key", owner)
    snap_key = snap.get("task_key")
    if not isinstance(owner_key, dict) or not isinstance(snap_key, dict) or snap_key != owner_key:
      _err("FAIL", f"{tag}: terminal flags task_key missing or disagrees with accepted_tasks")
  if (rets := rep_role.get("retirements")) is not None:
    if not (_is_int(rets) and rets >= 0):
      _err("input_error", f"{tag}: malformed retirements count")
    if rets < 1:
      _err("FAIL", f"{tag}: zero retirements recorded")


def verify_legacy_vme_run(
  run_dir: Path,
  scenario_path: Path,
  scenario_sha: str,
  manifest: Mapping[str, Any],
  report: Mapping[str, Any],
  *,
  cache: dict[Any, Any] | None = None,
) -> None:
  """Verify one sealed legacy A VME run against C047 oracle expectations and raw files."""
  work = cache if cache is not None else {}
  if ("config", CS1_C2_CONFIG) not in work:
    work[("config", CS1_C2_CONFIG)] = _sha(_read_bytes(CS1_C2_CONFIG, "config"))
  schema, scen, ora_path = _parse_scenario(scenario_path)
  ora_sha = _sha(_read_bytes(ora_path, "oracle_scenario"))
  case_name = _check_provenance(manifest, report, scenario_sha, ora_sha, work[("config", CS1_C2_CONFIG)])
  if str(ORACLE_DIR) not in sys.path:
    sys.path.insert(0, str(ORACLE_DIR))
  import vme_dual_context_scenarios as vdc
  import vme_kernel_scenarios as w5s

  roles: list[tuple[Any, ...]] = []
  try:
    if schema == SINGLE_SCHEMA:
      if case_name not in scen["cases"]:
        _err("input_error", f"manifest case {case_name!r} not in scenario cases")
      k = ("single", ora_path, ora_sha)
      if k not in work:
        work[k] = {c.name: c for c in w5s.load_cases(ora_path)}
      if case_name not in work[k]:
        _err("input_error", f"unknown VME oracle case {case_name!r}")
      role = work[k][case_name]
      if "slot" in manifest and manifest["slot"] != role.launch_slot:
        _err("input_error", f"manifest slot {manifest['slot']!r} disagrees with oracle")
      if manifest.get("inputs") != {b: _sha(v) for b, v in role.input_bytes.items()}:
        _err("input_error", f"manifest inputs disagree with C047 oracle for {case_name}")
      owner: Mapping[str, Any] | None = None
      if (acc := report.get("accepted_tasks")) is not None:
        if not isinstance(acc, list):
          _err("input_error", "malformed accepted_tasks")
        if len(acc) != 1 or not isinstance(acc[0], dict):
          _err("FAIL", "accepted_tasks: expected single admitted task")
        owner = acc[0]
      roles.append(
        (0, role, run_dir / "output.bin", None, report, report, report.get("observed_flags"), owner)
      )
    else:
      mode = manifest.get("mode")
      if (
        case_name != scen["case"]
        or not isinstance(mode, str)
        or mode not in scen["modes"]
        or report.get("mode") != mode
      ):
        _err("input_error", f"legacy dual case/mode mismatch: case={case_name!r}, mode={mode!r}")
      ctxs = list(DUAL_MODES[mode])
      for name, doc in (("manifest", manifest), ("report", report)):
        if not isinstance(c := doc.get("contexts"), list) or any(not _is_int(x) for x in c) or c != ctxs:
          _err("input_error", f"legacy {name} contexts {c!r} disagree with mode {mode!r}")
      k = ("dual", ora_path, ora_sha)
      if k not in work:
        work[k] = vdc.load_dual_case(ora_path)
      dual = work[k]
      if dual.name != case_name or ("slot" in manifest and manifest["slot"] != dual.launch_slot):
        _err("input_error", f"manifest case/slot disagrees with dual oracle {dual.name!r}")
      m_roles = _index_by_ctx(manifest.get("roles"), ctxs, "manifest roles", key="context", need_gen=False)
      o_by_ctx = {r.context: r for r in dual.roles}
      for ctx in ctxs:
        o_r, m_r = o_by_ctx[ctx], m_roles[ctx]
        if m_r.get("inputs") != {b: _sha(v) for b, v in o_r.input_bytes.items()}:
          _err("input_error", f"ctx{ctx}: manifest inputs disagree with C047 oracle")
        if "bindings" in m_r and m_r["bindings"] != {b.name: b.base_iova for b in o_r.bindings}:
          _err("input_error", f"ctx{ctx}: manifest bindings disagree with C047 oracle")
      rkeys = {f"ctx{c}" for c in ctxs}
      rep_outs = _req_dict(report.get("outputs"), "outputs mapping in legacy dual report")
      rep_roles = _req_dict(report.get("roles"), "roles mapping in legacy dual report")
      if set(rep_outs) != rkeys or set(rep_roles) != rkeys:
        _err("input_error", f"legacy report outputs/roles keys disagree with mode {mode!r}")
      owners = _index_by_ctx(report.get("accepted_tasks"), ctxs, "accepted_tasks")
      snaps = _index_by_ctx(report.get("vme_results"), ctxs, "vme_results")
      for ctx in ctxs:
        rk = f"ctx{ctx}"
        r_out = _req_dict(rep_outs[rk], f"outputs[{rk!r}]", missing="input_error")
        r_role = _req_dict(rep_roles[rk], f"roles[{rk!r}]", missing="input_error")
        roles.append(
          (
            ctx,
            o_by_ctx[ctx],
            run_dir / f"output_ctx{ctx}.bin",
            m_roles[ctx],
            r_out,
            r_role,
            snaps[ctx],
            owners[ctx],
          )
        )
  except CaptureError:
    raise
  except (w5s.ScenarioError, OSError, yaml.YAMLError, KeyError, TypeError, ValueError) as exc:
    raise CaptureError("input_error", f"invalid VME oracle {ora_path}: {exc}") from exc

  _check_closure_and_retirements(run_dir, report)
  pkg_hash = manifest.get("package_hash")
  for args in roles:
    _check_role(*args, pkg_hash=pkg_hash)
