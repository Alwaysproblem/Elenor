"""Main scalar/CSR oracle coordinator, capability generator, and `check()` entry (C021 / W7-02).

Responsibilities:
1. Build and execute the hand-computable scalar selftest ELF (`selftest/scalar_core_selftest.S`)
   and Nexus-private CSR probe ELF (`selftest/nexus_private_probe.S`) against the pinned Spike
   library (`spike_ref_driver.py`) and cross-check FP32/CSR bit patterns against `bitwise_scalar.py`.
2. Emit deterministic, hash-stable `oracle_capability.json` and `coverage_matrix.json`:
   - Every covered scalar/FP32/Zbb/CSR/trap/helper class carries actual executed output bit patterns
     (`evidence_bits`), never just a vector count or file-non-empty check.
   - Raw upstream Spike capability for Nexus-private CSRs is recorded honestly as `NONE`, with the
     explicit `nexus_extend.py` adapter status recorded alongside.
   - BF16/ROD/VME matrix classes are recorded as `oracle_kind: "NONE"` with
     `status: "BLOCKED(归 C047)"`, `g2_blocking: false`.
   - Any G2 mandatory class whose `oracle_kind == "NONE"` (and is not owned by C047/G3+) produces
     `BLOCKED(oracle 证据不足)` with `g2_blocking: true`.
3. Expose `check(t_id, run_dir, ...)` returning a `cn_verdict/1`-shaped verdict for C4 / C041:
   - Compares retire streams by `(ctx_slot, ctx_generation, owner_op_seq)` (`oracle_requirements.yaml`),
     never by PC alone.
   - Checks bitwise equality of register writebacks, `flags_delta`, traps, and final memory bytes,
     pinpointing exact bit diffs (`xor_mask`, `first_diff_bit`) on any mismatch.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path
from typing import Any

import bitwise_bf16_f32 as bf16
import bitwise_rvv_fp32 as rvv_fp32
import bitwise_scalar as bs
import bitwise_vle as vle
import bitwise_vme_matmul as vme_mm
import nexus_extend as ne
import region_state as reg_fsm
import spike_ref_driver as srd
import yaml

HERE = Path(__file__).resolve().parent
H = HERE.parents[1]
REPO = H.parents[1]

SELFTEST_DIR = HERE / "selftest"
VECTORS_PATH = SELFTEST_DIR / "scalar_vectors.json"
VME_RVV_VECTORS_PATH = SELFTEST_DIR / "vme_rvv_vectors.json"
DEVIATIONS_PATH = HERE / "known_oracle_deviation.md"
CAPABILITY_PATH = HERE / "oracle_capability.json"
COVERAGE_PATH = HERE / "coverage_matrix.json"
TMATRIX_PATH = H / "verification/matrix/t_matrix.yaml"
ORACLE_REQ_PATH = H / "rtl/scalar/doc/oracle_requirements.yaml"
TOOLCHAIN_BIN = REPO / "out/coral_nexus/cache/toolchain/extracted/toolchain_coralnpu_v2/bin"
MARCH = "rv32imf_zve32f_zicsr_zifencei_zbb_zfbfmin_zvfbfmin_zvfbfwma"

# Classes owned by C047 (CN-G3 BF16/ROD/VME bitwise oracle) -- explicitly BLOCKED(归 C047) in C021.
G3_C047_CLASSES: tuple[dict[str, str], ...] = (
  {
    "class_id": "vme.bf16_mul_rod_jam",
    "category": "bf16_vme",
    "rule_refs": "MUL-01,JAM-01,OVF-MUL-01",
    "owner": "C047",
    "known_deviation": "NONE",
    "reason": "BF16 batched multiply tree (26-bit aligned grid + jam + widening Inf) belongs to C047",
  },
  {
    "class_id": "vme.fp32_acc_rod_max_norm",
    "category": "bf16_vme",
    "rule_refs": "ACC-01,OVF-ACC-01",
    "owner": "C047",
    "known_deviation": "KD-01",
    "reason": (
      "Accumulate-stage ROD overflow saturates to max-normal (0x7f7fffff); raw Spike yields Inf (KD-01)"
    ),
  },
  {
    "class_id": "vme.lane_mask_before_special",
    "category": "bf16_vme",
    "rule_refs": "MSK-01,SPC-01",
    "owner": "C047",
    "known_deviation": "KD-02",
    "reason": (
      "Raw Spike vtfmm lacks lane-mask input; inactive lanes must mask before NaN/Inf classification"
    ),
  },
  {
    "class_id": "vme.tk_grouping_and_cancellation",
    "category": "bf16_vme",
    "rule_refs": "TKG-01,CAN-01,SUB-01,FLG-01",
    "owner": "C047",
    "known_deviation": "NONE",
    "reason": (
      "TK1/TK2 grouping, tree +0 cancellation, subnormal grid, and OF/NV-only exposure belong to C047"
    ),
  },
  {
    "class_id": "rvv.bf16_narrow_rne_and_widen_fma",
    "category": "bf16_rvv",
    "rule_refs": "NAR-01,FRM-01",
    "owner": "C047",
    "known_deviation": "NONE",
    "reason": "vfncvtbf16.f.f.w RNE narrowing and vfwmaccbf16 vector bitwise oracle belong to C047",
  },
  {
    "class_id": "vme.matrix_tile_state_ops",
    "category": "bf16_vme",
    "rule_refs": "vtle,vtse,vtzero,vtmv,msetmtype,msettk,TIL-01",
    "owner": "C047",
    "known_deviation": "NONE",
    "reason": "Matrix tile layout / state instructions and tail Tm/Tn (C047)",
  },
  {
    "class_id": "rvv.fp32_vector_ieee_and_flags",
    "category": "fp32_rvv",
    "rule_refs": "vfadd,vfsub,vfmul,vfdiv,vfmacc,vfmin,vfmax,FRM-01",
    "owner": "C047",
    "known_deviation": "NONE",
    "reason": "RVV FP32 vector arithmetic with full IEEE flags (C047)",
  },
  {
    "class_id": "rvv.unit_stride_memory",
    "category": "rvv_memory",
    "rule_refs": "vle16.v,vle32.v,vse16.v,masked-vse16.v",
    "owner": "C049",
    "known_deviation": "NONE",
    "reason": "Pinned Spike unit-stride transfers vs bitwise_vle, including masked-off sentinel bytes",
  },
  {
    "class_id": "rvv.vsetivli_config",
    "category": "rvv_config",
    "rule_refs": "vsetivli-vl-vtype",
    "owner": "C049",
    "known_deviation": "NONE",
    "reason": "Pinned Spike VL and VTYPE readback for e16/m1, e32/m1, e32/m2",
  },
  {
    "class_id": "vme.region_decl_fsm",
    "category": "nexus_region",
    "rule_refs": "E1,E2,state_free<=region_done<=wake,F1..F8",
    "owner": "C047",
    "known_deviation": "KD-04",
    "reason": "Independent region lease, chain declaration, and per-kernel mode FSM (C047)",
  },
  {
    "class_id": "rvv.bf16_integer_widen",
    "category": "rvv_integer",
    "rule_refs": "vle16.v-e16m1,vzext.vf2-e32m2,vsll.vi-16",
    "owner": "T038",
    "known_deviation": "NONE",
    "reason": "Exact BF16 bit placement with no FP conversion or flags; checked against pinned Spike",
  },
)

# Forbidden tolerance/relaxation keys that MUST NEVER alter DUT normative grading (C047 KD-01).
FORBIDDEN_RELAXATION_KEYS = frozenset(
  {
    "known_deviation_mode",
    "allow_kd01_relaxation",
    "kd01_relax",
    "ulp_tolerance",
    "tolerance_ulp",
    "accept_raw_spike_kd01",
  }
)


class OracleError(Exception):
  def __init__(self, code: str, detail: str = "") -> None:
    super().__init__(f"{code}: {detail}" if detail else code)
    self.code = code
    self.detail = detail


def canonical_json(doc: Any) -> str:
  return json.dumps(doc, indent=2, sort_keys=True) + "\n"


def sha256_bytes(data: bytes) -> str:
  return hashlib.sha256(data).hexdigest()


def first_diff_bit(actual: int, expected: int, width: int = 32) -> dict[str, Any]:
  mask = (1 << width) - 1
  xor = (actual ^ expected) & mask
  if xor == 0:
    return {"xor_mask": "0x0", "diff_bits": [], "lsb_diff_bit": None}
  diff_bits = [b for b in range(width) if (xor >> b) & 1]
  return {"xor_mask": f"0x{xor:0{(width + 3) // 4}x}", "diff_bits": diff_bits, "lsb_diff_bit": diff_bits[0]}


def build_asm_elf(asm_path: Path, ld_path: Path, out_elf: Path) -> Path:
  """Compile and link a freestanding RV32 selftest `.S` with the pinned C004 toolchain."""
  if not TOOLCHAIN_BIN.is_dir():
    raise OracleError("MISSING_TOOLCHAIN", str(TOOLCHAIN_BIN))
  out_elf.parent.mkdir(parents=True, exist_ok=True)
  obj_path = out_elf.with_suffix(".o")
  cc_cmd = [
    str(TOOLCHAIN_BIN / "clang"),
    "--target=riscv32-unknown-elf",
    f"-march={MARCH}",
    "-mabi=ilp32",
    "-mcmodel=medany",
    "-ffreestanding",
    "-fno-builtin",
    "-c",
    str(asm_path),
    "-o",
    str(obj_path),
  ]
  proc = subprocess.run(cc_cmd, capture_output=True, text=True, check=False)
  if proc.returncode != 0:
    raise OracleError("ASM_COMPILE_FAILED", proc.stderr.strip())
  ld_cmd = [
    str(TOOLCHAIN_BIN / "riscv64-unknown-elf-ld.bfd"),
    "-m",
    "elf32lriscv",
    "-T",
    str(ld_path),
    "-o",
    str(out_elf),
    str(obj_path),
  ]
  proc2 = subprocess.run(ld_cmd, capture_output=True, text=True, check=False)
  if proc2.returncode != 0:
    raise OracleError("ELF_LINK_FAILED", proc2.stderr.strip())
  return out_elf


def _eval_bitwise_vector(vec: dict[str, Any]) -> bs.Fp32Result:
  op = str(vec["op"])
  rm = int(vec["rm"])
  a = int(str(vec["a"]), 16)
  if op == "fadd_s":
    return bs.fadd_s(a, int(str(vec["b"]), 16), insn_rm=rm, csr_frm=rm)
  if op == "fsub_s":
    return bs.fsub_s(a, int(str(vec["b"]), 16), insn_rm=rm, csr_frm=rm)
  if op == "fmul_s":
    return bs.fmul_s(a, int(str(vec["b"]), 16), insn_rm=rm, csr_frm=rm)
  if op == "fdiv_s":
    return bs.fdiv_s(a, int(str(vec["b"]), 16), insn_rm=rm, csr_frm=rm)
  if op == "fmadd_s":
    return bs.fmadd_s(a, int(str(vec["b"]), 16), int(str(vec["c"]), 16), insn_rm=rm, csr_frm=rm)
  if op == "fcvt_w_s":
    return bs.fcvt_w_s(a, signed_out=True, insn_rm=rm, csr_frm=rm)
  raise OracleError("UNKNOWN_VECTOR_OP", op)


def run_scalar_selftest(work_dir: Path | None = None) -> dict[str, Any]:
  """Build & execute selftest ELFs, verify every bit pattern, and return structured evidence."""
  sealed_hashes = ne.verify_sealed_inputs()
  vectors_doc = json.loads(VECTORS_PATH.read_text())
  stage = work_dir or (REPO / "out/coral_nexus/C021/selftest_build")
  stage.mkdir(parents=True, exist_ok=True)

  ld_path = SELFTEST_DIR / "scalar_selftest.ld"
  scalar_elf = build_asm_elf(
    SELFTEST_DIR / "scalar_core_selftest.S", ld_path, stage / "scalar_core_selftest.elf"
  )
  nexus_elf = build_asm_elf(
    SELFTEST_DIR / "nexus_private_probe.S", ld_path, stage / "nexus_private_probe.elf"
  )

  out_base = int(str(vectors_doc["scalar_elf"]["output_base"]), 16)
  word_specs = list(vectors_doc["scalar_elf"]["output_words_u32"])
  byte_len = 4 * len(word_specs)

  scalar_trace = srd.run_trace_request(
    srd.TraceRequest(
      elf_path=str(scalar_elf),
      ctx_slot=0,
      ctx_generation=1,
      read_memory_ranges=[{"address": out_base, "length": byte_len}],
    )
  )
  if not scalar_trace["halted"]:
    raise OracleError("SELFTEST_NOT_HALTED", f"steps={scalar_trace['steps_executed']}")

  raw_hex = scalar_trace["memory_bytes"][f"0x{out_base:08x}:{byte_len}"]
  raw_bytes = bytes.fromhex(raw_hex)
  actual_words = [int.from_bytes(raw_bytes[4 * i : 4 * (i + 1)], "little") for i in range(len(word_specs))]

  mismatches: list[dict[str, Any]] = []
  elf_word_evidence: dict[str, dict[str, Any]] = {}
  for spec, actual_u32 in zip(word_specs, actual_words):
    expected_u32 = int(str(spec["expected_u32"]), 16)
    diff = first_diff_bit(actual_u32, expected_u32, 32)
    entry = {
      "index": int(spec["index"]),
      "insn_family": str(spec["insn_family"]),
      "expected_u32": f"0x{expected_u32:08x}",
      "actual_u32": f"0x{actual_u32:08x}",
      "match": actual_u32 == expected_u32,
      "bit_diff": diff,
    }
    elf_word_evidence[str(spec["class_id"])] = entry
    if actual_u32 != expected_u32:
      mismatches.append({"class_id": spec["class_id"], **entry})

  # Verify per-instruction retire records carry C010 required fields and isolate flags_delta.
  req_fields = yaml.safe_load(ORACLE_REQ_PATH.read_text())["retire_fields_compared"]["fields"]
  for rec in scalar_trace["retire_stream"]:
    missing = [f for f in req_fields if f not in rec]
    if missing:
      raise OracleError("RETIRE_SCHEMA_MISSING", f"missing={missing}")

  nonzero_flag_deltas = [
    {"pc": f"0x{r['pc_rdata']:08x}", "insn": f"0x{r['insn']:08x}", "flags_delta": r["flags_delta"]}
    for r in scalar_trace["retire_stream"]
    if r["flags_delta"] != 0
  ]
  trapped_records = [
    {"pc": f"0x{r['pc_rdata']:08x}", "insn": f"0x{r['insn']:08x}", "mcause": r["mcause"]}
    for r in scalar_trace["retire_stream"]
    if r["trap"] == 1
  ]
  if not nonzero_flag_deltas or not trapped_records:
    raise OracleError("SELFTEST_TRACE_INCOMPLETE", "expected non-zero flags_delta and trap records")

  # Evaluate independent bitwise FP32 vectors.
  fp32_evidence: list[dict[str, Any]] = []
  for vec in vectors_doc["fp32_bitwise_vectors"]:
    res = _eval_bitwise_vector(vec)
    exp_bits = int(str(vec["expected_bits"]), 16)
    exp_flags = int(vec["expected_fflags"])
    bdiff = first_diff_bit(res.bits, exp_bits, 32)
    fdiff = first_diff_bit(res.fflags_delta, exp_flags, 5)
    ok = (res.bits == exp_bits) and (res.fflags_delta == exp_flags)
    rec = {
      "id": str(vec["id"]),
      "op": str(vec["op"]),
      "rm": int(vec["rm"]),
      "expected_bits": f"0x{exp_bits:08x}",
      "actual_bits": f"0x{res.bits:08x}",
      "expected_fflags": f"0x{exp_flags:02x}",
      "actual_fflags": f"0x{res.fflags_delta:02x}",
      "flags_delta_6b": f"0x{res.flags_delta:02x}",
      "match": ok,
      "bits_diff": bdiff,
      "fflags_diff": fdiff,
    }
    fp32_evidence.append(rec)
    if not ok:
      mismatches.append(rec)

  # Probe Nexus-private CSRs BOTH ways: raw upstream Spike MUST trap (oracle_kind NONE on upstream),
  # and nexus_extend MUST execute cleanly and match expected CSR read/write values.
  raw_nexus = srd.run_trace_request(
    srd.TraceRequest(
      elf_path=str(nexus_elf),
      enable_nexus_extend=False,
      read_memory_ranges=[{"address": out_base, "length": 16}],
    )
  )
  raw_nexus_mem = bytes.fromhex(raw_nexus["memory_bytes"][f"0x{out_base:08x}:16"])
  raw_mcause = int.from_bytes(raw_nexus_mem[12:16], "little")
  if raw_mcause != 2:
    raise OracleError("NEXUS_RAW_PROBE_UNEXPECTED", f"expected mcause=2, got {raw_mcause}")

  ext_nexus = srd.run_trace_request(
    srd.TraceRequest(
      elf_path=str(nexus_elf),
      enable_nexus_extend=True,
      read_memory_ranges=[{"address": out_base, "length": 16}],
    )
  )
  ext_mem = bytes.fromhex(ext_nexus["memory_bytes"][f"0x{out_base:08x}:16"])
  ext_words = [int.from_bytes(ext_mem[4 * i : 4 * (i + 1)], "little") for i in range(4)]
  expected_ext = [0x00000000, 0x13572468, 0x13572479, 0x00000000]
  for idx, (act, exp) in enumerate(zip(ext_words, expected_ext)):
    if act != exp:
      mismatches.append(
        {
          "class_id": f"nexus_extend.word_{idx}",
          "actual": f"0x{act:08x}",
          "expected": f"0x{exp:08x}",
          "bit_diff": first_diff_bit(act, exp, 32),
        }
      )

  # C038 scalar helper probe: only once the sealed ABI + the four CSR names exist in the layout.
  scalar_probe = _run_scalar_helper_probe(stage)

  # C047 VME/RVV/VLE/region pure-integer selftest + real pinned Spike cross-check + live KD-01.
  vme_rvv_evidence = run_vme_rvv_selftest(work_dir=stage)

  if mismatches:
    raise OracleError("SELFTEST_BIT_MISMATCH", json.dumps(mismatches[0], sort_keys=True))

  return {
    "sealed_hashes": sealed_hashes,
    "spike_seed_sha256": scalar_trace["build_meta"]["seed_sha256"],
    "riscv_isa_sim_commit": scalar_trace["build_meta"]["riscv_isa_sim_commit"],
    "elf_word_evidence": elf_word_evidence,
    "fp32_evidence": fp32_evidence,
    "nonzero_flag_deltas": nonzero_flag_deltas,
    "trapped_records": trapped_records,
    "nexus_probe": {
      "raw_upstream_mcause": raw_mcause,
      "extended_words_hex": [f"0x{w:08x}" for w in ext_words],
    },
    "scalar_probe": scalar_probe,
    "vme_rvv_evidence": vme_rvv_evidence,
    "retire_count": len(scalar_trace["retire_stream"]),
  }


def _integer_widen_signature(stage: Path) -> list[str]:
  import rvv_widen

  elf = build_asm_elf(
    SELFTEST_DIR / "rvv_integer_widen.S",
    SELFTEST_DIR / "scalar_selftest.ld",
    stage / "rvv_integer_widen.elf",
  )
  trace = srd.run_trace_request(
    srd.TraceRequest(
      elf_path=str(elf), read_memory_ranges=[{"address": 0x10100, "length": 112}], max_steps=100
    )
  )
  halves = (0, 0x8000, 1, 0x3F80, 0x7F81, 0xFFD2, 0x7F80, 0xFF80)
  words = tuple(map(rvv_widen.expand, halves))
  # Read back both intermediate vectors, three untouched tail sentinels, VL,
  # VTYPE and the sticky NX seed before and after the shortened operation.
  expected = (*halves, *words, *words[:5], *([0xFFFFFFFF] * 3), 1, 5, 0xD1, 1)
  observed = bytes.fromhex(trace["memory_bytes"]["0x00010100:112"])
  if not trace["halted"] or observed != b"".join(word.to_bytes(4, "little") for word in expected):
    raise OracleError("RVV_INTEGER_WIDEN_KAT", observed.hex())
  return [f"0x{word:08x}" for word in words]


def run_vme_rvv_selftest(work_dir: Path | None = None) -> dict[str, Any]:
  """Execute C047 pure-integer VME/RVV/VLE/region selftests and real pinned Spike cross-check."""
  import tempfile

  _ = ne.verify_sealed_inputs()
  vdoc = json.loads(VME_RVV_VECTORS_PATH.read_text())

  class_bits: dict[str, list[str]] = {g["class_id"]: [] for g in G3_C047_CLASSES}
  rule_counts: dict[str, int] = {}
  kd01_diag_rows: list[dict[str, Any]] = []

  for vec in vdoc["vme_cell_vectors"]:
    res = vme_mm.vtfmm_cell(
      int(vec["old_fp32"], 16),
      [(int(a, 16), int(b, 16)) for a, b in vec["pairs_bf16"]],
      tk=int(vec["tk"]),
      lane_mask=vec.get("lane_mask"),
    )
    exp_bits = int(vec["expected_fp32"], 16)
    exp_ff = int(vec["expected_fflags"])
    if res.bits != exp_bits or res.fflags_delta != exp_ff:
      raise OracleError(
        "C047_VME_SELFTEST_MISMATCH",
        f"{vec['id']}: got (0x{res.bits:08x}, 0x{res.fflags_delta:02x}) != "
        f"(0x{exp_bits:08x}, 0x{exp_ff:02x})",
      )
    cid = str(vec["class_id"])
    class_bits[cid].append(f"0x{res.bits:08x}")
    for r in vec["rules"]:
      rule_counts[str(r)] = rule_counts.get(str(r), 0) + 1
    if res.kd01_triggered:
      kd01_diag_rows.append(
        {
          "id": vec["id"],
          "normative_fp32": f"0x{res.bits:08x}",
          "kd01_raw_ref_fp32": f"0x{res.kd01_raw_ref_bits:08x}",
          "fflags_of_nv": f"0x{res.fflags_delta:02x}",
        }
      )

  for nvec in vdoc["narrow_vectors"]:
    nres = bf16.narrow_fp32_to_bf16(int(nvec["fp32"], 16), frm=int(nvec["frm"]))
    exp_b = int(nvec["expected_bf16"], 16)
    exp_f = int(nvec["expected_fflags"])
    if nres.bits != exp_b or nres.fflags_delta != exp_f:
      raise OracleError("C047_NARROW_SELFTEST_MISMATCH", str(nvec["id"]))
    class_bits["rvv.bf16_narrow_rne_and_widen_fma"].append(f"0x{(nres.fflags_delta << 16) | nres.bits:08x}")
    rule_counts["NAR-01"] = rule_counts.get("NAR-01", 0) + 1

  # Verify FRM-01 rejection on frm in {5, 6, 7}
  for bad_frm in (5, 6, 7):
    try:
      bf16.validate_profile_frm(bad_frm)
      raise OracleError("C047_FRM_NOT_REJECTED", f"frm={bad_frm}")
    except bf16.BitwiseBf16Error:
      rule_counts["FRM-01"] = rule_counts.get("FRM-01", 0) + 1

  # Verify RVV FP32 vector arithmetic + widening FMA
  wma = rvv_fp32.vfwmaccbf16_vv([0x3F800000, 0x3F800000], [0x4000, 0x3980], [0x4040, 0x3980])
  if wma.lanes != (0x40E00000, 0x3F800000) or wma.fflags_delta != bs.FLAG_NX:
    raise OracleError("C047_VFWMACCBF16_MISMATCH", repr(wma))
  class_bits["rvv.bf16_narrow_rne_and_widen_fma"].extend(f"0x{w:08x}" for w in wma.lanes)

  vadd = rvv_fp32.vfadd_vv([0x3F800000, 0x40000000], [0x33800000, 0x40400000])
  vdiv = rvv_fp32.vfdiv_vv([0x3F800000], [0x00000000])
  if (
    vadd.lanes != (0x3F800000, 0x40A00000) or vdiv.lanes != (0x7F800000,) or vdiv.fflags_delta != bs.FLAG_DZ
  ):
    raise OracleError("C047_RVV_FP32_MISMATCH", f"vadd={vadd} vdiv={vdiv}")
  class_bits["rvv.fp32_vector_ieee_and_flags"].extend(
    [f"0x{vadd.lanes[0]:08x}", f"0x{vadd.lanes[1]:08x}", f"0x{vdiv.lanes[0]:08x}"]
  )
  rule_counts["RVV-FP32"] = 3

  # Verify matrix tile state ops + TIL-01 9x11 tail preservation
  cfg_ref = vle.msetmtype(vle.encode_mtype(16, 2, vle.MTWIDEN_BF16))
  cfg_tail = vle.msettm(vle.msettn(cfg_ref, 11), 9)
  sentinel = 0x3FC00000
  init_tile = tuple(tuple(sentinel for _ in range(16)) for _ in range(16))
  a_rows = [[0x3F80, 0x4000] for _ in range(16)]
  b_cols = [[0x4000, 0x3F80] for _ in range(16)]
  tres = vme_mm.vtfmm_tile(init_tile, a_rows, b_cols, tm=cfg_tail.tm, tn=cfg_tail.tn, tk=cfg_tail.tk)
  # Inside 9x11: 1.5 + (1*2 + 2*1) = 5.5 (0x40b00000); outside: sentinel 0x3fc00000 preserved
  if tres.tile[0][0] != 0x40B00000 or tres.tile[8][10] != 0x40B00000 or tres.tile[9][10] != sentinel:
    raise OracleError("C047_TAIL_TILE_MISMATCH", f"0,0={tres.tile[0][0]:#x} 9,10={tres.tile[9][10]:#x}")
  row0 = vle.vtmv_v_t(tres.tile, 0, tn=16)
  mem = bytearray(1024)
  vle.vtse32(mem, 0, 64, tres.tile, tm=16, tn=16)
  reloaded = vle.vtle32(mem, 0, 64, tm=16, tn=16)
  if reloaded != tres.tile:
    raise OracleError("C047_VTSE_VTLE_MISMATCH", "roundtrip mismatch")
  class_bits["vme.matrix_tile_state_ops"].extend(
    [f"0x{cfg_tail.mtype:08x}", f"0x{row0[0]:08x}", f"0x{row0[11]:08x}"]
  )
  rule_counts["TIL-01"] = rule_counts.get("TIL-01", 0) + 1

  # Verify independent region/chain/mode FSM (positive + F1..F8 negatives)
  pos_seq = ne.verify_region_sequence(
    [
      {"op": "mode", "ctx": 0, "target_mode": "FP32-MAC"},
      {"op": "csrw_decl", "ctx": 0, "kind": "REGION_START"},
      {"op": "e1_request", "ctx": 0},
      {"op": "e2_consume", "ctx": 0, "op_class": "vtzero"},
      {"op": "tile_op", "ctx": 0, "op_name": "vtzero", "tile_idx": 0},
      {"op": "mode", "ctx": 0, "target_mode": "BF16-MAC-TK2"},
      {"op": "csrw_decl", "ctx": 0, "kind": "CHAIN_FIRST", "chain_id": 0, "combined_first_final": True},
      {"op": "e2_consume", "ctx": 0, "op_class": "vtfmm", "dst_tiles": [0]},
      {"op": "mode", "ctx": 0, "target_mode": "FP32-MAC"},
      {"op": "tile_op", "ctx": 0, "op_name": "vtmv.v.t", "tile_idx": 0},
      {"op": "csrw_decl", "ctx": 0, "kind": "REGION_END"},
      {"op": "e2_consume", "ctx": 0, "op_class": "vse16.v", "output_committed": True},
      {"op": "state_free", "ctx": 0},
      {"op": "region_done", "ctx": 0},
    ],
    policy_tables={0: "reference"},
  )
  if not pos_seq["passed"] or pos_seq["ordering_log"] != [("state_free", 0), ("region_done", 0)]:
    raise OracleError("C047_REGION_FSM_MISMATCH", repr(pos_seq))
  class_bits["vme.region_decl_fsm"].extend(
    [f"0x{len(pos_seq['trace']):08x}", f"0x{len(reg_fsm.load_sealed_fault_catalog()):08x}"]
  )
  rule_counts["REGION-FSM"] = 1

  # Execute real pinned Spike cross-check ELF (`vme_rvv_bf16_selftest.S`)
  stage = Path(work_dir) if work_dir is not None else Path(tempfile.mkdtemp(prefix="cn_c047_spike_"))
  stage.mkdir(parents=True, exist_ok=True)
  elf_path = stage / "vme_rvv_bf16_selftest.elf"
  build_asm_elf(SELFTEST_DIR / "vme_rvv_bf16_selftest.S", SELFTEST_DIR / "scalar_selftest.ld", elf_path)
  spike_res = srd.run_trace_request(
    srd.TraceRequest(
      elf_path=str(elf_path), read_memory_ranges=[{"address": 0x00010100, "length": 64}], max_steps=800
    )
  )
  if not spike_res["halted"]:
    raise OracleError("C047_SPIKE_DID_NOT_HALT", str(elf_path))
  raw = bytes.fromhex(spike_res["memory_bytes"]["0x00010100:64"])
  spike_words = [int.from_bytes(raw[i * 4 : i * 4 + 4], "little") for i in range(16)]

  # Compare exact Spike cross-check words against independent pure-integer oracle
  nar_pack0 = (bf16.narrow_fp32_to_bf16(0x3F818000, frm=0).bits << 16) | bf16.narrow_fp32_to_bf16(
    0x3F808000, frm=0
  ).bits
  nar_pack1 = (bf16.narrow_fp32_to_bf16(0x7F800001, frm=0).bits << 16) | bf16.narrow_fp32_to_bf16(
    0x7F7FFFFF, frm=0
  ).bits
  nar_ff = rvv_fp32.vfncvtbf16_f_f_w([0x3F808000, 0x3F818000, 0x7F7FFFFF, 0x7F800001]).fflags_delta
  c_mul2 = vme_mm.vtfmm_cell(0, [(0x3F80, 0x4000), (0x4040, 0x3F80)], tk=2)
  c_jam = vme_mm.vtfmm_cell(0, [(0x4980, 0x3F80), (0x3580, 0x3580)], tk=2)
  c_rod = vme_mm.vtfmm_cell(0x3F800003, [(0x3980, 0x3980), (0, 0)], tk=1)
  c_movf = vme_mm.vtfmm_cell(0, [(0x7F7F, 0x3F80), (0x7F7F, 0x3F80)], tk=2)
  c_kd01 = vme_mm.vtfmm_cell(0x7F7FFFFF, [(0x7F7F, 0x3F80), (0, 0)], tk=1)

  expected_spike_agreement = [
    nar_pack0,
    nar_pack1,
    nar_ff,
    wma.lanes[0],
    wma.lanes[1],
    wma.fflags_delta,
    vadd.lanes[0],
    vdiv.lanes[0],
    vdiv.fflags_delta,
    c_mul2.bits,
    c_jam.bits,
    c_rod.bits,
    c_movf.bits,
    c_movf.fflags_delta,
  ]
  for idx, (got, exp) in enumerate(zip(spike_words[:14], expected_spike_agreement)):
    if got != exp:
      raise OracleError(
        "C047_SPIKE_CROSSCHECK_MISMATCH", f"word[{idx}]: spike=0x{got:08x} != oracle=0x{exp:08x}"
      )

  # Live KD-01 diagnostic verification: raw Spike yields +Inf (0x7f800000) while normative is 0x7f7fffff
  if spike_words[14] != c_kd01.kd01_raw_ref_bits or c_kd01.bits != 0x7F7FFFFF:
    raise OracleError(
      "C047_KD01_SPIKE_PROBE_MISMATCH",
      f"spike=0x{spike_words[14]:08x}, expected_raw_ref=0x{c_kd01.kd01_raw_ref_bits:08x}, "
      f"normative=0x{c_kd01.bits:08x}",
    )

  io_elf = stage / "rvv_frame_io.elf"
  build_asm_elf(SELFTEST_DIR / "rvv_frame_io.S", SELFTEST_DIR / "scalar_selftest.ld", io_elf)
  io_run = srd.run_trace_request(
    srd.TraceRequest(
      elf_path=str(io_elf), read_memory_ranges=[{"address": 0x10100, "length": 56}], max_steps=150
    )
  )
  source = bytes.fromhex("34127856bc9af0de0df0ad8b40302010")
  expected = bytearray(32)
  expected[16:24] = bytes.fromhex("bbbbccccffffeeee")
  vle.vse32(expected, 0, vle.vle32(source, 0, 4))
  halves = vle.vle16(source, 0, 4)
  vle.vse16(expected, 16, halves, vm_mask=[True, False, True, False])
  vle.vse16(expected, 24, halves)
  observed = bytes.fromhex(io_run["memory_bytes"]["0x00010100:56"])
  config_words = [8, 0xC8, 4, 0xD0, 5, 0xD1]
  if not io_run["halted"] or observed != b"".join(x.to_bytes(4, "little") for x in config_words) + expected:
    raise OracleError("C049_RVV_FRAME_IO_KAT", observed.hex())
  for cid, sig in (("rvv.vsetivli_config", observed[:24]), ("rvv.unit_stride_memory", observed[24:])):
    class_bits[cid] = [f"0x{int.from_bytes(sig[i : i + 4], 'little'):08x}" for i in range(0, len(sig), 4)]
  class_bits["rvv.bf16_integer_widen"] = _integer_widen_signature(stage)

  return {
    "class_bits": class_bits,
    "rule_vector_counts": rule_counts,
    "kd01_diagnostics": kd01_diag_rows,
    "spike_crosscheck": {
      "elf_words_hex": [f"0x{w:08x}" for w in spike_words],
      "exact_match_words": 14,
      "kd01_live_raw_spike_fp32": f"0x{spike_words[14]:08x}",
      "kd01_live_normative_fp32": f"0x{c_kd01.bits:08x}",
      "kd01_live_fflags": f"0x{spike_words[15]:02x}",
    },
  }


SCALAR_PROBE_FRAME_BASE = 0x00014000
SCALAR_PROBE_L2_IN = 0x00018000
SCALAR_PROBE_L2_OUT = 0x0001C000
SCALAR_PROBE_OUT_BASE = 0x00010400
SCALAR_PROBE_TRAP_OUT = 0x00010500
SCALAR_PROBE_INPUT_WORDS = (11, 22, 33, 44)
SCALAR_HELPER_CSR_NAMES = {
  "mfe_submit": "nexus.mfe.submit",
  "event_wait": "nexus.event.wait",
  "phase_signal": "nexus.phase.signal",
  "task_ret": "nexus.task.ret",
}


def _scalar_probe_asm(catalog: dict[int, ne.NexusCsrSpec]) -> str:
  """Emit the scalar-helper probe: every CSR address comes from the sealed layout catalog."""
  name_by_csr = {spec.name: spec.address for spec in catalog.values()}
  c = {key: name_by_csr[SCALAR_HELPER_CSR_NAMES[key]] for key in SCALAR_HELPER_CSR_NAMES}
  return f"""/* Generated C038 scalar-helper probe; CSR addresses from generated/cn_layout.json. */
.text
.globl _start
_start:
  li sp, 0x00017f00
  la t0, nexus_trap
  csrw mtvec, t0
  li a0, 0x{SCALAR_PROBE_FRAME_BASE:08x}
  csrwi 0x{c["mfe_submit"]:03x}, 0       /* mfe_submit(0): L2 -> frame */
  csrwi 0x{c["event_wait"]:03x}, 0      /* wait(0): settled before the loads below */
  li t1, 0x{SCALAR_PROBE_OUT_BASE:08x}
  li t2, 0
copy_out:
  slli t3, t2, 2
  add t4, a0, t3
  lw t5, 0(t4)
  add t6, t1, t3
  sw t5, 0(t6)
  addi t2, t2, 1
  li t6, 4
  blt t2, t6, copy_out
  csrwi 0x{c["mfe_submit"]:03x}, 1      /* mfe_submit(1): frame -> L2 */
  csrwi 0x{c["event_wait"]:03x}, 1      /* wait(1): scheduled far -> parks, then wakes */
  csrwi 0x{c["phase_signal"]:03x}, 0    /* signal_phase(INPUT_RELEASED) */
  csrwi 0x{c["phase_signal"]:03x}, 1    /* signal_phase(OUTPUT_READY) */
  csrwi 0x{c["task_ret"]:03x}, 0        /* task_ret(0): last retire */
  ebreak
nexus_trap:
  li t1, 0x{SCALAR_PROBE_TRAP_OUT:08x}
  csrr t2, mcause
  sw t2, 0(t1)
  ebreak
"""


def _run_scalar_helper_probe(stage: Path) -> dict[str, Any] | None:
  """Execute the C038 helper ABI end-to-end on the pinned reference when it is sealed.

  Returns None while the scalar ABI (or the four CSR names in the regenerated layout) is not on
  disk yet -- the C021 baseline capability is unchanged until the v5 seal lands and this probe
  produces real executed bits.
  """
  if not ne.SCALAR_ABI_PATH.is_file():
    return None
  ne.verify_sealed_inputs(extra_inputs=(ne.SCALAR_ABI_SEALED_INPUT,))
  abi = ne.load_scalar_helper_abi()
  catalog = ne.load_nexus_csr_catalog()
  names = {spec.name for spec in catalog.values()}
  if not set(SCALAR_HELPER_CSR_NAMES.values()) <= names:
    return None

  asm_path = stage / "scalar_helper_probe.S"
  asm_path.write_text(_scalar_probe_asm(catalog))
  elf = build_asm_elf(asm_path, SELFTEST_DIR / "scalar_selftest.ld", stage / "scalar_helper_probe.elf")

  l2_in_hex = b"".join(w.to_bytes(4, "little") for w in SCALAR_PROBE_INPUT_WORDS).hex()
  scalar_env = {
    "descriptors": [
      {
        "index": 0,
        "direction": "l2_to_frame",
        "handle": "input",
        "bytes": 16,
        "slot_offset": 0,
        "frame_offset": 0,
      },
      {
        "index": 1,
        "direction": "frame_to_l2",
        "handle": "output",
        "bytes": 16,
        "slot_offset": 0,
        "frame_offset": 0,
      },
    ],
    "bindings": {
      "input": {"base": SCALAR_PROBE_L2_IN, "length": 64},
      "output": {"base": SCALAR_PROBE_L2_OUT, "length": 64},
    },
    "frame_base": SCALAR_PROBE_FRAME_BASE,
    "frame_length": 64,
  }
  trace = srd.run_trace_request(
    srd.TraceRequest(
      elf_path=str(elf),
      ctx_slot=0,
      # Spike's default DRAM sits at 0x80000000; the probe uses ITCM/DTCM/L2 addresses, so the
      # backing regions are declared explicitly (text 0x0-0x2000, data 0x10000-0x30000).
      memory_regions=[(0x0, 0x2000), (0x10000, 0x20000)],
      env_events=[
        {"step_ordinal": 0, "kind": "EVENT_DONE", "key": 0, "status": "DONE"},
        {"step_ordinal": 1000000, "kind": "EVENT_DONE", "key": 1, "status": "DONE"},
      ],
      initial_memory=[{"address": SCALAR_PROBE_L2_IN, "hex": l2_in_hex}],
      initial_gpr={"a0": SCALAR_PROBE_FRAME_BASE},
      read_memory_ranges=[
        {"address": SCALAR_PROBE_L2_OUT, "length": 16},
        {"address": SCALAR_PROBE_OUT_BASE, "length": 16},
      ],
      scalar_env=scalar_env,
      enable_nexus_extend=True,
    )
  )
  l2_out = bytes.fromhex(trace["memory_bytes"][f"0x{SCALAR_PROBE_L2_OUT:08x}:16"])
  out_words = bytes.fromhex(trace["memory_bytes"][f"0x{SCALAR_PROBE_OUT_BASE:08x}:16"])
  got = [int.from_bytes(out_words[4 * i : 4 * (i + 1)], "little") for i in range(4)]
  if got != list(SCALAR_PROBE_INPUT_WORDS):
    raise OracleError("SCALAR_PROBE_DATA_MISMATCH", f"dtcm copy {got} != {list(SCALAR_PROBE_INPUT_WORDS)}")
  if not trace["task_exit"]["clean"]:
    raise OracleError("SCALAR_PROBE_EXIT_DIRTY", json.dumps(trace["task_exit"], sort_keys=True))
  helpers = (trace["scalar_helpers"] or {}).get("helpers") or []
  got_kinds = [h["kind"] for h in helpers]
  expected_kinds = ["MFE_SUBMIT", "WAIT", "MFE_SUBMIT", "WAIT", "SIGNAL_PHASE", "SIGNAL_PHASE", "TASK_RET"]
  if got_kinds != expected_kinds:
    raise OracleError("SCALAR_PROBE_HELPER_ORDER", f"{got_kinds}")
  waits = [h for h in helpers if h["kind"] == "WAIT"]
  if waits[0]["effect"].get("parked") or not waits[1]["effect"].get("parked"):
    raise OracleError("SCALAR_PROBE_PARK_MODEL", json.dumps(waits, sort_keys=True))
  if not (trace["scalar_helpers"] or {}).get("task_finished"):
    raise OracleError("SCALAR_PROBE_TASK_RET", "task_ret did not retire")
  csr_used = sorted({h["csr_name"] for h in helpers})
  return {
    "helper_sequence": got_kinds,
    "csr_names": csr_used,
    "l2_out_hex": l2_out.hex(),
    "dtcm_copy_words": [f"0x{w:08x}" for w in got],
    "wait_park_witness": {"direct": waits[0]["effect"], "parked_then_resolved": waits[1]["effect"]},
    "task_exit": trace["task_exit"],
    "abi_helper_kinds": sorted(abi.get("_helper_by_kind") or {}),
  }


def build_capability_and_coverage(
  selftest_evidence: dict[str, Any], *, extra_classes: list[dict[str, Any]] | None = None
) -> tuple[dict[str, Any], dict[str, Any]]:
  """Construct deterministic `oracle_capability.json` and `coverage_matrix.json` from real runs."""
  words = selftest_evidence["elf_word_evidence"]
  fp_by_id = {e["id"]: e for e in selftest_evidence["fp32_evidence"]}

  csr_exp_mtvec = bs.csr_step_expectation(0x305, "csrrw", 0, 0x00000103)
  csr_exp_mvendor = bs.csr_step_expectation(0xF11, "csrrs", 0x426, 0, rs1_is_x0=True)

  scalar_entries: list[dict[str, Any]] = [
    {
      "class_id": "rv32i.alu_and_shifts",
      "category": "scalar_int",
      "gate_phase": "G2",
      "mandatory_in_g2": True,
      "oracle_kind": "ISA_REF",
      "status": "READY",
      "g2_blocking": False,
      "evidence_bits": [words["rv32i.alu_wrap"]["actual_u32"], words["rv32i.compare_shift"]["actual_u32"]],
    },
    {
      "class_id": "rv32m.mul_div_rem",
      "category": "scalar_int",
      "gate_phase": "G2",
      "mandatory_in_g2": True,
      "oracle_kind": "ISA_REF",
      "status": "READY",
      "g2_blocking": False,
      "evidence_bits": [
        words["rv32m.div_overflow_zero"]["actual_u32"],
        words["rv32m.mulhsu_remu"]["actual_u32"],
      ],
    },
    {
      "class_id": "zbb.scalar_bitmanip",
      "category": "scalar_int",
      "gate_phase": "G2",
      "mandatory_in_g2": True,
      "oracle_kind": "ISA_REF",
      "status": "READY",
      "g2_blocking": False,
      "evidence_bits": [words["zbb.bitmanip"]["actual_u32"]],
    },
    {
      "class_id": "rv32i.branch_jump",
      "category": "scalar_control",
      "gate_phase": "G2",
      "mandatory_in_g2": True,
      "oracle_kind": "ISA_REF",
      "status": "READY",
      "g2_blocking": False,
      "evidence_bits": [words["rv32i.branch_jal_jalr"]["actual_u32"]],
    },
    {
      "class_id": "rv32i.l1_load_store_ext",
      "category": "scalar_memory",
      "gate_phase": "G2",
      "mandatory_in_g2": True,
      "oracle_kind": "ISA_REF",
      "status": "READY",
      "g2_blocking": False,
      "evidence_bits": [words["rv32i.load_store_ext"]["actual_u32"]],
    },
    {
      "class_id": "rv32i.illegal_insn_trap_mret",
      "category": "scalar_trap",
      "gate_phase": "G2",
      "mandatory_in_g2": True,
      "oracle_kind": "ISA_REF",
      "status": "READY",
      "g2_blocking": False,
      "evidence_bits": [
        words["trap.illegal_insn_mcause"]["actual_u32"],
        words["trap.mepc_recovery"]["actual_u32"],
      ],
    },
    {
      "class_id": "rv32f.scalar_fp32_ieee_and_flags_delta",
      "category": "scalar_fp32",
      "gate_phase": "G2",
      "mandatory_in_g2": True,
      "oracle_kind": "BOTH",
      "status": "READY",
      "g2_blocking": False,
      "evidence_bits": [
        words["rv32f.fadd_rne_bits"]["actual_u32"],
        words["rv32f.fadd_rne_fflags"]["actual_u32"],
        words["rv32f.fmul_rtz_overflow_bits"]["actual_u32"],
        words["rv32f.fmul_rtz_overflow_fflags"]["actual_u32"],
        words["rv32f.fdiv_dz_nv"]["actual_u32"],
        words["rv32f.fcvt_w_s_sat"]["actual_u32"],
        fp_by_id["fp32_rup_overflow_pos_inf"]["actual_bits"],
        fp_by_id["fp32_subnormal_underflow_nx_uf"]["actual_bits"],
        fp_by_id["fp32_fmadd_single_rounding"]["actual_bits"],
      ],
    },
    {
      "class_id": "zicsr.arch_warl_and_retire_flags",
      "category": "scalar_csr",
      "gate_phase": "G2",
      "mandatory_in_g2": True,
      "oracle_kind": "BOTH",
      "status": "READY",
      "g2_blocking": False,
      "evidence_bits": [
        words["zicsr.mtvec_mvendorid"]["actual_u32"],
        f"0x{csr_exp_mtvec.new_value:08x}",
        f"0x{csr_exp_mvendor.rd_value:08x}",
      ],
    },
    {
      "class_id": "nexus.private_csrs_and_helpers",
      "category": "nexus_private",
      "gate_phase": "G2",
      "mandatory_in_g2": True,
      "upstream_spike_oracle_kind": "NONE",
      "oracle_kind": "BIT_ORACLE",
      "adapter": "nexus_extend.py",
      "status": "READY_VIA_NEXUS_EXTEND",
      "g2_blocking": False,
      "evidence_bits": list(selftest_evidence["nexus_probe"]["extended_words_hex"]),
      "upstream_trap_mcause": selftest_evidence["nexus_probe"]["raw_upstream_mcause"],
    },
  ]

  scalar_probe = selftest_evidence.get("scalar_probe")
  if scalar_probe is not None:
    scalar_entries.append(
      {
        "class_id": "nexus.scalar_ctl_helpers",
        "category": "nexus_private",
        "gate_phase": "G2",
        "mandatory_in_g2": True,
        "upstream_spike_oracle_kind": "NONE",
        "oracle_kind": "BIT_ORACLE",
        "adapter": "nexus_extend.py",
        "status": "READY_VIA_NEXUS_EXTEND",
        "g2_blocking": False,
        "evidence_bits": list(scalar_probe["dtcm_copy_words"]),
        "helper_sequence": scalar_probe["helper_sequence"],
        "csr_names": scalar_probe["csr_names"],
      }
    )

  vme_ev = selftest_evidence.get("vme_rvv_evidence") or run_vme_rvv_selftest()
  c047_oracle_kind: dict[str, str] = {
    "vme.bf16_mul_rod_jam": "BOTH",
    "vme.fp32_acc_rod_max_norm": "BIT_ORACLE",
    "vme.lane_mask_before_special": "BIT_ORACLE",
    "vme.tk_grouping_and_cancellation": "BOTH",
    "rvv.bf16_narrow_rne_and_widen_fma": "BOTH",
    "vme.matrix_tile_state_ops": "BOTH",
    "rvv.fp32_vector_ieee_and_flags": "BOTH",
    "rvv.unit_stride_memory": "BOTH",
    "rvv.vsetivli_config": "ISA_REF",
    "vme.region_decl_fsm": "BIT_ORACLE",
    "rvv.bf16_integer_widen": "BIT_ORACLE",
  }

  for g3 in G3_C047_CLASSES:
    cid = g3["class_id"]
    bits = list((vme_ev.get("class_bits") or {}).get(cid) or [])
    scalar_entries.append(
      {
        "class_id": cid,
        "category": g3["category"],
        "gate_phase": "G3",
        "mandatory_in_g2": False,
        "mandatory_in_g3": True,
        "oracle_kind": c047_oracle_kind[cid],
        "owner": g3["owner"],
        "known_deviation": g3["known_deviation"],
        "status": "READY",
        "g2_blocking": False,
        "g3_blocking": False,
        "reason": g3["reason"],
        "evidence_bits": bits,
      }
    )

  for raw_extra in extra_classes or []:
    entry = dict(raw_extra)
    kind = str(entry.get("oracle_kind", "NONE"))
    mandatory_g2 = bool(entry.get("mandatory_in_g2", entry.get("gate_phase") == "G2"))
    mandatory_g3 = bool(entry.get("mandatory_in_g3", entry.get("gate_phase") == "G3"))
    if kind == "NONE":
      entry["status"] = "BLOCKED(oracle 证据不足)"
      entry["g2_blocking"] = mandatory_g2
      entry["g3_blocking"] = mandatory_g3
    else:
      bits = entry.get("evidence_bits") or []
      if not bits:
        raise OracleError(
          "MISSING_EVIDENCE_BITS",
          f"{entry.get('class_id')}: non-NONE oracle class must carry verified output bits",
        )
      entry.setdefault("status", "READY")
      entry["g2_blocking"] = False
      entry["g3_blocking"] = False
    scalar_entries.append(entry)

  # Enforce gate rule: every non-NONE class MUST have actual verified output bits.
  for item in scalar_entries:
    if item["oracle_kind"] != "NONE" and not item.get("evidence_bits"):
      raise OracleError("EMPTY_EVIDENCE_BITS", str(item["class_id"]))

  g2_blocked = [e["class_id"] for e in scalar_entries if e.get("g2_blocking") is True]
  g3_blocked = [e["class_id"] for e in scalar_entries if e.get("g3_blocking") is True]
  c047_deferred = [e["class_id"] for e in scalar_entries if e.get("status") == "BLOCKED(归 C047)"]

  # Cross-reference T-matrix rows that require BIT_ORACLE / G2/G3 oracle coverage.
  tmatrix = yaml.safe_load(TMATRIX_PATH.read_text())
  t_row_mapping: list[dict[str, Any]] = []
  for row in tmatrix["rows"]:
    tid = str(row["t_id"])
    gate = (row.get("scenario_source") or {}).get("gate")
    okind = (row.get("oracle") or {}).get("kind")
    if gate in ("G2", "G3") or okind in ("bit_oracle", "scenario_oracle"):
      if tid in ("T-16", "T-50", "T-65"):
        row_state = "DEFERRED_TO_W4_04_ORACLE" if gate != "G2" else "SCALAR_ADDR_READY_INDEXED_C055"
        g2_blk = False
      elif g2_blocked and gate == "G2":
        row_state = "BLOCKED(oracle 证据不足)"
        g2_blk = True
      elif g3_blocked and gate == "G3":
        row_state = "BLOCKED(oracle 证据不足)"
        g2_blk = False
      elif tid in ("T-28", "T-29", "T-39", "T-61", "T-62", "T-68"):
        row_state = "BIT_ORACLE_G3_READY"
        g2_blk = False
      else:
        row_state = "SCALAR_ORACLE_READY"
        g2_blk = False
      t_row_mapping.append(
        {
          "t_id": tid,
          "gate": gate,
          "matrix_oracle_kind": okind,
          "c047_oracle_state": row_state,
          "g2_blocking": g2_blk,
        }
      )

  capability_doc = {
    "schema": "cn_oracle_capability/v1",
    "card": "C047",
    "scope": "scalar_and_vme_rvv_bitwise_oracle",
    "pinned_sources": {
      "riscv_isa_sim_commit": selftest_evidence["riscv_isa_sim_commit"],
      "spike_seed_sha256": selftest_evidence["spike_seed_sha256"],
      "sealed_contracts": selftest_evidence["sealed_hashes"],
      "known_deviations_sha256": sha256_bytes(DEVIATIONS_PATH.read_bytes()),
    },
    "summary": {
      "ready_scalar_classes": sum(
        1 for e in scalar_entries if e.get("gate_phase") == "G2" and e["oracle_kind"] != "NONE"
      ),
      "ready_g3_classes": sum(
        1 for e in scalar_entries if e.get("gate_phase") == "G3" and e["oracle_kind"] != "NONE"
      ),
      "c047_blocked_classes": c047_deferred,
      "g2_blocking_classes": g2_blocked,
      "g3_blocking_classes": g3_blocked,
      "g2_ready": len(g2_blocked) == 0,
      "g3_ready": len(g3_blocked) == 0,
    },
    "classes": scalar_entries,
    "t_row_oracle_status": t_row_mapping,
  }

  if g2_blocked:
    cov_state = "BLOCKED_G2"
  elif g3_blocked:
    cov_state = "BLOCKED_G3"
  else:
    cov_state = "SUFFICIENT_G2_G3"

  coverage_doc = {
    "schema": "cn_oracle_coverage_matrix/v1",
    "card": "C047",
    "oracle_coverage": cov_state,
    "scalar_elf_selftest": {
      "retire_records_verified": selftest_evidence["retire_count"],
      "nonzero_flags_delta_records": selftest_evidence["nonzero_flag_deltas"],
      "trap_records": selftest_evidence["trapped_records"],
      "verified_words": selftest_evidence["elf_word_evidence"],
    },
    "fp32_bitwise_vectors": selftest_evidence["fp32_evidence"],
    "nexus_private_csr_probe": selftest_evidence["nexus_probe"],
    "vme_rvv_bitwise_coverage": {
      "rule_vector_counts": vme_ev["rule_vector_counts"],
      "kd01_diagnostics": vme_ev["kd01_diagnostics"],
      "spike_crosscheck": vme_ev["spike_crosscheck"],
      "g3_classes": [
        {
          "class_id": g["class_id"],
          "rule_refs": g["rule_refs"],
          "oracle_kind": c047_oracle_kind[g["class_id"]],
          "status": "READY",
          "known_deviation": g["known_deviation"],
          "evidence_bit_count": len((vme_ev.get("class_bits") or {}).get(g["class_id"]) or []),
          "owner": g["owner"],
        }
        for g in G3_C047_CLASSES
      ],
    },
  }
  return capability_doc, coverage_doc


def write_generated_oracle_artifacts(work_dir: Path | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
  evidence = run_scalar_selftest(work_dir=work_dir)
  cap, cov = build_capability_and_coverage(evidence)
  CAPABILITY_PATH.write_text(canonical_json(cap))
  COVERAGE_PATH.write_text(canonical_json(cov))
  return cap, cov


def compare_retire_and_memory(
  *, oracle_trace: dict[str, Any], dut_trace: dict[str, Any]
) -> list[dict[str, Any]]:
  """Bitwise comparison of DUT retire records and memory bytes against the independent oracle.

  Rules (`rtl/scalar/doc/oracle_requirements.yaml`):
  - Paired strictly by `(ctx_slot, ctx_generation, owner_op_seq)`, NEVER by PC alone.
  - Compares `pc_rdata`, `insn`, `trap`, `flags_delta`, `x_wb`, `x_wdata`, optional `f_wb`/`f_wdata`,
    and final `memory_bytes`.
  """
  diffs: list[dict[str, Any]] = []
  if dut_trace.get("retirement_buffer_mode", "full") != "full":
    diffs.append(
      {
        "kind": "RETIREMENT_BUFFER_MODE",
        "detail": f"requires full RetirementBuffer, got {dut_trace.get('retirement_buffer_mode')!r}",
      }
    )
    return diffs

  def _key(rec: dict[str, Any]) -> tuple[int, int, int]:
    return (int(rec["ctx_slot"]), int(rec["ctx_generation"]), int(rec["owner_op_seq"]))

  oracle_by_key = {_key(r): r for r in oracle_trace.get("retire_stream") or []}
  dut_records = list(dut_trace.get("retire_stream") or [])
  seen_keys: set[tuple[int, int, int]] = set()
  for drec in dut_records:
    k = _key(drec)
    if k in seen_keys:
      diffs.append({"kind": "DUPLICATE_DUT_KEY", "key": list(k)})
      continue
    seen_keys.add(k)
    orec = oracle_by_key.get(k)
    if orec is None:
      diffs.append({"kind": "UNEXPECTED_DUT_RECORD", "key": list(k), "pc": drec.get("pc_rdata")})
      continue
    for field_name, width in (
      ("valid", 1),
      ("pc_rdata", 32),
      ("insn", 32),
      ("trap", 1),
      ("flags_delta", 6),
      ("x_wb", 32),
    ):
      dv = int(drec[field_name])
      ov = int(orec[field_name])
      if dv != ov:
        diffs.append(
          {
            "kind": "RETIRE_FIELD_MISMATCH",
            "key": list(k),
            "field": field_name,
            "dut": f"0x{dv:x}",
            "oracle": f"0x{ov:x}",
            "bit_diff": first_diff_bit(dv, ov, width),
          }
        )
    dx_wdata = int(str(drec["x_wdata"]), 16) if isinstance(drec["x_wdata"], str) else int(drec["x_wdata"])
    ox_wdata = int(str(orec["x_wdata"]), 16) if isinstance(orec["x_wdata"], str) else int(orec["x_wdata"])
    # Compare every written GPR bank slot (and full 1024-bit bank if x_wb matches).
    wb_mask = int(orec["x_wb"])
    for reg_idx in range(1, 32):
      if (wb_mask >> reg_idx) & 1:
        d_word = (dx_wdata >> (32 * reg_idx)) & 0xFFFFFFFF
        o_word = (ox_wdata >> (32 * reg_idx)) & 0xFFFFFFFF
        if d_word != o_word:
          diffs.append(
            {
              "kind": "GPR_WB_MISMATCH",
              "key": list(k),
              "register": f"x{reg_idx}",
              "dut": f"0x{d_word:08x}",
              "oracle": f"0x{o_word:08x}",
              "bit_diff": first_diff_bit(d_word, o_word, 32),
            }
          )
    if "f_wb" in drec and orec.get("f_wb", 0) != 0:
      if int(drec["f_wb"]) != int(orec["f_wb"]):
        diffs.append(
          {
            "kind": "FPR_WB_MASK_MISMATCH",
            "key": list(k),
            "dut": f"0x{int(drec['f_wb']):08x}",
            "oracle": f"0x{int(orec['f_wb']):08x}",
            "bit_diff": first_diff_bit(int(drec["f_wb"]), int(orec["f_wb"]), 32),
          }
        )
      else:
        df_w = int(str(drec["f_wdata"]), 16) if isinstance(drec["f_wdata"], str) else int(drec["f_wdata"])
        of_w = int(str(orec["f_wdata"]), 16) if isinstance(orec["f_wdata"], str) else int(orec["f_wdata"])
        fmask = int(orec["f_wb"])
        for f_idx in range(32):
          if (fmask >> f_idx) & 1:
            dw = (df_w >> (32 * f_idx)) & 0xFFFFFFFF
            ow = (of_w >> (32 * f_idx)) & 0xFFFFFFFF
            if dw != ow:
              diffs.append(
                {
                  "kind": "FPR_WB_MISMATCH",
                  "key": list(k),
                  "register": f"f{f_idx}",
                  "dut": f"0x{dw:08x}",
                  "oracle": f"0x{ow:08x}",
                  "bit_diff": first_diff_bit(dw, ow, 32),
                }
              )

  for k in sorted(set(oracle_by_key) - seen_keys):
    diffs.append({"kind": "MISSING_DUT_RECORD", "key": list(k), "pc": oracle_by_key[k]["pc_rdata"]})

  dut_mem = dut_trace.get("memory_bytes") or {}
  for rng_key, o_hex in (oracle_trace.get("memory_bytes") or {}).items():
    if rng_key not in dut_mem:
      diffs.append({"kind": "MISSING_MEMORY_DUMP", "range": rng_key})
      continue
    o_bytes = bytes.fromhex(o_hex)
    d_bytes = bytes.fromhex(str(dut_mem[rng_key]))
    if len(o_bytes) != len(d_bytes):
      diffs.append(
        {
          "kind": "MEMORY_LEN_MISMATCH",
          "range": rng_key,
          "dut_len": len(d_bytes),
          "oracle_len": len(o_bytes),
        }
      )
      continue
    for byte_off, (db, ob) in enumerate(zip(d_bytes, o_bytes)):
      if db != ob:
        diffs.append(
          {
            "kind": "MEMORY_BYTE_MISMATCH",
            "range": rng_key,
            "byte_offset": byte_off,
            "dut": f"0x{db:02x}",
            "oracle": f"0x{ob:02x}",
            "bit_diff": first_diff_bit(db, ob, 8),
          }
        )
        break
  return diffs


def _parse_int(val: Any) -> int:
  if isinstance(val, int) and not isinstance(val, bool):
    return val
  if isinstance(val, str):
    return int(val, 0)
  raise OracleError("BAD_INT", repr(val))


def _check_numeric_vme_rvv(
  t_id: str,
  rdir: Path,
  inp: dict[str, Any],
  *,
  run_id: str,
  scenario_id: str,
  phase: str,
  t_scope: str,
  oracle_ref_path: Path,
) -> dict[str, Any]:
  """Evaluate C047 VME/RVV/VLE/region numeric cases purely from sealed integer models."""
  dut_out_path = rdir / "dut_output.json"
  if not dut_out_path.is_file():
    raise OracleError("MISSING_DUT_OUTPUT", str(dut_out_path))
  dut_doc = json.loads(dut_out_path.read_text())
  dut_by_id: dict[str, dict[str, Any]] = {
    str(c["id"]): c for c in (dut_doc.get("cases") or []) if isinstance(c, dict) and "id" in c
  }

  oracle_cases: list[dict[str, Any]] = []
  diffs: list[dict[str, Any]] = []
  kd01_diagnostics: list[dict[str, Any]] = []

  for case in inp.get("numeric_cases") or []:
    cid = str(case["id"])
    kind = str(case["kind"])
    dut = dut_by_id.get(cid)

    if kind == "vme_cell":
      res = vme_mm.vtfmm_cell(
        _parse_int(case["old_fp32"]),
        [(_parse_int(a), _parse_int(b)) for a, b in case["pairs_bf16"]],
        tk=int(case.get("tk", 2)),
        lane_mask=case.get("lane_mask"),
        fsrc_fmt=str(case.get("fsrc_fmt", "FP16ALT")),
        frm=int(case.get("frm", bs.FRM_RNE)),
      )
      exp_rec = {
        "id": cid,
        "kind": kind,
        "normative_bits": f"0x{res.bits:08x}",
        "normative_fflags": res.fflags_delta,
        "kd01_triggered": res.kd01_triggered,
        "kd01_raw_ref_bits": f"0x{res.kd01_raw_ref_bits:08x}",
      }
      oracle_cases.append(exp_rec)
      if dut is None:
        diffs.append({"kind": "MISSING_DUT_CASE", "case_id": cid})
        continue
      dut_bits = _parse_int(dut["bits"])
      dut_ff = int(dut.get("fflags", 0))
      if res.kd01_triggered:
        kd01_diagnostics.append(
          {
            "case_id": cid,
            "normative_bits": f"0x{res.bits:08x}",
            "kd01_raw_ref_bits": f"0x{res.kd01_raw_ref_bits:08x}",
            "dut_bits": f"0x{dut_bits:08x}",
            "raw_ref_differs_from_normative": True,
            "dut_matches_normative": dut_bits == res.bits,
          }
        )
      if dut_bits != res.bits:
        diffs.append(
          {
            "kind": "RTL_VS_PROFILE",
            "case_id": cid,
            "field": "fp32_bits",
            "actual": f"0x{dut_bits:08x}",
            "expected": f"0x{res.bits:08x}",
            "bit_diff": first_diff_bit(dut_bits, res.bits, 32),
            "kd01_raw_ref": f"0x{res.kd01_raw_ref_bits:08x}" if res.kd01_triggered else None,
          }
        )
      if dut_ff != res.fflags_delta:
        diffs.append(
          {
            "kind": "RTL_VS_PROFILE",
            "case_id": cid,
            "field": "fflags_of_nv",
            "actual": f"0x{dut_ff:02x}",
            "expected": f"0x{res.fflags_delta:02x}",
            "bit_diff": first_diff_bit(dut_ff, res.fflags_delta, 5),
          }
        )

    elif kind == "narrow":
      nres = bf16.narrow_fp32_to_bf16(_parse_int(case["fp32"]), frm=int(case.get("frm", 0)))
      oracle_cases.append(
        {
          "id": cid,
          "kind": kind,
          "normative_bits": f"0x{nres.bits:04x}",
          "normative_fflags": nres.fflags_delta,
        }
      )
      if dut is None:
        diffs.append({"kind": "MISSING_DUT_CASE", "case_id": cid})
        continue
      dut_bits = _parse_int(dut["bits"])
      dut_ff = int(dut.get("fflags", 0))
      if dut_bits != nres.bits:
        diffs.append(
          {
            "kind": "RTL_VS_PROFILE",
            "case_id": cid,
            "field": "bf16_bits",
            "actual": f"0x{dut_bits:04x}",
            "expected": f"0x{nres.bits:04x}",
            "bit_diff": first_diff_bit(dut_bits, nres.bits, 16),
          }
        )
      if dut_ff != nres.fflags_delta:
        diffs.append(
          {
            "kind": "RTL_VS_PROFILE",
            "case_id": cid,
            "field": "ieee_fflags",
            "actual": f"0x{dut_ff:02x}",
            "expected": f"0x{nres.fflags_delta:02x}",
            "bit_diff": first_diff_bit(dut_ff, nres.fflags_delta, 5),
          }
        )

    elif kind == "vfwmaccbf16":
      wres = rvv_fp32.vfwmaccbf16_vv(
        [_parse_int(x) for x in case["acc_fp32"]],
        [_parse_int(x) for x in case["a_bf16"]],
        [_parse_int(x) for x in case["b_bf16"]],
        frm=int(case.get("frm", 0)),
      )
      oracle_cases.append(
        {
          "id": cid,
          "kind": kind,
          "normative_lanes": [f"0x{x:08x}" for x in wres.lanes],
          "normative_fflags": wres.fflags_delta,
        }
      )
      if dut is None:
        diffs.append({"kind": "MISSING_DUT_CASE", "case_id": cid})
        continue
      dut_lanes = [_parse_int(x) for x in dut["lanes"]]
      dut_ff = int(dut.get("fflags", 0))
      for lidx, (dl, ol) in enumerate(zip(dut_lanes, wres.lanes)):
        if dl != ol:
          diffs.append(
            {
              "kind": "RTL_VS_PROFILE",
              "case_id": cid,
              "field": f"lane[{lidx}]",
              "actual": f"0x{dl:08x}",
              "expected": f"0x{ol:08x}",
              "bit_diff": first_diff_bit(dl, ol, 32),
            }
          )
          break
      if dut_ff != wres.fflags_delta:
        diffs.append(
          {
            "kind": "RTL_VS_PROFILE",
            "case_id": cid,
            "field": "ieee_fflags",
            "actual": f"0x{dut_ff:02x}",
            "expected": f"0x{wres.fflags_delta:02x}",
            "bit_diff": first_diff_bit(dut_ff, wres.fflags_delta, 5),
          }
        )

    elif kind == "vme_hbm_matmul":
      # End-to-end malignant/family HBM output check consuming ONLY real observed DUT artifacts:
      # the actual HBM output.bin bytes + real task-window VME_RESULT twin-ledger flags.
      # Zero per-cell fflags or intermediate FP32 constants are fabricated in dut_output.json.
      import w3_malignant_scenarios as w3_mal

      cname = str(case["case_name"])
      mal_refs = {c.name: c for c in w3_mal.derive_malignant_cases()}
      if cname not in mal_refs:
        raise OracleError("UNKNOWN_VME_HBM_CASE", cname)
      ref = mal_refs[cname]
      exp_bytes = ref.expected_output_bytes
      oracle_cases.append(
        {
          "id": cid,
          "kind": kind,
          "case_name": cname,
          "expected_output_sha256": sha256_bytes(exp_bytes),
          "expected_vme_fflags": ref.vme_flags_delta,
          "expected_rvv_fflags": ref.rvv_flags_delta,
          "kd01_divergent_cells": ref.kd01_divergent_cells,
        }
      )
      if dut is None:
        diffs.append({"kind": "MISSING_DUT_CASE", "case_id": cid})
        continue
      raw_out_path = Path(str(dut["output_bin_path"]))
      if not raw_out_path.is_absolute():
        cand = rdir / raw_out_path
        raw_out_path = cand if cand.is_file() else (REPO / raw_out_path)
      if not raw_out_path.is_file():
        diffs.append({"kind": "MISSING_DUT_OUTPUT_BIN", "case_id": cid, "path": str(raw_out_path)})
        continue
      actual_bytes = raw_out_path.read_bytes()
      want_sha = dut.get("output_sha256")
      if want_sha and sha256_bytes(actual_bytes) != str(want_sha):
        diffs.append(
          {
            "kind": "DUT_OUTPUT_BIN_HASH_MISMATCH",
            "case_id": cid,
            "expected": str(want_sha),
            "actual": sha256_bytes(actual_bytes),
          }
        )
        continue
      if len(actual_bytes) != len(exp_bytes):
        diffs.append(
          {
            "kind": "RTL_VS_PROFILE",
            "case_id": cid,
            "field": "output_bin_len",
            "actual": len(actual_bytes),
            "expected": len(exp_bytes),
          }
        )
        continue
      n_cols = int(ref.shapes["n"])
      for cell in ref.kd01_divergent_cells:
        r_idx, c_idx = int(cell["row"]), int(cell["col"])
        off = (r_idx * n_cols + c_idx) * 2
        got_u16 = int.from_bytes(actual_bytes[off : off + 2], "little")
        norm_u16 = int(str(cell["normative_bf16_hex"]), 16)
        raw_u16 = int(str(cell["raw_spike_bf16_hex"]), 16)
        kd01_diagnostics.append(
          {
            "case_id": f"{cid}:({r_idx},{c_idx})",
            "normative_bf16": f"0x{norm_u16:04x}",
            "kd01_raw_ref_bf16": f"0x{raw_u16:04x}",
            "dut_bf16": f"0x{got_u16:04x}",
            "raw_ref_differs_from_normative": norm_u16 != raw_u16,
            "dut_matches_normative": got_u16 == norm_u16,
          }
        )
      for idx in range(0, len(exp_bytes), 2):
        got_u16 = int.from_bytes(actual_bytes[idx : idx + 2], "little")
        exp_u16 = int.from_bytes(exp_bytes[idx : idx + 2], "little")
        if got_u16 != exp_u16:
          elem = idx // 2
          diffs.append(
            {
              "kind": "RTL_VS_PROFILE",
              "case_id": cid,
              "field": f"bf16[{elem // n_cols},{elem % n_cols}]",
              "actual": f"0x{got_u16:04x}",
              "expected": f"0x{exp_u16:04x}",
              "bit_diff": first_diff_bit(got_u16, exp_u16, 16),
            }
          )
          break
      dut_vme_ff = int(dut["observed_vme_fflags"])
      dut_rvv_ff = int(dut["observed_rvv_fflags"])
      if dut_vme_ff != ref.vme_flags_delta:
        diffs.append(
          {
            "kind": "RTL_VS_PROFILE",
            "case_id": cid,
            "field": "observed_vme_fflags",
            "actual": f"0x{dut_vme_ff:02x}",
            "expected": f"0x{ref.vme_flags_delta:02x}",
            "bit_diff": first_diff_bit(dut_vme_ff, ref.vme_flags_delta, 5),
          }
        )
      if dut_rvv_ff != ref.rvv_flags_delta:
        diffs.append(
          {
            "kind": "RTL_VS_PROFILE",
            "case_id": cid,
            "field": "observed_rvv_fflags",
            "actual": f"0x{dut_rvv_ff:02x}",
            "expected": f"0x{ref.rvv_flags_delta:02x}",
            "bit_diff": first_diff_bit(dut_rvv_ff, ref.rvv_flags_delta, 5),
          }
        )

    elif kind == "region_sequence":
      rres = ne.verify_region_sequence(
        list(case["events"]),
        num_contexts=int(case.get("num_contexts", 2)),
        num_instances=int(case.get("num_instances", 1)),
        policy_tables={int(k): str(v) for k, v in (case.get("policy_tables") or {0: "reference"}).items()},
      )
      oracle_cases.append({"id": cid, "kind": kind, "oracle_result": rres})
      if dut is None:
        diffs.append({"kind": "MISSING_DUT_CASE", "case_id": cid})
        continue
      if bool(dut.get("passed")) != bool(rres["passed"]):
        diffs.append(
          {
            "kind": "REGION_FSM_MISMATCH",
            "case_id": cid,
            "actual_passed": bool(dut.get("passed")),
            "expected_passed": bool(rres["passed"]),
            "oracle_fault": rres["fault"],
          }
        )
      elif not rres["passed"] and dut.get("fault_code") != (rres["fault"] or {}).get("code"):
        diffs.append(
          {
            "kind": "REGION_FAULT_CODE_MISMATCH",
            "case_id": cid,
            "actual": dut.get("fault_code"),
            "expected": (rres["fault"] or {}).get("code"),
          }
        )
    else:
      raise OracleError("UNKNOWN_NUMERIC_CASE_KIND", kind)

  oracle_out = {
    "schema": "cn_oracle_numeric_ref/v1",
    "t_id": t_id,
    "cases": oracle_cases,
    "kd01_diagnostics": kd01_diagnostics,
  }
  oracle_bytes = canonical_json(oracle_out).encode()
  oracle_ref_path.write_bytes(oracle_bytes)

  passed = len(diffs) == 0
  verdict: dict[str, Any] = {
    "schema": "cn_verdict/1",
    "run_id": run_id,
    "scenario_id": scenario_id,
    "t_id": t_id,
    "t_verdict": "PASS" if passed else "FAIL",
    "phase": phase,
    "checker": [
      {
        "name": "C4",
        "status": "PASS" if passed else "FAIL",
        "reason": "BITWISE_MATCH" if passed else f"NUMERIC_FAIL:{diffs[0]['kind']}",
        "evidence": str(oracle_ref_path),
      }
    ],
    "evidence": [
      {
        "kind": "BIT_ORACLE",
        "path": str(oracle_ref_path),
        "sha256": sha256_bytes(oracle_bytes),
        "t_id": t_id,
      }
    ],
    "t_scope": t_scope,
    "notes": "" if passed else json.dumps(diffs[0], sort_keys=True),
    "diffs": diffs,
    "kd01_diagnostics": kd01_diagnostics,
  }
  if not passed:
    verdict["repro"] = {
      "window_id": str(inp.get("window_id", "w0")),
      "seed": int(inp.get("seed", 1)),
      "inject_plan_ref": str(inp.get("inject_plan_ref", "none")),
    }
  return verdict


def check(
  t_id: str,
  run_dir: Path | str,
  *,
  capability_doc: dict[str, Any] | None = None,
  reference_dir: Path | None = None,
) -> dict[str, Any]:
  """C4 / C041 / C047 entry point `oracle.check(t_id, run_dir) -> verdict` (`cn_verdict/1` schema)."""
  rdir = Path(run_dir)
  oracle_ref_path = (reference_dir if reference_dir is not None else rdir) / "oracle_reference.json"
  cap = capability_doc or json.loads(CAPABILITY_PATH.read_text())
  classes_by_id = {c["class_id"]: c for c in cap.get("classes") or []}

  inp_path = rdir / "oracle_input.json"
  dut_path = rdir / "dut_retire.json"
  if not inp_path.is_file():
    raise OracleError("MISSING_ORACLE_INPUT", str(inp_path))
  inp = json.loads(inp_path.read_text())

  req_class = str(inp.get("oracle_class", "rv32i.alu_and_shifts"))
  cls_entry = classes_by_id.get(req_class)
  run_id = str(inp.get("run_id", "oracle-run"))
  scenario_id = str(inp.get("scenario_id", "oracle-scenario"))
  phase = str(inp.get("phase", "G2"))
  t_scope = str(inp.get("t_scope", "mandatory"))

  # C047 KD-01 invariant: manifest MUST NEVER supply a known-deviation or ULP relaxation switch.
  forbidden_hit = sorted(k for k in FORBIDDEN_RELAXATION_KEYS if inp.get(k))
  if forbidden_hit:
    return {
      "schema": "cn_verdict/1",
      "run_id": run_id,
      "scenario_id": scenario_id,
      "t_id": t_id,
      "t_verdict": "FAIL",
      "phase": phase,
      "checker": [
        {
          "name": "C4",
          "status": "FAIL",
          "reason": "POLICY_VIOLATION:KNOWN_DEVIATION_RELAXATION_FORBIDDEN",
          "evidence": ",".join(forbidden_hit),
        }
      ],
      "evidence": [],
      "t_scope": t_scope,
      "notes": f"forbidden relaxation keys present: {forbidden_hit}",
      "diffs": [{"kind": "POLICY_VIOLATION", "forbidden_keys": forbidden_hit}],
    }

  if cls_entry is None or cls_entry.get("oracle_kind") == "NONE":
    status_note = (
      cls_entry.get("status", "BLOCKED(oracle 证据不足)")
      if cls_entry is not None
      else "BLOCKED(oracle 证据不足)"
    )
    is_c047 = status_note == "BLOCKED(归 C047)"
    return {
      "schema": "cn_verdict/1",
      "run_id": run_id,
      "scenario_id": scenario_id,
      "t_id": t_id,
      "t_verdict": "BLOCKED",
      "phase": phase,
      "checker": [{"name": "C4", "status": "BLOCKED", "reason": status_note, "evidence": req_class}],
      "evidence": [],
      "t_scope": t_scope,
      "notes": status_note,
      "g2_blocking": not is_c047 and phase == "G2",
      "g3_blocking": phase == "G3",
      "blocked_by": {
        "kind": "unfrozen_spec" if is_c047 else "environment_assumption",
        "ref": "C047" if is_c047 else f"{req_class}:oracle_kind=NONE",
      },
    }

  if inp.get("mode") == "numeric_vme_rvv" or "numeric_cases" in inp:
    return _check_numeric_vme_rvv(
      t_id,
      rdir,
      inp,
      run_id=run_id,
      scenario_id=scenario_id,
      phase=phase,
      t_scope=t_scope,
      oracle_ref_path=oracle_ref_path,
    )

  if not dut_path.is_file():
    raise OracleError("MISSING_DUT_RETIRE", str(dut_path))
  contexts = inp.get("contexts")
  if not contexts:
    contexts = [
      {
        "elf_path": inp["elf_path"],
        "entry_pc": inp.get("entry_pc"),
        "ctx_slot": int(inp.get("ctx_slot", 0)),
        "ctx_generation": int(inp.get("ctx_generation", 1)),
        "initial_gpr": inp.get("initial_gpr") or {},
        "initial_fpr": inp.get("initial_fpr") or {},
        "initial_csr": inp.get("initial_csr") or {},
        "initial_memory": inp.get("initial_memory") or [],
        "read_memory_ranges": inp.get("read_memory_ranges") or [],
        "enable_nexus_extend": bool(inp.get("enable_nexus_extend", False)),
        "env_events": inp.get("env_events") or [],
        "scalar_env": inp.get("scalar_env"),
      }
    ]

  combined_retire: list[dict[str, Any]] = []
  combined_mem: dict[str, str] = {}
  task_exit_bad: list[dict[str, Any]] = []
  for ctx in contexts:
    elf_p = Path(ctx["elf_path"])
    if not elf_p.is_absolute():
      elf_p = (REPO / elf_p) if (REPO / elf_p).is_file() else (rdir / elf_p)
    trace = srd.run_trace_request(
      srd.TraceRequest(
        elf_path=str(elf_p),
        entry_pc=ctx.get("entry_pc"),
        ctx_slot=int(ctx.get("ctx_slot", 0)),
        ctx_generation=int(ctx.get("ctx_generation", 1)),
        max_steps=int(ctx.get("max_steps", 4096)),
        initial_gpr={str(k): int(v) for k, v in (ctx.get("initial_gpr") or {}).items()},
        initial_fpr={str(k): int(v) for k, v in (ctx.get("initial_fpr") or {}).items()},
        initial_csr={str(k): int(v) for k, v in (ctx.get("initial_csr") or {}).items()},
        initial_memory=list(ctx.get("initial_memory") or []),
        read_memory_ranges=list(ctx.get("read_memory_ranges") or []),
        enable_nexus_extend=bool(ctx.get("enable_nexus_extend", False)),
        env_events=list(ctx.get("env_events") or []),
        scalar_env=ctx.get("scalar_env"),
      )
    )
    if trace["task_exit"]["checked"] and not trace["task_exit"]["clean"]:
      task_exit_bad.append(dict(trace["task_exit"]))
    combined_retire.extend(trace["retire_stream"])
    combined_mem.update(trace["memory_bytes"])

  oracle_out = {"retire_stream": combined_retire, "memory_bytes": combined_mem}
  oracle_bytes = canonical_json(oracle_out).encode()
  oracle_ref_path.write_bytes(oracle_bytes)

  dut_doc = json.loads(dut_path.read_text())
  diffs = compare_retire_and_memory(oracle_trace=oracle_out, dut_trace=dut_doc)
  # C038 golden: independent expected memory bytes (never DUT-derived) must equal the reference run.
  for rng_key, expected_hex in (inp.get("expected_memory") or {}).items():
    addr_s, _, len_s = rng_key.partition(":")
    try:
      _ = int(addr_s, 16)
      _ = int(len_s)
    except ValueError as exc:
      raise OracleError("GOLDEN_RANGE", rng_key) from exc
    actual_hex = combined_mem.get(rng_key)
    if actual_hex is None:
      diffs.append({"kind": "GOLDEN_RANGE_NOT_DUMPED", "range": rng_key})
      continue
    exp_b, act_b = bytes.fromhex(str(expected_hex)), bytes.fromhex(actual_hex)
    if len(exp_b) != len(act_b):
      diffs.append(
        {
          "kind": "GOLDEN_LEN_MISMATCH",
          "range": rng_key,
          "expected_len": len(exp_b),
          "actual_len": len(act_b),
        }
      )
      continue
    for byte_off, (ab, eb) in enumerate(zip(act_b, exp_b)):
      if ab != eb:
        diffs.append(
          {
            "kind": "GOLDEN_BYTE_MISMATCH",
            "range": rng_key,
            "byte_offset": byte_off,
            "actual": f"0x{ab:02x}",
            "expected": f"0x{eb:02x}",
            "bit_diff": first_diff_bit(ab, eb, 8),
          }
        )
        break
  for bad in task_exit_bad:
    diffs.append({"kind": "TASK_EXIT_UNCLEAN", **bad})
  passed = len(diffs) == 0
  verdict: dict[str, Any] = {
    "schema": "cn_verdict/1",
    "run_id": run_id,
    "scenario_id": scenario_id,
    "t_id": t_id,
    "t_verdict": "PASS" if passed else "FAIL",
    "phase": phase,
    "checker": [
      {
        "name": "C4",
        "status": "PASS" if passed else "FAIL",
        "reason": "BITWISE_MATCH" if passed else f"NUMERIC_FAIL:{diffs[0]['kind']}",
        "evidence": str(oracle_ref_path),
      }
    ],
    "evidence": [
      {
        "kind": "BIT_ORACLE",
        "path": str(oracle_ref_path),
        "sha256": sha256_bytes(oracle_bytes),
        "t_id": t_id,
      }
    ],
    "t_scope": t_scope,
    "notes": "" if passed else json.dumps(diffs[0], sort_keys=True),
    "diffs": diffs,
  }
  if not passed:
    verdict["repro"] = {
      "window_id": str(inp.get("window_id", "w0")),
      "seed": int(inp.get("seed", 1)),
      "inject_plan_ref": str(inp.get("inject_plan_ref", "none")),
    }
  return verdict


def main() -> int:
  import argparse

  parser = argparse.ArgumentParser(description=__doc__)
  sub = parser.add_subparsers(dest="cmd", required=True)
  gen = sub.add_parser("generate")
  gen.add_argument("--work-dir", default="")
  chk = sub.add_parser("check")
  w5 = sub.add_parser(
    "w5", help="verify (and optionally regenerate) the C048 cn_w5_vme_kernel_smoke/v1 scenario pins"
  )
  w5.add_argument("--scenario", default=str(H / "verification/scenarios/w5_matmul_smoke.yaml"))
  w5.add_argument("--write", action="store_true", help="rewrite the scenario from the oracle model")
  w5rvv = sub.add_parser(
    "w5rvv", help="verify (and optionally regenerate) the C049 cn_w5_rvv_kernel_smoke/v1 scenario pins"
  )
  w5rvv.add_argument("--scenario", default=str(H / "verification/scenarios/w5_rvv_smoke.yaml"))
  w5rvv.add_argument("--write", action="store_true", help="rewrite the scenario from the oracle model")
  w5sm = sub.add_parser(
    "w5softmax",
    help="verify (and optionally regenerate) the C050 cn_w5_softmax_kernel_smoke/v1 scenario pins",
  )
  w5sm.add_argument("--scenario", default=str(H / "verification/scenarios/w5_softmax_smoke.yaml"))
  w5sm.add_argument("--write", action="store_true", help="rewrite the scenario from the oracle model")
  w5rec = sub.add_parser(
    "w5recurrence",
    help="verify (and optionally regenerate) the C051 cn_w5_recurrence_kernel_smoke/v1 scenario pins",
  )
  w5rec.add_argument("--scenario", default=str(H / "verification/scenarios/w5_recurrence_smoke.yaml"))
  w5rec.add_argument("--write", action="store_true", help="rewrite the scenario from the oracle model")
  cu = sub.add_parser("cu", help="verify or regenerate the independent CU oracle pins")
  cu.add_argument("--scenario")
  corpus = cu.add_mutually_exclusive_group()
  corpus.add_argument("--tasks", action="store_true", help="use independent multi-instance Task/chain pins")
  corpus.add_argument("--quad", action="store_true", help="use the N=4 two-Task, four-chain pins")
  cu.add_argument("--write", action="store_true", help="rewrite the scenario from the oracle model")
  chk.add_argument("--t-id", required=True)
  chk.add_argument("--run-dir", required=True)
  args = parser.parse_args()

  if args.cmd == "generate":
    wdir = Path(args.work_dir) if args.work_dir else None
    cap, _cov = write_generated_oracle_artifacts(work_dir=wdir)
    print(
      json.dumps(
        {
          "capability_sha256": sha256_bytes(CAPABILITY_PATH.read_bytes()),
          "coverage_sha256": sha256_bytes(COVERAGE_PATH.read_bytes()),
          "g2_ready": cap["summary"]["g2_ready"],
          "ready_scalar_classes": cap["summary"]["ready_scalar_classes"],
          "c047_blocked": len(cap["summary"]["c047_blocked_classes"]),
        },
        indent=2,
        sort_keys=True,
      )
    )
    return 0

  if args.cmd == "cu":
    import cu_scenarios

    try:
      suffix = "_quad" if args.quad else "_multi" if args.tasks else ""
      default = f"cu{suffix}_oracle.yaml"
      path = Path(args.scenario) if args.scenario is not None else H / "verification/scenarios" / default
      report = cu_scenarios.scenario_report(path, write=args.write, tasks=args.tasks, quad=args.quad)
    except (OSError, ValueError) as exc:
      parser.error(str(exc))
    print(canonical_json(report), end="")
    return 0

  if args.cmd == "w5rvv":
    # C049 / W5 RVV: the twelve cases' expected bytes/flags are GENERATED HERE by replaying
    # the declared canonical equations through the sealed C047 bitwise oracles. The oracle is
    # the expectation producer only -- it never grades a DUT and never reads RTL.
    import rvv_kernel_scenarios as w5rvv_mod

    scenario = Path(args.scenario)
    if args.write:
      report = w5rvv_mod.write_scenario_files(scenario)
      print(json.dumps({"written": str(scenario), "cases": sorted(report["cases"])}, indent=2))
      return 0
    document = yaml.safe_load(scenario.read_text(encoding="utf-8"))
    report = w5rvv_mod.check_scenario_pins(document)
    cases = w5rvv_mod.load_cases(scenario)
    print(
      json.dumps(
        {
          "scenario": str(scenario),
          "schema": document["schema"],
          "cases": {
            c.name: {
              "kernel": c.kernel,
              "output_sha256": report["cases"][c.name]["output_sha256"],
              "rvv_flags_delta": c.rvv_flags_delta,
              "witness": c.witness,
            }
            for c in cases
          },
        },
        indent=2,
        sort_keys=True,
      )
    )
    return 0

  if args.cmd == "w5softmax":
    # C050 / W5 softmax, online softmax & LayerNorm: dual-layer (ISA bitwise + exact rational
    # math sanity) expectations generated here; never grades a DUT and never reads RTL.
    import softmax_norm_scenarios as w5sm_mod

    scenario = Path(args.scenario)
    if args.write:
      report = w5sm_mod.write_scenario_files(scenario)
      print(json.dumps({"written": str(scenario), "cases": sorted(report["cases"])}, indent=2))
      return 0
    document = yaml.safe_load(scenario.read_text(encoding="utf-8"))
    report = w5sm_mod.check_scenario_pins(document)
    cases = w5sm_mod.load_cases(scenario)
    print(
      json.dumps(
        {
          "scenario": str(scenario),
          "schema": document["schema"],
          "cases": {
            c.name: {
              "kernel": c.kernel,
              "output_sha256": report["cases"][c.name]["output_sha256"],
              "rvv_flags_delta": c.rvv_flags_delta,
              "math_sanity_worst_abs_error": report["cases"][c.name]["math_sanity_worst_abs_error"],
              "witness": c.witness,
            }
            for c in cases
          },
        },
        indent=2,
        sort_keys=True,
      )
    )
    return 0

  if args.cmd == "w5recurrence":
    # C051 / W5 bounded recurrence & scan: ISA bitwise + exact rational trajectory expectations
    # generated here; never grades a DUT and never reads RTL.
    import recurrence_scenarios as w5rec_mod

    scenario = Path(args.scenario)
    if args.write:
      report = w5rec_mod.write_scenario_files(scenario)
      print(json.dumps({"written": str(scenario), "cases": sorted(report["cases"])}, indent=2))
      return 0
    document = yaml.safe_load(scenario.read_text(encoding="utf-8"))
    report = w5rec_mod.check_scenario_pins(document)
    cases = w5rec_mod.load_cases(scenario)
    print(
      json.dumps(
        {
          "scenario": str(scenario),
          "schema": document["schema"],
          "cases": {
            c.name: {
              "kernel": c.kernel,
              "output_sha256": report["cases"][c.name]["output_sha256"],
              "rvv_flags_delta": c.rvv_flags_delta,
              "math_sanity_worst_abs_error": report["cases"][c.name]["math_sanity_worst_abs_error"],
              "witness": c.witness,
            }
            for c in cases
          },
        },
        indent=2,
        sort_keys=True,
      )
    )
    return 0

  if args.cmd == "w5":
    # C048 / W5-03: expected bytes/flags for the eight VME kernel smoke cases are GENERATED
    # HERE (design: "expected bytes 经 oracle_main 生成嵌进场景") by replaying the declared
    # tensor equations through the sealed C047 bitwise instruction oracles. The oracle is the
    # expectation producer only -- it never grades a DUT and never reads RTL.
    import vme_kernel_scenarios as w5s

    scenario = Path(args.scenario)
    if args.write:
      report = w5s.write_scenario_files(scenario)
      print(json.dumps({"written": str(scenario), "cases": sorted(report["cases"])}, indent=2))
      return 0
    document = yaml.safe_load(scenario.read_text(encoding="utf-8"))
    report = w5s.check_scenario_pins(document)
    cases = w5s.load_cases(scenario)
    print(
      json.dumps(
        {
          "scenario": str(scenario),
          "schema": document["schema"],
          "cases": {
            c.name: {
              "kernel": c.kernel,
              "output_sha256": report["cases"][c.name]["output_sha256"],
              "vme_flags_delta": c.vme_flags_delta,
              "rvv_flags_delta": c.rvv_flags_delta,
              "vtfmm_steps": c.vtfmm_steps,
            }
            for c in cases
          },
        },
        indent=2,
        sort_keys=True,
      )
    )
    return 0

  verdict = check(args.t_id, Path(args.run_dir))
  print(canonical_json(verdict), end="")
  return 0 if verdict["t_verdict"] == "PASS" else 1


if __name__ == "__main__":
  raise SystemExit(main())
