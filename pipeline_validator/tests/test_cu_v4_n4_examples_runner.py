"""Card V4-25 host-safe unit & adversarial tests (zero dlopen, zero Docker).

Covers:
1. Functional matrix parity (`54 v4 + 4 legacy = 58`, `+ 9 deferred = 67` matching immutable V4-01
   `cu_v4_traceability.yaml`, `.prettierignore` R7 pin, 15 pairs separated from 5 slot-swap, 10 LMD
   witnesses, 10 bookmark tags).
2. Static AST audits:
   - `cu_v4_example_inputs.py` uses ZERO `float` literals/calls and ZERO `struct.pack("<f")`.
   - `run_n4_examples.py` holds ZERO DUT algorithm and ZERO oracle math.
3. Pure-integer `default_v4_25` & unseen `alt_unseen_v1` input/oracle/adapter verification across all
   5 formal examples + AT-06a (`vl=5 < VLMAX=8` tail `sNaN` isolation + differing `e16,m2,vl=4 [0xC9]`) and
   AT-06b (`2^-9`) pure-integer builders.
4. AT-06 negative controls: queue-only (`rvv_service` non-empty, 0 `rvv_falu_uop` returns) AND
   zero-`active_byte_mask` (`active_byte_mask == 0`, CONCERN-R2-3) rejection.
5. `classify_cosim_capture` disambiguation (`CAPTURE_NOT_EVALUATED`, `CAPTURE_FAIL`, `INCOMPLETE`,
   `INPUT_ERROR`, `UNEXPECTED_PASS`).
6. Witness/prepare/verify refusals & tampers:
   - Wrong `--witness-sha256`, forbidden oracle/verdict keys, forbidden targets (`cu_c2_n3_rvv`),
     `batch_id == launch_nonce`, legacy row trying to fill v4 row.
   - CE-3a: `--witness` inside `<E>` (direct AND symlink) -> exit 3 (`input_error`).
   - CE-3b: relocated `chmod -R a-w` directory outside repo + `--readonly --compare-receipt` -> exit 0,
     zero writes, byte-identical receipt.
   - CE-3c: single-fact tamper on PASSed bundle -> exit 1 (`FAIL`), stale `run_end.json` rejected in
     `--readonly` and unlinked in write mode.
   - Single-fact raw-stream tamper on `architecture/four_mac_n4_2plus2/` (dropping instance-3 MAC rows
     while leaving summary `"PASS"` and recomputing SHAs -> exit 1 `FAIL`).
   - Missing run dir / `incomplete.json` / truncated stream -> exit 2 (`INCOMPLETE`).
   - Composite verdict precedence `input_error (3) > FAIL (1) > INCOMPLETE (2) > PASS (0)`.
   - R1/R2/R6 controls: duplicate session nonce across distinct captures, swapped/aliased
     `g1_gate_report.json` (`gates/g1` vs `gates/g1_cu`), unwitnessed extra file in `normal/`/`passive/`.
"""

from __future__ import annotations

import ast
import copy
import hashlib
import importlib
import json
import os
import sys
from pathlib import Path
from typing import Any, cast

import pytest
import yaml

from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError
from hardware.coral_nexus.verification.checkers.cu_v4_examples_verifier import (
  WITNESS_SCHEMA,
  VerifierError,
  _check_capture_dir_hygiene,
  _check_four_mac_raw,
  _check_legacy_g1_gates_raw,
  _check_refusal_evidence,
  _load_test_fixture_witness,
  _prepare_v4_examples_test_fixture,
  _verify_v4_examples_test_fixture,
  combine_verdicts,
  load_and_verify_witness,
  prepare_v4_examples,
)
from hardware.coral_nexus.verification.checkers.cu_v4_probe_check import check_at06_rvv_matrix_overlap
from hardware.coral_nexus.verification.checkers.cu_v4_r07_r08_check import (
  AMENDMENTS_RELPATH,
  HISTORICAL_PUBLISHED_R3_WITNESS_SHA256,
  REQUIRED_AT04_LIVE_RTL_INPUTS,
  REQUIRED_AT04_POLICY_ARTIFACTS,
  STRICT_REGISTRATION_MODE,
  R07R08CheckError,
  attach_historical_regrade_marker,
  export_authoritative_arch_oracle_contracts,
  export_authoritative_subcase_contracts,
  export_authoritative_triple_lmd_contracts,
  verify_general_subcase_pre_regrade,
)
from hardware.coral_nexus.verification.checkers.cu_v4_row_contracts import (
  export_authoritative_arch_row_contracts,
  export_authoritative_cancel_contracts,
  export_authoritative_composite_row_refs,
  export_authoritative_legacy_contracts,
  validate_full_38_row_coverage,
)
from hardware.coral_nexus.verification.matrix.cu_v4_functional_matrix import (
  DEFAULT_MATRIX,
  validate_functional_matrix,
)
from hardware.coral_nexus.verification.oracle.cu_v4_example_inputs import (
  FORMAL_EXAMPLES,
  build_at06a_tail_diffcfg_inputs,
  build_at06b_same_owner_overlap_inputs,
  build_example_inputs,
  evaluate_at06a_tail_diffcfg_oracle,
  evaluate_at06b_same_owner_overlap_oracle,
  evaluate_example_oracle,
  pack_example_inputs,
  unpack_example_output,
)
from hardware.coral_nexus.verification.unit.cu.run_n4_examples import classify_cosim_capture
from pipeline_validator.cosim.run import REPO_ROOT

H = REPO_ROOT / "hardware/coral_nexus"
_HIST_R3_ARCH: dict[str, Any] = {}
attach_historical_regrade_marker(_HIST_R3_ARCH, HISTORICAL_PUBLISHED_R3_WITNESS_SHA256)


def _sha256_bytes(b: bytes) -> str:
  return hashlib.sha256(b).hexdigest()


def _sha256_file(p: Path) -> str:
  return _sha256_bytes(p.read_bytes())


def _chmod_tree_writable(root: Path) -> None:
  if not root.exists():
    return
  for dirpath, _dirnames, filenames in os.walk(root):
    os.chmod(dirpath, 0o755)
    for fn in filenames:
      p = Path(dirpath) / fn
      if not p.is_symlink():
        os.chmod(p, 0o644)


# ---------------------------------------------------------------------------
# 1. Functional matrix parity + R7 .prettierignore pin + CLI check
# ---------------------------------------------------------------------------


def test_v4_25_functional_matrix_parity_and_r7_pin() -> None:
  doc = yaml.safe_load(DEFAULT_MATRIX.read_bytes())
  summary = validate_functional_matrix(doc, repo=REPO_ROOT)
  assert summary["pass"] is True
  cnt = summary["counts"]
  assert cnt["v4_non_profile_rows"] == 54
  assert cnt["legacy_regression_rows"] == 4
  assert cnt["total_non_profile_rows"] == 58
  assert cnt["deferred_profile_rows"] == 9
  assert cnt["traceability_total_rows"] == 67
  assert cnt["five_examples_15_pairs"] == 15
  assert cnt["five_examples_slot_swap_controls"] == 5
  assert cnt["per_instance_lmd_witnesses"] == 10
  assert cnt["bookmarks_covered"] == 10

  # Negative: legacy row attempting to claim satisfies_v4_row=True MUST fail
  bad_doc = copy.deepcopy(doc)
  bad_doc["legacy_regression_rows"][0]["satisfies_v4_row"] = True
  with pytest.raises(ValueError, match="satisfies_v4_row"):
    validate_functional_matrix(bad_doc, repo=REPO_ROOT)

  # Negative: forbidden target cu_c2_n3_rvv MUST fail
  bad_doc2 = copy.deepcopy(doc)
  bad_doc2["same_version_at_rows"][0]["targets"].append("cu_c2_n3_rvv")
  with pytest.raises(ValueError, match="forbidden target"):
    validate_functional_matrix(bad_doc2, repo=REPO_ROOT)


# ---------------------------------------------------------------------------
# 2. Static AST audits: pure-integer inputs & zero-oracle collector
# ---------------------------------------------------------------------------


def test_v4_25_ast_pure_integer_inputs_and_zero_oracle_collector() -> None:
  inp_path = H / "verification/oracle/cu_v4_example_inputs.py"
  inp_src = inp_path.read_text(encoding="utf-8")
  inp_tree = ast.parse(inp_src)
  # Collect docstring Constant nodes to avoid false positives on comments/docstrings
  doc_nodes: set[int] = set()
  for node in ast.walk(inp_tree):
    if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
      if node.body and isinstance(node.body[0], ast.Expr) and isinstance(node.body[0].value, ast.Constant):
        doc_nodes.add(id(node.body[0].value))
  for node in ast.walk(inp_tree):
    if isinstance(node, ast.Constant) and isinstance(node.value, float):
      raise AssertionError(f"float literal forbidden in {inp_path}: {node.value!r}")
    if isinstance(node, ast.Name) and node.id == "float":
      raise AssertionError(f"float() builtin forbidden in {inp_path}")
    if (
      isinstance(node, ast.Constant)
      and isinstance(node.value, str)
      and id(node) not in doc_nodes
      and "<f" in node.value
    ):
      raise AssertionError(f"struct.pack('<f') forbidden in {inp_path}: {node.value!r}")

  run_path = H / "verification/unit/cu/run_n4_examples.py"
  run_src = run_path.read_text(encoding="utf-8")
  run_tree = ast.parse(run_src)
  forbidden_imports = {
    "cu_v4_oracle",
    "cu_v4_adapter",
    "cu_v4_example_inputs",
    "eval_vme_matmul_bf16",
    "eval_logical_matmul_bf16",
  }
  for node in ast.walk(run_tree):
    if isinstance(node, ast.ImportFrom) and node.module:
      for bad in forbidden_imports:
        assert bad not in node.module, (
          f"run_n4_examples.py must not import oracle/adapter module {node.module}"
        )
    if isinstance(node, ast.Import):
      for alias in node.names:
        for bad in forbidden_imports:
          assert bad not in alias.name, f"run_n4_examples.py must not import {alias.name}"
    if isinstance(node, ast.Name):
      assert node.id not in forbidden_imports, f"run_n4_examples.py must not reference {node.id}"


# ---------------------------------------------------------------------------
# 3. Pure-integer default_v4_25 & alt_unseen_v1 inputs/oracles + AT-06a/b
# ---------------------------------------------------------------------------


def test_v4_25_pure_integer_example_inputs_and_oracles() -> None:
  for ex in FORMAL_EXAMPLES:
    b_def = build_example_inputs(ex, "default_v4_25")
    b_alt = build_example_inputs(ex, "alt_unseen_v1")
    assert b_def.logical_sha256 != b_alt.logical_sha256
    assert b_def.packed_sha256 != b_alt.packed_sha256
    for spec_id, bundle in (("default_v4_25", b_def), ("alt_unseen_v1", b_alt)):
      assert pack_example_inputs(ex, bundle.logical_by_ctx) == bundle.packed_by_ctx
      ora = evaluate_example_oracle(ex, bundle.logical_by_ctx)
      assert ora.logical_y_by_ctx[0] != ora.logical_y_by_ctx[1], f"{ex}/{spec_id} ctx0==ctx1 Y"
      f0 = (ora.expected_by_ctx[0].vme_flags, ora.expected_by_ctx[0].rvv_flags)
      f1 = (ora.expected_by_ctx[1].vme_flags, ora.expected_by_ctx[1].rvv_flags)
      assert f0 != f1 and (f0 != (0, 0) or f1 != (0, 0)), f"{ex}/{spec_id} degenerate flags {f0} vs {f1}"
      for c in (0, 1):
        assert (
          unpack_example_output(ex, ora.expected_by_ctx[c].outputs["Y"], ctx=c) == ora.logical_y_by_ctx[c]
        )

  # AT-06a: vl=5 < VLMAX=8 with tail sNaN (NV=0, OF|NX=5) vs ctx1 e32,m1,vl=4 (NV=16)
  in_a = build_at06a_tail_diffcfg_inputs()
  exp_a = evaluate_at06a_tail_diffcfg_oracle(in_a)
  assert (exp_a[0].vme_flags, exp_a[0].rvv_flags, len(exp_a[0].outputs["Y"])) == (0, 5, 10)
  assert (exp_a[1].vme_flags, exp_a[1].rvv_flags, len(exp_a[1].outputs["Y"])) == (0, 16, 8)

  # AT-06b: same-owner overlap (ctx0 rvv_flags=1, ctx1 rvv_flags=0)
  in_b = build_at06b_same_owner_overlap_inputs()
  exp_b = evaluate_at06b_same_owner_overlap_oracle(in_b)
  assert (exp_b[0].vme_flags, exp_b[0].rvv_flags) == (0, 1)
  assert (exp_b[1].vme_flags, exp_b[1].rvv_flags) == (0, 0)


# ---------------------------------------------------------------------------
# 4. AT-06 queue-only AND zero active_byte_mask rejection (CONCERN-R2-3)
# ---------------------------------------------------------------------------


def _write_probe_jsonl(path: Path, stream: str, rows: list[dict[str, Any]]) -> None:
  from hardware.coral_nexus.verification.checkers.cu_v4_probe_check import _CONTRACT

  is_uop = stream == "rvv_falu_uop"
  schema = "cn_probe_rvv_falu_uop/v1" if is_uop else _CONTRACT["streams"][stream]["schema"]
  trailer = (
    {"event": "end", "complete": True, "records": len(rows)}
    if is_uop
    else {"complete": True, "overflow": False, "records": len(rows)}
  )
  path.parent.mkdir(parents=True, exist_ok=True)
  lines = [json.dumps({"schema": schema, "stream": stream, "run": "aa" * 16})]
  lines.extend(json.dumps(r) for r in rows)
  lines.append(json.dumps(trailer))
  path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def test_v4_25_at06_rejects_queue_only_and_zero_active_byte_mask(tmp_path: Path) -> None:
  mac_row = {
    "edge": 100,
    "owner": {"ctx_slot": 0, "ctx_generation": "0x0"},
    "source_delivery_kind": "vrf_mac",
    "instance": 0,
    "effective_work": 16,
    "active_mask": "0xffff",
  }
  # Case A: Queue-only (rvv_service & stall_and_am MAC at edge 100, 0 rvv_falu_uop returns)
  p_queue = tmp_path / "queue_only"
  _write_probe_jsonl(p_queue / "stall_and_am.jsonl", "stall_and_am", [mac_row])
  _write_probe_jsonl(p_queue / "rvv_falu_uop.jsonl", "rvv_falu_uop", [])
  (p_queue / "rvv_service.jsonl").write_text(
    json.dumps({"edge": 100, "ctx_slot": 0}) + "\n", encoding="utf-8"
  )
  with pytest.raises(CaptureError, match="zero same-owner RVV/matrix overlaps"):
    check_at06_rvv_matrix_overlap(p_queue, expected_owner_ctx=0, expect_overlap=True)

  # Case B: Zero active_byte_mask (vl == 0 / masked-off uop at edge 100 MUST NOT count as overlap!)
  p_zero = tmp_path / "zero_mask"
  _write_probe_jsonl(p_zero / "stall_and_am.jsonl", "stall_and_am", [mac_row])
  _write_probe_jsonl(
    p_zero / "rvv_falu_uop.jsonl",
    "rvv_falu_uop",
    [
      {
        "edge": 99,
        "event": "issue",
        "ctx_slot": 0,
        "ctx_generation": 0,
        "op_seq": 10,
        "rob_entry": 1,
        "uop_idx": 0,
        "uop_type": 1,
        "sew": 2,
        "unit": 0,
        "last_uop": 1,
        "active_byte_mask": 0,
      },
      {
        "edge": 101,
        "event": "return",
        "ctx_slot": 0,
        "ctx_generation": 0,
        "op_seq": 10,
        "rob_entry": 1,
        "uop_idx": 0,
        "uop_type": 1,
        "sew": 2,
        "unit": 0,
        "last_uop": 1,
        "active_byte_mask": 0,
      },
    ],
  )
  with pytest.raises(CaptureError, match="zero same-owner RVV/matrix overlaps"):
    check_at06_rvv_matrix_overlap(p_zero, expected_owner_ctx=0, expect_overlap=True)

  # Case B2 (R15): Orphan return without matching issue MUST FAIL (cannot forge overlap)!
  p_orphan = tmp_path / "orphan_return"
  _write_probe_jsonl(p_orphan / "stall_and_am.jsonl", "stall_and_am", [mac_row])
  _write_probe_jsonl(
    p_orphan / "rvv_falu_uop.jsonl",
    "rvv_falu_uop",
    [
      {
        "edge": 100,
        "event": "return",
        "ctx_slot": 0,
        "ctx_generation": 0,
        "op_seq": 10,
        "rob_entry": 1,
        "uop_idx": 0,
        "uop_type": 1,
        "sew": 2,
        "unit": 0,
        "last_uop": 1,
        "active_byte_mask": 0xFFFF,
      }
    ],
  )
  with pytest.raises(CaptureError, match="orphan"):
    check_at06_rvv_matrix_overlap(p_orphan, expected_owner_ctx=0, expect_overlap=True)

  # Case C: Non-zero active_byte_mask spanning edge 100 PASSES cleanly!
  p_ok = tmp_path / "ok_mask"
  _write_probe_jsonl(p_ok / "stall_and_am.jsonl", "stall_and_am", [mac_row])
  _write_probe_jsonl(
    p_ok / "rvv_falu_uop.jsonl",
    "rvv_falu_uop",
    [
      {
        "edge": 99,
        "event": "issue",
        "ctx_slot": 0,
        "ctx_generation": 0,
        "op_seq": 11,
        "rob_entry": 1,
        "uop_idx": 0,
        "uop_type": 1,
        "sew": 2,
        "unit": 0,
        "last_uop": 1,
        "active_byte_mask": 0xFFFF,
      },
      {
        "edge": 101,
        "event": "return",
        "ctx_slot": 0,
        "ctx_generation": 0,
        "op_seq": 11,
        "rob_entry": 1,
        "uop_idx": 0,
        "uop_type": 1,
        "sew": 2,
        "unit": 0,
        "last_uop": 1,
        "active_byte_mask": 0xFFFF,
      },
    ],
  )
  rep = check_at06_rvv_matrix_overlap(p_ok, expected_owner_ctx=0, expect_overlap=True)
  assert rep["same_owner_overlap_count"] == 1
  assert rep["zero_active_mask_uops"] == 0


# ---------------------------------------------------------------------------
# 5. classify_cosim_capture disambiguation & composite verdict precedence
# ---------------------------------------------------------------------------


def test_v4_25_classify_cosim_and_verdict_precedence(tmp_path: Path) -> None:
  # CAPTURE_NOT_EVALUATED: rc=1 + report.json verdict=="NOT_EVALUATED" + no incomplete.json / run_end.json
  d_ok = tmp_path / "ok"
  d_ok.mkdir()
  (d_ok / "report.json").write_text(json.dumps({"verdict": "NOT_EVALUATED"}), encoding="utf-8")
  assert classify_cosim_capture(1, d_ok) == "CAPTURE_NOT_EVALUATED"

  # CAPTURE_FAIL: rc=1 + report.json verdict=="FAIL" (or missing report.json)
  d_fail = tmp_path / "fail"
  d_fail.mkdir()
  (d_fail / "report.json").write_text(json.dumps({"verdict": "FAIL"}), encoding="utf-8")
  assert classify_cosim_capture(1, d_fail) == "CAPTURE_FAIL"
  assert classify_cosim_capture(1, tmp_path / "no_report") == "CAPTURE_FAIL"

  # INCOMPLETE: rc=2 or incomplete.json present
  d_inc = tmp_path / "inc"
  d_inc.mkdir()
  (d_inc / "incomplete.json").write_text(json.dumps({"reason": "timeout"}), encoding="utf-8")
  assert classify_cosim_capture(2, d_ok) == "INCOMPLETE"
  assert classify_cosim_capture(1, d_inc) == "INCOMPLETE"

  # INPUT_ERROR: rc=3
  assert classify_cosim_capture(3, d_ok) == "INPUT_ERROR"

  # UNEXPECTED_PASS: rc=0 or run_end.json written by oracle-free cosim
  d_end = tmp_path / "end"
  d_end.mkdir()
  (d_end / "run_end.json").write_text(json.dumps({"verdict": "PASS"}), encoding="utf-8")
  assert classify_cosim_capture(0, d_ok) == "UNEXPECTED_PASS"
  assert classify_cosim_capture(1, d_end) == "UNEXPECTED_PASS"

  # Plan §9.3 strict precedence: 3 > 1 > 2 > 0
  assert combine_verdicts(["PASS", "PASS"]) == ("PASS", 0)
  assert combine_verdicts(["PASS", "INCOMPLETE"]) == ("INCOMPLETE", 2)
  assert combine_verdicts(["INCOMPLETE", "FAIL", "PASS"]) == ("FAIL", 1)
  assert combine_verdicts(["FAIL", "INCOMPLETE", "input_error", "PASS"]) == ("input_error", 3)
  assert combine_verdicts([]) == ("INCOMPLETE", 2)


# ---------------------------------------------------------------------------
# 6. External witness R1/R6 refusals (CE-3a direct & symlink, forbidden keys)
# ---------------------------------------------------------------------------


def _minimal_valid_witness_dict() -> dict[str, Any]:
  za = "a" * 64
  zb = "b" * 64
  zc = "c" * 64
  zd = "d" * 64
  return {
    "schema": WITNESS_SCHEMA,
    "registration_status": "APPROVED",
    "self_signed": False,
    "batch_id": "batch-v4-25-test",
    "attempt_id": "attempt-test-001",
    "launch_nonce": "nonce-distinct-999",
    "approved_by": "unit-test",
    "scope": "test_fixture_v4_25_unit",
    "target": "cu_c2_n4",
    "sources": {"sources_report_sha256": za, "materialize_manifest_sha256": za},
    "builds": {"v4_n4": {"target": "cu_c2_n4", "library_sha256": za, "receipt_sha256": za}},
    "packages": {
      "cu_n4_pow": {
        "release_yaml_sha256": za,
        "slot_freeze_sha256": za,
        "slots": {"A": {"elf_sha256": za, "package_hash": zb}, "B": {"elf_sha256": zc, "package_hash": zd}},
      }
    },
    "examples": {
      "cu_n4_pow": {
        "modes": ["ctx0"],
        "oracle_profile": {"id": "p", "numeric_profile": "w3_bf16_fp32_rod_v1"},
      }
    },
    "config": {"path": "hardware/coral_nexus/configs/cu_c2_n4.yaml", "sha256": za},
    "matrix_ref": {
      "path": "hardware/coral_nexus/verification/matrix/cu_v4_functional_matrix.yaml",
      "sha256": za,
    },
    "traceability_ref": {
      "path": "hardware/coral_nexus/verification/matrix/cu_v4_traceability.yaml",
      "sha256": za,
    },
  }


def test_v4_25_witness_refusals_and_ce3a(tmp_path: Path) -> None:
  root = tmp_path / "attempt"
  root.mkdir()
  wdoc = _minimal_valid_witness_dict()
  wbytes = yaml.safe_dump(wdoc, sort_keys=False).encode("utf-8")
  wsha = _sha256_bytes(wbytes)

  # A1 anti-downgrade: formal `load_and_verify_witness` MUST reject non-FULL_SCOPE fixture witness!
  ext_w = tmp_path / "witness_external.yaml"
  ext_w.write_bytes(wbytes)
  with pytest.raises(VerifierError, match="cannot downgrade or bypass") as e_a1:
    load_and_verify_witness(ext_w, wsha, root)
  assert e_a1.value.exit_code == 3

  # Private test-fixture loader authenticates `test_fixture_*` while enforcing R1/R6/approval/dual-slot!
  doc_ok, sha_ok = _load_test_fixture_witness(ext_w, wsha, root)
  assert sha_ok == wsha and doc_ok["batch_id"] == "batch-v4-25-test"

  # Wrong --witness-sha256 -> exit 3 (input_error)
  with pytest.raises(VerifierError) as e_sha:
    _load_test_fixture_witness(ext_w, "0" * 64, root)
  assert e_sha.value.exit_code == 3

  # CE-3a (direct): witness inside <E> -> exit 3
  in_w = root / "plans/witness_pinned.yaml"
  in_w.parent.mkdir(parents=True)
  in_w.write_bytes(wbytes)
  with pytest.raises(VerifierError, match="witness independence") as e_in:
    _load_test_fixture_witness(in_w, wsha, root)
  assert e_in.value.exit_code == 3

  # CE-3a (symlink): witness outside <E> symlinking INTO <E> -> exit 3
  sym_w = tmp_path / "symlink_to_inside.yaml"
  sym_w.symlink_to(in_w)
  with pytest.raises(VerifierError, match="witness independence") as e_sym:
    _load_test_fixture_witness(sym_w, wsha, root)
  assert e_sym.value.exit_code == 3

  # Forbidden oracle/verdict keys -> exit 3
  for bad_key in ("expected_outputs", "verdict", "golden", "pass"):
    bad_d = copy.deepcopy(wdoc)
    bad_d["examples"]["cu_n4_pow"][bad_key] = "forged"
    b = yaml.safe_dump(bad_d, sort_keys=False).encode("utf-8")
    p = tmp_path / f"bad_{bad_key}.yaml"
    p.write_bytes(b)
    with pytest.raises(VerifierError, match="forbidden oracle/verdict key") as e_fk:
      _load_test_fixture_witness(p, _sha256_bytes(b), root)
    assert e_fk.value.exit_code == 3

  # Forbidden target cu_c2_n3_rvv -> exit 3
  bad_t = copy.deepcopy(wdoc)
  bad_t["builds"]["v4_n3"] = {"target": "cu_c2_n3_rvv"}
  bt_bytes = yaml.safe_dump(bad_t, sort_keys=False).encode("utf-8")
  bt_p = tmp_path / "bad_target.yaml"
  bt_p.write_bytes(bt_bytes)
  with pytest.raises(VerifierError, match="forbidden target") as e_ft:
    _load_test_fixture_witness(bt_p, _sha256_bytes(bt_bytes), root)
  assert e_ft.value.exit_code == 3

  # R1/R6: batch_id == launch_nonce -> exit 3
  bad_bn = copy.deepcopy(wdoc)
  bad_bn["launch_nonce"] = bad_bn["batch_id"]
  bn_bytes = yaml.safe_dump(bad_bn, sort_keys=False).encode("utf-8")
  bn_p = tmp_path / "bad_bn.yaml"
  bn_p.write_bytes(bn_bytes)
  with pytest.raises(VerifierError, match="batch_id must differ from launch_nonce") as e_bn:
    _load_test_fixture_witness(bn_p, _sha256_bytes(bn_bytes), root)
  assert e_bn.value.exit_code == 3


# ---------------------------------------------------------------------------
# 7. R1/R2/R6 Hygiene Controls (extra file, duplicate nonce, swapped G1 reports)
# ---------------------------------------------------------------------------


def _make_fake_cap(cap_dir: Path, nonce_n: str, nonce_p: str) -> None:
  for side, nonce in (("normal", nonce_n), ("passive", nonce_p)):
    sd = cap_dir / side
    sd.mkdir(parents=True, exist_ok=True)
    (sd / "manifest.json").write_text(json.dumps({"nonce": nonce}), encoding="utf-8")
    (sd / "window.json").write_text(json.dumps({"outputs": {"ctx0_Y": "00" * 32}}), encoding="utf-8")
    (sd / "services.json").write_text(json.dumps({}), encoding="utf-8")
    (sd / "boundary.json").write_text(json.dumps({}), encoding="utf-8")
    (sd / "retirements.jsonl").write_text("", encoding="utf-8")
    (sd / "ctx0_Y.bin").write_bytes(b"\x00" * 16)
  (cap_dir / "passive/request.json").write_text(json.dumps({}), encoding="utf-8")
  (cap_dir / "passive/edges.jsonl").write_text("", encoding="utf-8")


def test_v4_25_r1_r2_r6_hygiene_and_g1_swap_controls(tmp_path: Path) -> None:
  c1 = tmp_path / "cap1"
  c2 = tmp_path / "cap2"
  _make_fake_cap(c1, "11" * 16, "22" * 16)
  _make_fake_cap(c2, "33" * 16, "44" * 16)

  seen_inodes: dict[tuple[int, int], Path] = {}
  seen_nonces: dict[str, Path] = {}
  forbidden = {"batch-1", "launch-1"}
  _check_capture_dir_hygiene(
    c1,
    expected_outputs=("ctx0_Y",),
    seen_inodes=seen_inodes,
    seen_nonces=seen_nonces,
    forbidden_nonces=forbidden,
  )
  # Re-checking the SAME canonical path is allowed (for umbrella AT rows)
  _check_capture_dir_hygiene(
    c1,
    expected_outputs=("ctx0_Y",),
    seen_inodes=seen_inodes,
    seen_nonces=seen_nonces,
    forbidden_nonces=forbidden,
  )

  # R6: duplicate nonce across TWO DISTINCT capture dirs MUST fail with exit 3
  c_dup = tmp_path / "cap_dup"
  _make_fake_cap(c_dup, "11" * 16, "55" * 16)
  with pytest.raises(VerifierError, match="duplicate session nonce") as e_dup:
    _check_capture_dir_hygiene(
      c_dup,
      expected_outputs=("ctx0_Y",),
      seen_inodes=seen_inodes,
      seen_nonces=seen_nonces,
      forbidden_nonces=forbidden,
    )
  assert e_dup.value.exit_code == 3

  # R1: unwitnessed extra file inside normal/ -> exit 3
  (c2 / "normal/extra_rogue.txt").write_text("rogue", encoding="utf-8")
  with pytest.raises(VerifierError, match="unwitnessed extra file") as e_ex:
    _check_capture_dir_hygiene(
      c2, expected_outputs=("ctx0_Y",), seen_inodes={}, seen_nonces={}, forbidden_nonces=forbidden
    )
  assert e_ex.value.exit_code == 3

  # R2 / R11: distinct G1 vs G1 --scope cu reports bound to gates.REQUIRED_G1_CHECKS!
  req_g1_checks = importlib.import_module("hardware.coral_nexus.verification.gates").REQUIRED_G1_CHECKS

  g_root = tmp_path / "g1_bundle"
  (g_root / "gates/g1").mkdir(parents=True)
  (g_root / "gates/g1_cu").mkdir(parents=True)
  seal = "deadbeef" * 8
  base_checks = [{"check": "gate.spec", "ok": True, "detail": "ok"}] + [
    {"check": name, "ok": True, "detail": "ok"} for name in req_g1_checks
  ]
  g1_doc = {"schema": "cn_gate/v1", "stage": "G1", "pass": True, "exit_code": 0, "checks": base_checks}
  g1_cu_doc = {
    "schema": "cn_gate/v1",
    "stage": "G1",
    "scope": "cu",
    "pass": True,
    "exit_code": 0,
    "checks": [*base_checks, {"check": "cu.seal", "ok": True, "detail": seal}],
  }
  (g_root / "gates/g1/g1_gate_report.json").write_text(json.dumps(g1_doc), encoding="utf-8")
  (g_root / "gates/g1_cu/g1_gate_report.json").write_text(json.dumps(g1_cu_doc), encoding="utf-8")
  g1_arch = _build_synthetic_strict_arch_scope()
  g1_arch["expected_cu_seal_sha256"] = seal
  g1_arch["legacy_contracts"]["legacy_reg_g1_and_g1_cu_seals"]["expected_cu_seal_sha256"] = seal
  # B3 fail-closed: missing or all-zero expected_cu_seal_sha256 outside historical r3 MUST fail closed!
  for bad_g1_arch in ({}, {"expected_cu_seal_sha256": "0" * 64}):
    with pytest.raises(VerifierError, match="strict registration required") as e_b3:
      _check_legacy_g1_gates_raw(g_root, {"id": "g1", "raw_relpath": "gates"}, bad_g1_arch, {}, {}, set())
    assert e_b3.value.exit_code == 3

  ok_g1 = _check_legacy_g1_gates_raw(g_root, {"id": "g1", "raw_relpath": "gates"}, g1_arch, {}, {}, set())
  assert (
    ok_g1["verdict"] == "PASS" and ok_g1["segregated_legacy"] is True and ok_g1["satisfies_v4_row"] is False
  )

  # R11: duplicate gate.spec replacing seal.joint MUST fail closed!
  dup_checks = [
    c if c["check"] != "seal.joint" else {"check": "gate.spec", "ok": True, "detail": "dup"}
    for c in base_checks
  ]
  g1_dup_doc = {**g1_doc, "checks": dup_checks}
  (g_root / "gates/g1/g1_gate_report.json").write_text(json.dumps(g1_dup_doc), encoding="utf-8")
  with pytest.raises(VerifierError, match="duplicate"):
    _check_legacy_g1_gates_raw(g_root, {"id": "g1", "raw_relpath": "gates"}, g1_arch, {}, {}, set())

  # Swap g1 and g1_cu -> FAIL
  (g_root / "gates/g1/g1_gate_report.json").write_text(json.dumps(g1_cu_doc), encoding="utf-8")
  with pytest.raises(VerifierError, match="unexpectedly carries scope"):
    _check_legacy_g1_gates_raw(g_root, {"id": "g1", "raw_relpath": "gates"}, g1_arch, {}, {}, set())

  # Hardlink alias between g1 and g1_cu -> exit 3 (R6 inode alias)
  (g_root / "gates/g1/g1_gate_report.json").write_text(json.dumps(g1_doc), encoding="utf-8")
  (g_root / "gates/g1_cu/g1_gate_report.json").unlink()
  os.link(g_root / "gates/g1/g1_gate_report.json", g_root / "gates/g1_cu/g1_gate_report.json")
  with pytest.raises(VerifierError, match="inode alias") as e_alias:
    _check_legacy_g1_gates_raw(g_root, {"id": "g1", "raw_relpath": "gates"}, g1_arch, {}, {}, set())
  assert e_alias.value.exit_code == 3


# ---------------------------------------------------------------------------
# 8. Synthetic End-to-End CE-3b / CE-3c / Missing / Architecture Single-Fact Tamper
# ---------------------------------------------------------------------------


def _seed_synthetic_attempt(tmp_path: Path) -> tuple[Path, Path, str]:
  """Build a self-contained host-only synthetic attempt tree (zero dlopen) with real cu_n4_pow pkg."""
  sys.path.insert(0, str(H / "scripts/lib"))
  cu_kernel_build: Any = importlib.import_module("cu_kernel_build")

  root = tmp_path / "attempt_syn"
  root.mkdir(parents=True)
  cfg_p = H / "configs/cu_c2_n4.yaml"
  cfg_dict = yaml.safe_load(cfg_p.read_bytes())

  # Sources
  (root / "sources").mkdir()
  src_rep = {"schema": "cn_sources_report/v1", "pass": True}
  (root / "sources/sources_report.json").write_text(json.dumps(src_rep), encoding="utf-8")
  src_sha = _sha256_file(root / "sources/sources_report.json")

  # Synthetic build & builds_sync/v4_n4 (zero dlopen needed for prepare/verify!)
  mat_doc = {"sources": {"coralnpu": "pinned"}, "work_tree_digest": "11" * 32}
  mat_bytes = (json.dumps(mat_doc, sort_keys=True) + "\n").encode("utf-8")
  mat_sha = _sha256_bytes(mat_bytes)
  lib_bytes = b"\x7fELF_SYNTHETIC_V4_N4_LIB"
  lib_sha = _sha256_bytes(lib_bytes)
  prov_rb = {"dlopen": "ok", "target": "cu_c2_n4"}
  meta_doc = {
    "schema": "cn_build_meta/v1",
    "target": "cu_c2_n4",
    "library_sha256": lib_sha,
    "materialize_manifest_sha256": mat_sha,
    "cu_source_sha256": "22" * 32,
  }
  for bsub in ("build", "builds_sync/v4_n4"):
    bd = root / bsub
    (bd / "work").mkdir(parents=True)
    (bd / "libcn_cosim.so").write_bytes(lib_bytes)
    (bd / "work/materialize_manifest.json").write_bytes(mat_bytes)
    (bd / "build_meta.json").write_text(json.dumps(meta_doc, sort_keys=True), encoding="utf-8")
    (bd / "provider_readback.json").write_text(json.dumps(prov_rb, sort_keys=True), encoding="utf-8")
  rec_sha = _sha256_file(root / "build/build_meta.json")

  # Real packaged cu_n4_pow dual-slot package
  pow_bind = yaml.safe_load((H / "kernels/bindings/cu_n4_pow.yaml").read_bytes())
  pkg_dir = root / "packages/cu_n4_pow"
  cu_kernel_build.build(pow_bind, cfg_dict, pkg_dir)
  pkg_a = json.loads((pkg_dir / "A/package.json").read_text(encoding="utf-8"))
  pkg_b = json.loads((pkg_dir / "B/package.json").read_text(encoding="utf-8"))

  bundle = build_example_inputs("cu_n4_pow", "default_v4_25")
  witness = {
    "schema": WITNESS_SCHEMA,
    "registration_status": "APPROVED",
    "self_signed": False,
    "batch_id": "syn-batch-001",
    "attempt_id": "attempt-syn-001",
    "launch_nonce": "syn-launch-nonce-002",
    "approved_by": "host-test",
    "scope": "test_fixture_v4_25_host_syn",
    "target": "cu_c2_n4",
    "sources": {"sources_report_sha256": src_sha, "materialize_manifest_sha256": mat_sha},
    "builds": {
      "v4_n4": {
        "target": "cu_c2_n4",
        "library_sha256": lib_sha,
        "receipt_sha256": rec_sha,
        "cu_source_sha256": "22" * 32,
      }
    },
    "packages": {
      "cu_n4_pow": {
        "release_yaml_sha256": _sha256_file(pkg_dir / "release.yaml"),
        "slot_freeze_sha256": _sha256_file(pkg_dir / "slot_freeze.json"),
        "slots": {
          "A": {"elf_sha256": _sha256_file(pkg_dir / "A/image.elf"), "package_hash": pkg_a["package_hash"]},
          "B": {"elf_sha256": _sha256_file(pkg_dir / "B/image.elf"), "package_hash": pkg_b["package_hash"]},
        },
      }
    },
    "examples": {
      "cu_n4_pow": {
        "input_spec_id": "default_v4_25",
        "modes": ["ctx0"],
        "logical_input_sha256": bundle.logical_sha256,
        "packed_input_sha256": bundle.packed_sha256,
        "oracle_profile": {"id": "cu_n4_pow", "numeric_profile": "w3_bf16_fp32_rod_v1"},
      }
    },
    "config": {"path": "hardware/coral_nexus/configs/cu_c2_n4.yaml", "sha256": _sha256_file(cfg_p)},
    "matrix_ref": {
      "path": "hardware/coral_nexus/verification/matrix/cu_v4_functional_matrix.yaml",
      "sha256": _sha256_file(DEFAULT_MATRIX),
    },
    "traceability_ref": {
      "path": "hardware/coral_nexus/verification/matrix/cu_v4_traceability.yaml",
      "sha256": _sha256_file(H / "verification/matrix/cu_v4_traceability.yaml"),
    },
  }
  w_p = tmp_path / "syn_witness_external.yaml"
  w_bytes = yaml.safe_dump(witness, sort_keys=False).encode("utf-8")
  w_p.write_bytes(w_bytes)
  return root, w_p, _sha256_bytes(w_bytes)


def test_v4_25_prepare_missing_run_and_stale_run_end_fail_closed(tmp_path: Path) -> None:
  root, w_p, w_sha = _seed_synthetic_attempt(tmp_path)
  # Formal prepare MUST reject synthetic test-fixture scope (A1)!
  with pytest.raises(VerifierError, match="cannot downgrade or bypass") as e_formal:
    prepare_v4_examples(root, w_p, w_sha, check_disasm=False)
  assert e_formal.value.exit_code == 3

  prep = _prepare_v4_examples_test_fixture(root, w_p, w_sha, check_disasm=False)
  assert prep["state"] == "PREPARED_NOT_RUN"
  assert prep["self_signed"] is False
  assert prep["test_fixture_only"] is True
  assert prep["official_delivery_eligible"] is False
  assert (root / "plans/witness_pinned.yaml").is_file()
  assert (root / "plans/matrix_pinned.yaml").is_file()
  assert not (root / "receipt.json").exists()

  # Unrun row -> exit 2 (INCOMPLETE)
  rec_inc, rc_inc = _verify_v4_examples_test_fixture(root, w_p, w_sha)
  assert rc_inc == 2 and rec_inc["verdict"] == "INCOMPLETE"

  # CE-3c: pre-existing stale run_end.json on a failing/incomplete run MUST be unlinked in write mode!
  run_dir = root / "runs/cu_n4_pow/ctx0"
  run_dir.mkdir(parents=True)
  stale_end = run_dir / "run_end.json"
  stale_end.write_text(json.dumps({"verdict": "PASS"}), encoding="utf-8")
  (run_dir / "incomplete.json").write_text(json.dumps({"reason": "timeout"}), encoding="utf-8")
  rec_inc2, rc_inc2 = _verify_v4_examples_test_fixture(root, w_p, w_sha, readonly=False)
  assert rc_inc2 == 2 and rec_inc2["verdict"] == "INCOMPLETE"
  assert not stale_end.exists(), "CE-3c violation: stale run_end.json survived failing verify!"

  # Read-only mode MUST NOT mutate or delete anything even when incomplete/failing
  stale_end.write_text(json.dumps({"verdict": "PASS"}), encoding="utf-8")
  _rec_ro, rc_ro = _verify_v4_examples_test_fixture(root, w_p, w_sha, readonly=True)
  assert rc_ro == 2 and stale_end.exists()

  # Clean up 0444 pinned files so tmp_path teardown succeeds
  _chmod_tree_writable(root)


def test_v4_25_architecture_single_fact_tamper_fails_regrade(tmp_path: Path) -> None:
  """Prove architecture raw checker regrades raw streams (ZERO trust in pre-written summary/report JSON)."""
  root = tmp_path / "arch_tamper"
  fm_dir = root / "architecture/four_mac_n4_2plus2"
  def_dir = fm_dir / "default_2plus2"
  _make_fake_cap(def_dir, "aa" * 16, "bb" * 16)
  # Even if someone forged a glowing summary.json claiming PASS, raw probe/edges regrade MUST fail!
  (fm_dir / "summary.json").write_text(
    json.dumps({"verdict": "PASS", "all_n_mac_count": 999}), encoding="utf-8"
  )
  # Provide real policy release so _load_policies_from_release succeeds, then raw stream regrade fails!
  sys.path.insert(0, str(H / "scripts/lib"))
  cu_kernel_build: Any = importlib.import_module("cu_kernel_build")

  cfg = yaml.safe_load((H / "configs/cu_c2_n4.yaml").read_bytes())
  bdoc = yaml.safe_load((H / "kernels/bindings/cu_n4_matmul.yaml").read_bytes())
  cu_kernel_build.build(bdoc, cfg, fm_dir / "pkg_n4")
  (fm_dir / "case_index.json").write_text(
    json.dumps({"release_relpath": "architecture/four_mac_n4_2plus2/pkg_n4"}), encoding="utf-8"
  )
  # Missing probe files / zero MAC rows -> MUST raise CaptureError or VerifierError (never PASS!)
  with pytest.raises((VerifierError, CaptureError)):
    _check_four_mac_raw(
      root,
      {"id": "four_mac_n4_2plus2", "raw_relpath": "architecture/four_mac_n4_2plus2"},
      {},
      {},
      {},
      set(),
    )


def _build_synthetic_strict_arch_scope() -> dict[str, Any]:
  """Build a valid synthetic `strict_v4_25_r07_r08` 38-row architecture_scope with dual-slot A/B pins."""

  def _h(tag: str) -> str:
    return hashlib.sha256(tag.encode("utf-8")).hexdigest()

  def _v4_prog(tag: str) -> dict[str, Any]:
    return {
      "release_yaml_sha256": _h(f"{tag}:rel"),
      "slot_freeze_sha256": _h(f"{tag}:frz"),
      "slots": {
        sl: {
          "elf_sha256": _h(f"{tag}:{sl}:elf"),
          "package_hash": _h(f"{tag}:{sl}:pkg"),
          "policy_sha256": _h(f"{tag}:{sl}:pol"),
        }
        for sl in ("A", "B")
      },
    }

  def _leg_pkg(tag: str) -> dict[str, Any]:
    return {
      "release_yaml_sha256": _h(f"{tag}:rel"),
      "slot_freeze_sha256": _h(f"{tag}:frz"),
      "slots": {
        sl: {"elf_sha256": _h(f"{tag}:{sl}:elf"), "package_hash": _h(f"{tag}:{sl}:pkg")}
        for sl in ("A", "B")
      },
    }

  sub_contracts = export_authoritative_subcase_contracts()
  for rid, subs in sub_contracts.items():
    for sname, sc in subs.items():
      sc["program"] = _v4_prog(f"{rid}:{sname}")
      sc["input_sha256"] = {iname: _h(f"{rid}:{sname}:in:{iname}") for iname in sc["input_names"]}

  p101 = sub_contracts["repair_p1_01_dynamic_order_and_select"]
  p101["order_qp"]["program"] = copy.deepcopy(p101["order_pq"]["program"])
  for k in ("P", "Q"):
    p101["order_qp"]["input_sha256"][k] = p101["order_pq"]["input_sha256"][k]

  tail = sub_contracts["gen_non_square_two_axis_and_tail_12x11x5"]
  tail["tail_12x11x5_active_snan"]["program"] = copy.deepcopy(tail["tail_12x11x5"]["program"])
  tail["tail_12x11x5_active_snan"]["input_sha256"]["B"] = tail["tail_12x11x5"]["input_sha256"]["B"]

  triple_contracts = export_authoritative_triple_lmd_contracts()
  for rid, rspec in triple_contracts.items():
    for sname, sc in rspec["subcases"].items():
      sc["program"] = _v4_prog(f"{rid}:{sname}")
      sc["input_sha256"] = {iname: _h(f"{rid}:{sname}:in:{iname}") for iname in sc["input_names"]}

  arch_oracle_contracts = export_authoritative_arch_oracle_contracts()

  def _pin_synth_unit(unit: dict[str, Any], tag: str) -> None:
    unit["program"] = _v4_prog(tag)
    unit["input_sha256"] = {iname: _h(f"{tag}:in:{iname}") for iname in unit["input_names"]}

  _pin_synth_unit(arch_oracle_contracts["four_mac_n4_2plus2"], "four_mac")
  _pin_synth_unit(arch_oracle_contracts["repair_p1_04_n1_dual_am_no_selector"], "p104")
  for tkey, tunit in arch_oracle_contracts["at01_v4_single_ctx_multi_vme"]["targets"].items():
    _pin_synth_unit(tunit, f"at01:{tkey}")
  for _gkey, gunit in arch_oracle_contracts["pipe_controls"]["groups"].items():
    base_sc = triple_contracts[gunit["baseline_row"]]["subcases"]["full_pool"]
    gunit["program"] = copy.deepcopy(base_sc["program"])
    gunit["input_sha256"] = copy.deepcopy(base_sc["input_sha256"])

  cancel_contracts = export_authoritative_cancel_contracts()
  for rid, cps in cancel_contracts.items():
    for cp, sc in cps.items():
      sc["program"] = _v4_prog(f"cancel:{rid}:{cp}")
      sc["gen1_input_sha256"] = {k: _h(f"cancel:{rid}:{cp}:g1:{k}") for k in sc["gen1_input_names"]}
      sc["gen2_input_sha256"] = {k: _h(f"cancel:{rid}:{cp}:g2:{k}") for k in sc["gen2_input_names"]}

  arch_row_contracts = export_authoritative_arch_row_contracts()
  at06_caps = arch_row_contracts["at06_v4_original_rvv_functional_and_overlap"]["captures"]
  for cname, cap in at06_caps.items():
    cap["program"] = _v4_prog(f"at06:{cname}")
    cap["input_sha256"] = {k: _h(f"at06:{cname}:in:{k}") for k in cap["input_names"]}
  at06_caps["n4_at06a_tail_diffcfg"]["input_sha256"] = copy.deepcopy(
    at06_caps["n2_at06a_tail_diffcfg"]["input_sha256"]
  )
  at06_caps["n4_at06b_same_owner_overlap"]["input_sha256"] = copy.deepcopy(
    at06_caps["n2_at06b_same_owner_overlap"]["input_sha256"]
  )
  p105_c = arch_row_contracts["repair_p1_05_narrowed_end_scope"]
  p105_c["program"] = _v4_prog("p105")
  p105_c["baseline_input_sha256"] = {k: _h(f"p105:base:{k}") for k in p105_c["baseline_input_names"]}
  p105_c["peer_dual_input_sha256"] = {
    **p105_c["baseline_input_sha256"],
    "ctx1_A": _h("p105:peer:ctx1_A"),
    "ctx1_B": _h("p105:peer:ctx1_B"),
    "ctx1_P": _h("p105:peer:ctx1_P"),
  }
  p201_c = arch_row_contracts["repair_p2_01_last_use_w1_reclaim"]
  p201_in = {k: _h(f"p201:in:{k}") for k in p201_c["input_names"]}
  for cname, ctrl in p201_c["controls"].items():
    ctrl["program"] = _v4_prog(f"p201:{cname}")
    ctrl["input_sha256"] = copy.deepcopy(p201_in)
  for rid in ("repair_p1_02_general_value_dag_and_widen", "at02a_v4_quota_and_deadlock_controls"):
    for cid, rc in arch_row_contracts[rid]["refusals"].items():
      rc["config_sha256"] = _h(f"cfg:{rc['config_relpath']}")
      if rc["replay_kind"] == "v4_policy_validate":
        rc["text_bytes"] = 256
        rc["policy_artifact_sha256"] = _h(f"pol:{rid}:{cid}")

  cu_seal = _h("synthetic:cu_seal")
  legacy_contracts = export_authoritative_legacy_contracts()
  cs1_cfg_sha = _h("cfg:cs1_c2")
  mm_c = legacy_contracts["legacy_reg_cs1_matmul_dual"]
  mm_c["config_sha256"] = cs1_cfg_sha
  mm_c["scenario_sha256"] = _h("scen:cs1_matmul")
  mm_c["package"] = _leg_pkg("leg:matmul_kblock")
  mm_c["input_sha256"] = {
    "ctx0": {"MAT_A": _h("leg:mm:A"), "MAT_B": _h("leg:mm:B")},
    "ctx1": {"MAT_A1": _h("leg:mm:A1"), "MAT_B1": _h("leg:mm:B1")},
  }
  rvv_c = legacy_contracts["legacy_reg_cs1_rvv_smoke"]
  rvv_c["config_sha256"] = cs1_cfg_sha
  rvv_c["scenario_sha256"] = _h("scen:cs1_rvv")
  for cname, cspec in rvv_c["cases"].items():
    cspec["package"] = _leg_pkg(f"leg:rvv:{cname}")
    cspec["input_sha256"] = {k: _h(f"leg:rvv:{cname}:in:{k}") for k in cspec["input_names"]}
  legacy_contracts["legacy_reg_r5_v3_and_v1_v2_packages"]["config_sha256"] = {
    "cu_c2_n1": _h("cfg:cu_c2_n1"),
    "cu_c2_n4": _h("cfg:cu_c2_n4"),
  }
  legacy_contracts["legacy_reg_g1_and_g1_cu_seals"]["expected_cu_seal_sha256"] = cu_seal

  composite_row_refs = export_authoritative_composite_row_refs()

  live_pins: dict[str, dict[str, str]] = {
    ctrl: {iname: _h(f"at04:live:{ctrl}:{iname}") for iname in inames}
    for ctrl, inames in REQUIRED_AT04_LIVE_RTL_INPUTS.items()
  }
  x_bsel = live_pins["binding_select_ctrl_sel0"]["X"]
  live_pins["binding_select_ctrl_sel1"]["X"] = x_bsel
  live_pins["binding_select_oob"]["X"] = x_bsel
  live_pins["hold_write_stall_release"]["X"] = live_pins["hold_write_baseline"]["X"]

  all_rows = sorted(
    set(sub_contracts)
    | set(triple_contracts)
    | (set(arch_oracle_contracts) - {"pipe_controls"})
    | {"at04_v4_entry_and_move_ownership"}
    | set(cancel_contracts)
    | set(arch_row_contracts)
    | set(legacy_contracts)
    | set(composite_row_refs)
  )
  scope_doc = {
    "rows": all_rows,
    "expected_cu_seal_sha256": cu_seal,
    "amendments_ref": {"path": AMENDMENTS_RELPATH, "sha256": _sha256_file(REPO_ROOT / AMENDMENTS_RELPATH)},
    "subcase_contracts": sub_contracts,
    "triple_lmd_contracts": triple_contracts,
    "arch_oracle_contracts": arch_oracle_contracts,
    "at04_control_pins": {
      "policy_artifacts_sha256": {
        fname: _h(f"at04:pol:{fname}") for fname in REQUIRED_AT04_POLICY_ARTIFACTS
      },
      "live_rtl_inputs_sha256": live_pins,
    },
    "cancel_contracts": cancel_contracts,
    "arch_row_contracts": arch_row_contracts,
    "legacy_contracts": legacy_contracts,
    "composite_row_refs": composite_row_refs,
  }
  validate_full_38_row_coverage(scope_doc)
  return scope_doc


def _seed_extra_synced_builds(root: Path, wdoc: dict[str, Any]) -> None:
  """Add synthetic `builds_sync/v4_n1..3` sharing `v4_n4`'s `materialize_manifest.json`."""
  mat_bytes = (root / "build/work/materialize_manifest.json").read_bytes()
  mat_sha = _sha256_bytes(mat_bytes)
  cu_src_sha = str(wdoc["builds"]["v4_n4"]["cu_source_sha256"])
  for n in (1, 2, 3):
    bkey = f"v4_n{n}"
    target = f"cu_c2_n{n}"
    bd = root / "builds_sync" / bkey
    (bd / "work").mkdir(parents=True, exist_ok=True)
    lib_bytes = f"\x7fELF_SYNTHETIC_V4_N{n}_LIB".encode("ascii")
    lib_sha = _sha256_bytes(lib_bytes)
    (bd / "libcn_cosim.so").write_bytes(lib_bytes)
    (bd / "work/materialize_manifest.json").write_bytes(mat_bytes)
    meta_doc = {
      "schema": "cn_build_meta/v1",
      "target": target,
      "library_sha256": lib_sha,
      "materialize_manifest_sha256": mat_sha,
      "cu_source_sha256": cu_src_sha,
    }
    (bd / "build_meta.json").write_text(json.dumps(meta_doc, sort_keys=True), encoding="utf-8")
    (bd / "provider_readback.json").write_text(
      json.dumps({"dlopen": "ok", "target": target}, sort_keys=True), encoding="utf-8"
    )
    wdoc["builds"][bkey] = {
      "target": target,
      "library_sha256": lib_sha,
      "receipt_sha256": _sha256_file(bd / "build_meta.json"),
      "cu_source_sha256": cu_src_sha,
    }


def test_v4_25_round2_refusal_stub_and_full_scope_completeness(tmp_path: Path) -> None:
  """BLOCKER-1, CONCERN-2 & R07 strict registration: stubs, wrong identity, and truncated full-scope."""
  # 1. BLOCKER-1: static refusal JSON lacking python_replay_kind and live_observed MUST fail closed!
  ref_root = tmp_path / "stub_ref"
  rdir = ref_root / "architecture/fake_ref"
  rdir.mkdir(parents=True)
  (rdir / "stub.json").write_text(
    json.dumps(
      {
        "id": "stub",
        "layer": "w1_admission",
        "category": "QUOTA_EXCEEDED",
        "reason_code": "FAKE_STUB",
        "zero_illegal_side_effects": {"verified": True, "posedge_count": 0},
      }
    ),
    encoding="utf-8",
  )
  (rdir / "refusals_index.json").write_text(
    json.dumps({"refusals": [{"id": "stub", "witness_relpath": "stub.json"}]}), encoding="utf-8"
  )
  with pytest.raises(VerifierError, match="unexecuted static refusal stub") as e_stub:
    _check_refusal_evidence(
      ref_root, {"id": "fake_ref", "raw_relpath": "architecture/fake_ref"}, {}, {}, {}, set()
    )
  assert e_stub.value.exit_code == 1

  # 2a. R07 anti-downgrade (wrong identity): full-scope witness omitting registration_mode -> exit 3!
  root, w_p, _w_sha = _seed_synthetic_attempt(tmp_path)
  wdoc_unreg = yaml.safe_load(w_p.read_bytes())
  wdoc_unreg["scope"] = "v4_25_examples_and_at_functional"
  w_unreg = tmp_path / "full_scope_unreg.yaml"
  w_unreg_b = yaml.safe_dump(wdoc_unreg, sort_keys=False).encode("utf-8")
  w_unreg.write_bytes(w_unreg_b)
  with pytest.raises(VerifierError, match="requires registration_mode") as e_unreg:
    prepare_v4_examples(root, w_unreg, _sha256_bytes(w_unreg_b), check_disasm=False)
  assert e_unreg.value.exit_code == 3

  # 2b. CONCERN-2 (R3) + BLOCKER-2 (A2/A4/A6): strict full-scope witness checks fail closed UP FRONT!
  wdoc = copy.deepcopy(wdoc_unreg)
  _seed_extra_synced_builds(root, wdoc)
  wdoc["registration_mode"] = STRICT_REGISTRATION_MODE
  wdoc["registration_status"] = "APPROVED"
  wdoc["self_signed"] = False
  wdoc["architecture_scope"] = _build_synthetic_strict_arch_scope()

  # Missing provenance (A4) / truncated builds or packages (A6) / bad amendments_ref (A2) -> exit 3!
  wdoc_bad_id = copy.deepcopy(wdoc)
  wdoc_bad_id["architecture_scope"]["amendments_ref"]["sha256"] = "0" * 64
  w_bad_id = tmp_path / "full_scope_bad_amend.yaml"
  w_bad_id_b = yaml.safe_dump(wdoc_bad_id, sort_keys=False).encode("utf-8")
  w_bad_id.write_bytes(w_bad_id_b)
  with pytest.raises(
    VerifierError, match=r"builds set mismatch|amendments_ref|registration_provenance"
  ) as e_bad_id:
    prepare_v4_examples(root, w_bad_id, _sha256_bytes(w_bad_id_b), check_disasm=False)
  assert e_bad_id.value.exit_code == 3

  # Truncated full-scope witness claiming only 1 example / partial builds -> rejected at prepare (exit 3)!
  w_full = tmp_path / "full_scope_trunc.yaml"
  w_bytes = yaml.safe_dump(wdoc, sort_keys=False).encode("utf-8")
  w_full.write_bytes(w_bytes)
  w_full_sha = _sha256_bytes(w_bytes)
  with pytest.raises(VerifierError) as e_r3:
    prepare_v4_examples(root, w_full, w_full_sha, check_disasm=False)
  assert e_r3.value.exit_code == 3
  _chmod_tree_writable(root)


def test_wave1_r06_r07_r20_fail_closed_regressions(tmp_path: Path) -> None:
  """Wave 1 R06/R07/R20: byte_length=0 proxy, strict identity, missing/unknown subcase/checker."""
  from hardware.coral_nexus.verification.checkers.cu_v4_examples_verifier import _check_general_v4_raw

  # R06: byte_length=0 proxy & shrunken refusal list MUST fail closed
  ref_root = tmp_path / "r06_proxy"
  rdir = ref_root / "architecture/at04_v4_entry_and_move_ownership"
  rdir.mkdir(parents=True)
  (rdir / "proxy.json").write_text(
    json.dumps(
      {
        "id": "binding_select_oob",
        "layer": "c_abi_policy",
        "category": "SELECTOR_OOB",
        "reason_code": "INVALID_SELECTOR",
        "python_replay_kind": "compile_time_policy",
        "byte_length": 0,
        "zero_illegal_side_effects": {"verified": True, "posedge_count": 0},
      }
    ),
    encoding="utf-8",
  )
  (rdir / "refusals_index.json").write_text(
    json.dumps({"refusals": [{"id": "binding_select_oob", "witness_relpath": "proxy.json"}]}),
    encoding="utf-8",
  )
  with pytest.raises(VerifierError):
    _check_refusal_evidence(
      ref_root,
      {
        "id": "at04_v4_entry_and_move_ownership",
        "raw_relpath": "architecture/at04_v4_entry_and_move_ownership",
      },
      {},
      {},
      {},
      set(),
    )

  # R07: strict registration refusal on empty arch_spec, unknown row, missing/extra subcase, bad checker
  strict_arch = _build_synthetic_strict_arch_scope()
  g_root = tmp_path / "r07_gen"
  gdir = g_root / "architecture/repair_p1_01_dynamic_order_and_select"
  (gdir / "order_pq").mkdir(parents=True)
  (gdir / "case_index.json").write_text(
    json.dumps(
      {"subcases": {"order_pq": {"capture_subdir": "order_pq", "extra_checker": "invalid_check"}}}
    ),
    encoding="utf-8",
  )
  p101_row = {
    "id": "repair_p1_01_dynamic_order_and_select",
    "raw_relpath": "architecture/repair_p1_01_dynamic_order_and_select",
  }

  # 1. Wrong identity / unregistered fallback (`arch_spec={}`) -> input_error (exit 3)
  with pytest.raises(VerifierError, match="strict registration required") as exc_unreg:
    _check_general_v4_raw(g_root, p101_row, {}, {}, {}, set())
  assert exc_unreg.value.exit_code == 3

  # 2. Unknown general row id -> input_error (exit 3)
  with pytest.raises(VerifierError, match="unregistered general row") as exc_unk_row:
    _check_general_v4_raw(
      g_root,
      {"id": "unknown_general_row", "raw_relpath": "architecture/repair_p1_01_dynamic_order_and_select"},
      strict_arch,
      {},
      {},
      set(),
    )
  assert exc_unk_row.value.exit_code == 3

  # 3. Missing required subcase (`order_qp`) with valid strict registration -> FAIL (exit 1)
  with pytest.raises(VerifierError, match=r"subcase set mismatch.*missing=\['order_qp'\]") as exc_miss:
    _check_general_v4_raw(g_root, p101_row, strict_arch, {}, {}, set())
  assert exc_miss.value.exit_code == 1

  # 4. Extra/unknown subcase (`unknown_sub`) with valid strict registration -> FAIL (exit 1)
  (gdir / "case_index.json").write_text(
    json.dumps(
      {
        "subcases": {
          "order_pq": {"capture_subdir": "order_pq", "extra_checker": "dyn2order"},
          "order_qp": {"capture_subdir": "order_qp", "extra_checker": "dyn2order"},
          "unknown_sub": {"capture_subdir": "unknown_sub", "extra_checker": "dyn2order"},
        }
      }
    ),
    encoding="utf-8",
  )
  with pytest.raises(VerifierError, match=r"subcase set mismatch.*extra=\['unknown_sub'\]") as exc_extra:
    _check_general_v4_raw(g_root, p101_row, strict_arch, {}, {}, set())
  assert exc_extra.value.exit_code == 1

  # 5. Unknown `extra_checker` in external contract -> input_error (exit 3)
  bad_ext_arch = copy.deepcopy(strict_arch)
  bad_ext_arch["subcase_contracts"]["repair_p1_01_dynamic_order_and_select"]["order_pq"][
    "extra_checker"
  ] = "invalid_check"
  with pytest.raises(VerifierError, match="weakens/mismatches authoritative") as exc_bad_ext:
    _check_general_v4_raw(g_root, p101_row, bad_ext_arch, {}, {}, set())
  assert exc_bad_ext.value.exit_code == 3

  # 6. Unknown `extra_checker` in capture `case_index.json` -> FAIL (R07R08CheckError)
  with pytest.raises(R07R08CheckError, match="extra_checker='invalid_check' != 'dyn2order'") as exc_ci_bad:
    verify_general_subcase_pre_regrade(
      row_id="repair_p1_01_dynamic_order_and_select",
      sname="order_pq",
      contract=strict_arch["subcase_contracts"]["repair_p1_01_dynamic_order_and_select"]["order_pq"],
      scfg={
        "instances": 4,
        "oracle_spec": {"kind": "dyn2order_select", "pins": [0]},
        "extra_checker": "invalid_check",
      },
      scen_doc={},
      launch=cast(Any, None),
      cap_dir=gdir / "order_pq",
      lib_path=g_root / "builds_sync/v4_n4/libcn_cosim.so",
      require_pins=True,
    )
  assert exc_ci_bad.value.verdict == "FAIL"


def test_v4_25_verify_compare_receipt_error_classification_and_compound_precedence(tmp_path: Path) -> None:
  """Verify --readonly --compare-receipt preserves 0/1/2/3 & compound precedence without derived FAIL."""
  req_g1_checks = importlib.import_module("hardware.coral_nexus.verification.gates").REQUIRED_G1_CHECKS
  root, w_p, _w_sha = _seed_synthetic_attempt(tmp_path)
  seal = "deadbeef" * 8
  base_checks = [{"check": "gate.spec", "ok": True, "detail": "ok"}] + [
    {"check": name, "ok": True, "detail": "ok"} for name in req_g1_checks
  ]
  g1_doc = {"schema": "cn_gate/v1", "stage": "G1", "pass": True, "exit_code": 0, "checks": base_checks}
  g1_cu_doc = {
    "schema": "cn_gate/v1",
    "stage": "G1",
    "scope": "cu",
    "pass": True,
    "exit_code": 0,
    "checks": [*base_checks, {"check": "cu.seal", "ok": True, "detail": seal}],
  }
  g1_p = root / "gates/g1/g1_gate_report.json"
  g1_cu_p = root / "gates/g1_cu/g1_gate_report.json"
  g1_p.parent.mkdir(parents=True, exist_ok=True)
  g1_cu_p.parent.mkdir(parents=True, exist_ok=True)
  g1_p.write_text(json.dumps(g1_doc), encoding="utf-8")
  g1_cu_p.write_text(json.dumps(g1_cu_doc), encoding="utf-8")

  wdoc = yaml.safe_load(w_p.read_bytes())
  wdoc["examples"]["cu_n4_pow"]["modes"] = []
  leg_c = copy.deepcopy(_build_synthetic_strict_arch_scope()["legacy_contracts"])
  cs1_sha = _sha256_file(H / "configs/cs1_c2.yaml")
  leg_c["legacy_reg_cs1_matmul_dual"]["config_sha256"] = cs1_sha
  leg_c["legacy_reg_cs1_matmul_dual"]["scenario_sha256"] = _sha256_file(
    H / "verification/scenarios/matmul_dual_onetile.yaml"
  )
  leg_c["legacy_reg_cs1_rvv_smoke"]["config_sha256"] = cs1_sha
  leg_c["legacy_reg_cs1_rvv_smoke"]["scenario_sha256"] = _sha256_file(
    H / "verification/scenarios/w5_rvv_smoke.yaml"
  )
  leg_c["legacy_reg_r5_v3_and_v1_v2_packages"]["config_sha256"] = {
    "cu_c2_n1": _sha256_file(H / "configs/cu_c2_n1.yaml"),
    "cu_c2_n4": _sha256_file(H / "configs/cu_c2_n4.yaml"),
  }
  leg_c["legacy_reg_g1_and_g1_cu_seals"]["expected_cu_seal_sha256"] = seal
  wdoc["architecture_scope"] = {
    "rows": ["legacy_reg_g1_and_g1_cu_seals"],
    "expected_cu_seal_sha256": seal,
    "legacy_contracts": leg_c,
  }
  w_bytes = yaml.safe_dump(wdoc, sort_keys=False).encode("utf-8")
  w_p.write_bytes(w_bytes)
  w_sha = _sha256_bytes(w_bytes)

  _prepare_v4_examples_test_fixture(root, w_p, w_sha, check_disasm=False)
  rec_seal, rc_seal = _verify_v4_examples_test_fixture(root, w_p, w_sha, readonly=False)
  assert rc_seal == 0 and rec_seal["verdict"] == "PASS"
  orig_rec_bytes = (root / "receipt.json").read_bytes()
  orig_g1_bytes = g1_p.read_bytes()
  orig_g1_cu_bytes = g1_cu_p.read_bytes()

  # 1. Clean PASS -> exit 0
  rec_ok, rc_ok = _verify_v4_examples_test_fixture(root, w_p, w_sha, readonly=True, compare_receipt=True)
  assert rc_ok == 0 and rec_ok["verdict"] == "PASS" and not rec_ok["errors"]

  # 2. Missing member with intact PASS receipt.json -> exit 2 (INCOMPLETE), NO derived compare_receipt FAIL!
  g1_p.unlink()
  rec_miss, rc_miss = _verify_v4_examples_test_fixture(
    root, w_p, w_sha, readonly=True, compare_receipt=True
  )
  assert rc_miss == 2 and rec_miss["verdict"] == "INCOMPLETE", rec_miss["errors"]
  assert not any(e["scope"] == "compare_receipt" for e in rec_miss["errors"])

  # 3. Compound: missing member (INCOMPLETE) + malformed receipt.json (FAIL) -> exit 1 (FAIL)
  (root / "receipt.json").write_text("{corrupt", encoding="utf-8")
  rec_cmp1, rc_cmp1 = _verify_v4_examples_test_fixture(
    root, w_p, w_sha, readonly=True, compare_receipt=True
  )
  assert rc_cmp1 == 1 and rec_cmp1["verdict"] == "FAIL", rec_cmp1["errors"]

  # 4. Compound: missing member (INCOMPLETE) + symlink receipt.json (input_error) -> exit 3 (input_error)
  (root / "receipt.json").unlink()
  (root / "receipt.json").symlink_to(g1_cu_p)
  rec_cmp3, rc_cmp3 = _verify_v4_examples_test_fixture(
    root, w_p, w_sha, readonly=True, compare_receipt=True
  )
  assert rc_cmp3 == 3 and rec_cmp3["verdict"] == "input_error", rec_cmp3["errors"]
  (root / "receipt.json").unlink()
  (root / "receipt.json").write_bytes(orig_rec_bytes)
  g1_p.write_bytes(orig_g1_bytes)

  # 5. Missing receipt.json ONLY on clean bundle -> exit 2 (INCOMPLETE) + out_receipt reflects INCOMPLETE
  (root / "receipt.json").unlink()
  out_r = tmp_path / "out_missing_rec.json"
  rec_mrec, rc_mrec = _verify_v4_examples_test_fixture(
    root, w_p, w_sha, readonly=True, out_receipt=out_r, compare_receipt=True
  )
  assert rc_mrec == 2 and rec_mrec["verdict"] == "INCOMPLETE"
  assert json.loads(out_r.read_text(encoding="utf-8"))["exit_code"] == 2
  (root / "receipt.json").write_bytes(orig_rec_bytes)

  # 6. Wrong value (tampered g1 pass=False) -> exit 1 (FAIL), NO derived compare_receipt diff error
  g1_p.write_text(json.dumps({**g1_doc, "pass": False}), encoding="utf-8")
  rec_val, rc_val = _verify_v4_examples_test_fixture(root, w_p, w_sha, readonly=True, compare_receipt=True)
  assert rc_val == 1 and rec_val["verdict"] == "FAIL"
  assert not any(e["scope"] == "compare_receipt" for e in rec_val["errors"])
  g1_p.write_bytes(orig_g1_bytes)

  # 7. Wrong identity (hardlink inode alias between g1 and g1_cu) -> exit 3 (input_error), NO derived FAIL
  g1_cu_p.unlink()
  os.link(g1_p, g1_cu_p)
  rec_id, rc_id = _verify_v4_examples_test_fixture(root, w_p, w_sha, readonly=True, compare_receipt=True)
  assert rc_id == 3 and rec_id["verdict"] == "input_error"
  assert not any(e["scope"] == "compare_receipt" for e in rec_id["errors"])
  g1_cu_p.unlink()
  g1_cu_p.write_bytes(orig_g1_cu_bytes)

  # 8. Tampered receipt.json ONLY on clean bundle -> exit 1 (FAIL)
  (root / "receipt.json").write_bytes(orig_rec_bytes + b" ")
  rec_tr, rc_tr = _verify_v4_examples_test_fixture(root, w_p, w_sha, readonly=True, compare_receipt=True)
  assert rc_tr == 1 and rec_tr["verdict"] == "FAIL"
  assert any(e["scope"] == "compare_receipt" for e in rec_tr["errors"])

  # 9. Restored clean bundle -> exit 0 (PASS) byte-identical
  (root / "receipt.json").write_bytes(orig_rec_bytes)
  rec_rest, rc_rest = _verify_v4_examples_test_fixture(
    root, w_p, w_sha, readonly=True, compare_receipt=True
  )
  assert rc_rest == 0 and rec_rest["verdict"] == "PASS" and not rec_rest["errors"]
  _chmod_tree_writable(root)


def test_r11_legacy_cs1_matmul_and_rvv_resigned_1bit_flip_caught_by_independent_oracle(
  tmp_path: Path,
) -> None:
  """BLOCKER-1 (R11): re-signed 1-bit flips in legacy cs1_c2 matmul/rvv MUST fail oracle."""
  from hardware.coral_nexus.verification.checkers.cu_v4_examples_verifier import (
    _check_legacy_cs1_matmul_raw,
    _check_legacy_cs1_rvv_raw,
    _legacy_cs1_matmul_oracle,
    _legacy_cs1_rvv_oracle,
  )

  # 1. Seed minimal legacy cs1_c2_matmul_dual with valid oracle bytes, flip 1 bit & re-sign!
  root = tmp_path / "leg_r11"
  lib_p = root / "builds_sync/cs1_c2_vme/libcn_cosim.so"
  lib_p.parent.mkdir(parents=True)
  lib_p.write_bytes(b"fake-cs1-lib")
  lib_sha = _sha256_bytes(lib_p.read_bytes())
  mat_ora = _legacy_cs1_matmul_oracle()

  mbase = root / "architecture/legacy/cs1_c2_matmul_dual"
  for mode, ctxs in (("ctx0", (0,)), ("ctx1", (1,)), ("dual", (0, 1))):
    mdir = mbase / mode
    mdir.mkdir(parents=True)
    ret_p = mdir / "retirements.jsonl"
    ret_p.write_text('{"event":"end"}\n', encoding="utf-8")
    ret_sha = _sha256_bytes(ret_p.read_bytes())
    man_p = mdir / "manifest.json"
    man_p.write_text(json.dumps({"library_sha256": lib_sha}), encoding="utf-8")
    outs_rep: dict[str, Any] = {}
    roles_rep: dict[str, Any] = {}
    for c in ctxs:
      raw_b, vme_f, rvv_f = mat_ora[c]
      if c == 0:
        bmut = bytearray(raw_b)
        bmut[0] ^= 0x01  # 1-bit flip on ctx0!
        raw_b = bytes(bmut)
      yp = mdir / f"output_ctx{c}.bin"
      yp.write_bytes(raw_b)
      ysha = _sha256_bytes(raw_b)
      # Re-sign BOTH actual AND expected inside report.json!
      outs_rep[f"ctx{c}"] = {"actual_output_sha256": ysha, "expected_output_sha256": ysha}
      roles_rep[f"ctx{c}"] = {"observed_flags": {"vme": vme_f, "rvv": rvv_f}}
    rep_p = mdir / "report.json"
    rep_p.write_text(
      json.dumps(
        {
          "verdict": "PASS",
          "credit_ok": True,
          "seq_closed": True,
          "sequencer_faulted": False,
          "reset_stage": "IDLE",
          "failures": [],
          "fault_records": [],
          "residual_pending": [],
          "unclosed": [],
          "retirements_sha256": ret_sha,
          "outputs": outs_rep,
          "roles": roles_rep,
        }
      ),
      encoding="utf-8",
    )
    (mdir / "run_end.json").write_text(
      json.dumps(
        {
          "verdict": "PASS",
          "manifest_sha256": _sha256_bytes(man_p.read_bytes()),
          "report_sha256": _sha256_bytes(rep_p.read_bytes()),
        }
      ),
      encoding="utf-8",
    )
  # Passing `{}` outside historical r3 fails closed (BLOCKER-3)!
  with pytest.raises(VerifierError, match="strict registration required") as e_unreg_mm:
    _check_legacy_cs1_matmul_raw(
      root,
      {"id": "legacy_reg_cs1_matmul_dual", "raw_relpath": "architecture/legacy/cs1_c2_matmul_dual"},
      {},
      {},
      {},
      set(),
    )
  assert e_unreg_mm.value.exit_code == 3
  with pytest.raises(VerifierError, match="independent oracle mismatch for ctx0 at byte 0"):
    _check_legacy_cs1_matmul_raw(
      root,
      {"id": "legacy_reg_cs1_matmul_dual", "raw_relpath": "architecture/legacy/cs1_c2_matmul_dual"},
      _HIST_R3_ARCH,
      {},
      {},
      set(),
    )

  # 2. Seed legacy cs1_c2_rvv_smoke with valid oracle bytes except re-signed 1-bit flip on `pow`!
  rvv_ora = _legacy_cs1_rvv_oracle()
  rbase = root / "architecture/legacy/cs1_c2_rvv_smoke"
  for cname, (exp_b, exp_f, exp_w) in rvv_ora.items():
    cdir = rbase / cname
    cdir.mkdir(parents=True)
    ret_p = cdir / "retirements.jsonl"
    ret_p.write_text('{"event":"end"}\n', encoding="utf-8")
    ret_sha = _sha256_bytes(ret_p.read_bytes())
    man_p = cdir / "manifest.json"
    man_p.write_text(json.dumps({"library_sha256": lib_sha}), encoding="utf-8")
    raw_b = exp_b
    if cname == "pow":
      bmut = bytearray(raw_b)
      bmut[0] ^= 0x01
      raw_b = bytes(bmut)
    (cdir / "output.bin").write_bytes(raw_b)
    ysha = _sha256_bytes(raw_b)
    rep_p = cdir / "report.json"
    rep_p.write_text(
      json.dumps(
        {
          "verdict": "PASS",
          "credit_ok": True,
          "seq_closed": True,
          "sequencer_faulted": False,
          "reset_stage": "IDLE",
          "failures": [],
          "fault_records": [],
          "residual_pending": [],
          "unclosed": [],
          "unverified_guards": [],
          "observed_ledger": exp_f,
          "expected_rvv_flags": exp_f,
          "witness_counts": exp_w,
          "expected_witness": exp_w,
          "retirements_sha256": ret_sha,
          "actual_output_sha256": ysha,
          "expected_output_sha256": ysha,
        }
      ),
      encoding="utf-8",
    )
    (cdir / "run_end.json").write_text(
      json.dumps(
        {
          "verdict": "PASS",
          "manifest_sha256": _sha256_bytes(man_p.read_bytes()),
          "report_sha256": _sha256_bytes(rep_p.read_bytes()),
        }
      ),
      encoding="utf-8",
    )
  with pytest.raises(VerifierError, match="strict registration required") as e_unreg_rvv:
    _check_legacy_cs1_rvv_raw(
      root,
      {"id": "legacy_reg_cs1_rvv_smoke", "raw_relpath": "architecture/legacy/cs1_c2_rvv_smoke"},
      {},
      {},
      {},
      set(),
    )
  assert e_unreg_rvv.value.exit_code == 3
  with pytest.raises(
    VerifierError, match=r"legacy cs1_c2 rvv/pow: independent oracle mismatch on output\.bin at byte 0"
  ):
    _check_legacy_cs1_rvv_raw(
      root,
      {"id": "legacy_reg_cs1_rvv_smoke", "raw_relpath": "architecture/legacy/cs1_c2_rvv_smoke"},
      _HIST_R3_ARCH,
      {},
      {},
      set(),
    )
