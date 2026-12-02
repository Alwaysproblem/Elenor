"""Pure-integer RVV FP32 & BF16 narrowing/widening vector bitwise oracle (C047 / W7-02b).

Covers:
  - RVV FP32 vector instructions (`vfadd.vv`, `vfsub.vv`, `vfmul.vv`, `vfdiv.vv`, `vfmacc.vv`,
    `vfmin.vv`, `vfmax.vv`) with full IEEE-754 flags `{NV, DZ, OF, UF, NX}`.
  - RVV BF16 narrowing (`vfncvtbf16.f.f.w`, rule NAR-01) with full IEEE flags `{NV, OF, UF, NX}`
    (NOT restricted to VME's OF/NV-only subset).
  - RVV BF16 widening FMA (`vfwmaccbf16.vv`) with full IEEE flags.
  - Enforces FRM-01: rejects `frm in {5, 6, 7}`.

Pure Python integer / `fractions.Fraction` math ONLY; zero `float`, `numpy`, or `scipy`.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from bitwise_bf16_f32 import (
  check_u16,
  check_u32,
  narrow_fp32_to_bf16,
  validate_profile_frm,
  vfwmaccbf16_elem,
)
from bitwise_scalar import (
  FFLAGS_MASK,
  FLAG_DZ,
  FLAG_NV,
  FP32_CANONICAL_QNAN,
  FP32_NEG_INF,
  FP32_POS_INF,
  FRM_RNE,
  Fp32Result,
  decode_fp32,
  fadd_s,
  fmadd_s,
  fmul_s,
  fsub_s,
  pack_flags_delta,
  round_rational_to_fp32,
)


@dataclass(frozen=True)
class VectorOpResult:
  lanes: tuple[int, ...]
  fflags_delta: int
  flags_delta: int
  lane_fflags: tuple[int, ...]


def _check_len(name_a: str, a: Sequence[int], name_b: str, b: Sequence[int]) -> None:
  if len(a) != len(b):
    raise ValueError(f"vector length mismatch: len({name_a})={len(a)} != len({name_b})={len(b)}")


def fdiv_s(a_bits: int, b_bits: int, *, frm: int = FRM_RNE) -> Fp32Result:
  """Exact IEEE-754 binary32 division (`vfdiv` element) using `Fraction`."""
  check_u32(a_bits, "a")
  check_u32(b_bits, "b")
  rm = validate_profile_frm(frm)
  ka, sa, va = decode_fp32(a_bits)
  kb, sb, vb = decode_fp32(b_bits)
  qsign = sa ^ sb

  if ka in ("snan", "qnan") or kb in ("snan", "qnan"):
    nv = FLAG_NV if ("snan" in (ka, kb)) else 0
    return Fp32Result(FP32_CANONICAL_QNAN, nv, pack_flags_delta(nv))
  if (ka == "inf" and kb == "inf") or (ka == "zero" and kb == "zero"):
    return Fp32Result(FP32_CANONICAL_QNAN, FLAG_NV, pack_flags_delta(FLAG_NV))
  if ka == "inf":
    return Fp32Result(FP32_NEG_INF if qsign else FP32_POS_INF, 0, 0)
  if kb == "inf" or ka == "zero":
    return Fp32Result((qsign << 31), 0, 0)
  if kb == "zero":
    bits = FP32_NEG_INF if qsign else FP32_POS_INF
    return Fp32Result(bits, FLAG_DZ, pack_flags_delta(FLAG_DZ))

  assert va is not None and vb is not None
  return round_rational_to_fp32(va / vb, qsign, rm)


def fminmax_s(a_bits: int, b_bits: int, *, is_max: bool) -> Fp32Result:
  """IEEE-754-2008 / RISC-V `vfmin` / `vfmax` element (sNaN raises NV; minNum/maxNum)."""
  check_u32(a_bits, "a")
  check_u32(b_bits, "b")
  ka, sa, va = decode_fp32(a_bits)
  kb, sb, vb = decode_fp32(b_bits)
  a_nan = ka in ("snan", "qnan")
  b_nan = kb in ("snan", "qnan")
  nv = FLAG_NV if ("snan" in (ka, kb)) else 0
  if a_nan and b_nan:
    return Fp32Result(FP32_CANONICAL_QNAN, nv, pack_flags_delta(nv))
  if a_nan:
    return Fp32Result(b_bits, nv, pack_flags_delta(nv))
  if b_nan:
    return Fp32Result(a_bits, nv, pack_flags_delta(nv))
  if ka == "zero" and kb == "zero":
    if is_max:
      bits = a_bits if sa == 0 else b_bits
    else:
      bits = a_bits if sa == 1 else b_bits
    return Fp32Result(bits, 0, 0)

  # Total numeric ordering for non-NaN, non-both-zero pairs.
  def _order_key(kind: str, sign: int, val: object) -> tuple[int, object]:
    if kind == "inf":
      return (-1 if sign else 1, 0)
    return (0, val)

  ka_key = _order_key(ka, sa, va)
  kb_key = _order_key(kb, sb, vb)
  if is_max:
    pick = a_bits if ka_key >= kb_key else b_bits  # type: ignore[operator]
  else:
    pick = a_bits if ka_key <= kb_key else b_bits  # type: ignore[operator]
  return Fp32Result(pick, 0, 0)


def _apply_binary_fp32(
  vs2: Sequence[int],
  vs1: Sequence[int],
  op_fn: object,
  *,
  frm: int,
  vm_mask: Sequence[bool] | None,
  vd_old: Sequence[int] | None,
) -> VectorOpResult:
  _check_len("vs2", vs2, "vs1", vs1)
  rm = validate_profile_frm(frm)
  if vm_mask is not None and len(vm_mask) != len(vs2):
    raise ValueError("vm_mask length mismatch")
  if vd_old is not None and len(vd_old) != len(vs2):
    raise ValueError("vd_old length mismatch")

  out: list[int] = []
  lane_flags: list[int] = []
  agg = 0
  for i, (a, b) in enumerate(zip(vs2, vs1)):
    active = True if vm_mask is None else bool(vm_mask[i])
    if not active:
      out.append(check_u32(vd_old[i], f"vd_old[{i}]") if vd_old is not None else 0)
      lane_flags.append(0)
      continue
    res: Fp32Result = op_fn(a, b, rm)  # type: ignore[operator]
    out.append(res.bits)
    lane_flags.append(res.fflags_delta)
    agg |= res.fflags_delta
  agg &= FFLAGS_MASK
  return VectorOpResult(tuple(out), agg, pack_flags_delta(agg), tuple(lane_flags))


def vfadd_vv(
  vs2: Sequence[int],
  vs1: Sequence[int],
  *,
  frm: int = FRM_RNE,
  vm_mask: Sequence[bool] | None = None,
  vd_old: Sequence[int] | None = None,
) -> VectorOpResult:
  return _apply_binary_fp32(
    vs2, vs1, lambda a, b, rm: fadd_s(a, b, insn_rm=rm), frm=frm, vm_mask=vm_mask, vd_old=vd_old
  )


def vfsub_vv(
  vs2: Sequence[int],
  vs1: Sequence[int],
  *,
  frm: int = FRM_RNE,
  vm_mask: Sequence[bool] | None = None,
  vd_old: Sequence[int] | None = None,
) -> VectorOpResult:
  return _apply_binary_fp32(
    vs2, vs1, lambda a, b, rm: fsub_s(a, b, insn_rm=rm), frm=frm, vm_mask=vm_mask, vd_old=vd_old
  )


def vfmul_vv(
  vs2: Sequence[int],
  vs1: Sequence[int],
  *,
  frm: int = FRM_RNE,
  vm_mask: Sequence[bool] | None = None,
  vd_old: Sequence[int] | None = None,
) -> VectorOpResult:
  return _apply_binary_fp32(
    vs2, vs1, lambda a, b, rm: fmul_s(a, b, insn_rm=rm), frm=frm, vm_mask=vm_mask, vd_old=vd_old
  )


def vfdiv_vv(
  vs2: Sequence[int],
  vs1: Sequence[int],
  *,
  frm: int = FRM_RNE,
  vm_mask: Sequence[bool] | None = None,
  vd_old: Sequence[int] | None = None,
) -> VectorOpResult:
  return _apply_binary_fp32(
    vs2, vs1, lambda a, b, rm: fdiv_s(a, b, frm=rm), frm=frm, vm_mask=vm_mask, vd_old=vd_old
  )


def vfmin_vv(
  vs2: Sequence[int],
  vs1: Sequence[int],
  *,
  vm_mask: Sequence[bool] | None = None,
  vd_old: Sequence[int] | None = None,
) -> VectorOpResult:
  return _apply_binary_fp32(
    vs2, vs1, lambda a, b, _rm: fminmax_s(a, b, is_max=False), frm=FRM_RNE, vm_mask=vm_mask, vd_old=vd_old
  )


def vfmax_vv(
  vs2: Sequence[int],
  vs1: Sequence[int],
  *,
  vm_mask: Sequence[bool] | None = None,
  vd_old: Sequence[int] | None = None,
) -> VectorOpResult:
  return _apply_binary_fp32(
    vs2, vs1, lambda a, b, _rm: fminmax_s(a, b, is_max=True), frm=FRM_RNE, vm_mask=vm_mask, vd_old=vd_old
  )


def vfmacc_vv(
  vd_acc: Sequence[int],
  vs1: Sequence[int],
  vs2: Sequence[int],
  *,
  frm: int = FRM_RNE,
  vm_mask: Sequence[bool] | None = None,
) -> VectorOpResult:
  """RVV FP32 `vfmacc.vv`: `vd[i] = fma(vs1[i], vs2[i], vd[i])`."""
  _check_len("vd_acc", vd_acc, "vs1", vs1)
  _check_len("vd_acc", vd_acc, "vs2", vs2)
  rm = validate_profile_frm(frm)
  if vm_mask is not None and len(vm_mask) != len(vd_acc):
    raise ValueError("vm_mask length mismatch")

  out: list[int] = []
  lane_flags: list[int] = []
  agg = 0
  for i, (acc, a, b) in enumerate(zip(vd_acc, vs1, vs2)):
    active = True if vm_mask is None else bool(vm_mask[i])
    if not active:
      out.append(check_u32(acc, f"vd_acc[{i}]"))
      lane_flags.append(0)
      continue
    res = fmadd_s(a, b, acc, insn_rm=rm)
    out.append(res.bits)
    lane_flags.append(res.fflags_delta)
    agg |= res.fflags_delta
  agg &= FFLAGS_MASK
  return VectorOpResult(tuple(out), agg, pack_flags_delta(agg), tuple(lane_flags))


def vfncvtbf16_f_f_w(
  vs2_fp32: Sequence[int],
  *,
  frm: int = FRM_RNE,
  vm_mask: Sequence[bool] | None = None,
  vd_old_bf16: Sequence[int] | None = None,
) -> VectorOpResult:
  """RVV `vfncvtbf16.f.f.w`: FP32 -> BF16 narrowing (NAR-01, full IEEE flags)."""
  rm = validate_profile_frm(frm)
  if vm_mask is not None and len(vm_mask) != len(vs2_fp32):
    raise ValueError("vm_mask length mismatch")
  if vd_old_bf16 is not None and len(vd_old_bf16) != len(vs2_fp32):
    raise ValueError("vd_old_bf16 length mismatch")

  out: list[int] = []
  lane_flags: list[int] = []
  agg = 0
  for i, src in enumerate(vs2_fp32):
    active = True if vm_mask is None else bool(vm_mask[i])
    if not active:
      out.append(check_u16(vd_old_bf16[i], f"vd_old[{i}]") if vd_old_bf16 is not None else 0)
      lane_flags.append(0)
      continue
    res = narrow_fp32_to_bf16(src, frm=rm)
    out.append(res.bits)
    lane_flags.append(res.fflags_delta)
    agg |= res.fflags_delta
  agg &= FFLAGS_MASK
  return VectorOpResult(tuple(out), agg, pack_flags_delta(agg), tuple(lane_flags))


def vfwmaccbf16_vv(
  vd_acc_fp32: Sequence[int],
  vs1_bf16: Sequence[int],
  vs2_bf16: Sequence[int],
  *,
  frm: int = FRM_RNE,
  vm_mask: Sequence[bool] | None = None,
) -> VectorOpResult:
  """RVV `vfwmaccbf16.vv`: widening BF16xBF16 + FP32 fused multiply-add with full IEEE flags."""
  _check_len("vd_acc_fp32", vd_acc_fp32, "vs1_bf16", vs1_bf16)
  _check_len("vd_acc_fp32", vd_acc_fp32, "vs2_bf16", vs2_bf16)
  rm = validate_profile_frm(frm)
  if vm_mask is not None and len(vm_mask) != len(vd_acc_fp32):
    raise ValueError("vm_mask length mismatch")

  out: list[int] = []
  lane_flags: list[int] = []
  agg = 0
  for i, (acc, a, b) in enumerate(zip(vd_acc_fp32, vs1_bf16, vs2_bf16)):
    active = True if vm_mask is None else bool(vm_mask[i])
    if not active:
      out.append(check_u32(acc, f"vd_acc[{i}]"))
      lane_flags.append(0)
      continue
    res = vfwmaccbf16_elem(acc, a, b, frm=rm)
    out.append(res.bits)
    lane_flags.append(res.fflags_delta)
    agg |= res.fflags_delta
  agg &= FFLAGS_MASK
  return VectorOpResult(tuple(out), agg, pack_flags_delta(agg), tuple(lane_flags))


__all__ = [
  "VectorOpResult",
  "fdiv_s",
  "fminmax_s",
  "vfadd_vv",
  "vfdiv_vv",
  "vfmacc_vv",
  "vfmax_vv",
  "vfmin_vv",
  "vfmul_vv",
  "vfncvtbf16_f_f_w",
  "vfsub_vv",
  "vfwmaccbf16_vv",
]
