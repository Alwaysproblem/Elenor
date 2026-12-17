"""Independent machine-word positive and negative tests for T043 V2 grouped progress rules.

Self-contained: encodes RV32/RVV/Zvt/CSR words directly in Python without reading
historical artifacts from `out/` or invoking Docker.
"""

from __future__ import annotations

import ast
import copy
import hashlib
import json
import struct
from pathlib import Path
from typing import Any

import pytest
import yaml

from pipeline_validator.compiler import compile_program
from pipeline_validator.config import HardwareConfig, SimConfig
from pipeline_validator.execution_ir import ExecTileGroupTask
from pipeline_validator.package.binding_ir import H, PackageError
from pipeline_validator.package.cu_frame import derive_cu_frame
from pipeline_validator.package.cu_grouped_progress import (
  CANONICAL_FUSED3_CONTROL_PLANE,
  CANONICAL_FUSED3_FRAME_ENVELOPE,
  GROUPED_E16_VTYPE,
  GROUPED_E32_VTYPE,
  GROUPED_FRONT_BYTES,
  GROUPED_FRONT_SHA256,
  GROUPED_PROGRESS_VERSION,
  GroupedPlan,
  decode_grouped_words,
  derive_minimal_v2_operations,
  grouped_plan_from_manifest,
  grouped_round,
  require_grouped_plan,
  rule_descriptor,
  rule_digest,
  scan_grouped_sites,
  validate_grouped_package_scope,
  validate_grouped_replay_scope,
)
from pipeline_validator.package.cu_progress import _form, _widen_sites
from pipeline_validator.package.instruction_coverage import WIDEN_CLASS
from pipeline_validator.workload_ir import parse_workload_ir

# CSR addresses from frozen protocol tables (no hardcoded magic numbers).
_CSRS: dict[str, int] = {
  **{
    r["name"]: r["address"]
    for r in json.loads((H / "protocol/generated/cn_layout.json").read_bytes())["csr"]
  },
  **{
    k: int(v, 16)
    for k, v in json.loads((H / "protocol/cu_carriers_known_vectors_v1.json").read_bytes())[
      "expected_addresses"
    ].items()
  },
  **{
    json.loads((H / "protocol/cu_operation_known_vectors_v2.json").read_bytes())["csr"]: json.loads(
      (H / "protocol/cu_operation_known_vectors_v2.json").read_bytes()
    )["address"]
  },
}

# RV32 ABI register numbers.
X0, SP, T0, T1, T2 = 0, 2, 5, 6, 7
A0, A1, A2, A3, A4, A5, A6 = 10, 11, 12, 13, 14, 15, 16
T3, T4, T5 = 28, 29, 30


# --- Pure-Python RV32 / RVV / Zvt / CSR machine-word encoders ---


def _csrwi(name: str, uimm: int, *, rd: int = 0, f3: int = 5) -> int:
  return (_CSRS[name] << 20) | ((uimm & 31) << 15) | ((f3 & 7) << 12) | ((rd & 31) << 7) | 0x73


def _lui(rd: int, imm20: int) -> int:
  return ((imm20 & 0xFFFFF) << 12) | ((rd & 31) << 7) | 0x37


def _addi(rd: int, rs1: int, imm: int) -> int:
  return ((imm & 0xFFF) << 20) | ((rs1 & 31) << 15) | ((rd & 31) << 7) | 0x13


def _add(rd: int, rs1: int, rs2: int) -> int:
  return ((rs2 & 31) << 20) | ((rs1 & 31) << 15) | ((rd & 31) << 7) | 0x33


def _slli(rd: int, rs1: int, shamt: int) -> int:
  return ((shamt & 31) << 20) | ((rs1 & 31) << 15) | (1 << 12) | ((rd & 31) << 7) | 0x13


def _sw(rs1: int, rs2: int, imm: int) -> int:
  u = imm & 0xFFF
  return ((u >> 5) << 25) | ((rs2 & 31) << 20) | ((rs1 & 31) << 15) | (2 << 12) | ((u & 31) << 7) | 0x23


def _bne(rs1: int, rs2: int, byte_delta: int) -> int:
  u = byte_delta & 0x1FFF
  b12 = (u >> 12) & 1
  b11 = (u >> 11) & 1
  b10_5 = (u >> 5) & 0x3F
  b4_1 = (u >> 1) & 0xF
  return (
    (b12 << 31)
    | (b10_5 << 25)
    | ((rs2 & 31) << 20)
    | ((rs1 & 31) << 15)
    | (1 << 12)
    | (b4_1 << 8)
    | (b11 << 7)
    | 0x63
  )


def _vsetivli(vl: int, vtype: int, *, rd: int = 0) -> int:
  return (0x3 << 30) | ((vtype & 0x3FF) << 20) | ((vl & 31) << 15) | (7 << 12) | ((rd & 31) << 7) | 0x57


def _msetmtype(rs1: int, rs2: int) -> int:
  return (0x42 << 25) | ((rs2 & 31) << 20) | ((rs1 & 31) << 15) | (7 << 12) | 0x57


def _msettn(rs1: int, *, rd: int = 0) -> int:
  return (0x44 << 25) | ((rs1 & 31) << 15) | (7 << 12) | ((rd & 31) << 7) | 0x57


def _vtzero(tile: int = 0) -> int:
  return 0x43E06057 | ((tile & 15) << 8)


def _vtmv_v_t(vd: int, tss_reg: int) -> int:
  return 0x43F06057 | ((tss_reg & 31) << 15) | ((vd & 31) << 7)


def _vtfmm_alt(vs2: int, vs1: int, *, tile: int = 0) -> int:
  return 0xF20810F7 | ((vs2 & 31) << 20) | ((vs1 & 31) << 15) | ((tile & 15) << 8)


def _vle16(vd: int, rs1: int) -> int:
  return 0x02005007 | ((rs1 & 31) << 15) | ((vd & 31) << 7)


def _vle32(vd: int, rs1: int) -> int:
  return 0x02006007 | ((rs1 & 31) << 15) | ((vd & 31) << 7)


def _vse16(vs3: int, rs1: int) -> int:
  return 0x02005027 | ((rs1 & 31) << 15) | ((vs3 & 31) << 7)


def _vzext_vf2(vd: int, vs2: int, *, vm: int = 1) -> int:
  return (
    (0x12 << 26) | ((vm & 1) << 25) | ((vs2 & 31) << 20) | (6 << 15) | (2 << 12) | ((vd & 31) << 7) | 0x57
  )


def _vsll_vi(vd: int, vs2: int, shamt: int = 16, *, vm: int = 1) -> int:
  return (
    (0x25 << 26)
    | ((vm & 1) << 25)
    | ((vs2 & 31) << 20)
    | ((shamt & 31) << 15)
    | (3 << 12)
    | ((vd & 31) << 7)
    | 0x57
  )


def _vfmax_vv(vd: int, vs2: int, vs1: int) -> int:
  return 0x1A001057 | ((vs2 & 31) << 20) | ((vs1 & 31) << 15) | ((vd & 31) << 7)


def _vfncvtbf16(vd: int, vs2: int, *, vm: int = 1) -> int:
  return (
    (0x12 << 26)
    | ((vm & 1) << 25)
    | ((vs2 & 31) << 20)
    | (0x1D << 15)
    | (1 << 12)
    | ((vd & 31) << 7)
    | 0x57
  )


def _pack(words: list[int]) -> bytes:
  return struct.pack(f"<{len(words)}I", *words)


def _cu_acc_mode() -> list[int]:
  return [
    _vsetivli(0, 0xC9),
    _lui(T4, 4),
    _addi(T4, T4, 0x21),
    _addi(T5, X0, 0xD2),
    _msetmtype(T4, T5),
    _addi(T2, X0, 16),
    _msettn(T2),
  ]


def _cu_tk2_mode(tn: int = 16) -> list[int]:
  return [
    _lui(T4, 4),
    _addi(T4, T4, 0x42),
    _addi(T5, X0, 0x1C9),
    _msetmtype(T4, T5),
    _addi(T2, X0, tn),
    _msettn(T2),
  ]


def _cu_load_tk2(ptr: int, lo: int, hi: int) -> list[int]:
  return [_vle16(lo, ptr), _addi(T2, ptr, 32), _vle16(hi, T2), _addi(ptr, ptr, 64)]


def _f3_front_words() -> list[int]:
  """Exact 179-word F3_FRONT encoding from `cu_fused3_front.inc`."""
  w: list[int] = []
  # CU_OPEN
  w.extend(
    [
      _csrwi("nexus.cu.action.submit", 0),
      _csrwi("nexus.cu.action.submit", 1),
      _csrwi("nexus.event.wait", 0),
      _csrwi("nexus.event.wait", 1),
      _csrwi("nexus.cu.action.submit", 2),
      _csrwi("nexus.event.wait", 2),
      _csrwi("nexus.cu.action.submit", 3),
      *_cu_acc_mode(),
      _csrwi("nexus.cu.chain.select", 0),
      _vtzero(0),
      *_cu_tk2_mode(16),
      _addi(A1, A0, 0),
      _addi(A2, X0, 3),
      _slli(A2, A2, 10),
      _add(A2, A0, A2),
      _csrwi("nexus.cu.action.submit", 4),
    ]
  )
  # F3_K 1, 8
  w.append(_addi(T3, X0, 8))
  h1 = len(w)
  w.extend(
    [
      *_cu_load_tk2(A1, 8, 12),
      *_cu_load_tk2(A2, 16, 20),
      _csrwi("nexus.cu.chain.select", 1),
      _vtfmm_alt(8, 16),
    ]
  )
  w.append(_addi(T3, T3, -1))
  w.append(_bne(T3, X0, 4 * (h1 - len(w))))
  w.extend([_csrwi("nexus.event.wait", 4), _csrwi("nexus.cu.action.submit", 5)])
  # F3_K 1, 7
  w.append(_addi(T3, X0, 7))
  h2 = len(w)
  w.extend(
    [
      *_cu_load_tk2(A1, 8, 12),
      *_cu_load_tk2(A2, 16, 20),
      _csrwi("nexus.cu.chain.select", 1),
      _vtfmm_alt(8, 16),
    ]
  )
  w.append(_addi(T3, T3, -1))
  w.append(_bne(T3, X0, 4 * (h2 - len(w))))
  w.extend(
    [
      _csrwi("nexus.event.wait", 5),
      _csrwi("nexus.cu.action.submit", 6),
      *_cu_acc_mode(),
      _csrwi("nexus.cu.chain.select", 3),
      _vtzero(0),
      *_cu_tk2_mode(16),
      _vle16(8, A1),
      _addi(T2, A1, 32),
      _vle16(12, T2),
      _csrwi("nexus.cu.action.submit", 7),
      _addi(A1, A1, 64),
      *_cu_load_tk2(A2, 16, 20),
      _csrwi("nexus.cu.chain.select", 1),
      _vtfmm_alt(8, 16),
      _csrwi("nexus.event.wait", 7),
      _csrwi("nexus.cu.action.submit", 8),
      *_cu_load_tk2(A1, 8, 12),
      *_cu_load_tk2(A2, 16, 20),
      *_cu_load_tk2(A1, 10, 14),
      *_cu_load_tk2(A2, 18, 22),
      _csrwi("nexus.event.wait", 8),
      _csrwi("nexus.phase.signal", 0),
      _addi(A3, A0, 0),
      _addi(A4, X0, 3),
      _slli(A4, A4, 10),
      _add(A4, A0, A4),
      _lui(T1, 2),
      _add(T1, A0, T1),
      _addi(T0, X0, 0),
      *_cu_acc_mode(),
      _csrwi("nexus.cu.chain.select", 2),
      _vtmv_v_t(4, T0),
      _vsetivli(16, 0xC9),
      _vfncvtbf16(24, 4),
      _vse16(24, T1),
      _addi(T1, T1, 32),
      _addi(T0, T0, 1),
      *_cu_tk2_mode(16),
      *_cu_load_tk2(A3, 0, 4),
      _vle16(24, A4),
      _addi(T2, A4, 32),
      _csrwi("nexus.cu.chain.select", 4),
      _vtfmm_alt(8, 16),
      _vle16(28, T2),
      _addi(A4, A4, 64),
      _csrwi("nexus.cu.chain.select", 4),
      _vtfmm_alt(10, 18),
    ]
  )
  # 15 remaining drain rows of C0
  w.append(_addi(T3, X0, 15))
  h3 = len(w)
  w.extend(
    [
      *_cu_acc_mode(),
      _csrwi("nexus.cu.chain.select", 2),
      _vtmv_v_t(8, T0),
      _vsetivli(16, 0xC9),
      _vfncvtbf16(16, 8),
      _vse16(16, T1),
      _addi(T1, T1, 32),
      _addi(T0, T0, 1),
      _addi(T3, T3, -1),
    ]
  )
  w.append(_bne(T3, X0, 4 * (h3 - len(w))))
  w.extend(
    [
      _csrwi("nexus.cu.chain.end", 0),
      _csrwi("nexus.event.wait", 3),
      _csrwi("nexus.cu.action.submit", 9),
      *_cu_acc_mode(),
      _csrwi("nexus.cu.chain.select", 6),
      _vtzero(0),
      *_cu_tk2_mode(16),
      _csrwi("nexus.cu.chain.select", 7),
      _vtfmm_alt(0, 24),
    ]
  )
  return w


def _contiguous_stripe_words(
  c_ptr: int = A5,
  y_ptr: int = A6,
  *,
  c_reg: int = 2,
  z_reg: int = 4,
  w_reg: int = 6,
  m_reg: int = 26,
  n_reg: int = 24,
  zero_reg: int = 30,
  vl: int = 8,
) -> list[int]:
  return [
    _vle16(c_reg, c_ptr),
    _vsetivli(vl, GROUPED_E32_VTYPE),
    _vzext_vf2(z_reg, c_reg),
    _vsll_vi(w_reg, z_reg, 16),
    _vfmax_vv(m_reg, w_reg, zero_reg),
    _vsetivli(vl, GROUPED_E16_VTYPE),
    _vfncvtbf16(n_reg, m_reg),
    _vse16(n_reg, y_ptr),
  ]


def _pair_words(
  op_row: int = 4,
  *,
  a_ptr: int = A1,
  b_ptr: int = A2,
  p0_a: tuple[int, int] = (8, 12),
  p0_b: tuple[int, int] = (16, 20),
  p1_a: tuple[int, int] = (10, 14),
  p1_b: tuple[int, int] = (18, 22),
) -> list[int]:
  return [
    *_cu_tk2_mode(16),
    *_cu_load_tk2(a_ptr, p0_a[0], p0_a[1]),
    *_cu_load_tk2(b_ptr, p0_b[0], p0_b[1]),
    *_cu_load_tk2(a_ptr, p1_a[0], p1_a[1]),
    *_cu_load_tk2(b_ptr, p1_b[0], p1_b[1]),
    _csrwi("nexus.cu.chain.select", op_row),
    _vtfmm_alt(p0_a[0], p0_b[0]),
    _csrwi("nexus.cu.chain.select", op_row),
    _vtfmm_alt(p1_a[0], p1_b[0]),
  ]


def _round_words(
  order: str,
  op_row: int = 4,
  *,
  c_ptr: int = A5,
  y_ptr: int = A6,
  a_ptr: int = A1,
  b_ptr: int = A2,
  c_regs: tuple[int, int, int, int] = (2, 3, 24, 25),
  z_regs: tuple[int, int, int, int] = (4, 4, 4, 4),
  w_regs: tuple[int, int, int, int] = (6, 26, 28, 2),
  m_regs: tuple[int, int, int, int] = (24, 6, 26, 28),
  n_regs: tuple[int, int, int, int] = (1, 1, 1, 1),
  zero_reg: int = 30,
  pair_regs: tuple[tuple[int, int], tuple[int, int], tuple[int, int], tuple[int, int]] = (
    (8, 12),
    (16, 20),
    (10, 14),
    (18, 22),
  ),
) -> list[int]:
  read4 = [ins for r in c_regs for ins in (_vle16(r, c_ptr), _addi(c_ptr, c_ptr, 16))]
  wide4 = [
    ins
    for c_r, z_r, w_r in zip(c_regs, z_regs, w_regs, strict=True)
    for ins in (_vzext_vf2(z_r, c_r), _vsll_vi(w_r, z_r, 16))
  ]
  pair = _pair_words(
    op_row,
    a_ptr=a_ptr,
    b_ptr=b_ptr,
    p0_a=pair_regs[0],
    p0_b=pair_regs[1],
    p1_a=pair_regs[2],
    p1_b=pair_regs[3],
  )
  max4 = [_vfmax_vv(m_r, w_r, zero_reg) for w_r, m_r in zip(w_regs, m_regs, strict=True)]
  store4 = [
    ins
    for m_r, n_r in zip(m_regs, n_regs, strict=True)
    for ins in (_vfncvtbf16(n_r, m_r), _vse16(n_r, y_ptr), _addi(y_ptr, y_ptr, 16))
  ]
  e16 = _vsetivli(8, GROUPED_E16_VTYPE)
  e32 = _vsetivli(8, GROUPED_E32_VTYPE)
  if order == "V2-L":
    return [*pair, e16, *read4, e32, *wide4, *max4, e16, *store4]
  assert order == "V2-X"
  return [*read4, e32, *wide4, *pair, e32, *max4, e16, *store4]


def _cu_close_words(chain: int, op_row: int, c_offset: int) -> list[int]:
  w: list[int] = [
    _addi(T1, X0, c_offset >> 9),
    _slli(T1, T1, 9),
    _add(T1, A0, T1),
    _addi(T0, X0, 0),
    _addi(T3, X0, 16),
  ]
  h = len(w)
  w.extend(
    [
      *_cu_acc_mode(),
      _csrwi("nexus.cu.chain.select", op_row),
      _vtmv_v_t(4, T0),
      _vsetivli(16, 0xC9),
      _vfncvtbf16(24, 4),
      _vse16(24, T1),
      _addi(T1, T1, 32),
      _addi(T0, T0, 1),
      _addi(T3, T3, -1),
    ]
  )
  w.append(_bne(T3, X0, 4 * (h - len(w))))
  w.append(_csrwi("nexus.cu.chain.end", chain))
  return w


def _full_program_words(order: str) -> list[int]:
  """Synthesize a complete V2-L or V2-X program (front + preludes + 2x7 loops + tail + finish)."""
  w = _f3_front_words()
  # Pointer & +0 initialization, then restore E16.
  w.extend(
    [
      _addi(A5, T1, 8192 - 8704),
      _addi(A6, A5, 6144 - 8192),
      _addi(T0, X0, 11),
      _slli(T0, T0, 10),
      _add(T0, A0, T0),
      *(_sw(T0, X0, 4 * k) for k in range(8)),
      _vsetivli(8, GROUPED_E32_VTYPE),
      _vle32(30, T0),
      _vsetivli(8, GROUPED_E16_VTYPE),
    ]
  )
  # C0 prelude: 4 contiguous stripes
  w.append(_addi(T3, X0, 4))
  h_pre0 = len(w)
  w.extend([*_contiguous_stripe_words(), _addi(A5, A5, 16), _addi(A6, A6, 16), _addi(T3, T3, -1)])
  w.append(_bne(T3, X0, 4 * (h_pre0 - len(w))))
  # C0 -> C1: 7 grouped rounds
  w.append(_addi(T3, X0, 7))
  h_r0 = len(w)
  w.extend([*_round_words(order, op_row=4), _addi(T3, T3, -1)])
  w.append(_bne(T3, X0, 4 * (h_r0 - len(w))))
  # Close C1 and wait 6
  w.extend([*_cu_close_words(1, 5, 8704), _csrwi("nexus.event.wait", 6)])
  # Standalone C2 TK2 index 1, then restore E16
  w.extend(
    [
      _addi(A1, A3, 0),
      _addi(A2, A4, 0),
      *_cu_tk2_mode(16),
      *_cu_load_tk2(A1, 8, 12),
      *_cu_load_tk2(A2, 16, 20),
      _csrwi("nexus.cu.chain.select", 7),
      _vtfmm_alt(8, 16),
      _vsetivli(8, GROUPED_E16_VTYPE),
    ]
  )
  # C1 prelude: 4 contiguous stripes
  w.append(_addi(T3, X0, 4))
  h_pre1 = len(w)
  w.extend([*_contiguous_stripe_words(), _addi(A5, A5, 16), _addi(A6, A6, 16), _addi(T3, T3, -1)])
  w.append(_bne(T3, X0, 4 * (h_pre1 - len(w))))
  # C1 -> C2: 7 grouped rounds
  w.append(_addi(T3, X0, 7))
  h_r1 = len(w)
  w.extend([*_round_words(order, op_row=7), _addi(T3, T3, -1)])
  w.append(_bne(T3, X0, 4 * (h_r1 - len(w))))
  # Close C2, wait 9, restore E16, C2 tail 32 contiguous stripes, finish
  w.extend([*_cu_close_words(2, 8, 9216), _csrwi("nexus.event.wait", 9), _vsetivli(8, GROUPED_E16_VTYPE)])
  w.append(_addi(T3, X0, 32))
  h_tail = len(w)
  w.extend([*_contiguous_stripe_words(), _addi(A5, A5, 16), _addi(A6, A6, 16), _addi(T3, T3, -1)])
  w.append(_bne(T3, X0, 4 * (h_tail - len(w))))
  w.extend(
    [
      _csrwi("nexus.cu.action.submit", 10),
      _csrwi("nexus.event.wait", 10),
      _csrwi("nexus.phase.signal", 1),
      _csrwi("nexus.task.ret", 0),
    ]
  )
  return w


def _canonical_policy_for_text(text: bytes) -> dict[str, Any]:
  target = yaml.safe_load((H / "configs/cu_c2_n3.yaml").read_bytes())
  binding = yaml.safe_load((H / "kernels/bindings/cu_fused3_full_n3.yaml").read_bytes())
  setup = binding["manifest_kernel"]["setup_policy"]
  ops = derive_minimal_v2_operations(text, setup["operations"])
  return {
    "schema": "cn_cu_setup_policy/v2",
    "target_sha256": target["capabilities_sha256"],
    "frame_bytes": 12288,
    "task_pairs": setup["task_pairs"],
    "bindings": [
      {"name": "A", "access": "r", "byte_length": 3072},
      {"name": "B", "access": "r", "byte_length": 3072},
      {"name": "Y", "access": "w", "byte_length": 1536},
    ],
    "actions": copy.deepcopy(setup["actions"]),
    "events": copy.deepcopy(setup["events"]),
    "operations": ops,
  }


def _canonical_entry() -> dict[str, Any]:
  authored = yaml.safe_load((H / "kernels/bindings/cu_fused3_full_n3.yaml").read_bytes())["manifest_kernel"]
  return {
    "entry_class": authored["entry_class"],
    "kernel_id": authored["kernel_id"],
    "kernel_version": authored["kernel_version"],
    "source_node": authored["source_node"],
    "ins": [{k: v for k, v in row.items() if k != "external"} for row in authored["ins"]],
    "outs": [{k: v for k, v in row.items() if k != "external"} for row in authored["outs"]],
  }


# --- 1. Canonical Cross-Checks, Hermeticity, and Positive Cases ---


def test_canonical_front_and_mlir_constants_match_fresh_derivation() -> None:
  front = _pack(_f3_front_words())
  assert len(front) == GROUPED_FRONT_BYTES
  assert hashlib.sha256(front).hexdigest() == GROUPED_FRONT_SHA256

  mlir_text = (H / "kernels/library/cu/cu_pipeline3.mlir").read_text(encoding="utf-8")
  prog = compile_program(parse_workload_ir(mlir_text), HardwareConfig(), SimConfig(fidelity="runtime"))
  assert isinstance(prog.entry, ExecTileGroupTask)
  role = next(iter(prog.entry.role_bindings.values()))
  assert derive_cu_frame(role) == CANONICAL_FUSED3_FRAME_ENVELOPE
  assert {
    "schema_version": prog.schema_version,
    "compiler_abi": prog.compiler_abi,
    "artifact_hash": prog.artifact_hash,
    "source_hash": prog.source_hash,
  } == CANONICAL_FUSED3_CONTROL_PLANE


def test_cu_grouped_progress_is_hermetic_without_compiler_or_out_imports() -> None:
  src = Path(__file__).resolve().parents[1] / "package/cu_grouped_progress.py"
  tree = ast.parse(src.read_text(encoding="utf-8"))
  imported: set[str] = set()
  for node in ast.walk(tree):
    if isinstance(node, ast.Import):
      imported.update(alias.name for alias in node.names)
    elif isinstance(node, ast.ImportFrom):
      if node.module:
        imported.add(node.module)
  for forbidden in ("xdsl", "compiler", "pipeline_validator.compiler", "os"):
    assert all(forbidden not in name.split(".") for name in imported), f"forbidden import: {forbidden}"


def test_plan_selection_is_explicit_never_inferred(monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setenv("CN_CU_GROUPED_PROGRESS", "V2-X")
  assert grouped_plan_from_manifest(None) is None
  assert (
    grouped_plan_from_manifest(
      {"assembly": "cu_fused3_v2x_n3", "cu_progress": {"version": GROUPED_PROGRESS_VERSION}}
    )
    is None
  )
  assert grouped_plan_from_manifest({"grouped_progress": None}) is None
  for order in ("V2-L", "V2-X"):
    plan = grouped_plan_from_manifest(
      {"grouped_progress": {"version": GROUPED_PROGRESS_VERSION, "order": order}}
    )
    assert plan == GroupedPlan(GROUPED_PROGRESS_VERSION, order)
    assert plan.to_dict() == {"version": GROUPED_PROGRESS_VERSION, "order": order}

  dl = rule_descriptor(GroupedPlan(GROUPED_PROGRESS_VERSION, "V2-L"))
  dx = rule_descriptor(GroupedPlan(GROUPED_PROGRESS_VERSION, "V2-X"))
  assert rule_digest(GroupedPlan(GROUPED_PROGRESS_VERSION, "V2-L")) != rule_digest(
    GroupedPlan(GROUPED_PROGRESS_VERSION, "V2-X")
  )
  # Portable repo-relative paths only.
  assert not dl["binding_path"].startswith("/") and not dl["control_mlir_path"].startswith("/")
  assert dl["stage_sequence"] != dx["stage_sequence"]


@pytest.mark.parametrize("order", ["V2-L", "V2-X"])
def test_grouped_round_positive_reference_and_alternative_register_allocation(order: str) -> None:
  plan = GroupedPlan(GROUPED_PROGRESS_VERSION, order)
  # Reference §4.1 allocation.
  words = _round_words(order, op_row=4)
  forms = [_form(w, multi=True) for w in words]
  assert all(f is not None for f in forms)
  rnd = grouped_round(words, [f for f in forms if f is not None], 0, plan)
  assert rnd.order == order and rnd.start == 0 and rnd.end == len(words)
  assert rnd.zero_reg == 30 and rnd.pair_operation == 4
  assert len(rnd.stripes) == 4 and len(rnd.pair_loads) == 8 and len(rnd.pair_macs) == 2
  # Verify PAIR's 8 vle16.v are classified as pair_load, NEVER c_load.
  for idx in rnd.pair_loads:
    assert rnd.roles[idx].role == "pair_load"
  for st in rnd.stripes:
    assert rnd.roles[st.c_load].role == "c_load"
    assert rnd.roles[st.zext].role == "zext"
    assert rnd.roles[st.shift].role == "shift"
    assert rnd.roles[st.relu].role == "relu"
    assert rnd.roles[st.narrow].role == "narrow"
    assert rnd.roles[st.y_store].role == "y_store"

  # Alternative valid register allocation (proving no register-number whitelist!).
  alt_words = _round_words(
    order,
    op_row=7,
    c_regs=(0, 1, 26, 27),
    z_regs=(2, 2, 2, 2),
    w_regs=(4, 24, 30, 0),
    m_regs=(26, 4, 24, 30),
    n_regs=(7, 7, 7, 7),
    zero_reg=28,
    pair_regs=((8, 12), (16, 20), (10, 14), (18, 22)),
  )
  alt_forms = [_form(w, multi=True) for w in alt_words]
  alt_rnd = grouped_round(alt_words, [f for f in alt_forms if f is not None], 0, plan)
  assert alt_rnd.zero_reg == 28 and alt_rnd.pair_operation == 7


@pytest.mark.parametrize("order", ["V2-L", "V2-X"])
def test_full_program_scan_and_scope_validation_pass(order: str) -> None:
  plan = GroupedPlan(GROUPED_PROGRESS_VERSION, order)
  text = _pack(_full_program_words(order))
  assert len(text) <= 4096
  target = yaml.safe_load((H / "configs/cu_c2_n3.yaml").read_bytes())
  policy = _canonical_policy_for_text(text)

  desc = validate_grouped_package_scope(
    plan,
    target=target,
    policy=policy,
    frame_envelope=CANONICAL_FUSED3_FRAME_ENVELOPE,
    control_plane=CANONICAL_FUSED3_CONTROL_PLANE,
    entry=_canonical_entry(),
    text=text,
    numeric_profile_id="w3_bf16_fp32_rod_v1",
    reference_front=_pack(_f3_front_words()),
  )
  assert desc["order"] == order

  words, forms, loops = decode_grouped_words(text)
  sites = scan_grouped_sites(words, forms, loops, plan)
  assert len(sites.rounds) == 2  # C0->C1 loop and C1->C2 loop
  assert len(sites.contiguous_stripes) == 3  # C0 prelude, C1 prelude, C2 tail
  assert [r.pair_operation for r in sites.rounds] == [4, 7]


# --- 2. Category 1: Plan / Scope Refusals ---


@pytest.mark.parametrize("bad_plan", [None, "V2-X", {"version": GROUPED_PROGRESS_VERSION, "order": "V2-X"}])
def test_plan_rejects_wrong_type(bad_plan: Any) -> None:
  with pytest.raises(PackageError) as exc:
    require_grouped_plan(bad_plan)
  assert exc.value.code == "CU_GROUPED_PLAN"


@pytest.mark.parametrize(
  ("ver", "order"),
  [
    ("cn_cu_grouped_progress/v1", "V2-X"),
    ("cn_cu_progress_audit/v3", "V2-L"),
    ("", "V2-X"),
    (GROUPED_PROGRESS_VERSION, "V1"),
    (GROUPED_PROGRESS_VERSION, "V2"),
    (GROUPED_PROGRESS_VERSION, "V2-Y"),
  ],
)
def test_plan_rejects_unknown_version_or_order(ver: str, order: str) -> None:
  with pytest.raises(PackageError) as exc:
    GroupedPlan(ver, order)
  assert exc.value.code == "CU_GROUPED_PLAN"


def test_manifest_rejects_extra_or_missing_fields() -> None:
  bad_cases: tuple[Any, ...] = (
    "not-a-dict",
    {"grouped_progress": "V2-X"},
    {"grouped_progress": {"version": GROUPED_PROGRESS_VERSION}},
    {"grouped_progress": {"version": GROUPED_PROGRESS_VERSION, "order": "V2-X", "extra": 1}},
  )
  for bad in bad_cases:
    with pytest.raises(PackageError) as exc:
      grouped_plan_from_manifest(bad)
    assert exc.value.code in ("CU_GROUPED_PLAN", "MISSING_FIELD", "UNKNOWN_FIELD")


@pytest.mark.parametrize("target_name", ["cu_c2_n1", "cu_c2_n2", "cu_c2_n4", "cu_c2_n3_rvv"])
def test_scope_rejects_non_cu_c2_n3_targets(target_name: str) -> None:
  plan = GroupedPlan(GROUPED_PROGRESS_VERSION, "V2-X")
  text = _pack(_full_program_words("V2-X"))
  bad_target = yaml.safe_load((H / f"configs/{target_name}.yaml").read_bytes())
  with pytest.raises(PackageError) as exc:
    validate_grouped_replay_scope(
      plan,
      target=bad_target,
      policy=_canonical_policy_for_text(text),
      frame_envelope=CANONICAL_FUSED3_FRAME_ENVELOPE,
      text=text,
    )
  assert exc.value.code == "CU_GROUPED_SCOPE"


@pytest.mark.parametrize(
  "defect",
  [
    "bool_in_target",
    "policy_v1",
    "policy_r5_v3",
    "task_pairs_2",
    "mutated_action",
    "mutated_event",
    "mutated_op_mode",
    "widened_op_pc_end",
    "shifted_op_pc_begin",
    "mutated_frame",
    "mutated_front_716",
    "mutated_control_plane",
    "mutated_entry_kernel_id",
    "mutated_numeric_profile",
  ],
)
def test_scope_rejects_policy_frame_front_control_and_pc_tampering(defect: str) -> None:
  plan = GroupedPlan(GROUPED_PROGRESS_VERSION, "V2-X")
  text = _pack(_full_program_words("V2-X"))
  target = yaml.safe_load((H / "configs/cu_c2_n3.yaml").read_bytes())
  policy = _canonical_policy_for_text(text)
  frame = copy.deepcopy(CANONICAL_FUSED3_FRAME_ENVELOPE)
  cp = copy.deepcopy(CANONICAL_FUSED3_CONTROL_PLANE)
  entry = _canonical_entry()
  numeric = "w3_bf16_fp32_rod_v1"

  if defect == "bool_in_target":
    target["capabilities"]["tile_count"] = True
  elif defect == "policy_v1":
    policy["schema"] = "cn_cu_setup_policy/v1"
  elif defect == "policy_r5_v3":
    policy["schema"] = "cn_cu_setup_policy/v3"
  elif defect == "task_pairs_2":
    policy["task_pairs"] = 2
  elif defect == "mutated_action":
    policy["actions"][0]["byte_length"] = 512
  elif defect == "mutated_event":
    policy["events"][2]["after"] = [0]
  elif defect == "mutated_op_mode":
    policy["operations"][4]["mode"] = "BF16-MAC-TK1"
  elif defect == "widened_op_pc_end":
    policy["operations"][4]["pc_end"] += 4
  elif defect == "shifted_op_pc_begin":
    policy["operations"][0]["pc_begin"] -= 4
  elif defect == "mutated_frame":
    frame["reserved_bytes"] = 16384
  elif defect == "mutated_front_716":
    raw = bytearray(text)
    raw[0] ^= 1
    text = bytes(raw)
  elif defect == "mutated_control_plane":
    cp["artifact_hash"] = "0" * 64
  elif defect == "mutated_entry_kernel_id":
    entry["kernel_id"] = "K-CU-OTHER"
  elif defect == "mutated_numeric_profile":
    numeric = "other_profile"

  with pytest.raises(PackageError) as exc:
    validate_grouped_package_scope(
      plan,
      target=target,
      policy=policy,
      frame_envelope=frame,
      control_plane=cp,
      entry=entry,
      text=text,
      numeric_profile_id=numeric,
    )
  assert exc.value.code == "CU_GROUPED_SCOPE"


def test_scope_rejects_missing_t038_widen_capability() -> None:
  plan = GroupedPlan(GROUPED_PROGRESS_VERSION, "V2-X")
  text = _pack(_full_program_words("V2-X"))
  target = yaml.safe_load((H / "configs/cu_c2_n3.yaml").read_bytes())
  table = json.loads((H / "verification/oracle/oracle_capability.json").read_bytes())
  table["classes"] = [c for c in table["classes"] if c["class_id"] != WIDEN_CLASS]
  with pytest.raises(PackageError) as exc:
    validate_grouped_replay_scope(
      plan,
      target=target,
      policy=_canonical_policy_for_text(text),
      frame_envelope=CANONICAL_FUSED3_FRAME_ENVELOPE,
      text=text,
      capability_table=table,
    )
  assert exc.value.code == "INSTRUCTION_NOT_COVERED"


# --- 3. Category 2: Schedule / Control-Flow Refusals ---


@pytest.mark.parametrize(("actual_order", "plan_order"), [("V2-L", "V2-X"), ("V2-X", "V2-L")])
def test_mixed_or_wrong_schedule_order_rejected(actual_order: str, plan_order: str) -> None:
  words = [_vsetivli(8, GROUPED_E16_VTYPE), *_round_words(actual_order)]
  words_dec, forms, loops = decode_grouped_words(_pack(words))
  with pytest.raises(PackageError) as exc:
    scan_grouped_sites(words_dec, forms, loops, GroupedPlan(GROUPED_PROGRESS_VERSION, plan_order))
  assert exc.value.code == "CU_GROUPED_ORDER"


def test_mixed_v2l_and_v2x_rounds_in_same_program_rejected() -> None:
  w = [_vsetivli(8, GROUPED_E16_VTYPE)]
  w.append(_addi(T3, X0, 7))
  h1 = len(w)
  w.extend([*_round_words("V2-X", op_row=4), _addi(T3, T3, -1)])
  w.append(_bne(T3, X0, 4 * (h1 - len(w))))
  w.append(_addi(T3, X0, 7))
  h2 = len(w)
  w.extend([*_round_words("V2-L", op_row=7), _addi(T3, T3, -1)])
  w.append(_bne(T3, X0, 4 * (h2 - len(w))))
  words, forms, loops = decode_grouped_words(_pack(w))
  with pytest.raises(PackageError) as exc:
    scan_grouped_sites(words, forms, loops, GroupedPlan(GROUPED_PROGRESS_VERSION, "V2-X"))
  assert exc.value.code == "CU_GROUPED_ORDER"


def test_contiguous_only_program_rejected_under_grouped_plan() -> None:
  w = [_vsetivli(8, GROUPED_E16_VTYPE), *_contiguous_stripe_words()]
  words, forms, loops = decode_grouped_words(_pack(w))
  with pytest.raises(PackageError) as exc:
    scan_grouped_sites(words, forms, loops, GroupedPlan(GROUPED_PROGRESS_VERSION, "V2-X"))
  assert exc.value.code == "CU_GROUPED_ORDER"


@pytest.mark.parametrize(
  "branch_kind", ["into_wide4", "into_pair", "into_max4", "exit_mid_round", "forward"]
)
def test_half_round_branches_rejected(branch_kind: str) -> None:
  plan = GroupedPlan(GROUPED_PROGRESS_VERSION, "V2-X")
  rnd = _round_words("V2-X")
  forms0 = [_form(w, multi=True) for w in rnd]
  wide_i = forms0.index("vzext.vf2")
  pair_i = forms0.index("msetmtype") - 3
  max_i = forms0.index("vfmax.vv")

  if branch_kind == "forward":
    w = [_vsetivli(8, GROUPED_E16_VTYPE), _bne(T3, X0, 8), *rnd]
    with pytest.raises(PackageError) as exc:
      decode_grouped_words(_pack(w))
    assert exc.value.code == "CU_UNPROVED_CONTROL_FLOW"
    return

  if branch_kind == "exit_mid_round":
    # Place bne right after WIDE4 looping back to READ4.
    w = [_vsetivli(8, GROUPED_E16_VTYPE), _addi(T3, X0, 2)]
    h = len(w)
    w.extend(rnd[:pair_i])
    w.append(_addi(T3, T3, -1))
    w.append(_bne(T3, X0, 4 * (h - len(w))))
    w.extend(rnd[pair_i:])
  else:
    target_off = {"into_wide4": wide_i, "into_pair": pair_i, "into_max4": max_i}[branch_kind]
    w = [_vsetivli(8, GROUPED_E16_VTYPE), _addi(T3, X0, 2)]
    base = len(w)
    w.extend(rnd)
    w.append(_addi(T3, T3, -1))
    w.append(_bne(T3, X0, 4 * (base + target_off - len(w))))

  words, forms, loops = decode_grouped_words(_pack(w))
  with pytest.raises(PackageError) as exc:
    scan_grouped_sites(words, forms, loops, plan)
  assert exc.value.code == "CU_UNPROVED_CONTROL_FLOW"


def test_rogue_instruction_inside_grouped_loop_rejected() -> None:
  w = [_vsetivli(8, GROUPED_E16_VTYPE), _addi(T3, X0, 7)]
  h = len(w)
  w.extend([*_round_words("V2-X"), _vle16(0, A5), _addi(T3, T3, -1)])
  w.append(_bne(T3, X0, 4 * (h - len(w))))
  words, forms, loops = decode_grouped_words(_pack(w))
  with pytest.raises(PackageError) as exc:
    scan_grouped_sites(words, forms, loops, GroupedPlan(GROUPED_PROGRESS_VERSION, "V2-X"))
  assert exc.value.code == "CU_GROUPED_ORDER"


@pytest.mark.parametrize(
  "helper_word",
  [
    _csrwi("nexus.cu.action.submit", 4),
    _csrwi("nexus.event.wait", 4),
    _csrwi("nexus.cu.chain.end", 1),
    _csrwi("nexus.phase.signal", 0),
  ],
)
def test_inserted_helper_inside_round_rejected(helper_word: int) -> None:
  rnd = _round_words("V2-X")
  forms0 = [_form(w, multi=True) for w in rnd]
  ins_at = forms0.index("vfmax.vv") + 1
  rnd.insert(ins_at, helper_word)
  forms = [_form(w, multi=True) for w in rnd]
  with pytest.raises(PackageError) as exc:
    grouped_round(
      rnd, [f for f in forms if f is not None], 0, GroupedPlan(GROUPED_PROGRESS_VERSION, "V2-X")
    )
  assert exc.value.code == "CU_GROUPED_ORDER"


@pytest.mark.parametrize("defect", ["non_adjacent", "csrrw_f3", "nonzero_rd"])
def test_bad_select_carrier_or_adjacency_rejected(defect: str) -> None:
  rnd = _round_words("V2-X")
  forms0 = [_form(w, multi=True) for w in rnd]
  sel_i = forms0.index("nexus.cu.chain.select")
  if defect == "non_adjacent":
    rnd.insert(sel_i + 1, _addi(T2, T2, 0))
  elif defect == "csrrw_f3":
    rnd[sel_i] = _csrwi("nexus.cu.chain.select", 4, f3=1)
  else:
    rnd[sel_i] = _csrwi("nexus.cu.chain.select", 4, rd=T0)
  forms = [_form(w, multi=True) for w in rnd]
  with pytest.raises(PackageError) as exc:
    grouped_round(
      rnd, [f for f in forms if f is not None], 0, GroupedPlan(GROUPED_PROGRESS_VERSION, "V2-X")
    )
  assert exc.value.code == "CU_SELECT_PENDING"


# --- 4. Category 3: Configuration Refusals ---


@pytest.mark.parametrize("prior_mode", ["E32", "TK2"])
def test_v2x_missing_entry_e16_restore_rejected(prior_mode: str) -> None:
  prefix = [_vsetivli(8, GROUPED_E32_VTYPE)] if prior_mode == "E32" else _cu_tk2_mode(16)
  w = [*prefix, *_round_words("V2-X")]
  words, forms, loops = decode_grouped_words(_pack(w))
  with pytest.raises(PackageError) as exc:
    scan_grouped_sites(words, forms, loops, GroupedPlan(GROUPED_PROGRESS_VERSION, "V2-X"))
  assert exc.value.code == "CU_VECTOR_MODE"


@pytest.mark.parametrize(
  ("order", "drop_which"),
  [
    ("V2-L", "e16_after_pair"),
    ("V2-X", "e32_after_pair"),
    ("V2-X", "e16_before_store"),
    ("V2-L", "e16_before_store"),
  ],
)
def test_missing_internal_mode_restore_rejected(order: str, drop_which: str) -> None:
  rnd = _round_words(order)
  forms0 = [_form(w, multi=True) for w in rnd]
  vsets = [i for i, f in enumerate(forms0) if f == "vsetivli"]
  drop_idx = {"e16_after_pair": vsets[0], "e32_after_pair": vsets[1], "e16_before_store": vsets[2]}[
    drop_which
  ]
  del rnd[drop_idx]
  forms = [_form(w, multi=True) for w in rnd]
  with pytest.raises(PackageError) as exc:
    grouped_round(rnd, [f for f in forms if f is not None], 0, GroupedPlan(GROUPED_PROGRESS_VERSION, order))
  assert exc.value.code == "CU_VECTOR_MODE"


@pytest.mark.parametrize(
  "bad_vset",
  [
    _vsetivli(4, GROUPED_E32_VTYPE),
    _vsetivli(16, GROUPED_E32_VTYPE),
    _vsetivli(8, 0xD0),  # e32,m1 instead of e32,m2
    _vsetivli(8, GROUPED_E32_VTYPE, rd=T0),
  ],
)
def test_wrong_vl_vtype_or_rd_on_vsetivli_rejected(bad_vset: int) -> None:
  rnd = _round_words("V2-X")
  forms0 = [_form(w, multi=True) for w in rnd]
  first_vset = forms0.index("vsetivli")
  rnd[first_vset] = bad_vset
  forms = [_form(w, multi=True) for w in rnd]
  with pytest.raises(PackageError) as exc:
    grouped_round(
      rnd, [f for f in forms if f is not None], 0, GroupedPlan(GROUPED_PROGRESS_VERSION, "V2-X")
    )
  assert exc.value.code == "CU_VECTOR_MODE"


@pytest.mark.parametrize(
  "bad_word", [_vsll_vi(6, 4, 15), _vsll_vi(6, 4, 17), _vsll_vi(6, 4, 16, vm=0), _vzext_vf2(4, 2, vm=0)]
)
def test_wrong_shift_or_masked_widen_rejected(bad_word: int) -> None:
  rnd = _round_words("V2-X")
  forms0 = [_form(w, multi=True) for w in rnd]
  idx = forms0.index("vzext.vf2" if (bad_word & 0xFC000000) == (0x12 << 26) else "vsll.vi")
  rnd[idx] = bad_word
  with pytest.raises(PackageError) as exc:
    decode_grouped_words(_pack(rnd))
  assert exc.value.code == "CU_UNPROVED_INSTRUCTION"


@pytest.mark.parametrize("defect", ["tn8", "msettn_rd", "wrong_mtype", "mt1"])
def test_wrong_matrix_mode_in_pair_rejected(defect: str) -> None:
  rnd = _round_words("V2-X")
  forms0 = [_form(w, multi=True) for w in rnd]
  if defect == "tn8":
    mtn = forms0.index("msettn")
    rnd[mtn - 1] = _addi(T2, X0, 8)
  elif defect == "msettn_rd":
    mtn = forms0.index("msettn")
    rnd[mtn] = _msettn(T2, rd=T0)
  elif defect == "wrong_mtype":
    mm = forms0.index("msetmtype")
    rnd[mm - 2] = _addi(T4, T4, 0x21)  # FP32-MAC instead of BF16-TK2
  else:
    mac = forms0.index("vtfmm.alt.tvv")
    rnd[mac] = _vtfmm_alt(8, 16, tile=1)
  forms = [_form(w, multi=True) for w in rnd]
  with pytest.raises(PackageError) as exc:
    grouped_round(
      rnd, [f for f in forms if f is not None], 0, GroupedPlan(GROUPED_PROGRESS_VERSION, "V2-X")
    )
  assert exc.value.code == "CU_MATRIX_MODE"


# --- 5. Category 4: Register Group / Liveness / Clobber Refusals ---


def test_early_write_v2_v3_clobbering_live_v3_rejected() -> None:
  # Case A: q=0 writes v2:v3 directly (both intra-stripe and live v3 collision).
  rnd = _round_words("V2-X", w_regs=(2, 26, 28, 6), m_regs=(24, 2, 26, 28))
  forms = [_form(w, multi=True) for w in rnd]
  with pytest.raises(PackageError) as exc:
    grouped_round(
      rnd, [f for f in forms if f is not None], 0, GroupedPlan(GROUPED_PROGRESS_VERSION, "V2-X")
    )
  assert exc.value.code == "CU_VECTOR_GROUP"

  # Case B: q=0 loads v0 (not v2), q=1 loads v3; q=0 vsll writes v2:v3 -> upper half v3 clobbers live c[1]!
  rnd2 = _round_words("V2-X", c_regs=(0, 3, 24, 25), w_regs=(2, 26, 28, 6), m_regs=(24, 2, 26, 28))
  forms2 = [_form(w, multi=True) for w in rnd2]
  with pytest.raises(PackageError) as exc:
    grouped_round(
      rnd2, [f for f in forms2 if f is not None], 0, GroupedPlan(GROUPED_PROGRESS_VERSION, "V2-X")
    )
  assert exc.value.code == "CU_VECTOR_GROUP"


def test_upper_half_only_m2_clobber_rejected() -> None:
  # In STORE4, m[1] = v6:v7 is still live while q=0 narrows m[0] = v24:v25 into v7 (upper half only!).
  rnd = _round_words("V2-X", n_regs=(7, 1, 1, 1))
  forms = [_form(w, multi=True) for w in rnd]
  with pytest.raises(PackageError) as exc:
    grouped_round(
      rnd, [f for f in forms if f is not None], 0, GroupedPlan(GROUPED_PROGRESS_VERSION, "V2-X")
    )
  assert exc.value.code == "CU_VECTOR_GROUP"


@pytest.mark.parametrize("where", ["read4_upper_v31", "wide4_v30", "store4_v31", "pair_v30"])
def test_zero_group_clobber_rejected(where: str) -> None:
  if where == "read4_upper_v31":
    rnd = _round_words("V2-X", c_regs=(2, 3, 24, 31))
  elif where == "wide4_v30":
    rnd = _round_words("V2-X", z_regs=(30, 4, 4, 4))
  elif where == "store4_v31":
    rnd = _round_words("V2-X", n_regs=(31, 1, 1, 1))
  else:
    rnd = _round_words("V2-X", pair_regs=((8, 12), (16, 20), (10, 14), (26, 30)))
  forms = [_form(w, multi=True) for w in rnd]
  with pytest.raises(PackageError) as exc:
    grouped_round(
      rnd, [f for f in forms if f is not None], 0, GroupedPlan(GROUPED_PROGRESS_VERSION, "V2-X")
    )
  assert exc.value.code == "CU_VECTOR_GROUP"


def test_early_v1_reuse_before_store_consumes_it_rejected() -> None:
  rnd = _round_words("V2-X")
  forms0 = [_form(w, multi=True) for w in rnd]
  # Swap q=0 vse16 with q=1 vfncvtbf16 so v1 is written twice before first store consumes it!
  narrow0 = forms0.index("vfncvtbf16.f.f.w")
  # Layout: [narrow0, store0, addi0, narrow1, store1, addi1, ...]
  rnd[narrow0 + 1], rnd[narrow0 + 3] = rnd[narrow0 + 3], rnd[narrow0 + 1]
  forms = [_form(w, multi=True) for w in rnd]
  with pytest.raises(PackageError) as exc:
    grouped_round(
      rnd, [f for f in forms if f is not None], 0, GroupedPlan(GROUPED_PROGRESS_VERSION, "V2-X")
    )
  assert exc.value.code == "CU_VECTOR_GROUP"


def test_intra_stripe_six_class_aliasing_rejected() -> None:
  # Same stripe q=0 aliasing wideVal (v6:v7) and maxVal (v6:v7) via vfmax.vv v6, v6, v30.
  rnd = _round_words("V2-X", m_regs=(6, 24, 26, 28))
  forms = [_form(w, multi=True) for w in rnd]
  with pytest.raises(PackageError) as exc:
    grouped_round(
      rnd, [f for f in forms if f is not None], 0, GroupedPlan(GROUPED_PROGRESS_VERSION, "V2-X")
    )
  assert exc.value.code == "CU_VECTOR_GROUP"


def test_unclosed_initial_live_group_at_round_entry_rejected() -> None:
  rnd = _round_words("V2-X")
  forms = [_form(w, multi=True) for w in rnd]
  with pytest.raises(PackageError) as exc:
    grouped_round(
      rnd,
      [f for f in forms if f is not None],
      0,
      GroupedPlan(GROUPED_PROGRESS_VERSION, "V2-X"),
      initial_live={6: (2, "wideVal")},
    )
  assert exc.value.code == "CU_VECTOR_GROUP"


# --- 6. Category 5: Provenance / Source Refusals ---


def test_cross_backedge_stale_definition_rejected() -> None:
  # READ4 loads (v2, v3, v24, v25), but WIDE4[0] tries to read stale v1 from prior iteration!
  rnd = _round_words("V2-X")
  forms0 = [_form(w, multi=True) for w in rnd]
  z0 = forms0.index("vzext.vf2")
  rnd[z0] = _vzext_vf2(4, 1)
  forms = [_form(w, multi=True) for w in rnd]
  with pytest.raises(PackageError) as exc:
    grouped_round(
      rnd, [f for f in forms if f is not None], 0, GroupedPlan(GROUPED_PROGRESS_VERSION, "V2-X")
    )
  assert exc.value.code == "CU_DATA_PROVENANCE"


@pytest.mark.parametrize(
  "stage", ["max4_swap_0_1", "store4_swap_0_1", "vfmax_swap_vs1_vs2", "inconsistent_zero"]
)
def test_stripe_order_and_vfmax_zero_provenance_enforced(stage: str) -> None:
  rnd = _round_words("V2-X")
  forms0 = [_form(w, multi=True) for w in rnd]
  if stage == "max4_swap_0_1":
    m0 = forms0.index("vfmax.vv")
    rnd[m0], rnd[m0 + 1] = rnd[m0 + 1], rnd[m0]
  elif stage == "store4_swap_0_1":
    n0 = forms0.index("vfncvtbf16.f.f.w")
    rnd[n0], rnd[n0 + 3] = rnd[n0 + 3], rnd[n0]
  elif stage == "vfmax_swap_vs1_vs2":
    m0 = forms0.index("vfmax.vv")
    rnd[m0] = _vfmax_vv(24, 30, 6)
  else:
    m0 = forms0.index("vfmax.vv")
    rnd[m0 + 1] = _vfmax_vv(6, 26, 28)
  forms = [_form(w, multi=True) for w in rnd]
  with pytest.raises(PackageError) as exc:
    grouped_round(
      rnd, [f for f in forms if f is not None], 0, GroupedPlan(GROUPED_PROGRESS_VERSION, "V2-X")
    )
  assert exc.value.code in ("CU_DATA_PROVENANCE", "CU_VECTOR_GROUP")


@pytest.mark.parametrize(
  "swap_kind",
  ["whole_insn_swap", "base_ptr_swap_c_reads_a1", "base_ptr_swap_pair_reads_a5", "c_aliases_a_ptr"],
)
def test_c_and_tk2_same_name_vle16_swap_rejected(swap_kind: str) -> None:
  if swap_kind == "c_aliases_a_ptr":
    rnd = _round_words("V2-X", c_ptr=A1, a_ptr=A1)
  else:
    rnd = _round_words("V2-X")
    forms0 = [_form(w, multi=True) for w in rnd]
    vles = [i for i, f in enumerate(forms0) if f == "vle16.v"]
    c0_idx, p0_idx = vles[0], vles[4]
    if swap_kind == "whole_insn_swap":
      rnd[c0_idx], rnd[p0_idx] = rnd[p0_idx], rnd[c0_idx]
    elif swap_kind == "base_ptr_swap_c_reads_a1":
      rnd[c0_idx] = _vle16(2, A1)
    else:
      rnd[p0_idx] = _vle16(8, A5)
  forms = [_form(w, multi=True) for w in rnd]
  with pytest.raises(PackageError) as exc:
    grouped_round(
      rnd, [f for f in forms if f is not None], 0, GroupedPlan(GROUPED_PROGRESS_VERSION, "V2-X")
    )
  assert exc.value.code in ("CU_DATA_PROVENANCE", "CU_OPERAND_SOURCE")


@pytest.mark.parametrize(
  "defect",
  ["swap_k_rows", "swap_sides_mac1", "mismatched_select_op", "missing_a_advance", "scratch_clobbers_c_ptr"],
)
def test_pair_operand_and_pointer_defects_rejected(defect: str) -> None:
  rnd = _round_words("V2-X")
  forms0 = [_form(w, multi=True) for w in rnd]
  if defect == "swap_k_rows":
    vles = [i for i, f in enumerate(forms0) if f == "vle16.v"]
    # Swap destinations of PAIR load 0 (v8) and PAIR load 1 (v12).
    rnd[vles[4]] = _vle16(12, A1)
    rnd[vles[5]] = _vle16(8, T2)
  elif defect == "swap_sides_mac1":
    macs = [i for i, f in enumerate(forms0) if f == "vtfmm.alt.tvv"]
    rnd[macs[1]] = _vtfmm_alt(18, 10)
  elif defect == "mismatched_select_op":
    sels = [i for i, f in enumerate(forms0) if f == "nexus.cu.chain.select"]
    rnd[sels[1]] = _csrwi("nexus.cu.chain.select", 7)
  elif defect == "missing_a_advance":
    # Remove final addi a1, a1, 64 after PAIR load 5.
    addis = [i for i, f in enumerate(forms0) if f == "addi" and ((rnd[i] >> 7) & 31) == A1]
    del rnd[addis[-1]]
  else:
    # PAIR scalar setup clobbers A5 (C pointer).
    mm = forms0.index("msetmtype")
    rnd[mm - 3] = _lui(A5, 4)
    rnd[mm - 2] = _addi(A5, A5, 0x42)
    rnd[mm] = _msetmtype(A5, T5)
  forms = [_form(w, multi=True) for w in rnd]
  with pytest.raises(PackageError) as exc:
    grouped_round(
      rnd, [f for f in forms if f is not None], 0, GroupedPlan(GROUPED_PROGRESS_VERSION, "V2-X")
    )
  assert exc.value.code in ("CU_OPERAND_SOURCE", "CU_DATA_PROVENANCE")


# --- 7. Legacy Non-Relaxation Regression ---


@pytest.mark.parametrize("order", ["V2-L", "V2-X"])
def test_legacy_widen_sites_still_rejects_grouped_sequences_and_accepts_contiguous(order: str) -> None:
  contig = _contiguous_stripe_words()
  contig_forms = [_form(w, multi=True) for w in contig]
  assert _widen_sites(contig, [f for f in contig_forms if f is not None], {}) == set(range(8))

  rnd = _round_words(order)
  rnd_forms = [_form(w, multi=True) for w in rnd]
  with pytest.raises(PackageError) as exc:
    _widen_sites(rnd, [f for f in rnd_forms if f is not None], {})
  assert exc.value.code == "CU_DATA_PROVENANCE"
