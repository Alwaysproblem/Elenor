"""C051 / W5 bounded scan & recurrence state kernels: dual-layer checks, T-56 audit & refusals.

Card pass-condition mapping:
  four-case scenario regenerates bitwise from the oracle ............ test_scenario_is_oracle_generated
  equations and recurrence_bounds match sealed v13 contract ......... test_equations_and_bounds_match_contract
  exact scan_prefix & recurrence forward-bound consistency .......... test_exact_scan_and_recurrence_equation_consistency
  distinguishing patterns (FMA, FP32 state, order, anti-copy) ....... test_patterns_distinguish_fma_full_fp32_state_order_and_anti_copy
  tampered scenario pins are refused ................................ test_tampered_pins_are_refused
  out-of-domain X and alpha refused even with regenerated pins ...... test_out_of_domain_inputs_are_refused_even_with_regenerated_pins
  T-56 loop auditor, vfmacc.vv coverage & anti-KV-copy refusal ...... test_t56_controlled_loop_auditor_and_anti_kv_copy
  single-case wrappers refuse cross-family oracle scenarios ......... test_wrapper_refuses_cross_family_oracle_scenario
  build refuses missing/drifted fields & out-of-bound T/N ........... test_build_refuses_missing_or_out_of_bound_fields

HOST-SIDE ONLY: grades the scenario, T-56 static auditor, Loader coverage gate and production
`cn package`. OneTile RTL cosim evidence lives in independent `cn cosim` runs.
"""

from __future__ import annotations

import copy
import hashlib
import json
import struct
import subprocess
import sys
from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest
import yaml

from pipeline_validator.cosim import native_rvv
from pipeline_validator.package import PackageError, binding_ir
from pipeline_validator.package.seal import coverage_table_projection, verify_rvv_coverage
from pipeline_validator.package.instruction_coverage import (
  LAYOUT_PATH,
  InstructionCoverageError,
  audit_controlled_loops,
  coverage_report,
  verify_recurrence_fp_ops,
)

REPO = Path(__file__).resolve().parents[2]
H = REPO / "hardware/coral_nexus"
ORACLE_DIR = H / "verification/oracle"
BINDINGS = H / "kernels/bindings"
CONFIG = H / "configs/cs1_c2.yaml"
SCENARIO = H / "verification/scenarios/w5_recurrence_smoke.yaml"
ORACLE_TABLE = ORACLE_DIR / "oracle_capability.json"

if str(ORACLE_DIR) not in sys.path:
  sys.path.insert(0, str(ORACLE_DIR))

import recurrence_scenarios as w5rec  # noqa: E402
from bitwise_bf16_f32 import bf16_to_fp32_bits  # noqa: E402
from bitwise_scalar import FRM_RNE, fadd_s, fmul_s  # noqa: E402

CASE_NAMES = ("recurrence_kv", "recurrence_kv_tail", "scan_prefix", "scan_prefix_tail")


def _document() -> dict[str, Any]:
  return yaml.safe_load(SCENARIO.read_text(encoding="utf-8"))


def _plan(name: str) -> dict[str, Any]:
  case = next(case for case in _document()["cases"] if case["name"] == name)
  return w5rec.plan_from_case(case)


def _refuses(mutate: Any, code: str) -> None:
  broken = copy.deepcopy(_document())
  mutate(broken)
  with pytest.raises(w5rec.ScenarioError) as caught:
    w5rec.check_scenario_pins(broken)
  assert caught.value.code == code, (caught.value.code, str(caught.value))


def _cn_package(binding: Path, out: Path) -> subprocess.CompletedProcess[str]:
  return subprocess.run(
    [
      "bash",
      str(H / "scripts/cn.sh"),
      "package",
      "--binding",
      str(binding),
      "--config",
      str(CONFIG),
      "--out",
      str(out),
    ],
    capture_output=True,
    text=True,
    check=False,
  )


# ----------------------------------------------------------------- RV32 encoders for T-56 unit tests
def _enc_addi(rd: int, rs1: int, imm: int) -> int:
  return ((imm & 0xFFF) << 20) | (rs1 << 15) | (rd << 7) | 0x13


def _enc_bne(rs1: int, rs2: int, delta: int) -> int:
  assert delta % 2 == 0
  u = delta & 0x1FFF
  b12 = (u >> 12) & 1
  b11 = (u >> 11) & 1
  b10_5 = (u >> 5) & 0x3F
  b4_1 = (u >> 1) & 0xF
  return (b12 << 31) | (b10_5 << 25) | (rs2 << 20) | (rs1 << 15) | (1 << 12) | (b4_1 << 8) | (b11 << 7) | 0x63


def _enc_csrrwi(csr: int, zimm: int) -> int:
  return ((csr & 0xFFF) << 20) | ((zimm & 0x1F) << 15) | (5 << 12) | 0x73


def _enc_vsetivli_e32m2(avl: int) -> int:
  return (3 << 30) | (0xD1 << 20) | ((avl & 0x1F) << 15) | (7 << 12) | 0x57


def _enc_vsetivli_e16m1(avl: int) -> int:
  return (3 << 30) | (0xC8 << 20) | ((avl & 0x1F) << 15) | (7 << 12) | 0x57


def _enc_vle16(vd: int, rs1: int) -> int:
  return 0x02005007 | (rs1 << 15) | (vd << 7)


def _enc_vse16(vs3: int, rs1: int) -> int:
  return 0x02005027 | (rs1 << 15) | (vs3 << 7)


def _enc_vfmacc_vv(vd: int, vs1: int, vs2: int) -> int:
  return 0xB2001057 | (vs2 << 20) | (vs1 << 15) | (vd << 7)


def _enc_vfncvtbf16(vd: int, vs2: int) -> int:
  return 0x4A0E9057 | (vs2 << 20) | (vd << 7)


def _pack_words(*words: int) -> bytes:
  return b"".join(struct.pack("<I", w & 0xFFFFFFFF) for w in words)


def _minimal_elf32(text: bytes, *, entry: int = 0) -> bytes:
  """Minimal 32-bit LE ELF with one executable PT_LOAD carrying `text` at vaddr 0."""
  ehdr_size = 52
  phdr_size = 32
  text_off = ehdr_size + phdr_size
  ehdr = struct.pack(
    "<16sHHIIIIIHHHHHH",
    b"\x7fELF\x01\x01\x01" + b"\x00" * 9,
    2,  # ET_EXEC
    243,  # EM_RISCV
    1,
    entry,
    ehdr_size,
    0,
    0,
    ehdr_size,
    phdr_size,
    1,
    0,
    0,
    0,
  )
  phdr = struct.pack(
    "<IIIIIIII",
    1,  # PT_LOAD
    text_off,
    0,
    0,
    len(text),
    len(text),
    5,  # PF_R | PF_X
    4,
  )
  return ehdr + phdr + text


# ----------------------------------------------------------------- scenario vs oracle
def test_scenario_is_oracle_generated() -> None:
  """The committed four cases are byte-identical to a fresh oracle regeneration."""
  document = _document()
  assert document["schema"] == w5rec.SCENARIO_SCHEMA
  assert [case["name"] for case in document["cases"]] == list(CASE_NAMES)
  assert document == w5rec.build_scenario_document()
  report = w5rec.check_scenario_pins(document)
  assert sorted(report["cases"]) == sorted(CASE_NAMES)
  assert report["cases"]["scan_prefix"]["math_sanity_worst_abs_error"] == "0"
  assert report["cases"]["scan_prefix"]["rvv_flags_delta"] == 0


def test_equations_and_bounds_match_contract() -> None:
  """Equations and recurrence_bounds match the sealed v13 W5 contract across scenario & bindings."""
  contract_eq = binding_ir.canonical_equations()
  document = _document()
  for family in w5rec.FAMILIES:
    assert w5rec.EQUATIONS[family] == contract_eq[family]
    assert w5rec.RECURRENCE_BOUNDS_BY_FAMILY[family] == binding_ir.canonical_recurrence_bounds(family)
  for case in document["cases"]:
    family = case["family"]
    assert case["equation"] == contract_eq[family]
    assert case["recurrence_bounds"] == binding_ir.canonical_recurrence_bounds(family)
  for stem in CASE_NAMES:
    binding = yaml.safe_load((BINDINGS / f"{stem}.yaml").read_text(encoding="utf-8"))
    mk = binding["manifest_kernel"]
    family = "recurrence" if stem.startswith("recurrence") else "scan"
    assert mk["equation"] == contract_eq[family]
    assert mk["recurrence_bounds"] == binding_ir.canonical_recurrence_bounds(family)


def test_cosim_loader_serves_all_four_cases() -> None:
  """The read-only cosim loader returns all four cases with exact 2*T*N logical windows."""
  cases = w5rec.load_cases(SCENARIO)
  assert [c.name for c in cases] == list(CASE_NAMES)
  expected_bytes = {
    "recurrence_kv": 2 * 8 * 8,
    "recurrence_kv_tail": 2 * 8 * 5,
    "scan_prefix": 2 * 16 * 8,
    "scan_prefix_tail": 2 * 16 * 5,
  }
  assert sum(expected_bytes.values()) == 624
  for c in cases:
    want = expected_bytes[c.name]
    assert len(c.expected_output_bytes) == want
    for b in c.bindings:
      assert b.size_bytes == want


# ----------------------------------------------------------------- layer 2: equations & bounds
def test_exact_scan_and_recurrence_equation_consistency() -> None:
  """Pure-Fraction exact state trajectories match scan_prefix with err == 0 (128 cells),
  satisfy first-principles IEEE forward bounds on all four cases, and differ from raw X."""
  for name in CASE_NAMES:
    plan = _plan(name)
    replay = w5rec.replay_case(plan)
    tensors = {spec.binding: spec.elements() for spec in plan["inputs"]}
    exact = w5rec.exact_state_trajectory(replay.family, replay.steps, replay.n, tensors)
    bounds = w5rec.recurrence_fp32_bf16_forward_bound(replay.family, replay.steps, replay.n, tensors)
    assert len(replay.output_values) == len(exact) == replay.steps * replay.n
    worst = w5rec.math_sanity_check(
      replay.family, replay.variant, replay.steps, replay.n, tensors, replay.output_values
    )
    if name == "scan_prefix":
      assert len(exact) == 128
      assert worst == Fraction(0)
      assert replay.rvv_flags_delta == 0
    else:
      assert all(
        abs(w5rec.bf16_bits_to_rational(got) - ex) <= bnd
        for got, ex, bnd in zip(replay.output_values, exact, bounds)
      )
    assert replay.output_values != tensors["X"]


def test_patterns_distinguish_fma_full_fp32_state_order_and_anti_copy() -> None:
  """Pinned vectors prove fused FMA vs unfused, full FP32 state vs BF16-truncated state,
  strict left-to-right scan vs reassociation, and genuine state evolution vs KV byte-copy."""
  # 1. recurrence_kv Lane 1 step 2 (index 2*8 + 1 = 17):
  #    S_0 = 1.0, S_1 = 1 + 2^-23, alpha_2 = 0.5 + 2^-8 (0x3f01), x_2 = -(0.5 + 2^-8) (0xbf01).
  rec_plan = _plan("recurrence_kv")
  rec_replay = w5rec.replay_case(rec_plan)
  rec_tensors = {spec.binding: spec.elements() for spec in rec_plan["inputs"]}
  idx_rec = 2 * 8 + 1
  got_fused = rec_replay.output_values[idx_rec]
  assert got_fused == 0x3381

  # Compare against unfused fmul + fadd on exact same inputs:
  a2_f32, _ = bf16_to_fp32_bits(rec_tensors["B"][idx_rec])
  x2_f32, _ = bf16_to_fp32_bits(rec_tensors["X"][idx_rec])
  s1_f32 = 0x3F800001  # 1 + 2^-23
  prod_unfused = fmul_s(a2_f32, s1_f32, insn_rm=FRM_RNE).bits
  s2_unfused = fadd_s(prod_unfused, x2_f32, insn_rm=FRM_RNE).bits
  bf16_unfused = w5rec.rvv_fp32.vfncvtbf16_f_f_w([s2_unfused], frm=FRM_RNE).lanes[0]
  assert bf16_unfused == 0x3380 and got_fused != bf16_unfused

  # Compare against BF16-truncated S_1 (1.0 -> 0x3f800000 -> cancels to +0.0):
  s1_bf16_trunc = 0x3F800000
  s2_trunc = w5rec.rvv_fp32.vfmacc_vv([x2_f32], [a2_f32], [s1_bf16_trunc], frm=FRM_RNE).lanes[0]
  bf16_trunc = w5rec.rvv_fp32.vfncvtbf16_f_f_w([s2_trunc], frm=FRM_RNE).lanes[0]
  assert bf16_trunc == 0x0000 and got_fused != bf16_trunc

  # Compare against raw KV byte-copy of X[2,1] = 0xbf01:
  assert rec_tensors["X"][idx_rec] == 0xBF01 and got_fused != rec_tensors["X"][idx_rec]

  # 2. scan_prefix_tail Lane 0 step 3 (index 3*5 + 0 = 15):
  #    X[0..3, 0] = (+64.0, +2^-24, +2^-24, -64.0).
  #    Strict left-to-right: (((64 + 2^-24) + 2^-24) - 64) = 0x0000.
  #    Reassociated (64 - 64) + (2^-24 + 2^-24) = 2^-23 = 0x3400 (or 2^-24 = 0x3380).
  scan_plan = _plan("scan_prefix_tail")
  scan_replay = w5rec.replay_case(scan_plan)
  scan_tensors = {spec.binding: spec.elements() for spec in scan_plan["inputs"]}
  x0, x1, x2, x3 = [bf16_to_fp32_bits(scan_tensors["X"][t * 5])[0] for t in range(4)]
  assert scan_replay.output_values[3 * 5] == 0x0000
  reassoc_a = fadd_s(x0, x3, insn_rm=FRM_RNE).bits
  reassoc_b = fadd_s(x1, x2, insn_rm=FRM_RNE).bits
  reassoc_sum = fadd_s(reassoc_a, reassoc_b, insn_rm=FRM_RNE).bits
  bf16_reassoc = w5rec.rvv_fp32.vfncvtbf16_f_f_w([reassoc_sum], frm=FRM_RNE).lanes[0]
  assert bf16_reassoc != 0x0000


# ----------------------------------------------------------------- negative scenario pins & domain
def test_tampered_pins_are_refused() -> None:
  """Tampered output bytes, flags, witness, equation, or recurrence_bounds are rejected."""
  _refuses(
    lambda d: d["expected_blob"]["scan_prefix"].__setitem__(
      "output_bf16_hex",
      ("0000" if d["expected_blob"]["scan_prefix"]["output_bf16_hex"].startswith("ffff") else "ffff")
      + d["expected_blob"]["scan_prefix"]["output_bf16_hex"][4:],
    ),
    "EXPECTED_BYTES_MISMATCH",
  )
  _refuses(
    lambda d: d["expected_blob"]["scan_prefix"].__setitem__("rvv_flags_delta", 1),
    "EXPECTED_FLAGS_MISMATCH",
  )
  _refuses(
    lambda d: d["cases"][0]["expect"]["witness"].__setitem__("vfmacc.vv", 7),
    "WITNESS_PIN_MISMATCH",
  )
  _refuses(
    lambda d: d["cases"][0].__setitem__("equation", "Y[t,i] = X[t,i]"),
    "EQUATION_MISMATCH",
  )
  _refuses(
    lambda d: d["cases"][0]["recurrence_bounds"].__setitem__("reassociation", "allowed"),
    "RECURRENCE_BOUNDS_MISMATCH",
  )


def test_out_of_domain_inputs_are_refused_even_with_regenerated_pins() -> None:
  """Out-of-domain X (on recurrence & scan) and alpha (on recurrence) are refused with
  INPUT_OUT_OF_DOMAIN even when all digests and expected blobs are freshly regenerated."""
  # 1. Out-of-domain X = +128.0 (0x4300 > +64.0) on recurrence_kv
  bad_rec_x = _plan("recurrence_kv")
  x_spec, b_spec = bad_rec_x["inputs"]
  bad_x_spec = w5rec.InputSpec(
    binding="X",
    seed=x_spec.seed,
    count=x_spec.count,
    pinned=((0, 0x4300),),
    why=((0, "out_of_domain_x"),),
  )
  with pytest.raises(w5rec.ScenarioError) as caught:
    w5rec.build_case_document({**bad_rec_x, "inputs": (bad_x_spec, b_spec)})
  assert caught.value.code == "INPUT_OUT_OF_DOMAIN"

  # 2. Out-of-domain alpha/B = +2.0 (0x4000 > +1.0) on recurrence_kv
  bad_b_spec = w5rec.InputSpec(
    binding="B",
    seed=b_spec.seed,
    count=b_spec.count,
    pinned=((0, 0x4000),),
    why=((0, "out_of_domain_alpha"),),
  )
  with pytest.raises(w5rec.ScenarioError) as caught:
    w5rec.build_case_document({**bad_rec_x, "inputs": (x_spec, bad_b_spec)})
  assert caught.value.code == "INPUT_OUT_OF_DOMAIN"

  # 3. Out-of-domain X = +512.0 (0x4400 > +256.0) on scan_prefix
  bad_scan = _plan("scan_prefix")
  (sx_spec,) = bad_scan["inputs"]
  bad_sx = w5rec.InputSpec(
    binding="X",
    seed=sx_spec.seed,
    count=sx_spec.count,
    pinned=((0, 0x4400),),
    why=((0, "out_of_domain_scan_x"),),
  )
  with pytest.raises(w5rec.ScenarioError) as caught:
    w5rec.build_case_document({**bad_scan, "inputs": (bad_sx,)})
  assert caught.value.code == "INPUT_OUT_OF_DOMAIN"


# ----------------------------------------------------------------- T-56 auditor & anti-KV-copy
def test_t56_controlled_loop_auditor_and_anti_kv_copy() -> None:
  """T-56 static auditor accepts valid bounded backward loops with vfmacc.vv, rejects illegal CFG
  or helper-in-loop or vfnmacc.vv, and rejects pure vle16/vse16 KV byte-copy across build, Loader
  and cosim grading."""
  table = json.loads(ORACLE_TABLE.read_text(encoding="utf-8"))
  layout = json.loads(LAYOUT_PATH.read_text(encoding="utf-8"))
  csrs = {x["name"]: x["address"] for x in layout["csr"]}
  rec_binding = yaml.safe_load((BINDINGS / "recurrence_kv.yaml").read_text(encoding="utf-8"))
  rec_kernel = rec_binding["manifest_kernel"]

  # 1. Valid bounded loop: 8 iterations of (vfmacc.vv + vfncvtbf16.f.f.w)
  valid_text = _pack_words(
    _enc_addi(28, 0, 8),  # li t3, 8
    _enc_vsetivli_e32m2(8),
    _enc_vfmacc_vv(4, 8, 12),
    _enc_vsetivli_e16m1(8),
    _enc_vfncvtbf16(24, 4),
    _enc_addi(28, 28, -1),  # addi t3, t3, -1
    _enc_bne(28, 0, -20),  # back to pc=4
  )
  loop_report = audit_controlled_loops(valid_text, table)
  assert loop_report["effective_forms"]["vfmacc.vv"] == 8
  assert loop_report["effective_forms"]["vfncvtbf16.f.f.w"] == 8
  verify_recurrence_fp_ops(loop_report, rec_kernel)

  # 2. Uncovered vfnmacc.vv (0xB6C41257) is refused
  with pytest.raises(InstructionCoverageError) as caught:
    coverage_report(_pack_words(0xB6C41257), table)
  assert caught.value.code == "INSTRUCTION_NOT_COVERED"

  # 3. Illegal CFGs: forward branch, zero-delta branch, non-x0 rs2, unknown counter, helper in loop
  illegal_cfgs = [
    ("forward", _pack_words(_enc_addi(28, 0, 2), _enc_bne(28, 0, 8), _enc_addi(5, 5, 1), _enc_addi(6, 6, 1)), "UNCONTROLLED_CONTROL_FLOW"),
    ("zero_delta", _pack_words(_enc_addi(28, 0, 2), _enc_bne(28, 0, 0)), "UNCONTROLLED_CONTROL_FLOW"),
    ("non_x0_rs2", _pack_words(_enc_addi(28, 0, 2), _enc_addi(28, 28, -1), _enc_bne(28, 5, -4)), "UNCONTROLLED_CONTROL_FLOW"),
    ("unknown_trip", _pack_words(_enc_addi(28, 10, 0), _enc_addi(28, 28, -1), _enc_bne(28, 0, -4)), "UNCONTROLLED_CONTROL_FLOW"),
    (
      "helper_in_loop",
      _pack_words(
        _enc_addi(28, 0, 2),
        _enc_csrrwi(csrs["nexus.phase.signal"], 0),
        _enc_addi(28, 28, -1),
        _enc_bne(28, 0, -8),
      ),
      "HELPER_IN_BRANCH",
    ),
  ]
  for label, blob, want_code in illegal_cfgs:
    with pytest.raises(InstructionCoverageError) as caught:
      audit_controlled_loops(blob, table)
    assert caught.value.code == want_code, (label, caught.value.code, str(caught.value))

  # 4. Anti-KV-copy: valid T-56 loop + valid straight-line helper sequence, ONLY vle16.v / vse16.v
  #    (zero vfmacc.vv / vfncvtbf16.f.f.w) -> passes T-56 CFG, REFUSED by verify_recurrence_fp_ops
  #    AND REFUSED by Loader's verify_rvv_coverage with RECURRENCE_FP_COUNT_MISMATCH!
  kv_copy_text = _pack_words(
    _enc_csrrwi(csrs["nexus.mfe.submit"], 0),
    _enc_csrrwi(csrs["nexus.event.wait"], 0),
    _enc_csrrwi(csrs["nexus.mfe.submit"], 1),
    _enc_csrrwi(csrs["nexus.event.wait"], 1),
    _enc_csrrwi(csrs["nexus.phase.signal"], 0),
    _enc_vsetivli_e16m1(8),
    _enc_addi(28, 0, 8),
    _enc_vle16(24, 10),
    _enc_vse16(24, 11),
    _enc_addi(28, 28, -1),
    _enc_bne(28, 0, -12),
    _enc_csrrwi(csrs["nexus.mfe.submit"], 2),
    _enc_csrrwi(csrs["nexus.event.wait"], 2),
    _enc_csrrwi(csrs["nexus.phase.signal"], 1),
    _enc_csrrwi(csrs["nexus.task.ret"], 0),
  )
  kv_loop_report = audit_controlled_loops(kv_copy_text, table)
  assert kv_loop_report["effective_forms"].get("vle16.v") == 8
  assert kv_loop_report["effective_forms"].get("vse16.v") == 8
  assert kv_loop_report["effective_forms"].get("vfmacc.vv", 0) == 0

  with pytest.raises(InstructionCoverageError) as caught:
    verify_recurrence_fp_ops(kv_loop_report, rec_kernel)
  assert caught.value.code == "RECURRENCE_FP_COUNT_MISMATCH"

  # Independent read-only Loader gate (`verify_rvv_coverage`) also refuses the KV byte-copy ELF
  kv_elf = _minimal_elf32(kv_copy_text)
  table_sha = hashlib.sha256(coverage_table_projection(table)).hexdigest()
  fake_pkg = {
    "binding_manifest": {
      "kernels": [
        {
          **rec_kernel,
          "instruction_coverage": {
            "table_sha256": table_sha,
            "instruction_count": len(kv_copy_text) // 4,
          },
        }
      ]
    }
  }
  with pytest.raises(PackageError) as loader_exc:
    verify_rvv_coverage(fake_pkg, kv_elf)
  assert loader_exc.value.code == "RECURRENCE_FP_COUNT_MISMATCH"

  # 5. Layer-2 math sanity & cosim byte grader both reject raw X byte-copy output
  rec_plan = _plan("recurrence_kv")
  rec_replay = w5rec.replay_case(rec_plan)
  rec_tensors = {spec.binding: spec.elements() for spec in rec_plan["inputs"]}
  with pytest.raises(w5rec.ScenarioError) as math_exc:
    w5rec.math_sanity_check("recurrence", "full", 8, 8, rec_tensors, rec_tensors["X"])
  assert math_exc.value.code in ("EQUATION_BOUND_EXCEEDED", "DEGENERATE_KV_COPY")
  raw_x_bytes = w5rec.bf16_bytes(rec_tensors["X"])
  errors = native_rvv.grade_output(
    rec_replay.output_bytes, raw_x_bytes, rec_replay.rvv_flags_delta, 0
  )
  assert errors, "grade_output must reject raw X copy"


# ----------------------------------------------------------------- R1: mislabeled case identity
def test_mislabeled_tail_case_duplicating_full_is_refused_before_rtl(
  tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
  """R1: keeping name='recurrence_kv_tail' while duplicating full variant/kernel/package_dir
  must be refused with BAD_CASE_IDENTITY before loading any RTL library and write zero receipts."""
  from pipeline_validator.cosim.run import EXIT_ERROR, run_cosim

  broken = copy.deepcopy(_document())
  dup_full = copy.deepcopy(broken["cases"][0])
  dup_full["name"] = "recurrence_kv_tail"
  broken["cases"][1] = dup_full
  broken["expected_blob"]["recurrence_kv_tail"] = copy.deepcopy(
    broken["expected_blob"]["recurrence_kv"]
  )

  with pytest.raises(w5rec.ScenarioError) as caught:
    w5rec.check_scenario_pins(broken)
  assert caught.value.code == "BAD_CASE_IDENTITY"
  assert "recurrence_kv_tail" in str(caught.value)

  with pytest.raises(w5rec.ScenarioError) as direct:
    w5rec.plan_from_case(dup_full)
  assert direct.value.code == "BAD_CASE_IDENTITY"

  bad_yaml = tmp_path / "mislabeled_tail.yaml"
  bad_yaml.write_text(yaml.safe_dump(broken, sort_keys=False), encoding="utf-8")
  out_dir = tmp_path / "mislabeled_out"
  rc = run_cosim(bad_yaml, "rtl", 1, CONFIG, out_dir)
  err = capsys.readouterr().err
  assert rc == EXIT_ERROR
  assert "BAD_CASE_IDENTITY" in err and "recurrence_kv_tail" in err, err
  assert "pass --library" not in err, err
  assert not (out_dir / "cs1_manifest.json").exists()
  assert not list(out_dir.rglob("run_end.json"))


# ----------------------------------------------------------------- R2 & R3: reachability, runtime, loops
def test_post_task_ret_and_pre_entry_instructions_cannot_satisfy_fp_counts() -> None:
  """R2: FP instructions placed after nexus.task.ret or before e_entry are unreachable and cannot
  pad missing recurrence FP counts in either static loop audit or read-only Loader."""
  table = json.loads(ORACLE_TABLE.read_text(encoding="utf-8"))
  layout = json.loads(LAYOUT_PATH.read_text(encoding="utf-8"))
  csrs = {x["name"]: x["address"] for x in layout["csr"]}
  rec_binding = yaml.safe_load((BINDINGS / "recurrence_kv.yaml").read_text(encoding="utf-8"))
  rec_kernel = rec_binding["manifest_kernel"]
  table_sha = hashlib.sha256(coverage_table_projection(table)).hexdigest()

  # 1. Seven reachable iterations before nexus.task.ret + 1 unreachable pair after nexus.task.ret
  post_ret_text = _pack_words(
    _enc_csrrwi(csrs["nexus.mfe.submit"], 0),
    _enc_csrrwi(csrs["nexus.event.wait"], 0),
    _enc_csrrwi(csrs["nexus.mfe.submit"], 1),
    _enc_csrrwi(csrs["nexus.event.wait"], 1),
    _enc_csrrwi(csrs["nexus.phase.signal"], 0),
    _enc_addi(28, 0, 7),
    _enc_vsetivli_e32m2(8),
    _enc_vfmacc_vv(4, 8, 12),
    _enc_vsetivli_e16m1(8),
    _enc_vfncvtbf16(24, 4),
    _enc_addi(28, 28, -1),
    _enc_bne(28, 0, -20),
    _enc_csrrwi(csrs["nexus.mfe.submit"], 2),
    _enc_csrrwi(csrs["nexus.event.wait"], 2),
    _enc_csrrwi(csrs["nexus.phase.signal"], 1),
    _enc_csrrwi(csrs["nexus.task.ret"], 0),
    # Unreachable trailing instructions after TASK_RET:
    _enc_vfmacc_vv(4, 8, 12),
    _enc_vfncvtbf16(24, 4),
  )
  # Full segment passes whitelist coverage, but reachable audit sees only 7 (not 8)
  cov = coverage_report(post_ret_text, table)
  assert cov["forms"]["vfmacc.vv"] == 2
  loop_rep = audit_controlled_loops(post_ret_text, table, entry_offset=0, require_terminal=True)
  assert loop_rep["effective_forms"]["vfmacc.vv"] == 7
  assert loop_rep["effective_forms"]["vfncvtbf16.f.f.w"] == 7
  assert loop_rep["unreachable_words"] == 2
  with pytest.raises(InstructionCoverageError) as caught:
    verify_recurrence_fp_ops(loop_rep, rec_kernel)
  assert caught.value.code == "RECURRENCE_FP_COUNT_MISMATCH"

  fake_pkg = {
    "binding_manifest": {
      "kernels": [
        {
          **rec_kernel,
          "instruction_coverage": {
            "table_sha256": table_sha,
            "instruction_count": len(post_ret_text) // 4,
          },
        }
      ]
    }
  }
  with pytest.raises(PackageError) as loader_exc:
    verify_rvv_coverage(fake_pkg, _minimal_elf32(post_ret_text, entry=0))
  assert loader_exc.value.code == "RECURRENCE_FP_COUNT_MISMATCH"

  # 2. Unreachable prefix before e_entry=8 + 7 reachable iterations before TASK_RET
  pre_entry_text = _pack_words(
    _enc_vfmacc_vv(4, 8, 12),
    _enc_vfncvtbf16(24, 4),
    _enc_csrrwi(csrs["nexus.mfe.submit"], 0),
    _enc_csrrwi(csrs["nexus.event.wait"], 0),
    _enc_csrrwi(csrs["nexus.mfe.submit"], 1),
    _enc_csrrwi(csrs["nexus.event.wait"], 1),
    _enc_csrrwi(csrs["nexus.phase.signal"], 0),
    _enc_addi(28, 0, 7),
    _enc_vsetivli_e32m2(8),
    _enc_vfmacc_vv(4, 8, 12),
    _enc_vsetivli_e16m1(8),
    _enc_vfncvtbf16(24, 4),
    _enc_addi(28, 28, -1),
    _enc_bne(28, 0, -20),
    _enc_csrrwi(csrs["nexus.mfe.submit"], 2),
    _enc_csrrwi(csrs["nexus.event.wait"], 2),
    _enc_csrrwi(csrs["nexus.phase.signal"], 1),
    _enc_csrrwi(csrs["nexus.task.ret"], 0),
  )
  pre_pkg = copy.deepcopy(fake_pkg)
  pre_pkg["binding_manifest"]["kernels"][0]["instruction_coverage"]["instruction_count"] = (
    len(pre_entry_text) // 4
  )
  # Low-level reachability slice skips pre-entry instructions (only 7 dynamic vfmacc.vv reachable)
  pre_loop_rep = audit_controlled_loops(pre_entry_text, table, entry_offset=8, require_terminal=False)
  assert pre_loop_rep["effective_forms"]["vfmacc.vv"] == 7
  # N1: Loader enforces entry == text_base consistently with Builder (refuses non-zero entry offset)
  with pytest.raises(PackageError) as pre_exc:
    verify_rvv_coverage(pre_pkg, _minimal_elf32(pre_entry_text, entry=8))
  assert pre_exc.value.code == "ENTRY_MISMATCH"

  # N1: extra helper CSR placed after nexus.task.ret is refused by Loader with HELPER_CARRIER_FORM
  extra_helper_text = post_ret_text + _pack_words(_enc_csrrwi(csrs["nexus.phase.signal"], 1))
  eh_pkg = copy.deepcopy(fake_pkg)
  eh_pkg["binding_manifest"]["kernels"][0]["instruction_coverage"]["instruction_count"] = (
    len(extra_helper_text) // 4
  )
  with pytest.raises(PackageError) as eh_exc:
    verify_rvv_coverage(eh_pkg, _minimal_elf32(extra_helper_text, entry=0))
  assert eh_exc.value.code == "HELPER_CARRIER_FORM"


def test_real_toolchain_kv_copy_and_post_ret_fp_elfs_refused_by_builder_and_loader(
  tmp_path: Path,
) -> None:
  """R2 & R6: assemble & link real .S negatives with the pinned clang/ld.bfd toolchain and verify
  BOTH builder (`rvv_kernel_build.measure`) AND read-only Loader (`verify_rvv_coverage`) reject the
  EXACT SAME linked ELF with RECURRENCE_FP_COUNT_MISMATCH."""
  toolchain = REPO / "out/coral_nexus/cache/toolchain/extracted/toolchain_coralnpu_v2/bin"
  if not (toolchain / "clang").is_file():
    pytest.skip("pinned rv32 toolchain not extracted")
  lib_dir = str(H / "scripts/lib")
  if lib_dir not in sys.path:
    sys.path.insert(0, lib_dir)
  import rvv_kernel_build as rvv

  binding = yaml.safe_load((BINDINGS / "recurrence_kv.yaml").read_text(encoding="utf-8"))
  config = yaml.safe_load(CONFIG.read_text(encoding="utf-8"))
  rec_kernel = binding["manifest_kernel"]
  table = json.loads(ORACLE_TABLE.read_text(encoding="utf-8"))
  table_sha = hashlib.sha256(coverage_table_projection(table)).hexdigest()

  kv_copy_src = """#include "cn_csrs.inc"
#include "c049_rvv.inc"
  .section .text._start,"ax",@progbits
  .option norvc
  .globl recurrence_kv
  .type recurrence_kv, @function
recurrence_kv:
  CN_MFE_SUBMIT 0
  CN_WAIT 0
  CN_MFE_SUBMIT 1
  CN_WAIT 1
  CN_SIGNAL_PHASE 0
  vsetivli zero, 8, e16, m1, ta, ma
  addi t0, a0, 0
  li t1, 2048
  add t1, a0, t1
  li t3, 8
1:
  vle16.v v24, (t0)
  vse16.v v24, (t1)
  addi t0, t0, 16
  addi t1, t1, 16
  addi t3, t3, -1
  bne t3, x0, 1b
  CN_MFE_SUBMIT 2
  CN_WAIT 2
  CN_SIGNAL_PHASE 1
  CN_TASK_RET
  .size recurrence_kv, . - recurrence_kv
  .globl _start
  .set _start, recurrence_kv
"""
  post_ret_src = """#include "cn_csrs.inc"
#include "c049_rvv.inc"
  .section .text._start,"ax",@progbits
  .option norvc
  .globl recurrence_kv
  .type recurrence_kv, @function
recurrence_kv:
  CN_MFE_SUBMIT 0
  CN_WAIT 0
  CN_MFE_SUBMIT 1
  CN_WAIT 1
  CN_SIGNAL_PHASE 0
  li t3, 7
1:
  vsetivli zero, 8, e32, m2, ta, ma
  vfmacc.vv v4, v8, v12
  vsetivli zero, 8, e16, m1, ta, ma
  vfncvtbf16.f.f.w v24, v4
  addi t3, t3, -1
  bne t3, x0, 1b
  CN_MFE_SUBMIT 2
  CN_WAIT 2
  CN_SIGNAL_PHASE 1
  CN_TASK_RET
  vfmacc.vv v4, v8, v12
  vfncvtbf16.f.f.w v24, v4
  .size recurrence_kv, . - recurrence_kv
  .globl _start
  .set _start, recurrence_kv
"""
  for tag, src_text in (("kv_copy", kv_copy_src), ("post_ret_pad", post_ret_src)):
    case_dir = tmp_path / tag
    case_dir.mkdir()
    src = case_dir / "recurrence_kv.S"
    src.write_text(src_text, encoding="utf-8")
    row = dict(rvv.row_for(binding))
    row["source_path"] = src
    control = rvv.compile_control(binding, row)
    measure_dir = case_dir / "measure_out"
    with pytest.raises(rvv.MeasureError) as build_exc:
      rvv.measure(binding, config, row, control, measure_dir)
    assert build_exc.value.code == "RECURRENCE_FP_COUNT_MISMATCH", (tag, build_exc.value)

    elf_path = measure_dir / "measure/A/recurrence_kv.elf"
    assert elf_path.is_file(), f"{tag}: expected linked ELF for Loader replay"
    elf_bytes = elf_path.read_bytes()
    from pipeline_validator.package.seal import _elf_layout

    layout_info = _elf_layout(elf_bytes)
    text_len = layout_info["text_bytes"]
    assert isinstance(text_len, int)
    fake_pkg = {
      "binding_manifest": {
        "kernels": [
          {
            **rec_kernel,
            "instruction_coverage": {
              "table_sha256": table_sha,
              "instruction_count": text_len // 4,
            },
          }
        ]
      }
    }
    with pytest.raises(PackageError) as loader_exc:
      verify_rvv_coverage(fake_pkg, elf_bytes)
    assert loader_exc.value.code == "RECURRENCE_FP_COUNT_MISMATCH", (tag, loader_exc.value)


def test_runtime_per_step_fp_audit_distinguishes_uniform_steps_from_batched_steps() -> None:
  """R2: runtime per-step audit accepts uniform per-store steps and rejects [0, 2] batching or
  trailing FP ops after the last output store even when total counts match."""
  per_step = {"vfmacc.vv": 1, "vfncvtbf16.f.f.w": 1}
  uniform = ["vfmacc.vv", "vfncvtbf16.f.f.w", "vse16.v"] * 8
  errs, audit = native_rvv.grade_recurrence_fp_steps(uniform, steps=8, fp_ops_per_step=per_step)
  assert errs == [] and audit["verified"] is True and audit["per_step_fp_ops_match"] is True
  assert audit["observed_output_steps"] == 8 and audit["trailing_fp_ops_after_last_store"] == {}

  # Step 0 skips FMA (0), step 1 executes two FMAs (2); total is still 8!
  batched = [
    "vfncvtbf16.f.f.w",
    "vse16.v",
    "vfmacc.vv",
    "vfmacc.vv",
    "vfncvtbf16.f.f.w",
    "vse16.v",
    *(["vfmacc.vv", "vfncvtbf16.f.f.w", "vse16.v"] * 6),
  ]
  b_errs, b_audit = native_rvv.grade_recurrence_fp_steps(batched, steps=8, fp_ops_per_step=per_step)
  assert b_errs and b_audit["verified"] is False and b_audit["per_step_fp_ops_match"] is False

  # Trailing FP op after last store
  trailing = [*(["vfmacc.vv", "vfncvtbf16.f.f.w", "vse16.v"] * 7), "vse16.v", "vfmacc.vv", "vfncvtbf16.f.f.w"]
  t_errs, t_audit = native_rvv.grade_recurrence_fp_steps(trailing, steps=8, fp_ops_per_step=per_step)
  assert t_errs and t_audit["verified"] is False and t_audit["trailing_fp_ops_after_last_store"]


def test_t56_loop_auditor_preserves_unmodified_constants_across_loops() -> None:
  """R3: hoisted loop counter initialized before an earlier non-clobbering loop must prove the
  same [2, 3] trip counts as local initialization, while clobbering it inside loop 1 is refused."""
  table = json.loads(ORACLE_TABLE.read_text(encoding="utf-8"))
  hoisted = _pack_words(
    _enc_addi(5, 0, 2),  # x5 = 2
    _enc_addi(6, 0, 3),  # x6 = 3 (untouched by loop 1)
    _enc_addi(5, 5, -1),  # loop 1 header (pc=0x8)
    _enc_bne(5, 0, -4),  # loop 1 backedge
    _enc_addi(6, 6, -1),  # loop 2 header (pc=0x10)
    _enc_bne(6, 0, -4),  # loop 2 backedge
  )
  local = _pack_words(
    _enc_addi(5, 0, 2),
    _enc_addi(5, 5, -1),
    _enc_bne(5, 0, -4),
    _enc_addi(6, 0, 3),
    _enc_addi(6, 6, -1),
    _enc_bne(6, 0, -4),
  )
  hoisted_rep = audit_controlled_loops(hoisted, table)
  local_rep = audit_controlled_loops(local, table)
  assert [loop["trip_count"] for loop in hoisted_rep["loops"]] == [2, 3]
  assert [loop["trip_count"] for loop in local_rep["loops"]] == [2, 3]

  # Clobbering x6 inside loop 1 must still refuse loop 2 as unknown entry constant
  clobbered = _pack_words(
    _enc_addi(5, 0, 2),
    _enc_addi(6, 0, 3),
    _enc_addi(6, 6, 1),  # loop 1 modifies x6!
    _enc_addi(5, 5, -1),
    _enc_bne(5, 0, -8),
    _enc_addi(6, 6, -1),
    _enc_bne(6, 0, -4),
  )
  with pytest.raises(InstructionCoverageError) as caught:
    audit_controlled_loops(clobbered, table)
  assert caught.value.code == "UNCONTROLLED_CONTROL_FLOW"


def test_general_oracle_accepts_alpha_zero_and_rounded_scan_while_pinning_canonical_suite() -> None:
  """R5: valid in-domain alpha=0 recurrence (Y==X) and rounded full scan (1 + 1/256 -> 1) are
  accepted by math_sanity_check and check_scenario_pins, while canonical scan_prefix remains exact."""
  # 1. alpha = 0 recurrence -> exact equation yields Y == X
  zeros = (0x0000,) * 64
  x_vals = tuple(0x3F80 if i % 2 == 0 else 0xC000 for i in range(64))
  xp, xw = w5rec._pin_all(x_vals, "alpha_zero_x")
  bp, bw = w5rec._pin_all(zeros, "alpha_zero_b")
  plan_az = {
    "name": "recurrence_kv",
    "family": "recurrence",
    "variant": "full",
    "kernel": "K-RVV-RECURRENCE",
    "steps": 8,
    "n": 8,
    "inputs": (w5rec.InputSpec("X", 0x5101, 64, xp, xw), w5rec.InputSpec("B", 0x5102, 64, bp, bw)),
  }
  rep_az = w5rec.replay_case(plan_az)
  assert rep_az.output_values == x_vals
  worst_az = w5rec.math_sanity_check("recurrence", "full", 8, 8, {"X": x_vals, "B": zeros}, rep_az.output_values)
  assert worst_az == Fraction(0)
  doc_az = copy.deepcopy(_document())
  case_az, exp_az = w5rec.build_case_document(plan_az)
  doc_az["cases"][0] = case_az
  doc_az["expected_blob"]["recurrence_kv"] = exp_az
  w5rec.check_scenario_pins(doc_az)

  # 2. Full scan with X[0,0] = 1.0 (0x3f80), X[1,0] = 1/256 (0x3b80) -> exact 257/256 rounds to 1.0
  sx = [0x0000] * 128
  sx[0] = 0x3F80
  sx[8] = 0x3B80
  sxp, sxw = w5rec._pin_all(sx, "rounded_full_scan")
  plan_rs = {
    "name": "scan_prefix",
    "family": "scan",
    "variant": "full",
    "kernel": "K-RVV-SCAN",
    "steps": 16,
    "n": 8,
    "inputs": (w5rec.InputSpec("X", 0x5120, 128, sxp, sxw),),
  }
  rep_rs = w5rec.replay_case(plan_rs)
  assert rep_rs.output_values[8] == 0x3F80
  worst_rs = w5rec.math_sanity_check("scan", "full", 16, 8, {"X": tuple(sx)}, rep_rs.output_values)
  assert worst_rs == Fraction(1, 256)
  doc_rs = copy.deepcopy(_document())
  case_rs, exp_rs = w5rec.build_case_document(plan_rs)
  doc_rs["cases"][2] = case_rs
  doc_rs["expected_blob"]["scan_prefix"] = exp_rs
  w5rec.check_scenario_pins(doc_rs)

  # 3. Canonical scan_prefix vector still enforces exact zero error
  canon_plan = _plan("scan_prefix")
  canon_tensors = {spec.binding: spec.elements() for spec in canon_plan["inputs"]}
  with pytest.raises(w5rec.ScenarioError) as canon_exc:
    w5rec.check_canonical_vector_properties(canon_plan, canon_tensors, canon_tensors["X"], Fraction(1, 256))
  assert canon_exc.value.code == "EXACT_SCAN_MISMATCH"


# ----------------------------------------------------------------- R4: cross-family wrapper refusal
def test_wrapper_refuses_cross_family_oracle_scenario(
  tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
  """R4: cross-family wrappers fail with explicit actual/expected schema mismatch (never missing
  library), while a rightly-paired wrapper control passes schema & oracle validation and only then
  stops at `pass --library`."""
  from pipeline_validator.cosim.run import EXIT_ERROR, run_cosim

  pairs = [
    (
      "cn_recurrence_onetile/v1",
      "hardware/coral_nexus/verification/scenarios/w5_rvv_smoke.yaml",
      "cn_w5_rvv_kernel_smoke/v1",
      "cn_w5_recurrence_kernel_smoke/v1",
      ["pow"],
    ),
    (
      "cn_recurrence_onetile/v1",
      "hardware/coral_nexus/verification/scenarios/w5_softmax_smoke.yaml",
      "cn_w5_softmax_kernel_smoke/v1",
      "cn_w5_recurrence_kernel_smoke/v1",
      ["softmax"],
    ),
    (
      "cn_softmax_onetile/v1",
      "hardware/coral_nexus/verification/scenarios/w5_recurrence_smoke.yaml",
      "cn_w5_recurrence_kernel_smoke/v1",
      "cn_w5_softmax_kernel_smoke/v1",
      ["recurrence_kv"],
    ),
    (
      "cn_rvv_onetile/v1",
      "hardware/coral_nexus/verification/scenarios/w5_recurrence_smoke.yaml",
      "cn_w5_recurrence_kernel_smoke/v1",
      "cn_w5_rvv_kernel_smoke/v1",
      ["scan_prefix"],
    ),
  ]
  for idx, (wrapper_schema, oracle_rel, got_schema, want_schema, cases) in enumerate(pairs):
    wrapper = tmp_path / f"wrong_{idx}.yaml"
    wrapper.write_text(
      yaml.safe_dump(
        {
          "schema": wrapper_schema,
          "oracle_scenario": oracle_rel,
          "package_root": "out/coral_nexus/C051/packages",
          "cases": cases,
          "max_cycles": 10000,
        },
        sort_keys=False,
      ),
      encoding="utf-8",
    )
    out_dir = tmp_path / f"out_{idx}"
    assert run_cosim(wrapper, "rtl", 1, CONFIG, out_dir) == EXIT_ERROR
    err = capsys.readouterr().err
    assert "oracle scenario schema" in err and got_schema in err and want_schema in err, err
    assert wrapper_schema in err and "pass --library" not in err, err
    assert not (out_dir / "cs1_manifest.json").exists()

  # Control: rightly-paired wrapper clears schema & oracle validation and reaches missing-library check
  valid_wrapper = tmp_path / "valid_wrapper.yaml"
  valid_wrapper.write_text(
    yaml.safe_dump(
      {
        "schema": "cn_recurrence_onetile/v1",
        "oracle_scenario": "hardware/coral_nexus/verification/scenarios/w5_recurrence_smoke.yaml",
        "package_root": "out/coral_nexus/C051/packages",
        "cases": ["recurrence_kv"],
        "max_cycles": 10000,
      },
      sort_keys=False,
    ),
    encoding="utf-8",
  )
  ctrl_dir = tmp_path / "out_valid"
  assert run_cosim(valid_wrapper, "rtl", 1, CONFIG, ctrl_dir) == EXIT_ERROR
  ctrl_err = capsys.readouterr().err
  assert "pass --library with the native C2 oneTile build" in ctrl_err, ctrl_err
  assert "oracle scenario schema" not in ctrl_err and "BAD_CASE_IDENTITY" not in ctrl_err, ctrl_err
  assert not (ctrl_dir / "cs1_manifest.json").exists()


# ----------------------------------------------------------------- build-time negative refusals
@pytest.mark.parametrize(
  ("stem", "mutate", "needle"),
  [
    ("recurrence_kv", lambda mk: mk.pop("equation"), "equation"),
    ("recurrence_kv", lambda mk: mk.pop("recurrence_bounds"), "recurrence_bounds"),
    ("recurrence_kv", lambda mk: mk["recurrence_bounds"].pop("initial_state"), "initial_state"),
    ("recurrence_kv", lambda mk: mk["recurrence_bounds"].pop("fp_ops_per_step"), "fp_ops_per_step"),
    (
      "recurrence_kv",
      lambda mk: mk["recurrence_bounds"]["fp_ops_per_step"].__setitem__("vfmacc.vv", 0),
      "recurrence_bounds_mismatch",
    ),
    (
      "recurrence_kv",
      lambda mk: (
        mk["ins"][0].__setitem__("shape", [9, 8]),
        mk["ins"][1].__setitem__("shape", [9, 8]),
        mk["outs"][0].__setitem__("shape", [9, 8]),
        mk["launch_descriptors"][0].__setitem__("bytes", 144),
        mk["launch_descriptors"][1].__setitem__("bytes", 144),
        mk["launch_descriptors"][2].__setitem__("bytes", 144),
      ),
      "recurrence_bounds_mismatch",
    ),
    (
      "scan_prefix",
      lambda mk: (
        mk["ins"][0].__setitem__("shape", [17, 8]),
        mk["outs"][0].__setitem__("shape", [17, 8]),
        mk["launch_descriptors"][0].__setitem__("bytes", 272),
        mk["launch_descriptors"][1].__setitem__("bytes", 272),
      ),
      "recurrence_bounds_mismatch",
    ),
    (
      "scan_prefix",
      lambda mk: (
        mk["ins"][0].__setitem__("shape", [16, 9]),
        mk["outs"][0].__setitem__("shape", [16, 9]),
        mk["launch_descriptors"][0].__setitem__("bytes", 288),
        mk["launch_descriptors"][1].__setitem__("bytes", 288),
      ),
      "recurrence_bounds_mismatch",
    ),
  ],
)
def test_build_refuses_missing_or_out_of_bound_fields(
  stem: str, mutate: Any, needle: str, tmp_path: Path
) -> None:
  binding = yaml.safe_load((BINDINGS / f"{stem}.yaml").read_text(encoding="utf-8"))
  mutate(binding["manifest_kernel"])
  mutant = tmp_path / f"{stem}.yaml"
  mutant.write_text(yaml.safe_dump(binding, sort_keys=False), encoding="utf-8")
  out = tmp_path / "refused"
  built = _cn_package(mutant, out)
  assert built.returncode == 1 and needle in built.stderr.lower(), built.stderr
  assert not list(out.rglob("package.json")) and not (out / "release.yaml").exists()
