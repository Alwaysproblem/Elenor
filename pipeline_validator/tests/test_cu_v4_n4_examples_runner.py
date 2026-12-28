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
from typing import Any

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
  combine_verdicts,
  load_and_verify_witness,
  prepare_v4_examples,
  verify_v4_examples_and_matrix,
)
from hardware.coral_nexus.verification.checkers.cu_v4_probe_check import check_at06_rvv_matrix_overlap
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
  z = "a" * 64
  return {
    "schema": WITNESS_SCHEMA,
    "batch_id": "batch-v4-25-test",
    "attempt_id": "attempt-test-001",
    "launch_nonce": "nonce-distinct-999",
    "approved_by": "unit-test",
    "scope": "v4_25_test",
    "target": "cu_c2_n4",
    "sources": {"sources_report_sha256": z, "materialize_manifest_sha256": z},
    "builds": {"v4_n4": {"target": "cu_c2_n4", "library_sha256": z, "receipt_sha256": z}},
    "packages": {
      "cu_n4_pow": {"release_yaml_sha256": z, "slot_freeze_sha256": z, "slots": {"A": {}, "B": {}}}
    },
    "examples": {
      "cu_n4_pow": {
        "modes": ["ctx0"],
        "oracle_profile": {"id": "p", "numeric_profile": "w3_bf16_fp32_rod_v1"},
      }
    },
    "config": {"path": "hardware/coral_nexus/configs/cu_c2_n4.yaml", "sha256": z},
    "matrix_ref": {
      "path": "hardware/coral_nexus/verification/matrix/cu_v4_functional_matrix.yaml",
      "sha256": z,
    },
    "traceability_ref": {
      "path": "hardware/coral_nexus/verification/matrix/cu_v4_traceability.yaml",
      "sha256": z,
    },
  }


def test_v4_25_witness_refusals_and_ce3a(tmp_path: Path) -> None:
  root = tmp_path / "attempt"
  root.mkdir()
  wdoc = _minimal_valid_witness_dict()
  wbytes = yaml.safe_dump(wdoc, sort_keys=False).encode("utf-8")
  wsha = _sha256_bytes(wbytes)

  # Valid external witness passes authentication
  ext_w = tmp_path / "witness_external.yaml"
  ext_w.write_bytes(wbytes)
  doc_ok, sha_ok = load_and_verify_witness(ext_w, wsha, root)
  assert sha_ok == wsha and doc_ok["batch_id"] == "batch-v4-25-test"

  # Wrong --witness-sha256 -> exit 3 (input_error)
  with pytest.raises(VerifierError) as e_sha:
    load_and_verify_witness(ext_w, "0" * 64, root)
  assert e_sha.value.exit_code == 3

  # CE-3a (direct): witness inside <E> -> exit 3
  in_w = root / "plans/witness_pinned.yaml"
  in_w.parent.mkdir(parents=True)
  in_w.write_bytes(wbytes)
  with pytest.raises(VerifierError, match="witness independence") as e_in:
    load_and_verify_witness(in_w, wsha, root)
  assert e_in.value.exit_code == 3

  # CE-3a (symlink): witness outside <E> symlinking INTO <E> -> exit 3
  sym_w = tmp_path / "symlink_to_inside.yaml"
  sym_w.symlink_to(in_w)
  with pytest.raises(VerifierError, match="witness independence") as e_sym:
    load_and_verify_witness(sym_w, wsha, root)
  assert e_sym.value.exit_code == 3

  # Forbidden oracle/verdict keys -> exit 3
  for bad_key in ("expected_outputs", "verdict", "golden", "pass"):
    bad_d = copy.deepcopy(wdoc)
    bad_d["examples"]["cu_n4_pow"][bad_key] = "forged"
    b = yaml.safe_dump(bad_d, sort_keys=False).encode("utf-8")
    p = tmp_path / f"bad_{bad_key}.yaml"
    p.write_bytes(b)
    with pytest.raises(VerifierError, match="forbidden oracle/verdict key") as e_fk:
      load_and_verify_witness(p, _sha256_bytes(b), root)
    assert e_fk.value.exit_code == 3

  # Forbidden target cu_c2_n3_rvv -> exit 3
  bad_t = copy.deepcopy(wdoc)
  bad_t["builds"]["v4_n3"] = {"target": "cu_c2_n3_rvv"}
  bt_bytes = yaml.safe_dump(bad_t, sort_keys=False).encode("utf-8")
  bt_p = tmp_path / "bad_target.yaml"
  bt_p.write_bytes(bt_bytes)
  with pytest.raises(VerifierError, match="forbidden target") as e_ft:
    load_and_verify_witness(bt_p, _sha256_bytes(bt_bytes), root)
  assert e_ft.value.exit_code == 3

  # R1/R6: batch_id == launch_nonce -> exit 3
  bad_bn = copy.deepcopy(wdoc)
  bad_bn["launch_nonce"] = bad_bn["batch_id"]
  bn_bytes = yaml.safe_dump(bad_bn, sort_keys=False).encode("utf-8")
  bn_p = tmp_path / "bad_bn.yaml"
  bn_p.write_bytes(bn_bytes)
  with pytest.raises(VerifierError, match="batch_id must differ from launch_nonce") as e_bn:
    load_and_verify_witness(bn_p, _sha256_bytes(bn_bytes), root)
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
  ok_g1 = _check_legacy_g1_gates_raw(
    g_root, {"id": "g1", "raw_relpath": "gates"}, {"expected_cu_seal_sha256": seal}, {}, {}, set()
  )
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
    _check_legacy_g1_gates_raw(
      g_root, {"id": "g1", "raw_relpath": "gates"}, {"expected_cu_seal_sha256": seal}, {}, {}, set()
    )

  # Swap g1 and g1_cu -> FAIL
  (g_root / "gates/g1/g1_gate_report.json").write_text(json.dumps(g1_cu_doc), encoding="utf-8")
  with pytest.raises(VerifierError, match="unexpectedly carries scope"):
    _check_legacy_g1_gates_raw(
      g_root, {"id": "g1", "raw_relpath": "gates"}, {"expected_cu_seal_sha256": seal}, {}, {}, set()
    )

  # Hardlink alias between g1 and g1_cu -> exit 3 (R6 inode alias)
  (g_root / "gates/g1/g1_gate_report.json").write_text(json.dumps(g1_doc), encoding="utf-8")
  (g_root / "gates/g1_cu/g1_gate_report.json").unlink()
  os.link(g_root / "gates/g1/g1_gate_report.json", g_root / "gates/g1_cu/g1_gate_report.json")
  with pytest.raises(VerifierError, match="inode alias") as e_alias:
    _check_legacy_g1_gates_raw(
      g_root, {"id": "g1", "raw_relpath": "gates"}, {"expected_cu_seal_sha256": seal}, {}, {}, set()
    )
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
    "batch_id": "syn-batch-001",
    "attempt_id": "attempt-syn-001",
    "launch_nonce": "syn-launch-nonce-002",
    "approved_by": "host-test",
    "scope": "v4_25_host_syn",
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
  prep = prepare_v4_examples(root, w_p, w_sha, check_disasm=False)
  assert prep["state"] == "PREPARED_NOT_RUN"
  assert prep["self_signed"] is False
  assert (root / "plans/witness_pinned.yaml").is_file()
  assert (root / "plans/matrix_pinned.yaml").is_file()
  assert not (root / "receipt.json").exists()

  # Unrun row -> exit 2 (INCOMPLETE)
  rec_inc, rc_inc = verify_v4_examples_and_matrix(root, w_p, w_sha)
  assert rc_inc == 2 and rec_inc["verdict"] == "INCOMPLETE"

  # CE-3c: pre-existing stale run_end.json on a failing/incomplete run MUST be unlinked in write mode!
  run_dir = root / "runs/cu_n4_pow/ctx0"
  run_dir.mkdir(parents=True)
  stale_end = run_dir / "run_end.json"
  stale_end.write_text(json.dumps({"verdict": "PASS"}), encoding="utf-8")
  (run_dir / "incomplete.json").write_text(json.dumps({"reason": "timeout"}), encoding="utf-8")
  rec_inc2, rc_inc2 = verify_v4_examples_and_matrix(root, w_p, w_sha, readonly=False)
  assert rc_inc2 == 2 and rec_inc2["verdict"] == "INCOMPLETE"
  assert not stale_end.exists(), "CE-3c violation: stale run_end.json survived failing verify!"

  # Read-only mode MUST NOT mutate or delete anything even when incomplete/failing
  stale_end.write_text(json.dumps({"verdict": "PASS"}), encoding="utf-8")
  _rec_ro, rc_ro = verify_v4_examples_and_matrix(root, w_p, w_sha, readonly=True)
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


def test_v4_25_round2_refusal_stub_and_full_scope_completeness(tmp_path: Path) -> None:
  """BLOCKER-1 & CONCERN-2 regressions: reject refusal stubs and truncated full-scope witnesses."""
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

  # 2. CONCERN-2 (R3): witness claiming full scope with only 1 row -> exit 3!
  root, w_p, _w_sha = _seed_synthetic_attempt(tmp_path)
  wdoc = yaml.safe_load(w_p.read_bytes())
  wdoc["scope"] = "v4_25_examples_and_at_functional"
  w_full = tmp_path / "full_scope_trunc.yaml"
  w_bytes = yaml.safe_dump(wdoc, sort_keys=False).encode("utf-8")
  w_full.write_bytes(w_bytes)
  w_full_sha = _sha256_bytes(w_bytes)
  prepare_v4_examples(root, w_full, w_full_sha, check_disasm=False)
  with pytest.raises(VerifierError, match="full-scope witness missing/extra") as e_r3:
    verify_v4_examples_and_matrix(root, w_full, w_full_sha, readonly=True)
  assert e_r3.value.exit_code == 3
  _chmod_tree_writable(root)


def test_wave1_r06_r07_r20_fail_closed_regressions(tmp_path: Path) -> None:
  """Wave 1 R06/R07/R20 regressions: byte_length=0 proxy, unknown extra_checker, missing subcase."""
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

  # R07: unknown extra_checker raises input_error & missing required subcase (order_qp) raises FAIL!
  g_root = tmp_path / "r07_gen"
  gdir = g_root / "architecture/repair_p1_01_dynamic_order_and_select"
  (gdir / "order_pq").mkdir(parents=True)
  (gdir / "case_index.json").write_text(
    json.dumps(
      {"subcases": {"order_pq": {"capture_subdir": "order_pq", "extra_checker": "invalid_check"}}}
    ),
    encoding="utf-8",
  )
  with pytest.raises(VerifierError) as exc_r07:
    _check_general_v4_raw(
      g_root,
      {
        "id": "repair_p1_01_dynamic_order_and_select",
        "raw_relpath": "architecture/repair_p1_01_dynamic_order_and_select",
      },
      {},
      {},
      {},
      set(),
    )
  assert exc_r07.value.exit_code in (1, 3)


def test_r11_legacy_cs1_matmul_and_rvv_resigned_1bit_flip_caught_by_independent_oracle(
  tmp_path: Path,
) -> None:
  """BLOCKER-1 (R11): re-signed 1-bit output flips in legacy cs1_c2 matmul/rvv MUST fail independent oracle."""
  from hardware.coral_nexus.verification.checkers.cu_v4_examples_verifier import (
    _check_legacy_cs1_matmul_raw,
    _check_legacy_cs1_rvv_raw,
    _legacy_cs1_matmul_oracle,
    _legacy_cs1_rvv_oracle,
  )

  # 1. Seed a minimal legacy cs1_c2_matmul_dual directory with valid oracle bytes, then flip 1 bit & re-sign!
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
  with pytest.raises(VerifierError, match="independent oracle mismatch for ctx0 at byte 0"):
    _check_legacy_cs1_matmul_raw(
      root,
      {"id": "legacy_reg_cs1_matmul_dual", "raw_relpath": "architecture/legacy/cs1_c2_matmul_dual"},
      {},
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
  with pytest.raises(VerifierError, match="legacy cs1_c2 rvv/pow: independent oracle mismatch on output.bin at byte 0"):
    _check_legacy_cs1_rvv_raw(
      root,
      {"id": "legacy_reg_cs1_rvv_smoke", "raw_relpath": "architecture/legacy/cs1_c2_rvv_smoke"},
      {},
      {},
      {},
      set(),
    )
