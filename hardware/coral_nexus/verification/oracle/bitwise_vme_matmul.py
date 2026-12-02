"""Pure-integer VME BF16 `vtfmm.alt.tvv` bitwise oracle (C047 / W7-02b).

Independently reconstructed strictly from the C020-sealed numeric contract:
  - `hardware/coral_nexus/protocol/w3_numeric_profile_v1.yaml` (rules MUL-01, JAM-01, ROD-01,
    OVF-MUL-01, OVF-ACC-01, SPC-01, MSK-01, TIL-01, TKG-01, CAN-01, SUB-01, FLG-01, FRM-01)
  - `hardware/coral_nexus/verification/numerics/numeric_contract.md`

Invariants:
  - Pure integer / `fractions.Fraction` math ONLY; ZERO `float`, `numpy`, or `scipy`.
  - NEVER reads DUT RTL source files to derive numeric results.
  - Normative verdict ALWAYS follows `w3_numeric_profile_v1.yaml` (accumulate ROD overflow ->
    max-normal `0x7F7FFFFF`/`0xFF7FFFFF`). Raw Spike/MPACT `±Inf` (`KD-01`) is emitted ONLY
    in the separate diagnostic field `kd01_raw_ref_bits` and NEVER relaxes DUT grading.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from fractions import Fraction

from bitwise_bf16_f32 import (
  BF16_BIAS,
  BF16_MAN_BITS,
  add_fp32_rod,
  check_u16,
  check_u32,
  decode_bf16,
  round_rational_to_fp32_rod,
  validate_profile_frm,
)
from bitwise_scalar import (
  FLAG_NV,
  FLAG_OF,
  FP32_CANONICAL_QNAN,
  FP32_NEG_INF,
  FP32_POS_INF,
  FRM_RNE,
  pack_flags_delta,
)

# Generator parameters from sealed w3_numeric_profile_v1.yaml:
#   FP16ALT = (8, 7), FP32 = (8, 23), VEC_LEN = 4, GUARD_BITS = 2, PROD_SIG_BITS = 26, TE = 16.
VME_TE = 16
VME_PROD_SIG_BITS = 26
VME_EXPOSED_FLAGS_MASK = FLAG_OF | FLAG_NV


class VmeOracleError(Exception):
  """Coded failure for illegal VME format/shape/rounding inputs."""

  def __init__(self, code: str, detail: str = "") -> None:
    super().__init__(f"{code}: {detail}" if detail else code)
    self.code = code
    self.detail = detail


@dataclass(frozen=True)
class VmeCellResult:
  """Bit-exact result of one `vtfmm.alt.tvv` output cell with KD-01 diagnostic."""

  bits: int
  fflags_delta: int  # FLG-01: only OF (0x04) and NV (0x10)
  flags_delta: int
  mul_tree_bits: int
  mul_flags_of_nv: int
  acc_flags_of_nv: int
  kd01_triggered: bool
  kd01_raw_ref_bits: int

  @property
  def of(self) -> int:
    return 1 if (self.fflags_delta & FLAG_OF) else 0

  @property
  def nv(self) -> int:
    return 1 if (self.fflags_delta & FLAG_NV) else 0


@dataclass(frozen=True)
class VmeTileResult:
  """Bit-exact result of a 16x16 FP32 tile updated by one `vtfmm.alt.tvv` step."""

  tile: tuple[tuple[int, ...], ...]
  fflags_delta: int
  flags_delta: int
  kd01_cells: tuple[dict[str, int], ...]


def _bf16_norm_prod(a_bits: int, b_bits: int) -> tuple[int, int, int] | None:
  """Return `(sign, norm_exp, norm_sig_16)` for a finite non-zero BF16xBF16 product, or None if 0.

  `norm_sig_16` is an exact 16-bit integer with bit 15 == 1 such that:
    exact_mag = norm_sig_16 * 2^(norm_exp - 15)
  Handles normal and subnormal BF16 inputs per SUB-01 (subnormal has biased exp 1, no implicit bit).
  """
  sa = (a_bits >> 15) & 1
  ea = (a_bits >> 7) & 0xFF
  ma = a_bits & 0x7F
  sb = (b_bits >> 15) & 1
  eb = (b_bits >> 7) & 0xFF
  mb = b_bits & 0x7F

  if (ea == 0 and ma == 0) or (eb == 0 and mb == 0):
    return None

  # Unbiased effective exponent of significand bit 7 (for normal: ea - 127; for subnormal: 1 - 127 = -126).
  eff_ea = (ea - BF16_BIAS) if ea != 0 else (1 - BF16_BIAS)
  eff_eb = (eb - BF16_BIAS) if eb != 0 else (1 - BF16_BIAS)
  siga = ((1 << BF16_MAN_BITS) | ma) if ea != 0 else ma
  sigb = ((1 << BF16_MAN_BITS) | mb) if eb != 0 else mb

  # Exact integer product: value = raw_prod * 2^(eff_ea + eff_eb - 14).
  raw_prod = siga * sigb
  bit_len = raw_prod.bit_length()  # in [1, 16]
  shift_left = 16 - bit_len
  norm_sig_16 = raw_prod << shift_left  # bit 15 == 1
  # norm_sig_16 * 2^(eff_ea + eff_eb - 14 - shift_left)
  #   = norm_sig_16 * 2^((eff_ea + eff_eb + 1 - shift_left) - 15)
  norm_exp = eff_ea + eff_eb + 1 - shift_left
  return (sa ^ sb, norm_exp, norm_sig_16)


def _mul_tree_bf16(
  pairs_bf16_bits: Sequence[tuple[int, int]],
  *,
  tk: int,
  lane_mask: Sequence[bool] | None,
  jam: bool = True,
) -> tuple[int, int]:
  """Execute the BF16 26-bit aligned multiply tree + single widening ROD rounding.

  Returns `(tree_fp32_bits, mul_flags_of_nv)`.
  `jam=True` enforces JAM-01 (OR lost alignment bits into LSB of the 26-bit grid).
  """
  if tk not in (1, 2):
    raise VmeOracleError("ILLEGAL_TK", f"BF16 tk must be 1 or 2, got {tk}")
  if len(pairs_bf16_bits) < tk:
    raise VmeOracleError("PAIR_COUNT", f"need at least tk={tk} pairs, got {len(pairs_bf16_bits)}")

  # Step 1 (MSK-01 & TKG-01): mask BEFORE classification; inactive lanes become 0 x 0 and drop out.
  live_pairs: list[tuple[int, int]] = []
  for idx in range(tk):
    active = True if lane_mask is None else bool(lane_mask[idx])
    if active:
      a_raw, b_raw = pairs_bf16_bits[idx]
      live_pairs.append((check_u16(a_raw, f"a[{idx}]"), check_u16(b_raw, f"b[{idx}]")))

  if not live_pairs:
    # All lanes masked off -> exact +0, zero flags (MSK-01).
    return (0, 0)

  # Step 2 (SPC-01): classify live lanes only.
  has_snan = False
  has_qnan = False
  has_zero_inf = False
  pos_inf = False
  neg_inf = False
  finite_prods: list[tuple[int, int, int]] = []

  for a_bits, b_bits in live_pairs:
    ka, sa, _ = decode_bf16(a_bits)
    kb, sb, _ = decode_bf16(b_bits)
    psign = sa ^ sb
    if ka == "snan" or kb == "snan":
      has_snan = True
    elif ka == "qnan" or kb == "qnan":
      has_qnan = True
    elif (ka == "zero" and kb == "inf") or (ka == "inf" and kb == "zero"):
      has_zero_inf = True
    elif ka == "inf" or kb == "inf":
      if psign:
        neg_inf = True
      else:
        pos_inf = True
    else:
      prod = _bf16_norm_prod(a_bits, b_bits)
      if prod is not None:
        finite_prods.append(prod)

  if has_snan or has_zero_inf:
    return (FP32_CANONICAL_QNAN, FLAG_NV)
  if has_qnan:
    return (FP32_CANONICAL_QNAN, 0)
  if pos_inf and neg_inf:
    return (FP32_CANONICAL_QNAN, FLAG_NV)
  if pos_inf:
    return (FP32_POS_INF, 0)
  if neg_inf:
    return (FP32_NEG_INF, 0)

  if not finite_prods:
    # CAN-01: all-zero products force +0 in multiplier tree.
    return (0, 0)

  # Step 3 (MUL-01 & JAM-01): align all finite non-zero products onto the 26-bit grid at Em.
  max_exp = max(p[1] for p in finite_prods)
  # Place a product with exp == max_exp so its MSB sits at bit (PROD_SIG_BITS - 1) = bit 25:
  #   aligned_unshifted = norm_sig_16 << (PROD_SIG_BITS - 16) = norm_sig_16 << 10.
  # Grid quantum is 2^(max_exp - (PROD_SIG_BITS - 1)) = 2^(max_exp - 25).
  aligned_sum = 0
  for psign, pexp, psig16 in finite_prods:
    gap = max_exp - pexp  # >= 0
    full_val = psig16 << (VME_PROD_SIG_BITS - 16)
    if gap == 0:
      aligned = full_val
    elif gap >= VME_PROD_SIG_BITS:
      aligned = 1 if (jam and full_val != 0) else 0
    else:
      shifted = full_val >> gap
      lost = full_val & ((1 << gap) - 1)
      if jam and lost != 0:
        shifted |= 1
      aligned = shifted
    aligned_sum += -aligned if psign else aligned

  if aligned_sum == 0:
    # CAN-01: exact cancellation in the multiplier tree yields +0.
    return (0, 0)

  grid_exp = max_exp - (VME_PROD_SIG_BITS - 1)
  exact_tree_val = (
    Fraction(aligned_sum) * (Fraction(2, 1) ** grid_exp)
    if grid_exp >= 0
    else Fraction(aligned_sum, 1 << (-grid_exp))
  )

  # Step 4 (ROD-01 & OVF-MUL-01): widening multiply forces ROD with overflow -> ±Inf + OF.
  mul_res = round_rational_to_fp32_rod(exact_tree_val, 0, overflow_to_max_norm=False)
  return (mul_res.bits, mul_res.fflags_delta & VME_EXPOSED_FLAGS_MASK)


def vtfmm_cell(
  old_fp32_bits: int,
  pairs_bf16_bits: Sequence[tuple[int, int]],
  *,
  tk: int = 2,
  lane_mask: Sequence[bool] | None = None,
  fsrc_fmt: str = "FP16ALT",
  frm: int = FRM_RNE,
) -> VmeCellResult:
  """Compute one bit-exact `vtfmm.alt.tvv` cell under the sealed `w3_bf16_fp32_rod_v1` profile."""
  if fsrc_fmt != "FP16ALT":
    raise VmeOracleError(
      "ILLEGAL_FSRC_FMT",
      f"vtfmm requires fsrc_fmt='FP16ALT' (BF16); fullFP32/other '{fsrc_fmt}' triggers mode_fault",
    )
  validate_profile_frm(frm)
  check_u32(old_fp32_bits, "old_fp32_bits")

  tree_bits, mul_flags = _mul_tree_bf16(pairs_bf16_bits, tk=tk, lane_mask=lane_mask, jam=True)
  acc_res = add_fp32_rod(old_fp32_bits, tree_bits)
  acc_flags = acc_res.fflags_delta & VME_EXPOSED_FLAGS_MASK
  combined = (mul_flags | acc_flags) & VME_EXPOSED_FLAGS_MASK

  return VmeCellResult(
    bits=acc_res.bits,
    fflags_delta=combined,
    flags_delta=pack_flags_delta(combined),
    mul_tree_bits=tree_bits,
    mul_flags_of_nv=mul_flags,
    acc_flags_of_nv=acc_flags,
    kd01_triggered=acc_res.kd01_triggered,
    kd01_raw_ref_bits=acc_res.kd01_raw_ref_bits,
  )


def vtfmm_tile(
  acc_tile: Sequence[Sequence[int]],
  a_rows: Sequence[Sequence[int]],
  b_cols: Sequence[Sequence[int]],
  *,
  tm: int = VME_TE,
  tn: int = VME_TE,
  tk: int = 2,
  fsrc_fmt: str = "FP16ALT",
  frm: int = FRM_RNE,
  lane_mask_grid: Sequence[Sequence[Sequence[bool]]] | None = None,
) -> VmeTileResult:
  """Execute one `vtfmm.alt.tvv` step over a 16x16 FP32 tile with tail Tm/Tn (TIL-01).

  Cells outside `r < tm and c < tn` keep their preloaded accumulator undisturbed and raise no flags.
  `a_rows[r]` carries `tk` BF16 elements for row `r`; `b_cols[c]` carries `tk` BF16 elements for col `c`.
  """
  if not (0 <= tm <= VME_TE) or not (0 <= tn <= VME_TE):
    raise VmeOracleError("TILE_BOUNDS", f"tm={tm}, tn={tn} must be in 0..{VME_TE}")
  if len(acc_tile) != VME_TE or any(len(row) != VME_TE for row in acc_tile):
    raise VmeOracleError("TILE_SHAPE", f"acc_tile must be {VME_TE}x{VME_TE}")
  if fsrc_fmt != "FP16ALT":
    raise VmeOracleError("ILLEGAL_FSRC_FMT", f"vtfmm requires FP16ALT, got {fsrc_fmt}")
  validate_profile_frm(frm)
  if tk not in (1, 2):
    raise VmeOracleError("ILLEGAL_TK", f"BF16 tk must be 1 or 2, got {tk}")

  out_rows: list[tuple[int, ...]] = []
  agg_flags = 0
  kd01_cells: list[dict[str, int]] = []

  for r in range(VME_TE):
    row_out: list[int] = []
    for c in range(VME_TE):
      old_val = check_u32(acc_tile[r][c], f"acc[{r}][{c}]")
      if r >= tm or c >= tn:
        row_out.append(old_val)
        continue
      pairs = tuple((a_rows[r][k], b_cols[c][k]) for k in range(tk))
      lmask = None if lane_mask_grid is None else lane_mask_grid[r][c]
      res = vtfmm_cell(old_val, pairs, tk=tk, lane_mask=lmask, fsrc_fmt=fsrc_fmt, frm=frm)
      row_out.append(res.bits)
      agg_flags |= res.fflags_delta
      if res.kd01_triggered:
        kd01_cells.append(
          {
            "row": r,
            "col": c,
            "normative_bits": res.bits,
            "kd01_raw_ref_bits": res.kd01_raw_ref_bits,
          }
        )
    out_rows.append(tuple(row_out))

  agg_flags &= VME_EXPOSED_FLAGS_MASK
  return VmeTileResult(
    tile=tuple(out_rows),
    fflags_delta=agg_flags,
    flags_delta=pack_flags_delta(agg_flags),
    kd01_cells=tuple(kd01_cells),
  )


__all__ = [
  "VME_EXPOSED_FLAGS_MASK",
  "VME_PROD_SIG_BITS",
  "VME_TE",
  "VmeCellResult",
  "VmeOracleError",
  "VmeTileResult",
  "vtfmm_cell",
  "vtfmm_tile",
]
