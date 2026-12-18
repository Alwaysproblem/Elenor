"""Comprehensive V4-04 machine-word verification suite for cn_cu_progress_audit/v7.

Tests path-sensitive replay, P1-01 dynamic two-order execution on one ELF, nested loops,
signed stride/lui handling, V4Memory cell alignment & half-cell overwrite invariants,
V4FrameLifetime input repurposing (including forward-branch bypass resistance & pc_begin > 0),
V4Selection binding_select & out-of-domain guards, general RVV integer widening without
ReLU hardcoding, RVV 1.0 overlap checks, Ex1/Ex4/Ex5 (VRF + local PRELOAD + WAR locks),
3-block L/M/D with independent first_group, six_chain shared dynamic_range MOVE, N=1 dual-bank
without selector, 12x11x5 tail geometry, last_use lockouts, deadlock/self-lock controls,
version isolation, and O(1) U32 K bounds.
"""

from __future__ import annotations

import json
import struct
from copy import deepcopy
from typing import Any

import pytest
import yaml

from pipeline_validator.package.binding_ir import H, PackageError, mode_tables
from pipeline_validator.package.cu_policy_contract import V4_SCHEMA, require_v4_interface
from pipeline_validator.package.cu_progress import V4_VERSION, audit_cu_progress

# ---------------------------------------------------------------------------
# Independent RV32I + RVV + Zvt + Nexus CSR encoders
# ---------------------------------------------------------------------------

_CSRS: dict[str, int] = {
  **{
    r["name"]: int(r["address"])
    for r in json.loads((H / "protocol/generated/cn_layout.json").read_bytes())["csr"]
  },
  **{
    k: int(v, 16)
    for k, v in json.loads((H / "protocol/cu_carriers_known_vectors_v1.json").read_bytes())[
      "expected_addresses"
    ].items()
  },
  **(lambda v: {v["csr"]: int(v["address"])})(
    json.loads((H / "protocol/cu_operation_known_vectors_v2.json").read_bytes())
  ),
}

_MODE_MAP: dict[tuple[str, str], tuple[int, int]] = {
  (fam, row["name"]): (int(row["mtype"]), int(row["vtype"]))
  for fam, tbl in mode_tables().items()
  for row in tbl["modes"]
  if row["enabled"] is True
}


def _target(name: str) -> dict[str, Any]:
  return yaml.safe_load((H / f"configs/{name}.yaml").read_bytes())


def _csr(name: str, arg: int, *, reg: bool = False) -> int:
  addr = _CSRS["nexus." + name]
  return (addr << 20) | (arg << 15) | ((1 if reg else 5) << 12) | 0x73


def _lui(rd: int, upper20: int) -> int:
  return ((upper20 & 0xFFFFF) << 12) | (rd << 7) | 0x37


def _addi(rd: int, rs: int, imm: int) -> int:
  return ((imm & 0xFFF) << 20) | (rs << 15) | (rd << 7) | 0x13


def _add(rd: int, rs1: int, rs2: int) -> int:
  return (rs2 << 20) | (rs1 << 15) | (rd << 7) | 0x33


def _xor(rd: int, rs1: int, rs2: int) -> int:
  return (rs2 << 20) | (rs1 << 15) | (4 << 12) | (rd << 7) | 0x33


def _slli(rd: int, rs1: int, shamt: int) -> int:
  return ((shamt & 31) << 20) | (rs1 << 15) | (1 << 12) | (rd << 7) | 0x13


def _lhu(rd: int, rs1: int, imm: int = 0) -> int:
  return ((imm & 0xFFF) << 20) | (rs1 << 15) | (5 << 12) | (rd << 7) | 0x03


def _sh(rs2: int, rs1: int, imm: int = 0) -> int:
  u = imm & 0xFFF
  return ((u >> 5) << 25) | (rs2 << 20) | (rs1 << 15) | (1 << 12) | ((u & 31) << 7) | 0x23


def _sw(rs2: int, rs1: int, imm: int = 0) -> int:
  u = imm & 0xFFF
  return ((u >> 5) << 25) | (rs2 << 20) | (rs1 << 15) | (2 << 12) | ((u & 31) << 7) | 0x23


def _bne(rs1: int, rs2: int, byte_delta: int) -> int:
  assert byte_delta % 2 == 0 and -4096 <= byte_delta <= 4094
  u = byte_delta & 0x1FFF
  b12 = (u >> 12) & 1
  b11 = (u >> 11) & 1
  b10_5 = (u >> 5) & 63
  b4_1 = (u >> 1) & 15
  return (
    (b12 << 31) | (b10_5 << 25) | (rs2 << 20) | (rs1 << 15) | (1 << 12) | (b4_1 << 8) | (b11 << 7) | 0x63
  )


def _vsetivli(rd: int, avl: int, vtype: int) -> int:
  return (3 << 30) | ((vtype & 0x3FF) << 20) | ((avl & 31) << 15) | (7 << 12) | (rd << 7) | 0x57


def _vle16(vd: int, rs1: int) -> int:
  return 0x02005007 | (rs1 << 15) | (vd << 7)


def _vle32(vd: int, rs1: int) -> int:
  return 0x02006007 | (rs1 << 15) | (vd << 7)


def _vse16(vs3: int, rs1: int) -> int:
  return 0x02005027 | (rs1 << 15) | (vs3 << 7)


def _vzext_vf2(vd: int, vs2: int) -> int:
  return 0x4A032057 | (vs2 << 20) | (vd << 7)


def _vsll_vi16(vd: int, vs2: int) -> int:
  return 0x96083057 | (vs2 << 20) | (vd << 7)


def _vfadd(vd: int, vs2: int, vs1: int) -> int:
  return 0x02001057 | (vs2 << 20) | (vs1 << 15) | (vd << 7)


def _vfmul(vd: int, vs2: int, vs1: int) -> int:
  return 0x92001057 | (vs2 << 20) | (vs1 << 15) | (vd << 7)


def _vfmax(vd: int, vs2: int, vs1: int) -> int:
  return 0x1A001057 | (vs2 << 20) | (vs1 << 15) | (vd << 7)


def _vfncvtbf16(vd: int, vs2: int) -> int:
  return 0x4A0E9057 | (vs2 << 20) | (vd << 7)


def _msetmtype(rs1: int, rs2: int) -> int:
  return (0x42 << 25) | (rs2 << 20) | (rs1 << 15) | (7 << 12) | 0x57


def _msettn(rs1: int) -> int:
  return (0x44 << 25) | (rs1 << 15) | (7 << 12) | 0x57


def _vtzero(mt: int = 0) -> int:
  return 0x43E06057 | ((mt & 15) << 8)


def _vtfmm(mt: int, vs2: int, vs1: int) -> int:
  return 0xF20010F7 | (vs2 << 20) | (vs1 << 15) | ((mt & 15) << 8)


def _vtmv_v_t(vd: int, rs1: int) -> int:
  return 0x43F06057 | (rs1 << 15) | (vd << 7)


def _li(rd: int, val: int) -> list[int]:
  """Load unsigned or signed 32-bit integer into rd using lui/addi."""
  if -2048 <= val <= 2047:
    return [_addi(rd, 0, val)]
  u = val & 0xFFFFFFFF
  lo = u & 0xFFF
  if lo >= 0x800:
    lo -= 0x1000
    hi = ((u - lo) >> 12) & 0xFFFFF
  else:
    hi = (u >> 12) & 0xFFFFF
  if lo == 0:
    return [_lui(rd, hi)]
  return [_lui(rd, hi), _addi(rd, rd, lo)]


def _set_frame_ptr(rd: int, offset: int) -> list[int]:
  if -2048 <= offset <= 2047:
    return [_addi(rd, 10, offset)]
  return [*_li(rd, offset), _add(rd, 10, rd)]


def _cfg_matrix(fam: str, mode_name: str, tn: int, r1: int = 28, r2: int = 29) -> list[int]:
  mtype, vtype = _MODE_MAP[(fam, mode_name)]
  return [
    _vsetivli(0, 0, 0xC9),
    *_li(r1, mtype),
    *_li(r2, vtype),
    _msetmtype(r1, r2),
    *_li(r1, tn),
    _msettn(r1),
  ]


def _pack(words: list[int]) -> bytes:
  return struct.pack(f"<{len(words)}I", *words)


def _run_v4(
  words: list[int], policy: dict[str, Any], env: dict[str, Any], target: dict[str, Any]
) -> dict[str, Any]:
  return audit_cu_progress(_pack(words), entry_offset=0, policy=policy, frame_envelope=env, target=target)


# ---------------------------------------------------------------------------
# 1. Ex1 (cu_n4_pow) + V4Memory cell alignment & half-cell overwrite checks
# ---------------------------------------------------------------------------


def _build_ex1_pow(target: dict[str, Any]) -> tuple[list[int], dict[str, Any], dict[str, Any]]:
  words: list[int] = [
    _csr("cu.action.submit", 0),
    _csr("event.wait", 0),
    *_set_frame_ptr(5, 0),  # t0 = X
    *_set_frame_ptr(6, 2048),  # t1 = wide
    _addi(7, 0, 8),  # t2 = 8
  ]
  loop_hdr = len(words)
  words.extend(
    [
      _lhu(28, 5, 0),
      _slli(28, 28, 16),
      _sw(28, 6, 0),
      _addi(5, 5, 2),
      _addi(6, 6, 4),
      _addi(7, 7, -1),
      _bne(7, 0, 4 * (loop_hdr - (len(words) + 6))),
    ]
  )
  words.extend(
    [
      _csr("phase.signal", 0),
      *_set_frame_ptr(6, 2048),
      *_set_frame_ptr(8, 1024),  # s0 = Y
      _vsetivli(0, 8, 0xD1),  # e32, m2
      _vle32(0, 6),
      _vfmul(2, 0, 0),
      _vsetivli(0, 8, 0xC8),  # e16, m1
      _vfncvtbf16(4, 2),
      _vse16(4, 8),
      _csr("cu.action.submit", 1),
      _csr("event.wait", 1),
      _csr("phase.signal", 1),
      _csr("task.ret", 0),
    ]
  )
  text_len = 4 * len(words)
  policy: dict[str, Any] = {
    "schema": V4_SCHEMA,
    "target_sha256": target["capabilities_sha256"],
    "entry_class": "cu_frame",
    "frame_bytes": 3072,
    "bindings": [
      {"name": "X", "access": "r", "byte_length": 16},
      {"name": "Y", "access": "w", "byte_length": 16},
    ],
    "actions": [
      {
        "kind": "move",
        "carrier": "static_index",
        "binding": 0,
        "direction": "l2_to_frame",
        "l2_offset": 0,
        "frame_offset": 0,
        "byte_length": 16,
        "event": 0,
      },
      {
        "kind": "move",
        "carrier": "static_index",
        "binding": 1,
        "direction": "frame_to_l2",
        "l2_offset": 0,
        "frame_offset": 1024,
        "byte_length": 16,
        "event": 1,
      },
    ],
    "events": [{"after": []}, {"after": [0]}],
    "task_pairs": 0,
    "operations": [],
    "views": [
      {
        "offset": 0,
        "byte_length": 16,
        "pc_begin": 0,
        "pc_end": text_len,
        "readable": True,
        "writable": True,
      },
      {
        "offset": 1024,
        "byte_length": 16,
        "pc_begin": 0,
        "pc_end": text_len,
        "readable": True,
        "writable": True,
      },
      {
        "offset": 2048,
        "byte_length": 32,
        "pc_begin": 0,
        "pc_end": text_len,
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
        "byte_length": 16,
        "dtype": "bf16",
        "shape": [8],
        "layout": "vector_1d",
      },
      {"op": "widen_bf16_fp32", "in": [0]},
      {"op": "fmul", "in": [1, 1]},
      {"op": "narrow_rne", "in": [2]},
    ],
    "chain_inputs": [],
    "outputs": [
      {
        "binding": 1,
        "l2_offset": 0,
        "byte_length": 16,
        "dtype": "bf16",
        "layout": "vector_1d",
        "shape": [8],
        "value_id": 3,
      }
    ],
    "last_use": {"mode": "none"},
  }
  env = {
    "reserved_bytes": 3072,
    "regions": [
      {"name": "X", "kind": "input", "offset": 0, "size_bytes": 16},
      {"name": "Y", "kind": "output", "offset": 1024, "size_bytes": 16},
      {"name": "wide", "kind": "scratch", "offset": 2048, "size_bytes": 32},
    ],
  }
  return words, policy, env


def test_ex1_pow_vector_only_and_v4_memory_cell_invariants() -> None:
  target = _target("cu_c2_n4")
  words, policy, env = _build_ex1_pow(target)
  report = _run_v4(words, policy, env, target)
  assert report["version"] == V4_VERSION
  assert report["interface_seal_sha256"] == require_v4_interface()
  assert report["path_count"] == 1
  assert report["last_use_proof"] == {"mode": "none", "post_cutpoint_phase_reachable": False}
  assert report["v4_value_proof"]["total_effective_macs"] == 0
  assert report["settled_l2_outputs"] == {"Y": [[0, 16]]}

  # Wrong FP op (vfadd instead of vfmul) -> CU_OUTPUT_ORDER
  bad_op = list(words)
  mul_idx = bad_op.index(_vfmul(2, 0, 0))
  bad_op[mul_idx] = _vfadd(2, 0, 0)
  with pytest.raises(PackageError, match="CU_OUTPUT_ORDER"):
    _run_v4(bad_op, policy, env, target)

  # Warning 1: reading 4-byte FP32 directly over 2-byte BF16 cells -> CU_DATA_PROVENANCE
  bad_width = list(words)
  vle_idx = bad_width.index(_vle32(0, 6))
  bad_width[vle_idx] = _vle32(0, 10)  # X at a0+0 is BF16 (2-byte cells), not FP32!
  p_w = deepcopy(policy)
  p_w["views"][0]["byte_length"] = 32
  env_w = deepcopy(env)
  env_w["regions"][0]["size_bytes"] = 32
  p_w["actions"][0]["byte_length"] = 32
  p_w["bindings"][0]["byte_length"] = 32
  with pytest.raises(PackageError, match="CU_DATA_PROVENANCE"):
    _run_v4(bad_width, p_w, env_w, target)

  # Warning 1: half-word lhu at offset +2 splitting a 4-byte FP32 cell -> CU_DATA_PROVENANCE
  bad_half = list(words)
  bad_half.insert(vle_idx, _lhu(29, 6, 2))
  p_h = deepcopy(policy)
  for v in p_h["views"]:
    v["pc_end"] += 4
  with pytest.raises(PackageError, match="CU_DATA_PROVENANCE"):
    _run_v4(bad_half, p_h, env, target)

  # Warning 1: partial 2-byte sh at offset +2 destroys 4-byte FP32 cell at 2048 -> CU_UNINITIALIZED_READ
  bad_part = list(words)
  bad_part.insert(vle_idx, _sh(0, 6, 2))
  with pytest.raises(PackageError, match="CU_UNINITIALIZED_READ"):
    _run_v4(bad_part, p_h, env, target)


# ---------------------------------------------------------------------------
# 2. P1-01 Dynamic Two-Order Same ELF (P->Q vs Q->P) + Nested Loops + Strides
# ---------------------------------------------------------------------------


def _build_p1_01_two_order(
  target: dict[str, Any], *, large_stride: bool = False
) -> tuple[list[int], dict[str, Any], dict[str, Any]]:
  # P at [0, 512), Q at [512, 1024) (or 4096 when large_stride=True for lui 0xFFFFF test!),
  # YP at [out_base, out_base+512), YQ at [out_base+stride, out_base+stride+512),
  # S (uint16 selector) at [sel_off, sel_off+2).
  stride = 4096 if large_stride else 512
  p_off, q_off = 0, stride
  yp_off, yq_off = 2 * stride, 3 * stride
  sel_off = 4 * stride
  frame_bytes = 4 * stride + 1024

  words: list[int] = [
    _csr("cu.action.submit", 0),  # S
    _csr("event.wait", 0),
    _csr("cu.action.submit", 1),  # P
    _csr("event.wait", 1),
    _csr("cu.action.submit", 2),  # Q
    _csr("event.wait", 2),
    *_set_frame_ptr(28, sel_off),
    _lhu(29, 28, 0),  # t4 = selector uint16
  ]
  # Forward bne t4, x0, else_arm
  bne_idx = len(words)
  words.append(0)  # placeholder
  # Then arm (S == 0 -> P then Q): in_ptr=0, out_ptr=yp_off, stride=+stride
  words.extend([*_set_frame_ptr(5, p_off), *_set_frame_ptr(6, yp_off), *_li(7, stride), _addi(31, 0, 1)])
  skip_idx = len(words)
  words.append(0)  # placeholder unconditional skip bne t6, x0, loop_outer
  else_idx = len(words)
  # Else arm (S != 0 -> Q then P): in_ptr=q_off, out_ptr=yq_off, stride=-stride (dead frame-stride at end!)
  words.extend([*_set_frame_ptr(5, q_off), *_set_frame_ptr(6, yq_off), *_li(7, -stride)])
  loop_outer_setup = len(words)
  words[bne_idx] = _bne(29, 0, 4 * (else_idx - bne_idx))
  words[skip_idx] = _bne(31, 0, 4 * (loop_outer_setup - skip_idx))

  # Outer 2-round loop wrapping inner 32-round RVV loop (16 B per stripe = 512 B per block).
  # Uses general vzext.vf2 + vsll.vi 16 + vfmul.vv + vfncvtbf16.f.f.w!
  words.append(_addi(8, 0, 2))  # s0 = 2 blocks
  outer_hdr = len(words)
  words.extend(
    [
      _addi(18, 5, 0),  # s2 = cur_in
      _addi(19, 6, 0),  # s3 = cur_out
      _addi(9, 0, 32),  # s1 = 32 stripes
    ]
  )
  inner_hdr = len(words)
  words.extend(
    [
      _vsetivli(0, 8, 0xC8),  # e16, m1
      _vle16(0, 18),  # SAME load PC crosses P and Q!
      _vsetivli(0, 8, 0xD1),  # e32, m2
      _vzext_vf2(2, 0),
      _vsll_vi16(2, 2),  # in-place vd == vs2!
      _vfmul(4, 2, 2),
      _vsetivli(0, 8, 0xC8),
      _vfncvtbf16(6, 4),
      _vse16(6, 19),  # SAME store PC crosses YP and YQ!
      _addi(18, 18, 16),
      _addi(19, 19, 16),
      _addi(9, 9, -1),
      _bne(9, 0, 4 * (inner_hdr - (len(words) + 12))),
    ]
  )
  words.extend(
    [
      _add(5, 5, 7),  # dead ptr = frame - stride on Q->P final iter!
      _add(6, 6, 7),
      _addi(8, 8, -1),
      _bne(8, 0, 4 * (outer_hdr - (len(words) + 3))),
    ]
  )
  words.extend(
    [
      _csr("phase.signal", 0),
      _csr("cu.action.submit", 3),  # YP
      _csr("event.wait", 3),
      _csr("cu.action.submit", 4),  # YQ
      _csr("event.wait", 4),
      _csr("phase.signal", 1),
      _csr("task.ret", 0),
    ]
  )

  text_len = 4 * len(words)
  policy: dict[str, Any] = {
    "schema": V4_SCHEMA,
    "target_sha256": target["capabilities_sha256"],
    "entry_class": "cu_frame",
    "frame_bytes": frame_bytes,
    "bindings": [
      {"name": "S", "access": "r", "byte_length": 2},
      {"name": "P", "access": "r", "byte_length": 512},
      {"name": "Q", "access": "r", "byte_length": 512},
      {"name": "YP", "access": "w", "byte_length": 512},
      {"name": "YQ", "access": "w", "byte_length": 512},
    ],
    "actions": [
      {
        "kind": "move",
        "carrier": "static_index",
        "binding": 0,
        "direction": "l2_to_frame",
        "l2_offset": 0,
        "frame_offset": sel_off,
        "byte_length": 2,
        "event": 0,
      },
      {
        "kind": "move",
        "carrier": "static_index",
        "binding": 1,
        "direction": "l2_to_frame",
        "l2_offset": 0,
        "frame_offset": p_off,
        "byte_length": 512,
        "event": 1,
      },
      {
        "kind": "move",
        "carrier": "static_index",
        "binding": 2,
        "direction": "l2_to_frame",
        "l2_offset": 0,
        "frame_offset": q_off,
        "byte_length": 512,
        "event": 2,
      },
      {
        "kind": "move",
        "carrier": "static_index",
        "binding": 3,
        "direction": "frame_to_l2",
        "l2_offset": 0,
        "frame_offset": yp_off,
        "byte_length": 512,
        "event": 3,
      },
      {
        "kind": "move",
        "carrier": "static_index",
        "binding": 4,
        "direction": "frame_to_l2",
        "l2_offset": 0,
        "frame_offset": yq_off,
        "byte_length": 512,
        "event": 4,
      },
    ],
    "events": [{"after": []}, {"after": []}, {"after": []}, {"after": [1]}, {"after": [2]}],
    "task_pairs": 0,
    "operations": [],
    "views": [
      {
        "offset": sel_off,
        "byte_length": 2,
        "pc_begin": 0,
        "pc_end": text_len,
        "readable": True,
        "writable": True,
      },
      {
        "offset": p_off,
        "byte_length": 512,
        "pc_begin": 0,
        "pc_end": text_len,
        "readable": True,
        "writable": True,
      },
      {
        "offset": q_off,
        "byte_length": 512,
        "pc_begin": 0,
        "pc_end": text_len,
        "readable": True,
        "writable": True,
      },
      {
        "offset": yp_off,
        "byte_length": 512,
        "pc_begin": 0,
        "pc_end": text_len,
        "readable": True,
        "writable": True,
      },
      {
        "offset": yq_off,
        "byte_length": 512,
        "pc_begin": 0,
        "pc_end": text_len,
        "readable": True,
        "writable": True,
      },
    ],
    "chains": [],
    "values": [
      {
        "op": "binding_in",
        "binding": 1,
        "offset": 0,
        "byte_length": 512,
        "dtype": "bf16",
        "shape": [256],
        "layout": "vector_1d",
      },
      {"op": "widen_bf16_fp32", "in": [0]},
      {"op": "fmul", "in": [1, 1]},
      {"op": "narrow_rne", "in": [2]},
      {
        "op": "binding_in",
        "binding": 2,
        "offset": 0,
        "byte_length": 512,
        "dtype": "bf16",
        "shape": [256],
        "layout": "vector_1d",
      },
      {"op": "widen_bf16_fp32", "in": [4]},
      {"op": "fmul", "in": [5, 5]},
      {"op": "narrow_rne", "in": [6]},
    ],
    "chain_inputs": [],
    "outputs": [
      {
        "binding": 3,
        "l2_offset": 0,
        "byte_length": 512,
        "dtype": "bf16",
        "layout": "vector_1d",
        "shape": [256],
        "value_id": 3,
      },
      {
        "binding": 4,
        "l2_offset": 0,
        "byte_length": 512,
        "dtype": "bf16",
        "layout": "vector_1d",
        "shape": [256],
        "value_id": 7,
      },
    ],
    "last_use": {"mode": "none"},
  }
  env = {
    "reserved_bytes": frame_bytes,
    "regions": [
      {"name": "P", "kind": "input", "offset": p_off, "size_bytes": 512},
      {"name": "Q", "kind": "input", "offset": q_off, "size_bytes": 512},
      {"name": "YP", "kind": "output", "offset": yp_off, "size_bytes": 512},
      {"name": "YQ", "kind": "output", "offset": yq_off, "size_bytes": 512},
      {"name": "S", "kind": "input", "offset": sel_off, "size_bytes": 2},
    ],
  }
  return words, policy, env


@pytest.mark.parametrize("large_stride", [False, True])
def test_p1_01_dynamic_two_order_same_elf_and_nested_loops(large_stride: bool) -> None:
  target = _target("cu_c2_n4")
  words, policy, env = _build_p1_01_two_order(target, large_stride=large_stride)
  report = _run_v4(words, policy, env, target)
  assert report["version"] == V4_VERSION
  assert report["path_count"] == 2
  p0, p1 = report["paths"]
  assert p0["branch_decisions"][0]["taken"] is False
  assert p1["branch_decisions"][0]["taken"] is True
  # Exact same load PC visits P then Q on Path 0, and Q then P on Path 1!
  vle_pc = 4 * words.index(_vle16(0, 18))
  p0_vles = [a["regions"][0] for a in p0["memory_accesses"] if a["pc"] == vle_pc]
  p1_vles = [a["regions"][0] for a in p1["memory_accesses"] if a["pc"] == vle_pc]
  assert p0_vles == ["P"] * 32 + ["Q"] * 32
  assert p1_vles == ["Q"] * 32 + ["P"] * 32
  assert p0["settled_l2_outputs"] == p1["settled_l2_outputs"] == {"YP": [[0, 512]], "YQ": [[0, 512]]}


def test_p1_01_control_flow_and_signed_scalar_negatives() -> None:
  target = _target("cu_c2_n4")
  words, policy, env = _build_p1_01_two_order(target)

  # 1) Single-branch uninitialized register (forget to set stride t2 on else arm -> CU_FRAME_ADDRESS)
  bad_uninit = list(words)
  neg_stride_idx = bad_uninit.index(_addi(7, 0, -512))
  bad_uninit[neg_stride_idx] = _addi(0, 0, 0)
  with pytest.raises(PackageError, match="CU_FRAME_ADDRESS"):
    _run_v4(bad_uninit, policy, env, target)

  # 2) Unproved branch condition (branching on UNKNOWN reg x15 -> CU_UNPROVED_CONTROL_FLOW)
  bad_cond = list(words)
  first_bne = next(i for i, w in enumerate(bad_cond) if (w & 0x707F) == 0x1063)
  bad_cond[first_bne] = (bad_cond[first_bne] & ~(31 << 15)) | (15 << 15)
  with pytest.raises(PackageError, match="CU_UNPROVED_CONTROL_FLOW"):
    _run_v4(bad_cond, policy, env, target)

  # 3) Forward branch skipping loop decrement -> CU_UNPROVED_CONTROL_FLOW
  bad_skip_dec = list(words)
  dec_idx = bad_skip_dec.index(_addi(9, 9, -1))
  bad_skip_dec.insert(dec_idx, _bne(29, 0, 8))  # skips addi s1, s1, -1!
  p_s = deepcopy(policy)
  for v in p_s["views"]:
    v["pc_end"] += 4
  with pytest.raises(PackageError, match="CU_UNPROVED_CONTROL_FLOW"):
    _run_v4(bad_skip_dec, p_s, env, target)

  # 4) Nested loop reusing outer counter register s0 (x8) -> CU_UNPROVED_CONTROL_FLOW
  bad_nest = [
    _addi(8, 0, 2),
    _addi(8, 0, 2),
    _addi(8, 8, -1),
    _bne(8, 0, -4),
    _addi(8, 8, -1),
    _bne(8, 0, -16),
    _csr("task.ret", 0),
  ]
  p_nest = deepcopy(policy)
  for v in p_nest["views"]:
    v["pc_end"] = 4 * len(bad_nest)
  with pytest.raises(PackageError, match="CU_UNPROVED_CONTROL_FLOW"):
    _run_v4(bad_nest, p_nest, env, target)

  # 5) Forward branch jumping between SELECT and matrix parent -> CU_UNPROVED_CONTROL_FLOW
  bad_sel_jump = [_bne(0, 0, 8), _csr("cu.chain.select", 0), _vtzero(0), _csr("task.ret", 0)]
  p_sj = deepcopy(policy)
  for v in p_sj["views"]:
    v["pc_end"] = 4 * len(bad_sel_jump)
  with pytest.raises(PackageError, match="CU_UNPROVED_CONTROL_FLOW"):
    _run_v4(bad_sel_jump, p_sj, env, target)

  # 6) slli on negative signed constant -> CU_OVERFLOW (Blocker 1)
  bad_slli = list(words)
  bad_slli.insert(0, _addi(25, 0, -1))
  bad_slli.insert(1, _slli(25, 25, 1))
  p_sl = deepcopy(policy)
  for v in p_sl["views"]:
    v["pc_end"] += 8
  with pytest.raises(PackageError, match="CU_OVERFLOW"):
    _run_v4(bad_slli, p_sl, env, target)

  # 7) Exceeding V4_MAX_PATHS (7 independent selector forks -> 128 > 64 -> CU_UNPROVED_CONTROL_FLOW)
  w_many, p_many, e_many = _build_ex1_pow(target)
  # Load 7 distinct settled selector halfwords from X[0..14] and branch on each.
  fork_prefix: list[int] = [_csr("cu.action.submit", 0), _csr("event.wait", 0)]
  for k in range(7):
    fork_prefix.extend([_lhu(20 + k, 10, 2 * k), _bne(20 + k, 0, 8), _addi(0, 0, 0)])
  w_many = fork_prefix + w_many[2:]
  p_m = deepcopy(p_many)
  for v in p_m["views"]:
    v["pc_end"] = 4 * len(w_many)
  with pytest.raises(PackageError, match="CU_UNPROVED_CONTROL_FLOW"):
    _run_v4(w_many, p_m, e_many, target)

  # 8) Exceeding V4_MAX_TOTAL_STEPS (16384) -> CU_UNPROVED_CONTROL_FLOW
  w_steps, p_steps, e_steps = _build_ex1_pow(target)
  big_loop = [
    *_li(25, 4096),
    _addi(0, 0, 0),
    _addi(0, 0, 0),
    _addi(0, 0, 0),
    _addi(25, 25, -1),
    _bne(25, 0, -16),
  ]
  w_steps = big_loop + w_steps
  p_st = deepcopy(p_steps)
  for v in p_st["views"]:
    v["pc_end"] = 4 * len(w_steps)
  with pytest.raises(PackageError, match="CU_UNPROVED_CONTROL_FLOW"):
    _run_v4(w_steps, p_st, e_steps, target)


# ---------------------------------------------------------------------------
# 3. binding_select + affine choice branch + input repurposing (Blocker 2)
# ---------------------------------------------------------------------------


def test_p1_01_binding_select_choice_branches_and_repurpose_epochs() -> None:
  target = _target("cu_c2_n1")
  # Policy with binding_select over 3 slices [0, 32, 64] (slice_bytes=32),
  # plus initial inbound view starting at pc_begin=4 > 0 (Blocker 2!).
  words: list[int] = [
    _addi(0, 0, 0),  # pc=0 (initial view starts at pc=4!)
    _csr("cu.action.submit", 0),  # selector S (2 B at frame 0)
    _csr("event.wait", 0),
    _lhu(5, 10, 0),  # t0 = choice (0, 1, 2)
    # Test affine choice branch: addi t1, t0, 1; bne t1, x0, +8 -> ALWAYS taken even when index==0!
    _addi(6, 5, 1),
    _bne(6, 0, 8),
    _sw(15, 10, 0),  # dead trap (UNKNOWN reg x15): would fail if index==0 falsely fell through!
    _slli(7, 5, 5),  # t2 = choice * 32
    _addi(8, 7, 1024),  # s0 = 1024 + choice * 32
    _addi(9, 0, 32),  # s1 = length 32
    _addi(18, 0, 1),  # s2 = token 1
    _csr("cu.param.l2_offset", 7, reg=True),
    _csr("cu.param.frame_offset", 8, reg=True),
    _csr("cu.param.length", 9, reg=True),
    _csr("cu.param.token", 18, reg=True),
    _csr("cu.action.submit", 1),
    _csr("event.wait", 1),
    _csr("phase.signal", 0),
    _add(19, 10, 8),  # s3 = frame + 1024 + choice * 32
    _vsetivli(0, 16, 0xC9),  # e16, m2
    _vle16(0, 19),
    *_set_frame_ptr(20, 2048),
    _vse16(0, 20),
    _csr("cu.action.submit", 2),
    _csr("event.wait", 2),
    _csr("phase.signal", 1),
    _csr("task.ret", 0),
  ]
  text_len = 4 * len(words)
  policy: dict[str, Any] = {
    "schema": V4_SCHEMA,
    "target_sha256": target["capabilities_sha256"],
    "entry_class": "cu_frame",
    "frame_bytes": 3072,
    "bindings": [
      {"name": "S", "access": "r", "byte_length": 2},
      {"name": "X", "access": "r", "byte_length": 96},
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
        "byte_length": 2,
        "event": 0,
      },
      {
        "kind": "move",
        "carrier": "dynamic_range",
        "binding": 1,
        "direction": "l2_to_frame",
        "l2_offset": 0,
        "frame_offset": 1024,
        "byte_length": 96,
        "event": 1,
      },
      {
        "kind": "move",
        "carrier": "static_index",
        "binding": 2,
        "direction": "frame_to_l2",
        "l2_offset": 0,
        "frame_offset": 2048,
        "byte_length": 32,
        "event": 2,
      },
    ],
    "events": [{"after": []}, {"after": [0]}, {"after": [1]}],
    "task_pairs": 0,
    "operations": [],
    "views": [
      {
        "offset": 0,
        "byte_length": 2,
        "pc_begin": 4,
        "pc_end": text_len,
        "readable": True,
        "writable": True,
      },
      {
        "offset": 1024,
        "byte_length": 96,
        "pc_begin": 4,
        "pc_end": text_len,
        "readable": True,
        "writable": True,
      },
      {
        "offset": 2048,
        "byte_length": 32,
        "pc_begin": 4,
        "pc_end": text_len,
        "readable": True,
        "writable": True,
      },
    ],
    "chains": [],
    "values": [
      {
        "op": "binding_select",
        "binding": 1,
        "offsets": [0, 32, 64],
        "slice_bytes": 32,
        "dtype": "bf16",
        "shape": [16],
        "layout": "vector_1d",
        "selector_binding": 0,
        "selector_offset": 0,
      },
      {"op": "copy", "in": [0]},
    ],
    "chain_inputs": [],
    "outputs": [
      {
        "binding": 2,
        "l2_offset": 0,
        "byte_length": 32,
        "dtype": "bf16",
        "layout": "vector_1d",
        "shape": [16],
        "value_id": 1,
      }
    ],
    "last_use": {"mode": "none"},
  }
  env = {
    "reserved_bytes": 3072,
    "regions": [
      {"name": "S", "kind": "input", "offset": 0, "size_bytes": 2},
      {"name": "X", "kind": "input", "offset": 1024, "size_bytes": 96},
      {"name": "Y", "kind": "output", "offset": 2048, "size_bytes": 32},
    ],
  }
  report = _run_v4(words, policy, env, target)
  assert report["path_count"] == 3
  assert [p["selection_index"] for p in report["paths"]] == [0, 1, 2]
  assert all(p["branch_decisions"][0]["taken"] is True for p in report["paths"])

  # Out-of-domain index 3 admitted when offsets shortened to [0, 32] -> CU_SELECTION_DOMAIN
  p_oob = deepcopy(policy)
  p_oob["values"][0]["offsets"] = [0, 32]
  with pytest.raises(PackageError, match="CU_SELECTION_DOMAIN"):
    _run_v4(words, p_oob, env, target)

  # Negative choice derivation (addi choice, -1) -> CU_OVERFLOW (Blocker 1)
  w_neg = list(words)
  w_neg[4] = _addi(6, 5, -1)
  with pytest.raises(PackageError, match="CU_OVERFLOW"):
    _run_v4(w_neg, policy, env, target)

  # Repurpose epoch + Blocker 2: forward bne jumping PAST epoch.begin MUST still clear V4Memory!
  # Input X [0, 4) loaded at pc=4, repurposed as scratch at pc_begin=epoch_pc using scalar sh/lhu!
  w_rep: list[int] = [
    _addi(0, 0, 0),  # pc=0
    _csr("cu.action.submit", 0),  # pc=4
    _csr("event.wait", 0),  # pc=8
    _lhu(5, 10, 0),  # pc=12 (prior read of X[0])
    _lhu(6, 10, 2),  # pc=16 (prior read of X[1])
    _addi(31, 0, 1),  # pc=20
    _bne(31, 0, 8),  # pc=24 -> jumps to pc=32, SKIPPING epoch_pc=28!
    _addi(0, 0, 0),  # pc=28 == epoch_pc!
    _sh(6, 10, 0),  # pc=32 (scalar store into repurposed X[0..2))
    _sh(5, 10, 2),  # pc=36 (scalar store into repurposed X[2..4))
    _lhu(7, 10, 0),  # pc=40
    _lhu(8, 10, 2),  # pc=44
    _sh(7, 10, 1024),  # pc=48
    _sh(8, 10, 1026),  # pc=52
    _csr("phase.signal", 0),
    _csr("cu.action.submit", 1),
    _csr("event.wait", 1),
    _csr("phase.signal", 1),
    _csr("task.ret", 0),
  ]
  tl = 4 * len(w_rep)
  p_rep: dict[str, Any] = {
    "schema": V4_SCHEMA,
    "target_sha256": target["capabilities_sha256"],
    "entry_class": "cu_frame",
    "frame_bytes": 2048,
    "bindings": [
      {"name": "X", "access": "r", "byte_length": 4},
      {"name": "Y", "access": "w", "byte_length": 4},
    ],
    "actions": [
      {
        "kind": "move",
        "carrier": "static_index",
        "binding": 0,
        "direction": "l2_to_frame",
        "l2_offset": 0,
        "frame_offset": 0,
        "byte_length": 4,
        "event": 0,
      },
      {
        "kind": "move",
        "carrier": "static_index",
        "binding": 1,
        "direction": "frame_to_l2",
        "l2_offset": 0,
        "frame_offset": 1024,
        "byte_length": 4,
        "event": 1,
      },
    ],
    "events": [{"after": []}, {"after": [0]}],
    "task_pairs": 0,
    "operations": [],
    "views": [
      {"offset": 0, "byte_length": 4, "pc_begin": 4, "pc_end": 28, "readable": True, "writable": True},
      {"offset": 0, "byte_length": 4, "pc_begin": 28, "pc_end": 48, "readable": True, "writable": True},
      {"offset": 1024, "byte_length": 4, "pc_begin": 4, "pc_end": tl, "readable": True, "writable": True},
    ],
    "chains": [],
    "values": [
      {
        "op": "binding_in",
        "binding": 0,
        "offset": 0,
        "byte_length": 2,
        "dtype": "bf16",
        "shape": [1, 1],
        "layout": "contiguous_row_major",
      },
      {
        "op": "binding_in",
        "binding": 0,
        "offset": 2,
        "byte_length": 2,
        "dtype": "bf16",
        "shape": [1, 1],
        "layout": "contiguous_row_major",
      },
      {"op": "concat", "in": [1, 0], "axis": 1},
    ],
    "chain_inputs": [],
    "outputs": [
      {
        "binding": 1,
        "l2_offset": 0,
        "byte_length": 4,
        "dtype": "bf16",
        "layout": "contiguous_row_major",
        "shape": [1, 2],
        "value_id": 2,
      }
    ],
    "last_use": {"mode": "none"},
  }
  e_rep = {
    "reserved_bytes": 2048,
    "regions": [
      {"name": "X", "kind": "input", "offset": 0, "size_bytes": 4},
      {"name": "Y", "kind": "output", "offset": 1024, "size_bytes": 4},
    ],
  }
  rep_ok = _run_v4(w_rep, p_rep, e_rep, target)
  assert rep_ok["frame_reuse"]["schema"] == "cn_cu_frame_reuse/v2"

  # Skipping the second sh (partial overwrite after forward bne bypassed pc=28) -> CU_UNINITIALIZED_READ!
  w_partial = list(w_rep)
  w_partial[9] = _addi(0, 0, 0)
  with pytest.raises(PackageError, match="CU_UNINITIALIZED_READ"):
    _run_v4(w_partial, p_rep, e_rep, target)

  # Store into immutable input without repurpose epoch -> CU_FRAME_STORE
  p_no_rep = deepcopy(p_rep)
  p_no_rep["views"] = [
    {"offset": 0, "byte_length": 4, "pc_begin": 4, "pc_end": tl, "readable": True, "writable": True},
    {"offset": 1024, "byte_length": 4, "pc_begin": 4, "pc_end": tl, "readable": True, "writable": True},
  ]
  with pytest.raises(PackageError, match="CU_FRAME_STORE"):
    _run_v4(w_rep, p_no_rep, e_rep, target)


# ---------------------------------------------------------------------------
# 4. General Widen, Ex4 (in-place ReLU), and RVV 1.0 Overlap Checks (Blocker 7)
# ---------------------------------------------------------------------------


def _emit_vrf_matmul_chain(
  words: list[int],
  *,
  chain_action: int,
  chain_ord: int,
  a_off: int,
  b_off: int,
  c_off: int,
  k_dim: int,
  m_dim: int = 16,
  n_dim: int = 16,
  family: str = "reference",
  use_select: bool = True,
  op_base: int = 0,
  mt: int = 0,
  tk_seq: list[int] | None = None,
) -> dict[str, tuple[int, int]]:
  """Emit seed + K-step VRF MACs + M-row drain + END + WAIT for one chain, returning op PC spans."""
  fp_mode = "FP32-MAC" if family == "reference" else "FP32-TAIL"
  words.append(_csr("cu.action.submit", chain_action))
  words.extend(_cfg_matrix(family, fp_mode, 16))
  if use_select:
    words.append(_csr("cu.chain.select", op_base))
  seed_pc = 4 * len(words)
  words.append(_vtzero(mt))
  seed_span = (seed_pc, seed_pc + 4)

  if tk_seq is None:
    tk_seq = [2] * (k_dim // 2) + ([1] if k_dim % 2 else [])
  mac_pcs: list[int] = []
  # Use a compact countdown loop when all TK steps share one TK width (fits 4096 B ITCM!).
  if len(set(tk_seq)) == 1:
    tk = tk_seq[0]
    mac_mode = ("BF16-MAC-TK2" if tk == 2 else "BF16-MAC-TK1") if family == "reference" else "BF16-TAIL"
    words.extend([*_set_frame_ptr(5, a_off), *_set_frame_ptr(6, b_off), _addi(7, 0, len(tk_seq))])
    k_hdr = len(words)
    for j in range(tk):
      words.extend(
        [
          _vsetivli(0, m_dim, 0xC9),
          _vle16(8 + 4 * j, 5),
          _addi(5, 5, 2 * m_dim),
          _vsetivli(0, n_dim, 0xC9),
          _vle16(16 + 4 * j, 6),
          _addi(6, 6, 2 * n_dim),
        ]
      )
    words.extend(_cfg_matrix(family, mac_mode, n_dim))
    if use_select:
      words.append(_csr("cu.chain.select", op_base + 1))
    mac_pcs.append(4 * len(words))
    words.append(_vtfmm(mt, 8, 16))
    words.extend([_addi(7, 7, -1), _bne(7, 0, 4 * (k_hdr - (len(words) + 1)))])
  else:
    k_cur = 0
    for tk in tk_seq:
      mac_mode = ("BF16-MAC-TK2" if tk == 2 else "BF16-MAC-TK1") if family == "reference" else "BF16-TAIL"
      for j in range(tk):
        words.extend(
          [
            *_set_frame_ptr(5, a_off + (k_cur + j) * 2 * m_dim),
            _vsetivli(0, m_dim, 0xC9),
            _vle16(8 + 4 * j, 5),
            *_set_frame_ptr(6, b_off + (k_cur + j) * 2 * n_dim),
            _vsetivli(0, n_dim, 0xC9),
            _vle16(16 + 4 * j, 6),
          ]
        )
      words.extend(_cfg_matrix(family, mac_mode, n_dim))
      if use_select:
        op_idx = op_base + (1 if tk == tk_seq[0] else 2)
        words.append(_csr("cu.chain.select", op_idx))
      mac_pcs.append(4 * len(words))
      words.append(_vtfmm(mt, 8, 16))
      k_cur += tk

  # Compact M-row drain countdown loop (fits 4096 B ITCM!).
  drain_pcs: list[int] = []
  words.extend([*_set_frame_ptr(6, c_off), *_li(5, mt << 27), _addi(7, 0, m_dim)])
  dr_hdr = len(words)
  words.extend(_cfg_matrix(family, fp_mode, 16))
  if use_select:
    drain_op_idx = op_base + (2 if len(set(tk_seq)) == 1 else 3)
    words.append(_csr("cu.chain.select", drain_op_idx))
  drain_pcs.append(4 * len(words))
  words.extend(
    [
      _vtmv_v_t(4, 5),
      _vsetivli(0, n_dim, 0xC9),
      _vfncvtbf16(24, 4),
      _vse16(24, 6),
      _addi(6, 6, 2 * n_dim),
      _addi(5, 5, 1),
      _addi(7, 7, -1),
      _bne(7, 0, 4 * (dr_hdr - (len(words) + 7))),
    ]
  )
  words.append(_csr("cu.chain.end", chain_ord))
  return {
    "seed": seed_span,
    "mac_first": (min(mac_pcs), max(mac_pcs) + 4),
    "drain": (min(drain_pcs), max(drain_pcs) + 4),
    "mac_pcs": (mac_pcs[0], mac_pcs[-1]),
  }


def test_general_widen_ex4_relu_inplace_and_rvv_overlap_checks() -> None:
  target = _target("cu_c2_n4")
  # Single 16x16x2 matmul drained IN-PLACE directly to Y [2048, 2560),
  # then general vzext.vf2 + vsll.vi 16 + vfmax.vv(+0.0) + vfncvtbf16 overwrites Y!
  words: list[int] = [
    _csr("cu.action.submit", 0),  # A (64 B)
    _csr("event.wait", 0),
    _csr("cu.action.submit", 1),  # B (64 B)
    _csr("event.wait", 1),
    _csr("cu.action.submit", 2),  # phase 0 (1 inst)
    _csr("event.wait", 2),
  ]
  spans = _emit_vrf_matmul_chain(
    words, chain_action=3, chain_ord=0, a_off=0, b_off=1024, c_off=2048, k_dim=2, use_select=True, op_base=0
  )
  words.append(_csr("event.wait", 3))  # WAIT chain 0
  words.append(_csr("phase.signal", 0))
  # Write FP32 +0.0 vector at scratch 3072:32
  words.extend(_set_frame_ptr(5, 3072))
  for k in range(8):
    words.append(_sw(0, 5, 4 * k))
  words.extend(
    [
      _vsetivli(0, 8, 0xD1),
      _vle32(8, 5),  # v8..v9 = +0.0
      *_set_frame_ptr(6, 2048),
      _addi(7, 0, 32),  # 32 stripes * 16 B = 512 B
    ]
  )
  relu_hdr = len(words)
  words.extend(
    [
      _vsetivli(0, 8, 0xC8),
      _vle16(0, 6),
      _vsetivli(0, 8, 0xD1),
      _vzext_vf2(2, 0),
      _vsll_vi16(4, 2),
      _vfmax(6, 4, 8),
      _vsetivli(0, 8, 0xC8),
      _vfncvtbf16(10, 6),
      _vse16(10, 6),
      _addi(6, 6, 16),
      _addi(7, 7, -1),
      _bne(7, 0, 4 * (relu_hdr - (len(words) + 11))),
    ]
  )
  words.extend(
    [_csr("cu.action.submit", 4), _csr("event.wait", 4), _csr("phase.signal", 1), _csr("task.ret", 0)]
  )
  tl = 4 * len(words)
  policy: dict[str, Any] = {
    "schema": V4_SCHEMA,
    "target_sha256": target["capabilities_sha256"],
    "entry_class": "cu_frame",
    "frame_bytes": 4096,
    "bindings": [
      {"name": "A", "access": "r", "byte_length": 64},
      {"name": "B", "access": "r", "byte_length": 64},
      {"name": "Y", "access": "w", "byte_length": 512},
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
      {
        "kind": "move",
        "carrier": "static_index",
        "binding": 2,
        "direction": "frame_to_l2",
        "l2_offset": 0,
        "frame_offset": 2048,
        "byte_length": 512,
        "event": 4,
      },
    ],
    "events": [{"after": []}, {"after": []}, {"after": [0, 1]}, {"after": [2]}, {"after": [3]}],
    "task_pairs": 1,
    "operations": [
      {
        "chain": 0,
        "step": "seed",
        "pc_begin": spans["seed"][0],
        "pc_end": spans["seed"][1],
        "mode": "FP32-MAC",
      },
      {
        "chain": 0,
        "step": "mac",
        "pc_begin": spans["mac_first"][0],
        "pc_end": spans["mac_first"][1],
        "mode": "BF16-MAC-TK2",
      },
      {
        "chain": 0,
        "step": "drain",
        "pc_begin": spans["drain"][0],
        "pc_end": spans["drain"][1],
        "mode": "FP32-MAC",
      },
    ],
    "views": [
      {"offset": 0, "byte_length": 64, "pc_begin": 0, "pc_end": tl, "readable": True, "writable": True},
      {"offset": 1024, "byte_length": 64, "pc_begin": 0, "pc_end": tl, "readable": True, "writable": True},
      {"offset": 2048, "byte_length": 512, "pc_begin": 0, "pc_end": tl, "readable": True, "writable": True},
      {"offset": 3072, "byte_length": 32, "pc_begin": 0, "pc_end": tl, "readable": True, "writable": True},
    ],
    "chains": [
      {
        "phase": 0,
        "source": "vrf",
        "family": "reference",
        "m": 16,
        "n": 16,
        "k": 2,
        "m_mask": 0xFFFF,
        "n_mask": 0xFFFF,
      }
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
      {"op": "widen_bf16_fp32", "in": [3]},
      {"op": "const_fp32", "bits": 0},
      {"op": "fmax", "in": [4, 5]},
      {"op": "narrow_rne", "in": [6]},
    ],
    "chain_inputs": [{"a": 0, "b": 1, "a_src": "external", "b_src": "external"}],
    "outputs": [
      {
        "binding": 2,
        "l2_offset": 0,
        "byte_length": 512,
        "dtype": "bf16",
        "layout": "contiguous_row_major",
        "shape": [16, 16],
        "value_id": 7,
      }
    ],
    "last_use": {"mode": "final_matrix_wait", "final_phase": 0, "wait_events": [3]},
  }
  env = {
    "reserved_bytes": 4096,
    "regions": [
      {"name": "A", "kind": "input", "offset": 0, "size_bytes": 64},
      {"name": "B", "kind": "input", "offset": 1024, "size_bytes": 64},
      {"name": "Y", "kind": "output", "offset": 2048, "size_bytes": 512},
      {"name": "zero", "kind": "scratch", "offset": 3072, "size_bytes": 32},
    ],
  }
  rep = _run_v4(words, policy, env, target)
  assert rep["v4_value_proof"]["total_effective_macs"] == 512
  assert rep["last_use_proof"]["cutpoint_seq_by_path"][0] is not None

  # Blocker 7 negative 1: vzext.vf2 overlapping vd & vs2 (vzext v0, v0) -> CU_VECTOR_GROUP
  w_ov = list(words)
  zx_i = w_ov.index(_vzext_vf2(2, 0))
  w_ov[zx_i] = _vzext_vf2(0, 0)
  with pytest.raises(PackageError, match="CU_VECTOR_GROUP"):
    _run_v4(w_ov, policy, env, target)

  # Blocker 7 negative 2: clobbering upper half v5 of m2 pair v4..v5 -> CU_VECTOR_SOURCE
  w_clob = list(words)
  fmax_i = w_clob.index(_vfmax(6, 4, 8))
  w_clob[fmax_i:fmax_i] = [_vsetivli(0, 8, 0xC8), _vle16(5, 6), _vsetivli(0, 8, 0xD1)]
  # Adjust backward bne delta at end of relu loop
  bne_i = len(w_clob) - 5
  w_clob[bne_i] = _bne(7, 0, 4 * (relu_hdr - bne_i))
  p_clob = deepcopy(policy)
  for v in p_clob["views"]:
    v["pc_end"] = 4 * len(w_clob)
  with pytest.raises(PackageError, match="CU_VECTOR_SOURCE"):
    _run_v4(w_clob, p_clob, env, target)

  # Blocker 7 negative 3: vfncvtbf16 upper-half overlap (vfncvtbf16 v7, v6 under e16,m1) -> CU_VECTOR_GROUP
  w_nar = list(words)
  nar_i = w_nar.index(_vfncvtbf16(10, 6))
  w_nar[nar_i] = _vfncvtbf16(7, 6)
  with pytest.raises(PackageError, match="CU_VECTOR_GROUP"):
    _run_v4(w_nar, policy, env, target)

  # Blocker 7 negative 4: vzext.vf2 while vl == 0 -> CU_VECTOR_MODE
  w_vl0 = list(words)
  w_vl0[zx_i - 1] = _vsetivli(0, 0, 0xD1)
  with pytest.raises(PackageError, match="CU_VECTOR_MODE"):
    _run_v4(w_vl0, policy, env, target)

  # Blocker 7 negative 5: direct FP32 arithmetic on chain_acc (vtmv -> vfadd) -> CU_DIRECT_FP32_PASSTHROUGH
  w_fp32 = list(words)
  first_vtmv = w_fp32.index(_vtmv_v_t(4, 5))
  w_fp32[first_vtmv + 1 : first_vtmv + 3] = [_vsetivli(0, 8, 0xD1), _vfadd(4, 4, 4)]
  with pytest.raises(PackageError, match="CU_DIRECT_FP32_PASSTHROUGH"):
    _run_v4(w_fp32, policy, env, target)

  # Blocker 7 negative 6: direct VRF vzext.vf2 on unstored narrowed drain row -> CU_DATA_PROVENANCE
  w_drz = list(words)
  first_nar = w_drz.index(_vfncvtbf16(24, 4))
  w_drz[first_nar + 1 : first_nar + 3] = [_vsetivli(0, 8, 0xD1), _vzext_vf2(26, 24)]
  with pytest.raises(PackageError, match="CU_DATA_PROVENANCE"):
    _run_v4(w_drz, policy, env, target)

  # In-place overwrite before reading C16 -> CU_OUTPUT_ORDER
  w_early = list(words)
  vle_r = w_early.index(_vle16(0, 6))
  w_early[vle_r] = _vle16(0, 10)  # reads A instead of C16 at 2048, then overwrites unread C16 at 2048!
  with pytest.raises(PackageError, match="CU_OUTPUT_ORDER"):
    _run_v4(w_early, policy, env, target)


# ---------------------------------------------------------------------------
# 5. Ex5 (Matmul -> RVV Add -> Scalar Transpose -> Matmul): VRF & Local PRELOAD
# ---------------------------------------------------------------------------


def _build_ex5(
  target: dict[str, Any], *, stage2_preload: bool
) -> tuple[list[int], dict[str, Any], dict[str, Any]]:
  # Compact Ex5 with exact same 2-phase 4-chain topology, C+D Add, lhu/sh transpose into TK,
  # shared TK fanout to Chains 2 & 3, and last_use={final_matrix_wait, final_phase:1, wait_events:[8,9]}!
  # K1=2, K2=32 (since T0[16,16] + T1[16,16] -> TK[32,16]!), M=16, N=16 per half.
  # Stage 1: A[2,16] (64B) @ B0[2,16],B1[2,16] (128B) -> C0[16,16],C1[16,16] (1024B)
  # Add: C+D -> T0[16,16],T1[16,16] (1024B)
  # Transpose: lhu/sh T -> TK[32,16] (1024B) = concat(transpose(T0), transpose(T1), axis=0)
  # Stage 2: TK[32,16] @ W0[32,16],W1[32,16] (2048B) -> Y0[16,16],Y1[16,16] (1024B)
  words: list[int] = [
    _csr("cu.action.submit", 0),
    _csr("event.wait", 0),
    _csr("cu.action.submit", 1),
    _csr("event.wait", 1),
    _csr("cu.action.submit", 2),
    _csr("event.wait", 2),
    _csr("cu.action.submit", 3),
    _csr("event.wait", 3),
    _csr("phase.signal", 0),
    _csr("cu.action.submit", 4),  # phase 0 (2 instances)
    _csr("event.wait", 4),
  ]
  sp0 = _emit_vrf_matmul_chain(
    words, chain_action=5, chain_ord=0, a_off=0, b_off=1024, c_off=7168, k_dim=2, op_base=0
  )
  sp1 = _emit_vrf_matmul_chain(
    words, chain_action=6, chain_ord=1, a_off=0, b_off=1088, c_off=7680, k_dim=2, op_base=3
  )
  words.extend([_csr("event.wait", 5), _csr("event.wait", 6)])

  # RVV Add: T = N(W(C) + W(D)), 64 stripes * 16 B = 1024 B using general vzext.vf2 + vsll.vi 16!
  words.extend(
    [
      *_set_frame_ptr(5, 7168),  # C
      *_set_frame_ptr(6, 3072),  # D
      *_set_frame_ptr(7, 8192),  # T
      _addi(8, 0, 64),
    ]
  )
  add_hdr = len(words)
  words.extend(
    [
      _vsetivli(0, 8, 0xC8),
      _vle16(0, 5),
      _vle16(1, 6),
      _vsetivli(0, 8, 0xD1),
      _vzext_vf2(2, 0),
      _vzext_vf2(4, 1),
      _vsll_vi16(2, 2),
      _vsll_vi16(4, 4),
      _vfadd(6, 2, 4),
      _vsetivli(0, 8, 0xC8),
      _vfncvtbf16(10, 6),
      _vse16(10, 7),
      _addi(5, 5, 16),
      _addi(6, 6, 16),
      _addi(7, 7, 16),
      _addi(8, 8, -1),
      _bne(8, 0, 4 * (add_hdr - (len(words) + 16))),
    ]
  )

  # Scalar transpose T[0:1024] -> TK[9216:1024] via 2 blocks * 16-round loop * 16 unrolled lhu/sh!
  for b in (0, 1):
    words.extend(
      [
        *_set_frame_ptr(5, 8192 + 512 * b),  # src row ptr += 32
        *_set_frame_ptr(6, 9216 + 512 * b),  # dst col ptr += 2
        _addi(7, 0, 16),  # m = 0..15
      ]
    )
    tr_hdr = len(words)
    for n in range(16):
      words.append(_lhu(28, 5, 2 * n))
      words.append(_sh(28, 6, 32 * n))
    words.extend(
      [_addi(5, 5, 32), _addi(6, 6, 2), _addi(7, 7, -1), _bne(7, 0, 4 * (tr_hdr - (len(words) + 3)))]
    )

  # Phase 1: open 2 instances for Chains 2 & 3!
  words.extend([_csr("cu.action.submit", 7), _csr("event.wait", 7)])

  preload_windows: list[dict[str, int]] = []
  ops_stage2: list[dict[str, Any]] = []
  if not stage2_preload:
    sp2 = _emit_vrf_matmul_chain(
      words, chain_action=8, chain_ord=2, a_off=9216, b_off=4096, c_off=6144, k_dim=32, op_base=6
    )
    sp3 = _emit_vrf_matmul_chain(
      words, chain_action=9, chain_ord=3, a_off=9216, b_off=5120, c_off=6656, k_dim=32, op_base=9
    )
    for c_idx, sp in ((2, sp2), (3, sp3)):
      ops_stage2.extend(
        [
          {
            "chain": c_idx,
            "step": "seed",
            "pc_begin": sp["seed"][0],
            "pc_end": sp["seed"][1],
            "mode": "FP32-MAC",
          },
          {
            "chain": c_idx,
            "step": "mac",
            "pc_begin": sp["mac_first"][0],
            "pc_end": sp["mac_first"][1],
            "mode": "BF16-MAC-TK2",
          },
          {
            "chain": c_idx,
            "step": "drain",
            "pc_begin": sp["drain"][0],
            "pc_end": sp["drain"][1],
            "mode": "FP32-MAC",
          },
        ]
      )
  else:
    for c_idx, (c_act, w_off, y_off, op_b) in enumerate(((8, 4096, 6144, 6), (9, 5120, 6656, 9)), start=2):
      words.append(_csr("cu.action.submit", c_act))
      words.extend(_cfg_matrix("reference", "FP32-MAC", 16))
      words.append(_csr("cu.chain.select", op_b))
      seed_pc = 4 * len(words)
      words.append(_vtzero(0))
      # Preload 32 rows of TK (local) and 32 rows of W (external) in a 16-round TK2 loop!
      words.extend([*_set_frame_ptr(5, 9216), *_set_frame_ptr(6, w_off), _addi(7, 0, 16)])
      k_hdr = len(words)
      words.append(_vsetivli(0, 16, 0xC9))
      la_begin = 4 * len(words)
      words.extend([_vle16(8, 5), _addi(5, 5, 32), _vle16(12, 5), _addi(5, 5, 32)])
      la_end = 4 * len(words)
      lb_begin = 4 * len(words)
      words.extend([_vle16(16, 6), _addi(6, 6, 32), _vle16(20, 6), _addi(6, 6, 32)])
      lb_end = 4 * len(words)
      words.extend(_cfg_matrix("reference", "BF16-MAC-TK2", 16))
      words.append(_csr("cu.chain.select", op_b + 1))
      mac_pc = 4 * len(words)
      words.append(_vtfmm(0, 8, 16))
      words.extend([_addi(7, 7, -1), _bne(7, 0, 4 * (k_hdr - (len(words) + 1)))])
      # Drain 16 rows
      words.extend([*_set_frame_ptr(6, y_off), _addi(5, 0, 0), _addi(7, 0, 16)])
      dr_hdr = len(words)
      words.extend(_cfg_matrix("reference", "FP32-MAC", 16))
      words.append(_csr("cu.chain.select", op_b + 2))
      dr_pc = 4 * len(words)
      words.extend(
        [
          _vtmv_v_t(4, 5),
          _vsetivli(0, 16, 0xC9),
          _vfncvtbf16(24, 4),
          _vse16(24, 6),
          _addi(6, 6, 32),
          _addi(5, 5, 1),
          _addi(7, 7, -1),
          _bne(7, 0, 4 * (dr_hdr - (len(words) + 7))),
        ]
      )
      words.append(_csr("cu.chain.end", c_idx))
      preload_windows.append(
        {"load_a_begin": la_begin, "load_a_end": la_end, "load_b_begin": lb_begin, "load_b_end": lb_end}
      )
      ops_stage2.extend(
        [
          {"chain": c_idx, "step": "seed", "pc_begin": seed_pc, "pc_end": seed_pc + 4, "mode": "FP32-MAC"},
          {"chain": c_idx, "step": "mac", "pc_begin": mac_pc, "pc_end": mac_pc + 4, "mode": "BF16-MAC-TK2"},
          {"chain": c_idx, "step": "drain", "pc_begin": dr_pc, "pc_end": dr_pc + 4, "mode": "FP32-MAC"},
        ]
      )

  words.extend(
    [
      _csr("event.wait", 8),
      _csr("event.wait", 9),
      _csr("cu.action.submit", 10),
      _csr("event.wait", 10),
      _csr("phase.signal", 1),
      _csr("task.ret", 0),
    ]
  )
  tl = 4 * len(words)
  c2_spec: dict[str, Any] = {
    "phase": 1,
    "source": "preload" if stage2_preload else "vrf",
    "family": "reference",
    "m": 16,
    "n": 16,
    "k": 32,
    "m_mask": 0xFFFF,
    "n_mask": 0xFFFF,
  }
  c3_spec = dict(c2_spec)
  if stage2_preload:
    c2_spec.update(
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
      **preload_windows[0],
    )
    c3_spec.update(
      slice_k=32,
      first_group=0,
      a_view=7,
      b_view=3,
      a_offset=0,
      b_offset=1024,
      a_stride=32,
      b_stride=32,
      a_ref=7,
      b_ref=3,
      **preload_windows[1],
    )

  policy: dict[str, Any] = {
    "schema": V4_SCHEMA,
    "target_sha256": target["capabilities_sha256"],
    "entry_class": "cu_frame",
    "frame_bytes": 11264,
    "bindings": [
      {"name": "A", "access": "r", "byte_length": 64},
      {"name": "B", "access": "r", "byte_length": 128},
      {"name": "D", "access": "r", "byte_length": 1024},
      {"name": "W", "access": "r", "byte_length": 2048},
      {"name": "Y", "access": "w", "byte_length": 1024},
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
        "byte_length": 128,
        "event": 1,
      },
      {
        "kind": "move",
        "carrier": "static_index",
        "binding": 2,
        "direction": "l2_to_frame",
        "l2_offset": 0,
        "frame_offset": 3072,
        "byte_length": 1024,
        "event": 2,
      },
      {
        "kind": "move",
        "carrier": "static_index",
        "binding": 3,
        "direction": "l2_to_frame",
        "l2_offset": 0,
        "frame_offset": 4096,
        "byte_length": 2048,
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
      {"after": [0, 1]},
      {"after": [4]},
      {"after": [4]},
      {"after": [2, 3, 5, 6]},
      {"after": [7]},
      {"after": [7]},
      {"after": [8, 9]},
    ],
    "task_pairs": 2,
    "operations": [
      {
        "chain": 0,
        "step": "seed",
        "pc_begin": sp0["seed"][0],
        "pc_end": sp0["seed"][1],
        "mode": "FP32-MAC",
      },
      {
        "chain": 0,
        "step": "mac",
        "pc_begin": sp0["mac_first"][0],
        "pc_end": sp0["mac_first"][1],
        "mode": "BF16-MAC-TK2",
      },
      {
        "chain": 0,
        "step": "drain",
        "pc_begin": sp0["drain"][0],
        "pc_end": sp0["drain"][1],
        "mode": "FP32-MAC",
      },
      {
        "chain": 1,
        "step": "seed",
        "pc_begin": sp1["seed"][0],
        "pc_end": sp1["seed"][1],
        "mode": "FP32-MAC",
      },
      {
        "chain": 1,
        "step": "mac",
        "pc_begin": sp1["mac_first"][0],
        "pc_end": sp1["mac_first"][1],
        "mode": "BF16-MAC-TK2",
      },
      {
        "chain": 1,
        "step": "drain",
        "pc_begin": sp1["drain"][0],
        "pc_end": sp1["drain"][1],
        "mode": "FP32-MAC",
      },
      *ops_stage2,
    ],
    "views": [
      {"offset": 0, "byte_length": 64, "pc_begin": 0, "pc_end": tl, "readable": True, "writable": True},
      {"offset": 1024, "byte_length": 128, "pc_begin": 0, "pc_end": tl, "readable": True, "writable": True},
      {
        "offset": 3072,
        "byte_length": 1024,
        "pc_begin": 0,
        "pc_end": tl,
        "readable": True,
        "writable": True,
      },
      {
        "offset": 4096,
        "byte_length": 2048,
        "pc_begin": 0,
        "pc_end": tl,
        "readable": True,
        "writable": True,
      },
      {
        "offset": 6144,
        "byte_length": 1024,
        "pc_begin": 0,
        "pc_end": tl,
        "readable": True,
        "writable": True,
      },
      {
        "offset": 7168,
        "byte_length": 1024,
        "pc_begin": 0,
        "pc_end": tl,
        "readable": True,
        "writable": True,
      },
      {
        "offset": 8192,
        "byte_length": 1024,
        "pc_begin": 0,
        "pc_end": tl,
        "readable": True,
        "writable": True,
      },
      {
        "offset": 9216,
        "byte_length": 1024,
        "pc_begin": 0,
        "pc_end": tl,
        "readable": True,
        "writable": True,
      },
    ],
    "chains": [
      {
        "phase": 0,
        "source": "vrf",
        "family": "reference",
        "m": 16,
        "n": 16,
        "k": 2,
        "m_mask": 0xFFFF,
        "n_mask": 0xFFFF,
      },
      {
        "phase": 0,
        "source": "vrf",
        "family": "reference",
        "m": 16,
        "n": 16,
        "k": 2,
        "m_mask": 0xFFFF,
        "n_mask": 0xFFFF,
      },
      c2_spec,
      c3_spec,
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
      {
        "op": "binding_in",
        "binding": 1,
        "offset": 64,
        "byte_length": 64,
        "dtype": "bf16",
        "shape": [2, 16],
        "layout": "k_major",
      },
      {
        "op": "binding_in",
        "binding": 2,
        "offset": 0,
        "byte_length": 512,
        "dtype": "bf16",
        "shape": [16, 16],
        "layout": "contiguous_row_major",
      },
      {
        "op": "binding_in",
        "binding": 2,
        "offset": 512,
        "byte_length": 512,
        "dtype": "bf16",
        "shape": [16, 16],
        "layout": "contiguous_row_major",
      },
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
        "binding": 3,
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
  }
  env = {
    "reserved_bytes": 11264,
    "regions": [
      {"name": "A", "kind": "input", "offset": 0, "size_bytes": 64},
      {"name": "B", "kind": "input", "offset": 1024, "size_bytes": 128},
      {"name": "D", "kind": "input", "offset": 3072, "size_bytes": 1024},
      {"name": "W", "kind": "input", "offset": 4096, "size_bytes": 2048},
      {"name": "Y", "kind": "output", "offset": 6144, "size_bytes": 1024},
      {"name": "C", "kind": "scratch", "offset": 7168, "size_bytes": 1024},
      {"name": "T", "kind": "scratch", "offset": 8192, "size_bytes": 1024},
      {"name": "TK", "kind": "scratch", "offset": 9216, "size_bytes": 1024},
    ],
  }
  return words, policy, env


@pytest.mark.parametrize("stage2_preload", [False, True])
def test_ex5_matmul_add_matmul_vrf_and_local_preload_and_war_locks(stage2_preload: bool) -> None:
  target = _target("cu_c2_n4")
  words, policy, env = _build_ex5(target, stage2_preload=stage2_preload)
  report = _run_v4(words, policy, env, target)
  assert report["version"] == V4_VERSION
  # 2 * (16*16*2) + 2 * (16*16*32) = 1024 + 16384 = 17408 MACs (TK fanout not double-counted!)
  assert report["v4_value_proof"]["total_effective_macs"] == 17408
  # Phase 0 does NOT trigger last_use; Phase 1 WAIT 8/9 triggers last_use_cutpoint_seq!
  c0_wait = report["v4_value_proof"]["output_chains"][0]["wait_seq"]
  c3_wait = report["v4_value_proof"]["output_chains"][3]["wait_seq"]
  assert report["last_use_proof"]["cutpoint_seq_by_path"] == [c3_wait]
  assert c0_wait < c3_wait

  if stage2_preload:
    # Shared TK lock has expected_reads=64 across chains 2 & 3!
    local_locks = [lk for lk in report["source_locks"] if lk["producer_kind"] == 1]
    assert len(local_locks) == 1 and local_locks[0]["expected_reads"] == 64

    # Blocker 3: local PRELOAD WAR overwrite of TK[0] between Chain 2 and Chain 3 -> CU_OPERAND_REFILL!
    w_war = list(words)
    c3_open = w_war.index(_csr("cu.action.submit", 9))
    # Overwrite TK[0] with sh zero before Chain 3 finishes consuming TK!
    patch = [*_set_frame_ptr(28, 9216), _sh(0, 28, 0)]
    w_war[c3_open:c3_open] = patch
    delta = 4 * len(patch)
    p_war = deepcopy(policy)
    for op_row in p_war["operations"]:
      if op_row["chain"] == 3:
        op_row["pc_begin"] += delta
        op_row["pc_end"] += delta
    for field in ("load_a_begin", "load_a_end", "load_b_begin", "load_b_end"):
      p_war["chains"][3][field] += delta
    for v in p_war["views"]:
      v["pc_end"] = 4 * len(w_war)
    with pytest.raises(PackageError, match="CU_OPERAND_REFILL"):
      _run_v4(w_war, p_war, env, target)

    # Blocker 3: partial-span local PRELOAD (leave last sh of TK unwritten) -> CU_UNINITIALIZED_READ
    w_part = list(words)
    last_sh = max(i for i, w in enumerate(w_part) if (w & 0x707F) == 0x1023)
    w_part[last_sh] = _addi(0, 0, 0)
    with pytest.raises(PackageError, match="CU_UNINITIALIZED_READ"):
      _run_v4(w_part, policy, env, target)
  else:
    # Wrong transpose sh offset (swap rows 0 and 1 so all bytes are initialized) -> CU_OUTPUT_ORDER
    w_tr = list(words)
    sh_indices = [i for i, w in enumerate(w_tr) if (w & 0x707F) == 0x1023]
    w_tr[sh_indices[0]], w_tr[sh_indices[1]] = w_tr[sh_indices[1]], w_tr[sh_indices[0]]
    with pytest.raises(PackageError, match="CU_OUTPUT_ORDER"):
      _run_v4(w_tr, policy, env, target)

    # Forged a_src="local" on untouched external MOVE in Chain 0 VRF -> CU_MATRIX_INPUT
    p_forge = deepcopy(policy)
    p_forge["chain_inputs"][0]["a_src"] = "local"
    with pytest.raises(PackageError, match="CU_MATRIX_INPUT"):
      _run_v4(words, p_forge, env, target)


# ---------------------------------------------------------------------------
# 6. 3-Block L/M/D (first_group 0->1->0 & 1->0->1) + six_chain shared dyn MOVE
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("groups", [(0, 1, 0), (1, 0, 1)])
def test_three_block_lmd_first_group_and_shared_dynamic_move(groups: tuple[int, int, int]) -> None:
  target = _target("cu_c2_n1")

  # Single slot (N=1, no SELECT!), 3 chains C0(bank 0), C1(bank 1), C2(bank 0), K=2, slice_k=2.
  # ONE shared dynamic_range inbound MOVE loads A0 -> [0, 64), A1 -> [64, 128), then reuses [0, 64) for A2!
  # C2 preloads into G(groups[2]) after C0 MAC releases G(groups[0]), before WAIT C0 & OPEN C2 (Blocker 4).
  # Output uses dynamic_range outbound MOVE reusing [2048, 2560) for Y0, Y1, Y2 (Warning 4)!
  def _dyn_move(act: int, ev: int, l2_off: int, fr_off: int, length: int) -> list[int]:
    return [
      *_li(25, l2_off),
      *_li(26, fr_off),
      *_li(27, length),
      *_li(28, ev),
      _csr("cu.param.l2_offset", 25, reg=True),
      _csr("cu.param.frame_offset", 26, reg=True),
      _csr("cu.param.length", 27, reg=True),
      _csr("cu.param.token", 28, reg=True),
      _csr("cu.action.submit", act),
      _csr("event.wait", ev),
    ]

  words: list[int] = [
    *_dyn_move(0, 0, 0, 0, 64),  # A0 into [0, 64)
    *_dyn_move(0, 0, 64, 64, 64),  # A1 into DISJOINT [64, 128) while A0 lock still active!
    *_dyn_move(1, 1, 0, 1024, 64),  # B0 into [1024, 1088)
    *_dyn_move(1, 1, 64, 1088, 64),  # B1 into DISJOINT [1088, 1152)
    _csr("cu.action.submit", 2),  # phase 0 (1 inst)
    _csr("event.wait", 2),
  ]

  # Open C0 (bank 0) & C1 (bank 1) simultaneously!
  words.append(_csr("cu.action.submit", 3))  # C0
  words.extend(_cfg_matrix("reference", "FP32-MAC", 16))
  c0_seed = 4 * len(words)
  words.append(_vtzero(0))

  words.append(_csr("cu.action.submit", 4))  # C1
  words.extend(_cfg_matrix("reference", "FP32-MAC", 16))
  c1_seed = 4 * len(words)
  words.append(_vtzero(0))

  # Preload C0 into G(groups[0]) and execute C0 MAC (releasing G(groups[0]) AND A0/B0 locks!)
  words.extend([*_set_frame_ptr(5, 0), *_set_frame_ptr(6, 1024), _vsetivli(0, 16, 0xC9)])
  c0_la_b = 4 * len(words)
  words.extend([_vle16(8, 5), _addi(5, 5, 32), _vle16(12, 5)])
  c0_la_e = 4 * len(words)
  c0_lb_b = 4 * len(words)
  words.extend([_vle16(16, 6), _addi(6, 6, 32), _vle16(20, 6)])
  c0_lb_e = 4 * len(words)

  # Preload C1 into G(groups[1]) BEFORE C0 MAC (proves G0 & G1 simultaneous live!)
  words.extend([*_set_frame_ptr(5, 64), *_set_frame_ptr(6, 1088), _vsetivli(0, 16, 0xC9)])
  c1_la_b = 4 * len(words)
  words.extend([_vle16(8, 5), _addi(5, 5, 32), _vle16(12, 5)])
  c1_la_e = 4 * len(words)
  c1_lb_b = 4 * len(words)
  words.extend([_vle16(16, 6), _addi(6, 6, 32), _vle16(20, 6)])
  c1_lb_e = 4 * len(words)

  # Execute C0 MAC (consumes G(groups[0]))
  words.extend(_cfg_matrix("reference", "BF16-MAC-TK2", 16))
  c0_mac = 4 * len(words)
  words.append(_vtfmm(0, 8, 16))

  # Reload A2 into REUSED [0, 64) and B2 into REUSED [1024, 1088) now that A0/B0 locks released!
  words.extend(_dyn_move(0, 0, 128, 0, 64))
  words.extend(_dyn_move(1, 1, 128, 1024, 64))

  # Blocker 4: Preload C2 into G(groups[2]) BEFORE WAIT C0 and BEFORE OPEN C2!
  words.extend([*_set_frame_ptr(5, 0), *_set_frame_ptr(6, 1024), _vsetivli(0, 16, 0xC9)])
  c2_la_b = 4 * len(words)
  words.extend([_vle16(8, 5), _addi(5, 5, 32), _vle16(12, 5)])
  c2_la_e = 4 * len(words)
  c2_lb_b = 4 * len(words)
  words.extend([_vle16(16, 6), _addi(6, 6, 32), _vle16(20, 6)])
  c2_lb_e = 4 * len(words)

  # Execute C1 MAC while draining C0!
  words.extend(_cfg_matrix("reference", "BF16-MAC-TK2", 16))
  c1_mac = 4 * len(words)
  words.append(_vtfmm(0, 8, 16))

  # Drain C0 -> Y0 (frame [2048, 2560)), END C0, WAIT C0, outbound Y0
  words.extend([*_set_frame_ptr(6, 2048), _addi(5, 0, 0), _addi(7, 0, 16)])
  dr0_h = len(words)
  words.extend(_cfg_matrix("reference", "FP32-MAC", 16))
  c0_dr = 4 * len(words)
  words.extend(
    [
      _vtmv_v_t(4, 5),
      _vsetivli(0, 16, 0xC9),
      _vfncvtbf16(24, 4),
      _vse16(24, 6),
      _addi(6, 6, 32),
      _addi(5, 5, 1),
      _addi(7, 7, -1),
      _bne(7, 0, 4 * (dr0_h - (len(words) + 7))),
    ]
  )
  words.extend([_csr("cu.chain.end", 0), _csr("event.wait", 3)])
  words.extend(_dyn_move(6, 6, 0, 2048, 512))  # Y0 -> L2 [0, 512)

  # Now open C2 on freed AM0, seed, MAC (consuming preloaded G(groups[2])!), drain C1 & C2!
  words.append(_csr("cu.action.submit", 5))  # C2
  words.extend(_cfg_matrix("reference", "FP32-MAC", 16))
  c2_seed = 4 * len(words)
  words.append(_vtzero(0))
  words.extend(_cfg_matrix("reference", "BF16-MAC-TK2", 16))
  c2_mac = 4 * len(words)
  words.append(_vtfmm(0, 8, 16))

  # Drain C1 -> reused [2048, 2560), END C1, WAIT C1, outbound Y1 -> L2 [512, 1024)
  words.extend([*_set_frame_ptr(6, 2048), _addi(5, 0, 0), _addi(7, 0, 16)])
  dr1_h = len(words)
  words.extend(_cfg_matrix("reference", "FP32-MAC", 16))
  c1_dr = 4 * len(words)
  words.extend(
    [
      _vtmv_v_t(4, 5),
      _vsetivli(0, 16, 0xC9),
      _vfncvtbf16(24, 4),
      _vse16(24, 6),
      _addi(6, 6, 32),
      _addi(5, 5, 1),
      _addi(7, 7, -1),
      _bne(7, 0, 4 * (dr1_h - (len(words) + 7))),
    ]
  )
  words.extend([_csr("cu.chain.end", 1), _csr("event.wait", 4)])
  words.extend(_dyn_move(6, 6, 512, 2048, 512))

  # Drain C2 -> reused [2048, 2560), END C2, WAIT C2, outbound Y2 -> L2 [1024, 1536)
  words.extend([*_set_frame_ptr(6, 2048), _addi(5, 0, 0), _addi(7, 0, 16)])
  dr2_h = len(words)
  words.extend(_cfg_matrix("reference", "FP32-MAC", 16))
  c2_dr = 4 * len(words)
  words.extend(
    [
      _vtmv_v_t(4, 5),
      _vsetivli(0, 16, 0xC9),
      _vfncvtbf16(24, 4),
      _vse16(24, 6),
      _addi(6, 6, 32),
      _addi(5, 5, 1),
      _addi(7, 7, -1),
      _bne(7, 0, 4 * (dr2_h - (len(words) + 7))),
    ]
  )
  words.extend([_csr("cu.chain.end", 2), _csr("event.wait", 5)])
  words.extend(_dyn_move(6, 6, 1024, 2048, 512))
  words.extend([_csr("phase.signal", 0), _csr("phase.signal", 1), _csr("task.ret", 0)])

  tl = 4 * len(words)
  policy: dict[str, Any] = {
    "schema": V4_SCHEMA,
    "target_sha256": target["capabilities_sha256"],
    "entry_class": "cu_frame",
    "frame_bytes": 4096,
    "bindings": [
      {"name": "A", "access": "r", "byte_length": 192},
      {"name": "B", "access": "r", "byte_length": 192},
      {"name": "Y", "access": "w", "byte_length": 1536},
    ],
    "actions": [
      {
        "kind": "move",
        "carrier": "dynamic_range",
        "binding": 0,
        "direction": "l2_to_frame",
        "l2_offset": 0,
        "frame_offset": 0,
        "byte_length": 192,
        "event": 0,
      },
      {
        "kind": "move",
        "carrier": "dynamic_range",
        "binding": 1,
        "direction": "l2_to_frame",
        "l2_offset": 0,
        "frame_offset": 1024,
        "byte_length": 192,
        "event": 1,
      },
      {"kind": "phase", "instances": 1, "event": 2},
      {"kind": "chain", "logical_slot": 0, "bank": 0, "event": 3},
      {"kind": "chain", "logical_slot": 0, "bank": 1, "event": 4},
      {"kind": "chain", "logical_slot": 0, "bank": 0, "event": 5},
      {
        "kind": "move",
        "carrier": "dynamic_range",
        "binding": 2,
        "direction": "frame_to_l2",
        "l2_offset": 0,
        "frame_offset": 2048,
        "byte_length": 1536,
        "event": 6,
      },
    ],
    "events": [
      {"after": []},
      {"after": []},
      {"after": []},
      {"after": [2]},
      {"after": [2]},
      {"after": [2]},
      {"after": []},
    ],
    "task_pairs": 1,
    "operations": [
      {"chain": 0, "step": "seed", "pc_begin": c0_seed, "pc_end": c0_seed + 4, "mode": "FP32-MAC"},
      {"chain": 0, "step": "mac", "pc_begin": c0_mac, "pc_end": c0_mac + 4, "mode": "BF16-MAC-TK2"},
      {"chain": 0, "step": "drain", "pc_begin": c0_dr, "pc_end": c0_dr + 4, "mode": "FP32-MAC"},
      {"chain": 1, "step": "seed", "pc_begin": c1_seed, "pc_end": c1_seed + 4, "mode": "FP32-MAC"},
      {"chain": 1, "step": "mac", "pc_begin": c1_mac, "pc_end": c1_mac + 4, "mode": "BF16-MAC-TK2"},
      {"chain": 1, "step": "drain", "pc_begin": c1_dr, "pc_end": c1_dr + 4, "mode": "FP32-MAC"},
      {"chain": 2, "step": "seed", "pc_begin": c2_seed, "pc_end": c2_seed + 4, "mode": "FP32-MAC"},
      {"chain": 2, "step": "mac", "pc_begin": c2_mac, "pc_end": c2_mac + 4, "mode": "BF16-MAC-TK2"},
      {"chain": 2, "step": "drain", "pc_begin": c2_dr, "pc_end": c2_dr + 4, "mode": "FP32-MAC"},
    ],
    "views": [
      {"offset": 0, "byte_length": 192, "pc_begin": 0, "pc_end": tl, "readable": True, "writable": True},
      {"offset": 1024, "byte_length": 192, "pc_begin": 0, "pc_end": tl, "readable": True, "writable": True},
      {
        "offset": 2048,
        "byte_length": 1536,
        "pc_begin": 0,
        "pc_end": tl,
        "readable": True,
        "writable": True,
      },
    ],
    "chains": [
      {
        "phase": 0,
        "source": "preload",
        "family": "reference",
        "m": 16,
        "n": 16,
        "k": 2,
        "m_mask": 0xFFFF,
        "n_mask": 0xFFFF,
        "slice_k": 2,
        "first_group": groups[0],
        "a_view": 0,
        "b_view": 1,
        "a_offset": 0,
        "b_offset": 0,
        "a_stride": 32,
        "b_stride": 32,
        "load_a_begin": c0_la_b,
        "load_a_end": c0_la_e,
        "load_b_begin": c0_lb_b,
        "load_b_end": c0_lb_e,
        "a_ref": 0,
        "b_ref": 1,
      },
      {
        "phase": 0,
        "source": "preload",
        "family": "reference",
        "m": 16,
        "n": 16,
        "k": 2,
        "m_mask": 0xFFFF,
        "n_mask": 0xFFFF,
        "slice_k": 2,
        "first_group": groups[1],
        "a_view": 0,
        "b_view": 1,
        "a_offset": 64,
        "b_offset": 64,
        "a_stride": 32,
        "b_stride": 32,
        "load_a_begin": c1_la_b,
        "load_a_end": c1_la_e,
        "load_b_begin": c1_lb_b,
        "load_b_end": c1_lb_e,
        "a_ref": 0,
        "b_ref": 1,
      },
      {
        "phase": 0,
        "source": "preload",
        "family": "reference",
        "m": 16,
        "n": 16,
        "k": 2,
        "m_mask": 0xFFFF,
        "n_mask": 0xFFFF,
        "slice_k": 2,
        "first_group": groups[2],
        "a_view": 0,
        "b_view": 1,
        "a_offset": 0,
        "b_offset": 0,
        "a_stride": 32,
        "b_stride": 32,
        "load_a_begin": c2_la_b,
        "load_a_end": c2_la_e,
        "load_b_begin": c2_lb_b,
        "load_b_end": c2_lb_e,
        "a_ref": 0,
        "b_ref": 1,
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
      {
        "op": "binding_in",
        "binding": 0,
        "offset": 64,
        "byte_length": 64,
        "dtype": "bf16",
        "shape": [2, 16],
        "layout": "k_major",
      },
      {
        "op": "binding_in",
        "binding": 1,
        "offset": 64,
        "byte_length": 64,
        "dtype": "bf16",
        "shape": [2, 16],
        "layout": "k_major",
      },
      {
        "op": "binding_in",
        "binding": 0,
        "offset": 128,
        "byte_length": 64,
        "dtype": "bf16",
        "shape": [2, 16],
        "layout": "k_major",
      },
      {
        "op": "binding_in",
        "binding": 1,
        "offset": 128,
        "byte_length": 64,
        "dtype": "bf16",
        "shape": [2, 16],
        "layout": "k_major",
      },
      {"op": "chain_acc", "chain": 0, "occurrence": 0},
      {"op": "narrow_rne", "in": [6]},
      {"op": "chain_acc", "chain": 1, "occurrence": 0},
      {"op": "narrow_rne", "in": [8]},
      {"op": "chain_acc", "chain": 2, "occurrence": 0},
      {"op": "narrow_rne", "in": [10]},
    ],
    "chain_inputs": [
      {"a": 0, "b": 1, "a_src": "external", "b_src": "external"},
      {"a": 2, "b": 3, "a_src": "external", "b_src": "external"},
      {"a": 4, "b": 5, "a_src": "external", "b_src": "external"},
    ],
    "outputs": [
      {
        "binding": 2,
        "l2_offset": 0,
        "byte_length": 512,
        "dtype": "bf16",
        "layout": "contiguous_row_major",
        "shape": [16, 16],
        "value_id": 7,
      },
      {
        "binding": 2,
        "l2_offset": 512,
        "byte_length": 512,
        "dtype": "bf16",
        "layout": "contiguous_row_major",
        "shape": [16, 16],
        "value_id": 9,
      },
      {
        "binding": 2,
        "l2_offset": 1024,
        "byte_length": 512,
        "dtype": "bf16",
        "layout": "contiguous_row_major",
        "shape": [16, 16],
        "value_id": 11,
      },
    ],
    "last_use": {"mode": "final_matrix_wait", "final_phase": 0, "wait_events": [3, 4, 5]},
  }
  env = {
    "reserved_bytes": 4096,
    "regions": [
      {"name": "A", "kind": "input", "offset": 0, "size_bytes": 192},
      {"name": "B", "kind": "input", "offset": 1024, "size_bytes": 192},
      {"name": "Y", "kind": "output", "offset": 2048, "size_bytes": 1536},
    ],
  }
  report = _run_v4(words, policy, env, target)
  assert report["v4_value_proof"]["total_effective_macs"] == 1536
  assert [s["operand_group"] for s in report["operand_slices"]] == list(groups)
  assert [s["first_group"] for s in report["operand_slices"]] == list(groups)
  # Notice: Y region has size 1536, yet we only wrote [2048, 2560) 3 times — Warning 4 passes cleanly!
  assert report["settled_l2_outputs"] == {"Y": [[0, 1536]]}

  if groups == (0, 1, 0):
    # Negative: N=1 forbids SELECT -> CU_N1_SELECTOR_FORBIDDEN
    w_sel = list(words)
    w_sel[c0_seed // 4 - 1] = _csr("cu.chain.select", 0)
    with pytest.raises(PackageError, match="CU_N1_SELECTOR_FORBIDDEN"):
      _run_v4(w_sel, policy, env, target)

    # Negative: overlapping N=1 parent windows -> CU_N1_AMBIGUOUS_PARENT
    p_amb = deepcopy(policy)
    p_amb["operations"][3]["pc_begin"] = c0_seed
    with pytest.raises(PackageError, match="CU_N1_AMBIGUOUS_PARENT"):
      _run_v4(words, p_amb, env, target)

    # Negative: C1 assigned same first_group as C0 while C0 is still live -> CU_OPERAND_GROUP_BUSY
    p_busy = deepcopy(policy)
    p_busy["chains"][1]["first_group"] = 0
    with pytest.raises(PackageError, match="CU_OPERAND_GROUP_BUSY"):
      _run_v4(words, p_busy, env, target)

    # Negative (Blocker 4): invalid unaligned mt=1 -> CU_OPERATION_MT
    w_mt = list(words)
    w_mt[c0_seed // 4] = _vtzero(1)
    with pytest.raises(PackageError, match="CU_OPERATION_MT"):
      _run_v4(w_mt, policy, env, target)

    # Negative (Blocker 4): mismatched chain mt (seed mt=0, mac mt=4) -> CU_OPERATION_MT
    w_mt2 = list(words)
    w_mt2[c0_mac // 4] = _vtfmm(4, 8, 16)
    with pytest.raises(PackageError, match="CU_OPERATION_MT"):
      _run_v4(w_mt2, policy, env, target)


# ---------------------------------------------------------------------------
# 7. 12x11x5 Tail Geometry (reference 2+2+1 AND c048_tm12 1x5 -> 660 MACs)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("family", "tk_seq"), [("reference", [2, 2, 1]), ("c048_tm12", [1, 1, 1, 1, 1])])
def test_12x11x5_tail_geometry_both_families(family: str, tk_seq: list[int]) -> None:
  target = _target("cu_c2_n3")
  words: list[int] = [
    _csr("cu.action.submit", 0),
    _csr("event.wait", 0),
    _csr("cu.action.submit", 1),
    _csr("event.wait", 1),
    _csr("cu.action.submit", 2),
    _csr("event.wait", 2),
  ]
  fp_mode = "FP32-MAC" if family == "reference" else "FP32-TAIL"
  words.append(_csr("cu.action.submit", 3))
  words.extend(_cfg_matrix(family, fp_mode, 16))
  words.append(_csr("cu.chain.select", 0))
  seed_pc = 4 * len(words)
  words.append(_vtzero(0))

  mac_tk2_pcs: list[int] = []
  mac_tk1_pcs: list[int] = []
  k_cur = 0
  for tk in tk_seq:
    mac_mode = ("BF16-MAC-TK2" if tk == 2 else "BF16-MAC-TK1") if family == "reference" else "BF16-TAIL"
    for j in range(tk):
      words.extend(
        [
          *_set_frame_ptr(5, (k_cur + j) * 24),
          _vsetivli(0, 12, 0xC9),
          _vle16(8 + 4 * j, 5),
          *_set_frame_ptr(6, 1024 + (k_cur + j) * 22),
          _vsetivli(0, 11, 0xC9),
          _vle16(16 + 4 * j, 6),
        ]
      )
    words.extend(_cfg_matrix(family, mac_mode, 11))
    op_idx = 1 if (family == "c048_tm12" or tk == 2) else 2
    words.append(_csr("cu.chain.select", op_idx))
    if op_idx == 1:
      mac_tk2_pcs.append(4 * len(words))
    else:
      mac_tk1_pcs.append(4 * len(words))
    words.append(_vtfmm(0, 8, 16))
    k_cur += tk

  drain_op = 3 if family == "reference" else 2
  drain_pcs: list[int] = []
  words.extend(_set_frame_ptr(6, 2048))
  for r in range(12):
    words.extend(_cfg_matrix(family, fp_mode, 16))
    words.extend(_li(5, r))
    words.append(_csr("cu.chain.select", drain_op))
    drain_pcs.append(4 * len(words))
    words.extend(
      [_vtmv_v_t(4, 5), _vsetivli(0, 11, 0xC9), _vfncvtbf16(24, 4), _vse16(24, 6), _addi(6, 6, 22)]
    )
  words.extend(
    [
      _csr("cu.chain.end", 0),
      _csr("event.wait", 3),
      _csr("phase.signal", 0),
      _csr("cu.action.submit", 4),
      _csr("event.wait", 4),
      _csr("phase.signal", 1),
      _csr("task.ret", 0),
    ]
  )
  tl = 4 * len(words)
  ops: list[dict[str, Any]] = [
    {"chain": 0, "step": "seed", "pc_begin": seed_pc, "pc_end": seed_pc + 4, "mode": fp_mode},
    {
      "chain": 0,
      "step": "mac",
      "pc_begin": min(mac_tk2_pcs),
      "pc_end": max(mac_tk2_pcs) + 4,
      "mode": "BF16-MAC-TK2" if family == "reference" else "BF16-TAIL",
    },
  ]
  if family == "reference":
    ops.append(
      {
        "chain": 0,
        "step": "mac",
        "pc_begin": min(mac_tk1_pcs),
        "pc_end": max(mac_tk1_pcs) + 4,
        "mode": "BF16-MAC-TK1",
      }
    )
  ops.append(
    {"chain": 0, "step": "drain", "pc_begin": min(drain_pcs), "pc_end": max(drain_pcs) + 4, "mode": fp_mode}
  )

  policy: dict[str, Any] = {
    "schema": V4_SCHEMA,
    "target_sha256": target["capabilities_sha256"],
    "entry_class": "cu_frame",
    "frame_bytes": 3072,
    "bindings": [
      {"name": "A", "access": "r", "byte_length": 120},
      {"name": "B", "access": "r", "byte_length": 110},
      {"name": "Y", "access": "w", "byte_length": 264},
    ],
    "actions": [
      {
        "kind": "move",
        "carrier": "static_index",
        "binding": 0,
        "direction": "l2_to_frame",
        "l2_offset": 0,
        "frame_offset": 0,
        "byte_length": 120,
        "event": 0,
      },
      {
        "kind": "move",
        "carrier": "static_index",
        "binding": 1,
        "direction": "l2_to_frame",
        "l2_offset": 0,
        "frame_offset": 1024,
        "byte_length": 110,
        "event": 1,
      },
      {"kind": "phase", "instances": 1, "event": 2},
      {"kind": "chain", "logical_slot": 0, "bank": 0, "event": 3},
      {
        "kind": "move",
        "carrier": "static_index",
        "binding": 2,
        "direction": "frame_to_l2",
        "l2_offset": 0,
        "frame_offset": 2048,
        "byte_length": 264,
        "event": 4,
      },
    ],
    "events": [{"after": []}, {"after": []}, {"after": [0, 1]}, {"after": [2]}, {"after": [3]}],
    "task_pairs": 1,
    "operations": ops,
    "views": [
      {"offset": 0, "byte_length": 120, "pc_begin": 0, "pc_end": tl, "readable": True, "writable": True},
      {"offset": 1024, "byte_length": 110, "pc_begin": 0, "pc_end": tl, "readable": True, "writable": True},
      {"offset": 2048, "byte_length": 264, "pc_begin": 0, "pc_end": tl, "readable": True, "writable": True},
    ],
    "chains": [
      {
        "phase": 0,
        "source": "vrf",
        "family": family,
        "m": 12,
        "n": 11,
        "k": 5,
        "m_mask": (1 << 12) - 1,
        "n_mask": (1 << 11) - 1,
      }
    ],
    "values": [
      {
        "op": "binding_in",
        "binding": 0,
        "offset": 0,
        "byte_length": 120,
        "dtype": "bf16",
        "shape": [5, 12],
        "layout": "k_major",
      },
      {
        "op": "binding_in",
        "binding": 1,
        "offset": 0,
        "byte_length": 110,
        "dtype": "bf16",
        "shape": [5, 11],
        "layout": "k_major",
      },
      {"op": "chain_acc", "chain": 0, "occurrence": 0},
      {"op": "narrow_rne", "in": [2]},
    ],
    "chain_inputs": [{"a": 0, "b": 1, "a_src": "external", "b_src": "external"}],
    "outputs": [
      {
        "binding": 2,
        "l2_offset": 0,
        "byte_length": 264,
        "dtype": "bf16",
        "layout": "contiguous_row_major",
        "shape": [12, 11],
        "value_id": 3,
      }
    ],
    "last_use": {"mode": "whole_task"},
  }
  env = {
    "reserved_bytes": 3072,
    "regions": [
      {"name": "A", "kind": "input", "offset": 0, "size_bytes": 120},
      {"name": "B", "kind": "input", "offset": 1024, "size_bytes": 110},
      {"name": "Y", "kind": "output", "offset": 2048, "size_bytes": 264},
    ],
  }
  rep = _run_v4(words, policy, env, target)
  assert rep["v4_value_proof"]["total_effective_macs"] == 660
  assert rep["last_use_proof"] == {"mode": "whole_task", "post_cutpoint_phase_reachable": False}


# ---------------------------------------------------------------------------
# 8. last_use Lockout (Blocker 5), Deadlock/Self-Lock, Version Isolation & O(1) K
# ---------------------------------------------------------------------------


def test_last_use_lockout_deadlock_self_lock_and_version_isolation() -> None:
  target = _target("cu_c2_n4")
  words, policy, env = _build_ex5(target, stage2_preload=False)

  # Blocker 5 negative 1: submitting a matrix phase AFTER last_use cutpoint -> CU_PHASE_ORDER
  w_post = list(words)
  w9_idx = w_post.index(_csr("event.wait", 9))
  w_post.insert(w9_idx + 1, _csr("cu.action.submit", 4))
  p_post = deepcopy(policy)
  for v in p_post["views"]:
    v["pc_end"] = 4 * len(w_post)
  with pytest.raises(PackageError, match="CU_PHASE_ORDER"):
    _run_v4(w_post, p_post, env, target)

  # Blocker 5 negative 2: msetmtype AFTER last_use cutpoint -> CU_PHASE_ORDER
  w_mset = list(words)
  w_mset.insert(w9_idx + 1, _msetmtype(0, 0))
  with pytest.raises(PackageError, match="CU_PHASE_ORDER"):
    _run_v4(w_mset, p_post, env, target)

  # Blocker 5 negative 3: reopen chain 2 in final_phase after wait_event 8 completed -> CU_PHASE_ORDER
  w_reopen = list(words)
  c2_end = w_reopen.index(_csr("cu.chain.end", 2))
  # Move WAIT 8 right after END 2, then try to reopen chain 2 (action 8) while chain 3 keeps phase 1 alive!
  w_reopen.remove(_csr("event.wait", 8))
  w_reopen[c2_end + 1 : c2_end + 1] = [_csr("event.wait", 8), _csr("cu.action.submit", 8)]
  p_re = deepcopy(policy)
  for op_row in p_re["operations"]:
    if op_row["chain"] == 3:
      op_row["pc_begin"] += 8
      op_row["pc_end"] += 8
  for v in p_re["views"]:
    v["pc_end"] = 4 * len(w_reopen)
  with pytest.raises(PackageError, match="CU_PHASE_ORDER"):
    _run_v4(w_reopen, p_re, env, target)

  # Deadlock / self-lock 1: WAIT before producer -> CU_WAIT_BEFORE_PRODUCER
  w_pow, p_pow, e_pow = _build_ex1_pow(target)
  w_wait_first = list(w_pow)
  w_wait_first[0], w_wait_first[1] = w_wait_first[1], w_wait_first[0]
  with pytest.raises(PackageError, match="CU_WAIT_BEFORE_PRODUCER"):
    _run_v4(w_wait_first, p_pow, e_pow, target)

  # Deadlock / self-lock 2: WAIT on chain BEFORE nexus.cu.chain.end -> CU_WAIT_BEFORE_PRODUCER
  w_no_end = list(words)
  end0 = w_no_end.index(_csr("cu.chain.end", 0))
  w_no_end[end0] = _csr("event.wait", 5)
  with pytest.raises(PackageError, match="CU_WAIT_BEFORE_PRODUCER"):
    _run_v4(w_no_end, policy, env, target)

  # Version isolation 1: mixed v3 policy relabeled as v4 (missing v4 fields) -> CU_POLICY_VERSION
  p_mixed = deepcopy(p_pow)
  del p_mixed["chain_inputs"]
  with pytest.raises(PackageError, match="CU_POLICY_VERSION"):
    _run_v4(w_pow, p_mixed, e_pow, target)

  # Version isolation 2: v1/v2 policy carrying v4-only key ("values") -> CU_POLICY_VERSION
  p_v1_leak = {
    "frame_bytes": 4,
    "bindings": [{"name": "X", "access": "r", "byte_length": 2}],
    "actions": [],
    "events": [],
    "values": [],
  }
  with pytest.raises(PackageError, match="CU_POLICY_VERSION"):
    _run_v4(w_pow, p_v1_leak, e_pow, target)

  # Version isolation 3: suspended D-variant cu_c2_n3_rvv rejected -> CU_TARGET
  rvv_target = _target("cu_c2_n3_rvv")
  p_rvv = deepcopy(p_pow)
  p_rvv["target_sha256"] = rvv_target["capabilities_sha256"]
  with pytest.raises(PackageError, match="CU_TARGET"):
    _run_v4(w_pow, p_rvv, e_pow, rvv_target)

  # Warning 6: O(1) rejection of huge U32 K (even 4294967294) & provable-step K=100000 -> CU_RANGE
  for big_k in (4294967294, 100000):
    p_huge_k = deepcopy(policy)
    p_huge_k["chains"][0]["k"] = big_k
    p_huge_k["chains"][1]["k"] = big_k
    p_huge_k["values"][0]["shape"] = [big_k, 16]
    p_huge_k["values"][0]["byte_length"] = big_k * 32
    p_huge_k["values"][1]["shape"] = [big_k, 16]
    p_huge_k["values"][1]["byte_length"] = big_k * 32
    p_huge_k["values"][2]["shape"] = [big_k, 16]
    p_huge_k["values"][2]["byte_length"] = big_k * 32
    if big_k == 100000:
      p_huge_k["bindings"][0]["byte_length"] = big_k * 32
      p_huge_k["bindings"][1]["byte_length"] = 2 * big_k * 32
      p_huge_k["values"][2]["offset"] = big_k * 32
    with pytest.raises(PackageError, match=r"CU_RANGE|CU_OVERFLOW"):
      _run_v4(words, p_huge_k, env, target)


# ---------------------------------------------------------------------------
# 9. Checkpoint 5 Regression Tests: Cross-Phase Preload PC, Combined Prefetch
#    Offset Alignment (No Phantom Lock), and Positive Nested Countdown Loops
# ---------------------------------------------------------------------------


def test_cross_phase_preload_pc_window_rejected() -> None:
  target = _target("cu_c2_n4")
  words, policy, env = _build_ex5(target, stage2_preload=True)
  # Locate the first ordinary VRF vle16.v executed during Phase 0 (Chain 0).
  phase0_vle_idx = next(i for i, w in enumerate(words) if w == _vle16(8, 5))
  phase0_vle_pc = 4 * phase0_vle_idx

  # Move Phase 1 Chain 2's load_a window onto Phase 0's vle16.v PC (disjoint from all other windows).
  # Executing vle16.v during Phase 0 at a PC inside Phase 1's sealed preload window MUST fail closed
  # with CU_OPERAND_WAIT rather than silently executing as an ordinary VRF load.
  p_cross = deepcopy(policy)
  p_cross["chains"][2]["load_a_begin"] = phase0_vle_pc
  p_cross["chains"][2]["load_a_end"] = phase0_vle_pc + 4
  with pytest.raises(PackageError, match="CU_OPERAND_WAIT"):
    _run_v4(words, p_cross, env, target)


def test_combined_prefetch_move_and_frame_reuse_no_phantom_lock() -> None:
  """Single combined prefetch MOVE covering C0+C1 must not phantom-activate C2's reuse lock."""
  target = _target("cu_c2_n1")

  def _dyn_move(act: int, ev: int, l2_off: int, f_off: int, length: int) -> list[int]:
    return [
      *_li(25, l2_off),
      *_li(26, f_off),
      *_li(27, length),
      *_li(28, ev),
      _csr("cu.param.l2_offset", 25, reg=True),
      _csr("cu.param.frame_offset", 26, reg=True),
      _csr("cu.param.length", 27, reg=True),
      _csr("cu.param.token", 28, reg=True),
      _csr("cu.action.submit", act),
      _csr("event.wait", ev),
    ]

  def _build(*, reload_l2_off: int) -> tuple[list[int], dict[str, Any], dict[str, Any]]:
    words: list[int] = [
      # Single combined prefetch MOVE covers C0 (L2[0..64)->Frame[0..64))
      # and C1 (L2[64..128)->Frame[64..128)).
      # C2 will reuse Frame[0..64) for L2[64..128): both Frame[0..64) and L2[64..128) lie inside [0..128),
      # but (0 - 0) != (64 - 0), so C2's lock MUST NOT activate during this prefetch MOVE!
      *_dyn_move(0, 0, 0, 0, 128),
      *_dyn_move(1, 1, 0, 1024, 128),
      _csr("cu.action.submit", 2),  # phase 0 (1 inst)
      _csr("event.wait", 2),
    ]
    # Open C0 (bank 0) and C1 (bank 1)
    words.append(_csr("cu.action.submit", 3))
    words.extend(_cfg_matrix("reference", "FP32-MAC", 16))
    c0_seed = 4 * len(words)
    words.append(_vtzero(0))

    words.append(_csr("cu.action.submit", 4))
    words.extend(_cfg_matrix("reference", "FP32-MAC", 16))
    c1_seed = 4 * len(words)
    words.append(_vtzero(0))

    # Preload C0 -> G0, Preload C1 -> G1
    words.extend([*_set_frame_ptr(5, 0), *_set_frame_ptr(6, 1024), _vsetivli(0, 16, 0xC9)])
    c0_la_b = 4 * len(words)
    words.extend([_vle16(8, 5), _addi(5, 5, 32), _vle16(12, 5)])
    c0_la_e = 4 * len(words)
    c0_lb_b = 4 * len(words)
    words.extend([_vle16(16, 6), _addi(6, 6, 32), _vle16(20, 6)])
    c0_lb_e = 4 * len(words)

    words.extend([*_set_frame_ptr(5, 64), *_set_frame_ptr(6, 1088), _vsetivli(0, 16, 0xC9)])
    c1_la_b = 4 * len(words)
    words.extend([_vle16(8, 5), _addi(5, 5, 32), _vle16(12, 5)])
    c1_la_e = 4 * len(words)
    c1_lb_b = 4 * len(words)
    words.extend([_vle16(16, 6), _addi(6, 6, 32), _vle16(20, 6)])
    c1_lb_e = 4 * len(words)

    # C0 MAC releases G0 and Frame[0..64)/Frame[1024..1088)
    words.extend(_cfg_matrix("reference", "BF16-MAC-TK2", 16))
    c0_mac = 4 * len(words)
    words.append(_vtfmm(0, 8, 16))

    # Reload Frame[0..64) from L2[reload_l2_off..+64) for C2!
    words.extend(_dyn_move(0, 0, reload_l2_off, 0, 64))
    words.extend(_dyn_move(1, 1, reload_l2_off, 1024, 64))

    # Preload C2 into G0 BEFORE WAIT C0 and OPEN C2
    words.extend([*_set_frame_ptr(5, 0), *_set_frame_ptr(6, 1024), _vsetivli(0, 16, 0xC9)])
    c2_la_b = 4 * len(words)
    words.extend([_vle16(8, 5), _addi(5, 5, 32), _vle16(12, 5)])
    c2_la_e = 4 * len(words)
    c2_lb_b = 4 * len(words)
    words.extend([_vle16(16, 6), _addi(6, 6, 32), _vle16(20, 6)])
    c2_lb_e = 4 * len(words)

    # C1 MAC
    words.extend(_cfg_matrix("reference", "BF16-MAC-TK2", 16))
    c1_mac = 4 * len(words)
    words.append(_vtfmm(0, 8, 16))

    # Drain C0, END, WAIT, outbound Y0
    words.extend([*_set_frame_ptr(6, 2048), _addi(5, 0, 0), _addi(7, 0, 16)])
    dr0_h = len(words)
    words.extend(_cfg_matrix("reference", "FP32-MAC", 16))
    c0_dr = 4 * len(words)
    words.extend(
      [
        _vtmv_v_t(4, 5),
        _vsetivli(0, 16, 0xC9),
        _vfncvtbf16(24, 4),
        _vse16(24, 6),
        _addi(6, 6, 32),
        _addi(5, 5, 1),
        _addi(7, 7, -1),
        _bne(7, 0, 4 * (dr0_h - (len(words) + 7))),
      ]
    )
    words.extend([_csr("cu.chain.end", 0), _csr("event.wait", 3)])
    words.extend(_dyn_move(6, 6, 0, 2048, 512))

    # Open C2, seed, MAC
    words.append(_csr("cu.action.submit", 5))
    words.extend(_cfg_matrix("reference", "FP32-MAC", 16))
    c2_seed = 4 * len(words)
    words.append(_vtzero(0))
    words.extend(_cfg_matrix("reference", "BF16-MAC-TK2", 16))
    c2_mac = 4 * len(words)
    words.append(_vtfmm(0, 8, 16))

    # Drain C1 -> Y1
    words.extend([*_set_frame_ptr(6, 2048), _addi(5, 0, 0), _addi(7, 0, 16)])
    dr1_h = len(words)
    words.extend(_cfg_matrix("reference", "FP32-MAC", 16))
    c1_dr = 4 * len(words)
    words.extend(
      [
        _vtmv_v_t(4, 5),
        _vsetivli(0, 16, 0xC9),
        _vfncvtbf16(24, 4),
        _vse16(24, 6),
        _addi(6, 6, 32),
        _addi(5, 5, 1),
        _addi(7, 7, -1),
        _bne(7, 0, 4 * (dr1_h - (len(words) + 7))),
      ]
    )
    words.extend([_csr("cu.chain.end", 1), _csr("event.wait", 4)])
    words.extend(_dyn_move(6, 6, 512, 2048, 512))

    # Drain C2 -> Y2
    words.extend([*_set_frame_ptr(6, 2048), _addi(5, 0, 0), _addi(7, 0, 16)])
    dr2_h = len(words)
    words.extend(_cfg_matrix("reference", "FP32-MAC", 16))
    c2_dr = 4 * len(words)
    words.extend(
      [
        _vtmv_v_t(4, 5),
        _vsetivli(0, 16, 0xC9),
        _vfncvtbf16(24, 4),
        _vse16(24, 6),
        _addi(6, 6, 32),
        _addi(5, 5, 1),
        _addi(7, 7, -1),
        _bne(7, 0, 4 * (dr2_h - (len(words) + 7))),
      ]
    )
    words.extend([_csr("cu.chain.end", 2), _csr("event.wait", 5)])
    words.extend(_dyn_move(6, 6, 1024, 2048, 512))
    words.extend([_csr("phase.signal", 0), _csr("phase.signal", 1), _csr("task.ret", 0)])

    tl = 4 * len(words)
    policy: dict[str, Any] = {
      "schema": V4_SCHEMA,
      "target_sha256": target["capabilities_sha256"],
      "entry_class": "cu_frame",
      "frame_bytes": 4096,
      "bindings": [
        {"name": "A", "access": "r", "byte_length": 128},
        {"name": "B", "access": "r", "byte_length": 128},
        {"name": "Y", "access": "w", "byte_length": 1536},
      ],
      "actions": [
        {
          "kind": "move",
          "carrier": "dynamic_range",
          "binding": 0,
          "direction": "l2_to_frame",
          "l2_offset": 0,
          "frame_offset": 0,
          "byte_length": 128,
          "event": 0,
        },
        {
          "kind": "move",
          "carrier": "dynamic_range",
          "binding": 1,
          "direction": "l2_to_frame",
          "l2_offset": 0,
          "frame_offset": 1024,
          "byte_length": 128,
          "event": 1,
        },
        {"kind": "phase", "instances": 1, "event": 2},
        {"kind": "chain", "logical_slot": 0, "bank": 0, "event": 3},
        {"kind": "chain", "logical_slot": 0, "bank": 1, "event": 4},
        {"kind": "chain", "logical_slot": 0, "bank": 0, "event": 5},
        {
          "kind": "move",
          "carrier": "dynamic_range",
          "binding": 2,
          "direction": "frame_to_l2",
          "l2_offset": 0,
          "frame_offset": 2048,
          "byte_length": 1536,
          "event": 6,
        },
      ],
      "events": [
        {"after": []},
        {"after": []},
        {"after": []},
        {"after": [2]},
        {"after": [2]},
        {"after": [2]},
        {"after": []},
      ],
      "task_pairs": 1,
      "operations": [
        {"chain": 0, "step": "seed", "pc_begin": c0_seed, "pc_end": c0_seed + 4, "mode": "FP32-MAC"},
        {"chain": 0, "step": "mac", "pc_begin": c0_mac, "pc_end": c0_mac + 4, "mode": "BF16-MAC-TK2"},
        {"chain": 0, "step": "drain", "pc_begin": c0_dr, "pc_end": c0_dr + 4, "mode": "FP32-MAC"},
        {"chain": 1, "step": "seed", "pc_begin": c1_seed, "pc_end": c1_seed + 4, "mode": "FP32-MAC"},
        {"chain": 1, "step": "mac", "pc_begin": c1_mac, "pc_end": c1_mac + 4, "mode": "BF16-MAC-TK2"},
        {"chain": 1, "step": "drain", "pc_begin": c1_dr, "pc_end": c1_dr + 4, "mode": "FP32-MAC"},
        {"chain": 2, "step": "seed", "pc_begin": c2_seed, "pc_end": c2_seed + 4, "mode": "FP32-MAC"},
        {"chain": 2, "step": "mac", "pc_begin": c2_mac, "pc_end": c2_mac + 4, "mode": "BF16-MAC-TK2"},
        {"chain": 2, "step": "drain", "pc_begin": c2_dr, "pc_end": c2_dr + 4, "mode": "FP32-MAC"},
      ],
      "views": [
        {"offset": 0, "byte_length": 128, "pc_begin": 0, "pc_end": tl, "readable": True, "writable": True},
        {
          "offset": 1024,
          "byte_length": 128,
          "pc_begin": 0,
          "pc_end": tl,
          "readable": True,
          "writable": True,
        },
        {
          "offset": 2048,
          "byte_length": 1536,
          "pc_begin": 0,
          "pc_end": tl,
          "readable": True,
          "writable": True,
        },
      ],
      "chains": [
        {
          "phase": 0,
          "source": "preload",
          "family": "reference",
          "m": 16,
          "n": 16,
          "k": 2,
          "m_mask": 0xFFFF,
          "n_mask": 0xFFFF,
          "slice_k": 2,
          "first_group": 0,
          "a_view": 0,
          "b_view": 1,
          "a_offset": 0,
          "b_offset": 0,
          "a_stride": 32,
          "b_stride": 32,
          "load_a_begin": c0_la_b,
          "load_a_end": c0_la_e,
          "load_b_begin": c0_lb_b,
          "load_b_end": c0_lb_e,
          "a_ref": 0,
          "b_ref": 1,
        },
        {
          "phase": 0,
          "source": "preload",
          "family": "reference",
          "m": 16,
          "n": 16,
          "k": 2,
          "m_mask": 0xFFFF,
          "n_mask": 0xFFFF,
          "slice_k": 2,
          "first_group": 1,
          "a_view": 0,
          "b_view": 1,
          "a_offset": 64,
          "b_offset": 64,
          "a_stride": 32,
          "b_stride": 32,
          "load_a_begin": c1_la_b,
          "load_a_end": c1_la_e,
          "load_b_begin": c1_lb_b,
          "load_b_end": c1_lb_e,
          "a_ref": 0,
          "b_ref": 1,
        },
        {
          "phase": 0,
          "source": "preload",
          "family": "reference",
          "m": 16,
          "n": 16,
          "k": 2,
          "m_mask": 0xFFFF,
          "n_mask": 0xFFFF,
          "slice_k": 2,
          "first_group": 0,
          "a_view": 0,
          "b_view": 1,
          "a_offset": 0,
          "b_offset": 0,
          "a_stride": 32,
          "b_stride": 32,
          "load_a_begin": c2_la_b,
          "load_a_end": c2_la_e,
          "load_b_begin": c2_lb_b,
          "load_b_end": c2_lb_e,
          "a_ref": 0,
          "b_ref": 1,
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
          "binding": 0,
          "offset": 64,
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
        {
          "op": "binding_in",
          "binding": 1,
          "offset": 64,
          "byte_length": 64,
          "dtype": "bf16",
          "shape": [2, 16],
          "layout": "k_major",
        },
        {"op": "chain_acc", "chain": 0, "occurrence": 0},
        {"op": "narrow_rne", "in": [4]},
        {"op": "chain_acc", "chain": 1, "occurrence": 0},
        {"op": "narrow_rne", "in": [6]},
        {"op": "chain_acc", "chain": 2, "occurrence": 0},
        {"op": "narrow_rne", "in": [8]},
      ],
      "chain_inputs": [
        {"a": 0, "b": 2, "a_src": "external", "b_src": "external"},
        {"a": 1, "b": 3, "a_src": "external", "b_src": "external"},
        {"a": 1, "b": 3, "a_src": "external", "b_src": "external"},
      ],
      "outputs": [
        {
          "binding": 2,
          "l2_offset": 0,
          "byte_length": 512,
          "dtype": "bf16",
          "layout": "contiguous_row_major",
          "shape": [16, 16],
          "value_id": 5,
        },
        {
          "binding": 2,
          "l2_offset": 512,
          "byte_length": 512,
          "dtype": "bf16",
          "layout": "contiguous_row_major",
          "shape": [16, 16],
          "value_id": 7,
        },
        {
          "binding": 2,
          "l2_offset": 1024,
          "byte_length": 512,
          "dtype": "bf16",
          "layout": "contiguous_row_major",
          "shape": [16, 16],
          "value_id": 9,
        },
      ],
      "last_use": {"mode": "whole_task"},
    }
    env = {
      "reserved_bytes": 4096,
      "regions": [
        {"name": "A", "kind": "input", "offset": 0, "size_bytes": 128},
        {"name": "B", "kind": "input", "offset": 1024, "size_bytes": 128},
        {"name": "Y", "kind": "output", "offset": 2048, "size_bytes": 1536},
      ],
    }
    return words, policy, env

  w_ok, p_ok, e_ok = _build(reload_l2_off=64)
  rep = _run_v4(w_ok, p_ok, e_ok, target)
  assert rep["version"] == V4_VERSION
  assert rep["v4_value_proof"]["total_effective_macs"] == 1536

  # Negative: reloading wrong L2 offset (0 instead of 64) into Frame[0..64) must NOT activate C2's lock.
  w_bad, p_bad, e_bad = _build(reload_l2_off=0)
  with pytest.raises(PackageError, match="CU_OPERAND_SOURCE"):
    _run_v4(w_bad, p_bad, e_bad, target)


def test_nested_countdown_loops_distinct_counters_positive() -> None:
  """Positive 2-level nested countdown loop with distinct counters (x5 outer, x6 inner)."""
  target = _target("cu_c2_n4")
  words: list[int] = [
    _csr("cu.action.submit", 0),
    _csr("event.wait", 0),
    _csr("phase.signal", 0),
    *_set_frame_ptr(7, 0),  # input X (64 B = 2 outer * 2 inner * 16 B)
    *_set_frame_ptr(8, 1024),  # output Y (64 B)
    _addi(5, 0, 2),  # outer counter x5 = 2
  ]
  outer_hdr = len(words)
  words.append(_addi(6, 0, 2))  # inner counter x6 = 2
  inner_hdr = len(words)
  words.extend(
    [
      _vsetivli(0, 8, 0xC8),
      _vle16(0, 7),
      _vsetivli(0, 8, 0xD1),
      _vzext_vf2(2, 0),
      _vsll_vi16(2, 2),
      _vfmul(4, 2, 2),
      _vsetivli(0, 8, 0xC8),
      _vfncvtbf16(8, 4),
      _vse16(8, 8),
      _addi(7, 7, 16),
      _addi(8, 8, 16),
      _addi(6, 6, -1),
      _bne(6, 0, 4 * (inner_hdr - (len(words) + 12))),
    ]
  )
  words.extend(
    [
      _addi(5, 5, -1),
      _bne(5, 0, 4 * (outer_hdr - (len(words) + 1))),
      _csr("cu.action.submit", 1),
      _csr("event.wait", 1),
      _csr("phase.signal", 1),
      _csr("task.ret", 0),
    ]
  )
  tl = 4 * len(words)
  policy: dict[str, Any] = {
    "schema": V4_SCHEMA,
    "target_sha256": target["capabilities_sha256"],
    "entry_class": "cu_frame",
    "frame_bytes": 2048,
    "bindings": [
      {"name": "X", "access": "r", "byte_length": 64},
      {"name": "Y", "access": "w", "byte_length": 64},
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
        "direction": "frame_to_l2",
        "l2_offset": 0,
        "frame_offset": 1024,
        "byte_length": 64,
        "event": 1,
      },
    ],
    "events": [{"after": []}, {"after": [0]}],
    "task_pairs": 0,
    "operations": [],
    "views": [
      {"offset": 0, "byte_length": 64, "pc_begin": 0, "pc_end": tl, "readable": True, "writable": True},
      {"offset": 1024, "byte_length": 64, "pc_begin": 0, "pc_end": tl, "readable": True, "writable": True},
    ],
    "chains": [],
    "values": [
      {
        "op": "binding_in",
        "binding": 0,
        "offset": 0,
        "byte_length": 64,
        "dtype": "bf16",
        "shape": [32],
        "layout": "vector_1d",
      },
      {"op": "widen_bf16_fp32", "in": [0]},
      {"op": "fmul", "in": [1, 1]},
      {"op": "narrow_rne", "in": [2]},
    ],
    "chain_inputs": [],
    "outputs": [
      {
        "binding": 1,
        "l2_offset": 0,
        "byte_length": 64,
        "dtype": "bf16",
        "layout": "vector_1d",
        "shape": [32],
        "value_id": 3,
      }
    ],
    "last_use": {"mode": "none"},
  }
  env = {
    "reserved_bytes": 2048,
    "regions": [
      {"name": "X", "kind": "input", "offset": 0, "size_bytes": 64},
      {"name": "Y", "kind": "output", "offset": 1024, "size_bytes": 64},
    ],
  }
  rep = _run_v4(words, policy, env, target)
  assert rep["version"] == V4_VERSION
  assert rep["path_count"] == 1
  assert len(rep["loops"]) == 2
