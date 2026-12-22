"""Card V4-21 host acceptance: Ex5 (`cu_n4_matmul_add_matmul`) adapter, MLIR format, dual-slot
package, 0-`<unknown>` disasm, Stage 2 local-PRELOAD package, alternate-layout/alternate-register
generalization package, all static proof rejections, and pure-integer logical oracle + elided-narrow
contrasts.
"""

from __future__ import annotations

import copy
import json
import struct
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

from hardware.coral_nexus.verification.checkers.cu_v4_example_check import verify_slot_disasm_zero_unknown
from hardware.coral_nexus.verification.oracle.cu_v4_adapter import (
  ex5_matmul_add_matmul_contracts,
  pack_a,
  pack_b,
  pack_d,
  pack_w,
  pack_y,
  unpack_a,
  unpack_b,
  unpack_d,
  unpack_w,
  unpack_y,
  verify_adapter_package_consistency,
)
from hardware.coral_nexus.verification.oracle.cu_v4_oracle import (
  BF16_HALF,
  BF16_MAX,
  BF16_NEG_ONE,
  BF16_ONE,
  FLAG_NX,
  FLAG_OF,
  OracleLedger,
  bf16_from_int_quarter,
  bf16_pack,
  bf16_unpack,
  eval_logical_matmul_add_matmul_bf16,
  eval_logical_matmul_bf16,
  eval_rvv_binary,
  eval_rvv_narrow,
  eval_rvv_widen,
  eval_vme_matmul_fp32,
)
from pipeline_validator.compiler import compile_program
from pipeline_validator.config import HardwareConfig, SimConfig
from pipeline_validator.cosim.run import REPO_ROOT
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

_BF16_2M4 = 0x3D80  # +2^-4 = 0.0625 (exact BF16)
_BF16_2M8 = 0x3B80  # +2^-8 (exact BF16; 1.0 + 2^-8 = 0x3f808000 exact RNE tie -> 1.0 + FLAG_NX)


def _cfg_n4() -> dict[str, Any]:
  return yaml.safe_load((H / "configs/cu_c2_n4.yaml").read_bytes())


def _ex5_dual_inputs() -> tuple[tuple[bytes, bytes, bytes, bytes], tuple[bytes, bytes, bytes, bytes]]:
  """Build pure-integer asymmetric 16x32x32 -> +D -> @W[32,32] Ex5 inputs with disjoint flags.

  - `ctx0`: exact small power-of-2 finite entries (`<= 8` sig bits, zero stray `NX`), asymmetric
    `T != T^T`, non-zero `D` in both halves, plus isolated Stage 2 `OVF-MUL-01` at `(m=0, k=0, n=0)`
    (`C[0,0]=0, D[0,0]=BF16_MAX -> T[0,0]=BF16_MAX`, `W[0,0]=BF16_MAX`, zeroing row 0/col 0 around
    it so zero `NV`/`NX`) -> exact `(vme=FLAG_OF, rvv=0)`.
  - `ctx1`: exact small power-of-2 finite entries (`m>=3, k>=4`, asymmetric `T != T^T`, non-zero `D`
    in both halves) plus:
      * Stage 1 `C`-narrow-elision witness at `(m=1, k2=1, n=1)`: `M(A,B)[1,1] = 1.0 + 2^-8` ->
        `C[1,1]=1.0` (`FLAG_NX`), `D[1,1]=2^-8`, `W[1,1]=1.0` -> `Y[1,1]=0x3f80` vs `0x3f81` if `C`
        narrow is elided!
      * Add `T`-narrow-elision witness at `(m=2, k2=2, n=2)`: `C[2,2]=1.0, D[2,2]=2^-8 -> T[2,2]=1.0`
        (`FLAG_NX`), `C[2,3]=2^-8, D[2,3]=0 -> T[2,3]=2^-8`, `W[2,2]=W[3,2]=1.0` -> `Y[2,2]=0x3f80`
        vs `0x3f81` if `T` narrow is elided!
    -> exact `(vme=0, rvv=FLAG_NX)`.
  """
  # --- ctx0 ---
  a0 = [0x0000] * (16 * 32)
  b0 = [0x0000] * (32 * 32)
  d0 = [0x0000] * (16 * 32)
  w0 = [0x0000] * (32 * 32)
  # Finite bulk on rows 1..15, k1 in {2, 4, 6}, k2 in 1..31, n in 1..31 (exact halves/integers).
  for k1 in (2, 4, 6):
    for m in range(1, 16):
      q = 2 if ((m * 3 + k1) % 3 == 0) else (-2 if ((m + k1) & 1) else 4)
      a0[m * 32 + k1] = bf16_from_int_quarter(q)
    for k2 in range(1, 32):
      q = -2 if ((k2 * 5 + k1) % 3 == 0) else (2 if ((k2 + k1) & 1) else 4)
      b0[k1 * 32 + k2] = bf16_from_int_quarter(q)
  for m in range(1, 16):
    for k2 in range(1, 32):
      # Asymmetric non-zero D across BOTH column halves (k2 in 1..15 and 16..31) ensuring T != T^T.
      if (m + 2 * k2) % 3 == 0:
        d0[m * 32 + k2] = BF16_HALF if m < k2 else BF16_NEG_ONE
      elif (m * 7 + k2) % 5 == 0:
        d0[m * 32 + k2] = BF16_ONE
  # Keep Stage 2 W sparse (4 non-zero k2 rows per half) so dot products stay small exact halves!
  for k2 in (2, 5, 11, 15, 16, 19, 25, 31):
    for n in range(1, 32):
      q = 2 if ((k2 * 3 + n * 7) % 4 == 0) else (-2 if ((k2 + n) & 1) else 0)
      if q != 0:
        w0[k2 * 32 + n] = bf16_from_int_quarter(q)
  # Isolated Stage 2 OVF-MUL-01 cell at (m=0, k2=0, n=0):
  d0[0 * 32 + 0] = BF16_MAX
  w0[0 * 32 + 0] = BF16_MAX

  # --- ctx1 ---
  a1 = [0x0000] * (16 * 32)
  b1 = [0x0000] * (32 * 32)
  d1 = [0x0000] * (16 * 32)
  w1 = [0x0000] * (32 * 32)
  # Finite bulk on rows 3..15, k1 in {4, 6, 8}, k2 in 4..31, n in 3..31.
  for k1 in (4, 6, 8):
    for m in range(3, 16):
      q = -2 if ((m * 7 + k1) % 3 == 0) else (4 if ((m + k1) & 1) else 2)
      a1[m * 32 + k1] = bf16_from_int_quarter(q)
    for k2 in range(4, 32):
      q = 2 if ((k2 * 7 + k1 + 1) % 3 == 0) else (-2 if ((k2 + k1) & 1) else 4)
      b1[k1 * 32 + k2] = bf16_from_int_quarter(q)
  for m in range(3, 16):
    for k2 in range(4, 32):
      if (2 * m + k2) % 3 == 0:
        d1[m * 32 + k2] = BF16_ONE if m > k2 else BF16_HALF
      elif (m * 3 + k2 * 7) % 5 == 0:
        d1[m * 32 + k2] = BF16_NEG_ONE
  for k2 in (4, 7, 13, 15, 16, 19, 23, 31):
    for n in range(3, 32):
      q = -2 if ((k2 * 5 + n * 3) % 4 == 0) else (2 if ((k2 + n) & 1) else 0)
      if q != 0:
        w1[k2 * 32 + n] = bf16_from_int_quarter(q)

  # Witness 1 (C-narrow sensitivity) at (m=1, k2=1, n=1):
  a1[1 * 32 + 0] = BF16_ONE
  a1[1 * 32 + 1] = _BF16_2M4
  b1[0 * 32 + 1] = BF16_ONE
  b1[1 * 32 + 1] = _BF16_2M4
  d1[1 * 32 + 1] = _BF16_2M8
  w1[1 * 32 + 1] = BF16_ONE

  # Witness 2 (T-narrow sensitivity) at (m=2, k2=2, n=2):
  a1[2 * 32 + 2] = BF16_ONE
  b1[2 * 32 + 2] = BF16_ONE
  b1[2 * 32 + 3] = _BF16_2M8
  d1[2 * 32 + 2] = _BF16_2M8
  w1[2 * 32 + 2] = BF16_ONE
  w1[3 * 32 + 2] = BF16_ONE

  return (
    (bf16_pack(a0), bf16_pack(b0), bf16_pack(d0), bf16_pack(w0)),
    (bf16_pack(a1), bf16_pack(b1), bf16_pack(d1), bf16_pack(w1)),
  )


def _ex5_stage2_preload_asm(*, drop_tk_half_row: bool = False) -> str:
  """Ex5 Stage 2 local-PRELOAD control (`cu_n4_common.inc` only, ELF-extracted PCs, mixed widening)."""
  tr_cols = """    .irp col,0,1,2,3,4,5,6,7,8,9,10,11,12,13,14,15
      lhu t4,2*\\col(t0)
      sh t4,32*\\col(t1)
    .endr"""
  # When `drop_tk_half_row=True`, stop blk=0 countdown at 8 rows (m=0..7) so m=8..15 (half of every
  # 32B TK row in blk=0!) is uninitialized before Stage 2 PRELOAD -> static CU_UNINITIALIZED_READ!
  blk0_trips = 8 if drop_tk_half_row else 16
  return f"""#include "cu_n4_common.inc"

.macro EX5P_STEP_ODD
  CU_V4_LOAD_TK2 t0,v8,v12
  CU_V4_LOAD_TK2 t1,v16,v20
  CU_V4_SELECT 2
  VTFMM_ALT 0,10,18
  CU_V4_LOAD_TK2 a1,v24,v28
  CU_V4_SELECT 3
  VTFMM_ALT 0,10,26
.endm

.macro EX5P_STEP_EVEN
  CU_V4_LOAD_TK2 t0,v10,v14
  CU_V4_LOAD_TK2 t1,v18,v22
  CU_V4_SELECT 2
  VTFMM_ALT 0,8,16
  CU_V4_LOAD_TK2 a1,v26,v30
  CU_V4_SELECT 3
  VTFMM_ALT 0,8,24
.endm

.macro EX5P_ADD_STRIPE wide_reg
  .irp lane,0,1,2,3,4,5,6,7
    lhu t4,2*\\lane(t1)
    slli t4,t4,16
    sw t4,4*\\lane(\\wide_reg)
  .endr
  vsetivli zero,8,e16,m1,ta,ma
  vle16.v v0,(t0)
  vsetivli zero,8,e32,m2,ta,ma
  vzext.vf2 v2,v0
  vsll.vi v2,v2,16
  vle32.v v4,(\\wide_reg)
  vfadd.vv v6,v2,v4
  vsetivli zero,8,e16,m1,ta,ma
  vfncvtbf16.f.f.w v10,v6
  vse16.v v10,(t2)
  addi t0,t0,16
  addi t1,t1,16
  addi t2,t2,16
.endm

.macro EX5P_S2_CHAIN c_act, c_ord, seed_row, mac_row, drain_row, w_off, y_off
  CU_V4_SUBMIT \\c_act
  CU_V4_ACC_MODE
  CU_V4_SELECT \\seed_row
  VTZERO 0
  CU_V4_ADD_A0 t0,9216
  CU_V4_ADD_A0 t1,\\w_off
  li t3,16
.Ls2p_\\@:
  CN_VSET_E16_M2 16
__cn_load_a_begin_\\c_ord:
  vle16.v v8,(t0)
  addi t0,t0,32
  vle16.v v12,(t0)
__cn_load_a_end_\\c_ord:
  addi t0,t0,32
__cn_load_b_begin_\\c_ord:
  vle16.v v16,(t1)
  addi t1,t1,32
  vle16.v v20,(t1)
__cn_load_b_end_\\c_ord:
  addi t1,t1,32
  CU_V4_TK2_MODE 16
  CU_V4_SELECT \\mac_row
  VTFMM_ALT 0,8,16
  addi t3,t3,-1
  bne t3,x0,.Ls2p_\\@
  CU_V4_DRAIN_CHAIN \\c_ord,\\drain_row,\\y_off
.endm

CU_V4_ENTRY cu_n4_matmul_add_matmul_s2preload
  CU_V4_MOVE_SYNC 0
  CU_V4_MOVE_SYNC 1
  CU_V4_MOVE_SYNC 2
  CU_V4_MOVE_SYNC 3
  CN_SIGNAL_PHASE 0

  CU_V4_OPEN_DUAL_CHAINS 4,5,6,0,1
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
.Lk_s1p:
  EX5P_STEP_ODD
  EX5P_STEP_EVEN
  addi t3,t3,-1
  bne t3,x0,.Lk_s1p
  CU_V4_SELECT 2
  VTFMM_ALT 0,10,18
  CU_V4_SELECT 3
  VTFMM_ALT 0,10,26
  CU_V4_DRAIN_CHAIN 0,4,7168
  CU_V4_DRAIN_CHAIN 1,5,7680
  CN_WAIT 5
  CN_WAIT 6

  CU_V4_ADD_A0 t0,7168
  CU_V4_ADD_A0 t1,3072
  CU_V4_ADD_A0 t2,8192
  CU_V4_ADD_A0 a2,10240
  CU_V4_ADD_A0 a3,10272
  li t3,32
.Ladd_s2p:
  EX5P_ADD_STRIPE a2
  EX5P_ADD_STRIPE a3
  addi t3,t3,-1
  bne t3,x0,.Ladd_s2p

  CU_V4_ADD_A0 t0,8192
  CU_V4_ADD_A0 t1,9216
  li t3,{blk0_trips}
.Ltr_s2p_0:
{tr_cols}
  addi t0,t0,32
  addi t1,t1,2
  addi t3,t3,-1
  bne t3,x0,.Ltr_s2p_0

  CU_V4_ADD_A0 t0,8704
  CU_V4_ADD_A0 t1,9728
  li t3,16
.Ltr_s2p_1:
{tr_cols}
  addi t0,t0,32
  addi t1,t1,2
  addi t3,t3,-1
  bne t3,x0,.Ltr_s2p_1

  CU_V4_SUBMIT 7
  CN_WAIT 7
  EX5P_S2_CHAIN 8,2,6,8,10,4096,6144
  EX5P_S2_CHAIN 9,3,7,9,11,5120,6656
  CN_WAIT 8
  CN_WAIT 9

  CU_V4_FINISH 10
"""


def _ex5_stage2_preload_mlir() -> str:
  text = (H / "kernels/library/cu/cu_n4_matmul_add_matmul.mlir").read_text(encoding="utf-8")
  return text.replace("@cu_n4_matmul_add_matmul_ctx", "@cu_n4_matmul_add_matmul_s2preload_ctx").replace(
    "@cu_n4_matmul_add_matmul", "@cu_n4_matmul_add_matmul_s2preload"
  )


def _ex5_stage2_preload_binding() -> dict[str, Any]:
  doc = copy.deepcopy(yaml.safe_load((H / "kernels/bindings/cu_n4_matmul_add_matmul.yaml").read_bytes()))
  doc["kernel"] = "cu_n4_matmul_add_matmul_s2preload"
  doc["manifest_kernel"]["kernel_id"] = "K-CU-N4-MATMUL-ADD-MATMUL-S2PRELOAD"
  doc["manifest_kernel"]["source_node"] = "cu_n4_matmul_add_matmul_s2preload"
  pol = doc["manifest_kernel"]["setup_policy"]
  # Whole-text views[7] (`TK`, CONCERN-4) + ELF-extracted __cn_load_{a,b}_{begin,end}_{2,3} PCs, V=9, S=3.
  pol["chains"][2].update(
    source="preload",
    slice_k=32,
    first_group=0,
    a_view=7,
    b_view=3,
    a_offset=0,
    b_offset=0,
    a_stride=32,
    b_stride=32,
    a_ref=7,
    b_ref=3,
  )
  pol["chains"][3].update(
    source="preload",
    slice_k=32,
    first_group=1,
    a_view=7,
    b_view=3,
    a_offset=0,
    b_offset=1024,
    a_stride=32,
    b_stride=32,
    a_ref=7,
    b_ref=3,
  )
  return doc


def _ex5_alt_layout_mlir() -> str:
  """Control B (`gen_matmul_rvv_matmul_alt_layout`): completely reordered Frame layout, no `wide`."""
  return """\
builtin.module {
  tile.program @cu_n4_ex5_alt_layout(%task : !nest.task, %ww : !nest.l2_buffer<64x16xbf16>,
      %dd : !nest.l2_buffer<32x16xbf16>, %bb : !nest.l2_buffer<64x16xbf16>,
      %aa : !nest.l2_buffer<32x16xbf16>, %yy : !nest.l2_buffer<32x16xbf16>)
      resource_contract = #tile.resources<allowed_profiles = [0],
        tile_l1_spm_bytes_per_context = 10240> {
    %wv = tile.subview %ww offsets = [0, 0] sizes = [64, 16] strides = [1, 1]
      : !nest.l2_view<64x16xbf16>
    %dv = tile.subview %dd offsets = [0, 0] sizes = [32, 16] strides = [1, 1]
      : !nest.l2_view<32x16xbf16>
    %bv = tile.subview %bb offsets = [0, 0] sizes = [64, 16] strides = [1, 1]
      : !nest.l2_view<64x16xbf16>
    %av = tile.subview %aa offsets = [0, 0] sizes = [32, 16] strides = [1, 1]
      : !nest.l2_view<32x16xbf16>
    %yv = tile.subview %yy offsets = [0, 0] sizes = [32, 16] strides = [1, 1]
      : !nest.l2_view<32x16xbf16>
    %w = tile.alloc shape = [64, 16] dtype = "bf16" alignment = 32 : !tile.l1_buffer<64x16xbf16>
    %d = tile.alloc shape = [32, 16] dtype = "bf16" alignment = 32 : !tile.l1_buffer<32x16xbf16>
    %b = tile.alloc shape = [64, 16] dtype = "bf16" alignment = 32 : !tile.l1_buffer<64x16xbf16>
    %a = tile.alloc shape = [32, 16] dtype = "bf16" alignment = 32 : !tile.l1_buffer<32x16xbf16>
    %y = tile.alloc shape = [32, 16] dtype = "bf16" alignment = 32 : !tile.l1_buffer<32x16xbf16>
    %t = tile.alloc shape = [32, 16] dtype = "bf16" alignment = 32 : !tile.l1_buffer<32x16xbf16>
    %tk = tile.alloc shape = [32, 16] dtype = "bf16" alignment = 32 : !tile.l1_buffer<32x16xbf16>
    %c = tile.alloc shape = [32, 16] dtype = "bf16" alignment = 32 : !tile.l1_buffer<32x16xbf16>
    %ew = tile.load.async %wv into %w : !tile.event<"load_w">
    tile.await %ew
    %ed = tile.load.async %dv into %d : !tile.event<"load_d">
    tile.await %ed
    %eb = tile.load.async %bv into %b : !tile.event<"load_b">
    tile.await %eb
    %ea = tile.load.async %av into %a : !tile.event<"load_a">
    tile.await %ea
    tile.signal input_released(%task)
    %ey = tile.store.async %y into %yv : !tile.event<"store_y">
    tile.await %ey
    tile.signal output_ready(%task)
    tile.return
  }
  nest.context @cu_n4_ex5_alt_layout_ctx(%W : !nest.global_memref<64x16xbf16>,
      %D : !nest.global_memref<32x16xbf16>, %B : !nest.global_memref<64x16xbf16>,
      %A : !nest.global_memref<32x16xbf16>, %Y : !nest.global_memref<32x16xbf16>) placement = 1
      resource_contract = #nest.context_resources<l2_mode = 0, allowed_profiles = [0],
        logical_tasks = 1, l2_spm_bytes = 16384, requested_contexts_per_tile = 1> {
    %gw = nest.subview %W offsets = [0, 0] sizes = [64, 16] strides = [1, 1]
      : !nest.global_view<64x16xbf16>
    %gd = nest.subview %D offsets = [0, 0] sizes = [32, 16] strides = [1, 1]
      : !nest.global_view<32x16xbf16>
    %gb = nest.subview %B offsets = [0, 0] sizes = [64, 16] strides = [1, 1]
      : !nest.global_view<64x16xbf16>
    %ga = nest.subview %A offsets = [0, 0] sizes = [32, 16] strides = [1, 1]
      : !nest.global_view<32x16xbf16>
    %gy = nest.subview %Y offsets = [0, 0] sizes = [32, 16] strides = [1, 1]
      : !nest.global_view<32x16xbf16>
    %w = nest.alloc slot = "w" role = "in" shape = [64, 16] dtype = "bf16" alignment = 256
      : !nest.l2_buffer<64x16xbf16>
    %d = nest.alloc slot = "d" role = "in" shape = [32, 16] dtype = "bf16" alignment = 256
      : !nest.l2_buffer<32x16xbf16>
    %b = nest.alloc slot = "b" role = "in" shape = [64, 16] dtype = "bf16" alignment = 256
      : !nest.l2_buffer<64x16xbf16>
    %a = nest.alloc slot = "a" role = "in" shape = [32, 16] dtype = "bf16" alignment = 256
      : !nest.l2_buffer<32x16xbf16>
    %y = nest.alloc slot = "y" role = "out" shape = [32, 16] dtype = "bf16" alignment = 256
      : !nest.l2_buffer<32x16xbf16>
    %pw = nest.dma.prefetch.async %gw into %w : !nest.event<"prefetch_w">
    %pd = nest.dma.prefetch.async %gd into %d : !nest.event<"prefetch_d">
    %pb = nest.dma.prefetch.async %gb into %b : !nest.event<"prefetch_b">
    %pa = nest.dma.prefetch.async %ga into %a : !nest.event<"prefetch_a">
    %tasks = nest.task.range from = 0 to = 1 : !nest.task_range
    %done, %released, %ready = nest.dispatch.tasks.async @cu_n4_ex5_alt_layout l1_mode = 0
      tasks(%tasks) globals() bindings(%w, %d, %b, %a, %y) ins(%w, %d, %b, %a) outs(%y)
      signal_policy { input_released = #nest.aggregate<all_tasks>,
        output_ready = #nest.aggregate<all_tasks> }
      depends_on(%pw, %pd, %pb, %pa)
      : (!nest.event<"done">, !nest.event<"released">, !nest.event<"ready">)
    nest.release %w depends_on(%pw, %released)
    nest.release %d depends_on(%pd, %released)
    nest.release %b depends_on(%pb, %released)
    nest.release %a depends_on(%pa, %released)
    %stored = nest.dma.store.async %y into %gy depends_on(%ready) : !nest.event<"stored">
    nest.release %y depends_on(%stored)
    nest.await %stored, %done
    nest.return
  }
}
"""


def _ex5_alt_layout_asm() -> str:
  """Control B assembly: alternate Frame offsets AND rotated scalar/vector regs across ALL stages."""
  # Frame map (10,240 B, no `wide`, all inputs & scratches reordered vs canonical Ex5):
  #   W=0:2048 (W0=0, W1=1024), D=2048:1024, B=3072:2048 (B0=3072, B1=4096), A=5120:1024,
  #   Y=6144:1024 (Y0=6144, Y1=6656), T=7168:1024, TK=8192:1024, C=9216:1024 (C0=9216, C1=9728).
  # Scalar registers rotated to s0..s5, a2..a5 (zero t0..t5); vector registers rotated across all stages!
  return """\
#include "cu_n4_common.inc"

.macro ALT_ACC_MODE
  CN_VSET_E16_M2 0
  li s4,VME_MTYPE_FP32_MAC
  li s5,VME_VTYPE_FP32_MAC
  MSETMTYPE s4,s5
  li a4,16
  MSETTN x0,a4
.endm

.macro ALT_TK2_MODE
  li s4,VME_MTYPE_BF16_TK2
  li s5,VME_VTYPE_BF16_TK2
  MSETMTYPE s4,s5
  li a4,16
  MSETTN x0,a4
.endm

.macro ALT_OPEN_DUAL phase_act, c0_act, c1_act, seed0_row, seed1_row
  CU_V4_SUBMIT \\phase_act
  CN_WAIT \\phase_act
  CU_V4_SUBMIT \\c0_act
  CU_V4_SUBMIT \\c1_act
  ALT_ACC_MODE
  CU_V4_SELECT \\seed0_row
  VTZERO 0
  CU_V4_SELECT \\seed1_row
  VTZERO 0
  ALT_TK2_MODE
.endm

.macro ALT_DRAIN chain, drain_row, dst_off
  CU_V4_ADD_A0 s1,\\dst_off
  li s0,0
  li s3,16
.Lalt_dr_\\@:
  ALT_ACC_MODE
  CU_V4_SELECT \\drain_row
  VTMV_V_T 12,8
  CN_VSET_E16_M2 16
  vfncvtbf16.f.f.w v28,v12
  vse16.v v28,(s1)
  addi s1,s1,32
  addi s0,s0,1
  addi s3,s3,-1
  bne s3,x0,.Lalt_dr_\\@
  CU_V4_CHAIN_END \\chain
.endm

.macro ALT_DUAL_MATMUL left_off, r0_off, r1_off, m0_row, m1_row
  CU_V4_ADD_A0 s0,\\left_off
  CU_V4_ADD_A0 s1,\\r0_off
  CU_V4_ADD_A0 s2,\\r1_off
  li s3,16
.Lalt_k_\\@:
  vle16.v v0,(s0)
  addi a5,s0,32
  vle16.v v4,(a5)
  addi s0,s0,64
  vle16.v v16,(s1)
  addi a5,s1,32
  vle16.v v20,(a5)
  addi s1,s1,64
  CU_V4_SELECT \\m0_row
  VTFMM_ALT 0,0,16
  vle16.v v24,(s2)
  addi a5,s2,32
  vle16.v v28,(a5)
  addi s2,s2,64
  CU_V4_SELECT \\m1_row
  VTFMM_ALT 0,0,24
  addi s3,s3,-1
  bne s3,x0,.Lalt_k_\\@
.endm

CU_V4_ENTRY cu_n4_ex5_alt_layout
  CU_V4_MOVE_SYNC 0
  CU_V4_MOVE_SYNC 1
  CU_V4_MOVE_SYNC 2
  CU_V4_MOVE_SYNC 3
  CN_SIGNAL_PHASE 0

  /* Phase 0 / Stage 1: A@5120 @ B@3072 -> C@9216 */
  ALT_OPEN_DUAL 4,5,6,0,1
  ALT_DUAL_MATMUL 5120,3072,4096,2,3
  ALT_DRAIN 0,4,9216
  ALT_DRAIN 1,5,9728
  CN_WAIT 5
  CN_WAIT 6

  /* Pure vzext.vf2 + vsll.vi 16 RVV Add (no wide buffer) using v12..v22 & s0..s3 */
  CU_V4_ADD_A0 s0,9216
  CU_V4_ADD_A0 s1,2048
  CU_V4_ADD_A0 s2,7168
  li s3,64
.Lalt_add:
  vsetivli zero,8,e16,m1,ta,ma
  vle16.v v12,(s0)
  vle16.v v13,(s1)
  vsetivli zero,8,e32,m2,ta,ma
  vzext.vf2 v14,v12
  vzext.vf2 v16,v13
  vsll.vi v14,v14,16
  vsll.vi v16,v16,16
  vfadd.vv v18,v14,v16
  vsetivli zero,8,e16,m1,ta,ma
  vfncvtbf16.f.f.w v22,v18
  vse16.v v22,(s2)
  addi s0,s0,16
  addi s1,s1,16
  addi s2,s2,16
  addi s3,s3,-1
  bne s3,x0,.Lalt_add

  /* Scalar transpose T@7168 -> TK@8192 using a2, a3, s3, s4 */
  .irp blk,0,1
    CU_V4_ADD_A0 a2,(7168+512*\\blk)
    CU_V4_ADD_A0 a3,(8192+512*\\blk)
    li s3,16
.Lalt_tr_\\blk:
    .irp col,0,1,2,3,4,5,6,7,8,9,10,11,12,13,14,15
      lhu s4,2*\\col(a2)
      sh s4,32*\\col(a3)
    .endr
    addi a2,a2,32
    addi a3,a3,2
    addi s3,s3,-1
    bne s3,x0,.Lalt_tr_\\blk
  .endr

  /* Phase 1 / Stage 2: TK@8192 @ W@0 -> Y@6144 */
  ALT_OPEN_DUAL 7,8,9,6,7
  ALT_DUAL_MATMUL 8192,0,1024,8,9
  ALT_DRAIN 2,10,6144
  ALT_DRAIN 3,11,6656
  CN_WAIT 8
  CN_WAIT 9

  CU_V4_FINISH 10
"""


def _ex5_alt_layout_binding() -> dict[str, Any]:
  """Control B binding: reordered bindings (`W=0, D=1, B=2, A=3, Y=4`), no `wide`, 10,240 B Frame."""
  return {
    "schema": "cn_binding/v1",
    "kernel": "cu_n4_ex5_alt_layout",
    "layout": ["A", "B"],
    "numeric_profile_id": "w3_bf16_fp32_rod_v1",
    "target": "cu_c2_n4",
    "patch_mask": [],
    "manifest_kernel": {
      "entry_class": "cu_frame",
      "kernel_id": "K-CU-N4-EX5-ALT-LAYOUT",
      "kernel_version": 1,
      "source_node": "cu_n4_ex5_alt_layout",
      "ins": [
        {
          "handle": "w",
          "external": "W",
          "actual_view": "l1:0",
          "shape": [64, 16],
          "dtype": "bf16",
          "layout": "contiguous",
          "permission": "r",
          "alias": None,
        },
        {
          "handle": "d",
          "external": "D",
          "actual_view": "l1:1",
          "shape": [32, 16],
          "dtype": "bf16",
          "layout": "contiguous",
          "permission": "r",
          "alias": None,
        },
        {
          "handle": "b",
          "external": "B",
          "actual_view": "l1:2",
          "shape": [64, 16],
          "dtype": "bf16",
          "layout": "contiguous",
          "permission": "r",
          "alias": None,
        },
        {
          "handle": "a",
          "external": "A",
          "actual_view": "l1:3",
          "shape": [32, 16],
          "dtype": "bf16",
          "layout": "contiguous",
          "permission": "r",
          "alias": None,
        },
      ],
      "outs": [
        {
          "handle": "y",
          "external": "Y",
          "actual_view": "l1:4",
          "shape": [32, 16],
          "dtype": "bf16",
          "layout": "contiguous",
          "permission": "w",
          "alias": None,
        }
      ],
      "setup_policy": {
        "schema": "cn_cu_setup_policy/v4",
        "task_pairs": 2,
        "actions": [
          {
            "kind": "move",
            "carrier": "static_index",
            "binding": 0,
            "direction": "l2_to_frame",
            "l2_offset": 0,
            "frame_offset": 0,
            "byte_length": 2048,
            "event": 0,
          },
          {
            "kind": "move",
            "carrier": "static_index",
            "binding": 1,
            "direction": "l2_to_frame",
            "l2_offset": 0,
            "frame_offset": 2048,
            "byte_length": 1024,
            "event": 1,
          },
          {
            "kind": "move",
            "carrier": "static_index",
            "binding": 2,
            "direction": "l2_to_frame",
            "l2_offset": 0,
            "frame_offset": 3072,
            "byte_length": 2048,
            "event": 2,
          },
          {
            "kind": "move",
            "carrier": "static_index",
            "binding": 3,
            "direction": "l2_to_frame",
            "l2_offset": 0,
            "frame_offset": 5120,
            "byte_length": 1024,
            "event": 3,
          },
          {"kind": "phase", "instances": 2, "event": 4},
          {"kind": "chain", "logical_slot": 0, "bank": 0, "event": 5},
          {"kind": "chain", "logical_slot": 1, "bank": 0, "event": 6},
          {"kind": "phase", "instances": 2, "event": 7},
          {"kind": "chain", "logical_slot": 0, "bank": 0, "event": 8},
          {"kind": "chain", "logical_slot": 1, "bank": 0, "event": 9},
          {
            "kind": "move",
            "carrier": "static_index",
            "binding": 4,
            "direction": "frame_to_l2",
            "l2_offset": 0,
            "frame_offset": 6144,
            "byte_length": 1024,
            "event": 10,
          },
        ],
        "events": [
          {"after": []},
          {"after": []},
          {"after": []},
          {"after": []},
          {"after": [2, 3]},
          {"after": [4]},
          {"after": [4]},
          {"after": [0, 1, 5, 6]},
          {"after": [7]},
          {"after": [7]},
          {"after": [8, 9]},
        ],
        "operations": [
          {"chain": 0, "step": "seed", "mode": "FP32-MAC"},
          {"chain": 1, "step": "seed", "mode": "FP32-MAC"},
          {"chain": 0, "step": "mac", "mode": "BF16-MAC-TK2"},
          {"chain": 1, "step": "mac", "mode": "BF16-MAC-TK2"},
          {"chain": 0, "step": "drain", "mode": "FP32-MAC"},
          {"chain": 1, "step": "drain", "mode": "FP32-MAC"},
          {"chain": 2, "step": "seed", "mode": "FP32-MAC"},
          {"chain": 3, "step": "seed", "mode": "FP32-MAC"},
          {"chain": 2, "step": "mac", "mode": "BF16-MAC-TK2"},
          {"chain": 3, "step": "mac", "mode": "BF16-MAC-TK2"},
          {"chain": 2, "step": "drain", "mode": "FP32-MAC"},
          {"chain": 3, "step": "drain", "mode": "FP32-MAC"},
        ],
        "views": [
          {"offset": 0, "byte_length": 2048, "readable": True, "writable": True},
          {"offset": 2048, "byte_length": 1024, "readable": True, "writable": True},
          {"offset": 3072, "byte_length": 2048, "readable": True, "writable": True},
          {"offset": 5120, "byte_length": 1024, "readable": True, "writable": True},
          {"offset": 6144, "byte_length": 1024, "readable": True, "writable": True},
          {"offset": 7168, "byte_length": 1024, "readable": True, "writable": True},
          {"offset": 8192, "byte_length": 1024, "readable": True, "writable": True},
          {"offset": 9216, "byte_length": 1024, "readable": True, "writable": True},
        ],
        "chains": [
          {
            "phase": 0,
            "source": "vrf",
            "family": "reference",
            "m": 16,
            "n": 16,
            "k": 32,
            "m_mask": 65535,
            "n_mask": 65535,
          },
          {
            "phase": 0,
            "source": "vrf",
            "family": "reference",
            "m": 16,
            "n": 16,
            "k": 32,
            "m_mask": 65535,
            "n_mask": 65535,
          },
          {
            "phase": 1,
            "source": "vrf",
            "family": "reference",
            "m": 16,
            "n": 16,
            "k": 32,
            "m_mask": 65535,
            "n_mask": 65535,
          },
          {
            "phase": 1,
            "source": "vrf",
            "family": "reference",
            "m": 16,
            "n": 16,
            "k": 32,
            "m_mask": 65535,
            "n_mask": 65535,
          },
        ],
        "values": [
          {
            "op": "binding_in",
            "binding": 3,
            "offset": 0,
            "byte_length": 1024,
            "dtype": "bf16",
            "shape": [32, 16],
            "layout": "k_major",
          },
          {
            "op": "binding_in",
            "binding": 2,
            "offset": 0,
            "byte_length": 1024,
            "dtype": "bf16",
            "shape": [32, 16],
            "layout": "k_major",
          },
          {
            "op": "binding_in",
            "binding": 2,
            "offset": 1024,
            "byte_length": 1024,
            "dtype": "bf16",
            "shape": [32, 16],
            "layout": "k_major",
          },
          {
            "op": "binding_in",
            "binding": 1,
            "offset": 0,
            "byte_length": 512,
            "dtype": "bf16",
            "shape": [16, 16],
            "layout": "contiguous_row_major",
          },
          {
            "op": "binding_in",
            "binding": 1,
            "offset": 512,
            "byte_length": 512,
            "dtype": "bf16",
            "shape": [16, 16],
            "layout": "contiguous_row_major",
          },
          {
            "op": "binding_in",
            "binding": 0,
            "offset": 0,
            "byte_length": 1024,
            "dtype": "bf16",
            "shape": [32, 16],
            "layout": "k_major",
          },
          {
            "op": "binding_in",
            "binding": 0,
            "offset": 1024,
            "byte_length": 1024,
            "dtype": "bf16",
            "shape": [32, 16],
            "layout": "k_major",
          },
          {"op": "chain_acc", "chain": 0, "occurrence": 0},
          {"op": "narrow_rne", "in": [7]},
          {"op": "chain_acc", "chain": 1, "occurrence": 0},
          {"op": "narrow_rne", "in": [9]},
          {"op": "widen_bf16_fp32", "in": [8]},
          {"op": "widen_bf16_fp32", "in": [3]},
          {"op": "fadd", "in": [11, 12]},
          {"op": "narrow_rne", "in": [13]},
          {"op": "widen_bf16_fp32", "in": [10]},
          {"op": "widen_bf16_fp32", "in": [4]},
          {"op": "fadd", "in": [15, 16]},
          {"op": "narrow_rne", "in": [17]},
          {"op": "transpose", "in": [14]},
          {"op": "transpose", "in": [18]},
          {"op": "concat", "in": [19, 20], "axis": 0},
          {"op": "chain_acc", "chain": 2, "occurrence": 0},
          {"op": "narrow_rne", "in": [22]},
          {"op": "chain_acc", "chain": 3, "occurrence": 0},
          {"op": "narrow_rne", "in": [24]},
        ],
        "chain_inputs": [
          {"a": 0, "b": 1, "a_src": "external", "b_src": "external"},
          {"a": 0, "b": 2, "a_src": "external", "b_src": "external"},
          {"a": 21, "b": 5, "a_src": "local", "b_src": "external"},
          {"a": 21, "b": 6, "a_src": "local", "b_src": "external"},
        ],
        "outputs": [
          {
            "binding": 4,
            "l2_offset": 0,
            "byte_length": 512,
            "dtype": "bf16",
            "layout": "contiguous_row_major",
            "shape": [16, 16],
            "value_id": 23,
          },
          {
            "binding": 4,
            "l2_offset": 512,
            "byte_length": 512,
            "dtype": "bf16",
            "layout": "contiguous_row_major",
            "shape": [16, 16],
            "value_id": 25,
          },
        ],
        "last_use": {"mode": "final_matrix_wait", "final_phase": 1, "wait_events": [8, 9]},
      },
    },
  }


def test_ex5_dual_slot_package_disasm_mlir_and_four_way_consistency(tmp_path: Path) -> None:
  mlir_path = H / "kernels/library/cu/cu_n4_matmul_add_matmul.mlir"
  binding_path = H / "kernels/bindings/cu_n4_matmul_add_matmul.yaml"
  mlir_text = mlir_path.read_text(encoding="utf-8")
  assert format_mlir.format_text(mlir_text) == mlir_text

  binding_doc = yaml.safe_load(binding_path.read_bytes())
  out = tmp_path / "pkg_ex5"
  rep = cu_kernel_build.build(binding_doc, _cfg_n4(), out)
  assert rep["reload_identical"] is True

  dis = verify_slot_disasm_zero_unknown(out)
  assert dis["A"]["text_base"] == 0x0 and dis["B"]["text_base"] == 0x1000
  assert dis["A"]["unknown_count"] == 0 and dis["B"]["unknown_count"] == 0
  assert dis["A"]["nexus_csr_insns"] >= 40 and dis["B"]["nexus_csr_insns"] >= 40

  freeze = json.loads((out / "slot_freeze.json").read_text(encoding="utf-8"))
  assert freeze["bank_capacity"]["frame_live_bytes_per_context"] == 10304
  assert freeze["bank_capacity"]["frame_reservation_bytes_per_context"] == 11264
  assert all(s["text_bytes"] <= 4096 for s in freeze["slots"])

  task = compile_program(
    parse_workload_ir(mlir_text), HardwareConfig(), SimConfig(fidelity="runtime")
  ).entry
  for slot in ("A", "B"):
    pkg_view = json.loads((out / slot / "package.json").read_text(encoding="utf-8"))
    res = verify_adapter_package_consistency(
      ex5_matmul_add_matmul_contracts(), binding_doc=binding_doc, task=task, package_view=pkg_view
    )
    assert res["four_way_consistent"] is True
    assert res["checked_bindings"] == ["A", "B", "D", "W", "Y"]
    assert res["checked_segments"] == 9


def test_ex5_stage2_preload_and_alt_layout_packages_and_all_static_rejections(tmp_path: Path) -> None:
  # 1. Stage 2 local-PRELOAD control package (ELF-extracted PCs, whole-text views[7], V=9, S=3)
  rel_p, _, _ = _build_custom_v4_release(
    tmp_path / "s2preload",
    "cu_n4_matmul_add_matmul_s2preload",
    _ex5_stage2_preload_mlir(),
    _ex5_stage2_preload_asm(),
    _ex5_stage2_preload_binding(),
    4,
  )
  dis_p = verify_slot_disasm_zero_unknown(rel_p)
  assert dis_p["A"]["unknown_count"] == 0 and dis_p["B"]["unknown_count"] == 0
  pkg_a = json.loads((rel_p / "A/package.json").read_text(encoding="utf-8"))
  pkg_b = json.loads((rel_p / "B/package.json").read_text(encoding="utf-8"))
  pol_a = pkg_a["binding_manifest"]["kernels"][0]["setup_policy"]
  pol_b = pkg_b["binding_manifest"]["kernels"][0]["setup_policy"]
  assert len(pol_a["views"]) == 9
  assert int(dis_p["B"]["text_base"]) == int(dis_p["A"]["text_base"]) + 0x1000
  for ch_i in (2, 3):
    assert pol_b["chains"][ch_i]["load_a_begin"] == pol_a["chains"][ch_i]["load_a_begin"] > 0
    assert pol_b["chains"][ch_i]["load_b_begin"] == pol_a["chains"][ch_i]["load_b_begin"] > 0

  # 2. Control B: alt-layout + alt-register-allocation package (`frame_bytes = 10,240 B`, no `wide`)
  rel_alt, _, _ = _build_custom_v4_release(
    tmp_path / "alt_layout",
    "cu_n4_ex5_alt_layout",
    _ex5_alt_layout_mlir(),
    _ex5_alt_layout_asm(),
    _ex5_alt_layout_binding(),
    4,
  )
  dis_alt = verify_slot_disasm_zero_unknown(rel_alt)
  assert dis_alt["A"]["unknown_count"] == 0 and dis_alt["B"]["unknown_count"] == 0
  alt_freeze = json.loads((rel_alt / "slot_freeze.json").read_text(encoding="utf-8"))
  assert alt_freeze["bank_capacity"]["frame_reservation_bytes_per_context"] == 10240

  # 3. All static proof rejections (Plan §5.3 / §7.1 / cu_v4_traceability.yaml)
  base_mlir = (H / "kernels/library/cu/cu_n4_matmul_add_matmul.mlir").read_text(encoding="utf-8")
  base_asm = (H / "kernels/library/cu/cu_n4_matmul_add_matmul.S").read_text(encoding="utf-8")
  base_bind = yaml.safe_load((H / "kernels/bindings/cu_n4_matmul_add_matmul.yaml").read_bytes())

  # 3a. wrong_tk_sh_transpose_offset: swap one `sh` destination stride (`32*\col` -> wrong slot)
  bad_tr_asm = base_asm.replace("sh t4,32*\\col(t1)", "sh t4,32*(15-\\col)(t1)", 1)
  with pytest.raises(
    cu_kernel_build.BuildError, match=r"CU_OUTPUT_ORDER|CU_OUTPUT_VALUE|CU_DATA_PROVENANCE|CU_VALUE"
  ):
    _build_custom_v4_release(
      tmp_path / "bad_tr", "cu_n4_matmul_add_matmul", base_mlir, bad_tr_asm, copy.deepcopy(base_bind), 4
    )

  # 3b. skipped_vfadd: store widened C directly (`v2`) instead of `vfadd.vv v6,v2,v4`
  bad_add_asm = base_asm.replace("vfadd.vv v6,v2,v4\n", "").replace(
    "vfncvtbf16.f.f.w v10,v6", "vfncvtbf16.f.f.w v10,v2"
  )
  with pytest.raises(
    cu_kernel_build.BuildError, match=r"CU_OUTPUT_ORDER|CU_OUTPUT_VALUE|CU_DATA_PROVENANCE|CU_VALUE"
  ):
    _build_custom_v4_release(
      tmp_path / "bad_add", "cu_n4_matmul_add_matmul", base_mlir, bad_add_asm, copy.deepcopy(base_bind), 4
    )

  # 3c. intermediate_C_T_TK_external_move: outbound MOVE from scratch C (7168) to L2
  bad_c_out = copy.deepcopy(base_bind)
  bad_c_out["manifest_kernel"]["setup_policy"]["actions"][10]["frame_offset"] = 7168
  with pytest.raises(cu_kernel_build.BuildError, match=r"CU_MOVE_RANGE|CU_MOVE_REGION_KIND|CU_OUTPUT"):
    _build_custom_v4_release(
      tmp_path / "bad_c_out", "cu_n4_matmul_add_matmul", base_mlir, base_asm, bad_c_out, 4
    )

  # 3d. early_w1_release_between_phases: last_use.final_phase=0, wait_events=[5, 6]
  bad_lu = copy.deepcopy(base_bind)
  bad_lu["manifest_kernel"]["setup_policy"]["last_use"] = {
    "mode": "final_matrix_wait",
    "final_phase": 0,
    "wait_events": [5, 6],
  }
  with pytest.raises(cu_kernel_build.BuildError, match=r"CU_LAST_USE|CU_PHASE_ORDER|CU_MATRIX_LOCKED"):
    _build_custom_v4_release(tmp_path / "bad_lu", "cu_n4_matmul_add_matmul", base_mlir, base_asm, bad_lu, 4)

  # 3e. same_phase_reopen_after_stage1_end: chains 2 & 3 claim phase 0 after END 0/1 & WAIT 5/6
  bad_reopen_bind = copy.deepcopy(base_bind)
  bad_reopen_bind["manifest_kernel"]["setup_policy"]["chains"][2]["phase"] = 0
  bad_reopen_bind["manifest_kernel"]["setup_policy"]["chains"][3]["phase"] = 0
  with pytest.raises(
    cu_kernel_build.BuildError, match=r"CU_UNUSED_PHASE|CU_PHASE|CU_CHAIN|CU_POLICY|CU_SETUP"
  ):
    _build_custom_v4_release(
      tmp_path / "bad_reopen", "cu_n4_matmul_add_matmul", base_mlir, base_asm, bad_reopen_bind, 4
    )

  # 3f. stage2_read_before_stage1_wait: move `CN_WAIT 5; CN_WAIT 6` AFTER Add loop
  bad_wait_asm = base_asm.replace("  CN_WAIT 5\n  CN_WAIT 6\n", "", 1).replace(
    "  /* Phase 1 / Stage 2:", "  CN_WAIT 5\n  CN_WAIT 6\n  /* Phase 1 / Stage 2:", 1
  )
  with pytest.raises(
    cu_kernel_build.BuildError, match=r"CU_CHAIN|CU_WAIT|CU_DATA_PROVENANCE|CU_UNINITIALIZED|CU_ORDER"
  ):
    _build_custom_v4_release(
      tmp_path / "bad_wait", "cu_n4_matmul_add_matmul", base_mlir, bad_wait_asm, copy.deepcopy(base_bind), 4
    )

  # 3g. elided_intermediate_narrow_rne: direct FP32 DAG skipping C's or T's narrow_rne
  bad_narrow_c = copy.deepcopy(base_bind)
  bad_narrow_c["manifest_kernel"]["setup_policy"]["values"][11] = {"op": "copy", "in": [7]}
  with pytest.raises(
    cu_kernel_build.BuildError, match=r"CU_DIRECT_FP32_PASSTHROUGH|CU_VALUE|CU_POLICY|CU_SETUP"
  ):
    _build_custom_v4_release(
      tmp_path / "bad_nc", "cu_n4_matmul_add_matmul", base_mlir, base_asm, bad_narrow_c, 4
    )

  bad_narrow_t = copy.deepcopy(base_bind)
  bad_narrow_t["manifest_kernel"]["setup_policy"]["values"][14] = {"op": "copy", "in": [13]}
  bad_narrow_t["manifest_kernel"]["setup_policy"]["values"][18] = {"op": "copy", "in": [17]}
  with pytest.raises(
    cu_kernel_build.BuildError,
    match=r"CU_DIRECT_FP32_PASSTHROUGH|CU_OUTPUT_SHAPE|CU_CHAIN_INPUT|CU_VALUE|CU_POLICY|CU_SETUP",
  ):
    _build_custom_v4_release(
      tmp_path / "bad_nt", "cu_n4_matmul_add_matmul", base_mlir, base_asm, bad_narrow_t, 4
    )

  # 3h. half_line_missing_marks_ready (BLOCKER-2 static): drop m=8..15 sh writes of TK blk=0 before PRELOAD
  with pytest.raises(
    cu_kernel_build.BuildError, match=r"CU_UNINITIALIZED_READ|CU_OUTPUT_ORDER|CU_DATA_PROVENANCE|CU_OPERAND"
  ):
    _build_custom_v4_release(
      tmp_path / "bad_half_tk",
      "cu_n4_matmul_add_matmul_s2preload",
      _ex5_stage2_preload_mlir(),
      _ex5_stage2_preload_asm(drop_tk_half_row=True),
      _ex5_stage2_preload_binding(),
      4,
    )

  # 3i. dropped_fanout_consumer: Stage 2 Chain 3 reads raw A (0) instead of shared TK (21)
  bad_fanout = copy.deepcopy(base_bind)
  bad_fanout["manifest_kernel"]["setup_policy"]["chain_inputs"][3]["a"] = 0
  bad_fanout["manifest_kernel"]["setup_policy"]["chain_inputs"][3]["a_src"] = "external"
  with pytest.raises(
    cu_kernel_build.BuildError, match=r"CU_OUTPUT_ORDER|CU_OUTPUT_VALUE|CU_MATRIX_INPUT|CU_DATA_PROVENANCE"
  ):
    _build_custom_v4_release(
      tmp_path / "bad_fanout", "cu_n4_matmul_add_matmul", base_mlir, base_asm, bad_fanout, 4
    )


def test_ex5_logical_oracle_disjoint_flags_adapter_roundtrip_and_dual_elision_contrasts() -> None:
  (a0, b0, d0, w0), (a1, b1, d1, w1) = _ex5_dual_inputs()

  # 1. Exact adapter roundtrip for all 5 Ex5 tensors (A, B, D, W, Y)
  led0 = OracleLedger()
  res0 = eval_logical_matmul_add_matmul_bf16(a0, b0, d0, w0, ledger=led0)
  led1 = OracleLedger()
  res1 = eval_logical_matmul_add_matmul_bf16(a1, b1, d1, w1, ledger=led1)

  # Strictly disjoint dual-context flag ledgers (CONCERN-5):
  assert led0.as_tuple() == (FLAG_OF, 0), f"ctx0 expected (FLAG_OF, 0), got {led0.as_tuple()}"
  assert led1.as_tuple() == (0, FLAG_NX), f"ctx1 expected (0, FLAG_NX), got {led1.as_tuple()}"
  assert res0["Y"] != res1["Y"]
  assert res0["T"] != res0["TK"] and res1["T"] != res1["TK"]

  for a_b, b_b, d_b, w_b, res in ((a0, b0, d0, w0, res0), (a1, b1, d1, w1, res1)):
    assert unpack_a(pack_a(a_b, m=16, k=32).physical_bytes, m=16, k=32).logical_bytes == a_b
    assert unpack_b(pack_b(b_b, k=32, n=32).physical_bytes, k=32, n=32).logical_bytes == b_b
    assert unpack_d(pack_d(d_b, m=16, n=32).physical_bytes, m=16, n=32).logical_bytes == d_b
    assert unpack_w(pack_w(w_b, k=32, n=32).physical_bytes, k=32, n=32).logical_bytes == w_b
    assert unpack_y(pack_y(res["Y"], m=16, n=32).physical_bytes, m=16, n=32).logical_bytes == res["Y"]

  # 2. Skipped Add changes Y in BOTH column halves for both contexts:
  for _a_b, _b_b, w_b, res in ((a0, b0, w0, res0), (a1, b1, w1, res1)):
    y_no_add = eval_logical_matmul_bf16(
      res["C"], w_b, m=16, n=32, k=32, tk_schedule=(2,) * 16, ledger=OracleLedger()
    )
    y_ref_u16 = bf16_unpack(res["Y"])
    y_na_u16 = bf16_unpack(y_no_add)
    diff_h0 = sum(1 for r in range(16) for c in range(16) if y_ref_u16[r * 32 + c] != y_na_u16[r * 32 + c])
    diff_h1 = sum(
      1 for r in range(16) for c in range(16, 32) if y_ref_u16[r * 32 + c] != y_na_u16[r * 32 + c]
    )
    assert diff_h0 >= 1 and diff_h1 >= 1

  # 3. Direct-FP32 elided-narrow contrasts on ctx1 (BOTH Y_elided_C != Y_ref AND Y_elided_T != Y_ref)
  a1_p = pack_a(a1, m=16, k=32).physical_bytes
  b1_p = pack_b(b1, k=32, n=32).physical_bytes
  d1_u16 = bf16_unpack(d1)
  w1_u16 = bf16_unpack(w1)
  c1_fp32_h0 = eval_vme_matmul_fp32(
    a1_p,
    b1_p[:1024],
    m=16,
    n=16,
    k=32,
    a_stride=32,
    b_stride=32,
    tk_schedule=(2,) * 16,
    ledger=OracleLedger(),
  )
  # 3a. Elide C narrow at (m=1, k2=1): FP32 (1.0 + 2^-8) + W(D[1,1]=2^-8) = 1.0 + 2^-7 -> 0x3f81
  t11_elided_c = eval_rvv_narrow(
    eval_rvv_binary("add", (c1_fp32_h0[1][1],), eval_rvv_widen((d1_u16[1 * 32 + 1],)), OracleLedger()),
    OracleLedger(),
  )[0]
  t1_elided_c = list(bf16_unpack(res1["T"]))
  t1_elided_c[1 * 32 + 1] = t11_elided_c
  y1_elided_c = eval_logical_matmul_bf16(
    bf16_pack(t1_elided_c), w1, m=16, n=32, k=32, tk_schedule=(2,) * 16, ledger=OracleLedger()
  )
  assert y1_elided_c != res1["Y"]
  assert struct.unpack_from("<H", res1["Y"], 2 * (1 * 32 + 1))[0] == 0x3F80
  assert struct.unpack_from("<H", y1_elided_c, 2 * (1 * 32 + 1))[0] == 0x3F81

  # 3b. Elide T narrow at (m=2, k2=2): FP32 (1.0 + 2^-8)*1.0 + 2^-8*1.0 = 1.0 + 2^-7 -> 0x3f81
  c22_u16 = struct.unpack_from("<H", res1["C"], 2 * (2 * 32 + 2))[0]
  t22_fp32 = eval_rvv_binary(
    "add", eval_rvv_widen((c22_u16,)), eval_rvv_widen((d1_u16[2 * 32 + 2],)), OracleLedger()
  )[0]
  t23_fp32 = eval_rvv_widen((struct.unpack_from("<H", res1["T"], 2 * (2 * 32 + 3))[0],))[0]
  w22_fp32 = eval_rvv_widen((w1_u16[2 * 32 + 2],))[0]
  w32_fp32 = eval_rvv_widen((w1_u16[3 * 32 + 2],))[0]
  prod0 = eval_rvv_binary("mul", (t22_fp32,), (w22_fp32,), OracleLedger())[0]
  prod1 = eval_rvv_binary("mul", (t23_fp32,), (w32_fp32,), OracleLedger())[0]
  y22_elided_t = eval_rvv_narrow(
    eval_rvv_binary("add", (prod0,), (prod1,), OracleLedger()), OracleLedger()
  )[0]
  assert struct.unpack_from("<H", res1["Y"], 2 * (2 * 32 + 2))[0] == 0x3F80
  assert y22_elided_t == 0x3F81
