"""V4-25: Pure-offline independent verifier for N=4 formal examples, external witness, and AT matrix.

Strictly zero `dlopen` of `libcn_cosim.so` and zero Docker execution during `verify` / `--readonly`:
- Enforces Plan §9.3 verdict precedence: `input_error` (3) > `FAIL` (1) > `INCOMPLETE` (2) > `PASS` (0).
- Enforces R1-R7 audit controls (external witness strictly outside `<E>`, `batch_id != launch_nonce`,
  no unwitnessed extra files inside `normal/`/`passive/`, distinct non-aliased `g1` vs `g1_cu`
  `g1_gate_report.json` with live `cu.seal` parity, raw-stream regrade with zero trust in runner
  `summary.json`/`cases/*.json`/pytest logs, global session nonce uniqueness, symlink & inode-alias
  rejection, R7 `.prettierignore` pin). Honestly defers R8-R9 & 9 profile rows to V4-26, derived
  traces/archive to V4-27, and user trace review signoff to V4-28.
- Resolves ALL bundle artifacts strictly relative to `--root <E>` (100% repo-independent for V4-27
  read-only offline replay).
"""

from __future__ import annotations

import copy
import functools
import hashlib
import importlib
import json
import os
import shutil
import stat
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

import yaml

from hardware.coral_nexus.verification.checkers import (
  cu_multi_check,
  cu_n1_check,
  cu_pipeline_check,
  cu_terminal_credits,
)
from hardware.coral_nexus.verification.checkers.cu_edges_check import (
  CaptureError,
  iter_pair_rows,
  read_pair_window,
  read_v4_entry,
)
from hardware.coral_nexus.verification.checkers.cu_quota_check import check_v4_last_use_quota
from hardware.coral_nexus.verification.checkers.cu_regrade import CuExpected
from hardware.coral_nexus.verification.checkers.cu_v4_cancel_check import (
  CANCEL_ROW_CONTRACTS,
  CancelCheckError,
  resolve_cancel_row_contracts,
  verify_cancel_point_r01,
  verify_cancel_point_r02,
  verify_report_owner_counts,
)
from hardware.coral_nexus.verification.checkers.cu_v4_example_check import (
  measure_capture_stream_sizes,
  verify_dual_block_matmul_a_sharing,
  verify_ex4_vs_pure_matmul_and_signed_zero,
  verify_ex5_matmul_add_matmul,
  verify_kloop_preload_slices,
  verify_kloop_serial_control,
  verify_matmul_relu_fusion,
  verify_preload_slot_markers,
  verify_pure_vector_zero_matrix,
  verify_slot_disasm_zero_unknown,
)
from hardware.coral_nexus.verification.checkers.cu_v4_general_check import (
  check_v4_general_pair,
  inspect_dyn2order_accesses,
)
from hardware.coral_nexus.verification.checkers.cu_v4_probe_check import (
  check_at06_rvv_matrix_overlap,
  check_normal_vs_passive_non_interference,
  iter_v4_probe_stream,
)
from hardware.coral_nexus.verification.checkers.cu_v4_r07_r08_check import (
  AMENDMENTS_RELPATH,
  AUTHORITATIVE_AMENDMENTS_SHA256,
  FULL_SCOPE,
  HISTORICAL_PUBLISHED_R3_WITNESS_SHA256,
  REQUIRED_GENERAL_SUBCASE_CONTRACTS,
  R07R08CheckError,
  attach_historical_regrade_marker,
  build_general_check_expectations,
  is_historical_published_r3_witness,
  is_historical_regrade_arch_spec,
  load_and_verify_arch_raw_inputs,
  resolve_arch_oracle_row_contract,
  resolve_arch_row_contract,
  resolve_composite_row_ref,
  resolve_general_row_contracts,
  resolve_legacy_row_contract,
  validate_approved_by,
  validate_packages_and_builds_pins,
  validate_triple_lmd_case_index_and_manifests,
  validate_witness_approval_and_contracts,
  verify_arch_capture_manifest,
  verify_arch_oracle_release_dual_slot,
  verify_at04_control_pins,
  verify_general_row_cross_subcase_invariants,
  verify_general_subcase_consumption_post_regrade,
  verify_general_subcase_pre_regrade,
  verify_tail_subcase_r08,
  verify_triple_lmd_subcase_bindings_and_manifests,
)
from hardware.coral_nexus.verification.checkers.cu_v4_regrade import regrade_v4_pair
from hardware.coral_nexus.verification.checkers.cu_v4_return_check import (
  extract_elf32_text_bytes,
  verify_v4_capture_return_evidence,
)
from hardware.coral_nexus.verification.checkers.cu_v4_row_contracts import (
  RowContractError,
  is_nonzero_hex64,
  verify_legacy_cs1_package_ab,
  verify_refusal_row_pins,
  verify_v4_launch_against_pins,
  verify_v4_release_ab_seals,
)
from hardware.coral_nexus.verification.checkers.rvv_at06_check import _read_falu_uop_stream
from hardware.coral_nexus.verification.matrix.cu_v4_functional_matrix import (
  DEFAULT_MATRIX,
  all_matrix_rows,
  validate_functional_matrix,
)
from hardware.coral_nexus.verification.oracle.cu_v4_arch_oracle import eval_arch_workload_oracle
from hardware.coral_nexus.verification.oracle.cu_v4_example_inputs import (
  EXAMPLE_SPECS,
  build_example_inputs,
  evaluate_example_oracle,
  flat_inputs_for_mode,
  pack_example_inputs,
  unpack_example_output,
)
from pipeline_validator.config import _StrictHwYamlLoader
from pipeline_validator.cosim.cu_abi import canonical_bytes, sha256_hex
from pipeline_validator.cosim.cu_capture import V4_PRESERVED_RVV_FILES, capture_inputs, file_sha256
from pipeline_validator.cosim.cu_exec_abi import CuExecError, verify_exec_receipt
from pipeline_validator.cosim.cu_execution import compile_cu_v4
from pipeline_validator.cosim.cu_launch import V4Launch, _binding_relocations, _check_release_files
from pipeline_validator.cosim.cu_plan import V4_SCHEMA, V4Plan, default_v4_capture, resolve_v4_plan
from pipeline_validator.cosim.cu_tasks import validate_inputs
from pipeline_validator.cosim.run import REPO_ROOT, CosimInputError
from pipeline_validator.package import PackageError, parse_strict
from pipeline_validator.package.cu_policy_contract import validate_v4_policy
from pipeline_validator.package.cu_progress import report_digest

REQUIRED_G1_CHECKS: dict[str, int] = dict(
  importlib.import_module("hardware.coral_nexus.verification.gates").REQUIRED_G1_CHECKS
)

WITNESS_SCHEMA = "cn_cu_v4_run_witness/v1"
PREPARE_SCHEMA = "cn_cu_v4_prepare_manifest/v1"
ORACLE_REPORT_SCHEMA = "cn_cu_v4_oracle_report/v1"
RUN_END_SCHEMA = "cn_cu_v4_run_end/v1"
RECEIPT_SCHEMA = "cn_cu_v4_examples_receipt/v1"

EXIT_BY_VERDICT: dict[str, int] = {"PASS": 0, "FAIL": 1, "INCOMPLETE": 2, "input_error": 3}
PRIORITY_BY_VERDICT: dict[str, int] = {"input_error": 1, "FAIL": 2, "INCOMPLETE": 3, "PASS": 4}

FORBIDDEN_WITNESS_KEYS = frozenset(
  {
    "expected",
    "expected_outputs",
    "expected_flags",
    "verdict",
    "pass",
    "oracle_outputs",
    "golden",
    "run_end",
  }
)
FORBIDDEN_TARGETS = frozenset({"cu_c2_n3_rvv", "n4_unit_only"})
_CHAIN_END_MASK = 0xFFF07FFF
_CHAIN_END_MATCH = 0x7D905073

_NORMAL_BASE_FILES = frozenset(
  {"manifest.json", "window.json", "services.json", "boundary.json", "retirements.jsonl"}
)
_PASSIVE_EXTRA_FILES = frozenset({"request.json", "edges.jsonl"})
_PASSIVE_PROBE_FILES = frozenset(
  {
    "probe_request.json",
    "request.json",
    "probes.txt",
    "arch_raw.jsonl",
    "issue_raw.jsonl",
    "vme_region_raw.jsonl",
    "v4_entry.jsonl",
    "uce_issue.jsonl",
    "w4_payload.jsonl",
    "stall_and_am.jsonl",
    "mfe_w6.jsonl",
    "w1_budget.jsonl",
    *V4_PRESERVED_RVV_FILES,
  }
)

_DEFAULT_SLOTS_BY_MODE: dict[str, dict[int, str]] = {
  "ctx0": {0: "A"},
  "ctx1": {1: "B"},
  "dual": {0: "A", 1: "B"},
  "slot_swap": {0: "B", 1: "A"},
}


class VerifierError(RuntimeError):
  """Structured verification error carrying an exact Plan §9.3 verdict."""

  def __init__(self, verdict: str, message: str) -> None:
    if verdict not in EXIT_BY_VERDICT:
      raise ValueError(f"unknown verdict {verdict!r}")
    super().__init__(message)
    self.verdict = verdict
    self.exit_code = EXIT_BY_VERDICT[verdict]


def combine_verdicts(verdicts: Sequence[str]) -> tuple[str, int]:
  """Plan §9.3 verdict precedence: input_error (3) > FAIL (1) > INCOMPLETE (2) > PASS (0)."""
  if not verdicts:
    return ("INCOMPLETE", EXIT_BY_VERDICT["INCOMPLETE"])
  best = min(verdicts, key=lambda v: PRIORITY_BY_VERDICT.get(v, 1))
  return (best, EXIT_BY_VERDICT[best])


def _sha256_bytes(data: bytes) -> str:
  return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
  return file_sha256(path)


def _is_hex64(val: Any) -> bool:
  return isinstance(val, str) and len(val) == 64 and all(c in "0123456789abcdef" for c in val)


def _write_json_atomic(path: Path, data: Any) -> str:
  path.parent.mkdir(parents=True, exist_ok=True)
  encoded = json.dumps(data, indent=2, sort_keys=True) + "\n"
  tmp = path.parent / f".{path.name}.{os.getpid()}.tmp"
  tmp.write_text(encoded, encoding="utf-8")
  tmp.replace(path)
  return _sha256_bytes(encoded.encode("utf-8"))


def _read_json_strict(path: Path, *, missing_verdict: str = "INCOMPLETE") -> dict[str, Any]:
  if path.is_symlink():
    raise VerifierError("input_error", f"R6 symlink forbidden for evidence file: {path}")
  if not path.is_file():
    raise VerifierError(missing_verdict, f"missing required JSON artifact: {path}")
  try:
    obj = parse_strict(path.read_text(encoding="utf-8"))
  except (OSError, ValueError, PackageError) as exc:
    raise VerifierError("INCOMPLETE", f"malformed JSON {path}: {exc}") from exc
  if not isinstance(obj, dict):
    raise VerifierError("INCOMPLETE", f"expected JSON object in {path}")
  return obj


def _assert_witness_outside_root(witness_path: Path, root_path: Path) -> None:
  """R1: reject any witness path inside or equal to `<E>` (both lexical and symlink-resolved)."""
  w_lex = Path(os.path.abspath(str(witness_path)))
  r_lex = Path(os.path.abspath(str(root_path)))
  w_real = witness_path.resolve()
  r_real = root_path.resolve()
  if w_lex == r_lex or w_lex.is_relative_to(r_lex):
    raise VerifierError(
      "input_error", f"R1 witness independence violation: {witness_path} is lexically inside {root_path}"
    )
  if w_real == r_real or w_real.is_relative_to(r_real):
    raise VerifierError(
      "input_error",
      f"R1 witness independence violation: {witness_path} resolves ({w_real}) inside {r_real}",
    )


def _const_oracle(expected: dict[int, CuExpected]) -> Callable[[Any], dict[int, CuExpected]]:
  def _fn(_raw: Any) -> dict[int, CuExpected]:
    return expected

  return _fn


def _check_no_forbidden_keys(obj: Any, path: str = "$") -> None:
  if isinstance(obj, Mapping):
    for k, v in obj.items():
      ks = str(k)
      if ks in FORBIDDEN_WITNESS_KEYS:
        raise VerifierError("input_error", f"witness contains forbidden oracle/verdict key {path}.{ks}")
      _check_no_forbidden_keys(v, f"{path}.{ks}")
  elif isinstance(obj, list):
    for idx, item in enumerate(obj):
      _check_no_forbidden_keys(item, f"{path}[{idx}]")


def _check_regular_no_alias(path: Path, seen_inodes: dict[tuple[int, int], Path], label: str) -> None:
  if path.is_symlink():
    raise VerifierError("input_error", f"R6 symlink forbidden for {label}: {path}")
  if not path.is_file():
    raise VerifierError("INCOMPLETE", f"missing required regular file for {label}: {path}")
  st = os.lstat(path)
  if not stat.S_ISREG(st.st_mode):
    raise VerifierError("input_error", f"R6 non-regular file for {label}: {path}")
  key = (st.st_dev, st.st_ino)
  prev = seen_inodes.get(key)
  if prev is not None and prev != path:
    raise VerifierError("input_error", f"R6 inode alias detected between {prev} and {path} ({label})")
  seen_inodes[key] = path


def _check_capture_dir_hygiene(
  cap_dir: Path,
  *,
  expected_outputs: Sequence[str] | None,
  seen_inodes: dict[tuple[int, int], Path],
  seen_nonces: dict[str, Path],
  forbidden_nonces: set[str],
  require_boundary: bool = True,
  allow_injected: bool = False,
) -> tuple[str, str]:
  """R1/R6 hygiene check on normal/ and passive/: no extra unwitnessed files, no symlinks, unique nonces."""
  if expected_outputs is None:
    nw = _read_json_strict(cap_dir / "normal/window.json")
    pw = _read_json_strict(cap_dir / "passive/window.json")
    n_outs = set((nw.get("outputs") or {}).keys())
    p_outs = set((pw.get("outputs") or {}).keys())
    if not n_outs or n_outs != p_outs:
      raise VerifierError("FAIL", f"normal vs passive window.json outputs mismatch in {cap_dir}")
    allowed_bins = {f"{name}.bin" for name in n_outs}
  else:
    allowed_bins = {f"{name}.bin" for name in expected_outputs}
  base_files = _NORMAL_BASE_FILES if require_boundary else (_NORMAL_BASE_FILES - {"boundary.json"})
  nonces: list[str] = []
  for side in ("normal", "passive"):
    sdir = cap_dir / side
    if sdir.is_symlink() or not sdir.is_dir():
      raise VerifierError("INCOMPLETE", f"missing capture directory {sdir}")
    allowed_top = base_files | allowed_bins | (_PASSIVE_EXTRA_FILES if side == "passive" else set())
    for child in sorted(sdir.iterdir()):
      if child.is_symlink():
        raise VerifierError("input_error", f"R6 symlink inside capture dir: {child}")
      if side == "passive" and child.name == "probe":
        if not child.is_dir():
          raise VerifierError("INCOMPLETE", f"passive/probe is not a directory: {child}")
        for pfile in sorted(child.iterdir()):
          if pfile.name not in _PASSIVE_PROBE_FILES:
            raise VerifierError("input_error", f"R1 unwitnessed extra file in passive/probe: {pfile.name}")
          _check_regular_no_alias(pfile, seen_inodes, f"{side}/probe/{pfile.name}")
        continue
      if child.name not in allowed_top:
        raise VerifierError("input_error", f"R1 unwitnessed extra file in {side}/: {child.name}")
      _check_regular_no_alias(child, seen_inodes, f"{side}/{child.name}")
    man_p = (sdir / "manifest.json").resolve()
    man = _read_json_strict(sdir / "manifest.json")
    if not allow_injected and (man.get("debug") or man.get("inject") or man.get("injection")):
      raise VerifierError("input_error", f"R1 debug/injection session cannot substitute baseline: {sdir}")
    nonce = man.get("nonce")
    if not isinstance(nonce, str) or not nonce:
      raise VerifierError("INCOMPLETE", f"missing session nonce in {sdir / 'manifest.json'}")
    if nonce in forbidden_nonces:
      raise VerifierError("input_error", f"R6 session nonce {nonce!r} collides with batch_id/launch_nonce")
    prev_man = seen_nonces.get(nonce)
    if prev_man is not None and prev_man != man_p:
      raise VerifierError(
        "input_error",
        f"R6 duplicate session nonce across distinct captures: {nonce!r} ({prev_man} vs {man_p})",
      )
    seen_nonces[nonce] = man_p
    nonces.append(nonce)
  return nonces[0], nonces[1]


def _load_witness_common(
  witness_path: Path, expected_sha256: str, root_path: Path
) -> tuple[dict[str, Any], str]:
  """Authenticate raw witness file outside `<E>`, exact SHA-256, strict YAML, and core R1 schema."""
  _assert_witness_outside_root(witness_path, root_path)
  if not _is_hex64(expected_sha256):
    raise VerifierError("input_error", f"invalid --witness-sha256: {expected_sha256!r}")
  if not witness_path.is_file():
    raise VerifierError("input_error", f"external witness not found: {witness_path}")
  raw = witness_path.read_bytes()
  actual_sha = _sha256_bytes(raw)
  if actual_sha != expected_sha256:
    raise VerifierError(
      "input_error", f"external witness sha256 mismatch: got {actual_sha}, expected {expected_sha256}"
    )
  try:
    doc = yaml.load(raw.decode("utf-8"), Loader=_StrictHwYamlLoader)
  except (UnicodeDecodeError, ValueError, yaml.YAMLError) as exc:
    raise VerifierError("input_error", f"malformed witness YAML {witness_path}: {exc}") from exc
  if not isinstance(doc, dict):
    raise VerifierError("input_error", "external witness must be a YAML mapping")
  _check_no_forbidden_keys(doc)
  if doc.get("schema") != WITNESS_SCHEMA:
    raise VerifierError(
      "input_error", f"witness schema must be {WITNESS_SCHEMA!r}, got {doc.get('schema')!r}"
    )
  for field in ("batch_id", "attempt_id", "launch_nonce", "approved_by", "scope"):
    val = doc.get(field)
    if not isinstance(val, str) or not val.strip():
      raise VerifierError("input_error", f"witness missing non-empty string field {field!r}")
  if doc["batch_id"] == doc["launch_nonce"]:
    raise VerifierError("input_error", "R1/R6 violation: witness batch_id must differ from launch_nonce")
  target = doc.get("target")
  if target in FORBIDDEN_TARGETS or target != "cu_c2_n4":
    raise VerifierError("input_error", f"witness target must be 'cu_c2_n4', got {target!r}")
  for key in ("sources", "builds", "packages", "examples", "config", "matrix_ref", "traceability_ref"):
    if not isinstance(doc.get(key), dict) or not doc[key]:
      raise VerifierError("input_error", f"witness missing mapping {key!r}")
  for bname, bentry in doc["builds"].items():
    if isinstance(bentry, dict) and bentry.get("target") in FORBIDDEN_TARGETS:
      raise VerifierError(
        "input_error", f"witness build {bname} references forbidden target {bentry.get('target')!r}"
      )
  return doc, actual_sha


def load_and_verify_witness(
  witness_path: Path, expected_sha256: str, root_path: Path, *, allow_historical_regrade: bool = False
) -> tuple[dict[str, Any], str]:
  """Strictly authenticate formal external witness (fail-closed; no scope-rename bypass)."""
  doc, actual_sha = _load_witness_common(witness_path, expected_sha256, root_path)
  try:
    validate_witness_approval_and_contracts(
      doc, witness_sha256=actual_sha, allow_historical_regrade=allow_historical_regrade
    )
    if is_historical_published_r3_witness(
      doc, actual_sha, allow_historical_regrade=allow_historical_regrade
    ) and isinstance(doc.get("architecture_scope"), dict):
      attach_historical_regrade_marker(doc["architecture_scope"], actual_sha)
  except R07R08CheckError as exc:
    raise VerifierError(exc.verdict, str(exc)) from exc
  return doc, actual_sha


def _load_test_fixture_witness(
  witness_path: Path, expected_sha256: str, root_path: Path
) -> tuple[dict[str, Any], str]:
  """Private in-process witness loader strictly for partial-subset unit/e2e test fixtures ONLY.

  Never exposed via CLI or formal entrypoints; refuses `FULL_SCOPE` and still enforces R1/R6,
  forbidden keys, anti-placeholder approval, dual-slot A/B package pins, and zero raw-stream reads.
  """
  doc, actual_sha = _load_witness_common(witness_path, expected_sha256, root_path)
  scope = str(doc["scope"])
  if scope == FULL_SCOPE or not scope.startswith("test_fixture_"):
    raise VerifierError(
      "input_error",
      f"test fixture entrypoint requires scope starting with 'test_fixture_' (got {scope!r}); "
      f"use formal load_and_verify_witness for {FULL_SCOPE!r}",
    )
  try:
    validate_approved_by(doc)
    if "self_signed" in doc and doc["self_signed"] is not False:
      raise R07R08CheckError(
        "input_error", f"witness self_signed must be False, got {doc['self_signed']!r}"
      )
    if "registration_status" in doc and doc["registration_status"] != "APPROVED":
      raise R07R08CheckError(
        "input_error", f"witness registration_status={doc['registration_status']!r} != 'APPROVED'"
      )
    raw_prov = doc.get("registration_provenance")
    if raw_prov is not None:
      if not isinstance(raw_prov, Mapping) or raw_prov.get("raw_capture_streams_read") is not False:
        raise R07R08CheckError(
          "input_error", "witness registration_provenance.raw_capture_streams_read must be False"
        )
    validate_packages_and_builds_pins(doc, require_full_formal=False)
  except R07R08CheckError as exc:
    raise VerifierError(exc.verdict, str(exc)) from exc
  return doc, actual_sha


def _verify_sources_and_builds(
  root: Path, witness: Mapping[str, Any], seen_inodes: dict[tuple[int, int], Path]
) -> dict[str, Any]:
  """Verify `<E>/sources/sources_report.json`, `<E>/build/`, and all synced `<E>/builds_sync/*`."""
  src_pin = witness["sources"]
  src_report_path = root / "sources/sources_report.json"
  _check_regular_no_alias(src_report_path, seen_inodes, "sources_report.json")
  src_sha = _sha256_file(src_report_path)
  if src_sha != src_pin["sources_report_sha256"]:
    raise VerifierError(
      "input_error", f"sources_report.json sha256 {src_sha} != witness {src_pin['sources_report_sha256']}"
    )
  src_obj = _read_json_strict(src_report_path)
  if src_obj.get("schema") != "cn_sources_report/v1" or src_obj.get("pass") is not True:
    raise VerifierError("FAIL", f"sources_report.json did not pass: {src_obj.get('pass')!r}")

  expected_mat_sha = str(src_pin["materialize_manifest_sha256"])
  if not _is_hex64(expected_mat_sha):
    raise VerifierError("input_error", "witness sources.materialize_manifest_sha256 invalid")

  def _check_one_build(bdir: Path, pin: Mapping[str, Any], label: str) -> dict[str, Any]:
    lib_p = bdir / "libcn_cosim.so"
    meta_p = bdir / "build_meta.json"
    prov_rb_p = bdir / "provider_readback.json"
    mat_p = bdir / "work/materialize_manifest.json"
    for p, nm in (
      (lib_p, f"{label}/libcn_cosim.so"),
      (meta_p, f"{label}/build_meta.json"),
      (prov_rb_p, f"{label}/provider_readback.json"),
      (mat_p, f"{label}/work/materialize_manifest.json"),
    ):
      _check_regular_no_alias(p, seen_inodes, nm)
    lib_sha = _sha256_file(lib_p)
    meta_sha = _sha256_file(meta_p)
    mat_sha = _sha256_file(mat_p)
    if lib_sha != pin["library_sha256"]:
      raise VerifierError("input_error", f"{label}: libcn_cosim.so sha256 mismatch vs witness")
    if meta_sha != pin["receipt_sha256"]:
      raise VerifierError("input_error", f"{label}: build_meta.json sha256 mismatch vs witness")
    if mat_sha != expected_mat_sha:
      raise VerifierError(
        "input_error", f"{label}: materialize_manifest.json sha256 {mat_sha} != shared {expected_mat_sha}"
      )
    meta = _read_json_strict(meta_p)
    if meta.get("library_sha256") != lib_sha or meta.get("materialize_manifest_sha256") != expected_mat_sha:
      raise VerifierError("input_error", f"{label}: build_meta.json internal digest mismatch")
    if meta.get("target") != pin["target"]:
      raise VerifierError(
        "input_error", f"{label}: build_meta target {meta.get('target')!r} != {pin['target']!r}"
      )
    prov_rb = _read_json_strict(prov_rb_p)
    if prov_rb.get("dlopen") != "ok":
      raise VerifierError("FAIL", f"{label}: provider_readback.json dlopen != ok")
    cu_rb_name = pin.get("cu_readback_file")
    cu_rb_sha = None
    if cu_rb_name:
      cu_rb_p = bdir / str(cu_rb_name)
      _check_regular_no_alias(cu_rb_p, seen_inodes, f"{label}/{cu_rb_name}")
      cu_rb_sha = _sha256_file(cu_rb_p)
      if pin.get("cu_readback_sha256") and cu_rb_sha != pin["cu_readback_sha256"]:
        raise VerifierError("input_error", f"{label}: {cu_rb_name} sha256 mismatch vs witness")
    if pin.get("cu_source_sha256") is not None and meta.get("cu_source_sha256") != pin["cu_source_sha256"]:
      raise VerifierError("input_error", f"{label}: cu_source_sha256 mismatch vs witness")
    return {
      "target": pin["target"],
      "library_sha256": lib_sha,
      "receipt_sha256": meta_sha,
      "materialize_manifest_sha256": mat_sha,
      "provider_readback_sha256": _sha256_file(prov_rb_p),
      "cu_readback_file": cu_rb_name,
      "cu_readback_sha256": cu_rb_sha,
      "cu_source_sha256": meta.get("cu_source_sha256"),
    }

  builds_pin = witness["builds"]
  if "v4_n4" not in builds_pin:
    raise VerifierError("input_error", "witness builds must declare 'v4_n4'")
  primary_build = _check_one_build(root / "build", builds_pin["v4_n4"], "build")
  synced_builds: dict[str, Any] = {}
  for bkey, bpin in sorted(builds_pin.items()):
    rel_dir = bpin.get("dir", f"builds_sync/{bkey}")
    if bkey == "v4_n4" and rel_dir == "build":
      synced_builds[bkey] = primary_build
      continue
    bdir = root / str(rel_dir)
    if bdir.is_dir():
      rec = _check_one_build(bdir, bpin, f"builds_sync/{bkey}")
      if bkey == "v4_n4" and rec["library_sha256"] != primary_build["library_sha256"]:
        raise VerifierError(
          "input_error",
          "CONCERN-1 violation: builds_sync/v4_n4/libcn_cosim.so differs from primary build/libcn_cosim.so",
        )
      synced_builds[bkey] = rec
    else:
      raise VerifierError("INCOMPLETE", f"missing declared build directory: {bdir}")

  return {
    "sources_report_sha256": src_sha,
    "materialize_manifest_sha256": expected_mat_sha,
    "primary_build": primary_build,
    "builds_sync": synced_builds,
  }


def _verify_packages(
  root: Path,
  witness: Mapping[str, Any],
  seen_inodes: dict[tuple[int, int], Path],
  *,
  check_disasm: bool = False,
) -> dict[str, Any]:
  pkgs_pin = witness["packages"]
  verified: dict[str, Any] = {}
  for ex_name, ppin in sorted(pkgs_pin.items()):
    if ex_name not in EXAMPLE_SPECS:
      raise VerifierError("input_error", f"unknown formal example package in witness: {ex_name!r}")
    pdir = root / "packages" / ex_name
    rel_p = pdir / "release.yaml"
    frz_p = pdir / "slot_freeze.json"
    _check_regular_no_alias(rel_p, seen_inodes, f"packages/{ex_name}/release.yaml")
    _check_regular_no_alias(frz_p, seen_inodes, f"packages/{ex_name}/slot_freeze.json")
    rel_sha = _sha256_file(rel_p)
    frz_sha = _sha256_file(frz_p)
    if rel_sha != ppin["release_yaml_sha256"]:
      raise VerifierError("input_error", f"packages/{ex_name}/release.yaml sha256 mismatch vs witness")
    if frz_sha != ppin["slot_freeze_sha256"]:
      raise VerifierError("input_error", f"packages/{ex_name}/slot_freeze.json sha256 mismatch vs witness")
    slots_out: dict[str, Any] = {}
    for slot in ("A", "B"):
      spin = ppin["slots"][slot]
      elf_p = pdir / slot / "image.elf"
      pkg_p = pdir / slot / "package.json"
      cmp_p = pdir / slot / "compiled_program.json"
      prg_p = pdir / slot / "cu_progress.json"
      for p, nm in (
        (elf_p, f"packages/{ex_name}/{slot}/image.elf"),
        (pkg_p, f"packages/{ex_name}/{slot}/package.json"),
        (cmp_p, f"packages/{ex_name}/{slot}/compiled_program.json"),
        (prg_p, f"packages/{ex_name}/{slot}/cu_progress.json"),
      ):
        _check_regular_no_alias(p, seen_inodes, nm)
      pkg_obj = _read_json_strict(pkg_p)
      elf_sha = _sha256_file(elf_p)
      pkg_hash = str(pkg_obj.get("package_hash", ""))
      if elf_sha != spin["elf_sha256"]:
        raise VerifierError(
          "input_error", f"packages/{ex_name}/{slot}/image.elf sha256 mismatch vs witness"
        )
      if pkg_hash != spin["package_hash"]:
        raise VerifierError("input_error", f"packages/{ex_name}/{slot}/package_hash mismatch vs witness")
      (kernel,) = pkg_obj["binding_manifest"]["kernels"]
      if kernel["setup_policy"]["schema"] != "cn_cu_setup_policy/v4":
        raise VerifierError("input_error", f"packages/{ex_name}/{slot}: non-v4 setup_policy")
      if kernel["cu_progress"]["version"] != "cn_cu_progress_audit/v7":
        raise VerifierError("input_error", f"packages/{ex_name}/{slot}: non-v7 cu_progress")
      slots_out[slot] = {
        "package_hash": pkg_hash,
        "elf_sha256": elf_sha,
        "package_json_sha256": _sha256_file(pkg_p),
        "progress_sha256": _sha256_file(prg_p),
      }
    if check_disasm:
      dis = verify_slot_disasm_zero_unknown(pdir, ("A", "B"))
      for slot in ("A", "B"):
        slots_out[slot]["text_words"] = dis[slot]["text_words"]
        slots_out[slot]["nexus_csr_insns"] = dis[slot]["nexus_csr_insns"]
        slots_out[slot]["unknown_count"] = dis[slot]["unknown_count"]
    verified[ex_name] = {"release_yaml_sha256": rel_sha, "slot_freeze_sha256": frz_sha, "slots": slots_out}
  return verified


def _repo_rel(path: Path, repo_root: Path) -> str:
  return path.resolve().relative_to(repo_root.resolve()).as_posix()


def _reanchor_to_root(raw_path: str, root: Path) -> Path:
  """Map a bundle-relative or repo-relative `<attempt>/<subpath>` string strictly under `root`."""
  p = Path(raw_path)
  if p.is_absolute():
    raise VerifierError("input_error", f"absolute path forbidden in scenario: {raw_path!r}")
  parts = p.parts
  # Known top-level subdirs inside an attempt root <E>
  anchors = (
    "packages",
    "inputs",
    "plans",
    "runs",
    "build",
    "builds_sync",
    "architecture",
    "configs",
    "gates",
  )
  for idx, seg in enumerate(parts):
    if seg in anchors:
      cand = (root / Path(*parts[idx:])).resolve()
      if cand.is_relative_to(root.resolve()):
        return cand
  cand = (root / p).resolve()
  if not cand.is_relative_to(root.resolve()):
    raise VerifierError("input_error", f"path escapes attempt root {root}: {raw_path!r}")
  return cand


def _prepare_launch_from_root(
  scen_doc: Mapping[str, Any], scen_path: Path, root: Path, config_path: Path, library_path: Path
) -> V4Launch:
  """Repo-independent V4Launch builder matching `prepare_v4_launch` byte-for-byte on `identity`.

  Resolves release, inputs, and witness strictly under `root` so relocated read-only offline
  replay works without mounting the original repository. Zero `dlopen`.
  """
  if not isinstance(scen_doc, dict):
    raise VerifierError("input_error", f"invalid scenario mapping in {scen_path}")
  target_name = str(scen_doc.get("target", ""))
  if target_name in FORBIDDEN_TARGETS or target_name not in (
    "cu_c2_n1",
    "cu_c2_n2",
    "cu_c2_n3",
    "cu_c2_n4",
  ):
    raise VerifierError("input_error", f"unsupported v4 target in scenario: {target_name!r}")
  if not config_path.is_file():
    raise VerifierError("INCOMPLETE", f"missing target config inside bundle: {config_path}")
  target: dict[str, Any] = yaml.safe_load(config_path.read_bytes())
  if not isinstance(target, dict) or target.get("name") != target_name:
    raise VerifierError(
      "input_error", f"config {config_path} does not match scenario target {target_name!r}"
    )
  instances = int(target["capabilities"]["physical_instance_count"])
  receipt_sha256 = str(scen_doc.get("receipt_sha256", ""))
  if not _is_hex64(receipt_sha256):
    raise VerifierError("input_error", f"invalid scenario.receipt_sha256 in {scen_path}")
  try:
    verify_exec_receipt(library_path, target=target, table_version=4, receipt_sha256=receipt_sha256)
  except CuExecError as exc:
    raise VerifierError("input_error", f"receipt verification failed for {library_path}: {exc}") from exc

  raw_rel = scen_doc["release"]
  if isinstance(raw_rel, str):
    r_p = _reanchor_to_root(raw_rel, root)
    release_paths = {"A": r_p, "B": r_p}
    composed_release = False
  elif isinstance(raw_rel, dict) and set(raw_rel) == {"A", "B"}:
    release_paths = {s: _reanchor_to_root(str(raw_rel[s]), root) for s in ("A", "B")}
    composed_release = True
  else:
    raise VerifierError("input_error", f"invalid scenario.release in {scen_path}")

  _check_release_files(release_paths["A"])
  if release_paths["B"] != release_paths["A"]:
    _check_release_files(release_paths["B"])

  mode = str(scen_doc["mode"])
  pins = tuple(int(p) for p in scen_doc["pins"])
  slots_by_context = {int(k): str(v) for k, v in scen_doc["slots_by_context"].items()}
  epoch = int(scen_doc["program_epoch"])
  max_cycles = int(scen_doc["budget"]["max_cycles"])
  raw_cap = scen_doc["capture"]
  edge_limits = {k: int(v) for k, v in raw_cap["edges"].items()}
  probe_limits = {s: {k: int(v) for k, v in d.items()} for s, d in raw_cap["probe"].items()}
  include_rvv = bool(raw_cap["include_rvv"])
  oracle_profile = scen_doc.get("oracle_profile")

  raw_wit = scen_doc.get("witness")
  witness_tuple: tuple[Path, str] | None = None
  witness_meta: dict[str, str] | None = None
  if raw_wit is not None:
    w_p = _reanchor_to_root(str(raw_wit["path"]), root)
    w_sha = str(raw_wit["sha256"])
    if not w_p.is_file() or _sha256_file(w_p) != w_sha:
      raise VerifierError("input_error", f"scenario witness pin mismatch at {w_p}")
    witness_tuple = (w_p, w_sha)
    witness_meta = {"path": str(raw_wit["path"]), "sha256": w_sha}

  raw_inputs = scen_doc["inputs"]
  inputs_spec: dict[str, tuple[Path, str]] = {}
  inputs: dict[str, bytes] = {}
  for name, entry in raw_inputs.items():
    ip = _reanchor_to_root(str(entry["path"]), root)
    isha = str(entry["sha256"])
    if not ip.is_file():
      raise VerifierError("INCOMPLETE", f"missing input file {ip}")
    data = ip.read_bytes()
    if _sha256_bytes(data) != isha:
      raise VerifierError("input_error", f"input {name}: sha256 mismatch at {ip}")
    inputs_spec[name] = (ip, isha)
    inputs[name] = data

  program, programs_by_ctx, progress_by_slot = compile_cu_v4(
    release_paths, slots_by_context, pins, config_path, target, epoch
  )
  validate_inputs(program, inputs)

  projs_by_slot = {"A": program.projections[0], "B": program.projections[1]}
  slot_meta: dict[str, dict[str, Any]] = {}
  for slot in ("A", "B"):
    rroot = release_paths[slot]
    pkg = program.release.packages[slot]
    proj = projs_by_slot[slot]
    setup = proj.identity
    (kernel,) = pkg.view["binding_manifest"]["kernels"]
    slot_meta[slot] = {
      "release_sha256": _sha256_file(rroot / "release.yaml"),
      "slot_freeze_sha256": _sha256_file(rroot / "slot_freeze.json"),
      "package_hash": pkg.package_hash,
      "elf_sha256": _sha256_file(rroot / slot / "image.elf"),
      "text_sha256": setup.text_sha256.hex(),
      "text_base": setup.text_base,
      "text_bytes": setup.text_bytes,
      "entry_pc": setup.entry_pc,
      "program_id": setup.program_id,
      "program_version": setup.program_version,
      "program_epoch": setup.program_epoch,
      "slot_address": setup.slot_address,
      "table_version": proj.table_version,
      "table_sha256": proj.table_sha256.hex(),
      "progress_version": progress_by_slot[slot]["version"],
      "progress_sha256": report_digest(progress_by_slot[slot]),
      "policy_schema": kernel["setup_policy"]["schema"],
      "task_pairs": proj.task_pairs,
    }
  dual_slot_verification = {
    "composed_release": composed_release,
    "slots_verified": ["A", "B"],
    "slots": slot_meta,
  }
  schedule: dict[str, Any] = {
    "schema": V4_SCHEMA,
    "scenario_sha256": _sha256_file(scen_path),
    "target": target_name,
    "instances": instances,
    "mode": mode,
    "pins": list(pins),
    "slots_by_context": {str(c): slots_by_context[c] for c in pins},
    "composed_release": composed_release,
    "dual_slot_verification": dual_slot_verification,
    "max_cycles": max_cycles,
    "receipt_sha256": receipt_sha256,
    "schedule_sha256": program.program.source_hash,
    "bindings": _binding_relocations(program),
    "capture": {
      "edges": dict(edge_limits),
      "probe": {s: dict(probe_limits[s]) for s in probe_limits},
      "include_rvv": include_rvv,
    },
    "oracle_profile": oracle_profile,
    "witness": witness_meta,
  }
  identity = capture_inputs(library_path, config_path, release_paths["A"], epoch, inputs, schedule, None)
  if release_paths["A"] != release_paths["B"]:
    identity["release_sha256"] = sha256_hex(
      canonical_bytes({slot: slot_meta[slot]["release_sha256"] for slot in ("A", "B")})
    )
    identity["elf_sha256"] = {slot: slot_meta[slot]["elf_sha256"] for slot in ("A", "B")}

  plan = V4Plan(
    schema=V4_SCHEMA,
    target=target_name,
    release_paths=release_paths,
    composed_release=composed_release,
    receipt_sha256=receipt_sha256,
    program_epoch=epoch,
    mode=mode,
    pins=pins,
    slots_by_context=slots_by_context,
    inputs=inputs_spec,
    max_cycles=max_cycles,
    edge_limits=edge_limits,
    probe_limits=probe_limits,
    include_rvv=include_rvv,
    oracle_profile=oracle_profile,
    witness=witness_tuple,
  )
  return V4Launch(
    plan=plan,
    program=program,
    programs=programs_by_ctx,
    progress_by_slot=progress_by_slot,
    dual_slot_verification=dual_slot_verification,
    library=library_path,
    config=config_path,
    inputs=inputs,
    identity=identity,
  )


def _load_w1_rows(cap_dir: Path, report: Mapping[str, Any]) -> list[dict[str, Any]]:
  probe_dir = cap_dir / "passive/probe"
  req_p = probe_dir / "probe_request.json"
  if not req_p.is_file():
    req_p = probe_dir / "request.json"
  req = _read_json_strict(req_p)
  return list(
    iter_v4_probe_stream(
      probe_dir / "w1_budget.jsonl",
      stream="w1_budget",
      request_bounds=req["streams"]["w1_budget"],
      run=str(report["probe_bundle"]["run"]),
      instances=int(report["probe_bundle"]["instances"]),
      last_edge=int(report["probe_bundle"]["last_edge"]),
    )
  )


def _verify_amendments_doc(
  am_bytes: bytes,
  *,
  expected_sha: str,
  expected_traceability_sha: str,
  arch_scope: Mapping[str, Any] | None,
  label: str,
) -> str:
  """Verify pinned `cu_v4_review_amendments.yaml` bytes, schema, traceability pin, and R08 scope."""
  got_sha = _sha256_bytes(am_bytes)
  if got_sha != expected_sha:
    raise VerifierError(
      "input_error", f"{label}: amendments_ref mismatch (got {got_sha} != expected {expected_sha})"
    )
  try:
    am_doc = yaml.load(am_bytes.decode("utf-8"), Loader=_StrictHwYamlLoader)
  except (UnicodeDecodeError, ValueError, yaml.YAMLError) as exc:
    raise VerifierError("input_error", f"{label}: malformed amendments YAML: {exc}") from exc
  if not isinstance(am_doc, Mapping) or am_doc.get("schema") != "cn_cu_v4_review_amendments/v1":
    raise VerifierError("input_error", f"{label}: invalid amendments schema")
  tr_pin = ((am_doc.get("immutable_pins") or {}).get("cu_v4_traceability_yaml") or {}).get("sha256")
  if tr_pin != expected_traceability_sha:
    raise VerifierError(
      "input_error",
      f"{label}: amendments traceability pin {tr_pin!r} != witness {expected_traceability_sha!r}",
    )
  r08_cfg = (am_doc.get("approved_amendments") or {}).get("R08")
  if (
    not isinstance(r08_cfg, Mapping)
    or r08_cfg.get("target_row") != "gen_non_square_two_axis_and_tail_12x11x5"
  ):
    raise VerifierError("input_error", f"{label}: missing/invalid R08 target_row in amendments")
  req_subs = {str(s["name"]) for s in (r08_cfg.get("required_subcases") or ()) if isinstance(s, Mapping)}
  if req_subs != {"tail_12x11x5", "tail_12x11x5_active_snan", "tail_16x16x5_221"}:
    raise VerifierError("input_error", f"{label}: unexpected R08 required_subcases {sorted(req_subs)}")
  if isinstance(arch_scope, Mapping) and isinstance(arch_scope.get("subcase_contracts"), Mapping):
    tail_subs = arch_scope["subcase_contracts"].get("gen_non_square_two_axis_and_tail_12x11x5")
    if isinstance(tail_subs, Mapping) and not req_subs.issubset(set(tail_subs.keys())):
      raise VerifierError("input_error", f"{label}: witness subcase_contracts missing R08 amended subcases")
  return got_sha


def _verify_prepare_precapture_cross_pins(
  *,
  root: Path,
  repo_root: Path,
  witness: Mapping[str, Any],
  pkg_meta: Mapping[str, Any],
  copied_cfg_shas: Mapping[str, str],
) -> dict[str, Any]:
  """Cross-verify external architecture/refusal/legacy pins against committed sources & `<E>/packages`."""
  arch_scope = witness.get("architecture_scope")
  if not isinstance(arch_scope, Mapping):
    return {"checked": False}
  summary: dict[str, Any] = {"checked": True}

  # 1. Cross-check subcase_contracts.ex4_pure_matmul_ctrl vs <E>/packages/cu_n4_matmul (both A & B).
  sub_c = arch_scope.get("subcase_contracts")
  if isinstance(sub_c, Mapping) and "cu_n4_matmul" in pkg_meta:
    ctrl_prog = (
      sub_c.get("gen_non_builtin_affine_and_ex3_ex4_controls", {})
      .get("ex4_pure_matmul_ctrl", {})
      .get("program", {})
      .get("slots", {})
    )
    mm_pkg = pkg_meta["cu_n4_matmul"]["slots"]
    for s in ("A", "B"):
      if (
        ctrl_prog.get(s, {}).get("elf_sha256") != mm_pkg[s]["elf_sha256"]
        or ctrl_prog.get(s, {}).get("package_hash") != mm_pkg[s]["package_hash"]
      ):
        raise VerifierError(
          "input_error",
          f"prepare cross-pin mismatch: ex4_pure_matmul_ctrl slot {s} diverges from packages/cu_n4_matmul",
        )

  # 2. Cross-check AT-04, P1-02, AT-02a derived refusal policy digests from <E>/packages/* & configs/*.
  from hardware.coral_nexus.verification.unit.cu.collect_v4_refusals import (
    build_at04_policy_artifacts,
    build_p102_and_at02a_policy_artifacts,
  )

  pkgs_root = root / "packages"
  if (
    isinstance(arch_scope.get("at04_control_pins"), Mapping)
    and (pkgs_root / "cu_n4_pow/A/package.json").is_file()
  ):
    at04_pols = build_at04_policy_artifacts(pkgs_root)
    want_at04_pols = arch_scope["at04_control_pins"]["policy_artifacts_sha256"]
    for fname, (pol_doc, _tb) in at04_pols.items():
      got_sha = _sha256_bytes((json.dumps(pol_doc, indent=2, sort_keys=True) + "\n").encode("utf-8"))
      if got_sha != want_at04_pols.get(fname):
        raise VerifierError(
          "input_error",
          f"prepare cross-pin mismatch: AT-04 derived policy {fname} sha256 {got_sha} != witness pin "
          f"{want_at04_pols.get(fname)}",
        )

  arch_row_c = arch_scope.get("arch_row_contracts")
  if isinstance(arch_row_c, Mapping):
    # P1-02 and AT-02a refusal policies & target config SHA-256 pins.
    p102_pols: dict[str, tuple[dict[str, Any], int]] = {}
    at02a_pols: dict[str, tuple[dict[str, Any], int]] = {}
    if (pkgs_root / "cu_n4_matmul_add_matmul/A/package.json").is_file() and (
      pkgs_root / "cu_n4_matmul_kloop/A/package.json"
    ).is_file():
      p102_pols, at02a_pols = build_p102_and_at02a_policy_artifacts(pkgs_root)
    for rid, derived_pols in (
      ("repair_p1_02_general_value_dag_and_widen", p102_pols),
      ("at02a_v4_quota_and_deadlock_controls", at02a_pols),
    ):
      rc = arch_row_c.get(rid)
      if not isinstance(rc, Mapping):
        continue
      for case_id, cpin in rc.get("refusals", {}).items():
        cfg_name = Path(str(cpin["config_relpath"])).name
        if cfg_name in copied_cfg_shas and cpin["config_sha256"] != copied_cfg_shas[cfg_name]:
          raise VerifierError(
            "input_error",
            f"prepare cross-pin mismatch: {rid}/{case_id} config_sha256 {cpin['config_sha256']} != "
            f"{cfg_name} ({copied_cfg_shas[cfg_name]})",
          )
        if cpin.get("replay_kind") == "v4_policy_validate" and case_id in derived_pols:
          pol_doc, tb_val = derived_pols[case_id]
          got_sha = _sha256_bytes((json.dumps(pol_doc, indent=2, sort_keys=True) + "\n").encode("utf-8"))
          if got_sha != cpin["policy_artifact_sha256"] or tb_val != cpin["text_bytes"]:
            raise VerifierError(
              "input_error",
              f"prepare cross-pin mismatch: {rid}/{case_id} derived policy ({got_sha}, tb={tb_val}) != "
              f"witness pin ({cpin['policy_artifact_sha256']}, tb={cpin['text_bytes']})",
            )

    # AT-06c slot B & ctx1 inputs vs packages/cu_n4_matmul & examples/cu_n4_matmul.
    at06_c = arch_row_c.get("at06_v4_original_rvv_functional_and_overlap")
    if isinstance(at06_c, Mapping) and "cu_n4_matmul" in pkg_meta:
      c_cap = at06_c["captures"]["n4_at06c_cross_ctx_fake_overlap"]
      mm_b = pkg_meta["cu_n4_matmul"]["slots"]["B"]
      if (
        c_cap["program"]["slots"]["B"]["elf_sha256"] != mm_b["elf_sha256"]
        or c_cap["program"]["slots"]["B"]["package_hash"] != mm_b["package_hash"]
      ):
        raise VerifierError(
          "input_error", "prepare cross-pin mismatch: AT-06c slot B diverges from packages/cu_n4_matmul"
        )
      ex_mm = witness["examples"].get("cu_n4_matmul")
      if isinstance(ex_mm, Mapping):
        for k in ("A", "B"):
          if c_cap["input_sha256"][f"ctx1_{k}"] != ex_mm["packed_input_sha256"]["ctx1"][k]:
            raise VerifierError(
              "input_error",
              f"prepare cross-pin mismatch: AT-06c ctx1_{k} diverges from examples.cu_n4_matmul packed",
            )

    # P2-01 inputs vs examples/cu_n4_matmul_relu packed inputs.
    p201_c = arch_row_c.get("repair_p2_01_last_use_w1_reclaim")
    ex_relu = witness["examples"].get("cu_n4_matmul_relu")
    if isinstance(p201_c, Mapping) and isinstance(ex_relu, Mapping):
      want_lu_in = {
        "A": ex_relu["packed_input_sha256"]["ctx0"]["A"],
        "B": ex_relu["packed_input_sha256"]["ctx0"]["B"],
        "ctx1_A": ex_relu["packed_input_sha256"]["ctx1"]["A"],
        "ctx1_B": ex_relu["packed_input_sha256"]["ctx1"]["B"],
      }
      for cname in ("n3_peer_wake", "n3_whole_task"):
        if p201_c["controls"][cname]["input_sha256"] != want_lu_in:
          raise VerifierError(
            "input_error",
            f"prepare cross-pin mismatch: P2-01/{cname} inputs diverge from cu_n4_matmul_relu packed",
          )
    summary["arch_row_contracts_checked"] = sorted(arch_row_c.keys())

  # 3. Legacy contracts: verify configs & committed scenario YAML hashes!
  leg_c = arch_scope.get("legacy_contracts")
  if isinstance(leg_c, Mapping):
    for row_k in ("legacy_reg_cs1_matmul_dual", "legacy_reg_cs1_rvv_smoke"):
      rc = leg_c.get(row_k)
      if not isinstance(rc, Mapping):
        continue
      if "cs1_c2.yaml" in copied_cfg_shas and rc["config_sha256"] != copied_cfg_shas["cs1_c2.yaml"]:
        raise VerifierError(
          "input_error", f"prepare cross-pin mismatch: {row_k} cs1_c2.yaml config_sha256 mismatch"
        )
      scen_src = repo_root / str(rc["scenario_relpath"])
      if not scen_src.is_file() or _sha256_file(scen_src) != rc["scenario_sha256"]:
        raise VerifierError(
          "input_error", f"prepare cross-pin mismatch: {row_k} scenario {scen_src} sha256 mismatch"
        )
    r5_c = leg_c.get("legacy_reg_r5_v3_and_v1_v2_packages")
    if isinstance(r5_c, Mapping):
      for ck in ("cu_c2_n1", "cu_c2_n4"):
        cname = f"{ck}.yaml"
        if cname in copied_cfg_shas and r5_c["config_sha256"][ck] != copied_cfg_shas[cname]:
          raise VerifierError(
            "input_error", f"prepare cross-pin mismatch: legacy_reg_r5 {cname} config_sha256 mismatch"
          )
    summary["legacy_contracts_checked"] = sorted(leg_c.keys())

  return summary


def _prepare_v4_examples_impl(
  root: Path,
  witness_path: Path,
  witness_sha256: str,
  *,
  witness: Mapping[str, Any],
  w_sha: str,
  repo_root: Path,
  check_disasm: bool,
  test_fixture_only: bool,
) -> dict[str, Any]:
  seen_inodes: dict[tuple[int, int], Path] = {}

  # Verify committed matrix & traceability references
  mat_ref = witness["matrix_ref"]
  mat_path = repo_root / str(mat_ref["path"])
  if not mat_path.is_file() or _sha256_file(mat_path) != mat_ref["sha256"]:
    raise VerifierError("input_error", f"witness matrix_ref mismatch: {mat_path}")
  validate_functional_matrix(yaml.safe_load(mat_path.read_bytes()), repo=repo_root)

  tr_ref = witness["traceability_ref"]
  tr_path = repo_root / str(tr_ref["path"])
  if not tr_path.is_file() or _sha256_file(tr_path) != tr_ref["sha256"]:
    raise VerifierError("input_error", f"witness traceability_ref mismatch: {tr_path}")

  arch_scope_prep = witness.get("architecture_scope")
  am_path: Path | None = None
  am_expected_sha: str | None = None
  if not test_fixture_only:
    if not isinstance(arch_scope_prep, Mapping) or not isinstance(
      arch_scope_prep.get("amendments_ref"), Mapping
    ):
      raise VerifierError("input_error", "formal prepare requires architecture_scope.amendments_ref")
  if isinstance(arch_scope_prep, Mapping) and isinstance(arch_scope_prep.get("amendments_ref"), Mapping):
    am_ref = arch_scope_prep["amendments_ref"]
    am_path = repo_root / str(am_ref["path"])
    if not am_path.is_file():
      raise VerifierError("input_error", f"witness amendments_ref mismatch: missing {am_path}")
    am_expected_sha = str(am_ref["sha256"])
    if not test_fixture_only and am_expected_sha != AUTHORITATIVE_AMENDMENTS_SHA256:
      raise VerifierError(
        "input_error",
        f"witness amendments_ref mismatch: {am_expected_sha} != {AUTHORITATIVE_AMENDMENTS_SHA256}",
      )
    _verify_amendments_doc(
      am_path.read_bytes(),
      expected_sha=am_expected_sha,
      expected_traceability_sha=str(tr_ref["sha256"]),
      arch_scope=arch_scope_prep,
      label=f"prepare {am_path}",
    )

  cfg_pin = witness["config"]
  cfg_src = repo_root / str(cfg_pin["path"])
  if not cfg_src.is_file() or _sha256_file(cfg_src) != cfg_pin["sha256"]:
    raise VerifierError("input_error", f"witness config sha256 mismatch: {cfg_src}")

  sb_meta = _verify_sources_and_builds(root, witness, seen_inodes)
  pkg_meta = _verify_packages(root, witness, seen_inodes, check_disasm=check_disasm)

  # Copy canonical configs into <E>/configs/ for repo-independent offline replay (BLOCKER-3)
  cfg_dir = root / "configs"
  cfg_dir.mkdir(parents=True, exist_ok=True)
  copied_cfg_shas: dict[str, str] = {}
  for cname in ("cu_c2_n1.yaml", "cu_c2_n2.yaml", "cu_c2_n3.yaml", "cu_c2_n4.yaml", "cs1_c2.yaml"):
    src_c = repo_root / "hardware/coral_nexus/configs" / cname
    if src_c.is_file():
      shutil.copyfile(src_c, cfg_dir / cname)
      copied_cfg_shas[cname] = _sha256_file(cfg_dir / cname)

  precapture_cross = _verify_prepare_precapture_cross_pins(
    root=root, repo_root=repo_root, witness=witness, pkg_meta=pkg_meta, copied_cfg_shas=copied_cfg_shas
  )

  # Write immutable byte-identical copies <E>/plans/{witness,matrix,amendments}_pinned.yaml (0444)
  plans_root = root / "plans"
  plans_root.mkdir(parents=True, exist_ok=True)
  wit_pinned = plans_root / "witness_pinned.yaml"
  if wit_pinned.exists():
    os.chmod(wit_pinned, 0o644)
  wit_pinned.write_bytes(witness_path.read_bytes())
  os.chmod(wit_pinned, 0o444)
  if _sha256_file(wit_pinned) != w_sha:
    raise VerifierError("input_error", "internal error: witness_pinned.yaml digest mismatch")
  mat_pinned = plans_root / "matrix_pinned.yaml"
  if mat_pinned.exists():
    os.chmod(mat_pinned, 0o644)
  mat_pinned.write_bytes(mat_path.read_bytes())
  os.chmod(mat_pinned, 0o444)
  if _sha256_file(mat_pinned) != mat_ref["sha256"]:
    raise VerifierError("input_error", "internal error: matrix_pinned.yaml digest mismatch")
  am_pinned_sha: str | None = None
  if am_path is not None and am_expected_sha is not None:
    am_pinned = plans_root / "amendments_pinned.yaml"
    if am_pinned.exists():
      os.chmod(am_pinned, 0o644)
    am_pinned.write_bytes(am_path.read_bytes())
    os.chmod(am_pinned, 0o444)
    am_pinned_sha = _sha256_file(am_pinned)
    if am_pinned_sha != am_expected_sha:
      raise VerifierError("input_error", "internal error: amendments_pinned.yaml digest mismatch")

  # Resolve witness_pinned.yaml path string for scenario YAML (repo-relative when inside repo_root)
  root_resolved = root.resolve()
  repo_resolved = repo_root.resolve()
  in_repo = root_resolved.is_relative_to(repo_resolved)

  def _scen_path_str(p: Path) -> str:
    return _repo_rel(p, repo_resolved) if in_repo else p.resolve().relative_to(root_resolved).as_posix()

  receipt_sha = sb_meta["primary_build"]["receipt_sha256"]
  prepared_plans: dict[str, dict[str, Any]] = {}
  inputs_manifest: dict[str, Any] = {}

  for ex_name, ex_cfg in sorted(witness["examples"].items()):
    if ex_name not in EXAMPLE_SPECS:
      raise VerifierError("input_error", f"unknown example in witness.examples: {ex_name!r}")
    spec = EXAMPLE_SPECS[ex_name]
    input_spec_id = str(ex_cfg.get("input_spec_id", "default_v4_25"))
    bundle = build_example_inputs(ex_name, input_spec_id)

    # Verify logical & packed input digests strictly match pre-registered witness pins!
    if bundle.logical_sha256 != ex_cfg["logical_input_sha256"]:
      raise VerifierError("input_error", f"{ex_name}: logical input sha256 mismatch vs external witness")
    if bundle.packed_sha256 != ex_cfg["packed_input_sha256"]:
      raise VerifierError("input_error", f"{ex_name}: packed input sha256 mismatch vs external witness")

    in_base = root / "inputs" / ex_name
    (in_base / "logical").mkdir(parents=True, exist_ok=True)
    (in_base / "packed").mkdir(parents=True, exist_ok=True)
    packed_paths: dict[int, dict[str, Path]] = {0: {}, 1: {}}
    for ctx in (0, 1):
      for tname, raw_b in sorted(bundle.logical_by_ctx[ctx].items()):
        (in_base / "logical" / f"ctx{ctx}_{tname}.bin").write_bytes(raw_b)
      for tname, raw_b in sorted(bundle.packed_by_ctx[ctx].items()):
        pp = in_base / "packed" / f"ctx{ctx}_{tname}.bin"
        pp.write_bytes(raw_b)
        packed_paths[ctx][tname] = pp
    _write_json_atomic(
      in_base / "manifest.json",
      {
        "example": ex_name,
        "input_spec_id": input_spec_id,
        "logical_sha256": bundle.logical_sha256,
        "packed_sha256": bundle.packed_sha256,
      },
    )
    inputs_manifest[ex_name] = {
      "input_spec_id": input_spec_id,
      "logical_sha256": bundle.logical_sha256,
      "packed_sha256": bundle.packed_sha256,
    }

    modes = list(ex_cfg["modes"])
    epoch = int(ex_cfg.get("program_epoch", spec.default_epoch))
    max_cycles = int(ex_cfg.get("max_cycles", spec.default_max_cycles))
    capture_cfg = ex_cfg.get("capture") or default_v4_capture(4, include_rvv=True)
    ora_prof = dict(ex_cfg["oracle_profile"])

    ex_plans: dict[str, Any] = {}
    for mode_key in modes:
      if mode_key not in _DEFAULT_SLOTS_BY_MODE:
        raise VerifierError("input_error", f"{ex_name}: unsupported mode {mode_key!r}")
      scen_mode = "dual" if mode_key == "slot_swap" else mode_key
      pins = [0] if scen_mode == "ctx0" else ([1] if scen_mode == "ctx1" else [0, 1])
      slots_map = dict(_DEFAULT_SLOTS_BY_MODE[mode_key])
      flat_inputs = flat_inputs_for_mode(bundle.packed_by_ctx, scen_mode)
      inputs_spec_yaml: dict[str, dict[str, str]] = {}
      for ctx in pins:
        prefix = "" if ctx == 0 else f"ctx{ctx}_"
        for tname in spec.input_names:
          fname = f"{prefix}{tname}"
          p_file = packed_paths[ctx][tname]
          inputs_spec_yaml[fname] = {
            "path": _scen_path_str(p_file),
            "sha256": _sha256_bytes(flat_inputs[fname]),
          }
      scen_doc: dict[str, Any] = {
        "schema": V4_SCHEMA,
        "target": "cu_c2_n4",
        "release": _scen_path_str(root / "packages" / ex_name),
        "receipt_sha256": receipt_sha,
        "program_epoch": epoch,
        "mode": scen_mode,
        "pins": pins,
        "slots_by_context": slots_map,
        "inputs": inputs_spec_yaml,
        "budget": {"max_cycles": max_cycles},
        "capture": capture_cfg,
        "oracle_profile": {
          "id": f"{ora_prof['id']}_{mode_key}",
          "numeric_profile": ora_prof["numeric_profile"],
          "case_ref": f"{ex_name}_{mode_key}",
        },
        "witness": {"path": _scen_path_str(wit_pinned), "sha256": w_sha},
      }
      if in_repo:
        # Validate against production resolve_v4_plan when inside repo
        resolve_v4_plan(scen_doc)
      plan_path = plans_root / ex_name / f"{mode_key}.yaml"
      plan_path.parent.mkdir(parents=True, exist_ok=True)
      plan_bytes = yaml.safe_dump(scen_doc, sort_keys=False).encode("utf-8")
      plan_path.write_bytes(plan_bytes)
      ex_plans[mode_key] = {
        "plan_relpath": f"plans/{ex_name}/{mode_key}.yaml",
        "plan_sha256": _sha256_bytes(plan_bytes),
        "run_relpath": f"runs/{ex_name}/{mode_key}",
        "mode": scen_mode,
        "slots_by_context": {f"ctx{c}": s for c, s in sorted(slots_map.items())},
      }
    prepared_plans[ex_name] = ex_plans

  prep_manifest: dict[str, Any] = {
    "schema": PREPARE_SCHEMA,
    "state": "PREPARED_NOT_RUN",
    "self_signed": False,
    "batch_id": witness["batch_id"],
    "attempt_id": witness["attempt_id"],
    "launch_nonce": witness["launch_nonce"],
    "witness_sha256": w_sha,
    "amendments_pinned_sha256": am_pinned_sha,
    "precapture_contract_checks": precapture_cross,
    "sources_and_builds": sb_meta,
    "packages": pkg_meta,
    "inputs": inputs_manifest,
    "plans": prepared_plans,
  }
  if test_fixture_only:
    prep_manifest["test_fixture_only"] = True
    prep_manifest["official_delivery_eligible"] = False
  _write_json_atomic(plans_root / "prepare_manifest.json", prep_manifest)
  return prep_manifest


def prepare_v4_examples(
  root: Path,
  witness_path: Path,
  witness_sha256: str,
  *,
  repo_root: Path = REPO_ROOT,
  check_disasm: bool = True,
) -> dict[str, Any]:
  """Plan §9.1 formal `prepare`: validate strict witness, pin amendments, write inputs & plans ONLY.

  Never evaluates expected outputs, never runs the DUT, and never writes `run_end.json` or a `PASS` seal.
  """
  witness, w_sha = load_and_verify_witness(
    witness_path, witness_sha256, root, allow_historical_regrade=False
  )
  return _prepare_v4_examples_impl(
    root,
    witness_path,
    witness_sha256,
    witness=witness,
    w_sha=w_sha,
    repo_root=repo_root,
    check_disasm=check_disasm,
    test_fixture_only=False,
  )


def _prepare_v4_examples_test_fixture(
  root: Path,
  witness_path: Path,
  witness_sha256: str,
  *,
  repo_root: Path = REPO_ROOT,
  check_disasm: bool = False,
) -> dict[str, Any]:
  """Private in-process partial-subset `prepare` strictly for unit/e2e test fixtures ONLY."""
  witness, w_sha = _load_test_fixture_witness(witness_path, witness_sha256, root)
  return _prepare_v4_examples_impl(
    root,
    witness_path,
    witness_sha256,
    witness=witness,
    w_sha=w_sha,
    repo_root=repo_root,
    check_disasm=check_disasm,
    test_fixture_only=True,
  )


# ---------------------------------------------------------------------------
# Formal Example Semantic Grading Helper
# ---------------------------------------------------------------------------


def _run_example_semantic_checker(
  ex_name: str,
  mode_key: str,
  run_dir: Path,
  launch: V4Launch,
  gen_rep: Mapping[str, Any],
  ora_bundle: Any,
  *,
  root: Path,
  input_spec_id: str,
) -> dict[str, Any]:
  is_dual = mode_key in ("dual", "slot_swap")
  if ex_name == "cu_n4_pow":
    return verify_pure_vector_zero_matrix(
      run_dir,
      gen_rep,
      expected_in_bytes=16,
      expected_out_bytes=16,
      expected_fma_elems=8,
      expected_cvt_elems=8,
      require_dual_overlap=is_dual,
    )
  if ex_name == "cu_n4_matmul":
    ex_rep = verify_dual_block_matmul_a_sharing(
      run_dir,
      launch,
      gen_rep,
      expected_a_bytes=1024,
      expected_b_bytes=2048,
      expected_y_bytes=1024,
      expected_k=32,
      expected_tn=16,
      expected_tk=2,
      require_dual_overlap=is_dual,
    )
    w1_rows = _load_w1_rows(run_dir, gen_rep)
    quota = check_v4_last_use_quota(w1_rows, instances=4, require_early_overlap=False)
    return {"matmul": ex_rep, "quota": quota}
  if ex_name == "cu_n4_matmul_kloop":
    markers = verify_preload_slot_markers(launch, slots=("A", "B"))
    kloop = verify_kloop_preload_slices(
      run_dir,
      launch,
      gen_rep,
      expected_k=256,
      expected_slice_k=32,
      expected_tn=16,
      expected_tk=2,
      require_dual_overlap=is_dual,
    )
    sizes = measure_capture_stream_sizes(run_dir / "passive")
    w1_rows = _load_w1_rows(run_dir, gen_rep)
    quota = check_v4_last_use_quota(w1_rows, instances=4, require_early_overlap=False)
    # Strip host-process-dependent RSS telemetry so oracle_report.json & receipt.json are deterministic.
    kloop_det = {k: v for k, v in kloop.items() if k != "max_rss_kib"}
    return {"markers": markers, "kloop": kloop_det, "stream_sizes": sizes, "quota": quota}
  if ex_name == "cu_n4_matmul_relu":
    pins = [0] if mode_key == "ctx0" else ([1] if mode_key == "ctx1" else [0, 1])
    relu = verify_matmul_relu_fusion(run_dir, launch, gen_rep, inplace=False, require_dual_overlap=is_dual)
    if relu.get("substitutes_for_at06_rvv_matrix_overlap") is not False:
      raise VerifierError(
        "FAIL", "Ex4 must explicitly report substitutes_for_at06_rvv_matrix_overlap=False"
      )
    signed_zero_by_ctx: dict[str, Any] = {}
    pure_mm_dir = root / "architecture/gen_non_builtin_affine_and_ex3_ex4_controls/ex4_pure_matmul_ctrl"
    for c in pins:
      raw_y = (run_dir / f"passive/ctx{c}_Y.bin").read_bytes()
      log_y = unpack_example_output("cu_n4_matmul_relu", raw_y, ctx=c)
      c_ref = ora_bundle.intermediates_by_ctx[c]["C"]
      pure_mm_p = pure_mm_dir / f"passive/ctx{c}_Y.bin"
      if input_spec_id == "default_v4_25" and pure_mm_p.is_file():
        pure_mm_y = unpack_example_output("cu_n4_matmul", pure_mm_p.read_bytes(), ctx=c)
      else:
        pure_mm_y = c_ref
      signed_zero_by_ctx[f"ctx{c}"] = verify_ex4_vs_pure_matmul_and_signed_zero(
        log_y, pure_mm_y, c_ref, m=16, n=32, require_signed_zero=(c == 1)
      )
    return {"relu": relu, "signed_zero": signed_zero_by_ctx}
  if ex_name == "cu_n4_matmul_add_matmul":
    pins = [0] if mode_key == "ctx0" else ([1] if mode_key == "ctx1" else [0, 1])
    exp_inter = {c: ora_bundle.intermediates_by_ctx[c] for c in pins}
    return verify_ex5_matmul_add_matmul(
      run_dir,
      launch,
      gen_rep,
      expected_intermediates_by_ctx=exp_inter,
      stage2_preload=False,
      require_dual_overlap=is_dual,
    )
  raise VerifierError("input_error", f"no semantic checker registered for {ex_name!r}")


def _expected_general_params(
  ex_name: str, mode_key: str
) -> tuple[
  dict[tuple[int, int], dict[int, int]], dict[tuple[int, int], int], dict[tuple[int, int], set[int]]
]:
  pins = [0] if mode_key == "ctx0" else ([1] if mode_key == "ctx1" else [0, 1])
  if ex_name == "cu_n4_pow":
    return ({(c, 0): {} for c in pins}, {(c, 0): 0 for c in pins}, {(c, 0): set() for c in pins})
  if ex_name in ("cu_n4_matmul", "cu_n4_matmul_relu"):
    return (
      {(c, 0): {0: 8192, 1: 8192} for c in pins},
      {(c, 0): 2 for c in pins},
      {(c, 0): {0} for c in pins},
    )
  if ex_name == "cu_n4_matmul_kloop":
    return (
      {(c, 0): {0: 65536, 1: 65536} for c in pins},
      {(c, 0): 2 for c in pins},
      {(c, 0): {0} for c in pins},
    )
  if ex_name == "cu_n4_matmul_add_matmul":
    return (
      {(c, 0): {0: 8192, 1: 8192, 2: 8192, 3: 8192} for c in pins},
      {(c, 0): 4 for c in pins},
      {(c, 0): {0} for c in pins},
    )
  raise VerifierError("input_error", f"unknown example {ex_name!r}")


# ---------------------------------------------------------------------------
# Architecture / AT / Repair / Generalization / Legacy Raw-Stream Checkers
# (ZERO trust in runner summary.json / cases/*.json / pytest logs!)
# ---------------------------------------------------------------------------


def _load_policies_from_release(release_spec: Path | Mapping[str, Path]) -> dict[str, dict[str, Any]]:
  out: dict[str, dict[str, Any]] = {}
  for slot in ("A", "B"):
    rdir = release_spec[slot] if isinstance(release_spec, Mapping) else release_spec
    pkg = _read_json_strict(rdir / slot / "package.json")
    (kernel,) = pkg["binding_manifest"]["kernels"]
    out[slot] = dict(kernel["setup_policy"])
  return out


def _resolve_release_spec(root: Path, raw: str | Mapping[str, str]) -> Path | dict[str, Path]:
  if isinstance(raw, Mapping):
    return {str(k): root / str(v) for k, v in raw.items()}
  return root / str(raw)


def _slot_elf_from_release_spec(
  release_spec: Path | Mapping[str, Path],
  *,
  slots: Sequence[str] = ("A", "B"),
) -> dict[str, tuple[bytes, int]]:
  out: dict[str, tuple[bytes, int]] = {}
  for s in slots:
    rdir = release_spec[s] if isinstance(release_spec, Mapping) else release_spec
    out[s] = extract_elf32_text_bytes(rdir / s / "image.elf")
  return out


def _verify_arch_capture_returns(
  cap_dir: Path,
  *,
  instances: int,
  slots_by_ctx: Mapping[int, str],
  slot_elf: Mapping[str, tuple[bytes, int]],
  require_falu: bool,
  label: str,
) -> dict[str, Any]:
  """Enforce full R05 `UceReturnStreamVerifier` lockstep on non-regrade V4-25 architecture rows."""
  slot_by_owner = _slot_by_owner_from_window(cap_dir, slots_by_ctx)
  try:
    return verify_v4_capture_return_evidence(
      cap_dir / "passive",
      slot_by_owner=slot_by_owner,
      slot_elf=slot_elf,
      instances=instances,
      require_falu=require_falu,
      check_cross_streams=True,
      read_edges=True,
    )
  except CaptureError as exc:
    raise VerifierError(exc.verdict, f"{label}: R05 return verification failed: {exc}") from exc


def _slot_by_owner_from_window(
  cap_dir: Path, slots_by_ctx: Mapping[int, str]
) -> dict[tuple[int, int], str]:
  win = _read_json_strict(cap_dir / "passive/window.json")
  out: dict[tuple[int, int], str] = {}
  for adm in win.get("admissions", ()):
    ow = adm["owner"]
    c = int(ow["ctx_slot"])
    g = int(ow["ctx_generation"])
    if c not in slots_by_ctx:
      raise VerifierError("FAIL", f"{cap_dir}: unexpected ctx_slot {c} in passive/window.json")
    out[(c, g)] = str(slots_by_ctx[c])
  return out


def _iter_probe_checked(
  cap_dir: Path, stream: str, *, instances: int | None = None
) -> list[dict[str, Any]]:
  """Strict contract-checked probe reader using `iter_v4_probe_stream` (no raw `.splitlines()[1:-1]`)."""
  passive = cap_dir / "passive"
  probe_dir = passive / "probe"
  req_p = probe_dir / "probe_request.json"
  if not req_p.is_file():
    req_p = probe_dir / "request.json"
  req = _read_json_strict(req_p)
  man = _read_json_strict(passive / "manifest.json")
  win = _read_json_strict(passive / "window.json")
  run_id = str(req.get("run", ""))
  if not run_id:
    raise VerifierError("INCOMPLETE", f"missing probe request run id in {req_p}")
  n_inst = instances
  if n_inst is None:
    n_inst = int(
      (man.get("schedule") or {}).get("instances")
      or (man.get("inputs") or {}).get("schedule", {}).get("instances")
      or 4
    )
  status_map = win.get("status")
  if isinstance(status_map, Mapping) and "0" in status_map:
    last_edge = int(status_map["0"]["posedge_count"])
  elif "last_edge" in win:
    last_edge = int(win["last_edge"])
  else:
    raise VerifierError("INCOMPLETE", f"missing posedge_count/last_edge in {passive / 'window.json'}")
  return list(
    iter_v4_probe_stream(
      probe_dir / f"{stream}.jsonl",
      stream=stream,
      request_bounds=req["streams"][stream],
      run=run_id,
      instances=n_inst,
      last_edge=last_edge,
    )
  )


def _extract_inbound_and_mac_edges(
  cap_dir: Path, *, target_ctx: int, peer_ctx: int, target_frame_off: int = 4096, instances: int = 4
) -> dict[str, int]:
  """Extract target inbound local_close & peer first effective MAC edge from validated probes."""
  mv_txn: int | None = None
  target_close: int | None = None
  for row in _iter_probe_checked(cap_dir, "mfe_w6", instances=instances):
    if int(row["owner"]["ctx_slot"]) != target_ctx:
      continue
    ek = row["event_kind"]
    if (
      ek == "submit"
      and row["direction"] == "inbound"
      and int(row["frame_offset"]) == target_frame_off
      and mv_txn is None
    ):
      mv_txn = int(str(row["txn_id"]), 16)
    elif ek == "local_close" and row["direction"] == "inbound" and mv_txn is not None:
      if int(str(row["txn_id"]), 16) == mv_txn:
        target_close = int(row["edge"])
  peer_first_mac: int | None = None
  for row in _iter_probe_checked(cap_dir, "stall_and_am", instances=instances):
    if (
      isinstance(row.get("owner"), dict)
      and int(row["owner"]["ctx_slot"]) == peer_ctx
      and row.get("source_delivery_kind") in ("vrf_mac", "preload_mac")
    ):
      e = int(row["edge"])
      if peer_first_mac is None or e < peer_first_mac:
        peer_first_mac = e
  if target_close is None or peer_first_mac is None:
    raise VerifierError(
      "FAIL", f"{cap_dir}: missing inbound/MAC edges (target={target_close}, peer={peer_first_mac})"
    )
  return {"target_inbound_close": target_close, "peer_first_mac": peer_first_mac}


def _find_held_drain_instance(cap_dir: Path, *, instances: int) -> tuple[int, int, int, int] | None:
  """Locate the instance with longest C0/C3 AM0 drain under MULTI one-shot drain_selected_q."""
  c0_end_by_ctx: dict[int, int] = {}
  for row in _iter_probe_checked(cap_dir, "uce_issue", instances=instances):
    if row.get("stage") != "retire" or not row.get("insn_word"):
      continue
    insn = int(str(row["insn_word"]), 16)
    if (insn & _CHAIN_END_MASK) == _CHAIN_END_MATCH and ((insn >> 15) & 0x1F) == 0:
      ctx = int(row["owner"]["ctx_slot"])
      c0_end_by_ctx.setdefault(ctx, int(row["edge"]))
  by_key: dict[tuple[int, int], list[int]] = {}
  for row in _iter_probe_checked(cap_dir, "stall_and_am", instances=instances):
    if (
      row.get("source_delivery_kind") == "am_drain"
      and row.get("bank") == 0
      and isinstance(row.get("owner"), dict)
    ):
      ctx = int(row["owner"]["ctx_slot"])
      edge = int(row["edge"])
      if ctx in c0_end_by_ctx and edge > c0_end_by_ctx[ctx]:
        continue
      by_key.setdefault((ctx, int(row["instance"])), []).append(edge)
  best: tuple[int, int, int, int] | None = None
  for (ctx, inst), edges in by_key.items():
    dur = edges[-1] - edges[0] + 1
    if best is None or dur > best[3]:
      best = (ctx, inst, len(edges), dur)
  return best


def _extract_pipe_control_milestones(
  cap_dir: Path,
  *,
  n: int,
  ctx_slot: int,
  y0_foff: int,
  c0_ev: int,
  c1_ev: int,
  c2_chain: int = 2,
  c2_ev: int | None = None,
) -> dict[str, Any]:
  """Raw-stream milestone extractor using validated `iter_v4_probe_stream` & `iter_pair_rows`."""
  passive = cap_dir / "passive"
  win = read_pair_window(cap_dir / "normal", passive)
  adm = next(a for a in win["admissions"] if int(a["owner"]["ctx_slot"]) == ctx_slot)
  own = (ctx_slot, int(adm["owner"]["ctx_generation"]))
  out_ready_edge = cu_pipeline_check._v4_extract_output_ready_edges(passive, {own}).get(own)

  c0_end: int | None = None
  c1_end: int | None = None
  for row in _iter_probe_checked(cap_dir, "uce_issue", instances=n):
    if int(row["owner"]["ctx_slot"]) != ctx_slot or row.get("stage") != "retire":
      continue
    insn_s = row.get("insn_word")
    if insn_s is None:
      continue
    insn = int(str(insn_s), 16)
    if (insn & _CHAIN_END_MASK) == _CHAIN_END_MATCH:
      cid = (insn >> 15) & 0x1F
      if cid == 0 and c0_end is None:
        c0_end = int(row["edge"])
      elif cid == 1 and c1_end is None:
        c1_end = int(row["edge"])

  a0_txn = a2_txn = a2_submit = a2_local_close = None
  out_moves: list[dict[str, Any]] = []
  out_by_txn: dict[int, dict[str, Any]] = {}
  alloc_by_txn: dict[int, int] = {}
  wait_by_packed: dict[int, int] = {}
  wait_by_ev: dict[int, list[int]] = {}
  for row in _iter_probe_checked(cap_dir, "mfe_w6", instances=n):
    if int(row["owner"]["ctx_slot"]) != ctx_slot:
      continue
    ek = row["event_kind"]
    direction = row.get("direction")
    edge = int(row["edge"])
    txn = int(str(row["txn_id"]), 16)
    if ek == "submit" and direction == "inbound":
      foff = int(row["frame_offset"])
      l2_off = int(row["l2_offset"])
      if foff == 0 and l2_off == 0 and a0_txn is None:
        a0_txn = txn
      elif foff == 0 and l2_off > 0 and a2_txn is None:
        a2_txn = txn
        a2_submit = edge
    elif ek == "submit" and direction == "outbound":
      rec = {
        "txn": txn,
        "l2_offset": int(row["l2_offset"]),
        "frame_offset": int(row["frame_offset"]),
        "submit": edge,
        "term_id": int(str(row["terminal_id"]), 0),
        "remote_ack": None,
        "wait_release": None,
      }
      out_moves.append(rec)
      out_by_txn[txn] = rec
    elif ek == "terminal_alloc":
      alloc_by_txn[txn] = int(str(row["terminal_id"]), 0)
    elif ek == "local_close" and direction == "inbound":
      if a2_txn is not None and txn == a2_txn:
        a2_local_close = edge
    elif ek == "remote_write_ack" and direction == "outbound" and int(row.get("remote_ack", 0)) == 1:
      if txn in out_by_txn:
        out_by_txn[txn]["remote_ack"] = edge
    elif ek == "wait_release" and int(row.get("w6_state", 0)) == 1 and row.get("wait_event") is not None:
      wev = int(str(row["wait_event"]), 16)
      wait_by_packed.setdefault(wev, edge)
      ev_slot = (wev >> 32) & 0xFFFFFFFF
      wait_by_ev.setdefault(ev_slot, []).append(edge)

  for orec in out_moves:
    key = alloc_by_txn.get(int(orec["txn"]), int(orec["term_id"]))
    orec["wait_release"] = wait_by_packed.get(key) or wait_by_packed.get(int(orec["term_id"]))
  y0_mv = next((m for m in out_moves if m["l2_offset"] == 0), None)
  last_y_mv = out_moves[-1] if out_moves else None

  a0_lrc = y0_last_vis = y2_first_store = None
  y0_sub = int(y0_mv["submit"]) if y0_mv else 10**9
  for row in _iter_probe_checked(cap_dir, "w4_payload", instances=n):
    if int(row["owner"]["ctx_slot"]) != ctx_slot or row.get("path_kind") != "vec_rsp":
      continue
    edge = int(row["edge"])
    addr = int(row["addr"])
    foff = addr - 0x10000 if addr >= 0x10000 else addr
    if row.get("producer_kind") == "external_move" and a0_txn is not None:
      if int(str(row["move_txn"]), 16) == a0_txn and int(row.get("last_reader_close", 0)) == 1:
        a0_lrc = edge
    elif int(row.get("visible", 0)) == 1 and y0_foff <= foff < y0_foff + 512:
      if edge < y0_sub:
        y0_last_vis = edge
      elif edge > y0_sub and y2_first_store is None:
        y2_first_store = edge

  a2_ffw = c0_op_rel = c2_open = None
  target_c2_ev = c2_ev if c2_ev is not None else (9 if n == 1 else 3)
  for row in iter_pair_rows(passive, win, instances=n):
    edge = int(row["edge"])
    for tr in row.get("transport") or ():
      if (
        tr.get("stage") == "frame_write"
        and int(tr.get("ctx_slot", -1)) == ctx_slot
        and a2_txn is not None
        and int(tr.get("move_key", -1)) == a2_txn
        and a2_ffw is None
      ):
        a2_ffw = edge
    for fld in ("entries", "transport"):
      for ent in row.get(fld) or ():
        if ent.get("stage") == "chain_open" and isinstance(ent.get("owner"), dict):
          if int(ent["owner"]["ctx_slot"]) == ctx_slot and c2_open is None:
            if ent.get("logical_chain") == c2_chain or ent.get("logical_slot") == target_c2_ev:
              c2_open = edge
    for op in row.get("operand") or ():
      if (
        op.get("stage") == "release"
        and int(op.get("ctx_slot", -1)) == ctx_slot
        and int(op.get("block", -1)) == 0
      ):
        c0_op_rel = edge

  c2_first_l = c0_last_mac_edge = None
  c0_drain_edges: list[int] = []
  for row in _iter_probe_checked(cap_dir, "stall_and_am", instances=n):
    if not isinstance(row.get("owner"), dict) or int(row["owner"]["ctx_slot"]) != ctx_slot:
      continue
    edge = int(row["edge"])
    sdk = row.get("source_delivery_kind")
    if sdk == "preload_l_write" and row.get("chain") == 2 and c2_first_l is None:
      c2_first_l = edge
    elif sdk == "preload_mac" and row.get("chain") == 0:
      c0_last_mac_edge = edge
    elif sdk == "am_drain" and (
      row.get("chain") == 0 or (n > 1 and row.get("bank") == 0 and (c0_end is None or edge <= c0_end))
    ):
      c0_drain_edges.append(edge)
  if c0_op_rel is None:
    c0_op_rel = c0_last_mac_edge

  return {
    "a0_last_reader_close": a0_lrc,
    "a2_submit": a2_submit,
    "a2_first_frame_write": a2_ffw,
    "a2_local_close": a2_local_close,
    "c0_operand_release": c0_op_rel,
    "c0_end_retire": c0_end,
    "c1_end_retire": c1_end,
    "c0_wait_release": wait_by_ev[c0_ev][0] if wait_by_ev.get(c0_ev) else None,
    "c1_wait_release": wait_by_ev[c1_ev][0] if wait_by_ev.get(c1_ev) else None,
    "c2_chain_open": c2_open,
    "c2_first_l": c2_first_l,
    "c0_drain_duration": (c0_drain_edges[-1] - c0_drain_edges[0] + 1) if c0_drain_edges else 0,
    "y0_last_visible_store": y0_last_vis,
    "y0_submit": y0_mv["submit"] if y0_mv else None,
    "y0_remote_ack": y0_mv["remote_ack"] if y0_mv else None,
    "y0_wait_release": y0_mv["wait_release"] if y0_mv else None,
    "y2_first_store": y2_first_store,
    "last_y_remote_ack": last_y_mv["remote_ack"] if last_y_mv else None,
    "last_y_wait_release": last_y_mv["wait_release"] if last_y_mv else None,
    "output_ready": out_ready_edge,
  }


def _verify_cap_outputs_and_flags(
  cap_dir: Path, *, label: str, expected_by_ctx: Mapping[int, CuExpected], expected_outputs: Sequence[str]
) -> dict[str, Any]:
  """BLOCKER-1 / R03: Independently verify raw output bytes & FP flags against pure-integer oracle.

  NEVER reads collector-written `case_index.json` oracle fields or `expected/` directories.
  """
  if not expected_by_ctx or not expected_outputs:
    raise VerifierError("input_error", f"{label}: independent oracle expectations cannot be empty")
  exp_bytes_by_name: dict[str, bytes] = {}
  for ctx, exp in sorted((int(c), e) for c, e in expected_by_ctx.items()):
    for bname, raw_y in exp.outputs.items():
      exp_bytes_by_name[f"ctx{ctx}_{bname}"] = bytes(raw_y)
  out_names = sorted(str(x) for x in expected_outputs)
  if sorted(exp_bytes_by_name.keys()) != out_names:
    raise VerifierError(
      "FAIL",
      f"{label}: independent oracle outputs {sorted(exp_bytes_by_name)} != compiled outputs {out_names}",
    )

  rep_p = cap_dir / "report.json"
  rep: dict[str, Any] | None = _read_json_strict(rep_p) if rep_p.is_file() else None
  nw = _read_json_strict(cap_dir / "normal/window.json")
  pw = _read_json_strict(cap_dir / "passive/window.json")
  rep_outs: Mapping[str, Any] | None = None
  if rep is not None:
    ro = rep.get("outputs")
    if not isinstance(ro, Mapping) or set(ro.keys()) != set(out_names):
      got_ro = sorted(ro) if isinstance(ro, Mapping) else ro
      raise VerifierError("FAIL", f"{label}: report.json outputs {got_ro!r} != {out_names}")
    rep_outs = ro
  for side_lbl, wdoc in (("normal", nw), ("passive", pw)):
    w_outs = wdoc.get("outputs")
    if not isinstance(w_outs, Mapping) or set(w_outs.keys()) != set(out_names):
      raise VerifierError(
        "FAIL",
        f"{label}: {side_lbl} window.json outputs "
        f"{sorted(w_outs) if isinstance(w_outs, Mapping) else w_outs!r} != {out_names}",
      )

  verified_shas: dict[str, str] = {}
  for name in out_names:
    nb_p = cap_dir / "normal" / f"{name}.bin"
    pb_p = cap_dir / "passive" / f"{name}.bin"
    for fp in (nb_p, pb_p):
      if fp.is_symlink():
        raise VerifierError("input_error", f"{label}: symlink forbidden for {fp}")
      if not fp.is_file():
        raise VerifierError("INCOMPLETE", f"{label}: missing raw output binary {name}.bin")
    n_bytes = nb_p.read_bytes()
    p_bytes = pb_p.read_bytes()
    if n_bytes != p_bytes:
      raise VerifierError("FAIL", f"{label}: normal/{name}.bin != passive/{name}.bin")
    exp_bytes = exp_bytes_by_name[name]
    sha = _sha256_bytes(n_bytes)
    exp_sha = _sha256_bytes(exp_bytes)
    if len(n_bytes) != len(exp_bytes):
      raise VerifierError(
        "FAIL", f"{label}: {name}.bin length {len(n_bytes)} != independent oracle length {len(exp_bytes)}"
      )
    if n_bytes != exp_bytes:
      first_diff = next(i for i, (a, b) in enumerate(zip(n_bytes, exp_bytes, strict=True)) if a != b)
      raise VerifierError(
        "FAIL",
        f"{label}: {name}.bin independent oracle mismatch at byte {first_diff} "
        f"(got=0x{n_bytes[first_diff]:02x} sha256={sha}, expected=0x{exp_bytes[first_diff]:02x} "
        f"sha256={exp_sha})",
      )
    if rep_outs is not None and sha != str(rep_outs[name]):
      raise VerifierError("FAIL", f"{label}: {name}.bin sha256 {sha} != report {rep_outs[name]}")
    for side_lbl, wdoc in (("normal", nw), ("passive", pw)):
      w_val = wdoc["outputs"][name]
      w_sha = w_val.get("sha256") if isinstance(w_val, Mapping) else w_val
      if not isinstance(w_sha, str) or w_sha != sha:
        raise VerifierError("FAIL", f"{label}: {side_lbl} window {name} sha {w_sha!r} != {sha}")
    verified_shas[name] = sha

  def _norm_flags(rows: Any, src: str) -> dict[int, tuple[int, int]]:
    if not isinstance(rows, list) or not rows:
      raise VerifierError("FAIL", f"{label}: {src} missing non-empty flags list")
    out: dict[int, tuple[int, int]] = {}
    for r in rows:
      if not isinstance(r, Mapping) or "ctx_slot" not in r:
        raise VerifierError("FAIL", f"{label}: malformed flag entry in {src}: {r}")
      c = int(r["ctx_slot"])
      if c in out:
        raise VerifierError("FAIL", f"{label}: duplicate ctx_slot {c} flag entry in {src}")
      out[c] = (int(r["vme"]), int(r["rvv"]))
    return out

  f_norm = _norm_flags(nw.get("flags"), "normal/window.json")
  f_pass = _norm_flags(pw.get("flags"), "passive/window.json")
  if f_norm != f_pass:
    raise VerifierError("FAIL", f"{label}: flags mismatch normal={f_norm} passive={f_pass}")
  if rep is not None:
    f_rep = _norm_flags(rep.get("flags"), "report.json")
    if f_rep != f_norm:
      raise VerifierError("FAIL", f"{label}: flags mismatch report={f_rep} normal={f_norm}")
  want_flags = {int(c): (int(exp.vme_flags), int(exp.rvv_flags)) for c, exp in expected_by_ctx.items()}
  if f_norm != want_flags:
    raise VerifierError(
      "FAIL", f"{label}: hardware flags {f_norm} != independent oracle flags {want_flags}"
    )
  return {
    "outputs_sha256": verified_shas,
    "flags": {str(k): {"vme": v[0], "rvv": v[1]} for k, v in sorted(f_norm.items())},
  }


def _check_four_mac_raw(
  root: Path,
  row_spec: Mapping[str, Any],
  arch_spec: Mapping[str, Any],
  seen_inodes: dict[tuple[int, int], Path],
  seen_nonces: dict[str, Path],
  forbidden_nonces: set[str],
) -> dict[str, Any]:
  """Re-run `cu_multi_check.v4_diagnose_concurrent_mac_capture` & independent pure-integer oracle."""
  base = root / str(row_spec["raw_relpath"])
  if base.is_symlink():
    raise VerifierError("input_error", f"R6 symlink forbidden for FOUR_MAC raw directory: {base}")
  if not base.is_dir():
    raise VerifierError("INCOMPLETE", f"missing FOUR_MAC raw directory: {base}")
  try:
    contract = resolve_arch_oracle_row_contract("four_mac_n4_2plus2", arch_spec)
  except R07R08CheckError as exc:
    raise VerifierError(exc.verdict, str(exc)) from exc
  require_pins = not is_historical_regrade_arch_spec(arch_spec)
  meta = _read_json_strict(base / "case_index.json")
  if not meta.get("release_relpath"):
    raise VerifierError("FAIL", f"FOUR_MAC case_index.json missing release_relpath: {base}")
  rel_spec = _resolve_release_spec(root, meta["release_relpath"])
  sub_contracts = contract["subcases"]
  def_slots = {int(k): str(v) for k, v in sub_contracts["default_2plus2"]["slots_by_context"].items()}
  try:
    rel_meta = verify_arch_oracle_release_dual_slot(
      root=root,
      label="FOUR_MAC",
      instances=int(contract["instances"]),
      build_key=str(contract["build_key"]),
      contract_spec=contract,
      release_spec=rel_spec,
      require_pins=require_pins,
    )
    raw_inputs, actual_in_shas, _in_origin = load_and_verify_arch_raw_inputs(
      root=root,
      row_root=base,
      label="FOUR_MAC",
      arch_spec=arch_spec,
      contract_spec=contract,
      slots_by_context=def_slots,
      pols_by_slot=rel_meta["pols_by_slot"],
      inputs_relpath=meta.get("inputs_relpath"),
      default_inputs_subdir="inputs",
      historical_row_id="four_mac_n4_2plus2",
      require_pins=require_pins,
    )
  except R07R08CheckError as exc:
    raise VerifierError(exc.verdict, str(exc)) from exc

  pols = rel_meta["pols_by_slot"]
  fm_slot_elf = _slot_elf_from_release_spec(rel_spec)
  expected_by_ctx = eval_arch_workload_oracle(
    str(contract["oracle_kind"]),
    raw_inputs,
    k_chains_by_ctx={int(k): tuple(int(x) for x in v) for k, v in contract["k_chains_by_context"].items()},
    m=int(contract["m"]),
    n=int(contract["n"]),
    tk_step=int(contract["tk_step"]),
  )
  exp_outs = tuple(sorted(str(x) for x in contract["output_names"]))

  def _auth_subrun(sub_name: str) -> tuple[Path, dict[int, str]]:
    sub_c = sub_contracts[sub_name]
    sdir = base / sub_name
    slots_ctx = {int(k): str(v) for k, v in sub_c["slots_by_context"].items()}
    _check_capture_dir_hygiene(
      sdir,
      expected_outputs=exp_outs,
      seen_inodes=seen_inodes,
      seen_nonces=seen_nonces,
      forbidden_nonces=forbidden_nonces,
      allow_injected=bool(sub_c["injected"]),
    )
    try:
      verify_arch_capture_manifest(
        cap_dir=sdir,
        label=f"FOUR_MAC/{sub_name}",
        target=str(contract["target"]),
        instances=int(contract["instances"]),
        pins=sub_c["pins"],
        slots_by_context=slots_ctx,
        pols_by_slot=pols,
        elf_by_slot=rel_meta["elf_by_slot"],
        lib_sha=rel_meta["lib_sha"],
        actual_in_shas=actual_in_shas,
        want_outs=exp_outs,
      )
    except R07R08CheckError as exc:
      raise VerifierError(exc.verdict, str(exc)) from exc
    return sdir, slots_ctx

  # 1. Default uninjected 2+2 FOUR_MAC (mandatory hard gate!)
  default_dir, def_slots_ctx = _auth_subrun("default_2plus2")
  if not (default_dir / "passive/probe/stall_and_am.jsonl").is_file():
    raise VerifierError(
      "INCOMPLETE", f"FOUR_MAC default missing passive/probe/stall_and_am.jsonl: {default_dir}"
    )
  diag_def = cu_multi_check.v4_diagnose_concurrent_mac_capture(
    default_dir,
    instances=4,
    policies_by_slot=pols,
    slot_by_owner=_slot_by_owner_from_window(default_dir, def_slots_ctx),
    topology="2+2",
    injected=False,
    task_limit=2,
  )
  if diag_def["integrity_verdict"] != "PASS" or diag_def["capability_verdict"] != "PASS":
    raise VerifierError("FAIL", f"FOUR_MAC default raw regrade failed: {diag_def.get('blockers')}")
  if int(diag_def["concurrency"]["all_n_mac_count"]) <= 0:
    raise VerifierError("FAIL", "FOUR_MAC default has zero same-edge 4-instance MAC beats")
  def_num = _verify_cap_outputs_and_flags(
    default_dir, label="FOUR_MAC/default_2plus2", expected_by_ctx=expected_by_ctx, expected_outputs=exp_outs
  )
  _verify_arch_capture_returns(
    default_dir,
    instances=4,
    slots_by_ctx=def_slots_ctx,
    slot_elf=fm_slot_elf,
    require_falu=True,
    label="FOUR_MAC/default_2plus2",
  )

  # 2. Slot-swap uninjected 2+2
  swap_dir, swap_slots_ctx = _auth_subrun("slot_swap_2plus2")
  diag_swap = cu_multi_check.v4_diagnose_concurrent_mac_capture(
    swap_dir,
    instances=4,
    policies_by_slot=pols,
    slot_by_owner=_slot_by_owner_from_window(swap_dir, swap_slots_ctx),
    topology="2+2",
    injected=False,
    task_limit=2,
  )
  if diag_swap["integrity_verdict"] != "PASS" or diag_swap["capability_verdict"] != "PASS":
    raise VerifierError("FAIL", f"FOUR_MAC slot_swap raw regrade failed: {diag_swap.get('blockers')}")
  _verify_cap_outputs_and_flags(
    swap_dir, label="FOUR_MAC/slot_swap_2plus2", expected_by_ctx=expected_by_ctx, expected_outputs=exp_outs
  )
  _verify_arch_capture_returns(
    swap_dir,
    instances=4,
    slots_by_ctx=swap_slots_ctx,
    slot_elf=fm_slot_elf,
    require_falu=True,
    label="FOUR_MAC/slot_swap_2plus2",
  )

  # 3. Reverse submit [1, 0] uninjected 2+2
  rev_dir, rev_slots_ctx = _auth_subrun("reverse_submit_2plus2")
  diag_rev = cu_multi_check.v4_diagnose_concurrent_mac_capture(
    rev_dir,
    instances=4,
    policies_by_slot=pols,
    slot_by_owner=_slot_by_owner_from_window(rev_dir, rev_slots_ctx),
    topology="2+2",
    injected=False,
    task_limit=2,
  )
  ctrl_rev = cu_multi_check.v4_evaluate_multi_control(
    "reverse_submit", baseline_diag=diag_def, control_diag=diag_rev
  )
  if diag_rev["capability_verdict"] != "PASS" or ctrl_rev["verdict"] != "PASS":
    raise VerifierError("FAIL", f"FOUR_MAC reverse_submit failed: {ctrl_rev}")
  _verify_cap_outputs_and_flags(
    rev_dir,
    label="FOUR_MAC/reverse_submit_2plus2",
    expected_by_ctx=expected_by_ctx,
    expected_outputs=exp_outs,
  )
  _verify_arch_capture_returns(
    rev_dir,
    instances=4,
    slots_by_ctx=rev_slots_ctx,
    slot_elf=fm_slot_elf,
    require_falu=True,
    label="FOUR_MAC/reverse_submit_2plus2",
  )

  # 4. Context-scoped single-side backpressure control (injected=True, baseline purity preserved!)
  bp_dir, bp_slots_ctx = _auth_subrun("single_side_backpressure_2plus2")
  diag_bp = cu_multi_check.v4_diagnose_concurrent_mac_capture(
    bp_dir,
    instances=4,
    policies_by_slot=pols,
    slot_by_owner=_slot_by_owner_from_window(bp_dir, bp_slots_ctx),
    topology="2+2",
    injected=True,
    task_limit=2,
  )
  fwd_m = _extract_inbound_and_mac_edges(default_dir, target_ctx=1, peer_ctx=0)
  bp_m = _extract_inbound_and_mac_edges(bp_dir, target_ctx=1, peer_ctx=0)
  ctrl_bp = cu_multi_check.v4_evaluate_multi_control(
    "single_side_backpressure",
    baseline_diag=diag_def,
    control_diag=diag_bp,
    baseline_metrics=fwd_m,
    control_metrics={"target_ctx": 1, **bp_m},
    min_shift=150,
  )
  if (
    diag_bp["integrity_verdict"] != "PASS"
    or diag_bp.get("injected_run") is not True
    or ctrl_bp["verdict"] != "PASS"
  ):
    raise VerifierError("FAIL", f"FOUR_MAC single_side_backpressure failed: {ctrl_bp}")
  _verify_cap_outputs_and_flags(
    bp_dir,
    label="FOUR_MAC/single_side_backpressure_2plus2",
    expected_by_ctx=expected_by_ctx,
    expected_outputs=exp_outs,
  )
  _verify_arch_capture_returns(
    bp_dir,
    instances=4,
    slots_by_ctx=bp_slots_ctx,
    slot_elf=fm_slot_elf,
    require_falu=True,
    label="FOUR_MAC/single_side_backpressure_2plus2",
  )

  return {
    "verdict": "PASS",
    "default_all_n_mac_count": int(diag_def["concurrency"]["all_n_mac_count"]),
    "default_sample_edge": (diag_def["concurrency"].get("all_n_mac_samples") or [None])[0],
    "slot_swap_all_n_mac_count": int(diag_swap["concurrency"]["all_n_mac_count"]),
    "reverse_submit_all_n_mac_count": int(diag_rev["concurrency"]["all_n_mac_count"]),
    "reverse_submit_control": ctrl_rev["verdict"],
    "backpressure_control": ctrl_bp["verdict"],
    "numerics": def_num,
  }


def _check_triple_lmd_raw(
  root: Path,
  row_spec: Mapping[str, Any],
  arch_spec: Mapping[str, Any],
  seen_inodes: dict[tuple[int, int], Path],
  seen_nonces: dict[str, Path],
  forbidden_nonces: set[str],
) -> dict[str, Any]:
  """Re-run `cu_pipeline_check.v4_diagnose_full_pool_pipeline` & independent pure-integer oracle."""
  row_id = str(row_spec["id"])
  base = root / str(row_spec["raw_relpath"])
  if base.is_symlink():
    raise VerifierError("input_error", f"R6 symlink forbidden for triple LMD raw directory: {base}")
  if not base.is_dir():
    raise VerifierError("INCOMPLETE", f"missing triple LMD raw directory: {base}")
  meta = _read_json_strict(base / "case_index.json")
  try:
    t_contract, sub_contracts = validate_triple_lmd_case_index_and_manifests(
      root=root, row_id=row_id, row_spec=row_spec, arch_spec=arch_spec, meta=meta
    )
  except R07R08CheckError as exc:
    raise VerifierError(exc.verdict, str(exc)) from exc

  n_inst = int(t_contract["instances"])
  req_insts = list(t_contract["required_instances"])
  require_pins = not is_historical_regrade_arch_spec(arch_spec)

  sub_results: dict[str, Any] = {}
  for sub_name, sub_contract in sorted(sub_contracts.items()):
    sub_cfg = meta["subcases"][sub_name]
    sub_dir = base / sub_name
    rel_spec = _resolve_release_spec(root, sub_cfg["release_relpath"])
    slots_by_ctx = {int(k): str(v) for k, v in sub_contract["slots_by_context"].items()}
    exp_outs = tuple(sorted(str(x) for x in sub_contract["output_names"]))
    _check_capture_dir_hygiene(
      sub_dir,
      expected_outputs=exp_outs,
      seen_inodes=seen_inodes,
      seen_nonces=seen_nonces,
      forbidden_nonces=forbidden_nonces,
    )
    try:
      raw_inputs, pols, derived_outs, _in_origin = verify_triple_lmd_subcase_bindings_and_manifests(
        root=root,
        row_id=row_id,
        sname=sub_name,
        contract=t_contract,
        sub_contract=sub_contract,
        sub_dir=sub_dir,
        release_spec=rel_spec,
        arch_spec=arch_spec,
        inputs_relpath=sub_cfg.get("inputs_relpath"),
        require_pins=require_pins,
      )
    except R07R08CheckError as exc:
      raise VerifierError(exc.verdict, str(exc)) from exc
    pool_layout = str(sub_contract["pool_layout"])
    diag = cu_pipeline_check.v4_diagnose_full_pool_pipeline(
      sub_dir,
      instances=n_inst,
      policies_by_slot=pols,
      slot_by_owner=_slot_by_owner_from_window(sub_dir, slots_by_ctx),
      pool_layout=pool_layout,
    )
    if diag["integrity_verdict"] != "PASS" or diag["capability_verdict"] != "PASS":
      raise VerifierError("FAIL", f"{row_id}/{sub_name} raw regrade failed: {diag.get('blockers')}")
    if diag["level1_input_double_buffer"]["verdict"] != "PASS":
      raise VerifierError(
        "FAIL",
        f"{row_id}/{sub_name}: L1 double-buffer verdict={diag['level1_input_double_buffer']['verdict']!r}",
      )
    triple_map = diag["per_instance_triple_lmd"]["by_instance"]
    for inst in req_insts:
      info = triple_map.get(str(inst))
      if not isinstance(info, Mapping) or len(info.get("triple_lmd_in_shared_window_edges") or ()) <= 0:
        raise VerifierError("FAIL", f"{row_id}/{sub_name}: instance {inst} missing triple LMD witness")
    expected_by_ctx = eval_arch_workload_oracle(
      str(sub_contract["oracle_kind"]),
      raw_inputs,
      blocks_by_ctx={int(k): int(v) for k, v in sub_contract["blocks_by_context"].items()},
      m=int(sub_contract["m"]),
      n=int(sub_contract["n"]),
      k=int(sub_contract["k"]),
      tk_step=int(sub_contract["tk_step"]),
    )
    sub_num = _verify_cap_outputs_and_flags(
      sub_dir, label=f"{row_id}/{sub_name}", expected_by_ctx=expected_by_ctx, expected_outputs=derived_outs
    )
    _verify_arch_capture_returns(
      sub_dir,
      instances=n_inst,
      slots_by_ctx=slots_by_ctx,
      slot_elf=_slot_elf_from_release_spec(rel_spec),
      require_falu=False,
      label=f"{row_id}/{sub_name}",
    )
    sub_results[sub_name] = {
      "l1_verdict": diag["level1_input_double_buffer"]["verdict"],
      "triple_by_inst": {
        str(i): len(triple_map[str(i)]["triple_lmd_in_shared_window_edges"]) for i in req_insts
      },
      "md_by_inst": {
        str(i): len(diag["per_instance_md"]["by_instance"][str(i)]["md_edges"]) for i in req_insts
      },
      "numerics": sub_num,
    }
  return {"verdict": "PASS", "instances": req_insts, "subcases": sub_results}


def _check_cancel_reset_raw(
  root: Path,
  row_spec: Mapping[str, Any],
  arch_spec: Mapping[str, Any],
  seen_inodes: dict[tuple[int, int], Path],
  seen_nonces: dict[str, Path],
  forbidden_nonces: set[str],
) -> dict[str, Any]:
  """Re-verify continuous same-DUT cancel + 7-phase RESET + reuse from raw services & edges.jsonl."""
  row_id = str(row_spec["id"])
  try:
    required_cps, row_contracts = resolve_cancel_row_contracts(row_spec, arch_spec)
  except CancelCheckError as exc:
    raise VerifierError(exc.verdict, str(exc)) from exc
  base = root / str(row_spec["raw_relpath"])
  if base.is_symlink():
    raise VerifierError("input_error", f"R6 symlink forbidden for cancel/reset raw directory: {base}")
  if not base.is_dir():
    raise VerifierError("INCOMPLETE", f"missing cancel/reset raw directory: {base}")
  cp_results: dict[str, Any] = {}
  for cp in required_cps:
    cdir = base / cp
    try:
      p_svc, raw_rep = verify_cancel_point_r01(
        root,
        cdir,
        row_id=row_id,
        cp=cp,
        row_contracts=row_contracts,
        seen_inodes=seen_inodes,
        seen_nonces=seen_nonces,
        forbidden_nonces=forbidden_nonces,
        eval_oracle_fn=_eval_arch_oracle_spec,
      )
    except CancelCheckError as exc:
      raise VerifierError(exc.verdict, str(exc)) from exc

    try:
      r02 = verify_cancel_point_r02(cdir, p_svc=p_svc, label=f"{row_id}/{cp}")
    except CancelCheckError as exc:
      raise VerifierError(exc.verdict, str(exc)) from exc
    recomputed = dict(p_svc)
    recomputed["sim_session_ids"] = raw_rep.get("sim_session_ids")
    recomputed["gen1_owners"] = r02.gen1_owners
    recomputed["gen2_owners"] = r02.gen2_owners
    recomputed["move_keys"] = r02.move_keys
    recomputed["immutability"] = dict(p_svc["immutability"], ev_done_overwritten=r02.ev_done_overwritten)
    recomputed["paired_normal_passive_checked"] = True
    recomputed["paired_normal_passive_equal"] = True
    try:
      grade = cu_terminal_credits.check_v4_cancel_reset_reuse(
        recomputed, expected_mark_pending=r02.reconstructed_mark_pending
      )
    except CaptureError as exc:
      raise VerifierError(exc.verdict, f"{row_id}/{cp}: {exc}") from exc
    if grade.get("verdict") != "PASS":
      raise VerifierError("FAIL", f"{row_id}/{cp}: check_v4_cancel_reset_reuse failed: {grade}")
    try:
      verify_report_owner_counts(raw_rep, r02, label=f"{row_id}/{cp}")
    except CancelCheckError as exc:
      raise VerifierError(exc.verdict, str(exc)) from exc
    echoes = p_svc["late_echoes"]
    if (
      echoes.get("any_echo_accepted") is not False
      or int(echoes.get("group_last_use_stale_delta", 0)) != 1
      or int(echoes.get("group_last_use_gen_mismatch_rejected_delta", 0)) != 1
    ):
      raise VerifierError("FAIL", f"{row_id}/{cp}: non-vacuous late-echo rejection failed: {echoes}")
    cp_results[cp] = {
      "verdict": "PASS",
      "total_posedges": int(p_svc["window_edges"]["total_posedges"]),
      "reset_phases": len(p_svc["reset_phases"]),
      "reused_slots": int(grade["reused_slots"]),
    }
  return {"verdict": "PASS", "cancel_points": cp_results}


def _check_at07_raw(
  root: Path,
  row_spec: Mapping[str, Any],
  arch_spec: Mapping[str, Any],
  seen_inodes: dict[tuple[int, int], Path],
  seen_nonces: dict[str, Path],
  forbidden_nonces: set[str],
) -> dict[str, Any]:
  """AT-07 umbrella: verify ALL 11 cancel/reset/reuse points across N=1..4 directly from raw streams."""
  try:
    comp_ref = resolve_composite_row_ref("at07_v4_cancel_reset_and_same_slot_reuse", arch_spec)
  except R07R08CheckError as exc:
    raise VerifierError(exc.verdict, str(exc)) from exc
  out: dict[str, Any] = {}
  for rid, contracts in CANCEL_ROW_CONTRACTS.items():
    out[rid] = _check_cancel_reset_raw(
      root,
      {"id": rid, "raw_relpath": f"architecture/{rid}", "cancel_points": list(contracts)},
      arch_spec,
      seen_inodes,
      seen_nonces,
      forbidden_nonces,
    )
  res: dict[str, Any] = {"verdict": "PASS", "targets_n1_to_n4": out}
  if comp_ref is not None:
    res["referenced_child_rows"] = comp_ref["child_rows"]
  return res


def _capacity_from_config(cfg_path: Path) -> Any:
  """Construct `CuCapacity` directly from a bundle config YAML without repo-relative lookups."""
  from pipeline_validator.cosim.cu_budget import CuCapacity

  target = yaml.safe_load(cfg_path.read_bytes())
  caps = target["capabilities"]
  am = caps["am_banks_and_bytes_per_instance"]
  events = caps["action_and_event_budgets"]
  per_ctx = sum(events["moves_per_context"].values()) + 1 + 1
  return CuCapacity(
    target_sha256=hashlib.sha256(canonical_bytes(caps)).digest(),
    context_count=int(caps["context_count"]),
    pair_capacity=int(caps["physical_instance_count"]),
    task_limit=int(caps["task_limit"]),
    banks_per_pair=int(am["banks"]),
    am_payload_bytes_per_pair=int(am["banks"]) * int(am["payload_bytes_per_bank"]),
    terminals_per_context=per_ctx,
    terminal_capacity=int(events["terminal_capacity"]),
  )


def _replay_c022_pure_python_equivalence() -> dict[str, Any]:
  """Offline replay of C022 pure-Python `PythonTileBackend` C017 lifecycle + Option A 3-cycle hold."""
  from pipeline_validator.config import HardwareConfig
  from pipeline_validator.cosim.python_backend import PythonTileBackend
  from pipeline_validator.cosim.tile_port import BoundaryMessage, CuLastUseReceipt, TaskKey
  from pipeline_validator.tile import ComputeTile

  def _g2t(msg_type: str, fields: dict[str, Any]) -> BoundaryMessage:
    return BoundaryMessage(message_type=msg_type, channel="CTRL", direction="G2T", fields=fields)

  tile = ComputeTile(0, HardwareConfig(), runtime_enabled=True, memory_enabled=True, context_count=2)
  port = PythonTileBackend(tile)
  if port.backend_kind != "python":
    raise VerifierError("FAIL", f"C022 replay expected backend_kind='python', got {port.backend_kind!r}")
  key_a = TaskKey(
    launch_generation=1, root_launch_generation=1, dispatch_ordinal=0, task_id=10, context_handle=0
  )
  kf_a = key_a.to_wire_fields()
  port.send(_g2t("TASK_PLAN", {**kf_a, "txn_id": 1, "pool_epoch": 1, "pool_version": 0}))
  port.step(0)
  plan_ack = port.pop_inbound()
  if plan_ack is None or plan_ack.message_type != "ACK" or plan_ack.fields.get("outcome") != "ACCEPTED":
    raise VerifierError("FAIL", f"C022 replay TASK_PLAN failed: {plan_ack}")
  port.send(
    _g2t(
      "TASK_COMMIT",
      {
        **kf_a,
        "txn_id": 1,
        "ctx_slot": 0,
        "ctx_generation": 1,
        "pool_version": 0,
        "l1_reserved_bytes": 4096,
        "l1_stripe_bytes": 4096,
      },
    )
  )
  port.step(1)
  msgs1 = list(iter(port.pop_inbound, None))
  if not any(m.message_type == "ACK" and m.fields.get("outcome") == "HOLD_READY" for m in msgs1):
    raise VerifierError("FAIL", "C022 replay TASK_COMMIT missing HOLD_READY")
  port.send(
    _g2t(
      "TASK_BIND",
      {
        "program_id": 1,
        "version": 1,
        "package_hash": b"\x11" * 32,
        "program_epoch": 7,
        "txn_id": 1,
        "ctx_slot": 0,
        "ctx_generation": 1,
        "desc_count": 0,
      },
    )
  )
  port.send(_g2t("TASK_COMMIT_FINAL", {**kf_a, "txn_id": 1, "ctx_slot": 0, "ctx_generation": 1}))
  port.step(2)
  msgs2 = list(iter(port.pop_inbound, None))
  if sum(1 for m in msgs2 if m.message_type == "ACK" and m.fields.get("outcome") == "ACCEPTED") != 2:
    raise VerifierError("FAIL", "C022 replay TASK_BIND/TASK_COMMIT_FINAL did not accept")

  rec_a = CuLastUseReceipt(
    schema_version=1,
    task_key=key_a,
    tile_id=0,
    ctx_slot=0,
    ctx_generation=1,
    program_epoch=7,
    frame_generation=1,
    phase_generation=1,
    ticket_key=1,
    release_seq=1,
    granted_pairs=2,
    released_pairs=2,
    released_terminal_credits=4,
    edge_ordinal=50,
  )
  port.set_last_use_hold_cycles(3)
  port.offer_matrix_last_use(rec_a)
  for cyc in (3, 4, 5):
    port.step(cyc)
    if port.pop_matrix_last_use() is not None:
      raise VerifierError("FAIL", f"C022 replay MATRIX_LAST_USE popped prematurely at cycle {cyc}")
  port.step(6)
  popped = port.pop_matrix_last_use()
  if popped != rec_a or port.pop_matrix_last_use() is not None:
    raise VerifierError("FAIL", f"C022 replay MATRIX_LAST_USE commit mismatch: {popped}")
  port.emit_retire_ready(key_a, drain_evidence_seq=1)
  port.step(7)
  if not any(m.message_type == "RETIRE_READY" for m in iter(port.pop_inbound, None)):
    raise VerifierError("FAIL", "C022 replay missing RETIRE_READY")
  port.send(
    _g2t("RETIRE", {**kf_a, "tile_id": 0, "ctx_slot": 0, "ctx_generation": 1, "arena_alloc_gen": 1})
  )
  port.step(8)
  comp = [m for m in iter(port.pop_inbound, None) if m.message_type == "TASK_COMPLETION"]
  if len(comp) != 1 or comp[0].fields.get("status") != "DONE":
    raise VerifierError("FAIL", f"C022 replay TASK_COMPLETION mismatch: {comp}")
  return {"verified": True, "backend_kind": "python", "hold_cycles_verified": 3, "retire_status": "DONE"}


def _replay_w1_admission_scenario(
  cfg_path: Path, *, task_a_pairs: int, task_b_pairs: int, hold_cycles: int, label: str
) -> dict[str, Any]:
  """Step a real in-memory `TileGroup` + `AdmissionCoordinator` + `PythonTileBackend` for W1 refusals."""
  from xdsl.dialects.builtin import ModuleOp

  from pipeline_validator.compiler import compile_program
  from pipeline_validator.config import HardwareConfig, SimConfig
  from pipeline_validator.cosim.admission import AdmissionState
  from pipeline_validator.cosim.cu_abi import CuSetupIdentity
  from pipeline_validator.cosim.cu_exec_projection import CuExecProjection
  from pipeline_validator.cosim.program_service import ProgramImage
  from pipeline_validator.cosim.python_backend import PythonTileBackend
  from pipeline_validator.cosim.tile_port import CuLastUseReceipt
  from pipeline_validator.dialects.elenor import (
    ContextResources,
    NestAwaitOp,
    NestContextOp,
    NestDispatchOp,
    NestReturnOp,
    NestTask,
    NestTaskRangeOp,
    TileProgramDefOp,
    TileResources,
    TileReturnOp,
    TileSignalOp,
  )
  from pipeline_validator.execution_ir import ExecTileGroupTask, launch_descriptors
  from pipeline_validator.package.binding_ir import H as _PKG_H
  from pipeline_validator.runtime.program_table import ResidencyStorage
  from pipeline_validator.tile import ComputeTile
  from pipeline_validator.tile_group import TileGroup

  target = yaml.safe_load(cfg_path.read_bytes())
  cap = _capacity_from_config(cfg_path)
  if task_a_pairs != task_b_pairs:
    raise VerifierError("FAIL", f"{label}: expected matching pair budgets for W1 admission replay")

  class _ExternalPythonPort(PythonTileBackend):
    """External `stub` TilePort wrapping `PythonTileBackend` for `TileGroup` W1 offline replay."""

    @property
    def backend_kind(self) -> Any:
      return "stub"

  tile = ComputeTile(0, HardwareConfig(), runtime_enabled=True, memory_enabled=True, context_count=2)
  port = _ExternalPythonPort(tile)
  hw = HardwareConfig().with_overrides(hbm_fixed_latency_cycles=10)
  sim = SimConfig(fidelity="runtime", context_count=2)
  group = TileGroup(
    hw,
    fidelity=sim.fidelity,
    context_count=sim.context_count,
    boundary_ports={0: port},
    backend_kind="stub",
  )

  t_res = TileResources((0, 1, 2), 0)
  program = TileProgramDefOp("w1_replay_prog", t_res, arg_types=[NestTask()], arg_names=["task"])
  program.body.block.add_ops([TileSignalOp("input_released", program.body.block.args[0]), TileReturnOp()])
  tasks = NestTaskRangeOp(0, 1)
  dispatches = [
    NestDispatchOp(
      "w1_replay_prog",
      tasks.result,
      [],
      [],
      [],
      f"grid{i}",
      f"input{i}",
      "",
      l1_mode=0,
      bindings=[],
      context_id=None,
      signal_policy={"input_released": "all_tasks"},
    )
    for i in range(2)
  ]
  ctx_res = ContextResources(0, (0, 1, 2), 2, 0, 2)
  context = NestContextOp(
    "w1_replay_ctx",
    ctx_res,
    [tasks, *dispatches, NestAwaitOp([d.grid_done for d in dispatches]), NestReturnOp()],
    placement=1,
  )
  mod = ModuleOp([program, context])
  compiled = compile_program(mod, hw, sim)
  init_cyc = 0
  while not group.profile_controller.initialized:
    group.profile_controller.step(init_cyc)
    init_cyc += 1
  group.begin_launch(compiled, {})
  entry = compiled.entry
  if not isinstance(entry, ExecTileGroupTask):
    raise VerifierError("FAIL", f"{label}: compiled replay entry is not ExecTileGroupTask")

  group.program_table.configure_storage(
    ResidencyStorage(capacity_bytes=8192, slot_bytes=2048, slot_count=4)
  )
  identities = {}
  for role_id, role in sorted(entry.role_bindings.items()):
    blob = hashlib.sha256(f"w1_replay_{role.tile_program.program_id}".encode()).digest()
    img = ProgramImage(
      program_id=role.tile_program.program_id,
      version=role.tile_program.version,
      package_hash=hashlib.sha256(b"w1_replay_pkg:" + blob).digest(),
      program_epoch=0,
      text=blob,
    )
    ident = group.program_table.register_image(img, slot=0)
    group.admission.register_launch(
      entry.binding_id, role_id=role_id, identity=ident, descriptors=tuple(launch_descriptors(role))
    )
    identities[role_id] = ident

  contract = json.loads((_PKG_H / "protocol/cu_exec_n1_candidate.json").read_bytes())
  words = [list(r) for r in contract["vectors"]["cu_fuse_matmul_relu"]]
  words[0][contract["table"]["header"].index("task_pairs")] = task_a_pairs
  table = b"".join(word.to_bytes(8, "little") for row in words for word in row)
  projs = []
  for ident in set(identities.values()):
    info = group.program_table.image_info(ident)
    setup = CuSetupIdentity(
      ident.program_id,
      ident.version,
      ident.package_hash,
      group.program_table.program_epoch(ident, 0),
      info.slot_address,
      info.text_base,
      info.text_bytes,
      info.text_sha256,
      info.text_base,
    )
    projs.append(CuExecProjection(setup, bytes.fromhex(target["capabilities_sha256"]), table))
  adm = group.admission
  adm.restrict_exec_programs(0, tuple(projs))
  group.load_task(entry)

  cycle = 0

  def _step_until(cond: Callable[[], bool], limit: int = 500) -> None:
    nonlocal cycle
    for _ in range(limit):
      if cond():
        return
      group.step(cycle)
      cycle += 1
    raise VerifierError("FAIL", f"{label}: W1 AdmissionCoordinator replay stalled at cycle {cycle}")

  # 1. Task A reaches ACCEPTED; Task B parks at PARENT_PREP / WAIT_CAPACITY with zero partial reservation.
  _step_until(
    lambda: (
      len(adm.tickets) == 2
      and any(t.accepted for t in adm.tickets.values())
      and any(
        t.state is AdmissionState.PARENT_PREP and t.wait_reason == "WAIT_CAPACITY"
        for t in adm.tickets.values()
      )
    )
  )
  ticket_a = next(t for t in adm.tickets.values() if t.accepted)
  ticket_b = next(t for t in adm.tickets.values() if t is not ticket_a)
  snap_before = adm.cu_budget_snapshot(0)
  if (
    snap_before is None
    or snap_before["used_pairs"] != task_a_pairs
    or snap_before["used_terminals"] != cap.charges(task_a_pairs)[0]
    or len(snap_before["holders"]) != 1
    or len(snap_before["waiters"]) != 1
  ):
    raise VerifierError("FAIL", f"{label}: partial reservation or wrong W1 budget snapshot: {snap_before}")

  # 2. Offer MATRIX_LAST_USE behind hold_cycles of Option A backpressure.
  if ticket_a.cu_budget is None or ticket_a.arena_alloc_gen is None:
    raise VerifierError("FAIL", f"{label}: accepted Task A missing cu_budget or arena_alloc_gen")
  rec_a = CuLastUseReceipt(
    schema_version=1,
    task_key=ticket_a.key,
    tile_id=0,
    ctx_slot=ticket_a.ctx_slot,
    ctx_generation=ticket_a.ctx_generation,
    program_epoch=ticket_a.cu_budget.program_epoch,
    frame_generation=ticket_a.arena_alloc_gen,
    phase_generation=1,
    ticket_key=ticket_a.txn_id,
    release_seq=1,
    granted_pairs=task_a_pairs,
    released_pairs=task_a_pairs,
    released_terminal_credits=2 * task_a_pairs,
    edge_ordinal=50,
  )
  port.set_last_use_hold_cycles(hold_cycles)
  port.offer_matrix_last_use(rec_a)
  for _ in range(hold_cycles):
    group.step(cycle)
    cycle += 1
    if ticket_a.last_use_locked or ticket_b.state is not AdmissionState.PARENT_PREP:
      raise VerifierError("FAIL", f"{label}: premature MATRIX_LAST_USE release or Task B admit during hold")

  # 3. After hold commits, Task A drops to 0 pairs / base terminals and Task B admits before A retires!
  _step_until(lambda: ticket_a.last_use_locked and ticket_b.accepted)
  if (
    not ticket_a.accepted
    or ticket_a.completed_cycle is not None
    or ticket_a.cu_budget is None
    or ticket_a.cu_budget.pairs != 0
    or ticket_a.cu_budget.terminal_records != cap.terminals_per_context
  ):
    raise VerifierError("FAIL", f"{label}: Task A post-last-use residual budget mismatch")

  # 4. Retire both cleanly; reserves == releases == 2, zero leaked credits.
  for tk in (ticket_a, ticket_b):
    port.emit_retire_ready(tk.key, drain_evidence_seq=1)
  _step_until(lambda: ticket_a.completed_cycle is not None and ticket_b.completed_cycle is not None)
  snap_end = adm.cu_budget_snapshot(0)
  if (
    snap_end is None
    or snap_end["used_pairs"] != 0
    or snap_end["used_terminals"] != 0
    or snap_end["reserves"] != 2
    or snap_end["releases"] != 2
  ):
    raise VerifierError("FAIL", f"{label}: W1 credit conservation mismatch at retirement: {snap_end}")

  return {
    "replayed": True,
    "pair_capacity": cap.pair_capacity,
    "fits_before_release": False,
    "fits_after_release": True,
    "hold_cycles_verified": hold_cycles,
  }


def _replay_w1_refusal(
  root: Path, w: Mapping[str, Any], label: str, contract: Mapping[str, Any] | None = None
) -> dict[str, Any]:
  """Pure-Python offline replay of W1 admission quota/deadlock/hold refusals with pinned N/quota."""
  from hardware.coral_nexus.verification.checkers.cu_v4_refusal_check import (
    REQUIRED_REFUSAL_CONTRACTS,
    RefusalCheckError,
    validate_w1_refusal_params,
  )
  from pipeline_validator.cosim.cu_budget import ProgramIdentity

  kind = str(w.get("python_replay_kind", ""))
  eff_contract = contract
  if eff_contract is None and isinstance(w.get("id"), str):
    eff_contract = REQUIRED_REFUSAL_CONTRACTS["at02a_v4_quota_and_deadlock_controls"].get(str(w["id"]))
  try:
    cfg_p, _target_doc, params = validate_w1_refusal_params(root, w, label, eff_contract)
  except RefusalCheckError as exc:
    raise VerifierError(exc.verdict, str(exc)) from exc

  cap = _capacity_from_config(cfg_p)
  if isinstance(eff_contract, Mapping) and "exact_instances" in eff_contract:
    if cap.pair_capacity != int(eff_contract["exact_instances"]):
      raise VerifierError(
        "FAIL",
        f"{label}: capacity pair_capacity={cap.pair_capacity} != pinned {eff_contract['exact_instances']}",
      )
  ident_a = ProgramIdentity(program_id=101, version=1, package_hash=b"\x11" * 32)

  if kind == "w1_budget_limit":
    req_pairs = params["requested_pairs"]
    exp_limit = params["expected_limit"]
    if cap.task_limit != exp_limit:
      raise VerifierError("FAIL", f"{label}: CuCapacity.task_limit={cap.task_limit} != pinned {exp_limit}")
    try:
      cap.budget(ident_a, 1, exp_limit)
    except ValueError as exc:
      raise VerifierError(
        "FAIL", f"{label}: CuCapacity.budget unexpectedly rejected valid boundary pairs={exp_limit}: {exc}"
      ) from exc
    try:
      cap.budget(ident_a, 1, req_pairs)
    except ValueError as exc:
      if not str(exc).startswith(str(w["reason_code"])):
        raise VerifierError("FAIL", f"{label}: unexpected budget error {exc}") from exc
    else:
      raise VerifierError("FAIL", f"{label}: CuCapacity.budget unexpectedly accepted pairs={req_pairs}")
    return {
      "replayed": True,
      "pair_capacity": cap.pair_capacity,
      "task_limit": cap.task_limit,
      "rejected_pairs": req_pairs,
    }

  if kind == "w1_no_partial_reservation":
    pa = params["task_a_pairs"]
    pb = params["task_b_pairs"]
    if pa + pb <= cap.pair_capacity:
      raise VerifierError(
        "FAIL", f"{label}: non-contentious pair sum {pa}+{pb} <= pair_capacity {cap.pair_capacity}"
      )
    return _replay_w1_admission_scenario(
      cfg_p, task_a_pairs=pa, task_b_pairs=pb, hold_cycles=0, label=label
    )

  if kind == "w1_wait_for_future_release":
    pa = params["task_a_pairs"]
    pb = params["task_b_pairs"]
    hold = params["hold_cycles"]
    if pa + pb <= cap.pair_capacity:
      raise VerifierError(
        "FAIL", f"{label}: non-contentious pair sum {pa}+{pb} <= pair_capacity {cap.pair_capacity}"
      )
    c022 = _replay_c022_pure_python_equivalence()
    res = _replay_w1_admission_scenario(
      cfg_p, task_a_pairs=pa, task_b_pairs=pb, hold_cycles=hold, label=label
    )
    verified_hold = min(int(c022["hold_cycles_verified"]), int(res["hold_cycles_verified"]))
    if verified_hold != hold:
      raise VerifierError("FAIL", f"{label}: hold_cycles_verified={verified_hold} != pinned {hold}")
    return {
      "replayed": True,
      "pair_capacity": cap.pair_capacity,
      "premature_fit": False,
      "post_commit_fit": True,
      "hold_cycles_verified": verified_hold,
    }

  raise VerifierError("FAIL", f"{label}: unsupported w1 replay kind {kind!r}")


def _pair_falu_uops_for_owner(
  cap_dir: Path, *, instances: int, ctx_slot: int, require_nonzero_mask: bool = True
) -> list[dict[str, Any]]:
  """Strict 1-to-1 pairing of `rvv_falu_uop.jsonl` issue/return records for a given owner context."""
  _ = instances
  passive = cap_dir / "passive"
  win = _read_json_strict(passive / "window.json")
  status_map = win.get("status")
  if isinstance(status_map, Mapping) and "0" in status_map:
    last_edge = int(status_map["0"]["posedge_count"])
  elif "last_edge" in win:
    last_edge = int(win["last_edge"])
  else:
    raise VerifierError("INCOMPLETE", f"missing posedge_count/last_edge in {passive / 'window.json'}")
  try:
    _hdr, uop_rows = _read_falu_uop_stream(
      passive / "probe/rvv_falu_uop.jsonl", expected_rs_lanes=2, expected_last_edge=last_edge
    )
  except CaptureError as exc:
    raise VerifierError(exc.verdict, str(exc)) from exc
  open_uops: dict[tuple[int, int, int, int, int, int], dict[str, Any]] = {}
  paired: list[dict[str, Any]] = []
  for row in uop_rows:
    if int(row["ctx_slot"]) != ctx_slot:
      continue
    ev = str(row["event"])
    key = (
      int(row["ctx_slot"]),
      int(row["ctx_generation"]),
      int(row["op_seq"]),
      int(row["rob_entry"]),
      int(row["uop_idx"]),
      int(row["uop_type"]),
    )
    edge = int(row["edge"])
    abm = int(row["active_byte_mask"])
    if ev == "issue":
      if key in open_uops:
        raise VerifierError("FAIL", f"{cap_dir}: duplicate FALU uop issue for key {key}")
      open_uops[key] = {"issue_edge": edge, "active_byte_mask": abm, "unit": int(row["unit"])}
    elif ev == "return":
      iss = open_uops.pop(key, None)
      if iss is None:
        raise VerifierError("FAIL", f"{cap_dir}: orphan FALU uop return for key {key}")
      if edge < int(iss["issue_edge"]):
        raise VerifierError(
          "FAIL", f"{cap_dir}: FALU uop return ({edge}) before issue ({iss['issue_edge']})"
        )
      if abm != int(iss["active_byte_mask"]):
        raise VerifierError("FAIL", f"{cap_dir}: FALU uop active_byte_mask mismatch on {key}")
      if require_nonzero_mask and abm == 0:
        continue
      paired.append(
        {
          "key": key,
          "uop_type": key[5],
          "issue_edge": int(iss["issue_edge"]),
          "return_edge": edge,
          "active_byte_mask": abm,
        }
      )
  if open_uops:
    raise VerifierError("FAIL", f"{cap_dir}: unreturned FALU uops for ctx{ctx_slot}: {len(open_uops)}")
  return paired


def _check_last_use_raw(
  root: Path,
  row_spec: Mapping[str, Any],
  arch_spec: Mapping[str, Any],
  seen_inodes: dict[tuple[int, int], Path],
  seen_nonces: dict[str, Path],
  forbidden_nonces: set[str],
) -> dict[str, Any]:
  """Re-verify P2-01 N=3 peer wake (real RVV tail + matched whole-Task control + W1 quota), C022 & Ex5."""
  try:
    p201_contract = resolve_arch_row_contract("repair_p2_01_last_use_w1_reclaim", arch_spec)
  except R07R08CheckError as exc:
    raise VerifierError(exc.verdict, str(exc)) from exc
  base = root / str(row_spec["raw_relpath"])
  if not base.is_dir():
    raise VerifierError("INCOMPLETE", f"missing last_use raw directory: {base}")
  meta = _read_json_strict(base / "case_index.json")

  wake_dir = base / "n3_peer_wake"
  _check_capture_dir_hygiene(
    wake_dir,
    expected_outputs=("ctx0_Y", "ctx1_Y"),
    seen_inodes=seen_inodes,
    seen_nonces=seen_nonces,
    forbidden_nonces=forbidden_nonces,
  )
  check_normal_vs_passive_non_interference(wake_dir / "normal", wake_dir / "passive")
  scen_p = base / str(meta.get("scenario_relpath", "n3_peer_wake_scenario.yaml"))
  scen_doc = yaml.load(scen_p.read_bytes(), Loader=_StrictHwYamlLoader)
  launch_w = _prepare_launch_from_root(
    scen_doc, scen_p, root, root / "configs/cu_c2_n3.yaml", root / "builds_sync/v4_n3/libcn_cosim.so"
  )
  if p201_contract is not None:
    try:
      w_pin = p201_contract["controls"]["n3_peer_wake"]
      verify_v4_launch_against_pins(
        launch_w,
        root=root,
        prog_pin=w_pin["program"],
        input_pin=w_pin["input_sha256"],
        label="P2-01/n3_peer_wake",
      )
    except RowContractError as exc:
      raise VerifierError(exc.verdict, str(exc)) from exc
  oracle_kind = str(meta.get("oracle_kind", "end_scope_2chain"))
  if oracle_kind == "ex4_matmul_relu":
    exp_w = _eval_arch_oracle_spec(
      {
        "kind": "formal_example",
        "example": "cu_n4_matmul_relu",
        "input_spec_id": str(meta.get("input_spec_id", "default_v4_25")),
        "pins": [0, 1],
      },
      launch_w.inputs,
      base,
    )
  else:
    exp_w = _eval_arch_oracle_spec({"kind": "end_scope_2chain", "pins": [0, 1]}, launch_w.inputs, base)
  rep_w = regrade_v4_pair(launch_w, wake_dir, oracle=_const_oracle(exp_w), verify_published=True)
  w1_rows = _load_w1_rows(wake_dir, rep_w)
  quota_wake = check_v4_last_use_quota(w1_rows, instances=3, require_early_overlap=True)
  if int(quota_wake.get("instances", 0)) != 3 or not quota_wake.get("early_overlap_pairs"):
    raise VerifierError("FAIL", f"last_use n3_peer_wake failed: {quota_wake}")

  # R10: Require real active result-dependent RVV tail overlap (vfmax.vv) + matched whole-Task control.
  rvv_tail_witness: dict[str, Any] = {"required": oracle_kind == "ex4_matmul_relu"}
  whole_task_res: dict[str, Any] | None = None
  if oracle_kind == "ex4_matmul_relu" or meta.get("require_real_rvv_tail") is True:
    if not (wake_dir / "passive/probe/rvv_falu_uop.jsonl").is_file():
      raise VerifierError("INCOMPLETE", "R10 n3_peer_wake missing passive/probe/rvv_falu_uop.jsonl")
    lu_by_own = quota_wake.get("dut_lu_commit_by_owner") or {}
    ph_by_own = quota_wake.get("dut_phase_open_by_owner") or {}
    ow_by_tkey = quota_wake.get("owner_by_tkey") or {}
    a_tkey, b_tkey = quota_wake["early_overlap_pairs"][0]
    rel_key = str(ow_by_tkey.get(str(a_tkey), ""))
    woke_key = str(ow_by_tkey.get(str(b_tkey), ""))
    if not rel_key.startswith("ctx") or not woke_key.startswith("ctx"):
      raise VerifierError(
        "FAIL",
        f"R10 n3_peer_wake could not resolve owner keys for overlap pair "
        f"({a_tkey}, {b_tkey}): {ow_by_tkey}",
      )
    rel_ctx = int(rel_key.split("_")[0].removeprefix("ctx"))
    a_lu_edge = lu_by_own.get(rel_key)
    b_ph_edges = ph_by_own.get(woke_key) or []
    if a_lu_edge is None or not b_ph_edges:
      raise VerifierError(
        "FAIL",
        f"R10 n3_peer_wake missing DUT last-use ({rel_key}={a_lu_edge}) "
        f"or peer phase open ({woke_key}={b_ph_edges})",
      )
    b_phase_open = min(int(e) for e in b_ph_edges)
    a_falu_uops = _pair_falu_uops_for_owner(
      wake_dir, instances=3, ctx_slot=rel_ctx, require_nonzero_mask=True
    )
    if not a_falu_uops:
      raise VerifierError("FAIL", f"R10 n3_peer_wake: zero active paired FALU uops for {rel_key}")
    post_lu_uops = [u for u in a_falu_uops if int(u["return_edge"]) > int(a_lu_edge)]
    post_peer_open_uops = [u for u in post_lu_uops if int(u["return_edge"]) > b_phase_open]
    a_last_falu_ret = max(int(u["return_edge"]) for u in a_falu_uops)
    if not (int(a_lu_edge) < b_phase_open < a_last_falu_ret) or not post_peer_open_uops:
      raise VerifierError(
        "FAIL",
        f"R10 n3_peer_wake lacks active RVV tail overlap after peer phase open: "
        f"a_lu={a_lu_edge}, b_phase_open={b_phase_open}, a_last_falu_ret={a_last_falu_ret}, "
        f"post_peer_uops={len(post_peer_open_uops)}",
      )
    rvv_tail_witness = {
      "required": True,
      "releasing_owner": rel_key,
      "woken_owner": woke_key,
      "a_lu_commit_edge": int(a_lu_edge),
      "b_phase_open_edge": b_phase_open,
      "a_last_falu_return_edge": a_last_falu_ret,
      "paired_active_falu_uops": len(a_falu_uops),
      "uops_active_after_b_phase_open": len(post_peer_open_uops),
    }

    # Matched whole-Task control (`n3_whole_task`) must block B until A finishes!
    wt_dir = base / "n3_whole_task"
    if not wt_dir.is_dir():
      raise VerifierError("INCOMPLETE", f"R10 missing matched whole-Task control dir: {wt_dir}")
    _check_capture_dir_hygiene(
      wt_dir,
      expected_outputs=("ctx0_Y", "ctx1_Y"),
      seen_inodes=seen_inodes,
      seen_nonces=seen_nonces,
      forbidden_nonces=forbidden_nonces,
    )
    check_normal_vs_passive_non_interference(wt_dir / "normal", wt_dir / "passive")
    wt_scen_p = base / str(meta.get("whole_task_scenario_relpath", "n3_whole_task_scenario.yaml"))
    wt_scen_doc = yaml.load(wt_scen_p.read_bytes(), Loader=_StrictHwYamlLoader)
    launch_wt = _prepare_launch_from_root(
      wt_scen_doc,
      wt_scen_p,
      root,
      root / "configs/cu_c2_n3.yaml",
      root / "builds_sync/v4_n3/libcn_cosim.so",
    )
    if p201_contract is not None:
      try:
        wt_pin = p201_contract["controls"]["n3_whole_task"]
        verify_v4_launch_against_pins(
          launch_wt,
          root=root,
          prog_pin=wt_pin["program"],
          input_pin=wt_pin["input_sha256"],
          label="P2-01/n3_whole_task",
        )
      except RowContractError as exc:
        raise VerifierError(exc.verdict, str(exc)) from exc
    rep_wt = regrade_v4_pair(launch_wt, wt_dir, oracle=_const_oracle(exp_w), verify_published=True)
    wt_w1 = _load_w1_rows(wt_dir, rep_wt)
    quota_wt = check_v4_last_use_quota(wt_w1, instances=3, require_early_overlap=False)
    if quota_wt.get("early_overlap_pairs"):
      raise VerifierError(
        "FAIL",
        f"R10 n3_whole_task control unexpectedly showed early overlap: {quota_wt['early_overlap_pairs']}",
      )
    if quota_wt.get("dut_lu_commit_by_owner"):
      raise VerifierError(
        "FAIL",
        "R10 n3_whole_task control unexpectedly emitted MATRIX_LAST_USE: "
        f"{quota_wt['dut_lu_commit_by_owner']}",
      )
    whole_task_res = {
      "verdict": "PASS",
      "posedge_count": int(rep_wt["posedge_count"]),
      "early_overlap_pairs": 0,
      "lu_commits": 0,
    }

  # Pure-Python 3-cycle Option A hold probe (distinct from full C022 4-scenario equivalence gate!)
  c022_res = _replay_c022_pure_python_equivalence()

  # Ex5 two-phase mid-phase no-release check on live formal Ex5 dual capture (strictly unconditional!)
  ex5_dual_dir = root / "runs/cu_n4_matmul_add_matmul/dual"
  ex5_w1_path = ex5_dual_dir / "passive/probe/w1_budget.jsonl"
  if not ex5_w1_path.is_file():
    raise VerifierError("INCOMPLETE", f"Ex5 dual missing required w1_budget.jsonl: {ex5_w1_path}")
  ex5_w1 = _iter_probe_checked(ex5_dual_dir, "w1_budget", instances=4)
  ex5_quota = check_v4_last_use_quota(ex5_w1, instances=4, require_early_overlap=False)
  for ctx_i in (0, 1):
    ph_opens = [
      int(r["edge"])
      for r in ex5_w1
      if r.get("event_kind") == "tile_phase_open"
      and isinstance(r.get("owner"), Mapping)
      and int(r["owner"]["ctx_slot"]) == ctx_i
    ]
    lu_commits = [
      int(r["edge"])
      for r in ex5_w1
      if r.get("event_kind") == "tile_matrix_last_use_commit"
      and isinstance(r.get("owner"), Mapping)
      and int(r["owner"]["ctx_slot"]) == ctx_i
    ]
    if len(ph_opens) < 2:
      raise VerifierError("FAIL", f"Ex5 dual ctx{ctx_i}: expected >=2 phase opens, got {ph_opens}")
    if len(lu_commits) < 1:
      raise VerifierError("FAIL", f"Ex5 dual ctx{ctx_i}: expected >=1 post-Stage-2 LAST_USE commit, got 0")
    if any(lu < ph_opens[1] for lu in lu_commits):
      raise VerifierError(
        "FAIL",
        f"Ex5 dual ctx{ctx_i}: illegal mid-phase LAST_USE ({lu_commits}) before phase 1 ({ph_opens})",
      )
  ex5_no_release = {"checked": True, "verdict": "PASS", "ex5_quota_ok": bool(ex5_quota)}

  out_lu: dict[str, Any] = {
    "verdict": "PASS",
    "n3_peer_wake": quota_wake,
    "n3_posedge_count": int(rep_w["posedge_count"]),
    "rvv_tail_witness": rvv_tail_witness,
    "python_3cycle_hold_probe": c022_res,
    "c022_equivalence": c022_res,
    "ex5_mid_phase_no_release": ex5_no_release,
  }
  if whole_task_res is not None:
    out_lu["n3_whole_task_control"] = whole_task_res
  return out_lu


def _replay_wait_before_producer_audit() -> None:
  """Offline replay verifying `audit_cu_progress` rejects WAIT before its autonomous producer."""
  import struct

  from pipeline_validator.package.binding_ir import H as _PKG_H, PackageError
  from pipeline_validator.package.cu_progress import audit_cu_progress

  csr_map = {
    **{
      r["name"]: r["address"]
      for r in json.loads((_PKG_H / "protocol/generated/cn_layout.json").read_bytes())["csr"]
    },
    **{
      k: int(v, 16)
      for k, v in json.loads((_PKG_H / "protocol/cu_carriers_known_vectors_v1.json").read_bytes())[
        "expected_addresses"
      ].items()
    },
  }

  def _csr(name: str, arg: int) -> int:
    return csr_map["nexus." + name] << 20 | arg << 15 | 5 << 12 | 0x73

  policy = {
    "frame_bytes": 4,
    "bindings": [
      {"name": "x", "access": "r", "byte_length": 2},
      {"name": "y", "access": "w", "byte_length": 2},
    ],
    "actions": [
      {
        "kind": "move",
        "event": 0,
        "carrier": "static_index",
        "direction": "l2_to_frame",
        "binding": 0,
        "frame_offset": 0,
        "l2_offset": 0,
        "byte_length": 2,
      },
      {
        "kind": "move",
        "event": 1,
        "carrier": "static_index",
        "direction": "frame_to_l2",
        "binding": 1,
        "frame_offset": 2,
        "l2_offset": 0,
        "byte_length": 2,
      },
    ],
    "events": [{"after": []}, {"after": [0]}],
  }
  env = {
    "reserved_bytes": 4,
    "regions": [
      {"name": "x", "kind": "input", "offset": 0, "size_bytes": 2},
      {"name": "y", "kind": "output", "offset": 2, "size_bytes": 2},
    ],
  }
  # Place event.wait(0) BEFORE cu.action.submit(0) -> must fail with CU_WAIT_BEFORE_PRODUCER.
  bad_words = [
    _csr("event.wait", 0),
    _csr("cu.action.submit", 0),
    0x00055283,
    0x00551123,
    _csr("phase.signal", 0),
    _csr("cu.action.submit", 1),
    _csr("event.wait", 1),
    _csr("phase.signal", 1),
    _csr("task.ret", 0),
  ]
  try:
    audit_cu_progress(
      struct.pack("<" + "I" * len(bad_words), *bad_words), entry_offset=0, policy=policy, frame_envelope=env
    )
  except PackageError as exc:
    if exc.code != "CU_WAIT_BEFORE_PRODUCER":
      raise VerifierError("FAIL", f"AT-02a wait-before-producer replay got unexpected {exc.code}") from exc
  else:
    raise VerifierError("FAIL", "AT-02a wait-before-producer replay unexpectedly succeeded")


def _check_at02a_raw(
  root: Path,
  row_spec: Mapping[str, Any],
  arch_spec: Mapping[str, Any],
  seen_inodes: dict[tuple[int, int], Path],
  seen_nonces: dict[str, Path],
  forbidden_nonces: set[str],
) -> dict[str, Any]:
  """AT-02a: verify ALL 5 offline-replayed quota/deadlock refusals + positive N=3 wait-resumption."""
  ref_res = _check_refusal_evidence(root, row_spec, arch_spec, seen_inodes, seen_nonces, forbidden_nonces)
  if int(ref_res["refusal_count"]) < 5:
    raise VerifierError("FAIL", f"AT-02a requires 5 refusal controls, got {ref_res['refusal_count']}")
  if not all(v.get("python_replayed") is True for v in ref_res["refusals"].values()):
    raise VerifierError("FAIL", f"AT-02a has non-replayed refusal stub: {ref_res['refusals']}")
  _replay_wait_before_producer_audit()
  lu_res = _check_last_use_raw(
    root,
    {
      "id": "repair_p2_01_last_use_w1_reclaim",
      "raw_relpath": "architecture/repair_p2_01_last_use_w1_reclaim",
    },
    arch_spec,
    seen_inodes,
    seen_nonces,
    forbidden_nonces,
  )
  return {
    "verdict": "PASS",
    "refusal_count": ref_res["refusal_count"],
    "refusals": ref_res["refusals"],
    "positive_wait_resumption": {
      "n3_early_overlap_pairs": len(lu_res["n3_peer_wake"]["early_overlap_pairs"]),
      "ex5_mid_phase_no_release": lu_res["ex5_mid_phase_no_release"],
    },
  }


def _check_at06_rvv_raw(
  root: Path,
  row_spec: Mapping[str, Any],
  arch_spec: Mapping[str, Any],
  seen_inodes: dict[tuple[int, int], Path],
  seen_nonces: dict[str, Path],
  forbidden_nonces: set[str],
) -> dict[str, Any]:
  """Re-verify ALL 5 AT-06 positive clauses + ALL 4 AT-06 negative controls on v4 (cu_c2_n2 & cu_c2_n4)."""
  from hardware.coral_nexus.verification.oracle.cu_v4_example_inputs import (
    evaluate_at06a_tail_diffcfg_oracle,
    evaluate_at06b_same_owner_overlap_oracle,
  )

  try:
    at06_contract = resolve_arch_row_contract("at06_v4_original_rvv_functional_and_overlap", arch_spec)
  except R07R08CheckError as exc:
    raise VerifierError(exc.verdict, str(exc)) from exc

  base = root / str(row_spec["raw_relpath"])
  if not base.is_dir():
    raise VerifierError("INCOMPLETE", f"missing AT-06 raw directory: {base}")
  meta = _read_json_strict(base / "case_index.json")
  if meta.get("d_variant_scope") != "suspended_original_rvv_only":
    raise VerifierError("input_error", "AT-06 must declare d_variant_scope=suspended_original_rvv_only")

  out: dict[str, Any] = {"verdict": "PASS", "d_variant_scope": "suspended_original_rvv_only", "targets": {}}
  for n in (2, 4):
    tkey = f"cu_c2_n{n}"
    cfg_p = root / f"configs/cu_c2_n{n}.yaml"
    lib_p = root / f"builds_sync/v4_n{n}/libcn_cosim.so"
    # --- AT-06a: Pure-RVV dual-context + vl=5<VLMAX tail sNaN + differing e16,m2,vl=4 + dual mem ---
    dir_a = base / f"n{n}_at06a_tail_diffcfg"
    _check_capture_dir_hygiene(
      dir_a,
      expected_outputs=("ctx0_Y", "ctx1_Y"),
      seen_inodes=seen_inodes,
      seen_nonces=seen_nonces,
      forbidden_nonces=forbidden_nonces,
    )
    scen_a_p = dir_a.parent / f"n{n}_at06a_scenario.yaml"
    scen_a = yaml.load(scen_a_p.read_bytes(), Loader=_StrictHwYamlLoader)
    launch_a = _prepare_launch_from_root(scen_a, scen_a_p, root, cfg_p, lib_p)
    if at06_contract is not None:
      try:
        cap_pin = at06_contract["captures"][f"n{n}_at06a_tail_diffcfg"]
        verify_v4_launch_against_pins(
          launch_a,
          root=root,
          prog_pin=cap_pin["program"],
          input_pin=cap_pin["input_sha256"],
          label=f"AT-06/n{n}_at06a_tail_diffcfg",
        )
      except RowContractError as exc:
        raise VerifierError(exc.verdict, str(exc)) from exc
    else:
      try:
        for sk in ("A", "B"):
          verify_v4_release_ab_seals(
            launch_a.plan.release_paths[sk], root_resolved=root.resolve(), label=f"AT-06a/{tkey}[rel_{sk}]"
          )
      except RowContractError as exc:
        raise VerifierError(exc.verdict, str(exc)) from exc
    in_a = {
      0: {"X": launch_a.inputs["X"]},
      1: {"X": launch_a.inputs["ctx1_X"], "B": launch_a.inputs["ctx1_B"]},
    }
    exp_a = evaluate_at06a_tail_diffcfg_oracle(in_a)
    rep_a = regrade_v4_pair(launch_a, dir_a, oracle=_const_oracle(exp_a), verify_published=True)
    if (
      int(rep_a["streaming_edges"].get("compute_events", 0)) != 0
      or int(rep_a["streaming_edges"].get("l_events", 0)) != 0
      or int(rep_a["streaming_edges"].get("d_events", 0)) != 0
    ):
      raise VerifierError("FAIL", f"AT-06a {tkey}: forbidden matrix activity on pure-RVV run")
    probe_dir_a = dir_a / "passive/probe"
    req_a_p = probe_dir_a / "probe_request.json"
    if not req_a_p.is_file():
      req_a_p = probe_dir_a / "request.json"
    req_a = _read_json_strict(req_a_p)
    vec_ctxs_seen: set[int] = set()
    for w4row in iter_v4_probe_stream(
      probe_dir_a / "w4_payload.jsonl",
      stream="w4_payload",
      request_bounds=req_a["streams"]["w4_payload"],
      run=str(rep_a["probe_bundle"]["run"]),
      instances=n,
      last_edge=int(rep_a["probe_bundle"]["last_edge"]),
    ):
      ow = w4row.get("owner")
      if isinstance(ow, Mapping) and str(w4row.get("path_kind", "")).startswith("vec_"):
        vec_ctxs_seen.add(int(ow["ctx_slot"]))
    if vec_ctxs_seen != {0, 1}:
      raise VerifierError(
        "FAIL", f"AT-06a {tkey}: missing dual-side RVV memory access in w4_payload: {vec_ctxs_seen}"
      )

    # --- AT-06b: Same-owner RVV + independent matrix real overlap (strict active_byte_mask > 0!) ---
    dir_b = base / f"n{n}_at06b_same_owner_overlap"
    _check_capture_dir_hygiene(
      dir_b,
      expected_outputs=("ctx0_Y", "ctx1_Y"),
      seen_inodes=seen_inodes,
      seen_nonces=seen_nonces,
      forbidden_nonces=forbidden_nonces,
    )
    scen_b_p = dir_b.parent / f"n{n}_at06b_scenario.yaml"
    scen_b = yaml.load(scen_b_p.read_bytes(), Loader=_StrictHwYamlLoader)
    launch_b = _prepare_launch_from_root(scen_b, scen_b_p, root, cfg_p, lib_p)
    if at06_contract is not None:
      try:
        cap_pin_b = at06_contract["captures"][f"n{n}_at06b_same_owner_overlap"]
        verify_v4_launch_against_pins(
          launch_b,
          root=root,
          prog_pin=cap_pin_b["program"],
          input_pin=cap_pin_b["input_sha256"],
          label=f"AT-06/n{n}_at06b_same_owner_overlap",
        )
      except RowContractError as exc:
        raise VerifierError(exc.verdict, str(exc)) from exc
    in_b = {
      0: {"A": launch_b.inputs["A"], "B": launch_b.inputs["B"]},
      1: {"A": launch_b.inputs["ctx1_A"], "B": launch_b.inputs["ctx1_B"]},
    }
    exp_b = evaluate_at06b_same_owner_overlap_oracle(in_b)
    rep_b = regrade_v4_pair(launch_b, dir_b, oracle=_const_oracle(exp_b), verify_published=True)
    flags_b = {int(f["ctx_slot"]): int(f["rvv"]) for f in rep_b["flags"]}
    ov_b = check_at06_rvv_matrix_overlap(
      dir_b / "passive/probe",
      expected_owner_ctx=0,
      flags_by_ctx=flags_b,
      expected_flags_by_ctx={0: exp_b[0].rvv_flags, 1: exp_b[1].rvv_flags},
      expect_overlap=True,
    )
    if int(ov_b["same_owner_overlap_count"]) <= 0:
      raise VerifierError("FAIL", f"AT-06b {tkey}: zero same-owner RVV/matrix overlaps")
    out["targets"][tkey] = {
      "at06a_dual_vec_ctxs": sorted(vec_ctxs_seen),
      "at06a_flags": {int(f["ctx_slot"]): [int(f["vme"]), int(f["rvv"])] for f in rep_a["flags"]},
      "at06b_same_owner_overlaps": int(ov_b["same_owner_overlap_count"]),
    }

  # --- AT-06c: Live cross-context fake overlap negative control ({ctx0: long RVV, ctx1: matmul} on N=4) ---
  from hardware.coral_nexus.verification.oracle.cu_v4_oracle import (
    OracleLedger,
    bf16_pack,
    bf16_unpack,
    eval_rvv_square_bf16,
    make_expected,
  )

  xctx_dir = base / "n4_at06c_cross_ctx_fake_overlap"
  _check_capture_dir_hygiene(
    xctx_dir,
    expected_outputs=("ctx0_Y", "ctx1_Y"),
    seen_inodes=seen_inodes,
    seen_nonces=seen_nonces,
    forbidden_nonces=forbidden_nonces,
  )
  scen_c_p = base / "n4_at06c_scenario.yaml"
  scen_c = yaml.load(scen_c_p.read_bytes(), Loader=_StrictHwYamlLoader)
  launch_c = _prepare_launch_from_root(
    scen_c, scen_c_p, root, root / "configs/cu_c2_n4.yaml", root / "builds_sync/v4_n4/libcn_cosim.so"
  )
  if at06_contract is not None:
    try:
      cap_pin_c = at06_contract["captures"]["n4_at06c_cross_ctx_fake_overlap"]
      verify_v4_launch_against_pins(
        launch_c,
        root=root,
        prog_pin=cap_pin_c["program"],
        input_pin=cap_pin_c["input_sha256"],
        label="AT-06/n4_at06c_cross_ctx_fake_overlap",
      )
    except RowContractError as exc:
      raise VerifierError(exc.verdict, str(exc)) from exc
  else:
    try:
      for sk in ("A", "B"):
        verify_v4_release_ab_seals(
          launch_c.plan.release_paths[sk], root_resolved=root.resolve(), label=f"AT-06c[rel_{sk}]"
        )
    except RowContractError as exc:
      raise VerifierError(exc.verdict, str(exc)) from exc
  led_c0 = OracleLedger()
  y_c0 = bf16_pack(eval_rvv_square_bf16(bf16_unpack(launch_c.inputs["X"]), led_c0))
  mm_bundle = build_example_inputs("cu_n4_matmul", "default_v4_25")
  mm_ora = evaluate_example_oracle("cu_n4_matmul", {1: mm_bundle.logical_by_ctx[1]})
  exp_c = {0: make_expected({"Y": y_c0}, led_c0), 1: mm_ora.expected_by_ctx[1]}
  regrade_v4_pair(launch_c, xctx_dir, oracle=_const_oracle(exp_c), verify_published=True)
  xctx_ov = check_at06_rvv_matrix_overlap(
    xctx_dir / "passive/probe", expected_owner_ctx=0, expect_overlap=False
  )
  if int(xctx_ov["same_owner_overlap_count"]) != 0:
    raise VerifierError("FAIL", "AT-06c cross-context fake overlap unexpectedly counted same-owner overlap")
  if int(xctx_ov["cross_owner_overlap_count"]) <= 0:
    raise VerifierError(
      "FAIL", "AT-06c cross-context fake overlap control is vacuous: cross_owner_overlap_count == 0"
    )
  out["at06c_cross_ctx_rejected"] = True
  out["at06c_cross_owner_overlaps_observed"] = int(xctx_ov["cross_owner_overlap_count"])
  return out


_REQUIRED_REFUSAL_CONTRACTS: dict[str, dict[str, dict[str, Any]]] = dict(
  importlib.import_module(
    "hardware.coral_nexus.verification.checkers.cu_v4_refusal_check"
  ).REQUIRED_REFUSAL_CONTRACTS
)


def _check_zero_side_effects_strict(
  zse: Any, label: str, contract: Mapping[str, Any] | None = None
) -> None:
  """Fail closed on missing required side-effect counters, non-zero counts, or False sentinels (R06)."""
  from hardware.coral_nexus.verification.checkers.cu_v4_refusal_check import (
    RefusalCheckError,
    check_zero_side_effects_strict,
  )

  try:
    check_zero_side_effects_strict(zse, label, contract=contract)
  except RefusalCheckError as exc:
    raise VerifierError(exc.verdict, str(exc)) from exc


def _verify_live_rtl_refusal_artifact(
  base: Path,
  w: Mapping[str, Any],
  kind: str,
  label: str,
  seen_inodes: dict[tuple[int, int], Path],
  *,
  contract: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
  """Independently re-verify raw probe streams, inputs, controls & oracles for live RTL refusals (R06)."""
  from hardware.coral_nexus.verification.checkers.cu_v4_refusal_check import (
    RefusalCheckError,
    verify_live_rtl_refusal_artifact,
  )

  try:
    return verify_live_rtl_refusal_artifact(base, w, kind, label, seen_inodes, contract=contract)
  except RefusalCheckError as exc:
    raise VerifierError(exc.verdict, str(exc)) from exc


def _check_refusal_evidence(
  root: Path,
  row_spec: Mapping[str, Any],
  arch_spec: Mapping[str, Any],
  seen_inodes: dict[tuple[int, int], Path],
  seen_nonces: dict[str, Path],
  forbidden_nonces: set[str],
) -> dict[str, Any]:
  """Verify Plan §9.3 L489 structured refusal/negative witnesses with strict R06 + external pin checks."""
  from hardware.coral_nexus.verification.checkers.cu_v4_refusal_check import (
    RefusalCheckError,
    verify_refusal_directory,
  )

  _ = (seen_nonces, forbidden_nonces)
  row_id = str(row_spec.get("id", ""))
  ext_ref_contract: dict[str, Any] | None = None
  if row_id in ("repair_p1_02_general_value_dag_and_widen", "at02a_v4_quota_and_deadlock_controls"):
    try:
      ext_ref_contract = resolve_arch_row_contract(row_id, arch_spec)
    except R07R08CheckError as exc:
      raise VerifierError(exc.verdict, str(exc)) from exc
  try:
    res = verify_refusal_directory(
      root=root,
      row_spec=row_spec,
      arch_spec=arch_spec,
      seen_inodes=seen_inodes,
      replay_w1=_replay_w1_refusal,
      validate_policy_fn=validate_v4_policy,
      canonical_bytes_fn=canonical_bytes,
      sha256_hex_fn=sha256_hex,
      combine_verdicts_fn=combine_verdicts,
    )
  except RefusalCheckError as exc:
    raise VerifierError(exc.verdict, str(exc)) from exc
  if ext_ref_contract is not None:
    try:
      res["external_pins_verified"] = verify_refusal_row_pins(root, row_id, ext_ref_contract)
    except RowContractError as exc:
      raise VerifierError(exc.verdict, str(exc)) from exc
  return res


def _check_repair_p1_04_raw(
  root: Path,
  row_spec: Mapping[str, Any],
  arch_spec: Mapping[str, Any],
  seen_inodes: dict[tuple[int, int], Path],
  seen_nonces: dict[str, Path],
  forbidden_nonces: set[str],
) -> dict[str, Any]:
  """Verify P1-04 N=1 dual-bank AM0->AM1->AM0 without SELECT CSR + independent pure-integer oracle."""
  base = root / str(row_spec["raw_relpath"])
  if base.is_symlink():
    raise VerifierError("input_error", f"R6 symlink forbidden for P1-04 raw dir: {base}")
  if not base.is_dir():
    raise VerifierError("INCOMPLETE", f"missing P1-04 N=1 dual-AM raw dir: {base}")
  try:
    contract = resolve_arch_oracle_row_contract("repair_p1_04_n1_dual_am_no_selector", arch_spec)
  except R07R08CheckError as exc:
    raise VerifierError(exc.verdict, str(exc)) from exc
  require_pins = not is_historical_regrade_arch_spec(arch_spec)
  meta = _read_json_strict(base / "case_index.json")
  if not meta.get("release_relpath"):
    raise VerifierError("FAIL", f"P1-04 case_index.json missing release_relpath: {base}")
  sub_dir = base / "n1_dual_am"
  rel_spec = _resolve_release_spec(root, meta["release_relpath"])
  slots_by_ctx = {int(k): str(v) for k, v in contract["slots_by_context"].items()}
  exp_outs = tuple(sorted(str(x) for x in contract["output_names"]))
  _check_capture_dir_hygiene(
    sub_dir,
    expected_outputs=exp_outs,
    seen_inodes=seen_inodes,
    seen_nonces=seen_nonces,
    forbidden_nonces=forbidden_nonces,
  )
  try:
    rel_meta = verify_arch_oracle_release_dual_slot(
      root=root,
      label="P1-04/n1_dual_am",
      instances=int(contract["instances"]),
      build_key=str(contract["build_key"]),
      contract_spec=contract,
      release_spec=rel_spec,
      require_pins=require_pins,
    )
    raw_inputs, actual_in_shas, _in_origin = load_and_verify_arch_raw_inputs(
      root=root,
      row_root=base,
      label="P1-04/n1_dual_am",
      arch_spec=arch_spec,
      contract_spec=contract,
      slots_by_context=slots_by_ctx,
      pols_by_slot=rel_meta["pols_by_slot"],
      inputs_relpath=meta.get("inputs_relpath"),
      default_inputs_subdir="n1_dual_am_inputs",
      historical_row_id="repair_p1_04_n1_dual_am_no_selector",
      require_pins=require_pins,
    )
    derived_outs = verify_arch_capture_manifest(
      cap_dir=sub_dir,
      label="P1-04/n1_dual_am",
      target=str(contract["target"]),
      instances=int(contract["instances"]),
      pins=contract["pins"],
      slots_by_context=slots_by_ctx,
      pols_by_slot=rel_meta["pols_by_slot"],
      elf_by_slot=rel_meta["elf_by_slot"],
      lib_sha=rel_meta["lib_sha"],
      actual_in_shas=actual_in_shas,
      want_outs=exp_outs,
    )
  except R07R08CheckError as exc:
    raise VerifierError(exc.verdict, str(exc)) from exc

  pols = rel_meta["pols_by_slot"]
  diag = cu_pipeline_check.v4_diagnose_full_pool_pipeline(
    sub_dir,
    instances=1,
    policies_by_slot=pols,
    slot_by_owner=_slot_by_owner_from_window(sub_dir, slots_by_ctx),
    pool_layout="1",
  )
  if diag["integrity_verdict"] != "PASS" or diag["capability_verdict"] != "PASS":
    raise VerifierError("FAIL", f"P1-04 N=1 dual-AM pipeline regrade failed: {diag.get('blockers')}")
  win = read_pair_window(sub_dir / "normal", sub_dir / "passive")
  rows = list(iter_pair_rows(sub_dir / "passive", win, instances=1))
  n1_res = cu_n1_check.check_n1(
    rows, win["admissions"], work={0: 3 * 16 * 16 * 32}, outcome="done", allow_dual_bank=True
  )
  if n1_res.get("pairs") != {0: 3 * 16 * 16 * 32}:
    raise VerifierError("FAIL", f"P1-04 cu_n1_check(allow_dual_bank=True) pairs mismatch: {n1_res}")
  expected_by_ctx = eval_arch_workload_oracle(
    str(contract["oracle_kind"]),
    raw_inputs,
    blocks_by_ctx={int(k): int(v) for k, v in contract["blocks_by_context"].items()},
    m=int(contract["m"]),
    n=int(contract["n"]),
    k=int(contract["k"]),
    tk_step=int(contract["tk_step"]),
  )
  p104_num = _verify_cap_outputs_and_flags(
    sub_dir, label="P1-04/n1_dual_am", expected_by_ctx=expected_by_ctx, expected_outputs=derived_outs
  )
  _verify_arch_capture_returns(
    sub_dir,
    instances=1,
    slots_by_ctx=slots_by_ctx,
    slot_elf=_slot_elf_from_release_spec(rel_spec),
    require_falu=False,
    label="P1-04/n1_dual_am",
  )
  return {
    "verdict": "PASS",
    "instances": 1,
    "triple_lmd_count": len(
      diag["per_instance_triple_lmd"]["by_instance"]["0"]["triple_lmd_in_shared_window_edges"]
    ),
    "md_count": len(diag["per_instance_md"]["by_instance"]["0"]["md_edges"]),
    "n1_dual_bank": "PASS",
    "numerics": p104_num,
  }


def _extract_end_scope_edges(cap_dir: Path, *, ctx_slot: int) -> dict[str, int | None]:
  """Extract C0 END retire, last C0 vse16.v done, and inbound MOVE(P) done via validated probes."""
  c0_end: int | None = None
  vse_before_c0: list[tuple[int, int]] = []
  for row in _iter_probe_checked(cap_dir, "uce_issue", instances=4):
    if int(row["owner"]["ctx_slot"]) != ctx_slot or row.get("stage") != "retire":
      continue
    insn_s = row.get("insn_word")
    if insn_s is None:
      continue
    insn = int(str(insn_s), 16)
    if (insn & _CHAIN_END_MASK) == _CHAIN_END_MATCH and ((insn >> 15) & 0x1F) == 0:
      if c0_end is None:
        c0_end = int(row["edge"])
    elif c0_end is None and (insn & 0x707F) == 0x5027:
      vse_before_c0.append((int(row.get("op_seq", 0)), int(row["edge"])))
  last_vse_done: int | None = None
  if vse_before_c0:
    target_seq, last_vse_retire = vse_before_c0[-1]
    for row in _iter_probe_checked(cap_dir, "w4_payload", instances=4):
      if int(row["owner"]["ctx_slot"]) != ctx_slot:
        continue
      e = int(row["edge"])
      if row.get("req_id") is not None and int(str(row["req_id"]), 16) == target_seq:
        if last_vse_done is None or e > last_vse_done:
          last_vse_done = e
      elif (
        row.get("path_kind") == "vec_rsp"
        and int(row.get("visible", 0)) == 1
        and c0_end is not None
        and last_vse_retire <= e < c0_end
      ):
        if last_vse_done is None or e > last_vse_done:
          last_vse_done = e
    if last_vse_done is None:
      last_vse_done = last_vse_retire
  p_txn: str | None = None
  p_submit: int | None = None
  p_done: int | None = None
  for row in _iter_probe_checked(cap_dir, "mfe_w6", instances=4):
    if int(row["owner"]["ctx_slot"]) != ctx_slot:
      continue
    ek = row.get("event_kind")
    if ek == "submit" and row.get("direction") == "inbound" and int(row.get("frame_offset", -1)) == 4096:
      p_txn = str(row["txn_id"])
      p_submit = int(row["edge"])
    elif ek in ("local_close", "terminal_store") and p_txn is not None and str(row.get("txn_id")) == p_txn:
      p_done = int(row["edge"])
  return {"c0_end": c0_end, "last_vse_done": last_vse_done, "p_submit": p_submit, "p_done": p_done}


def _check_repair_p1_05_raw(
  root: Path,
  row_spec: Mapping[str, Any],
  arch_spec: Mapping[str, Any],
  seen_inodes: dict[tuple[int, int], Path],
  seen_nonces: dict[str, Path],
  forbidden_nonces: set[str],
) -> dict[str, Any]:
  """Verify P1-05 narrowed END scope across ALL 3 legs: related store held, disjoint P, peer ctx1 move."""
  try:
    p105_contract = resolve_arch_row_contract("repair_p1_05_narrowed_end_scope", arch_spec)
  except R07R08CheckError as exc:
    raise VerifierError(exc.verdict, str(exc)) from exc
  base = root / str(row_spec["raw_relpath"])
  if not base.is_dir():
    raise VerifierError("INCOMPLETE", f"missing P1-05 END-scope raw dir: {base}")
  meta = _read_json_strict(base / "case_index.json")
  cfg_p = root / "configs/cu_c2_n4.yaml"
  lib_p = root / "builds_sync/v4_n4/libcn_cosim.so"
  lib_sha = _sha256_file(lib_p)

  # 0. Baseline uninjected capture
  base_dir = base / "baseline"
  base_scen_p = base / str(meta["baseline_scenario_relpath"])
  _check_capture_dir_hygiene(
    base_dir,
    expected_outputs=("ctx0_Y",),
    seen_inodes=seen_inodes,
    seen_nonces=seen_nonces,
    forbidden_nonces=forbidden_nonces,
  )
  base_scen = yaml.load(base_scen_p.read_bytes(), Loader=_StrictHwYamlLoader)
  launch_b = _prepare_launch_from_root(base_scen, base_scen_p, root, cfg_p, lib_p)
  if p105_contract is not None:
    try:
      verify_v4_launch_against_pins(
        launch_b,
        root=root,
        prog_pin=p105_contract["program"],
        input_pin=p105_contract["baseline_input_sha256"],
        label="P1-05/baseline",
      )
    except RowContractError as exc:
      raise VerifierError(exc.verdict, str(exc)) from exc

  def _verify_p105_leg_manifests(leg_dir: Path, expected_in_shas: Mapping[str, str], leg_lbl: str) -> None:
    if p105_contract is None:
      return
    want_elfs = {s: p105_contract["program"]["slots"][s]["elf_sha256"] for s in ("A", "B")}
    for side in ("normal", "passive"):
      man = _read_json_strict(leg_dir / side / "manifest.json")
      if man.get("library_sha256") != lib_sha:
        raise VerifierError(
          "input_error", f"P1-05 {leg_lbl}/{side}: library_sha256 {man.get('library_sha256')} != {lib_sha}"
        )
      man_elf = man.get("elf_sha256")
      if not isinstance(man_elf, Mapping) or any(man_elf.get(s) != want_elfs[s] for s in ("A", "B")):
        raise VerifierError(
          "input_error", f"P1-05 {leg_lbl}/{side}: elf_sha256 {man_elf!r} != witness pin {want_elfs!r}"
        )
      man_in = man.get("inputs_sha256")
      if not isinstance(man_in, Mapping) or dict(man_in) != dict(expected_in_shas):
        raise VerifierError(
          "input_error",
          f"P1-05 {leg_lbl}/{side}: inputs_sha256 {man_in!r} != witness pin {dict(expected_in_shas)!r}",
        )

  exp_b = _eval_arch_oracle_spec({"kind": "end_scope_2chain", "pins": [0]}, launch_b.inputs, base)
  rep_b = regrade_v4_pair(launch_b, base_dir, oracle=_const_oracle(exp_b), verify_published=False)
  p105_slot_elf = {
    s: (pkg.text, int(pkg.view["image"]["link_layout"]["text_base"]))
    for s, pkg in launch_b.program.release.packages.items()
  }
  base_edges = _extract_end_scope_edges(base_dir, ctx_slot=0)
  if base_edges["c0_end"] is None:
    raise VerifierError("FAIL", "P1-05 baseline missing C0 END retire")

  # Leg 1: related store held >= 250 cyc MUST block C0 END
  hold_dir = base / "related_store_held"
  _check_capture_dir_hygiene(
    hold_dir,
    expected_outputs=("ctx0_Y",),
    seen_inodes=seen_inodes,
    seen_nonces=seen_nonces,
    forbidden_nonces=forbidden_nonces,
    allow_injected=True,
  )
  check_normal_vs_passive_non_interference(hold_dir / "normal", hold_dir / "passive")
  if p105_contract is not None:
    _verify_p105_leg_manifests(hold_dir, p105_contract["baseline_input_sha256"], "related_store_held")
  svc_h = _read_json_strict(hold_dir / "passive/services.json")
  if svc_h.get("faults") or svc_h.get("residual_pending") or svc_h.get("unclosed"):
    raise VerifierError("FAIL", f"P1-05 Leg 1 related_store_held had faults/residual: {svc_h}")
  if (hold_dir / "passive/ctx0_Y.bin").read_bytes() != exp_b[0].outputs["Y"]:
    raise VerifierError("FAIL", "P1-05 Leg 1 related_store_held output Y mismatched oracle")
  _verify_arch_capture_returns(
    hold_dir,
    instances=4,
    slots_by_ctx={0: "A"},
    slot_elf=p105_slot_elf,
    require_falu=False,
    label="P1-05/related_store_held",
  )
  hold_edges = _extract_end_scope_edges(hold_dir, ctx_slot=0)
  if (
    hold_edges["c0_end"] is None
    or hold_edges["last_vse_done"] is None
    or hold_edges["c0_end"] < base_edges["c0_end"] + 180
    or hold_edges["c0_end"] <= hold_edges["last_vse_done"]
  ):
    raise VerifierError(
      "FAIL", f"P1-05 Leg 1 related store did not block C0 END: {hold_edges} vs {base_edges}"
    )

  # Leg 2: disjoint MOVE(P) delayed >= 350 cyc MUST NOT stall C0 END
  del_dir = base / "disjoint_p_delayed"
  _check_capture_dir_hygiene(
    del_dir,
    expected_outputs=("ctx0_Y",),
    seen_inodes=seen_inodes,
    seen_nonces=seen_nonces,
    forbidden_nonces=forbidden_nonces,
    allow_injected=True,
  )
  check_normal_vs_passive_non_interference(del_dir / "normal", del_dir / "passive")
  if p105_contract is not None:
    _verify_p105_leg_manifests(del_dir, p105_contract["baseline_input_sha256"], "disjoint_p_delayed")
  svc_d = _read_json_strict(del_dir / "passive/services.json")
  if svc_d.get("faults") or svc_d.get("residual_pending") or svc_d.get("unclosed"):
    raise VerifierError("FAIL", f"P1-05 Leg 2 disjoint_p_delayed had faults/residual: {svc_d}")
  if (del_dir / "passive/ctx0_Y.bin").read_bytes() != exp_b[0].outputs["Y"]:
    raise VerifierError("FAIL", "P1-05 Leg 2 disjoint_p_delayed output Y mismatched oracle")
  _verify_arch_capture_returns(
    del_dir,
    instances=4,
    slots_by_ctx={0: "A"},
    slot_elf=p105_slot_elf,
    require_falu=False,
    label="P1-05/disjoint_p_delayed",
  )
  del_edges = _extract_end_scope_edges(del_dir, ctx_slot=0)
  if (
    del_edges["c0_end"] is None
    or del_edges["p_submit"] is None
    or del_edges["p_done"] is None
    or not (del_edges["p_submit"] < del_edges["c0_end"] < del_edges["p_done"] - 150)
  ):
    raise VerifierError("FAIL", f"P1-05 Leg 2 disjoint MOVE(P) stalled or missed C0 END: {del_edges}")

  # Leg 3: dual-Context peer ctx1 MOVE(P) delayed 350 cyc MUST NOT block ctx0 C0 END
  peer_dir = base / "peer_ctx1_move_delayed"
  _check_capture_dir_hygiene(
    peer_dir,
    expected_outputs=("ctx0_Y", "ctx1_Y"),
    seen_inodes=seen_inodes,
    seen_nonces=seen_nonces,
    forbidden_nonces=forbidden_nonces,
    allow_injected=True,
  )
  check_normal_vs_passive_non_interference(peer_dir / "normal", peer_dir / "passive")
  if p105_contract is not None:
    _verify_p105_leg_manifests(peer_dir, p105_contract["peer_dual_input_sha256"], "peer_ctx1_move_delayed")
  svc_p = _read_json_strict(peer_dir / "passive/services.json")
  if svc_p.get("faults") or svc_p.get("residual_pending") or svc_p.get("unclosed"):
    raise VerifierError("FAIL", f"P1-05 Leg 3 peer_ctx1_move_delayed had faults/residual: {svc_p}")
  peer_in_dir = base / str(meta.get("peer_inputs_dir", "peer_dual_inputs"))
  peer_n_man = _read_json_strict(peer_dir / "normal/manifest.json")
  peer_p_man = _read_json_strict(peer_dir / "passive/manifest.json")
  peer_n_shas = peer_n_man.get("inputs_sha256")
  peer_p_shas = peer_p_man.get("inputs_sha256")
  if not isinstance(peer_n_shas, Mapping) or not isinstance(peer_p_shas, Mapping):
    raise VerifierError("INCOMPLETE", "P1-05 Leg 3 peer_ctx1_move_delayed manifest missing inputs_sha256")
  # Shallow copy of seen_inodes enforces symlink/regular/cross-bundle/mutual alias rejection
  # without mutating receipt-counted `unique_files_checked` (B1 byte-identity guardrail).
  peer_seen = dict(seen_inodes)
  peer_inputs: dict[str, bytes] = {}
  for k in ("A", "B", "P", "ctx1_A", "ctx1_B", "ctx1_P"):
    fp = peer_in_dir / f"{k}.bin"
    _check_regular_no_alias(fp, peer_seen, f"P1-05 peer_dual_inputs/{k}.bin")
    raw_bytes = fp.read_bytes()
    got_sha = _sha256_bytes(raw_bytes)
    want_n = peer_n_shas.get(k)
    want_p = peer_p_shas.get(k)
    if not isinstance(want_n, str) or not isinstance(want_p, str):
      raise VerifierError("INCOMPLETE", f"P1-05 Leg 3 manifest inputs_sha256 missing key {k!r}")
    if got_sha != want_n or got_sha != want_p:
      raise VerifierError(
        "FAIL", f"P1-05 Leg 3 peer_dual_inputs/{k}.bin sha256 {got_sha} != manifest ({want_n}, {want_p})"
      )
    peer_inputs[k] = raw_bytes
  exp_peer = _eval_arch_oracle_spec({"kind": "end_scope_2chain", "pins": [0, 1]}, peer_inputs, base)
  for c in (0, 1):
    if (peer_dir / f"passive/ctx{c}_Y.bin").read_bytes() != exp_peer[c].outputs["Y"]:
      raise VerifierError("FAIL", f"P1-05 Leg 3 peer_ctx1_move_delayed ctx{c}_Y mismatched oracle")
  _verify_arch_capture_returns(
    peer_dir,
    instances=4,
    slots_by_ctx={0: "A", 1: "B"},
    slot_elf=p105_slot_elf,
    require_falu=False,
    label="P1-05/peer_ctx1_move_delayed",
  )
  p0_edges = _extract_end_scope_edges(peer_dir, ctx_slot=0)
  p1_edges = _extract_end_scope_edges(peer_dir, ctx_slot=1)
  delayed_peer_ctx = int(meta.get("peer_delayed_ctx", 1))
  target_ctx = 1 - delayed_peer_ctx
  peer_edges = p1_edges if delayed_peer_ctx == 1 else p0_edges
  target_edges = p0_edges if target_ctx == 0 else p1_edges
  # R20: Require peer MOVE(P) to already be IN-FLIGHT when target C0 END executes AND delayed >= 350!
  if (
    target_edges["c0_end"] is None
    or peer_edges["p_submit"] is None
    or peer_edges["p_done"] is None
    or not (peer_edges["p_submit"] < target_edges["c0_end"] < peer_edges["p_done"])
    or (peer_edges["p_done"] - peer_edges["p_submit"]) < 350
  ):
    raise VerifierError(
      "FAIL",
      f"P1-05 Leg 3 peer ctx{delayed_peer_ctx} MOVE(P) did not overlap target ctx{target_ctx} C0 END "
      f"(R20): target={target_edges} vs peer={peer_edges}",
    )

  return {
    "verdict": "PASS",
    "baseline_posedge": int(rep_b["posedge_count"]),
    "leg1_related_store_shift": hold_edges["c0_end"] - base_edges["c0_end"],
    "leg2_disjoint_margin_edges": del_edges["p_done"] - del_edges["c0_end"],
    "leg3_peer_margin_edges": peer_edges["p_done"] - target_edges["c0_end"],
    "leg3_peer_inflight_lead_edges": target_edges["c0_end"] - peer_edges["p_submit"],
  }


def _w4_owner_tuple(ow: Any) -> tuple[int, int, int, int, int, int, int, int]:
  if not isinstance(ow, Mapping) or not isinstance(ow.get("task_key"), Mapping):
    raise VerifierError("FAIL", f"W4 triad record missing full owner/task_key: {ow!r}")
  tk = ow["task_key"]
  return (
    int(ow["tile_id"]),
    int(ow["ctx_slot"]),
    int(str(ow["ctx_generation"]), 0),
    int(str(tk["launch_generation"]), 0),
    int(str(tk["root_launch_generation"]), 0),
    int(str(tk["dispatch_ordinal"]), 0),
    int(str(tk["task_id"]), 0),
    int(str(tk["context_handle"]), 0),
  )


def _check_repair_w4_cross_raw(
  root: Path,
  row_spec: Mapping[str, Any],
  arch_spec: Mapping[str, Any],
  seen_inodes: dict[tuple[int, int], Path],
  seen_nonces: dict[str, Path],
  forbidden_nonces: set[str],
) -> dict[str, Any]:
  """R24: Byte-exact RAW closure for sw->vle32.v, vse16.v->lhu, sh->vle16.v joining UCE + W4 streams."""
  from hardware.coral_nexus.verification.checkers.cu_v4_w4_evidence import verify_w4_raw_triad_capture

  res = _check_general_v4_raw(root, row_spec, arch_spec, seen_inodes, seen_nonces, forbidden_nonces)
  base = root / str(row_spec["raw_relpath"])
  sdir = base / "ex5_raw_triad"
  try:
    triad = verify_w4_raw_triad_capture(sdir, instances=4)
  except CaptureError as exc:
    raise VerifierError(exc.verdict, str(exc)) from exc
  res["raw_triad_w4_verified"] = True
  res["raw_triad_legs"] = triad["legs"]
  res["raw_triad_stores"] = triad["stores"]
  return res


_REQUIRED_GENERAL_SUBCASE_CONTRACTS: dict[str, dict[str, dict[str, Any]]] = (
  REQUIRED_GENERAL_SUBCASE_CONTRACTS
)


def _check_general_v4_raw(
  root: Path,
  row_spec: Mapping[str, Any],
  arch_spec: Mapping[str, Any],
  seen_inodes: dict[tuple[int, int], Path],
  seen_nonces: dict[str, Path],
  forbidden_nonces: set[str],
) -> dict[str, Any]:
  """Re-verify raw paired `normal/`+`passive/` captures with strict R07/R08 contracts."""
  row_id = str(row_spec["id"])
  base = root / str(row_spec["raw_relpath"])
  if not base.is_dir():
    raise VerifierError("INCOMPLETE", f"missing general/repair raw directory: {base}")
  meta = _read_json_strict(base / "case_index.json")
  subcases = meta.get("subcases")
  if not isinstance(subcases, dict) or not subcases:
    raise VerifierError("FAIL", f"{row_id}: R07 empty or missing subcases in case_index.json")

  try:
    sub_contracts = resolve_general_row_contracts(row_id, arch_spec)
  except R07R08CheckError as exc:
    raise VerifierError(exc.verdict, str(exc)) from exc

  want_subs = set(sub_contracts.keys())
  got_subs = set(subcases.keys())
  if got_subs != want_subs:
    raise VerifierError(
      "FAIL",
      f"{row_id}: R07 subcase set mismatch: missing={sorted(want_subs - got_subs)}, "
      f"extra={sorted(got_subs - want_subs)}",
    )

  results: dict[str, Any] = {}
  pre_by_sub: dict[str, dict[str, Any]] = {}
  cap_by_sub: dict[str, Path] = {}
  inputs_by_sub: dict[str, dict[str, bytes]] = {}
  flags_by_sub: dict[str, dict[int, tuple[int, int]]] = {}
  tail_by_sub: dict[str, dict[str, Any]] = {}

  for sname, sc in sorted(sub_contracts.items()):
    scfg = subcases[sname]
    if not isinstance(scfg, Mapping):
      raise VerifierError("FAIL", f"{row_id}/{sname}: malformed subcase entry in case_index.json")
    sdir = base / sname
    n_inst = int(sc["instances"])
    cfg_p = root / f"configs/cu_c2_n{n_inst}.yaml"
    lib_p = root / f"builds_sync/{sc['build_key']}/libcn_cosim.so"
    scen_rel = str(scfg.get("scenario_relpath") or "")
    if not scen_rel:
      raise VerifierError("INCOMPLETE", f"{row_id}/{sname}: missing scenario_relpath")
    scen_p = base / scen_rel
    if scen_p.is_symlink() or not scen_p.resolve().is_relative_to(base.resolve()):
      raise VerifierError("input_error", f"{row_id}/{sname}: invalid scenario path {scen_rel!r}")
    if not scen_p.is_file():
      raise VerifierError("INCOMPLETE", f"{row_id}/{sname}: missing scenario file {scen_p}")
    scen_doc = yaml.load(scen_p.read_bytes(), Loader=_StrictHwYamlLoader)
    exp_outs = tuple(sc["output_names"])
    _check_capture_dir_hygiene(
      sdir,
      expected_outputs=exp_outs,
      seen_inodes=seen_inodes,
      seen_nonces=seen_nonces,
      forbidden_nonces=forbidden_nonces,
    )
    launch = _prepare_launch_from_root(scen_doc, scen_p, root, cfg_p, lib_p)
    require_pins = not is_historical_regrade_arch_spec(arch_spec)
    try:
      pre_meta = verify_general_subcase_pre_regrade(
        row_id=row_id,
        sname=sname,
        contract=sc,
        scfg=scfg,
        scen_doc=scen_doc,
        launch=launch,
        cap_dir=sdir,
        lib_path=lib_p,
        require_pins=require_pins,
      )
    except R07R08CheckError as exc:
      raise VerifierError(exc.verdict, str(exc)) from exc

    oracle_spec: dict[str, Any] = {"kind": str(sc["oracle_kind"]), "pins": [int(p) for p in sc["pins"]]}
    if "oracle_example" in sc:
      oracle_spec["example"] = str(sc["oracle_example"])
    raw_ospec = scfg.get("oracle_spec")
    if isinstance(raw_ospec, Mapping) and "input_spec_id" in raw_ospec:
      oracle_spec["input_spec_id"] = str(raw_ospec["input_spec_id"])
    if "input_spec_id" in sc:
      oracle_spec["input_spec_id"] = str(sc["input_spec_id"])
    exp_map = _eval_arch_oracle_spec(oracle_spec, launch.inputs, base)
    exp_macs, exp_seeds, exp_banks, exp_slots, exp_preload = build_general_check_expectations(sc)
    rep = check_v4_general_pair(
      launch,
      sdir,
      oracle=_const_oracle(exp_map),
      expected_chain_macs_by_owner=exp_macs,
      expected_preload_specs_by_owner=exp_preload,
      expected_slots_by_owner=exp_slots,
      expected_seed_count_by_owner=exp_seeds,
      expected_reused_banks_by_owner=exp_banks,
      forbid_intermediate_l2_writes=True,
      verify_published=True,
    )
    try:
      cons_meta = verify_general_subcase_consumption_post_regrade(
        row_id=row_id, sname=sname, contract=sc, pre_meta=pre_meta, launch=launch, cap_dir=sdir, rep=rep
      )
    except R07R08CheckError as exc:
      raise VerifierError(exc.verdict, str(exc)) from exc

    extra_check = sc.get("extra_checker")
    extra_res: Any = None
    if extra_check == "ex5_stage2_preload":
      extra_res = verify_ex5_matmul_add_matmul(
        sdir,
        launch,
        rep,
        expected_intermediates_by_ctx=_eval_ex5_inter_for_arch(oracle_spec, base),
        stage2_preload=True,
        require_dual_overlap=bool(sc.get("require_dual_overlap", False)),
      )
    elif extra_check == "ex5_alt_layout":
      extra_res = verify_ex5_matmul_add_matmul(
        sdir,
        launch,
        rep,
        expected_intermediates_by_ctx=_eval_ex5_inter_for_arch(oracle_spec, base),
        stage2_preload=False,
        require_dual_overlap=bool(sc.get("require_dual_overlap", False)),
      )
    elif extra_check == "ex3_serial_control":
      extra_res = verify_kloop_serial_control(sdir, launch, rep, expected_k=256)
    elif extra_check == "ex3_first_group_1":
      extra_res = verify_kloop_preload_slices(
        sdir, launch, rep, expected_k=256, expected_slice_k=32, expected_tn=16, expected_tk=2
      )
    elif extra_check == "ex4_inplace":
      extra_res = verify_matmul_relu_fusion(
        sdir,
        launch,
        rep,
        inplace=True,
        c_frame_offset=3072,
        y_frame_offset=3072,
        zero_frame_offset=4096,
        require_dual_overlap=bool(sc.get("require_dual_overlap", False)),
      )
    elif extra_check == "dyn2order":
      extra_res = inspect_dyn2order_accesses(
        sdir / "passive",
        0x0,
        (1024, 1280),
        (2048, 2304),
        yp_range=(3072, 3328),
        yq_range=(4096, 4352),
        last_edge=int(rep["probe_bundle"]["last_edge"]),
      )
      exp_order = sc.get("order_direction")
      if exp_order not in ("P_before_Q", "Q_before_P"):
        raise VerifierError("input_error", f"dyn2order {sname}: invalid order_direction={exp_order!r}")
      if (
        int(extra_res.get("p_access_count", 0)) <= 0
        or int(extra_res.get("q_access_count", 0)) <= 0
        or not extra_res.get("p_load_pcs")
        or extra_res.get("p_load_pcs") != extra_res.get("q_load_pcs")
      ):
        raise VerifierError("FAIL", f"dyn2order {sname}: missing shared-PC P/Q accesses: {extra_res}")
      if exp_order == "P_before_Q" and not (int(extra_res["p_max_edge"]) < int(extra_res["q_min_edge"])):
        raise VerifierError("FAIL", f"dyn2order {sname}: expected P_before_Q, got {extra_res}")
      if exp_order == "Q_before_P" and not (int(extra_res["q_max_edge"]) < int(extra_res["p_min_edge"])):
        raise VerifierError("FAIL", f"dyn2order {sname}: expected Q_before_P, got {extra_res}")
    elif extra_check == "tail_12x11x5_masks":
      # Enforced in full below via R08 `verify_tail_subcase_r08` (prefill, non-overwrite, readback, masks).
      extra_res = {"delegated_to_r08_tail_verifier": True}
    elif extra_check is not None:
      raise VerifierError("input_error", f"{row_id}/{sname}: unknown extra_checker {extra_check!r}")
    if extra_check is not None and extra_res is None:
      raise VerifierError("FAIL", f"{row_id}/{sname}: extra_checker {extra_check!r} returned None")

    tail_res: dict[str, Any] | None = None
    if isinstance(sc.get("tail_contract"), Mapping):
      try:
        tail_res = verify_tail_subcase_r08(
          row_id=row_id,
          sname=sname,
          tail_contract=sc["tail_contract"],
          cap_dir=sdir,
          launch=launch,
          rep=rep,
        )
      except R07R08CheckError as exc:
        raise VerifierError(exc.verdict, str(exc)) from exc
      tail_by_sub[sname] = tail_res

    live_ex4_xchk: dict[str, Any] | None = None
    if sname == "ex4_pure_matmul_ctrl":
      ex4_dual_dir = root / "runs/cu_n4_matmul_relu/dual"
      if not (
        (ex4_dual_dir / "passive/ctx0_Y.bin").is_file() and (ex4_dual_dir / "passive/ctx1_Y.bin").is_file()
      ):
        raise VerifierError(
          "INCOMPLETE", f"ex4_pure_matmul_ctrl requires live formal Ex4 dual outputs under {ex4_dual_dir}"
        )
      ex4_b = build_example_inputs("cu_n4_matmul_relu", "default_v4_25")
      ex4_ora = evaluate_example_oracle("cu_n4_matmul_relu", ex4_b.logical_by_ctx)
      live_ex4_xchk = {}
      for c in (0, 1):
        ex4_log_y = unpack_example_output(
          "cu_n4_matmul_relu", (ex4_dual_dir / f"passive/ctx{c}_Y.bin").read_bytes(), ctx=c
        )
        mm_log_y = unpack_example_output(
          "cu_n4_matmul", (sdir / f"passive/ctx{c}_Y.bin").read_bytes(), ctx=c
        )
        live_ex4_xchk[f"ctx{c}"] = verify_ex4_vs_pure_matmul_and_signed_zero(
          ex4_log_y,
          mm_log_y,
          ex4_ora.intermediates_by_ctx[c]["C"],
          m=16,
          n=32,
          require_signed_zero=(c == 1),
        )
      extra_res = {"live_ex4_vs_pure_matmul_rtl": live_ex4_xchk}

    pre_by_sub[sname] = pre_meta
    cap_by_sub[sname] = sdir
    inputs_by_sub[sname] = dict(launch.inputs)
    flags_by_sub[sname] = {int(f["ctx_slot"]): (int(f["vme"]), int(f["rvv"])) for f in rep["flags"]}

    row_out: dict[str, Any] = {
      "verdict": rep["verdict"],
      "posedge_count": int(rep["posedge_count"]),
      "extra_checked": extra_check,
      "extra_ok": True,
      "consumption": cons_meta,
    }
    if tail_res is not None:
      row_out["r08_tail"] = tail_res
    if live_ex4_xchk is not None:
      row_out["live_ex4_vs_pure_matmul_rtl"] = live_ex4_xchk
    results[sname] = row_out

  try:
    cross_meta = verify_general_row_cross_subcase_invariants(
      row_id=row_id,
      pre_by_sub=pre_by_sub,
      cap_by_sub=cap_by_sub,
      inputs_by_sub=inputs_by_sub,
      flags_by_sub=flags_by_sub,
      tail_by_sub=tail_by_sub,
    )
  except R07R08CheckError as exc:
    raise VerifierError(exc.verdict, str(exc)) from exc

  out_doc: dict[str, Any] = {"verdict": "PASS", "subcases": results}
  if cross_meta:
    out_doc["cross_subcase_invariants"] = cross_meta
  return out_doc


def _check_at03_raw(
  root: Path,
  row_spec: Mapping[str, Any],
  arch_spec: Mapping[str, Any],
  seen_inodes: dict[tuple[int, int], Path],
  seen_nonces: dict[str, Path],
  forbidden_nonces: set[str],
) -> dict[str, Any]:
  """R07: AT-03 verifies both N=4 & N=1 custom-fusion captures plus same-batch generalization rows."""
  res = _check_general_v4_raw(root, row_spec, arch_spec, seen_inodes, seen_nonces, forbidden_nonces)
  required_refs = (
    "gen_matmul_rvv_left_and_right_vrf_preload",
    "gen_chained_matmul_ab_c",
    "gen_confluence_ab_plus_cd",
    "gen_non_square_two_axis_and_tail_12x11x5",
  )
  declared = {str(r) for r in (arch_spec.get("rows") or ())}
  missing_refs = [r for r in required_refs if r not in declared or not (root / "architecture" / r).is_dir()]
  if missing_refs:
    raise VerifierError("INCOMPLETE", f"AT-03 missing required same-batch companion rows: {missing_refs}")
  res["companion_generalization_rows"] = list(required_refs)
  return res


def _eval_arch_oracle_spec(
  oracle_spec: Mapping[str, Any], flat_inputs: Mapping[str, bytes], base_dir: Path
) -> dict[int, CuExpected]:
  """Independent pure-integer oracle dispatch for architecture/generalization captures."""
  from hardware.coral_nexus.verification.oracle.cu_v4_oracle import (
    FP32_ONE,
    FP32_TWO,
    OracleLedger,
    bf16_pack,
    bf16_unpack,
    eval_concat_2d,
    eval_rvv_add_bf16,
    eval_rvv_affine_bf16,
    eval_rvv_square_bf16,
    eval_transpose_2d,
    eval_vme_matmul_bf16,
    make_expected,
  )

  kind = str(oracle_spec["kind"])
  raw_pins = oracle_spec.get("pins")
  if (
    not isinstance(raw_pins, list)
    or not raw_pins
    or any(type(c) is not int or c < 0 for c in raw_pins)
    or len(set(raw_pins)) != len(raw_pins)
  ):
    raise VerifierError(
      "input_error",
      f"architecture oracle_spec {kind!r} requires non-empty unique integer pins: {raw_pins!r}",
    )
  if kind == "formal_example":
    ex_name = str(oracle_spec["example"])
    in_spec_id = str(oracle_spec.get("input_spec_id", "default_v4_25"))
    bundle = build_example_inputs(ex_name, in_spec_id)
    pins = [int(c) for c in oracle_spec["pins"]]
    ora = evaluate_example_oracle(ex_name, {c: bundle.logical_by_ctx[c] for c in pins})
    return ora.expected_by_ctx
  if kind == "ex4_pure_matmul":
    bundle = build_example_inputs(
      "cu_n4_matmul_relu", str(oracle_spec.get("input_spec_id", "default_v4_25"))
    )
    pins = [int(c) for c in oracle_spec["pins"]]
    ora = evaluate_example_oracle("cu_n4_matmul", {c: bundle.logical_by_ctx[c] for c in pins})
    return ora.expected_by_ctx
  if kind == "w4_ex5_raw_triad":
    pins = [int(c) for c in oracle_spec["pins"]]
    out: dict[int, CuExpected] = {}
    for c in pins:
      p = "" if c == 0 else f"ctx{c}_"
      led = OracleLedger()
      y_lanes = eval_rvv_affine_bf16(bf16_unpack(flat_inputs[f"{p}X"]), FP32_TWO, FP32_ONE, led)
      out[c] = make_expected({"Y": bf16_pack(y_lanes)}, led)
    return out
  if kind == "custom_affine_3x_m1p5":
    pins = [int(c) for c in oracle_spec["pins"]]
    out = {}
    for c in pins:
      p = "" if c == 0 else f"ctx{c}_"
      led = OracleLedger()
      c_lanes = eval_vme_matmul_bf16(
        flat_inputs[f"{p}A"],
        flat_inputs[f"{p}B"],
        m=16,
        n=16,
        k=4,
        a_stride=32,
        b_stride=32,
        tk_schedule=(2, 2),
        ledger=led,
      )
      y_lanes = eval_rvv_affine_bf16(c_lanes, 0x40400000, 0xBFC00000, led)
      out[c] = make_expected({"Y": bf16_pack(y_lanes)}, led)
    return out
  if kind == "chained_matmul_ab_c":
    pins = [int(c) for c in oracle_spec["pins"]]
    out = {}
    for c in pins:
      p = "" if c == 0 else f"ctx{c}_"
      led = OracleLedger()
      p_lanes = eval_vme_matmul_bf16(
        flat_inputs[f"{p}A"],
        flat_inputs[f"{p}B"],
        m=16,
        n=16,
        k=4,
        a_stride=32,
        b_stride=32,
        tk_schedule=(2, 2),
        ledger=led,
      )
      pk_bytes = bf16_pack(eval_transpose_2d(p_lanes, 16, 16))
      y_lanes = eval_vme_matmul_bf16(
        pk_bytes,
        flat_inputs[f"{p}C"],
        m=16,
        n=16,
        k=16,
        a_stride=32,
        b_stride=32,
        tk_schedule=(2,) * 8,
        ledger=led,
      )
      out[c] = make_expected({"Y": bf16_pack(y_lanes)}, led)
    return out
  if kind == "confluence_ab_plus_cd":
    pins = [int(c) for c in oracle_spec["pins"]]
    out = {}
    for c in pins:
      p = "" if c == 0 else f"ctx{c}_"
      led = OracleLedger()
      p_lanes = eval_vme_matmul_bf16(
        flat_inputs[f"{p}A"],
        flat_inputs[f"{p}B"],
        m=16,
        n=16,
        k=4,
        a_stride=32,
        b_stride=32,
        tk_schedule=(2, 2),
        ledger=led,
      )
      q_lanes = eval_vme_matmul_bf16(
        flat_inputs[f"{p}C"],
        flat_inputs[f"{p}D"],
        m=16,
        n=16,
        k=6,
        a_stride=32,
        b_stride=32,
        tk_schedule=(2, 2, 2),
        ledger=led,
      )
      y0 = eval_rvv_add_bf16(p_lanes, q_lanes, led)
      y1 = eval_rvv_add_bf16(p_lanes, bf16_unpack(flat_inputs[f"{p}E"]), led)
      out[c] = make_expected({"Y0": bf16_pack(y0), "Y1": bf16_pack(y1)}, led)
    return out
  if kind == "matmul_rvv_left":
    pins = [int(c) for c in oracle_spec["pins"]]
    out = {}
    for c in pins:
      p = "" if c == 0 else f"ctx{c}_"
      led = OracleLedger()
      a_sq = eval_rvv_square_bf16(bf16_unpack(flat_inputs[f"{p}A"]), led)
      y = eval_vme_matmul_bf16(
        bf16_pack(a_sq),
        flat_inputs[f"{p}B"],
        m=16,
        n=16,
        k=4,
        a_stride=32,
        b_stride=32,
        tk_schedule=(2, 2),
        ledger=led,
      )
      out[c] = make_expected({"Y": bf16_pack(y)}, led)
    return out
  if kind == "matmul_rvv_right":
    pins = [int(c) for c in oracle_spec["pins"]]
    out = {}
    for c in pins:
      p = "" if c == 0 else f"ctx{c}_"
      led = OracleLedger()
      b_u = bf16_unpack(flat_inputs[f"{p}B"])
      b_dbl = eval_rvv_add_bf16(b_u, b_u, led)
      y = eval_vme_matmul_bf16(
        flat_inputs[f"{p}A"],
        bf16_pack(b_dbl),
        m=16,
        n=16,
        k=4,
        a_stride=32,
        b_stride=32,
        tk_schedule=(2, 2),
        ledger=led,
      )
      out[c] = make_expected({"Y": bf16_pack(y)}, led)
    return out
  if kind == "matmul_rvv_dual":
    pins = [int(c) for c in oracle_spec["pins"]]
    out = {}
    for c in pins:
      p = "" if c == 0 else f"ctx{c}_"
      led = OracleLedger()
      a_sq = eval_rvv_square_bf16(bf16_unpack(flat_inputs[f"{p}A"]), led)
      b_u = bf16_unpack(flat_inputs[f"{p}B"])
      b_dbl = eval_rvv_add_bf16(b_u, b_u, led)
      y = eval_vme_matmul_bf16(
        bf16_pack(a_sq),
        bf16_pack(b_dbl),
        m=16,
        n=16,
        k=4,
        a_stride=32,
        b_stride=32,
        tk_schedule=(2, 2),
        ledger=led,
      )
      out[c] = make_expected({"Y": bf16_pack(y)}, led)
    return out
  if kind == "non_square_8x16_concat":
    pins = [int(c) for c in oracle_spec["pins"]]
    out = {}
    for c in pins:
      p = "" if c == 0 else f"ctx{c}_"
      led = OracleLedger()
      s0 = eval_rvv_square_bf16(bf16_unpack(flat_inputs[f"{p}U0"]), led)
      s1 = eval_rvv_square_bf16(bf16_unpack(flat_inputs[f"{p}U1"]), led)
      y_ax0 = bf16_pack(eval_concat_2d(s0, (8, 16), s1, (8, 16), axis=0))
      y_ax1 = bf16_pack(
        eval_concat_2d(eval_transpose_2d(s0, 8, 16), (16, 8), eval_transpose_2d(s1, 8, 16), (16, 8), axis=1)
      )
      out[c] = make_expected({"Y_AX0": y_ax0, "Y_AX1": y_ax1}, led)
    return out
  if kind == "tail_12x11x5":
    pins = [int(c) for c in oracle_spec["pins"]]
    out = {}
    for c in pins:
      p = "" if c == 0 else f"ctx{c}_"
      led = OracleLedger()
      y = eval_vme_matmul_bf16(
        flat_inputs[f"{p}A"],
        flat_inputs[f"{p}B"],
        m=12,
        n=11,
        k=5,
        a_stride=24,
        b_stride=22,
        tk_schedule=(1, 1, 1, 1, 1),
        ledger=led,
      )
      if led.vme_flags != 0:
        raise VerifierError("FAIL", f"tail_12x11x5 oracle unexpected non-zero vme_flags: {led.vme_flags}")
      out[c] = make_expected({"Y": bf16_pack(y)}, led)
    return out
  if kind == "tail_12x11x5_active_snan":
    pins = [int(c) for c in oracle_spec["pins"]]
    out = {}
    for c in pins:
      p = "" if c == 0 else f"ctx{c}_"
      led = OracleLedger()
      y = eval_vme_matmul_bf16(
        flat_inputs[f"{p}A"],
        flat_inputs[f"{p}B"],
        m=12,
        n=11,
        k=5,
        a_stride=24,
        b_stride=22,
        tk_schedule=(1, 1, 1, 1, 1),
        ledger=led,
      )
      if (led.vme_flags & 0x10) == 0:
        raise VerifierError(
          "FAIL", f"tail_12x11x5_active_snan oracle expected NV flag, got {led.vme_flags}"
        )
      out[c] = make_expected({"Y": bf16_pack(y)}, led)
    return out
  if kind == "tail_16x16x5_221":
    pins = [int(c) for c in oracle_spec["pins"]]
    out = {}
    for c in pins:
      p = "" if c == 0 else f"ctx{c}_"
      led = OracleLedger()
      y = eval_vme_matmul_bf16(
        flat_inputs[f"{p}A"],
        flat_inputs[f"{p}B"],
        m=16,
        n=16,
        k=5,
        a_stride=32,
        b_stride=32,
        tk_schedule=(2, 2, 1),
        ledger=led,
      )
      out[c] = make_expected({"Y": bf16_pack(y)}, led)
    return out
  if kind == "cancel_tail_12x11x32":
    pins = [int(c) for c in oracle_spec["pins"]]
    out = {}
    for c in pins:
      p = "" if c == 0 else f"ctx{c}_"
      led = OracleLedger()
      y = eval_vme_matmul_bf16(
        flat_inputs[f"{p}A"],
        flat_inputs[f"{p}B"],
        m=12,
        n=11,
        k=32,
        a_stride=24,
        b_stride=22,
        tk_schedule=(1,) * 32,
        ledger=led,
      )
      out[c] = make_expected({"Y": bf16_pack(y)}, led)
    return out
  if kind == "dyn2order_select":
    pins = [int(c) for c in oracle_spec["pins"]]
    out = {}
    for c in pins:
      p = "" if c == 0 else f"ctx{c}_"
      led = OracleLedger()
      yp = eval_rvv_square_bf16(bf16_unpack(flat_inputs[f"{p}P"]), led)
      yq = eval_rvv_square_bf16(bf16_unpack(flat_inputs[f"{p}Q"]), led)
      out[c] = make_expected({"YP": bf16_pack(yp), "YQ": bf16_pack(yq)}, led)
    return out
  if kind == "end_scope_2chain":
    pins = [int(c) for c in oracle_spec["pins"]]
    out = {}
    for c in pins:
      p = "" if c == 0 else f"ctx{c}_"
      led = OracleLedger()
      a_b, b_b = flat_inputs[f"{p}A"], flat_inputs[f"{p}B"]
      y0 = eval_vme_matmul_bf16(
        a_b[:1024],
        b_b[:1024],
        m=16,
        n=16,
        k=32,
        a_stride=32,
        b_stride=32,
        tk_schedule=(2,) * 16,
        ledger=led,
      )
      y1 = eval_vme_matmul_bf16(
        a_b[1024:2048],
        b_b[1024:2048],
        m=16,
        n=16,
        k=32,
        a_stride=32,
        b_stride=32,
        tk_schedule=(2,) * 16,
        ledger=led,
      )
      out[c] = make_expected({"Y": bf16_pack(y0) + bf16_pack(y1)}, led)
    return out
  raise VerifierError("input_error", f"unsupported architecture oracle_spec kind: {kind!r}")


def _eval_ex5_inter_for_arch(oracle_spec: Mapping[str, Any], _base: Path) -> dict[int, dict[str, bytes]]:
  bundle = build_example_inputs(
    "cu_n4_matmul_add_matmul", str(oracle_spec.get("input_spec_id", "default_v4_25"))
  )
  pins = [int(c) for c in oracle_spec["pins"]]
  ora = evaluate_example_oracle("cu_n4_matmul_add_matmul", {c: bundle.logical_by_ctx[c] for c in pins})
  return ora.intermediates_by_ctx


def _run_named_pipe_controls(
  root: Path,
  ctrl_names: Sequence[str],
  arch_spec: Mapping[str, Any],
  seen_inodes: dict[tuple[int, int], Path],
  seen_nonces: dict[str, Path],
  forbidden_nonces: set[str],
) -> dict[str, Any]:
  """Re-verify selected single-stimulus pipe controls with full A/B release & independent oracle."""
  base = root / "architecture/pipe_controls"
  if base.is_symlink():
    raise VerifierError("input_error", f"R6 symlink forbidden for pipe_controls raw dir: {base}")
  if not base.is_dir():
    raise VerifierError("INCOMPLETE", f"missing pipe_controls raw dir: {base}")
  try:
    pc_contract = resolve_arch_oracle_row_contract("pipe_controls", arch_spec)
  except R07R08CheckError as exc:
    raise VerifierError(exc.verdict, str(exc)) from exc
  require_pins = not is_historical_regrade_arch_spec(arch_spec)
  meta = _read_json_strict(base / "case_index.json")
  controls = meta.get("controls", {})
  oracle_cache: dict[tuple[str, str], tuple[dict[str, Any], dict[str, str], dict[int, CuExpected]]] = {}
  ctrl_out: dict[str, Any] = {}
  for cname in ctrl_names:
    ccfg = controls.get(cname)
    if not isinstance(ccfg, Mapping):
      raise VerifierError("INCOMPLETE", f"missing pipe control {cname!r} in pipe_controls/case_index.json")
    n_inst = int(ccfg["instances"])
    gkey = f"n{n_inst}"
    grp_contract = pc_contract["groups"].get(gkey)
    if not isinstance(grp_contract, Mapping) or cname not in grp_contract["controls"]:
      raise VerifierError("FAIL", f"pipe control {cname!r} unregistered or invalid instances={n_inst}")
    base_dir = root / str(ccfg["base_relpath"])
    ctrl_dir = base / str(ccfg["ctrl_subdir"])
    if not ctrl_dir.is_dir():
      raise VerifierError("INCOMPLETE", f"missing control raw dir: {ctrl_dir}")
    slots_by_ctx = {int(k): str(v) for k, v in grp_contract["slots_by_context"].items()}
    got_slots = {int(k): str(v) for k, v in (ccfg.get("slots_by_ctx") or {}).items()}
    if got_slots != slots_by_ctx:
      raise VerifierError("FAIL", f"pipe control {cname}: slots_by_ctx {got_slots} != {slots_by_ctx}")
    exp_outs = tuple(sorted(str(x) for x in grp_contract["output_names"]))
    _check_capture_dir_hygiene(
      ctrl_dir,
      expected_outputs=exp_outs,
      seen_inodes=seen_inodes,
      seen_nonces=seen_nonces,
      forbidden_nonces=forbidden_nonces,
      allow_injected=True,
    )
    rel_spec = _resolve_release_spec(root, ccfg["release_relpath"])
    in_rel = ccfg.get("inputs_relpath")
    cache_key = (gkey, f"{ccfg['release_relpath']}|{in_rel}")
    try:
      if cache_key not in oracle_cache:
        rel_meta = verify_arch_oracle_release_dual_slot(
          root=root,
          label=f"pipe_controls/{cname}",
          instances=n_inst,
          build_key=str(grp_contract["build_key"]),
          contract_spec=grp_contract,
          release_spec=rel_spec,
          require_pins=require_pins,
        )
        raw_inputs, actual_in_shas, _in_origin = load_and_verify_arch_raw_inputs(
          root=root,
          row_root=base,
          label=f"pipe_controls/{cname}",
          arch_spec=arch_spec,
          contract_spec=grp_contract,
          slots_by_context=slots_by_ctx,
          pols_by_slot=rel_meta["pols_by_slot"],
          inputs_relpath=in_rel,
          default_inputs_subdir=f"{gkey}_inputs",
          historical_row_id="pipe_controls",
          historical_sub_id=gkey,
          require_pins=require_pins,
        )
        exp_ctx = eval_arch_workload_oracle(
          str(grp_contract["oracle_kind"]),
          raw_inputs,
          blocks_by_ctx={int(k): int(v) for k, v in grp_contract["blocks_by_context"].items()},
          m=int(grp_contract["m"]),
          n=int(grp_contract["n"]),
          k=int(grp_contract["k"]),
          tk_step=int(grp_contract["tk_step"]),
        )
        oracle_cache[cache_key] = (rel_meta, actual_in_shas, exp_ctx)
      rel_meta, actual_in_shas, expected_by_ctx = oracle_cache[cache_key]
      derived_outs = verify_arch_capture_manifest(
        cap_dir=ctrl_dir,
        label=f"pipe_controls/{cname}",
        target=str(grp_contract["target"]),
        instances=n_inst,
        pins=grp_contract["pins"],
        slots_by_context=slots_by_ctx,
        pols_by_slot=rel_meta["pols_by_slot"],
        elf_by_slot=rel_meta["elf_by_slot"],
        lib_sha=rel_meta["lib_sha"],
        actual_in_shas=actual_in_shas,
        want_outs=exp_outs,
      )
    except R07R08CheckError as exc:
      raise VerifierError(exc.verdict, str(exc)) from exc
    check_normal_vs_passive_non_interference(ctrl_dir / "normal", ctrl_dir / "passive")
    ctrl_num = _verify_cap_outputs_and_flags(
      ctrl_dir,
      label=f"pipe_controls/{cname}",
      expected_by_ctx=expected_by_ctx,
      expected_outputs=derived_outs,
    )
    _verify_arch_capture_returns(
      ctrl_dir,
      instances=n_inst,
      slots_by_ctx=slots_by_ctx,
      slot_elf=_slot_elf_from_release_spec(rel_spec),
      require_falu=False,
      label=f"pipe_controls/{cname}",
    )
    ckind = str(ccfg["control_kind"])
    mkw = {
      "n": n_inst,
      "ctx_slot": int(ccfg.get("ctx_slot", 0)),
      "y0_foff": int(ccfg["y0_foff"]),
      "c0_ev": int(ccfg["c0_ev"]),
      "c1_ev": int(ccfg["c1_ev"]),
    }
    if ckind == "hold_consume_c0_drain":
      pols = rel_meta["pols_by_slot"]
      pool_layout = str(ccfg.get("pool_layout", grp_contract["pool_layout"]))
      cc_diag = cu_pipeline_check.v4_diagnose_full_pool_pipeline(
        ctrl_dir,
        instances=n_inst,
        policies_by_slot=pols,
        slot_by_owner=_slot_by_owner_from_window(ctrl_dir, slots_by_ctx),
        pool_layout=pool_layout,
      )
      if cc_diag["integrity_verdict"] != "PASS":
        raise VerifierError("FAIL", f"Control C {cname} integrity failed: {cc_diag.get('blockers')}")
      if n_inst == 1:
        held_inst = 0
        base_m = _extract_pipe_control_milestones(base_dir, **mkw)
        ctrl_m = _extract_pipe_control_milestones(ctrl_dir, **mkw)
        b_dur = int(base_m["c0_drain_duration"])
        d_dur = int(ctrl_m["c0_drain_duration"])
      else:
        held = _find_held_drain_instance(ctrl_dir, instances=n_inst)
        base_held = _find_held_drain_instance(base_dir, instances=n_inst)
        if held is None or base_held is None:
          raise VerifierError("FAIL", f"Control C {cname}: could not locate held drain instance")
        held_ctx, held_inst, _cnt, d_dur = held
        b_dur = base_held[3]
        held_lslot = int(cc_diag["per_instance_triple_lmd"]["by_instance"][str(held_inst)]["logical_slot"])
        ctrl_m = _extract_pipe_control_milestones(
          ctrl_dir,
          n=n_inst,
          ctx_slot=held_ctx,
          y0_foff=int(ccfg["y0_foff"]),
          c0_ev=4 if held_lslot == 1 else 1,
          c1_ev=5 if held_lslot == 1 else 2,
          c2_chain=5 if held_lslot == 1 else 2,
          c2_ev=6 if held_lslot == 1 else 3,
        )
      md_cnt = len(cc_diag["per_instance_md"]["by_instance"][str(held_inst)]["md_edges"])
      res = cu_pipeline_check.v4_evaluate_delay_control(
        ckind,
        baseline_metrics={"c0_drain_duration": b_dur},
        delayed_metrics={
          "c0_drain_duration": d_dur,
          "md_edges_count": md_cnt,
          "c0_wait_release": ctrl_m["c0_wait_release"],
          "c2_chain_open": ctrl_m["c2_chain_open"],
        },
        **dict(ccfg.get("kwargs", {})),
      )
    else:
      base_m = _extract_pipe_control_milestones(base_dir, **mkw)
      ctrl_m = _extract_pipe_control_milestones(ctrl_dir, **mkw)
      res = cu_pipeline_check.v4_evaluate_delay_control(
        ckind, baseline_metrics=base_m, delayed_metrics=ctrl_m, **dict(ccfg.get("kwargs", {}))
      )
    if res.get("verdict") != "PASS":
      raise VerifierError("FAIL", f"pipe control {cname} failed: {res}")
    ctrl_out[cname] = {"verdict": "PASS", "control_kind": ckind, "instances": n_inst, "numerics": ctrl_num}
  return ctrl_out


def _check_at02b_raw(
  root: Path,
  row_spec: Mapping[str, Any],
  arch_spec: Mapping[str, Any],
  seen_inodes: dict[tuple[int, int], Path],
  seen_nonces: dict[str, Path],
  forbidden_nonces: set[str],
) -> dict[str, Any]:
  """AT-02b: N=1..4 per-VME compute/drain (M∩D) + Control C (hold_drain) on N=1 and N=4."""
  try:
    comp_ref = resolve_composite_row_ref("at02b_v4_per_vme_compute_drain_n1_to_n4", arch_spec)
  except R07R08CheckError as exc:
    raise VerifierError(exc.verdict, str(exc)) from exc
  md_by_target: dict[str, Any] = {}
  for rid, insts in (
    ("triple_lmd_n1", [0]),
    ("triple_lmd_n2_1plus1", [0, 1]),
    ("triple_lmd_n3_2plus1", [0, 1, 2]),
    ("triple_lmd_n4_2plus2", [0, 1, 2, 3]),
  ):
    t_res = _check_triple_lmd_raw(
      root,
      {"id": rid, "raw_relpath": f"architecture/{rid}", "required_instances": insts},
      arch_spec,
      seen_inodes,
      seen_nonces,
      forbidden_nonces,
    )
    md_map = t_res["subcases"]["full_pool"]["md_by_inst"]
    if any(int(v) <= 0 for v in md_map.values()):
      raise VerifierError("FAIL", f"AT-02b {rid}: missing per-instance M∩D witness: {md_map}")
    md_by_target[rid] = md_map
  ctrls = _run_named_pipe_controls(
    root,
    ("ctrl_c_hold_c0_drain_n1", "ctrl_c_hold_c0_drain_n4"),
    arch_spec,
    seen_inodes,
    seen_nonces,
    forbidden_nonces,
  )
  out_res: dict[str, Any] = {"verdict": "PASS", "per_target_md": md_by_target, "control_c": ctrls}
  if comp_ref is not None:
    out_res["referenced_child_rows"] = comp_ref["child_rows"]
    out_res["referenced_control_groups"] = comp_ref.get("control_groups")
  return out_res


def _check_at04_raw(
  root: Path,
  row_spec: Mapping[str, Any],
  arch_spec: Mapping[str, Any],
  seen_inodes: dict[tuple[int, int], Path],
  seen_nonces: dict[str, Path],
  forbidden_nonces: set[str],
) -> dict[str, Any]:
  """AT-04: negative refusal witnesses + positive UCE-before-MOVE (`v4_entry.jsonl`) across N=1..4."""
  # E3 fail-closed: non-historical AT-04 MUST NOT skip at04_control_pins!
  if "at04_control_pins" not in arch_spec and not is_historical_regrade_arch_spec(arch_spec):
    raise VerifierError(
      "input_error",
      "strict registration required for AT-04: missing architecture_scope.at04_control_pins "
      f"(fail-open skip forbidden outside published r3 digest "
      f"{HISTORICAL_PUBLISHED_R3_WITNESS_SHA256[:12]}...)",
    )
  ref_res = _check_refusal_evidence(root, row_spec, arch_spec, seen_inodes, seen_nonces, forbidden_nonces)
  at04_pins_res: dict[str, Any] | None = None
  if "at04_control_pins" in arch_spec:
    try:
      at04_pins_res = verify_at04_control_pins(root, arch_spec["at04_control_pins"])
    except R07R08CheckError as exc:
      raise VerifierError(exc.verdict, str(exc)) from exc
  entry_by_n: dict[str, Any] = {}
  for n_inst in (1, 2, 3, 4):
    cap_dir = root / f"architecture/at01_v4_single_ctx_multi_vme/n{n_inst}"
    win = _read_json_strict(cap_dir / "passive/window.json")
    last_edge = int(win["status"]["0"]["posedge_count"])
    entries, _stores = read_v4_entry(
      cap_dir / "passive/probe/v4_entry.jsonl", instances=n_inst, last_edge=last_edge
    )
    if not entries:
      raise VerifierError("FAIL", f"AT-04 cu_c2_n{n_inst}: empty v4_entry.jsonl")
    first_start = min((int(r["edge"]) for r in entries if int(r["start"]) != 0), default=None)
    first_mfe = min((int(r["edge"]) for r in entries if int(r["mfe_fire"]) != 0), default=None)
    bad_rows = [
      r for r in entries if int(r["legacy"]) != 0 or int(r["unwired"]) != 0 or int(r["perturb"]) != 0
    ]
    if first_start is None or first_mfe is None or first_start > first_mfe or bad_rows:
      raise VerifierError(
        "FAIL",
        f"AT-04 n{n_inst}: UCE-before-MOVE (start={first_start}, mfe={first_mfe}, bad={len(bad_rows)})",
      )
    entry_by_n[f"cu_c2_n{n_inst}"] = {
      "first_start": first_start,
      "first_mfe_fire": first_mfe,
      "rows": len(entries),
    }
  out_at04: dict[str, Any] = {
    "verdict": "PASS",
    "refusal_count": ref_res["refusal_count"],
    "refusals": ref_res["refusals"],
    "positive_uce_before_move_n1_to_n4": entry_by_n,
  }
  if at04_pins_res is not None:
    out_at04["at04_control_pins"] = at04_pins_res
  return out_at04


def _check_at05_raw(
  root: Path,
  row_spec: Mapping[str, Any],
  arch_spec: Mapping[str, Any],
  seen_inodes: dict[tuple[int, int], Path],
  seen_nonces: dict[str, Path],
  forbidden_nonces: set[str],
) -> dict[str, Any]:
  """AT-05: Controls E & F on N=1 and N=4 + 3-leg narrowed END scope (`repair_p1_05`)."""
  try:
    comp_ref = resolve_composite_row_ref("at05_v4_subregion_pipeline_and_visibility", arch_spec)
  except R07R08CheckError as exc:
    raise VerifierError(exc.verdict, str(exc)) from exc
  ctrls = _run_named_pipe_controls(
    root,
    (
      "ctrl_e_delay_write_y0_n1",
      "ctrl_f_delay_write_final_y_n1",
      "ctrl_e_delay_write_y0_n4",
      "ctrl_f_delay_write_final_y_n4",
    ),
    arch_spec,
    seen_inodes,
    seen_nonces,
    forbidden_nonces,
  )
  p105 = _check_repair_p1_05_raw(
    root,
    {
      "id": "repair_p1_05_narrowed_end_scope",
      "raw_relpath": "architecture/repair_p1_05_narrowed_end_scope",
    },
    arch_spec,
    seen_inodes,
    seen_nonces,
    forbidden_nonces,
  )
  out_res: dict[str, Any] = {"verdict": "PASS", "controls_ef": ctrls, "end_scope_3legs": p105}
  if comp_ref is not None:
    out_res["referenced_child_rows"] = comp_ref["child_rows"]
    out_res["referenced_control_groups"] = comp_ref.get("control_groups")
  return out_res


def _check_at05a_raw(
  root: Path,
  row_spec: Mapping[str, Any],
  arch_spec: Mapping[str, Any],
  seen_inodes: dict[tuple[int, int], Path],
  seen_nonces: dict[str, Path],
  forbidden_nonces: set[str],
) -> dict[str, Any]:
  """AT-05a: N=1..4 Level-1 double-buffer + per-instance triple LMD + Control B on N=1 and N=4."""
  try:
    comp_ref = resolve_composite_row_ref("at05a_v4_two_level_double_buffer_and_triple_lmd", arch_spec)
  except R07R08CheckError as exc:
    raise VerifierError(exc.verdict, str(exc)) from exc
  lmd_by_target: dict[str, Any] = {}
  for rid, insts in (
    ("triple_lmd_n1", [0]),
    ("triple_lmd_n2_1plus1", [0, 1]),
    ("triple_lmd_n3_2plus1", [0, 1, 2]),
    ("triple_lmd_n4_2plus2", [0, 1, 2, 3]),
  ):
    t_res = _check_triple_lmd_raw(
      root,
      {"id": rid, "raw_relpath": f"architecture/{rid}", "required_instances": insts},
      arch_spec,
      seen_inodes,
      seen_nonces,
      forbidden_nonces,
    )
    sub = t_res["subcases"]["full_pool"]
    if sub["l1_verdict"] != "PASS" or any(int(v) <= 0 for v in sub["triple_by_inst"].values()):
      raise VerifierError("FAIL", f"AT-05a {rid}: L1/triple-LMD check failed: {sub}")
    lmd_by_target[rid] = sub["triple_by_inst"]
  ctrls = _run_named_pipe_controls(
    root,
    ("ctrl_b_hold_c0_mac_n1", "ctrl_b_hold_c0_mac_n4"),
    arch_spec,
    seen_inodes,
    seen_nonces,
    forbidden_nonces,
  )
  out_res: dict[str, Any] = {"verdict": "PASS", "per_target_triple_lmd": lmd_by_target, "control_b": ctrls}
  if comp_ref is not None:
    out_res["referenced_child_rows"] = comp_ref["child_rows"]
    out_res["referenced_control_groups"] = comp_ref.get("control_groups")
  return out_res


def _check_at01_raw(
  root: Path,
  row_spec: Mapping[str, Any],
  arch_spec: Mapping[str, Any],
  seen_inodes: dict[tuple[int, int], Path],
  seen_nonces: dict[str, Path],
  forbidden_nonces: set[str],
) -> dict[str, Any]:
  base = root / str(row_spec["raw_relpath"])
  if base.is_symlink():
    raise VerifierError("input_error", f"R6 symlink forbidden for AT-01 raw directory: {base}")
  if not base.is_dir():
    raise VerifierError("INCOMPLETE", f"missing AT-01 raw directory: {base}")
  try:
    contract = resolve_arch_oracle_row_contract("at01_v4_single_ctx_multi_vme", arch_spec)
  except R07R08CheckError as exc:
    raise VerifierError(exc.verdict, str(exc)) from exc
  require_pins = not is_historical_regrade_arch_spec(arch_spec)
  meta = _read_json_strict(base / "case_index.json")
  raw_targets = meta.get("targets")
  if not isinstance(raw_targets, Mapping):
    raise VerifierError("FAIL", f"AT-01 case_index.json missing targets mapping: {base}")
  res_n: dict[str, Any] = {}
  for n in (1, 2, 3, 4):
    key = f"n{n}"
    t_contract = contract["targets"][key]
    cfg = raw_targets.get(key)
    if not isinstance(cfg, Mapping) or not cfg.get("release_relpath"):
      raise VerifierError("FAIL", f"AT-01 case_index.json missing target {key!r} release_relpath")
    sdir = base / key
    rel_spec = _resolve_release_spec(root, cfg["release_relpath"])
    slots_by_ctx = {int(k): str(v) for k, v in t_contract["slots_by_context"].items()}
    exp_outs = tuple(sorted(str(x) for x in t_contract["output_names"]))
    _check_capture_dir_hygiene(
      sdir,
      expected_outputs=exp_outs,
      seen_inodes=seen_inodes,
      seen_nonces=seen_nonces,
      forbidden_nonces=forbidden_nonces,
    )
    try:
      rel_meta = verify_arch_oracle_release_dual_slot(
        root=root,
        label=f"AT-01/{key}",
        instances=n,
        build_key=str(t_contract["build_key"]),
        contract_spec=t_contract,
        release_spec=rel_spec,
        require_pins=require_pins,
      )
      raw_inputs, actual_in_shas, _in_origin = load_and_verify_arch_raw_inputs(
        root=root,
        row_root=base,
        label=f"AT-01/{key}",
        arch_spec=arch_spec,
        contract_spec=t_contract,
        slots_by_context=slots_by_ctx,
        pols_by_slot=rel_meta["pols_by_slot"],
        inputs_relpath=cfg.get("inputs_relpath"),
        default_inputs_subdir=f"{key}_inputs",
        historical_row_id="at01_v4_single_ctx_multi_vme",
        historical_sub_id=key,
        require_pins=require_pins,
      )
      derived_outs = verify_arch_capture_manifest(
        cap_dir=sdir,
        label=f"AT-01/{key}",
        target=str(t_contract["target"]),
        instances=n,
        pins=t_contract["pins"],
        slots_by_context=slots_by_ctx,
        pols_by_slot=rel_meta["pols_by_slot"],
        elf_by_slot=rel_meta["elf_by_slot"],
        lib_sha=rel_meta["lib_sha"],
        actual_in_shas=actual_in_shas,
        want_outs=exp_outs,
      )
    except R07R08CheckError as exc:
      raise VerifierError(exc.verdict, str(exc)) from exc

    pols = rel_meta["pols_by_slot"]
    exp_sim = int(t_contract["expected_max_sim"])
    diag = cu_multi_check.v4_diagnose_concurrent_mac_capture(
      sdir,
      instances=n,
      policies_by_slot=pols,
      slot_by_owner=_slot_by_owner_from_window(sdir, slots_by_ctx),
      topology=str(t_contract["topology"]),
      injected=False,
      task_limit=int(t_contract["task_limit"]),
    )
    if diag["integrity_verdict"] != "PASS" or diag["capability_verdict"] != "PASS":
      raise VerifierError("FAIL", f"AT-01 {key} failed: {diag.get('blockers')}")
    if int(diag["concurrency"]["max_simultaneous_mac_instances"]) != exp_sim:
      raise VerifierError(
        "FAIL", f"AT-01 {key}: max_sim={diag['concurrency']['max_simultaneous_mac_instances']} != {exp_sim}"
      )
    expected_by_ctx = eval_arch_workload_oracle(
      str(t_contract["oracle_kind"]),
      raw_inputs,
      k_chains_by_ctx={
        int(k): tuple(int(x) for x in v) for k, v in t_contract["k_chains_by_context"].items()
      },
      m=int(t_contract["m"]),
      n=int(t_contract["n"]),
      tk_step=int(t_contract["tk_step"]),
    )
    t_num = _verify_cap_outputs_and_flags(
      sdir, label=f"AT-01/{key}", expected_by_ctx=expected_by_ctx, expected_outputs=derived_outs
    )
    _verify_arch_capture_returns(
      sdir,
      instances=n,
      slots_by_ctx=slots_by_ctx,
      slot_elf=_slot_elf_from_release_spec(rel_spec),
      require_falu=True,
      label=f"AT-01/{key}",
    )
    res_n[key] = {"verdict": "PASS", "max_sim": exp_sim, "numerics": t_num}
  ref_res = _check_refusal_evidence(
    root,
    {"id": "at01_n2_refusal", "raw_relpath": f"{row_spec['raw_relpath']}/refusals"},
    arch_spec,
    seen_inodes,
    seen_nonces,
    forbidden_nonces,
  )
  return {"verdict": "PASS", "targets": res_n, "n2_refusal": ref_res}


def _check_at02_raw(
  root: Path,
  row_spec: Mapping[str, Any],
  arch_spec: Mapping[str, Any],
  seen_inodes: dict[tuple[int, int], Path],
  seen_nonces: dict[str, Path],
  forbidden_nonces: set[str],
) -> dict[str, Any]:
  """AT-02 umbrella: verify N=4 2+2 FOUR_MAC + N=2 (1+1) & N=3 (2+1) pool contention raw streams."""
  try:
    comp_ref = resolve_composite_row_ref("at02_v4_pool_contention_and_four_mac", arch_spec)
  except R07R08CheckError as exc:
    raise VerifierError(exc.verdict, str(exc)) from exc
  fm = _check_four_mac_raw(root, row_spec, arch_spec, seen_inodes, seen_nonces, forbidden_nonces)
  n2 = _check_triple_lmd_raw(
    root,
    {
      "id": "triple_lmd_n2_1plus1",
      "raw_relpath": "architecture/triple_lmd_n2_1plus1",
      "required_instances": [0, 1],
    },
    arch_spec,
    seen_inodes,
    seen_nonces,
    forbidden_nonces,
  )
  n3 = _check_triple_lmd_raw(
    root,
    {
      "id": "triple_lmd_n3_2plus1",
      "raw_relpath": "architecture/triple_lmd_n3_2plus1",
      "required_instances": [0, 1, 2],
    },
    arch_spec,
    seen_inodes,
    seen_nonces,
    forbidden_nonces,
  )
  out_res: dict[str, Any] = {
    "verdict": "PASS",
    "n4_four_mac": fm,
    "n2_1plus1": n2["verdict"],
    "n3_2plus1": n3["verdict"],
  }
  if comp_ref is not None:
    out_res["referenced_child_rows"] = comp_ref["child_rows"]
  return out_res


def validate_g1_gate_report(
  doc: Mapping[str, Any], *, want_scope: str | None, expected_cu_seal: str | None = None, label: str = "G1"
) -> dict[str, Any]:
  """R11: Shared authoritative G1 / G1 --scope cu gate validator bound to `gates.REQUIRED_G1_CHECKS`."""
  if doc.get("schema") != "cn_gate/v1" or doc.get("stage") != "G1":
    raise VerifierError(
      "FAIL", f"{label}: invalid schema={doc.get('schema')!r} or stage={doc.get('stage')!r}"
    )
  if doc.get("pass") is not True or doc.get("exit_code") != 0:
    raise VerifierError(
      "FAIL",
      f"{label}: gate did not pass cleanly (pass={doc.get('pass')!r}, exit={doc.get('exit_code')!r})",
    )
  got_scope = doc.get("scope")
  if want_scope is None and got_scope is not None:
    raise VerifierError("FAIL", f"{label}: plain G1 unexpectedly carries scope={got_scope!r}")
  if want_scope is not None and got_scope != want_scope:
    raise VerifierError("FAIL", f"{label}: expected scope={want_scope!r}, got {got_scope!r}")
  checks = doc.get("checks")
  if not isinstance(checks, list) or not checks:
    raise VerifierError("FAIL", f"{label}: missing or empty checks list")

  expected_names = {"gate.spec", *REQUIRED_G1_CHECKS.keys()}
  if want_scope == "cu":
    expected_names.add("cu.seal")
  seen_names: list[str] = []
  by_name: dict[str, Mapping[str, Any]] = {}
  for c in checks:
    if not isinstance(c, Mapping):
      raise VerifierError("FAIL", f"{label}: non-mapping check entry {c!r}")
    cname = str(c.get("check", ""))
    if not cname or cname in by_name:
      raise VerifierError("FAIL", f"{label}: missing or duplicate check name {cname!r}")
    if c.get("ok") is not True:
      raise VerifierError("FAIL", f"{label}: check {cname!r} ok != True ({c!r})")
    seen_names.append(cname)
    by_name[cname] = c
  if set(seen_names) != expected_names or len(seen_names) != len(expected_names):
    raise VerifierError(
      "FAIL",
      f"{label}: check set mismatch vs authoritative REQUIRED_G1_CHECKS: "
      f"missing={sorted(expected_names - set(seen_names))}, "
      f"extra={sorted(set(seen_names) - expected_names)}",
    )
  cu_seal_detail: str | None = None
  if want_scope == "cu":
    cu_seal_detail = str(by_name["cu.seal"].get("detail", ""))
    if len(cu_seal_detail) < 64:
      raise VerifierError("FAIL", f"{label}: invalid cu.seal detail {cu_seal_detail!r}")
    if expected_cu_seal and str(expected_cu_seal) not in cu_seal_detail:
      raise VerifierError(
        "FAIL", f"{label}: cu.seal detail {cu_seal_detail!r} missing expected seal {expected_cu_seal!r}"
      )
    if "0" * 64 in cu_seal_detail:
      raise VerifierError("FAIL", f"{label}: all-zero cu.seal detail rejected ({cu_seal_detail!r})")
  return {
    "checks_count": len(seen_names),
    "scope": "default" if want_scope is None else want_scope,
    "cu_seal_detail": cu_seal_detail,
  }


@functools.lru_cache(maxsize=1)
def _legacy_cs1_matmul_oracle() -> dict[int, tuple[bytes, int, int]]:
  """Independent pure-integer C047 oracle for segregated legacy `cs1_c2` `matmul_kblock` (R11)."""
  from hardware.coral_nexus.verification.oracle import vme_dual_context_scenarios as vdual

  doc = vdual.build_dual_document()
  out: dict[int, tuple[bytes, int, int]] = {}
  for c in (0, 1):
    eb = doc["expected_blob"][f"ctx{c}"]
    out[c] = (
      bytes.fromhex(str(eb["output_bf16_hex"])),
      int(eb["vme_flags_delta"]),
      int(eb["rvv_flags_delta"]),
    )
  return out


@functools.lru_cache(maxsize=1)
def _legacy_cs1_rvv_oracle() -> dict[str, tuple[bytes, int, dict[str, int]]]:
  """Independent pure-integer W5 RVV oracle for segregated legacy `cs1_c2` 12-case smoke (R11)."""
  from hardware.coral_nexus.verification.oracle import rvv_kernel_scenarios as wrvv

  doc = wrvv.build_scenario_document()
  cases_by_name = {str(c["name"]): c for c in doc["cases"]}
  out: dict[str, tuple[bytes, int, dict[str, int]]] = {}
  for cname, eb in doc["expected_blob"].items():
    cinfo = cases_by_name[cname]
    exp_wit = wrvv.witness_for(str(cinfo["family"]), int(cinfo["n"]), variant=str(cinfo["variant"]))
    out[str(cname)] = (
      bytes.fromhex(str(eb["output_bf16_hex"])),
      int(eb["rvv_flags_delta"]),
      {str(k): int(v) for k, v in exp_wit.items()},
    )
  return out


def _check_legacy_cs1_matmul_raw(
  root: Path,
  row_spec: Mapping[str, Any],
  arch_spec: Mapping[str, Any],
  seen_inodes: dict[tuple[int, int], Path],
  seen_nonces: dict[str, Path],
  forbidden_nonces: set[str],
) -> dict[str, Any]:
  """Verify segregated legacy `cs1_c2` `matmul_dual_onetile` incl. dual-slot package & raw outputs (R11)."""
  try:
    leg_c = resolve_legacy_row_contract("legacy_reg_cs1_matmul_dual", arch_spec)
  except R07R08CheckError as exc:
    raise VerifierError(exc.verdict, str(exc)) from exc
  if leg_c is not None:
    cfg_cs1 = root / "configs/cs1_c2.yaml"
    if cfg_cs1.is_symlink():
      raise VerifierError("input_error", f"legacy cs1_c2 matmul: symlink forbidden for {cfg_cs1}")
    if not cfg_cs1.is_file():
      raise VerifierError("INCOMPLETE", f"legacy cs1_c2 matmul: missing {cfg_cs1}")
    if _sha256_file(cfg_cs1) != leg_c["config_sha256"]:
      raise VerifierError("input_error", "legacy cs1_c2 matmul: configs/cs1_c2.yaml sha256 != witness pin")
    try:
      verify_legacy_cs1_package_ab(
        root / "architecture/legacy/packages_cs1_matmul" / str(leg_c["package_name"]),
        root_resolved=root.resolve(),
        pin=leg_c["package"],
        label="legacy_cs1_matmul/matmul_kblock",
      )
    except RowContractError as exc:
      raise VerifierError(exc.verdict, str(exc)) from exc

  base = root / str(row_spec["raw_relpath"])
  lib_sha = _sha256_file(root / "builds_sync/cs1_c2_vme/libcn_cosim.so")
  out: dict[str, Any] = {}
  output_hashes_by_mode: dict[str, dict[int, str]] = {}
  for mode, ctxs in (("ctx0", (0,)), ("ctx1", (1,)), ("dual", (0, 1))):
    mdir = base / mode
    for fname in ("manifest.json", "report.json", "run_end.json", "retirements.jsonl"):
      _check_regular_no_alias(mdir / fname, seen_inodes, f"legacy_cs1_matmul/{mode}/{fname}")
    man = _read_json_strict(mdir / "manifest.json")
    rep = _read_json_strict(mdir / "report.json")
    end = _read_json_strict(mdir / "run_end.json")
    if man.get("library_sha256") != lib_sha:
      raise VerifierError("input_error", f"legacy cs1_c2 matmul/{mode}: library sha mismatch vs cs1_c2_vme")
    if leg_c is not None:
      exec_slot = str(leg_c["executed_slot"])
      want_slot_pin = leg_c["package"]["slots"][exec_slot]
      if man.get("config_sha256") != leg_c["config_sha256"]:
        raise VerifierError("input_error", f"legacy cs1_c2 matmul/{mode}: manifest config_sha256 != pin")
      if man.get("image_sha256") != want_slot_pin["elf_sha256"]:
        raise VerifierError("input_error", f"legacy cs1_c2 matmul/{mode}: manifest image_sha256 != pin")
      if man.get("package_hash") != want_slot_pin["package_hash"]:
        raise VerifierError("input_error", f"legacy cs1_c2 matmul/{mode}: manifest package_hash != pin")
      man_roles = man.get("roles")
      if not isinstance(man_roles, list) or len(man_roles) != len(ctxs):
        raise VerifierError("input_error", f"legacy cs1_c2 matmul/{mode}: manifest roles mismatch")
      roles_by_ctx = {int(r["context"]): r for r in man_roles if isinstance(r, Mapping) and "context" in r}
      for c in ctxs:
        role_in = (roles_by_ctx.get(c) or {}).get("inputs")
        want_in = leg_c["input_sha256"][f"ctx{c}"]
        if not isinstance(role_in, Mapping) or dict(role_in) != dict(want_in):
          raise VerifierError(
            "input_error",
            f"legacy cs1_c2 matmul/{mode} ctx{c}: manifest inputs {role_in!r} != witness pin {want_in!r}",
          )
    if rep.get("verdict") != "PASS" or end.get("verdict") != "PASS":
      raise VerifierError("FAIL", f"legacy cs1_c2 matmul/{mode}: verdict != PASS")
    if (
      rep.get("credit_ok") is not True
      or rep.get("seq_closed") is not True
      or rep.get("sequencer_faulted") is not False
      or rep.get("reset_stage") != "IDLE"
      or rep.get("failures")
      or rep.get("fault_records")
      or rep.get("residual_pending")
      or rep.get("unclosed")
    ):
      raise VerifierError("FAIL", f"legacy cs1_c2 matmul/{mode}: report closure/credit/fault check failed")
    if end.get("manifest_sha256") != _sha256_file(mdir / "manifest.json") or end.get(
      "report_sha256"
    ) != _sha256_file(mdir / "report.json"):
      raise VerifierError("FAIL", f"legacy cs1_c2 matmul/{mode}: run_end.json manifest/report sha mismatch")
    ret_sha = _sha256_file(mdir / "retirements.jsonl")
    if rep.get("retirements_sha256") != ret_sha:
      raise VerifierError("FAIL", f"legacy cs1_c2 matmul/{mode}: retirements.jsonl sha mismatch")
    rep_outs = rep.get("outputs")
    if not isinstance(rep_outs, Mapping):
      raise VerifierError("FAIL", f"legacy cs1_c2 matmul/{mode}: missing report.outputs")
    rep_roles = rep.get("roles")
    if not isinstance(rep_roles, Mapping):
      raise VerifierError("FAIL", f"legacy cs1_c2 matmul/{mode}: missing report.roles")
    matmul_oracle = _legacy_cs1_matmul_oracle()
    mode_shas: dict[int, str] = {}
    for c in ctxs:
      yp = mdir / f"output_ctx{c}.bin"
      if not yp.is_file():
        raise VerifierError("INCOMPLETE", f"legacy cs1_c2 matmul/{mode}: missing output_ctx{c}.bin")
      _check_regular_no_alias(yp, seen_inodes, f"legacy_cs1_matmul/{mode}/output_ctx{c}.bin")
      got_bytes = yp.read_bytes()
      exp_bytes, exp_vme_f, exp_rvv_f = matmul_oracle[c]
      if got_bytes != exp_bytes:
        first_diff = next(
          (i for i, (a, b) in enumerate(zip(got_bytes, exp_bytes, strict=False)) if a != b),
          min(len(got_bytes), len(exp_bytes)),
        )
        raise VerifierError(
          "FAIL",
          f"legacy cs1_c2 matmul/{mode}: independent oracle mismatch for ctx{c} at byte {first_diff} "
          f"(got {len(got_bytes)}B vs expected {len(exp_bytes)}B)",
        )
      got_sha = hashlib.sha256(got_bytes).hexdigest()
      cout = rep_outs.get(f"ctx{c}")
      if not isinstance(cout, Mapping):
        raise VerifierError("FAIL", f"legacy cs1_c2 matmul/{mode}: missing report.outputs.ctx{c}")
      if got_sha != str(cout.get("actual_output_sha256")) or got_sha != str(
        cout.get("expected_output_sha256")
      ):
        raise VerifierError(
          "FAIL", f"legacy cs1_c2 matmul/{mode}: output_ctx{c}.bin sha256 {got_sha} != report {cout}"
        )
      crole = rep_roles.get(f"ctx{c}")
      if not isinstance(crole, Mapping):
        raise VerifierError("FAIL", f"legacy cs1_c2 matmul/{mode}: missing report.roles.ctx{c}")
      obs_flags = crole.get("observed_flags")
      if (
        not isinstance(obs_flags, Mapping)
        or int(obs_flags.get("vme", -1)) != exp_vme_f
        or int(obs_flags.get("rvv", -1)) != exp_rvv_f
      ):
        raise VerifierError(
          "FAIL",
          f"legacy cs1_c2 matmul/{mode}: independent oracle flag mismatch for ctx{c}: "
          f"got {obs_flags} != expected {{'vme': {exp_vme_f}, 'rvv': {exp_rvv_f}}}",
        )
      mode_shas[c] = got_sha
    output_hashes_by_mode[mode] = mode_shas
    out[mode] = {
      "verdict": "PASS",
      "retirements_sha256": ret_sha,
      "output_sha256": {f"ctx{c}": s for c, s in sorted(mode_shas.items())},
    }
  if (
    output_hashes_by_mode["dual"][0] != output_hashes_by_mode["ctx0"][0]
    or output_hashes_by_mode["dual"][1] != output_hashes_by_mode["ctx1"][1]
  ):
    raise VerifierError("FAIL", "legacy cs1_c2 matmul: dual outputs diverged from single ctx0/ctx1")
  return {"verdict": "PASS", "segregated_legacy": True, "satisfies_v4_row": False, "modes": out}


def _check_legacy_cs1_rvv_raw(
  root: Path,
  row_spec: Mapping[str, Any],
  arch_spec: Mapping[str, Any],
  seen_inodes: dict[tuple[int, int], Path],
  seen_nonces: dict[str, Path],
  forbidden_nonces: set[str],
) -> dict[str, Any]:
  """Verify legacy `cs1_c2` `w5_rvv_smoke` (12 cases) incl. dual-slot pkgs & raw outputs (R11)."""
  try:
    leg_c = resolve_legacy_row_contract("legacy_reg_cs1_rvv_smoke", arch_spec)
  except R07R08CheckError as exc:
    raise VerifierError(exc.verdict, str(exc)) from exc
  if leg_c is not None:
    cfg_cs1 = root / "configs/cs1_c2.yaml"
    if cfg_cs1.is_symlink():
      raise VerifierError("input_error", f"legacy cs1_c2 rvv: symlink forbidden for {cfg_cs1}")
    if not cfg_cs1.is_file():
      raise VerifierError("INCOMPLETE", f"legacy cs1_c2 rvv: missing {cfg_cs1}")
    if _sha256_file(cfg_cs1) != leg_c["config_sha256"]:
      raise VerifierError("input_error", "legacy cs1_c2 rvv: configs/cs1_c2.yaml sha256 != witness pin")

  base = root / str(row_spec["raw_relpath"])
  lib_sha = _sha256_file(root / "builds_sync/cs1_c2_vme/libcn_cosim.so")
  expected_cases = (
    "add",
    "add_tail",
    "relu",
    "relu_tail",
    "pow",
    "pow_tail",
    "reduce_sum",
    "reduce_sum_tail",
    "rope",
    "rope_tail",
    "packing",
    "packing_tail",
  )
  out: dict[str, Any] = {}
  for cname in expected_cases:
    cdir = base / cname
    for fname in ("manifest.json", "report.json", "run_end.json", "retirements.jsonl", "output.bin"):
      _check_regular_no_alias(cdir / fname, seen_inodes, f"legacy_cs1_rvv/{cname}/{fname}")
    man = _read_json_strict(cdir / "manifest.json")
    rep = _read_json_strict(cdir / "report.json")
    end = _read_json_strict(cdir / "run_end.json")
    if man.get("library_sha256") != lib_sha:
      raise VerifierError("input_error", f"legacy cs1_c2 rvv/{cname}: library sha mismatch vs cs1_c2_vme")
    if leg_c is not None:
      cpin = leg_c["cases"][cname]
      try:
        verify_legacy_cs1_package_ab(
          root / "architecture/legacy/packages_cs1_rvv" / str(cpin["package_dir"]),
          root_resolved=root.resolve(),
          pin=cpin["package"],
          label=f"legacy_cs1_rvv/{cname}",
        )
      except RowContractError as exc:
        raise VerifierError(exc.verdict, str(exc)) from exc
      exec_slot = str(cpin["executed_slot"])
      want_slot = cpin["package"]["slots"][exec_slot]
      if man.get("config_sha256") != leg_c["config_sha256"]:
        raise VerifierError("input_error", f"legacy cs1_c2 rvv/{cname}: manifest config_sha256 != pin")
      if man.get("image_sha256") != want_slot["elf_sha256"]:
        raise VerifierError("input_error", f"legacy cs1_c2 rvv/{cname}: manifest image_sha256 != pin")
      if man.get("package_hash") != want_slot["package_hash"]:
        raise VerifierError("input_error", f"legacy cs1_c2 rvv/{cname}: manifest package_hash != pin")
      man_in = man.get("inputs")
      if not isinstance(man_in, Mapping) or dict(man_in) != dict(cpin["input_sha256"]):
        raise VerifierError(
          "input_error",
          f"legacy cs1_c2 rvv/{cname}: manifest inputs {man_in!r} != witness pin {cpin['input_sha256']!r}",
        )
    if rep.get("verdict") != "PASS" or end.get("verdict") != "PASS":
      raise VerifierError("FAIL", f"legacy cs1_c2 rvv/{cname}: verdict != PASS")
    if (
      rep.get("credit_ok") is not True
      or rep.get("seq_closed") is not True
      or rep.get("sequencer_faulted") is not False
      or rep.get("reset_stage") != "IDLE"
      or rep.get("failures")
      or rep.get("fault_records")
      or rep.get("residual_pending")
      or rep.get("unclosed")
      or rep.get("unverified_guards")
    ):
      raise VerifierError("FAIL", f"legacy cs1_c2 rvv/{cname}: report closure/credit/guard check failed")
    rvv_oracle = _legacy_cs1_rvv_oracle()
    exp_bytes, exp_rvv_f, exp_wit = rvv_oracle[cname]
    if (
      int(rep.get("observed_ledger", -1)) != exp_rvv_f
      or int(rep.get("expected_rvv_flags", -2)) != exp_rvv_f
    ):
      raise VerifierError(
        "FAIL",
        f"legacy cs1_c2 rvv/{cname}: independent oracle flag mismatch: "
        f"observed={rep.get('observed_ledger')} report_expected={rep.get('expected_rvv_flags')} "
        f"oracle={exp_rvv_f}",
      )
    if rep.get("witness_counts") != exp_wit or rep.get("expected_witness") != exp_wit:
      raise VerifierError(
        "FAIL",
        f"legacy cs1_c2 rvv/{cname}: independent oracle witness mismatch: "
        f"got={rep.get('witness_counts')} oracle={exp_wit}",
      )
    if end.get("manifest_sha256") != _sha256_file(cdir / "manifest.json") or end.get(
      "report_sha256"
    ) != _sha256_file(cdir / "report.json"):
      raise VerifierError("FAIL", f"legacy cs1_c2 rvv/{cname}: run_end.json manifest/report sha mismatch")
    ret_sha = _sha256_file(cdir / "retirements.jsonl")
    if rep.get("retirements_sha256") != ret_sha:
      raise VerifierError("FAIL", f"legacy cs1_c2 rvv/{cname}: retirements.jsonl sha mismatch")
    got_bytes = (cdir / "output.bin").read_bytes()
    if got_bytes != exp_bytes:
      first_diff = next(
        (i for i, (a, b) in enumerate(zip(got_bytes, exp_bytes, strict=False)) if a != b),
        min(len(got_bytes), len(exp_bytes)),
      )
      raise VerifierError(
        "FAIL",
        f"legacy cs1_c2 rvv/{cname}: independent oracle mismatch on output.bin at byte {first_diff} "
        f"(got {len(got_bytes)}B vs expected {len(exp_bytes)}B)",
      )
    out_sha = hashlib.sha256(got_bytes).hexdigest()
    if out_sha != str(rep.get("actual_output_sha256")) or out_sha != str(rep.get("expected_output_sha256")):
      raise VerifierError(
        "FAIL",
        f"legacy cs1_c2 rvv/{cname}: output.bin sha256 {out_sha} != report "
        f"({rep.get('actual_output_sha256')}, {rep.get('expected_output_sha256')})",
      )
    out[cname] = {
      "verdict": "PASS",
      "retirements_sha256": ret_sha,
      "output_sha256": out_sha,
      "rvv_flags": int(rep["observed_ledger"]),
    }
  return {"verdict": "PASS", "segregated_legacy": True, "satisfies_v4_row": False, "cases": out}


def _check_legacy_r5_isolation_raw(
  root: Path,
  row_spec: Mapping[str, Any],
  arch_spec: Mapping[str, Any],
  seen_inodes: dict[tuple[int, int], Path],
  seen_nonces: dict[str, Path],
  forbidden_nonces: set[str],
) -> dict[str, Any]:
  """Verify segregated R5/v1/v2 isolation across `cu_c2_n1..4` via offline readbacks & transcripts."""
  try:
    r5_c = resolve_legacy_row_contract("legacy_reg_r5_v3_and_v1_v2_packages", arch_spec)
  except R07R08CheckError as exc:
    raise VerifierError(exc.verdict, str(exc)) from exc
  if r5_c is not None:
    for ck in ("cu_c2_n1", "cu_c2_n4"):
      cfg_p = root / f"configs/{ck}.yaml"
      if cfg_p.is_symlink():
        raise VerifierError("input_error", f"legacy R5 isolation: symlink forbidden for {cfg_p}")
      if not cfg_p.is_file():
        raise VerifierError("INCOMPLETE", f"legacy R5 isolation: missing {cfg_p}")
      if _sha256_file(cfg_p) != r5_c["config_sha256"][ck]:
        raise VerifierError("input_error", f"legacy R5 isolation: configs/{ck}.yaml sha256 != witness pin")
  base = root / str(row_spec["raw_relpath"])
  iso_p = base / "isolation_report.json"
  _check_regular_no_alias(iso_p, seen_inodes, "legacy_r5_isolation/isolation_report.json")
  iso = _read_json_strict(iso_p)
  for n in (1, 2, 3, 4):
    rb = _read_json_strict(root / f"builds_sync/v4_n{n}/cu_exec_v4_n{n}_readback.json")
    syms = rb.get("symbols", {})
    for leg_sym in (
      "bp_cu_exec_bind_v1",
      "bp_cu_exec_attach_v1",
      "bp_cu_exec_bind_v3",
      "bp_cu_exec_attach_v3",
    ):
      if syms.get(leg_sym, {}).get("refused_rc") != 4:
        raise VerifierError("FAIL", f"v4_n{n} readback missing CN_ERR_ABI(4) refusal for {leg_sym}")
  for n in (1, 2):
    rb_r5 = _read_json_strict(root / f"builds_sync/r5_n{n}/cu_exec_r5_n{n}_readback.json")
    if rb_r5.get("caps", {}).get("version") != 3:
      raise VerifierError("FAIL", f"r5_n{n} readback version != 3")
  if iso.get("verdict") != "PASS":
    raise VerifierError("FAIL", f"legacy R5/v1/v2 isolation verdict != PASS: {iso}")
  cov_targets = set(iso.get("targets_covered", ()))
  if cov_targets != {"cu_c2_n1", "cu_c2_n2", "cu_c2_n3", "cu_c2_n4"}:
    raise VerifierError("FAIL", f"legacy R5/v1/v2 isolation missing targets: {cov_targets}")

  # Pure-Python offline v3/v4 mixed & downgrade rejection replays (CONCERN-3)
  from pipeline_validator.package.cu_policy_contract import validate_r5_policy

  pow_pkg = _read_json_strict(root / "packages/cu_n4_pow/A/package.json")
  pow_k = pow_pkg["binding_manifest"]["kernels"][0]
  v4_pol = copy.deepcopy(pow_k["setup_policy"])
  tb = int(pow_k["linked_slot"]["text_bytes"])
  cfg_n4 = yaml.safe_load((root / "configs/cu_c2_n4.yaml").read_bytes())
  cfg_n1 = yaml.safe_load((root / "configs/cu_c2_n1.yaml").read_bytes())
  # 1. v3 schema fed to validate_v4_policy -> CU_POLICY_VERSION
  downgraded = copy.deepcopy(v4_pol)
  downgraded["schema"] = "cn_cu_setup_policy/v3"
  try:
    validate_v4_policy(
      downgraded, target=cfg_n4, expected_sha256=sha256_hex(canonical_bytes(downgraded)), text_bytes=tb
    )
  except PackageError as exc:
    if exc.code != "CU_POLICY_VERSION":
      raise VerifierError("FAIL", f"v3->v4 downgrade returned {exc.code!r} != CU_POLICY_VERSION") from exc
  else:
    raise VerifierError("FAIL", "v3 schema unexpectedly accepted by validate_v4_policy")
  # 2. v4 policy fed to validate_r5_policy -> PackageError
  try:
    validate_r5_policy(
      v4_pol, target=cfg_n1, expected_sha256=sha256_hex(canonical_bytes(v4_pol)), text_bytes=tb
    )
  except PackageError:
    pass
  else:
    raise VerifierError("FAIL", "v4 policy unexpectedly accepted by validate_r5_policy")
  # 3. v6 progress report fed to cu_frame.bind_progress on v4 policy -> CU_PROGRESS_MISMATCH
  from pipeline_validator.package.cu_frame import bind_progress

  prog_doc = _read_json_strict(root / "packages/cu_n4_pow/A/cu_progress.json")
  bad_prog = {**prog_doc, "version": "cn_cu_progress_audit/v6"}
  try:
    bind_progress(
      bad_prog,
      policy=v4_pol,
      link=pow_k["linked_slot"],
      control=pow_pkg["control_plane"],
      kernel_version=int(pow_k["kernel_version"]),
      frame=pow_k["frame_envelope"],
    )
  except PackageError as exc:
    if exc.code != "CU_PROGRESS_MISMATCH":
      raise VerifierError(
        "FAIL", f"v6->v7 progress downgrade returned {exc.code!r} != CU_PROGRESS_MISMATCH"
      ) from exc
  else:
    raise VerifierError("FAIL", "v6 progress report unexpectedly accepted by cu_frame.bind_progress")

  return {
    "verdict": "PASS",
    "segregated_legacy": True,
    "satisfies_v4_row": False,
    "targets_covered": sorted(cov_targets),
    "offline_v3_v4_downgrade_replayed": True,
    "n3_n4_scope_note": iso.get("n3_n4_scope_note", "package/loader + V4-side live C-ABI refusal"),
  }


def _check_legacy_g1_gates_raw(
  root: Path,
  row_spec: Mapping[str, Any],
  arch_spec: Mapping[str, Any],
  seen_inodes: dict[tuple[int, int], Path],
  seen_nonces: dict[str, Path],
  forbidden_nonces: set[str],
) -> dict[str, Any]:
  """R2/R11: verify non-aliased `g1` vs `g1_cu` reports against authoritative `REQUIRED_G1_CHECKS`."""
  is_hist = is_historical_regrade_arch_spec(arch_spec)
  try:
    leg_g1_c = resolve_legacy_row_contract("legacy_reg_g1_and_g1_cu_seals", arch_spec)
  except R07R08CheckError as exc:
    raise VerifierError(exc.verdict, str(exc)) from exc
  expected_seal = arch_spec.get("expected_cu_seal_sha256")
  # B3 fail-closed: non-historical mode MUST require valid non-zero expected_cu_seal_sha256!
  if not is_hist:
    if not is_nonzero_hex64(expected_seal):
      raise VerifierError(
        "input_error",
        "strict registration required for G1 --scope cu: missing or invalid "
        f"architecture_scope.expected_cu_seal_sha256 ({expected_seal!r})",
      )
    if leg_g1_c is not None and leg_g1_c["expected_cu_seal_sha256"] != expected_seal:
      raise VerifierError(
        "input_error",
        "legacy_contracts.legacy_reg_g1_and_g1_cu_seals.expected_cu_seal_sha256 diverges from "
        "architecture_scope.expected_cu_seal_sha256",
      )

  g1_p = root / "gates/g1/g1_gate_report.json"
  g1_cu_p = root / "gates/g1_cu/g1_gate_report.json"
  _check_regular_no_alias(g1_p, seen_inodes, "gates/g1/g1_gate_report.json")
  _check_regular_no_alias(g1_cu_p, seen_inodes, "gates/g1_cu/g1_gate_report.json")
  g1 = _read_json_strict(g1_p)
  g1_cu = _read_json_strict(g1_cu_p)

  g1_res = validate_g1_gate_report(g1, want_scope=None, label="R2 plain G1")
  g1_cu_res = validate_g1_gate_report(
    g1_cu,
    want_scope="cu",
    expected_cu_seal=str(expected_seal) if expected_seal else None,
    label="R2 G1 --scope cu",
  )
  return {
    "verdict": "PASS",
    "segregated_legacy": True,
    "satisfies_v4_row": False,
    "g1_checks": g1_res["checks_count"],
    "g1_sha256": _sha256_file(g1_p),
    "g1_cu_checks": g1_cu_res["checks_count"],
    "g1_cu_sha256": _sha256_file(g1_cu_p),
    "cu_seal_detail": g1_cu_res["cu_seal_detail"],
  }


def _check_at08_v4_25_scope(
  root: Path,
  row_spec: Mapping[str, Any],
  arch_spec: Mapping[str, Any],
  seen_inodes: dict[tuple[int, int], Path],
  seen_nonces: dict[str, Path],
  forbidden_nonces: set[str],
) -> dict[str, Any]:
  """AT-08 in V4-25 verifies all 4 segregated legacy checks; profile rows stay DEFERRED_TO_V4_26."""
  try:
    comp_ref = resolve_composite_row_ref("at08_v4_facts_only_profile_and_regression", arch_spec)
  except R07R08CheckError as exc:
    raise VerifierError(exc.verdict, str(exc)) from exc
  leg_mm = _check_legacy_cs1_matmul_raw(
    root,
    {"id": "legacy_reg_cs1_matmul_dual", "raw_relpath": "architecture/legacy/cs1_c2_matmul_dual"},
    arch_spec,
    seen_inodes,
    seen_nonces,
    forbidden_nonces,
  )
  leg_rvv = _check_legacy_cs1_rvv_raw(
    root,
    {"id": "legacy_reg_cs1_rvv_smoke", "raw_relpath": "architecture/legacy/cs1_c2_rvv_smoke"},
    arch_spec,
    seen_inodes,
    seen_nonces,
    forbidden_nonces,
  )
  leg_r5 = _check_legacy_r5_isolation_raw(
    root,
    {"id": "legacy_reg_r5_v3_and_v1_v2_packages", "raw_relpath": "architecture/legacy/r5_v1_v2_isolation"},
    arch_spec,
    seen_inodes,
    seen_nonces,
    forbidden_nonces,
  )
  leg_g1 = _check_legacy_g1_gates_raw(
    root,
    {"id": "legacy_reg_g1_and_g1_cu_seals", "raw_relpath": "gates"},
    arch_spec,
    seen_inodes,
    seen_nonces,
    forbidden_nonces,
  )
  out_res: dict[str, Any] = {
    "verdict": "PASS",
    "functional_regression_part": "PASS",
    "verified_legacy_subchecks": {
      "cs1_matmul": leg_mm["verdict"],
      "cs1_rvv": leg_rvv["verdict"],
      "r5_isolation": leg_r5["verdict"],
      "g1_and_g1_cu": leg_g1["verdict"],
    },
    "facts_only_profile_part": "DEFERRED_TO_V4_26",
    "r8_r9_controls": "DEFERRED_TO_V4_26",
  }
  if comp_ref is not None:
    out_res["referenced_child_rows"] = comp_ref["child_rows"]
  return out_res


ArchitectureChecker = Callable[
  [Path, Mapping[str, Any], Mapping[str, Any], dict[tuple[int, int], Path], dict[str, Path], set[str]],
  dict[str, Any],
]

ARCHITECTURE_CHECKERS: dict[str, ArchitectureChecker] = {
  "check_four_mac_raw": _check_four_mac_raw,
  "check_triple_lmd_raw": _check_triple_lmd_raw,
  "check_cancel_reset_raw": _check_cancel_reset_raw,
  "check_last_use_raw": _check_last_use_raw,
  "check_at06_rvv_raw": _check_at06_rvv_raw,
  "check_refusal_evidence": _check_refusal_evidence,
  "check_general_v4_raw": _check_general_v4_raw,
  "check_repair_p1_01_raw": _check_general_v4_raw,
  "check_repair_p1_03_raw": _check_general_v4_raw,
  "check_repair_p1_04_raw": _check_repair_p1_04_raw,
  "check_repair_p1_05_raw": _check_repair_p1_05_raw,
  "check_repair_w4_cross_raw": _check_repair_w4_cross_raw,
  "check_ex5_stage2_preload_raw": _check_general_v4_raw,
  "check_ex5_alt_layout_raw": _check_general_v4_raw,
  "check_affine_ex3_ex4_controls_raw": _check_general_v4_raw,
  "check_at01_raw": _check_at01_raw,
  "check_at02_raw": _check_at02_raw,
  "check_at02a_raw": _check_at02a_raw,
  "check_at02b_raw": _check_at02b_raw,
  "check_at03_raw": _check_at03_raw,
  "check_at04_raw": _check_at04_raw,
  "check_at05_raw": _check_at05_raw,
  "check_at05a_raw": _check_at05a_raw,
  "check_at07_raw": _check_at07_raw,
  "check_at08_v4_25_scope": _check_at08_v4_25_scope,
  "check_legacy_cs1_matmul_raw": _check_legacy_cs1_matmul_raw,
  "check_legacy_cs1_rvv_raw": _check_legacy_cs1_rvv_raw,
  "check_legacy_r5_isolation_raw": _check_legacy_r5_isolation_raw,
  "check_legacy_g1_gates_raw": _check_legacy_g1_gates_raw,
}


# ---------------------------------------------------------------------------
# Top-Level Independent Verifier (`verify` & `verify --readonly`)
# ---------------------------------------------------------------------------


def _verify_v4_examples_impl(
  root: Path,
  *,
  witness: Mapping[str, Any],
  w_sha: str,
  readonly: bool,
  out_receipt: Path | None,
  compare_receipt: bool,
  matrix_path: Path,
  test_fixture_only: bool,
) -> tuple[dict[str, Any], int]:
  verdicts: list[str] = []
  errors: list[dict[str, Any]] = []
  seen_inodes: dict[tuple[int, int], Path] = {}
  seen_nonces: dict[str, Path] = {}

  def _record_err(verdict: str, scope: str, detail: str) -> None:
    verdicts.append(verdict)
    errors.append({"verdict": verdict, "scope": scope, "detail": detail})

  forbidden_nonces = {str(witness["batch_id"]), str(witness["launch_nonce"])}

  # Verify <E>/plans/witness_pinned.yaml matches external --witness byte-for-byte
  wit_pinned = root / "plans/witness_pinned.yaml"
  _check_regular_no_alias(wit_pinned, seen_inodes, "plans/witness_pinned.yaml")
  if _sha256_file(wit_pinned) != w_sha:
    raise VerifierError(
      "input_error", "R1 violation: plans/witness_pinned.yaml differs from external --witness"
    )

  # A2: verify <E>/plans/amendments_pinned.yaml byte-for-byte against witness amendments_ref!
  arch_scope_top = witness.get("architecture_scope")
  is_hist_r3 = isinstance(arch_scope_top, Mapping) and is_historical_regrade_arch_spec(arch_scope_top)
  am_pinned_sha: str | None = None
  if (not test_fixture_only and not is_hist_r3) or (
    isinstance(arch_scope_top, Mapping) and isinstance(arch_scope_top.get("amendments_ref"), Mapping)
  ):
    am_ref = arch_scope_top.get("amendments_ref") if isinstance(arch_scope_top, Mapping) else None
    if not isinstance(am_ref, Mapping) or str(am_ref.get("path", "")) != AMENDMENTS_RELPATH:
      raise VerifierError("input_error", "witness missing valid architecture_scope.amendments_ref")
    am_expected = str(am_ref.get("sha256", ""))
    if not test_fixture_only and am_expected != AUTHORITATIVE_AMENDMENTS_SHA256:
      raise VerifierError(
        "input_error",
        f"witness amendments_ref mismatch: {am_expected} != {AUTHORITATIVE_AMENDMENTS_SHA256}",
      )
    am_pinned = root / "plans/amendments_pinned.yaml"
    _check_regular_no_alias(am_pinned, seen_inodes, "plans/amendments_pinned.yaml")
    am_pinned_sha = _verify_amendments_doc(
      am_pinned.read_bytes(),
      expected_sha=am_expected,
      expected_traceability_sha=str(witness["traceability_ref"]["sha256"]),
      arch_scope=arch_scope_top,
      label="plans/amendments_pinned.yaml",
    )

  # 2. Verify sources, builds, packages
  sb_meta = _verify_sources_and_builds(root, witness, seen_inodes)
  pkg_meta = _verify_packages(root, witness, seen_inodes, check_disasm=False)

  subject_sha256 = sha256_hex(
    canonical_bytes(
      {
        "sources_report_sha256": sb_meta["sources_report_sha256"],
        "materialize_manifest_sha256": sb_meta["materialize_manifest_sha256"],
        "builds": {k: v["library_sha256"] for k, v in sorted(sb_meta["builds_sync"].items())},
        "packages": {
          k: {s: v["slots"][s]["package_hash"] for s in ("A", "B")} for k, v in sorted(pkg_meta.items())
        },
      }
    )
  )

  # 3. Grade every witness-declared formal example row (15 pairs + 5 slot-swap strictly separated!)
  cfg_n4 = root / "configs/cu_c2_n4.yaml"
  lib_n4 = root / "build/libcn_cosim.so"
  pairs_15_results: dict[str, Any] = {}
  swaps_5_results: dict[str, Any] = {}
  member_hashes: dict[str, str] = {
    "plans/witness_pinned.yaml": w_sha,
    "sources/sources_report.json": sb_meta["sources_report_sha256"],
    "build/libcn_cosim.so": sb_meta["primary_build"]["library_sha256"],
    "build/build_meta.json": sb_meta["primary_build"]["receipt_sha256"],
  }
  if am_pinned_sha is not None:
    member_hashes["plans/amendments_pinned.yaml"] = am_pinned_sha

  for ex_name, ex_cfg in sorted(witness["examples"].items()):
    spec = EXAMPLE_SPECS[ex_name]
    modes = list(ex_cfg["modes"])

    # Load logical inputs from <E>/inputs/<ex>/logical/ and verify against witness + re-pack match
    logical_by_ctx: dict[int, dict[str, bytes]] = {0: {}, 1: {}}
    for ctx in (0, 1):
      for tname in spec.input_names:
        lp = root / "inputs" / ex_name / "logical" / f"ctx{ctx}_{tname}.bin"
        _check_regular_no_alias(lp, seen_inodes, f"inputs/{ex_name}/logical/ctx{ctx}_{tname}.bin")
        lbytes = lp.read_bytes()
        lsha = _sha256_bytes(lbytes)
        if lsha != ex_cfg["logical_input_sha256"][f"ctx{ctx}"][tname]:
          raise VerifierError(
            "input_error", f"{ex_name} ctx{ctx} {tname}: logical input sha256 mismatch vs witness"
          )
        logical_by_ctx[ctx][tname] = lbytes
    repacked = pack_example_inputs(ex_name, logical_by_ctx)
    for ctx in (0, 1):
      for tname in spec.input_names:
        pp = root / "inputs" / ex_name / "packed" / f"ctx{ctx}_{tname}.bin"
        _check_regular_no_alias(pp, seen_inodes, f"inputs/{ex_name}/packed/ctx{ctx}_{tname}.bin")
        pbytes = pp.read_bytes()
        if (
          pbytes != repacked[ctx][tname]
          or _sha256_bytes(pbytes) != ex_cfg["packed_input_sha256"][f"ctx{ctx}"][tname]
        ):
          raise VerifierError(
            "input_error", f"{ex_name} ctx{ctx} {tname}: packed input mismatch vs adapter/witness"
          )

    # Independent pure-integer oracle recomputation (NEVER trusting DUT report!)
    ora_bundle = evaluate_example_oracle(ex_name, logical_by_ctx)

    # Track single vs dual vs slot_swap outputs & flags for cross-mode invariants
    mode_outputs: dict[str, dict[int, bytes]] = {}
    mode_flags: dict[str, dict[int, tuple[int, int]]] = {}
    mode_exec_slots: dict[str, dict[int, str]] = {}
    mode_pass_info: dict[str, tuple[Path, dict[str, Any]]] = {}

    for mode_key in modes:
      row_id = f"{spec.row_prefix}_{mode_key}"
      target_map = swaps_5_results if mode_key == "slot_swap" else pairs_15_results
      scen_p = root / "plans" / ex_name / f"{mode_key}.yaml"
      run_dir = root / "runs" / ex_name / mode_key
      run_end_p = run_dir / "run_end.json"
      ora_rep_p = run_dir / "oracle_report.json"

      try:
        if not scen_p.is_file():
          raise VerifierError("INCOMPLETE", f"missing prepared scenario: {scen_p}")
        scen_doc = yaml.load(scen_p.read_bytes(), Loader=_StrictHwYamlLoader)
        if not isinstance(scen_doc, dict) or (scen_doc.get("witness") or {}).get("sha256") != w_sha:
          raise VerifierError("input_error", f"{row_id}: scenario witness sha256 != external witness")
        if not run_dir.is_dir():
          raise VerifierError("INCOMPLETE", f"unrun row {row_id}: missing {run_dir}")
        if (run_dir / "incomplete.json").exists():
          raise VerifierError("INCOMPLETE", f"{row_id}: capture recorded incomplete.json")
        if not (run_dir / "report.json").is_file():
          raise VerifierError("INCOMPLETE", f"{row_id}: missing raw report.json")

        pins = [0] if mode_key == "ctx0" else ([1] if mode_key == "ctx1" else [0, 1])
        exp_out_names = tuple(f"ctx{c}_Y" for c in pins)
        _check_capture_dir_hygiene(
          run_dir,
          expected_outputs=exp_out_names,
          seen_inodes=seen_inodes,
          seen_nonces=seen_nonces,
          forbidden_nonces=forbidden_nonces,
        )
        launch = _prepare_launch_from_root(scen_doc, scen_p, root, cfg_n4, lib_n4)
        exp_macs, exp_seeds, exp_banks = _expected_general_params(ex_name, mode_key)
        exp_slots = {(c, 0): _DEFAULT_SLOTS_BY_MODE[mode_key][c] for c in pins}
        exp_oracle = {c: ora_bundle.expected_by_ctx[c] for c in pins}

        gen_rep = check_v4_general_pair(
          launch,
          run_dir,
          oracle=_const_oracle(exp_oracle),
          expected_chain_macs_by_owner=exp_macs,
          expected_seed_count_by_owner=exp_seeds,
          expected_reused_banks_by_owner=exp_banks,
          expected_slots_by_owner=exp_slots,
          forbid_intermediate_l2_writes=True,
          verify_published=True,
        )
        sem_rep = _run_example_semantic_checker(
          ex_name,
          mode_key,
          run_dir,
          launch,
          gen_rep,
          ora_bundle,
          root=root,
          input_spec_id=str(ex_cfg.get("input_spec_id", "default_v4_25")),
        )

        # Unpack physical Y back to logical layout and verify bitwise equality vs logical oracle
        out_log_map: dict[int, bytes] = {}
        fl_map: dict[int, tuple[int, int]] = {}
        sl_map: dict[int, str] = {}
        for c in pins:
          raw_y = (run_dir / f"passive/ctx{c}_Y.bin").read_bytes()
          log_y = unpack_example_output(ex_name, raw_y, ctx=c)
          if log_y != ora_bundle.logical_y_by_ctx[c]:
            raise VerifierError("FAIL", f"{row_id}: ctx{c} unpacked logical Y mismatched oracle")
          out_log_map[c] = log_y
          frow = next(f for f in gen_rep["flags"] if int(f["ctx_slot"]) == c)
          fl_map[c] = (int(frow["vme"]), int(frow["rvv"]))
          sl_map[c] = str(gen_rep["executed_slots"]["by_owner"][f"ctx{c}_gen0"]["slot"])

        mode_outputs[mode_key] = out_log_map
        mode_flags[mode_key] = fl_map
        mode_exec_slots[mode_key] = sl_map

        oracle_report = {
          "schema": ORACLE_REPORT_SCHEMA,
          "verdict": "PASS",
          "row_id": row_id,
          "example": ex_name,
          "mode": mode_key,
          "witness_sha256": w_sha,
          "scenario_sha256": _sha256_file(scen_p),
          "cycles": int(gen_rep["cycles"]),
          "posedge_count": int(gen_rep["posedge_count"]),
          "executed_slots": sl_map,
          "flags": {f"ctx{c}": {"vme": v[0], "rvv": v[1]} for c, v in sorted(fl_map.items())},
          "logical_output_sha256": {f"ctx{c}": _sha256_bytes(b) for c, b in sorted(out_log_map.items())},
          "semantic_check": sem_rep,
        }
        mode_pass_info[mode_key] = (run_dir, oracle_report)
        target_map[row_id] = {
          "verdict": "PASS",
          "example": ex_name,
          "mode": mode_key,
          "executed_slots": sl_map,
          "cycles": int(gen_rep["cycles"]),
          "posedge_count": int(gen_rep["posedge_count"]),
          "flags": oracle_report["flags"],
          "logical_output_sha256": oracle_report["logical_output_sha256"],
        }
        verdicts.append("PASS")
      except (VerifierError, CaptureError, CosimInputError) as exc:
        v = exc.verdict if isinstance(exc, (VerifierError, CaptureError)) else "input_error"
        _record_err(v, row_id, str(exc))
        target_map[row_id] = {"verdict": v, "example": ex_name, "mode": mode_key, "reason": str(exc)}
        # Fail-closed stale seal handling (BLOCKER-3 CE-3c!)
        if not readonly and run_end_p.exists():
          run_end_p.unlink()

    # Cross-mode invariants: single==dual, default==slot_swap, distinct ctx0!=ctx1 outputs & flags
    cross_ok = True
    if "dual" in mode_outputs:
      if 0 in mode_outputs["dual"] and 1 in mode_outputs["dual"]:
        if mode_outputs["dual"][0] == mode_outputs["dual"][1]:
          cross_ok = False
          _record_err(
            "FAIL", f"{ex_name}:cross_mode", "dual ctx0 and ctx1 outputs are identical (aliasing)"
          )
        f0, f1 = mode_flags["dual"][0], mode_flags["dual"][1]
        if f0 == f1:
          cross_ok = False
          _record_err("FAIL", f"{ex_name}:cross_mode", f"dual ctx0 and ctx1 flags identical: {f0}")
      for single_m, ctx in (("ctx0", 0), ("ctx1", 1)):
        if single_m in mode_outputs:
          if mode_outputs["dual"][ctx] != mode_outputs[single_m][ctx]:
            cross_ok = False
            _record_err(
              "FAIL", f"{ex_name}:cross_mode", f"dual ctx{ctx} output differs from single {single_m}"
            )
          if mode_flags["dual"][ctx] != mode_flags[single_m][ctx]:
            cross_ok = False
            _record_err(
              "FAIL", f"{ex_name}:cross_mode", f"dual ctx{ctx} flags differ from single {single_m}"
            )
      if "slot_swap" in mode_outputs:
        if (
          mode_outputs["slot_swap"] != mode_outputs["dual"] or mode_flags["slot_swap"] != mode_flags["dual"]
        ):
          cross_ok = False
          _record_err("FAIL", f"{ex_name}:slot_swap", "slot_swap output/flags differ from default dual")
        if mode_exec_slots["slot_swap"] != {0: "B", 1: "A"} or mode_exec_slots["dual"] != {0: "A", 1: "B"}:
          cross_ok = False
          _record_err(
            "FAIL", f"{ex_name}:slot_swap", f"slot_swap did not swap executed slots: {mode_exec_slots}"
          )

    # Publish or verify per-run oracle_report.json & run_end.json
    for mode_key, (run_dir, ora_rep) in mode_pass_info.items():
      run_end_p = run_dir / "run_end.json"
      ora_rep_p = run_dir / "oracle_report.json"
      scen_p = root / "plans" / ex_name / f"{mode_key}.yaml"
      if not cross_ok:
        if not readonly and run_end_p.exists():
          run_end_p.unlink()
        continue
      expected_ora_bytes = (json.dumps(ora_rep, indent=2, sort_keys=True) + "\n").encode("utf-8")
      expected_ora_sha = _sha256_bytes(expected_ora_bytes)
      expected_run_end = {
        "schema": RUN_END_SCHEMA,
        "verdict": "PASS",
        "witness_sha256": w_sha,
        "scenario_sha256": _sha256_file(scen_p),
        "report_sha256": _sha256_file(run_dir / "report.json"),
        "oracle_report_sha256": expected_ora_sha,
        "normal_manifest_sha256": _sha256_file(run_dir / "normal/manifest.json"),
        "passive_manifest_sha256": _sha256_file(run_dir / "passive/manifest.json"),
        "library_sha256": sb_meta["primary_build"]["library_sha256"],
        "package_hashes": {s: pkg_meta[ex_name]["slots"][s]["package_hash"] for s in ("A", "B")},
      }
      if readonly:
        if not ora_rep_p.is_file():
          _record_err("INCOMPLETE", f"{ex_name}/{mode_key}", "readonly replay: missing oracle_report.json")
        else:
          _check_regular_no_alias(ora_rep_p, seen_inodes, f"runs/{ex_name}/{mode_key}/oracle_report.json")
          if ora_rep_p.read_bytes() != expected_ora_bytes:
            _record_err(
              "FAIL", f"{ex_name}/{mode_key}", "readonly replay: stale or tampered oracle_report.json"
            )
        if not run_end_p.is_file():
          _record_err("INCOMPLETE", f"{ex_name}/{mode_key}", "readonly replay: missing run_end.json")
        else:
          _check_regular_no_alias(run_end_p, seen_inodes, f"runs/{ex_name}/{mode_key}/run_end.json")
          obs_end = _read_json_strict(run_end_p)
          if obs_end != expected_run_end:
            _record_err("FAIL", f"{ex_name}/{mode_key}", "readonly replay: stale or tampered run_end.json")
      else:
        _write_json_atomic(ora_rep_p, ora_rep)
        _write_json_atomic(run_end_p, expected_run_end)
        _check_regular_no_alias(ora_rep_p, seen_inodes, f"runs/{ex_name}/{mode_key}/oracle_report.json")
        _check_regular_no_alias(run_end_p, seen_inodes, f"runs/{ex_name}/{mode_key}/run_end.json")
      member_hashes[f"runs/{ex_name}/{mode_key}/report.json"] = expected_run_end["report_sha256"]
      member_hashes[f"runs/{ex_name}/{mode_key}/oracle_report.json"] = expected_ora_sha

  # 4. Verify declared architecture / AT / repair / generalization / segregated legacy rows (BLOCKER-1)
  arch_scope = witness.get("architecture_scope")
  arch_results: dict[str, Any] = {}
  legacy_results: dict[str, Any] = {}
  mat_pinned = root / "plans/matrix_pinned.yaml"
  mat_doc: dict[str, Any] | None = None
  if mat_pinned.is_file():
    _check_regular_no_alias(mat_pinned, seen_inodes, "plans/matrix_pinned.yaml")
    if _sha256_file(mat_pinned) != witness["matrix_ref"]["sha256"]:
      raise VerifierError(
        "input_error", "R1 violation: plans/matrix_pinned.yaml sha256 mismatch vs witness"
      )
    mat_doc = yaml.safe_load(mat_pinned.read_bytes())
  elif matrix_path.is_file():
    if _sha256_file(matrix_path) != witness["matrix_ref"]["sha256"]:
      raise VerifierError("input_error", "matrix_ref sha256 mismatch vs witness")
    mat_doc = yaml.safe_load(matrix_path.read_bytes())
  elif isinstance(arch_scope, dict) and arch_scope.get("rows"):
    raise VerifierError("INCOMPLETE", f"missing pinned functional matrix: {mat_pinned}")

  # CONCERN-2 (R3): full scope MUST cover the exact 58 non-profile rows in matrix_pinned.yaml!
  witness_scope = str(witness["scope"])
  if witness_scope == "v4_25_examples_and_at_functional":
    if not isinstance(mat_doc, dict):
      raise VerifierError("input_error", "full-scope witness requires pinned functional matrix")
    expected_example_ids = {str(r["id"]) for r in mat_doc["five_examples_15_pairs"]} | {
      str(r["id"]) for r in mat_doc["five_examples_slot_swap_controls"]
    }
    actual_example_ids = set(pairs_15_results) | set(swaps_5_results)
    if actual_example_ids != expected_example_ids:
      raise VerifierError(
        "input_error",
        f"R3 full-scope witness missing/extra example rows: "
        f"missing={sorted(expected_example_ids - actual_example_ids)} "
        f"extra={sorted(actual_example_ids - expected_example_ids)}",
      )
    expected_arch_ids = set(all_matrix_rows(mat_doc)) - expected_example_ids
    declared_arch_ids = {str(r) for r in ((arch_scope or {}).get("rows") or ())}
    if declared_arch_ids != expected_arch_ids:
      raise VerifierError(
        "input_error",
        f"R3 full-scope witness missing/extra architecture/AT/legacy rows: "
        f"missing={sorted(expected_arch_ids - declared_arch_ids)} "
        f"extra={sorted(declared_arch_ids - expected_arch_ids)}",
      )

  if isinstance(arch_scope, dict) and arch_scope.get("rows"):
    mat_rows = all_matrix_rows(mat_doc) if isinstance(mat_doc, dict) else {}
    for row_id in arch_scope["rows"]:
      rspec = mat_rows.get(str(row_id))
      if rspec is None:
        _record_err("input_error", str(row_id), f"unknown architecture row {row_id!r} not in matrix")
        continue
      chk_id = str(rspec["checker_id"])
      chk_fn = ARCHITECTURE_CHECKERS.get(chk_id)
      if chk_fn is None:
        _record_err("input_error", str(row_id), f"no checker registered for checker_id={chk_id!r}")
        continue
      dest_map = legacy_results if rspec.get("segregated_legacy") else arch_results
      try:
        res = chk_fn(root, rspec, arch_scope, seen_inodes, seen_nonces, forbidden_nonces)
        dest_map[str(row_id)] = res
        verdicts.append(str(res.get("verdict", "PASS")))
      except (VerifierError, CaptureError, CosimInputError) as exc:
        v = exc.verdict if isinstance(exc, (VerifierError, CaptureError)) else "input_error"
        _record_err(v, str(row_id), str(exc))
        dest_map[str(row_id)] = {"verdict": v, "reason": str(exc)}

  overall_verdict, exit_code = combine_verdicts(verdicts)
  receipt: dict[str, Any] = {
    "schema": RECEIPT_SCHEMA,
    "card": "V4-25",
    "verdict": overall_verdict,
    "exit_code": exit_code,
    "scope": witness_scope,
    "review_state": "MACHINE_VERIFIED_AWAITING_DOWNSTREAM_CARDS",
    "witness": {
      "sha256": w_sha,
      "batch_id": witness["batch_id"],
      "attempt_id": witness["attempt_id"],
      "launch_nonce": witness["launch_nonce"],
      "approved_by": witness["approved_by"],
    },
    "subject_sha256": subject_sha256,
    "session_count": len(seen_nonces),
    "sources_and_builds": sb_meta,
    "packages": pkg_meta,
    "counts": {
      "five_examples_15_pairs": len(pairs_15_results),
      "five_examples_slot_swap_controls": len(swaps_5_results),
      "architecture_and_at_rows": len(arch_results),
      "legacy_regression_rows": len(legacy_results),
      "errors": len(errors),
    },
    "five_examples_15_pairs": pairs_15_results,
    "five_examples_slot_swap_controls": swaps_5_results,
    "architecture_and_at_rows": arch_results,
    "legacy_regression_rows": legacy_results,
    "r1_to_r7_audit": {
      "active_controls": ["R1", "R2", "R3", "R4", "R5", "R6", "R7"],
      "deferred_to_v4_26": ["R8", "R9"],
      "unique_sessions_checked": len(seen_nonces),
      "unique_files_checked": len(seen_inodes),
    },
    "deferred_rows": {
      "v4_26_profile_rows": [
        "prof_dense_steady",
        "prof_short_tail",
        "prof_fused_3block",
        "prof_rvv_steady_original",
        "prof_dual_contention",
        "prof_ablation_n3_4cell",
        "prof_control_mfe_prefetch",
        "prof_control_w1_last_use",
        "prof_peak_per_instance_n1_to_n4",
      ],
      "v4_27_derived_and_archive": [
        "derived/README.md",
        "derived/*.disasm.txt",
        "derived/*.trace.txt",
        "derived/*.perfetto.json",
        "derived/bookmarks.json",
        "derived/sql-audit.json",
        "offline_readonly_archive",
      ],
      "v4_28_user_signoff": "AWAITING_V4_26_V4_27_AND_EXPLICIT_USER_TRACE_REVIEW",
    },
    "errors": errors,
    "member_hashes": dict(sorted(member_hashes.items())),
  }
  if test_fixture_only:
    receipt["test_fixture_only"] = True
    receipt["official_delivery_eligible"] = False

  rendered = json.dumps(receipt, indent=2, sort_keys=True) + "\n"
  if compare_receipt:
    existing_p = root / "receipt.json"
    compare_err_added = False
    if existing_p.is_symlink():
      _record_err(
        "input_error", "compare_receipt", f"--compare-receipt: R6 symlink forbidden: {existing_p}"
      )
      compare_err_added = True
    elif not existing_p.exists():
      _record_err("INCOMPLETE", "compare_receipt", f"--compare-receipt: missing {existing_p}")
      compare_err_added = True
    elif not stat.S_ISREG(os.lstat(existing_p).st_mode):
      _record_err("input_error", "compare_receipt", f"--compare-receipt: non-regular file: {existing_p}")
      compare_err_added = True
    elif overall_verdict == "PASS":
      if existing_p.read_bytes() != rendered.encode("utf-8"):
        _record_err(
          "FAIL", "compare_receipt", "--compare-receipt: recomputed receipt bytes differ from receipt.json"
        )
        compare_err_added = True
    else:
      # Never compare a non-PASS recomputed receipt against the stored PASS receipt (avoids derived
      # FAIL upgrading INCOMPLETE->FAIL), while still catching an independently malformed or
      # wrong-witness stored receipt.json.
      try:
        stored_obj = parse_strict(existing_p.read_text(encoding="utf-8"))
      except (OSError, UnicodeDecodeError, ValueError, PackageError) as exc:
        _record_err("FAIL", "compare_receipt", f"--compare-receipt: malformed receipt.json: {exc}")
        compare_err_added = True
      else:
        if not isinstance(stored_obj, dict) or stored_obj.get("schema") != RECEIPT_SCHEMA:
          _record_err("FAIL", "compare_receipt", "--compare-receipt: stored receipt.json invalid schema")
          compare_err_added = True
        elif (stored_obj.get("witness") or {}).get("sha256") != w_sha:
          _record_err(
            "input_error",
            "compare_receipt",
            "--compare-receipt: stored receipt.json witness.sha256 mismatch",
          )
          compare_err_added = True
    if compare_err_added:
      overall_verdict, exit_code = combine_verdicts(verdicts)
      receipt["verdict"] = overall_verdict
      receipt["exit_code"] = exit_code
      receipt["counts"]["errors"] = len(errors)
      rendered = json.dumps(receipt, indent=2, sort_keys=True) + "\n"
  if out_receipt is not None:
    out_receipt.parent.mkdir(parents=True, exist_ok=True)
    out_receipt.write_text(rendered, encoding="utf-8")
  if not readonly:
    _write_json_atomic(root / "receipt.json", receipt)

  return receipt, exit_code


def verify_v4_examples_and_matrix(
  root: Path,
  witness_path: Path,
  witness_sha256: str,
  *,
  readonly: bool = False,
  out_receipt: Path | None = None,
  compare_receipt: bool = False,
  matrix_path: Path = DEFAULT_MATRIX,
) -> tuple[dict[str, Any], int]:
  """Independently verify formal witness-declared examples & all 38 architecture/AT/legacy rows.

  Zero `dlopen`, zero Docker, 100% `--root <E>`-relative. Returns `(receipt_dict, exit_code)`.
  """
  witness, w_sha = load_and_verify_witness(
    witness_path, witness_sha256, root, allow_historical_regrade=readonly
  )
  return _verify_v4_examples_impl(
    root,
    witness=witness,
    w_sha=w_sha,
    readonly=readonly,
    out_receipt=out_receipt,
    compare_receipt=compare_receipt,
    matrix_path=matrix_path,
    test_fixture_only=False,
  )


def _verify_v4_examples_test_fixture(
  root: Path,
  witness_path: Path,
  witness_sha256: str,
  *,
  readonly: bool = False,
  out_receipt: Path | None = None,
  compare_receipt: bool = False,
  matrix_path: Path = DEFAULT_MATRIX,
) -> tuple[dict[str, Any], int]:
  """Private in-process partial-subset `verify` strictly for unit/e2e test fixtures ONLY."""
  witness, w_sha = _load_test_fixture_witness(witness_path, witness_sha256, root)
  return _verify_v4_examples_impl(
    root,
    witness=witness,
    w_sha=w_sha,
    readonly=readonly,
    out_receipt=out_receipt,
    compare_receipt=compare_receipt,
    matrix_path=matrix_path,
    test_fixture_only=True,
  )
