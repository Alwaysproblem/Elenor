"""R05/P1: Real-evidence return-lockstep tests for cu_v4_return_check & cu_v4_regrade.

Uses read-only baseline captures under `out/coral_nexus/n4-examples/attempt-v4-25-r3/` and
isolated temporary copies to verify:
  1. Pure instruction-to-return derivation across RV32/RVV/ZVT (including unseen legal forms).
  2. Pristine real captures (Ex1..Ex5, cross-line split tail_12x11x5, N=1 non_builtin_affine,
     and all 11 cancel+reset+reuse points) pass while preserving legal multi-returns verbatim.
  3. All real R05 counterexamples from `uce_mutants.json` & `uce_callers.json` are rejected
     across direct lockstep, general (`regrade_v4_pair`, `check_v4_general_pair`), and
     specialized example verifier call paths.
  4. Comprehensive return tamper matrix (wrong gen, wrong tag/pc/seq/source/lane, missing or
     duplicate returns, post-retire return, intra-op misordering, cross-stream desync, and
     truncation INCOMPLETE priority).
  5. Standalone cancel-path return evidence API (`verify_v4_cancel_point_returns`) accepts all
     11 pristine cancel captures and rejects Gen-1/Gen-2 return tampering.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import struct
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import yaml

from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError
from hardware.coral_nexus.verification.checkers.cu_v4_cancel_check import (
  CANCEL_ROW_CONTRACTS,
  verify_cancel_point_r01,
  verify_cancel_point_r02,
)
from hardware.coral_nexus.verification.checkers.cu_v4_derived_contracts import reconcile_uce_e2_and_retires
from hardware.coral_nexus.verification.checkers.cu_v4_example_check import verify_pure_vector_zero_matrix
from hardware.coral_nexus.verification.checkers.cu_v4_examples_verifier import (
  _DEFAULT_SLOTS_BY_MODE,
  EXAMPLE_SPECS,
  VerifierError,
  _check_cancel_reset_raw,
  _const_oracle,
  _eval_arch_oracle_spec,
  _expected_general_params,
  _prepare_launch_from_root,
  evaluate_example_oracle,
  load_and_verify_witness,
)
from hardware.coral_nexus.verification.checkers.cu_v4_general_check import check_v4_general_pair
from hardware.coral_nexus.verification.checkers.cu_v4_probe_check import (
  _CONTRACT as V4_PROBE_CONTRACT,
  V4_PROBE_STREAMS,
  _v4_request_digest,
  verify_v4_probe_bundle,
)
from hardware.coral_nexus.verification.checkers.cu_v4_r07_r08_check import (
  HISTORICAL_PUBLISHED_R3_WITNESS_SHA256,
)
from hardware.coral_nexus.verification.checkers.cu_v4_regrade import (
  _stream_retire_and_uce_lockstep,
  regrade_v4_pair,
)
from hardware.coral_nexus.verification.checkers.cu_v4_return_check import (
  MultisetCommitment,
  VectorCfgState,
  build_owner_lookup,
  decode_parent_tag,
  derive_op_return_spec,
  expected_parent_tag,
  verify_v4_cancel_point_returns,
  verify_v4_capture_return_evidence,
)
from hardware.coral_nexus.verification.contracts import cu_perf_observation_v1 as obs_contract
from pipeline_validator.config import _StrictHwYamlLoader
from pipeline_validator.cosim.cu_capture import file_sha256
from pipeline_validator.cosim.cu_launch import V4Launch
from pipeline_validator.cosim.run import REPO_ROOT

R3_ROOT = REPO_ROOT / "out/coral_nexus/n4-examples/attempt-v4-25-r3"
R3_WITNESS = REPO_ROOT / "out/coral_nexus/n4-examples/witness-v4-25-r3-external.yaml"
REVIEW_DIR = REPO_ROOT / "out/coral_nexus/V4-review-a445c91-7n9h2p_v"
CFG_N4 = R3_ROOT / "configs/cu_c2_n4.yaml"
LIB_N4 = R3_ROOT / "build/libcn_cosim.so"
CFG_N1 = R3_ROOT / "configs/cu_c2_n1.yaml"
LIB_N1 = R3_ROOT / "builds_sync/v4_n1/libcn_cosim.so"


def _require_r3() -> None:
  if not R3_ROOT.is_dir():
    pytest.skip(f"read-only baseline {R3_ROOT} not present")


def _load_verified_r3_arch_spec(tmp_path: Path) -> dict[str, Any]:
  """Authenticate read-only historical r3 witness by its published SHA-256 digest."""
  assert R3_WITNESS.is_file(), f"read-only r3 witness not present: {R3_WITNESS}"
  loaded, sha = load_and_verify_witness(
    R3_WITNESS,
    HISTORICAL_PUBLISHED_R3_WITNESS_SHA256,
    tmp_path / "hist_r3_E",
    allow_historical_regrade=True,
  )
  assert sha == HISTORICAL_PUBLISHED_R3_WITNESS_SHA256
  return loaded["architecture_scope"]


def _load_example_case(ex_name: str, mode_key: str) -> tuple[V4Launch, Path, Any, dict[str, Any]]:
  spec = EXAMPLE_SPECS[ex_name]
  logical_by_ctx = {
    c: {
      t: (R3_ROOT / "inputs" / ex_name / "logical" / f"ctx{c}_{t}.bin").read_bytes()
      for t in spec.input_names
    }
    for c in (0, 1)
  }
  ora = evaluate_example_oracle(ex_name, logical_by_ctx)
  scen_p = R3_ROOT / "plans" / ex_name / f"{mode_key}.yaml"
  scen_doc = yaml.load(scen_p.read_bytes(), Loader=_StrictHwYamlLoader)
  launch = _prepare_launch_from_root(scen_doc, scen_p, R3_ROOT, CFG_N4, LIB_N4)
  run_dir = R3_ROOT / "runs" / ex_name / mode_key
  pins = [0] if mode_key == "ctx0" else ([1] if mode_key == "ctx1" else [0, 1])
  exp_macs, exp_seeds, exp_banks = _expected_general_params(ex_name, mode_key)
  meta = {
    "pins": pins,
    "exp_macs": exp_macs,
    "exp_seeds": exp_seeds,
    "exp_banks": exp_banks,
    "exp_slots": {(c, 0): _DEFAULT_SLOTS_BY_MODE[mode_key][c] for c in pins},
    "exp_oracle": {c: ora.expected_by_ctx[c] for c in pins},
  }
  return launch, run_dir, ora, meta


def _copy_capture(src: Path, dst: Path) -> Path:
  if dst.exists():
    shutil.rmtree(dst)
  shutil.copytree(src, dst)
  return dst


def _rewrite_jsonl_stream(
  path: Path, transform: Callable[[list[dict[str, Any]]], list[dict[str, Any]]]
) -> None:
  """Rewrite a bounded V4 probe JSONL file keeping header, contiguous seq, and trailer consistent."""
  lines = path.read_text(encoding="utf-8").splitlines()
  hdr = json.loads(lines[0])
  trailer = json.loads(lines[-1])
  rows = [json.loads(ln) for ln in lines[1:-1]]
  new_rows = transform(rows)
  for idx, r in enumerate(new_rows):
    if "seq" in r:
      r["seq"] = idx
  if "records" in trailer:
    trailer["records"] = len(new_rows)
  out_lines = [json.dumps(hdr, separators=(",", ":"))]
  out_lines.extend(json.dumps(r, separators=(",", ":")) for r in new_rows)
  out_lines.append(json.dumps(trailer, separators=(",", ":")))
  path.write_text("\n".join(out_lines) + "\n", encoding="utf-8")


def _mutate_uce_line(cap_dir: Path, line_1idx: int, mutator: Callable[[dict[str, Any]], None]) -> None:
  uce_p = cap_dir / "passive/probe/uce_issue.jsonl"
  lines = uce_p.read_text(encoding="utf-8").splitlines()
  row = json.loads(lines[line_1idx - 1])
  mutator(row)
  lines[line_1idx - 1] = json.dumps(row, separators=(",", ":"))
  uce_p.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _call_direct_lockstep(launch: V4Launch, cap_dir: Path) -> tuple[dict[str, Any], dict[str, Any]]:
  """Invoke `cu_v4_regrade._stream_retire_and_uce_lockstep` directly (same entry as uce_mutants.json)."""
  passive = cap_dir / "passive"
  win = json.loads((passive / "window.json").read_text(encoding="utf-8"))
  probe_req = json.loads((passive / "probe/request.json").read_text(encoding="utf-8"))
  passive_run = file_sha256(passive / "manifest.json")
  status = win["status"]["0"]
  instances = int(launch.program.target["capabilities"]["physical_instance_count"])
  owners: dict[tuple[int, int], dict[str, Any]] = {}
  owners_lo32: dict[tuple[int, int], tuple[int, int]] = {}
  owners_lo16: dict[tuple[int, int], tuple[int, int]] = {}
  slot_by_owner: dict[tuple[int, int], str] = {}
  for adm in win["admissions"]:
    ow = adm["owner"]
    pair = (int(ow["ctx_slot"]), int(ow["ctx_generation"]))
    owners[pair] = adm
    owners_lo32[(pair[0], pair[1] & 0xFFFFFFFF)] = pair
    owners_lo16[(pair[0], pair[1] & 0xFFFF)] = pair
    slot_by_owner[pair] = launch.plan.slots_by_context[pair[0]]
  slot_elf = {
    "A": (launch.program.release.packages["A"].text, launch.program.projections[0].identity.text_base),
    "B": (launch.program.release.packages["B"].text, launch.program.projections[1].identity.text_base),
  }
  return _stream_retire_and_uce_lockstep(
    passive / "retirements.jsonl",
    passive / "probe/uce_issue.jsonl",
    uce_bounds=probe_req["streams"]["uce_issue"],
    run=passive_run,
    instances=instances,
    first_edge=int(win["first_edge"]),
    last_edge=int(status["posedge_count"]),
    expected_retires=int(status["retire_records"]),
    owners=owners,
    owners_lo32=owners_lo32,
    owners_lo16=owners_lo16,
    slot_by_owner=slot_by_owner,
    slot_elf=slot_elf,
  )


# ---- 1. Pure instruction derivation & unseen legal forms ----


def test_derive_op_return_spec_and_unseen_legal_forms() -> None:
  # Tag round-trip with 64-bit ctx_generation > 2^16.
  gen64 = (1 << 40) + 0x1234
  tag = expected_parent_tag(1, gen64, 69)
  assert decode_parent_tag(tag) == (1, 5, 4, 69, 0x1234, 0)
  assert expected_parent_tag(0, 0, 69) == 0x8A08A

  # MultisetCommitment order independence & sensitivity.
  c1, c2, c3 = MultisetCommitment(), MultisetCommitment(), MultisetCommitment()
  c1.add((0, 0), 10, 0, 0, 7)
  c1.add((0, 0), 20, 0, 0, 9)
  c2.add((0, 0), 20, 0, 0, 9)
  c2.add((0, 0), 10, 0, 0, 7)
  c3.add((0, 0), 10, 0, 0, 8)
  c3.add((0, 0), 20, 0, 0, 9)
  assert c1.matches(c2) and not c1.matches(c3)

  cfg = VectorCfgState()
  # Scalar non-mem (addi, bne, Nexus CSR 0x7d4) -> 0 returns, no E2.
  for w in (0x00000013, 0xFE0E14E3, 0x7D405073):
    spec, cfg = derive_op_return_spec(w, cfg)
    assert not spec.expect_e2 and not spec.allowed_sources

  # Scalar LSU (lhu, sh, sw + unseen lw=0x0002a283, flw=0x0002a287, fsw=0x0012a027).
  for w in (0x0002DE83, 0x01D32023, 0x0002A283, 0x0002A287, 0x0012A027):
    spec, cfg = derive_op_return_spec(w, cfg)
    assert spec.op_class == "scalar_lsu"
    assert spec.allowed_sources == {"scalar_lsu"}
    assert spec.min_by_source == {"scalar_lsu": 1} and spec.max_by_source == {"scalar_lsu": 1}

  # vsetivli x0, 11, e16, m2, ta, ma (vl=11 -> reduced_lmul=m2 -> narrowing=4, vle16=2).
  _, cfg_11 = derive_op_return_spec(0xCC95F057, cfg)
  assert cfg_11.sew_bits == 16 and cfg_11.vl == 11 and cfg_11.reduced_lmul_8x == 16
  s_narrow, _ = derive_op_return_spec(0x4A4E9C57, cfg_11)  # vfncvtbf16.f.f.w
  assert s_narrow.min_by_source == {"rvv_pu": 4} and s_narrow.max_by_source == {"rvv_pu": 4}
  assert s_narrow.allowed_pu_lanes == {9, 10} and s_narrow.is_falu

  # vsetivli x0, 4, e16, m1 -> reduced_lmul=mf2 -> narrowing=1; vl=5 -> reduced_lmul=m1 -> narrowing=2.
  _, cfg_4 = derive_op_return_spec(0xCC827057, cfg)
  _, cfg_5 = derive_op_return_spec(0xCC82F057, cfg)
  assert derive_op_return_spec(0x4A4E9C57, cfg_4)[0].min_by_source == {"rvv_pu": 1}
  assert derive_op_return_spec(0x4A4E9C57, cfg_5)[0].min_by_source == {"rvv_pu": 2}

  # vl == 0 suppresses ordinary RVV ops.
  _, cfg_0 = derive_op_return_spec(0xCC907057, cfg)
  assert not derive_op_return_spec(0x0202D407, cfg_0)[0].allowed_sources
  assert not derive_op_return_spec(0x92421457, cfg_0)[0].allowed_sources

  # Unseen legal RVV forms under e32, m2, vl=8 (reduced_lmul=m2 -> 2 uops):
  _, cfg_f32 = derive_op_return_spec(0xCD147057, cfg)
  # vfdiv.vv (funct6=0x20, funct3=1) -> DIV lane {8}, not FALU
  s_div, _ = derive_op_return_spec(0x82421457, cfg_f32)
  assert s_div.allowed_pu_lanes == {8} and not s_div.is_falu and s_div.min_by_source == {"rvv_pu": 2}
  # vfmacc.vv (funct6=0x2c, funct3=1) -> FALU {9, 10}
  s_fma, _ = derive_op_return_spec(0xB2421457, cfg_f32)
  assert s_fma.allowed_pu_lanes == {9, 10} and s_fma.is_falu and s_fma.min_by_source == {"rvv_pu": 2}
  # vmul.vv (funct6=0x25, funct3=2) -> MUL {5, 6}
  s_mul, _ = derive_op_return_spec(0x96422457, cfg_f32)
  assert s_mul.allowed_pu_lanes == {5, 6} and s_mul.min_by_source == {"rvv_pu": 2}
  # vredsum.vs (funct6=0x00, funct3=2) -> PMTRDT {7}
  s_red, _ = derive_op_return_spec(0x02422457, cfg_f32)
  assert s_red.allowed_pu_lanes == {7} and s_red.min_by_source == {"rvv_pu": 1}
  # vmv2r.v (OPIVI funct6=0x27, vs1=1) -> exact 2 ALU uops even at vl=0
  s_mv2r, _ = derive_op_return_spec(0x9E40B457, cfg_0)
  assert s_mv2r.allowed_pu_lanes == {3, 4} and s_mv2r.min_by_source == {"rvv_pu": 2}
  # Unseen vle8.v (0x02030207) under e32, m2, vl=8: eew/sew=1/4 -> max(1, 2/4) = 1 uop
  s_vle8, _ = derive_op_return_spec(0x02030207, cfg_f32)
  assert s_vle8.allowed_sources == {"vec_lsu", "rvv_pu"} and s_vle8.min_by_source["rvv_pu"] == 1

  # ZVT forms (vtfmm.alt.tvv, vtzero, unseen vtmv.t.v, vtdiscard, vtmv.v.t with msetmtypei SEW32).
  assert derive_op_return_spec(0xF28810F7, cfg)[0].is_vme_mac
  assert derive_op_return_spec(0x43E06057, cfg)[0].allowed_sources == {"vme_rt"}
  assert derive_op_return_spec(0x5E406057, cfg)[0].allowed_sources == {"vme_rt"}  # vtmv.t.v
  assert derive_op_return_spec(0x43C06057, cfg)[0].allowed_sources == {"vme_rt"}  # vtdiscard
  # msetmtypei with mtwiden=1 (bits 16:15=1), sew=SEW32 (bits 24:23=2) -> exact 4 vme_drain
  mset_i32 = (0b100 << 29) | (0b100 << 25) | (2 << 23) | (0b100 << 20) | (1 << 15) | (7 << 12) | 0x57
  _, cfg_z32 = derive_op_return_spec(mset_i32, cfg)
  s_drn, _ = derive_op_return_spec(0x43F2E257, cfg_z32)
  assert s_drn.expect_e2
  assert s_drn.min_by_source == {"vme_drain": 4}
  assert s_drn.max_by_source == {"vme_drain": 4}


# ---- 2. Pristine real captures & multi-return preservation ----


@pytest.mark.parametrize(
  ("ex_name", "mode_key", "min_multi"),
  [
    ("cu_n4_pow", "dual", 8),
    ("cu_n4_pow", "slot_swap", 8),
    ("cu_n4_matmul", "dual", 384),
    ("cu_n4_matmul_relu", "dual", 1154),
    ("cu_n4_matmul_add_matmul", "dual", 1664),
  ],
)
def test_pristine_examples_pass_general_and_specialized(
  ex_name: str, mode_key: str, min_multi: int
) -> None:
  _require_r3()
  launch, run_dir, _ora, meta = _load_example_case(ex_name, mode_key)
  rep = check_v4_general_pair(
    launch,
    run_dir,
    oracle=_const_oracle(meta["exp_oracle"]),
    expected_chain_macs_by_owner=meta["exp_macs"],
    expected_seed_count_by_owner=meta["exp_seeds"],
    expected_reused_banks_by_owner=meta["exp_banks"],
    expected_slots_by_owner=meta["exp_slots"],
    forbid_intermediate_l2_writes=True,
    verify_published=True,
  )
  assert rep["verdict"] == "PASS"
  ev = rep["probe_bundle"]["streams"]["uce_issue"]["return_evidence"]
  assert ev["multi_return_parents"] >= min_multi
  assert ev["cross_stream_verified"]["w4_lsu_bijection"] is True
  assert ev["cross_stream_verified"]["edges_vme_bijection"] is True
  assert ev["cross_stream_verified"]["rvv_falu_bijection"] is True

  # Also exercise specialized Ex1 checker on pristine cu_n4_pow/dual.
  if ex_name == "cu_n4_pow" and mode_key == "dual":
    sem = verify_pure_vector_zero_matrix(
      run_dir,
      rep,
      expected_in_bytes=16,
      expected_out_bytes=16,
      expected_fma_elems=8,
      expected_cvt_elems=8,
      require_dual_overlap=True,
    )
    assert sem["zero_matrix_verified"] is True


def test_pristine_cross_line_tail_and_n1_real_captures() -> None:
  _require_r3()
  # Cross-line split multi-vec_lsu + 4-rvv_pu narrowing on real tail_12x11x5 capture.
  tail_dir = R3_ROOT / "architecture/gen_non_square_two_axis_and_tail_12x11x5"
  tail_scen = tail_dir / "tail_12x11x5_scenario.yaml"
  tail_doc = yaml.load(tail_scen.read_bytes(), Loader=_StrictHwYamlLoader)
  tail_launch = _prepare_launch_from_root(tail_doc, tail_scen, R3_ROOT, CFG_N4, LIB_N4)
  tail_rep = regrade_v4_pair(tail_launch, tail_dir / "tail_12x11x5", oracle=None, verify_published=False)
  tail_ev = tail_rep["probe_bundle"]["streams"]["uce_issue"]["return_evidence"]
  assert tail_ev["multi_return_parents"] > 0
  assert tail_ev["returns_by_source"]["vec_lsu"] > 0
  assert tail_ev["returns_by_source"]["vme_drain"] > 0
  assert tail_ev["cross_stream_verified"]["w4_lsu_bijection"] is True
  assert tail_ev["cross_stream_verified"]["edges_mode_drains_checked"] > 0

  # N=1 real capture (no edges.frontend, verified via stall_and_am MAC & am_drain == 4*vme_drain).
  if LIB_N1.is_file():
    n1_dir = R3_ROOT / "architecture/at03_v4_custom_fusion_and_general_programs"
    n1_scen = n1_dir / "non_builtin_affine_inplace_n1_scenario.yaml"
    n1_doc = yaml.load(n1_scen.read_bytes(), Loader=_StrictHwYamlLoader)
    n1_launch = _prepare_launch_from_root(n1_doc, n1_scen, R3_ROOT, CFG_N1, LIB_N1)
    n1_rep = regrade_v4_pair(
      n1_launch, n1_dir / "non_builtin_affine_inplace_n1", oracle=None, verify_published=False
    )
    n1_ev = n1_rep["probe_bundle"]["streams"]["uce_issue"]["return_evidence"]
    assert n1_ev["multi_return_parents"] > 0
    assert n1_ev["cross_stream_verified"]["w4_lsu_bijection"] is True
    assert n1_ev["cross_stream_verified"]["stall_mac_parity"] is True
    assert n1_ev["cross_stream_verified"]["rvv_falu_bijection"] is True


# ---- 3. Exact R05 counterexamples from uce_mutants.json & uce_callers.json ----


@pytest.mark.parametrize(
  ("case_name", "line_1idx", "mutator", "match_re"),
  [
    ("return_source", 33, lambda r: r.__setitem__("return_source", "vme_rt"), r"forbidden|source"),
    ("wrong_ret_op", 33, lambda r: r.__setitem__("op_seq", 0), r"post-retire|already retired"),
    ("wrong_ret_pc", 33, lambda r: r.__setitem__("pc", "0x0"), r"pc 0x0 != issued pc 0x1c"),
    (
      "wrong_return_tag",
      259,
      lambda r: r.__setitem__("parent_tag", "0xdeadbeef"),
      r"parent_tag 0xdeadbeef != expected 0x8a08a",
    ),
    ("op_seq_issue", 2, lambda r: r.__setitem__("op_seq", 72), r"non-contiguous op_seq=72"),
    (
      "task_id_issue",
      2,
      lambda r: r["owner"]["task_key"].__setitem__("task_id", "0x55"),
      r"owner task_key mismatch",
    ),
    ("wrong_issue_pc", 2, lambda r: r.__setitem__("pc", "0x4"), r"differs from slot A ELF"),
  ],
)
def test_real_r05_counterexamples_rejected_on_all_callers(
  tmp_path: Path, case_name: str, line_1idx: int, mutator: Callable[[dict[str, Any]], None], match_re: str
) -> None:
  _require_r3()
  # Cross-check that our mutation matches the exact reviewer artifact when present.
  mutants_json = REVIEW_DIR / "uce_mutants.json"
  if mutants_json.is_file():
    rev = json.loads(mutants_json.read_text(encoding="utf-8"))
    if case_name in rev:
      assert rev[case_name]["line"] == line_1idx

  launch, src_dir, _ora, meta = _load_example_case("cu_n4_pow", "dual")
  cap = _copy_capture(src_dir, tmp_path / case_name)
  _mutate_uce_line(cap, line_1idx, mutator)

  # 1) Direct `_stream_retire_and_uce_lockstep` (uce_mutants.json entry).
  with pytest.raises(CaptureError, match=match_re) as exc_direct:
    _call_direct_lockstep(launch, cap)
  assert exc_direct.value.verdict == "FAIL"

  # 2) General `regrade_v4_pair` (verify_published=False proves semantic check, not SHA!).
  with pytest.raises(CaptureError, match=match_re) as exc_regrade:
    regrade_v4_pair(launch, cap, oracle=_const_oracle(meta["exp_oracle"]), verify_published=False)
  assert exc_regrade.value.verdict == "FAIL"

  # 3) General/specialized `check_v4_general_pair` (cu_v4_examples_verifier caller path).
  with pytest.raises(CaptureError, match=match_re) as exc_gen:
    check_v4_general_pair(
      launch,
      cap,
      oracle=_const_oracle(meta["exp_oracle"]),
      expected_chain_macs_by_owner=meta["exp_macs"],
      expected_seed_count_by_owner=meta["exp_seeds"],
      expected_reused_banks_by_owner=meta["exp_banks"],
      expected_slots_by_owner=meta["exp_slots"],
      forbid_intermediate_l2_writes=True,
      verify_published=False,
    )
  assert exc_gen.value.verdict == "FAIL"


# ---- 4. Comprehensive return tamper matrix on isolated real captures ----


def test_return_tamper_matrix_on_real_ex1_and_ex2(tmp_path: Path) -> None:
  _require_r3()
  ex1_launch, ex1_src, _ora1, ex1_meta = _load_example_case("cu_n4_pow", "dual")
  ex2_launch, ex2_src, _ora2, ex2_meta = _load_example_case("cu_n4_matmul", "dual")

  def expect_fail(launch: V4Launch, cap: Path, ora: Any, pattern: str) -> None:
    with pytest.raises(CaptureError, match=pattern) as exc:
      regrade_v4_pair(launch, cap, oracle=_const_oracle(ora), verify_published=False)
    assert exc.value.verdict == "FAIL"

  # 4a. Wrong generation on return owner (0x0 -> 0x1).
  c = _copy_capture(ex1_src, tmp_path / "wrong_gen_owner")
  _mutate_uce_line(c, 33, lambda r: r["owner"].__setitem__("ctx_generation", "0x1"))
  expect_fail(ex1_launch, c, ex1_meta["exp_oracle"], r"unowned")

  # 4b. Wrong ctx_gen16 bit inside parent_tag only (0x8a08a -> 0x20000008a08a).
  c = _copy_capture(ex1_src, tmp_path / "wrong_gen_in_tag")
  _mutate_uce_line(c, 259, lambda r: r.__setitem__("parent_tag", hex(0x8A08A | (1 << 45))))
  expect_fail(ex1_launch, c, ex1_meta["exp_oracle"], r"parent_tag .* != expected 0x8a08a")

  # 4c. Subtle 1-bit flip in rob_slot of parent_tag (0x8a08a -> 0x8a088).
  c = _copy_capture(ex1_src, tmp_path / "wrong_rob_slot_tag")
  _mutate_uce_line(c, 259, lambda r: r.__setitem__("parent_tag", hex(0x8A08A ^ 0x2)))
  expect_fail(ex1_launch, c, ex1_meta["exp_oracle"], r"parent_tag 0x8a088 != expected 0x8a08a")

  # 4d. Wrong PU lane on FALU vfmul.vv (lane 9 -> ALU lane 3).
  c = _copy_capture(ex1_src, tmp_path / "wrong_pu_lane")
  _mutate_uce_line(c, 262, lambda r: r.__setitem__("lane", 3))
  expect_fail(ex1_launch, c, ex1_meta["exp_oracle"], r"lane 3 not in allowed PU lanes \[9, 10\]")

  # 4e. Wrong scalar_lsu lane (ctx0 return claiming lane 1).
  c = _copy_capture(ex1_src, tmp_path / "wrong_slsu_lane")
  _mutate_uce_line(c, 33, lambda r: r.__setitem__("lane", 1))
  expect_fail(ex1_launch, c, ex1_meta["exp_oracle"], r"lane 1 != expected 0")

  # 4f. Missing scalar_lsu return (drop seq=31 on op_seq=7).
  c = _copy_capture(ex1_src, tmp_path / "drop_slsu")
  _rewrite_jsonl_stream(
    c / "passive/probe/uce_issue.jsonl",
    lambda rows: [
      r for r in rows if not (r["stage"] == "return" and r["op_seq"] == 7 and r["owner"]["ctx_slot"] == 0)
    ],
  )
  expect_fail(ex1_launch, c, ex1_meta["exp_oracle"], r"missing scalar_lsu return")

  # 4g. Missing 1 of 2 rvv_pu returns on vfmul.vv (op_seq=70, ctx0).
  c = _copy_capture(ex1_src, tmp_path / "drop_one_rvv_pu")
  dropped = False

  def _drop_one_70(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    nonlocal dropped
    out = []
    for r in rows:
      if not dropped and r["stage"] == "return" and r["op_seq"] == 70 and r["owner"]["ctx_slot"] == 0:
        dropped = True
        continue
      out.append(r)
    return out

  _rewrite_jsonl_stream(c / "passive/probe/uce_issue.jsonl", _drop_one_70)
  expect_fail(ex1_launch, c, ex1_meta["exp_oracle"], r"missing rvv_pu return.*got 1 < required 2")

  # 4h. Duplicate rvv_pu return on vfmul.vv (2 -> 3 > max 2).
  c = _copy_capture(ex1_src, tmp_path / "dup_rvv_pu")

  def _dup_70(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    done = False
    for r in rows:
      out.append(r)
      if not done and r["stage"] == "return" and r["op_seq"] == 70 and r["owner"]["ctx_slot"] == 0:
        out.append(dict(r))
        done = True
    return out

  _rewrite_jsonl_stream(c / "passive/probe/uce_issue.jsonl", _dup_70)
  expect_fail(ex1_launch, c, ex1_meta["exp_oracle"], r"duplicate/excess rvv_pu return #3 > max 2")

  # 4i. Post-retire return: move scalar_lsu return for op_seq=7 to after its retire (edge 673).
  c = _copy_capture(ex1_src, tmp_path / "post_retire_return")

  def _move_after_retire(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    held = None
    out = []
    for r in rows:
      if r["stage"] == "return" and r["op_seq"] == 7 and r["owner"]["ctx_slot"] == 0:
        held = dict(r)
        held["edge"] = 673
        continue
      out.append(r)
      if held is not None and r["stage"] == "retire" and r["op_seq"] == 8 and r["owner"]["ctx_slot"] == 0:
        out.append(held)
        held = None
    return out

  _rewrite_jsonl_stream(c / "passive/probe/uce_issue.jsonl", _move_after_retire)
  expect_fail(ex1_launch, c, ex1_meta["exp_oracle"], r"missing scalar_lsu return|post-retire")

  # 4j. Misordered vec_lsu: place vec_lsu return strictly AFTER rvv_pu returns on vle32.v (op_seq=69).
  c = _copy_capture(ex1_src, tmp_path / "misorder_vec_lsu")

  def _invert_vlsu(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    held = None
    out = []
    for r in rows:
      if (
        r["stage"] == "return"
        and r.get("return_source") == "vec_lsu"
        and r["op_seq"] == 69
        and r["owner"]["ctx_slot"] == 0
      ):
        held = dict(r)
        held["edge"] = 852
        continue
      out.append(r)
      if (
        held is not None
        and r["stage"] == "return"
        and r["op_seq"] == 69
        and r["owner"]["ctx_slot"] == 0
        and r["edge"] == 851
      ):
        out.append(held)
        held = None
    return out

  _rewrite_jsonl_stream(c / "passive/probe/uce_issue.jsonl", _invert_vlsu)
  expect_fail(ex1_launch, c, ex1_meta["exp_oracle"], r"rvv_pu return arrived before any vec_lsu")

  # 4k. Cross-stream W4 desync: alter w4_payload scalar_rsp req_id while leaving uce_issue pristine.
  c = _copy_capture(ex1_src, tmp_path / "w4_desync")

  def _desync_w4(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    done = False
    for r in rows:
      if not done and r["path_kind"] == "scalar_rsp":
        r["req_id"] = hex(int(r["req_id"], 16) + 0x100)
        done = True
    return rows

  _rewrite_jsonl_stream(c / "passive/probe/w4_payload.jsonl", _desync_w4)
  expect_fail(ex1_launch, c, ex1_meta["exp_oracle"], r"scalar_lsu .* != w4_payload scalar_rsp")

  # 4l. Cross-stream FALU desync: shift rvv_falu_uop return edge by +1 while leaving uce_issue pristine.
  c = _copy_capture(ex1_src, tmp_path / "falu_desync")
  falu_p = c / "passive/probe/rvv_falu_uop.jsonl"
  flines = falu_p.read_text(encoding="utf-8").splitlines()
  for idx in range(1, len(flines) - 1):
    frow = json.loads(flines[idx])
    if frow.get("event") == "return":
      frow["edge"] += 1
      flines[idx] = json.dumps(frow, separators=(",", ":"))
      break
  falu_p.write_text("\n".join(flines) + "\n", encoding="utf-8")
  expect_fail(ex1_launch, c, ex1_meta["exp_oracle"], r"rvv_pu FALU returns .* != rvv_falu_uop")

  # 4m. Ex2 dynamic-msetmtype vle16.v: drop 1 of 2 rvv_pu returns -> caught by W4 32B transfer check!
  c = _copy_capture(ex2_src, tmp_path / "ex2_drop_dyn_vle_pu")

  def _drop_first_vle_pu(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    vle_seqs = {
      r["op_seq"]
      for r in rows
      if r["stage"] == "issue" and r["owner"]["ctx_slot"] == 0 and (int(r["insn_word"], 16) & 0x7F) == 0x07
    }
    target_seq = min(vle_seqs)
    dropped_one = False
    out = []
    for r in rows:
      if (
        not dropped_one
        and r["stage"] == "return"
        and r.get("return_source") == "rvv_pu"
        and r["owner"]["ctx_slot"] == 0
        and r["op_seq"] == target_seq
      ):
        dropped_one = True
        continue
      out.append(r)
    return out

  _rewrite_jsonl_stream(c / "passive/probe/uce_issue.jsonl", _drop_first_vle_pu)
  expect_fail(
    ex2_launch, c, ex2_meta["exp_oracle"], r"dynamic vec_lsu .* rvv_pu return count 1 != expected 2"
  )

  # 4n. Ex2 vtmv.v.t: drop 1 of 4 vme_drain returns -> caught by frontend.mode & pipeline.writeback!
  c = _copy_capture(ex2_src, tmp_path / "ex2_drop_one_drain")

  def _drop_one_drain(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    dropped_one = False
    out = []
    for r in rows:
      if not dropped_one and r["stage"] == "return" and r.get("return_source") == "vme_drain":
        dropped_one = True
        continue
      out.append(r)
    return out

  _rewrite_jsonl_stream(c / "passive/probe/uce_issue.jsonl", _drop_one_drain)
  expect_fail(ex2_launch, c, ex2_meta["exp_oracle"], r"illegal vme_drain return count 3|vme_drain")

  # 4o. Ex2 vtfmm: duplicate vme_rt return (1 -> 2 > max 1).
  c = _copy_capture(ex2_src, tmp_path / "ex2_dup_vmert")

  def _dup_vmert(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    done = False
    out = []
    for r in rows:
      out.append(r)
      if not done and r["stage"] == "return" and r.get("return_source") == "vme_rt":
        out.append(dict(r))
        done = True
    return out

  _rewrite_jsonl_stream(c / "passive/probe/uce_issue.jsonl", _dup_vmert)
  expect_fail(ex2_launch, c, ex2_meta["exp_oracle"], r"duplicate/excess vme_rt return #2 > max 1")

  # 4p. Truncation priority: dropping last line of retirements.jsonl (both sides) or uce_issue.jsonl
  # MUST still report INCOMPLETE even when an earlier return is tampered.
  c = _copy_capture(ex1_src, tmp_path / "retire_truncated")
  for side in ("normal", "passive"):
    ret_p = c / side / "retirements.jsonl"
    rlines = ret_p.read_text(encoding="utf-8").splitlines()
    ret_p.write_text("\n".join(rlines[:-1]) + "\n", encoding="utf-8")
  _mutate_uce_line(c, 33, lambda r: r.__setitem__("pc", "0xdeadbeef"))
  with pytest.raises(CaptureError, match=r"truncated") as exc_inc:
    regrade_v4_pair(ex1_launch, c, oracle=_const_oracle(ex1_meta["exp_oracle"]), verify_published=False)
  assert exc_inc.value.verdict == "INCOMPLETE"

  c2 = _copy_capture(ex1_src, tmp_path / "uce_truncated_with_tamper")
  _mutate_uce_line(c2, 33, lambda r: r.__setitem__("pc", "0xdeadbeef"))
  uce_p = c2 / "passive/probe/uce_issue.jsonl"
  ulines = uce_p.read_text(encoding="utf-8").splitlines()
  uce_p.write_text("\n".join(ulines[:-2]) + "\n", encoding="utf-8")
  with pytest.raises(CaptureError) as exc_inc2:
    regrade_v4_pair(ex1_launch, c2, oracle=_const_oracle(ex1_meta["exp_oracle"]), verify_published=False)
  assert exc_inc2.value.verdict == "INCOMPLETE"


def test_cross_line_multi_vec_lsu_drop_caught(tmp_path: Path) -> None:
  """Deleting 1 of 2 vec_lsu returns on a cross-line split vle16.v must FAIL via W4 bijection."""
  _require_r3()
  tail_dir = R3_ROOT / "architecture/gen_non_square_two_axis_and_tail_12x11x5"
  tail_scen = tail_dir / "tail_12x11x5_scenario.yaml"
  tail_doc = yaml.load(tail_scen.read_bytes(), Loader=_StrictHwYamlLoader)
  tail_launch = _prepare_launch_from_root(tail_doc, tail_scen, R3_ROOT, CFG_N4, LIB_N4)

  cap = _copy_capture(tail_dir / "tail_12x11x5", tmp_path / "tail_drop_split_vlsu")

  def _drop_one_split_vlsu(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    counts: dict[int, int] = {}
    for r in rows:
      if r["stage"] == "return" and r.get("return_source") == "vec_lsu":
        counts[r["op_seq"]] = counts.get(r["op_seq"], 0) + 1
    split_seqs = [seq for seq, cnt in counts.items() if cnt >= 2]
    assert split_seqs, "expected at least one cross-line multi-vec_lsu parent in tail_12x11x5"
    target = split_seqs[0]
    dropped_one = False
    out = []
    for r in rows:
      if (
        not dropped_one
        and r["stage"] == "return"
        and r.get("return_source") == "vec_lsu"
        and r["op_seq"] == target
      ):
        dropped_one = True
        continue
      out.append(r)
    return out

  _rewrite_jsonl_stream(cap / "passive/probe/uce_issue.jsonl", _drop_one_split_vlsu)
  with pytest.raises(CaptureError, match=r"vec_lsu .* != w4_payload vec_rsp") as exc:
    regrade_v4_pair(tail_launch, cap, oracle=None, verify_published=False)
  assert exc.value.verdict == "FAIL"


# ---- 5. Cancel-path callable verifier & negative controls ----


def _corrupt_n4_unretired_tag(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
  done = False
  for r in rows:
    if (
      not done
      and r["stage"] == "return"
      and r.get("return_source") == "rvv_pu"
      and r["owner"]["ctx_slot"] == 0
      and r["owner"]["ctx_generation"] == "0x0"
      and r["op_seq"] == 291
    ):
      r["parent_tag"] = "0xdeadbeef"
      done = True
  assert done, "expected unretired op_seq=291 rvv_pu return in ctx0_first_cancel"
  return rows


def test_cancel_path_all_11_pristine_and_mutants(tmp_path: Path) -> None:
  _require_r3()
  checked = 0
  for group, pts in sorted(CANCEL_ROW_CONTRACTS.items()):
    for pt, contract in sorted(pts.items()):
      cdir = R3_ROOT / "architecture" / group / pt
      pkg = R3_ROOT / contract.pkg_relpath
      res = verify_v4_cancel_point_returns(cdir, pkg_dir=pkg)
      assert res["issued_ops"] > 0
      assert res["cross_stream_verified"]["w4_lsu_bijection"] is True
      assert res["cross_stream_verified"]["stall_mac_parity"] is True
      checked += 1
  assert checked == 11

  # Negative controls on isolated copies of N1 active_mac and N4 ctx0_first_cancel.
  n1_c = CANCEL_ROW_CONTRACTS["cancel_reset_reuse_n1"]["active_mac"]
  n1_src = R3_ROOT / "architecture/cancel_reset_reuse_n1/active_mac"
  n1_pkg = R3_ROOT / n1_c.pkg_relpath

  # 5a. Late Gen-1 return injected after gen1_settle (during Gen-2 window) -> FAIL.
  c = _copy_capture(n1_src, tmp_path / "cancel_late_g1_ret")

  def _inject_late_g1(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    sample = next(
      r
      for r in rows
      if r["stage"] == "return"
      and r.get("return_source") == "vme_rt"
      and r["owner"]["ctx_generation"] == "0x0"
    )
    late = dict(sample)
    late["edge"] = 5260  # > gen1_settle (3429)
    out = []
    inserted = False
    for r in rows:
      if not inserted and r["edge"] >= 5260:
        out.append(late)
        inserted = True
      out.append(r)
    return out

  _rewrite_jsonl_stream(c / "passive/probe/uce_issue.jsonl", _inject_late_g1)
  with pytest.raises(CaptureError, match=r"after cancelled owner .* settle edge") as exc:
    verify_v4_cancel_point_returns(c, pkg_dir=n1_pkg)
  assert exc.value.verdict == "FAIL"

  # 5b. Cross-generation spoofing: re-tag a Gen-1 return as Gen-2 (ctx_generation 0x0 -> 0x1).
  c = _copy_capture(n1_src, tmp_path / "cancel_cross_gen")

  def _retag_g1_as_g2(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    done = False
    for r in rows:
      if not done and r["stage"] == "return" and r["owner"]["ctx_generation"] == "0x0":
        r["owner"]["ctx_generation"] = "0x1"
        done = True
    return rows

  _rewrite_jsonl_stream(c / "passive/probe/uce_issue.jsonl", _retag_g1_as_g2)
  with pytest.raises(CaptureError, match=r"task_key mismatch|lacks prior matching issue") as exc:
    verify_v4_cancel_point_returns(c, pkg_dir=n1_pkg)
  assert exc.value.verdict == "FAIL"

  # 5c. Drop a return from a Gen-2 (non-cancelled) op -> FAIL.
  c = _copy_capture(n1_src, tmp_path / "cancel_drop_g2_ret")

  def _drop_g2_vmert(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    done = False
    out = []
    for r in rows:
      if (
        not done
        and r["stage"] == "return"
        and r.get("return_source") == "vme_rt"
        and r["owner"]["ctx_generation"] == "0x1"
      ):
        done = True
        continue
      out.append(r)
    return out

  _rewrite_jsonl_stream(c / "passive/probe/uce_issue.jsonl", _drop_g2_vmert)
  with pytest.raises(CaptureError, match=r"missing vme_rt return") as exc:
    verify_v4_cancel_point_returns(c, pkg_dir=n1_pkg)
  assert exc.value.verdict == "FAIL"

  # 5d. Mutate parent_tag on an unretired cancelled Gen-1 op's partial return (N4 ctx0_first_cancel).
  n4_c = CANCEL_ROW_CONTRACTS["cancel_reset_reuse_n4_bilateral"]["ctx0_first_cancel"]
  n4_src = R3_ROOT / "architecture/cancel_reset_reuse_n4_bilateral/ctx0_first_cancel"
  n4_pkg = R3_ROOT / n4_c.pkg_relpath
  c = _copy_capture(n4_src, tmp_path / "cancel_n4_bad_unretired_tag")

  _rewrite_jsonl_stream(c / "passive/probe/uce_issue.jsonl", _corrupt_n4_unretired_tag)
  with pytest.raises(CaptureError, match=r"parent_tag 0xdeadbeef != expected") as exc:
    verify_v4_cancel_point_returns(c, pkg_dir=n4_pkg)
  assert exc.value.verdict == "FAIL"

  # 5e. Missing or emptied cross-streams MUST NOT skip verification!
  for rel_missing in (
    "passive/probe/w4_payload.jsonl",
    "passive/probe/stall_and_am.jsonl",
    "passive/probe/request.json",
    "passive/retirements.jsonl",
  ):
    cm = _copy_capture(n1_src, tmp_path / f"cancel_miss_{rel_missing.replace('/', '_')}")
    (cm / rel_missing).unlink()
    with pytest.raises(CaptureError) as exc_m:
      verify_v4_cancel_point_returns(cm, pkg_dir=n1_pkg)
    assert exc_m.value.verdict == "INCOMPLETE", f"{rel_missing} gave {exc_m.value}"

  # Emptied `uce_issue.jsonl` (0 records with valid header+trailer) MUST FAIL (zero retired Gen-2 ops).
  ce = _copy_capture(n1_src, tmp_path / "cancel_empty_uce_records")
  _rewrite_jsonl_stream(ce / "passive/probe/uce_issue.jsonl", lambda _rows: [])
  with pytest.raises(CaptureError, match=r"produced zero retired ops") as exc_e:
    verify_v4_cancel_point_returns(ce, pkg_dir=n1_pkg)
  assert exc_e.value.verdict == "FAIL"


def test_production_cancel_entry_enforces_r05_returns_and_missing_stream_fail_closed(
  tmp_path: Path,
) -> None:
  """Wired production cancel entry (`verify_cancel_point_r01` -> `r02` / `_check_cancel_reset_raw`)."""
  _require_r3()
  hist_r3_arch = _load_verified_r3_arch_spec(tmp_path)

  # 1. Verify R01 -> R02 populates `return_evidence` on real N1 & N4 using R01-authenticated release.
  for row_id, cp in (
    ("cancel_reset_reuse_n1", "active_mac"),
    ("cancel_reset_reuse_n4_bilateral", "ctx0_first_cancel"),
  ):
    cdir = R3_ROOT / "architecture" / row_id / cp
    p_svc, _ = verify_cancel_point_r01(
      R3_ROOT,
      cdir,
      row_id=row_id,
      cp=cp,
      row_contracts=CANCEL_ROW_CONTRACTS[row_id],
      seen_inodes={},
      seen_nonces={},
      forbidden_nonces=set(),
      eval_oracle_fn=_eval_arch_oracle_spec,
    )
    r02 = verify_cancel_point_r02(cdir, p_svc=p_svc, label=f"{row_id}/{cp}")
    assert r02.return_evidence is not None
    assert r02.return_evidence["issued_ops"] > 0
    assert r02.return_evidence["cross_stream_verified"]["w4_lsu_bijection"] is True
    assert r02.return_evidence["cross_stream_verified"]["stall_mac_parity"] is True
    assert r02.return_evidence["cross_stream_verified"]["edges_vme_bijection"] == (
      CANCEL_ROW_CONTRACTS[row_id][cp].instances > 1
    )

  # 2. Isolated real N1 + N4 trees tested directly through production `_check_cancel_reset_raw`.
  def _seed_iso(row_id: str, build_key: str) -> tuple[Path, dict[str, Any]]:
    base = tmp_path / f"prod_{row_id}"
    shutil.copytree(R3_ROOT / "configs", base / "configs")
    shutil.copytree(R3_ROOT / "builds_sync" / build_key, base / "builds_sync" / build_key)
    for c in CANCEL_ROW_CONTRACTS[row_id].values():
      dst = base / c.pkg_relpath
      if not dst.exists():
        shutil.copytree(R3_ROOT / c.pkg_relpath, dst)
    shutil.copytree(R3_ROOT / "architecture" / row_id, base / "architecture" / row_id)
    row_spec = {
      "id": row_id,
      "raw_relpath": f"architecture/{row_id}",
      "cancel_points": list(CANCEL_ROW_CONTRACTS[row_id]),
    }
    return base, row_spec

  n1_base, n1_row = _seed_iso("cancel_reset_reuse_n1", "v4_n1")
  # White-box empty arch_spec MUST fail closed with strict registration rejection (input_error, exit 3).
  with pytest.raises(VerifierError, match=r"strict registration required") as exc_empty_n1:
    _check_cancel_reset_raw(n1_base, n1_row, {}, {}, {}, set())
  assert exc_empty_n1.value.exit_code == 3
  assert _check_cancel_reset_raw(n1_base, n1_row, hist_r3_arch, {}, {}, set())["verdict"] == "PASS"

  def _clone_n1(tag: str) -> tuple[Path, Path]:
    dst = tmp_path / f"prod_n1_{tag}"
    shutil.copytree(n1_base, dst)
    return dst, dst / "architecture/cancel_reset_reuse_n1/active_mac"

  # 2a. Wrong return_source on Gen-2 rvv_pu return -> FAIL (1).
  r, c = _clone_n1("bad_return_source")

  def _flip_src(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    done = False
    for row in rows:
      if not done and row["stage"] == "return" and row.get("return_source") == "rvv_pu":
        row["return_source"] = "vme_rt"
        done = True
    assert done
    return rows

  _rewrite_jsonl_stream(c / "passive/probe/uce_issue.jsonl", _flip_src)
  with pytest.raises(VerifierError, match=r"forbidden|source") as exc:
    _check_cancel_reset_raw(r, n1_row, hist_r3_arch, {}, {}, set())
  assert exc.value.exit_code == 1

  # 2b. Late Gen-1 return after gen1_settle -> FAIL (1).
  r, c = _clone_n1("late_g1_return")

  def _inject_late_g1_prod(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    sample = next(
      row
      for row in rows
      if row["stage"] == "return"
      and row.get("return_source") == "vme_rt"
      and row["owner"]["ctx_generation"] == "0x0"
    )
    late = dict(sample)
    late["edge"] = 5260
    out = []
    inserted = False
    for row in rows:
      if not inserted and row["edge"] >= 5260:
        out.append(late)
        inserted = True
      out.append(row)
    return out

  _rewrite_jsonl_stream(c / "passive/probe/uce_issue.jsonl", _inject_late_g1_prod)
  with pytest.raises(VerifierError, match=r"after cancelled owner .* settle edge") as exc:
    _check_cancel_reset_raw(r, n1_row, hist_r3_arch, {}, {}, set())
  assert exc.value.exit_code == 1

  # 2c. Emptied `uce_issue.jsonl` (valid header + 0 records) -> FAIL (1) (never skipped!).
  r, c = _clone_n1("empty_uce_records")
  _rewrite_jsonl_stream(c / "passive/probe/uce_issue.jsonl", lambda _rows: [])
  with pytest.raises(VerifierError, match=r"produced zero retired ops") as exc:
    _check_cancel_reset_raw(r, n1_row, hist_r3_arch, {}, {}, set())
  assert exc.value.exit_code == 1

  # 2d. 0-byte cleared `uce_issue.jsonl` / `w4_payload.jsonl` / `stall_and_am.jsonl` -> INCOMPLETE (2).
  for pname in ("uce_issue.jsonl", "w4_payload.jsonl", "stall_and_am.jsonl"):
    r, c = _clone_n1(f"zero_{pname}")
    (c / "passive/probe" / pname).write_bytes(b"")
    with pytest.raises(VerifierError) as exc:
      _check_cancel_reset_raw(r, n1_row, hist_r3_arch, {}, {}, set())
    assert exc.value.exit_code == 2

  # 2e. Missing `w4_payload`, `stall_and_am`, `probe/request.json`, or stripped key -> INCOMPLETE (2).
  for pname in ("w4_payload.jsonl", "stall_and_am.jsonl", "request.json"):
    r, c = _clone_n1(f"missing_{pname}")
    (c / "passive/probe" / pname).unlink()
    with pytest.raises(VerifierError) as exc:
      _check_cancel_reset_raw(r, n1_row, hist_r3_arch, {}, {}, set())
    assert exc.value.exit_code == 2

  r, c = _clone_n1("strip_w4_req_key")
  req_p = c / "passive/probe/request.json"
  req_doc = json.loads(req_p.read_text(encoding="utf-8"))
  req_doc["streams"].pop("w4_payload")
  req_p.write_text(json.dumps(req_doc, indent=2, sort_keys=True) + "\n", encoding="utf-8")
  with pytest.raises(VerifierError, match=r"missing w4_payload bounds") as exc:
    _check_cancel_reset_raw(r, n1_row, hist_r3_arch, {}, {}, set())
  assert exc.value.exit_code == 2

  # 2f. Tampered `probe/request.json["run"]` session mismatch -> input_error (3).
  r, c = _clone_n1("bad_probe_run")
  req_p = c / "passive/probe/request.json"
  req_doc = json.loads(req_p.read_text(encoding="utf-8"))
  req_doc["run"] = "00" * 32
  req_p.write_text(json.dumps(req_doc, indent=2, sort_keys=True) + "\n", encoding="utf-8")
  with pytest.raises(VerifierError, match=r"run digest") as exc:
    _check_cancel_reset_raw(r, n1_row, hist_r3_arch, {}, {}, set())
  assert exc.value.exit_code == 3

  # 2g. N4 bilateral: empty arch_spec fails closed, pristine passes, corrupt unretired Gen-1
  #     `parent_tag` & desync `edges.jsonl` `vmert` -> FAIL (1).
  n4_base, n4_row = _seed_iso("cancel_reset_reuse_n4_bilateral", "v4_n4")
  with pytest.raises(VerifierError, match=r"strict registration required") as exc_empty_n4:
    _check_cancel_reset_raw(n4_base, n4_row, {}, {}, {}, set())
  assert exc_empty_n4.value.exit_code == 3
  assert _check_cancel_reset_raw(n4_base, n4_row, hist_r3_arch, {}, {}, set())["verdict"] == "PASS"

  r, c = (
    tmp_path / "prod_n4_bad_tag",
    tmp_path / "prod_n4_bad_tag/architecture/cancel_reset_reuse_n4_bilateral/ctx0_first_cancel",
  )
  shutil.copytree(n4_base, r)
  _rewrite_jsonl_stream(c / "passive/probe/uce_issue.jsonl", _corrupt_n4_unretired_tag)
  with pytest.raises(VerifierError, match=r"parent_tag 0xdeadbeef != expected") as exc:
    _check_cancel_reset_raw(r, n4_row, hist_r3_arch, {}, {}, set())
  assert exc.value.exit_code == 1

  r2, c2 = (
    tmp_path / "prod_n4_edges_desync",
    (tmp_path / "prod_n4_edges_desync/architecture/cancel_reset_reuse_n4_bilateral/ctx0_first_cancel"),
  )
  shutil.copytree(n4_base, r2)
  ep = c2 / "passive/edges.jsonl"
  elines = ep.read_text(encoding="utf-8").splitlines()
  dropped_vmert = False
  for i, ln in enumerate(elines):
    if '"vmert"' in ln:
      erow = json.loads(ln)
      if "pipeline" in erow:
        new_p = [pe for pe in erow["pipeline"] if pe.get("stage") != "vmert"]
        if len(new_p) != len(erow["pipeline"]):
          erow["pipeline"] = new_p
          elines[i] = json.dumps(erow, separators=(",", ":"))
          dropped_vmert = True
          break
  assert dropped_vmert
  ep.write_text("\n".join(elines) + "\n", encoding="utf-8")
  with pytest.raises(VerifierError, match=r"vme_rt .* != edges\.jsonl pipeline\.vmert") as exc:
    _check_cancel_reset_raw(r2, n4_row, hist_r3_arch, {}, {}, set())
  assert exc.value.exit_code == 1


# ---------------------------------------------------------------------------
# 6. Portable R05 scope regressions (zero `out/` dependency):
#    V4-25 non-regrade arch path, V4-26 profile probe path, V4-27 direct derived
#    path, multi-generation dual-slot, both wrong-key tampers (op_seq & pc),
#    missing required streams (INCOMPLETE=2), and gen alias collision rejection.
# ---------------------------------------------------------------------------

_PORTABLE_INSNS: tuple[int, ...] = (
  0x00000013,  # 0x00: addi x0, x0, 0      (scalar_nonmem; retired early -> unrelated op_seq=0)
  0x00052083,  # 0x04: lw x1, 0(x10)       (scalar_lsu; 1 scalar_lsu return + W4 scalar_rsp)
  0x010070D7,  # 0x08: vsetvli x1, x0, e32, m1 (OPCFG -> vl=4, sew=32, lmul=1)
  0x02056087,  # 0x0c: vle32.v v1, (x10)   (vec_lsu; 1 vec_lsu + 1 rvv_pu multi-return + W4 vec_rsp)
  0xF2000077,  # 0x10: vtfmm.tvv           (vme_mac; e2_accept + vme_rt + edges + stall_and_am)
  0x00008067,  # 0x14: ret                 (scalar_nonmem)
)


def _build_portable_v4_capture(
  root: Path,
  *,
  instances: int = 4,
  waves: tuple[tuple[int, int, str, int], ...] = ((0, 0, "A", 0), (0, 3, "A", 1), (1, 2, "B", 2)),
  include_falu: bool = False,
) -> tuple[Path, dict[tuple[int, int], str], dict[str, tuple[bytes, int]], int]:
  """Build a self-contained real-instruction V4 passive capture without relying on `out/`."""
  passive = root / "passive"
  probe = passive / "probe"
  probe.mkdir(parents=True, exist_ok=True)

  text_bytes = struct.pack(f"<{len(_PORTABLE_INSNS)}I", *_PORTABLE_INSNS)
  slot_base = {"A": 0x0, "B": 0x1000}
  used_slots = sorted({sl for _, _, sl, _ in waves})
  slot_elf = {sl: (text_bytes, slot_base[sl]) for sl in used_slots}
  slot_by_owner: dict[tuple[int, int], str] = {}

  admissions: list[dict[str, Any]] = []
  for ctx, gen, sl, disp in waves:
    slot_by_owner[(ctx, gen)] = sl
    admissions.append(
      {
        "owner": {
          "tile_id": 0,
          "ctx_slot": ctx,
          "ctx_generation": gen,
          "task_key": {
            "launch_generation": 0,
            "root_launch_generation": 0,
            "dispatch_ordinal": disp,
            "task_id": 0,
            "context_handle": 0,
          },
        }
      }
    )

  man_bytes = (
    json.dumps(
      {"schema": "cn_cu_run_identity/v1", "mode": "passive", "nonce": "11" * 16, "admissions": admissions},
      sort_keys=True,
    )
    + "\n"
  ).encode("utf-8")
  (passive / "manifest.json").write_bytes(man_bytes)
  run_sha = hashlib.sha256(man_bytes).hexdigest()

  last_edge = 20 + 20 * len(waves)
  win_doc = {
    "closed": True,
    "incomplete": None,
    "first_edge": 1,
    "admissions": admissions,
    "status": {"0": {"posedge_count": last_edge}},
  }
  (passive / "window.json").write_text(json.dumps(win_doc, sort_keys=True) + "\n", encoding="utf-8")
  (passive / "services.json").write_text(json.dumps({"faults": [], "flags": []}) + "\n", encoding="utf-8")

  base_req = {
    "run": run_sha,
    "max_edges": 1000,
    "max_edge_records": 1000,
    "max_row_bytes": 65536,
    "max_total_bytes": 10_000_000,
  }
  (passive / "request.json").write_text(json.dumps(base_req, sort_keys=True) + "\n", encoding="utf-8")
  base_bounds = obs_contract.CaptureSession(run_sha).negotiate(base_req)

  stream_bounds = {
    "max_edges": 1000,
    "max_edge_records": 1000,
    "max_row_bytes": 65536,
    "max_total_bytes": 10_000_000,
  }
  probe_req = {
    "schema": "cn_cu_v4_probe_request/v1",
    "run": run_sha,
    "streams": {
      st: {**stream_bounds, "request_sha256": _v4_request_digest(run_sha, st, stream_bounds)}
      for st in V4_PROBE_STREAMS
    },
  }
  (probe / "request.json").write_text(json.dumps(probe_req, sort_keys=True) + "\n", encoding="utf-8")

  def _hex_owner(ctx: int, gen: int, disp: int) -> dict[str, Any]:
    return {
      "tile_id": 0,
      "ctx_slot": ctx,
      "ctx_generation": hex(gen),
      "task_key": {
        "launch_generation": "0x0",
        "root_launch_generation": "0x0",
        "dispatch_ordinal": hex(disp),
        "task_id": "0x0",
        "context_handle": "0x0",
      },
    }

  uce_rows: list[dict[str, Any]] = []
  w4_rows: list[dict[str, Any]] = []
  stall_rows: list[dict[str, Any]] = []
  edges_rows: list[dict[str, Any]] = []
  ret_rows: list[dict[str, Any]] = []

  def _uce(
    owner: dict[str, Any],
    edge: int,
    stage: str,
    lane: int,
    op_seq: int,
    pc: int | None,
    word: int | None,
    ptag: int | None,
    rsrc: str | None,
  ) -> None:
    uce_rows.append(
      {
        "seq": len(uce_rows),
        "run": run_sha,
        "edge": edge,
        "stage": stage,
        "lane": lane,
        "owner": owner,
        "op_seq": op_seq,
        "valid_ready": "11",
        "pc": hex(pc) if pc is not None else None,
        "insn_word": hex(word) if word is not None else None,
        "parent_tag": hex(ptag) if ptag is not None else None,
        "return_source": rsrc,
      }
    )

  def _ret(ctx: int, gen: int, edge: int, op_seq: int, pc: int, word: int) -> None:
    ret_rows.append(
      {
        "edge_ordinal": edge,
        "lane": 0,
        "tile": 0,
        "words": [ctx, gen & 0xFFFFFFFF, op_seq, 0, pc, word] + [0] * 10,
      }
    )

  for idx, (ctx, gen, sl, disp) in enumerate(waves):
    e0 = 10 + idx * 20
    base_pc = slot_base[sl]
    ow = _hex_owner(ctx, gen, disp)
    inst = 0 if instances == 1 else (ctx % instances)
    mac_tag = expected_parent_tag(ctx, gen, 4)

    # op_seq 0: nop (retires early at e0+1 -> real unrelated retired op_seq=0)
    _uce(ow, e0, "issue", 0, 0, base_pc + 0x00, _PORTABLE_INSNS[0], None, None)
    _uce(ow, e0 + 1, "retire", 0, 0, base_pc + 0x00, _PORTABLE_INSNS[0], None, None)
    _ret(ctx, gen, e0 + 1, 0, base_pc + 0x00, _PORTABLE_INSNS[0])

    # op_seq 1: lw (scalar_lsu return + W4 scalar_rsp)
    _uce(ow, e0 + 2, "issue", 0, 1, base_pc + 0x04, _PORTABLE_INSNS[1], None, None)
    _uce(ow, e0 + 3, "return", ctx, 1, base_pc + 0x04, None, None, "scalar_lsu")
    w4_rows.append(
      {
        "seq": len(w4_rows),
        "run": run_sha,
        "edge": e0 + 3,
        "owner": ow,
        "frame_generation": "0x1",
        "path_kind": "scalar_rsp",
        "req_id": hex(1 << 8),
        "bank": 0,
        "addr": 0,
        "byte_mask": "0xf",
        "byte_enable": "0xf",
        "payload_hex": "00000000",
        "resp_status": 0,
        "visible": 0,
        "last_reader_close": 0,
      }
    )
    _uce(ow, e0 + 4, "retire", 0, 1, base_pc + 0x04, _PORTABLE_INSNS[1], None, None)
    _ret(ctx, gen, e0 + 4, 1, base_pc + 0x04, _PORTABLE_INSNS[1])

    # op_seq 2: vsetvli e32, m1
    _uce(ow, e0 + 5, "issue", 0, 2, base_pc + 0x08, _PORTABLE_INSNS[2], None, None)
    _uce(ow, e0 + 6, "retire", 0, 2, base_pc + 0x08, _PORTABLE_INSNS[2], None, None)
    _ret(ctx, gen, e0 + 6, 2, base_pc + 0x08, _PORTABLE_INSNS[2])

    # op_seq 3: vle32.v (legal multi-return: vec_lsu + rvv_pu + W4 vec_rsp)
    _uce(ow, e0 + 7, "issue", 0, 3, base_pc + 0x0C, _PORTABLE_INSNS[3], None, None)
    _uce(ow, e0 + 8, "return", 2 + ctx, 3, base_pc + 0x0C, None, None, "vec_lsu")
    w4_rows.append(
      {
        "seq": len(w4_rows),
        "run": run_sha,
        "edge": e0 + 8,
        "owner": ow,
        "frame_generation": "0x1",
        "path_kind": "vec_rsp",
        "req_id": hex(3 << 8),
        "bank": 0,
        "addr": 0,
        "byte_mask": "0xffff",
        "byte_enable": "0xffff",
        "payload_hex": "00" * 16,
        "resp_status": 0,
        "visible": 0,
        "last_reader_close": 0,
        "producer_kind": "bypass",
        "source_lock_id": None,
        "move_txn": None,
        "preload_side": None,
      }
    )
    _uce(ow, e0 + 9, "return", 0, 3, None, None, expected_parent_tag(ctx, gen, 3), "rvv_pu")
    _uce(ow, e0 + 10, "retire", 0, 3, base_pc + 0x0C, _PORTABLE_INSNS[3], None, None)
    _ret(ctx, gen, e0 + 10, 3, base_pc + 0x0C, _PORTABLE_INSNS[3])

    # op_seq 4: vtfmm.tvv (e2_accept + vme_rt + MULTI edges + stall_and_am preload_mac)
    _uce(ow, e0 + 11, "issue", 0, 4, base_pc + 0x10, _PORTABLE_INSNS[4], None, None)
    _uce(ow, e0 + 12, "e2_accept", 0, 4, base_pc + 0x10, None, mac_tag, None)
    _uce(ow, e0 + 13, "return", inst, 4, None, None, mac_tag, "vme_rt")
    stall_rows.append(
      {
        "seq": len(stall_rows),
        "run": run_sha,
        "edge": e0 + 13,
        "instance": inst,
        "owner": ow,
        "source_delivery_kind": "preload_mac",
        "chain": 0,
        "bank": 0,
        "operand_group": 0,
        "k_cursor": 0,
        "drain_row": None,
        "group_generation": "0x0",
        "active_mask": "0x1",
        "drain_word": "0x0",
        "effective_work": 1,
        "stall_bits": [],
        "parent_tag": hex(mac_tag),
      }
    )
    if instances > 1:
      edges_rows.append(
        {
          "edge": e0 + 12,
          "instance": 0,
          "frontend": [{"stage": "e2", "lane": 0, "ctx_slot": ctx, "pc": base_pc + 0x10, "tag": mac_tag}],
          "pipeline": [],
        }
      )
      edges_rows.append(
        {
          "edge": e0 + 13,
          "instance": inst,
          "frontend": [],
          "pipeline": [{"stage": "vmert", "tag": mac_tag}],
        }
      )
    _uce(ow, e0 + 14, "retire", 0, 4, base_pc + 0x10, _PORTABLE_INSNS[4], None, None)
    _ret(ctx, gen, e0 + 14, 4, base_pc + 0x10, _PORTABLE_INSNS[4])

    # op_seq 5: ret
    _uce(ow, e0 + 15, "issue", 0, 5, base_pc + 0x14, _PORTABLE_INSNS[5], None, None)
    _uce(ow, e0 + 16, "retire", 0, 5, base_pc + 0x14, _PORTABLE_INSNS[5], None, None)
    _ret(ctx, gen, e0 + 16, 5, base_pc + 0x14, _PORTABLE_INSNS[5])

  def _write_probe_stream(stream_name: str, rows: list[dict[str, Any]]) -> None:
    hdr = {
      "schema": V4_PROBE_CONTRACT["streams"][stream_name]["schema"],
      "family": V4_PROBE_CONTRACT["side_stream_family"],
      "stream": stream_name,
      "run_identity_digest": run_sha,
      "capture_request_digest": _v4_request_digest(run_sha, stream_name, stream_bounds),
      "tile": 0,
      "contexts": 2,
      "instances": instances,
    }
    tr = {
      "complete": True,
      "records": len(rows),
      "first_edge": 1,
      "last_edge": last_edge,
      "overflow": False,
    }
    body = [json.dumps(hdr, separators=(",", ":"))]
    body.extend(json.dumps(r, separators=(",", ":")) for r in rows)
    body.append(json.dumps(tr, separators=(",", ":")))
    (probe / f"{stream_name}.jsonl").write_text("\n".join(body) + "\n", encoding="utf-8")

  _write_probe_stream("w1_budget", [])
  _write_probe_stream("w4_payload", w4_rows)
  _write_probe_stream("stall_and_am", stall_rows)
  _write_probe_stream("uce_issue", uce_rows)
  _write_probe_stream("mfe_w6", [])

  edges_hdr = {
    "schema": V4_PROBE_CONTRACT["native_base_header"],
    "run_identity_digest": run_sha,
    "capture_request_digest": base_bounds["request_sha256"],
  }
  edges_tr = {"complete": True, "records": len(edges_rows)}
  (passive / "edges.jsonl").write_text(
    "\n".join(
      [
        json.dumps(edges_hdr, separators=(",", ":")),
        *(json.dumps(r, separators=(",", ":")) for r in edges_rows),
        json.dumps(edges_tr, separators=(",", ":")),
      ]
    )
    + "\n",
    encoding="utf-8",
  )
  (passive / "retirements.jsonl").write_text(
    "\n".join(json.dumps(r, separators=(",", ":")) for r in ret_rows) + "\n", encoding="utf-8"
  )
  if include_falu:
    (probe / "rvv_falu_uop.jsonl").write_text(
      json.dumps({"schema": "cn_probe_rvv_falu_uop/v1"})
      + "\n"
      + json.dumps({"event": "end", "complete": True, "records": 0})
      + "\n",
      encoding="utf-8",
    )

  return root, slot_by_owner, slot_elf, last_edge


def test_r05_portable_arch_profile_derived_tampers_multigen_and_missing(tmp_path: Path) -> None:
  """Portable R05 regressions across V4-25 arch, V4-26 profile, and V4-27 derived paths (no `out/`)."""
  # 1. Pristine N1 single-slot (like triple_lmd_n1) and N4 multi-gen dual-slot (like warm profile)
  n1_root, n1_sbo, n1_elf, n1_le = _build_portable_v4_capture(
    tmp_path / "n1_clean", instances=1, waves=((0, 0, "A", 0),), include_falu=False
  )
  res_n1 = verify_v4_capture_return_evidence(
    n1_root / "passive",
    instances=1,
    slot_by_owner=n1_sbo,
    slot_elf=n1_elf,
    last_edge=n1_le,
    require_falu=False,
  )
  assert res_n1["multi_return_parents"] == 1
  assert res_n1["cross_stream_verified"]["rvv_falu_bijection"] is False

  n4_root, n4_sbo, n4_elf, n4_le = _build_portable_v4_capture(
    tmp_path / "n4_multigen_clean", instances=4, include_falu=False
  )
  res_n4_arch = verify_v4_capture_return_evidence(
    n4_root / "passive",
    instances=4,
    slot_by_owner=n4_sbo,
    slot_elf=n4_elf,
    last_edge=n4_le,
    require_falu=False,
  )
  assert res_n4_arch["multi_return_parents"] == 3
  assert res_n4_arch["cross_stream_verified"]["rvv_falu_bijection"] is False

  res_n4_prof = verify_v4_probe_bundle(
    n4_root / "passive",
    instances=4,
    last_edge=n4_le,
    check_rvv=False,
    return_slot_by_owner=n4_sbo,
    return_slot_elf=n4_elf,
    require_return_falu=False,
  )
  assert res_n4_prof["return_evidence"]["multi_return_parents"] == 3

  res_n4_der = reconcile_uce_e2_and_retires(
    n4_root,
    instances=4,
    last_edge=n4_le,
    has_v4_probes=True,
    rel_prefix="portable/n4_multigen",
    slot_elf=n4_elf,
    slot_by_owner=n4_sbo,
  )
  assert res_n4_der["counts"]["uce_e2_total"] == 3 and res_n4_der["counts"]["retire_total"] == 18

  # 2. Both true wrong-key tampers on V4-25 arch, V4-26 profile, AND V4-27 derived paths,
  #    targeting a non-zero generation (ctx0_gen3) AND ctx1_gen2!
  def _clone_and_mutate_uce(tag: str, fn: Callable[[list[dict[str, Any]]], None]) -> Path:
    dst = tmp_path / f"mut_{tag}"
    shutil.copytree(n4_root, dst)
    uce_p = dst / "passive/probe/uce_issue.jsonl"
    lines = uce_p.read_text(encoding="utf-8").splitlines()
    rows = [json.loads(ln) for ln in lines[1:-1]]
    fn(rows)
    uce_p.write_text(
      "\n".join([lines[0], *(json.dumps(r, separators=(",", ":")) for r in rows), lines[-1]]) + "\n",
      encoding="utf-8",
    )
    return dst

  # 2a. Wrong op_seq: vec_lsu return on ctx0_gen3 mutated from op_seq=3 -> unrelated retired op_seq=0
  def _mut_veclsu_opseq(rows: list[dict[str, Any]]) -> None:
    hit = False
    for r in rows:
      if (
        r["stage"] == "return"
        and r.get("return_source") == "vec_lsu"
        and r["owner"]["ctx_slot"] == 0
        and r["owner"]["ctx_generation"] == "0x3"
      ):
        r["op_seq"] = 0
        hit = True
        break
    assert hit

  bad_opseq = _clone_and_mutate_uce("gen3_veclsu_opseq", _mut_veclsu_opseq)
  with pytest.raises(CaptureError, match=r"post-retire return \(vec_lsu\) op_seq=0") as e_a1:
    verify_v4_capture_return_evidence(
      bad_opseq / "passive", instances=4, slot_by_owner=n4_sbo, slot_elf=n4_elf, last_edge=n4_le
    )
  assert e_a1.value.verdict == "FAIL"
  with pytest.raises(CaptureError, match=r"post-retire return \(vec_lsu\) op_seq=0") as e_p1:
    verify_v4_probe_bundle(
      bad_opseq / "passive",
      instances=4,
      last_edge=n4_le,
      check_rvv=False,
      return_slot_by_owner=n4_sbo,
      return_slot_elf=n4_elf,
    )
  assert e_p1.value.verdict == "FAIL"
  with pytest.raises(ValueError, match=r"FAIL:.*post-retire return \(vec_lsu\) op_seq=0"):
    reconcile_uce_e2_and_retires(
      bad_opseq,
      instances=4,
      last_edge=n4_le,
      has_v4_probes=True,
      rel_prefix="portable/bad_opseq",
      slot_elf=n4_elf,
      slot_by_owner=n4_sbo,
    )

  # 2b. Wrong pc: vec_lsu return on ctx1_gen2 mutated from 0x100c -> 0x1000
  def _mut_veclsu_pc(rows: list[dict[str, Any]]) -> None:
    hit = False
    for r in rows:
      if (
        r["stage"] == "return"
        and r.get("return_source") == "vec_lsu"
        and r["owner"]["ctx_slot"] == 1
        and r["owner"]["ctx_generation"] == "0x2"
      ):
        r["pc"] = "0x1000"
        hit = True
        break
    assert hit

  bad_pc = _clone_and_mutate_uce("gen2_veclsu_pc", _mut_veclsu_pc)
  with pytest.raises(CaptureError, match=r"pc 0x1000 != issued pc 0x100c") as e_a2:
    verify_v4_capture_return_evidence(
      bad_pc / "passive", instances=4, slot_by_owner=n4_sbo, slot_elf=n4_elf, last_edge=n4_le
    )
  assert e_a2.value.verdict == "FAIL"
  with pytest.raises(CaptureError, match=r"pc 0x1000 != issued pc 0x100c") as e_p2:
    verify_v4_probe_bundle(
      bad_pc / "passive",
      instances=4,
      last_edge=n4_le,
      check_rvv=False,
      return_slot_by_owner=n4_sbo,
      return_slot_elf=n4_elf,
    )
  assert e_p2.value.verdict == "FAIL"
  with pytest.raises(ValueError, match=r"FAIL:.*pc 0x1000 != issued pc 0x100c"):
    reconcile_uce_e2_and_retires(
      bad_pc,
      instances=4,
      last_edge=n4_le,
      has_v4_probes=True,
      rel_prefix="portable/bad_pc",
      slot_elf=n4_elf,
      slot_by_owner=n4_sbo,
    )

  # 2c. Wrong pc on scalar_lsu return (ctx0_gen3: 0x4 -> 0x0) + wrong parent_tag on vme_rt (ctx0_gen3)
  def _mut_scalar_pc(rows: list[dict[str, Any]]) -> None:
    for r in rows:
      if (
        r["stage"] == "return"
        and r.get("return_source") == "scalar_lsu"
        and r["owner"]["ctx_slot"] == 0
        and r["owner"]["ctx_generation"] == "0x3"
      ):
        r["pc"] = "0x0"
        return
    raise AssertionError("scalar_lsu row missing")

  bad_slsu = _clone_and_mutate_uce("gen3_scalar_pc", _mut_scalar_pc)
  with pytest.raises(CaptureError, match=r"scalar_lsu return op_seq=1.*pc 0x0 != issued pc 0x4"):
    verify_v4_probe_bundle(
      bad_slsu / "passive",
      instances=4,
      last_edge=n4_le,
      check_rvv=False,
      return_slot_by_owner=n4_sbo,
      return_slot_elf=n4_elf,
    )

  def _mut_gen3_tag(rows: list[dict[str, Any]]) -> None:
    for r in rows:
      if (
        r["stage"] == "return"
        and r.get("return_source") == "vme_rt"
        and r["owner"]["ctx_slot"] == 0
        and r["owner"]["ctx_generation"] == "0x3"
      ):
        r["parent_tag"] = hex(expected_parent_tag(0, 0, 4))  # Gen-0 tag forged onto Gen-3 wave!
        return
    raise AssertionError("vme_rt row missing")

  bad_tag = _clone_and_mutate_uce("gen3_vmert_tag", _mut_gen3_tag)
  with pytest.raises(ValueError, match=r"FAIL:.*parent_tag .* != expected"):
    reconcile_uce_e2_and_retires(
      bad_tag,
      instances=4,
      last_edge=n4_le,
      has_v4_probes=True,
      rel_prefix="portable/bad_tag",
      slot_elf=n4_elf,
      slot_by_owner=n4_sbo,
    )

  # 3. Missing required streams MUST fail INCOMPLETE (never bypassed with empty defaults)
  for rel in (
    "passive/probe/uce_issue.jsonl",
    "passive/probe/w4_payload.jsonl",
    "passive/probe/stall_and_am.jsonl",
    "passive/retirements.jsonl",
  ):
    miss = tmp_path / f"miss_{Path(rel).stem}"
    shutil.copytree(n4_root, miss)
    (miss / rel).unlink()
    with pytest.raises(CaptureError) as e_miss:
      verify_v4_capture_return_evidence(
        miss / "passive", instances=4, slot_by_owner=n4_sbo, slot_elf=n4_elf, last_edge=n4_le
      )
    assert e_miss.value.verdict == "INCOMPLETE"

  # Required vs optional rvv_falu_uop.jsonl
  with pytest.raises(CaptureError, match=r"missing required rvv_falu_uop") as e_falu1:
    verify_v4_capture_return_evidence(
      n4_root / "passive",
      instances=4,
      slot_by_owner=n4_sbo,
      slot_elf=n4_elf,
      last_edge=n4_le,
      require_falu=True,
    )
  assert e_falu1.value.verdict == "INCOMPLETE"
  with pytest.raises(CaptureError, match=r"missing required rvv_falu_uop") as e_falu2:
    verify_v4_probe_bundle(
      n4_root / "passive",
      instances=4,
      last_edge=n4_le,
      check_rvv=False,
      return_slot_by_owner=n4_sbo,
      return_slot_elf=n4_elf,
      require_return_falu=True,
    )
  assert e_falu2.value.verdict == "INCOMPLETE"

  # Present optional rvv_falu_uop.jsonl is verified even when require_falu=False
  falu_root, f_sbo, f_elf, f_le = _build_portable_v4_capture(
    tmp_path / "n4_with_falu", instances=4, include_falu=True
  )
  res_falu = verify_v4_probe_bundle(
    falu_root / "passive",
    instances=4,
    last_edge=f_le,
    check_rvv=False,
    return_slot_by_owner=f_sbo,
    return_slot_elf=f_elf,
    require_return_falu=False,
  )
  assert res_falu["return_evidence"]["cross_stream_verified"]["rvv_falu_bijection"] is True

  # 4. 16-bit ctx_generation alias collision rejected as input_error
  tk_base = {
    "launch_generation": 0,
    "root_launch_generation": 0,
    "dispatch_ordinal": 0,
    "task_id": 0,
    "context_handle": 0,
  }
  with pytest.raises(CaptureError, match=r"ambiguous 16-bit ctx_generation alias") as e_alias:
    build_owner_lookup(
      {
        (0, 1): {"owner": {"tile_id": 0, "ctx_slot": 0, "ctx_generation": 1, "task_key": tk_base}},
        (0, 65537): {"owner": {"tile_id": 0, "ctx_slot": 0, "ctx_generation": 65537, "task_key": tk_base}},
      }
    )
  assert e_alias.value.verdict == "input_error"
