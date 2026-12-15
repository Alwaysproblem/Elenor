"""Bitwise BF16 expansion and stripe oracle for T038, independent of execution."""

# ReLU starts at completed, already narrowed C; neither the matrix
# drain nor its flags belong to this stripe.

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass

import bitwise_rvv_fp32 as rvv
import rvv_kernel_scenarios as w5
from bitwise_bf16_f32 import bf16_to_fp32_bits, narrow_fp32_to_bf16
from bitwise_scalar import FLAG_NV, FP32_CANONICAL_QNAN, FRM_RNE, fadd_s


@dataclass(frozen=True)
class Config:
  load: str = "e16,m1,ta,ma"
  wide: str = "e32,m2,ta,ma"
  drain: str = "e16,m1,ta,ma"
  shift: int = 16
  frm: int = FRM_RNE
  profile: str = w5.NUMERIC_PROFILE


_CONFIG = Config()
_LANES = tuple(range(8))


@dataclass(frozen=True)
class Stripe:
  active: tuple[int, ...]
  x32: tuple[int, ...]
  b32: tuple[int, ...] | None
  arithmetic: tuple[int, ...]
  output: tuple[int, ...]
  widen_flags: int
  arithmetic_flags: int
  narrow_flags: int

  @property
  def flags(self) -> int:
    return self.widen_flags | self.arithmetic_flags | self.narrow_flags


def _halfword(bits: int) -> int:
  if type(bits) is not int or not 0 <= bits <= 0xFFFF:
    raise ValueError(f"invalid BF16 halfword: {bits!r}")
  return bits


def expand(bits: int) -> int:
  """Raw unsigned lane placement, *not* an FP conversion, even for an sNaN."""
  return _halfword(bits) << _CONFIG.shift


def _width(values: Sequence[int]) -> int:
  if not isinstance(values, Sequence) or isinstance(values, (str, bytes, bytearray, memoryview)):
    raise ValueError("expected a sequence of halfwords, not packed bytes")
  return len(values)


def _widen(values: Sequence[int], active: tuple[int, ...]) -> tuple[int, ...]:
  words = []
  for lane, bits in enumerate(values):
    if lane in active:
      words.append(expand(bits))
    else:
      _halfword(bits)  # Validate the supplied layout but never evaluate inactive data.
  return tuple(words)


def stripe(
  family: str,
  x: Sequence[int],
  b: Sequence[int] | None = None,
  *,
  vl: int,
  mask: int | None = None,
  config: Config = _CONFIG,
) -> Stripe:
  """Run add(X, B) or relu(C) with the same VL throughout, including the store.

  Inputs may include explicit tails up to eight lanes. Mask bit i selects lane i
  below VL. Results are compact in `active` order; holes have no output or flags.
  """
  if (
    type(config) is not Config
    or config != _CONFIG
    or type(config.shift) is not int
    or type(config.frm) is not int
  ):
    raise ValueError("expected e16,m1 -> e32,m2 shift 16 -> e16,m1, ta,ma, RNE and W5 profile")
  if family not in ("add", "relu") or (family == "add") != (b is not None):
    raise ValueError("expected add(X, B) or relu(C)")
  width = _width(x)
  if type(vl) is not int or not 0 <= vl <= width <= 8 or (b is not None and _width(b) != width):
    raise ValueError("invalid VL or operand width")
  if mask is None:
    active = _LANES[:vl]
  elif type(mask) is not int or not 0 <= mask < 1 << vl:
    raise ValueError("mask must fit VL")
  else:
    active = tuple(i for i in range(vl) if mask & (1 << i))
  x32 = _widen(x, active)
  if b is None:
    b32 = None
    op = rvv.vfmax_vv(x32, (0,) * len(active))
  else:
    b32 = _widen(b, active)
    op = rvv.vfadd_vv(x32, b32, frm=config.frm)
  out = rvv.vfncvtbf16_f_f_w(op.lanes, frm=config.frm)
  return Stripe(active, x32, b32, op.lanes, out.lanes, 0, op.fflags_delta, out.fflags_delta)


def _scalar(bits: int) -> int:
  return int.from_bytes(b"\x00\x00" + bits.to_bytes(2, "little"), "little")


def _patterns() -> dict[str, int]:
  changed = invalid = 0
  for base in range(0, 1 << 16, 8):
    words = tuple(range(base, base + 8))
    expected = tuple(map(_scalar, words))
    for i in _LANES:  # Every halfword at every lane, with distinct neighbours.
      if _widen(words[i:] + words[:i], _LANES) != expected[i:] + expected[:i]:
        raise ValueError(f"raw layout mismatch at {base:#06x}, rotation {i}")
    for bits, raw in zip(words, expected, strict=True):
      converted, flags = bf16_to_fp32_bits(bits)
      nan = (bits & 0x7FFF) > 0x7F80
      expected_flags = FLAG_NV if nan and not (bits & 0x40) else 0
      if converted != (FP32_CANONICAL_QNAN if nan else raw) or flags != expected_flags:
        raise ValueError(f"unexpected C047 FP conversion at {bits:#06x}")
      changed += converted != raw
      invalid += flags == FLAG_NV
  return {"patterns": 1 << 16, "conversion_bit_differences": changed, "conversion_nv": invalid}


def _masks(x: tuple[int, ...], b: tuple[int, ...] | None) -> int:
  # Independent scalar lane equations, computed once before poisoning holes and tails.
  wx = tuple(map(_scalar, x))
  wb = tuple(map(_scalar, b)) if b is not None else None
  ops = [
    rvv.fminmax_s(a, 0, is_max=True) if wb is None else fadd_s(a, wb[i], insn_rm=FRM_RNE)
    for i, a in enumerate(wx)
  ]
  drains = [narrow_fp32_to_bf16(op.bits, frm=FRM_RNE) for op in ops]
  family = "relu" if b is None else "add"
  count = 0
  for vl in range(9):
    for mask in range(1 << vl):
      active = tuple(i for i in _LANES if (mask >> i) & 1)
      lhs = tuple(x[i] if i in active else 0xFF81 for i in _LANES)
      rhs = None if b is None else tuple(b[i] if i in active else 0x7F81 for i in _LANES)
      got = stripe(family, lhs, rhs, vl=vl, mask=mask)
      arithmetic_flags = narrow_flags = 0
      for i in active:
        arithmetic_flags |= ops[i].fflags_delta
        narrow_flags |= drains[i].fflags_delta
      expected = Stripe(
        active,
        tuple(wx[i] for i in active),
        None if wb is None else tuple(wb[i] for i in active),
        tuple(ops[i].bits for i in active),
        tuple(drains[i].bits for i in active),
        0,
        arithmetic_flags,
        narrow_flags,
      )
      if got != expected or got.flags != arithmetic_flags | narrow_flags:
        raise ValueError(f"{family} VL={vl} mask={mask:#x}: {got} != {expected}")
      count += 1
  return count


def _replay() -> dict[str, int]:
  counts = {}
  for case in (*w5.CASE_TABLE, *w5.STREAM_CASE_TABLE):
    if case["family"] not in ("add", "relu"):
      continue
    ref = w5.replay_case(case)
    tensors = {spec.binding: spec.elements() for spec in ref.inputs}
    x, b = tensors["X"], tensors.get("B")
    flags = 0
    for i in range(0, ref.n, 8):
      end = min(i + 8, ref.n)
      got = stripe(ref.family, x[i:end], None if b is None else b[i:end], vl=end - i)
      if got.output != ref.output_values[i:end]:
        raise ValueError(f"W5 {ref.name} output mismatch at {i}")
      flags |= got.flags
    if flags != ref.rvv_flags_delta:
      raise ValueError(f"W5 {ref.name} flags mismatch")
    counts[ref.name] = ref.n
  return counts


def diagnose() -> dict[str, object]:
  """Exhaust raw expansion, then check directed arithmetic and unmodified finite W5 replays."""
  # Opposite midpoint decisions, both zeros, subnormals, FP32 vs BF16 overflow.
  finite = (0x3F80, 0x3F81, 0, 0x8000, 1, 0x8001, 0x7F7F, 0x7F7F)
  addend = (0x3B80, 0x3B80, 0x8000, 0x8000, 0x3F80, 1, 0x7F7F, 0x7B00)
  special = (0x7F80, 0xFF80, 0x7F81, 0xFFBF, 0x7FC1, 0xFFFF, 0x3F80, 0xBF80)
  other = (0xFF80, 0xFF80, 0, 0, 0, 0, 0xFF91, 0x7FF0)
  patterns = _patterns()
  controls = ((finite, addend), (finite, None), (special, other), (special, None))
  masked = sum(_masks(x, b) for x, b in controls)
  return {**patterns, "masked_stripes": masked, "replay": _replay()}


if __name__ == "__main__":
  print(json.dumps(diagnose(), sort_keys=True))
