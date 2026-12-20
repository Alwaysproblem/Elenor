"""Card V4-12 acceptance: independent first_group ∈ {0, 1} & rotating operand-store reuse (P1-03 · CU-06).

Covers:
1. Host checker & rotation contracts (`v4_validate_operand_group`, `v4_check_cross_chain_group_overlap`
   incl. `adjacent_edges_LM_then_MD_stitched` negative control, `v4_check_group_rotation_sequence`,
   and `v4_operand_plan` invalid first_group refusal controls).
2. Live N=1 RTL long-K (`K=64, slice_k=32`, 2 slices): legacy `first_group=0` (`0 -> 1`) AND inverted
   `first_group=1` (`1 -> 0`) with bit-exact BF16 output/flags and N=1 `stall_and_am` group verification.
3. Live N=4 and N=2 RTL 3-block rotating on ONE physical instance (`0 -> 1 -> 0` AND inverted
   `1 -> 0 -> 1`), rotating AM banks `0 -> 1 -> 0` with early `C2` PRELOAD strictly before
   `C2 CHAIN_OPEN` (zero 3rd AM bank, bit-exact outputs/flags, `max_group_generation >= 2`,
   same-edge cross-chain L/M & triple L(C2) ∩ M(C1) ∩ D(C0)).
4. Live N=4 RTL delayed consume / VMERT backpressure (`hold_consume`) proving early `C2` stalls
   cleanly without corrupting `C0`'s live group.
5. Live N=4 RTL Ex5 stage-2 PRELOAD with `c3.first_group == 1` (`ctx0` and `dual`).
"""

from __future__ import annotations

import copy
import ctypes
import json
import shutil
from typing import Any

import pytest

from hardware.coral_nexus.verification.checkers import (
  cu_pipeline_check,
  cu_v4_regrade,
)
from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError
from hardware.coral_nexus.verification.checkers.cu_regrade import CuExpected
from pipeline_validator.cosim import cu_capture
from pipeline_validator.cosim.cu_execution import compile_cu
from pipeline_validator.cosim.rtl_backend import RtlTileBackend
from pipeline_validator.cosim.run import (
  REPO_ROOT,
  _fault_records,
  _residual_pending,
  drive_group,
)
from pipeline_validator.memory.byte_store import ByteStore
from pipeline_validator.package.binding_ir import PackageError
from pipeline_validator.package.cu_operand import (
  v4_check_group_rotation_sequence,
  v4_operand_group,
  v4_operand_plan,
)
from pipeline_validator.package.cu_policy_contract import V4_SCHEMA
from pipeline_validator.tests.test_cu_v4_package_build import _ex5_asm, _ex5_binding, _ex5_mlir
from pipeline_validator.tests.test_cu_v4_source_lock_rtl import (
  _build_custom_v4_release,
  _ex5_oracle,
  _make_bf16_matrix,
  _matmul_bf16_ref,
  _run_v4_scenario,
  _v4_lib_and_receipt,
  requires_v4_builds,
)

# ---------------------------------------------------------------------------
# 1. Host-always checker, package rotation, and negative-control tests
# ---------------------------------------------------------------------------


def _synthetic_v4_rot_policy(first_groups: tuple[int, int, int]) -> dict[str, Any]:
  pol = copy.deepcopy(_rot3_binding("syn", 4, first_groups=first_groups)["manifest_kernel"]["setup_policy"])
  for idx, ch in enumerate(pol["chains"]):
    base_pc = 16 + idx * 32
    ch["load_a_begin"] = base_pc
    ch["load_a_end"] = base_pc + 8
    ch["load_b_begin"] = base_pc + 8
    ch["load_b_end"] = base_pc + 16
  return pol


def test_v4_12_host_checker_and_rotation_contracts() -> None:
  # 1. Exact formula (first_group + slice_index) mod 2 across slices 0..7.
  for fg in (0, 1):
    for s in range(8):
      assert v4_operand_group(fg, s) == ((fg + s) & 1)
  with pytest.raises(PackageError, match="CU_OPERAND_GROUP"):
    v4_operand_group(2, 0)

  # 2. v4_validate_operand_group positive & group_forced_to_slice_mod_2 refusal.
  pol_010 = _synthetic_v4_rot_policy((0, 1, 0))
  pol_101 = _synthetic_v4_rot_policy((1, 0, 1))
  assert cu_pipeline_check.v4_validate_operand_group(pol_010, chain=1, slice_index=0, operand_group=1) == 1
  assert cu_pipeline_check.v4_validate_operand_group(pol_101, chain=0, slice_index=0, operand_group=1) == 1
  assert cu_pipeline_check.v4_validate_operand_group(pol_101, chain=0, slice_index=1, operand_group=0) == 0
  with pytest.raises(CaptureError, match="operand_group"):
    cu_pipeline_check.v4_validate_operand_group(pol_010, chain=1, slice_index=0, operand_group=0)

  # 3. v4_check_group_rotation_sequence on 0->1->0 and inverted 1->0->1.
  rot_010 = v4_check_group_rotation_sequence(pol_010)
  assert [r["first_group"] for r in rot_010] == [0, 1, 0]
  assert [r["alternates_with_prev"] for r in rot_010] == [False, True, True]
  rot_101 = v4_check_group_rotation_sequence(pol_101)
  assert [r["first_group"] for r in rot_101] == [1, 0, 1]
  assert [r["alternates_with_prev"] for r in rot_101] == [False, True, True]
  with pytest.raises(PackageError, match="CU_RANGE"):
    v4_check_group_rotation_sequence(pol_010, [99])

  # 4. v4_operand_plan rejects preload first_group=2 and vrf first_group=1.
  bad_fg2 = copy.deepcopy(pol_010)
  bad_fg2["chains"][0]["first_group"] = 2
  with pytest.raises(PackageError, match="CU_OPERAND_GROUP"):
    v4_operand_plan(bad_fg2)
  bad_vrf = copy.deepcopy(pol_010)
  bad_vrf["chains"][0] = {
    "phase": 0, "source": "vrf", "family": "reference", "m": 16, "n": 16, "k": 32, "first_group": 1,
  }
  with pytest.raises(PackageError, match="CU_OPERAND_GROUP"):
    v4_operand_plan(bad_vrf)

  # 5. Long-K (K=64, slice_k=32) inverted first_group=1 yields group_period=(1, 0) & last_group=0.
  lk_pol = copy.deepcopy(_longk_n1_binding("syn_lk", first_group=1)["manifest_kernel"]["setup_policy"])
  lk_pol["chains"][0].update({"load_a_begin": 16, "load_a_end": 24, "load_b_begin": 24, "load_b_end": 32})
  lk_plan = v4_operand_plan(lk_pol)["chains"][0]
  assert (
    lk_plan["slice_count"], lk_plan["first_group"], lk_plan["last_group"], lk_plan["group_period"]
  ) == (2, 1, 0, (1, 0))

  # 6. v4_check_cross_chain_group_overlap: positive 0->1->0 & 1->0->1 triple + early C2 preload.
  for pol, (g0, g1, g2) in ((pol_010, (0, 1, 0)), (pol_101, (1, 0, 1))):
    rows = [
      {
        "edge": 10, "instance": 0,
        "entries": [{"stage": "chain_open", "logical_chain": 0}],
        "L": [{"block": 0, "operand_group": g0, "fragment": {"slice_index": 0, "group_generation": 1}}],
      },
      {
        "edge": 20, "instance": 0,
        "entries": [{"stage": "chain_open", "logical_chain": 1}],
        "L": [{"block": 1, "operand_group": g1, "fragment": {"slice_index": 0, "group_generation": 1}}],
      },
      {
        "edge": 30, "instance": 0,
        "L": [{"block": 2, "operand_group": g2, "fragment": {"slice_index": 0, "group_generation": 2}}],
        "compute": [{"valid_lanes": 16, "block": 1, "operand_group": g1, "slice_index": 0}],
        "D": [{"logical_chain": 0}],
      },
      {
        "edge": 40, "instance": 0,
        "entries": [{"stage": "chain_open", "logical_chain": 2}],
      },
    ]
    res = cu_pipeline_check.v4_check_cross_chain_group_overlap(
      pol, rows, require_cross_chain_lm=True, require_triple=True
    )
    assert res["observed_groups_by_chain"] == {0: [g0], 1: [g1], 2: [g2]}
    assert res["early_preload_chains"] == [2]
    assert res["cross_chain_lm_edges"] == [30]
    assert res["triple_lmd_edges"] == [30]
    assert res["max_group_generation"][f"inst0_g{g0}"] == 2

  # 7. Negative control: adjacent_edges_LM_then_MD_stitched MUST be rejected!
  stitched_rows = [
    {
      "edge": 100, "instance": 0,
      "L": [{"block": 2, "operand_group": 0, "fragment": {"slice_index": 0, "group_generation": 2}}],
      "compute": [{"valid_lanes": 16, "block": 1, "operand_group": 1, "slice_index": 0}],
      "D": [],
    },
    {
      "edge": 101, "instance": 0,
      "L": [],
      "compute": [{"valid_lanes": 16, "block": 1, "operand_group": 1, "slice_index": 0}],
      "D": [{"logical_chain": 0}],
    },
  ]
  with pytest.raises(CaptureError, match="adjacent_edges_LM_then_MD_stitched"):
    cu_pipeline_check.v4_check_cross_chain_group_overlap(
      pol_010, stitched_rows, require_cross_chain_lm=True, require_triple=True
    )

  # 8. Negative control: non-monotonic group_generation regression MUST be rejected!
  regressed_rows = [
    {
      "edge": 10, "instance": 0,
      "L": [{"block": 0, "operand_group": 0, "fragment": {"slice_index": 0, "group_generation": 2}}],
    },
    {
      "edge": 11, "instance": 0,
      "L": [{"block": 2, "operand_group": 0, "fragment": {"slice_index": 0, "group_generation": 1}}],
    },
  ]
  with pytest.raises(CaptureError, match="group_generation regressed"):
    cu_pipeline_check.v4_check_cross_chain_group_overlap(pol_010, regressed_rows)


# ---------------------------------------------------------------------------
# 2. Custom V4 kernels: N=1 long-K (2 slices) & 3-block rotating (0->1->0 / 1->0->1)
# ---------------------------------------------------------------------------


def _bf16_ab_y_mlir(name: str, *, a_rows: int, y_rows: int, l1_bytes: int, l2_bytes: int) -> str:
  return f"""builtin.module {{
  tile.program @{name}(%task : !nest.task,
      %aa : !nest.l2_buffer<{a_rows}x16xbf16>,
      %bb : !nest.l2_buffer<{a_rows}x16xbf16>,
      %yy : !nest.l2_buffer<{y_rows}x16xbf16>)
      resource_contract = #tile.resources<allowed_profiles = [0],
        tile_l1_spm_bytes_per_context = {l1_bytes}> {{
    %av = tile.subview %aa offsets = [0, 0] sizes = [{a_rows}, 16] strides = [1, 1]
      : !nest.l2_view<{a_rows}x16xbf16>
    %bv = tile.subview %bb offsets = [0, 0] sizes = [{a_rows}, 16] strides = [1, 1]
      : !nest.l2_view<{a_rows}x16xbf16>
    %yv = tile.subview %yy offsets = [0, 0] sizes = [{y_rows}, 16] strides = [1, 1]
      : !nest.l2_view<{y_rows}x16xbf16>
    %a = tile.alloc shape = [{a_rows}, 16] dtype = "bf16" alignment = 32 : !tile.l1_buffer<{a_rows}x16xbf16>
    %b = tile.alloc shape = [{a_rows}, 16] dtype = "bf16" alignment = 32 : !tile.l1_buffer<{a_rows}x16xbf16>
    %y = tile.alloc shape = [{y_rows}, 16] dtype = "bf16" alignment = 32 : !tile.l1_buffer<{y_rows}x16xbf16>
    %ea = tile.load.async %av into %a : !tile.event<"load_a">
    tile.await %ea
    %eb = tile.load.async %bv into %b : !tile.event<"load_b">
    tile.await %eb
    tile.signal input_released(%task)
    %ey = tile.store.async %y into %yv : !tile.event<"store_y">
    tile.await %ey
    tile.signal output_ready(%task)
    tile.return
  }}
  nest.context @{name}_ctx(
      %A : !nest.global_memref<{a_rows}x16xbf16>,
      %B : !nest.global_memref<{a_rows}x16xbf16>,
      %Y : !nest.global_memref<{y_rows}x16xbf16>) placement = 1
      resource_contract = #nest.context_resources<l2_mode = 0, allowed_profiles = [0],
        logical_tasks = 1, l2_spm_bytes = {l2_bytes}, requested_contexts_per_tile = 1> {{
    %ga = nest.subview %A offsets = [0, 0] sizes = [{a_rows}, 16] strides = [1, 1]
      : !nest.global_view<{a_rows}x16xbf16>
    %gb = nest.subview %B offsets = [0, 0] sizes = [{a_rows}, 16] strides = [1, 1]
      : !nest.global_view<{a_rows}x16xbf16>
    %gy = nest.subview %Y offsets = [0, 0] sizes = [{y_rows}, 16] strides = [1, 1]
      : !nest.global_view<{y_rows}x16xbf16>
    %a = nest.alloc slot = "a" role = "in" shape = [{a_rows}, 16] dtype = "bf16"
      alignment = 256 : !nest.l2_buffer<{a_rows}x16xbf16>
    %b = nest.alloc slot = "b" role = "in" shape = [{a_rows}, 16] dtype = "bf16"
      alignment = 256 : !nest.l2_buffer<{a_rows}x16xbf16>
    %y = nest.alloc slot = "y" role = "out" shape = [{y_rows}, 16] dtype = "bf16"
      alignment = 256 : !nest.l2_buffer<{y_rows}x16xbf16>
    %pa = nest.dma.prefetch.async %ga into %a : !nest.event<"pa">
    %pb = nest.dma.prefetch.async %gb into %b : !nest.event<"pb">
    %tasks = nest.task.range from = 0 to = 1 : !nest.task_range
    %done, %released, %ready = nest.dispatch.tasks.async @{name} l1_mode = 0
      tasks(%tasks) globals() bindings(%a, %b, %y) ins(%a, %b) outs(%y)
      signal_policy {{ input_released = #nest.aggregate<all_tasks>,
        output_ready = #nest.aggregate<all_tasks> }}
      depends_on(%pa, %pb) : (!nest.event<"done">, !nest.event<"released">, !nest.event<"ready">)
    nest.release %a depends_on(%pa, %released)
    nest.release %b depends_on(%pb, %released)
    %stored = nest.dma.store.async %y into %gy depends_on(%ready) : !nest.event<"stored">
    nest.release %y depends_on(%stored)
    nest.await %stored, %done
    nest.return
  }}
}}
"""


def _longk_n1_mlir(name: str) -> str:
  return _bf16_ab_y_mlir(name, a_rows=64, y_rows=16, l1_bytes=8192, l2_bytes=16384)


def _longk_n1_asm(name: str) -> str:
  return f"""/* V4-12 N=1 long-K (K=64, slice_k=32, 2 slices) preload kernel. */
#include "cu_fuse.inc"
#include "cu_multi.inc"

  CU_BEGIN {name}
  CU_SUBMIT 2
  CN_WAIT 2
  CU_SUBMIT 3

  CU_ACC_MODE
__cn_op_begin_0:
  VTZERO 0
__cn_op_end_0:

  mv t0,a0
  li t1,2048
  add t1,a0,t1
  li t3,32
.Lkloop:
  CN_VSET_E16_M2 16
__cn_load_a_begin_0:
  vle16.v v8,(t0)
  addi t0,t0,32
  vle16.v v12,(t0)
__cn_load_a_end_0:
  addi t0,t0,32
__cn_load_b_begin_0:
  vle16.v v16,(t1)
  addi t1,t1,32
  vle16.v v20,(t1)
__cn_load_b_end_0:
  addi t1,t1,32
  CU_TK2_MODE 16
__cn_op_begin_1:
  VTFMM_ALT 0,8,16
__cn_op_end_1:
  addi t3,t3,-1
  bne t3,x0,.Lkloop

  li t1,4096
  add t1,a0,t1
  li t0,0
  li t3,16
.Ldr:
  CU_ACC_MODE
__cn_op_begin_2:
  VTMV_V_T 4,RX_T0
__cn_op_end_2:
  CN_VSET_E16_M2 16
  vfncvtbf16.f.f.w v24,v4
  vse16.v v24,(t1)
  addi t1,t1,32
  addi t0,t0,1
  addi t3,t3,-1
  bne t3,x0,.Ldr
  csrrwi x0,CN_CSR_NEXUS_CU_CHAIN_END,0
  CN_WAIT 3
  CN_SIGNAL_PHASE 0
  CU_FINISH 4
"""


def _longk_n1_binding(name: str, *, first_group: int) -> dict[str, Any]:
  return {
    "schema": "cn_binding/v1",
    "kernel": name,
    "layout": ["A", "B"],
    "numeric_profile_id": "w3_bf16_fp32_rod_v1",
    "target": "cu_c2_n1",
    "patch_mask": [],
    "manifest_kernel": {
      "entry_class": "cu_frame",
      "kernel_id": f"K-V4-12-{name.upper()}",
      "kernel_version": 1,
      "source_node": f"{name}_0",
      "ins": [
        {
          "handle": "a", "external": "A", "actual_view": "l1:0", "shape": [64, 16],
          "dtype": "bf16", "layout": "contiguous", "permission": "r", "alias": None,
        },
        {
          "handle": "b", "external": "B", "actual_view": "l1:1", "shape": [64, 16],
          "dtype": "bf16", "layout": "contiguous", "permission": "r", "alias": None,
        },
      ],
      "outs": [
        {
          "handle": "y", "external": "Y", "actual_view": "l1:2", "shape": [16, 16],
          "dtype": "bf16", "layout": "contiguous", "permission": "w", "alias": None,
        }
      ],
      "setup_policy": {
        "schema": V4_SCHEMA,
        "task_pairs": 1,
        "actions": [
          {
            "kind": "move", "carrier": "static_index", "binding": 0, "direction": "l2_to_frame",
            "l2_offset": 0, "frame_offset": 0, "byte_length": 2048, "event": 0,
          },
          {
            "kind": "move", "carrier": "static_index", "binding": 1, "direction": "l2_to_frame",
            "l2_offset": 0, "frame_offset": 2048, "byte_length": 2048, "event": 1,
          },
          {"kind": "phase", "instances": 1, "event": 2},
          {"kind": "chain", "logical_slot": 0, "bank": 0, "event": 3},
          {
            "kind": "move", "carrier": "static_index", "binding": 2, "direction": "frame_to_l2",
            "l2_offset": 0, "frame_offset": 4096, "byte_length": 512, "event": 4,
          },
        ],
        "events": [
          {"after": []},
          {"after": []},
          {"after": [0, 1]},
          {"after": [2]},
          {"after": [3]},
        ],
        "operations": [
          {"chain": 0, "step": "seed", "mode": "FP32-MAC"},
          {"chain": 0, "step": "mac", "mode": "BF16-MAC-TK2"},
          {"chain": 0, "step": "drain", "mode": "FP32-MAC"},
        ],
        "views": [
          {"offset": 0, "byte_length": 2048, "readable": True, "writable": True},
          {"offset": 2048, "byte_length": 2048, "readable": True, "writable": True},
          {"offset": 4096, "byte_length": 512, "readable": True, "writable": True},
        ],
        "chains": [
          {
            "phase": 0, "source": "preload", "family": "reference", "m": 16, "n": 16, "k": 64,
            "m_mask": 0xFFFF, "n_mask": 0xFFFF, "slice_k": 32, "first_group": first_group,
            "a_view": 0, "b_view": 1, "a_offset": 0, "b_offset": 0, "a_stride": 32, "b_stride": 32,
            "a_ref": 0, "b_ref": 1,
          }
        ],
        "values": [
          {
            "op": "binding_in", "binding": 0, "offset": 0, "byte_length": 2048,
            "dtype": "bf16", "shape": [64, 16], "layout": "k_major",
          },
          {
            "op": "binding_in", "binding": 1, "offset": 0, "byte_length": 2048,
            "dtype": "bf16", "shape": [64, 16], "layout": "k_major",
          },
          {"op": "chain_acc", "chain": 0, "occurrence": 0},
          {"op": "narrow_rne", "in": [2]},
        ],
        "chain_inputs": [{"a_src": "external", "a": 0, "b_src": "external", "b": 1}],
        "outputs": [
          {
            "binding": 2, "l2_offset": 0, "byte_length": 512, "value_id": 3,
            "dtype": "bf16", "shape": [16, 16], "layout": "contiguous_row_major",
          }
        ],
        "last_use": {"mode": "whole_task"},
      },
    },
  }


def _rot3_mlir(name: str) -> str:
  return _bf16_ab_y_mlir(name, a_rows=96, y_rows=48, l1_bytes=12288, l2_bytes=16384)


def _rot3_asm(name: str) -> str:
  return f"""/* V4-12 3-block rotating PRELOAD kernel (0->1->0 or 1->0->1) on ONE physical instance.
 * Frame layout:
 *   A0@0,    A1@1024, A2@2048  (view 0: 3072B)
 *   B0@3072, B1@4096, B2@5120  (view 1: 3072B)
 *   Y0@6144, Y1@6656, Y2@7168  (view 2: 1536B)
 * Pipeline loop overlaps D(C0 on AM0) + M(C1 on AM1, group fg1) + early L(C2 into freed group fg0)
 * STRICTLY BEFORE C2 CHAIN_OPEN (CU_SUBMIT 9), with zero 3rd AM bank! */
#include "cu_fuse.inc"
#include "cu_multi.inc"

.section .text._start,"ax",@progbits
.option norvc
.globl {name}
.globl _start
_start:
{name}:
  /* Load all 6 input blocks in pairs to respect inbound MOVE credits, then open Phase 0. */
  CU_SUBMIT 0
  CU_SUBMIT 1
  CN_WAIT 0
  CN_WAIT 1
  CU_SUBMIT 4
  CU_SUBMIT 5
  CN_WAIT 4
  CN_WAIT 5
  CU_SUBMIT 7
  CU_SUBMIT 8
  CN_WAIT 7
  CN_WAIT 8
  CU_SUBMIT 2
  CN_WAIT 2

  /* Open C0 (bank 0) and C1 (bank 1) only; C2 is NOT opened yet! */
  CU_SUBMIT 3
  CU_SUBMIT 6
  CU_ACC_MODE
  CU_SELECT 0
  VTZERO 0
  CU_SELECT 3
  VTZERO 0

  /* Run all 16 TK2 pairs of C0 on AM0 (operand group fg0). */
  mv s0,a0
  li s1,3072
  add s1,a0,s1
  li t3,16
.Lc0_loop:
  CN_VSET_E16_M2 16
__cn_load_a_begin_0:
  vle16.v v8,(s0)
  addi s0,s0,32
  vle16.v v12,(s0)
__cn_load_a_end_0:
  addi s0,s0,32
__cn_load_b_begin_0:
  vle16.v v16,(s1)
  addi s1,s1,32
  vle16.v v20,(s1)
__cn_load_b_end_0:
  addi s1,s1,32
  CU_TK2_MODE 16
  CU_SELECT 1
  VTFMM_ALT 0,8,16
  addi t3,t3,-1
  bne t3,x0,.Lc0_loop

  /* Simultaneous 3-way pipeline loop (16 iterations):
   *   - D(C0): drain AM0 row t0 -> Y0 (uses v24..v29)
   *   - M(C1): preload & compute C1 pair on AM1, group fg1 (uses v8..v23)
   *   - L(C2): EARLY preload C2 pair into freed group fg0 BEFORE C2 CHAIN_OPEN (uses v0..v7) */
  li s0,1024
  add s0,a0,s0
  li s1,4096
  add s1,a0,s1
  li s2,2048
  add s2,a0,s2
  li s3,5120
  add s3,a0,s3
  li t1,6144
  add t1,a0,t1
  li t0,0
  li t3,16
.Lpipe_loop:
  /* 1) C1 preload (fills group fg1) */
  CN_VSET_E16_M2 16
__cn_load_a_begin_1:
  vle16.v v8,(s0)
  addi s0,s0,32
  vle16.v v12,(s0)
__cn_load_a_end_1:
  addi s0,s0,32
__cn_load_b_begin_1:
  vle16.v v16,(s1)
  addi s1,s1,32
  vle16.v v20,(s1)
__cn_load_b_end_1:
  addi s1,s1,32

  /* 2) Launch C0 AM0 drain (D -> AM0), set TK2 mode once, issue early C2 A-side preload
   *    (L -> freed group fg0, strictly before C2 CHAIN_OPEN), IMMEDIATELY launch C1 MAC
   *    (M -> AM1, group fg1) while C2 A-side L writes are committing, then issue C2 B-side
   *    preload so L(C2), M(C1), and D(C0) overlap on the exact same DUT edges! */
  CU_ACC_MODE
  CU_SELECT 2
  VTMV_V_T 8,RX_T0
  CN_VSET_E16_M2 16
  CU_TK2_MODE 16
__cn_load_a_begin_2:
  vle16.v v0,(s2)
  addi s2,s2,32
  vle16.v v4,(s2)
__cn_load_a_end_2:
  addi s2,s2,32
  CU_SELECT 4
  VTFMM_ALT 0,8,16
__cn_load_b_begin_2:
  vle16.v v24,(s3)
  addi s3,s3,32
  vle16.v v28,(s3)
__cn_load_b_end_2:
  addi s3,s3,32

  /* 3) Narrow & store C0 drained row t0 -> Y0 */
  CN_VSET_E16_M2 16
  vfncvtbf16.f.f.w v16,v8
  vse16.v v16,(t1)
  addi t1,t1,32
  addi t0,t0,1
  addi t3,t3,-1
  bne t3,x0,.Lpipe_loop

  /* All 6 input blocks have now been read! */
  CN_SIGNAL_PHASE 0

  /* Close C0 and wait for AM0 release before reopening AM0 for C2. */
  csrrwi x0,CN_CSR_NEXUS_CU_CHAIN_END,0
  CN_WAIT 3

  /* NOW open C2 (bank 0) and seed AM0; all 16 pairs of C2 are already preloaded in group fg0! */
  CU_SUBMIT 9
  CU_ACC_MODE
  CU_SELECT 6
  VTZERO 0

  /* Interleave C2 compute (AM0, consuming preloaded group fg0) with C1 drain (AM1 -> Y1). */
  li t1,6656
  add t1,a0,t1
  li t0,0
  li t3,16
.Lc2_and_c1dr:
  CU_TK2_MODE 16
  CU_SELECT 7
  VTFMM_ALT 0,0,24
  CU_ACC_MODE
  CU_SELECT 5
  VTMV_V_T 8,RX_T0
  CN_VSET_E16_M2 16
  vfncvtbf16.f.f.w v16,v8
  vse16.v v16,(t1)
  addi t1,t1,32
  addi t0,t0,1
  addi t3,t3,-1
  bne t3,x0,.Lc2_and_c1dr

  csrrwi x0,CN_CSR_NEXUS_CU_CHAIN_END,1
  CN_WAIT 6

  /* Drain C2 (AM0 -> Y2). */
  li t1,7168
  add t1,a0,t1
  li t0,0
  li t3,16
.Lc2_dr:
  CU_ACC_MODE
  CU_SELECT 8
  VTMV_V_T 8,RX_T0
  CN_VSET_E16_M2 16
  vfncvtbf16.f.f.w v16,v8
  vse16.v v16,(t1)
  addi t1,t1,32
  addi t0,t0,1
  addi t3,t3,-1
  bne t3,x0,.Lc2_dr

  csrrwi x0,CN_CSR_NEXUS_CU_CHAIN_END,2
  CN_WAIT 9
  CU_FINISH 10
"""


def _rot3_binding(name: str, n: int, *, first_groups: tuple[int, int, int]) -> dict[str, Any]:
  fg0, fg1, fg2 = first_groups
  return {
    "schema": "cn_binding/v1",
    "kernel": name,
    "layout": ["A", "B"],
    "numeric_profile_id": "w3_bf16_fp32_rod_v1",
    "target": f"cu_c2_n{n}",
    "patch_mask": [],
    "manifest_kernel": {
      "entry_class": "cu_frame",
      "kernel_id": f"K-V4-12-{name.upper()}",
      "kernel_version": 1,
      "source_node": f"{name}_0",
      "ins": [
        {
          "handle": "a", "external": "A", "actual_view": "l1:0", "shape": [96, 16],
          "dtype": "bf16", "layout": "contiguous", "permission": "r", "alias": None,
        },
        {
          "handle": "b", "external": "B", "actual_view": "l1:1", "shape": [96, 16],
          "dtype": "bf16", "layout": "contiguous", "permission": "r", "alias": None,
        },
      ],
      "outs": [
        {
          "handle": "y", "external": "Y", "actual_view": "l1:2", "shape": [48, 16],
          "dtype": "bf16", "layout": "contiguous", "permission": "w", "alias": None,
        }
      ],
      "setup_policy": {
        "schema": V4_SCHEMA,
        "task_pairs": 1,
        "actions": [
          {
            "kind": "move", "carrier": "static_index", "binding": 0, "direction": "l2_to_frame",
            "l2_offset": 0, "frame_offset": 0, "byte_length": 1024, "event": 0,
          },
          {
            "kind": "move", "carrier": "static_index", "binding": 1, "direction": "l2_to_frame",
            "l2_offset": 0, "frame_offset": 3072, "byte_length": 1024, "event": 1,
          },
          {"kind": "phase", "instances": 1, "event": 2},
          {"kind": "chain", "logical_slot": 0, "bank": 0, "event": 3},
          {
            "kind": "move", "carrier": "static_index", "binding": 0, "direction": "l2_to_frame",
            "l2_offset": 1024, "frame_offset": 1024, "byte_length": 1024, "event": 4,
          },
          {
            "kind": "move", "carrier": "static_index", "binding": 1, "direction": "l2_to_frame",
            "l2_offset": 1024, "frame_offset": 4096, "byte_length": 1024, "event": 5,
          },
          {"kind": "chain", "logical_slot": 0, "bank": 1, "event": 6},
          {
            "kind": "move", "carrier": "static_index", "binding": 0, "direction": "l2_to_frame",
            "l2_offset": 2048, "frame_offset": 2048, "byte_length": 1024, "event": 7,
          },
          {
            "kind": "move", "carrier": "static_index", "binding": 1, "direction": "l2_to_frame",
            "l2_offset": 2048, "frame_offset": 5120, "byte_length": 1024, "event": 8,
          },
          {"kind": "chain", "logical_slot": 0, "bank": 0, "event": 9},
          {
            "kind": "move", "carrier": "static_index", "binding": 2, "direction": "frame_to_l2",
            "l2_offset": 0, "frame_offset": 6144, "byte_length": 1536, "event": 10,
          },
        ],
        "events": [
          {"after": []},
          {"after": []},
          {"after": [0, 1, 4, 5, 7, 8]},
          {"after": [2]},
          {"after": []},
          {"after": []},
          {"after": [2]},
          {"after": []},
          {"after": []},
          {"after": [2, 3]},
          {"after": [3, 6, 9]},
        ],
        "operations": [
          {"chain": 0, "step": "seed", "mode": "FP32-MAC"},
          {"chain": 0, "step": "mac", "mode": "BF16-MAC-TK2"},
          {"chain": 0, "step": "drain", "mode": "FP32-MAC"},
          {"chain": 1, "step": "seed", "mode": "FP32-MAC"},
          {"chain": 1, "step": "mac", "mode": "BF16-MAC-TK2"},
          {"chain": 1, "step": "drain", "mode": "FP32-MAC"},
          {"chain": 2, "step": "seed", "mode": "FP32-MAC"},
          {"chain": 2, "step": "mac", "mode": "BF16-MAC-TK2"},
          {"chain": 2, "step": "drain", "mode": "FP32-MAC"},
        ],
        "views": [
          {"offset": 0, "byte_length": 3072, "readable": True, "writable": True},
          {"offset": 3072, "byte_length": 3072, "readable": True, "writable": True},
          {"offset": 6144, "byte_length": 1536, "readable": True, "writable": True},
        ],
        "chains": [
          {
            "phase": 0, "source": "preload", "family": "reference", "m": 16, "n": 16, "k": 32,
            "m_mask": 0xFFFF, "n_mask": 0xFFFF, "slice_k": 32, "first_group": fg0,
            "a_view": 0, "b_view": 1, "a_offset": 0, "b_offset": 0, "a_stride": 32, "b_stride": 32,
            "a_ref": 0, "b_ref": 1,
          },
          {
            "phase": 0, "source": "preload", "family": "reference", "m": 16, "n": 16, "k": 32,
            "m_mask": 0xFFFF, "n_mask": 0xFFFF, "slice_k": 32, "first_group": fg1,
            "a_view": 0, "b_view": 1, "a_offset": 1024, "b_offset": 1024,
            "a_stride": 32, "b_stride": 32, "a_ref": 4, "b_ref": 5,
          },
          {
            "phase": 0, "source": "preload", "family": "reference", "m": 16, "n": 16, "k": 32,
            "m_mask": 0xFFFF, "n_mask": 0xFFFF, "slice_k": 32, "first_group": fg2,
            "a_view": 0, "b_view": 1, "a_offset": 2048, "b_offset": 2048,
            "a_stride": 32, "b_stride": 32, "a_ref": 7, "b_ref": 8,
          },
        ],
        "values": [
          {
            "op": "binding_in", "binding": 0, "offset": 0, "byte_length": 1024,
            "dtype": "bf16", "shape": [32, 16], "layout": "k_major",
          },
          {
            "op": "binding_in", "binding": 1, "offset": 0, "byte_length": 1024,
            "dtype": "bf16", "shape": [32, 16], "layout": "k_major",
          },
          {
            "op": "binding_in", "binding": 0, "offset": 1024, "byte_length": 1024,
            "dtype": "bf16", "shape": [32, 16], "layout": "k_major",
          },
          {
            "op": "binding_in", "binding": 1, "offset": 1024, "byte_length": 1024,
            "dtype": "bf16", "shape": [32, 16], "layout": "k_major",
          },
          {
            "op": "binding_in", "binding": 0, "offset": 2048, "byte_length": 1024,
            "dtype": "bf16", "shape": [32, 16], "layout": "k_major",
          },
          {
            "op": "binding_in", "binding": 1, "offset": 2048, "byte_length": 1024,
            "dtype": "bf16", "shape": [32, 16], "layout": "k_major",
          },
          {"op": "chain_acc", "chain": 0, "occurrence": 0},
          {"op": "narrow_rne", "in": [6]},
          {"op": "chain_acc", "chain": 1, "occurrence": 0},
          {"op": "narrow_rne", "in": [8]},
          {"op": "chain_acc", "chain": 2, "occurrence": 0},
          {"op": "narrow_rne", "in": [10]},
          {"op": "concat", "axis": 0, "in": [7, 9, 11]},
        ],
        "chain_inputs": [
          {"a_src": "external", "a": 0, "b_src": "external", "b": 1},
          {"a_src": "external", "a": 2, "b_src": "external", "b": 3},
          {"a_src": "external", "a": 4, "b_src": "external", "b": 5},
        ],
        "outputs": [
          {
            "binding": 2, "l2_offset": 0, "byte_length": 1536, "value_id": 12,
            "dtype": "bf16", "shape": [48, 16], "layout": "contiguous_row_major",
          }
        ],
        "last_use": {"mode": "whole_task"},
      },
    },
  }


def _rot3_oracle(a_bytes: bytes, b_bytes: bytes) -> CuExpected:
  ys: list[bytes] = []
  vme_f = 0
  rvv_f = 0
  for blk in range(3):
    yb, vf, rf = _matmul_bf16_ref(
      a_bytes[blk * 1024 : (blk + 1) * 1024],
      b_bytes[blk * 1024 : (blk + 1) * 1024],
      k=32,
    )
    ys.append(yb)
    vme_f |= vf
    rvv_f |= rf
  assert len(set(ys)) == 3, "three blocks must have pairwise distinct outputs"
  return CuExpected(outputs={"Y": b"".join(ys)}, vme_flags=vme_f, rvv_flags=rvv_f)


# ---------------------------------------------------------------------------
# 3. Live RTL acceptance tests (N=1, N=2, N=4)
# ---------------------------------------------------------------------------


@requires_v4_builds
@pytest.mark.parametrize("first_group", [0, 1])
def test_live_v4_12_n1_long_k_first_group_0_and_1(first_group: int) -> None:
  work = REPO_ROOT / "out/coral_nexus/V4-12/pytest_live" / f"n1_longk_fg{first_group}"
  if work.exists():
    shutil.rmtree(work)
  work.mkdir(parents=True)
  name = f"v4_12_longk_fg{first_group}"
  lk_bind = _longk_n1_binding(name, first_group=first_group)
  rel_dir, _cfg_p, _cfg_d = _build_custom_v4_release(
    work, name, _longk_n1_mlir(name), _longk_n1_asm(name), lk_bind, 1
  )
  a_data = _make_bf16_matrix(64, 16, seed=11 + first_group * 5)
  b_data = _make_bf16_matrix(64, 16, seed=23 + first_group * 7)
  exp_y, exp_vme, exp_rvv = _matmul_bf16_ref(a_data, b_data, k=64)

  sc_path, cfg_path, lib, out_dir = _run_v4_scenario(
    work_dir=work,
    rel_dir=rel_dir,
    n=1,
    mode="ctx0",
    pins=[0],
    slots_by_context={0: "A"},
    inputs={"A": a_data, "B": b_data},
    epoch=(1 << 41) + 10 + first_group,
    max_cycles=80000,
  )
  rep = cu_v4_regrade.regrade_v4_directory(
    sc_path,
    cfg_path,
    lib,
    out_dir,
    oracle=lambda _inp: {0: CuExpected(outputs={"Y": exp_y}, vme_flags=exp_vme, rvv_flags=exp_rvv)},
  )
  assert rep["verdict"] == "PASS"
  src_locks = rep["probe_bundle"]["streams"]["source_locks"]
  expected_order = [0, 1] if first_group == 0 else [1, 0]
  assert src_locks["n1_observed_groups"]["ctx0_gen0_c0"] == expected_order


@requires_v4_builds
@pytest.mark.parametrize(
  ("n", "first_groups"),
  [
    (4, (0, 1, 0)),
    (4, (1, 0, 1)),
    (2, (0, 1, 0)),
    (2, (1, 0, 1)),
  ],
)
def test_live_v4_12_rotating_010_and_101_early_c2_preload(
  n: int, first_groups: tuple[int, int, int]
) -> None:
  tag = "".join(str(x) for x in first_groups)
  work = REPO_ROOT / "out/coral_nexus/V4-12/pytest_live" / f"n{n}_rot_{tag}"
  if work.exists():
    shutil.rmtree(work)
  work.mkdir(parents=True)
  name = f"v4_12_rot_{tag}"
  binding = _rot3_binding(name, n, first_groups=first_groups)
  rel_dir, _cfg_p, _cfg_d = _build_custom_v4_release(
    work, name, _rot3_mlir(name), _rot3_asm(name), binding, n
  )
  a_data = b"".join(_make_bf16_matrix(32, 16, seed=31 + blk * 17 + first_groups[0]) for blk in range(3))
  b_data = b"".join(_make_bf16_matrix(32, 16, seed=43 + blk * 19 + first_groups[1]) for blk in range(3))
  expected = _rot3_oracle(a_data, b_data)

  sc_path, cfg_path, lib, out_dir = _run_v4_scenario(
    work_dir=work,
    rel_dir=rel_dir,
    n=n,
    mode="ctx0",
    pins=[0],
    slots_by_context={0: "A"},
    inputs={"A": a_data, "B": b_data},
    epoch=(1 << 41) + 100 + n * 10 + first_groups[0],
    max_cycles=120000,
  )
  rep = cu_v4_regrade.regrade_v4_directory(
    sc_path,
    cfg_path,
    lib,
    out_dir,
    oracle=lambda _inp: {0: expected},
  )
  assert rep["verdict"] == "PASS"
  og = rep["streaming_edges"]["operand_groups"]
  assert og is not None
  fg0, fg1, fg2 = first_groups
  assert og["observed_groups_by_owner_chain"] == {
    "ctx0_gen0_c0": [fg0],
    "ctx0_gen0_c1": [fg1],
    "ctx0_gen0_c2": [fg2],
  }
  assert og["max_group_generation"][f"ctx0_gen0_inst0_g{fg0}"] >= 2
  assert og["max_group_generation"][f"ctx0_gen0_inst0_g{fg1}"] >= 1
  assert "ctx0_gen0_inst0_c2" in og["early_preload_before_open"]
  assert og["cross_chain_lm_edges"] > 0
  assert og["triple_lmd_edges"] > 0

  # Independent cross-check via cu_pipeline_check.v4_check_cross_chain_group_overlap on raw edges.jsonl.
  edges_path = out_dir / "passive/edges.jsonl"
  raw_rows = [
    r for ln in edges_path.read_text().splitlines()[1:] if "edge" in (r := json.loads(ln))
  ]
  chk = cu_pipeline_check.v4_check_cross_chain_group_overlap(
    binding["manifest_kernel"]["setup_policy"],
    raw_rows,
    require_cross_chain_lm=True,
    require_triple=True,
  )
  assert chk["observed_groups_by_chain"] == {0: [fg0], 1: [fg1], 2: [fg2]}
  assert 2 in chk["early_preload_chains"]
  assert len(chk["cross_chain_lm_edges"]) > 0
  assert len(chk["triple_lmd_edges"]) > 0


@requires_v4_builds
def test_live_v4_12_delayed_consume_backpressure_protects_live_group() -> None:
  """Delay C0's final MAC consumption via hold_consume=256 on C0's exact op_seq in 0->1->0;
  verify >=256 hold edges occur, C0's group-0 release shifts >=256 edges, early C2 strictly waits
  until after C0's delayed release (`first_c2_l_edge >= held_release_edge`), and outputs stay bit-exact."""
  work = REPO_ROOT / "out/coral_nexus/V4-12/pytest_live/n4_rot_010_hold_consume"
  if work.exists():
    shutil.rmtree(work)
  work.mkdir(parents=True)
  name = "v4_12_rot_hold"
  binding = _rot3_binding(name, 4, first_groups=(0, 1, 0))
  rel_dir, cfg_path, cfg = _build_custom_v4_release(
    work, name, _rot3_mlir(name), _rot3_asm(name), binding, 4
  )
  a_data = b"".join(_make_bf16_matrix(32, 16, seed=61 + blk * 13) for blk in range(3))
  b_data = b"".join(_make_bf16_matrix(32, 16, seed=73 + blk * 11) for blk in range(3))
  expected = _rot3_oracle(a_data, b_data)

  # 1. Baseline unheld capture to discover C0's exact final MAC op_seq and baseline release edge.
  base_work = work / "base"
  base_work.mkdir(parents=True)
  _sc_p, _cfg_p, lib, base_out = _run_v4_scenario(
    work_dir=base_work,
    rel_dir=rel_dir,
    n=4,
    mode="ctx0",
    pins=[0],
    slots_by_context={0: "A"},
    inputs={"A": a_data, "B": b_data},
    epoch=(1 << 41) + 250,
    max_cycles=120000,
  )
  base_release_edges: list[tuple[int, int]] = []
  base_c2_l_edges: list[int] = []
  for ln in (base_out / "passive/edges.jsonl").read_text(encoding="utf-8").splitlines()[1:]:
    row = json.loads(ln)
    if "edge" not in row:
      continue
    e = int(row["edge"])
    for op in row.get("operand", ()):
      if op.get("stage") == "release" and int(op.get("block", -1)) == 0:
        base_release_edges.append((e, int(op["tag"])))
    for lv in row.get("L", ()):
      if int(lv.get("block", -1)) == 2:
        base_c2_l_edges.append(e)
  assert len(base_release_edges) == 1, f"expected 1 C0 release in baseline, got {base_release_edges}"
  base_release_edge, c0_release_tag = base_release_edges[0]
  assert base_c2_l_edges, "baseline missing C2 L writes"
  base_first_c2_l_edge = min(base_c2_l_edges)

  c0_final_op_seq: int | None = None
  for ln in (base_out / "passive/probe/uce_issue.jsonl").read_text(encoding="utf-8").splitlines()[1:]:
    row = json.loads(ln)
    if "edge" not in row:
      continue
    ptag = row.get("parent_tag")
    if row.get("stage") == "return" and ptag is not None and int(str(ptag), 16) == c0_release_tag:
      c0_final_op_seq = int(row["op_seq"])
      break
  assert c0_final_op_seq is not None and c0_final_op_seq > 0, (
    f"failed to resolve C0 final MAC op_seq for tag 0x{c0_release_tag:x}"
  )

  # 2. Held execution: hold C0's final MAC op_seq for 256 cycles (> baseline C2 L lead time).
  hold_cycles = 256
  _lib2, receipt_sha = _v4_lib_and_receipt(4)
  epoch = (1 << 41) + 251
  plan = compile_cu(rel_dir, "A", cfg_path, cfg, epoch=epoch, pins=(0,))
  launch_inputs = (
    {"ctx0_A": a_data, "ctx0_B": b_data}
    if plan.bindings is not None and "ctx0_A" in plan.bindings
    else {"A": a_data, "B": b_data}
  )
  held_edges_path = work / "held_edges.jsonl"
  store = ByteStore()
  port = RtlTileBackend(
    0,
    library=lib,
    is_unit_stub=False,
    exec_projections=plan.projections,
    exec_target=cfg,
    exec_receipt_sha256=receipt_sha,
    incomplete_out_dir=work / "incomplete",
  )
  try:
    cu_capture.open_capture(
      port.abi,
      held_edges_path,
      {"run": "00" * 31 + "01", **cu_capture.N1_LIMITS},
    )
    ex = port.abi._lib.bp_cu_exercise_v1
    ex.restype = ctypes.c_int
    ex.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32]
    rc = int(ex(port.abi._sim, b"hold_consume", 0, c0_final_op_seq, hold_cycles))
    assert rc == 0, f"bp_cu_exercise_v1 hold_consume failed: {rc}"
    group, _prepared, cycle = plan.launch(port, store, launch_inputs, 160000)
    window = drive_group(group, {0: port}, cycle, 160000)
    assert window.incomplete is None, f"incomplete: {window.incomplete}"
    assert not _fault_records(group), f"unexpected faults: {_fault_records(group)}"
    assert not _residual_pending(group, {0: port})
    assert plan.bindings is not None
    out_key = "ctx0_Y" if "ctx0_Y" in plan.bindings else "Y"
    y_region = plan.bindings[out_key]
    got_y = store.read_hbm(y_region.base_iova, y_region.size_bytes)
    assert got_y == expected.outputs["Y"]
  finally:
    port.close()

  # 3. Objective passive-edge verification that hold_consume actually delayed C0 release and stalled C2.
  hold_edges = 0
  held_release_edges: list[int] = []
  held_c2_l_edges: list[int] = []
  for ln in held_edges_path.read_text(encoding="utf-8").splitlines()[1:]:
    row = json.loads(ln)
    if "edge" not in row:
      continue
    e = int(row["edge"])
    for op in row.get("operand", ()):
      if op.get("stage") == "hold" and int(op.get("block", -1)) == 0:
        hold_edges += 1
      elif op.get("stage") == "release" and int(op.get("block", -1)) == 0:
        held_release_edges.append(e)
    for lv in row.get("L", ()):
      if int(lv.get("block", -1)) == 2:
        held_c2_l_edges.append(e)
  assert hold_edges >= hold_cycles, (
    f"expected >={hold_cycles} C0 operand hold edges on op_seq={c0_final_op_seq}, got {hold_edges}"
  )
  assert len(held_release_edges) == 1, f"expected 1 held C0 release, got {held_release_edges}"
  held_release_edge = held_release_edges[0]
  assert held_release_edge >= base_release_edge + hold_cycles, (
    f"held C0 release {held_release_edge} did not shift by >={hold_cycles} "
    f"from baseline {base_release_edge}"
  )
  assert held_c2_l_edges, "held run missing C2 L writes"
  held_first_c2_l_edge = min(held_c2_l_edges)
  assert held_first_c2_l_edge >= held_release_edge, (
    f"early C2 L at edge {held_first_c2_l_edge} overwrote group 0 before "
    f"delayed C0 release {held_release_edge}"
  )
  assert held_first_c2_l_edge > base_first_c2_l_edge, (
    f"expected C2 L ({held_first_c2_l_edge}) to be delayed past baseline ({base_first_c2_l_edge})"
  )


@requires_v4_builds
@pytest.mark.parametrize("mode", ["ctx0", "dual"])
def test_live_v4_12_ex5_stage2_preload_first_group_1(mode: str) -> None:
  """Ex5 with stage2_preload=True (`c3.first_group == 1`, `last_use=whole_task`) on N=4."""
  work = REPO_ROOT / "out/coral_nexus/V4-12/pytest_live" / f"n4_ex5_fg1_{mode}"
  if work.exists():
    shutil.rmtree(work)
  work.mkdir(parents=True)
  binding = copy.deepcopy(_ex5_binding(stage2_preload=True))
  binding["manifest_kernel"]["setup_policy"]["last_use"] = {"mode": "whole_task"}
  assert binding["manifest_kernel"]["setup_policy"]["chains"][3]["first_group"] == 1
  rel_dir, _cfg_p, _cfg_d = _build_custom_v4_release(
    work, "v4_ex5", _ex5_mlir(), _ex5_asm(stage2_preload=True), binding, 4
  )
  a0 = _make_bf16_matrix(2, 16, seed=101 if mode == "ctx0" else 111)
  b0 = _make_bf16_matrix(4, 16, seed=102 if mode == "ctx0" else 112)
  d0 = _make_bf16_matrix(32, 16, seed=103 if mode == "ctx0" else 113)
  w0 = _make_bf16_matrix(64, 16, seed=104 if mode == "ctx0" else 114)
  inputs: dict[str, bytes] = {"A": a0, "B": b0, "D": d0, "W": w0}
  expected_map: dict[int, CuExpected] = {0: _ex5_oracle(a0, b0, d0, w0)}
  if mode == "dual":
    a1 = _make_bf16_matrix(2, 16, seed=121)
    b1 = _make_bf16_matrix(4, 16, seed=122)
    d1 = _make_bf16_matrix(32, 16, seed=123)
    w1 = _make_bf16_matrix(64, 16, seed=124)
    inputs.update({"ctx1_A": a1, "ctx1_B": b1, "ctx1_D": d1, "ctx1_W": w1})
    expected_map[1] = _ex5_oracle(a1, b1, d1, w1)
    pins = [0, 1]
    slots = {0: "A", 1: "B"}
  else:
    pins = [0]
    slots = {0: "A"}

  sc_path, cfg_path, lib, out_dir = _run_v4_scenario(
    work_dir=work,
    rel_dir=rel_dir,
    n=4,
    mode=mode,
    pins=pins,
    slots_by_context=slots,
    inputs=inputs,
    epoch=(1 << 41) + (301 if mode == "ctx0" else 302),
    max_cycles=140000,
  )
  rep = cu_v4_regrade.regrade_v4_directory(
    sc_path,
    cfg_path,
    lib,
    out_dir,
    oracle=lambda _inp: expected_map,
  )
  assert rep["verdict"] == "PASS"
  og = rep["streaming_edges"]["operand_groups"]
  assert og is not None
  assert og["observed_groups_by_owner_chain"]["ctx0_gen0_c2"] == [0]
  assert og["observed_groups_by_owner_chain"]["ctx0_gen0_c3"] == [1]
  if mode == "dual":
    assert og["observed_groups_by_owner_chain"]["ctx1_gen0_c2"] == [0]
    assert og["observed_groups_by_owner_chain"]["ctx1_gen0_c3"] == [1]
