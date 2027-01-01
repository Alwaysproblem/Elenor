"""R05: Independent O(1)-memory streaming UCE return-evidence & cross-stream lockstep checker.

Derives each issued instruction's legal E2 acceptance, return sources, counts, keys (`pc` vs
`parent_tag`), PU/instance lanes, and intra-op/retire ordering directly from:
  - admitted full owner identity `(tile_id, ctx_slot, ctx_generation, 5-tuple task_key)`
  - executed slot ELF bytes and `text_base` (`pc`, `insn_word`)
  - per-owner contiguous `op_seq` and hardware `NativeRobIdentity` `parent_tag` bit-layout
  - per-owner dynamic RVV/ZVT vector configuration (`vsetivli`/`vsetvli`/`vsetvl`/`mset*`)
  - terminal completion vs cancelled-owner `(cancel_wire_edge, settle_edge)` semantics

Cross-checks returns 1-to-1 in O(1) memory (256-bit multiset commitments) against:
  - `w4_payload.jsonl` (`scalar_rsp` <-> `scalar_lsu`, `vec_rsp` <-> `vec_lsu`)
  - `edges.jsonl` on MULTI (`frontend.e2` <-> `e2_accept`, `frontend.mode` `vtype` <->
    `vme_drain` count, `pipeline.vmert` <-> `vme_rt`, `pipeline.writeback` <-> `vme_drain`)
  - `stall_and_am.jsonl` (`preload_mac`/`vrf_mac`/`diag_zero_or_cancel` `parent_tag` <->
    accepted MAC E2 tags; `am_drain` beats <-> `4 * vme_drain` on non-cancelled runs)
  - `rvv_falu_uop.jsonl` when present (`event == "return"` <-> `rvv_pu` FALU lanes `{9, 10}`)

Preserves all legal multi-return instructions verbatim (e.g. `vle`/`vse` `vec_lsu` + multi
`rvv_pu` including cross-line multi-`vec_lsu`, multi-uop RVV arithmetic/narrowing `rvv_pu`,
and 4-beat `vtmv.v.t` `vme_drain`) without hardcoding kernel names or PCs.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import struct
from collections import Counter, defaultdict
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from hardware.coral_nexus.verification.checkers.cu_edges_check import (
  CaptureError,
  _line,
  events,
  fail,
  uint,
)
from hardware.coral_nexus.verification.checkers.cu_v4_probe_check import iter_v4_probe_stream
from pipeline_validator.cosim import abi
from pipeline_validator.cosim.cu_capture import file_sha256
from pipeline_validator.package import PackageError, parse_strict

# Coral NPU NativeRobIdentity bit layout (UopTag.scala & 0202-rvv-cfg-flags-lsu-cancel.patch):
#   [0]     ctx_slot (1b)
#   [4:1]   rob_slot (4b, retirementBufferSize = 16)
#   [12:5]  slot_generation (8b)
#   [44:13] owner_op_seq (32b)
#   [60:45] ctx_generation[15:0] (16b)
#   [63:61] zero (3b)
_ROB_SLOT_BITS = 4
_ROB_SLOT_MASK = (1 << _ROB_SLOT_BITS) - 1
_SLOT_GEN_BITS = 8
_SLOT_GEN_MASK = (1 << _SLOT_GEN_BITS) - 1
_OP_SEQ_LSB = 1 + _ROB_SLOT_BITS + _SLOT_GEN_BITS  # 13
_CTX_GEN_LSB = _OP_SEQ_LSB + 32  # 45
_MOD256 = 1 << 256
_VLENB = 16  # 128-bit VLEN

VALID_RETURN_SOURCES = frozenset({"scalar_lsu", "vec_lsu", "rvv_pu", "vme_rt", "vme_drain"})
_PC_RETURN_SOURCES = frozenset({"scalar_lsu", "vec_lsu"})
_TAG_RETURN_SOURCES = frozenset({"rvv_pu", "vme_rt", "vme_drain"})
_VME_RETURN_SOURCES = frozenset({"vme_rt", "vme_drain"})

# RVV backend PU lane map (rvv_backend.sv `res_pu2arb`, NUM_LSU=2, NUM_VME=1 excluded,
# NUM_ALU=2, NUM_MUL=2, NUM_PMTRDT=1, NUM_DIV=1, NUM_FALU=2).
_PU_LANES_LSU = frozenset({0, 1})
_PU_LANES_ALU = frozenset({3, 4})
_PU_LANES_MUL = frozenset({5, 6})
_PU_LANES_PMTRDT = frozenset({7})
_PU_LANES_DIV = frozenset({8})
_PU_LANES_FALU = frozenset({9, 10})

_OWNER_TASK_KEY_FIELDS = (
  "launch_generation",
  "root_launch_generation",
  "dispatch_ordinal",
  "task_id",
  "context_handle",
)
_RETIRE_IDX = {name: i for i, name in enumerate(abi.CN_RETIRE_WORD_NAMES)}

# LMUL encodings in 1/8 units (avoids floating point): 1/4=2, 1/2=4, 1=8, 2=16, 4=32, 8=64.
_VLMUL_TO_8X: Mapping[int, int] = {
  0b000: 8,  # m1
  0b001: 16,  # m2
  0b010: 32,  # m4
  0b011: 64,  # m8
  0b101: 1,  # mf8 (reserved on CoralNPU)
  0b110: 2,  # mf4
  0b111: 4,  # mf2
}
_VSEW_TO_BITS: Mapping[int, int] = {0b000: 8, 0b001: 16, 0b010: 32}
_LSU_WIDTH_TO_BITS: Mapping[int, int] = {0b000: 8, 0b101: 16, 0b110: 32, 0b111: 64}
_ZVT_SEW_TO_DRAIN_UOPS: Mapping[int, int] = {8: 1, 16: 2, 32: 4}
_POW2_COUNTS_1_8 = frozenset({1, 2, 4, 8})
_POW2_COUNTS_1_4 = frozenset({1, 2, 4})

# Scalar opcodes that never generate E2 accepts or engine returns in uce_issue.
_SCALAR_NONMEM_OPCODES = frozenset(
  {
    0x37,  # LUI
    0x17,  # AUIPC
    0x6F,  # JAL
    0x67,  # JALR
    0x63,  # BRANCH
    0x13,  # OP-IMM
    0x33,  # OP
    0x0F,  # MISC-MEM (fence)
    0x73,  # SYSTEM / CSR (including Nexus/CU CSRs)
    0x53,  # OP-FP (scalar FP if ever present; no uce_issue engine return tap)
  }
)


def expected_parent_tag(ctx_slot: int, ctx_generation: int, op_seq: int) -> int:
  """Compute exact hardware `NativeRobIdentity` 64-bit `parent_tag` for an accepted op."""
  rob_slot = op_seq & _ROB_SLOT_MASK
  slot_gen = (op_seq >> _ROB_SLOT_BITS) & _SLOT_GEN_MASK
  return (
    ((ctx_generation & 0xFFFF) << _CTX_GEN_LSB)
    | ((op_seq & 0xFFFFFFFF) << _OP_SEQ_LSB)
    | (slot_gen << (1 + _ROB_SLOT_BITS))
    | (rob_slot << 1)
    | (ctx_slot & 0x1)
  )


def decode_parent_tag(tag: int) -> tuple[int, int, int, int, int, int]:
  """Decode `(ctx_slot, rob_slot, slot_gen, op_seq, ctx_gen16, high_bits)` from a 64-bit tag."""
  return (
    tag & 0x1,
    (tag >> 1) & _ROB_SLOT_MASK,
    (tag >> (1 + _ROB_SLOT_BITS)) & _SLOT_GEN_MASK,
    (tag >> _OP_SEQ_LSB) & 0xFFFFFFFF,
    (tag >> _CTX_GEN_LSB) & 0xFFFF,
    tag >> (_CTX_GEN_LSB + 16),
  )


class MultisetCommitment:
  """Strict O(1)-memory, order-independent 256-bit cryptographic multiset commitment."""

  __slots__ = ("by_owner", "count", "digest_sum")

  def __init__(self) -> None:
    self.count: int = 0
    self.digest_sum: int = 0
    self.by_owner: Counter[tuple[int, int]] = Counter()

  def add(self, owner: tuple[int, int], *fields: int) -> None:
    raw = struct.pack(f"<{len(fields)}Q", *(f & 0xFFFFFFFFFFFFFFFF for f in fields))
    h = int.from_bytes(hashlib.sha256(raw).digest(), "big")
    self.count += 1
    self.digest_sum = (self.digest_sum + h) & (_MOD256 - 1)
    self.by_owner[owner] += 1

  def matches(self, other: MultisetCommitment) -> bool:
    return (
      self.count == other.count and self.digest_sum == other.digest_sum and self.by_owner == other.by_owner
    )


@dataclass(frozen=True, slots=True)
class VectorCfgState:
  """Per-owner architectural RVV/ZVT vector config tracked in program order."""

  sew_bits: int | None = None
  lmul_orig_8x: int | None = None
  reduced_lmul_8x: int | None = None
  vl: int | None = None
  mtwiden: int | None = None


@dataclass(frozen=True, slots=True)
class OpReturnSpec:
  """Derived legal E2/return envelope for one issued instruction."""

  op_class: str
  expect_e2: bool
  allowed_sources: frozenset[str]
  min_by_source: Mapping[str, int]
  max_by_source: Mapping[str, int]
  allowed_counts_by_source: Mapping[str, frozenset[int]] = field(default_factory=dict)
  allowed_pu_lanes: frozenset[int] = frozenset()
  is_falu: bool = False
  is_vme_mac: bool = False
  is_vme_drain: bool = False
  single_lane_returns: bool = False


_NO_RETURN_SPEC = OpReturnSpec(
  op_class="scalar_nonmem", expect_e2=False, allowed_sources=frozenset(), min_by_source={}, max_by_source={}
)
_SCALAR_LSU_SPEC = OpReturnSpec(
  op_class="scalar_lsu",
  expect_e2=False,
  allowed_sources=frozenset({"scalar_lsu"}),
  min_by_source={"scalar_lsu": 1},
  max_by_source={"scalar_lsu": 1},
)
_VME_MAC_SPEC = OpReturnSpec(
  op_class="vme_mac",
  expect_e2=True,
  allowed_sources=frozenset({"vme_rt"}),
  min_by_source={"vme_rt": 1},
  max_by_source={"vme_rt": 1},
  is_vme_mac=True,
)
_VME_RT_SPEC = OpReturnSpec(
  op_class="vme_rt_ctrl",
  expect_e2=True,
  allowed_sources=frozenset({"vme_rt"}),
  min_by_source={"vme_rt": 1},
  max_by_source={"vme_rt": 1},
)


def _compute_reduced_lmul_8x(sew_bits: int, vl: int, lmul_orig_8x: int) -> int:
  """Exact CoralNPU RvvFrontEnd.sv reduced_lmul derivation for VLEN=128 (in 1/8 units)."""
  # RvvFrontEnd.sv:519-585 maps vl_minus_one to smallest power-of-2 LMUL in {1/4..8}.
  if vl <= 0:
    return 2  # LMUL1_4
  bytes_needed = vl * (sew_bits // 8)
  # Thresholds in bytes for VLENB=16: <=4 -> mf4(2), <=8 -> mf2(4), <=16 -> m1(8),
  # <=32 -> m2(16), <=64 -> m4(32), <=128 -> m8(64).
  for lmul_8x, max_bytes in ((2, 4), (4, 8), (8, 16), (16, 32), (32, 64), (64, 128)):
    if bytes_needed <= max_bytes:
      return min(lmul_8x, lmul_orig_8x)
  return lmul_orig_8x


def _update_vector_cfg(word: int, prev: VectorCfgState) -> VectorCfgState:
  """Decode OPCFG (`opcode == 0x57, funct3 == 0b111`) into next `VectorCfgState`."""
  bit31 = (word >> 31) & 1
  bits31_30 = (word >> 30) & 0x3
  funct7 = (word >> 25) & 0x7F
  rd = (word >> 7) & 0x1F
  rs1 = (word >> 15) & 0x1F

  if bit31 == 0:
    # vsetvli rd, rs1, zimm[10:0]
    zimm11 = (word >> 20) & 0x7FF
    sew = _VSEW_TO_BITS.get((zimm11 >> 3) & 0x7)
    lmul_8x = _VLMUL_TO_8X.get(zimm11 & 0x7)
    if sew is None or lmul_8x is None or lmul_8x < 2:
      return VectorCfgState()
    vlmax = (_VLENB * lmul_8x) // sew
    vl: int | None
    if rs1 == 0 and rd == 0:
      vl = prev.vl if (prev.vl is not None and prev.vl <= vlmax) else None
    elif rs1 == 0 and rd != 0:
      vl = vlmax
    else:
      vl = None
    red = _compute_reduced_lmul_8x(sew, vl, lmul_8x) if vl is not None else None
    return VectorCfgState(sew_bits=sew, lmul_orig_8x=lmul_8x, reduced_lmul_8x=red, vl=vl, mtwiden=0)

  if bits31_30 == 0b11:
    # vsetivli rd, uimm[4:0], zimm[9:0]
    zimm10 = (word >> 20) & 0x3FF
    sew = _VSEW_TO_BITS.get((zimm10 >> 3) & 0x7)
    lmul_8x = _VLMUL_TO_8X.get(zimm10 & 0x7)
    if sew is None or lmul_8x is None or lmul_8x < 2:
      return VectorCfgState()
    vlmax = (_VLENB * lmul_8x) // sew
    vl_val = min(rs1, vlmax)
    red = _compute_reduced_lmul_8x(sew, vl_val, lmul_8x)
    return VectorCfgState(sew_bits=sew, lmul_orig_8x=lmul_8x, reduced_lmul_8x=red, vl=vl_val, mtwiden=0)

  if funct7 == 0b1000000:
    # vsetvl rd, rs1, rs2 (dynamic GPR vtype & avl)
    return VectorCfgState(mtwiden=0)

  if funct7 == 0b1000010 and rd == 0:
    # Zvt msetmtype rs1, rs2 (dynamic GPR mtype & vtype)
    return VectorCfgState(mtwiden=None)

  if (
    ((word >> 29) & 0x7) == 0b100
    and ((word >> 25) & 0x7) == 0b100
    and ((word >> 20) & 0x7) == 0b100
    and ((word >> 17) & 0x7) == 0
    and rd == 0
  ):
    # Zvt msetmtypei (immediate sew & mtwiden)
    mtwiden = (word >> 15) & 0x3
    sew = _VSEW_TO_BITS.get((word >> 23) & 0x3)
    if mtwiden != 0 and sew is not None:
      lmul_8x = {8: 8, 16: 16, 32: 32}[sew]
      return VectorCfgState(
        sew_bits=sew, lmul_orig_8x=lmul_8x, reduced_lmul_8x=lmul_8x, vl=0, mtwiden=mtwiden
      )
    return VectorCfgState(sew_bits=sew, lmul_orig_8x=8, reduced_lmul_8x=8, vl=0, mtwiden=0)

  if funct7 == 0b1000100 and ((word >> 22) & 0x7) == 0:
    # Zvt msettn / msettm / msettk: preserves sew/lmul/mtwiden; msettn may change vl when mtwiden==0
    if ((word >> 20) & 0x3) == 0 and prev.mtwiden == 0:
      return VectorCfgState(
        sew_bits=prev.sew_bits, lmul_orig_8x=prev.lmul_orig_8x, reduced_lmul_8x=None, vl=None, mtwiden=0
      )
    return prev

  return VectorCfgState()


def _is_zvt_vtmv_vt(word: int) -> bool:
  return (word & 0xFFF0707F) == 0x43F06057


def _is_zvt_vtzero(word: int) -> bool:
  return (word & 0xFFFFF0FF) == 0x43E06057


def _is_zvt_vtdiscard(word: int) -> bool:
  return (word & 0xFFFFFFFF) == 0x43C06057


def _is_zvt_vtmv_tv(word: int) -> bool:
  return (word & 0xFE007FFF) == 0x5E006057


def _is_zvt_matmul(word: int) -> bool:
  # vtmmu.tvv / vtmms.tvv / vtfmm.tvv / vtfmm.alt.tvv
  return (word & 0xFE00607F) == 0xF2000077


def _is_zvt_tile_mem(word: int) -> bool:
  # vtle{8,16,32,64} / vtse{8,16,32,64}: LOAD-FP(0x07)/STORE-FP(0x27), mew=1, mop=0, vm=1, w=111, vd=0
  opc = word & 0x7F
  return opc in (0x07, 0x27) and (word & 0x1E007FFF) == 0x12007000 | opc


def _derive_rvv_ari_spec(word: int, vcfg: VectorCfgState) -> OpReturnSpec:
  """Derive exact RVV non-memory arithmetic/conversion/permute PU lanes and uop count."""
  funct3 = (word >> 12) & 0x7
  funct6 = (word >> 26) & 0x3F
  vs1 = (word >> 15) & 0x1F
  vs2 = (word >> 20) & 0x1F

  # Check vl == 0 suppression (rvv_backend_decode_unit_ari.sv:4035-4080).
  ignores_vl0 = (
    (funct3 == 0b011 and funct6 == 0b100111)  # vmv<nr>r.v
    or (
      funct3 == 0b010 and funct6 == 0b010000 and vs1 in (0b00000, 0b10000, 0b10001)
    )  # vmv.x.s/vcpop/vfirst
    or (funct3 == 0b001 and funct6 == 0b010000 and vs1 == 0b00000)  # vfmv.f.s
  )
  if vcfg.vl == 0 and not ignores_vl0:
    return OpReturnSpec(
      op_class="rvv_ari_vl0",
      expect_e2=False,
      allowed_sources=frozenset(),
      min_by_source={},
      max_by_source={},
    )

  is_falu = False
  uop_scale = 1
  scalar_or_red = False

  if funct3 in (0b001, 0b101):  # OPFVV / OPFVF
    if funct6 in (0x20, 0x21) or (funct6 == 0x13 and vs1 == 0):
      lanes = _PU_LANES_DIV
    elif funct6 in (0x01, 0x03, 0x05, 0x07):
      lanes = _PU_LANES_PMTRDT
      scalar_or_red = True
    elif funct6 in (0x0E, 0x0F):
      lanes = _PU_LANES_PMTRDT
    elif funct6 == 0x17 or funct6 == 0x10:
      lanes = _PU_LANES_ALU
      if funct6 == 0x10:
        scalar_or_red = True
    else:
      lanes = _PU_LANES_FALU
      is_falu = True
      if funct6 == 0x12 and vs1 in (8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20, 21, 22, 23, 28, 29):
        # Widening (vfwcvt*) or narrowing (vfncvt*, vfncvtbf16.f.f.w) operates at 2*LMUL.
        uop_scale = 2
      elif funct6 in (0x30, 0x32, 0x34, 0x36, 0x38, 0x39, 0x3A, 0x3B, 0x3C, 0x3D, 0x3E, 0x3F):
        uop_scale = 2
  elif funct3 in (0b000, 0b011, 0b100):  # OPIVV / OPIVI / OPIVX
    if funct6 in (0x0C, 0x0E, 0x0F):
      lanes = _PU_LANES_PMTRDT
    elif funct6 == 0x27 and funct3 != 0b011:
      lanes = _PU_LANES_MUL
    else:
      lanes = _PU_LANES_ALU
    if funct6 in (0x2C, 0x2D, 0x2E, 0x2F):
      uop_scale = 2
  else:  # OPMVV (0b010) / OPMVX (0b110) non-ZVT
    if funct6 == 0x12 and vs1 in (2, 3, 4, 5, 6, 7):
      # vzext.vf2/4/8, vsext.vf2/4/8: dest is SEW -> uop count follows reduced_lmul (scale=1).
      lanes = _PU_LANES_ALU
    elif funct6 in (0x20, 0x21, 0x22, 0x23):
      lanes = _PU_LANES_DIV
    elif funct6 in (
      0x24,
      0x25,
      0x26,
      0x27,
      0x29,
      0x2B,
      0x2D,
      0x2F,
      0x38,
      0x3A,
      0x3B,
      0x3C,
      0x3D,
      0x3E,
      0x3F,
    ):
      lanes = _PU_LANES_MUL
      if funct6 >= 0x38:
        uop_scale = 2
    elif funct6 in (
      0x00,
      0x01,
      0x02,
      0x03,
      0x04,
      0x05,
      0x06,
      0x07,
      0x0E,
      0x0F,
      0x17,
      0x30,
      0x31,
      0x34,
      0x35,
    ):
      lanes = _PU_LANES_PMTRDT
      if funct6 in (0x00, 0x01, 0x02, 0x03, 0x04, 0x05, 0x06, 0x07, 0x30, 0x31, 0x34, 0x35):
        scalar_or_red = True
    elif (funct6 == 0x10 and vs1 == 0b10000) or (funct6 == 0x14 and vs1 == 0b10000):
      lanes = _PU_LANES_PMTRDT
      scalar_or_red = True
    else:
      lanes = _PU_LANES_ALU
      if funct6 == 0x10 and (vs1 in (0, 0b10001) or vs2 == 0):
        scalar_or_red = True
      if funct6 in (0x30, 0x31, 0x32, 0x33, 0x34, 0x35, 0x36, 0x37):
        uop_scale = 2

  # Whole-register move vmv<nr>r.v (OPIVI funct6=0x27): exact nr = (vs1 & 7) + 1 uops.
  if funct3 == 0b011 and funct6 == 0x27:
    nr = (vs1 & 0x7) + 1
    return OpReturnSpec(
      op_class="rvv_ari",
      expect_e2=False,
      allowed_sources=frozenset({"rvv_pu"}),
      min_by_source={"rvv_pu": nr},
      max_by_source={"rvv_pu": nr},
      allowed_pu_lanes=_PU_LANES_ALU,
      is_falu=False,
    )

  if scalar_or_red:
    hi = max(1, (uop_scale * vcfg.lmul_orig_8x) // 8) if vcfg.lmul_orig_8x is not None else 8
    return OpReturnSpec(
      op_class="rvv_ari",
      expect_e2=False,
      allowed_sources=frozenset({"rvv_pu"}),
      min_by_source={"rvv_pu": 1},
      max_by_source={"rvv_pu": hi},
      allowed_pu_lanes=lanes,
      is_falu=is_falu,
    )

  if vcfg.reduced_lmul_8x is not None:
    exact = max(1, (uop_scale * vcfg.reduced_lmul_8x) // 8)
    return OpReturnSpec(
      op_class="rvv_ari",
      expect_e2=False,
      allowed_sources=frozenset({"rvv_pu"}),
      min_by_source={"rvv_pu": exact},
      max_by_source={"rvv_pu": exact},
      allowed_pu_lanes=lanes,
      is_falu=is_falu,
    )

  hi = max(1, (uop_scale * vcfg.lmul_orig_8x) // 8) if vcfg.lmul_orig_8x is not None else 8
  hi = min(hi, 8)
  allowed_cnts = frozenset(c for c in _POW2_COUNTS_1_8 if c <= hi)
  return OpReturnSpec(
    op_class="rvv_ari",
    expect_e2=False,
    allowed_sources=frozenset({"rvv_pu"}),
    min_by_source={"rvv_pu": 1},
    max_by_source={"rvv_pu": hi},
    allowed_counts_by_source={"rvv_pu": allowed_cnts},
    allowed_pu_lanes=lanes,
    is_falu=is_falu,
  )


def derive_op_return_spec(word: int, vcfg: VectorCfgState) -> tuple[OpReturnSpec, VectorCfgState]:
  """Derive `(OpReturnSpec, next_vcfg)` from one 32-bit RV32/RVV/ZVT instruction word."""
  opc = word & 0x7F
  funct3 = (word >> 12) & 0x7

  if opc == 0x57 and funct3 == 0b111:
    return _NO_RETURN_SPEC, _update_vector_cfg(word, vcfg)

  if opc in _SCALAR_NONMEM_OPCODES:
    return _NO_RETURN_SPEC, vcfg

  if opc in (0x03, 0x23):
    return _SCALAR_LSU_SPEC, vcfg

  if _is_zvt_matmul(word):
    return _VME_MAC_SPEC, vcfg

  if opc == 0x57 and funct3 == 0b110:
    if _is_zvt_vtmv_vt(word):
      sew_bits = vcfg.sew_bits
      if sew_bits is not None and sew_bits in _ZVT_SEW_TO_DRAIN_UOPS:
        exact_d = _ZVT_SEW_TO_DRAIN_UOPS[sew_bits]
        return (
          OpReturnSpec(
            op_class="vme_drain",
            expect_e2=True,
            allowed_sources=frozenset({"vme_drain"}),
            min_by_source={"vme_drain": exact_d},
            max_by_source={"vme_drain": exact_d},
            is_vme_drain=True,
            single_lane_returns=True,
          ),
          vcfg,
        )
      return (
        OpReturnSpec(
          op_class="vme_drain",
          expect_e2=True,
          allowed_sources=frozenset({"vme_drain"}),
          min_by_source={"vme_drain": 1},
          max_by_source={"vme_drain": 4},
          allowed_counts_by_source={"vme_drain": _POW2_COUNTS_1_4},
          is_vme_drain=True,
          single_lane_returns=True,
        ),
        vcfg,
      )
    if _is_zvt_vtzero(word) or _is_zvt_vtdiscard(word) or _is_zvt_vtmv_tv(word):
      return _VME_RT_SPEC, vcfg

  if opc in (0x07, 0x27):
    if funct3 == 0b010:
      # Scalar FP load/store (flw / fsw)
      return _SCALAR_LSU_SPEC, vcfg
    if _is_zvt_tile_mem(word):
      return _VME_RT_SPEC, vcfg
    # RVV vector load / store
    mop = (word >> 26) & 0x3
    umop = (word >> 20) & 0x1F
    nf = ((word >> 29) & 0x7) + 1
    is_whole_reg = mop == 0 and umop == 0x08
    if vcfg.vl == 0 and not is_whole_reg:
      return (
        OpReturnSpec(
          op_class="vec_lsu_vl0",
          expect_e2=False,
          allowed_sources=frozenset(),
          min_by_source={},
          max_by_source={},
        ),
        vcfg,
      )
    eew_bits = _LSU_WIDTH_TO_BITS.get(funct3)
    allowed_pu_counts: Mapping[str, frozenset[int]] = {}
    if is_whole_reg:
      min_pu = max_pu = nf
    elif mop == 0 and umop == 0x0B:
      min_pu = max_pu = 1
    elif mop == 0 and umop in (0x00, 0x10):
      if vcfg.sew_bits is not None and vcfg.reduced_lmul_8x is not None and eew_bits is not None:
        exact_pu = nf * max(1, (vcfg.reduced_lmul_8x * eew_bits) // (vcfg.sew_bits * 8))
        min_pu = max_pu = exact_pu
      else:
        min_pu = nf
        max_pu = 8 * nf
        if nf == 1:
          allowed_pu_counts = {"rvv_pu": _POW2_COUNTS_1_8}
    else:
      min_pu, max_pu = 1, 32
    max_vlsu = max(2, 2 * max_pu)
    return (
      OpReturnSpec(
        op_class="vec_lsu",
        expect_e2=False,
        allowed_sources=frozenset({"vec_lsu", "rvv_pu"}),
        min_by_source={"vec_lsu": 1, "rvv_pu": min_pu},
        max_by_source={"vec_lsu": max_vlsu, "rvv_pu": max_pu},
        allowed_counts_by_source=allowed_pu_counts,
        allowed_pu_lanes=_PU_LANES_LSU,
      ),
      vcfg,
    )

  if opc == 0x57:
    return _derive_rvv_ari_spec(word, vcfg), vcfg

  # Unknown opcode: fail closed by disallowing all returns & E2 accepts.
  return _NO_RETURN_SPEC, vcfg


@dataclass(slots=True)
class _InFlightOp:
  issue_edge: int
  pc: int
  insn_word: int
  expected_tag: int
  spec: OpReturnSpec
  e2_edge: int | None = None
  e2_tag: int | None = None
  ret_counts: Counter[str] = field(default_factory=Counter)
  first_edge_by_src: dict[str, int] = field(default_factory=dict)
  last_edge_by_src: dict[str, int] = field(default_factory=dict)
  vme_drain_lane: int | None = None


def _parse_hex_u64(value: Any, field_name: str) -> int:
  if type(value) is not str or not value.startswith("0x"):
    raise CaptureError("INCOMPLETE", f"{field_name}: expected 0x hex string")
  try:
    parsed = int(value, 16)
  except ValueError as exc:
    raise CaptureError("INCOMPLETE", f"{field_name}: invalid hex value") from exc
  if not 0 <= parsed < (1 << 64):
    raise CaptureError("INCOMPLETE", f"{field_name}: out of uint64 range")
  return parsed


class UceReturnStreamVerifier:
  """O(1)-memory streaming UCE return-evidence and cross-stream verifier.

  Maintains only active in-flight ROB ops (<= 16 per Context), contiguous issue/retire watermarks,
  per-owner `VectorCfgState`, 256-bit multiset commitments for cross-stream 1-to-1 bijections,
  and compact MAC/drain E2 tag sets.
  """

  def __init__(
    self,
    *,
    instances: int,
    owners: Mapping[tuple[int, int], Mapping[str, Any]],
    slot_by_owner: Mapping[tuple[int, int], str] | None,
    slot_elf: Mapping[str, tuple[bytes, int]] | None,
    cancelled_owners: Mapping[tuple[int, int], tuple[int, int]] | None = None,
  ) -> None:
    self._instances = instances
    self._owners = owners
    self._slot_by_owner = slot_by_owner
    self._slot_elf = slot_elf
    self._cancelled_owners: dict[tuple[int, int], tuple[int, int]] = (
      dict(cancelled_owners) if cancelled_owners is not None else {}
    )
    self._vcfg: dict[tuple[int, int], VectorCfgState] = defaultdict(VectorCfgState)
    self._prev_issue_seq: dict[tuple[int, int], int] = {}
    self._prev_retire_seq: dict[tuple[int, int], int] = {}
    self._inflight: dict[tuple[tuple[int, int], int], _InFlightOp] = {}

    self.first_error: str | None = None
    self._return_counts: Counter[str] = Counter()
    self._multi_return_parents: int = 0
    self._retired_parents_checked: int = 0
    self._cancelled_unretired_ops: int = 0
    self._cancelled_l1_gated_ops: int = 0
    self._total_issued: int = 0
    self._total_retired: int = 0
    self._total_e2: int = 0

    # Cross-stream O(1) multiset commitments (uce_issue side).
    self._uce_scalar_lsu = MultisetCommitment()
    self._uce_vec_lsu = MultisetCommitment()
    self._uce_falu_pu = MultisetCommitment()
    self._uce_e2 = MultisetCommitment()
    self._uce_vme_rt = MultisetCommitment()
    self._uce_vme_drain = MultisetCommitment()
    self._uce_all_retire = MultisetCommitment()
    self._uce_noncancel_retire = MultisetCommitment()

    # Cross-stream O(1) multiset commitments (peer streams side).
    self._w4_scalar_rsp = MultisetCommitment()
    self._w4_vec_rsp = MultisetCommitment()
    self._falu_stream_ret = MultisetCommitment()
    self._edges_e2 = MultisetCommitment()
    self._edges_vmert = MultisetCommitment()
    self._edges_wb = MultisetCommitment()

    # Compact E2 MAC/drain tracking for stall_and_am and edges.frontend.mode checks.
    self._e2_mac_tags: set[int] = set()
    self._e2_mac_tags_noncancel: set[int] = set()
    self._stall_mac_tags: set[int] = set()
    self._stall_am_drain_beats: int = 0
    self._drain_counts_by_tag: dict[int, int] = {}
    self._drain_tags_noncancel: set[int] = set()
    self._mode_drain_checked: int = 0
    # Exact W4 byte-count -> rvv_pu count reconciliation for unit-stride unmasked vle/vse
    # issued under dynamic vcfg (e.g. after msetmtype): (owner, op_seq) -> (is_load, pu_count).
    self._dynamic_veclsu_pu: dict[tuple[tuple[int, int], int], tuple[bool, int]] = {}
    self._dynamic_veclsu_w4_bytes: Counter[tuple[tuple[int, int], int]] = Counter()

    self._saw_w4 = False
    self._saw_edges = False
    self._saw_stall = False
    self._saw_falu = False

  def _err(self, msg: str) -> None:
    if self.first_error is None:
      self.first_error = msg

  def _check_cancel_settle_bound(self, owner: tuple[int, int], stage: str, edge: int, op_seq: int) -> None:
    bounds = self._cancelled_owners.get(owner)
    if bounds is not None and edge > bounds[1]:
      self._err(
        f"uce_issue {stage} op_seq={op_seq} at edge {edge} after cancelled owner "
        f"ctx{owner[0]}_gen{owner[1]} settle edge {bounds[1]}"
      )

  def observe_uce_row(self, row: Mapping[str, Any], owner: tuple[int, int]) -> None:
    """Validate one `uce_issue.jsonl` row after full owner/task_key authentication."""
    stage = str(row["stage"])
    edge = int(row["edge"])
    lane = int(row["lane"])
    op_seq = int(row["op_seq"])
    vr = str(row["valid_ready"])
    ret_src = row.get("return_source")

    if stage == "stall":
      if vr != "10":
        self._err(f"uce_issue stall at edge {edge}: expected valid_ready='10', got {vr!r}")
      if ret_src is not None:
        self._err(f"uce_issue stall at edge {edge}: unexpected return_source={ret_src!r}")
      return

    if vr != "11":
      self._err(f"uce_issue {stage} at edge {edge}: expected valid_ready='11', got {vr!r}")
    if stage != "return" and ret_src is not None:
      self._err(f"uce_issue {stage} at edge {edge}: unexpected return_source={ret_src!r}")

    self._check_cancel_settle_bound(owner, stage, edge, op_seq)

    if stage == "issue":
      self._observe_issue(row, owner, edge, lane, op_seq)
    elif stage == "e2_accept":
      self._observe_e2_accept(row, owner, edge, lane, op_seq)
    elif stage == "return":
      self._observe_return(row, owner, edge, lane, op_seq)
    elif stage == "retire":
      self._observe_retire(row, owner, edge, op_seq)

  def _observe_issue(
    self, row: Mapping[str, Any], owner: tuple[int, int], edge: int, lane: int, op_seq: int
  ) -> None:
    if not 0 <= lane < 4:
      self._err(f"uce_issue issue at edge {edge}: invalid dispatch lane {lane}")
    if row["pc"] is None or row["insn_word"] is None:
      self._err(f"uce_issue issue op_seq={op_seq} at edge {edge}: missing pc or insn_word")
      return
    if row["parent_tag"] is not None:
      self._err(f"uce_issue issue op_seq={op_seq} at edge {edge}: unexpected parent_tag")
    pc_val = _parse_hex_u64(row["pc"], "uce_issue.issue.pc")
    insn_val = _parse_hex_u64(row["insn_word"], "uce_issue.issue.insn_word")

    if self._slot_elf is not None:
      if self._slot_by_owner is None or owner not in self._slot_by_owner:
        self._err(
          f"uce_issue issue op_seq={op_seq} at edge {edge}: unmapped slot for ctx{owner[0]}_gen{owner[1]}"
        )
        return
      slot = self._slot_by_owner[owner]
      if slot not in self._slot_elf:
        self._err(
          f"uce_issue issue op_seq={op_seq} at edge {edge}: missing ELF for slot {slot!r}"
        )
        return
      text, text_base = self._slot_elf[slot]
      offset = pc_val - text_base
      if offset < 0 or offset + 4 > len(text) or offset % 4 != 0:
        self._err(f"uce_issue issue PC 0x{pc_val:x} outside slot {slot} .text")
      elif struct.unpack_from("<I", text, offset)[0] != insn_val:
        self._err(f"uce_issue issue word 0x{insn_val:08x} at 0x{pc_val:x} differs from slot {slot} ELF")

    prev_seq = self._prev_issue_seq.get(owner)
    exp_seq = 0 if prev_seq is None else prev_seq + 1
    if op_seq != exp_seq:
      self._err(
        f"uce_issue duplicate or non-contiguous op_seq={op_seq} for ctx{owner[0]}_gen{owner[1]} "
        f"(expected={exp_seq}, prev={prev_seq})"
      )
    self._prev_issue_seq[owner] = op_seq

    op_key = (owner, op_seq)
    if op_key in self._inflight:
      self._err(f"uce_issue duplicate in-flight issue op_seq={op_seq} for ctx{owner[0]}_gen{owner[1]}")
      return

    spec, next_vcfg = derive_op_return_spec(insn_val, self._vcfg[owner])
    self._vcfg[owner] = next_vcfg
    exp_tag = expected_parent_tag(owner[0], owner[1], op_seq)
    self._inflight[op_key] = _InFlightOp(
      issue_edge=edge, pc=pc_val, insn_word=insn_val, expected_tag=exp_tag, spec=spec
    )
    self._total_issued += 1

  def _observe_e2_accept(
    self, row: Mapping[str, Any], owner: tuple[int, int], edge: int, lane: int, op_seq: int
  ) -> None:
    if row["pc"] is None or row["parent_tag"] is None:
      self._err(f"uce_issue e2_accept op_seq={op_seq} at edge {edge}: missing pc or parent_tag")
      return
    if row["insn_word"] is not None:
      self._err(f"uce_issue e2_accept op_seq={op_seq} at edge {edge}: unexpected insn_word")
    pc_val = _parse_hex_u64(row["pc"], "uce_issue.e2_accept.pc")
    ptag = _parse_hex_u64(row["parent_tag"], "uce_issue.e2_accept.parent_tag")

    op = self._inflight.get((owner, op_seq))
    if op is None:
      last_ret = self._prev_retire_seq.get(owner, -1)
      if op_seq <= last_ret:
        self._err(
          f"uce_issue post-retire e2_accept op_seq={op_seq} at edge {edge} for ctx{owner[0]}_gen{owner[1]}"
        )
      else:
        self._err(
          f"uce_issue e2_accept op_seq={op_seq} pc=0x{pc_val:x} lacks prior matching issue "
          f"for ctx{owner[0]}_gen{owner[1]} (edge={edge})"
        )
      return

    if op.issue_edge > edge or op.pc != pc_val:
      self._err(
        f"uce_issue e2_accept op_seq={op_seq} pc=0x{pc_val:x} mismatches issue "
        f"(issue_edge={op.issue_edge}, issue_pc=0x{op.pc:x}, edge={edge})"
      )
    if not op.spec.expect_e2:
      self._err(
        f"uce_issue unexpected e2_accept on {op.spec.op_class} op_seq={op_seq} "
        f"(insn=0x{op.insn_word:08x}, pc=0x{op.pc:x}) for ctx{owner[0]}_gen{owner[1]}"
      )
    if op.e2_edge is not None:
      self._err(
        f"uce_issue duplicate e2_accept for op_seq={op_seq} ctx{owner[0]}_gen{owner[1]} at edge {edge}"
      )
    if ptag != op.expected_tag:
      self._err(
        f"uce_issue e2_accept op_seq={op_seq} parent_tag 0x{ptag:x} != expected 0x{op.expected_tag:x} "
        f"for ctx{owner[0]}_gen{owner[1]} (decoded={decode_parent_tag(ptag)})"
      )

    op.e2_edge = edge
    op.e2_tag = ptag
    self._total_e2 += 1
    self._uce_e2.add(owner, edge, lane, owner[0], owner[1] & 0xFFFF, op_seq, pc_val, ptag)
    if op.spec.is_vme_mac:
      self._e2_mac_tags.add(ptag)
      if owner not in self._cancelled_owners:
        self._e2_mac_tags_noncancel.add(ptag)

  def _observe_return(
    self, row: Mapping[str, Any], owner: tuple[int, int], edge: int, lane: int, op_seq: int
  ) -> None:
    ret_src = row.get("return_source")
    if not isinstance(ret_src, str) or ret_src not in VALID_RETURN_SOURCES:
      self._err(f"uce_issue return op_seq={op_seq} at edge {edge}: invalid return_source {ret_src!r}")
      return
    if row["insn_word"] is not None:
      self._err(f"uce_issue return op_seq={op_seq} at edge {edge}: unexpected insn_word")

    op = self._inflight.get((owner, op_seq))
    if op is None:
      last_ret = self._prev_retire_seq.get(owner, -1)
      if op_seq <= last_ret:
        self._err(
          f"uce_issue post-retire return ({ret_src}) op_seq={op_seq} at edge {edge} "
          f"for ctx{owner[0]}_gen{owner[1]} (already retired)"
        )
      else:
        self._err(
          f"uce_issue return ({ret_src}) op_seq={op_seq} at edge {edge} lacks prior matching issue "
          f"for ctx{owner[0]}_gen{owner[1]}"
        )
      return

    if edge < op.issue_edge:
      self._err(
        f"uce_issue return ({ret_src}) op_seq={op_seq} at edge {edge} precedes issue edge {op.issue_edge}"
      )

    spec = op.spec
    if ret_src not in spec.allowed_sources:
      self._err(
        f"uce_issue return source {ret_src!r} forbidden for {spec.op_class} "
        f"op_seq={op_seq} insn=0x{op.insn_word:08x} pc=0x{op.pc:x} "
        f"(allowed={sorted(spec.allowed_sources)}) for ctx{owner[0]}_gen{owner[1]}"
      )

    # Validate source-specific keys (`pc` vs `parent_tag`) and hardware lanes.
    if ret_src in _PC_RETURN_SOURCES:
      if row["pc"] is None:
        self._err(f"uce_issue {ret_src} return op_seq={op_seq} at edge {edge}: missing pc")
      else:
        pc_val = _parse_hex_u64(row["pc"], f"uce_issue.return.{ret_src}.pc")
        if pc_val != op.pc:
          self._err(
            f"uce_issue {ret_src} return op_seq={op_seq} at edge {edge}: "
            f"pc 0x{pc_val:x} != issued pc 0x{op.pc:x} for ctx{owner[0]}_gen{owner[1]}"
          )
      if row["parent_tag"] is not None:
        self._err(f"uce_issue {ret_src} return op_seq={op_seq} at edge {edge}: unexpected parent_tag")
      exp_lane = owner[0] if ret_src == "scalar_lsu" else 2 + owner[0]
      if lane != exp_lane:
        self._err(
          f"uce_issue {ret_src} return op_seq={op_seq} at edge {edge}: "
          f"lane {lane} != expected {exp_lane} for ctx{owner[0]}_gen{owner[1]}"
        )
    else:
      ptag: int | None = None
      if row["pc"] is not None:
        self._err(f"uce_issue {ret_src} return op_seq={op_seq} at edge {edge}: unexpected non-null pc")
      if row["parent_tag"] is None:
        self._err(f"uce_issue {ret_src} return op_seq={op_seq} at edge {edge}: missing parent_tag")
      else:
        ptag = _parse_hex_u64(row["parent_tag"], f"uce_issue.return.{ret_src}.parent_tag")
        if ptag != op.expected_tag:
          self._err(
            f"uce_issue {ret_src} return op_seq={op_seq} at edge {edge}: "
            f"parent_tag 0x{ptag:x} != expected 0x{op.expected_tag:x} "
            f"for ctx{owner[0]}_gen{owner[1]} (decoded={decode_parent_tag(ptag)})"
          )
        if ret_src in _VME_RETURN_SOURCES:
          if op.e2_edge is None or op.e2_tag is None:
            self._err(
              f"uce_issue {ret_src} return op_seq={op_seq} at edge {edge}: "
              f"missing prior e2_accept for ctx{owner[0]}_gen{owner[1]}"
            )
          elif edge < op.e2_edge or ptag != op.e2_tag:
            self._err(
              f"uce_issue {ret_src} return op_seq={op_seq} at edge {edge}: "
              f"edge/tag mismatch vs e2_accept (e2_edge={op.e2_edge}, e2_tag=0x{op.e2_tag:x}, "
              f"ret_tag=0x{ptag:x})"
            )
      if ret_src == "rvv_pu":
        if lane not in spec.allowed_pu_lanes:
          self._err(
            f"uce_issue rvv_pu return op_seq={op_seq} at edge {edge}: "
            f"lane {lane} not in allowed PU lanes {sorted(spec.allowed_pu_lanes)} "
            f"for {spec.op_class} insn=0x{op.insn_word:08x}"
          )
      elif ret_src in _VME_RETURN_SOURCES:
        if not 0 <= lane < self._instances:
          self._err(
            f"uce_issue {ret_src} return op_seq={op_seq} at edge {edge}: "
            f"physical instance lane {lane} outside [0, {self._instances})"
          )
        if spec.single_lane_returns:
          if op.vme_drain_lane is None:
            op.vme_drain_lane = lane
          elif op.vme_drain_lane != lane:
            self._err(
              f"uce_issue {ret_src} return op_seq={op_seq} at edge {edge}: "
              f"instance lane changed {op.vme_drain_lane} -> {lane} within one parent op"
            )

    # Track per-source counts, upper bounds, and intra-op ordering.
    new_cnt = op.ret_counts[ret_src] + 1
    op.ret_counts[ret_src] = new_cnt
    max_allowed = spec.max_by_source.get(ret_src, 0)
    if new_cnt > max_allowed:
      self._err(
        f"uce_issue duplicate/excess {ret_src} return #{new_cnt} > max {max_allowed} "
        f"for {spec.op_class} op_seq={op_seq} ctx{owner[0]}_gen{owner[1]} at edge {edge}"
      )
    if ret_src not in op.first_edge_by_src:
      op.first_edge_by_src[ret_src] = edge
    op.last_edge_by_src[ret_src] = edge

    # Vector LSU ordering: first rvv_pu cannot arrive before first vec_lsu on non-cancelled ops.
    if spec.op_class == "vec_lsu" and ret_src == "rvv_pu" and "vec_lsu" not in op.first_edge_by_src:
      cbounds = self._cancelled_owners.get(owner)
      if cbounds is None or edge < cbounds[0]:
        self._err(
          f"uce_issue vec_lsu op_seq={op_seq} at edge {edge}: "
          f"rvv_pu return arrived before any vec_lsu return for ctx{owner[0]}_gen{owner[1]}"
        )

    self._return_counts[ret_src] += 1
    gen16 = owner[1] & 0xFFFF
    if ret_src == "scalar_lsu":
      self._uce_scalar_lsu.add(owner, edge, owner[0], gen16, op_seq)
    elif ret_src == "vec_lsu":
      self._uce_vec_lsu.add(owner, edge, owner[0], gen16, op_seq)
    elif ret_src == "rvv_pu" and lane in _PU_LANES_FALU:
      self._uce_falu_pu.add(owner, edge, owner[0], gen16, op_seq, lane - 9)
    elif ret_src == "vme_rt" and ptag is not None:
      self._uce_vme_rt.add(owner, edge, lane, ptag)
    elif ret_src == "vme_drain" and ptag is not None:
      self._uce_vme_drain.add(owner, edge, lane, ptag)

  def _observe_retire(self, row: Mapping[str, Any], owner: tuple[int, int], edge: int, op_seq: int) -> None:
    if row["pc"] is None or row["insn_word"] is None:
      self._err(f"uce_issue retire op_seq={op_seq} at edge {edge}: missing pc or insn_word")
      return
    if row["parent_tag"] is not None:
      self._err(f"uce_issue retire op_seq={op_seq} at edge {edge}: unexpected parent_tag")
    pc_val = _parse_hex_u64(row["pc"], "uce_issue.retire.pc")
    insn_val = _parse_hex_u64(row["insn_word"], "uce_issue.retire.insn_word")

    prev_ret = self._prev_retire_seq.get(owner)
    exp_ret = 0 if prev_ret is None else prev_ret + 1
    if op_seq != exp_ret:
      self._err(
        f"uce_issue duplicate or non-contiguous retire op_seq={op_seq} "
        f"for ctx{owner[0]}_gen{owner[1]} (expected={exp_ret}, prev={prev_ret})"
      )
    self._prev_retire_seq[owner] = op_seq

    op = self._inflight.pop((owner, op_seq), None)
    if op is None:
      self._err(
        f"uce_issue retire op_seq={op_seq} pc=0x{pc_val:x} word=0x{insn_val:08x} lacks matching issue "
        f"for ctx{owner[0]}_gen{owner[1]} (edge={edge})"
      )
      return

    if op.issue_edge > edge or op.pc != pc_val or op.insn_word != insn_val:
      self._err(
        f"uce_issue retire op_seq={op_seq} pc=0x{pc_val:x} word=0x{insn_val:08x} mismatches issue "
        f"(issue_edge={op.issue_edge}, pc=0x{op.pc:x}, word=0x{op.insn_word:08x}, edge={edge})"
      )

    # Check post-cancel L1 gate allowance ONLY for cancelled owners retiring at/after cancel_wire.
    cbounds = self._cancelled_owners.get(owner)
    post_cancel_l1_gated = cbounds is not None and edge >= cbounds[0]

    spec = op.spec
    if spec.expect_e2 and op.e2_edge is None and not post_cancel_l1_gated:
      self._err(
        f"uce_issue retired {spec.op_class} op_seq={op_seq} at edge {edge} missing required e2_accept "
        f"for ctx{owner[0]}_gen{owner[1]}"
      )

    for src, min_cnt in spec.min_by_source.items():
      got_cnt = op.ret_counts.get(src, 0)
      if got_cnt < min_cnt:
        if post_cancel_l1_gated and src in _PC_RETURN_SOURCES and got_cnt == 0:
          self._cancelled_l1_gated_ops += 1
          continue
        self._err(
          f"uce_issue retired {spec.op_class} op_seq={op_seq} pc=0x{op.pc:x} at edge {edge} "
          f"missing {src} return(s): got {got_cnt} < required {min_cnt} for ctx{owner[0]}_gen{owner[1]}"
        )
    for src, legal_counts in spec.allowed_counts_by_source.items():
      got_cnt = op.ret_counts.get(src, 0)
      if got_cnt > 0 and got_cnt not in legal_counts:
        self._err(
          f"uce_issue retired {spec.op_class} op_seq={op_seq} at edge {edge} illegal {src} "
          f"return count {got_cnt} not in {sorted(legal_counts)} for ctx{owner[0]}_gen{owner[1]}"
        )

    # Vector load/store ordering: final vec_lsu must not arrive strictly after final rvv_pu.
    if (
      spec.op_class == "vec_lsu"
      and "vec_lsu" in op.last_edge_by_src
      and "rvv_pu" in op.last_edge_by_src
      and op.last_edge_by_src["vec_lsu"] > op.last_edge_by_src["rvv_pu"]
    ):
      self._err(
        f"uce_issue vec_lsu op_seq={op_seq} at edge {edge}: last vec_lsu edge "
        f"{op.last_edge_by_src['vec_lsu']} > last rvv_pu edge {op.last_edge_by_src['rvv_pu']}"
      )

    if spec.is_vme_drain and op.e2_tag is not None:
      self._drain_counts_by_tag[op.e2_tag] = op.ret_counts.get("vme_drain", 0)
      if owner not in self._cancelled_owners:
        self._drain_tags_noncancel.add(op.e2_tag)

    # Record dynamic-vcfg unit-stride unmasked nf=1 vle/vse for exact W4 byte-count -> rvv_pu check.
    if (
      spec.op_class == "vec_lsu"
      and owner not in self._cancelled_owners
      and spec.min_by_source.get("rvv_pu") != spec.max_by_source.get("rvv_pu")
      and ((op.insn_word >> 25) & 1) == 1
      and ((op.insn_word >> 26) & 0x3) == 0
      and ((op.insn_word >> 20) & 0x1F) == 0
      and ((op.insn_word >> 29) & 0x7) == 0
    ):
      is_load = (op.insn_word & 0x7F) == 0x07
      self._dynamic_veclsu_pu[(owner, op_seq)] = (is_load, op.ret_counts.get("rvv_pu", 0))

    total_rets = sum(op.ret_counts.values())
    if total_rets > 1:
      self._multi_return_parents += 1
    self._retired_parents_checked += 1
    self._total_retired += 1
    gen32 = owner[1] & 0xFFFFFFFF
    self._uce_all_retire.add(owner, edge, owner[0], gen32, op_seq, pc_val, insn_val)
    if owner not in self._cancelled_owners:
      self._uce_noncancel_retire.add(owner, edge, owner[0], gen32, op_seq, pc_val, insn_val)

  def finalize_uce(self) -> None:
    """Verify end-of-stream in-flight closure (unretired ops allowed ONLY for cancelled owners)."""
    for (owner, op_seq), op in sorted(self._inflight.items()):
      if owner not in self._cancelled_owners:
        self._err(
          f"uce_issue unretired op_seq={op_seq} ({op.spec.op_class}, pc=0x{op.pc:x}) "
          f"for non-cancelled owner ctx{owner[0]}_gen{owner[1]}"
        )
        continue
      self._cancelled_unretired_ops += 1
      if op.spec.is_vme_drain and op.e2_tag is not None and op.ret_counts.get("vme_drain", 0) > 0:
        self._drain_counts_by_tag[op.e2_tag] = op.ret_counts["vme_drain"]
    self._inflight.clear()
    for owner in sorted(self._owners):
      if owner not in self._cancelled_owners and owner not in self._prev_retire_seq:
        self._err(f"uce_issue non-cancelled owner ctx{owner[0]}_gen{owner[1]} produced zero retired ops")

  # ---- Cross-stream peer observation hooks (strict O(1) memory) ----

  def observe_w4_row(self, owner: tuple[int, int], row: Mapping[str, Any]) -> None:
    self._saw_w4 = True
    pkind = str(row["path_kind"])
    if pkind == "vec_req":
      ben = _parse_hex_u64(row["byte_enable"], "w4_payload.byte_enable")
      if ben != 0:
        req_id = _parse_hex_u64(row["req_id"], "w4_payload.req_id")
        dyn_key = (owner, req_id >> 8)
        entry = self._dynamic_veclsu_pu.get(dyn_key)
        if entry is not None and not entry[0]:
          self._dynamic_veclsu_w4_bytes[dyn_key] += ben.bit_count()
      return
    if pkind not in ("scalar_rsp", "vec_rsp"):
      return
    edge = int(row["edge"])
    req_id = _parse_hex_u64(row["req_id"], "w4_payload.req_id")
    op_seq = req_id >> 8
    gen16 = owner[1] & 0xFFFF
    if pkind == "scalar_rsp":
      self._w4_scalar_rsp.add(owner, edge, owner[0], gen16, op_seq)
    else:
      self._w4_vec_rsp.add(owner, edge, owner[0], gen16, op_seq)
      if int(row["visible"]) == 0:
        dyn_key = (owner, op_seq)
        entry = self._dynamic_veclsu_pu.get(dyn_key)
        if entry is not None and entry[0]:
          bmask = _parse_hex_u64(row["byte_mask"], "w4_payload.byte_mask")
          self._dynamic_veclsu_w4_bytes[dyn_key] += bmask.bit_count()

  def observe_edges_row(
    self,
    row: dict[str, Any],
    *,
    edge: int,
    inst: int,
    owners_lo16: Mapping[tuple[int, int], tuple[int, int]],
  ) -> None:
    """Observe MULTI `edges.jsonl` `frontend.{e2,mode}` and `pipeline.{vmert,writeback}`."""
    self._saw_edges = True
    if self._instances <= 1:
      return
    if "frontend" in row:
      for fe in events(row, "frontend"):
        st = fe.get("stage")
        if st == "e2":
          fe_lane = uint(fe, "lane", 4)
          fe_ctx = uint(fe, "ctx_slot", 1)
          fe_pc = uint(fe, "pc", 32)
          fe_tag = uint(fe, "tag", 64)
          _tc, _rs, _sg, fe_seq, fe_gen16, _hi = decode_parent_tag(fe_tag)
          owner = owners_lo16.get((fe_ctx, fe_gen16), (fe_ctx, fe_gen16))
          self._edges_e2.add(owner, edge, fe_lane, fe_ctx, fe_gen16, fe_seq, fe_pc, fe_tag)
        elif st == "mode":
          fe_tag = uint(fe, "tag", 64)
          if fe_tag in self._drain_counts_by_tag and fe_tag in self._drain_tags_noncancel:
            vtype = uint(fe, "vtype", 16)
            vsew = (vtype >> 3) & 0x7
            exp_d = {0: 1, 1: 2, 2: 4}.get(vsew)
            got_d = self._drain_counts_by_tag[fe_tag]
            if exp_d is None or got_d != exp_d:
              self._err(
                f"edges.jsonl frontend.mode tag=0x{fe_tag:x} vtype=0x{vtype:x} expects "
                f"{exp_d} vme_drain return(s), observed {got_d} in uce_issue"
              )
            self._mode_drain_checked += 1
    if "pipeline" in row:
      for pe in events(row, "pipeline"):
        st = pe.get("stage")
        if st in ("vmert", "writeback"):
          ptag = uint(pe, "tag", 64)
          tctx, _rs, _sg, _seq, tgen16, _hi = decode_parent_tag(ptag)
          owner = owners_lo16.get((tctx, tgen16), (tctx, tgen16))
          if st == "vmert":
            self._edges_vmert.add(owner, edge, inst, ptag)
          else:
            self._edges_wb.add(owner, edge, inst, ptag)

  def observe_stall_row(self, row: Mapping[str, Any]) -> None:
    self._saw_stall = True
    sdk = str(row["source_delivery_kind"])
    if sdk in ("preload_mac", "vrf_mac", "diag_zero_or_cancel") and "parent_tag" in row:
      ptag = _parse_hex_u64(row["parent_tag"], "stall_and_am.parent_tag")
      self._stall_mac_tags.add(ptag)
      if ptag not in self._e2_mac_tags:
        self._err(
          f"stall_and_am {sdk} at edge {row.get('edge')}: parent_tag 0x{ptag:x} "
          f"absent from uce_issue e2_accept MAC tags"
        )
    elif sdk == "am_drain":
      self._stall_am_drain_beats += 1

  def observe_falu_return(
    self, *, edge: int, ctx_slot: int, ctx_gen16: int, op_seq: int, unit: int, owner: tuple[int, int]
  ) -> None:
    self._saw_falu = True
    self._falu_stream_ret.add(owner, edge, ctx_slot, ctx_gen16, op_seq, unit)

  def stream_rvv_falu_returns(
    self, falu_path: Path, *, owners_lo16: Mapping[tuple[int, int], tuple[int, int]]
  ) -> None:
    """Stream `probe/rvv_falu_uop.jsonl(.gz)` return events in O(1) memory for 1-to-1 FALU lockstep."""
    self._saw_falu = True

    def _read_obj(raw: bytes, limit: int) -> dict[str, Any]:
      if not raw or not raw.endswith(b"\n") or len(raw) > limit:
        raise CaptureError("INCOMPLETE", f"rvv_falu_uop truncated or oversized line in {falu_path}")
      obj = json.loads(raw.decode("utf-8"))
      if not isinstance(obj, dict):
        raise CaptureError("INCOMPLETE", f"rvv_falu_uop non-object row in {falu_path}")
      return obj

    try:
      fh_ctx = gzip.open(falu_path, "rb") if falu_path.suffix == ".gz" else falu_path.open("rb")
      with fh_ctx as fp:
        hdr = _read_obj(fp.readline(4097), 4096)
        if hdr.get("schema") != "cn_probe_rvv_falu_uop/v1":
          raise CaptureError("input_error", f"unexpected rvv_falu_uop schema {hdr.get('schema')!r}")
        while True:
          row = _read_obj(fp.readline(65537), 65536)
          ev = row.get("event")
          if ev == "end":
            if row.get("complete") is not True:
              raise CaptureError("INCOMPLETE", f"rvv_falu_uop.jsonl incomplete: {falu_path}")
            break
          if ev != "return":
            continue
          edge = int(row["edge"])
          ctx = int(row["ctx_slot"])
          gen16 = int(row["ctx_generation"]) & 0xFFFF
          op_seq = int(row["op_seq"])
          unit = int(row["unit"])
          owner = owners_lo16.get((ctx, gen16), (ctx, gen16))
          self.observe_falu_return(
            edge=edge, ctx_slot=ctx, ctx_gen16=gen16, op_seq=op_seq, unit=unit, owner=owner
          )
    except CaptureError:
      raise
    except (OSError, KeyError, TypeError, ValueError) as exc:
      raise CaptureError("INCOMPLETE", f"unreadable rvv_falu_uop.jsonl {falu_path}: {exc}") from exc

  def finalize_cross_streams(
    self, *, require_w4: bool = True, require_edges: bool = True, require_stall: bool = True
  ) -> dict[str, Any]:
    """Enforce all cross-stream 1-to-1 bijections and raise FAIL on any mismatch."""
    if self.first_error is not None:
      fail(self.first_error)

    if require_w4 or self._saw_w4:
      if not self._uce_scalar_lsu.matches(self._w4_scalar_rsp):
        fail(
          f"uce_issue scalar_lsu ({self._uce_scalar_lsu.count}) != "
          f"w4_payload scalar_rsp ({self._w4_scalar_rsp.count}) 1-to-1 lockstep mismatch"
        )
      if not self._uce_vec_lsu.matches(self._w4_vec_rsp):
        fail(
          f"uce_issue vec_lsu ({self._uce_vec_lsu.count}) != "
          f"w4_payload vec_rsp ({self._w4_vec_rsp.count}) 1-to-1 lockstep mismatch"
        )
      for dyn_key, (_is_load, got_pu) in self._dynamic_veclsu_pu.items():
        nbytes = self._dynamic_veclsu_w4_bytes.get(dyn_key, 0)
        exp_pu = 1 if nbytes <= 16 else (2 if nbytes <= 32 else (4 if nbytes <= 64 else 8))
        if got_pu != exp_pu:
          own, seq = dyn_key
          fail(
            f"uce_issue dynamic vec_lsu op_seq={seq} ctx{own[0]}_gen{own[1]}: "
            f"rvv_pu return count {got_pu} != expected {exp_pu} from w4_payload {nbytes}B transfer"
          )

    if (require_edges or self._saw_edges) and self._instances > 1:
      if not self._uce_e2.matches(self._edges_e2):
        fail(
          f"uce_issue e2_accept ({self._uce_e2.count}) != "
          f"edges.jsonl frontend.e2 ({self._edges_e2.count}) 1-to-1 lockstep mismatch"
        )
      if not self._uce_vme_rt.matches(self._edges_vmert):
        fail(
          f"uce_issue vme_rt ({self._uce_vme_rt.count}) != "
          f"edges.jsonl pipeline.vmert ({self._edges_vmert.count}) 1-to-1 lockstep mismatch"
        )
      if not self._uce_vme_drain.matches(self._edges_wb):
        fail(
          f"uce_issue vme_drain ({self._uce_vme_drain.count}) != "
          f"edges.jsonl pipeline.writeback ({self._edges_wb.count}) 1-to-1 lockstep mismatch"
        )

    if require_stall or self._saw_stall:
      unexecuted_macs = self._e2_mac_tags_noncancel - self._stall_mac_tags
      if unexecuted_macs:
        sample = hex(min(unexecuted_macs))
        fail(
          f"uce_issue accepted {len(unexecuted_macs)} non-cancelled MAC e2_accept tag(s) "
          f"absent from stall_and_am (e.g. {sample})"
        )
      if not self._cancelled_owners and self._stall_am_drain_beats != 4 * self._uce_vme_drain.count:
        fail(
          f"stall_and_am am_drain beats ({self._stall_am_drain_beats}) != "
          f"4 * uce_issue vme_drain returns ({4 * self._uce_vme_drain.count})"
        )

    if self._saw_falu:
      if not self._uce_falu_pu.matches(self._falu_stream_ret):
        fail(
          f"uce_issue rvv_pu FALU returns ({self._uce_falu_pu.count}) != "
          f"rvv_falu_uop.jsonl return events ({self._falu_stream_ret.count}) 1-to-1 lockstep mismatch"
        )

    return {
      "issued_ops": self._total_issued,
      "retired_ops": self._total_retired,
      "e2_accepts": self._total_e2,
      "returns_by_source": dict(sorted(self._return_counts.items())),
      "multi_return_parents": self._multi_return_parents,
      "retired_parents_checked": self._retired_parents_checked,
      "cancelled_unretired_ops": self._cancelled_unretired_ops,
      "cancelled_l1_gated_ops": self._cancelled_l1_gated_ops,
      "cross_stream_verified": {
        "w4_lsu_bijection": require_w4 or self._saw_w4,
        "dynamic_veclsu_uops_checked": len(self._dynamic_veclsu_pu),
        "edges_vme_bijection": (require_edges or self._saw_edges) and self._instances > 1,
        "edges_mode_drains_checked": self._mode_drain_checked,
        "stall_mac_parity": require_stall or self._saw_stall,
        "rvv_falu_bijection": self._saw_falu,
      },
    }


# ---- Cancel-path standalone callable verification API & integration point ----


def _read_json_obj(path: Path) -> dict[str, Any]:
  if path.is_symlink():
    raise CaptureError("input_error", f"symlink forbidden for artifact: {path}")
  if not path.is_file():
    raise CaptureError("INCOMPLETE", f"missing artifact: {path}")
  try:
    doc = parse_strict(path.read_text(encoding="utf-8"))
  except (OSError, UnicodeDecodeError, PackageError, ValueError) as exc:
    raise CaptureError("INCOMPLETE", f"malformed JSON {path}: {exc}") from exc
  if not isinstance(doc, dict):
    raise CaptureError("INCOMPLETE", f"expected JSON object in {path}")
  return doc


def extract_elf32_text_bytes(elf_path: Path) -> tuple[bytes, int]:
  """Read `(text_bytes, text_base)` from an ELF32 little-endian image."""
  if elf_path.is_symlink():
    raise CaptureError("input_error", f"symlink forbidden for ELF image: {elf_path}")
  if not elf_path.is_file():
    raise CaptureError("INCOMPLETE", f"missing ELF image: {elf_path}")
  raw = elf_path.read_bytes()
  if len(raw) < 52 or raw[:4] != b"\x7fELF" or raw[4] != 1 or raw[5] != 1:
    fail(f"{elf_path}: not a valid ELF32 little-endian image")
  e_shoff, _, _, _, _, e_shentsize, e_shnum, e_shstrndx = struct.unpack_from("<IIHHHHHH", raw, 32)
  if e_shoff == 0 or e_shnum == 0 or e_shstrndx >= e_shnum:
    fail(f"{elf_path}: missing section headers")
  str_hdr = e_shoff + e_shstrndx * e_shentsize
  _, _, _, _, str_off, str_size = struct.unpack_from("<IIIIII", raw, str_hdr)
  strtab = raw[str_off : str_off + str_size]
  for i in range(e_shnum):
    off = e_shoff + i * e_shentsize
    sh_name, _sh_type, _sh_flags, sh_addr, sh_offset, sh_size = struct.unpack_from("<IIIIII", raw, off)
    end = strtab.find(b"\x00", sh_name)
    if strtab[sh_name:end].decode("ascii", errors="replace") == ".text":
      return raw[sh_offset : sh_offset + sh_size], sh_addr
  fail(f"{elf_path}: missing .text section")


_extract_elf32_text_bytes = extract_elf32_text_bytes


def load_owners_from_manifest(
  passive_dir: Path,
) -> tuple[dict[tuple[int, int], Mapping[str, Any]], str]:
  """Strictly load admitted `(ctx_slot, ctx_generation) -> admission` map and manifest SHA-256."""
  man_path = passive_dir / "manifest.json"
  man = _read_json_obj(man_path)
  admissions = man.get("admissions")
  if not isinstance(admissions, list) or not admissions:
    raise CaptureError("INCOMPLETE", f"{man_path}: missing or empty admissions")
  owners: dict[tuple[int, int], Mapping[str, Any]] = {}
  for adm in admissions:
    if not isinstance(adm, Mapping) or not isinstance(adm.get("owner"), Mapping):
      raise CaptureError("INCOMPLETE", f"{man_path}: malformed admission entry")
    ow = adm["owner"]
    pair = (
      uint(dict(ow), "ctx_slot", 1),
      _parse_hex_u64(ow.get("ctx_generation"), "manifest.admissions.owner.ctx_generation")
      if isinstance(ow.get("ctx_generation"), str)
      else uint(dict(ow), "ctx_generation", 64),
    )
    if pair in owners:
      fail(f"{man_path}: duplicate admitted owner {pair}")
    owners[pair] = adm
  return owners, file_sha256(man_path)


def build_owner_lookup(
  owners: Mapping[tuple[int, int], Mapping[str, Any]],
) -> tuple[
  dict[tuple[int, int], tuple[int, int]],
  dict[tuple[int, int], tuple[int, int]],
  dict[tuple[int, int], tuple[int, tuple[int, ...]]],
]:
  """Build `(owners_lo32, owners_lo16, expected_tk)` lookups for streaming UCE/cross-stream auth."""
  owners_lo32: dict[tuple[int, int], tuple[int, int]] = {}
  owners_lo16: dict[tuple[int, int], tuple[int, int]] = {}
  expected_tk: dict[tuple[int, int], tuple[int, tuple[int, ...]]] = {}
  for pair, adm in owners.items():
    ow = adm["owner"] if "owner" in adm else adm
    ctx, gen = pair
    k32 = (ctx, gen & 0xFFFFFFFF)
    if k32 in owners_lo32 and owners_lo32[k32] != pair:
      raise CaptureError("input_error", f"ambiguous 32-bit ctx_generation alias on ctx {ctx}")
    owners_lo32[k32] = pair
    k16 = (ctx, gen & 0xFFFF)
    if k16 in owners_lo16 and owners_lo16[k16] != pair:
      raise CaptureError("input_error", f"ambiguous 16-bit ctx_generation alias on ctx {ctx}")
    owners_lo16[k16] = pair
    tk = ow["task_key"]
    expected_tk[pair] = (
      uint(dict(ow), "tile_id", 16),
      tuple(uint(dict(tk), k, 64) for k in _OWNER_TASK_KEY_FIELDS),
    )
  return owners_lo32, owners_lo16, expected_tk


def authenticate_uce_row_owner(
  row: Mapping[str, Any],
  *,
  owners: Mapping[tuple[int, int], Mapping[str, Any]],
  owners_lo32: Mapping[tuple[int, int], tuple[int, int]],
  owners_lo16: Mapping[tuple[int, int], tuple[int, int]],
  expected_tk: Mapping[tuple[int, int], tuple[int, tuple[int, ...]]],
) -> tuple[tuple[int, int] | None, str | None]:
  """Resolve full `(ctx_slot, ctx_generation)` and authenticate `tile_id` + 5-tuple `task_key`."""
  stage = str(row["stage"])
  row_owner = row["owner"]
  if not isinstance(row_owner, Mapping):
    raise CaptureError("INCOMPLETE", f"uce_issue.{stage}: missing owner object")
  ctx = uint(dict(row_owner), "ctx_slot", 1)
  raw_gen = _parse_hex_u64(row_owner.get("ctx_generation"), "uce_issue.owner.ctx_generation")
  owner: tuple[int, int] | None = (ctx, raw_gen) if (ctx, raw_gen) in owners else None
  if owner is None and stage == "retire" and raw_gen < (1 << 32):
    owner = owners_lo32.get((ctx, raw_gen))
  if owner is None and stage in ("e2_accept", "return") and raw_gen < (1 << 16):
    owner = owners_lo16.get((ctx, raw_gen))
  if owner is None:
    return None, f"uce_issue {stage}: unowned (ctx={ctx}, gen={raw_gen})"
  row_tk_map = row_owner.get("task_key")
  if not isinstance(row_tk_map, Mapping):
    raise CaptureError("INCOMPLETE", f"uce_issue.{stage}.owner: missing task_key")
  row_tile = uint(dict(row_owner), "tile_id", 16)
  row_tk = tuple(
    _parse_hex_u64(row_tk_map.get(k), f"uce_issue.{stage}.owner.task_key.{k}")
    for k in _OWNER_TASK_KEY_FIELDS
  )
  exp_tile, exp_tk = expected_tk[owner]
  if row_tile != exp_tile or row_tk != exp_tk:
    return owner, (
      f"uce_issue {stage} owner task_key mismatch for ctx{owner[0]}_gen{owner[1]}: "
      f"got (tile={row_tile}, tk={row_tk}) != expected (tile={exp_tile}, tk={exp_tk})"
    )
  return owner, None


def load_cancel_probe_request(
  probe_dir: Path, *, expected_run: str | None = None
) -> tuple[str, dict[str, Any]]:
  """Load and authenticate `passive/probe/request.json` without allowing silent missing-file skips."""
  if probe_dir.is_symlink():
    raise CaptureError("input_error", f"symlink forbidden for probe directory: {probe_dir}")
  if not probe_dir.is_dir():
    raise CaptureError("INCOMPLETE", f"missing required probe directory: {probe_dir}")
  req_path = probe_dir / "request.json"
  probe_req = _read_json_obj(req_path)
  if probe_req.get("schema") != "cn_cu_v4_probe_request/v1":
    raise CaptureError("input_error", f"{req_path}: unexpected schema {probe_req.get('schema')!r}")
  passive_run = probe_req.get("run")
  if type(passive_run) is not str or not passive_run:
    raise CaptureError("INCOMPLETE", f"{req_path}: missing non-empty run digest")
  if expected_run is not None and passive_run != expected_run:
    raise CaptureError(
      "input_error", f"{req_path}: run digest {passive_run!r} != manifest digest {expected_run!r}"
    )
  streams_req = probe_req.get("streams")
  if not isinstance(streams_req, dict) or "uce_issue" not in streams_req:
    raise CaptureError("INCOMPLETE", f"{req_path}: missing uce_issue bounds")
  return passive_run, streams_req


def _verify_cancel_retirements_parity(
  retire_path: Path,
  verifier: UceReturnStreamVerifier,
  *,
  owners_lo32: Mapping[tuple[int, int], tuple[int, int]],
) -> None:
  """Stream `passive/retirements.jsonl` in O(1) memory and match against `uce_issue.jsonl` retires."""
  if retire_path.is_symlink():
    raise CaptureError("input_error", f"symlink forbidden for retirements stream: {retire_path}")
  if not retire_path.is_file():
    raise CaptureError("INCOMPLETE", f"missing retirements stream: {retire_path}")
  ret_commit = MultisetCommitment()
  try:
    with retire_path.open("rb") as fp:
      while True:
        peek = fp.peek(1)
        if not peek:
          break
        row, _ = _line(fp, 4096)
        tile = uint(row, "tile")
        edge = uint(row, "edge_ordinal", 32)
        words = row.get("words")
        if (
          tile != 0
          or type(words) is not list
          or len(words) != len(abi.CN_RETIRE_WORD_NAMES)
          or any(type(w) is not int or not 0 <= w < (1 << 32) for w in words)
        ):
          fail(f"{retire_path}: invalid retirement words")
        ctx = words[_RETIRE_IDX["ctx_slot"]]
        gen32 = words[_RETIRE_IDX["ctx_generation"]]
        op_seq = words[_RETIRE_IDX["op_seq"]]
        pc = words[_RETIRE_IDX["pc"]]
        insn = words[_RETIRE_IDX["instruction"]]
        trap = words[_RETIRE_IDX["trap"]]
        owner = owners_lo32.get((ctx, gen32))
        if trap != 0 or owner is None:
          fail(f"{retire_path}: unowned or trapping retirement (ctx={ctx}, gen32={gen32}, trap={trap})")
        ret_commit.add(owner, edge, ctx, gen32, op_seq, pc, insn)
  except CaptureError:
    raise
  except (OSError, KeyError, TypeError, ValueError) as exc:
    raise CaptureError(
      "INCOMPLETE", f"unreadable or truncated retirements stream {retire_path}: {exc}"
    ) from exc

  if ret_commit.count == 0:
    raise CaptureError("INCOMPLETE", f"{retire_path}: empty retirements stream")
  if not (
    ret_commit.matches(verifier._uce_noncancel_retire) or ret_commit.matches(verifier._uce_all_retire)
  ):
    fail(
      f"{retire_path} ({ret_commit.count} records) diverges from uce_issue.jsonl retirements "
      f"(non-cancelled={verifier._uce_noncancel_retire.count}, total={verifier._uce_all_retire.count})"
    )


_EDGES_RETURN_TOKENS = (b'"e2"', b'"mode"', b'"vmert"', b'"writeback"', b'"complete"', b'"event"')


def stream_edges_for_return_verifier(
  edges_path: Path,
  verifier: UceReturnStreamVerifier,
  *,
  passive_run: str,
  instances: int,
  owners_lo16: Mapping[tuple[int, int], tuple[int, int]],
) -> None:
  """Stream MULTI `edges.jsonl(.gz)` in O(1) memory, feeding frontend/pipeline events to verifier."""
  if instances <= 1:
    return
  if edges_path.is_symlink():
    raise CaptureError("input_error", f"symlink forbidden for edges.jsonl: {edges_path}")
  if not edges_path.is_file():
    raise CaptureError("INCOMPLETE", f"missing required edges.jsonl: {edges_path}")
  open_fn = gzip.open if edges_path.suffix == ".gz" else Path.open
  saw_end = False
  try:
    with open_fn(edges_path, "rb") as fp:
      hdr_raw = fp.readline((1 << 20) + 1)
      if not hdr_raw or len(hdr_raw) > 4096 or not hdr_raw.endswith(b"\n"):
        raise CaptureError("INCOMPLETE", f"{edges_path}: invalid or truncated header")
      hdr = json.loads(hdr_raw.decode("utf-8"))
      if not isinstance(hdr, dict) or hdr.get("schema") != "cn_cu_edges/v1":
        raise CaptureError(
          "input_error",
          f"{edges_path}: unexpected schema {hdr.get('schema') if isinstance(hdr, dict) else hdr!r}",
        )
      if hdr.get("run_identity_digest") != passive_run:
        raise CaptureError("input_error", f"{edges_path}: run_identity_digest mismatch")
      while True:
        raw = fp.readline((1 << 20) + 1)
        if not raw:
          break
        if len(raw) > (1 << 20) or not raw.endswith(b"\n"):
          raise CaptureError("INCOMPLETE", f"{edges_path}: truncated or oversized edge line")
        if not any(tok in raw for tok in _EDGES_RETURN_TOKENS):
          continue
        row = json.loads(raw.decode("utf-8"))
        if not isinstance(row, dict):
          raise CaptureError("INCOMPLETE", f"{edges_path}: non-object JSONL row")
        if row.get("complete") is True or row.get("event") == "end":
          if row.get("overflow") is True:
            raise CaptureError("INCOMPLETE", f"{edges_path}: overflowed")
          saw_end = True
          break
        verifier.observe_edges_row(
          row, edge=uint(row, "edge", 32), inst=uint(row, "instance", 4), owners_lo16=owners_lo16
        )
  except CaptureError:
    raise
  except (OSError, KeyError, TypeError, ValueError) as exc:
    raise CaptureError("INCOMPLETE", f"unreadable edges.jsonl {edges_path}: {exc}") from exc
  if not saw_end:
    raise CaptureError("INCOMPLETE", f"{edges_path}: missing end/complete trailer")


def verify_cancel_cross_streams(
  passive_dir: Path,
  *,
  verifier: UceReturnStreamVerifier,
  streams_req: Mapping[str, Any],
  passive_run: str,
  instances: int,
  last_edge: int,
  owners: Mapping[tuple[int, int], Mapping[str, Any]],
  owners_lo32: Mapping[tuple[int, int], tuple[int, int]],
  owners_lo16: Mapping[tuple[int, int], tuple[int, int]],
  check_cross_streams: bool = True,
  read_edges: bool = True,
  require_falu: bool = False,
) -> dict[str, Any]:
  """Verify required peer streams (`w4_payload`, `stall_and_am`, MULTI `edges`, `retirements`, FALU)."""
  probe_dir = passive_dir / "probe"
  w4_path = probe_dir / "w4_payload.jsonl"
  stall_path = probe_dir / "stall_and_am.jsonl"
  edges_path = passive_dir / "edges.jsonl"
  retire_path = passive_dir / "retirements.jsonl"
  falu_path = probe_dir / "rvv_falu_uop.jsonl"

  # Check symlinks first to preserve Plan §9.3 precedence (`input_error` > `FAIL` > `INCOMPLETE`).
  if check_cross_streams:
    for p, nm in (
      (w4_path, "w4_payload.jsonl"),
      (stall_path, "stall_and_am.jsonl"),
      (retire_path, "retirements.jsonl"),
      (falu_path, "rvv_falu_uop.jsonl"),
    ):
      if p.is_symlink():
        raise CaptureError("input_error", f"symlink forbidden for {nm}: {p}")
    if read_edges and instances > 1 and edges_path.is_symlink():
      raise CaptureError("input_error", f"symlink forbidden for edges.jsonl: {edges_path}")

  if verifier.first_error is not None:
    fail(verifier.first_error)

  if check_cross_streams:
    if "w4_payload" not in streams_req:
      raise CaptureError("INCOMPLETE", f"{probe_dir / 'request.json'}: missing w4_payload bounds")
    if not w4_path.is_file():
      raise CaptureError("INCOMPLETE", f"missing required w4_payload.jsonl: {w4_path}")
    for row in iter_v4_probe_stream(
      w4_path,
      stream="w4_payload",
      request_bounds=streams_req["w4_payload"],
      run=passive_run,
      instances=instances,
      last_edge=last_edge,
    ):
      row_owner = row["owner"]
      ctx = uint(row_owner, "ctx_slot", 1)
      raw_gen = _parse_hex_u64(row_owner.get("ctx_generation"), "w4_payload.owner.ctx_generation")
      resolved = (ctx, raw_gen) if (ctx, raw_gen) in owners else owners_lo16.get((ctx, raw_gen))
      if resolved is None:
        fail(f"w4_payload: unowned record (ctx={ctx}, gen={raw_gen})")
      verifier.observe_w4_row(resolved, row)

    if "stall_and_am" not in streams_req:
      raise CaptureError("INCOMPLETE", f"{probe_dir / 'request.json'}: missing stall_and_am bounds")
    if not stall_path.is_file():
      raise CaptureError("INCOMPLETE", f"missing required stall_and_am.jsonl: {stall_path}")
    for row in iter_v4_probe_stream(
      stall_path,
      stream="stall_and_am",
      request_bounds=streams_req["stall_and_am"],
      run=passive_run,
      instances=instances,
      last_edge=last_edge,
    ):
      verifier.observe_stall_row(row)

    if read_edges and instances > 1:
      stream_edges_for_return_verifier(
        edges_path,
        verifier,
        passive_run=passive_run,
        instances=instances,
        owners_lo16=owners_lo16,
      )

    if falu_path.is_file():
      verifier.stream_rvv_falu_returns(falu_path, owners_lo16=owners_lo16)
    elif require_falu:
      raise CaptureError("INCOMPLETE", f"missing required rvv_falu_uop.jsonl: {falu_path}")

    _verify_cancel_retirements_parity(retire_path, verifier, owners_lo32=owners_lo32)

  return verifier.finalize_cross_streams(
    require_w4=check_cross_streams,
    require_edges=check_cross_streams and instances > 1,
    require_stall=check_cross_streams,
  )


def verify_v4_capture_return_evidence(
  passive_dir: Path,
  *,
  slot_by_owner: Mapping[tuple[int, int], str],
  slot_elf: Mapping[str, tuple[bytes, int]],
  instances: int,
  last_edge: int | None = None,
  owners: Mapping[tuple[int, int], Mapping[str, Any]] | None = None,
  cancelled_owners: Mapping[tuple[int, int], tuple[int, int]] | None = None,
  require_falu: bool = False,
  check_cross_streams: bool = True,
  read_edges: bool = True,
  expected_run: str | None = None,
) -> dict[str, Any]:
  """Unified O(1)-memory R05 return-evidence verifier for any V4 capture (normal or cancel)."""
  if owners is None:
    loaded_owners, man_sha = load_owners_from_manifest(passive_dir)
    owners = loaded_owners
    if expected_run is None:
      expected_run = man_sha
  elif expected_run is None and (passive_dir / "manifest.json").is_file():
    if (passive_dir / "manifest.json").is_symlink():
      raise CaptureError("input_error", f"symlink forbidden for {passive_dir / 'manifest.json'}")
    expected_run = file_sha256(passive_dir / "manifest.json")

  if not owners:
    raise CaptureError("INCOMPLETE", f"{passive_dir}: empty admitted owners")
  if not slot_elf:
    raise CaptureError("input_error", f"{passive_dir}: empty slot_elf map")
  for pair in owners:
    sl = slot_by_owner.get(pair)
    if sl is None:
      raise CaptureError("INCOMPLETE", f"{passive_dir}: unmapped slot for admitted owner {pair}")
    if sl not in slot_elf:
      raise CaptureError("input_error", f"{passive_dir}: missing ELF bytes for slot {sl!r} (owner {pair})")

  if last_edge is None:
    win = _read_json_obj(passive_dir / "window.json")
    st0 = win.get("status", {}).get("0") if isinstance(win.get("status"), Mapping) else None
    if not isinstance(st0, Mapping) or "posedge_count" not in st0:
      raise CaptureError("INCOMPLETE", f"{passive_dir / 'window.json'}: missing status.0.posedge_count")
    last_edge = uint(dict(st0), "posedge_count", 32)

  probe_dir = passive_dir / "probe"
  passive_run, streams_req = load_cancel_probe_request(probe_dir, expected_run=expected_run)
  uce_path = probe_dir / "uce_issue.jsonl"
  if uce_path.is_symlink():
    raise CaptureError("input_error", f"symlink forbidden for uce_issue.jsonl: {uce_path}")
  if not uce_path.is_file():
    raise CaptureError("INCOMPLETE", f"missing required uce_issue.jsonl: {uce_path}")

  owners_lo32, owners_lo16, expected_tk = build_owner_lookup(owners)
  verifier = UceReturnStreamVerifier(
    instances=instances,
    owners=owners,
    slot_by_owner=slot_by_owner,
    slot_elf=slot_elf,
    cancelled_owners=cancelled_owners,
  )

  for row in iter_v4_probe_stream(
    uce_path,
    stream="uce_issue",
    request_bounds=streams_req["uce_issue"],
    run=passive_run,
    instances=instances,
    last_edge=last_edge,
  ):
    owner, err = authenticate_uce_row_owner(
      row, owners=owners, owners_lo32=owners_lo32, owners_lo16=owners_lo16, expected_tk=expected_tk
    )
    if err is not None:
      verifier._err(err)
    if owner is None:
      continue
    verifier.observe_uce_row(row, owner)

  verifier.finalize_uce()
  return verify_cancel_cross_streams(
    passive_dir,
    verifier=verifier,
    streams_req=streams_req,
    passive_run=passive_run,
    instances=instances,
    last_edge=last_edge,
    owners=owners,
    owners_lo32=owners_lo32,
    owners_lo16=owners_lo16,
    check_cross_streams=check_cross_streams,
    read_edges=read_edges,
    require_falu=require_falu,
  )


def verify_v4_cancel_return_evidence(
  passive_dir: Path,
  *,
  owners: Mapping[tuple[int, int], Mapping[str, Any]],
  slot_by_owner: Mapping[tuple[int, int], str],
  slot_elf: Mapping[str, tuple[bytes, int]],
  instances: int,
  last_edge: int,
  cancelled_owners: Mapping[tuple[int, int], tuple[int, int]],
  check_cross_streams: bool = True,
  expected_run: str | None = None,
) -> dict[str, Any]:
  """Standalone O(1)-memory R05 return-evidence verifier callable from cancel/reuse paths."""
  return verify_v4_capture_return_evidence(
    passive_dir,
    owners=owners,
    slot_by_owner=slot_by_owner,
    slot_elf=slot_elf,
    instances=instances,
    last_edge=last_edge,
    cancelled_owners=cancelled_owners,
    require_falu=False,
    check_cross_streams=check_cross_streams,
    read_edges=True,
    expected_run=expected_run,
  )


def verify_v4_cancel_point_returns(
  cdir: Path,
  *,
  slot_elf: Mapping[str, tuple[bytes, int]] | None = None,
  pkg_dir: Path | None = None,
  p_svc: Mapping[str, Any] | None = None,
  check_cross_streams: bool = True,
) -> dict[str, Any]:
  """Convenience integration point for `cu_v4_cancel_check.verify_cancel_point_r02`.

  Reads `passive/{manifest,services,window}.json` from a cancel-point directory `cdir`, resolves
  slot ELFs either from `slot_elf` or `pkg_dir/{A,B}/image.elf`, and delegates to
  `verify_v4_cancel_return_evidence`.
  """
  passive_dir = cdir / "passive"
  p_man_path = passive_dir / "manifest.json"
  p_man = _read_json_obj(p_man_path)
  p_man_sha = file_sha256(p_man_path)
  svc = dict(p_svc) if p_svc is not None else _read_json_obj(passive_dir / "services.json")
  win = _read_json_obj(passive_dir / "window.json")

  instances = uint(svc, "instances", 4)
  last_edge = uint(win["status"]["0"], "posedge_count", 32)
  admissions = p_man.get("admissions")
  if not isinstance(admissions, list) or not admissions:
    raise CaptureError("INCOMPLETE", f"{cdir}: manifest.json missing admissions")

  owners: dict[tuple[int, int], Mapping[str, Any]] = {}
  for adm in admissions:
    ow = adm["owner"]
    pair = (uint(ow, "ctx_slot", 1), uint(ow, "ctx_generation", 64))
    owners[pair] = adm

  g1_slots_raw = p_man.get("g1_slots") or {}
  g2_slots_raw = p_man.get("g2_slots") or {}
  g1_set = {(uint(o, "ctx_slot", 1), uint(o, "ctx_generation", 64)) for o in svc.get("gen1_owners", ())}
  g2_set = {(uint(o, "ctx_slot", 1), uint(o, "ctx_generation", 64)) for o in svc.get("gen2_owners", ())}

  slot_by_owner: dict[tuple[int, int], str] = {}
  for pair in owners:
    c_str = str(pair[0])
    if pair in g1_set and c_str in g1_slots_raw:
      slot_by_owner[pair] = str(g1_slots_raw[c_str])
    elif pair in g2_set and c_str in g2_slots_raw:
      slot_by_owner[pair] = str(g2_slots_raw[c_str])
    else:
      raise CaptureError("INCOMPLETE", f"{cdir}: cannot resolve executed slot for owner {pair}")

  if slot_elf is None:
    if pkg_dir is None:
      raise CaptureError("input_error", f"{cdir}: supply either slot_elf or pkg_dir")
    resolved_elf: dict[str, tuple[bytes, int]] = {}
    for s in sorted(set(slot_by_owner.values())):
      resolved_elf[s] = _extract_elf32_text_bytes(pkg_dir / s / "image.elf")
    slot_elf = resolved_elf

  anchors = svc.get("cancel_reuse_anchors") or {}
  cancel_wire = uint(anchors, "cancel_wire", 32)
  gen1_settle = uint(anchors, "gen1_settle", 32)
  cancelled_owners: dict[tuple[int, int], tuple[int, int]] = {}
  for o in svc.get("gen1_owners", ()):
    pair = (uint(o, "ctx_slot", 1), uint(o, "ctx_generation", 64))
    settle = uint(o, "last_edge", 32) if "last_edge" in o else gen1_settle
    cancelled_owners[pair] = (cancel_wire, max(gen1_settle, settle))

  return verify_v4_cancel_return_evidence(
    passive_dir,
    owners=owners,
    slot_by_owner=slot_by_owner,
    slot_elf=slot_elf,
    instances=instances,
    last_edge=last_edge,
    cancelled_owners=cancelled_owners,
    check_cross_streams=check_cross_streams,
    expected_run=p_man_sha,
  )
