"""Pure-integer BF16 / FP32 bitwise arithmetic and ROD/IEEE rounding oracle (C047 / W7-02b).

Reconstructed strictly from the C020-sealed numeric contract:
  - `hardware/coral_nexus/protocol/w3_numeric_profile_v1.yaml`
  - `hardware/coral_nexus/verification/numerics/numeric_contract.md`

Invariants:
  - Pure Python integer bit operations and `fractions.Fraction` ONLY.
  - NEVER uses `float`, `struct` float formats, `numpy`, or `scipy`.
  - NEVER imports or reads DUT RTL Verilog files to derive numeric results.
  - Accumulate-stage ROD overflow saturates to max-normal (`OVF-ACC-01`, normative).
    Raw Spike / MPACT `±Inf` behavior (`KD-01`) is exposed strictly as a separate
    diagnostic field and NEVER alters normative results or relaxes comparison.
"""

from __future__ import annotations

from dataclasses import dataclass
from fractions import Fraction

from bitwise_scalar import (
  FFLAGS_MASK,
  FLAG_DZ,
  FLAG_NV,
  FLAG_NX,
  FLAG_OF,
  FLAG_UF,
  FP32_BIAS,
  FP32_CANONICAL_QNAN,
  FP32_EMAX_BIASED,
  FP32_MAN_BITS,
  FP32_NEG_INF,
  FP32_POS_INF,
  FRM_RDN,
  FRM_RMM,
  FRM_RNE,
  FRM_RTZ,
  FRM_RUP,
  LEGAL_SCALAR_FRM,
  MASK32,
  Fp32Result,
  decode_fp32,
  pack_flags_delta,
  round_rational_to_fp32,
)

MASK16 = 0xFFFF
BF16_SIGN_SHIFT = 15
BF16_EXP_BITS = 8
BF16_MAN_BITS = 7
BF16_BIAS = 127
BF16_EMAX_BIASED = 254
BF16_CANONICAL_QNAN = 0x7FC0
BF16_POS_INF = 0x7F80
BF16_NEG_INF = 0xFF80
BF16_POS_MAX_NORM = 0x7F7F
BF16_NEG_MAX_NORM = 0xFF7F

FP32_POS_MAX_NORM = 0x7F7FFFFF
FP32_NEG_MAX_NORM = 0xFF7FFFFF

FRM_ROD_RESERVED = 5
FRM_UNASSIGNED = 6
FRM_DYN_RESERVED = 7


class BitwiseBf16Error(Exception):
  """Coded failure for illegal rounding mode, bit-width violation, or contract misuse."""

  def __init__(self, code: str, detail: str = "") -> None:
    super().__init__(f"{code}: {detail}" if detail else code)
    self.code = code
    self.detail = detail


@dataclass(frozen=True)
class Bf16Result:
  bits: int
  fflags_delta: int
  flags_delta: int


@dataclass(frozen=True)
class RodAddResult:
  """FP32 ROD addition result separating normative bits from KD-01 raw-reference diagnostic."""

  bits: int
  fflags_delta: int
  flags_delta: int
  kd01_triggered: bool
  kd01_raw_ref_bits: int


def check_u16(value: int, name: str = "u16") -> int:
  if isinstance(value, bool) or not isinstance(value, int) or not (0 <= value <= MASK16):
    raise BitwiseBf16Error("U16_RANGE", f"{name}={value!r}")
  return value


def check_u32(value: int, name: str = "u32") -> int:
  if isinstance(value, bool) or not isinstance(value, int) or not (0 <= value <= MASK32):
    raise BitwiseBf16Error("U32_RANGE", f"{name}={value!r}")
  return value


def validate_profile_frm(frm: int) -> int:
  """Enforce FRM-01: admit {RNE, RTZ, RDN, RUP, RMM} only; reject 5 (ROD), 6, 7 (DYN)."""
  if isinstance(frm, bool) or not isinstance(frm, int):
    raise BitwiseBf16Error("ILLEGAL_FRM", f"frm={frm!r}")
  if frm == FRM_ROD_RESERVED:
    raise BitwiseBf16Error("FRM_ROD", "frm=5 (ROD) is rejected by profile FRM-01")
  if frm == FRM_UNASSIGNED:
    raise BitwiseBf16Error("FRM_UNASSIGNED", "frm=6 is unassigned and rejected by FRM-01")
  if frm == FRM_DYN_RESERVED:
    raise BitwiseBf16Error("FRM_DYN", "frm=7 (DYN) is rejected by profile FRM-01")
  if frm not in LEGAL_SCALAR_FRM:
    raise BitwiseBf16Error("ILLEGAL_FRM", f"frm={frm}")
  return frm


def decode_bf16(bits: int) -> tuple[str, int, Fraction | None]:
  """Decode BF16 bits into `(kind, sign, exact_rational)` without `float`."""
  check_u16(bits, "bf16")
  sign = (bits >> BF16_SIGN_SHIFT) & 1
  exp = (bits >> BF16_MAN_BITS) & 0xFF
  man = bits & 0x7F
  if exp == 0xFF:
    if man == 0:
      return ("inf", sign, None)
    is_quiet = (man >> (BF16_MAN_BITS - 1)) & 1
    return ("qnan" if is_quiet else "snan", sign, None)
  if exp == 0:
    if man == 0:
      return ("zero", sign, Fraction(0))
    mag = Fraction(man, 1 << BF16_MAN_BITS) * (Fraction(1, 2) ** 126)
    return ("subnormal", sign, -mag if sign else mag)
  mag = (1 + Fraction(man, 1 << BF16_MAN_BITS)) * (
    Fraction(2, 1) ** (exp - BF16_BIAS)
    if exp >= BF16_BIAS
    else Fraction(1, 2) ** (BF16_BIAS - exp)
  )
  return ("normal", sign, -mag if sign else mag)


def bf16_to_fp32_bits(bf16_bits: int) -> tuple[int, int]:
  """Exact BF16 -> FP32 widening (sNaN quietens with NV; all finite/Inf values exact)."""
  check_u16(bf16_bits, "bf16")
  kind, _, _ = decode_bf16(bf16_bits)
  if kind == "snan":
    return (FP32_CANONICAL_QNAN, FLAG_NV)
  if kind == "qnan":
    return (FP32_CANONICAL_QNAN, 0)
  return ((bf16_bits << 16) & MASK32, 0)


def _floor_log2_pos(mag: Fraction) -> int:
  est = mag.numerator.bit_length() - mag.denominator.bit_length()
  while (Fraction(2, 1) ** est if est >= 0 else Fraction(1, 2) ** (-est)) > mag:
    est -= 1
  while (Fraction(2, 1) ** (est + 1) if est + 1 >= 0 else Fraction(1, 2) ** (-(est + 1))) <= mag:
    est += 1
  return est


def _ieee_round_increment(rm: int, lsb: int, guard: int, sticky: int, sign: int) -> int:
  if not (guard | sticky):
    return 0
  if rm == FRM_RNE:
    return 1 if (guard == 1 and (sticky == 1 or lsb == 1)) else 0
  if rm == FRM_RTZ:
    return 0
  if rm == FRM_RDN:
    return 1 if sign == 1 else 0
  if rm == FRM_RUP:
    return 1 if sign == 0 else 0
  if rm == FRM_RMM:
    return 1 if guard == 1 else 0
  raise BitwiseBf16Error("ILLEGAL_FRM", f"rm={rm}")


def _bf16_overflow_bits(rm: int, sign: int) -> int:
  max_norm = BF16_NEG_MAX_NORM if sign else BF16_POS_MAX_NORM
  inf = BF16_NEG_INF if sign else BF16_POS_INF
  if rm in (FRM_RNE, FRM_RMM):
    return inf
  if rm == FRM_RTZ:
    return max_norm
  if rm == FRM_RDN:
    return inf if sign == 1 else max_norm
  if rm == FRM_RUP:
    return max_norm if sign == 1 else inf
  raise BitwiseBf16Error("ILLEGAL_FRM", f"rm={rm}")


def narrow_fp32_to_bf16(fp32_bits: int, *, frm: int = FRM_RNE) -> Bf16Result:
  """Exact IEEE-754 FP32 -> BF16 narrowing (`vfncvtbf16.f.f.w`, NAR-01 / FRM-01).

  Naturally produces full IEEE flags `{NV, OF, UF, NX}` (tininess after rounding),
  NOT restricted to VME's OF/NV-only subset. Canonical qNaN is `0x7FC0`.
  """
  check_u32(fp32_bits, "fp32")
  rm = validate_profile_frm(frm)
  kind, sign, val = decode_fp32(fp32_bits)
  if kind == "snan":
    return Bf16Result(BF16_CANONICAL_QNAN, FLAG_NV, pack_flags_delta(FLAG_NV))
  if kind == "qnan":
    return Bf16Result(BF16_CANONICAL_QNAN, 0, 0)
  if kind == "inf":
    bits = BF16_NEG_INF if sign else BF16_POS_INF
    return Bf16Result(bits, 0, 0)
  if kind == "zero":
    return Bf16Result((sign << BF16_SIGN_SHIFT), 0, 0)

  assert val is not None
  mag = -val if sign else val
  unbiased_exp = _floor_log2_pos(mag)
  biased_exp = unbiased_exp + BF16_BIAS

  # Tininess AFTER rounding (RISC-V IEEE 754-2008 / Spike softfloat_tininess_afterRounding).
  norm_scale_exp = unbiased_exp - BF16_MAN_BITS
  norm_scale = (
    Fraction(2, 1) ** norm_scale_exp if norm_scale_exp >= 0 else Fraction(1, 2) ** (-norm_scale_exp)
  )
  norm_units = mag / norm_scale
  norm_floor = norm_units.numerator // norm_units.denominator
  norm_rem = norm_units - norm_floor
  norm_guard = 1 if norm_rem >= Fraction(1, 2) else 0
  norm_sticky = 1 if (norm_rem - Fraction(norm_guard, 2)) != 0 else 0
  norm_inc = _ieee_round_increment(rm, norm_floor & 1, norm_guard, norm_sticky, sign)
  norm_sig = norm_floor + norm_inc
  norm_unbiased = unbiased_exp + (1 if norm_sig >= (1 << (BF16_MAN_BITS + 1)) else 0)
  tiny_after_rounding = norm_unbiased < (1 - BF16_BIAS)

  if biased_exp < 1:
    # BF16 subnormal quantum is 2^-133 (= 2^(1 - 127 - 7)).
    sub_scale = Fraction(1, 2) ** 133
    units = mag / sub_scale
    q = units.numerator // units.denominator
    rem = units - q
    guard = 1 if rem >= Fraction(1, 2) else 0
    sticky = 1 if (rem - Fraction(guard, 2)) != 0 else 0
    inc = _ieee_round_increment(rm, q & 1, guard, sticky, sign)
    sig = q + inc
    inexact = 1 if rem != 0 else 0
    uf = 1 if (inexact and tiny_after_rounding) else 0
    if sig >= (1 << BF16_MAN_BITS):
      exp_out = 1
      man_out = sig & 0x7F
    else:
      exp_out = 0
      man_out = sig
    flags = (FLAG_UF if uf else 0) | (FLAG_NX if inexact else 0)
    bits = (sign << BF16_SIGN_SHIFT) | (exp_out << BF16_MAN_BITS) | man_out
    return Bf16Result(bits, flags, pack_flags_delta(flags))

  inexact = 1 if norm_rem != 0 else 0
  exp_out = biased_exp
  sig = norm_sig
  if sig >= (1 << (BF16_MAN_BITS + 1)):
    sig >>= 1
    exp_out += 1
  if exp_out > BF16_EMAX_BIASED:
    flags = FLAG_OF | FLAG_NX
    bits = _bf16_overflow_bits(rm, sign)
    return Bf16Result(bits, flags, pack_flags_delta(flags))

  man_out = sig & 0x7F
  flags = FLAG_NX if inexact else 0
  bits = (sign << BF16_SIGN_SHIFT) | (exp_out << BF16_MAN_BITS) | man_out
  return Bf16Result(bits, flags, pack_flags_delta(flags))


def vfwmaccbf16_elem(
  acc_fp32_bits: int, a_bf16_bits: int, b_bf16_bits: int, *, frm: int = FRM_RNE
) -> Fp32Result:
  """Exact IEEE-754 fused widening BF16xBF16 + FP32 (`vfwmaccbf16`) with full IEEE flags."""
  check_u32(acc_fp32_bits, "acc_fp32")
  check_u16(a_bf16_bits, "a_bf16")
  check_u16(b_bf16_bits, "b_bf16")
  rm = validate_profile_frm(frm)

  ka, sa, va = decode_bf16(a_bf16_bits)
  kb, sb, vb = decode_bf16(b_bf16_bits)
  kc, sc, vc = decode_fp32(acc_fp32_bits)

  any_snan = "snan" in (ka, kb, kc)
  any_nan = any_snan or ("qnan" in (ka, kb, kc))
  prod_sign = sa ^ sb
  zero_times_inf = (ka == "zero" and kb == "inf") or (ka == "inf" and kb == "zero")

  if any_nan:
    # RISC-V / IEEE 754: 0*Inf + qNaN also raises NV (f32_mulAdd).
    nv = FLAG_NV if (any_snan or zero_times_inf) else 0
    return Fp32Result(FP32_CANONICAL_QNAN, nv, pack_flags_delta(nv))

  if zero_times_inf:
    return Fp32Result(FP32_CANONICAL_QNAN, FLAG_NV, pack_flags_delta(FLAG_NV))

  if ka == "inf" or kb == "inf":
    if kc == "inf" and sc != prod_sign:
      return Fp32Result(FP32_CANONICAL_QNAN, FLAG_NV, pack_flags_delta(FLAG_NV))
    bits = FP32_NEG_INF if prod_sign else FP32_POS_INF
    return Fp32Result(bits, 0, 0)

  if kc == "inf":
    bits = FP32_NEG_INF if sc else FP32_POS_INF
    return Fp32Result(bits, 0, 0)

  assert va is not None and vb is not None and vc is not None
  prod = va * vb
  total = prod + vc
  if total == 0:
    if prod == 0 and vc == 0:
      sign_zero = prod_sign & sc if rm != FRM_RDN else (prod_sign | sc)
    else:
      sign_zero = 1 if rm == FRM_RDN else 0
    return Fp32Result(sign_zero << 31, 0, 0)
  return round_rational_to_fp32(total, 0, rm)


def round_rational_to_fp32_rod(
  value: Fraction,
  sign_if_zero: int,
  *,
  overflow_to_max_norm: bool,
) -> Fp32Result:
  """Round an exact rational value to binary32 using round-to-odd (ROD, rule ROD-01).

  Contract rules:
    - ROD increments mantissa iff LSB (guard) == 0 and (round | sticky) == 1.
    - `overflow_to_max_norm=False` -> `±Inf` + OF (multiplier widening, OVF-MUL-01; raw Spike).
    - `overflow_to_max_norm=True`  -> `max-normal` (`0x7F7FFFFF`/`0xFF7FFFFF`) + OF (OVF-ACC-01).
  """
  if value == 0:
    return Fp32Result((sign_if_zero & 1) << 31, 0, 0)

  sign = 1 if value < 0 else 0
  mag = -value if sign else value
  unbiased_exp = _floor_log2_pos(mag)
  biased_exp = unbiased_exp + FP32_BIAS

  if biased_exp < 1:
    # Fixed subnormal grid 2^-149 (SUB-01).
    sub_scale = Fraction(1, 2) ** 149
    units = mag / sub_scale
    q = units.numerator // units.denominator
    rem = units - q
    inexact = 1 if rem != 0 else 0
    inc = 1 if (inexact and ((q & 1) == 0)) else 0
    sig = q + inc
    # Check tininess after rounding: subnormal rounding under ROD can only reach 2^-126 if q==2^23-1,
    # which is odd so inc=0; thus any inexact subnormal stays subnormal and raises UF+NX.
    uf = 1 if inexact else 0
    if sig >= (1 << FP32_MAN_BITS):
      exp_out = 1
      man_out = sig & 0x7FFFFF
    else:
      exp_out = 0
      man_out = sig
    flags = (FLAG_UF if uf else 0) | (FLAG_NX if inexact else 0)
    bits = (sign << 31) | (exp_out << 23) | man_out
    return Fp32Result(bits, flags, pack_flags_delta(flags))

  scale_exp = unbiased_exp - FP32_MAN_BITS
  scale = Fraction(2, 1) ** scale_exp if scale_exp >= 0 else Fraction(1, 2) ** (-scale_exp)
  units = mag / scale
  q = units.numerator // units.denominator
  rem = units - q
  inexact = 1 if rem != 0 else 0
  inc = 1 if (inexact and ((q & 1) == 0)) else 0
  sig = q + inc
  exp_out = biased_exp
  if sig >= (1 << (FP32_MAN_BITS + 1)):
    sig >>= 1
    exp_out += 1

  if exp_out > FP32_EMAX_BIASED:
    flags = FLAG_OF | FLAG_NX
    if overflow_to_max_norm:
      bits = FP32_NEG_MAX_NORM if sign else FP32_POS_MAX_NORM
    else:
      bits = FP32_NEG_INF if sign else FP32_POS_INF
    return Fp32Result(bits, flags, pack_flags_delta(flags))

  man_out = sig & 0x7FFFFF
  flags = FLAG_NX if inexact else 0
  bits = (sign << 31) | (exp_out << 23) | man_out
  return Fp32Result(bits, flags, pack_flags_delta(flags))


def add_fp32_rod(acc_bits: int, prod_bits: int) -> RodAddResult:
  """VME accumulate-stage FP32 addition under ROD (rules ACC-01, OVF-ACC-01, CAN-01, SPC-01).

  Returns normative Coral Nexus result (`overflow_to_max_norm=True`) plus the independent
  KD-01 raw-reference diagnostic (`overflow_to_max_norm=False`, matching raw Spike `f32_add_odd`).
  """
  check_u32(acc_bits, "acc_fp32")
  check_u32(prod_bits, "prod_fp32")

  ka, sa, va = decode_fp32(acc_bits)
  kb, sb, vb = decode_fp32(prod_bits)

  if ka in ("snan", "qnan") or kb in ("snan", "qnan"):
    nv = FLAG_NV if ("snan" in (ka, kb)) else 0
    return RodAddResult(
      bits=FP32_CANONICAL_QNAN,
      fflags_delta=nv,
      flags_delta=pack_flags_delta(nv),
      kd01_triggered=False,
      kd01_raw_ref_bits=FP32_CANONICAL_QNAN,
    )

  if ka == "inf" and kb == "inf":
    if sa != sb:
      return RodAddResult(
        bits=FP32_CANONICAL_QNAN,
        fflags_delta=FLAG_NV,
        flags_delta=pack_flags_delta(FLAG_NV),
        kd01_triggered=False,
        kd01_raw_ref_bits=FP32_CANONICAL_QNAN,
      )
    inf_bits = FP32_NEG_INF if sa else FP32_POS_INF
    return RodAddResult(inf_bits, 0, 0, False, inf_bits)

  if ka == "inf":
    inf_bits = FP32_NEG_INF if sa else FP32_POS_INF
    return RodAddResult(inf_bits, 0, 0, False, inf_bits)
  if kb == "inf":
    inf_bits = FP32_NEG_INF if sb else FP32_POS_INF
    return RodAddResult(inf_bits, 0, 0, False, inf_bits)

  assert va is not None and vb is not None
  if ka == "zero" and kb == "zero":
    # CAN-01: same-sign zero sum keeps sign; opposite-sign zero under ROD is +0.
    zsign = sa if sa == sb else 0
    zbits = (zsign & 1) << 31
    return RodAddResult(zbits, 0, 0, False, zbits)

  total = va + vb
  if total == 0:
    # CAN-01: effective subtraction to exact zero under ROD is +0.
    return RodAddResult(0, 0, 0, False, 0)

  normative = round_rational_to_fp32_rod(total, 0, overflow_to_max_norm=True)
  raw_ref = round_rational_to_fp32_rod(total, 0, overflow_to_max_norm=False)
  kd01 = normative.bits != raw_ref.bits
  return RodAddResult(
    bits=normative.bits,
    fflags_delta=normative.fflags_delta & FFLAGS_MASK,
    flags_delta=normative.flags_delta,
    kd01_triggered=kd01,
    kd01_raw_ref_bits=raw_ref.bits,
  )


__all__ = [
  "BF16_BIAS",
  "BF16_CANONICAL_QNAN",
  "BF16_EMAX_BIASED",
  "BF16_EXP_BITS",
  "BF16_MAN_BITS",
  "BF16_NEG_INF",
  "BF16_NEG_MAX_NORM",
  "BF16_POS_INF",
  "BF16_POS_MAX_NORM",
  "BF16_SIGN_SHIFT",
  "FLAG_DZ",
  "FLAG_NV",
  "FLAG_NX",
  "FLAG_OF",
  "FLAG_UF",
  "FP32_NEG_MAX_NORM",
  "FP32_POS_MAX_NORM",
  "FRM_DYN_RESERVED",
  "FRM_ROD_RESERVED",
  "FRM_UNASSIGNED",
  "MASK16",
  "Bf16Result",
  "BitwiseBf16Error",
  "RodAddResult",
  "add_fp32_rod",
  "bf16_to_fp32_bits",
  "check_u16",
  "check_u32",
  "decode_bf16",
  "narrow_fp32_to_bf16",
  "round_rational_to_fp32_rod",
  "validate_profile_frm",
  "vfwmaccbf16_elem",
]
