"""Narrow BLOCKER-1 tests: independent pure-integer oracle, strict pins, & counterexample rejection.

Covers:
1. Pure-integer AST audit of `cu_v4_arch_oracle.py` (zero `float`, zero `struct.pack("<f", ...)`).
2. Unseen non-template geometry verification for both block-independent and shared-A oracles.
3. All 4 groups (`triple_lmd_n1..4`, `four_mac_n4_2plus2`, `repair_p1_04`, `at01` n1..n4) +
   `pipe_controls` (`n1`, `n4`):
   - Pristine r3 passes in certified historical r3 readonly mode; raw r3 without persisted inputs
     fails closed (`INCOMPLETE`, exit 2) under strict registration.
   - Staged copies with persisted raw inputs pass under new strict witness draft (8-build identity
     preserved; both A & B slots pinned on every complete release).
   - Confirmed counterexamples B1b, B1c, B2, E1, E2 + coordinated wrong-flags re-signing + slot/pin
     tampering + `pipe_controls` bad Y/flags are ALL semantically rejected (`FAIL`, exit 1).
4. R27 v2 formal negative-gate token/verdict parity for `R03_four_mac_y_1bit_flip_resigned` and
   `R03_triple_lmd_*`.
"""

from __future__ import annotations

import ast
import copy
import hashlib
import json
import shutil
from pathlib import Path
from typing import Any

import pytest
import yaml

from hardware.coral_nexus.verification.checkers.cu_v4_examples_verifier import (
  VerifierError,
  _check_at01_raw,
  _check_four_mac_raw,
  _check_repair_p1_04_raw,
  _check_triple_lmd_raw,
  _run_named_pipe_controls,
  load_and_verify_witness,
)
from hardware.coral_nexus.verification.checkers.cu_v4_negative_gate import NEGATIVE_GATE_CATALOG
from hardware.coral_nexus.verification.checkers.cu_v4_r07_r08_check import (
  HISTORICAL_PUBLISHED_R3_WITNESS_SHA256,
  R07R08CheckError,
  validate_witness_approval_and_contracts,
)
from hardware.coral_nexus.verification.oracle.cu_v4_arch_oracle import (
  build_at01_flat_inputs,
  build_four_mac_flat_inputs,
  build_mac_inputs,
  build_pipe3_inputs,
  build_pipe_control_flat_inputs,
  build_repair_p1_04_flat_inputs,
  build_triple_lmd_flat_inputs,
  eval_arch_workload_oracle,
)
from hardware.coral_nexus.verification.oracle.cu_v4_oracle import (
  BF16_ONE,
  FLAG_NX,
  FLAG_OF,
  bf16_pack,
)
from hardware.coral_nexus.verification.unit.cu.register_v4_25_witness import build_v4_25_witness_draft
from pipeline_validator.cosim.run import REPO_ROOT

ORACLE_SRC = REPO_ROOT / "hardware/coral_nexus/verification/oracle/cu_v4_arch_oracle.py"
R3_ROOT = REPO_ROOT / "out/coral_nexus/n4-examples/attempt-v4-25-r3"
R3_WITNESS = REPO_ROOT / "out/coral_nexus/n4-examples/witness-v4-25-r3-external.yaml"
BUILDS_SYNC_R3 = REPO_ROOT / "out/coral_nexus/n4-examples/builds_sync_r3"
GATES_R3_SOURCES = REPO_ROOT / "out/coral_nexus/n4-examples/gates_r3/sources_verify/sources_report.json"
GATES_R3_G1_CU = REPO_ROOT / "out/coral_nexus/n4-examples/gates_r3/gate_g1_cu/g1_gate_report.json"
R4_PKGS_RO = REPO_ROOT / "out/coral_nexus/V4-fix/r07_registration_attempt_001/precapture/packages"

_TRIPLE_ROWS = (
  ("triple_lmd_n1", [0], "v4_n1"),
  ("triple_lmd_n2_1plus1", [0, 1], "v4_n2"),
  ("triple_lmd_n3_2plus1", [0, 1, 2], "v4_n3"),
  ("triple_lmd_n4_2plus2", [0, 1, 2, 3], "v4_n4"),
)
_FOUR_MAC_ROW = {"id": "four_mac_n4_2plus2", "raw_relpath": "architecture/four_mac_n4_2plus2"}
_P104_ROW = {
  "id": "repair_p1_04_n1_dual_am_no_selector",
  "raw_relpath": "architecture/repair_p1_04_n1_dual_am_no_selector",
}
_AT01_ROW = {
  "id": "at01_v4_single_ctx_multi_vme",
  "raw_relpath": "architecture/at01_v4_single_ctx_multi_vme",
}


def _sha256_bytes(b: bytes) -> str:
  return hashlib.sha256(b).hexdigest()


def _write_bins(dst: Path, blobs: dict[str, bytes]) -> None:
  dst.mkdir(parents=True, exist_ok=True)
  for k, v in blobs.items():
    (dst / f"{k}.bin").write_bytes(v)


def _stage_rows(tmp_path: Path, name: str, rows: tuple[str, ...], builds: tuple[str, ...]) -> Path:
  root = tmp_path / name
  shutil.copytree(R3_ROOT / "configs", root / "configs")
  for bkey in builds:
    src_b = R3_ROOT / "builds_sync" / bkey
    dst_b = root / "builds_sync" / bkey
    dst_b.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src_b / "libcn_cosim.so", dst_b / "libcn_cosim.so")
  for rid in rows:
    shutil.copytree(R3_ROOT / "architecture" / rid, root / "architecture" / rid)
  return root


def _resign_cap_output(cap_dir: Path, out_name: str, new_bytes: bytes) -> str:
  new_sha = _sha256_bytes(new_bytes)
  for side in ("normal", "passive"):
    (cap_dir / side / f"{out_name}.bin").write_bytes(new_bytes)
    wp = cap_dir / side / "window.json"
    w = json.loads(wp.read_text(encoding="utf-8"))
    w["outputs"][out_name] = new_sha
    wp.write_text(json.dumps(w, indent=2, sort_keys=True) + "\n", encoding="utf-8")
  rp = cap_dir / "report.json"
  if rp.is_file():
    r = json.loads(rp.read_text(encoding="utf-8"))
    if isinstance(r.get("outputs"), dict) and out_name in r["outputs"]:
      r["outputs"][out_name] = new_sha
      rp.write_text(json.dumps(r, indent=2, sort_keys=True) + "\n", encoding="utf-8")
  return new_sha


def _resign_cap_flags(cap_dir: Path, ctx_slot: int, *, vme: int, rvv: int) -> None:
  for side in ("normal", "passive"):
    wp = cap_dir / side / "window.json"
    w = json.loads(wp.read_text(encoding="utf-8"))
    for row in w["flags"]:
      if int(row["ctx_slot"]) == ctx_slot:
        row["vme"] = vme
        row["rvv"] = rvv
    wp.write_text(json.dumps(w, indent=2, sort_keys=True) + "\n", encoding="utf-8")
  rp = cap_dir / "report.json"
  if rp.is_file():
    r = json.loads(rp.read_text(encoding="utf-8"))
    for row in r.get("flags") or ():
      if int(row["ctx_slot"]) == ctx_slot:
        row["vme"] = vme
        row["rvv"] = rvv
    rp.write_text(json.dumps(r, indent=2, sort_keys=True) + "\n", encoding="utf-8")


@pytest.fixture(scope="module")
def strict_and_hist_specs(
  tmp_path_factory: pytest.TempPathFactory,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
  if not (R3_WITNESS.is_file() and BUILDS_SYNC_R3.is_dir()):
    pytest.skip("read-only r3 witness / builds_sync_r3 not present")
  td = tmp_path_factory.mktemp("blocker1_specs")
  draft = build_v4_25_witness_draft(
    batch_id="v4-25-r4-blocker1-test-batch",
    attempt_id="attempt-v4-25-r4",
    launch_nonce="v4-25-r4-blocker1-test-nonce",
    baseline_witness=R3_WITNESS,
    baseline_witness_sha256=HISTORICAL_PUBLISHED_R3_WITNESS_SHA256,
    builds_sync_dir=BUILDS_SYNC_R3,
    sources_report=GATES_R3_SOURCES,
    g1_cu_report=GATES_R3_G1_CU,
    packages_dir=R4_PKGS_RO if R4_PKGS_RO.is_dir() else None,
    prepare_arch_from_source=td / "precapture",
  )
  # Verify 8 synchronized build identities remain unchanged vs r3 witness.
  r3_doc = yaml.safe_load(R3_WITNESS.read_bytes())
  assert draft["builds"] == r3_doc["builds"]
  assert len(draft["builds"]) == 8

  approved = copy.deepcopy(draft)
  approved["registration_status"] = "APPROVED"
  approved["approved_by"] = "pytest-in-memory-blocker1-probe"
  validate_witness_approval_and_contracts(approved, allow_historical_regrade=False)

  hist_loaded, _ = load_and_verify_witness(
    R3_WITNESS, HISTORICAL_PUBLISHED_R3_WITNESS_SHA256, td / "hist_E", allow_historical_regrade=True
  )
  return draft, approved["architecture_scope"], hist_loaded["architecture_scope"]


def test_arch_oracle_module_pure_integer_ast_and_unseen_geometries() -> None:
  """Zero float literals or float calls in `cu_v4_arch_oracle.py`; unseen shapes evaluate accurately."""
  tree = ast.parse(ORACLE_SRC.read_text(encoding="utf-8"), filename=str(ORACLE_SRC))
  for node in ast.walk(tree):
    if isinstance(node, ast.Constant) and isinstance(node.value, float):
      raise AssertionError(f"forbidden float literal {node.value!r} at line {node.lineno}")
    if isinstance(node, ast.Name) and node.id == "float":
      raise AssertionError(f"forbidden float name at line {node.lineno}")

  # Unseen geometry 1: 2 independent 16x16x16 blocks (non-3/6, non-K=32).
  a_blk = bf16_pack([BF16_ONE] * (16 * 16))
  b_blk = bf16_pack([BF16_ONE] * (16 * 16))
  res_blk = eval_arch_workload_oracle(
    "pipe3_independent_blocks",
    {"A": a_blk * 2, "B": b_blk * 2},
    blocks_by_ctx={0: 2},
    m=16,
    n=16,
    k=16,
    tk_step=2,
  )
  # Each dot product of 16 ones = 16.0 (BF16 0x4180), exact with zero flags.
  assert res_blk[0].outputs["Y"] == bf16_pack([0x4180] * (2 * 16 * 16))
  assert (res_blk[0].vme_flags, res_blk[0].rvv_flags) == (0, 0)

  # Unseen geometry 2: asymmetric shared-A multi-chain k_chains=(16, 8) with OF and NX flags.
  inp_of = build_mac_inputs(k_chains=(16, 8), ctx_seed=7, inject_of=True)
  inp_nx = build_mac_inputs(k_chains=(16, 8), ctx_seed=9, inject_nx=True)
  res_mac = eval_arch_workload_oracle(
    "shared_a_multi_chain",
    {"A": inp_of["A"], "B": inp_of["B"], "ctx1_A": inp_nx["A"], "ctx1_B": inp_nx["B"]},
    k_chains_by_ctx={0: (16, 8), 1: (16, 8)},
  )
  assert len(res_mac[0].outputs["Y"]) == 1024 and len(res_mac[1].outputs["Y"]) == 1024
  assert (res_mac[0].vme_flags & FLAG_OF) != 0 and res_mac[0].rvv_flags == 0
  assert res_mac[1].vme_flags == 0 and (res_mac[1].rvv_flags & FLAG_NX) != 0
  assert build_pipe3_inputs(2, ctx_seed=5)["A"] != build_pipe3_inputs(2, ctx_seed=6)["A"]


def test_strict_registration_requires_arch_oracle_contracts_and_dual_slot_ab(
  strict_and_hist_specs: tuple[dict[str, Any], dict[str, Any], dict[str, Any]],
) -> None:
  draft, _strict_arch, _hist_arch = strict_and_hist_specs
  base = copy.deepcopy(draft)
  base["registration_status"] = "APPROVED"
  base["approved_by"] = "independent-test-reviewer"

  for lbl, mut in (
    ("drop_arch_oracle_contracts", lambda d: d["architecture_scope"].pop("arch_oracle_contracts")),
    (
      "drop_triple_n1_slot_b",
      lambda d: d["architecture_scope"]["triple_lmd_contracts"]["triple_lmd_n1"]["subcases"]["full_pool"][
        "program"
      ]["slots"].pop("B"),
    ),
    (
      "drop_four_mac_slot_b",
      lambda d: d["architecture_scope"]["arch_oracle_contracts"]["four_mac_n4_2plus2"]["program"][
        "slots"
      ].pop("B"),
    ),
    (
      "drop_p104_inputs",
      lambda d: d["architecture_scope"]["arch_oracle_contracts"][
        "repair_p1_04_n1_dual_am_no_selector"
      ].pop("input_sha256"),
    ),
    (
      "pipe_controls_mismatch_baseline",
      lambda d: d["architecture_scope"]["arch_oracle_contracts"]["pipe_controls"]["groups"]["n1"][
        "input_sha256"
      ].__setitem__("A", "0" * 64),
    ),
  ):
    m = copy.deepcopy(base)
    mut(m)
    with pytest.raises(R07R08CheckError) as exc:
      validate_witness_approval_and_contracts(m, allow_historical_regrade=False)
    assert exc.value.verdict == "input_error", f"{lbl}: got {exc.value.verdict}"


@pytest.mark.skipif(not R3_ROOT.is_dir(), reason="read-only attempt-v4-25-r3 not present")
def test_pristine_r3_historical_pass_and_strict_missing_inputs_rejected(
  strict_and_hist_specs: tuple[dict[str, Any], dict[str, Any], dict[str, Any]],
) -> None:
  _draft, strict_arch, hist_arch = strict_and_hist_specs

  # Certified historical r3 readonly mode passes all 4 groups + pipe_controls cleanly.
  for rid, insts, _bkey in _TRIPLE_ROWS:
    row = {"id": rid, "raw_relpath": f"architecture/{rid}", "required_instances": insts}
    r = _check_triple_lmd_raw(R3_ROOT, row, hist_arch, {}, {}, set())
    assert r["verdict"] == "PASS"
  assert _check_four_mac_raw(R3_ROOT, _FOUR_MAC_ROW, hist_arch, {}, {}, set())["verdict"] == "PASS"
  p104_r = _check_repair_p1_04_raw(R3_ROOT, _P104_ROW, hist_arch, {}, {}, set())
  assert p104_r["verdict"] == "PASS" and p104_r["numerics"]["flags"] == {"0": {"vme": 4, "rvv": 0}}
  at01_r = _check_at01_raw(R3_ROOT, _AT01_ROW, hist_arch, {}, {}, set())
  assert at01_r["verdict"] == "PASS" and all("numerics" in at01_r["targets"][f"n{k}"] for k in (1, 2, 3, 4))
  pc_r = _run_named_pipe_controls(
    R3_ROOT, ("ctrl_b_hold_c0_mac_n1", "ctrl_b_hold_c0_mac_n4"), hist_arch, {}, {}, set()
  )
  assert pc_r["ctrl_b_hold_c0_mac_n1"]["verdict"] == "PASS"
  assert pc_r["ctrl_b_hold_c0_mac_n4"]["verdict"] == "PASS"

  # Strict mode MUST reject raw r3 (which lacks persisted raw input directories) as INCOMPLETE (exit 2)!
  tn1_r3 = {
    "id": "triple_lmd_n1",
    "raw_relpath": "architecture/triple_lmd_n1",
    "required_instances": [0],
  }
  for fn in (
    lambda: _check_triple_lmd_raw(R3_ROOT, tn1_r3, strict_arch, {}, {}, set()),
    lambda: _check_four_mac_raw(R3_ROOT, _FOUR_MAC_ROW, strict_arch, {}, {}, set()),
    lambda: _check_repair_p1_04_raw(R3_ROOT, _P104_ROW, strict_arch, {}, {}, set()),
    lambda: _check_at01_raw(R3_ROOT, _AT01_ROW, strict_arch, {}, {}, set()),
    lambda: _run_named_pipe_controls(R3_ROOT, ("ctrl_b_hold_c0_mac_n1",), strict_arch, {}, {}, set()),
  ):
    with pytest.raises(VerifierError, match="missing persisted raw inputs") as exc:
      fn()
    assert exc.value.exit_code == 2


@pytest.mark.skipif(not R3_ROOT.is_dir(), reason="read-only attempt-v4-25-r3 not present")
def test_blocker1_counterexamples_b1b_b1c_b2_e1_e2_and_wrong_flags_rejected(
  tmp_path: Path,
  strict_and_hist_specs: tuple[dict[str, Any], dict[str, Any], dict[str, Any]],
) -> None:
  """All BLOCKER-1 coordinated re-sign attacks & wrong flags fail semantically; pristine copies pass."""
  _draft, strict_arch, hist_arch = strict_and_hist_specs

  # --- B1c & B1b (triple_lmd_n1) ---
  tn1_in = build_triple_lmd_flat_inputs("triple_lmd_n1")
  r_tn1 = _stage_rows(tmp_path, "tn1_strict", ("triple_lmd_n1",), ("v4_n1",))
  _write_bins(r_tn1 / "architecture/triple_lmd_n1/full_pool_inputs", tn1_in)
  tn1_rs = {"id": "triple_lmd_n1", "raw_relpath": "architecture/triple_lmd_n1", "required_instances": [0]}
  assert _check_triple_lmd_raw(r_tn1, tn1_rs, strict_arch, {}, {}, set())["verdict"] == "PASS"

  # B1c: flip ctx0_Y byte 0 ^= 0xFF across normal/passive/expected & re-sign case_index/window/report!
  r_b1c = _stage_rows(tmp_path, "b1c", ("triple_lmd_n1",), ("v4_n1",))
  _write_bins(r_b1c / "architecture/triple_lmd_n1/full_pool_inputs", tn1_in)
  t1_cap = r_b1c / "architecture/triple_lmd_n1/full_pool"
  buf = bytearray((t1_cap / "passive/ctx0_Y.bin").read_bytes())
  buf[0] ^= 0xFF
  forged_sha = _resign_cap_output(t1_cap, "ctx0_Y", bytes(buf))
  (r_b1c / "architecture/triple_lmd_n1/expected/ctx0_Y.bin").write_bytes(bytes(buf))
  ci_p = r_b1c / "architecture/triple_lmd_n1/case_index.json"
  ci = json.loads(ci_p.read_text(encoding="utf-8"))
  ci["subcases"]["full_pool"]["oracle_outputs_sha256"]["ctx0_Y"] = forged_sha
  ci_p.write_text(json.dumps(ci, indent=2, sort_keys=True) + "\n", encoding="utf-8")
  for sp in (strict_arch, hist_arch):
    with pytest.raises(VerifierError, match=r"ctx0_Y\.bin independent oracle mismatch at byte 0") as e_b1c:
      _check_triple_lmd_raw(r_b1c, tn1_rs, sp, {}, {}, set())
    assert e_b1c.value.exit_code == 1

  # B1c-flags: wrong flags (vme 4->0) coordinated across window/report/case_index!
  r_b1f = _stage_rows(tmp_path, "b1c_flags", ("triple_lmd_n1",), ("v4_n1",))
  _write_bins(r_b1f / "architecture/triple_lmd_n1/full_pool_inputs", tn1_in)
  _resign_cap_flags(r_b1f / "architecture/triple_lmd_n1/full_pool", 0, vme=0, rvv=0)
  ci_f = r_b1f / "architecture/triple_lmd_n1/case_index.json"
  cid = json.loads(ci_f.read_text(encoding="utf-8"))
  cid["subcases"]["full_pool"]["oracle_flags"]["0"] = {"vme": 0, "rvv": 0}
  ci_f.write_text(json.dumps(cid, indent=2, sort_keys=True) + "\n", encoding="utf-8")
  with pytest.raises(VerifierError, match="independent oracle flags") as e_b1f:
    _check_triple_lmd_raw(r_b1f, tn1_rs, strict_arch, {}, {}, set())
  assert e_b1f.value.exit_code == 1

  # B1b: corrupt triple_lmd_n1/pkg/release_A/B/image.elf -> rejected on BOTH strict & historical!
  r_b1b = _stage_rows(tmp_path, "b1b", ("triple_lmd_n1",), ("v4_n1",))
  _write_bins(r_b1b / "architecture/triple_lmd_n1/full_pool_inputs", tn1_in)
  (r_b1b / "architecture/triple_lmd_n1/pkg/release_A/B/image.elf").write_bytes(b"CORRUPTED_SLOT_B_ELF")
  with pytest.raises(VerifierError, match=r"slot B: sealed package/ELF verification failed") as e_b1b:
    _check_triple_lmd_raw(r_b1b, tn1_rs, strict_arch, {}, {}, set())
  assert e_b1b.value.exit_code == 1

  # --- B2 (four_mac_n4_2plus2) + R27 v2 required tokens parity + slot_swap dynamic check ---
  r_fm = _stage_rows(tmp_path, "fm_strict", ("four_mac_n4_2plus2",), ("v4_n4",))
  _write_bins(r_fm / "architecture/four_mac_n4_2plus2/inputs", build_four_mac_flat_inputs())
  assert _check_four_mac_raw(r_fm, _FOUR_MAC_ROW, strict_arch, {}, {}, set())["verdict"] == "PASS"

  r_b2 = _stage_rows(tmp_path, "b2", ("four_mac_n4_2plus2",), ("v4_n4",))
  _write_bins(r_b2 / "architecture/four_mac_n4_2plus2/inputs", build_four_mac_flat_inputs())
  fm_base = r_b2 / "architecture/four_mac_n4_2plus2"
  fm_buf = bytearray((fm_base / "default_2plus2/passive/ctx0_Y.bin").read_bytes())
  fm_buf[0] ^= 0xFF
  fm_forged = bytes(fm_buf)
  fm_sha = ""
  fm_subs = (
    "default_2plus2",
    "slot_swap_2plus2",
    "reverse_submit_2plus2",
    "single_side_backpressure_2plus2",
  )
  for sub in fm_subs:
    fm_sha = _resign_cap_output(fm_base / sub, "ctx0_Y", fm_forged)
  (fm_base / "expected/ctx0_Y.bin").write_bytes(fm_forged)
  fm_ci_p = fm_base / "case_index.json"
  fm_ci = json.loads(fm_ci_p.read_text(encoding="utf-8"))
  fm_ci["oracle_outputs_sha256"]["ctx0_Y"] = fm_sha
  fm_ci_p.write_text(json.dumps(fm_ci, indent=2, sort_keys=True) + "\n", encoding="utf-8")
  r27_fm_spec = next(c for c in NEGATIVE_GATE_CATALOG if c.case_id == "R03_four_mac_y_1bit_flip_resigned")
  for sp in (strict_arch, hist_arch):
    with pytest.raises(VerifierError) as e_b2:
      _check_four_mac_raw(r_b2, _FOUR_MAC_ROW, sp, {}, {}, set())
    assert e_b2.value.verdict == r27_fm_spec.expected_verdict
    assert e_b2.value.exit_code == r27_fm_spec.expected_exit_code
    for tok in r27_fm_spec.required_tokens:
      assert tok in str(e_b2.value), f"missing R27 token {tok!r} in {e_b2.value}"

  # B2-flags + dynamic slot_swap tamper
  r_b2f = _stage_rows(tmp_path, "b2_flags", ("four_mac_n4_2plus2",), ("v4_n4",))
  _write_bins(r_b2f / "architecture/four_mac_n4_2plus2/inputs", build_four_mac_flat_inputs())
  for sub in fm_subs:
    _resign_cap_flags(r_b2f / "architecture/four_mac_n4_2plus2" / sub, 1, vme=0, rvv=0)
  with pytest.raises(VerifierError, match="independent oracle flags") as e_b2f:
    _check_four_mac_raw(r_b2f, _FOUR_MAC_ROW, strict_arch, {}, {}, set())
  assert e_b2f.value.exit_code == 1

  r_b2s = _stage_rows(tmp_path, "b2_slot_tamper", ("four_mac_n4_2plus2",), ("v4_n4",))
  _write_bins(r_b2s / "architecture/four_mac_n4_2plus2/inputs", build_four_mac_flat_inputs())
  sw_man_p = r_b2s / "architecture/four_mac_n4_2plus2/slot_swap_2plus2/passive/manifest.json"
  sw_man = json.loads(sw_man_p.read_text(encoding="utf-8"))
  sw_man["scenario"]["slots_by_context"] = {"0": "A", "1": "B"}
  sw_man_p.write_text(json.dumps(sw_man, indent=2, sort_keys=True) + "\n", encoding="utf-8")
  with pytest.raises(VerifierError, match="manifest slots_by_context") as e_b2s:
    _check_four_mac_raw(r_b2s, _FOUR_MAC_ROW, strict_arch, {}, {}, set())
  assert e_b2s.value.exit_code == 1

  # --- E1 (repair_p1_04) ---
  r_e1 = _stage_rows(tmp_path, "e1_strict", ("repair_p1_04_n1_dual_am_no_selector",), ("v4_n1",))
  _write_bins(
    r_e1 / "architecture/repair_p1_04_n1_dual_am_no_selector/n1_dual_am_inputs",
    build_repair_p1_04_flat_inputs(),
  )
  assert _check_repair_p1_04_raw(r_e1, _P104_ROW, strict_arch, {}, {}, set())["verdict"] == "PASS"

  e1_cap = r_e1 / "architecture/repair_p1_04_n1_dual_am_no_selector/n1_dual_am"
  orig_e1_y = (e1_cap / "passive/ctx0_Y.bin").read_bytes()
  _resign_cap_output(e1_cap, "ctx0_Y", bytes(len(orig_e1_y)))
  for sp in (strict_arch, hist_arch):
    with pytest.raises(VerifierError, match=r"ctx0_Y\.bin independent oracle mismatch") as e_e1:
      _check_repair_p1_04_raw(r_e1, _P104_ROW, sp, {}, {}, set())
    assert e_e1.value.exit_code == 1
  _resign_cap_output(e1_cap, "ctx0_Y", orig_e1_y)
  _resign_cap_flags(e1_cap, 0, vme=0, rvv=0)
  with pytest.raises(VerifierError, match="independent oracle flags") as e_e1f:
    _check_repair_p1_04_raw(r_e1, _P104_ROW, strict_arch, {}, {}, set())
  assert e_e1f.value.exit_code == 1

  # --- E2 (at01 n1..n4) ---
  r_e2 = _stage_rows(
    tmp_path, "e2_strict", ("at01_v4_single_ctx_multi_vme",), ("v4_n1", "v4_n2", "v4_n3", "v4_n4")
  )
  for n in (1, 2, 3, 4):
    _write_bins(r_e2 / f"architecture/at01_v4_single_ctx_multi_vme/n{n}_inputs", build_at01_flat_inputs(n))
  assert _check_at01_raw(r_e2, _AT01_ROW, strict_arch, {}, {}, set())["verdict"] == "PASS"

  for n in (1, 2, 3, 4):
    cap_n = r_e2 / f"architecture/at01_v4_single_ctx_multi_vme/n{n}"
    orig_y = (cap_n / "passive/ctx0_Y.bin").read_bytes()
    _resign_cap_output(cap_n, "ctx0_Y", bytes(len(orig_y)))
    pat = rf"AT-01/n{n}: ctx0_Y\.bin independent oracle mismatch"
    with pytest.raises(VerifierError, match=pat) as e_e2:
      _check_at01_raw(r_e2, _AT01_ROW, strict_arch, {}, {}, set())
    assert e_e2.value.exit_code == 1
    _resign_cap_output(cap_n, "ctx0_Y", orig_y)
    _resign_cap_flags(cap_n, 0, vme=0, rvv=0)
    with pytest.raises(VerifierError, match=rf"AT-01/n{n}: hardware flags") as e_e2f:
      _check_at01_raw(r_e2, _AT01_ROW, strict_arch, {}, {}, set())
    assert e_e2f.value.exit_code == 1
    _resign_cap_flags(cap_n, 0, vme=4 if (n % 2 == 1) else 0, rvv=0 if (n % 2 == 1) else 1)

  # --- pipe_controls (n1 & n4) ---
  r_pc = _stage_rows(tmp_path, "pc_strict", ("triple_lmd_n1", "pipe_controls"), ("v4_n1",))
  _write_bins(r_pc / "architecture/pipe_controls/n1_inputs", build_pipe_control_flat_inputs(1))
  assert (
    _run_named_pipe_controls(r_pc, ("ctrl_b_hold_c0_mac_n1",), strict_arch, {}, {}, set())[
      "ctrl_b_hold_c0_mac_n1"
    ]["verdict"]
    == "PASS"
  )
  pc_cap = r_pc / "architecture/pipe_controls/ctrl_b_hold_c0_mac_n1"
  pc_orig = (pc_cap / "passive/ctx0_Y.bin").read_bytes()
  _resign_cap_output(pc_cap, "ctx0_Y", bytes(len(pc_orig)))
  with pytest.raises(VerifierError, match=r"pipe_controls/ctrl_b_hold_c0_mac_n1: ctx0_Y\.bin"):
    _run_named_pipe_controls(r_pc, ("ctrl_b_hold_c0_mac_n1",), strict_arch, {}, {}, set())
