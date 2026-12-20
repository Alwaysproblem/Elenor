"""Card V4-13 acceptance: N=1 same-slot dual-bank chain selection & return without SELECT (P1-04 · CU-04).

Covers:
1. Host-always tests:
   - `cu_n1_check.check_n1` defaults `allow_dual_bank=False`, accepts dual-bank & AM0->AM1->AM0 reopen
     when `allow_dual_bank=True`, rejects dual-bank when `allow_dual_bank=False`, and rejects >2 open
     simultaneous chains even when `allow_dual_bank=True`.
   - C11 `cn_exec_check_v4_exec_table` accepts N=1 `bank=1` & multi-chain with disjoint PC windows
     (incl. known vector `n1_dual_am_no_selector`) and refuses overlapping same-phase same-step PC
     windows with `CN_V4_REJ_OVERLAPPING_N1_PARENT_PC_WINDOWS` (19).
2. Live `v4_n1` dual-AM concurrent `M(C1, bank1) ∩ D(C0, bank0)` WITHOUT `SELECT` (VRF, disjoint
   `__cn_op_begin_*`/`__cn_op_end_*`): bit-exact outputs & flags, `cu_v4_regrade` PASS,
   `uce_issue` `vme_drain > 0`, `same_edge_md_by_instance["0"] > 0`,
   `observed_banks_by_owner_instance == [0, 1]`, `cu_n1_check(..., allow_dual_bank=True)` PASS and
   `allow_dual_bank=False` FAIL.
3. Live `v4_n1` backpressured `M(C1, bank1) ∩ D(C0, bank0)` via `bp_cu_exercise_v1("hold_consume", ...)`
   on C0's drain: proves C1 computes on bank 1 while C0's drain is held, outputs stay bit-exact.
4. Live `v4_n1` bank-1-only (`observed_banks == [1]`) in `ctx0` AND `dual` (`ctx0` + `ctx1`) proving
   bank-1 independence and dual-context isolation with zero mutable `n1_owner_q` (`R2-C1`).
5. Live `v4_n1` 3-block rotating `AM0 -> AM1 -> AM0` with PRELOAD (`first_groups=(0,1,0)`, inverted
   `(1,0,1)`, and shared source-lock A across C0 & C1): bit-exact outputs/flags,
   `same_edge_md_by_instance["0"] > 0`, `same_edge_lmd_by_instance["0"] > 0`, exact
   `n1_observed_groups`, and zero source-lock verifier errors.
6. Five live `v4_n1` negative controls:
   (1) Overlapping same-phase same-step PC windows statically refused (reason 19) & rejected on live RTL.
   (2) Live `0x7da` (`CU_SELECT`) statically refused & traps as illegal CSR on live `v4_n1`.
   (3) Unmatched / closed-bank parent rejected with dual-context isolation (peer completes bit-exact).
   (4) `delayed_drain_c2_preempts_am0`: illegal early AM0 reopen before W6 WAIT refused + delayed-drain
       safe protection succeeds without corrupting AM0.
   (5) Live mid-flight cancel/fault drain completion on dual-bank N=1 (`outstanding == 0`, zero residual).
"""

from __future__ import annotations

import base64
import copy
import ctypes
import hashlib
import json
import shutil
import struct
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
import yaml

from hardware.coral_nexus.verification.checkers import (
  cu_n1_check,
  cu_v4_regrade,
)
from hardware.coral_nexus.verification.checkers.cu_edges_check import (
  CaptureError,
  iter_pair_rows,
  read_pair_window,
)
from hardware.coral_nexus.verification.checkers.cu_regrade import CuExpected
from hardware.coral_nexus.verification.contracts.cu_v4_codec import (
  HEADER_STRUCT,
  OPERATION_STRUCT,
)
from hardware.coral_nexus.verification.unit.cu import run_n1_execution as n1_run
from pipeline_validator.cosim import abi as cn_abi, cu_capture, cu_exec_abi as cu_exec, cu_plan
from pipeline_validator.cosim.cu_execution import compile_cu_v4
from pipeline_validator.cosim.rtl_backend import RtlTileBackend
from pipeline_validator.cosim.run import (
  REPO_ROOT,
  _fault_records,
  _residual_pending,
  drive_group,
  run_cosim,
)
from pipeline_validator.memory.byte_store import ByteStore
from pipeline_validator.package.cu_policy_contract import V4_SCHEMA
from pipeline_validator.tests.test_cu_v4_exec_rtl import (
  V4_VECTORS_JSON,
  _build_v4_kernel_release,
  _c11_exec_check,
  c11_v4_exec_lib,
)
from pipeline_validator.tests.test_cu_v4_first_group_rtl import (
  _bf16_ab_y_mlir,
  _rot3_oracle,
)
from pipeline_validator.tests.test_cu_v4_source_lock_rtl import (
  _build_custom_v4_release,
  _make_bf16_matrix,
  _matmul_bf16_ref,
  _repo_rel,
  _run_v4_scenario,
  _v4_lib_and_receipt,
  requires_v4_builds,
)

# Ensure pytest sees the imported fixture cleanly.
_C11_FIXTURE = c11_v4_exec_lib

_CN_V4_REJ_OVERLAPPING_N1_PARENT_PC_WINDOWS = 19
_NOP_WORD = 0x00000013
_CSRRWI_X0_SELECT0_WORD = (0x7DA << 20) | (0 << 15) | (5 << 12) | (0 << 7) | 0x73


# ---------------------------------------------------------------------------
# 1. Host-always unit tests: cu_n1_check & C11 cu_exec_v4_check
# ---------------------------------------------------------------------------


def _synthetic_n1_owner() -> dict[str, Any]:
  return {
    "tile_id": 0,
    "ctx_slot": 0,
    "ctx_generation": 1,
    "task_key": {
      "launch_generation": 1,
      "root_launch_generation": 1,
      "dispatch_ordinal": 0,
      "task_id": 1,
      "context_handle": 1,
    },
  }


def _synthetic_n1_row(edge: int, **updates: Any) -> dict[str, Any]:
  row: dict[str, Any] = {
    "run": "00" * 32,
    "tile": 0,
    "edge": edge,
    "instance": 0,
    "owner": None,
    "phase_generation": None,
    "entries": [],
    "compute": [],
    "vector": None,
    "transport": [],
    "helper": None,
    "terminal": [],
    "phase_signal": None,
  }
  row.update(updates)
  return row


def _synthetic_dual_bank_n1_trace(*, open_third_simultaneously: bool = False) -> tuple[dict, list[dict]]:
  owner = _synthetic_n1_owner()
  window = {
    "first_edge": 1,
    "admissions": [
      {
        "owner": owner,
        "frame_generation": 1,
        "bindings": [
          {
            "binding_id": 1,
            "binding_generation": 1,
            "dir_in": 1,
            "readable": 1,
            "writable": 0,
            "frame_offset": 0,
            "binding_offset": 0,
            "bytes": 64,
          }
        ],
      }
    ],
  }
  mv_base = {
    "owner": owner,
    "frame_generation": 1,
    "binding": 1,
    "binding_generation": 1,
    "inbound": 1,
    "move_key": 90,
    "ctx_slot": 0,
    "ctx_generation": 1,
    "segment": 1,
    "frame_offset": 0,
    "l2_offset": 0,
    "length": 4,
    "status": 0,
    "credit_delta": 0,
  }
  rows: list[dict[str, Any]] = [
    _synthetic_n1_row(1, entries=[{"owner": owner, "frame_generation": 1, "frame_base": 0x10000}]),
    _synthetic_n1_row(
      2,
      vector={
        "stage": "request",
        "ctx_slot": 0,
        "ctx_generation": 1,
        "op_seq": 5,
        "subop": 0,
        "address": 0x10000,
        "length": 32,
        "write": 0,
      },
      transport=[
        {
          **mv_base,
          "stage": "submit",
          "logical_slot": 9,
          "incarnation": 1,
          "action": 0,
          "op_seq": 1,
          "credit_delta": 1,
        },
        {
          "stage": "phase_open",
          "owner": owner,
          "frame_generation": 1,
          "logical_slot": 0,
          "incarnation": 1,
          "move_key": 100,
          "action": 2,
          "op_seq": 10,
          "credit_delta": 0,
          "grant_generation": 1,
        },
      ],
    ),
    _synthetic_n1_row(
      3,
      vector={
        "stage": "response",
        "ctx_slot": 0,
        "ctx_generation": 1,
        "op_seq": 5,
        "subop": 0,
        "address": 0x10000,
        "length": 32,
        "write": 0,
        "matched": 1,
        "status": 0,
      },
      transport=[
        {**mv_base, "stage": "remote_req"},
        {
          "stage": "chain_open",
          "owner": owner,
          "frame_generation": 1,
          "logical_slot": 1,
          "incarnation": 1,
          "move_key": 101,
          "action": 3,
          "op_seq": 11,
          "credit_delta": 0,
          "grant_generation": 1,
          "instance_mask": 1,
        },
      ],
    ),
    _synthetic_n1_row(
      4,
      owner=owner,
      phase_generation=1,
      transport=[
        {**mv_base, "stage": "remote_rsp"},
        {
          "stage": "chain_open",
          "owner": owner,
          "frame_generation": 1,
          "logical_slot": 2,
          "incarnation": 1,
          "move_key": 102,
          "action": 4,
          "op_seq": 12,
          "credit_delta": 0,
          "grant_generation": 1,
          "instance_mask": 1,
        },
      ],
    ),
  ]
  if open_third_simultaneously:
    rows.append(
      _synthetic_n1_row(
        5,
        owner=owner,
        phase_generation=1,
        transport=[
          {
            "stage": "chain_open",
            "owner": owner,
            "frame_generation": 1,
            "logical_slot": 3,
            "incarnation": 1,
            "move_key": 103,
            "action": 5,
            "op_seq": 13,
            "credit_delta": 0,
            "grant_generation": 1,
            "instance_mask": 1,
          }
        ],
      )
    )
    return window, rows

  rows.extend(
    [
      _synthetic_n1_row(
        5,
        owner=owner,
        phase_generation=1,
        transport=[{**mv_base, "stage": "local_req"}],
        compute=[
          {
            "stage": "bf16_pe_accept",
            "ctx_slot": 0,
            "ctx_generation": 1,
            "op_seq": 20,
            "pe_block": 0,
            "strip": 0,
            "mt_index": 0,
            "logical_chain": 0,
            "valid_lanes": 16,
          }
        ],
      ),
      # C0 W6 store while C1 still open -> AM0 becomes reusable!
      _synthetic_n1_row(
        6,
        owner=owner,
        phase_generation=1,
        transport=[{**mv_base, "stage": "frame_write"}],
        terminal=[
          {
            "owner": owner,
            "logical_slot": 1,
            "incarnation": 1,
            "token_kind": "w6_store",
            "terminal_state": "done",
          }
        ],
      ),
      # C2 opens on AM0 while C1 is still open on AM1 (AM0 -> AM1 -> AM0)!
      _synthetic_n1_row(
        7,
        owner=owner,
        phase_generation=1,
        transport=[
          {**mv_base, "stage": "local_rsp"},
          {
            "stage": "chain_open",
            "owner": owner,
            "frame_generation": 1,
            "logical_slot": 3,
            "incarnation": 1,
            "move_key": 103,
            "action": 5,
            "op_seq": 13,
            "credit_delta": 0,
            "grant_generation": 1,
            "instance_mask": 1,
          },
        ],
      ),
      _synthetic_n1_row(
        8,
        owner=owner,
        phase_generation=1,
        transport=[{**mv_base, "stage": "remote_ack"}],
        compute=[
          {
            "stage": "bf16_pe_accept",
            "ctx_slot": 0,
            "ctx_generation": 1,
            "op_seq": 21,
            "pe_block": 0,
            "strip": 0,
            "mt_index": 0,
            "logical_chain": 1,
            "valid_lanes": 16,
          }
        ],
      ),
      _synthetic_n1_row(
        9,
        owner=owner,
        phase_generation=1,
        transport=[{**mv_base, "stage": "move_terminal", "credit_delta": -1}],
        phase_signal={"owner": owner, "index": 0},
        terminal=[
          {
            "owner": owner,
            "logical_slot": 0,
            "incarnation": 1,
            "token_kind": "w6_store",
            "terminal_state": "done",
          },
          {
            "owner": owner,
            "logical_slot": 2,
            "incarnation": 1,
            "token_kind": "w6_store",
            "terminal_state": "done",
          },
          {
            "owner": owner,
            "logical_slot": 3,
            "incarnation": 1,
            "token_kind": "w6_store",
            "terminal_state": "done",
          },
        ],
      ),
      _synthetic_n1_row(
        10,
        owner=owner,
        phase_generation=1,
        transport=[
          {
            "stage": "phase_release",
            "owner": owner,
            "move_key": 103,
            "credit_delta": 0,
            "grant_generation": 1,
            "settled": 1,
          }
        ],
        terminal=[
          {
            "owner": owner,
            "logical_slot": 9,
            "incarnation": 1,
            "token_kind": "w6_store",
            "terminal_state": "done",
          }
        ],
        phase_signal={"owner": owner, "index": 1},
      ),
    ]
  )
  return window, rows


def test_v4_13_host_cu_n1_check_dual_bank_flag() -> None:
  window, rows = _synthetic_dual_bank_n1_trace(open_third_simultaneously=False)
  admissions = window["admissions"]
  # Default (allow_dual_bank=False) MUST still reject dual-bank opens to preserve legacy N=1 contract.
  with pytest.raises(CaptureError, match="chain opened without the exclusive phase"):
    cu_n1_check.check_n1(rows, admissions, work={0: 32}, outcome="done")
  # Explicit allow_dual_bank=True accepts dual-bank + AM0->AM1->AM0 reopen cleanly.
  rep = cu_n1_check.check_n1(rows, admissions, work={0: 32}, outcome="done", allow_dual_bank=True)
  assert rep["pairs"] == {0: 32}
  assert rep["counts"]["m_valid_lanes"] == 32
  # Opening a 3rd simultaneous chain while 2 are open MUST be rejected even with allow_dual_bank=True.
  win3, rows3 = _synthetic_dual_bank_n1_trace(open_third_simultaneously=True)
  with pytest.raises(CaptureError, match="exceeds dual-bank capacity"):
    cu_n1_check.check_n1(rows3, win3["admissions"], work={0: 0}, outcome="done", allow_dual_bank=True)


def test_v4_13_host_c11_exec_check_n1_dual_bank_and_overlap_refusal(
  c11_v4_exec_lib: ctypes.CDLL,
) -> None:
  doc = json.loads(V4_VECTORS_JSON.read_text(encoding="utf-8"))
  vec = next(v for v in doc["positive_vectors"] if v["id"] == "n1_dual_am_no_selector")
  raw = base64.b64decode(vec["table_a_b64"])
  text_bytes = int(vec["text_bytes"])

  # 1. Known positive N=1 dual-AM no-selector vector MUST pass C11 exec check on instances=1.
  rc, reason = _c11_exec_check(c11_v4_exec_lib, raw, text_bytes, 1)
  assert (rc, reason) == (0, 0), f"n1_dual_am_no_selector rejected: rc={rc} reason={reason}"

  # 2. Mutate chain 1's MAC op PC window to overlap chain 0's MAC op PC window -> MUST refuse with 26!
  hdr = HEADER_STRUCT.unpack_from(raw, 0)
  nb, na, no, _nv, _nc = hdr[4], hdr[5], hdr[6], hdr[7], hdr[8]
  ops_off = (13 + 3 * nb + 14 * na) * 8
  mut = bytearray(raw)
  mac_indices = [
    i for i in range(no) if OPERATION_STRUCT.unpack_from(raw, ops_off + i * 64)[2] == 1
  ]
  assert len(mac_indices) >= 2
  op0 = list(OPERATION_STRUCT.unpack_from(raw, ops_off + mac_indices[0] * 64))
  op1 = list(OPERATION_STRUCT.unpack_from(raw, ops_off + mac_indices[1] * 64))
  assert op0[0] != op1[0]
  op1[4] = op0[4]
  op1[5] = op0[5]
  OPERATION_STRUCT.pack_into(mut, ops_off + mac_indices[1] * 64, *op1)
  rc_ov, reason_ov = _c11_exec_check(c11_v4_exec_lib, bytes(mut), text_bytes, 1)
  assert rc_ov != 0 and reason_ov == _CN_V4_REJ_OVERLAPPING_N1_PARENT_PC_WINDOWS, (
    f"expected overlap reject 26, got rc={rc_ov} reason={reason_ov}"
  )


# ---------------------------------------------------------------------------
# 2. Custom N=1 Dual-Bank Kernels (ZERO CU_SELECT instructions!)
# ---------------------------------------------------------------------------


def _n1_dual_md_vrf_mlir(name: str) -> str:
  return _bf16_ab_y_mlir(name, a_rows=64, y_rows=32, l1_bytes=8192, l2_bytes=16384)


def _n1_dual_md_vrf_asm(name: str) -> str:
  return f"""/* V4-13 N=1 dual-AM concurrent M(C1, bank1) ∩ D(C0, bank0) WITHOUT SELECT (VRF).
 * Frame layout:
 *   A0@0,    A1@1024  (view 0: 2048B)
 *   B0@2048, B1@3072  (view 1: 2048B)
 *   Y0@4096, Y1@4608  (view 2: 1024B)
 * Contains one sentinel nop right after phase open for live negative-control word patching. */
#include "cu_fuse.inc"
#include "cu_multi.inc"

.section .text._start,"ax",@progbits
.option norvc
.globl {name}
.globl _start
_start:
{name}:
  CU_SUBMIT 0
  CN_WAIT 0
  CU_SUBMIT 1
  CN_WAIT 1
  CU_SUBMIT 2
  CN_WAIT 2
  CU_SUBMIT 3
  CN_WAIT 3
  CU_SUBMIT 4
  CN_WAIT 4

  /* Open both C0 (bank 0) and C1 (bank 1) on logical_slot 0 with ZERO SELECTs. */
  CU_SUBMIT 5
  CU_SUBMIT 6
  CU_ACC_MODE
  nop
__cn_op_begin_0:
  VTZERO 0
__cn_op_end_0:
__cn_op_begin_3:
  VTZERO 0
__cn_op_end_3:

  /* Run all 16 TK2 pairs of C0 on AM0 (VRF source). */
  mv s0,a0
  li s1,2048
  add s1,a0,s1
  li t3,16
.Lc0_loop:
  CN_VSET_E16_M2 16
  vle16.v v8,(s0)
  addi s0,s0,32
  vle16.v v12,(s0)
  addi s0,s0,32
  vle16.v v16,(s1)
  addi s1,s1,32
  vle16.v v20,(s1)
  addi s1,s1,32
  CU_TK2_MODE 16
__cn_op_begin_1:
  VTFMM_ALT 0,8,16
__cn_op_end_1:
  addi t3,t3,-1
  bne t3,x0,.Lc0_loop

  /* Concurrent M(C1, bank1) ∩ D(C0, bank0) loop (16 iterations):
   * Load C1 A1/B1 into v8..v23 FIRST, then issue C0 AM0 drain into v4..v7 and
   * IMMEDIATELY launch C1 AM1 MAC on v8..v23 while C0 drain is streaming out of AM0! */
  li s0,1024
  add s0,a0,s0
  li s1,3072
  add s1,a0,s1
  li t1,4096
  add t1,a0,t1
  li t0,0
  li t3,16
.Lmd_loop:
  CN_VSET_E16_M2 16
  vle16.v v8,(s0)
  addi s0,s0,32
  vle16.v v12,(s0)
  addi s0,s0,32
  vle16.v v16,(s1)
  addi s1,s1,32
  vle16.v v20,(s1)
  addi s1,s1,32
  CU_ACC_MODE
__cn_op_begin_2:
  VTMV_V_T 4,RX_T0
__cn_op_end_2:
  CU_TK2_MODE 16
__cn_op_begin_4:
  VTFMM_ALT 0,8,16
__cn_op_end_4:
  CN_VSET_E16_M2 16
  vfncvtbf16.f.f.w v24,v4
  vse16.v v24,(t1)
  addi t1,t1,32
  addi t0,t0,1
  addi t3,t3,-1
  bne t3,x0,.Lmd_loop

  CN_SIGNAL_PHASE 0
  csrrwi x0,CN_CSR_NEXUS_CU_CHAIN_END,0
  CN_WAIT 5

  /* Drain C1 (AM1 -> Y1). */
  li t1,4608
  add t1,a0,t1
  li t0,0
  li t3,16
.Lc1_dr:
  CU_ACC_MODE
__cn_op_begin_5:
  VTMV_V_T 4,RX_T0
__cn_op_end_5:
  CN_VSET_E16_M2 16
  vfncvtbf16.f.f.w v24,v4
  vse16.v v24,(t1)
  addi t1,t1,32
  addi t0,t0,1
  addi t3,t3,-1
  bne t3,x0,.Lc1_dr

  csrrwi x0,CN_CSR_NEXUS_CU_CHAIN_END,1
  CN_WAIT 6
  CU_FINISH 7
"""


def _n1_dual_md_vrf_binding(name: str) -> dict[str, Any]:
  return {
    "schema": "cn_binding/v1",
    "kernel": name,
    "layout": ["A", "B"],
    "numeric_profile_id": "w3_bf16_fp32_rod_v1",
    "target": "cu_c2_n1",
    "patch_mask": [],
    "manifest_kernel": {
      "entry_class": "cu_frame",
      "kernel_id": f"K-V4-13-{name.upper()}",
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
          "handle": "y", "external": "Y", "actual_view": "l1:2", "shape": [32, 16],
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
            "l2_offset": 0, "frame_offset": 2048, "byte_length": 1024, "event": 1,
          },
          {
            "kind": "move", "carrier": "static_index", "binding": 0, "direction": "l2_to_frame",
            "l2_offset": 1024, "frame_offset": 1024, "byte_length": 1024, "event": 2,
          },
          {
            "kind": "move", "carrier": "static_index", "binding": 1, "direction": "l2_to_frame",
            "l2_offset": 1024, "frame_offset": 3072, "byte_length": 1024, "event": 3,
          },
          {"kind": "phase", "instances": 1, "event": 4},
          {"kind": "chain", "logical_slot": 0, "bank": 0, "event": 5},
          {"kind": "chain", "logical_slot": 0, "bank": 1, "event": 6},
          {
            "kind": "move", "carrier": "static_index", "binding": 2, "direction": "frame_to_l2",
            "l2_offset": 0, "frame_offset": 4096, "byte_length": 1024, "event": 7,
          },
        ],
        "events": [
          {"after": []},
          {"after": []},
          {"after": []},
          {"after": []},
          {"after": [0, 1, 2, 3]},
          {"after": [4]},
          {"after": [4]},
          {"after": [5, 6]},
        ],
        "operations": [
          {"chain": 0, "step": "seed", "mode": "FP32-MAC"},
          {"chain": 0, "step": "mac", "mode": "BF16-MAC-TK2"},
          {"chain": 0, "step": "drain", "mode": "FP32-MAC"},
          {"chain": 1, "step": "seed", "mode": "FP32-MAC"},
          {"chain": 1, "step": "mac", "mode": "BF16-MAC-TK2"},
          {"chain": 1, "step": "drain", "mode": "FP32-MAC"},
        ],
        "views": [
          {"offset": 0, "byte_length": 2048, "readable": True, "writable": True},
          {"offset": 2048, "byte_length": 2048, "readable": True, "writable": True},
          {"offset": 4096, "byte_length": 1024, "readable": True, "writable": True},
        ],
        "chains": [
          {
            "phase": 0, "source": "vrf", "family": "reference", "m": 16, "n": 16, "k": 32,
            "m_mask": 0xFFFF, "n_mask": 0xFFFF,
          },
          {
            "phase": 0, "source": "vrf", "family": "reference", "m": 16, "n": 16, "k": 32,
            "m_mask": 0xFFFF, "n_mask": 0xFFFF,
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
          {"op": "chain_acc", "chain": 0, "occurrence": 0},
          {"op": "narrow_rne", "in": [4]},
          {"op": "chain_acc", "chain": 1, "occurrence": 0},
          {"op": "narrow_rne", "in": [6]},
          {"op": "concat", "axis": 0, "in": [5, 7]},
        ],
        "chain_inputs": [
          {"a_src": "external", "a": 0, "b_src": "external", "b": 1},
          {"a_src": "external", "a": 2, "b_src": "external", "b": 3},
        ],
        "outputs": [
          {
            "binding": 2, "l2_offset": 0, "byte_length": 1024, "value_id": 8,
            "dtype": "bf16", "shape": [32, 16], "layout": "contiguous_row_major",
          }
        ],
        "last_use": {"mode": "whole_task"},
      },
    },
  }


def _dual_md_oracle(a_bytes: bytes, b_bytes: bytes) -> CuExpected:
  y0, vf0, rf0 = _matmul_bf16_ref(a_bytes[:1024], b_bytes[:1024], k=32)
  y1, vf1, rf1 = _matmul_bf16_ref(a_bytes[1024:2048], b_bytes[1024:2048], k=32)
  assert y0 != y1
  return CuExpected(outputs={"Y": y0 + y1}, vme_flags=vf0 | vf1, rvv_flags=rf0 | rf1)


def _n1_bank1_only_mlir(name: str) -> str:
  return _bf16_ab_y_mlir(name, a_rows=32, y_rows=16, l1_bytes=4096, l2_bytes=8192)


def _n1_bank1_only_asm(name: str) -> str:
  return f"""/* V4-13 N=1 single-chain bank-1-only kernel (ZERO SELECT, ZERO bank-0 use). */
#include "cu_fuse.inc"
#include "cu_multi.inc"

.section .text._start,"ax",@progbits
.option norvc
.globl {name}
.globl _start
_start:
{name}:
  CU_SUBMIT 0
  CN_WAIT 0
  CU_SUBMIT 1
  CN_WAIT 1
  CU_SUBMIT 2
  CN_WAIT 2
  CU_SUBMIT 3
  CU_ACC_MODE
__cn_op_begin_0:
  VTZERO 0
__cn_op_end_0:
  mv s0,a0
  li s1,1024
  add s1,a0,s1
  li t3,16
.Lk:
  CN_VSET_E16_M2 16
  vle16.v v8,(s0)
  addi s0,s0,32
  vle16.v v12,(s0)
  addi s0,s0,32
  vle16.v v16,(s1)
  addi s1,s1,32
  vle16.v v20,(s1)
  addi s1,s1,32
  CU_TK2_MODE 16
__cn_op_begin_1:
  VTFMM_ALT 0,8,16
__cn_op_end_1:
  addi t3,t3,-1
  bne t3,x0,.Lk
  CN_SIGNAL_PHASE 0
  li t1,2048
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
  CU_FINISH 4
"""


def _n1_bank1_only_binding(name: str) -> dict[str, Any]:
  return {
    "schema": "cn_binding/v1",
    "kernel": name,
    "layout": ["A", "B"],
    "numeric_profile_id": "w3_bf16_fp32_rod_v1",
    "target": "cu_c2_n1",
    "patch_mask": [],
    "manifest_kernel": {
      "entry_class": "cu_frame",
      "kernel_id": f"K-V4-13-{name.upper()}",
      "kernel_version": 1,
      "source_node": f"{name}_0",
      "ins": [
        {
          "handle": "a", "external": "A", "actual_view": "l1:0", "shape": [32, 16],
          "dtype": "bf16", "layout": "contiguous", "permission": "r", "alias": None,
        },
        {
          "handle": "b", "external": "B", "actual_view": "l1:1", "shape": [32, 16],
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
            "l2_offset": 0, "frame_offset": 0, "byte_length": 1024, "event": 0,
          },
          {
            "kind": "move", "carrier": "static_index", "binding": 1, "direction": "l2_to_frame",
            "l2_offset": 0, "frame_offset": 1024, "byte_length": 1024, "event": 1,
          },
          {"kind": "phase", "instances": 1, "event": 2},
          {"kind": "chain", "logical_slot": 0, "bank": 1, "event": 3},
          {
            "kind": "move", "carrier": "static_index", "binding": 2, "direction": "frame_to_l2",
            "l2_offset": 0, "frame_offset": 2048, "byte_length": 512, "event": 4,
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
          {"offset": 0, "byte_length": 1024, "readable": True, "writable": True},
          {"offset": 1024, "byte_length": 1024, "readable": True, "writable": True},
          {"offset": 2048, "byte_length": 512, "readable": True, "writable": True},
        ],
        "chains": [
          {
            "phase": 0, "source": "vrf", "family": "reference", "m": 16, "n": 16, "k": 32,
            "m_mask": 0xFFFF, "n_mask": 0xFFFF,
          }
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


def _n1_rot3_preload_mlir(name: str) -> str:
  return _bf16_ab_y_mlir(name, a_rows=96, y_rows=48, l1_bytes=12288, l2_bytes=16384)


def _n1_rot3_preload_asm(name: str, *, shared_a: bool = False) -> str:
  c1_a_off = 0 if shared_a else 1024
  in_a1 = "" if shared_a else "  CU_SUBMIT 4\n  CN_WAIT 4\n"
  return f"""/* V4-13 N=1 3-block rotating AM0->AM1->AM0 PRELOAD kernel WITHOUT SELECT!
 * Frame layout:
 *   A0@0,    A1@1024, A2@2048  (view 0: 3072B)
 *   B0@3072, B1@4096, B2@5120  (view 1: 3072B)
 *   Y0@6144, Y1@6656, Y2@7168  (view 2: 1536B)
 * Overlaps D(C0, AM0) + M(C1, AM1, group fg1) + early L(C2, freed group fg0) on SAME DUT edge! */
#include "cu_fuse.inc"
#include "cu_multi.inc"

.section .text._start,"ax",@progbits
.option norvc
.globl {name}
.globl _start
_start:
{name}:
  /* Single inbound MOVE credit per Context on N=1: submit + wait each input cleanly. */
  CU_SUBMIT 0
  CN_WAIT 0
  CU_SUBMIT 1
  CN_WAIT 1
{in_a1}  CU_SUBMIT 5
  CN_WAIT 5
  CU_SUBMIT 7
  CN_WAIT 7
  CU_SUBMIT 8
  CN_WAIT 8
  CU_SUBMIT 2
  CN_WAIT 2

  /* Open C0 (bank 0) and C1 (bank 1) only; C2 is NOT opened yet! */
  CU_SUBMIT 3
  CU_SUBMIT 6
  CU_ACC_MODE
__cn_op_begin_0:
  VTZERO 0
__cn_op_end_0:
__cn_op_begin_3:
  VTZERO 0
__cn_op_end_3:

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
__cn_op_begin_1:
  VTFMM_ALT 0,8,16
__cn_op_end_1:
  addi t3,t3,-1
  bne t3,x0,.Lc0_loop

  /* 3-way pipeline loop (16 iterations): D(C0, AM0) + M(C1, AM1) + early L(C2, freed fg0). */
  li s0,{c1_a_off}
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

  CU_ACC_MODE
__cn_op_begin_2:
  VTMV_V_T 8,RX_T0
__cn_op_end_2:
  CN_VSET_E16_M2 16
  CU_TK2_MODE 16
__cn_load_a_begin_2:
  vle16.v v0,(s2)
  addi s2,s2,32
  vle16.v v4,(s2)
__cn_load_a_end_2:
  addi s2,s2,32
__cn_op_begin_4:
  VTFMM_ALT 0,8,16
__cn_op_end_4:
__cn_load_b_begin_2:
  vle16.v v24,(s3)
  addi s3,s3,32
  vle16.v v28,(s3)
__cn_load_b_end_2:
  addi s3,s3,32

  CN_VSET_E16_M2 16
  vfncvtbf16.f.f.w v16,v8
  vse16.v v16,(t1)
  addi t1,t1,32
  addi t0,t0,1
  addi t3,t3,-1
  bne t3,x0,.Lpipe_loop

  CN_SIGNAL_PHASE 0

  /* Close C0 and WAIT W6 publication before reopening AM0 for C2. */
  csrrwi x0,CN_CSR_NEXUS_CU_CHAIN_END,0
  CN_WAIT 3

  /* Reopen AM0 for C2; all 16 pairs of C2 are already preloaded in group fg0. */
  CU_SUBMIT 9
  CU_ACC_MODE
__cn_op_begin_6:
  VTZERO 0
__cn_op_end_6:

  li t1,6656
  add t1,a0,t1
  li t0,0
  li t3,16
.Lc2_and_c1dr:
  CU_TK2_MODE 16
__cn_op_begin_7:
  VTFMM_ALT 0,0,24
__cn_op_end_7:
  CU_ACC_MODE
__cn_op_begin_5:
  VTMV_V_T 8,RX_T0
__cn_op_end_5:
  CN_VSET_E16_M2 16
  vfncvtbf16.f.f.w v16,v8
  vse16.v v16,(t1)
  addi t1,t1,32
  addi t0,t0,1
  addi t3,t3,-1
  bne t3,x0,.Lc2_and_c1dr

  csrrwi x0,CN_CSR_NEXUS_CU_CHAIN_END,1
  CN_WAIT 6

  li t1,7168
  add t1,a0,t1
  li t0,0
  li t3,16
.Lc2_dr:
  CU_ACC_MODE
__cn_op_begin_8:
  VTMV_V_T 8,RX_T0
__cn_op_end_8:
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


def _n1_rot3_preload_binding(
  name: str, *, first_groups: tuple[int, int, int], shared_a: bool = False
) -> dict[str, Any]:
  fg0, fg1, fg2 = first_groups
  if shared_a:
    # C0 & C1 share A0 (move 0, source lock 0 -> 64 expected reads across C0 + C1!).
    # Keep action/event indices identical by using a harmless 2-byte unused move? No — drop action 4
    # cleanly or reindex? Reindex is super clean when shared_a=False vs True — OR keep identical
    # action indices by having action 4 load A1 unused? Wait: v7 checks dead moves! So reindex cleanly.
    raise ValueError("use _n1_rot3_shared_a_binding for shared_a=True")
  return {
    "schema": "cn_binding/v1",
    "kernel": name,
    "layout": ["A", "B"],
    "numeric_profile_id": "w3_bf16_fp32_rod_v1",
    "target": "cu_c2_n1",
    "patch_mask": [],
    "manifest_kernel": {
      "entry_class": "cu_frame",
      "kernel_id": f"K-V4-13-{name.upper()}",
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


def _n1_rot3_shared_a_mlir(name: str) -> str:
  # A has 64 rows (A0@0 shared by C0 & C1, A2@1024 for C2), B has 96 rows (B0,B1,B2).
  return f"""builtin.module {{
  tile.program @{name}(%task : !nest.task,
      %aa : !nest.l2_buffer<64x16xbf16>,
      %bb : !nest.l2_buffer<96x16xbf16>,
      %yy : !nest.l2_buffer<48x16xbf16>)
      resource_contract = #tile.resources<allowed_profiles = [0],
        tile_l1_spm_bytes_per_context = 12288> {{
    %av = tile.subview %aa offsets = [0, 0] sizes = [64, 16] strides = [1, 1]
      : !nest.l2_view<64x16xbf16>
    %bv = tile.subview %bb offsets = [0, 0] sizes = [96, 16] strides = [1, 1]
      : !nest.l2_view<96x16xbf16>
    %yv = tile.subview %yy offsets = [0, 0] sizes = [48, 16] strides = [1, 1]
      : !nest.l2_view<48x16xbf16>
    %a = tile.alloc shape = [64, 16] dtype = "bf16" alignment = 32 : !tile.l1_buffer<64x16xbf16>
    %b = tile.alloc shape = [96, 16] dtype = "bf16" alignment = 32 : !tile.l1_buffer<96x16xbf16>
    %y = tile.alloc shape = [48, 16] dtype = "bf16" alignment = 32 : !tile.l1_buffer<48x16xbf16>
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
      %B : !nest.global_memref<96x16xbf16>,
      %Y : !nest.global_memref<48x16xbf16>) placement = 1
      resource_contract = #nest.context_resources<l2_mode = 0, allowed_profiles = [0],
        logical_tasks = 1, l2_spm_bytes = 16384, requested_contexts_per_tile = 1> {{
    %ga = nest.subview %A offsets = [0, 0] sizes = [64, 16] strides = [1, 1]
      : !nest.global_view<64x16xbf16>
    %gb = nest.subview %B offsets = [0, 0] sizes = [96, 16] strides = [1, 1]
      : !nest.global_view<96x16xbf16>
    %gy = nest.subview %Y offsets = [0, 0] sizes = [48, 16] strides = [1, 1]
      : !nest.global_view<48x16xbf16>
    %a = nest.alloc slot = "a" role = "in" shape = [64, 16] dtype = "bf16"
      alignment = 256 : !nest.l2_buffer<64x16xbf16>
    %b = nest.alloc slot = "b" role = "in" shape = [96, 16] dtype = "bf16"
      alignment = 256 : !nest.l2_buffer<96x16xbf16>
    %y = nest.alloc slot = "y" role = "out" shape = [48, 16] dtype = "bf16"
      alignment = 256 : !nest.l2_buffer<48x16xbf16>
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


def _n1_rot3_shared_a_asm(name: str) -> str:
  # Frame layout (1024B stripe-rounded):
  #   A0@0 (shared C0+C1), A2@1024 (view 0: 2048B)
  #   B0@2048, B1@3072, B2@4096    (view 1: 3072B)
  #   Y0@5120, Y1@5632, Y2@6144    (view 2: 1536B)
  # Actions: 0=A0, 1=B0, 2=phase0, 3=C0(b0), 4=B1, 5=C1(b1), 6=A2, 7=B2, 8=C2(b0), 9=Y
  return f"""/* V4-13 N=1 3-block rotating AM0->AM1->AM0 PRELOAD with shared A across C0 & C1. */
#include "cu_fuse.inc"
#include "cu_multi.inc"

.section .text._start,"ax",@progbits
.option norvc
.globl {name}
.globl _start
_start:
{name}:
  CU_SUBMIT 0
  CN_WAIT 0
  CU_SUBMIT 1
  CN_WAIT 1
  CU_SUBMIT 4
  CN_WAIT 4
  CU_SUBMIT 6
  CN_WAIT 6
  CU_SUBMIT 7
  CN_WAIT 7
  CU_SUBMIT 2
  CN_WAIT 2

  CU_SUBMIT 3
  CU_SUBMIT 5
  CU_ACC_MODE
__cn_op_begin_0:
  VTZERO 0
__cn_op_end_0:
__cn_op_begin_3:
  VTZERO 0
__cn_op_end_3:

  mv s0,a0
  li s1,2048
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
__cn_op_begin_1:
  VTFMM_ALT 0,8,16
__cn_op_end_1:
  addi t3,t3,-1
  bne t3,x0,.Lc0_loop

  /* C1 re-reads SHARED A0@0 via its own load_a_1 window -> same source lock 0, 2nd reader! */
  mv s0,a0
  li s1,3072
  add s1,a0,s1
  li s2,1024
  add s2,a0,s2
  li s3,4096
  add s3,a0,s3
  li t1,5120
  add t1,a0,t1
  li t0,0
  li t3,16
.Lpipe_loop:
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

  CU_ACC_MODE
__cn_op_begin_2:
  VTMV_V_T 8,RX_T0
__cn_op_end_2:
  CN_VSET_E16_M2 16
  CU_TK2_MODE 16
__cn_load_a_begin_2:
  vle16.v v0,(s2)
  addi s2,s2,32
  vle16.v v4,(s2)
__cn_load_a_end_2:
  addi s2,s2,32
__cn_op_begin_4:
  VTFMM_ALT 0,8,16
__cn_op_end_4:
__cn_load_b_begin_2:
  vle16.v v24,(s3)
  addi s3,s3,32
  vle16.v v28,(s3)
__cn_load_b_end_2:
  addi s3,s3,32

  CN_VSET_E16_M2 16
  vfncvtbf16.f.f.w v16,v8
  vse16.v v16,(t1)
  addi t1,t1,32
  addi t0,t0,1
  addi t3,t3,-1
  bne t3,x0,.Lpipe_loop

  CN_SIGNAL_PHASE 0
  csrrwi x0,CN_CSR_NEXUS_CU_CHAIN_END,0
  CN_WAIT 3

  CU_SUBMIT 8
  CU_ACC_MODE
__cn_op_begin_6:
  VTZERO 0
__cn_op_end_6:

  li t1,5632
  add t1,a0,t1
  li t0,0
  li t3,16
.Lc2_and_c1dr:
  CU_TK2_MODE 16
__cn_op_begin_7:
  VTFMM_ALT 0,0,24
__cn_op_end_7:
  CU_ACC_MODE
__cn_op_begin_5:
  VTMV_V_T 8,RX_T0
__cn_op_end_5:
  CN_VSET_E16_M2 16
  vfncvtbf16.f.f.w v16,v8
  vse16.v v16,(t1)
  addi t1,t1,32
  addi t0,t0,1
  addi t3,t3,-1
  bne t3,x0,.Lc2_and_c1dr

  csrrwi x0,CN_CSR_NEXUS_CU_CHAIN_END,1
  CN_WAIT 5

  li t1,6144
  add t1,a0,t1
  li t0,0
  li t3,16
.Lc2_dr:
  CU_ACC_MODE
__cn_op_begin_8:
  VTMV_V_T 8,RX_T0
__cn_op_end_8:
  CN_VSET_E16_M2 16
  vfncvtbf16.f.f.w v16,v8
  vse16.v v16,(t1)
  addi t1,t1,32
  addi t0,t0,1
  addi t3,t3,-1
  bne t3,x0,.Lc2_dr

  csrrwi x0,CN_CSR_NEXUS_CU_CHAIN_END,2
  CN_WAIT 8
  CU_FINISH 9
"""


def _n1_rot3_shared_a_binding(name: str) -> dict[str, Any]:
  return {
    "schema": "cn_binding/v1",
    "kernel": name,
    "layout": ["A", "B"],
    "numeric_profile_id": "w3_bf16_fp32_rod_v1",
    "target": "cu_c2_n1",
    "patch_mask": [],
    "manifest_kernel": {
      "entry_class": "cu_frame",
      "kernel_id": f"K-V4-13-{name.upper()}",
      "kernel_version": 1,
      "source_node": f"{name}_0",
      "ins": [
        {
          "handle": "a", "external": "A", "actual_view": "l1:0", "shape": [64, 16],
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
            "l2_offset": 0, "frame_offset": 2048, "byte_length": 1024, "event": 1,
          },
          {"kind": "phase", "instances": 1, "event": 2},
          {"kind": "chain", "logical_slot": 0, "bank": 0, "event": 3},
          {
            "kind": "move", "carrier": "static_index", "binding": 1, "direction": "l2_to_frame",
            "l2_offset": 1024, "frame_offset": 3072, "byte_length": 1024, "event": 4,
          },
          {"kind": "chain", "logical_slot": 0, "bank": 1, "event": 5},
          {
            "kind": "move", "carrier": "static_index", "binding": 0, "direction": "l2_to_frame",
            "l2_offset": 1024, "frame_offset": 1024, "byte_length": 1024, "event": 6,
          },
          {
            "kind": "move", "carrier": "static_index", "binding": 1, "direction": "l2_to_frame",
            "l2_offset": 2048, "frame_offset": 4096, "byte_length": 1024, "event": 7,
          },
          {"kind": "chain", "logical_slot": 0, "bank": 0, "event": 8},
          {
            "kind": "move", "carrier": "static_index", "binding": 2, "direction": "frame_to_l2",
            "l2_offset": 0, "frame_offset": 5120, "byte_length": 1536, "event": 9,
          },
        ],
        "events": [
          {"after": []},
          {"after": []},
          {"after": [0, 1, 4, 6, 7]},
          {"after": [2]},
          {"after": []},
          {"after": [2]},
          {"after": []},
          {"after": []},
          {"after": [2, 3]},
          {"after": [3, 5, 8]},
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
          {"offset": 0, "byte_length": 2048, "readable": True, "writable": True},
          {"offset": 2048, "byte_length": 3072, "readable": True, "writable": True},
          {"offset": 5120, "byte_length": 1536, "readable": True, "writable": True},
        ],
        "chains": [
          {
            "phase": 0, "source": "preload", "family": "reference", "m": 16, "n": 16, "k": 32,
            "m_mask": 0xFFFF, "n_mask": 0xFFFF, "slice_k": 32, "first_group": 0,
            "a_view": 0, "b_view": 1, "a_offset": 0, "b_offset": 0, "a_stride": 32, "b_stride": 32,
            "a_ref": 0, "b_ref": 1,
          },
          {
            "phase": 0, "source": "preload", "family": "reference", "m": 16, "n": 16, "k": 32,
            "m_mask": 0xFFFF, "n_mask": 0xFFFF, "slice_k": 32, "first_group": 1,
            "a_view": 0, "b_view": 1, "a_offset": 0, "b_offset": 1024,
            "a_stride": 32, "b_stride": 32, "a_ref": 0, "b_ref": 4,
          },
          {
            "phase": 0, "source": "preload", "family": "reference", "m": 16, "n": 16, "k": 32,
            "m_mask": 0xFFFF, "n_mask": 0xFFFF, "slice_k": 32, "first_group": 0,
            "a_view": 0, "b_view": 1, "a_offset": 1024, "b_offset": 2048,
            "a_stride": 32, "b_stride": 32, "a_ref": 6, "b_ref": 7,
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
            "op": "binding_in", "binding": 1, "offset": 1024, "byte_length": 1024,
            "dtype": "bf16", "shape": [32, 16], "layout": "k_major",
          },
          {
            "op": "binding_in", "binding": 0, "offset": 1024, "byte_length": 1024,
            "dtype": "bf16", "shape": [32, 16], "layout": "k_major",
          },
          {
            "op": "binding_in", "binding": 1, "offset": 2048, "byte_length": 1024,
            "dtype": "bf16", "shape": [32, 16], "layout": "k_major",
          },
          {"op": "chain_acc", "chain": 0, "occurrence": 0},
          {"op": "narrow_rne", "in": [5]},
          {"op": "chain_acc", "chain": 1, "occurrence": 0},
          {"op": "narrow_rne", "in": [7]},
          {"op": "chain_acc", "chain": 2, "occurrence": 0},
          {"op": "narrow_rne", "in": [9]},
          {"op": "concat", "axis": 0, "in": [6, 8, 10]},
        ],
        "chain_inputs": [
          {"a_src": "external", "a": 0, "b_src": "external", "b": 1},
          {"a_src": "external", "a": 0, "b_src": "external", "b": 2},
          {"a_src": "external", "a": 3, "b_src": "external", "b": 4},
        ],
        "outputs": [
          {
            "binding": 2, "l2_offset": 0, "byte_length": 1536, "value_id": 11,
            "dtype": "bf16", "shape": [48, 16], "layout": "contiguous_row_major",
          }
        ],
        "last_use": {"mode": "whole_task"},
      },
    },
  }


def _count_uce_vme_drains(uce_path: Path) -> int:
  cnt = 0
  for ln in uce_path.read_text(encoding="utf-8").splitlines()[1:]:
    row = json.loads(ln)
    if row.get("stage") == "return" and row.get("return_source") == "vme_drain":
      cnt += 1
  return cnt


def _find_word_offsets(text: bytes, target_word: int) -> list[int]:
  out: list[int] = []
  for off in range(0, len(text), 4):
    if struct.unpack_from("<I", text, off)[0] == target_word:
      out.append(off)
  return out


def _patch_hbm_word(store: ByteStore, base_iova: int, rel_off: int, new_word: int) -> None:
  store.seed_hbm(base_iova + rel_off, struct.pack("<I", new_word))


# ---------------------------------------------------------------------------
# 3. Live v4_n1 positive tests
# ---------------------------------------------------------------------------


@requires_v4_builds
def test_live_v4_13_n1_dual_am_md_without_select() -> None:
  """Concurrent M(C1, bank1) ∩ D(C0, bank0) on v4_n1 with ZERO SELECTs."""
  work = REPO_ROOT / "out/coral_nexus/V4-13/pytest_live/n1_dual_md_vrf"
  if work.exists():
    shutil.rmtree(work)
  work.mkdir(parents=True)
  name = "v4_13_dual_md"
  rel_dir, _cfg_p, _cfg_d = _build_custom_v4_release(
    work, name, _n1_dual_md_vrf_mlir(name), _n1_dual_md_vrf_asm(name), _n1_dual_md_vrf_binding(name), 1
  )
  a_data = _make_bf16_matrix(32, 16, seed=13) + _make_bf16_matrix(32, 16, seed=29)
  b_data = _make_bf16_matrix(32, 16, seed=17) + _make_bf16_matrix(32, 16, seed=31)
  expected = _dual_md_oracle(a_data, b_data)

  sc_path, cfg_path, lib, out_dir = _run_v4_scenario(
    work_dir=work,
    rel_dir=rel_dir,
    n=1,
    mode="ctx0",
    pins=[0],
    slots_by_context={0: "A"},
    inputs={"A": a_data, "B": b_data},
    epoch=(1 << 42) + 101,
    max_cycles=100000,
  )
  rep = cu_v4_regrade.regrade_v4_directory(
    sc_path,
    cfg_path,
    lib,
    out_dir,
    oracle=lambda _inp: {0: expected},
  )
  assert rep["verdict"] == "PASS"
  stall = rep["probe_bundle"]["streams"]["stall_and_am"]
  assert stall["observed_banks_by_owner_instance"]["ctx0_gen0_inst0"] == [0, 1]
  assert stall["same_edge_md_by_instance"]["0"] > 0, (
    f"expected concurrent M(C1,bank1) ∩ D(C0,bank0) on v4_n1, got {stall}"
  )
  vme_drains = _count_uce_vme_drains(out_dir / "passive/probe/uce_issue.jsonl")
  assert vme_drains >= 32, f"expected >=32 vme_drain returns in uce_issue, got {vme_drains}"

  # Independent cu_n1_check cross-check: allow_dual_bank=True PASSES, default False FAILS!
  normal, passive = out_dir / "normal", out_dir / "passive"
  win = read_pair_window(normal, passive)
  n1_rows = list(iter_pair_rows(passive, win, instances=1))
  n1_rep = cu_n1_check.check_n1(
    n1_rows, win["admissions"], work={0: 2 * 16 * 16 * 32}, outcome="done", allow_dual_bank=True
  )
  assert n1_rep["pairs"] == {0: 2 * 16 * 16 * 32}
  with pytest.raises(CaptureError, match="chain opened without the exclusive phase"):
    cu_n1_check.check_n1(
      n1_rows, win["admissions"], work={0: 2 * 16 * 16 * 32}, outcome="done", allow_dual_bank=False
    )


@requires_v4_builds
def test_live_v4_13_n1_dual_am_backpressure_md_hold_consume() -> None:
  """Hold C0's AM0 drain via hold_consume while C1 runs MACs on AM1 -> concurrent M∩D & bit-exact."""
  work = REPO_ROOT / "out/coral_nexus/V4-13/pytest_live/n1_dual_md_hold"
  if work.exists():
    shutil.rmtree(work)
  work.mkdir(parents=True)
  name = "v4_13_dual_md_hold"
  rel_dir, cfg_path, cfg = _build_custom_v4_release(
    work, name, _n1_dual_md_vrf_mlir(name), _n1_dual_md_vrf_asm(name), _n1_dual_md_vrf_binding(name), 1
  )
  a_data = _make_bf16_matrix(32, 16, seed=41) + _make_bf16_matrix(32, 16, seed=53)
  b_data = _make_bf16_matrix(32, 16, seed=47) + _make_bf16_matrix(32, 16, seed=59)
  expected = _dual_md_oracle(a_data, b_data)

  # 1. Baseline to discover C0's first VTMV_V_T drain op_seq.
  base_work = work / "base"
  base_work.mkdir(parents=True)
  _sc_p, _cfg_p, lib, base_out = _run_v4_scenario(
    work_dir=base_work,
    rel_dir=rel_dir,
    n=1,
    mode="ctx0",
    pins=[0],
    slots_by_context={0: "A"},
    inputs={"A": a_data, "B": b_data},
    epoch=(1 << 42) + 110,
    max_cycles=100000,
  )
  c0_drain_op_seq: int | None = None
  for ln in (base_out / "passive/probe/uce_issue.jsonl").read_text(encoding="utf-8").splitlines()[1:]:
    row = json.loads(ln)
    if row.get("stage") == "return" and row.get("return_source") == "vme_drain":
      c0_drain_op_seq = int(row["op_seq"])
      break
  assert c0_drain_op_seq is not None and c0_drain_op_seq > 0

  # 2. Run with hold_consume=64 on C0's first drain op_seq, capturing §6 probe streams.
  hold_cycles = 64
  _lib2, receipt_sha = _v4_lib_and_receipt(1)
  plan, _, _ = compile_cu_v4(
    {"A": rel_dir, "B": rel_dir}, {0: "A"}, (0,), cfg_path, cfg, epoch=(1 << 42) + 111
  )
  launch_inputs = (
    {"ctx0_A": a_data, "ctx0_B": b_data}
    if plan.bindings is not None and "ctx0_A" in plan.bindings
    else {"A": a_data, "B": b_data}
  )
  probe_dir = work / "held_probe"
  probe_dir.mkdir()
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
    cu_capture.open_v4_probe(
      port.abi,
      probe_dir,
      "00" * 31 + "13",
    )
    ex = port.abi._lib.bp_cu_exercise_v1
    ex.restype = ctypes.c_int
    ex.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32]
    assert int(ex(port.abi._sim, b"hold_consume", 0, c0_drain_op_seq, hold_cycles)) == 0
    group, _prepared, cycle = plan.launch(port, store, launch_inputs, 120000)
    window = drive_group(group, {0: port}, cycle, 120000)
    assert window.incomplete is None
    assert not _fault_records(group)
    assert not _residual_pending(group, {0: port})
    assert plan.bindings is not None
    y_key = "ctx0_Y" if "ctx0_Y" in plan.bindings else "Y"
    got_y = store.read_hbm(plan.bindings[y_key].base_iova, plan.bindings[y_key].size_bytes)
    assert got_y == expected.outputs["Y"]
  finally:
    port.close()

  # Verify C1 MAC fired on bank 1 on the exact same edges as C0 AM0 drain (and drain duration stretched).
  c0_d_edges: set[int] = set()
  c1_m_edges: set[int] = set()
  for ln in (probe_dir / "stall_and_am.jsonl").read_text(encoding="utf-8").splitlines()[1:]:
    row = json.loads(ln)
    if "edge" not in row:
      continue
    e = int(row["edge"])
    sdk = row.get("source_delivery_kind")
    if sdk == "am_drain" and row.get("bank") == 0:
      c0_d_edges.add(e)
    elif sdk == "vrf_mac" and row.get("bank") == 1 and int(row.get("effective_work", 0)) > 0:
      c1_m_edges.add(e)
  assert c0_d_edges & c1_m_edges, (
    f"expected concurrent M(C1,bank1) ∩ D(C0,bank0) under hold_consume, "
    f"d={len(c0_d_edges)} m={len(c1_m_edges)}"
  )


@requires_v4_builds
@pytest.mark.parametrize("mode", ["ctx0", "dual"])
def test_live_v4_13_n1_bank1_only_ctx0_and_dual(mode: str) -> None:
  """Single chain on bank 1 ONLY in ctx0 and dual contexts (R2-C1: no mutable n1_owner_q)."""
  work = REPO_ROOT / "out/coral_nexus/V4-13/pytest_live" / f"n1_bank1_only_{mode}"
  if work.exists():
    shutil.rmtree(work)
  work.mkdir(parents=True)
  name = f"v4_13_bank1_{mode}"
  rel_dir, _cfg_p, _cfg_d = _build_custom_v4_release(
    work, name, _n1_bank1_only_mlir(name), _n1_bank1_only_asm(name), _n1_bank1_only_binding(name), 1
  )
  a0 = _make_bf16_matrix(32, 16, seed=71)
  b0 = _make_bf16_matrix(32, 16, seed=73)
  y0, vf0, rf0 = _matmul_bf16_ref(a0, b0, k=32)
  inputs: dict[str, bytes] = {"A": a0, "B": b0}
  expected_map: dict[int, CuExpected] = {0: CuExpected(outputs={"Y": y0}, vme_flags=vf0, rvv_flags=rf0)}
  if mode == "dual":
    a1 = _make_bf16_matrix(32, 16, seed=79)
    b1 = _make_bf16_matrix(32, 16, seed=83)
    y1, vf1, rf1 = _matmul_bf16_ref(a1, b1, k=32)
    assert y0 != y1
    inputs.update({"ctx1_A": a1, "ctx1_B": b1})
    expected_map[1] = CuExpected(outputs={"Y": y1}, vme_flags=vf1, rvv_flags=rf1)
    pins = [0, 1]
    slots = {0: "A", 1: "B"}
  else:
    pins = [0]
    slots = {0: "A"}

  sc_path, cfg_path, lib, out_dir = _run_v4_scenario(
    work_dir=work,
    rel_dir=rel_dir,
    n=1,
    mode=mode,
    pins=pins,
    slots_by_context=slots,
    inputs=inputs,
    epoch=(1 << 42) + (120 if mode == "ctx0" else 121),
    max_cycles=100000,
  )
  rep = cu_v4_regrade.regrade_v4_directory(
    sc_path,
    cfg_path,
    lib,
    out_dir,
    oracle=lambda _inp: expected_map,
  )
  assert rep["verdict"] == "PASS"
  obs = rep["probe_bundle"]["streams"]["stall_and_am"]["observed_banks_by_owner_instance"]
  assert obs["ctx0_gen0_inst0"] == [1]
  if mode == "dual":
    assert obs["ctx1_gen0_inst0"] == [1]


@requires_v4_builds
def test_live_v4_13_n1_concurrent_dual_ctx_matrix_and_rvv() -> None:
  """Concurrent dual-Context on v4_n1: ctx0 dual-bank matrix (pairs=1) + ctx1 pure RVV (pairs=0)."""
  work = REPO_ROOT / "out/coral_nexus/V4-13/pytest_live/n1_dual_concurrent_mat_rvv"
  if work.exists():
    shutil.rmtree(work)
  work.mkdir(parents=True)
  rel_mat, cfg_path, _cfg_d = _build_custom_v4_release(
    work / "mat",
    "v4_13_dual_c0",
    _n1_dual_md_vrf_mlir("v4_13_dual_c0"),
    _n1_dual_md_vrf_asm("v4_13_dual_c0"),
    _n1_dual_md_vrf_binding("v4_13_dual_c0"),
    1,
  )
  rel_rvv, _, _ = _build_v4_kernel_release(work / "rvv", "affine", 1)
  a0 = _make_bf16_matrix(32, 16, seed=89) + _make_bf16_matrix(32, 16, seed=93)
  b0 = _make_bf16_matrix(32, 16, seed=97) + _make_bf16_matrix(32, 16, seed=101)
  exp0 = _dual_md_oracle(a0, b0)
  rvv_in, rvv_y = n1_run.vectors("cu_affine_frame")
  exp1 = CuExpected(outputs={"Y": rvv_y}, vme_flags=0, rvv_flags=0)

  lib, receipt_sha = _v4_lib_and_receipt(1)
  raw_inputs = {"A": a0, "B": b0, "ctx1_X": rvv_in["X"]}
  inp_entries: dict[str, dict[str, str]] = {}
  for key, data in raw_inputs.items():
    p = work / "inputs" / f"{key}.bin"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)
    inp_entries[key] = {"path": _repo_rel(p), "sha256": hashlib.sha256(data).hexdigest()}
  scenario = {
    "schema": cu_plan.V4_SCHEMA,
    "target": "cu_c2_n1",
    "release": {"A": _repo_rel(rel_mat), "B": _repo_rel(rel_rvv)},
    "receipt_sha256": receipt_sha,
    "program_epoch": (1 << 42) + 125,
    "mode": "dual",
    "pins": [0, 1],
    "slots_by_context": {0: "A", 1: "B"},
    "inputs": inp_entries,
    "budget": {"max_cycles": 120000},
    "capture": cu_plan.default_v4_capture(1, include_rvv=False),
    "oracle_profile": None,
    "witness": None,
  }
  sc_path = work / "scenario.yaml"
  sc_path.write_text(yaml.safe_dump(scenario, sort_keys=False))
  out_dir = work / "run_out"
  rc = run_cosim(
    scenario=sc_path,
    backend="rtl",
    rtl_tile_mask=1,
    config=cfg_path,
    library=lib,
    out=out_dir,
  )
  raw_rep = json.loads((out_dir / "report.json").read_text(encoding="utf-8"))
  assert raw_rep.get("verdict") in ("PASS", "NOT_EVALUATED"), f"run_cosim failed rc={rc} rep={raw_rep}"
  rep = cu_v4_regrade.regrade_v4_directory(
    sc_path,
    cfg_path,
    lib,
    out_dir,
    oracle=lambda _inp: {0: exp0, 1: exp1},
  )
  assert rep["verdict"] == "PASS"
  # Prove genuine simultaneous overlap of ctx0 (dual-bank matrix) and ctx1 (pure RVV) on v4_n1!
  ret0 = rep["retirements"]["by_owner"]["ctx0_gen0"]
  ret1 = rep["retirements"]["by_owner"]["ctx1_gen0"]
  assert ret0["first_edge"] < ret1["last_edge"] and ret1["first_edge"] < ret0["last_edge"], (
    f"expected overlapping retirement windows on concurrent dual v4_n1: ctx0={ret0} ctx1={ret1}"
  )
  stall = rep["probe_bundle"]["streams"]["stall_and_am"]
  assert stall["observed_banks_by_owner_instance"]["ctx0_gen0_inst0"] == [0, 1]
  assert stall["same_edge_md_by_instance"]["0"] > 0


@requires_v4_builds
@pytest.mark.parametrize(
  ("first_groups", "shared_a"),
  [
    ((0, 1, 0), False),
    ((1, 0, 1), False),
    ((0, 1, 0), True),
  ],
)
def test_live_v4_13_n1_rot3_preload_lmd_and_shared_source_lock(
  first_groups: tuple[int, int, int], shared_a: bool
) -> None:
  """3-block rotating AM0->AM1->AM0 PRELOAD on v4_n1 (0->1->0, 1->0->1, and shared A lock)."""
  tag = "".join(str(x) for x in first_groups) + ("_sharedA" if shared_a else "")
  work = REPO_ROOT / "out/coral_nexus/V4-13/pytest_live" / f"n1_rot3_{tag}"
  if work.exists():
    shutil.rmtree(work)
  work.mkdir(parents=True)
  name = f"v4_13_rot3_{tag}"
  if shared_a:
    rel_dir, _cfg_p, _cfg_d = _build_custom_v4_release(
      work,
      name,
      _n1_rot3_shared_a_mlir(name),
      _n1_rot3_shared_a_asm(name),
      _n1_rot3_shared_a_binding(name),
      1,
    )
    a0 = _make_bf16_matrix(32, 16, seed=97)
    a2 = _make_bf16_matrix(32, 16, seed=103)
    b_blks = [_make_bf16_matrix(32, 16, seed=107 + blk * 3) for blk in range(3)]
    a_data = a0 + a2
    b_data = b"".join(b_blks)
    ys, vf, rf = [], 0, 0
    for ab, bb in ((a0, b_blks[0]), (a0, b_blks[1]), (a2, b_blks[2])):
      yb, vfi, rfi = _matmul_bf16_ref(ab, bb, k=32)
      ys.append(yb)
      vf |= vfi
      rf |= rfi
    assert len(set(ys)) == 3
    expected = CuExpected(outputs={"Y": b"".join(ys)}, vme_flags=vf, rvv_flags=rf)
  else:
    rel_dir, _cfg_p, _cfg_d = _build_custom_v4_release(
      work,
      name,
      _n1_rot3_preload_mlir(name),
      _n1_rot3_preload_asm(name),
      _n1_rot3_preload_binding(name, first_groups=first_groups),
      1,
    )
    a_data = b"".join(_make_bf16_matrix(32, 16, seed=31 + blk * 17 + first_groups[0]) for blk in range(3))
    b_data = b"".join(_make_bf16_matrix(32, 16, seed=43 + blk * 19 + first_groups[1]) for blk in range(3))
    expected = _rot3_oracle(a_data, b_data)

  sc_path, cfg_path, lib, out_dir = _run_v4_scenario(
    work_dir=work,
    rel_dir=rel_dir,
    n=1,
    mode="ctx0",
    pins=[0],
    slots_by_context={0: "A"},
    inputs={"A": a_data, "B": b_data},
    epoch=(1 << 42) + 200 + first_groups[0] * 10 + (1 if shared_a else 0),
    max_cycles=140000,
  )
  rep = cu_v4_regrade.regrade_v4_directory(
    sc_path,
    cfg_path,
    lib,
    out_dir,
    oracle=lambda _inp: {0: expected},
  )
  assert rep["verdict"] == "PASS"
  stall = rep["probe_bundle"]["streams"]["stall_and_am"]
  assert stall["observed_banks_by_owner_instance"]["ctx0_gen0_inst0"] == [0, 1]
  assert stall["same_edge_md_by_instance"]["0"] > 0, f"missing M∩D on v4_n1 {tag}: {stall}"
  assert stall["same_edge_lmd_by_instance"]["0"] > 0, f"missing L∩M∩D on v4_n1 {tag}: {stall}"
  fg0, fg1, fg2 = first_groups
  src_locks = rep["probe_bundle"]["streams"]["source_locks"]
  assert src_locks["n1_observed_groups"] == {
    "ctx0_gen0_c0": [fg0],
    "ctx0_gen0_c1": [fg1],
    "ctx0_gen0_c2": [fg2],
  }
  assert _count_uce_vme_drains(out_dir / "passive/probe/uce_issue.jsonl") >= 48

  # cu_n1_check allow_dual_bank=True PASSES, False FAILS!
  normal, passive = out_dir / "normal", out_dir / "passive"
  win = read_pair_window(normal, passive)
  n1_rows = list(iter_pair_rows(passive, win, instances=1))
  cu_n1_check.check_n1(
    n1_rows, win["admissions"], work={0: 3 * 16 * 16 * 32}, outcome="done", allow_dual_bank=True
  )
  with pytest.raises(CaptureError, match="chain opened without the exclusive phase"):
    cu_n1_check.check_n1(
      n1_rows, win["admissions"], work={0: 3 * 16 * 16 * 32}, outcome="done", allow_dual_bank=False
    )


# ---------------------------------------------------------------------------
# 4. Live v4_n1 negative controls (5 required controls)
# ---------------------------------------------------------------------------


@requires_v4_builds
def test_live_v4_13_neg1_overlapping_pc_windows_rejected_live() -> None:
  """Overlapping same-phase same-step PC windows refused by live v4_n1 attach (reject class 26)."""
  work = REPO_ROOT / "out/coral_nexus/V4-13/pytest_live/neg1_overlap"
  if work.exists():
    shutil.rmtree(work)
  work.mkdir(parents=True)
  name = "v4_13_neg1_ov"
  rel_dir, cfg_path, cfg = _build_custom_v4_release(
    work, name, _n1_dual_md_vrf_mlir(name), _n1_dual_md_vrf_asm(name), _n1_dual_md_vrf_binding(name), 1
  )
  lib, receipt_sha = _v4_lib_and_receipt(1)
  plan, _, _ = compile_cu_v4(
    {"A": rel_dir, "B": rel_dir}, {0: "A"}, (0,), cfg_path, cfg, epoch=(1 << 42) + 301
  )

  # Mutate Slot A's projected table bytes so chain 1 MAC op overlaps chain 0 MAC op.
  p0 = plan.projections[0]
  raw = bytearray(p0.table_bytes)
  hdr = HEADER_STRUCT.unpack_from(raw, 0)
  nb, na, no = hdr[4], hdr[5], hdr[6]
  ops_off = (13 + 3 * nb + 14 * na) * 8
  macs = [i for i in range(no) if OPERATION_STRUCT.unpack_from(raw, ops_off + i * 64)[2] == 1]
  op0 = list(OPERATION_STRUCT.unpack_from(raw, ops_off + macs[0] * 64))
  op1 = list(OPERATION_STRUCT.unpack_from(raw, ops_off + macs[1] * 64))
  op1[4], op1[5] = op0[4], op0[5]
  OPERATION_STRUCT.pack_into(raw, ops_off + macs[1] * 64, *op1)
  raw_bytes = bytes(raw)
  raw_sha = hashlib.sha256(raw_bytes).digest()
  assert p0.v4_commit is not None
  bad_commit = copy.copy(p0.v4_commit)
  object.__setattr__(bad_commit, "table", raw_bytes)
  object.__setattr__(bad_commit, "expected_table_sha256", raw_sha)
  bad_proj = replace(p0, table_bytes=raw_bytes, v4_commit=bad_commit)
  bad_projections = (bad_proj, *plan.projections[1:])

  abi = cn_abi.load(lib)
  session = cu_exec.CuExecSession(abi, target=cfg, table_version=4, receipt_sha256=receipt_sha)
  begin_cfg = cn_abi.CnBeginCfg(
    abi_version=cn_abi.CN_ABI_VERSION,
    tile_count=1,
    inject_fatal_at_tick=-1,
    inject_abort_at_tick=-1,
  )
  session.bind(bad_projections, cfg=begin_cfg)
  try:
    with pytest.raises(cu_exec.CuExecError, match="19:overlapping_n1_parent_pc_windows"):
      session.attach(bad_projections)
    code, name_rej = session.last_reject()
    assert (code, name_rej) == (
      _CN_V4_REJ_OVERLAPPING_N1_PARENT_PC_WINDOWS,
      "overlapping_n1_parent_pc_windows",
    )
  finally:
    abi.destroy()


@requires_v4_builds
def test_live_v4_13_neg2_select_csr_traps_on_n1() -> None:
  """0x7da (CU_SELECT) is statically refused by W5 AND traps dynamically as illegal CSR on v4_n1."""
  work = REPO_ROOT / "out/coral_nexus/V4-13/pytest_live/neg2_select_trap"
  if work.exists():
    shutil.rmtree(work)
  work.mkdir(parents=True)
  # 1. Static refusal when ASM emits CU_SELECT on target cu_c2_n1.
  bad_asm = _n1_dual_md_vrf_asm("v4_13_sel_static").replace("  nop\n", "  CU_SELECT 0\n", 1)
  with pytest.raises(Exception, match="CU_"):
    _build_custom_v4_release(
      work / "static",
      "v4_13_sel_static",
      _n1_dual_md_vrf_mlir("v4_13_sel_static"),
      bad_asm,
      _n1_dual_md_vrf_binding("v4_13_sel_static"),
      1,
    )

  # 2. Live RTL trap: patch the sentinel `nop` in HBM text to `csrrwi x0, 0x7da, 0` before DUT fetch!
  name = "v4_13_sel_live"
  rel_dir, cfg_path, cfg = _build_custom_v4_release(
    work / "live",
    name,
    _n1_dual_md_vrf_mlir(name),
    _n1_dual_md_vrf_asm(name),
    _n1_dual_md_vrf_binding(name),
    1,
  )
  lib, receipt_sha = _v4_lib_and_receipt(1)
  plan, _, _ = compile_cu_v4(
    {"A": rel_dir, "B": rel_dir}, {0: "A"}, (0,), cfg_path, cfg, epoch=(1 << 42) + 302
  )
  nop_offs = _find_word_offsets(plan.image.text, _NOP_WORD)
  assert len(nop_offs) == 1, f"expected 1 sentinel nop in {name}, found {nop_offs}"

  a_data = _make_bf16_matrix(32, 16, seed=1) + _make_bf16_matrix(32, 16, seed=2)
  b_data = _make_bf16_matrix(32, 16, seed=3) + _make_bf16_matrix(32, 16, seed=4)
  launch_inputs = (
    {"ctx0_A": a_data, "ctx0_B": b_data}
    if plan.bindings is not None and "ctx0_A" in plan.bindings
    else {"A": a_data, "B": b_data}
  )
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
    group, prepared, cycle = plan.launch(port, store, launch_inputs, 40000)
    _patch_hbm_word(
      store, prepared.scenario["slots"]["A"]["hbm_iova"], nop_offs[0], _CSRRWI_X0_SELECT0_WORD
    )
    window = drive_group(group, {0: port}, cycle, 40000)
    assert window.incomplete is None, f"0x7da hung: {window.incomplete}"
    assert _fault_records(group) or group.sequencer.faulted, "live 0x7da CSR did not trap/fault on v4_n1"
  finally:
    port.close()


@requires_v4_builds
def test_live_v4_13_neg3_unmatched_and_closed_bank_parent_isolation() -> None:
  """(a) Unmatched parent PC on ctx0 faults strictly on ctx0 while peer ctx1 (bank-1-only) completes
  bit-exact; (b) closed-bank parent after CHAIN_END 0 faults cleanly with untouched Y."""
  work = REPO_ROOT / "out/coral_nexus/V4-13/pytest_live/neg3_unmatched_iso"
  if work.exists():
    shutil.rmtree(work)
  work.mkdir(parents=True)
  rel_bad, cfg_path, cfg = _build_custom_v4_release(
    work / "bad",
    "v4_13_bad_c0",
    _n1_dual_md_vrf_mlir("v4_13_bad_c0"),
    _n1_dual_md_vrf_asm("v4_13_bad_c0"),
    _n1_dual_md_vrf_binding("v4_13_bad_c0"),
    1,
  )
  rel_good, _, _ = _build_custom_v4_release(
    work / "good",
    "v4_13_good_c1",
    _n1_bank1_only_mlir("v4_13_good_c1"),
    _n1_bank1_only_asm("v4_13_good_c1"),
    _n1_bank1_only_binding("v4_13_good_c1"),
    1,
  )
  lib, receipt_sha = _v4_lib_and_receipt(1)

  # (a) Unmatched parent PC on ctx0 after peer ctx1 (pins=(1, 0)): ctx1 finishes bit-exact, ctx0 faults!
  plan, _, _ = compile_cu_v4(
    {"A": rel_bad, "B": rel_good},
    {0: "A", 1: "B"},
    (1, 0),
    cfg_path,
    cfg,
    epoch=(1 << 42) + 303,
  )
  bad_text = plan.release.packages["A"].text
  nop_offs = _find_word_offsets(bad_text, _NOP_WORD)
  assert len(nop_offs) == 1
  vtzero_word = struct.unpack_from("<I", bad_text, nop_offs[0] + 4)[0]

  a0 = _make_bf16_matrix(32, 16, seed=11) + _make_bf16_matrix(32, 16, seed=12)
  b0 = _make_bf16_matrix(32, 16, seed=13) + _make_bf16_matrix(32, 16, seed=14)
  a1 = _make_bf16_matrix(32, 16, seed=21)
  b1 = _make_bf16_matrix(32, 16, seed=22)
  exp_y1, _vf1, _rf1 = _matmul_bf16_ref(a1, b1, k=32)

  store = ByteStore()
  port = RtlTileBackend(
    0,
    library=lib,
    is_unit_stub=False,
    exec_projections=plan.projections,
    exec_target=cfg,
    exec_receipt_sha256=receipt_sha,
    incomplete_out_dir=work / "incomplete_a",
  )
  try:
    assert plan.bindings is not None
    y0_bind = plan.bindings["Y"]
    sentinel = bytes([0xA5]) * y0_bind.size_bytes
    store.seed_hbm(y0_bind.base_iova, sentinel)
    group, prepared, cycle = plan.launch(
      port,
      store,
      {"A": a0, "B": b0, "ctx1_A": a1, "ctx1_B": b1},
      120000,
    )
    _patch_hbm_word(store, prepared.scenario["slots"]["A"]["hbm_iova"], nop_offs[0], vtzero_word)
    window = drive_group(group, {0: port}, cycle, 120000)
    assert window.incomplete is None, f"dual isolation hung: {window.incomplete}"
    faults = _fault_records(group)
    assert faults, "expected ctx0 unmatched parent to fault"
    assert not _residual_pending(group, {0: port})
    got_y1 = store.read_hbm(plan.bindings["ctx1_Y"].base_iova, plan.bindings["ctx1_Y"].size_bytes)
    assert got_y1 == exp_y1, "peer ctx1 output corrupted or blocked by ctx0 unmatched parent fault"
    assert store.read_hbm(y0_bind.base_iova, y0_bind.size_bytes) == sentinel, "faulted ctx0 mutated HBM Y"
  finally:
    port.close()

  # (b) Closed-bank parent on ctx0: patch `CN_WAIT 5` right after `CHAIN_END 0` (bank 0 now closing/closed
  #     while bank 1 is still open) to `VTZERO 0` -> MUST fault cleanly with untouched Y!
  plan_cb, _, _ = compile_cu_v4(
    {"A": rel_bad, "B": rel_bad}, {0: "A"}, (0,), cfg_path, cfg, epoch=(1 << 42) + 308
  )
  end0_word = (0x7D9 << 20) | (0 << 15) | (5 << 12) | (0 << 7) | 0x73
  wait5_word = (0x7D1 << 20) | (5 << 15) | (5 << 12) | (0 << 7) | 0x73
  end0_offs = _find_word_offsets(plan_cb.image.text, end0_word)
  assert len(end0_offs) == 1
  wait5_off = end0_offs[0] + 4
  assert struct.unpack_from("<I", plan_cb.image.text, wait5_off)[0] == wait5_word

  store_cb = ByteStore()
  port_cb = RtlTileBackend(
    0,
    library=lib,
    is_unit_stub=False,
    exec_projections=plan_cb.projections,
    exec_target=cfg,
    exec_receipt_sha256=receipt_sha,
    incomplete_out_dir=work / "incomplete_b",
  )
  try:
    assert plan_cb.bindings is not None
    y_key = "ctx0_Y" if "ctx0_Y" in plan_cb.bindings else "Y"
    y_bind = plan_cb.bindings[y_key]
    sent_cb = bytes([0x5A]) * y_bind.size_bytes
    store_cb.seed_hbm(y_bind.base_iova, sent_cb)
    launch_in = {"ctx0_A": a0, "ctx0_B": b0} if "ctx0_A" in plan_cb.bindings else {"A": a0, "B": b0}
    group_cb, prep_cb, cyc_cb = plan_cb.launch(port_cb, store_cb, launch_in, 100000)
    _patch_hbm_word(store_cb, prep_cb.scenario["slots"]["A"]["hbm_iova"], wait5_off, vtzero_word)
    win_cb = drive_group(group_cb, {0: port_cb}, cyc_cb, 100000)
    assert win_cb.incomplete is None, f"closed-bank parent hung: {win_cb.incomplete}"
    assert _fault_records(group_cb) or group_cb.sequencer.faulted, "closed-bank parent did not fault"
    assert not _residual_pending(group_cb, {0: port_cb})
    assert store_cb.read_hbm(y_bind.base_iova, y_bind.size_bytes) == sent_cb
  finally:
    port_cb.close()


@requires_v4_builds
def test_live_v4_13_neg4_delayed_drain_c2_preempts_am0() -> None:
  """(a) Illegal early AM0 reopen (C2 before C0 W6 WAIT) is refused on v4_n1.
  (b) Delayed C0 drain via hold_consume protects AM0 so C2 safely finishes with bit-exact Y0/Y1/Y2."""
  work = REPO_ROOT / "out/coral_nexus/V4-13/pytest_live/neg4_delayed_drain_am0"
  if work.exists():
    shutil.rmtree(work)
  work.mkdir(parents=True)
  name = "v4_13_rot3_neg4"
  rel_dir, cfg_path, cfg = _build_custom_v4_release(
    work,
    name,
    _n1_rot3_preload_mlir(name),
    _n1_rot3_preload_asm(name),
    _n1_rot3_preload_binding(name, first_groups=(0, 1, 0)),
    1,
  )
  a_data = b"".join(_make_bf16_matrix(32, 16, seed=131 + blk * 7) for blk in range(3))
  b_data = b"".join(_make_bf16_matrix(32, 16, seed=149 + blk * 11) for blk in range(3))
  expected = _rot3_oracle(a_data, b_data)
  lib, receipt_sha = _v4_lib_and_receipt(1)

  # (a) Negative: replace `CN_WAIT 3` right before `CU_SUBMIT 9` with `nop` so C2 attempts to
  #     reopen AM0 before C0's W6 WAIT -> RTL MUST refuse cleanly without corrupting Y!
  plan_a, _, _ = compile_cu_v4(
    {"A": rel_dir, "B": rel_dir}, {0: "A"}, (0,), cfg_path, cfg, epoch=(1 << 42) + 304
  )
  text = plan_a.image.text
  # CN_CSR_NEXUS_CU_CHAIN_END is 0x7d9 (`csrrwi x0, 0x7d9, 0` = 0x7d905073).
  # CN_WAIT 3 is `csrrwi x0, 0x7d1, 3` (`0x7d11d073`).
  end0_word = (0x7D9 << 20) | (0 << 15) | (5 << 12) | (0 << 7) | 0x73
  wait3_word = (0x7D1 << 20) | (3 << 15) | (5 << 12) | (0 << 7) | 0x73
  end0_offs = _find_word_offsets(text, end0_word)
  assert len(end0_offs) == 1, f"expected 1 CHAIN_END 0 in {name}, got {end0_offs}"
  wait3_off = end0_offs[0] + 4
  assert struct.unpack_from("<I", text, wait3_off)[0] == wait3_word
  launch_inputs = (
    {"ctx0_A": a_data, "ctx0_B": b_data}
    if plan_a.bindings is not None and "ctx0_A" in plan_a.bindings
    else {"A": a_data, "B": b_data}
  )
  store_a = ByteStore()
  port_a = RtlTileBackend(
    0,
    library=lib,
    is_unit_stub=False,
    exec_projections=plan_a.projections,
    exec_target=cfg,
    exec_receipt_sha256=receipt_sha,
    incomplete_out_dir=work / "inc_a",
  )
  try:
    group_a, prep_a, cyc_a = plan_a.launch(port_a, store_a, launch_inputs, 100000)
    _patch_hbm_word(store_a, prep_a.scenario["slots"]["A"]["hbm_iova"], wait3_off, _NOP_WORD)
    win_a = drive_group(group_a, {0: port_a}, cyc_a, 100000)
    assert win_a.incomplete is None, f"illegal early AM0 reopen hung: {win_a.incomplete}"
    assert _fault_records(group_a) or group_a.sequencer.faulted, (
      "illegal early AM0 reopen before C0 W6 WAIT was not refused!"
    )
    assert not _residual_pending(group_a, {0: port_a})
  finally:
    port_a.close()

  # (b) Positive delayed-drain protection: hold C0's drain with hold_consume=128 on legitimate ELF;
  #     verify C2 safely waits for delayed C0 drain+END+W6+WAIT and all 3 outputs stay bit-exact.
  base_work = work / "base"
  base_work.mkdir(parents=True)
  _sc_p, _cfg_p, _lib_b, base_out = _run_v4_scenario(
    work_dir=base_work,
    rel_dir=rel_dir,
    n=1,
    mode="ctx0",
    pins=[0],
    slots_by_context={0: "A"},
    inputs={"A": a_data, "B": b_data},
    epoch=(1 << 42) + 305,
    max_cycles=140000,
  )
  c0_drain_seq: int | None = None
  for ln in (base_out / "passive/probe/uce_issue.jsonl").read_text(encoding="utf-8").splitlines()[1:]:
    row = json.loads(ln)
    if row.get("stage") == "return" and row.get("return_source") == "vme_drain":
      c0_drain_seq = int(row["op_seq"])
      break
  assert c0_drain_seq is not None and c0_drain_seq > 0

  plan_b, _, _ = compile_cu_v4(
    {"A": rel_dir, "B": rel_dir}, {0: "A"}, (0,), cfg_path, cfg, epoch=(1 << 42) + 306
  )
  store_b = ByteStore()
  port_b = RtlTileBackend(
    0,
    library=lib,
    is_unit_stub=False,
    exec_projections=plan_b.projections,
    exec_target=cfg,
    exec_receipt_sha256=receipt_sha,
    incomplete_out_dir=work / "inc_b",
  )
  try:
    ex = port_b.abi._lib.bp_cu_exercise_v1
    ex.restype = ctypes.c_int
    ex.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32]
    assert int(ex(port_b.abi._sim, b"hold_consume", 0, c0_drain_seq, 128)) == 0
    group_b, _prep_b, cyc_b = plan_b.launch(port_b, store_b, launch_inputs, 160000)
    win_b = drive_group(group_b, {0: port_b}, cyc_b, 160000)
    assert win_b.incomplete is None
    assert not _fault_records(group_b)
    assert not _residual_pending(group_b, {0: port_b})
    assert plan_b.bindings is not None
    y_key = "ctx0_Y" if "ctx0_Y" in plan_b.bindings else "Y"
    got_y = store_b.read_hbm(plan_b.bindings[y_key].base_iova, plan_b.bindings[y_key].size_bytes)
    assert got_y == expected.outputs["Y"]
  finally:
    port_b.close()


@requires_v4_builds
def test_live_v4_13_neg5_midflight_cancel_dual_bank_n1() -> None:
  """Mid-flight CANCEL while both AM0 and AM1 are active on v4_n1 closes cleanly with zero residual."""
  work = REPO_ROOT / "out/coral_nexus/V4-13/pytest_live/neg5_cancel_dual_bank"
  if work.exists():
    shutil.rmtree(work)
  work.mkdir(parents=True)
  name = "v4_13_cancel_db"
  rel_dir, cfg_path, cfg = _build_custom_v4_release(
    work,
    name,
    _n1_rot3_preload_mlir(name),
    _n1_rot3_preload_asm(name),
    _n1_rot3_preload_binding(name, first_groups=(0, 1, 0)),
    1,
  )
  a_data = b"".join(_make_bf16_matrix(32, 16, seed=163 + blk * 5) for blk in range(3))
  b_data = b"".join(_make_bf16_matrix(32, 16, seed=173 + blk * 7) for blk in range(3))
  lib, receipt_sha = _v4_lib_and_receipt(1)
  plan, _, _ = compile_cu_v4(
    {"A": rel_dir, "B": rel_dir}, {0: "A"}, (0,), cfg_path, cfg, epoch=(1 << 42) + 307
  )
  launch_inputs = (
    {"ctx0_A": a_data, "ctx0_B": b_data}
    if plan.bindings is not None and "ctx0_A" in plan.bindings
    else {"A": a_data, "B": b_data}
  )
  store = ByteStore()
  port = RtlTileBackend(
    0,
    library=lib,
    is_unit_stub=False,
    exec_projections=plan.projections,
    exec_target=cfg,
    exec_receipt_sha256=receipt_sha,
    incomplete_out_dir=work / "inc_cancel",
  )
  cancelled_sent = False
  cancel_edge = -1

  def cancel_midflight(cyc: int, machine: Any) -> None:
    nonlocal cancelled_sent, cancel_edge
    if cancelled_sent:
      return
    # Wait until task is admitted and well into dual-bank matrix execution (~2500 cycles after launch).
    tickets = [t for t in machine.admission.tickets.values() if t.accepted]
    if tickets and cyc >= 2500:
      t = tickets[0]
      machine.admission.cancel(t.tile_id, t.key, cyc)
      cancelled_sent = True
      cancel_edge = cyc

  try:
    group, _prep, cycle = plan.launch(port, store, launch_inputs, 100000)
    window = drive_group(group, {0: port}, cycle, 100000, after_step=cancel_midflight)
    assert cancelled_sent and cancel_edge > 0, "mid-flight cancel never fired"
    assert window.incomplete is None, f"dual-bank cancel hung: {window.incomplete}"
    rem = _residual_pending(group, {0: port})
    assert not rem, f"residual pending after cancel: {rem}"
    st = window.status["0"]
    assert st["accepted_but_unreturned_credit"] == 0
    assert st["proto_err"] == 0
    assert st["fatal_code"] == 0
  finally:
    port.close()
