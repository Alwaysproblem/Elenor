"""Card V4-20 host acceptance: Ex4 (`cu_n4_matmul_relu`) adapter, MLIR format, dual-slot package,
0-`<unknown>` disasm, legal in-place package build, all 6 static V4 proof rejections, and
independent pure-integer logical oracle + direct-FP32 elided-narrow contrast.
"""

from __future__ import annotations

import copy
import json
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

from hardware.coral_nexus.verification.checkers.cu_v4_example_check import (
  verify_ex4_vs_pure_matmul_and_signed_zero,
  verify_slot_disasm_zero_unknown,
)
from hardware.coral_nexus.verification.oracle.cu_v4_adapter import (
  AdapterLayoutError,
  ex4_matmul_relu_contracts,
  pack_a,
  pack_b,
  pack_y,
  unpack_a,
  unpack_b,
  unpack_y,
  verify_adapter_package_consistency,
)
from hardware.coral_nexus.verification.oracle.cu_v4_oracle import (
  BF16_MAX,
  BF16_NEG_ZERO,
  BF16_POS_ZERO,
  FLAG_NX,
  FLAG_OF,
  FLAG_UF,
  FP32_POS_ZERO,
  OracleLedger,
  bf16_from_int_quarter,
  bf16_pack,
  bf16_unpack,
  eval_logical_matmul_bf16,
  eval_logical_matmul_relu_bf16,
  eval_rvv_binary,
  eval_rvv_narrow,
  eval_vme_matmul_fp32,
)
from pipeline_validator.compiler import compile_program
from pipeline_validator.config import HardwareConfig, SimConfig
from pipeline_validator.cosim.run import REPO_ROOT
from pipeline_validator.package import PackageError
from pipeline_validator.package.binding_ir import H
from pipeline_validator.tests.test_cu_v4_source_lock_rtl import _build_custom_v4_release
from pipeline_validator.workload_ir import parse_workload_ir

_LIB_DIR = str(H / "scripts/lib")
if _LIB_DIR not in sys.path:
  sys.path.insert(0, _LIB_DIR)
import cu_kernel_build  # noqa: E402

_SCRIPTS_ROOT = str(REPO_ROOT / "scripts")
if _SCRIPTS_ROOT not in sys.path:
  sys.path.insert(0, _SCRIPTS_ROOT)
import format_mlir  # noqa: E402

_BF16_NEG_2M68 = 0x9D80  # -2^-68 (exact normal BF16)
_BF16_POS_2M68 = 0x1D80  # +2^-68 (exact normal BF16; product = -2^-136 -> C=-0.0 with UF|NX)


def _cfg_n4() -> dict[str, Any]:
  return yaml.safe_load((H / "configs/cu_c2_n4.yaml").read_bytes())


def _ex4_dual_inputs() -> tuple[tuple[bytes, bytes], tuple[bytes, bytes]]:
  """Build pure-integer asymmetric 16x32x32 Ex4 inputs with strictly disjoint flag ledgers.

  - `ctx0`: exact-BF16 positive & negative dot products in BOTH column halves + isolated
    `OVF-MUL-01` cell `(0, 0)` (`BF16_MAX * BF16_MAX` -> `+Inf`) -> exact `(vme=FLAG_OF, rvv=0)`.
  - `ctx1`: exact-BF16 positive & negative dot products in BOTH column halves + 100%-isolated
    `k=0` / `(1, 1)` signed-zero & intermediate-narrow witness (`-2^-68 * +2^-68 = -2^-136` ->
    drain `C[1,1] = -0.0 (0x8000)` with `FLAG_UF | FLAG_NX`, ReLU `Y[1,1] = +0.0 (0x0000)`) ->
    exact `(vme=0, rvv=FLAG_UF | FLAG_NX)`.
  """
  a0 = [0x0000] * (16 * 32)
  b0 = [0x0000] * (32 * 32)
  # Exact small integer/half entries at k in {2, 4, 6, 8} (rows 1..15, cols 1..31 -> exact BF16 sums).
  for k_idx in (2, 4, 6, 8):
    for r in range(1, 16):
      q = ((r * 3 + k_idx) % 5) - 2  # in {-2, -1, 0, 1, 2} quarters
      if q == 0:
        q = 2 if ((r + k_idx) & 1) == 0 else -2
      a0[r * 32 + k_idx] = bf16_from_int_quarter(q * 2)  # exact halves
    for c in range(1, 32):
      q = ((c * 7 + k_idx) % 5) - 2
      if q == 0:
        q = -2 if ((c + k_idx) & 1) == 0 else 2
      b0[k_idx * 32 + c] = bf16_from_int_quarter(q * 2)
  # Isolated OVF-MUL-01 cell (0, 0) at k=0: BF16_MAX * BF16_MAX -> +Inf (vme=FLAG_OF, rvv=0)
  a0[0 * 32 + 0] = BF16_MAX
  b0[0 * 32 + 0] = BF16_MAX

  a1 = [0x0000] * (16 * 32)
  b1 = [0x0000] * (32 * 32)
  # Keep k=0 strictly isolated to (r=1, c=1) and row 1 strictly zero for k=1..31.
  for k_idx in (2, 4, 6, 8):
    for r in range(16):
      if r == 1:
        continue
      q = ((r * 7 + k_idx + 1) % 5) - 2
      if q == 0:
        q = -2 if ((r + k_idx) & 1) == 0 else 2
      a1[r * 32 + k_idx] = bf16_from_int_quarter(q * 2)
    for c in range(32):
      q = ((c * 3 + k_idx + 2) % 5) - 2
      if q == 0:
        q = 2 if ((c + k_idx) & 1) == 0 else -2
      b1[k_idx * 32 + c] = bf16_from_int_quarter(q * 2)
  # Isolated signed-zero + intermediate-narrow witness at (r=1, c=1), k=0:
  # M[1,1] = -2^-136 (vme=0) -> C[1,1] = -0.0 (0x8000, rvv=UF|NX) -> Y[1,1] = +0.0 (0x0000)
  a1[1 * 32 + 0] = _BF16_NEG_2M68
  b1[0 * 32 + 1] = _BF16_POS_2M68
  return (bf16_pack(a0), bf16_pack(b0)), (bf16_pack(a1), bf16_pack(b1))


_INPLACE_MLIR = """\
builtin.module {
  tile.program @cu_n4_matmul_relu_inplace(%task : !nest.task, %aa : !nest.l2_buffer<32x16xbf16>,
      %bb : !nest.l2_buffer<64x16xbf16>, %yy : !nest.l2_buffer<32x16xbf16>)
      resource_contract = #tile.resources<allowed_profiles = [0],
        tile_l1_spm_bytes_per_context = 5120> {
    %av = tile.subview %aa offsets = [0, 0] sizes = [32, 16] strides = [1, 1]
      : !nest.l2_view<32x16xbf16>
    %bv = tile.subview %bb offsets = [0, 0] sizes = [64, 16] strides = [1, 1]
      : !nest.l2_view<64x16xbf16>
    %yv = tile.subview %yy offsets = [0, 0] sizes = [32, 16] strides = [1, 1]
      : !nest.l2_view<32x16xbf16>
    %a = tile.alloc shape = [32, 16] dtype = "bf16" alignment = 32 : !tile.l1_buffer<32x16xbf16>
    %b = tile.alloc shape = [64, 16] dtype = "bf16" alignment = 32 : !tile.l1_buffer<64x16xbf16>
    %y = tile.alloc shape = [32, 16] dtype = "bf16" alignment = 32 : !tile.l1_buffer<32x16xbf16>
    %zero = tile.alloc shape = [8] dtype = "i32" alignment = 32 : !tile.l1_buffer<8xi32>
    %ea = tile.load.async %av into %a : !tile.event<"load_a">
    tile.await %ea
    %eb = tile.load.async %bv into %b : !tile.event<"load_b">
    tile.await %eb
    tile.signal input_released(%task)
    %ey = tile.store.async %y into %yv : !tile.event<"store_y">
    tile.await %ey
    tile.signal output_ready(%task)
    tile.return
  }
  nest.context @cu_n4_matmul_relu_inplace_ctx(%A : !nest.global_memref<32x16xbf16>,
      %B : !nest.global_memref<64x16xbf16>, %Y : !nest.global_memref<32x16xbf16>) placement = 1
      resource_contract = #nest.context_resources<l2_mode = 0, allowed_profiles = [0],
        logical_tasks = 1, l2_spm_bytes = 8192, requested_contexts_per_tile = 1> {
    %ga = nest.subview %A offsets = [0, 0] sizes = [32, 16] strides = [1, 1]
      : !nest.global_view<32x16xbf16>
    %gb = nest.subview %B offsets = [0, 0] sizes = [64, 16] strides = [1, 1]
      : !nest.global_view<64x16xbf16>
    %gy = nest.subview %Y offsets = [0, 0] sizes = [32, 16] strides = [1, 1]
      : !nest.global_view<32x16xbf16>
    %a = nest.alloc slot = "a" role = "in" shape = [32, 16] dtype = "bf16" alignment = 256
      : !nest.l2_buffer<32x16xbf16>
    %b = nest.alloc slot = "b" role = "in" shape = [64, 16] dtype = "bf16" alignment = 256
      : !nest.l2_buffer<64x16xbf16>
    %y = nest.alloc slot = "y" role = "out" shape = [32, 16] dtype = "bf16" alignment = 256
      : !nest.l2_buffer<32x16xbf16>
    %pa = nest.dma.prefetch.async %ga into %a : !nest.event<"prefetch_a">
    %pb = nest.dma.prefetch.async %gb into %b : !nest.event<"prefetch_b">
    %tasks = nest.task.range from = 0 to = 1 : !nest.task_range
    %done, %released, %ready = nest.dispatch.tasks.async @cu_n4_matmul_relu_inplace l1_mode = 0
      tasks(%tasks) globals() bindings(%a, %b, %y) ins(%a, %b) outs(%y)
      signal_policy { input_released = #nest.aggregate<all_tasks>,
        output_ready = #nest.aggregate<all_tasks> }
      depends_on(%pa, %pb) : (!nest.event<"done">, !nest.event<"released">, !nest.event<"ready">)
    nest.release %a depends_on(%pa, %released)
    nest.release %b depends_on(%pb, %released)
    %stored = nest.dma.store.async %y into %gy depends_on(%ready) : !nest.event<"stored">
    nest.release %y depends_on(%stored)
    nest.await %stored, %done
    nest.return
  }
}
"""

_INPLACE_ASM = """\
#include "cu_n4_common.inc"

.macro EX4IP_STEP_ODD
  CU_V4_LOAD_TK2 t0,v8,v12
  CU_V4_LOAD_TK2 t1,v16,v20
  CU_V4_SELECT 2
  VTFMM_ALT 0,10,18
  CU_V4_LOAD_TK2 a1,v24,v28
  CU_V4_SELECT 3
  VTFMM_ALT 0,10,26
.endm

.macro EX4IP_STEP_EVEN
  CU_V4_LOAD_TK2 t0,v10,v14
  CU_V4_LOAD_TK2 t1,v18,v22
  CU_V4_SELECT 2
  VTFMM_ALT 0,8,16
  CU_V4_LOAD_TK2 a1,v26,v30
  CU_V4_SELECT 3
  VTFMM_ALT 0,8,24
.endm

.macro EX4IP_RELU_STRIPE
  vsetivli zero,8,e16,m1,ta,ma
  vle16.v v2,(t3)
  vsetivli zero,8,e32,m2,ta,ma
  vzext.vf2 v4,v2
  vsll.vi v6,v4,16
  vfmax.vv v10,v6,v8
  vsetivli zero,8,e16,m1,ta,ma
  vfncvtbf16.f.f.w v24,v10
  vse16.v v24,(t1)
  addi t3,t3,16
  addi t1,t1,16
.endm

CU_V4_ENTRY cu_n4_matmul_relu_inplace
  CU_V4_MOVE_SYNC 0
  CU_V4_MOVE_SYNC 1
  CU_V4_ADD_A0 t2,4096
  CN_ZERO_SCRATCH_32 t2
  CU_V4_OPEN_DUAL_CHAINS 2,3,4,0,1
  CU_V4_ADD_A0 t0,0
  CU_V4_ADD_A0 t1,1024
  CU_V4_ADD_A0 a1,2048
  CU_V4_LOAD_TK2 t0,v8,v12
  CU_V4_LOAD_TK2 t1,v16,v20
  CU_V4_SELECT 2
  VTFMM_ALT 0,8,16
  CU_V4_LOAD_TK2 a1,v24,v28
  CU_V4_SELECT 3
  VTFMM_ALT 0,8,24
  CU_V4_LOAD_TK2 t0,v10,v14
  CU_V4_LOAD_TK2 t1,v18,v22
  CU_V4_LOAD_TK2 a1,v26,v30
  li t3,7
.Lk_ex4ip:
  EX4IP_STEP_ODD
  EX4IP_STEP_EVEN
  addi t3,t3,-1
  bne t3,x0,.Lk_ex4ip
  CU_V4_SELECT 2
  VTFMM_ALT 0,10,18
  CU_V4_SELECT 3
  VTFMM_ALT 0,10,26
  CN_SIGNAL_PHASE 0
  CU_V4_DRAIN_CHAIN 0,4,3072
  CU_V4_DRAIN_CHAIN 1,5,3584
  CN_WAIT 3
  CN_WAIT 4
  CU_V4_ADD_A0 t2,4096
  vsetivli zero,8,e32,m2,ta,ma
  vle32.v v8,(t2)
  CU_V4_ADD_A0 t3,3072
  CU_V4_ADD_A0 t1,3072
  li t0,16
.Lrelu_ex4ip:
  .rept 4
    EX4IP_RELU_STRIPE
  .endr
  addi t0,t0,-1
  bne t0,x0,.Lrelu_ex4ip
  CU_V4_FINISH 5
"""


def _inplace_binding_doc() -> dict[str, Any]:
  doc = copy.deepcopy(yaml.safe_load((H / "kernels/bindings/cu_n4_matmul_relu.yaml").read_bytes()))
  doc["kernel"] = "cu_n4_matmul_relu_inplace"
  doc["manifest_kernel"]["kernel_id"] = "K-CU-N4-MATMUL-RELU-INPLACE"
  doc["manifest_kernel"]["source_node"] = "cu_n4_matmul_relu_inplace"
  doc["manifest_kernel"]["setup_policy"]["views"] = [
    {"offset": 0, "byte_length": 1024, "readable": True, "writable": True},
    {"offset": 1024, "byte_length": 2048, "readable": True, "writable": True},
    {"offset": 3072, "byte_length": 1024, "readable": True, "writable": True},
    {"offset": 4096, "byte_length": 32, "readable": True, "writable": True},
  ]
  return doc


def test_ex4_relu_dual_slot_package_disasm_mlir_and_four_way_consistency(tmp_path: Path) -> None:
  mlir_path = H / "kernels/library/cu/cu_n4_matmul_relu.mlir"
  binding_path = H / "kernels/bindings/cu_n4_matmul_relu.yaml"
  mlir_text = mlir_path.read_text(encoding="utf-8")
  assert format_mlir.format_text(mlir_text) == mlir_text

  binding_doc = yaml.safe_load(binding_path.read_bytes())
  out = tmp_path / "pkg_ex4"
  rep = cu_kernel_build.build(binding_doc, _cfg_n4(), out)
  assert rep["reload_identical"] is True

  dis = verify_slot_disasm_zero_unknown(out)
  assert dis["A"]["text_base"] == 0x0 and dis["B"]["text_base"] == 0x1000
  assert dis["A"]["unknown_count"] == 0 and dis["B"]["unknown_count"] == 0
  assert dis["A"]["nexus_csr_insns"] >= 20 and dis["B"]["nexus_csr_insns"] >= 20
  assert "vfmax.vv" in dis["A"]["disasm_text"] and "vzext.vf2" in dis["A"]["disasm_text"]
  assert "vfncvtbf16.f.f.w" in dis["A"]["disasm_text"]

  cfg = HardwareConfig()
  task = compile_program(parse_workload_ir(mlir_text), cfg, SimConfig(fidelity="runtime")).entry
  for slot in ("A", "B"):
    pkg_view = json.loads((out / slot / "package.json").read_text(encoding="utf-8"))
    cons = verify_adapter_package_consistency(
      ex4_matmul_relu_contracts(), binding_doc=binding_doc, task=task, package_view=pkg_view
    )
    assert cons["four_way_consistent"] is True

  # Swapped output halves negative on Ex4 adapter contract
  bad_pkg = copy.deepcopy(json.loads((out / "A/package.json").read_text(encoding="utf-8")))
  outs = bad_pkg["binding_manifest"]["kernels"][0]["setup_policy"]["outputs"]
  outs[0]["value_id"], outs[1]["value_id"] = outs[1]["value_id"], outs[0]["value_id"]
  with pytest.raises(AdapterLayoutError) as exc:
    verify_adapter_package_consistency(
      ex4_matmul_relu_contracts(), binding_doc=binding_doc, task=task, package_view=bad_pkg
    )
  assert exc.value.code == "ADAPTER_SWAPPED_HALVES"


def test_ex4_legal_inplace_package_and_all_six_static_proof_rejections(tmp_path: Path) -> None:
  # 1. Legal in-place ReLU passes full V4 packaging + 0-<unknown> disasm
  ip_out, _cfg_p, _cfg = _build_custom_v4_release(
    tmp_path / "legal_inplace",
    "cu_n4_matmul_relu_inplace",
    _INPLACE_MLIR,
    _INPLACE_ASM,
    _inplace_binding_doc(),
    4,
  )
  dis = verify_slot_disasm_zero_unknown(ip_out)
  assert dis["A"]["unknown_count"] == 0 and dis["B"]["unknown_count"] == 0

  # 2a. elided_intermediate_narrow_rne in policy DAG -> CU_DIRECT_FP32_PASSTHROUGH
  bad_dag_doc = copy.deepcopy(yaml.safe_load((H / "kernels/bindings/cu_n4_matmul_relu.yaml").read_bytes()))
  bad_dag_vals = bad_dag_doc["manifest_kernel"]["setup_policy"]["values"]
  # Replace widen_bf16_fp32(narrow_rne(chain_acc)) with raw chain_acc directly feeding fmax!
  bad_dag_vals[10]["in"] = [3, 9]
  with pytest.raises((cu_kernel_build.BuildError, PackageError), match=r"CU_DIRECT_FP32_PASSTHROUGH"):
    cu_kernel_build.build(bad_dag_doc, _cfg_n4(), tmp_path / "neg_elided_dag")

  # 2b. elided_intermediate_narrow_rne in assembly (vfmax.vv on raw drain v4) -> CU_DIRECT_FP32_PASSTHROUGH
  base_asm = (H / "kernels/library/cu/cu_n4_matmul_relu.S").read_text(encoding="utf-8")
  base_mlir = (H / "kernels/library/cu/cu_n4_matmul_relu.mlir").read_text(encoding="utf-8")
  base_doc = yaml.safe_load((H / "kernels/bindings/cu_n4_matmul_relu.yaml").read_bytes())
  elided_asm = base_asm.replace(
    "  CU_V4_DRAIN_CHAIN 0,4,4096\n",
    "  CU_V4_ADD_A0 t2,5120\n  vsetivli zero,8,e32,m2,ta,ma\n  vle32.v v8,(t2)\n"
    "  li t0,0\n  CU_V4_ACC_MODE\n  CU_V4_SELECT 4\n  VTMV_V_T 4,RX_T0\n"
    "  vsetivli zero,8,e32,m2,ta,ma\n  vfmax.vv v10,v4,v8\n  CU_V4_DRAIN_CHAIN 0,4,4096\n",
  )
  with pytest.raises((cu_kernel_build.BuildError, PackageError), match=r"CU_DIRECT_FP32_PASSTHROUGH"):
    _build_custom_v4_release(
      tmp_path / "neg_elided_asm", "cu_n4_matmul_relu", base_mlir, elided_asm, copy.deepcopy(base_doc), 4
    )

  # 3. inplace_overwrite_before_last_C_read -> CU_OUTPUT_ORDER ("in-place overwrite before reading C16")
  bad_ip_asm = _INPLACE_ASM.replace("  vse16.v v24,(t1)\n", "  addi t2,t1,16\n  vse16.v v24,(t2)\n")
  with pytest.raises(
    (cu_kernel_build.BuildError, PackageError), match=r"CU_OUTPUT_ORDER|in-place overwrite before reading"
  ):
    _build_custom_v4_release(
      tmp_path / "neg_inplace_overwrite",
      "cu_n4_matmul_relu_inplace",
      _INPLACE_MLIR,
      bad_ip_asm,
      _inplace_binding_doc(),
      4,
    )

  # 4. premature_output_ready (CN_SIGNAL_PHASE 1 before CN_WAIT 5) -> CU_PHASE_ORDER
  prem_asm = base_asm.replace(
    "  CU_V4_FINISH 5\n", "  CU_V4_SUBMIT 5\n  CN_SIGNAL_PHASE 1\n  CN_WAIT 5\n  CN_TASK_RET\n"
  )
  with pytest.raises(
    (cu_kernel_build.BuildError, PackageError), match=r"CU_PHASE_ORDER.*phase precedes a required terminal"
  ):
    _build_custom_v4_release(
      tmp_path / "neg_prem_ready", "cu_n4_matmul_relu", base_mlir, prem_asm, copy.deepcopy(base_doc), 4
    )

  # 5. intermediate_C_written_to_L2 (outbound MOVE targets scratch C 4096:1024) -> CU_MOVE_REGION_KIND
  c_l2_doc = copy.deepcopy(base_doc)
  c_l2_doc["manifest_kernel"]["setup_policy"]["actions"][5]["frame_offset"] = 4096
  with pytest.raises((cu_kernel_build.BuildError, PackageError), match=r"CU_MOVE_REGION_KIND|CU_OUTPUT"):
    cu_kernel_build.build(c_l2_doc, _cfg_n4(), tmp_path / "neg_c_to_l2")

  # 6. Vector mode switch error (omit e32,m2 before vzext.vf2) -> CU_VECTOR_MODE
  bad_mode_asm = base_asm.replace(
    "  vsetivli zero,8,e32,m2,ta,ma\n  vzext.vf2 v4,v2\n", "  vzext.vf2 v4,v2\n"
  )
  with pytest.raises((cu_kernel_build.BuildError, PackageError), match=r"CU_VECTOR_MODE"):
    _build_custom_v4_release(
      tmp_path / "neg_vec_mode", "cu_n4_matmul_relu", base_mlir, bad_mode_asm, copy.deepcopy(base_doc), 4
    )

  # 7. Upper-half register overlap on vfncvtbf16.f.f.w (rd=v11 in upper half of v10..v11) -> CU_VECTOR_GROUP
  bad_reg_asm = base_asm.replace(
    "  vfncvtbf16.f.f.w v24,v10\n  vse16.v v24,(t1)\n", "  vfncvtbf16.f.f.w v11,v10\n  vse16.v v11,(t1)\n"
  )
  with pytest.raises((cu_kernel_build.BuildError, PackageError), match=r"CU_VECTOR_GROUP"):
    _build_custom_v4_release(
      tmp_path / "neg_upper_half", "cu_n4_matmul_relu", base_mlir, bad_reg_asm, copy.deepcopy(base_doc), 4
    )


def test_ex4_logical_oracle_disjoint_flags_signed_zero_and_elided_narrow_contrast() -> None:
  (a0, b0), (a1, b1) = _ex4_dual_inputs()
  sched = (2,) * 16

  # Round-trip adapter check on Ex4 inputs
  assert unpack_a(pack_a(a0, m=16, k=32).physical_bytes, m=16, k=32).logical_bytes == a0
  assert unpack_b(pack_b(b0, k=32, n=32).physical_bytes, k=32, n=32).logical_bytes == b0

  led0 = OracleLedger()
  y0_log, c0_log = eval_logical_matmul_relu_bf16(a0, b0, m=16, n=32, k=32, tk_schedule=sched, ledger=led0)
  led1 = OracleLedger()
  y1_log, c1_log = eval_logical_matmul_relu_bf16(a1, b1, m=16, n=32, k=32, tk_schedule=sched, ledger=led1)

  # Strictly disjoint flag ledgers across ctx0 vs ctx1
  assert led0.as_tuple() == (FLAG_OF, 0), f"ctx0 ledger {led0.as_tuple()} != (FLAG_OF, 0)"
  assert led1.as_tuple() == (0, FLAG_UF | FLAG_NX), f"ctx1 ledger {led1.as_tuple()} != (0, UF|NX)"
  assert (led0.vme_flags & led1.vme_flags) == 0
  assert (led0.rvv_flags & led1.rvv_flags) == 0

  # Signed-zero witness at (r=1, c=1) on ctx1: C[1,1] = -0.0 (0x8000), Y[1,1] = +0.0 (0x0000)
  c1_u16 = bf16_unpack(c1_log)
  y1_u16 = bf16_unpack(y1_log)
  assert c1_u16[1 * 32 + 1] == BF16_NEG_ZERO
  assert y1_u16[1 * 32 + 1] == BF16_POS_ZERO

  # Pure-matmul distinguishability check on both contexts
  pure0 = eval_logical_matmul_bf16(a0, b0, m=16, n=32, k=32, tk_schedule=sched, ledger=OracleLedger())
  pure1 = eval_logical_matmul_bf16(a1, b1, m=16, n=32, k=32, tk_schedule=sched, ledger=OracleLedger())
  assert pure0 == c0_log and pure1 == c1_log
  d0 = verify_ex4_vs_pure_matmul_and_signed_zero(y0_log, pure0, c0_log, require_signed_zero=False)
  d1 = verify_ex4_vs_pure_matmul_and_signed_zero(y1_log, pure1, c1_log, require_signed_zero=True)
  assert d0["distinguishable_from_pure_matmul"] is True
  assert d1["signed_zero_clamped"] >= 1
  assert unpack_y(pack_y(y1_log, m=16, n=32).physical_bytes, m=16, n=32).logical_bytes == y1_log

  # Direct-FP32 elided-narrow contrast on ctx1: N(fmax(M(A, B), +0.0)) drops rvv_flags from UF|NX to 0!
  pa1 = pack_a(a1, m=16, k=32).physical_bytes
  pb1 = pack_b(b1, k=32, n=32).physical_bytes
  elided_led = OracleLedger()
  for b_blk in (0, 1):
    acc = eval_vme_matmul_fp32(
      pa1,
      pb1[b_blk * 1024 : (b_blk + 1) * 1024],
      m=16,
      n=16,
      k=32,
      a_stride=32,
      b_stride=32,
      tk_schedule=sched,
      ledger=elided_led,
    )
    for r in range(16):
      mx = eval_rvv_binary("max", acc[r], (FP32_POS_ZERO,) * 16, elided_led)
      _ = eval_rvv_narrow(mx, elided_led)
  assert elided_led.as_tuple() == (0, 0), (
    f"expected elided-narrow rvv_flags==0, got {elided_led.as_tuple()}"
  )
  assert elided_led.rvv_flags != led1.rvv_flags
