"""Card V4-15 live RTL acceptance: MATRIX_LAST_USE functional receipt & conservation (P2-01 · CU-03, CU-08).

Covers live v4_n3, v4_n4, and v4_n1 RTL (paired normal/passive captures graded via
`cu_v4_regrade.regrade_v4_pair` + `check_v4_last_use_quota` + independent bit-exact BF16
golden checks + strict observation non-interference):
1. v4_n3 Early Peer Admission (`last_use: final_matrix_wait`) vs Whole-Task Control (`whole_task`):
   - Two 2-pair Tasks (Task A on ctx0, Task B on ctx1) on N=3 (`pair_cap=3, term_cap=14`).
   - Early-release run proves Task B's `group_admit` occurs strictly AFTER Task A's
     `tile_matrix_last_use_commit` / `group_last_use_ack` and strictly BEFORE Task A's
     `group_retire` while Task A runs its RVV tail; both Tasks produce bit-exact BF16 outputs.
   - Whole-Task control proves zero MATRIX_LAST_USE events and strict serialization
     (`group_retire(A) < group_admit(B)`).
2. v4_n3 Multi-Phase Ex5-style Non-Trigger Control (`last_use.final_phase = 1`):
   - Task A executes Phase 0 then Phase 1 then RVV tail; proves Phase 0 release NEVER fires
     `tile_matrix_last_use_commit`, which fires strictly after Phase 1 release + wait, then
     Task B admits before Task A retires.
3. v4_n3 Option A Backpressure Hold Control (`hold_last_use` >= 250 cycles):
   - Proves `tile_matrix_last_use_commit` shifts by >= 200 DUT rising edges relative to
     baseline, zero credit mutation before commit, Task B admits cleanly after commit.
4. v4_n3 Cancel-During-Hold Control (`hold_last_use` >= 5000 cycles):
   - Cancels Task while `cu_v4_lu_valid_o == 1 && cu_v4_lu_ready_i == 0`; proves uncommitted
     offer is dropped, zero residual pending / protocol errors, full budget recovery, and
     clean subsequent epoch run.
5. v4_n1 (1-pair) and v4_n4 (2-pair + 2-pair 2-slot physical cap) Live RTL Controls:
   - v4_n1: 1-pair Task emits valid MATRIX_LAST_USE (`released_pairs=1, released_terms=2`),
     completes RVV tail bit-exact.
   - v4_n4: 2-pair + 2-pair Tasks simultaneously admitted (4 pairs, 16 terminals), both emit
     MATRIX_LAST_USE cleanly and complete RVV tails bit-exact.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError
from hardware.coral_nexus.verification.checkers.cu_quota_check import check_v4_last_use_quota
from hardware.coral_nexus.verification.checkers.cu_regrade import CuExpected
from pipeline_validator.cosim import cu_capture, native_cu
from pipeline_validator.cosim.cu_execution import compile_cu_v4
from pipeline_validator.cosim.run import REPO_ROOT, _residual_pending, drive_group
from pipeline_validator.memory.byte_store import ByteStore
from pipeline_validator.package.cu_policy_contract import V4_SCHEMA
from pipeline_validator.tests.test_cu_v4_end_scope_rtl import _emit_parent_op, _run_v4_pair_with_inject
from pipeline_validator.tests.test_cu_v4_source_lock_rtl import (
  _build_custom_v4_release,
  _make_bf16_matrix,
  _matmul_bf16_ref,
  _v4_lib_and_receipt,
  requires_v4_builds,
)


def _last_use_mlir(name: str) -> str:
  return f"""builtin.module {{
  tile.program @{name}(%task : !nest.task,
      %aa : !nest.l2_buffer<64x16xbf16>,
      %bb : !nest.l2_buffer<64x16xbf16>,
      %yy : !nest.l2_buffer<32x16xbf16>)
      resource_contract = #tile.resources<allowed_profiles = [0],
        tile_l1_spm_bytes_per_context = 8192> {{
    %av = tile.subview %aa offsets = [0, 0] sizes = [64, 16] strides = [1, 1]
      : !nest.l2_view<64x16xbf16>
    %bv = tile.subview %bb offsets = [0, 0] sizes = [64, 16] strides = [1, 1]
      : !nest.l2_view<64x16xbf16>
    %yv = tile.subview %yy offsets = [0, 0] sizes = [32, 16] strides = [1, 1]
      : !nest.l2_view<32x16xbf16>
    %a = tile.alloc shape = [64, 16] dtype = "bf16" alignment = 32 : !tile.l1_buffer<64x16xbf16>
    %b = tile.alloc shape = [64, 16] dtype = "bf16" alignment = 32 : !tile.l1_buffer<64x16xbf16>
    %y = tile.alloc shape = [32, 16] dtype = "bf16" alignment = 32 : !tile.l1_buffer<32x16xbf16>
    %scr = tile.alloc shape = [16, 16] dtype = "bf16" alignment = 32 : !tile.l1_buffer<16x16xbf16>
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
      %A : !nest.global_memref<64x16xbf16>,
      %B : !nest.global_memref<64x16xbf16>,
      %Y : !nest.global_memref<32x16xbf16>) placement = 1
      resource_contract = #nest.context_resources<l2_mode = 0, allowed_profiles = [0],
        logical_tasks = 1, l2_spm_bytes = 16384, requested_contexts_per_tile = 1> {{
    %ga = nest.subview %A offsets = [0, 0] sizes = [64, 16] strides = [1, 1]
      : !nest.global_view<64x16xbf16>
    %gb = nest.subview %B offsets = [0, 0] sizes = [64, 16] strides = [1, 1]
      : !nest.global_view<64x16xbf16>
    %gy = nest.subview %Y offsets = [0, 0] sizes = [32, 16] strides = [1, 1]
      : !nest.global_view<32x16xbf16>
    %a = nest.alloc slot = "a" role = "in" shape = [64, 16] dtype = "bf16"
      alignment = 256 : !nest.l2_buffer<64x16xbf16>
    %b = nest.alloc slot = "b" role = "in" shape = [64, 16] dtype = "bf16"
      alignment = 256 : !nest.l2_buffer<64x16xbf16>
    %y = nest.alloc slot = "y" role = "out" shape = [32, 16] dtype = "bf16"
      alignment = 256 : !nest.l2_buffer<32x16xbf16>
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


def _last_use_asm(name: str, n: int, *, two_phase: bool = False, rvv_tail_iters: int = 240) -> str:
  c0_seed = _emit_parent_op(n, 0, "VTZERO 0")
  c0_mac = _emit_parent_op(n, 1, "VTFMM_ALT 0,8,16")
  c0_dr = _emit_parent_op(n, 2, "VTMV_V_T 4,RX_T0")
  c1_seed = _emit_parent_op(n, 3, "VTZERO 0")
  c1_mac = _emit_parent_op(n, 4, "VTFMM_ALT 0,8,16")
  c1_dr = _emit_parent_op(n, 5, "VTMV_V_T 4,RX_T0")

  if two_phase:
    p0_open = "  CU_SUBMIT 2\n  CN_WAIT 2\n  CU_SUBMIT 3"
    p1_open = "  CU_SUBMIT 4\n  CN_WAIT 4\n  CU_SUBMIT 5"
    c1_wait = "  CN_WAIT 5"
    finish_act = 6
  else:
    p0_open = "  CU_SUBMIT 2\n  CN_WAIT 2\n  CU_SUBMIT 3\n  CU_SUBMIT 4"
    p1_open = ""
    c1_wait = "  CN_WAIT 4"
    finish_act = 5

  return f"""/* V4-15 MATRIX_LAST_USE kernel (n={n}, two_phase={two_phase}, tail={rvv_tail_iters}). */
#include "cu_fuse.inc"
#include "cu_multi.inc"

  CU_BEGIN {name}
{p0_open}

  /* --- C0 (phase 0): SEED + 16 TK2 MACs + DRAIN -> Y0 (@ a0+4096) --- */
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

  li s1,4096
  add s1,a0,s1
  li t0,0
  li t3,16
.Lc0_dr:
  CU_ACC_MODE
{c0_dr}
  CN_VSET_E16_M2 16
  vfncvtbf16.f.f.w v24,v4
  vse16.v v24,(s1)
  addi s1,s1,32
  addi t0,t0,1
  addi t3,t3,-1
  bne t3,x0,.Lc0_dr

  csrrwi x0,CN_CSR_NEXUS_CU_CHAIN_END,0
  CN_WAIT 3

{p1_open}
  /* --- C1 (phase 0 or phase 1): SEED + 16 TK2 MACs + DRAIN -> Y1 (@ a0+4608) --- */
  CU_ACC_MODE
{c1_seed}
  li t0,1024
  add t0,a0,t0
  li t1,3072
  add t1,a0,t1
  li t3,16
.Lc1_mac:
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
  CU_TK2_MODE 16
{c1_mac}
  addi t3,t3,-1
  bne t3,x0,.Lc1_mac

  li s1,4608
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

  csrrwi x0,CN_CSR_NEXUS_CU_CHAIN_END,1
{c1_wait}

  /* --- Post-MATRIX_LAST_USE RVV tail: pure scalar/RVV register loop first (lsu_outstanding==0)
         then L1 scratch vector load/store proving bindings_ready stays intact after lockout --- */
  li t3,{rvv_tail_iters}
  li t4,0
.Lrvv_tail_alu:
  addi t4,t4,1
  addi t4,t4,1
  addi t4,t4,1
  addi t4,t4,1
  addi t4,t4,1
  addi t4,t4,1
  addi t3,t3,-1
  bne t3,x0,.Lrvv_tail_alu

  li s1,4096
  add s1,a0,s1
  li t5,5120
  add t5,a0,t5
  li t3,16
.Lrvv_tail_mem:
  CN_VSET_E16_M2 16
  vle16.v v24,(s1)
  vse16.v v24,(t5)
  addi s1,s1,32
  addi t5,t5,32
  addi t3,t3,-1
  bne t3,x0,.Lrvv_tail_mem

  CN_SIGNAL_PHASE 0
  CU_FINISH {finish_act}
"""


def _last_use_binding(
  name: str, n: int, *, task_pairs: int, last_use_mode: str = "final_matrix_wait", two_phase: bool = False
) -> dict[str, Any]:
  operations = [
    {"chain": 0, "step": "seed", "mode": "FP32-MAC"},
    {"chain": 0, "step": "mac", "mode": "BF16-MAC-TK2"},
    {"chain": 0, "step": "drain", "mode": "FP32-MAC"},
    {"chain": 1, "step": "seed", "mode": "FP32-MAC"},
    {"chain": 1, "step": "mac", "mode": "BF16-MAC-TK2"},
    {"chain": 1, "step": "drain", "mode": "FP32-MAC"},
  ]
  if two_phase:
    actions = [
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
      {"kind": "phase", "instances": 1, "event": 2},
      {"kind": "chain", "logical_slot": 0, "bank": 0, "event": 3},
      {"kind": "phase", "instances": 1, "event": 4},
      {"kind": "chain", "logical_slot": 0, "bank": 0, "event": 5},
      {
        "kind": "move",
        "carrier": "static_index",
        "binding": 2,
        "direction": "frame_to_l2",
        "l2_offset": 0,
        "frame_offset": 4096,
        "byte_length": 1024,
        "event": 6,
      },
    ]
    events = [
      {"after": []},
      {"after": []},
      {"after": [0, 1]},
      {"after": [2]},
      {"after": [3]},
      {"after": [4]},
      {"after": [3, 5]},
    ]
    c1_phase = 1
    c1_fg = 0
    lu_obj: dict[str, Any] = (
      {"mode": "final_matrix_wait", "final_phase": 1, "wait_events": [5]}
      if last_use_mode == "final_matrix_wait"
      else {"mode": "whole_task"}
    )
  else:
    actions = [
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
        "direction": "frame_to_l2",
        "l2_offset": 0,
        "frame_offset": 4096,
        "byte_length": 1024,
        "event": 5,
      },
    ]
    events = [
      {"after": []},
      {"after": []},
      {"after": [0, 1]},
      {"after": [2]},
      {"after": [2]},
      {"after": [3, 4]},
    ]
    c1_phase = 0
    c1_fg = 0 if task_pairs == 2 else 1
    lu_obj = (
      {"mode": "final_matrix_wait", "final_phase": 0, "wait_events": [3, 4]}
      if last_use_mode == "final_matrix_wait"
      else {"mode": "whole_task"}
    )

  return {
    "schema": "cn_binding/v1",
    "kernel": name,
    "layout": ["A", "B"],
    "numeric_profile_id": "w3_bf16_fp32_rod_v1",
    "target": f"cu_c2_n{n}",
    "patch_mask": [],
    "manifest_kernel": {
      "entry_class": "cu_frame",
      "kernel_id": f"K-V4-15-{name.upper()}",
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
      ],
      "outs": [
        {
          "handle": "y",
          "external": "Y",
          "actual_view": "l1:2",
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
        "actions": actions,
        "events": events,
        "operations": operations,
        "views": [
          {"offset": 0, "byte_length": 2048, "readable": True, "writable": True},
          {"offset": 2048, "byte_length": 2048, "readable": True, "writable": True},
          {"offset": 4096, "byte_length": 1024, "readable": True, "writable": True},
          {"offset": 5120, "byte_length": 512, "readable": True, "writable": True},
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
            "phase": c1_phase,
            "source": "preload",
            "family": "reference",
            "m": 16,
            "n": 16,
            "k": 32,
            "m_mask": 0xFFFF,
            "n_mask": 0xFFFF,
            "slice_k": 32,
            "first_group": c1_fg,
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
            "binding": 2,
            "l2_offset": 0,
            "byte_length": 512,
            "value_id": 5,
            "dtype": "bf16",
            "shape": [16, 16],
            "layout": "contiguous_row_major",
          },
          {
            "binding": 2,
            "l2_offset": 512,
            "byte_length": 512,
            "value_id": 7,
            "dtype": "bf16",
            "shape": [16, 16],
            "layout": "contiguous_row_major",
          },
        ],
        "last_use": lu_obj,
      },
    },
  }


def _make_lu_inputs(seed_base: int) -> tuple[dict[str, bytes], CuExpected]:
  a = _make_bf16_matrix(64, 16, seed=seed_base)
  b = _make_bf16_matrix(64, 16, seed=seed_base + 17)
  y0, vf0, rf0 = _matmul_bf16_ref(a[:1024], b[:1024], k=32)
  y1, vf1, rf1 = _matmul_bf16_ref(a[1024:2048], b[1024:2048], k=32)
  assert y0 != y1
  return {"A": a, "B": b}, CuExpected(outputs={"Y": y0 + y1}, vme_flags=vf0 | vf1, rvv_flags=rf0 | rf1)


def _read_w1_rows(out_dir: Path) -> list[dict[str, Any]]:
  path = out_dir / "passive/probe/w1_budget.jsonl"
  rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
  return [r for r in rows if "event_kind" in r]


@requires_v4_builds
def test_live_v4_15_n3_early_peer_admission_vs_whole_task_and_hold() -> None:
  """Live v4_n3: 2-pair A + 2-pair B early peer admission, whole-Task control, and 250-cyc hold."""
  work = REPO_ROOT / "out/coral_nexus/V4-15/pytest_live/n3_early_vs_whole"
  if work.exists():
    shutil.rmtree(work)
  work.mkdir(parents=True)

  name_early = "v4_15_lu_early_n3"
  rel_early, _, _ = _build_custom_v4_release(
    work / "rel_early",
    name_early,
    _last_use_mlir(name_early),
    _last_use_asm(name_early, 3, two_phase=False, rvv_tail_iters=160),
    _last_use_binding(name_early, 3, task_pairs=2, last_use_mode="final_matrix_wait"),
    3,
  )
  name_whole = "v4_15_lu_whole_n3"
  rel_whole, _, _ = _build_custom_v4_release(
    work / "rel_whole",
    name_whole,
    _last_use_mlir(name_whole),
    _last_use_asm(name_whole, 3, two_phase=False, rvv_tail_iters=160),
    _last_use_binding(name_whole, 3, task_pairs=2, last_use_mode="whole_task"),
    3,
  )

  inp0, exp0 = _make_lu_inputs(seed_base=701)
  inp1, exp1 = _make_lu_inputs(seed_base=757)
  dual_inputs = {"A": inp0["A"], "B": inp0["B"], "ctx1_A": inp1["A"], "ctx1_B": inp1["B"]}

  # 1. Early-release baseline: Task B MUST admit after Task A MATRIX_LAST_USE and before Task A retire!
  out_early, rep_early, _ = _run_v4_pair_with_inject(
    work_dir=work / "run_early",
    rel_dir=rel_early,
    n=3,
    mode="dual",
    pins=[0, 1],
    slots_by_context={0: "A", 1: "B"},
    inputs=dual_inputs,
    expected_map={0: exp0, 1: exp1},
    epoch=(1 << 44) + 101,
  )
  assert rep_early["verdict"] == "PASS"
  w1_early = _read_w1_rows(out_early)
  q_early = check_v4_last_use_quota(w1_early, instances=3, require_early_overlap=True)
  assert len(q_early["early_overlap_pairs"]) >= 1
  assert len(q_early["tile_lu_commits"]) == 2 and len(q_early["group_lu_acks"]) == 2

  early_commit_edges = sorted(
    int(r["edge"]) for r in w1_early if r["event_kind"] == "tile_matrix_last_use_commit"
  )
  assert len(early_commit_edges) == 2

  # 2. Whole-Task control: zero MATRIX_LAST_USE events, strict serialization!
  out_whole, rep_whole, _ = _run_v4_pair_with_inject(
    work_dir=work / "run_whole",
    rel_dir=rel_whole,
    n=3,
    mode="dual",
    pins=[0, 1],
    slots_by_context={0: "A", 1: "B"},
    inputs=dual_inputs,
    expected_map={0: exp0, 1: exp1},
    epoch=(1 << 44) + 102,
  )
  assert rep_whole["verdict"] == "PASS"
  w1_whole = _read_w1_rows(out_whole)
  q_whole = check_v4_last_use_quota(w1_whole, instances=3, require_early_overlap=False)
  assert q_whole["tile_lu_commits"] == {} and q_whole["group_lu_acks"] == {}
  assert q_whole["early_overlap_pairs"] == []
  try:
    check_v4_last_use_quota(w1_whole, instances=3, require_early_overlap=True)
    raise AssertionError("whole-Task control must not satisfy require_early_overlap=True")
  except CaptureError:
    pass

  # 3. Option A backpressure hold control (hold_last_use = 250 cycles): commit edge shifts >= 200 edges!
  out_hold, rep_hold, _ = _run_v4_pair_with_inject(
    work_dir=work / "run_hold",
    rel_dir=rel_early,
    n=3,
    mode="dual",
    pins=[0, 1],
    slots_by_context={0: "A", 1: "B"},
    inputs=dual_inputs,
    expected_map={0: exp0, 1: exp1},
    epoch=(1 << 44) + 103,
    inject={"kind": "overlap", "stimulus": "hold_last_use", "action": 0, "operand": 0, "hold": 250},
  )
  assert rep_hold["verdict"] == "PASS"
  w1_hold = _read_w1_rows(out_hold)
  check_v4_last_use_quota(w1_hold, instances=3, require_early_overlap=True)
  hold_commit_edges = sorted(
    int(r["edge"]) for r in w1_hold if r["event_kind"] == "tile_matrix_last_use_commit"
  )
  assert len(hold_commit_edges) == 2
  assert hold_commit_edges[0] >= early_commit_edges[0] + 200, (
    f"hold_last_use=250 did not delay first commit: "
    f"base={early_commit_edges[0]} hold={hold_commit_edges[0]}"
  )


@requires_v4_builds
def test_live_v4_15_n3_two_phase_ex5_non_trigger_control() -> None:
  """Live v4_n3 2-phase Ex5 control: Phase 0 MUST NOT trigger MATRIX_LAST_USE; Phase 1 MUST."""
  work = REPO_ROOT / "out/coral_nexus/V4-15/pytest_live/n3_two_phase_ex5"
  if work.exists():
    shutil.rmtree(work)
  work.mkdir(parents=True)

  name = "v4_15_ex5_2p_n3"
  rel_dir, _, _ = _build_custom_v4_release(
    work / "rel",
    name,
    _last_use_mlir(name),
    _last_use_asm(name, 3, two_phase=True, rvv_tail_iters=160),
    _last_use_binding(name, 3, task_pairs=2, last_use_mode="final_matrix_wait", two_phase=True),
    3,
  )
  inp0, exp0 = _make_lu_inputs(seed_base=811)
  inp1, exp1 = _make_lu_inputs(seed_base=863)
  dual_inputs = {"A": inp0["A"], "B": inp0["B"], "ctx1_A": inp1["A"], "ctx1_B": inp1["B"]}

  out_dir, rep, _ = _run_v4_pair_with_inject(
    work_dir=work / "run",
    rel_dir=rel_dir,
    n=3,
    mode="dual",
    pins=[0, 1],
    slots_by_context={0: "A", 1: "B"},
    inputs=dual_inputs,
    expected_map={0: exp0, 1: exp1},
    epoch=(1 << 44) + 201,
  )
  assert rep["verdict"] == "PASS"
  w1_rows = _read_w1_rows(out_dir)
  check_v4_last_use_quota(w1_rows, instances=3, require_early_overlap=True)
  # Verify Phase 0 release NEVER precedes a premature MATRIX_LAST_USE before Phase 1 release!
  for slot in (0, 1):
    slot_rels = [
      int(r["edge"])
      for r in w1_rows
      if r["event_kind"] == "tile_phase_release" and int(r["owner"]["ctx_slot"]) == slot
    ]
    slot_commits = [
      int(r["edge"])
      for r in w1_rows
      if r["event_kind"] == "tile_matrix_last_use_commit" and int(r["owner"]["ctx_slot"]) == slot
    ]
    assert len(slot_rels) == 2 and len(slot_commits) == 1, (slot, slot_rels, slot_commits)
    assert slot_commits[0] > slot_rels[1] > slot_rels[0], (
      f"ctx{slot}: MATRIX_LAST_USE ({slot_commits[0]}) must occur strictly after Phase 1 release "
      f"({slot_rels[1]}), never after Phase 0 ({slot_rels[0]})"
    )


@requires_v4_builds
def test_live_v4_15_n3_cancel_during_hold_and_recovery() -> None:
  """Live v4_n3: cancel while MATRIX_LAST_USE is held drops uncommitted receipt & recovers cleanly."""
  work = REPO_ROOT / "out/coral_nexus/V4-15/pytest_live/n3_cancel_hold"
  if work.exists():
    shutil.rmtree(work)
  work.mkdir(parents=True)

  name = "v4_15_cancel_n3"
  rel_dir, cfg_path, cfg = _build_custom_v4_release(
    work / "rel",
    name,
    _last_use_mlir(name),
    _last_use_asm(name, 3, two_phase=False, rvv_tail_iters=250),
    _last_use_binding(name, 3, task_pairs=2, last_use_mode="final_matrix_wait"),
    3,
  )
  inputs, expected = _make_lu_inputs(seed_base=907)
  lib, receipt_sha = _v4_lib_and_receipt(3)
  plan, _programs, _ = compile_cu_v4(
    {"A": rel_dir, "B": rel_dir}, {0: "A"}, (0,), cfg_path, cfg, epoch=(1 << 44) + 301
  )
  assert plan.bindings is not None
  launch_inputs = (
    {"ctx0_A": inputs["A"], "ctx0_B": inputs["B"]} if "ctx0_A" in plan.bindings else dict(inputs)
  )
  store = ByteStore()
  cancel_dir = work / "cancel_run"
  cancel_dir.mkdir(parents=True)
  port = native_cu._Port(plan, lib, cancel_dir, {}, receipt_sha256=receipt_sha)
  cancelled = False
  admitted_cycle = -1

  def _step(cyc: int, machine: Any) -> None:
    nonlocal cancelled, admitted_cycle
    tickets = [t for t in machine.admission.tickets.values() if t.accepted]
    if tickets and admitted_cycle < 0:
      admitted_cycle = cyc
    # Wait until after Phase 0 completes (~7550 edges) and hold_last_use=12000 holds
    # cu_v4_lu_valid_o uncommitted while Task remains in its 250-iter RVV tail!
    if not cancelled and admitted_cycle >= 0 and cyc >= admitted_cycle + 8200 and tickets:
      t = tickets[0]
      assert not t.last_use_locked, "hold_last_use=12000 must keep receipt uncommitted before cancel"
      machine.admission.cancel(t.tile_id, t.key, cyc)
      cancelled = True

  try:
    cu_capture.open_v4_probe(port.abi, cancel_dir / "probe", "0" * 64)
    native_cu._exercise(port, "hold_last_use", 0, 0, 12000)
    group, _prep, cycle = plan.launch(port, store, launch_inputs, 120000)
    window = drive_group(group, {0: port}, cycle, 120000, after_step=_step)
    assert cancelled, "cancel during hold_last_use never fired"
    assert window.incomplete is None, f"cancel during hold_last_use hung: {window.incomplete}"
    assert group.admission.stats["last_use_applied"] == 0
    assert not _residual_pending(group, {0: port})
    st = window.status["0"]
    assert st["accepted_but_unreturned_credit"] == 0
    assert st["proto_err"] == 0
    assert st["fatal_code"] == 0
    snap = group.admission.cu_budget_snapshot(0)
    assert snap is not None and snap["used_pairs"] == 0 and snap["used_terminals"] == 0
    assert snap["reserves"] == snap["releases"] == 1
  finally:
    port.close()

  # Non-vacuity proof: Tile MUST have released Phase 0 AND locked MATRIX_LAST_USE locally,
  # while ZERO tile_matrix_last_use_commit crossed Option A before cancel dropped it!
  w1_cancel = [
    r
    for r in (
      json.loads(line)
      for line in (cancel_dir / "probe/w1_budget.jsonl").read_text(encoding="utf-8").splitlines()
      if line.strip()
    )
    if "event_kind" in r
  ]
  rel_edges = [int(r["edge"]) for r in w1_cancel if r["event_kind"] == "tile_phase_release"]
  assert rel_edges, "cancel_during_hold vacuous: Phase 0 never released before cancel"
  assert any(
    r.get("edge") is not None and int(r["edge"]) > rel_edges[0] and int(r["last_use_locked"]) == 1
    for r in w1_cancel
  ), "cancel_during_hold vacuous: Tile never reached last_use_locked=1 before cancel"
  assert not any(r["event_kind"] == "tile_matrix_last_use_commit" for r in w1_cancel), (
    "hold_last_use leaked a MATRIX_LAST_USE commit before cancel"
  )

  # Clean recovery on subsequent epoch passes full regrade_v4_pair.
  _rec_out, rec_rep, _ = _run_v4_pair_with_inject(
    work_dir=work / "recovery",
    rel_dir=rel_dir,
    n=3,
    mode="ctx0",
    pins=[0],
    slots_by_context={0: "A"},
    inputs=inputs,
    expected_map={0: expected},
    epoch=(1 << 44) + 302,
  )
  assert rec_rep["verdict"] == "PASS"


@requires_v4_builds
def test_live_v4_15_n1_and_n4_two_slot_cap() -> None:
  """Live v4_n1 (1-pair) and v4_n4 (2-pair + 2-pair 2-slot physical cap) MATRIX_LAST_USE controls."""
  work = REPO_ROOT / "out/coral_nexus/V4-15/pytest_live/n1_and_n4"
  if work.exists():
    shutil.rmtree(work)
  work.mkdir(parents=True)

  # 1. v4_n1 (1-pair)
  name_n1 = "v4_15_lu_n1"
  rel_n1, _, _ = _build_custom_v4_release(
    work / "rel_n1",
    name_n1,
    _last_use_mlir(name_n1),
    _last_use_asm(name_n1, 1, two_phase=False, rvv_tail_iters=80),
    _last_use_binding(name_n1, 1, task_pairs=1, last_use_mode="final_matrix_wait"),
    1,
  )
  inp_n1, exp_n1 = _make_lu_inputs(seed_base=953)
  out_n1, rep_n1, _ = _run_v4_pair_with_inject(
    work_dir=work / "run_n1",
    rel_dir=rel_n1,
    n=1,
    mode="ctx0",
    pins=[0],
    slots_by_context={0: "A"},
    inputs=inp_n1,
    expected_map={0: exp_n1},
    epoch=(1 << 44) + 401,
  )
  assert rep_n1["verdict"] == "PASS"
  w1_n1 = _read_w1_rows(out_n1)
  q_n1 = check_v4_last_use_quota(w1_n1, instances=1, require_early_overlap=False)
  assert len(q_n1["tile_lu_commits"]) == 1 and len(q_n1["group_lu_acks"]) == 1

  # 2. v4_n4 (2-pair + 2-pair simultaneous 2-slot physical cap: 4 pairs, 16 terminals)
  name_n4 = "v4_15_lu_n4"
  rel_n4, _, _ = _build_custom_v4_release(
    work / "rel_n4",
    name_n4,
    _last_use_mlir(name_n4),
    _last_use_asm(name_n4, 4, two_phase=False, rvv_tail_iters=160),
    _last_use_binding(name_n4, 4, task_pairs=2, last_use_mode="final_matrix_wait"),
    4,
  )
  inp0, exp0 = _make_lu_inputs(seed_base=1009)
  inp1, exp1 = _make_lu_inputs(seed_base=1061)
  dual_inputs = {"A": inp0["A"], "B": inp0["B"], "ctx1_A": inp1["A"], "ctx1_B": inp1["B"]}
  out_n4, rep_n4, _ = _run_v4_pair_with_inject(
    work_dir=work / "run_n4",
    rel_dir=rel_n4,
    n=4,
    mode="dual",
    pins=[0, 1],
    slots_by_context={0: "A", 1: "B"},
    inputs=dual_inputs,
    expected_map={0: exp0, 1: exp1},
    epoch=(1 << 44) + 402,
  )
  assert rep_n4["verdict"] == "PASS"
  w1_n4 = _read_w1_rows(out_n4)
  q_n4 = check_v4_last_use_quota(w1_n4, instances=4, require_early_overlap=False)
  assert q_n4["max_reserved_pairs"] == 4 and q_n4["max_reserved_terminals"] == 16
  assert len(q_n4["tile_lu_commits"]) == 2 and len(q_n4["group_lu_acks"]) == 2
