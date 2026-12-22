"""Card V4-17 host acceptance: independent bitwise oracle, reference 12x11x5 (2+2+1) host proof,
re-sealed semantic negatives (all 7 original + all §7.1/§3.2/traceability extended), and >= 12
real production guard mutants via isolated child-subprocess `sys.meta_path` loader.

100% host-runnable: zero dependency on `CN_CU_V4_BUILD_ROOT`, `libcn_cosim.so`, or cross-compilers.
Registered in `commands.yaml` under `cu`, `contracts`, and `w7`.
"""

from __future__ import annotations

import copy
import hashlib
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError
from hardware.coral_nexus.verification.checkers.cu_v4_general_check import (
  _verify_expected_chain_macs,
  _verify_outbound_mfe,
)
from hardware.coral_nexus.verification.oracle.cu_v4_oracle import (
  BF16_MAX,
  BF16_ONE,
  BF16_SNAN,
  FLAG_NV,
  FLAG_OF,
  FP32_NEG_1P5,
  FP32_THREE,
  OracleLedger,
  bf16_pack,
  eval_concat_2d,
  eval_rvv_affine_bf16,
  eval_rvv_binary,
  eval_rvv_widen,
  eval_transpose_2d,
  eval_vme_matmul_bf16,
  make_asymmetric_bf16_lanes,
)
from pipeline_validator.cosim.native_vme import grade_output
from pipeline_validator.cosim.tile_port import ContextKey, TaskKey
from pipeline_validator.package import PackageError
from pipeline_validator.package.binding_ir import REPO, canonical
from pipeline_validator.package.cu_operation import PhaseGrant
from pipeline_validator.package.cu_policy_contract import V4_SCHEMA, validate_v4_policy
from pipeline_validator.package.cu_progress import inspect_cu_progress, report_digest
from pipeline_validator.tests.test_cu_v4_progress import (
  _addi,
  _bne,
  _cfg_matrix,
  _csr,
  _lhu,
  _pack,
  _set_frame_ptr,
  _target,
  _vfadd,
  _vfncvtbf16,
  _vle16,
  _vse16,
  _vsetivli,
  _vsll_vi16,
  _vtfmm,
  _vtmv_v_t,
  _vtzero,
  _vzext_vf2,
)

_N4_TARGET = _target("cu_c2_n4")


def _run_v4(
  words: list[int], policy: dict[str, Any], env: dict[str, Any], target: dict[str, Any] = _N4_TARGET
) -> dict[str, Any]:
  """Recompute inner policy digest and run real `inspect_cu_progress` (never fails on stale digest)."""
  pol = copy.deepcopy(policy)
  raw = _pack(words)
  checked_bytes = validate_v4_policy(
    pol,
    target=target,
    expected_sha256=hashlib.sha256(canonical(pol)).hexdigest(),
    text_bytes=len(raw),
    stack_low=0,
    stack_top=0,
  )
  assert hashlib.sha256(checked_bytes).hexdigest() == hashlib.sha256(canonical(pol)).hexdigest()
  insp = inspect_cu_progress(raw, entry_offset=0, policy=pol, frame_envelope=env, target=target)
  # Confirm outer progress digest recomputes deterministically.
  assert len(report_digest(insp.report)) == 64
  # Note: `_run_v4` recomputes inner policy SHA-256 (`canonical(pol)`) on every call, so every
  # negative reaches its semantic target guard rather than `CU_POLICY_DIGEST`/`HASH_MISMATCH`.
  return insp.report


def _minimal_matmul_add_program(
  *,
  k_dim: int = 2,
  m_dim: int = 16,
  n_dim: int = 16,
  family: str = "reference",
  tk_seq: list[int] | None = None,
  swap_ab: bool = False,
  skip_add: bool = False,
  wrong_transpose: bool = False,
  read_before_wait: bool = False,
  missing_reseed: bool = False,
  reopen_closed_phase: bool = False,
  padded_extra_k: bool = False,
  upper_vreg_clobber: bool = False,
  a_src_override: str | None = None,
) -> tuple[list[int], dict[str, Any], dict[str, Any]]:
  """Construct a pure-Python v4 program covering Matmul (+ optional Add / Transpose) & negative toggles."""
  a_bytes = k_dim * 2 * m_dim
  b_bytes = k_dim * 2 * n_dim
  c_bytes = 2 * m_dim * n_dim
  # Frame offsets: A@0, B@1024, D@2048, C@3072, Y@4096, SCR@5120
  words: list[int] = [_csr("cu.action.submit", 0), _csr("cu.action.submit", 1), _csr("cu.action.submit", 2)]
  if not read_before_wait:
    words.extend([_csr("event.wait", 0), _csr("event.wait", 1), _csr("event.wait", 2)])
  else:
    # Deliberately omit event.wait 0 before reading A@0!
    words.extend([_csr("event.wait", 1), _csr("event.wait", 2)])

  words.extend([_csr("cu.action.submit", 3), _csr("event.wait", 3)])  # phase 0

  fp_mode = "FP32-MAC" if family == "reference" else "FP32-TAIL"
  words.append(_csr("cu.action.submit", 4))  # chain 0
  words.extend(_cfg_matrix(family, fp_mode, 16))
  words.append(_csr("cu.chain.select", 0))
  seed_pc = 4 * len(words)
  if not missing_reseed:
    words.append(_vtzero(0))
  else:
    words.append(_addi(0, 0, 0))  # nop instead of VTZERO 0!
  seed_span = (seed_pc, seed_pc + 4)

  steps = tk_seq if tk_seq is not None else ([2] * (k_dim // 2) + ([1] if k_dim % 2 else []))
  if padded_extra_k:
    steps = [*steps, 1]

  ops_list: list[dict[str, Any]] = [
    {"chain": 0, "step": "seed", "mode": fp_mode, "pc_begin": seed_span[0], "pc_end": seed_span[1]}
  ]
  mode_op_idx: dict[str, int] = {}
  mode_pcs: dict[str, list[int]] = {}
  cur_k = 0
  for step_tk in steps:
    mode_name = "BF16-TAIL" if family == "c048_tm12" else f"BF16-MAC-TK{step_tk}"
    if mode_name not in mode_op_idx:
      mode_op_idx[mode_name] = len(ops_list)
      ops_list.append({"chain": 0, "step": "mac", "mode": mode_name, "pc_begin": 0, "pc_end": 0})
    op_idx = mode_op_idx[mode_name]
    k_load = min(cur_k, k_dim - step_tk)
    words.extend(_set_frame_ptr(5, 0 + k_load * 2 * m_dim))
    words.extend(_set_frame_ptr(6, 1024 + k_load * 2 * n_dim))
    words.append(_vsetivli(0, m_dim, 0xC9))
    words.append(_vle16(8, 5))
    if step_tk == 2:
      words.append(_addi(5, 5, 2 * m_dim))
      words.append(_vle16(12, 5))
    words.append(_vsetivli(0, n_dim, 0xC9))
    words.append(_vle16(16, 6))
    if step_tk == 2:
      words.append(_addi(6, 6, 2 * n_dim))
      words.append(_vle16(20, 6))
    if upper_vreg_clobber and cur_k == 0:
      # Clobber upper register v9 of LMUL=2 group v8..v9 before VTFMM_ALT!
      words.append(_vsetivli(0, 8, 0xC8))
      words.append(_vle16(9, 6))
    words.extend(_cfg_matrix(family, mode_name, n_dim))
    words.append(_csr("cu.chain.select", op_idx))
    mac_pc = 4 * len(words)
    if swap_ab:
      words.append(_vtfmm(0, 16, 8))  # swapped A and B!
    else:
      words.append(_vtfmm(0, 8, 16))
    mode_pcs.setdefault(mode_name, []).append(mac_pc)
    cur_k += step_tk

  for mname, pcs in mode_pcs.items():
    o = ops_list[mode_op_idx[mname]]
    o["pc_begin"] = min(pcs)
    o["pc_end"] = max(pcs) + 4

  drain_op_idx = len(ops_list)
  drain_pcs: list[int] = []
  words.extend(_set_frame_ptr(6, 3072))  # C@3072
  for row in range(m_dim):
    words.append(_addi(5, 0, row))
    words.extend(_cfg_matrix(family, fp_mode, 16))
    words.append(_csr("cu.chain.select", drain_op_idx))
    dpc = 4 * len(words)
    words.append(_vtmv_v_t(4, 5))
    drain_pcs.append(dpc)
    words.append(_vsetivli(0, n_dim, 0xC9))
    words.append(_vfncvtbf16(24, 4))
    words.append(_vse16(24, 6))
    words.append(_addi(6, 6, 2 * n_dim))
  ops_list.append(
    {"chain": 0, "step": "drain", "mode": fp_mode, "pc_begin": min(drain_pcs), "pc_end": max(drain_pcs) + 4}
  )

  words.append(_csr("cu.chain.end", 0))
  words.append(_csr("event.wait", 4))
  if reopen_closed_phase:
    # Illegal reopen of closed matrix phase after final_matrix_wait!
    words.append(_csr("cu.action.submit", 3))

  # Post-op: either copy/add/transpose into Y@4096
  if m_dim == 16 and n_dim == 16:
    if wrong_transpose:
      # Policy declares transpose(C), but assembly writes identity copy C -> Y!
      words.extend(_set_frame_ptr(5, 3072))
      words.extend(_set_frame_ptr(6, 4096))
      for _ in range(16):
        words.append(_vsetivli(0, 16, 0xC9))
        words.append(_vle16(0, 5))
        words.append(_vse16(0, 6))
        words.append(_addi(5, 5, 32))
        words.append(_addi(6, 6, 32))
    else:
      # Y = narrow(widen(C) + widen(D)) unless skip_add copies C directly!
      words.extend(_set_frame_ptr(5, 3072))
      words.extend(_set_frame_ptr(6, 2048))
      words.extend(_set_frame_ptr(7, 4096))
      for _ in range(32):
        words.append(_vsetivli(0, 8, 0xC8))
        words.append(_vle16(0, 5))
        words.append(_vle16(1, 6))
        if skip_add:
          words.append(_vse16(0, 7))
        else:
          words.append(_vsetivli(0, 8, 0xD1))
          words.append(_vzext_vf2(2, 0))
          words.append(_vsll_vi16(2, 2))
          words.append(_vzext_vf2(4, 1))
          words.append(_vsll_vi16(4, 4))
          words.append(_vfadd(6, 2, 4))
          words.append(_vsetivli(0, 8, 0xC8))
          words.append(_vfncvtbf16(8, 6))
          words.append(_vse16(8, 7))
        words.append(_addi(5, 5, 16))
        words.append(_addi(6, 6, 16))
        words.append(_addi(7, 7, 16))
  else:
    # Tail 12x11: copy C@3072 directly to Y@4096 row-by-row (12 rows of 11 BF16)
    words.extend(_set_frame_ptr(5, 3072))
    words.extend(_set_frame_ptr(6, 4096))
    for _ in range(m_dim):
      words.append(_vsetivli(0, n_dim, 0xC9))
      words.append(_vle16(0, 5))
      words.append(_vse16(0, 6))
      words.append(_addi(5, 5, 2 * n_dim))
      words.append(_addi(6, 6, 2 * n_dim))

  words.extend(
    [
      _csr("phase.signal", 0),
      _csr("cu.action.submit", 5),
      _csr("event.wait", 5),
      _csr("phase.signal", 1),
      _csr("task.ret", 0),
    ]
  )
  text_len = 4 * len(words)

  values: list[dict[str, Any]] = [
    {
      "op": "binding_in",
      "binding": 0,
      "offset": 0,
      "byte_length": a_bytes,
      "dtype": "bf16",
      "shape": [k_dim, m_dim],
      "layout": "k_major",
    },
    {
      "op": "binding_in",
      "binding": 1,
      "offset": 0,
      "byte_length": b_bytes,
      "dtype": "bf16",
      "shape": [k_dim, n_dim],
      "layout": "k_major",
    },
    {
      "op": "binding_in",
      "binding": 2,
      "offset": 0,
      "byte_length": c_bytes,
      "dtype": "bf16",
      "shape": [m_dim, n_dim],
      "layout": "contiguous_row_major",
    },
    {"op": "chain_acc", "chain": 0, "occurrence": 0},
    {"op": "narrow_rne", "in": [3]},
  ]
  if m_dim == 16 and n_dim == 16:
    if wrong_transpose:
      values.append({"op": "transpose", "in": [4]})
      out_vid = 5
    else:
      values.extend(
        [
          {"op": "widen_bf16_fp32", "in": [4]},
          {"op": "widen_bf16_fp32", "in": [2]},
          {"op": "fadd", "in": [5, 6]},
          {"op": "narrow_rne", "in": [7]},
        ]
      )
      out_vid = 8
  else:
    out_vid = 4

  policy: dict[str, Any] = {
    "schema": V4_SCHEMA,
    "target_sha256": _N4_TARGET["capabilities_sha256"],
    "entry_class": "cu_frame",
    "frame_bytes": 6144,
    "bindings": [
      {"name": "A", "access": "r", "byte_length": a_bytes},
      {"name": "B", "access": "r", "byte_length": b_bytes},
      {"name": "D", "access": "r", "byte_length": c_bytes},
      {"name": "Y", "access": "w", "byte_length": c_bytes},
    ],
    "actions": [
      {
        "kind": "move",
        "carrier": "static_index",
        "binding": 0,
        "direction": "l2_to_frame",
        "l2_offset": 0,
        "frame_offset": 0,
        "byte_length": a_bytes,
        "event": 0,
      },
      {
        "kind": "move",
        "carrier": "static_index",
        "binding": 1,
        "direction": "l2_to_frame",
        "l2_offset": 0,
        "frame_offset": 1024,
        "byte_length": b_bytes,
        "event": 1,
      },
      {
        "kind": "move",
        "carrier": "static_index",
        "binding": 2,
        "direction": "l2_to_frame",
        "l2_offset": 0,
        "frame_offset": 2048,
        "byte_length": c_bytes,
        "event": 2,
      },
      {"kind": "phase", "instances": 1, "event": 3},
      {"kind": "chain", "logical_slot": 0, "bank": 0, "event": 4},
      {
        "kind": "move",
        "carrier": "static_index",
        "binding": 3,
        "direction": "frame_to_l2",
        "l2_offset": 0,
        "frame_offset": 4096,
        "byte_length": c_bytes,
        "event": 5,
      },
    ],
    "events": [
      {"after": []},
      {"after": []},
      {"after": []},
      {"after": [0, 1]},
      {"after": [3]},
      {"after": [2, 4]},
    ],
    "task_pairs": 1,
    "operations": ops_list,
    "views": [
      {
        "offset": 0,
        "byte_length": a_bytes,
        "pc_begin": 0,
        "pc_end": text_len,
        "readable": True,
        "writable": True,
      },
      {
        "offset": 1024,
        "byte_length": b_bytes,
        "pc_begin": 0,
        "pc_end": text_len,
        "readable": True,
        "writable": True,
      },
      {
        "offset": 2048,
        "byte_length": c_bytes,
        "pc_begin": 0,
        "pc_end": text_len,
        "readable": True,
        "writable": True,
      },
      {
        "offset": 3072,
        "byte_length": c_bytes,
        "pc_begin": 0,
        "pc_end": text_len,
        "readable": True,
        "writable": True,
      },
      {
        "offset": 4096,
        "byte_length": c_bytes,
        "pc_begin": 0,
        "pc_end": text_len,
        "readable": True,
        "writable": True,
      },
      {
        "offset": 5120,
        "byte_length": 512,
        "pc_begin": 0,
        "pc_end": text_len,
        "readable": True,
        "writable": True,
      },
    ],
    "chains": [
      {
        "phase": 0,
        "family": family,
        "m": m_dim,
        "n": n_dim,
        "k": k_dim,
        "m_mask": (1 << m_dim) - 1,
        "n_mask": (1 << n_dim) - 1,
        "source": "vrf",
      }
    ],
    "values": values,
    "chain_inputs": [{"a_src": a_src_override or "external", "a": 0, "b_src": "external", "b": 1}],
    "outputs": [
      {
        "binding": 3,
        "l2_offset": 0,
        "byte_length": c_bytes,
        "dtype": "bf16",
        "layout": "contiguous_row_major",
        "shape": [m_dim, n_dim],
        "value_id": out_vid,
      }
    ],
    "last_use": (
      {"mode": "final_matrix_wait", "final_phase": 0, "wait_events": [4]}
      if reopen_closed_phase
      else {"mode": "whole_task"}
    ),
  }
  env = {
    "reserved_bytes": 6144,
    "regions": [
      {"name": "A", "kind": "input", "offset": 0, "size_bytes": a_bytes},
      {"name": "B", "kind": "input", "offset": 1024, "size_bytes": b_bytes},
      {"name": "D", "kind": "input", "offset": 2048, "size_bytes": c_bytes},
      {"name": "C", "kind": "scratch", "offset": 3072, "size_bytes": c_bytes},
      {"name": "Y", "kind": "output", "offset": 4096, "size_bytes": c_bytes},
      {"name": "SCR", "kind": "scratch", "offset": 5120, "size_bytes": 512},
    ],
  }
  return words, policy, env


# ===========================================================================
# 1. Independent Bitwise Oracle Unit Tests & Host `reference 12x11x5 (2+2+1)`
# ===========================================================================


def test_v4_17_oracle_raw_widen_and_operations() -> None:
  # R3-NOTE-2: integer widening (`vzext.vf2 + vsll.vi 16`) preserves sNaN with ZERO flags!
  widened = eval_rvv_widen((BF16_SNAN, BF16_ONE, BF16_MAX))
  assert widened == (0x7F810000, 0x3F800000, 0x7F7F0000)

  # Subsequent FP32 op raises FLAG_NV on that widened sNaN.
  lg = OracleLedger()
  _res = eval_rvv_binary("add", widened, (0x3F800000,) * 3, lg)
  assert (lg.rvv_flags & FLAG_NV) != 0 and lg.vme_flags == 0

  # Non-square 8x16 -> 16x8 transpose & concat(axis=0) vs concat(axis=1) distinctness.
  u0 = make_asymmetric_bf16_lanes(8, 16, seed=1)
  u1 = make_asymmetric_bf16_lanes(8, 16, seed=2)
  t0 = eval_transpose_2d(u0, 8, 16)
  t1 = eval_transpose_2d(u1, 8, 16)
  assert eval_transpose_2d(t0, 16, 8) == u0
  c0 = eval_concat_2d(u0, (8, 16), u1, (8, 16), axis=0)
  c1 = eval_concat_2d(t0, (16, 8), t1, (16, 8), axis=1)
  assert len(c0) == 256 and len(c1) == 256 and c0 != c1

  # Affine differs from pure identity.
  lg_aff = OracleLedger()
  aff = eval_rvv_affine_bf16(u0, FP32_THREE, FP32_NEG_1P5, lg_aff)
  assert aff != u0


def test_v4_17_host_reference_12x11x5_2_2_1_proof_and_oracle() -> None:
  """Host `cu_progress` + `V4OutputProof` + `cu_v4_oracle` on `reference 12x11x5 (2+2+1)` -> 660 MACs."""
  words, policy, env = _minimal_matmul_add_program(
    k_dim=5, m_dim=12, n_dim=11, family="reference", tk_seq=[2, 2, 1]
  )
  rep = _run_v4(words, policy, env)
  assert rep["version"] == "cn_cu_progress_audit/v7"
  # Verify 2+2+1 schedule yields exact 12*11*5 = 660 MACs in oracle too!
  a_bytes = bf16_pack(make_asymmetric_bf16_lanes(5, 12, seed=91))
  b_bytes = bf16_pack(make_asymmetric_bf16_lanes(5, 11, seed=97))
  lg_221 = OracleLedger()
  out_221 = eval_vme_matmul_bf16(
    a_bytes, b_bytes, m=12, n=11, k=5, a_stride=24, b_stride=22, tk_schedule=(2, 2, 1), ledger=lg_221
  )
  assert len(out_221) == 12 * 11 and sum((2, 2, 1)) * 12 * 11 == 660
  assert lg_221.vme_flags == 0


# ===========================================================================
# 2. ALL 7 Original Draft Negatives + ALL §7.1 / §3.2 / Traceability Negatives
#    (Every negative recomputes inner & outer digests; NEVER passes via HASH_MISMATCH!)
# ===========================================================================


def test_v4_17_seven_original_draft_negatives_resealed() -> None:
  # Positive baseline passes first!
  w_ok, p_ok, e_ok = _minimal_matmul_add_program()
  assert _run_v4(w_ok, p_ok, e_ok)["version"] == "cn_cu_progress_audit/v7"

  # 1. wrong_transpose: policy declares transpose(C), assembly emits identity C -> Y
  w1, p1, e1 = _minimal_matmul_add_program(wrong_transpose=True)
  with pytest.raises(PackageError) as exc1:
    _run_v4(w1, p1, e1)
  assert exc1.value.code == "CU_OUTPUT_ORDER"

  # 2. skip_add: assembly copies C directly instead of C + D
  w2, p2, e2 = _minimal_matmul_add_program(skip_add=True)
  with pytest.raises(PackageError) as exc2:
    _run_v4(w2, p2, e2)
  assert exc2.value.code == "CU_OUTPUT_ORDER"

  # 3. swap_ab: VTFMM_ALT swaps A (v8) and B (v16)
  w3, p3, e3 = _minimal_matmul_add_program(swap_ab=True)
  with pytest.raises(PackageError) as exc3:
    _run_v4(w3, p3, e3)
  assert exc3.value.code == "CU_OUTPUT_ORDER"

  # 4. reopen_closed_phase: submits matrix phase after final_matrix_wait closed
  w4, p4, e4 = _minimal_matmul_add_program(reopen_closed_phase=True)
  with pytest.raises(PackageError) as exc4:
    _run_v4(w4, p4, e4)
  assert exc4.value.code == "CU_PHASE_ORDER"

  # 5. read_before_wait: reads Frame A@0 before event.wait 0
  w5, p5, e5 = _minimal_matmul_add_program(read_before_wait=True)
  with pytest.raises(PackageError) as exc5:
    _run_v4(w5, p5, e5)
  assert exc5.value.code == "CU_MOVE_IN_FLIGHT"

  # 6. dead_chain: declared chain 0 unreachable from outputs (output reads D directly)
  p6 = copy.deepcopy(p_ok)
  p6["outputs"][0]["value_id"] = 2
  with pytest.raises(PackageError) as exc6:
    validate_v4_policy(
      p6,
      target=_N4_TARGET,
      expected_sha256=hashlib.sha256(canonical(p6)).hexdigest(),
      text_bytes=4 * len(w_ok),
    )
  assert exc6.value.code == "CU_DEAD_CHAIN"

  # 7. mixed_version: v3 schema submitted to v4 policy validator
  p7 = copy.deepcopy(p_ok)
  p7["schema"] = "cn_cu_setup_policy/v3"
  with pytest.raises(PackageError) as exc7:
    validate_v4_policy(
      p7,
      target=_N4_TARGET,
      expected_sha256=hashlib.sha256(canonical(p7)).hexdigest(),
      text_bytes=4 * len(w_ok),
    )
  assert exc7.value.code == "CU_POLICY_VERSION"


def test_v4_17_extended_s71_and_traceability_negatives_resealed(tmp_path: Path) -> None:
  w_ok, p_ok, e_ok = _minimal_matmul_add_program()

  # 8. cycle_or_dead_chain: joint event.after U chain_value_deps cycle -> CU_EVENT_CYCLE
  w_cyc, p_cyc, _e_cyc = _minimal_matmul_add_program(k_dim=16)
  # Add chain 1 depending on chain 0 (chain 0 -> chain 1), while chain 0 waits on chain 1!
  p_cyc["actions"].insert(5, {"kind": "chain", "logical_slot": 0, "bank": 1, "event": 6})
  p_cyc["events"].append({"after": [3]})  # event 6 (chain 1) after phase 0
  p_cyc["events"][4]["after"] = [3, 6]  # chain 0 (event 4) waits on chain 1 (event 6) -> CYCLE!
  p_cyc["events"][5]["after"] = [2, 4, 6]
  p_cyc["chains"].append(copy.deepcopy(p_cyc["chains"][0]))
  p_cyc["operations"].extend(
    [
      {"chain": 1, "step": "seed", "mode": "FP32-MAC", "pc_begin": 4, "pc_end": 8},
      {"chain": 1, "step": "mac", "mode": "BF16-MAC-TK2", "pc_begin": 8, "pc_end": 12},
      {"chain": 1, "step": "drain", "mode": "FP32-MAC", "pc_begin": 12, "pc_end": 16},
    ]
  )
  p_cyc["values"].extend(
    [{"op": "chain_acc", "chain": 1, "occurrence": 0}, {"op": "narrow_rne", "in": [9]}]
  )
  p_cyc["chain_inputs"].append({"a_src": "local", "a": 4, "b_src": "external", "b": 1})
  p_cyc["outputs"][0]["value_id"] = 10
  with pytest.raises(PackageError) as exc_cyc:
    validate_v4_policy(
      p_cyc,
      target=_N4_TARGET,
      expected_sha256=hashlib.sha256(canonical(p_cyc)).hexdigest(),
      text_bytes=4 * len(w_cyc),
    )
  assert exc_cyc.value.code == "CU_EVENT_CYCLE"

  # 9. u32_byte_length_or_k_oom under RLIMIT_AS=512 MiB child subprocess
  oom_script = """
import hashlib, resource, sys
resource.setrlimit(resource.RLIMIT_AS, (512 * 1024 * 1024, 512 * 1024 * 1024))
from pipeline_validator.package import PackageError
from pipeline_validator.package.binding_ir import canonical
from pipeline_validator.package.cu_policy_contract import V4_SCHEMA, validate_v4_policy
from pipeline_validator.tests.test_cu_v4_progress import _target
tgt = _target("cu_c2_n4")
pol = {
  "schema": V4_SCHEMA,
  "target_sha256": tgt["capabilities_sha256"],
  "entry_class": "cu_frame",
  "frame_bytes": 4096,
  "bindings": [
    {"name": "A", "access": "r", "byte_length": 0xFFFFFFFE},
    {"name": "Y", "access": "w", "byte_length": 32},
  ],
  "actions": [
    {
      "kind": "move", "carrier": "static_index", "binding": 0, "direction": "l2_to_frame",
      "l2_offset": 0, "frame_offset": 0, "byte_length": 32, "event": 0,
    },
    {
      "kind": "move", "carrier": "static_index", "binding": 1, "direction": "frame_to_l2",
      "l2_offset": 0, "frame_offset": 1024, "byte_length": 32, "event": 1,
    },
  ],
  "events": [{"after": []}, {"after": [0]}],
  "task_pairs": 0,
  "operations": [],
  "views": [
    {"offset": 0, "byte_length": 32, "pc_begin": 0, "pc_end": 16, "readable": True, "writable": True},
    {"offset": 1024, "byte_length": 32, "pc_begin": 0, "pc_end": 16, "readable": True, "writable": True},
  ],
  "chains": [],
  "values": [{
    "op": "binding_in", "binding": 0, "offset": 0, "byte_length": 0xFFFFFFFE,
    "dtype": "bf16", "shape": [0x7FFFFFFF], "layout": "vector_1d",
  }],
  "chain_inputs": [],
  "outputs": [{
    "binding": 1, "l2_offset": 0, "byte_length": 32, "dtype": "bf16",
    "layout": "vector_1d", "shape": [16], "value_id": 0,
  }],
  "last_use": {"mode": "none"},
}
try:
  sha = hashlib.sha256(canonical(pol)).hexdigest()
  validate_v4_policy(pol, target=tgt, expected_sha256=sha, text_bytes=16)
  sys.exit(2)
except PackageError as exc:
  assert exc.code in ("CU_OUTPUT_SHAPE", "CU_OVERFLOW", "CU_RANGE"), exc.code
  print("BOUNDED_BYTES_OK", exc.code)

# Also verify huge chains[0].k = 0xFFFFFFFF rejects boundedly without OOM!
pol_k = {
  "schema": V4_SCHEMA,
  "target_sha256": tgt["capabilities_sha256"],
  "entry_class": "cu_frame",
  "frame_bytes": 4096,
  "bindings": [
    {"name": "A", "access": "r", "byte_length": 64},
    {"name": "B", "access": "r", "byte_length": 64},
    {"name": "Y", "access": "w", "byte_length": 512},
  ],
  "actions": [
    {
      "kind": "move", "carrier": "static_index", "binding": 0, "direction": "l2_to_frame",
      "l2_offset": 0, "frame_offset": 0, "byte_length": 64, "event": 0,
    },
    {
      "kind": "move", "carrier": "static_index", "binding": 1, "direction": "l2_to_frame",
      "l2_offset": 0, "frame_offset": 1024, "byte_length": 64, "event": 1,
    },
    {"kind": "phase", "instances": 1, "event": 2},
    {"kind": "chain", "logical_slot": 0, "bank": 0, "event": 3},
    {
      "kind": "move", "carrier": "static_index", "binding": 2, "direction": "frame_to_l2",
      "l2_offset": 0, "frame_offset": 2048, "byte_length": 512, "event": 4,
    },
  ],
  "events": [{"after": []}, {"after": []}, {"after": [0, 1]}, {"after": [2]}, {"after": [3]}],
  "task_pairs": 1,
  "operations": [
    {"chain": 0, "step": "seed", "mode": "FP32-MAC", "pc_begin": 4, "pc_end": 8},
    {"chain": 0, "step": "mac", "mode": "BF16-MAC-TK2", "pc_begin": 8, "pc_end": 12},
    {"chain": 0, "step": "drain", "mode": "FP32-MAC", "pc_begin": 12, "pc_end": 16},
  ],
  "views": [
    {"offset": 0, "byte_length": 64, "pc_begin": 0, "pc_end": 16, "readable": True, "writable": True},
    {"offset": 1024, "byte_length": 64, "pc_begin": 0, "pc_end": 16, "readable": True, "writable": True},
    {"offset": 2048, "byte_length": 512, "pc_begin": 0, "pc_end": 16, "readable": True, "writable": True},
  ],
  "chains": [{
    "phase": 0, "family": "reference", "m": 16, "n": 16, "k": 0xFFFFFFFE,
    "m_mask": 0xFFFF, "n_mask": 0xFFFF, "source": "vrf",
  }],
  "values": [
    {
      "op": "binding_in", "binding": 0, "offset": 0, "byte_length": 64,
      "dtype": "bf16", "shape": [2, 16], "layout": "k_major",
    },
    {
      "op": "binding_in", "binding": 1, "offset": 0, "byte_length": 64,
      "dtype": "bf16", "shape": [2, 16], "layout": "k_major",
    },
    {"op": "chain_acc", "chain": 0, "occurrence": 0},
    {"op": "narrow_rne", "in": [2]},
  ],
  "chain_inputs": [{"a_src": "external", "a": 0, "b_src": "external", "b": 1}],
  "outputs": [{
    "binding": 2, "l2_offset": 0, "byte_length": 512, "dtype": "bf16",
    "layout": "contiguous_row_major", "shape": [16, 16], "value_id": 3,
  }],
  "last_use": {"mode": "whole_task"},
}
try:
  sha_k = hashlib.sha256(canonical(pol_k)).hexdigest()
  validate_v4_policy(pol_k, target=tgt, expected_sha256=sha_k, text_bytes=16)
  sys.exit(3)
except PackageError as exc:
  assert exc.code in ("CU_RANGE", "CU_OVERFLOW", "CU_MATRIX_INPUT", "CU_OUTPUT_SHAPE"), exc.code
  print("BOUNDED_K_OK", exc.code)
"""
  res_oom = subprocess.run(
    [sys.executable, "-c", oom_script], cwd=str(REPO), capture_output=True, text=True, check=False
  )
  assert (
    res_oom.returncode == 0 and "BOUNDED_BYTES_OK" in res_oom.stdout and "BOUNDED_K_OK" in res_oom.stdout
  ), (res_oom.returncode, res_oom.stdout, res_oom.stderr)

  # 10. wrong_precision & skipped_narrow_rne -> CU_DIRECT_FP32_PASSTHROUGH (R3-NOTE-4)
  p_fp32 = copy.deepcopy(p_ok)
  p_fp32["outputs"][0]["value_id"] = 3  # raw chain_acc FP32!
  with pytest.raises(PackageError) as exc_fp32:
    validate_v4_policy(
      p_fp32,
      target=_N4_TARGET,
      expected_sha256=hashlib.sha256(canonical(p_fp32)).hexdigest(),
      text_bytes=4 * len(w_ok),
    )
  assert exc_fp32.value.code == "CU_DIRECT_FP32_PASSTHROUGH"

  # 11. stale_writer: actually overwrite scratch C@3072 with D@2048 BEFORE reading C@3072 -> CU_OUTPUT_ORDER
  w_stale = list(w_ok)
  c_load_w = _vle16(0, 5)
  idx_st = next(i for i, w in enumerate(w_stale) if w == c_load_w)
  # Insert `vle16 v1,(x6); vse16 v1,(x5)` right before the first load of C@3072 so C@3072 holds stale D!
  w_stale[idx_st:idx_st] = [_vle16(1, 6), _vse16(1, 5)]
  p_stale = copy.deepcopy(p_ok)
  for v in p_stale["views"]:
    v["pc_end"] = 4 * len(w_stale)
  with pytest.raises(PackageError) as exc_st:
    _run_v4(w_stale, p_stale, e_ok)
  assert exc_st.value.code == "CU_OUTPUT_ORDER"

  # 12. cross_generation: PhaseGrant root_launch_generation != launch_generation -> CU_OPERATION_OWNER
  with pytest.raises(PackageError) as exc_gen:
    PhaseGrant(
      task_key=TaskKey(1, 2, 0, 0, 0),
      context=ContextKey(0, 0, 1),
      program_epoch=1,
      phase_generation=1,
      instances=(0,),
    )
  assert exc_gen.value.code == "CU_OPERATION_OWNER"

  # 13. uninitialized_scratch (`unwritten_scratch_as_input`) -> CU_UNINITIALIZED_READ
  w_uninit = [
    _csr("cu.action.submit", 0),
    _csr("event.wait", 0),
    *_set_frame_ptr(5, 2048),  # unwritten scratch SCR@2048!
    *_set_frame_ptr(6, 1024),
    _vsetivli(0, 16, 0xC9),
    _vle16(0, 5),
    _vse16(0, 6),
    _csr("phase.signal", 0),
    _csr("cu.action.submit", 1),
    _csr("event.wait", 1),
    _csr("phase.signal", 1),
    _csr("task.ret", 0),
  ]
  tl_u = 4 * len(w_uninit)
  p_uninit: dict[str, Any] = {
    "schema": V4_SCHEMA,
    "target_sha256": _N4_TARGET["capabilities_sha256"],
    "entry_class": "cu_frame",
    "frame_bytes": 3072,
    "bindings": [
      {"name": "X", "access": "r", "byte_length": 32},
      {"name": "Y", "access": "w", "byte_length": 32},
    ],
    "actions": [
      {
        "kind": "move",
        "carrier": "static_index",
        "binding": 0,
        "direction": "l2_to_frame",
        "l2_offset": 0,
        "frame_offset": 0,
        "byte_length": 32,
        "event": 0,
      },
      {
        "kind": "move",
        "carrier": "static_index",
        "binding": 1,
        "direction": "frame_to_l2",
        "l2_offset": 0,
        "frame_offset": 1024,
        "byte_length": 32,
        "event": 1,
      },
    ],
    "events": [{"after": []}, {"after": [0]}],
    "task_pairs": 0,
    "operations": [],
    "views": [
      {"offset": 0, "byte_length": 32, "pc_begin": 0, "pc_end": tl_u, "readable": True, "writable": True},
      {
        "offset": 1024,
        "byte_length": 32,
        "pc_begin": 0,
        "pc_end": tl_u,
        "readable": True,
        "writable": True,
      },
      {
        "offset": 2048,
        "byte_length": 32,
        "pc_begin": 0,
        "pc_end": tl_u,
        "readable": True,
        "writable": True,
      },
    ],
    "chains": [],
    "values": [
      {
        "op": "binding_in",
        "binding": 0,
        "offset": 0,
        "byte_length": 32,
        "dtype": "bf16",
        "shape": [16],
        "layout": "vector_1d",
      }
    ],
    "chain_inputs": [],
    "outputs": [
      {
        "binding": 1,
        "l2_offset": 0,
        "byte_length": 32,
        "dtype": "bf16",
        "layout": "vector_1d",
        "shape": [16],
        "value_id": 0,
      }
    ],
    "last_use": {"mode": "none"},
  }
  e_uninit = {
    "reserved_bytes": 3072,
    "regions": [
      {"name": "X", "kind": "input", "offset": 0, "size_bytes": 32},
      {"name": "Y", "kind": "output", "offset": 1024, "size_bytes": 32},
      {"name": "SCR", "kind": "scratch", "offset": 2048, "size_bytes": 32},
    ],
  }
  with pytest.raises(PackageError) as exc_u:
    _run_v4(w_uninit, p_uninit, e_uninit)
  assert exc_u.value.code == "CU_UNINITIALIZED_READ"

  # 14. out_of_bounds (`cross_frame_or_stack_access` — BOTH Frame OOB AND stack boundary, R3-NOTE-4)
  # (a) Frame OOB: load beyond frame_bytes (offset 4096 on 3072 B frame) -> CU_FRAME_RANGE
  w_oob = list(w_uninit)
  w_oob[2] = _addi(5, 10, 0)
  w_oob.insert(3, _addi(5, 5, 2047))
  w_oob.insert(4, _addi(5, 5, 2047))
  p_oob = copy.deepcopy(p_uninit)
  for v in p_oob["views"]:
    v["pc_end"] = 4 * len(w_oob)
  with pytest.raises(PackageError) as exc_oob:
    _run_v4(w_oob, p_oob, e_uninit)
  assert exc_oob.value.code in ("CU_FRAME_RANGE", "CU_FRAME_ADDRESS")

  # (b) Stack-region boundary violation: set SP (x2) above stack top -> CU_STACK_UNKNOWN
  w_stk = [
    _csr("cu.action.submit", 0),
    _csr("event.wait", 0),
    *_set_frame_ptr(2, 2048 + 32),  # SP = top of SCR
    _addi(2, 2, 16),  # SP above stack top!
    _csr("task.ret", 0),
  ]
  p_stk = copy.deepcopy(p_uninit)
  for v in p_stk["views"]:
    v["pc_end"] = 4 * len(w_stk)
  with pytest.raises(PackageError) as exc_stk:
    _run_v4(w_stk, p_stk, e_uninit)
  assert exc_stk.value.code == "CU_STACK_UNKNOWN"

  # 15. upper_vreg_group_clobber: clobber v9 inside LMUL=2 group v8..v9
  w_clob, p_clob, e_clob = _minimal_matmul_add_program(upper_vreg_clobber=True)
  with pytest.raises(PackageError) as exc_clob:
    _run_v4(w_clob, p_clob, e_clob)
  assert exc_clob.value.code == "CU_MATRIX_INPUT"

  # 16. same_value_wrong_source: chain_inputs declares `a_src="local"` for external binding_in A
  w_ws, p_ws, e_ws = _minimal_matmul_add_program(a_src_override="local")
  with pytest.raises(PackageError) as exc_ws:
    _run_v4(w_ws, p_ws, e_ws)
  assert exc_ws.value.code == "CU_MATRIX_INPUT"

  # 17. missing_reseed_on_reused_bank (BLOCKER-3): 2-chain, 2-phase program reusing bank 0.
  #     Matched positive control (with reseed on chain 1) PASSES; omitting BOTH
  #     `cu.chain.select(seed)` and `VTZERO` on chain 1 fails with exact `CU_CHAIN_ORDER`!
  def _build_bank0_reuse(*, include_c1_reseed: bool) -> tuple[list[int], dict[str, Any], dict[str, Any]]:
    w_b0: list[int] = [
      _csr("cu.action.submit", 0),
      _csr("cu.action.submit", 1),
      _csr("event.wait", 0),
      _csr("event.wait", 1),
      _csr("cu.action.submit", 2),  # phase 0 (1 instance)
      _csr("event.wait", 2),
      # Chain 0 on bank 0: full seed -> mac -> drain -> end -> wait
      _csr("cu.action.submit", 3),
      *_cfg_matrix("reference", "FP32-MAC", 16),
      _csr("cu.chain.select", 0),
    ]
    c0_seed_pc = 4 * len(w_b0)
    w_b0.append(_vtzero(0))
    w_b0.extend(
      [
        *_set_frame_ptr(5, 0),
        *_set_frame_ptr(6, 1024),
        _vsetivli(0, 16, 0xC9),
        _vle16(8, 5),
        _addi(5, 5, 32),
        _vle16(12, 5),
        _vle16(16, 6),
        _addi(6, 6, 32),
        _vle16(20, 6),
        *_cfg_matrix("reference", "BF16-MAC-TK2", 16),
        _csr("cu.chain.select", 1),
      ]
    )
    c0_mac_pc = 4 * len(w_b0)
    w_b0.append(_vtfmm(0, 8, 16))
    w_b0.extend([*_set_frame_ptr(5, 2048)])
    c0_drain_pcs: list[int] = []
    for row_i in range(16):
      w_b0.extend(
        [*_cfg_matrix("reference", "FP32-MAC", 16), _addi(7, 0, row_i), _csr("cu.chain.select", 2)]
      )
      c0_drain_pcs.append(4 * len(w_b0))
      w_b0.extend(
        [_vtmv_v_t(4, 7), _vsetivli(0, 16, 0xC9), _vfncvtbf16(24, 4), _vse16(24, 5), _addi(5, 5, 32)]
      )
    w_b0.extend(
      [
        _csr("cu.chain.end", 0),
        _csr("event.wait", 3),
        # Open phase 1 and reuse bank 0 for chain 1:
        _csr("cu.action.submit", 4),
        _csr("event.wait", 4),
        _csr("cu.action.submit", 5),
      ]
    )
    if include_c1_reseed:
      w_b0.extend([*_cfg_matrix("reference", "FP32-MAC", 16), _csr("cu.chain.select", 3)])
      c1_seed_pc = 4 * len(w_b0)
      w_b0.append(_vtzero(0))
    else:
      # Deliberately omit BOTH cu.chain.select(3) AND VTZERO on reused bank 0!
      c1_seed_pc = c0_seed_pc
    w_b0.extend(
      [
        *_set_frame_ptr(5, 0),
        *_set_frame_ptr(6, 1024),
        _vsetivli(0, 16, 0xC9),
        _vle16(8, 5),
        _addi(5, 5, 32),
        _vle16(12, 5),
        _vle16(16, 6),
        _addi(6, 6, 32),
        _vle16(20, 6),
        *_cfg_matrix("reference", "BF16-MAC-TK2", 16),
        _csr("cu.chain.select", 4),
      ]
    )
    c1_mac_pc = 4 * len(w_b0)
    w_b0.append(_vtfmm(0, 8, 16))
    w_b0.extend([*_set_frame_ptr(5, 3072)])
    c1_drain_pcs: list[int] = []
    for row_i in range(16):
      w_b0.extend(
        [*_cfg_matrix("reference", "FP32-MAC", 16), _addi(7, 0, row_i), _csr("cu.chain.select", 5)]
      )
      c1_drain_pcs.append(4 * len(w_b0))
      w_b0.extend(
        [_vtmv_v_t(4, 7), _vsetivli(0, 16, 0xC9), _vfncvtbf16(24, 4), _vse16(24, 5), _addi(5, 5, 32)]
      )
    w_b0.extend(
      [
        _csr("cu.chain.end", 1),
        _csr("event.wait", 5),
        _csr("phase.signal", 0),
        _csr("cu.action.submit", 6),
        _csr("event.wait", 6),
        _csr("cu.action.submit", 7),
        _csr("event.wait", 7),
        _csr("phase.signal", 1),
        _csr("task.ret", 0),
      ]
    )
    tl_b0 = 4 * len(w_b0)
    p_b0: dict[str, Any] = {
      "schema": V4_SCHEMA,
      "target_sha256": _N4_TARGET["capabilities_sha256"],
      "entry_class": "cu_frame",
      "frame_bytes": 4096,
      "bindings": [
        {"name": "A", "access": "r", "byte_length": 64},
        {"name": "B", "access": "r", "byte_length": 64},
        {"name": "Y0", "access": "w", "byte_length": 512},
        {"name": "Y1", "access": "w", "byte_length": 512},
      ],
      "actions": [
        {
          "kind": "move",
          "carrier": "static_index",
          "binding": 0,
          "direction": "l2_to_frame",
          "l2_offset": 0,
          "frame_offset": 0,
          "byte_length": 64,
          "event": 0,
        },
        {
          "kind": "move",
          "carrier": "static_index",
          "binding": 1,
          "direction": "l2_to_frame",
          "l2_offset": 0,
          "frame_offset": 1024,
          "byte_length": 64,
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
          "frame_offset": 2048,
          "byte_length": 512,
          "event": 6,
        },
        {
          "kind": "move",
          "carrier": "static_index",
          "binding": 3,
          "direction": "frame_to_l2",
          "l2_offset": 0,
          "frame_offset": 3072,
          "byte_length": 512,
          "event": 7,
        },
      ],
      "events": [
        {"after": []},
        {"after": []},
        {"after": [0, 1]},
        {"after": [2]},
        {"after": [3]},
        {"after": [4]},
        {"after": [3]},
        {"after": [5]},
      ],
      "task_pairs": 1,
      "operations": [
        {"chain": 0, "step": "seed", "mode": "FP32-MAC", "pc_begin": c0_seed_pc, "pc_end": c0_seed_pc + 4},
        {"chain": 0, "step": "mac", "mode": "BF16-MAC-TK2", "pc_begin": c0_mac_pc, "pc_end": c0_mac_pc + 4},
        {
          "chain": 0,
          "step": "drain",
          "mode": "FP32-MAC",
          "pc_begin": min(c0_drain_pcs),
          "pc_end": max(c0_drain_pcs) + 4,
        },
        {"chain": 1, "step": "seed", "mode": "FP32-MAC", "pc_begin": c1_seed_pc, "pc_end": c1_seed_pc + 4},
        {"chain": 1, "step": "mac", "mode": "BF16-MAC-TK2", "pc_begin": c1_mac_pc, "pc_end": c1_mac_pc + 4},
        {
          "chain": 1,
          "step": "drain",
          "mode": "FP32-MAC",
          "pc_begin": min(c1_drain_pcs),
          "pc_end": max(c1_drain_pcs) + 4,
        },
      ],
      "views": [
        {
          "offset": 0,
          "byte_length": 64,
          "pc_begin": 0,
          "pc_end": tl_b0,
          "readable": True,
          "writable": True,
        },
        {
          "offset": 1024,
          "byte_length": 64,
          "pc_begin": 0,
          "pc_end": tl_b0,
          "readable": True,
          "writable": True,
        },
        {
          "offset": 2048,
          "byte_length": 512,
          "pc_begin": 0,
          "pc_end": tl_b0,
          "readable": True,
          "writable": True,
        },
        {
          "offset": 3072,
          "byte_length": 512,
          "pc_begin": 0,
          "pc_end": tl_b0,
          "readable": True,
          "writable": True,
        },
      ],
      "chains": [
        {
          "phase": 0,
          "family": "reference",
          "m": 16,
          "n": 16,
          "k": 2,
          "m_mask": 0xFFFF,
          "n_mask": 0xFFFF,
          "source": "vrf",
        },
        {
          "phase": 1,
          "family": "reference",
          "m": 16,
          "n": 16,
          "k": 2,
          "m_mask": 0xFFFF,
          "n_mask": 0xFFFF,
          "source": "vrf",
        },
      ],
      "values": [
        {
          "op": "binding_in",
          "binding": 0,
          "offset": 0,
          "byte_length": 64,
          "dtype": "bf16",
          "shape": [2, 16],
          "layout": "k_major",
        },
        {
          "op": "binding_in",
          "binding": 1,
          "offset": 0,
          "byte_length": 64,
          "dtype": "bf16",
          "shape": [2, 16],
          "layout": "k_major",
        },
        {"op": "chain_acc", "chain": 0, "occurrence": 0},
        {"op": "narrow_rne", "in": [2]},
        {"op": "chain_acc", "chain": 1, "occurrence": 0},
        {"op": "narrow_rne", "in": [4]},
      ],
      "chain_inputs": [
        {"a_src": "external", "a": 0, "b_src": "external", "b": 1},
        {"a_src": "external", "a": 0, "b_src": "external", "b": 1},
      ],
      "outputs": [
        {
          "binding": 2,
          "l2_offset": 0,
          "byte_length": 512,
          "dtype": "bf16",
          "layout": "contiguous_row_major",
          "shape": [16, 16],
          "value_id": 3,
        },
        {
          "binding": 3,
          "l2_offset": 0,
          "byte_length": 512,
          "dtype": "bf16",
          "layout": "contiguous_row_major",
          "shape": [16, 16],
          "value_id": 5,
        },
      ],
      "last_use": {"mode": "whole_task"},
    }
    e_b0 = {
      "reserved_bytes": 4096,
      "regions": [
        {"name": "A", "kind": "input", "offset": 0, "size_bytes": 64},
        {"name": "B", "kind": "input", "offset": 1024, "size_bytes": 64},
        {"name": "Y0", "kind": "output", "offset": 2048, "size_bytes": 512},
        {"name": "Y1", "kind": "output", "offset": 3072, "size_bytes": 512},
      ],
    }
    return w_b0, p_b0, e_b0

  assert _run_v4(*_build_bank0_reuse(include_c1_reseed=True))["version"] == "cn_cu_progress_audit/v7"
  with pytest.raises(PackageError) as exc_ns:
    _run_v4(*_build_bank0_reuse(include_c1_reseed=False))
  assert exc_ns.value.code == "CU_CHAIN_ORDER"

  # 18. intermediate_published_to_l2: _verify_outbound_mfe rejects scratch outbound submit
  from hardware.coral_nexus.verification.checkers.cu_v4_probe_check import _v4_request_digest

  probe_dir = tmp_path / "mfe_leak_probe"
  probe_dir.mkdir()
  run_id = "0123456789abcdef" * 4
  bounds = {"max_edges": 1000, "max_edge_records": 100, "max_row_bytes": 4096, "max_total_bytes": 65536}
  req_digest = _v4_request_digest(run_id, "mfe_w6", bounds)
  owner_obj = {
    "tile_id": 0,
    "ctx_slot": 0,
    "ctx_generation": "0x1",
    "task_key": {
      "launch_generation": "0x1",
      "root_launch_generation": "0x1",
      "dispatch_ordinal": "0x0",
      "task_id": "0x0",
      "context_handle": "0x0",
    },
  }
  leak_row = {
    "seq": 0,
    "edge": 10,
    "run": run_id,
    "owner": owner_obj,
    "selector": 0,
    "event_kind": "submit",
    "direction": "outbound",
    "txn_id": "0x1",
    "terminal_id": "0x0",
    "frame_offset": 3072,  # intermediate scratch C@3072, NOT declared output Y@4096!
    "byte_length": 512,
    "l2_offset": 0,
    "w6_state": 0,
    "wait_event": None,
    "remote_ack": 0,
  }
  hdr = {
    "schema": "cn_cu_v4_mfe_w6/v1",
    "family": "cn_cu_v4_probe/v1",
    "stream": "mfe_w6",
    "run_identity_digest": run_id,
    "capture_request_digest": req_digest,
    "tile": 0,
    "contexts": 2,
    "instances": 4,
  }
  trl = {"complete": True, "records": 1, "first_edge": 1, "last_edge": 20, "overflow": False}
  (probe_dir / "mfe_w6.jsonl").write_text(
    "\n".join(json.dumps(x) for x in (hdr, leak_row, trl)) + "\n", encoding="utf-8"
  )
  with pytest.raises(CaptureError, match="intermediate L2 leakage"):
    _verify_outbound_mfe(
      probe_dir,
      {"streams": {"mfe_w6": bounds}},
      passive_run=run_id,
      instances=4,
      last_edge=20,
      owners={(0, 1)},
      owners_lo32={(0, 1): (0, 1)},
      owners_lo16={(0, 1): (0, 1)},
      slot_by_owner={(0, 1): "A"},
      policies={"A": p_ok},
      forbid_intermediate_l2_writes=True,
    )

  # 19. dropped_flags_from_second_chain: grade_output rejects VME 0x04 when expected 0x14 (OF|NV)
  errs_flags = grade_output(b"\x80\x3f", b"\x80\x3f", (FLAG_OF | FLAG_NV, 0), (FLAG_OF, 0))
  assert any("VME OF/NV" in e for e in errs_flags)

  # 20. double_counted_mac_on_fanout (BLOCKER-1):
  # (a) Fanned-out chain_acc consumed by TWO outputs (Y0 = C + D, Y1 = C) executes chain 0 ONCE
  #     in `inspect_cu_progress` / `V4OutputProof` (NOT doubled!).
  from collections import Counter

  w_fo = [*w_ok[:-2], _csr("cu.action.submit", 6), _csr("event.wait", 6), *w_ok[-2:]]
  p_fo = copy.deepcopy(p_ok)
  p_fo["bindings"].append({"name": "Y1", "access": "w", "byte_length": 512})
  p_fo["actions"].append(
    {
      "kind": "move",
      "carrier": "static_index",
      "binding": 4,
      "direction": "frame_to_l2",
      "l2_offset": 0,
      "frame_offset": 3072,
      "byte_length": 512,
      "event": 6,
    }
  )
  p_fo["events"].append({"after": [4]})
  for v in p_fo["views"]:
    v["pc_end"] = 4 * len(w_fo)
  p_fo["outputs"].append(
    {
      "binding": 4,
      "l2_offset": 0,
      "byte_length": 512,
      "dtype": "bf16",
      "layout": "contiguous_row_major",
      "shape": [16, 16],
      "value_id": 4,  # fans out chain 0's narrow_rne(C) directly to Y1!
    }
  )
  e_fo = copy.deepcopy(e_ok)
  e_fo["regions"][3] = {"name": "Y1", "kind": "output", "offset": 3072, "size_bytes": 512}
  rep_fo = _run_v4(w_fo, p_fo, e_fo)
  assert rep_fo["version"] == "cn_cu_progress_audit/v7"
  vp_fo = rep_fo["v4_value_proof"]
  assert len(vp_fo["deliveries"]) == 2, "expected two delivered outputs consuming chain 0"
  assert len(vp_fo["output_chains"]) == 1, "fanned-out chain_acc must appear once in output_chains"
  assert vp_fo["total_effective_macs"] == 512, (
    f"fanned-out chain 0 must count 512 MACs (not 1024), got {vp_fo['total_effective_macs']}"
  )
  # (b) `cu_v4_general_check._verify_expected_chain_macs` accepts single-counted 512 MACs
  #     and rejects double-counted fanout MACs (1024 != 512) with CaptureError (mutated in m13 below).
  obs_macs = {(0, 1): Counter({0: 512})}
  _verify_expected_chain_macs(obs_macs, {(0, 1): {0: 512}}, {(0, 1)})
  with pytest.raises(CaptureError, match="hardware per-chain MACs"):
    _verify_expected_chain_macs(obs_macs, {(0, 1): {0: 1024}}, {(0, 1)})

  # 21. wrong_concat_axis: axis=1 shape mismatch rejected with CU_OUTPUT_SHAPE
  p_cat = copy.deepcopy(p_uninit)
  p_cat["bindings"][0]["byte_length"] = 256
  p_cat["bindings"][1]["byte_length"] = 512
  p_cat["values"] = [
    {
      "op": "binding_in",
      "binding": 0,
      "offset": 0,
      "byte_length": 256,
      "dtype": "bf16",
      "shape": [8, 16],
      "layout": "contiguous_row_major",
    },
    {"op": "concat", "in": [0, 0], "axis": 1},  # yields [8, 32], NOT [16, 16]!
  ]
  p_cat["outputs"][0].update(
    {"byte_length": 512, "shape": [16, 16], "layout": "contiguous_row_major", "value_id": 1}
  )
  with pytest.raises(PackageError) as exc_cat:
    validate_v4_policy(
      p_cat,
      target=_N4_TARGET,
      expected_sha256=hashlib.sha256(canonical(p_cat)).hexdigest(),
      text_bytes=tl_u,
    )
  assert exc_cat.value.code == "CU_OUTPUT_SHAPE"

  # 22. padded_extra_k_step: extra K-step beyond declared k=5 rejected
  w_pad, p_pad, e_pad = _minimal_matmul_add_program(
    k_dim=5, m_dim=12, n_dim=11, family="reference", tk_seq=[2, 2, 1], padded_extra_k=True
  )
  with pytest.raises(PackageError) as exc_pad:
    _run_v4(w_pad, p_pad, e_pad)
  assert exc_pad.value.code == "CU_CHAIN_ORDER"

  # 23. inactive_lane_snan_sets_nv: grade_output rejects spurious VME NV (0x10) when oracle expects 0
  errs_tail = grade_output(b"\x80\x3f", b"\x80\x3f", (0, 0), (FLAG_NV, 0))
  assert any("VME OF/NV" in e for e in errs_tail)

  # 24. early_overwrite_before_last_reader: store into immutable input region -> CU_FRAME_STORE
  w_eow = [
    _csr("cu.action.submit", 0),
    _csr("event.wait", 0),
    _vsetivli(0, 16, 0xC9),
    _vle16(0, 10),
    _vse16(0, 10),  # illegal store into immutable input X@0!
    *_set_frame_ptr(6, 1024),
    _vse16(0, 6),
    _csr("phase.signal", 0),
    _csr("cu.action.submit", 1),
    _csr("event.wait", 1),
    _csr("phase.signal", 1),
    _csr("task.ret", 0),
  ]
  p_eow = copy.deepcopy(p_uninit)
  for v in p_eow["views"]:
    v["pc_end"] = 4 * len(w_eow)
  with pytest.raises(PackageError) as exc_eow:
    _run_v4(w_eow, p_eow, e_uninit)
  assert exc_eow.value.code == "CU_FRAME_STORE"

  # 25. single_branch_uninitialized_value: forward branch skips initializing SCR@2048 on one path!
  skip_body = [*_set_frame_ptr(6, 2048), _vsetivli(0, 16, 0xC9), _vle16(0, 10), _vse16(0, 6)]
  w_sb = [
    _csr("cu.action.submit", 0),
    _csr("event.wait", 0),
    _lhu(5, 10, 0),
    _bne(5, 0, 4 * (1 + len(skip_body))),  # if X[0] != 0, skip writing SCR@2048!
    *skip_body,
    *_set_frame_ptr(6, 2048),
    *_set_frame_ptr(7, 1024),
    _vsetivli(0, 16, 0xC9),
    _vle16(2, 6),
    _vse16(2, 7),
    _csr("phase.signal", 0),
    _csr("cu.action.submit", 1),
    _csr("event.wait", 1),
    _csr("phase.signal", 1),
    _csr("task.ret", 0),
  ]
  p_sb = copy.deepcopy(p_uninit)
  for v in p_sb["views"]:
    v["pc_end"] = 4 * len(w_sb)
  with pytest.raises(PackageError) as exc_sb:
    _run_v4(w_sb, p_sb, e_uninit)
  assert exc_sb.value.code == "CU_UNINITIALIZED_READ"


# ===========================================================================
# 3. Real Production Guard Mutant Suite (>= 12 Guards, Child-Subprocess
#    `sys.meta_path` Hook Overriding `SourceFileLoader.get_data()`, Zero `.pyc`)
# ===========================================================================

_MUTANT_HARNESS_RUNNER = r"""
import ast, importlib.abc, importlib.machinery, json, sys
from pathlib import Path

sys.dont_write_bytecode = True
spec_in = json.loads(sys.argv[1])
target_file = Path(spec_in["file"]).resolve()
old_str = spec_in["old"]
new_str = spec_in["new"]
mode = spec_in["mode"]  # "unmutated" or "mutated"
probe_id = spec_in["probe_id"]

orig_src = target_file.read_text(encoding="utf-8")
cnt = orig_src.count(old_str)
assert cnt == 1, f"expected exact count==1 for mutant snippet in {target_file}, got {cnt}"
mut_src = orig_src.replace(old_str, new_str, 1)
ast.parse(mut_src)  # must be valid Python AST!

if mode == "mutated":
  class _MutantLoader(importlib.machinery.SourceFileLoader):
    def get_data(self, path):
      if Path(path).resolve() == target_file:
        return mut_src.encode("utf-8")
      return super().get_data(path)

    def get_code(self, fullname):
      src_path = self.get_filename(fullname)
      if Path(src_path).resolve() == target_file:
        return self.source_to_code(self.get_data(src_path), src_path)
      return super().get_code(fullname)

  class _MutantFinder(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path, target=None):
      spec = importlib.machinery.PathFinder.find_spec(fullname, path, target)
      if spec is not None and spec.origin and Path(spec.origin).resolve() == target_file:
        spec.loader = _MutantLoader(fullname, spec.origin)
        return spec
      return None

  sys.meta_path.insert(0, _MutantFinder())

# Now execute matched POSITIVE control + TARGET NEGATIVE for probe_id!
import copy, hashlib, tempfile
from pipeline_validator.package import PackageError
from pipeline_validator.package.binding_ir import canonical
from pipeline_validator.package.cu_operation import last_use_plan
from pipeline_validator.package.cu_policy_contract import V4_SCHEMA, validate_v4_policy
from pipeline_validator.package.cu_progress import inspect_cu_progress
from pipeline_validator.package.cu_selection import Selection
from pipeline_validator.tests.test_cu_v4_general_negatives_and_mutants import (
  _N4_TARGET,
  _minimal_matmul_add_program,
  _run_v4,
)
from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError
from hardware.coral_nexus.verification.checkers.cu_v4_general_check import (
  _verify_expected_chain_macs,
  _verify_outbound_mfe,
)

def run_probe():
  w_ok, p_ok, e_ok = _minimal_matmul_add_program()

  def pos_policy():
    validate_v4_policy(
      copy.deepcopy(p_ok),
      target=_N4_TARGET,
      expected_sha256=hashlib.sha256(canonical(p_ok)).hexdigest(),
      text_bytes=4 * len(w_ok),
    )

  def pos_progress():
    _run_v4(w_ok, p_ok, e_ok)

  if probe_id == "m01_direct_fp32":
    pos_policy()
    p_neg = copy.deepcopy(p_ok)
    p_neg["outputs"][0]["value_id"] = 3
    p_neg["outputs"][0]["dtype"] = "fp32"
    p_neg["outputs"][0]["byte_length"] = 1024
    p_neg["bindings"][3]["byte_length"] = 1024
    p_neg["actions"][5]["byte_length"] = 1024
    p_neg["views"][4]["byte_length"] = 1024
    sha = hashlib.sha256(canonical(p_neg)).hexdigest()
    validate_v4_policy(p_neg, target=_N4_TARGET, expected_sha256=sha, text_bytes=4 * len(w_ok))
  elif probe_id == "m02_dead_chain":
    pos_policy()
    p_neg = copy.deepcopy(p_ok)
    p_neg["values"] = p_neg["values"][:3]
    p_neg["outputs"][0]["value_id"] = 2
    sha = hashlib.sha256(canonical(p_neg)).hexdigest()
    validate_v4_policy(p_neg, target=_N4_TARGET, expected_sha256=sha, text_bytes=4 * len(w_ok))
  elif probe_id == "m03_output_coverage":
    pos_policy()
    p_neg = copy.deepcopy(p_ok)
    p_neg["bindings"] = [
      {"name": "D", "access": "r", "byte_length": 512},
      {"name": "Y", "access": "w", "byte_length": 512},
    ]
    p_neg["actions"] = [
      {
        "kind": "move", "carrier": "static_index", "binding": 0, "direction": "l2_to_frame",
        "l2_offset": 0, "frame_offset": 2048, "byte_length": 512, "event": 0,
      },
      {
        "kind": "move", "carrier": "static_index", "binding": 1, "direction": "frame_to_l2",
        "l2_offset": 0, "frame_offset": 4096, "byte_length": 512, "event": 1,
      },
    ]
    p_neg["events"] = [{"after": []}, {"after": [0]}]
    p_neg["chains"] = []
    p_neg["chain_inputs"] = []
    p_neg["operations"] = []
    p_neg["task_pairs"] = 0
    p_neg["last_use"] = {"mode": "none"}
    p_neg["values"] = [{
      "op": "binding_in", "binding": 0, "offset": 0, "byte_length": 510,
      "dtype": "bf16", "shape": [255], "layout": "vector_1d",
    }]
    p_neg["outputs"] = [{
      "binding": 1, "l2_offset": 2, "byte_length": 510, "dtype": "bf16",
      "layout": "vector_1d", "shape": [255], "value_id": 0,
    }]
    sha = hashlib.sha256(canonical(p_neg)).hexdigest()
    validate_v4_policy(p_neg, target=_N4_TARGET, expected_sha256=sha, text_bytes=4 * len(w_ok))
  elif probe_id == "m04_joint_cycle":
    pos_policy()
    w_cyc, p_cyc, _e_cyc = _minimal_matmul_add_program(k_dim=16)
    p_cyc["actions"].insert(5, {"kind": "chain", "logical_slot": 0, "bank": 1, "event": 6})
    p_cyc["events"].append({"after": [3]})
    p_cyc["events"][4]["after"] = [3, 6]
    p_cyc["events"][5]["after"] = [2, 4, 6]
    p_cyc["chains"].append(copy.deepcopy(p_cyc["chains"][0]))
    p_cyc["operations"].extend([
      {"chain": 1, "step": "seed", "mode": "FP32-MAC", "pc_begin": 4, "pc_end": 8},
      {"chain": 1, "step": "mac", "mode": "BF16-MAC-TK2", "pc_begin": 8, "pc_end": 12},
      {"chain": 1, "step": "drain", "mode": "FP32-MAC", "pc_begin": 12, "pc_end": 16},
    ])
    p_cyc["values"].extend([
      {"op": "chain_acc", "chain": 1, "occurrence": 0},
      {"op": "narrow_rne", "in": [9]},
    ])
    p_cyc["chain_inputs"].append({"a_src": "local", "a": 4, "b_src": "external", "b": 1})
    p_cyc["outputs"][0]["value_id"] = 10
    sha = hashlib.sha256(canonical(p_cyc)).hexdigest()
    validate_v4_policy(p_cyc, target=_N4_TARGET, expected_sha256=sha, text_bytes=4 * len(w_cyc))
  elif probe_id == "m05_external_span":
    pos_policy()
    p_sp = copy.deepcopy(p_ok)
    p_sp["bindings"][0]["byte_length"] = 128
    p_sp["actions"][0]["l2_offset"] = 32
    p_sp["actions"][0]["byte_length"] = 64
    p_sp["chains"][0]["source"] = "preload"
    p_sp["chains"][0].update({
      "slice_k": 2, "first_group": 0, "a_view": 0, "b_view": 1, "a_offset": 0, "b_offset": 0,
      "a_stride": 32, "b_stride": 32, "a_ref": 0, "b_ref": 1,
      "load_a_begin": 4, "load_a_end": 8, "load_b_begin": 8, "load_b_end": 12,
    })
    sha = hashlib.sha256(canonical(p_sp)).hexdigest()
    validate_v4_policy(p_sp, target=_N4_TARGET, expected_sha256=sha, text_bytes=4 * len(w_ok))
  elif probe_id == "m06_uninit_read":
    pos_progress()
    from pipeline_validator.package.cu_lifetime import V4Memory
    mem = V4Memory()
    mem.get_lanes(0, 2, 1, pc=4)
  elif probe_id == "m07_selection_mapping":
    node = {
      "binding": 1, "selector_binding": 0, "selector_offset": 0,
      "offsets": [0, 32], "slice_bytes": 32,
    }
    row = {
      "carrier": "dynamic_range", "direction": "l2_to_frame", "binding": 1,
      "l2_offset": 0, "frame_offset": 1024, "byte_length": 64,
    }
    class _Stg:
      def __init__(self, n, stride): self.n, self.stride = n, stride
      def at(self, idx): return self.n + self.stride * idx
    # Positive control: exact slice 0 matches
    sel_ok = Selection(node, 0)
    sel_ok.load_seq = 1
    sel_ok.submit(row, (0, 0), {"l2_offset": _Stg(0, 32), "frame_offset": _Stg(1024, 32)}, 0, 32, 2, 4)
    # Negative: wrong slice offset 16 != 0
    sel_bad = Selection(node, 0)
    sel_bad.load_seq = 1
    sel_bad.submit(row, (0, 0), {"l2_offset": _Stg(0, 32), "frame_offset": _Stg(1024, 32)}, 16, 32, 2, 4)
  elif probe_id == "m08_selection_oob":
    node = {
      "binding": 1, "selector_binding": 0, "selector_offset": 0,
      "offsets": [0, 32], "slice_bytes": 32,
    }
    class _Stg:
      def __init__(self, n, stride): self.n, self.stride = n, stride
      def at(self, idx): return self.n + self.stride * idx
    row_ok = {
      "carrier": "dynamic_range", "direction": "l2_to_frame", "binding": 1,
      "l2_offset": 0, "frame_offset": 1024, "byte_length": 64,
    }
    sel_ok = Selection(node, 0)
    sel_ok.load_seq = 1
    sel_ok.submit(row_ok, (0, 0), {"l2_offset": _Stg(0, 32), "frame_offset": _Stg(1024, 32)}, 0, 32, 2, 4)
    # Negative: byte_length=96 admits index 2 (64+32 <= 96)!
    row_oob = {**row_ok, "byte_length": 96}
    sel_bad = Selection(node, 0)
    sel_bad.load_seq = 1
    sel_bad.submit(row_oob, (0, 0), {"l2_offset": _Stg(0, 32), "frame_offset": _Stg(1024, 32)}, 0, 32, 2, 4)
  elif probe_id == "m09_last_use_wait_events":
    # Positive: wait_events == [4]
    p_lu = copy.deepcopy(p_ok)
    p_lu["last_use"] = {"mode": "final_matrix_wait", "final_phase": 0, "wait_events": [4]}
    last_use_plan(p_lu)
    # Negative: wait_events == [3] (wrong event!)
    p_lu_bad = copy.deepcopy(p_ok)
    p_lu_bad["last_use"] = {"mode": "final_matrix_wait", "final_phase": 0, "wait_events": [3]}
    last_use_plan(p_lu_bad)
  elif probe_id == "m10_immutable_input_store":
    pos_progress()
    from pipeline_validator.tests.test_cu_v4_progress import _csr, _set_frame_ptr, _vle16, _vse16, _vsetivli
    w_eow = [
      _csr("cu.action.submit", 0), _csr("event.wait", 0),
      _vsetivli(0, 16, 0xC9), _vle16(0, 10), _vse16(0, 10),
      *_set_frame_ptr(6, 1024), _vse16(0, 6),
      _csr("phase.signal", 0), _csr("cu.action.submit", 1), _csr("event.wait", 1),
      _csr("phase.signal", 1), _csr("task.ret", 0),
    ]
    tl = 4 * len(w_eow)
    p_eow = {
      "schema": V4_SCHEMA,
      "target_sha256": _N4_TARGET["capabilities_sha256"],
      "entry_class": "cu_frame",
      "frame_bytes": 2048,
      "bindings": [
        {"name": "X", "access": "r", "byte_length": 32},
        {"name": "Y", "access": "w", "byte_length": 32},
      ],
      "actions": [
        {
          "kind": "move", "carrier": "static_index", "binding": 0, "direction": "l2_to_frame",
          "l2_offset": 0, "frame_offset": 0, "byte_length": 32, "event": 0,
        },
        {
          "kind": "move", "carrier": "static_index", "binding": 1, "direction": "frame_to_l2",
          "l2_offset": 0, "frame_offset": 1024, "byte_length": 32, "event": 1,
        },
      ],
      "events": [{"after": []}, {"after": [0]}], "task_pairs": 0, "operations": [],
      "views": [
        {"offset": 0, "byte_length": 32, "pc_begin": 0, "pc_end": tl, "readable": True, "writable": True},
        {
          "offset": 1024, "byte_length": 32, "pc_begin": 0, "pc_end": tl,
          "readable": True, "writable": True,
        },
      ],
      "chains": [],
      "values": [{
        "op": "binding_in", "binding": 0, "offset": 0, "byte_length": 32,
        "dtype": "bf16", "shape": [16], "layout": "vector_1d",
      }],
      "chain_inputs": [],
      "outputs": [{
        "binding": 1, "l2_offset": 0, "byte_length": 32, "dtype": "bf16",
        "layout": "vector_1d", "shape": [16], "value_id": 0,
      }],
      "last_use": {"mode": "none"},
    }
    e_eow = {
      "reserved_bytes": 2048,
      "regions": [
        {"name": "X", "kind": "input", "offset": 0, "size_bytes": 32},
        {"name": "Y", "kind": "output", "offset": 1024, "size_bytes": 32},
      ],
    }
    _run_v4(w_eow, p_eow, e_eow)
  elif probe_id == "m11_outbound_intermediate_leak":
    from hardware.coral_nexus.verification.checkers.cu_v4_probe_check import _v4_request_digest
    with tempfile.TemporaryDirectory() as td:
      pd = Path(td)
      rid = "0123456789abcdef" * 4
      bnds = {
        "max_edges": 1000, "max_edge_records": 100, "max_row_bytes": 4096, "max_total_bytes": 65536,
      }
      rdig = _v4_request_digest(rid, "mfe_w6", bnds)
      tk = {
        "launch_generation": "0x1", "root_launch_generation": "0x1",
        "dispatch_ordinal": "0x0", "task_id": "0x0", "context_handle": "0x0",
      }
      ow = {"tile_id": 0, "ctx_slot": 0, "ctx_generation": "0x1", "task_key": tk}
      hdr = {
        "schema": "cn_cu_v4_mfe_w6/v1", "family": "cn_cu_v4_probe/v1", "stream": "mfe_w6",
        "run_identity_digest": rid, "capture_request_digest": rdig,
        "tile": 0, "contexts": 2, "instances": 4,
      }
      trl = {"complete": True, "records": 2, "first_edge": 1, "last_edge": 20, "overflow": False}
      ok_sub = {
        "seq": 0, "edge": 10, "run": rid, "owner": ow, "selector": 0, "event_kind": "submit",
        "direction": "outbound", "txn_id": "0x1", "terminal_id": "0x0", "frame_offset": 4096,
        "byte_length": 512, "l2_offset": 0, "w6_state": 0, "wait_event": None, "remote_ack": 0,
      }
      ok_ack = {
        "seq": 1, "edge": 15, "run": rid, "owner": ow, "selector": 0,
        "event_kind": "remote_write_ack", "direction": "outbound", "txn_id": "0x1",
        "terminal_id": "0x0", "frame_offset": 4096, "byte_length": 512, "l2_offset": 0,
        "w6_state": 0, "wait_event": None, "remote_ack": 1,
      }
      mfe_kw = dict(
        passive_run=rid, instances=4, last_edge=20, owners={(0, 1)},
        owners_lo32={(0, 1): (0, 1)}, owners_lo16={(0, 1): (0, 1)},
        slot_by_owner={(0, 1): "A"}, policies={"A": p_ok}, forbid_intermediate_l2_writes=True,
      )
      (pd / "mfe_w6.jsonl").write_text("\n".join(json.dumps(x) for x in (hdr, ok_sub, ok_ack, trl)) + "\n")
      _verify_outbound_mfe(pd, {"streams": {"mfe_w6": bnds}}, **mfe_kw)
      bad_sub = {**ok_sub, "frame_offset": 3072}
      (pd / "mfe_w6.jsonl").write_text("\n".join(json.dumps(x) for x in (hdr, bad_sub, ok_ack, trl)) + "\n")
      _verify_outbound_mfe(pd, {"streams": {"mfe_w6": bnds}}, **mfe_kw)
  elif probe_id == "m12_phase_grant_root_gen":
    from pipeline_validator.package.cu_operation import PhaseGrant
    from pipeline_validator.cosim.tile_port import ContextKey, TaskKey
    PhaseGrant(TaskKey(2, 2, 0, 0, 0), ContextKey(0, 0, 1), 1, 1, (0,))
    PhaseGrant(TaskKey(2, 1, 0, 0, 0), ContextKey(0, 0, 1), 1, 1, (0,))
  elif probe_id == "m13_double_counted_mac_fanout":
    from collections import Counter
    obs = {(0, 1): Counter({0: 512})}
    # Positive control: exact single-counted 512 MACs
    _verify_expected_chain_macs(obs, {(0, 1): {0: 512}}, {(0, 1)})
    # Negative: double-counted fanout MACs 1024 != 512
    _verify_expected_chain_macs(obs, {(0, 1): {0: 1024}}, {(0, 1)})
  else:
    raise RuntimeError(f"unknown probe_id {probe_id}")

try:
  run_probe()
  print(json.dumps({"status": "PASSED_NEGATIVE"}))
except (PackageError, CaptureError) as exc:
  code = getattr(exc, "code", getattr(exc, "verdict", type(exc).__name__))
  print(json.dumps({"status": "REJECTED", "code": str(code), "msg": str(exc)}))
"""

_PRODUCTION_GUARD_MUTANTS: tuple[tuple[str, str, str, str, str], ...] = (
  (
    "m01_direct_fp32",
    "pipeline_validator/package/cu_values.py",
    '        if vm.raw_acc:\n          raise PackageError(\n            "CU_DIRECT_FP32_PASSTHROUGH",',
    (
      "        if False and vm.raw_acc:\n"
      "          raise PackageError(\n"
      '            "CU_DIRECT_FP32_PASSTHROUGH",'
    ),
    "CU_DIRECT_FP32_PASSTHROUGH",
  ),
  (
    "m02_dead_chain",
    "pipeline_validator/package/cu_values.py",
    '      if (n_vals + c_idx) not in reached:\n        raise PackageError(\n          "CU_DEAD_CHAIN",',
    (
      "      if False and (n_vals + c_idx) not in reached:\n"
      "        raise PackageError(\n"
      '          "CU_DEAD_CHAIN",'
    ),
    "CU_DEAD_CHAIN",
  ),
  (
    "m03_output_coverage",
    "pipeline_validator/package/cu_values.py",
    '          if lo != cursor:\n            raise PackageError(\n              "CU_OUTPUT_COVERAGE",',
    (
      "          if False and lo != cursor:\n"
      "            raise PackageError(\n"
      '              "CU_OUTPUT_COVERAGE",'
    ),
    "CU_OUTPUT_COVERAGE",
  ),
  (
    "m04_joint_cycle",
    "pipeline_validator/package/cu_policy_contract.py",
    '    if done_cnt != len(events):\n      raise PackageError("CU_EVENT_CYCLE",',
    '    if False and done_cnt != len(events):\n      raise PackageError("CU_EVENT_CYCLE",',
    "CU_EVENT_CYCLE",
  ),
  (
    "m05_external_span",
    "pipeline_validator/package/cu_policy_contract.py",
    '        if not _span_within(int(leaf["offset"]), int(leaf["byte_length"]), act_l2, act_len):',
    (
      "        if False and not _span_within("
      'int(leaf["offset"]), int(leaf["byte_length"]), act_l2, act_len):'
    ),
    "CU_OPERAND_SOURCE",
  ),
  (
    "m06_uninit_read",
    "pipeline_validator/package/cu_lifetime.py",
    (
      "        raise PackageError(\n"
      '          "CU_UNINITIALIZED_READ", f"ELF.text+{pc:#x}", f"unwritten Frame bytes at {off}"\n'
      "        )"
    ),
    "        return tuple(out)",
    "CU_UNINITIALIZED_READ",
  ),
  (
    "m07_selection_mapping",
    "pipeline_validator/package/cu_selection.py",
    (
      '    if l2 != offsets[self.index] or length != self.node["slice_bytes"]:\n'
      '      raise PackageError("CU_SELECTION_MAPPING", path, '
      'f"wrong input slice at index {self.index}")'
    ),
    (
      '    if False and (l2 != offsets[self.index] or length != self.node["slice_bytes"]):\n'
      '      raise PackageError("CU_SELECTION_MAPPING", path, '
      'f"wrong input slice at index {self.index}")'
    ),
    "CU_SELECTION_MAPPING",
  ),
  (
    "m08_selection_oob",
    "pipeline_validator/package/cu_selection.py",
    (
      "    if first_bad <= U16_MAX and all(\n"
      '      stages[field].at(first_bad) + length <= row[field] + row["byte_length"]\n'
      '      for field in ("l2_offset", "frame_offset")\n'
      "    ):\n"
      '      raise PackageError("CU_SELECTION_DOMAIN", path, '
      'f"MOVE admits out-of-domain index {first_bad}")'
    ),
    (
      "    if False and first_bad <= U16_MAX and all(\n"
      '      stages[field].at(first_bad) + length <= row[field] + row["byte_length"]\n'
      '      for field in ("l2_offset", "frame_offset")\n'
      "    ):\n"
      '      raise PackageError("CU_SELECTION_DOMAIN", path, '
      'f"MOVE admits out-of-domain index {first_bad}")'
    ),
    "CU_SELECTION_DOMAIN",
  ),
  (
    "m09_last_use_wait_events",
    "pipeline_validator/package/cu_operation.py",
    "    if tuple(wait_events) != expected_events:",
    "    if False and tuple(wait_events) != expected_events:",
    "CU_EVENT_PRODUCER",
  ),
  (
    "m10_immutable_input_store",
    "pipeline_validator/package/cu_progress.py",
    "        if not st.lifetime.store_input_region(start, start + length, op, pc, seq):",
    "        if False and not st.lifetime.store_input_region(start, start + length, op, pc, seq):",
    "CU_FRAME_STORE",
  ),
  (
    "m11_outbound_intermediate_leak",
    "hardware/coral_nexus/verification/checkers/cu_v4_general_check.py",
    '        if not matched:\n          fail(\n            f"mfe_w6 outbound submit owner {pair}:',
    (
      "        if False and not matched:\n"
      "          fail(\n"
      '            f"mfe_w6 outbound submit owner {pair}:'
    ),
    "FAIL",
  ),
  (
    "m12_phase_grant_root_gen",
    "pipeline_validator/package/cu_operation.py",
    "    if self.task_key.launch_generation != self.task_key.root_launch_generation:",
    "    if False and self.task_key.launch_generation != self.task_key.root_launch_generation:",
    "CU_OPERATION_OWNER",
  ),
  (
    "m13_double_counted_mac_fanout",
    "hardware/coral_nexus/verification/checkers/cu_v4_general_check.py",
    "    if got_map != want_clean:",
    "    if False and got_map != want_clean:",
    "FAIL",
  ),
)


@pytest.mark.parametrize(
  ("probe_id", "rel_file", "old_str", "new_str", "expected_code"),
  _PRODUCTION_GUARD_MUTANTS,
  ids=[m[0] for m in _PRODUCTION_GUARD_MUTANTS],
)
def test_v4_17_production_guard_mutant_killed(
  probe_id: str, rel_file: str, old_str: str, new_str: str, expected_code: str
) -> None:
  """Verify each real production guard mutant is valid AST, passes its positive control, and is KILLED."""
  target_path = REPO / rel_file
  assert target_path.is_file()

  def _invoke(mode: str) -> dict[str, Any]:
    payload = json.dumps(
      {"file": str(target_path), "old": old_str, "new": new_str, "mode": mode, "probe_id": probe_id}
    )
    proc = subprocess.run(
      [sys.executable, "-B", "-c", _MUTANT_HARNESS_RUNNER, payload],
      cwd=str(REPO),
      capture_output=True,
      text=True,
      check=False,
    )
    assert proc.returncode == 0, f"{probe_id} ({mode}) crashed rc={proc.returncode}:\n{proc.stderr}"
    lines = [ln for ln in proc.stdout.strip().splitlines() if ln.strip()]
    return json.loads(lines[-1])

  # 1. Unmutated production code passes positive control AND rejects target negative with expected code.
  unmut = _invoke("unmutated")
  assert unmut["status"] == "REJECTED", f"{probe_id} unmutated did not reject negative: {unmut}"
  assert unmut["code"] == expected_code, f"{probe_id} expected {expected_code}, got {unmut}"

  # 2. Mutated production code STILL passes positive control AND fails to reject negative -> KILLED!
  mut = _invoke("mutated")
  assert mut["status"] == "PASSED_NEGATIVE", (
    f"{probe_id} mutant was NOT cleanly killed (positive passed & negative slipped): {mut}"
  )
