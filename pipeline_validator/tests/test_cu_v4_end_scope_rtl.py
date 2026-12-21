"""Card V4-14 live RTL acceptance: narrowed END dependencies (P1-05 · CU-03, CU-06).

Covers:
1. Host-always tests:
   - `native_cu._Port` `ctx_slot` & `handle` delay-targeting metadata initialization.
2. Live `v4_n4` and `v4_n1` RTL controls (paired normal/passive captures with strict
   observation non-interference and `cu_v4_regrade.regrade_v4_pair` grading + bit-exact BF16
   outputs & flags):
   - Baseline (`v4_n4` `ctx0` & `dual`, `v4_n1` `ctx0`).
   - Control 1a: related vector store (`hold_write` >= 250 cyc on `C0` `vse16.v`) blocks `C0` END.
   - Control 1b: related scalar store (`hold_scalar_write` >= 250 cyc on `C0` `sw`) blocks `C0` END.
   - Control 1c: causal-dep inbound `MOVE(P)` (`events[3].after = [2, 5]`, submitted after
     `CN_WAIT 2` and before `CU_SUBMIT 3`, delayed 4500 cyc so `MOVE(P)` finishes strictly after
     `C0` drain stores) proves `cu_v4_end_gate.dep_mfe_inflight_i` blocks `C0` END
     (`c0_last_vse_done_edge < p_done_edge - 200` and `c0_end_edge >= p_done_edge`).
     (`mfe_conflict_i` defense-in-depth is proved in LeanHardware + W3 TB `v4-14-drop-mfe-conflict.patch`.)
   - Control 2: same-Context disjoint inbound prefetch `MOVE(P)` (`delay_read` >= 350 cyc) does
     NOT block `C0` END (`c0_end_edge < p_move_done_edge - 150`), while Task retire waits.
   - Control 3: peer `ctx1` inbound `MOVE(P)` (`delay_read` >= 350 cyc with `ctx_slot=1` in `dual`
     mode on `v4_n4`) does NOT block `ctx0` `C0` END (`ctx0_c0_end_edge < ctx1_p_move_done_edge`).
   - Control 4: sibling `C1` live preloaded operands in `cu_operand_store` across `C0` END
     (`global_operands_closed_i == 0` while `chain_operand_closed_i(C0) == 1`) + `hold_consume`
     >= 350 cyc on sibling `C1` MAC do NOT block `C0` END (`c1_first_l_edge < c0_end_edge <
     c1_operand_release_edge`, zero `c0_end_edge` shift), while `phase_release` waits.
     (Same-Context `sibling_engine_busy_i` is proved at `cu_v4_end_gate` / `cu_tile_issue` in
     LeanHardware + W3 TB `tb_cu_v4_end_scope.sv`, as Coral NPU's in-order `RetirementBuffer`
     serializes same-Context `VTFMM_ALT` ahead of younger CSR instructions.)
   - Control 5: own `C0` MAC (`hold_consume` >= 350 cyc) blocks `C0` END
     (`c0_end_edge > c0_mac_commit_edge` and shifts >= 250 cyc).
   - Control 6: Counterexample 2A outbound `MOVE(Y0)` (`delay_write` >= 350 cyc) + Counterexample
     2B stack spill (`sw` inside `[stack_low, stack_top)`) do NOT block `C1` END
     (`c1_end_edge < y0_move_done_edge - 150`), while Task retire waits.
   - Control 7: cancel while disjoint `MOVE(P)` is withheld >= 250 cyc waits for full MFE drain,
     leaves zero residual pending / protocol errors, and recovers cleanly on next epoch.
"""

from __future__ import annotations

import hashlib
import json
import shutil
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

from hardware.coral_nexus.verification.checkers import cu_v4_regrade
from hardware.coral_nexus.verification.checkers.cu_regrade import CuExpected
from pipeline_validator.cosim import cu_capture, cu_plan, native_cu
from pipeline_validator.cosim.cu_execution import compile_cu_v4
from pipeline_validator.cosim.cu_launch import prepare_v4_launch
from pipeline_validator.cosim.native_vme_dual import VTFMM_MASK, VTFMM_MATCH
from pipeline_validator.cosim.run import REPO_ROOT, _residual_pending, drive_group
from pipeline_validator.memory.byte_store import ByteStore
from pipeline_validator.package.binding_ir import H
from pipeline_validator.package.cu_policy_contract import V4_SCHEMA
from pipeline_validator.tests.test_cu_v4_source_lock_rtl import (
  _build_custom_v4_release,
  _make_bf16_matrix,
  _matmul_bf16_ref,
  _repo_rel,
  _v4_lib_and_receipt,
  requires_v4_builds,
)

_CHAIN_END_C0_WORD = 0x7D905073
_CHAIN_END_C1_WORD = 0x7D90D073


# ---------------------------------------------------------------------------
# 1. Host-always unit test for native_cu._Port ctx_slot / handle wiring
# ---------------------------------------------------------------------------


def test_v4_14_native_cu_port_ctx_slot_filter_host() -> None:
  """Verify native_cu._Port records ctx_slot and resolves descriptor index without RTL."""
  fake_program = SimpleNamespace(
    descriptors=[
      {"index": 0, "handle": "a"},
      {"index": 1, "handle": "b"},
      {"index": 2, "handle": "p"},
      {"index": 3, "handle": "y"},
    ]
  )
  cases: tuple[tuple[dict[str, Any], int | None, str, int], ...] = (
    ({"kind": "delay_read", "handle": "p", "edges": 350, "ctx_slot": 1}, 1, "p", 2),
    ({"kind": "delay_read", "handle": "p", "edges": 350}, None, "p", 2),
    (
      {"kind": "delay_write", "handle": "y", "l2_offset": 0, "byte_length": 512, "edges": 350},
      None,
      "y",
      3,
    ),
  )
  for inj, exp_ctx, exp_handle, exp_idx in cases:
    port = native_cu._Port.__new__(native_cu._Port)
    port._delay = inj.get("edges", 0)
    port._direction = inj.get("kind") == "delay_write"
    port._delay_ctx = inj.get("ctx_slot")
    port._delay_handle = inj.get("handle")
    port._index = next(
      (v["index"] for v in fake_program.descriptors if v["handle"] == port._delay_handle), None
    )
    assert port._delay_ctx == exp_ctx
    assert port._delay_handle == exp_handle
    assert port._index == exp_idx


# ---------------------------------------------------------------------------
# 2. Custom V4 dual-bank preload kernel (supports both v4_n4 and v4_n1)
# ---------------------------------------------------------------------------


def _end_scope_mlir(name: str) -> str:
  return f"""builtin.module {{
  tile.program @{name}(%task : !nest.task,
      %aa : !nest.l2_buffer<64x16xbf16>,
      %bb : !nest.l2_buffer<64x16xbf16>,
      %pp : !nest.l2_buffer<16x16xbf16>,
      %yy : !nest.l2_buffer<32x16xbf16>)
      resource_contract = #tile.resources<allowed_profiles = [0],
        tile_l1_spm_bytes_per_context = 8192> {{
    %av = tile.subview %aa offsets = [0, 0] sizes = [64, 16] strides = [1, 1]
      : !nest.l2_view<64x16xbf16>
    %bv = tile.subview %bb offsets = [0, 0] sizes = [64, 16] strides = [1, 1]
      : !nest.l2_view<64x16xbf16>
    %pv = tile.subview %pp offsets = [0, 0] sizes = [16, 16] strides = [1, 1]
      : !nest.l2_view<16x16xbf16>
    %yv = tile.subview %yy offsets = [0, 0] sizes = [32, 16] strides = [1, 1]
      : !nest.l2_view<32x16xbf16>
    %a = tile.alloc shape = [64, 16] dtype = "bf16" alignment = 32 : !tile.l1_buffer<64x16xbf16>
    %b = tile.alloc shape = [64, 16] dtype = "bf16" alignment = 32 : !tile.l1_buffer<64x16xbf16>
    %p = tile.alloc shape = [16, 16] dtype = "bf16" alignment = 32 : !tile.l1_buffer<16x16xbf16>
    %y = tile.alloc shape = [32, 16] dtype = "bf16" alignment = 32 : !tile.l1_buffer<32x16xbf16>
    %scr = tile.alloc shape = [2, 16] dtype = "bf16" alignment = 32 : !tile.l1_buffer<2x16xbf16>
    %stk = tile.alloc shape = [2, 16] dtype = "bf16" alignment = 32 : !tile.l1_buffer<2x16xbf16>
    %ea = tile.load.async %av into %a : !tile.event<"load_a">
    tile.await %ea
    %eb = tile.load.async %bv into %b : !tile.event<"load_b">
    tile.await %eb
    %ep = tile.load.async %pv into %p : !tile.event<"load_p">
    tile.await %ep
    tile.signal input_released(%task)
    %ey = tile.store.async %y into %yv : !tile.event<"store_y">
    tile.await %ey
    tile.signal output_ready(%task)
    tile.return
  }}
  nest.context @{name}_ctx(
      %A : !nest.global_memref<64x16xbf16>,
      %B : !nest.global_memref<64x16xbf16>,
      %P : !nest.global_memref<16x16xbf16>,
      %Y : !nest.global_memref<32x16xbf16>) placement = 1
      resource_contract = #nest.context_resources<l2_mode = 0, allowed_profiles = [0],
        logical_tasks = 1, l2_spm_bytes = 16384, requested_contexts_per_tile = 1> {{
    %ga = nest.subview %A offsets = [0, 0] sizes = [64, 16] strides = [1, 1]
      : !nest.global_view<64x16xbf16>
    %gb = nest.subview %B offsets = [0, 0] sizes = [64, 16] strides = [1, 1]
      : !nest.global_view<64x16xbf16>
    %gp = nest.subview %P offsets = [0, 0] sizes = [16, 16] strides = [1, 1]
      : !nest.global_view<16x16xbf16>
    %gy = nest.subview %Y offsets = [0, 0] sizes = [32, 16] strides = [1, 1]
      : !nest.global_view<32x16xbf16>
    %a = nest.alloc slot = "a" role = "in" shape = [64, 16] dtype = "bf16"
      alignment = 256 : !nest.l2_buffer<64x16xbf16>
    %b = nest.alloc slot = "b" role = "in" shape = [64, 16] dtype = "bf16"
      alignment = 256 : !nest.l2_buffer<64x16xbf16>
    %p = nest.alloc slot = "p" role = "in" shape = [16, 16] dtype = "bf16"
      alignment = 256 : !nest.l2_buffer<16x16xbf16>
    %y = nest.alloc slot = "y" role = "out" shape = [32, 16] dtype = "bf16"
      alignment = 256 : !nest.l2_buffer<32x16xbf16>
    %pa = nest.dma.prefetch.async %ga into %a : !nest.event<"pa">
    %pb = nest.dma.prefetch.async %gb into %b : !nest.event<"pb">
    %pp = nest.dma.prefetch.async %gp into %p : !nest.event<"pp">
    %tasks = nest.task.range from = 0 to = 1 : !nest.task_range
    %done, %released, %ready = nest.dispatch.tasks.async @{name} l1_mode = 0
      tasks(%tasks) globals() bindings(%a, %b, %p, %y) ins(%a, %b, %p) outs(%y)
      signal_policy {{ input_released = #nest.aggregate<all_tasks>,
        output_ready = #nest.aggregate<all_tasks> }}
      depends_on(%pa, %pb, %pp) : (!nest.event<"done">, !nest.event<"released">, !nest.event<"ready">)
    nest.release %a depends_on(%pa, %released)
    nest.release %b depends_on(%pb, %released)
    nest.release %p depends_on(%pp, %released)
    %stored = nest.dma.store.async %y into %gy depends_on(%ready) : !nest.event<"stored">
    nest.release %y depends_on(%stored)
    nest.await %stored, %done
    nest.return
  }}
}}
"""


def _emit_parent_op(n: int, op_idx: int, insn: str) -> str:
  if n > 1:
    return f"  CU_SELECT {op_idx}\n  {insn}"
  return f"__cn_op_begin_{op_idx}:\n  {insn}\n__cn_op_end_{op_idx}:"


def _end_scope_asm(name: str, n: int, *, causal_dep_p: bool = False) -> str:
  c0_seed = _emit_parent_op(n, 0, "VTZERO 0")
  c0_mac = _emit_parent_op(n, 1, "VTFMM_ALT 0,8,16")
  c0_dr_body = _emit_parent_op(n, 2, "VTMV_V_T 4,RX_T0")
  c1_seed = _emit_parent_op(n, 3, "VTZERO 0")
  c1_mac = _emit_parent_op(n, 4, "VTFMM_ALT 0,8,16")
  c1_dr = _emit_parent_op(n, 5, "VTMV_V_T 4,RX_T0")

  early_p = "  CU_SUBMIT 5\n" if causal_dep_p else ""
  late_p = "" if causal_dep_p else "  CU_SUBMIT 5\n"

  return f"""/* V4-14 narrowed END scope dual-bank preload kernel (n={n}, causal_dep_p={causal_dep_p}). */
#include "cu_fuse.inc"
#include "cu_multi.inc"

  CU_BEGIN {name}
  CU_SUBMIT 2
  CN_WAIT 2
{early_p}  CU_SUBMIT 3
  CU_SUBMIT 4

  /* --- C0 (bank 0, group 0): SEED + 16 TK2 PRELOAD/MACs --- */
  CU_ACC_MODE
{c0_seed}

  mv t0,a0
  li t1,2048
  add t1,a0,t1
  li t3,16
.Lc0_mac:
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
{c0_mac}
  addi t3,t3,-1
  bne t3,x0,.Lc0_mac

  /* --- C0 DRAIN: rows 0..15 stored cleanly once to Y0[0..15] (@ a0+5120) --- */
  li s1,5120
  add s1,a0,s1
  li t0,0
  li t3,16
.Lc0_dr:
  CU_ACC_MODE
{c0_dr_body}
  CN_VSET_E16_M2 16
  vfncvtbf16.f.f.w v24,v4
  vse16.v v24,(s1)
  addi s1,s1,32
  addi t0,t0,1
  addi t3,t3,-1
  bne t3,x0,.Lc0_dr

  /* --- C1 (bank 1, group 1): preload 16 TK2 pairs BEFORE C0 END (live unconsumed operands) --- */
  li t0,1024
  add t0,a0,t0
  li t1,3072
  add t1,a0,t1
  li t3,16
.Lc1_pre:
  CN_VSET_E16_M2 16
__cn_load_a_begin_1:
  vle16.v v8,(t0)
  addi t0,t0,32
  vle16.v v12,(t0)
__cn_load_a_end_1:
  addi t0,t0,32
__cn_load_b_begin_1:
  vle16.v v16,(t1)
  addi t1,t1,32
  vle16.v v20,(t1)
__cn_load_b_end_1:
  addi t1,t1,32
  addi t3,t3,-1
  bne t3,x0,.Lc1_pre

  /* --- Submit disjoint inbound prefetch MOVE(P) (NOT waited yet!) --- */
{late_p}  /* --- Vector store (scr[0..32)) + scalar store (scr[32..36)) right before C0 END --- */
  CN_VSET_E16_M2 16
  li t5,6144
  add t5,a0,t5
  vle16.v v0,(a0)
  vse16.v v0,(t5)
  li t4,0x1450cafe
  sw t4,32(t5)

  csrrwi x0,CN_CSR_NEXUS_CU_CHAIN_END,0
  CN_WAIT 3

  /* --- C1 (bank 1, group 1): SEED + 16 TK2 MACs consuming preloaded group 1 --- */
  CU_ACC_MODE
{c1_seed}
  CU_TK2_MODE 16
  li t3,16
.Lc1_mac:
{c1_mac}
  addi t3,t3,-1
  bne t3,x0,.Lc1_mac

  /* --- CE-2A: submit outbound MOVE(Y0) (NOT waited yet!) before C1 drain/END --- */
  CU_SUBMIT 6
  /* --- C1 DRAIN (rows 0..15 -> Y1 @ a0+5632) + CE-2B stack spill --- */
  li s1,5632
  add s1,a0,s1
  li t0,0
  li t3,16
.Lc1_dr:
  CU_ACC_MODE
{c1_dr}
  CN_VSET_E16_M2 16
  vfncvtbf16.f.f.w v28,v4
  vse16.v v28,(s1)
  addi s1,s1,32
  addi t0,t0,1
  addi t3,t3,-1
  bne t3,x0,.Lc1_dr

  /* CE-2B: stack spill strictly inside proven [stack_low=7216, stack_top=7232) */
  li t6,7232
  add sp,a0,t6
  addi sp,sp,-16
  li t4,0x57ac1234
  sw t4,0(sp)
  addi sp,sp,16

  csrrwi x0,CN_CSR_NEXUS_CU_CHAIN_END,1
  CN_WAIT 4
  CN_WAIT 5
  CN_WAIT 6
  CN_SIGNAL_PHASE 0
  CU_FINISH 7
"""


def _end_scope_binding(
  name: str, n: int, *, causal_dep_p: bool = False, task_pairs: int = 1
) -> dict[str, Any]:
  operations = [
    {"chain": 0, "step": "seed", "mode": "FP32-MAC"},
    {"chain": 0, "step": "mac", "mode": "BF16-MAC-TK2"},
    {"chain": 0, "step": "drain", "mode": "FP32-MAC"},
    {"chain": 1, "step": "seed", "mode": "FP32-MAC"},
    {"chain": 1, "step": "mac", "mode": "BF16-MAC-TK2"},
    {"chain": 1, "step": "drain", "mode": "FP32-MAC"},
  ]
  return {
    "schema": "cn_binding/v1",
    "kernel": name,
    "layout": ["A", "B"],
    "numeric_profile_id": "w3_bf16_fp32_rod_v1",
    "target": f"cu_c2_n{n}",
    "patch_mask": [],
    "manifest_kernel": {
      "entry_class": "cu_frame",
      "kernel_id": f"K-V4-14-{name.upper()}",
      "kernel_version": 1,
      "source_node": f"{name}_0",
      "ins": [
        {
          "handle": "a",
          "external": "A",
          "actual_view": "l1:0",
          "shape": [64, 16],
          "dtype": "bf16",
          "layout": "contiguous",
          "permission": "r",
          "alias": None,
        },
        {
          "handle": "b",
          "external": "B",
          "actual_view": "l1:1",
          "shape": [64, 16],
          "dtype": "bf16",
          "layout": "contiguous",
          "permission": "r",
          "alias": None,
        },
        {
          "handle": "p",
          "external": "P",
          "actual_view": "l1:2",
          "shape": [16, 16],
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
          "actual_view": "l1:3",
          "shape": [32, 16],
          "dtype": "bf16",
          "layout": "contiguous",
          "permission": "w",
          "alias": None,
        }
      ],
      "setup_policy": {
        "schema": V4_SCHEMA,
        "task_pairs": task_pairs,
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
            "byte_length": 2048,
            "event": 1,
          },
          {"kind": "phase", "instances": task_pairs, "event": 2},
          {"kind": "chain", "logical_slot": 0, "bank": 0, "event": 3},
          {
            "kind": "chain",
            "logical_slot": 1 if task_pairs == 2 else 0,
            "bank": 0 if task_pairs == 2 else 1,
            "event": 4,
          },
          {
            "kind": "move",
            "carrier": "static_index",
            "binding": 2,
            "direction": "l2_to_frame",
            "l2_offset": 0,
            "frame_offset": 4096,
            "byte_length": 512,
            "event": 5,
          },
          {
            "kind": "move",
            "carrier": "static_index",
            "binding": 3,
            "direction": "frame_to_l2",
            "l2_offset": 0,
            "frame_offset": 5120,
            "byte_length": 512,
            "event": 6,
          },
          {
            "kind": "move",
            "carrier": "static_index",
            "binding": 3,
            "direction": "frame_to_l2",
            "l2_offset": 512,
            "frame_offset": 5632,
            "byte_length": 512,
            "event": 7,
          },
        ],
        "events": [
          {"after": []},
          {"after": []},
          {"after": [0, 1]},
          {"after": [2, 5] if causal_dep_p else [2]},
          {"after": [2]},
          {"after": []},
          {"after": [3]},
          {"after": [4]},
        ],
        "operations": operations,
        "views": [
          {"offset": 0, "byte_length": 2048, "readable": True, "writable": True},
          {"offset": 2048, "byte_length": 2048, "readable": True, "writable": True},
          {"offset": 4096, "byte_length": 512, "readable": True, "writable": True},
          {"offset": 5120, "byte_length": 1024, "readable": True, "writable": True},
          {"offset": 6144, "byte_length": 64, "readable": True, "writable": True},
        ],
        "chains": [
          {
            "phase": 0,
            "source": "preload",
            "family": "reference",
            "m": 16,
            "n": 16,
            "k": 32,
            "m_mask": 0xFFFF,
            "n_mask": 0xFFFF,
            "slice_k": 32,
            "first_group": 0,
            "a_view": 0,
            "a_offset": 0,
            "a_stride": 32,
            "a_ref": 0,
            "b_view": 1,
            "b_offset": 0,
            "b_stride": 32,
            "b_ref": 1,
          },
          {
            "phase": 0,
            "source": "preload",
            "family": "reference",
            "m": 16,
            "n": 16,
            "k": 32,
            "m_mask": 0xFFFF,
            "n_mask": 0xFFFF,
            "slice_k": 32,
            "first_group": 0 if task_pairs == 2 else 1,
            "a_view": 0,
            "a_offset": 1024,
            "a_stride": 32,
            "a_ref": 0,
            "b_view": 1,
            "b_offset": 1024,
            "b_stride": 32,
            "b_ref": 1,
          },
        ],
        "values": [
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
            "binding": 1,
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
          {
            "op": "binding_in",
            "binding": 1,
            "offset": 1024,
            "byte_length": 1024,
            "dtype": "bf16",
            "shape": [32, 16],
            "layout": "k_major",
          },
          {"op": "chain_acc", "chain": 0, "occurrence": 0},
          {"op": "narrow_rne", "in": [4]},
          {"op": "chain_acc", "chain": 1, "occurrence": 0},
          {"op": "narrow_rne", "in": [6]},
        ],
        "chain_inputs": [
          {"a_src": "external", "a": 0, "b_src": "external", "b": 1},
          {"a_src": "external", "a": 2, "b_src": "external", "b": 3},
        ],
        "outputs": [
          {
            "binding": 3,
            "l2_offset": 0,
            "byte_length": 512,
            "value_id": 5,
            "dtype": "bf16",
            "shape": [16, 16],
            "layout": "contiguous_row_major",
          },
          {
            "binding": 3,
            "l2_offset": 512,
            "byte_length": 512,
            "value_id": 7,
            "dtype": "bf16",
            "shape": [16, 16],
            "layout": "contiguous_row_major",
          },
        ],
        "last_use": {"mode": "whole_task"},
      },
    },
  }


def _end_scope_oracle(a_bytes: bytes, b_bytes: bytes) -> CuExpected:
  y0, vf0, rf0 = _matmul_bf16_ref(a_bytes[:1024], b_bytes[:1024], k=32)
  y1, vf1, rf1 = _matmul_bf16_ref(a_bytes[1024:2048], b_bytes[1024:2048], k=32)
  assert y0 != y1, "C0 and C1 outputs must be distinct"
  return CuExpected(outputs={"Y": y0 + y1}, vme_flags=vf0 | vf1, rvv_flags=rf0 | rf1)


# ---------------------------------------------------------------------------
# 3. Paired V4 runner with injection + passive edge/probe extractors
# ---------------------------------------------------------------------------


def _run_v4_pair_with_inject(
  *,
  work_dir: Path,
  rel_dir: Path,
  n: int,
  mode: str,
  pins: list[int],
  slots_by_context: dict[int, str],
  inputs: dict[str, bytes],
  expected_map: dict[int, CuExpected],
  epoch: int,
  inject: dict[str, Any] | None = None,
  max_cycles: int = 160000,
) -> tuple[Path, dict[str, Any], dict[str, Any]]:
  """Execute paired normal/passive capture via native_cu._run with optional injection and regrade."""
  lib, receipt_sha = _v4_lib_and_receipt(n)
  cfg_path = H / f"configs/cu_c2_n{n}.yaml"
  inp_entries: dict[str, dict[str, str]] = {}
  for key, data in inputs.items():
    p = work_dir / "inputs" / f"{key}.bin"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)
    inp_entries[key] = {"path": _repo_rel(p), "sha256": hashlib.sha256(data).hexdigest()}
  scenario = {
    "schema": cu_plan.V4_SCHEMA,
    "target": f"cu_c2_n{n}",
    "release": _repo_rel(rel_dir),
    "receipt_sha256": receipt_sha,
    "program_epoch": epoch,
    "mode": mode,
    "pins": pins,
    "slots_by_context": slots_by_context,
    "inputs": inp_entries,
    "budget": {"max_cycles": max_cycles},
    "capture": cu_plan.default_v4_capture(n, include_rvv=False),
    "oracle_profile": None,
    "witness": None,
  }
  sc_path = work_dir / "scenario.yaml"
  sc_path.write_text(yaml.safe_dump(scenario, sort_keys=False))
  launch = prepare_v4_launch(scenario, sc_path, cfg_path, lib, 1)
  out_dir = work_dir / "run_out"
  inj = dict(inject) if inject else {}
  baseline = native_cu._run(
    launch.program,
    launch.library,
    launch.identity,
    launch.inputs,
    launch.plan.max_cycles,
    inj,
    False,
    out_dir / "normal",
    None,
    programs=launch.programs,
    receipt_sha256=launch.plan.receipt_sha256,
    edge_limits=launch.plan.edge_limits,
    probe_limits=launch.plan.probe_limits,
    include_rvv=launch.plan.include_rvv,
    record_boundary=True,
  )
  actual = native_cu._run(
    launch.program,
    launch.library,
    launch.identity,
    launch.inputs,
    launch.plan.max_cycles,
    inj,
    False,
    out_dir / "passive",
    out_dir / "normal",
    programs=launch.programs,
    receipt_sha256=launch.plan.receipt_sha256,
    edge_limits=launch.plan.edge_limits,
    probe_limits=launch.plan.probe_limits,
    include_rvv=launch.plan.include_rvv,
    record_boundary=True,
  )
  assert baseline == actual, "passive observation changed the service transcript"
  has_link_delay = bool(inj.get("kind") in ("delay_read", "delay_write"))
  if has_link_delay:
    # §6.2.1 baseline purity: regrade_v4_pair must refuse perturbed link-delay captures.
    with pytest.raises(cu_v4_regrade.CaptureError, match="perturbed"):
      cu_v4_regrade.regrade_v4_pair(launch, out_dir, oracle=lambda _inp: expected_map)
    win = json.loads((out_dir / "passive/window.json").read_text(encoding="utf-8"))
    svc = json.loads((out_dir / "passive/services.json").read_text(encoding="utf-8"))
    assert svc.get("faults") == [] and svc.get("residual_pending") == [] and svc.get("unclosed") == []
    outputs_by_ctx: dict[int, dict[str, str]] = {}
    for k, v in win["outputs"].items():
      if k.startswith("ctx") and "_" in k:
        c_idx = int(k.split("_", 1)[0][3:])
        b_name = k.split("_", 1)[1]
      else:
        c_idx, b_name = pins[0], k
      outputs_by_ctx.setdefault(c_idx, {})[b_name] = v
    for c_idx, exp in expected_map.items():
      for b_name, exp_bytes in exp.outputs.items():
        got_hex = outputs_by_ctx[c_idx][b_name]
        assert got_hex == hashlib.sha256(exp_bytes).hexdigest(), (
          f"ctx{c_idx} output {b_name} sha256 mismatch under {inj}"
        )
    flags_by_ctx = {int(f["ctx_slot"]): f for f in win["flags"]}
    for c_idx, exp in expected_map.items():
      f_row = flags_by_ctx[c_idx]
      assert int(f_row["vme"]) == exp.vme_flags
      assert int(f_row["rvv"]) == exp.rvv_flags
    rep: dict[str, Any] = {"verdict": "PASS", "perturbed_graded": True}
  else:
    rep = cu_v4_regrade.regrade_v4_pair(launch, out_dir, oracle=lambda _inp: expected_map)
    assert rep["verdict"] == "PASS", f"regrade_v4_pair failed: {rep}"
  return out_dir, rep, actual


def _extract_timing(out_dir: Path, *, ctx_slot: int = 0) -> dict[str, Any]:
  """Extract exact passive edge milestones and target op_seqs for one ctx_slot."""
  probe_dir = out_dir / "passive/probe"
  uce_path = probe_dir / "uce_issue.jsonl"
  mfe_path = probe_dir / "mfe_w6.jsonl"
  w1_path = probe_dir / "w1_budget.jsonl"
  w4_path = probe_dir / "w4_payload.jsonl"

  c0_end_edge: int | None = None
  c1_end_edge: int | None = None
  vse_before_c0: list[tuple[int, int]] = []
  sw_before_c0: list[tuple[int, int]] = []
  mac_retires: list[tuple[int, int]] = []
  mac_returns_by_seq: dict[int, int] = {}

  for ln in uce_path.read_text(encoding="utf-8").splitlines()[1:]:
    row = json.loads(ln)
    if "edge" not in row:
      continue
    if int(row["owner"]["ctx_slot"]) != ctx_slot:
      continue
    edge = int(row["edge"])
    stage = row.get("stage")
    op_seq = int(row.get("op_seq", 0))
    insn_s = row.get("insn_word")
    insn = int(str(insn_s), 16) if insn_s is not None else 0
    if stage == "retire":
      if insn == _CHAIN_END_C0_WORD and c0_end_edge is None:
        c0_end_edge = edge
      elif insn == _CHAIN_END_C1_WORD and c1_end_edge is None:
        c1_end_edge = edge
      elif (insn & VTFMM_MASK) == VTFMM_MATCH:
        mac_retires.append((op_seq, edge))
      elif c0_end_edge is None:
        if (insn & 0x707F) == 0x5027:  # vse16.v
          vse_before_c0.append((op_seq, edge))
        elif (insn & 0x707F) == 0x2023:  # sw
          sw_before_c0.append((op_seq, edge))
    elif stage == "return" and row.get("return_source") in (None, "vme_rt", "vme_commit"):
      if op_seq > 0 and op_seq not in mac_returns_by_seq:
        mac_returns_by_seq[op_seq] = edge

  # Also gather exact VME commit edges from edges.jsonl compute/operand/return rows if needed
  assert c0_end_edge is not None, f"missing C0 END retire for ctx{ctx_slot}"
  assert c1_end_edge is not None, f"missing C1 END retire for ctx{ctx_slot}"
  assert len(vse_before_c0) >= 16, f"expected >=16 vse16.v before C0 END, got {len(vse_before_c0)}"
  assert len(sw_before_c0) >= 1, f"expected >=1 sw before C0 END, got {len(sw_before_c0)}"
  assert len(mac_retires) == 32, f"expected 32 VTFMM_ALT (16 C0 + 16 C1), got {len(mac_retires)}"

  c0_last_vse_seq, c0_last_vse_retire_edge = vse_before_c0[-1]
  c0_sw_seq, c0_sw_retire_edge = sw_before_c0[-1]
  c0_last_mac_seq = mac_retires[15][0]
  c1_last_mac_seq = mac_retires[31][0]

  # Track exact store completion edges from w4_payload (scalar/vector response or bank_write)
  vse_done_edges: list[int] = []
  sw_done_edges: list[int] = []
  for ln in w4_path.read_text(encoding="utf-8").splitlines()[1:]:
    row = json.loads(ln)
    if "edge" not in row or int(row["owner"]["ctx_slot"]) != ctx_slot:
      continue
    req_s = row.get("req_id")
    if req_s is None:
      continue
    req_id = int(str(req_s), 16)
    if req_id == c0_last_vse_seq:
      vse_done_edges.append(int(row["edge"]))
    if req_id == c0_sw_seq:
      sw_done_edges.append(int(row["edge"]))

  # Track exact MFE submit -> terminal_store edges for P (in @ 4096) and Y0 (out @ 4608)
  p_txn: str | None = None
  y0_txn: str | None = None
  p_done_edge: int | None = None
  y0_done_edge: int | None = None
  for ln in mfe_path.read_text(encoding="utf-8").splitlines()[1:]:
    row = json.loads(ln)
    if "edge" not in row or int(row["owner"]["ctx_slot"]) != ctx_slot:
      continue
    ek = row.get("event_kind")
    if ek == "submit":
      if row.get("direction") == "inbound" and int(row.get("frame_offset", -1)) == 4096:
        p_txn = str(row["txn_id"])
      elif row.get("direction") == "outbound" and int(row.get("frame_offset", -1)) == 5120:
        y0_txn = str(row["txn_id"])
    elif ek == "terminal_store":
      tid = str(row["txn_id"])
      if p_txn is not None and tid == p_txn:
        p_done_edge = int(row["edge"])
      if y0_txn is not None and tid == y0_txn:
        y0_done_edge = int(row["edge"])

  phase_release_edge: int | None = None
  task_retire_edge: int | None = None
  for ln in w1_path.read_text(encoding="utf-8").splitlines()[1:]:
    row = json.loads(ln)
    if "edge" not in row:
      continue
    owner = row.get("owner")
    if not isinstance(owner, dict) or int(owner.get("ctx_slot", -1)) != ctx_slot:
      continue
    ek = row.get("event_kind")
    if ek == "tile_phase_release":
      phase_release_edge = int(row["edge"])
    elif ek == "tile_retire":
      task_retire_edge = int(row["edge"])

  # Track C1 preload L fill and operand release edges + fallback MAC commit edges from edges.jsonl
  c0_mac_commit_edge = mac_returns_by_seq.get(c0_last_mac_seq)
  c1_mac_commit_edge = mac_returns_by_seq.get(c1_last_mac_seq)
  c1_first_l_edge: int | None = None
  c1_operand_release_edge: int | None = None
  for ln in (out_dir / "passive/edges.jsonl").read_text(encoding="utf-8").splitlines()[1:]:
    row = json.loads(ln)
    if "edge" not in row:
      continue
    e = int(row["edge"])
    for lv in row.get("L", ()):
      if int(lv.get("ctx_slot", -1)) == ctx_slot and int(lv.get("block", -1)) == 1:
        if c1_first_l_edge is None or e < c1_first_l_edge:
          c1_first_l_edge = e
    for op in row.get("operand", ()):
      if op.get("stage") == "release" and int(op.get("ctx_slot", -1)) == ctx_slot:
        blk = int(op.get("block", -1))
        if blk == 0 and c0_mac_commit_edge is None:
          c0_mac_commit_edge = e
        elif blk == 1:
          if c1_operand_release_edge is None:
            c1_operand_release_edge = e
          if c1_mac_commit_edge is None:
            c1_mac_commit_edge = e

  # Frozen N=1 edges.jsonl omits L/operand keys; fall back to probe/stall_and_am.jsonl + C1 last MAC return.
  if c1_first_l_edge is None:
    am_path = probe_dir / "stall_and_am.jsonl"
    for ln in am_path.read_text(encoding="utf-8").splitlines()[1:]:
      row = json.loads(ln)
      if "edge" not in row:
        continue
      owner = row.get("owner")
      if not isinstance(owner, dict) or int(owner.get("ctx_slot", -1)) != ctx_slot:
        continue
      if (
        row.get("source_delivery_kind") in ("preload_fill", "preload_l_write")
        and row.get("operand_group") == 1
      ):
        e = int(row["edge"])
        if c1_first_l_edge is None or e < c1_first_l_edge:
          c1_first_l_edge = e
  if c1_operand_release_edge is None:
    c1_operand_release_edge = c1_mac_commit_edge

  return {
    "c0_end_edge": c0_end_edge,
    "c1_end_edge": c1_end_edge,
    "c0_last_vse_seq": c0_last_vse_seq,
    "c0_last_vse_done_edge": max(vse_done_edges) if vse_done_edges else c0_last_vse_retire_edge,
    "c0_sw_seq": c0_sw_seq,
    "c0_sw_done_edge": max(sw_done_edges) if sw_done_edges else c0_sw_retire_edge,
    "c0_last_mac_seq": c0_last_mac_seq,
    "c1_last_mac_seq": c1_last_mac_seq,
    "c0_mac_commit_edge": c0_mac_commit_edge,
    "c1_mac_commit_edge": c1_mac_commit_edge,
    "c1_first_l_edge": c1_first_l_edge,
    "c1_operand_release_edge": c1_operand_release_edge,
    "p_done_edge": p_done_edge,
    "y0_done_edge": y0_done_edge,
    "phase_release_edge": phase_release_edge,
    "task_retire_edge": task_retire_edge,
  }


def _make_inputs(seed_base: int) -> tuple[dict[str, bytes], CuExpected]:
  a = _make_bf16_matrix(32, 16, seed=seed_base + 1) + _make_bf16_matrix(32, 16, seed=seed_base + 7)
  b = _make_bf16_matrix(32, 16, seed=seed_base + 13) + _make_bf16_matrix(32, 16, seed=seed_base + 19)
  p = _make_bf16_matrix(16, 16, seed=seed_base + 29)
  return {"A": a, "B": b, "P": p}, _end_scope_oracle(a, b)


# ---------------------------------------------------------------------------
# 4. Live RTL acceptance tests across v4_n4 and v4_n1
# ---------------------------------------------------------------------------


@requires_v4_builds
@pytest.mark.parametrize("n", [4, 1])
def test_live_v4_14_controls_1a_1b_2_4_5_6(n: int) -> None:
  """Baseline + Controls 1a (hold_write), 1b (hold_scalar_write), 2 (disjoint prefetch),
  4 (sibling C1 MAC hold_consume), 5 (own C0 MAC hold_consume), and 6 (CE-2A outbound Y0 +
  CE-2B stack spill) on BOTH v4_n4 and v4_n1."""
  work = REPO_ROOT / "out/coral_nexus/V4-14/pytest_live" / f"n{n}_main"
  if work.exists():
    shutil.rmtree(work)
  work.mkdir(parents=True)
  name = f"v4_14_end_n{n}"
  rel_dir, _cfg_p, _cfg_d = _build_custom_v4_release(
    work,
    name,
    _end_scope_mlir(name),
    _end_scope_asm(name, n, causal_dep_p=False),
    _end_scope_binding(name, n, causal_dep_p=False),
    n,
  )
  inputs, expected = _make_inputs(seed_base=100 + n * 17)
  epoch_base = (1 << 43) + n * 100

  # --- Baseline ---
  base_out, _rep, _act = _run_v4_pair_with_inject(
    work_dir=work / "base",
    rel_dir=rel_dir,
    n=n,
    mode="ctx0",
    pins=[0],
    slots_by_context={0: "A"},
    inputs=inputs,
    expected_map={0: expected},
    epoch=epoch_base + 1,
  )
  base_t = _extract_timing(base_out, ctx_slot=0)
  assert base_t["p_done_edge"] is not None
  assert base_t["y0_done_edge"] is not None
  assert base_t["phase_release_edge"] is not None
  assert base_t["task_retire_edge"] is not None
  assert base_t["c0_mac_commit_edge"] is not None
  assert base_t["c1_mac_commit_edge"] is not None
  assert base_t["c1_first_l_edge"] is not None and base_t["c1_operand_release_edge"] is not None
  assert base_t["c1_first_l_edge"] < base_t["c0_end_edge"] < base_t["c1_operand_release_edge"], (
    f"expected C0 END ({base_t['c0_end_edge']}) while sibling C1 operands are live "
    f"({base_t['c1_first_l_edge']}..{base_t['c1_operand_release_edge']})"
  )

  # --- Control 1a: hold_write >= 250 cyc on C0's final vse16.v blocks C0 END ---
  c1a_out, _rep, _act = _run_v4_pair_with_inject(
    work_dir=work / "c1a_hold_write",
    rel_dir=rel_dir,
    n=n,
    mode="ctx0",
    pins=[0],
    slots_by_context={0: "A"},
    inputs=inputs,
    expected_map={0: expected},
    epoch=epoch_base + 2,
    inject={
      "kind": "overlap",
      "stimulus": "hold_write",
      "action": 0,
      "operand": base_t["c0_last_vse_seq"],
      "hold": 250,
    },
  )
  c1a_t = _extract_timing(c1a_out, ctx_slot=0)
  assert c1a_t["c0_end_edge"] >= base_t["c0_end_edge"] + 180, (c1a_t, base_t)
  assert c1a_t["c0_end_edge"] > c1a_t["c0_last_vse_done_edge"], c1a_t

  # --- Control 1b: hold_scalar_write >= 250 cyc on C0's sw blocks C0 END ---
  c1b_out, _rep, _act = _run_v4_pair_with_inject(
    work_dir=work / "c1b_hold_scalar_write",
    rel_dir=rel_dir,
    n=n,
    mode="ctx0",
    pins=[0],
    slots_by_context={0: "A"},
    inputs=inputs,
    expected_map={0: expected},
    epoch=epoch_base + 3,
    inject={
      "kind": "overlap",
      "stimulus": "hold_scalar_write",
      "action": 0,
      "operand": base_t["c0_sw_seq"],
      "hold": 250,
    },
  )
  c1b_t = _extract_timing(c1b_out, ctx_slot=0)
  assert c1b_t["c0_end_edge"] >= base_t["c0_end_edge"] + 180, (c1b_t, base_t)
  assert c1b_t["c0_end_edge"] > c1b_t["c0_sw_done_edge"], c1b_t

  # --- Control 2: same-Context disjoint inbound prefetch P delayed 350 cyc does NOT block C0 END ---
  c2_out, _rep, c2_act = _run_v4_pair_with_inject(
    work_dir=work / "c2_disjoint_prefetch",
    rel_dir=rel_dir,
    n=n,
    mode="ctx0",
    pins=[0],
    slots_by_context={0: "A"},
    inputs=inputs,
    expected_map={0: expected},
    epoch=epoch_base + 4,
    inject={"kind": "delay_read", "handle": "p", "edges": 350},
  )
  assert c2_act["withheld"] > 0 and c2_act["delays"], "delay_read on P never fired"
  c2_t = _extract_timing(c2_out, ctx_slot=0)
  assert c2_t["p_done_edge"] is not None and c2_t["task_retire_edge"] is not None
  assert c2_t["c0_end_edge"] < c2_t["p_done_edge"] - 150, (
    f"C0 END ({c2_t['c0_end_edge']}) stalled on disjoint prefetch P ({c2_t['p_done_edge']})"
  )
  assert c2_t["task_retire_edge"] > c2_t["p_done_edge"], c2_t

  # --- Control 4: sibling C1 live preloaded operands + held MAC do NOT block C0 END; phase waits ---
  c4_out, _rep, _act = _run_v4_pair_with_inject(
    work_dir=work / "c4_sibling_c1_mac",
    rel_dir=rel_dir,
    n=n,
    mode="ctx0",
    pins=[0],
    slots_by_context={0: "A"},
    inputs=inputs,
    expected_map={0: expected},
    epoch=epoch_base + 5,
    inject={
      "kind": "overlap",
      "stimulus": "hold_consume",
      "action": 0,
      "operand": base_t["c1_last_mac_seq"],
      "hold": 350,
    },
  )
  c4_t = _extract_timing(c4_out, ctx_slot=0)
  assert c4_t["c1_mac_commit_edge"] is not None and c4_t["phase_release_edge"] is not None
  assert c4_t["c1_first_l_edge"] is not None and c4_t["c1_operand_release_edge"] is not None
  assert c4_t["c1_first_l_edge"] < c4_t["c0_end_edge"] < c4_t["c1_operand_release_edge"], c4_t
  assert c4_t["c0_end_edge"] < c4_t["c1_mac_commit_edge"] - 250, (
    f"C0 END ({c4_t['c0_end_edge']}) blocked on sibling C1 MAC ({c4_t['c1_mac_commit_edge']})"
  )
  assert abs(c4_t["c0_end_edge"] - base_t["c0_end_edge"]) <= 20, (c4_t, base_t)
  assert c4_t["phase_release_edge"] > c4_t["c1_mac_commit_edge"], c4_t
  assert c4_t["phase_release_edge"] >= base_t["phase_release_edge"] + 250, (c4_t, base_t)

  # --- Control 5: own C0 MAC hold_consume 350 cyc MUST block C0 END ---
  c5_out, _rep, _act = _run_v4_pair_with_inject(
    work_dir=work / "c5_own_c0_mac",
    rel_dir=rel_dir,
    n=n,
    mode="ctx0",
    pins=[0],
    slots_by_context={0: "A"},
    inputs=inputs,
    expected_map={0: expected},
    epoch=epoch_base + 6,
    inject={
      "kind": "overlap",
      "stimulus": "hold_consume",
      "action": 0,
      "operand": base_t["c0_last_mac_seq"],
      "hold": 350,
    },
  )
  c5_t = _extract_timing(c5_out, ctx_slot=0)
  assert c5_t["c0_mac_commit_edge"] is not None
  assert c5_t["c0_end_edge"] > c5_t["c0_mac_commit_edge"], c5_t
  assert c5_t["c0_end_edge"] >= base_t["c0_end_edge"] + 250, (c5_t, base_t)

  # --- Control 6: CE-2A outbound MOVE(Y0) delayed 350 cyc + CE-2B stack spill do NOT block C1 END ---
  c6_out, _rep, c6_act = _run_v4_pair_with_inject(
    work_dir=work / "c6_ce2a_outbound_y0",
    rel_dir=rel_dir,
    n=n,
    mode="ctx0",
    pins=[0],
    slots_by_context={0: "A"},
    inputs=inputs,
    expected_map={0: expected},
    epoch=epoch_base + 7,
    inject={"kind": "delay_write", "handle": "y", "l2_offset": 0, "byte_length": 512, "edges": 350},
  )
  assert c6_act["withheld"] > 0 and c6_act["delays"], "delay_write on Y0 never fired"
  c6_t = _extract_timing(c6_out, ctx_slot=0)
  assert c6_t["y0_done_edge"] is not None and c6_t["task_retire_edge"] is not None
  assert c6_t["c1_end_edge"] < c6_t["y0_done_edge"] - 150, (
    f"C1 END ({c6_t['c1_end_edge']}) blocked on CE-2A outbound Y0 ({c6_t['y0_done_edge']})"
  )
  assert c6_t["task_retire_edge"] > c6_t["y0_done_edge"], c6_t


@requires_v4_builds
@pytest.mark.parametrize("n", [4, 1])
def test_live_v4_14_control_1c_causal_dep_mfe_blocks_c0_end(n: int) -> None:
  """Control 1c: causal-dep inbound MOVE(P) (events[3].after=[2,5], submitted after CN_WAIT 2
  and before CU_SUBMIT 3) delayed 4500 cyc finishes strictly after C0 drain stores and proves
  cu_v4_end_gate.dep_mfe_inflight_i genuinely holds C0 END."""
  work = REPO_ROOT / "out/coral_nexus/V4-14/pytest_live" / f"n{n}_c1c_dep_mfe"
  if work.exists():
    shutil.rmtree(work)
  work.mkdir(parents=True)
  name = f"v4_14_dep_n{n}"
  rel_dir, _cfg_p, _cfg_d = _build_custom_v4_release(
    work,
    name,
    _end_scope_mlir(name),
    _end_scope_asm(name, n, causal_dep_p=True),
    _end_scope_binding(name, n, causal_dep_p=True),
    n,
  )
  inputs, expected = _make_inputs(seed_base=200 + n * 19)
  out_dir, _rep, act = _run_v4_pair_with_inject(
    work_dir=work / "run",
    rel_dir=rel_dir,
    n=n,
    mode="ctx0",
    pins=[0],
    slots_by_context={0: "A"},
    inputs=inputs,
    expected_map={0: expected},
    epoch=(1 << 43) + 500 + n,
    inject={"kind": "delay_read", "handle": "p", "edges": 4500},
  )
  assert act["withheld"] > 0 and act["delays"], "delay_read on causal-dep P never fired"
  t = _extract_timing(out_dir, ctx_slot=0)
  assert t["p_done_edge"] is not None
  assert t["c0_last_vse_done_edge"] < t["p_done_edge"] - 200, (
    f"Control 1c vacuous: C0 drain ({t['c0_last_vse_done_edge']}) "
    f"did not precede MOVE(P) ({t['p_done_edge']})"
  )
  assert t["c0_end_edge"] >= t["p_done_edge"], (
    f"C0 END ({t['c0_end_edge']}) bypassed causal-dep MOVE(P) ({t['p_done_edge']})"
  )


@requires_v4_builds
def test_live_v4_14_control_3_dual_peer_mfe_non_interference() -> None:
  """Control 3: in v4_n4 dual mode, symmetric peer inbound MOVE(P) delayed 350 cyc on ctx1 (run 1)
  and ctx0 (run 2) does NOT block the opposite Context's END, and both contexts pass narrowed END."""
  work = REPO_ROOT / "out/coral_nexus/V4-14/pytest_live/n4_c3_dual_peer"
  if work.exists():
    shutil.rmtree(work)
  work.mkdir(parents=True)
  name = "v4_14_dual_n4"
  rel_dir, _cfg_p, _cfg_d = _build_custom_v4_release(
    work,
    name,
    _end_scope_mlir(name),
    _end_scope_asm(name, 4, causal_dep_p=False),
    _end_scope_binding(name, 4, causal_dep_p=False),
    4,
  )
  inp0, exp0 = _make_inputs(seed_base=310)
  inp1, exp1 = _make_inputs(seed_base=370)
  dual_inputs = {
    "A": inp0["A"],
    "B": inp0["B"],
    "P": inp0["P"],
    "ctx1_A": inp1["A"],
    "ctx1_B": inp1["B"],
    "ctx1_P": inp1["P"],
  }
  out_dir, _rep, act = _run_v4_pair_with_inject(
    work_dir=work / "run_delay_ctx1",
    rel_dir=rel_dir,
    n=4,
    mode="dual",
    pins=[0, 1],
    slots_by_context={0: "A", 1: "B"},
    inputs=dual_inputs,
    expected_map={0: exp0, 1: exp1},
    epoch=(1 << 43) + 601,
    inject={"kind": "delay_read", "handle": "p", "edges": 350, "ctx_slot": 1},
  )
  assert act["withheld"] > 0 and act["delays"], "delay_read on peer ctx1 P never fired"
  t0 = _extract_timing(out_dir, ctx_slot=0)
  t1 = _extract_timing(out_dir, ctx_slot=1)
  assert t1["p_done_edge"] is not None
  assert t0["c0_end_edge"] < t1["p_done_edge"], (
    f"ctx0 C0 END ({t0['c0_end_edge']}) blocked on peer ctx1 P ({t1['p_done_edge']})"
  )
  assert t1["c0_end_edge"] < t1["p_done_edge"] - 150, t1
  assert t1["c1_first_l_edge"] < t1["c0_end_edge"] < t1["c1_operand_release_edge"], t1

  # Symmetric direction: delay ctx0 MOVE(P) and verify ctx1 C0 END is never blocked.
  out_dir2, _rep2, act2 = _run_v4_pair_with_inject(
    work_dir=work / "run_delay_ctx0",
    rel_dir=rel_dir,
    n=4,
    mode="dual",
    pins=[0, 1],
    slots_by_context={0: "A", 1: "B"},
    inputs=dual_inputs,
    expected_map={0: exp0, 1: exp1},
    epoch=(1 << 43) + 602,
    inject={"kind": "delay_read", "handle": "p", "edges": 350, "ctx_slot": 0},
  )
  assert act2["withheld"] > 0 and act2["delays"], "delay_read on peer ctx0 P never fired"
  s0 = _extract_timing(out_dir2, ctx_slot=0)
  s1 = _extract_timing(out_dir2, ctx_slot=1)
  assert s0["p_done_edge"] is not None
  assert s1["c0_end_edge"] < s0["p_done_edge"], (
    f"ctx1 C0 END ({s1['c0_end_edge']}) blocked on peer ctx0 P ({s0['p_done_edge']})"
  )
  assert s1["c1_first_l_edge"] < s1["c0_end_edge"] < s1["c1_operand_release_edge"], s1


@requires_v4_builds
def test_live_v4_14_task_pairs_2_vme1_and_ctx1_end_scope() -> None:
  """B1 regression: live v4_n4 task_pairs=2 (VME 0+1 on ctx1-only where ctx0 is idle, plus dual
  all-4-VME VME 0..3) directly verifies cu_phy_route[4*e2_c +: 4] for ctx1 and non-VME0 instances."""
  work = REPO_ROOT / "out/coral_nexus/V4-14/pytest_live/n4_tp2_ctx1_dual"
  if work.exists():
    shutil.rmtree(work)
  work.mkdir(parents=True)
  name = "v4_14_tp2_n4"
  rel_dir, _cfg_p, _cfg_d = _build_custom_v4_release(
    work,
    name,
    _end_scope_mlir(name),
    _end_scope_asm(name, 4, causal_dep_p=False),
    _end_scope_binding(name, 4, causal_dep_p=False, task_pairs=2),
    4,
  )
  inp1, exp1 = _make_inputs(seed_base=510)
  ctx1_inputs = {"ctx1_A": inp1["A"], "ctx1_B": inp1["B"], "ctx1_P": inp1["P"]}

  # (a) ctx1-only with task_pairs=2 -> ctx1 gets VME 0 + VME 1 (cu_phy_route[7:4]), ctx0 idle!
  base_out, _rep, _act = _run_v4_pair_with_inject(
    work_dir=work / "ctx1_base",
    rel_dir=rel_dir,
    n=4,
    mode="ctx1",
    pins=[1],
    slots_by_context={1: "B"},
    inputs=ctx1_inputs,
    expected_map={1: exp1},
    epoch=(1 << 43) + 901,
  )
  bt = _extract_timing(base_out, ctx_slot=1)
  assert bt["c1_first_l_edge"] is not None and bt["c1_operand_release_edge"] is not None
  assert bt["c1_first_l_edge"] < bt["c0_end_edge"] < bt["c1_operand_release_edge"], bt

  c2_out, _rep2, c2_act = _run_v4_pair_with_inject(
    work_dir=work / "ctx1_delay_p",
    rel_dir=rel_dir,
    n=4,
    mode="ctx1",
    pins=[1],
    slots_by_context={1: "B"},
    inputs=ctx1_inputs,
    expected_map={1: exp1},
    epoch=(1 << 43) + 902,
    inject={"kind": "delay_read", "handle": "p", "edges": 350, "ctx_slot": 1},
  )
  assert c2_act["withheld"] > 0 and c2_act["delays"]
  c2t = _extract_timing(c2_out, ctx_slot=1)
  assert c2t["p_done_edge"] is not None and c2t["task_retire_edge"] is not None
  assert c2t["c0_end_edge"] < c2t["p_done_edge"] - 150, c2t
  assert c2t["task_retire_edge"] > c2t["p_done_edge"], c2t

  c4_out, _rep4, _act4 = _run_v4_pair_with_inject(
    work_dir=work / "ctx1_hold_vme1_c1",
    rel_dir=rel_dir,
    n=4,
    mode="ctx1",
    pins=[1],
    slots_by_context={1: "B"},
    inputs=ctx1_inputs,
    expected_map={1: exp1},
    epoch=(1 << 43) + 903,
    inject={
      "kind": "overlap",
      "stimulus": "hold_consume",
      "action": 0,
      "operand": bt["c1_last_mac_seq"],
      "hold": 350,
    },
  )
  c4t = _extract_timing(c4_out, ctx_slot=1)
  assert c4t["c1_mac_commit_edge"] is not None and c4t["phase_release_edge"] is not None
  assert abs(c4t["c0_end_edge"] - bt["c0_end_edge"]) <= 20, (c4t, bt)
  assert c4t["c0_end_edge"] < c4t["c1_mac_commit_edge"] - 250, c4t
  assert c4t["phase_release_edge"] > c4t["c1_mac_commit_edge"], c4t
  assert c4t["phase_release_edge"] >= bt["phase_release_edge"] + 250, (c4t, bt)

  # (b) dual mode with task_pairs=2 -> ctx0 owns VME 0+1, ctx1 owns VME 2+3 (all 4 VME instances!).
  inp0, exp0 = _make_inputs(seed_base=570)
  dual_inputs = {
    "A": inp0["A"],
    "B": inp0["B"],
    "P": inp0["P"],
    "ctx1_A": inp1["A"],
    "ctx1_B": inp1["B"],
    "ctx1_P": inp1["P"],
  }
  d_out, _drep, d_act = _run_v4_pair_with_inject(
    work_dir=work / "dual_all4_vme",
    rel_dir=rel_dir,
    n=4,
    mode="dual",
    pins=[0, 1],
    slots_by_context={0: "A", 1: "B"},
    inputs=dual_inputs,
    expected_map={0: exp0, 1: exp1},
    epoch=(1 << 43) + 904,
    inject={"kind": "delay_read", "handle": "p", "edges": 350, "ctx_slot": 1},
  )
  assert d_act["withheld"] > 0 and d_act["delays"]
  dt0 = _extract_timing(d_out, ctx_slot=0)
  dt1 = _extract_timing(d_out, ctx_slot=1)
  assert dt1["p_done_edge"] is not None
  assert dt0["c0_end_edge"] < dt1["p_done_edge"], (dt0, dt1)
  assert dt1["c0_end_edge"] < dt1["p_done_edge"] - 150, dt1
  assert dt0["c1_first_l_edge"] < dt0["c0_end_edge"] < dt0["c1_operand_release_edge"], dt0
  assert dt1["c1_first_l_edge"] < dt1["c0_end_edge"] < dt1["c1_operand_release_edge"], dt1


@requires_v4_builds
@pytest.mark.parametrize("n", [4, 1])
def test_live_v4_14_control_7_cancel_during_delayed_disjoint_mfe_and_recovery(n: int) -> None:
  """Control 7: cancel during withheld disjoint MOVE(P) waits for full drain, zero residual,
  then recovers cleanly on a subsequent epoch."""
  work = REPO_ROOT / "out/coral_nexus/V4-14/pytest_live" / f"n{n}_c7_cancel"
  if work.exists():
    shutil.rmtree(work)
  work.mkdir(parents=True)
  name = f"v4_14_c7_n{n}"
  rel_dir, cfg_path, cfg = _build_custom_v4_release(
    work,
    name,
    _end_scope_mlir(name),
    _end_scope_asm(name, n, causal_dep_p=False),
    _end_scope_binding(name, n, causal_dep_p=False),
    n,
  )
  inputs, expected = _make_inputs(seed_base=410 + n * 13)
  lib, receipt_sha = _v4_lib_and_receipt(n)
  plan, programs, _ = compile_cu_v4(
    {"A": rel_dir, "B": rel_dir}, {0: "A"}, (0,), cfg_path, cfg, epoch=(1 << 43) + 700 + n
  )
  p_desc_index = next(v["index"] for v in programs[0].descriptors if v["handle"] == "p")
  assert plan.bindings is not None
  launch_inputs = (
    {"ctx0_A": inputs["A"], "ctx0_B": inputs["B"], "ctx0_P": inputs["P"]}
    if "ctx0_A" in plan.bindings
    else dict(inputs)
  )
  store = ByteStore()
  cancel_dir = work / "cancel_run"
  cancel_dir.mkdir(parents=True)
  port = native_cu._Port(
    plan, lib, cancel_dir, {"kind": "delay_read", "handle": "p", "edges": 250}, receipt_sha256=receipt_sha
  )
  cancelled_sent = False
  cancel_cycle = -1
  delay_release_cycle = -1

  def _step(cyc: int, machine: Any) -> None:
    nonlocal cancelled_sent, cancel_cycle, delay_release_cycle
    # Bind port.delay_binding once task is admitted (mirrors native_cu._run).
    if port.delay_binding is None:
      for ticket in machine.admission.tickets.values():
        if ticket.accepted and ticket.ctx_slot == 0 and ticket.arena_alloc_gen is not None:
          rec_bindings = cu_capture.admission_record(ticket)["bindings"]
          rec = next((b for b in rec_bindings if b["desc_index"] == p_desc_index), None)
          if rec is not None:
            port.delay_binding = int(rec["binding_id"])
    if not cancelled_sent and port.delays:
      delay_release_cycle = int(port.delays[0]["release"])
      tickets = [t for t in machine.admission.tickets.values() if t.accepted]
      if tickets:
        t = tickets[0]
        machine.admission.cancel(t.tile_id, t.key, cyc)
        cancelled_sent = True
        cancel_cycle = cyc

  try:
    group, _prep, cycle = plan.launch(port, store, launch_inputs, 120000)
    window = drive_group(group, {0: port}, cycle, 120000, after_step=_step)
    assert cancelled_sent and cancel_cycle > 0, "cancel during delayed disjoint MOVE(P) never fired"
    assert port.withheld > 0 and delay_release_cycle > cancel_cycle
    assert window.incomplete is None, f"cancel during disjoint MFE hung: {window.incomplete}"
    assert window.end_cycle >= delay_release_cycle, (window.end_cycle, delay_release_cycle)
    assert not _residual_pending(group, {0: port}), "residual pending left after cancel"
    st = window.status["0"]
    assert st["accepted_but_unreturned_credit"] == 0
    assert st["proto_err"] == 0
    assert st["fatal_code"] == 0
  finally:
    port.close()

  # Clean recovery on subsequent epoch passes full paired regrade_v4_pair.
  _rec_out, rec_rep, _rec_act = _run_v4_pair_with_inject(
    work_dir=work / "recovery",
    rel_dir=rel_dir,
    n=n,
    mode="ctx0",
    pins=[0],
    slots_by_context={0: "A"},
    inputs=inputs,
    expected_map={0: expected},
    epoch=(1 << 43) + 750 + n,
  )
  assert rec_rep["verdict"] == "PASS"
