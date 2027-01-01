"""V4-26: Pure-offline independent verifier for Facts-Only Profile & Per-Instance Peak Diagnosis.

Strictly zero `dlopen` of `libcn_cosim.so` and zero Docker execution during verify / `--readonly`:
- Enforces Plan §9.3 verdict precedence: `input_error (3) > FAIL (1) > INCOMPLETE (2) > PASS (0)`.
- Enforces R1-R9 audit controls:
  - R1: Two-stage external `0444` `--enrollment` (pre-launch) + `--witness` (post-close) strictly
    outside `--root <E>`, integer UTC timestamps, independent `subject_sha256` recomputation.
  - R2: Fresh `<E>/gates/{sources,g1,g1_cu}` with distinct non-aliased `G1` vs `G1 --scope cu` and
    live `CU_PROTOCOL_FREEZE.v6.json` `cu.seal` parity + transitive `v5.json` parity (CONCERN-3.2),
    live `cu_perf_observation_v1.check_contract_has_no_threshold()` and `cu_gates.evaluate()` check,
    plus optional `--v4-25-receipt` shared-tree linkage.
  - R3: Strict preregistration semantic validation (`PREREG_SHA256`, zero thresholds, 55 active + 6
    suspended D + 60 peak pairs, 76 equal-work comparisons, segregated `N4_dual_2x_scale`).
  - R4: All-row retention (all 330 measurement + 60 peak pairs in receipt ledger; ineligible rows
    retained and excluded from speedup ratios).
  - R5: Delegates all 60 peak pairs to V4-native `cu_v4_peak_diag.py` (5-stream join, `vme3`-only
    `_saturated_instance`, safe `v4_n1` tap).
  - R6: Rejects symlinks & inode aliases; separates `780` unique session nonces from `4` named
    batch/launch IDs (`784` globally distinct 32-hex IDs).
  - R7: Verifies `/hardware/coral_nexus/verification/matrix/cu_v4_profile_prereg.yaml` `.prettierignore`
    byte-pin.
  - R8: Exact `Fraction` arithmetic + single integer half-even rounding (`format_exact_rational`).
  - R9: Full union regression retention across main window, enqueue window, steady window, and
    multi-wave queue wait (`batch_queue`, `max_task_queue`, `median_task_queue`).
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import importlib
import json
import os
import re
import shutil
import stat
import sys
import tempfile
from collections import defaultdict
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from fractions import Fraction
from pathlib import Path
from typing import Any

import yaml

from hardware.coral_nexus.verification.checkers.cu_edges_check import (
  CaptureError,
  iter_pair_rows,
  owner_key,
  read_pair_window,
)
from hardware.coral_nexus.verification.checkers.cu_n1_pe_stream import N1_PE_FILE
from hardware.coral_nexus.verification.checkers.cu_quota_check import check_v4_last_use_quota
from hardware.coral_nexus.verification.checkers.cu_v4_boundary_check import (
  BoundaryLimits,
  grade_v4_boundary,
)
from hardware.coral_nexus.verification.checkers.cu_v4_peak_diag import (
  deduplicate_stall_bits,
  grade_v4_peak_pair,
)
from hardware.coral_nexus.verification.checkers.cu_v4_probe_check import (
  V4_PROBE_STREAMS,
  verify_preserved_rvv_streams,
  verify_v4_probe_bundle,
)
from hardware.coral_nexus.verification.checkers.cu_v4_profile_kernels import (
  V4PeakCase,
  V4ProfileRow,
  peak_case_map,
  profile_row_map,
)
from hardware.coral_nexus.verification.contracts import (
  cu_perf_observation_v1 as obs_v1,
  cu_perf_observation_v2 as obs_v2,
)
from hardware.coral_nexus.verification.contracts.cu_perf_observation_v1 import ObservationError
from hardware.coral_nexus.verification.matrix.cu_v4_profile_prereg import (
  ACTIVE_V6_FREEZE_CANDIDATE_SHA256,
  EXPECTED_BATCH_LAUNCH_IDS,
  EXPECTED_DISTINCT_IDS,
  EXPECTED_MEASUREMENT_PAIRS,
  EXPECTED_PEAK_PAIRS,
  EXPECTED_TOTAL_SESSIONS,
  PREREG_PATH,
  V5_FREEZE_FILE_SHA256,
  format_exact_rational,
  load_prereg,
)
from pipeline_validator.cosim.cu_capture import V4_PRESERVED_RVV_FILES
from pipeline_validator.cosim.program_prepare import load_program_release
from pipeline_validator.package import LoadedPackage, parse_strict
from pipeline_validator.package.binding_ir import H, canonical

_REQUIRED_G1_CHECKS: tuple[str, ...] = tuple(
  importlib.import_module("hardware.coral_nexus.verification.gates").REQUIRED_G1_CHECKS.keys()
)
VERDICT_EXIT = {"PASS": 0, "FAIL": 1, "INCOMPLETE": 2, "input_error": 3}
VERDICT_PRIORITY = {"input_error": 0, "FAIL": 1, "INCOMPLETE": 2, "PASS": 3}
_HEX32_RE = re.compile(r"^[0-9a-f]{32}$")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_PREREG_IGNORE_ENTRY = "/hardware/coral_nexus/verification/matrix/cu_v4_profile_prereg.yaml"


class ProfileVerifyError(Exception):
  def __init__(self, code: str, detail: str) -> None:
    if code not in VERDICT_EXIT:
      code = "input_error"
    super().__init__(detail)
    self.code = code
    self.detail = detail


def _exc_code(exc: BaseException, default: str) -> str:
  v = getattr(exc, "verdict", None) or getattr(exc, "code", None)
  return str(v) if isinstance(v, str) and v in VERDICT_EXIT else default


def combine_verdict(current: str, candidate: str) -> str:
  return candidate if VERDICT_PRIORITY[candidate] < VERDICT_PRIORITY[current] else current


def _sha256_file(path: Path) -> str:
  h = hashlib.sha256()
  with path.open("rb") as fh:
    for chunk in iter(lambda: fh.read(1 << 20), b""):
      h.update(chunk)
  return h.hexdigest()


def _read_json_strict(path: Path) -> Any:
  try:
    return parse_strict(path.read_text(encoding="utf-8"))
  except Exception as exc:
    raise ProfileVerifyError("input_error", f"invalid strict JSON {path.name}: {exc}") from exc


def _check_regular_no_alias(path: Path, seen_inodes: dict[tuple[int, int], Path], label: str) -> None:
  if path.is_symlink():
    raise ProfileVerifyError("input_error", f"R6 symlink forbidden for {label}: {path}")
  if not path.is_file():
    raise ProfileVerifyError("INCOMPLETE", f"missing required regular file for {label}: {path}")
  st = os.lstat(path)
  if not stat.S_ISREG(st.st_mode):
    raise ProfileVerifyError("input_error", f"R6 non-regular file for {label}: {path}")
  key = (st.st_dev, st.st_ino)
  prev = seen_inodes.get(key)
  if prev is not None and prev != path:
    raise ProfileVerifyError("input_error", f"R6 inode alias detected between {prev} and {path} ({label})")
  seen_inodes[key] = path


def _check_external_0444(
  path: Path, root: Path, seen_inodes: dict[tuple[int, int], Path], label: str
) -> None:
  _check_regular_no_alias(path, seen_inodes, label)
  p_lex = Path(os.path.abspath(str(path)))
  r_lex = Path(os.path.abspath(str(root)))
  p_real = path.resolve()
  r_real = root.resolve()
  if p_lex == r_lex or p_lex.is_relative_to(r_lex):
    raise ProfileVerifyError("input_error", f"R1 {label} must reside outside root ({path} inside {root})")
  if p_real == r_real or p_real.is_relative_to(r_real):
    raise ProfileVerifyError("input_error", f"R1 {label} resolves inside root ({p_real} inside {r_real})")
  mode = stat.S_IMODE(os.lstat(path).st_mode)
  if mode != 0o444:
    raise ProfileVerifyError("input_error", f"R1 {label} must be read-only 0444, got {oct(mode)}")


def compute_v4_profile_subject_sha256(
  *,
  prereg_sha256: str,
  observation_v2_sha256: str,
  work_tree_digest: str,
  builds: Mapping[str, Mapping[str, Any]],
  packages: Mapping[str, Mapping[str, str]],
  gates: Mapping[str, str],
) -> str:
  """Canonical independent subject_sha256 bound BEFORE launch nonces or trial execution (R1)."""
  doc = {
    "schema": "cn_cu_v4_profile_subject/v1",
    "prereg_sha256": prereg_sha256,
    "observation_v2_sha256": observation_v2_sha256,
    "work_tree_digest": work_tree_digest,
    "builds": {k: dict(v) for k, v in sorted(builds.items())},
    "packages": {k: dict(v) for k, v in sorted(packages.items())},
    "gates": {k: str(v) for k, v in sorted(gates.items())},
  }
  return hashlib.sha256(canonical(doc)).hexdigest()


def verify_prettierignore_pin(repo_root: Path) -> None:
  """Assert R7 byte-pin of cu_v4_profile_prereg.yaml in .prettierignore."""
  ignore_path = repo_root / ".prettierignore"
  if not ignore_path.is_file():
    raise ProfileVerifyError("INCOMPLETE", f"R7 missing .prettierignore at {ignore_path}")
  lines = {ln.strip() for ln in ignore_path.read_text(encoding="utf-8").splitlines() if ln.strip()}
  if _PREREG_IGNORE_ENTRY not in lines:
    raise ProfileVerifyError("FAIL", f"R7 .prettierignore missing byte-pin {_PREREG_IGNORE_ENTRY!r}")


def _verify_contract_and_schema_isolation() -> dict[str, Any]:
  """Run live W7 v1 no-threshold check and cu_gates schema-isolation check."""
  obs_v1.check_contract_has_no_threshold()
  obs_v2.load()
  from hardware.coral_nexus.verification import cu_gates

  with tempfile.TemporaryDirectory(prefix="cn-v4-iso-") as td:
    bad_index = Path(td) / "bad_index.json"
    bad_index.write_text(
      json.dumps({"schema": "cn_cu_v4_profile_prereg/v1", "perf_verdict": "facts_only"}), encoding="utf-8"
    )
    res = cu_gates.evaluate(bad_index)
  if res.get("verdict") != "input_error":
    raise ProfileVerifyError(
      "FAIL", f"cu_gates failed schema isolation check: expected input_error, got {res.get('verdict')!r}"
    )
  return {
    "v1_no_threshold_checked": True,
    "v2_contract_sha256": obs_v2.CONTRACT_SHA256,
    "cu_gates_schema_isolated": True,
  }


def _validate_g1_report(
  obj: Mapping[str, Any], *, label: str, expect_cu_scope: bool
) -> tuple[str, Mapping[str, Any] | None]:
  """Validate a cn_gate/v1 G1 or G1 --scope cu report fail-closed (R2)."""
  if obj.get("schema") != "cn_gate/v1":
    raise ProfileVerifyError("input_error", f"R2 {label}: unexpected schema {obj.get('schema')!r}")
  if obj.get("stage") != "G1":
    raise ProfileVerifyError("input_error", f"R2 {label}: unexpected stage {obj.get('stage')!r}")
  exit_code = obj.get("exit_code")
  if type(exit_code) is not int or exit_code != 0:
    raise ProfileVerifyError("FAIL", f"R2 {label}: exit_code must be 0, got {exit_code!r}")
  if obj.get("pass") is not True:
    raise ProfileVerifyError("FAIL", f"R2 {label}: report did not pass")
  raw_scope = obj.get("scope")
  if expect_cu_scope:
    if raw_scope != "cu":
      raise ProfileVerifyError("input_error", f"R2 {label}: scope must be 'cu', got {raw_scope!r}")
    norm_scope = "cu"
  else:
    if raw_scope not in (None, "g1", "default"):
      raise ProfileVerifyError("input_error", f"R2 {label}: invalid G1 scope {raw_scope!r}")
    norm_scope = "g1" if raw_scope is None else str(raw_scope)
  checks = obj.get("checks")
  if not isinstance(checks, list):
    raise ProfileVerifyError("input_error", f"R2 {label}: checks must be a list")
  by_name: dict[str, Mapping[str, Any]] = {}
  for chk in checks:
    if not isinstance(chk, Mapping) or not isinstance(chk.get("check"), str):
      raise ProfileVerifyError("input_error", f"R2 {label}: malformed check entry {chk!r}")
    cname = chk["check"]
    if cname in by_name:
      raise ProfileVerifyError("input_error", f"R2 {label}: duplicate check {cname!r}")
    by_name[cname] = chk
  expected_names = {"gate.spec", *_REQUIRED_G1_CHECKS}
  if expect_cu_scope:
    expected_names.add("cu.seal")
  if set(by_name.keys()) != expected_names:
    missing = sorted(expected_names - set(by_name.keys()))
    extra = sorted(set(by_name.keys()) - expected_names)
    raise ProfileVerifyError(
      "input_error", f"R2 {label}: check roster mismatch missing={missing} extra={extra}"
    )
  for cname in sorted(expected_names):
    if by_name[cname].get("ok") is not True:
      raise ProfileVerifyError("FAIL", f"R2 {label}: check {cname!r} ok != True")
  return norm_scope, (by_name["cu.seal"] if expect_cu_scope else None)


def _verify_gates_r2(
  root: Path,
  seen_inodes: dict[tuple[int, int], Path],
  *,
  v4_25_receipt_path: Path | None,
  work_tree_digest: str,
  cu_source_sha256: str,
  builds_info: Mapping[str, Mapping[str, Any]] | None = None,
) -> tuple[dict[str, Any], dict[str, str]]:
  """Verify fresh per-card sources verify, G1, and G1 --scope cu with v6 seal parity (CONCERN-3.2)."""
  src_p = root / "gates/sources/sources_report.json"
  g1_p = root / "gates/g1/g1_gate_report.json"
  g1_cu_p = root / "gates/g1_cu/g1_gate_report.json"
  for p, nm in (
    (src_p, "gates/sources/sources_report.json"),
    (g1_p, "gates/g1/g1_gate_report.json"),
    (g1_cu_p, "gates/g1_cu/g1_gate_report.json"),
  ):
    _check_regular_no_alias(p, seen_inodes, nm)

  src_obj = _read_json_strict(src_p)
  g1_obj = _read_json_strict(g1_p)
  g1_cu_obj = _read_json_strict(g1_cu_p)

  if src_obj.get("schema") != "cn_sources_report/v1" or src_obj.get("pass") is not True:
    raise ProfileVerifyError("FAIL", f"R2 sources_report.json did not pass: {src_obj.get('pass')!r}")
  g1_scope, _ = _validate_g1_report(g1_obj, label="G1", expect_cu_scope=False)
  g1_cu_scope, seal_row = _validate_g1_report(g1_cu_obj, label="G1 --scope cu", expect_cu_scope=True)
  assert seal_row is not None
  if seal_row.get("detail") != ACTIVE_V6_FREEZE_CANDIDATE_SHA256:
    raise ProfileVerifyError(
      "FAIL",
      f"R2 cu.seal detail {seal_row.get('detail')!r} != CU_PROTOCOL_FREEZE.v6.json "
      f"candidate_sha256 {ACTIVE_V6_FREEZE_CANDIDATE_SHA256!r}",
    )

  # Verify transitive predecessor parity on live repo freeze files when present.
  v6_path = H / "protocol/CU_PROTOCOL_FREEZE.v6.json"
  v5_path = H / "protocol/CU_PROTOCOL_FREEZE.v5.json"
  v6_transitive_ok = False
  if v6_path.is_file() and v5_path.is_file():
    v6_doc = _read_json_strict(v6_path)
    if v6_doc.get("candidate_sha256") != ACTIVE_V6_FREEZE_CANDIDATE_SHA256:
      raise ProfileVerifyError("input_error", "live CU_PROTOCOL_FREEZE.v6.json candidate_sha256 drift")
    ext_sha = v6_doc.get("candidate", {}).get("extends_seal_sha256")
    actual_v5_sha = _sha256_file(v5_path)
    if ext_sha != V5_FREEZE_FILE_SHA256 or actual_v5_sha != V5_FREEZE_FILE_SHA256:
      raise ProfileVerifyError("input_error", "R2 v6->v5 transitive freeze predecessor parity failed")
    v6_transitive_ok = True

  r2_link: dict[str, Any] = {
    "sources_report_sha256": _sha256_file(src_p),
    "g1_report_sha256": _sha256_file(g1_p),
    "g1_cu_report_sha256": _sha256_file(g1_cu_p),
    "g1_scope": g1_scope,
    "g1_cu_scope": g1_cu_scope,
    "cu_seal_v6_candidate_sha256": ACTIVE_V6_FREEZE_CANDIDATE_SHA256,
    "v6_extends_v5_parity": v6_transitive_ok,
    "v4_25_linkage": None,
  }
  if v4_25_receipt_path is not None:
    if not v4_25_receipt_path.is_file():
      raise ProfileVerifyError("INCOMPLETE", f"missing optional --v4-25-receipt {v4_25_receipt_path}")
    if builds_info is None:
      raise ProfileVerifyError("input_error", "builds_info is required when verifying --v4-25-receipt")
    r25 = _read_json_strict(v4_25_receipt_path)
    if r25.get("verdict") != "PASS":
      raise ProfileVerifyError("FAIL", f"V4-25 receipt verdict is not PASS: {r25.get('verdict')!r}")
    sb25 = r25.get("sources_and_builds")
    if not isinstance(sb25, dict):
      raise ProfileVerifyError("input_error", "V4-25 receipt missing sources_and_builds mapping")
    bs25 = sb25.get("builds_sync")
    if not isinstance(bs25, dict):
      raise ProfileVerifyError(
        "input_error", "V4-25 receipt missing sources_and_builds.builds_sync mapping"
      )
    exp_mat = builds_info["v4_n4"]["materialize_manifest_sha256"]
    if sb25.get("materialize_manifest_sha256") != exp_mat:
      raise ProfileVerifyError(
        "input_error",
        f"V4-25 receipt materialize_manifest_sha256 {sb25.get('materialize_manifest_sha256')!r} "
        f"!= V4-26 {exp_mat!r}",
      )
    for bkey in ("cs1_c2_vme", "v4_n1", "v4_n2", "v4_n3", "v4_n4"):
      b25 = bs25.get(bkey)
      if not isinstance(b25, dict):
        raise ProfileVerifyError(
          "input_error", f"V4-25 receipt missing sources_and_builds.builds_sync.{bkey}"
        )
      if b25.get("library_sha256") != builds_info[bkey]["library_sha256"]:
        raise ProfileVerifyError(
          "input_error", f"builds_sync/{bkey} library_sha256 differs from V4-25 receipt"
        )
      if b25.get("materialize_manifest_sha256") != builds_info[bkey]["materialize_manifest_sha256"]:
        raise ProfileVerifyError(
          "input_error", f"builds_sync/{bkey} materialize_manifest_sha256 differs from V4-25 receipt"
        )
      if bkey != "cs1_c2_vme":
        b25_cu_src = b25.get("cu_source_sha256")
        if not isinstance(b25_cu_src, str) or b25_cu_src != cu_source_sha256:
          raise ProfileVerifyError(
            "input_error", f"builds_sync/{bkey} cu_source_sha256 differs from V4-25 receipt"
          )
    r2_link["v4_25_linkage"] = {
      "receipt_sha256": _sha256_file(v4_25_receipt_path),
      "verdict": r25.get("verdict"),
      "materialize_manifest_sha256": exp_mat,
      "work_tree_digest": work_tree_digest,
      "cu_source_sha256": cu_source_sha256,
    }
  gate_digests = {
    "sources": r2_link["sources_report_sha256"],
    "g1": r2_link["g1_report_sha256"],
    "g1_cu": r2_link["g1_cu_report_sha256"],
  }
  return r2_link, gate_digests


def _verify_builds(
  root: Path, seen_inodes: dict[tuple[int, int], Path]
) -> tuple[dict[str, dict[str, Any]], str, str]:
  """Verify synchronized builds_sync/{cs1_c2_vme,v4_n1..4} share identical work_tree_digest."""
  builds_out: dict[str, dict[str, Any]] = {}
  trees: set[str] = set()
  mats: set[str] = set()
  cu_sources: set[str] = set()
  for bkey, expected_target in (
    ("cs1_c2_vme", "cs1_c2"),
    ("v4_n1", "cu_c2_n1"),
    ("v4_n2", "cu_c2_n2"),
    ("v4_n3", "cu_c2_n3"),
    ("v4_n4", "cu_c2_n4"),
  ):
    bdir = root / "builds_sync" / bkey
    lib_p = bdir / "libcn_cosim.so"
    meta_p = bdir / "build_meta.json"
    mat_p = bdir / "work/materialize_manifest.json"
    for p, nm in (
      (lib_p, f"builds_sync/{bkey}/libcn_cosim.so"),
      (meta_p, f"builds_sync/{bkey}/build_meta.json"),
      (mat_p, f"builds_sync/{bkey}/work/materialize_manifest.json"),
    ):
      _check_regular_no_alias(p, seen_inodes, nm)
    meta = _read_json_strict(meta_p)
    mat = _read_json_strict(mat_p)
    lib_sha = _sha256_file(lib_p)
    meta_sha = _sha256_file(meta_p)
    mat_sha = _sha256_file(mat_p)
    if meta.get("target") != expected_target or meta.get("library_sha256") != lib_sha:
      raise ProfileVerifyError("input_error", f"builds_sync/{bkey}: build_meta mismatch")
    if meta.get("materialize_manifest_sha256") != mat_sha:
      raise ProfileVerifyError("input_error", f"builds_sync/{bkey}: materialize_manifest sha256 mismatch")
    trees.add(str(mat["work_tree_digest"]))
    mats.add(mat_sha)
    if bkey != "cs1_c2_vme":
      cu_src = meta.get("cu_source_sha256")
      if not isinstance(cu_src, str) or not cu_src:
        raise ProfileVerifyError("input_error", f"builds_sync/{bkey}: missing cu_source_sha256")
      cu_sources.add(cu_src)
    builds_out[bkey] = {
      "target": expected_target,
      "library_sha256": lib_sha,
      "receipt_sha256": meta_sha,
      "materialize_manifest_sha256": mat_sha,
      "cu_source_sha256": meta.get("cu_source_sha256"),
    }
  if len(trees) != 1:
    raise ProfileVerifyError("input_error", f"builds_sync uses multiple work_tree_digests: {sorted(trees)}")
  if len(mats) != 1:
    raise ProfileVerifyError(
      "input_error", f"builds_sync uses multiple materialize_manifest_sha256s: {sorted(mats)}"
    )
  if len(cu_sources) != 1:
    raise ProfileVerifyError(
      "input_error", f"builds_sync v4_n1..4 cu_source_sha256 mismatch: {sorted(cu_sources)}"
    )
  return builds_out, trees.pop(), cu_sources.pop()


def _resolve_target_config(root: Path, target_name: str) -> Path:
  """Prefer bundle-local `<root>/configs/<target>.yaml` for offline archive replay; fallback to repo."""
  local_cfg = root / "configs" / f"{target_name}.yaml"
  if local_cfg.is_symlink():
    raise ProfileVerifyError("input_error", f"R6 symlink forbidden for config {local_cfg}")
  if local_cfg.is_file():
    return local_cfg
  return H / f"configs/{target_name}.yaml"


def _verify_session_manifest(
  m_obj: Mapping[str, Any],
  *,
  label: str,
  builds_info: Mapping[str, Mapping[str, Any]],
  work_tree_digest: str,
  expected_provider: str,
  expected_provider_kind: str,
  expected_target: str,
  expected_row_key: str,
  expected_temp: str,
  expected_program_epoch: int,
  expected_batch: str,
  expected_launch_nonce: str,
  expected_registration_sha: str,
  expected_peer_gate: str | None,
) -> None:
  """Bind each captured session's manifest.json to synchronized builds_sync, tree, and row identity."""
  exp_build = builds_info[expected_provider]
  if m_obj.get("library_sha256") != exp_build["library_sha256"]:
    raise ProfileVerifyError(
      "input_error",
      f"{label}: manifest library_sha256 {m_obj.get('library_sha256')!r} "
      f"!= builds_sync/{expected_provider} {exp_build['library_sha256']!r}",
    )
  if m_obj.get("build_sha256") != exp_build["receipt_sha256"]:
    raise ProfileVerifyError(
      "input_error",
      f"{label}: manifest build_sha256 {m_obj.get('build_sha256')!r} "
      f"!= builds_sync/{expected_provider} {exp_build['receipt_sha256']!r}",
    )
  if m_obj.get("work_tree_digest") != work_tree_digest:
    raise ProfileVerifyError(
      "input_error",
      f"{label}: manifest work_tree_digest {m_obj.get('work_tree_digest')!r} != {work_tree_digest!r}",
    )
  if m_obj.get("residency") != "cold":
    raise ProfileVerifyError(
      "input_error", f"{label}: manifest residency {m_obj.get('residency')!r} != 'cold'"
    )
  pe = m_obj.get("program_epoch")
  if type(pe) is not int or pe != expected_program_epoch:
    raise ProfileVerifyError(
      "input_error", f"{label}: manifest program_epoch {pe!r} != {expected_program_epoch!r}"
    )
  scen = m_obj.get("scenario")
  if not isinstance(scen, Mapping):
    raise ProfileVerifyError("input_error", f"{label}: manifest missing scenario mapping")
  if scen.get("schema") != "cn_cu_v4_profile_run/v1":
    raise ProfileVerifyError("input_error", f"{label}: unexpected scenario schema {scen.get('schema')!r}")
  if scen.get("batch") != expected_batch or scen.get("launch_nonce") != expected_launch_nonce:
    raise ProfileVerifyError("input_error", f"R1 {label}: batch/launch_nonce mismatch")
  if scen.get("registration_sha256") != expected_registration_sha:
    raise ProfileVerifyError("input_error", f"R1 {label}: registration_sha256 mismatch")
  if scen.get("observation_v2_sha256") != obs_v2.CONTRACT_SHA256:
    raise ProfileVerifyError("input_error", f"{label}: scenario observation_v2_sha256 mismatch")
  for field, exp_val in (
    ("provider", expected_provider),
    ("provider_kind", expected_provider_kind),
    ("target", expected_target),
    ("row_key", expected_row_key),
    ("temperature", expected_temp),
    ("peak_peer_gate", expected_peer_gate),
  ):
    if scen.get(field) != exp_val:
      raise ProfileVerifyError(
        "input_error", f"{label}: scenario.{field} {scen.get(field)!r} != {exp_val!r}"
      )


def _verify_packages(
  root: Path, required_programs: set[tuple[str, str]], seen_inodes: dict[tuple[int, int], Path]
) -> tuple[dict[str, dict[str, str]], dict[str, dict[str, LoadedPackage]]]:
  """Verify all required packages on disk (no symlinks/aliases) and load them purely offline."""
  pkg_digests: dict[str, dict[str, str]] = {}
  loaded_by_key: dict[str, dict[str, LoadedPackage]] = {}
  for cfg_name, prog in sorted(required_programs):
    pdir = root / "packages" / cfg_name / prog
    key = f"{cfg_name}/{prog}"
    digests: dict[str, str] = {}
    for rel in ("release.yaml", "slot_freeze.json", "A/image.elf", "B/image.elf"):
      fp = pdir / rel
      _check_regular_no_alias(fp, seen_inodes, f"packages/{key}/{rel}")
      digests[rel] = _sha256_file(fp)
    pkg_digests[key] = digests
    rel_obj = load_program_release(
      pdir / "release.yaml", pdir, config_path=_resolve_target_config(root, cfg_name)
    )
    loaded_by_key[key] = dict(rel_obj.packages)
  return pkg_digests, loaded_by_key


def _check_mfe_prefetch_pair_packages(
  loaded: Mapping[str, Mapping[str, LoadedPackage]], target: str, serial_prog: str, pref_prog: str
) -> dict[str, Any]:
  """CONCERN-2: Assert byte-identical setup_policy and exact 2-word nop<->CU_V4_SUBMIT .text diff."""
  ser_pkg = loaded[f"{target}/{serial_prog}"]["A"]
  prf_pkg = loaded[f"{target}/{pref_prog}"]["A"]
  ser_pol = ser_pkg.to_dict()["binding_manifest"]["kernels"][0]["setup_policy"]
  prf_pol = prf_pkg.to_dict()["binding_manifest"]["kernels"][0]["setup_policy"]
  if canonical(ser_pol) != canonical(prf_pol):
    raise ProfileVerifyError(
      "FAIL", f"Row 7 {serial_prog} vs {pref_prog}: setup_policy is not byte-identical"
    )
  if len(ser_pkg.text) != len(prf_pkg.text) or len(ser_pkg.text) % 4 != 0:
    raise ProfileVerifyError("FAIL", f"Row 7 {serial_prog} vs {pref_prog}: .text length mismatch")
  diff_offsets: list[int] = []
  for off in range(0, len(ser_pkg.text), 4):
    if ser_pkg.text[off : off + 4] != prf_pkg.text[off : off + 4]:
      diff_offsets.append(off)
  if len(diff_offsets) != 2:
    raise ProfileVerifyError(
      "FAIL",
      f"Row 7 {serial_prog} vs {pref_prog}: expected exact 2-word .text diff, got {len(diff_offsets)}",
    )
  return {"setup_policy_byte_identical": True, "diff_word_offsets": diff_offsets}


def _check_last_use_pair_packages(
  loaded: Mapping[str, Mapping[str, LoadedPackage]], target: str, whole_prog: str, lu_prog: str
) -> dict[str, Any]:
  """Row 8: Assert byte-identical .text between whole_task and last_use packages."""
  w_pkg = loaded[f"{target}/{whole_prog}"]["A"]
  l_pkg = loaded[f"{target}/{lu_prog}"]["A"]
  if w_pkg.text != l_pkg.text:
    raise ProfileVerifyError("FAIL", f"Row 8 {whole_prog} vs {lu_prog}: .text is not byte-identical")
  w_lu = w_pkg.to_dict()["binding_manifest"]["kernels"][0]["setup_policy"]["last_use"]
  l_lu = l_pkg.to_dict()["binding_manifest"]["kernels"][0]["setup_policy"]["last_use"]
  if w_lu.get("mode") != "whole_task" or l_lu.get("mode") != "final_matrix_wait":
    raise ProfileVerifyError("input_error", f"Row 8 {whole_prog}/{lu_prog}: wrong last_use.mode")
  return {"text_byte_identical": True, "text_sha256": hashlib.sha256(w_pkg.text).hexdigest()}


def _read_jsonl_body(path: Path) -> list[dict[str, Any]]:
  rows: list[dict[str, Any]] = []
  with path.open("r", encoding="utf-8") as fh:
    for ln in fh:
      s = ln.strip()
      if s:
        rows.append(json.loads(s))
  if len(rows) < 2 or "schema" not in rows[0] or rows[-1].get("complete") is not True:
    raise CaptureError("INCOMPLETE", f"{path.name}: missing header or complete trailer")
  if rows[-1].get("overflow") is not False:
    raise CaptureError("INCOMPLETE", f"{path.name}: stream overflowed")
  body = rows[1:-1]
  if int(rows[-1].get("records", -1)) != len(body):
    raise CaptureError("INCOMPLETE", f"{path.name}: trailer record count mismatch")
  return body


def _resolve_stream_file(
  base_path: Path, seen_inodes: dict[tuple[int, int], Path], label: str
) -> tuple[Path, bool]:
  """Accept either `<name>.jsonl.gz` OR `<name>.jsonl` (never both); check no symlink/inode alias."""
  gz_path = base_path.with_name(base_path.name + ".gz")
  has_raw = base_path.exists() or base_path.is_symlink()
  has_gz = gz_path.exists() or gz_path.is_symlink()
  if has_raw and has_gz:
    raise ProfileVerifyError("input_error", f"{label}: ambiguous dual raw+gz stream files")
  if has_gz:
    _check_regular_no_alias(gz_path, seen_inodes, f"{label}.gz")
    return gz_path, True
  _check_regular_no_alias(base_path, seen_inodes, label)
  return base_path, False


def _gunzip_bounded(src_gz: Path, dst_raw: Path, *, max_bytes: int, label: str) -> int:
  """Stream-decompress a .jsonl.gz file with a strict byte cap (prevents gzip bombs)."""
  written = 0
  try:
    with gzip.open(src_gz, "rb") as fin, dst_raw.open("wb") as fout:
      while True:
        chunk = fin.read(1 << 20)
        if not chunk:
          break
        written += len(chunk)
        if written > max_bytes:
          raise CaptureError(
            "INCOMPLETE", f"{label}: decompressed stream overflow ({written} > {max_bytes})"
          )
        fout.write(chunk)
  except CaptureError:
    raise
  except (OSError, EOFError, ValueError) as exc:
    raise CaptureError("INCOMPLETE", f"{label}: corrupt gzip stream: {exc}") from exc
  return written


@contextmanager
def _passive_stream_view(
  pair_dir: Path,
  seen_inodes: dict[tuple[int, int], Path],
  *,
  label: str,
  required_passive_streams: Sequence[tuple[str, int]],
  optional_passive_streams: Sequence[tuple[str, int]] = (),
) -> Iterator[Path]:
  """Yield a read-safe pair directory with uncompressed views of any `.jsonl.gz` streams.

  Never writes into `pair_dir` (`--readonly` safe). Validates non-alias regular files on the actual
  on-disk files first, and enforces preregistered decompressed byte caps during inflation.
  """
  resolved: list[tuple[str, Path, bool, int]] = []
  any_gz = False
  for rel, cap in required_passive_streams:
    p, is_gz = _resolve_stream_file(pair_dir / "passive" / rel, seen_inodes, f"{label}/{rel}")
    resolved.append((rel, p, is_gz, cap))
    any_gz = any_gz or is_gz
  for rel, cap in optional_passive_streams:
    raw_p = pair_dir / "passive" / rel
    gz_p = raw_p.with_name(raw_p.name + ".gz")
    if raw_p.exists() or raw_p.is_symlink() or gz_p.exists() or gz_p.is_symlink():
      p, is_gz = _resolve_stream_file(raw_p, seen_inodes, f"{label}/{rel}")
      resolved.append((rel, p, is_gz, cap))
      any_gz = any_gz or is_gz

  if not any_gz:
    yield pair_dir
    return

  with tempfile.TemporaryDirectory(prefix="cn_v4_26_view_") as td:
    view_dir = Path(td)
    n_src = pair_dir / "normal"
    n_dst = view_dir / "normal"
    n_dst.mkdir(parents=True, exist_ok=True)
    if n_src.is_symlink():
      raise ProfileVerifyError("input_error", f"{label}: symlink normal/ directory")
    if n_src.is_dir():
      for item in n_src.iterdir():
        if item.is_symlink():
          raise ProfileVerifyError("input_error", f"{label}: symlink in normal/: {item.name}")
        if item.is_file():
          shutil.copyfile(item, n_dst / item.name)
    p_src = pair_dir / "passive"
    p_dst = view_dir / "passive"
    p_dst.mkdir(parents=True, exist_ok=True)
    probe_src = p_src / "probe"
    probe_dst = p_dst / "probe"
    if probe_src.is_symlink():
      raise ProfileVerifyError("input_error", f"{label}: symlink passive/probe/ directory")
    if probe_src.is_dir():
      probe_dst.mkdir(parents=True, exist_ok=True)

    gz_rels = {rel for rel, _, is_gz, _ in resolved if is_gz}
    for item in p_src.iterdir():
      if item.name == "probe":
        continue
      if item.is_symlink():
        raise ProfileVerifyError("input_error", f"{label}: symlink in passive/: {item.name}")
      if item.name.endswith(".jsonl.gz") and item.name[:-3] in gz_rels:
        continue
      if item.is_file():
        shutil.copyfile(item, p_dst / item.name)
    if probe_src.is_dir():
      for item in probe_src.iterdir():
        if item.is_symlink():
          raise ProfileVerifyError("input_error", f"{label}: symlink in passive/probe/: {item.name}")
        rel_key = f"probe/{item.name}"
        if item.name.endswith(".jsonl.gz") and rel_key[:-3] in gz_rels:
          continue
        if item.is_file():
          shutil.copyfile(item, probe_dst / item.name)

    for rel, src_path, is_gz, cap in resolved:
      if is_gz:
        dst_path = p_dst / rel
        dst_path.parent.mkdir(parents=True, exist_ok=True)
        _gunzip_bounded(src_path, dst_path, max_bytes=cap, label=f"{label}/{rel}")
    yield view_dir


def check_row7_mfe_overlap(
  pair: Path,
  *,
  n: int,
  prefetched: bool,
  measured_window: tuple[int, int] | None = None,
  measured_owners: set[tuple[int, int]] | None = None,
) -> dict[str, Any]:
  """CONCERN-3.1 + R25 exact join for Row 7 MFE Frame-write x PE effective compute overlap.

  Joins `edges.jsonl` `transport` `stage=="frame_write"` against same-edge `w4_payload.jsonl`
  `bank_write` on `int(w4["req_id"], 16) == edges["segment"] == int(mfe_w6["terminal_id"], 16)` AND
  `edges["move_key"] == int(mfe_w6["txn_id"], 16)` within enclosing `mfe_w6.jsonl` `inbound`
  `[seg_req, local_close]` intervals coinciding with same-owner `effective_work > 0` PE edges.
  Under R25, partitions overlap edges into `measured` (strictly inside measured_window AND
  belonging to measured_owners) vs `prime` vs `full_session`, enforcing PASS/FAIL strictly on
  `measured` so warm priming can never substitute for the measured window.
  """
  passive = pair / "passive"
  probe_dir = passive / "probe"
  w4_rows = _read_jsonl_body(probe_dir / "w4_payload.jsonl")
  mfe_rows = _read_jsonl_body(probe_dir / "mfe_w6.jsonl")
  stall_rows = _read_jsonl_body(probe_dir / "stall_and_am.jsonl")
  measured_owners_lo16 = (
    {(c, g & 0xFFFF) for c, g in measured_owners} if measured_owners is not None else None
  )

  # Index w4_payload bank_write by (edge, segment_id) where segment_id = int(req_id, 16) (CONCERN-3.1!).
  w4_bw: set[tuple[int, int]] = set()
  for r in w4_rows:
    if r.get("path_kind") == "bank_write":
      w4_bw.add((int(r["edge"]), int(str(r["req_id"]), 16)))

  # Index mfe_w6 inbound segments: (move_key, segment) -> (seg_req_edge, local_close_edge).
  seg_span: dict[tuple[int, int], list[int]] = {}
  for r in mfe_rows:
    if r.get("direction") != "inbound":
      continue
    mk = int(str(r["txn_id"]), 16)
    seg = int(str(r["terminal_id"]), 16)
    e = int(r["edge"])
    span = seg_span.setdefault((mk, seg), [e, e])
    span[0] = min(span[0], e)
    span[1] = max(span[1], e)

  # Index effective MAC edges per owner (ctx_slot, ctx_gen_lo16) from stall_and_am.jsonl (N=1 and N=3).
  mac_edges: set[tuple[int, int, int]] = set()  # (edge, ctx_slot, ctx_gen_lo16)
  for r in stall_rows:
    if (
      r.get("source_delivery_kind") in ("vrf_mac", "preload_mac")
      and int(r.get("effective_work", 0)) > 0
      and isinstance(r.get("owner"), dict)
    ):
      own = r["owner"]
      mac_edges.add((int(r["edge"]), int(own["ctx_slot"]), int(str(own["ctx_generation"]), 16) & 0xFFFF))

  pair_win = read_pair_window(pair / "normal", passive)
  verified_fw_edges: set[int] = set()
  measured_overlap_edges: set[int] = set()
  prime_overlap_edges: set[int] = set()
  full_overlap_edges: set[int] = set()
  unmatched_fw = 0
  for row in iter_pair_rows(passive, pair_win, instances=n):
    edge = int(row["edge"])
    for tr in row.get("transport") or ():
      if tr.get("stage") != "frame_write":
        continue
      mk = int(tr["move_key"])
      seg = int(tr["segment"])
      ctx_s = int(tr["ctx_slot"])
      ctx_g = int(tr["ctx_generation"]) & 0xFFFF
      fw_span = seg_span.get((mk, seg))
      if (edge, seg) not in w4_bw or fw_span is None or not (fw_span[0] <= edge <= fw_span[1]):
        unmatched_fw += 1
        continue
      verified_fw_edges.add(edge)
      if (edge, ctx_s, ctx_g) in mac_edges:
        full_overlap_edges.add(edge)
        in_win = measured_window is None or (measured_window[0] <= edge <= measured_window[1])
        in_own = measured_owners_lo16 is None or ((ctx_s, ctx_g) in measured_owners_lo16)
        if in_win and in_own:
          measured_overlap_edges.add(edge)
        else:
          prime_overlap_edges.add(edge)
  if unmatched_fw > 0:
    raise ProfileVerifyError(
      "FAIL",
      f"Row 7 CONCERN-3.1 join failed: {unmatched_fw} frame_write beats "
      "failed w4_payload/mfe_w6 segment join",
    )
  if prefetched and not measured_overlap_edges:
    raise ProfileVerifyError(
      "FAIL",
      f"Row 7 prefetched run had 0 measured MFE frame_write x MAC overlap edges "
      f"(prime={len(prime_overlap_edges)}, full={len(full_overlap_edges)})",
    )
  if not prefetched and measured_overlap_edges:
    raise ProfileVerifyError(
      "FAIL",
      f"Row 7 serial run had unexpected {len(measured_overlap_edges)} measured MFE frame_write x MAC "
      "overlap edges",
    )
  return {
    "n": n,
    "verified_frame_write_edges": len(verified_fw_edges),
    "mfe_mac_overlap_edges": len(measured_overlap_edges),
    "measured_mfe_mac_overlap_edges": len(measured_overlap_edges),
    "prime_mfe_mac_overlap_edges": len(prime_overlap_edges),
    "full_session_mfe_mac_overlap_edges": len(full_overlap_edges),
    "sample_overlap_edges": sorted(measured_overlap_edges)[:16],
  }


def check_row6_ablation_overlaps(
  pair: Path,
  cell: str,
  *,
  n: int = 3,
  measured_window: tuple[int, int] | None = None,
  measured_owners: set[tuple[int, int]] | None = None,
) -> dict[str, Any]:
  """CONCERN-3 + R25: Reconstruct Row 6 cross-block L/M/D witnesses strictly from edges.jsonl.

  Partitions edges into `measured` (strictly inside measured_window AND owner in measured_owners)
  vs `prime` vs `full_session`, and enforces all PASS/FAIL ablation assertions strictly on `measured`.
  """
  passive = pair / "passive"
  pair_win = read_pair_window(pair / "normal", passive)
  l_map: dict[tuple[int, tuple[int, ...], int, int], set[int]] = defaultdict(set)
  m_map: dict[tuple[int, tuple[int, ...], int, int], set[int]] = defaultdict(set)
  d_map: dict[tuple[int, tuple[int, ...], int, int], set[int]] = defaultdict(set)
  tag_to_chain: dict[int, int] = {}
  pending_compute: list[tuple[int, tuple[int, ...], int, int, int]] = []
  for row in iter_pair_rows(passive, pair_win, instances=n):
    edge = int(row["edge"])
    inst = int(row["instance"])
    own_raw = row.get("owner")
    if own_raw is None:
      continue
    own = owner_key(own_raw)
    pgen = int(row["phase_generation"])
    key = (edge, own, pgen, inst)
    mk_to_ch: dict[int, int] = {}
    for ch_obj in row.get("chains") or ():
      if isinstance(ch_obj, dict) and ch_obj.get("logical_chain") is not None:
        mk_to_ch[int(ch_obj["move_key"])] = int(ch_obj["logical_chain"])
    for l_ev in row.get("L") or ():
      if l_ev.get("block") is not None:
        l_map[key].add(int(l_ev["block"]))
    for op_ev in row.get("operand") or ():
      if (
        op_ev.get("stage") == "consume" and op_ev.get("tag") is not None and op_ev.get("block") is not None
      ):
        tag_to_chain[int(op_ev["tag"])] = int(op_ev["block"])
    for pip in row.get("pipeline") or ():
      if pip.get("stage") == "rs_pop" and pip.get("tag") is not None and pip.get("move_key") is not None:
        ch_id = mk_to_ch.get(int(pip["move_key"]))
        if ch_id is not None:
          tag_to_chain[int(pip["tag"])] = ch_id
    for comp in row.get("compute") or ():
      if int(comp.get("valid_lanes", 0)) > 0:
        if comp.get("logical_chain") is not None:
          m_map[key].add(int(comp["logical_chain"]))
        elif comp.get("tag") is not None:
          pending_compute.append((edge, own, pgen, inst, int(comp["tag"])))
    for dr in row.get("D") or ():
      if dr.get("logical_chain") is not None:
        d_map[key].add(int(dr["logical_chain"]))

  for edge, own, pgen, inst, tag in pending_compute:
    ch_id = tag_to_chain.get(tag)
    if ch_id is not None:
      m_map[(edge, own, pgen, inst)].add(ch_id)

  stall_rows = _read_jsonl_body(pair / "passive/probe/stall_and_am.jsonl")
  stall_drain_count = sum(1 for sr in stall_rows if sr.get("source_delivery_kind") == "am_drain")

  # Reconstruct cross-block intersections (distinct chains: L_next > M_curr > D_prev!)
  all_keys = set(l_map) | set(m_map) | set(d_map)
  lm_edges: list[int] = []
  md_edges: list[int] = []
  ld_edges: list[int] = []
  lmd_edges: list[int] = []
  prime_lm: list[int] = []
  prime_md: list[int] = []
  prime_ld: list[int] = []
  prime_lmd: list[int] = []
  for key in sorted(all_keys):
    edge, own, _pgen, _inst = key
    ls, ms, ds = l_map.get(key, set()), m_map.get(key, set()), d_map.get(key, set())
    has_lm = any(lc > mc for lc in ls for mc in ms)
    has_md = any(mc > dc for mc in ms for dc in ds)
    has_ld = any(lc > dc for lc in ls for dc in ds)
    has_lmd = any(lc > mc > dc for lc in ls for mc in ms for dc in ds)
    in_win = measured_window is None or (measured_window[0] <= edge <= measured_window[1])
    in_own = measured_owners is None or ((int(own[1]), int(own[2])) in measured_owners)
    is_measured = in_win and in_own
    if is_measured:
      if has_lm:
        lm_edges.append(edge)
      if has_md:
        md_edges.append(edge)
      if has_ld:
        ld_edges.append(edge)
      if has_lmd:
        lmd_edges.append(edge)
    else:
      if has_lm:
        prime_lm.append(edge)
      if has_md:
        prime_md.append(edge)
      if has_ld:
        prime_ld.append(edge)
      if has_lmd:
        prime_lmd.append(edge)

  if cell == "serial":
    if lm_edges or md_edges or ld_edges or lmd_edges:
      raise ProfileVerifyError(
        "FAIL",
        f"ablation/serial has forbidden measured cross-block overlap: "
        f"LM={len(lm_edges)} MD={len(md_edges)} LD={len(ld_edges)} LMD={len(lmd_edges)}",
      )
  elif cell == "operand_double_only":
    if not lm_edges or md_edges or ld_edges or lmd_edges:
      raise ProfileVerifyError(
        "FAIL",
        f"ablation/operand_double_only measured overlap violation: "
        f"LM={len(lm_edges)} MD={len(md_edges)} LD={len(ld_edges)} LMD={len(lmd_edges)} "
        f"(prime LM={len(prime_lm)})",
      )
  elif cell == "am_double_only":
    if lm_edges or not md_edges or lmd_edges:
      raise ProfileVerifyError(
        "FAIL",
        f"ablation/am_double_only measured overlap violation: "
        f"LM={len(lm_edges)} MD={len(md_edges)} LD={len(ld_edges)} LMD={len(lmd_edges)} "
        f"(prime MD={len(prime_md)})",
      )
  elif cell == "both_double":
    if not lmd_edges:
      raise ProfileVerifyError(
        "FAIL",
        f"ablation/both_double missing required measured L∩M∩D triple witness (prime LMD={len(prime_lmd)})",
      )

  return {
    "cell": cell,
    "cross_LM_edges": len(lm_edges),
    "cross_MD_edges": len(md_edges),
    "cross_LD_edges": len(ld_edges),
    "cross_LMD_edges": len(lmd_edges),
    "prime_cross_LM_edges": len(prime_lm),
    "prime_cross_MD_edges": len(prime_md),
    "prime_cross_LD_edges": len(prime_ld),
    "prime_cross_LMD_edges": len(prime_lmd),
    "full_session_cross_LM_edges": len(lm_edges) + len(prime_lm),
    "full_session_cross_MD_edges": len(md_edges) + len(prime_md),
    "full_session_cross_LD_edges": len(ld_edges) + len(prime_ld),
    "full_session_cross_LMD_edges": len(lmd_edges) + len(prime_lmd),
    "stall_and_am_drain_rows": stall_drain_count,
    "sample_lmd_edges": lmd_edges[:8],
  }


def check_row8_last_use_phase_causality(w1_rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
  """Verify every tile_matrix_last_use_commit follows tile_phase_release and precedes zero phase_opens."""
  phase_opens: dict[tuple[int, int], list[int]] = defaultdict(list)
  phase_releases: dict[tuple[int, int], list[int]] = defaultdict(list)
  lu_commits: dict[tuple[int, int], list[int]] = defaultdict(list)
  for r in w1_rows:
    ek = str(r.get("event_kind", ""))
    if ek not in ("tile_phase_open", "tile_phase_release", "tile_matrix_last_use_commit"):
      continue
    own = r.get("owner")
    edge = r.get("edge")
    if not isinstance(own, Mapping) or edge is None:
      raise ProfileVerifyError("FAIL", f"Row 8 {ek} missing owner or DUT edge")
    cg = (int(own["ctx_slot"]), int(str(own["ctx_generation"]), 16))
    ed = int(edge)
    if ek == "tile_phase_open":
      phase_opens[cg].append(ed)
    elif ek == "tile_phase_release":
      phase_releases[cg].append(ed)
    else:
      lu_commits[cg].append(ed)
  for cg, commits in sorted(lu_commits.items()):
    if len(commits) != 1:
      raise ProfileVerifyError("FAIL", f"Row 8 owner {cg} emitted {len(commits)} MATRIX_LAST_USE commits")
    c_edge = commits[0]
    rels = [e for e in phase_releases.get(cg, ()) if e <= c_edge]
    if not rels:
      raise ProfileVerifyError(
        "FAIL",
        f"Row 8 owner {cg}: spurious tile_matrix_last_use_commit at edge {c_edge} "
        "with no prior tile_phase_release",
      )
    post_opens = [e for e in phase_opens.get(cg, ()) if e >= c_edge]
    if post_opens:
      raise ProfileVerifyError(
        "FAIL",
        f"Row 8 owner {cg}: tile_phase_open at {post_opens} occurred after "
        f"tile_matrix_last_use_commit ({c_edge})",
      )
  return {
    "checked_owners": len(lu_commits),
    "commit_edges": {f"{c}:{g}": es[0] for (c, g), es in sorted(lu_commits.items())},
  }


def _retire_fflags_by_cg(
  retire_path: Path,
) -> tuple[dict[tuple[int, int], int], dict[tuple[int, int], int]]:
  """Compute per-(ctx_slot, ctx_generation) retirement count and accumulated RVV fflags."""
  counts: dict[tuple[int, int], int] = defaultdict(int)
  fflags: dict[tuple[int, int], int] = defaultdict(int)
  with retire_path.open("r", encoding="utf-8") as fh:
    for raw in fh:
      s = raw.strip()
      if not s:
        continue
      rec = json.loads(s)
      words = rec.get("words")
      if not isinstance(words, list) or len(words) < 13:
        raise ProfileVerifyError("input_error", f"malformed retirement record in {retire_path}")
      cg = (int(words[0]), int(words[1]))
      counts[cg] += 1
      if int(words[9]):
        if int(words[12]):
          fflags[cg] = int(words[10])
        else:
          fflags[cg] |= int(words[10])
  return counts, fflags


def _build_profile_return_inputs(
  *,
  waves: Sequence[Any],
  wave_windows: Sequence[Mapping[str, Any]],
  slot_pkgs: Mapping[str, LoadedPackage],
  pass_manifest: Mapping[str, Any],
  label: str,
) -> tuple[dict[tuple[int, int], str], dict[str, tuple[bytes, int]]]:
  """Derive boundary-verified `(ctx_slot, ctx_generation) -> slot` and `(text, text_base)` for R05."""
  wave_slot = {str(w.wave_id): str(w.slot) for w in waves}
  slot_by_owner: dict[tuple[int, int], str] = {}
  for ww in wave_windows:
    wid = str(ww["wave_id"])
    slot = wave_slot.get(wid)
    if slot is None or slot not in slot_pkgs:
      raise ProfileVerifyError("FAIL", f"{label}: wave {wid!r} maps to unknown slot {slot!r}")
    pkg = slot_pkgs[slot]
    if str(ww["program"]["package_hash"]) != pkg.package_hash:
      raise ProfileVerifyError(
        "FAIL", f"{label}: wave {wid!r} package_hash != loaded slot {slot!r} package_hash"
      )
    pair = (int(ww["ctx_slot"]), int(ww["ctx_generation"]))
    if pair in slot_by_owner:
      raise ProfileVerifyError("FAIL", f"{label}: duplicate owner {pair} in wave_windows")
    slot_by_owner[pair] = slot

  man_elf = pass_manifest.get("elf_sha256")
  if not isinstance(man_elf, Mapping):
    raise ProfileVerifyError("INCOMPLETE", f"{label}: passive manifest missing elf_sha256")
  slot_elf: dict[str, tuple[bytes, int]] = {}
  for slot, pkg in slot_pkgs.items():
    img = pkg.view["image"]
    if man_elf.get(slot) != str(img["bytes_sha256"]):
      raise ProfileVerifyError(
        "input_error",
        f"{label}: manifest elf_sha256[{slot!r}] {man_elf.get(slot)!r} != package {img['bytes_sha256']!r}",
      )
    slot_elf[slot] = (pkg.text, int(img["link_layout"]["text_base"]))
  return slot_by_owner, slot_elf


def _assert_legacy_has_no_uce_stream(pair_dir: Path, label: str) -> None:
  """Forbid legacy_vme rows from silently carrying or fabricating a V4 UCE probe stream."""
  probe_dir = pair_dir / "passive/probe"
  for name in ("uce_issue.jsonl", "uce_issue.jsonl.gz"):
    cand = probe_dir / name
    if cand.exists() or cand.is_symlink():
      raise ProfileVerifyError("FAIL", f"{label}: legacy_vme capture unexpectedly carries {cand.name}")


def _verify_outputs_and_flags(
  pair: Path, row: V4ProfileRow, slot_pkgs: Mapping[str, LoadedPackage]
) -> None:
  """Verify output bytes and per-owner VME/RVV flags against independent C047/RVV oracle."""
  normal_win = _read_json_strict(pair / "normal/window.json")
  passive_win = _read_json_strict(pair / "passive/window.json")
  if canonical(normal_win["outputs"]) != canonical(passive_win["outputs"]):
    raise ProfileVerifyError("FAIL", f"{row.row_key}: normal vs passive output digests differ")
  if canonical(normal_win["flags"]) != canonical(passive_win["flags"]):
    raise ProfileVerifyError("FAIL", f"{row.row_key}: normal vs passive flags differ")
  # Verify every final output binary matches exact independent oracle bytes.
  consumed = {w.input_from for w in row.waves if w.input_from is not None}
  for w in row.waves:
    if w.wave_id in consumed:
      continue
    expected_y = w.case.outputs["Y"]
    for side in ("normal", "passive"):
      out_p = pair / side / f"{w.wave_id}.bin"
      if not out_p.is_file():
        raise ProfileVerifyError("INCOMPLETE", f"{row.row_key}: missing output {side}/{w.wave_id}.bin")
      if out_p.read_bytes() != expected_y:
        raise ProfileVerifyError("FAIL", f"{row.row_key}: {side}/{w.wave_id}.bin differs from oracle")
  # Verify per-owner flags on all admitted waves, matched by dispatch_ordinal (admissions order can differ).
  flags_by_cg = {
    (int(f["ctx_slot"]), int(f["ctx_generation"])): (int(f["vme"]), int(f["rvv"]))
    for f in passive_win["flags"]
  }
  adm_by_ord = {owner_key(adm["owner"])[5]: adm for adm in passive_win["admissions"]}
  retire_stats: tuple[dict[tuple[int, int], int], dict[tuple[int, int], int]] | None = None
  for ord_idx, w in enumerate(row.waves):
    if ord_idx not in adm_by_ord:
      raise ProfileVerifyError("INCOMPLETE", f"{row.row_key}: missing admission for ordinal {ord_idx}")
    ok = owner_key(adm_by_ord[ord_idx]["owner"])
    cg = (ok[1], ok[2])
    (kernel,) = slot_pkgs[w.slot].view["binding_manifest"]["kernels"]
    is_legacy_non_vme = row.provider_kind == "legacy_vme" and "native_entry" not in kernel
    if is_legacy_non_vme:
      # Legacy cs1_c2 companion (non-VME) tasks never strobe task_flags_valid_o (rtl_backend.py:619);
      # enforce absence from twin-ledger snapshots and verify RVV fflags on retirements.jsonl.
      if cg in flags_by_cg:
        raise ProfileVerifyError(
          "FAIL",
          f"{row.row_key} {w.wave_id}: legacy non-VME companion unexpectedly published twin-ledger flags",
        )
      if w.case.vme_flags != 0:
        raise ProfileVerifyError(
          "input_error", f"{row.row_key} {w.wave_id}: non-VME companion expects vme_flags != 0"
        )
      if retire_stats is None:
        retire_stats = _retire_fflags_by_cg(pair / "passive/retirements.jsonl")
      ret_counts, ret_fflags = retire_stats
      if ret_counts.get(cg, 0) <= 0:
        raise ProfileVerifyError(
          "INCOMPLETE", f"{row.row_key} {w.wave_id}: zero retirement records for {cg}"
        )
      obs_rvv = ret_fflags.get(cg, 0)
      if obs_rvv != w.case.rvv_flags:
        raise ProfileVerifyError(
          "FAIL", f"{row.row_key} {w.wave_id}: retirement fflags {obs_rvv} != oracle {w.case.rvv_flags}"
        )
      continue
    if cg not in flags_by_cg:
      raise ProfileVerifyError("INCOMPLETE", f"{row.row_key}: missing flag snapshot for {w.wave_id}")
    obs_vme, obs_rvv = flags_by_cg[cg]
    if obs_vme != w.case.vme_flags or obs_rvv != w.case.rvv_flags:
      raise ProfileVerifyError(
        "FAIL",
        f"{row.row_key} {w.wave_id}: flags (vme={obs_vme}, rvv={obs_rvv}) != "
        f"oracle (vme={w.case.vme_flags}, rvv={w.case.rvv_flags})",
      )


def _median_int(values: Sequence[int]) -> int:
  s = sorted(values)
  mid = len(s) // 2
  if len(s) % 2 == 1:
    return s[mid]
  return (s[mid - 1] + s[mid]) // 2


def compute_r9_comparison(
  *,
  base_row: str,
  cand_row: str,
  temperature: str,
  axis: str,
  alias: str | None,
  base_series: obs_v2.Series,
  cand_series: obs_v2.Series,
  base_reps: Sequence[Mapping[str, Any]],
  cand_reps: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
  """Compute R8 exact rational ratios and R9 full-union regression flags (CONCERN-3.6)."""
  change = obs_v2.compare(base_series, cand_series)
  b_edges, c_edges = base_series.edges, cand_series.edges
  b_enq, c_enq = base_series.enqueue_through_ack, cand_series.enqueue_through_ack

  # Steady window median comparison (when both rows have steady_window)
  b_steady_vals = [r["steady_edges"] for r in base_reps if r.get("steady_edges") is not None]
  c_steady_vals = [r["steady_edges"] for r in cand_reps if r.get("steady_edges") is not None]
  steady_reg = False
  steady_ratio_doc: dict[str, Any] | None = None
  if len(b_steady_vals) == 3 and len(c_steady_vals) == 3:
    b_st = sorted(b_steady_vals)[1]
    c_st = sorted(c_steady_vals)[1]
    st_delta = Fraction(c_st, b_st) - 1
    steady_reg = c_st > b_st
    steady_ratio_doc = {
      "baseline_edges": b_st,
      "candidate_edges": c_st,
      "latency_delta_rational": [st_delta.numerator, st_delta.denominator],
      "latency_delta_str": format_exact_rational(st_delta, 4),
    }

  # CONCERN-3.6 two-stage multi-wave queue wait reduction:
  # Stage 1: max(wave.queue_edges) and median(wave.queue_edges) per repetition.
  # Stage 2: median across the 3 repetitions (sorted(vals)[1]).
  b_max_q_reps = [max(r["measured_queue_edges"]) for r in base_reps]
  c_max_q_reps = [max(r["measured_queue_edges"]) for r in cand_reps]
  b_med_q_reps = [_median_int(r["measured_queue_edges"]) for r in base_reps]
  c_med_q_reps = [_median_int(r["measured_queue_edges"]) for r in cand_reps]
  b_max_q, c_max_q = sorted(b_max_q_reps)[1], sorted(c_max_q_reps)[1]
  b_med_q, c_med_q = sorted(b_med_q_reps)[1], sorted(c_med_q_reps)[1]

  batch_queue_delta = (c_enq - c_edges) - (b_enq - b_edges)
  max_task_queue_delta = c_max_q - b_max_q
  median_task_queue_delta = c_med_q - b_med_q

  task_reg = c_edges > b_edges
  enq_reg = c_enq > b_enq
  queue_wait_reg = (batch_queue_delta > 0) or (max_task_queue_delta > 0) or (median_task_queue_delta > 0)
  any_reg = task_reg or enq_reg or steady_reg or queue_wait_reg

  return {
    "baseline": base_row,
    "candidate": cand_row,
    "temperature": temperature,
    "axis": axis,
    "alias": alias,
    "baseline_edges": b_edges,
    "candidate_edges": c_edges,
    "baseline_enqueue_through_ack": b_enq,
    "candidate_enqueue_through_ack": c_enq,
    "throughput_gain_rational": [change.throughput_gain.numerator, change.throughput_gain.denominator],
    "throughput_gain_str": format_exact_rational(change.throughput_gain, 4),
    "latency_regression_rational": [
      change.latency_regression.numerator,
      change.latency_regression.denominator,
    ],
    "latency_regression_str": format_exact_rational(change.latency_regression, 4),
    "queued_latency_regression_rational": [
      change.queued_latency_regression.numerator,
      change.queued_latency_regression.denominator,
    ],
    "queued_latency_regression_str": format_exact_rational(change.queued_latency_regression, 4),
    "steady": steady_ratio_doc,
    "queue_deltas": {
      "batch_queue_delta_edges": batch_queue_delta,
      "max_task_queue_delta_edges": max_task_queue_delta,
      "median_task_queue_delta_edges": median_task_queue_delta,
      "baseline_max_q_spread": max(b_max_q_reps) - min(b_max_q_reps),
      "candidate_max_q_spread": max(c_max_q_reps) - min(c_max_q_reps),
    },
    "task_window_regression": task_reg,
    "enqueue_window_regression": enq_reg,
    "steady_window_regression": steady_reg,
    "queue_wait_regression": queue_wait_reg,
    "enqueue_only_regression": (not task_reg) and enq_reg,
    "steady_only_regression": (not task_reg) and steady_reg,
    "any_regression": any_reg,
  }


def verify_profile_bundle(
  *,
  root: Path,
  enrollment_path: Path,
  witness_path: Path,
  prereg_path: Path = PREREG_PATH,
  v4_25_receipt_path: Path | None = None,
  verify_prereg_pin: bool = True,
  check_prettierignore: bool = True,
  repo_root: Path | None = None,
) -> tuple[dict[str, Any], int]:
  """Run complete pure-offline V4-26 verification and return (receipt_dict, exit_code)."""
  seen_inodes: dict[tuple[int, int], Path] = {}
  errors: list[dict[str, str]] = []
  verdict = "PASS"

  def _record_err(code: str, detail: str) -> None:
    nonlocal verdict
    verdict = combine_verdict(verdict, code)
    errors.append({"code": code, "detail": detail})

  # 1. R7 .prettierignore pin + live contract checks + R3 prereg load.
  try:
    if check_prettierignore:
      verify_prettierignore_pin(repo_root or H.parents[1])
    contract_checks = _verify_contract_and_schema_isolation()
    prereg, prereg_sha = load_prereg(prereg_path, verify_pin=verify_prereg_pin)
  except (ProfileVerifyError, ObservationError, CaptureError) as exc:
    code = _exc_code(exc, "input_error")
    return (
      {
        "schema": "cn_cu_v4_profile_receipt/v1",
        "verdict": code,
        "perf_verdict": "facts_only",
        "e3": "NOT_EVALUATED",
        "errors": [{"code": code, "detail": str(exc)}],
      },
      VERDICT_EXIT[code],
    )

  # 2. R1 External Stage-1 Enrollment & Stage-2 Witness verification.
  try:
    _check_external_0444(enrollment_path, root, seen_inodes, "enrollment")
    _check_external_0444(witness_path, root, seen_inodes, "witness")
    enrollment = _read_json_strict(enrollment_path)
    witness = _read_json_strict(witness_path)
    enrollment_sha = _sha256_file(enrollment_path)
    witness_sha = _sha256_file(witness_path)
    if enrollment.get("schema") != "cn_cu_v4_profile_enrollment/v1":
      raise ProfileVerifyError(
        "input_error", f"R1 unexpected enrollment schema {enrollment.get('schema')!r}"
      )
    if witness.get("schema") != "cn_cu_v4_profile_witness/v1":
      raise ProfileVerifyError("input_error", f"R1 unexpected witness schema {witness.get('schema')!r}")
    if (
      type(enrollment.get("expected_measurement_pairs")) is not int
      or enrollment["expected_measurement_pairs"] != EXPECTED_MEASUREMENT_PAIRS
      or type(enrollment.get("expected_peak_pairs")) is not int
      or enrollment["expected_peak_pairs"] != EXPECTED_PEAK_PAIRS
    ):
      raise ProfileVerifyError("input_error", "R1 enrollment expected pair counts mismatch")
    if witness.get("enrollment_sha256") != enrollment_sha:
      raise ProfileVerifyError(
        "input_error",
        f"R1 witness enrollment_sha256 {witness.get('enrollment_sha256')!r} != actual {enrollment_sha!r}",
      )
    enrolled_at = enrollment.get("enrolled_at")
    closed_at = witness.get("closed_at")
    if (
      type(enrolled_at) is not int
      or type(closed_at) is not int
      or enrolled_at <= 0
      or enrolled_at > closed_at
    ):
      raise ProfileVerifyError(
        "input_error", "R1 enrolled_at/closed_at must be ordered integer UTC epoch seconds"
      )
    batch_ids: dict[str, str] = {}
    for id_field in ("batch", "launch_nonce", "peak_p_batch", "peak_q_batch"):
      val = enrollment.get(id_field)
      if not isinstance(val, str) or not _HEX32_RE.fullmatch(val) or not val.strip("0"):
        raise ProfileVerifyError("input_error", f"R6 invalid 32-hex {id_field}={val!r}")
      batch_ids[id_field] = val
    if len(set(batch_ids.values())) != EXPECTED_BATCH_LAUNCH_IDS:
      raise ProfileVerifyError("input_error", "R6 the 4 batch/launch IDs must be mutually distinct")
    if enrollment.get("prereg_sha256") != prereg_sha:
      raise ProfileVerifyError("input_error", "R1 enrollment prereg_sha256 mismatch")
    witness_digests = witness.get("file_digests")
    if not isinstance(witness_digests, dict) or not witness_digests:
      raise ProfileVerifyError("input_error", "R1 witness file_digests must be a non-empty mapping")
    fdc = witness.get("file_digests_count")
    if type(fdc) is not int or fdc != len(witness_digests):
      raise ProfileVerifyError(
        "input_error", f"R1 witness file_digests_count {fdc!r} != len(file_digests) {len(witness_digests)}"
      )
    omp = witness.get("observed_measurement_pairs")
    opp = witness.get("observed_peak_pairs")
    if (
      type(omp) is not int
      or omp != EXPECTED_MEASUREMENT_PAIRS
      or type(opp) is not int
      or opp != EXPECTED_PEAK_PAIRS
    ):
      raise ProfileVerifyError(
        "input_error", f"R1 witness observed pair counts ({omp!r}, {opp!r}) != (330, 60)"
      )
    actual_files: set[str] = set()
    for sub_name in ("runs", "peak"):
      sub_dir = root / "profile" / sub_name
      if sub_dir.is_dir():
        for fp in sorted(sub_dir.rglob("*")):
          if fp.is_symlink():
            raise ProfileVerifyError("input_error", f"R6 symlink forbidden in profile tree: {fp}")
          if fp.is_file():
            actual_files.add(fp.relative_to(root).as_posix())
    expected_files = set(witness_digests.keys())
    if actual_files != expected_files:
      missing_w = sorted(expected_files - actual_files)[:5]
      extra_w = sorted(actual_files - expected_files)[:5]
      raise ProfileVerifyError(
        "FAIL", f"R1 witness file set mismatch: missing={missing_w}, extra={extra_w}"
      )
    for rel_p, exp_sha in witness_digests.items():
      if _sha256_file(root / rel_p) != exp_sha:
        raise ProfileVerifyError("FAIL", f"R1 witness file digest mismatch for {rel_p}")
  except ProfileVerifyError as exc:
    return (
      {
        "schema": "cn_cu_v4_profile_receipt/v1",
        "verdict": exc.code,
        "perf_verdict": "facts_only",
        "e3": "NOT_EVALUATED",
        "errors": [{"code": exc.code, "detail": exc.detail}],
      },
      VERDICT_EXIT[exc.code],
    )

  # 3. Verify synchronized builds, packages, and fresh R2 gates, then recompute subject_sha256!
  try:
    builds_info, work_tree_digest, cu_source_sha256 = _verify_builds(root, seen_inodes)
    r2_info, gate_digests = _verify_gates_r2(
      root,
      seen_inodes,
      v4_25_receipt_path=v4_25_receipt_path,
      work_tree_digest=work_tree_digest,
      cu_source_sha256=cu_source_sha256,
      builds_info=builds_info,
    )
    cold_rows = profile_row_map("cold")
    warm_rows = profile_row_map("warm")
    peak_cases = peak_case_map()
    req_progs: set[tuple[str, str]] = set()
    for r in cold_rows.values():
      for p in r.programs:
        req_progs.add((r.config, p))
    for p_case in peak_cases.values():
      for p in p_case.programs:
        req_progs.add((p_case.target, p))
    pkg_digests, loaded_pkgs = _verify_packages(root, req_progs, seen_inodes)

    recomputed_subject = compute_v4_profile_subject_sha256(
      prereg_sha256=prereg_sha,
      observation_v2_sha256=obs_v2.CONTRACT_SHA256,
      work_tree_digest=work_tree_digest,
      builds=builds_info,
      packages=pkg_digests,
      gates=gate_digests,
    )
    if recomputed_subject != enrollment.get("subject_sha256"):
      raise ProfileVerifyError(
        "input_error",
        f"R1 recomputed subject_sha256 {recomputed_subject} "
        f"!= enrollment {enrollment.get('subject_sha256')}",
      )
    if recomputed_subject != witness.get("subject_sha256"):
      raise ProfileVerifyError(
        "input_error",
        f"R1 recomputed subject_sha256 {recomputed_subject} != witness {witness.get('subject_sha256')}",
      )
    # Package structural invariants for Row 7 (2-word .text diff) & Row 8 (.text identical)
    row7_pkg_checks = {
      "n1": _check_mfe_prefetch_pair_packages(
        loaded_pkgs, "cu_c2_n1", "v4_mfe_serial_n1", "v4_mfe_prefetched_n1"
      ),
      "n3": _check_mfe_prefetch_pair_packages(
        loaded_pkgs, "cu_c2_n3", "v4_mfe_serial_n3", "v4_mfe_prefetched_n3"
      ),
    }
    row8_pkg_checks = {
      "n3": _check_last_use_pair_packages(
        loaded_pkgs, "cu_c2_n3", "v4_last_use_whole_n3", "v4_last_use_reclaim_n3"
      ),
      "n4": _check_last_use_pair_packages(
        loaded_pkgs, "cu_c2_n4", "v4_last_use_whole_n4", "v4_last_use_reclaim_n4"
      ),
    }
  except (ProfileVerifyError, ObservationError, CaptureError) as exc:
    code = _exc_code(exc, "input_error")
    return (
      {
        "schema": "cn_cu_v4_profile_receipt/v1",
        "verdict": code,
        "perf_verdict": "facts_only",
        "e3": "NOT_EVALUATED",
        "errors": [{"code": code, "detail": str(exc)}],
      },
      VERDICT_EXIT[code],
    )

  # 4. Grade ALL 330 measurement pairs (retaining every row/failure/missing in full ledger — R4!).
  b_lim_doc = prereg["limits"]["boundary"]
  b_limits = BoundaryLimits(
    max_beats=int(b_lim_doc["max_beats"]),
    max_tickets=int(b_lim_doc["max_tickets"]),
    max_file_bytes=int(b_lim_doc["max_file_bytes"]),
  )
  edges_max_bytes = int(prereg["limits"]["edges"]["max_total_bytes"])
  v4_stream_caps = {s: int(prereg["limits"]["v4_streams"][s]["max_total_bytes"]) for s in V4_PROBE_STREAMS}
  rvv_stream_cap = max(edges_max_bytes, 1 << 30)
  all_row_specs = [*prereg["measurements"]["active_rows"], *prereg["measurements"]["scaling_rows"]]
  equal_row_ids = {r["id"] for r in prereg["measurements"]["active_rows"]}
  controls_by_row: dict[str, obs_v2.ComparisonRow] = {}
  session_nonces: set[str] = set()
  batch_id_set = set(batch_ids.values())
  measurement_ledger: list[dict[str, Any]] = []
  equal_samples: list[obs_v2.Sample] = []
  reps_by_cell: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)

  for rspec in all_row_specs:
    row_id = str(rspec["id"])
    ctrl_sha = hashlib.sha256(
      canonical({"work": int(rspec["work"]), "group": str(rspec["controls_group"])})
    ).hexdigest()
    if row_id in equal_row_ids:
      controls_by_row[row_id] = obs_v2.ComparisonRow(ctrl_sha, int(rspec["work"]))
    for temp in ("cold", "warm"):
      row_obj = cold_rows[row_id] if temp == "cold" else warm_rows[row_id]
      slot_pkgs = {
        slot: loaded_pkgs[f"{row_obj.config}/{prog}"][slot]
        for slot, prog in zip("AB"[: len(row_obj.programs)], row_obj.programs, strict=True)
      }
      for rep in (1, 2, 3):
        pair_dir = root / "profile/runs" / row_id / temp / f"rep{rep}"
        rec: dict[str, Any] = {
          "row": row_id,
          "temperature": temp,
          "repetition": rep,
          "provider_kind": row_obj.provider_kind,
          "status": "PASS",
        }
        try:
          if not pair_dir.is_dir():
            raise ProfileVerifyError("INCOMPLETE", f"missing measurement pair directory {pair_dir}")
          # Check nonces, regular files, and R1 batch match
          norm_m_p = pair_dir / "normal/manifest.json"
          pass_m_p = pair_dir / "passive/manifest.json"
          for mp, ml in (
            (norm_m_p, f"{row_id}/{temp}/rep{rep}/normal/manifest.json"),
            (pass_m_p, f"{row_id}/{temp}/rep{rep}/passive/manifest.json"),
          ):
            _check_regular_no_alias(mp, seen_inodes, ml)
          norm_m = _read_json_strict(norm_m_p)
          pass_m = _read_json_strict(pass_m_p)
          n_nonce, p_nonce = str(norm_m.get("nonce", "")), str(pass_m.get("nonce", ""))
          for nn in (n_nonce, p_nonce):
            if not _HEX32_RE.fullmatch(nn) or not nn.strip("0"):
              raise ProfileVerifyError("input_error", f"R6 invalid session nonce {nn!r}")
            if nn in batch_id_set:
              raise ProfileVerifyError(
                "input_error", f"R6 session nonce collides with batch/launch ID {nn!r}"
              )
            if nn in session_nonces:
              raise ProfileVerifyError("input_error", f"R6 duplicate session nonce {nn!r}")
            session_nonces.add(nn)
          for m_obj, m_tag in ((norm_m, "normal"), (pass_m, "passive")):
            _verify_session_manifest(
              m_obj,
              label=f"{row_id}/{temp}/rep{rep}/{m_tag}",
              builds_info=builds_info,
              work_tree_digest=work_tree_digest,
              expected_provider=row_obj.provider,
              expected_provider_kind=row_obj.provider_kind,
              expected_target=row_obj.config,
              expected_row_key=row_id,
              expected_temp=temp,
              expected_program_epoch=row_obj.expected_program_epoch,
              expected_batch=batch_ids["batch"],
              expected_launch_nonce=batch_ids["launch_nonce"],
              expected_registration_sha=enrollment_sha,
              expected_peer_gate=None,
            )

          # Replay boundary purely offline via V4-native grade_v4_boundary()
          brep = grade_v4_boundary(
            pair_dir / "normal",
            pair_dir / "passive",
            waves=row_obj.waves,
            packages=slot_pkgs,
            workload=row_obj.workload,
            temperature=temp,
            expected_program_epoch=row_obj.expected_program_epoch,
            limits=b_limits,
            provider_kind=row_obj.provider_kind,
            steady_exclusions=row_obj.steady_exclusions,
          )
          _verify_outputs_and_flags(pair_dir, row_obj, slot_pkgs)

          # Physical probe stream verification (supports lossless .jsonl.gz via bounded temp view)
          if row_obj.provider_kind == "legacy_vme":
            _assert_legacy_has_no_uce_stream(pair_dir, f"{row_id}/{temp}/rep{rep}")
            rec["stalls"] = {"status": "N/A", "reason": "legacy_A_unobservable_without_v4_probes"}
          else:
            n_inst = {"cu_v4_n1": 1, "cu_v4_n2": 2, "cu_v4_n3": 3, "cu_v4_n4": 4}[row_obj.provider_kind]
            ret_slot_by_owner, ret_slot_elf = _build_profile_return_inputs(
              waves=row_obj.waves,
              wave_windows=brep["wave_windows"],
              slot_pkgs=slot_pkgs,
              pass_manifest=pass_m,
              label=f"{row_id}/{temp}/rep{rep}",
            )
            req_streams: list[tuple[str, int]] = [
              ("edges.jsonl", edges_max_bytes),
              *((f"probe/{st_name}.jsonl", v4_stream_caps[st_name]) for st_name in V4_PROBE_STREAMS),
            ]
            if row_obj.provider_kind == "cu_v4_n1":
              req_streams.append((N1_PE_FILE, edges_max_bytes))
            if row_obj.workload == "rvv_steady":
              for rf in V4_PRESERVED_RVV_FILES:
                req_streams.append((f"probe/{rf}", rvv_stream_cap))
            opt_streams = [
              ("probe/issue_raw.jsonl", rvv_stream_cap),
              ("probe/v4_entry.jsonl", rvv_stream_cap),
              ("probe/arch_raw.jsonl", rvv_stream_cap),
            ]
            if row_obj.workload != "rvv_steady":
              opt_streams.append(("probe/rvv_falu_uop.jsonl", rvv_stream_cap))
            with _passive_stream_view(
              pair_dir,
              seen_inodes,
              label=f"{row_id}/{temp}/rep{rep}",
              required_passive_streams=req_streams,
              optional_passive_streams=opt_streams,
            ) as view_dir:
              pdir = view_dir / "passive/probe"
              pass_win = _read_json_strict(pair_dir / "passive/window.json")
              last_edge = int(pass_win["status"]["0"]["posedge_count"])
              probe_summary = verify_v4_probe_bundle(
                view_dir / "passive",
                instances=n_inst,
                last_edge=last_edge,
                check_rvv=(row_obj.workload == "rvv_steady"),
                supply_run=p_nonce if row_obj.workload == "rvv_steady" else None,
                return_slot_by_owner=ret_slot_by_owner,
                return_slot_elf=ret_slot_elf,
                require_return_falu=(row_obj.workload == "rvv_steady"),
              )
              if probe_summary.get("run") != _sha256_file(pass_m_p):
                raise ProfileVerifyError(
                  "input_error", f"{row_id}/{temp}/rep{rep}: passive probe run digest mismatch"
                )
              stall_rows = _read_jsonl_body(pdir / "stall_and_am.jsonl")
              sd = deduplicate_stall_bits(stall_rows)
              rec["stalls"] = {
                "stall_scope": sd["stall_scope"],
                "per_bit_edge_counts": sd["per_bit_edge_counts"],
                "stall_union_edges": sd["stall_union_edges"],
                "never_sum_overlapping_waits": True,
              }
              if row_obj.workload == "rvv_steady":
                rec["rvv_streams"] = verify_preserved_rvv_streams(
                  pdir, last_edge=last_edge, supply_run=p_nonce
                )
              elif row_obj.workload == "ablation":
                m_win = (int(brep["admission_edge"]), int(brep["final_l2_ack_edge"]))
                m_own = {
                  (int(w["ctx_slot"]), int(w["ctx_generation"]))
                  for w in brep["wave_windows"]
                  if not w["warmup"]
                }
                rec["ablation_overlaps"] = check_row6_ablation_overlaps(
                  view_dir, row_obj.name, n=n_inst, measured_window=m_win, measured_owners=m_own
                )
              elif row_obj.workload == "control_mfe_prefetch":
                m_win = (int(brep["admission_edge"]), int(brep["final_l2_ack_edge"]))
                m_own = {
                  (int(w["ctx_slot"]), int(w["ctx_generation"]))
                  for w in brep["wave_windows"]
                  if not w["warmup"]
                }
                rec["mfe_overlap"] = check_row7_mfe_overlap(
                  view_dir,
                  n=n_inst,
                  prefetched=row_obj.name.endswith("prefetched"),
                  measured_window=m_win,
                  measured_owners=m_own,
                )
              elif row_obj.workload == "control_w1_last_use":
                w1_rows = _read_jsonl_body(pdir / "w1_budget.jsonl")
                if row_obj.name.endswith("last_use"):
                  qres = check_v4_last_use_quota(
                    w1_rows, instances=n_inst, require_early_overlap=(n_inst == 3)
                  )
                  caus = check_row8_last_use_phase_causality(w1_rows)
                  if n_inst == 4:
                    min_commits = 2 if temp == "cold" else 3
                    if (
                      len(qres["tile_lu_commits"]) < min_commits
                      or qres["max_reserved_pairs"] != 4
                      or qres["max_reserved_terminals"] != 16
                    ):
                      raise ProfileVerifyError(
                        "FAIL", f"Row 8 n4_last_use conservation/commit check failed: {qres}"
                      )
                  rec["last_use_quota"] = {**qres, "phase_causality": caus}
                else:
                  lu_cnt = sum(1 for r in w1_rows if r.get("event_kind") == "tile_matrix_last_use_commit")
                  if lu_cnt != 0:
                    raise ProfileVerifyError(
                      "FAIL", f"Row 8 {row_obj.name} emitted {lu_cnt} unexpected MATRIX_LAST_USE commits"
                    )
                  rec["last_use_quota"] = {"tile_lu_commits": 0}

          steady_edges = brep["steady_window"]["edges"] if brep.get("steady_window") else None
          rec.update(
            normal_run=n_nonce,
            passive_run=p_nonce,
            task_window_edges=int(brep["task_window_edges"]),
            enqueue_through_ack=int(brep["enqueue_through_ack"]),
            steady_edges=steady_edges,
            measured_queue_edges=list(brep["measured_queue_edges"]),
            total_l2_bytes=int(brep["total_l2_bytes"]),
            l2_read_bytes=int(brep["l2_read_bytes"]),
            l2_write_bytes=int(brep["l2_write_bytes"]),
            program_bytes=int(brep["program_bytes"]),
            intermediate_l2_bytes=int(brep["intermediate_l2_bytes"]),
            boundary_beats=int(brep["boundary_beats"]),
          )
          reps_by_cell[(row_id, temp)].append(rec)
          if row_id in equal_row_ids:
            equal_samples.append(
              obs_v2.Sample(
                batch=batch_ids["batch"],
                registration_sha256=enrollment_sha,
                row=row_id,
                temperature=temp,
                repetition=rep,
                normal_run=n_nonce,
                passive_run=p_nonce,
                observed=controls_by_row[row_id],
                edges=int(brep["task_window_edges"]),
                enqueue_through_ack=int(brep["enqueue_through_ack"]),
                functional="PASS",
              )
            )
        except (ProfileVerifyError, ObservationError, CaptureError) as exc:
          code = _exc_code(exc, "FAIL")
          rec["status"] = code
          rec["error"] = str(exc)
          _record_err(code, f"{row_id}/{temp}/rep{rep}: {exc}")
          if row_id in equal_row_ids:
            equal_samples.append(
              obs_v2.Sample(
                batch=batch_ids["batch"],
                registration_sha256=enrollment_sha,
                row=row_id,
                temperature=temp,
                repetition=rep,
                normal_run="0" * 32,
                passive_run="0" * 32,
                observed=controls_by_row[row_id],
                edges=1,
                enqueue_through_ack=1,
                functional=code,
              )
            )
        measurement_ledger.append(rec)

  # 5. Summarize equal-work cells via cu_perf_observation_v2 & compute 76 comparisons + R9 regressions!
  comparisons_out: list[dict[str, Any]] = []
  regressions_retained: list[dict[str, Any]] = []
  contention_ratios: list[dict[str, Any]] = []
  scaling_summary: list[dict[str, Any]] = []
  try:
    series_map = obs_v2.summarize(batch_ids["batch"], enrollment_sha, controls_by_row, equal_samples)
    for comp_spec in prereg["measurements"]["active_comparisons"]:
      b_id, c_id = str(comp_spec["baseline"]), str(comp_spec["candidate"])
      axis = str(comp_spec["axis"])
      alias = comp_spec.get("alias")
      for temp in ("cold", "warm"):
        cres = compute_r9_comparison(
          base_row=b_id,
          cand_row=c_id,
          temperature=temp,
          axis=axis,
          alias=str(alias) if alias is not None else None,
          base_series=series_map[(b_id, temp)],
          cand_series=series_map[(c_id, temp)],
          base_reps=reps_by_cell[(b_id, temp)],
          cand_reps=reps_by_cell[(c_id, temp)],
        )
        comparisons_out.append(cres)
        if cres["any_regression"]:
          regressions_retained.append(cres)

    # 5 contention ratios: dual / (ctx0 + ctx1)
    for variant in ("A", "B", "pool_control", "C", "N4"):
      for temp in ("cold", "warm"):
        s0 = series_map[(f"dual_contention/{variant}_ctx0", temp)]
        s1 = series_map[(f"dual_contention/{variant}_ctx1", temp)]
        s_dual = series_map[(f"dual_contention/{variant}_dual", temp)]
        ratio = Fraction(s_dual.edges, s0.edges + s1.edges)
        contention_ratios.append(
          {
            "variant": variant,
            "temperature": temp,
            "ctx0_edges": s0.edges,
            "ctx1_edges": s1.edges,
            "dual_edges": s_dual.edges,
            "dual_over_sum_solos_rational": [ratio.numerator, ratio.denominator],
            "dual_over_sum_solos_str": format_exact_rational(ratio, 4),
          }
        )

    # Segregated scaling summary (NEVER passed into obs_v2.compare()!)
    for temp in ("cold", "warm"):
      ref_reps = reps_by_cell.get(("dense_steady/N4_dual_interleaved", temp), [])
      sc_reps = reps_by_cell.get(("dense_steady/N4_dual_2x_scale", temp), [])
      if len(ref_reps) == 3 and len(sc_reps) == 3:
        ref_e = sorted(r["task_window_edges"] for r in ref_reps)[1]
        sc_e = sorted(r["task_window_edges"] for r in sc_reps)[1]
        ref_tp = Fraction(1_048_576, ref_e)
        sc_tp = Fraction(2_097_152, sc_e)
        tp_ratio = sc_tp / ref_tp
        scaling_summary.append(
          {
            "baseline_1x": "dense_steady/N4_dual_interleaved",
            "scaling_2x": "dense_steady/N4_dual_2x_scale",
            "temperature": temp,
            "segregated_from_equal_work_compare": True,
            "edges_1x": ref_e,
            "edges_2x": sc_e,
            "macs_per_edge_1x_str": format_exact_rational(ref_tp, 4),
            "macs_per_edge_2x_str": format_exact_rational(sc_tp, 4),
            "throughput_ratio_2x_over_1x_rational": [tp_ratio.numerator, tp_ratio.denominator],
            "throughput_ratio_2x_over_1x_str": format_exact_rational(tp_ratio, 4),
          }
        )
  except ObservationError as exc:
    _record_err(exc.code, f"summarize/compare: {exc.detail}")

  # 6. Grade ALL 60 peak pairs via V4-native cu_v4_peak_diag.py (R5).
  peak_ledger: list[dict[str, Any]] = []
  explicit_recheck: dict[str, list[dict[str, Any]]] = {"cu_c2_n3/vme2": [], "cu_c2_n4/vme0..3": []}
  for pspec in prereg["peak_diagnosis"]["pairs"]:
    pid = str(pspec["id"])
    pc: V4PeakCase = peak_cases[pid]
    pair_dir = root / "profile/peak" / pid
    prec: dict[str, Any] = {
      "id": pid,
      "target": pc.target,
      "instance": pc.instance,
      "mode": pc.mode,
      "launch_policy": pc.launch_policy,
      "peer_gate": pc.peer_gate,
      "status": "PASS",
    }
    try:
      if not pair_dir.is_dir():
        raise ProfileVerifyError("INCOMPLETE", f"missing peak pair directory {pair_dir}")
      norm_m_p = pair_dir / "normal/manifest.json"
      pass_m_p = pair_dir / "passive/manifest.json"
      for mp, ml in (
        (norm_m_p, f"peak/{pid}/normal/manifest.json"),
        (pass_m_p, f"peak/{pid}/passive/manifest.json"),
      ):
        _check_regular_no_alias(mp, seen_inodes, ml)
      norm_m = _read_json_strict(norm_m_p)
      pass_m = _read_json_strict(pass_m_p)
      n_nonce, p_nonce = str(norm_m.get("nonce", "")), str(pass_m.get("nonce", ""))
      for nn in (n_nonce, p_nonce):
        if not _HEX32_RE.fullmatch(nn) or not nn.strip("0"):
          raise ProfileVerifyError("input_error", f"R6 invalid peak session nonce {nn!r}")
        if nn in batch_id_set or nn in session_nonces:
          raise ProfileVerifyError("input_error", f"R6 duplicate or colliding peak session nonce {nn!r}")
        session_nonces.add(nn)
      exp_pbatch = batch_ids["peak_p_batch"] if pc.launch_policy == "peak_p" else batch_ids["peak_q_batch"]
      for m_obj, m_tag in ((norm_m, "normal"), (pass_m, "passive")):
        _verify_session_manifest(
          m_obj,
          label=f"peak/{pid}/{m_tag}",
          builds_info=builds_info,
          work_tree_digest=work_tree_digest,
          expected_provider=pc.provider,
          expected_provider_kind=pc.provider_kind,
          expected_target=pc.target,
          expected_row_key=f"peak/{pid}",
          expected_temp="cold",
          expected_program_epoch=0,
          expected_batch=exp_pbatch,
          expected_launch_nonce=batch_ids["launch_nonce"],
          expected_registration_sha=enrollment_sha,
          expected_peer_gate=pc.peer_gate,
        )
      slot_pkgs = {
        slot: loaded_pkgs[f"{pc.target}/{prog}"][slot]
        for slot, prog in zip("AB"[: len(pc.programs)], pc.programs, strict=True)
      }
      brep = grade_v4_boundary(
        pair_dir / "normal",
        pair_dir / "passive",
        waves=pc.waves,
        packages=slot_pkgs,
        workload="peak",
        temperature="cold",
        expected_program_epoch=0,
        limits=b_limits,
        provider_kind=pc.provider_kind,
        steady_exclusions=None,
      )
      _verify_outputs_and_flags(pair_dir, pc.to_profile_row(), slot_pkgs)
      peak_slot_by_owner, peak_slot_elf = _build_profile_return_inputs(
        waves=pc.waves,
        wave_windows=brep["wave_windows"],
        slot_pkgs=slot_pkgs,
        pass_manifest=pass_m,
        label=f"peak/{pid}",
      )
      req_peak_streams: list[tuple[str, int]] = [
        ("edges.jsonl", edges_max_bytes),
        *((f"probe/{st_name}.jsonl", v4_stream_caps[st_name]) for st_name in V4_PROBE_STREAMS),
        ("probe/issue_raw.jsonl", rvv_stream_cap),
      ]
      if pc.n == 1:
        req_peak_streams.append((N1_PE_FILE, edges_max_bytes))
      opt_peak_streams = [
        *((f"probe/{rf}", rvv_stream_cap) for rf in V4_PRESERVED_RVV_FILES),
        ("probe/v4_entry.jsonl", rvv_stream_cap),
        ("probe/arch_raw.jsonl", rvv_stream_cap),
      ]
      with _passive_stream_view(
        pair_dir,
        seen_inodes,
        label=f"peak/{pid}",
        required_passive_streams=req_peak_streams,
        optional_passive_streams=opt_peak_streams,
      ) as view_dir:
        pass_win = _read_json_strict(pair_dir / "passive/window.json")
        probe_summary = verify_v4_probe_bundle(
          view_dir / "passive",
          instances=pc.n,
          last_edge=int(pass_win["status"]["0"]["posedge_count"]),
          check_rvv=False,
          return_slot_by_owner=peak_slot_by_owner,
          return_slot_elf=peak_slot_elf,
          require_return_falu=False,
        )
        run_sha = _sha256_file(pass_m_p)
        if probe_summary.get("run") != run_sha:
          raise ProfileVerifyError("input_error", f"peak/{pid}: passive probe run digest mismatch")
        target_cfg = yaml.safe_load(_resolve_target_config(root, pc.target).read_bytes())
        diag = grade_v4_peak_pair(
          case=pc,
          pair=view_dir,
          boundary_report=brep,
          target=target_cfg,
          library_sha256=builds_info[pc.provider]["library_sha256"],
          packages=slot_pkgs,
          run_sha256=run_sha,
        )
      prec.update(diag)
      prec["normal_run"] = n_nonce
      prec["passive_run"] = p_nonce
      if pc.target == "cu_c2_n3" and pc.instance == 2:
        explicit_recheck["cu_c2_n3/vme2"].append(prec)
      if pc.target == "cu_c2_n4":
        explicit_recheck["cu_c2_n4/vme0..3"].append(prec)
    except (ProfileVerifyError, ObservationError, CaptureError) as exc:
      code = _exc_code(exc, "FAIL")
      prec["status"] = code
      prec["error"] = str(exc)
      _record_err(code, f"peak/{pid}: {exc}")
    peak_ledger.append(prec)

  # 7. R6 Global Nonce & Batch/Launch ID separation audit (780 + 4 = 784).
  if verdict == "PASS" and len(session_nonces) != EXPECTED_TOTAL_SESSIONS:
    _record_err(
      "INCOMPLETE",
      f"R6 expected {EXPECTED_TOTAL_SESSIONS} unique session nonces, got {len(session_nonces)}",
    )
  total_distinct = len(session_nonces | batch_id_set)
  if verdict == "PASS" and total_distinct != EXPECTED_DISTINCT_IDS:
    _record_err(
      "input_error", f"R6 expected {EXPECTED_DISTINCT_IDS} total distinct IDs, got {total_distinct}"
    )

  receipt: dict[str, Any] = {
    "schema": "cn_cu_v4_profile_receipt/v1",
    "verdict": verdict,
    "authority": {
      "perf_verdict": "facts_only",
      "threshold_evaluated": False,
      "thresholds": None,
      "e3": "NOT_EVALUATED",
      "d_variant": "suspended",
      "forbid_theoretical_peak_as_measured": True,
      "retain_all_regressions": True,
      "never_sum_overlapping_waits": True,
    },
    "provenance": {
      "prereg_sha256": prereg_sha,
      "enrollment_sha256": enrollment_sha,
      "witness_sha256": witness_sha,
      "subject_sha256": recomputed_subject,
      "enrolled_at": enrollment["enrolled_at"],
      "closed_at": witness["closed_at"],
      "work_tree_digest": work_tree_digest,
      "cu_source_sha256": cu_source_sha256,
    },
    "id_accounting_r6": {
      "unique_session_nonces": len(session_nonces),
      "batch_launch_ids": batch_ids,
      "batch_launch_id_count": len(batch_ids),
      "total_distinct_ids": total_distinct,
      "disjoint": len(session_nonces & batch_id_set) == 0,
    },
    "contract_checks": contract_checks,
    "r2_gates": r2_info,
    "builds": builds_info,
    "package_invariants": {"row7_mfe_prefetch": row7_pkg_checks, "row8_w1_last_use": row8_pkg_checks},
    "suspended_d_rows": [
      {"id": str(r), "status": "SUSPENDED_D_VARIANT"} for r in prereg["measurements"]["suspended_d_rows"]
    ],
    "counts": {
      "measurement_pairs_total": len(measurement_ledger),
      "measurement_pairs_pass": sum(1 for r in measurement_ledger if r["status"] == "PASS"),
      "peak_pairs_total": len(peak_ledger),
      "peak_pairs_pass": sum(1 for r in peak_ledger if r["status"] == "PASS"),
      "peak_reached": sum(1 for r in peak_ledger if r.get("saturation_status") == "REACHED"),
      "peak_not_reached": sum(1 for r in peak_ledger if r.get("saturation_status") == "NOT_REACHED"),
      "comparisons_total": len(comparisons_out),
      "regressions_retained_count": len(regressions_retained),
    },
    "measurement_ledger": measurement_ledger,
    "comparisons": comparisons_out,
    "regressions_retained": regressions_retained,
    "contention_ratios": contention_ratios,
    "segregated_scaling": scaling_summary,
    "peak_ledger": peak_ledger,
    "peak_explicit_recheck": explicit_recheck,
    "errors": errors,
  }
  return receipt, VERDICT_EXIT[verdict]


def main(argv: Sequence[str] | None = None) -> int:
  ap = argparse.ArgumentParser(description="Pure-offline V4-26 profile & peak verifier")
  ap.add_argument("--root", type=Path, required=True)
  ap.add_argument("--enrollment", type=Path, required=True)
  ap.add_argument("--witness", type=Path, required=True)
  ap.add_argument("--prereg", type=Path, default=PREREG_PATH)
  ap.add_argument("--v4-25-receipt", type=Path, default=None)
  ap.add_argument("--readonly", action="store_true")
  ap.add_argument("--out-receipt", type=Path, default=None)
  ap.add_argument("--compare-receipt", type=Path, default=None)
  ap.add_argument("--skip-prettierignore-check", action="store_true")
  args = ap.parse_args(argv)

  if args.readonly and args.out_receipt is not None:
    out_abs = Path(os.path.abspath(str(args.out_receipt)))
    root_abs = Path(os.path.abspath(str(args.root)))
    if out_abs == root_abs or out_abs.is_relative_to(root_abs):
      print("ERROR: --readonly refuses to write --out-receipt inside --root", file=sys.stderr)
      return VERDICT_EXIT["input_error"]

  receipt, code = verify_profile_bundle(
    root=args.root,
    enrollment_path=args.enrollment,
    witness_path=args.witness,
    prereg_path=args.prereg,
    v4_25_receipt_path=args.v4_25_receipt,
    verify_prereg_pin=True,
    check_prettierignore=not args.skip_prettierignore_check,
  )
  encoded = json.dumps(receipt, indent=2, sort_keys=True) + "\n"
  if args.out_receipt is not None:
    args.out_receipt.parent.mkdir(parents=True, exist_ok=True)
    args.out_receipt.write_text(encoded, encoding="utf-8")
  if args.compare_receipt is not None:
    ref = args.compare_receipt.read_text(encoding="utf-8")
    if encoded != ref:
      print("ERROR: --compare-receipt mismatch (not byte-identical)", file=sys.stderr)
      return VERDICT_EXIT["FAIL"]
  print(
    json.dumps(
      {
        "verdict": receipt["verdict"],
        "counts": receipt.get("counts"),
        "errors": receipt.get("errors", [])[:10],
      },
      sort_keys=True,
    )
  )
  return code


if __name__ == "__main__":
  raise SystemExit(main())
