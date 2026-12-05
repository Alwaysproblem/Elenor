"""C048 / W5-03 oracle-driven VME kernel scenarios: real tensor equations -> expected bytes/flags.

Families (each one ``full`` and one ``_tail`` variant = the eight sealed smoke cases):

  matmul_kblock  C[m][n] = sum_k A[m][k] * B[k][n]                (K-blocked vtfmm accumulate)
  conv_im2col    C[o][p] = sum_{cin,kh,kw} W[o,cin,kh,kw] * X[cin, ho+kh, wo+kw]
  qk_transpose   S[b][i][j] = sum_d Q[b][i][d] * K[b][j][d]       (Q * K^T, K stored [B,Tk,D])
  av_product     O[b][i][d] = sum_j P[b][i][j] * V[b][j][d]       (P * V)

This module is the INDEPENDENT EXPECTED-VALUE PRODUCER, never a DUT substitute:

  - Pure integer / ``fractions.Fraction`` math only (no ``float``, no ``numpy``); it never reads
    DUT RTL sources and never observes a simulator result.
  - Every output bit is produced by replaying the DECLARED blocking plan through the sealed
    C047 bitwise instruction oracles (``bitwise_vme_matmul.vtfmm_tile`` for the BF16
    multiply/accumulate under the frozen ``w3_bf16_fp32_rod_v1`` profile, and
    ``bitwise_rvv_fp32.vfncvtbf16_f_f_w`` for the RNE drain narrowing), in exactly the
    instruction order the scenario equation block declares: seed (vtzero) -> K steps in
    ascending k, tk=2 pairs with the declared odd-K tail method (``tk1_single`` or the
    lane-masked ``tk2_masked``) -> drain narrowing -> BF16 little-endian stores.
  - VME flags (FLG-01: OF|NV only) and RVV narrowing flags (full IEEE set) are aggregated
    separately, exactly as the two per-Context ledgers receive them.

The scenario contract this module owns is ``cn_w5_vme_kernel_smoke/v1`` (see
``validate_scenario``); ``check_scenario_pins`` re-derives every pinned digest/flag from the
declared equation so nobody can hand-edit expected bytes.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Any

import bitwise_rvv_fp32 as rvv_fp32
import bitwise_vme_matmul as vme_mm
from bitwise_bf16_f32 import decode_bf16
from bitwise_scalar import FLAG_DZ, FLAG_NV, FLAG_NX, FLAG_OF, FLAG_UF, FRM_RNE
from bitwise_vme_matmul import VME_EXPOSED_FLAGS_MASK, VME_TE

SCENARIO_SCHEMA = "cn_w5_vme_kernel_smoke/v1"
EXPECTED_SCHEMA = "cn_w5_vme_expected/v1"
INPUT_GENERATOR = "cn_w5_bf16_lcg/v1"
NUMERIC_PROFILE = "w3_bf16_fp32_rod_v1"
TILE_FULL = 16
TILE_TAIL = 12
RVV_FFLAGS_MASK = FLAG_NV | FLAG_DZ | FLAG_OF | FLAG_UF | FLAG_NX

FAMILIES = ("matmul_kblock", "conv_im2col", "qk_transpose", "av_product")
ODD_K_METHODS = ("none", "tk1_single", "tk2_masked")

# Deterministic per-case input seeds (one 64-bit LCG seed per operand block). Fixed constants:
# regenerating the scenario must reproduce byte-identical inputs and expectations.
CASE_TABLE: tuple[dict[str, Any], ...] = (
  # Compute plan (Kernels, C048, FINAL): vtfmm.alt.tvv only (fsrcFmt=FP16ALT), frm=RNE,
  # vtzero seed, ascending-k blocks, one vtfmm per block, per-row drain
  # vtmv.v.t -> vfncvtbf16.f.f.w -> vse16.v. Full variants run the sealed `reference` table
  # (tm=16/tn=16, tk=2 pairs, odd K via one TK1 step); _tail variants run the sealed
  # `c048_tm12` table (tm=12, tk=1 only) on smaller odd-K shapes. matmul's A operand is
  # K-MAJOR (a_t[k][m]); every other binding is row-major (layouts declared per block).
  {
    "name": "matmul_kblock",
    "family": "matmul_kblock",
    "variant": "full",
    "kernel": "K-MATMUL-KBLOCK",
    "mode_table": "reference",
    "shapes": {"m": 16, "n": 16, "k": 32},
    "odd_k": "none",
    "k_step": 2,
    "seeds": {"MAT_A": 0xC048_0001, "MAT_B": 0xC048_0002},
  },
  {
    "name": "matmul_kblock_tail",
    "family": "matmul_kblock",
    "variant": "tail",
    "kernel": "K-MATMUL-KBLOCK-TAIL",
    "mode_table": "c048_tm12",
    "shapes": {"m": 12, "n": 11, "k": 5},
    "odd_k": "none",
    "k_step": 1,
    "seeds": {"MAT_A": 0xC048_0101, "MAT_B": 0xC048_0102},
  },
  {
    "name": "conv_im2col",
    "family": "conv_im2col",
    "variant": "full",
    "kernel": "K-CONV-IM2COL",
    "mode_table": "reference",
    "shapes": {"cin": 3, "cout": 16, "h": 6, "w": 6, "kh": 3, "kw": 3},
    "odd_k": "tk1_single",
    "k_step": 2,
    "seeds": {"CNV_X": 0xC048_0003, "CNV_W": 0xC048_0004},
  },
  {
    "name": "conv_im2col_tail",
    "family": "conv_im2col",
    "variant": "tail",
    "kernel": "K-CONV-IM2COL-TAIL",
    "mode_table": "c048_tm12",
    "shapes": {"cin": 3, "cout": 12, "h": 5, "w": 5, "kh": 3, "kw": 3},
    "odd_k": "none",
    "k_step": 1,
    "seeds": {"CNV_X": 0xC048_0103, "CNV_W": 0xC048_0104},
  },
  {
    "name": "qk_transpose",
    "family": "qk_transpose",
    "variant": "full",
    "kernel": "K-QK-TRANSPOSE",
    "mode_table": "reference",
    "shapes": {"batch": 1, "tq": 16, "tk": 16, "d": 32},
    "odd_k": "none",
    "k_step": 2,
    "seeds": {"QK_Q": 0xC048_0005, "QK_K": 0xC048_0006},
  },
  {
    "name": "qk_transpose_tail",
    "family": "qk_transpose",
    "variant": "tail",
    "kernel": "K-QK-TRANSPOSE-TAIL",
    "mode_table": "c048_tm12",
    "shapes": {"batch": 1, "tq": 12, "tk": 11, "d": 5},
    "odd_k": "none",
    "k_step": 1,
    "seeds": {"QK_Q": 0xC048_0105, "QK_K": 0xC048_0106},
  },
  {
    "name": "av_product",
    "family": "av_product",
    "variant": "full",
    "kernel": "K-AV-PRODUCT",
    "mode_table": "reference",
    "shapes": {"batch": 1, "tq": 16, "tk": 16, "d": 16},
    "odd_k": "none",
    "k_step": 2,
    "seeds": {"AV_P": 0xC048_0007, "AV_V": 0xC048_0008},
  },
  {
    "name": "av_product_tail",
    "family": "av_product",
    "variant": "tail",
    "kernel": "K-AV-PRODUCT-TAIL",
    "mode_table": "c048_tm12",
    "shapes": {"batch": 1, "tq": 12, "tk": 5, "d": 11},
    "odd_k": "none",
    "k_step": 1,
    "seeds": {"AV_P": 0xC048_0107, "AV_V": 0xC048_0108},
  },
)


class ScenarioError(Exception):
  """Coded failure for an invalid cn_w5_vme_kernel_smoke/v1 document or plan."""

  def __init__(self, code: str, detail: str = "") -> None:
    super().__init__(f"{code}: {detail}" if detail else code)
    self.code = code
    self.detail = detail


def _sha256_hex(data: bytes) -> str:
  return hashlib.sha256(data).hexdigest()


def _hex64(value: Any) -> str:
  if not isinstance(value, str) or len(value) != 64 or any(c not in "0123456789abcdef" for c in value):
    raise ScenarioError("BAD_DIGEST", repr(value))
  return value


# ---------------------------------------------------------------------------
# deterministic finite-normal BF16 input generator (cn_w5_bf16_lcg/v1)
# ---------------------------------------------------------------------------
_LCG_MUL = 6364136223846793005
_LCG_ADD = 1442695040888963407
# Exponent band [118, 134] (values ~2^-9 .. 2^7): products and K<=33 accumulate chains stay
# finite, normal and far from the FP32 exponent limits, so a smoke case exercises the numeric
# path (rounding, cancellation, RNE narrowing) without tripping OF/NV in the VME ledger.
_GEN_EXP_LO = 118
_GEN_EXP_COUNT = 17


def generate_bf16_tensor(seed: int, count: int) -> tuple[int, ...]:
  """Deterministic finite-normal BF16 bit patterns (never 0, NaN or Inf)."""
  if not isinstance(seed, int) or seed < 0 or seed > 0xFFFFFFFFFFFFFFFF:
    raise ScenarioError("BAD_SEED", f"seed {seed!r} is not a u64")
  if not isinstance(count, int) or count <= 0:
    raise ScenarioError("BAD_COUNT", f"count {count!r}")
  out: list[int] = []
  state = seed & 0xFFFFFFFFFFFFFFFF
  for _ in range(count):
    state = (state * _LCG_MUL + _LCG_ADD) & 0xFFFFFFFFFFFFFFFF
    bits64 = state >> 11
    sign = (bits64 >> 31) & 1
    exp = _GEN_EXP_LO + (bits64 & (_GEN_EXP_COUNT - 1))
    man = (bits64 >> 8) & 0x7F
    out.append((sign << 15) | (exp << 7) | man)
  return tuple(out)


def bf16_bytes(values: Sequence[int]) -> bytes:
  return b"".join(v.to_bytes(2, "little") for v in values)


# ---------------------------------------------------------------------------
# declared equation -> matrix problem geometry (the only place shapes are interpreted)
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class MatrixProblem:
  """The family equation lowered to one [M, N] output matrix reduced over K."""

  m: int
  n: int
  k: int
  h_out: int = 1  # conv only
  w_out: int = 1

  @property
  def odd_k(self) -> bool:
    return (self.k % 2) == 1


def matrix_problem(family: str, shapes: Mapping[str, int]) -> MatrixProblem:
  def _dim(name: str) -> int:
    v = shapes.get(name)
    if not isinstance(v, int) or isinstance(v, bool) or v <= 0:
      raise ScenarioError("BAD_SHAPE", f"{family}.{name}={v!r}")
    return v

  if family == "matmul_kblock":
    return MatrixProblem(m=_dim("m"), n=_dim("n"), k=_dim("k"))
  if family == "conv_im2col":
    cin, cout, h, w, kh, kw = (_dim(x) for x in ("cin", "cout", "h", "w", "kh", "kw"))
    if kh > h or kw > w:
      raise ScenarioError("BAD_CONV_GEOMETRY", f"kernel {kh}x{kw} larger than input {h}x{w}")
    ho, wo = h - kh + 1, w - kw + 1
    return MatrixProblem(m=cout, n=ho * wo, k=cin * kh * kw, h_out=ho, w_out=wo)
  if family in ("qk_transpose", "av_product"):
    batch, tq, tk, d = (_dim(x) for x in ("batch", "tq", "tk", "d"))
    if batch != 1:
      raise ScenarioError("BAD_BATCH", "the one-tile smoke declares batch=1")
    if family == "qk_transpose":
      return MatrixProblem(m=tq, n=tk, k=d)
    return MatrixProblem(m=tq, n=d, k=tk)
  raise ScenarioError("UNKNOWN_FAMILY", family)


@dataclass(frozen=True)
class CasePlan:
  """One validated scenario case: equation, blocking and operand addressing."""

  name: str
  family: str
  variant: str
  kernel: str
  mode_table: str
  shapes: dict[str, int]
  odd_k: str
  k_step: int
  seeds: dict[str, int]
  problem: MatrixProblem
  tile_m: int
  tile_n: int

  @property
  def tiles(self) -> list[tuple[int, int, int, int]]:
    """(row0, col0, tm, tn) in row-major tile order, tm/tn clipped at the matrix edge."""
    p = self.problem
    out: list[tuple[int, int, int, int]] = []
    for r0 in range(0, p.m, self.tile_m):
      for c0 in range(0, p.n, self.tile_n):
        out.append((r0, c0, min(self.tile_m, p.m - r0), min(self.tile_n, p.n - c0)))
    return out

  def k_steps(self) -> list[tuple[int, int, tuple[bool, ...] | None]]:
    """Ascending-k vtfmm steps as (k0, tk, lane_mask).

    k_step=2 walks TK2 pairs and handles an odd remainder by the declared odd_k method
    (tk1_single = one BF16-MAC-TK1 step, tk2_masked = one lane-masked TK2 step);
    k_step=1 (the c048_tm12 tail template is TK1-only) walks single-K steps and needs
    no odd_k handling.
    """
    p = self.problem
    steps: list[tuple[int, int, tuple[bool, ...] | None]] = []
    if self.k_step == 1:
      if self.odd_k != "none":
        raise ScenarioError("ODD_K_WITH_K1", f"{self.name}: odd_k needs k_step=2")
      return [(k, 1, None) for k in range(p.k)]
    if self.k_step != 2:
      raise ScenarioError("BAD_K_STEP", f"{self.name}: k_step={self.k_step}")
    k = 0
    while k + 1 < p.k:
      steps.append((k, 2, None))
      k += 2
    if k < p.k:
      if self.odd_k == "tk1_single":
        steps.append((k, 1, None))
      elif self.odd_k == "tk2_masked":
        steps.append((k, 2, (True, False)))
      else:
        raise ScenarioError("ODD_K_UNDECLARED", f"{self.name}: k={p.k} is odd")
    elif self.odd_k != "none":
      raise ScenarioError("ODD_K_DECLARED", f"{self.name}: k={p.k} is even")
    return steps


def plan_from_case(case: Mapping[str, Any]) -> CasePlan:
  family = case.get("family")
  if family not in FAMILIES:
    raise ScenarioError("UNKNOWN_FAMILY", repr(family))
  variant = case.get("variant")
  if variant not in ("full", "tail"):
    raise ScenarioError("BAD_VARIANT", repr(variant))
  name = case.get("name")
  want = family if variant == "full" else f"{family}_tail"
  if name != want:
    raise ScenarioError("BAD_CASE_NAME", f"{name!r} must be {want!r}")
  shapes = case.get("shapes")
  if not isinstance(shapes, dict) or not shapes:
    raise ScenarioError("BAD_SHAPES", repr(shapes))
  problem = matrix_problem(family, shapes)
  # CASE_TABLE rows carry odd_k/k_step top-level; scenario documents carry them in
  # $.cases[].blocking.
  blocking = case.get("blocking", {})
  odd_k = case.get("odd_k", blocking.get("odd_k", "none"))
  k_step = case.get("k_step", blocking.get("k_step", 2))
  if odd_k not in ODD_K_METHODS:
    raise ScenarioError("BAD_ODD_K", repr(odd_k))
  if k_step not in (1, 2):
    raise ScenarioError("BAD_K_STEP", repr(k_step))
  tile = TILE_FULL if variant == "full" else TILE_TAIL
  plan = CasePlan(
    name=name,
    family=family,
    variant=variant,
    kernel=str(case.get("kernel", "")),
    mode_table=str(case.get("mode_table", "")),
    shapes={str(k2): v for k2, v in shapes.items()},
    odd_k=odd_k,
    k_step=k_step,
    seeds=dict(case.get("seeds", {})),
    problem=problem,
    tile_m=tile,
    tile_n=tile,
  )
  # Bindings' contract: full = 16x16 tiling under `reference`, tail = 12x12 tiling under
  # `c048_tm12`; edges are clipped tiles (TIL-01), the shape itself may stay the same.
  want_tile = TILE_FULL if variant == "full" else TILE_TAIL
  if plan.tile_m != want_tile or plan.tile_n != want_tile:
    raise ScenarioError("BAD_TILE_FOR_VARIANT", name)
  return plan


# ---------------------------------------------------------------------------
# operand tensors: logical views over generated BF16 element lists
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class OperandBlock:
  binding: str
  seed: int | None
  count: int
  logical_shape: tuple[int, ...]
  storage: str
  values: tuple[int, ...] = ()

  @property
  def bytes_len(self) -> int:
    return self.count * 2

  @property
  def sha256(self) -> str:
    return _sha256_hex(bf16_bytes(self.values))


@dataclass(frozen=True)
class CaseReplay:
  """The oracle result for one scenario case: expected bytes, flags and replay metadata."""

  name: str
  plan: CasePlan
  inputs: tuple[OperandBlock, ...]
  output_binding: str
  output_values: tuple[int, ...]
  output_sha256: str
  vme_flags_delta: int
  rvv_flags_delta: int
  vtfmm_steps: int
  kd01_cells: int
  vme_flags_breakdown: dict[str, int]
  rvv_flags_breakdown: dict[str, int]

  @property
  def output_bytes(self) -> bytes:
    return bf16_bytes(self.output_values)


def _operand_layout(plan: CasePlan) -> tuple[tuple[str, tuple[int, ...], str], ...]:
  """(binding, logical_shape, storage) per input operand, in binding order.

  `storage` is the DECLARED binding layout the kernel loads from (never guessed): matmul's A
  operand arrives K-major (a_t[k][m], 32-byte k-slices), everything else row-major. The
  conv/qk/av transposes into A/B register order happen inside the kernel's frame scratch and
  never change the bound tensor layout.
  """
  p = plan.problem
  s = plan.shapes
  if plan.family == "matmul_kblock":
    return (("MAT_A", (p.k, p.m), "k_major"), ("MAT_B", (p.k, p.n), "row_major"))
  if plan.family == "conv_im2col":
    return (
      ("CNV_X", (s["cin"], s["h"], s["w"]), "row_major"),
      ("CNV_W", (s["cout"], s["cin"], s["kh"], s["kw"]), "row_major"),
    )
  if plan.family == "qk_transpose":
    return (("QK_Q", (1, p.m, p.k), "row_major"), ("QK_K", (1, p.n, p.k), "row_major"))
  return (("AV_P", (1, p.m, p.k), "row_major"), ("AV_V", (1, p.k, p.n), "row_major"))


def _output_binding(plan: CasePlan) -> str:
  return {"matmul_kblock": "MAT_C", "conv_im2col": "CNV_Y", "qk_transpose": "QK_S", "av_product": "AV_O"}[
    plan.family
  ]


def _strides(shape: Sequence[int]) -> tuple[int, ...]:
  strides = [1] * len(shape)
  for i in range(len(shape) - 2, -1, -1):
    strides[i] = strides[i + 1] * shape[i + 1]
  return tuple(strides)


def _pair_operands(
  plan: CasePlan, tensors: Mapping[str, Sequence[int]], r: int, c: int, k: int
) -> tuple[int, int]:
  """The (a_row_elem, b_col_elem) BF16 pair for output cell (r, c) at reduction index k."""
  s = plan.shapes
  if plan.family == "matmul_kblock":
    # MAT_A is k-major: element (r, k) sits at a_t[k][r] = k*M + r.
    return (tensors["MAT_A"][k * plan.problem.m + r], tensors["MAT_B"][k * plan.problem.n + c])
  if plan.family == "conv_im2col":
    cin = s["cin"]
    kw, kh = s["kw"], s["kh"]
    cin_i, rem = divmod(k, kh * kw)
    kh_i, kw_i = divmod(rem, kw)
    ho, wo = divmod(c, plan.problem.w_out)
    w_index = ((r * cin + cin_i) * kh + kh_i) * kw + kw_i
    x_index = ((cin_i * s["h"] + ho + kh_i) * s["w"]) + wo + kw_i
    return (tensors["CNV_W"][w_index], tensors["CNV_X"][x_index])
  if plan.family == "qk_transpose":
    # QK_Q[b][i][d] and QK_K[b][j][d]: the transpose lives in the output indexing (column j).
    return (tensors["QK_Q"][r * plan.problem.k + k], tensors["QK_K"][c * plan.problem.k + k])
  # av_product: AV_P[b][i][j] rows, AV_V[b][j][d] columns.
  return (tensors["AV_P"][r * plan.problem.k + k], tensors["AV_V"][k * plan.problem.n + c])


def replay_case(plan: CasePlan, *, tensors: Mapping[str, Sequence[int]] | None = None) -> CaseReplay:
  """Execute the declared equation + blocking plan through the sealed C047 bitwise oracles.

  ``tensors`` optionally supplies explicit BF16 bit patterns per operand binding (the
  dual-context scenario's exact dyadic role); generation then bypasses the LCG. The
  default path is unchanged: patterns come from the declared per-binding seeds.
  """
  if plan.kernel == "" or plan.mode_table == "":
    raise ScenarioError("MISSING_DECL", f"{plan.name}: kernel/mode_table must be declared")
  operands: dict[str, tuple[int, ...]] = {}
  blocks: list[OperandBlock] = []
  for binding, shape, storage in _operand_layout(plan):
    seed = plan.seeds.get(binding)
    count = 1
    for d in shape:
      count *= d
    if tensors is not None:
      supplied = tensors.get(binding)
      if not isinstance(supplied, Sequence) or len(supplied) != count:
        raise ScenarioError("BAD_TENSOR_OVERRIDE", f"{plan.name}.{binding}")
      values = tuple(supplied)
    else:
      if not isinstance(seed, int):
        raise ScenarioError("MISSING_SEED", f"{plan.name}.{binding}")
      values = generate_bf16_tensor(seed, count)
    operands[binding] = values
    blocks.append(OperandBlock(binding, seed, count, shape, storage, values))

  p = plan.problem
  out_flat: list[int] = [0] * (p.m * p.n)
  vme_flags = 0
  kd01_total = 0
  vtfmm_steps = 0
  rvv_flags = 0
  for r0, c0, tm, tn in plan.tiles:
    # FP32 accumulator tile seeded by vtzero (exact +0, no flags).
    acc: list[list[int]] = [[0] * VME_TE for _ in range(VME_TE)]
    for k0, tk, lane_mask in plan.k_steps():
      mask_grid = None if lane_mask is None else [tuple(lane_mask) for _ in range(tm * tn)]
      # A masked-off lane reads a clamped (duplicate) k index: MSK-01 drops it before any
      # classification, so the loaded value never influences the result.
      lane_k = tuple(min(k0 + i, p.k - 1) for i in range(tk))
      a_rows = [
        tuple(_pair_operands(plan, operands, r0 + r, c0, lane_k[i])[0] for i in range(tk))
        for r in range(tm)
      ]
      b_cols = [
        tuple(_pair_operands(plan, operands, r0, c0 + c, lane_k[i])[1] for i in range(tk))
        for c in range(tn)
      ]
      lane_mask_grid = None
      if mask_grid is not None:
        lane_mask_grid = [mask_grid[r * tn : (r + 1) * tn] for r in range(tm)]
      result = vme_mm.vtfmm_tile(
        acc, a_rows, b_cols, tm=tm, tn=tn, tk=tk, lane_mask_grid=lane_mask_grid, frm=FRM_RNE
      )
      acc = [list(row) for row in result.tile]
      vme_flags |= result.fflags_delta
      kd01_total += len(result.kd01_cells)
      vtfmm_steps += 1
    # Controlled drain: vtmv.v.t moves the tile out, vfncvtbf16.f.f.w narrows RNE, vse16 stores.
    live_fp32 = [acc[r][c] for r in range(tm) for c in range(tn)]
    drained = rvv_fp32.vfncvtbf16_f_f_w(live_fp32, frm=FRM_RNE)
    rvv_flags |= drained.fflags_delta
    for idx, bits in enumerate(drained.lanes):
      r, c = divmod(idx, tn)
      out_flat[(r0 + r) * p.n + (c0 + c)] = bits
  output_binding = _output_binding(plan)
  out_bytes = bf16_bytes(out_flat)
  return CaseReplay(
    name=plan.name,
    plan=plan,
    inputs=tuple(blocks),
    output_binding=output_binding,
    output_values=tuple(out_flat),
    output_sha256=_sha256_hex(out_bytes),
    vme_flags_delta=vme_flags & VME_EXPOSED_FLAGS_MASK,
    rvv_flags_delta=rvv_flags & RVV_FFLAGS_MASK,
    vtfmm_steps=vtfmm_steps,
    kd01_cells=kd01_total,
    vme_flags_breakdown={"of": 1 if vme_flags & FLAG_OF else 0, "nv": 1 if vme_flags & FLAG_NV else 0},
    rvv_flags_breakdown={
      "nv": 1 if rvv_flags & FLAG_NV else 0,
      "dz": 1 if rvv_flags & FLAG_DZ else 0,
      "of": 1 if rvv_flags & FLAG_OF else 0,
      "uf": 1 if rvv_flags & FLAG_UF else 0,
      "nx": 1 if rvv_flags & FLAG_NX else 0,
    },
  )


# ---------------------------------------------------------------------------
# exact-rational equation cross-check (math sanity layer; independent of the replay pipeline)
# ---------------------------------------------------------------------------
def exact_cell_value(plan: CasePlan, tensors: Mapping[str, Sequence[int]], r: int, c: int) -> Fraction:
  """The reduction of the DECLARED tensor equation in exact rational arithmetic."""
  total = Fraction(0)
  for k in range(plan.problem.k):
    a_bits, b_bits = _pair_operands(plan, tensors, r, c, k)
    _, _, va = decode_bf16(a_bits)
    _, _, vb = decode_bf16(b_bits)
    if va is None or vb is None:
      raise ScenarioError("NON_FINITE_PLANNED", f"{plan.name}: generator must not produce NaN/Inf")
    total += va * vb
  return total


def bf16_bits_to_rational(bits: int) -> Fraction:
  _, _, val = decode_bf16(bits)
  if val is None:
    raise ScenarioError("NON_FINITE_RESULT", hex(bits))
  return val  # decode_bf16 already carries the sign in val


def _abs_reduction(plan: CasePlan, tensors: Mapping[str, Sequence[int]], r: int, c: int) -> Fraction:
  """sum_k |a*b| for the declared equation: the magnitude scale of the rounding chain."""
  total = Fraction(0)
  for k in range(plan.problem.k):
    a_bits, b_bits = _pair_operands(plan, tensors, r, c, k)
    _, _, va = decode_bf16(a_bits)
    _, _, vb = decode_bf16(b_bits)
    if va is None or vb is None:
      raise ScenarioError("NON_FINITE_PLANNED", plan.name)
    total += abs(va) * abs(vb)
  return total


def _floor_log2_frac(value: Fraction) -> int:
  e = value.numerator.bit_length() - value.denominator.bit_length()
  while Fraction(2) ** e > value:
    e -= 1
  while Fraction(2) ** (e + 1) <= value:
    e += 1
  return e


def equation_error_bound(
  plan: CasePlan, tensors: Mapping[str, Sequence[int]], r: int, c: int, exact: Fraction, got: Fraction
) -> Fraction:
  """Absolute bound on |drained - exact| for the declared rounding chain.

  Each vtfmm step rounds the 26-bit product tree once (<= 2^-25 relative) and the ROD FP32
  accumulate once (<= 2^-24 relative), both relative to the accumulated-magnitude scale
  sum_k |a*b| (cancellation makes |exact| the wrong scale); the drain narrows once
  (RNE, bounded by one bf16 ulp of the result magnitude).
  """
  steps = len(plan.k_steps())
  scale = _abs_reduction(plan, tensors, r, c)
  chain = (Fraction(1, 2**25) + Fraction(1, 2**24)) * steps * scale
  mag = max(abs(exact), abs(got), Fraction(2) ** -126)
  # One full bf16 ulp of the result scale: RNE may cross the midpoint the exact value sits on.
  return chain + Fraction(2) ** (_floor_log2_frac(mag) - 7)


# ---------------------------------------------------------------------------
# scenario document: canonical build, strict validation, pin re-derivation
# ---------------------------------------------------------------------------
_INPUT_BASE = 0x100000
_INPUT_STRIDE = 0x20000
_OUTPUT_BASE = 0x200000


def build_case_document(replay: CaseReplay) -> dict[str, Any]:
  plan = replay.plan
  inputs = []
  for block in replay.inputs:
    inputs.append(
      {
        "binding": block.binding,
        "generator": INPUT_GENERATOR,
        "seed": block.seed,
        "count": block.count,
        "logical_shape": list(block.logical_shape),
        "storage": block.storage,
        "bytes": block.bytes_len,
        "sha256": block.sha256,
      }
    )
  bindings: dict[str, Any] = {}
  for index, block in enumerate(replay.inputs):
    bindings[block.binding] = {
      "base_iova": _INPUT_BASE + index * _INPUT_STRIDE,
      "size_bytes": block.bytes_len,
      "permissions": "r",
    }
  bindings[replay.output_binding] = {
    "base_iova": _OUTPUT_BASE,
    "size_bytes": len(replay.output_bytes),
    "permissions": "w",
  }
  return {
    "name": plan.name,
    "family": plan.family,
    "variant": plan.variant,
    "kernel": plan.kernel,
    "mode_table": plan.mode_table,
    "launch": {"slot": "A"},
    "package_dir": plan.name,
    # per-case `cn package` output convention under $.package_root:
    #   <package_root>/<package_dir>/<slot>/package.json  (+ slot_freeze.json beside it)
    "equation": {
      "matmul_kblock": "c[m][n] = sum_k a[m][k]*b[k][n]",
      "conv_im2col": "c[o][p] = sum_{cin,kh,kw} w[o,cin,kh,kw]*x[cin,ho+kh,wo+kw], p=(ho,wo)",
      "qk_transpose": "s[b][i][j] = sum_d q[b][i][d]*k[b][j][d]",
      "av_product": "o[b][i][d] = sum_j p[b][i][j]*v[b][j][d]",
    }[plan.family],
    "shapes": plan.shapes,
    "blocking": {
      "tile_m": plan.tile_m,
      "tile_n": plan.tile_n,
      "k_step": plan.k_step,
      "odd_k": plan.odd_k,
      "seed": "vtzero",
      "drain": "vtmv.v.t;vfncvtbf16.f.f.w;vse16",
      "frm": FRM_RNE,
    },
    "bindings": bindings,
    "input": {"blocks": inputs},
    "expect": {
      "outcome": "pass",
      "output": {
        "binding": replay.output_binding,
        "bytes": len(replay.output_bytes),
        "sha256": replay.output_sha256,
      },
      "vme_flags_delta": dict(sorted(replay.vme_flags_breakdown.items())),
      "rvv_flags_delta": dict(sorted(replay.rvv_flags_breakdown.items())),
      "vtfmm_steps": replay.vtfmm_steps,
      "kd01_cells": replay.kd01_cells,
    },
  }


def build_scenario_document() -> dict[str, Any]:
  """Regenerate the canonical eight-case scenario document from the CASE_TABLE constants."""
  cases = []
  expected = {}
  for case in CASE_TABLE:
    plan = plan_from_case(case)
    replay = replay_case(plan)
    cases.append(build_case_document(replay))
    expected[plan.name] = {
      "schema": EXPECTED_SCHEMA,
      "output_bf16_hex": replay.output_bytes.hex(),
      "vme_flags_delta": replay.vme_flags_delta,
      "rvv_flags_delta": replay.rvv_flags_delta,
    }
  document = {
    "schema": SCENARIO_SCHEMA,
    "name": "w5_matmul_smoke",
    "oracle": {
      "module": "hardware/coral_nexus/verification/oracle/vme_kernel_scenarios.py",
      "entry": "oracle_main w5",
      "numeric_profile": NUMERIC_PROFILE,
      "generator": INPUT_GENERATOR,
    },
    "package_root": DEFAULT_PACKAGE_ROOT,
    "expected_blob": expected,
    "cases": cases,
    "budget": {"max_cycles": 4000000},
  }
  return document


DEFAULT_PACKAGE_ROOT = "out/coral_nexus/C048/packages"


_CASE_KEYS = {
  "name",
  "family",
  "variant",
  "kernel",
  "mode_table",
  "package_dir",
  "launch",
  "equation",
  "shapes",
  "blocking",
  "bindings",
  "input",
  "expect",
}
_TOP_KEYS = {"schema", "name", "oracle", "package_root", "expected_blob", "cases", "budget"}


def validate_scenario(document: Any) -> list[CasePlan]:
  """Strict cn_w5_vme_kernel_smoke/v1 validation; returns the parsed per-case plans."""
  if not isinstance(document, dict):
    raise ScenarioError("BAD_DOCUMENT", type(document).__name__)
  unknown = set(document) - _TOP_KEYS
  if unknown:
    raise ScenarioError("UNKNOWN_FIELD", f"${sorted(unknown)}")
  if document.get("schema") != SCENARIO_SCHEMA:
    raise ScenarioError("BAD_SCHEMA", repr(document.get("schema")))
  if document.get("name") != "w5_matmul_smoke":
    raise ScenarioError("BAD_NAME", repr(document.get("name")))
  root = document.get("package_root")
  if not isinstance(root, str) or not root or root.startswith("/"):
    raise ScenarioError("BAD_PACKAGE_ROOT", repr(root))
  oracle = document.get("oracle")
  if not isinstance(oracle, dict) or set(oracle) != {"module", "entry", "numeric_profile", "generator"}:
    raise ScenarioError("BAD_ORACLE_BLOCK", repr(oracle))
  if oracle["numeric_profile"] != NUMERIC_PROFILE or oracle["generator"] != INPUT_GENERATOR:
    raise ScenarioError("BAD_ORACLE_IDENTITY", repr(oracle))
  budget = document.get("budget")
  if (
    not isinstance(budget, dict)
    or not isinstance(budget.get("max_cycles"), int)
    or budget["max_cycles"] <= 0
  ):
    raise ScenarioError("BAD_BUDGET", repr(budget))
  cases = document.get("cases")
  if not isinstance(cases, list) or len(cases) != 2 * len(FAMILIES):
    raise ScenarioError("BAD_CASE_COUNT", repr(None if cases is None else len(cases)))
  plans: list[CasePlan] = []
  seen_names: set[str] = set()
  for index, case in enumerate(cases):
    if not isinstance(case, dict):
      raise ScenarioError("BAD_CASE", f"$cases[{index}]")
    unknown = set(case) - _CASE_KEYS
    if unknown:
      raise ScenarioError("UNKNOWN_FIELD", f"$cases[{index}].{sorted(unknown)}")
    if not isinstance(case.get("launch"), dict) or set(case["launch"]) != {"slot"}:
      raise ScenarioError("BAD_LAUNCH", f"$cases[{index}].launch")
    if case["launch"]["slot"] not in ("A", "B"):
      raise ScenarioError("BAD_SLOT", repr(case["launch"]["slot"]))
    if case.get("package_dir") != case.get("name"):
      raise ScenarioError("BAD_PACKAGE_DIR", f"$cases[{index}].package_dir {case.get('package_dir')!r}")
    plan = plan_from_case(case)
    blocking = case.get("blocking")
    if not isinstance(blocking, dict) or set(blocking) != {
      "tile_m",
      "tile_n",
      "k_step",
      "odd_k",
      "seed",
      "drain",
      "frm",
    }:
      raise ScenarioError("BAD_BLOCKING", f"$cases[{index}].blocking")
    if blocking["tile_m"] != plan.tile_m or blocking["tile_n"] != plan.tile_n:
      raise ScenarioError("TILE_MISMATCH", f"$cases[{index}].blocking.tile_m/tile_n")
    if blocking["k_step"] != plan.k_step or blocking["odd_k"] != plan.odd_k:
      raise ScenarioError("K_STEP_MISMATCH", f"$cases[{index}].blocking")
    if blocking["seed"] != "vtzero" or blocking["frm"] != FRM_RNE:
      raise ScenarioError("BAD_SEED_METHOD", f"$cases[{index}].blocking.seed/frm")
    if blocking["drain"] != "vtmv.v.t;vfncvtbf16.f.f.w;vse16":
      raise ScenarioError("BAD_DRAIN", f"$cases[{index}].blocking.drain")
    if not isinstance(case.get("equation"), str) or "=" not in case["equation"]:
      raise ScenarioError("BAD_EQUATION", f"$cases[{index}].equation")
    if plan.name in seen_names:
      raise ScenarioError("DUPLICATE_CASE", plan.name)
    seen_names.add(plan.name)
    _validate_case_geometry(index, case, plan)
    plans.append(plan)
  want = {f"{fam}" for fam in FAMILIES} | {f"{fam}_tail" for fam in FAMILIES}
  if seen_names != want:
    raise ScenarioError("MISSING_CASES", str(sorted(want - seen_names)))
  return plans


def _validate_case_geometry(index: int, case: Mapping[str, Any], plan: CasePlan) -> None:
  path = f"$cases[{index}]"
  bindings = case.get("bindings")
  if not isinstance(bindings, dict) or not bindings:
    raise ScenarioError("BAD_BINDINGS", f"{path}.bindings")
  ranges: list[tuple[int, int, str]] = []
  for name, spec in bindings.items():
    if not isinstance(spec, dict) or set(spec) != {"base_iova", "size_bytes", "permissions"}:
      raise ScenarioError("BAD_BINDING", f"{path}.bindings.{name}")
    base, size = spec["base_iova"], spec["size_bytes"]
    if not isinstance(base, int) or not isinstance(size, int) or base % 8 != 0 or size <= 0:
      raise ScenarioError("BAD_BINDING_RANGE", f"{path}.bindings.{name}")
    if spec["permissions"] not in ("r", "w", "rw"):
      raise ScenarioError("BAD_PERMISSION", f"{path}.bindings.{name}.permissions")
    ranges.append((base, size, name))
  for i, (b1, s1, n1) in enumerate(ranges):
    for b2, s2, n2 in ranges[i + 1 :]:
      if b1 < b2 + s2 and b2 < b1 + s1:
        raise ScenarioError("BINDING_OVERLAP", f"{path}: {n1} overlaps {n2}")
  blocks = case.get("input")
  if not isinstance(blocks, dict) or not isinstance(blocks.get("blocks"), list) or not blocks["blocks"]:
    raise ScenarioError("BAD_INPUT_BLOCKS", f"{path}.input.blocks")
  declared_seeds: dict[str, int] = {}
  for j, block in enumerate(blocks["blocks"]):
    if not isinstance(block, dict) or set(block) != {
      "binding",
      "generator",
      "seed",
      "count",
      "logical_shape",
      "storage",
      "bytes",
      "sha256",
    }:
      raise ScenarioError("BAD_INPUT_BLOCK", f"{path}.input.blocks[{j}]")
    bpath = f"{path}.input.blocks[{j}]"
    name = block["binding"]
    if name not in bindings:
      raise ScenarioError("UNBOUND_INPUT", f"{bpath}.binding {name!r}")
    if "r" not in bindings[name]["permissions"]:
      raise ScenarioError("INPUT_NOT_READABLE", f"{bpath}.binding {name!r}")
    if block["generator"] != INPUT_GENERATOR:
      raise ScenarioError("BAD_GENERATOR", f"{bpath}.generator")
    seed, count = block["seed"], block["count"]
    if not isinstance(seed, int) or not isinstance(count, int) or count <= 0:
      raise ScenarioError("BAD_INPUT_VALUES", f"{bpath}.seed/count")
    if block["bytes"] != count * 2 or bindings[name]["size_bytes"] != count * 2:
      raise ScenarioError("INPUT_SIZE_MISMATCH", f"{bpath}")
    shape = block["logical_shape"]
    if not isinstance(shape, list) or not all(isinstance(d, int) and d > 0 for d in shape):
      raise ScenarioError("BAD_LOGICAL_SHAPE", f"{bpath}.logical_shape")
    if block["storage"] not in ("row_major", "k_major"):
      raise ScenarioError("BAD_STORAGE", f"{bpath}.storage")
    if _volume(shape) != count:
      raise ScenarioError("SHAPE_VOLUME_MISMATCH", f"{bpath}")
    _hex64(block["sha256"])
    declared_seeds[name] = seed
  expect = case.get("expect")
  if not isinstance(expect, dict) or set(expect) != {
    "outcome",
    "output",
    "vme_flags_delta",
    "rvv_flags_delta",
    "vtfmm_steps",
    "kd01_cells",
  }:
    raise ScenarioError("BAD_EXPECT", f"{path}.expect")
  if expect["outcome"] != "pass":
    raise ScenarioError("BAD_OUTCOME", f"{path}.expect.outcome")
  out = expect["output"]
  if not isinstance(out, dict) or set(out) != {"binding", "bytes", "sha256"}:
    raise ScenarioError("BAD_EXPECT_OUTPUT", f"{path}.expect.output")
  if out["binding"] not in bindings or "w" not in bindings[out["binding"]]["permissions"]:
    raise ScenarioError("OUTPUT_NOT_WRITABLE", f"{path}.expect.output.binding")
  p = plan.problem
  if out["bytes"] != p.m * p.n * 2 or bindings[out["binding"]]["size_bytes"] != p.m * p.n * 2:
    raise ScenarioError("OUTPUT_SIZE_MISMATCH", f"{path}.expect.output")
  _hex64(out["sha256"])
  for flag_block in ("vme_flags_delta", "rvv_flags_delta"):
    flags = expect[flag_block]
    want_keys = ("of", "nv") if flag_block == "vme_flags_delta" else ("dz", "nv", "nx", "of", "uf")
    if (
      not isinstance(flags, dict)
      or set(flags) != set(want_keys)
      or any(v not in (0, 1) for v in flags.values())
    ):
      raise ScenarioError("BAD_FLAGS", f"{path}.expect.{flag_block}")
  if not isinstance(expect["vtfmm_steps"], int) or expect["vtfmm_steps"] <= 0:
    raise ScenarioError("BAD_STEPS", f"{path}.expect.vtfmm_steps")
  if not isinstance(expect["kd01_cells"], int) or expect["kd01_cells"] < 0:
    raise ScenarioError("BAD_KD01", f"{path}.expect.kd01_cells")


def _volume(shape: Sequence[int]) -> int:
  out = 1
  for d in shape:
    out *= d
  return out


def check_scenario_pins(document: Mapping[str, Any]) -> dict[str, Any]:
  """Re-derive every case from the declared equation; any hand-edited pin fails.

  Returns a per-case report (digests, flags, steps, exact-equation worst error) so the caller
  can both assert cleanliness and print the evidence. This grades the SCENARIO against the
  oracle, never a DUT.
  """
  plans = validate_scenario(document)
  by_name = {case["name"]: case for case in document["cases"]}
  expected_blob = document.get("expected_blob")
  if not isinstance(expected_blob, dict) or set(expected_blob) != {p.name for p in plans}:
    raise ScenarioError("BAD_EXPECTED_BLOB", "expected_blob must carry exactly the eight cases")
  report: dict[str, Any] = {"schema": "cn_w5_pincheck/v1", "cases": {}}
  for plan in plans:
    case = by_name[plan.name]
    plan = plan_from_case({**case, "seeds": {b["binding"]: b["seed"] for b in case["input"]["blocks"]}})
    replay = replay_case(plan)
    entry = report["cases"][plan.name] = {
      "inputs": {b.binding: b.sha256 for b in replay.inputs},
      "output_sha256": replay.output_sha256,
      "vme_flags_delta": replay.vme_flags_delta,
      "rvv_flags_delta": replay.rvv_flags_delta,
      "vtfmm_steps": replay.vtfmm_steps,
      "kd01_cells": replay.kd01_cells,
      "equation_worst_rel_error": None,
    }
    for block_doc, block in zip(case["input"]["blocks"], replay.inputs):
      if block_doc["binding"] != block.binding or block_doc["sha256"] != block.sha256:
        raise ScenarioError("INPUT_PIN_MISMATCH", f"{plan.name}.{block.binding}")
    expect = case["expect"]
    if expect["output"]["binding"] != replay.output_binding:
      raise ScenarioError("OUTPUT_BINDING_MISMATCH", plan.name)
    if expect["output"]["sha256"] != replay.output_sha256:
      raise ScenarioError("OUTPUT_PIN_MISMATCH", plan.name)
    if expect["vme_flags_delta"] != dict(sorted(replay.vme_flags_breakdown.items())):
      raise ScenarioError("VME_FLAGS_PIN_MISMATCH", plan.name)
    if expect["rvv_flags_delta"] != dict(sorted(replay.rvv_flags_breakdown.items())):
      raise ScenarioError("RVV_FLAGS_PIN_MISMATCH", plan.name)
    if expect["vtfmm_steps"] != replay.vtfmm_steps:
      raise ScenarioError("STEPS_PIN_MISMATCH", plan.name)
    if expect["kd01_cells"] != replay.kd01_cells:
      raise ScenarioError("KD01_PIN_MISMATCH", plan.name)
    blob = expected_blob[plan.name]
    if not isinstance(blob, dict) or blob.get("schema") != EXPECTED_SCHEMA:
      raise ScenarioError("BAD_EXPECTED_ENTRY", plan.name)
    if blob.get("output_bf16_hex") != replay.output_bytes.hex():
      raise ScenarioError("EXPECTED_BYTES_MISMATCH", plan.name)
    if (
      blob.get("vme_flags_delta") != replay.vme_flags_delta
      or blob.get("rvv_flags_delta") != replay.rvv_flags_delta
    ):
      raise ScenarioError("EXPECTED_FLAGS_MISMATCH", plan.name)
    # Math-sanity layer: the drained bits must satisfy the DECLARED equation within the
    # proven rounding bound of the declared instruction chain.
    tensors = {b.binding: b.values for b in replay.inputs}
    worst = Fraction(0)
    for r in range(plan.problem.m):
      for c in range(plan.problem.n):
        exact = exact_cell_value(plan, tensors, r, c)
        got = bf16_bits_to_rational(replay.output_values[r * plan.problem.n + c])
        err = abs(got - exact)
        bound = equation_error_bound(plan, tensors, r, c, exact, got)
        worst = max(worst, err / bound)
    if worst > 1:
      raise ScenarioError("EQUATION_BOUND_EXCEEDED", f"{plan.name}: worst {worst} of bound")
    entry["equation_worst_of_bound"] = f"{worst} <= 1"
  return report


# ---------------------------------------------------------------------------
# cosim driver entry: one scenario file -> eight ready-to-run expected cases
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class BindingSpec:
  """One launch binding of a case: global name, IOVA window and permission."""

  name: str
  base_iova: int
  size_bytes: int
  permissions: str


@dataclass(frozen=True)
class CosimCase:
  """Everything the cosim driver needs for one case; every expectation oracle-verified.

  ``input_bytes`` is keyed by GLOBAL BINDING NAME (A/B/X/W/Q/K/P/V per family): the driver
  writes each blob at the matching ``BindingSpec.base_iova``. ``expected_output_bytes`` comes
  from the scenario's embedded expected blob and is sha256-checked against the case pin;
  flags are integer fflags deltas (bit layout NX|UF|OF|DZ|NV = 0b11111, VME ledger OF|NV only).
  """

  name: str
  family: str
  variant: str
  kernel: str
  mode_table: str
  launch_slot: str
  package_root: str
  package_dir: str
  bindings: tuple[BindingSpec, ...]
  input_bytes: dict[str, bytes]
  output_binding: str
  expected_output_bytes: bytes
  vme_flags_delta: int
  rvv_flags_delta: int
  vme_flags_breakdown: dict[str, int]
  rvv_flags_breakdown: dict[str, int]
  vtfmm_steps: int
  max_cycles: int


def load_cases(scenario_path: Path | str) -> tuple[CosimCase, ...]:
  """Load and fully verify a ``cn_w5_vme_kernel_smoke/v1`` scenario for the cosim driver.

  Every input/output/flag pin is re-derived from the declared equations first
  (``check_scenario_pins``): a tampered digest, byte or flag pin raises ``ScenarioError``
  before anything reaches the DUT. The oracle supplies EXPECTATIONS ONLY; grading a run
  against them is the cosim checker's job, never this module.
  """
  import yaml

  path = Path(scenario_path)
  document = yaml.safe_load(path.read_text(encoding="utf-8"))
  check_scenario_pins(document)
  blob_by_case = document["expected_blob"]
  package_root = document["package_root"]
  max_cycles = int(document["budget"]["max_cycles"])
  cases: list[CosimCase] = []
  for case in document["cases"]:
    bindings = tuple(
      BindingSpec(name, spec["base_iova"], spec["size_bytes"], spec["permissions"])
      for name, spec in case["bindings"].items()
    )
    inputs: dict[str, bytes] = {}
    for block in case["input"]["blocks"]:
      blob = bf16_bytes(generate_bf16_tensor(block["seed"], block["count"]))
      if hashlib.sha256(blob).hexdigest() != block["sha256"]:
        raise ScenarioError("INPUT_REGENERATION_MISMATCH", f"{case['name']}.{block['binding']}")
      inputs[block["binding"]] = blob
    blob = bytes.fromhex(blob_by_case[case["name"]]["output_bf16_hex"])
    expect = case["expect"]
    if len(blob) != expect["output"]["bytes"] or _sha256_hex(blob) != expect["output"]["sha256"]:
      raise ScenarioError("OUTPUT_BLOB_MISMATCH", case["name"])
    cases.append(
      CosimCase(
        name=case["name"],
        family=case["family"],
        variant=case["variant"],
        kernel=case["kernel"],
        mode_table=case["mode_table"],
        launch_slot=case["launch"]["slot"],
        package_root=package_root,
        package_dir=case["package_dir"],
        bindings=bindings,
        input_bytes=inputs,
        output_binding=expect["output"]["binding"],
        expected_output_bytes=blob,
        vme_flags_delta=expect["vme_flags_delta"]["of"] * FLAG_OF
        | expect["vme_flags_delta"]["nv"] * FLAG_NV,
        rvv_flags_delta=sum(
          expect["rvv_flags_delta"][name] * bit
          for name, bit in (
            ("nx", FLAG_NX),
            ("uf", FLAG_UF),
            ("of", FLAG_OF),
            ("dz", FLAG_DZ),
            ("nv", FLAG_NV),
          )
        ),
        vme_flags_breakdown=dict(expect["vme_flags_delta"]),
        rvv_flags_breakdown=dict(expect["rvv_flags_delta"]),
        vtfmm_steps=int(expect["vtfmm_steps"]),
        max_cycles=max_cycles,
      )
    )
  return tuple(cases)


def package_json_path(case: CosimCase) -> Path:
  """Repo-relative path of the sealed package this case launches:
  ``<package_root>/<package_dir>/<launch_slot>/package.json`` (the `cn package` layout)."""
  return Path(case.package_root) / case.package_dir / case.launch_slot / "package.json"


def write_scenario_files(scenario_path: Path, *, indent: int = 2) -> dict[str, Any]:
  """(Re)generate the canonical scenario YAML; returns the pin-check report."""
  import yaml

  document = build_scenario_document()
  report = check_scenario_pins(document)
  header = (
    "# C048 / W5-03 VME kernel smoke contract (eight cases: four families x full/_tail).\n"
    "# ORACLE-PRODUCED EXPECTATIONS, NOT RUN EVIDENCE: every input block, expected output byte\n"
    "# and flags delta below is re-derived from the declared tensor equation + blocking by the\n"
    "# independent C047 integer oracle (hardware/.../oracle/vme_kernel_scenarios.py, pure\n"
    "# integer/Fraction math; it never reads DUT RTL and never observes a simulator). A PASS\n"
    "# exists only as a run-level seal written by cn cosim against real Tiles; this file never\n"
    "# claims one. Grading runs against these pins is the cosim checker's job.\n"
    "# Regenerate byte-identically: python oracle_main.py w5 --write <this path>.\n"
  )
  scenario_path.parent.mkdir(parents=True, exist_ok=True)
  scenario_path.write_text(
    header + yaml.safe_dump(document, sort_keys=False, default_flow_style=False, width=100, indent=indent),
    encoding="utf-8",
  )
  return report


__all__ = [
  "CASE_TABLE",
  "DEFAULT_PACKAGE_ROOT",
  "EXPECTED_SCHEMA",
  "INPUT_GENERATOR",
  "NUMERIC_PROFILE",
  "SCENARIO_SCHEMA",
  "BindingSpec",
  "CasePlan",
  "CaseReplay",
  "CosimCase",
  "MatrixProblem",
  "OperandBlock",
  "ScenarioError",
  "bf16_bits_to_rational",
  "bf16_bytes",
  "build_case_document",
  "build_scenario_document",
  "check_scenario_pins",
  "equation_error_bound",
  "exact_cell_value",
  "generate_bf16_tensor",
  "load_cases",
  "matrix_problem",
  "package_json_path",
  "plan_from_case",
  "replay_case",
  "validate_scenario",
  "write_scenario_files",
]
