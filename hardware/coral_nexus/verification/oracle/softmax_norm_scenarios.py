"""C050 / W5 softmax, online softmax & LayerNorm RVV scenarios: dual-layer oracle producer.

Families (each one ``full`` (N=16) and one ``_tail`` (N=13) variant = six sealed cases):

  softmax         Y[i] = narrow_rne(exp_approx(X[i] - foldl(maxNum, -inf, X[0:N])) /
                                    foldl(fadd_rne, +0.0, exp_approx(X[0:N] - foldl(maxNum, -inf, X[0:N]))))
  softmax_online  Y[i] = narrow_rne(exp_approx(X[i] - online_max(X[0:N])) / online_sum(X[0:N]))
  norm            Y[i] = narrow_rne(((X[i] - mean_rne(X[0:N])) /
                                     sqrt_heron12_rne(var_rne(X[0:N], mean_rne(X[0:N])) + eps_f32))
                                    * B[0,i] + B[1,i])

Dual-layer independent verification (C050 / W5-03):
  (a) ISA layer: replays the sealed RVV FP32/BF16 instruction sequence through the C047 pure-integer
      bitwise oracles (`bitwise_rvv_fp32`, `bitwise_scalar`, `bitwise_bf16_f32`) to produce exact
      expected output bytes, RVV IEEE `fflags` ledger, and exact per-form retire witnesses.
  (b) Math sanity layer: pure-integer / `fractions.Fraction` (+ integer `math.isqrt`) exact
      mathematical reference proves:
        - softmax & softmax_online outputs lie strictly within the binding-sealed rational
          `max_abs_error` (1/256) against exact mathematical softmax(X) (v12 seals the 1/256
          bound ONLY for softmax and softmax_online, never as a whole-domain norm bound);
        - norm (N=16 full) achieves exact zero rational error (err == 0) across all 16 lanes;
        - norm_tail (N=13) has no sealed whole-domain constant bound in v12 and is checked
          against a first-principles condition-aware IEEE-754 FP32 two-pass + BF16 RNE forward
          rounding bound (`norm_fp32_bf16_forward_bound`).
        - All scenario inputs X must lie within the declared `reduction_bounds.domain`
          (`[-256, +256]`) and all BF16 inputs must be finite (`check_input_domain`).

Invariants:
  - Pure Python integer / `fractions.Fraction` math ONLY; ZERO `float`, `numpy`, `scipy`, `math.exp`,
    or `math.sqrt` anywhere in this module.
  - NEVER reads DUT RTL sources and NEVER grades a DUT run (expectation producer only).
"""

from __future__ import annotations

import hashlib
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from fractions import Fraction
from functools import lru_cache
from pathlib import Path
from typing import Any

import bitwise_rvv_fp32 as rvv_fp32
import vme_kernel_scenarios as _w5vme
from bitwise_bf16_f32 import bf16_to_fp32_bits, decode_bf16
from bitwise_scalar import (
  FLAG_DZ,
  FLAG_NV,
  FLAG_NX,
  FLAG_OF,
  FLAG_UF,
  FP32_NEG_INF,
  FRM_RNE,
  fadd_s,
  fmul_s,
  fsub_s,
)

SCENARIO_SCHEMA = "cn_w5_softmax_kernel_smoke/v1"
EXPECTED_SCHEMA = "cn_w5_softmax_expected/v1"
INPUT_GENERATOR = "cn_w5_softmax_input/v1"
NUMERIC_PROFILE = "w3_bf16_fp32_rod_v1"
SCENARIO_NAME = "w5_softmax_smoke"
DEFAULT_PACKAGE_ROOT = "out/coral_nexus/C050/packages"

N_FULL = 16
N_TAIL = 13
STATE_WINDOW = 8
MAX_SEQUENCE_LEN = 16
RVV_FFLAGS_MASK = FLAG_NV | FLAG_DZ | FLAG_OF | FLAG_UF | FLAG_NX

FAMILIES = ("softmax", "softmax_online", "norm")

SCRATCH_BYTES: dict[str, int] = {
  "softmax": 896,
  "softmax_online": 896,
  "norm": 896,
}

EQUATIONS: dict[str, str] = {
  "softmax": (
    "Y[i] = narrow_rne(exp_approx(X[i] - foldl(maxNum, -inf, X[0:N])) / "
    "foldl(fadd_rne, +0.0, exp_approx(X[0:N] - foldl(maxNum, -inf, X[0:N]))))"
  ),
  "softmax_online": "Y[i] = narrow_rne(exp_approx(X[i] - online_max(X[0:N])) / online_sum(X[0:N]))",
  "norm": (
    "Y[i] = narrow_rne(((X[i] - mean_rne(X[0:N])) / "
    "sqrt_heron12_rne(var_rne(X[0:N], mean_rne(X[0:N])) + eps_f32)) * B[0,i] + B[1,i])"
  ),
}

APPROXIMATION: dict[str, Any] = {
  "algorithm": "exp_taylor4_scale64_sq6_clamped_rne_v1",
  "z_floor_f32_hex": "c1a00000",
  "scale_f32_hex": "3c800000",
  "squarings": 6,
  "coefficients_f32_hex": ["3f800000", "3f800000", "3f000000", "3e2aaaab", "3d2aaaab"],
  "max_abs_error": {"numerator": 1, "denominator": 256},
}

REDUCTION_BOUNDS_BY_FAMILY: dict[str, dict[str, Any]] = {
  "softmax": {
    "max_sequence_len": MAX_SEQUENCE_LEN,
    "state_window": STATE_WINDOW,
    "domain": {"x_min_bf16_hex": "c380", "x_max_bf16_hex": "4380"},
    "initial_state": {"max_f32_hex": "ff800000", "sum_f32_hex": "00000000"},
  },
  "softmax_online": {
    "max_sequence_len": MAX_SEQUENCE_LEN,
    "state_window": STATE_WINDOW,
    "domain": {"x_min_bf16_hex": "c380", "x_max_bf16_hex": "4380"},
    "initial_state": {"running_max_f32_hex": "ff800000", "running_sum_f32_hex": "00000000"},
  },
  "norm": {
    "max_sequence_len": MAX_SEQUENCE_LEN,
    "state_window": STATE_WINDOW,
    "domain": {"x_min_bf16_hex": "c380", "x_max_bf16_hex": "4380"},
    "initial_state": {
      "mean_acc_f32_hex": "00000000",
      "var_acc_f32_hex": "00000000",
      "eps_f32_hex": "37800000",
      "heron_seed_f32_hex": "3f800000",
      "heron_steps": 12,
    },
  },
}

X_BASE = 0x100000
B_BASE = 0x120000
Y_BASE = 0x200000
FRAME_IN0 = 0
FRAME_IN1 = 1024
FRAME_OUT_UNARY = 1024
FRAME_OUT_BINARY = 2048

# Exact FP32 constants for the sealed instruction chains (pure integer bit patterns).
_Z_FLOOR_BITS = int(APPROXIMATION["z_floor_f32_hex"], 16)
_SCALE_BITS = int(APPROXIMATION["scale_f32_hex"], 16)
_SQUARINGS = int(APPROXIMATION["squarings"])
_COEFF_BITS = tuple(int(c, 16) for c in APPROXIMATION["coefficients_f32_hex"])
_EPS_BITS = int(REDUCTION_BOUNDS_BY_FAMILY["norm"]["initial_state"]["eps_f32_hex"], 16)
_HERON_SEED_BITS = int(REDUCTION_BOUNDS_BY_FAMILY["norm"]["initial_state"]["heron_seed_f32_hex"], 16)
_HERON_STEPS = int(REDUCTION_BOUNDS_BY_FAMILY["norm"]["initial_state"]["heron_steps"])
_HALF_BITS = 0x3F000000
_N_F32_BITS = {16: 0x41800000, 13: 0x41500000}


class ScenarioError(Exception):
  """Coded failure for an invalid cn_w5_softmax_kernel_smoke/v1 document or plan."""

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


def bf16_bytes(values: Sequence[int]) -> bytes:
  return b"".join(v.to_bytes(2, "little") for v in values)


def package_dir_for(family: str, variant: str) -> str:
  return family if variant == "full" else f"{family}_tail"


def family_n(family: str, variant: str) -> int:
  del family
  return N_FULL if variant == "full" else N_TAIL


def witness_for(family: str, n: int) -> dict[str, int]:
  """Exact retired key-op instruction counts per family (decode_form authority)."""
  if family == "softmax":
    table = {
      "vfadd.vv": 5 * n + 8,
      "vfdiv.vv": 2,
      "vfmax.vv": 2 * n + 2,
      "vfmul.vv": 11 * (n + 2),
      "vfncvtbf16.f.f.w": 2,
      "vfsub.vv": n + 2,
      "vle32.v": 8 * n + 16,
      "vse16.v": 2,
    }
  elif family == "softmax_online":
    table = {
      "vfadd.vv": 5 * n + 18,
      "vfdiv.vv": 2,
      "vfmax.vv": 2 * n + 6,
      "vfmul.vv": 11 * (n + 4) + 2,
      "vfncvtbf16.f.f.w": 2,
      "vfsub.vv": n + 4,
      "vle32.v": 8 * n + 32,
      "vse16.v": 2,
    }
  elif family == "norm":
    table = {
      "vfadd.vv": 2 * n + 15,
      "vfdiv.vv": 16,
      "vfmul.vv": n + 14,
      "vfncvtbf16.f.f.w": 2,
      "vfsub.vv": n + 2,
      "vle32.v": 2 * n + 12,
      "vse16.v": 2,
    }
  else:
    raise ScenarioError("UNKNOWN_FAMILY", family)
  return dict(sorted(table.items()))


# ---------------------------------------------------------------------------
# input tensors: LCG band + pinned pattern cells (cn_w5_softmax_input/v1)
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class InputSpec:
  binding: str
  seed: int
  count: int
  pinned: tuple[tuple[int, int], ...]
  why: tuple[tuple[int, str], ...]

  def elements(self) -> tuple[int, ...]:
    vals = list(_w5vme.generate_bf16_tensor(self.seed, self.count))
    for index, bits in self.pinned:
      if not 0 <= index < self.count:
        raise ScenarioError("BAD_PIN_INDEX", f"{self.binding}[{index}]")
      vals[index] = bits
    return tuple(vals)


def _pin_list(
  values: Sequence[int], reason: str
) -> tuple[tuple[tuple[int, int], ...], tuple[tuple[int, str], ...]]:
  return (
    tuple((i, v) for i, v in enumerate(values)),
    tuple((i, reason) for i in range(len(values))),
  )


# Pinned distinguishing vectors:
#   softmax / softmax_tail: X[0]=+100.0 (0x42c8, naive exp overflows FP32), X[1]=-80.0 (0xc2a0,
#     clamps at z_floor=-20.0 -> narrows cleanly to +0.0), neighbors in [98.5..99.75] so multiple
#     lanes share significant probability mass.
_SOFTMAX_X16 = (
  0x42C8, 0xC2A0, 0x42C7, 0x42C6, 0x42C5, 0x42C4, 0x42C6, 0x42C7,
  0x42C5, 0x42C4, 0x42C7, 0x42C6, 0x42C5, 0x42C3, 0x42C4, 0x42C6,
)
_SOFTMAX_X13 = _SOFTMAX_X16[:13]

#   softmax_online / softmax_online_tail: Window 0 (0..7) around 2.0 (m_0 = 2.0 = 0x4000),
#     Window 1 (8..N-1) jumps to 6.0 (m_1 = 6.0 = 0x40c0), forcing real non-trivial online
#     rescaling d_0 * exp_approx(2.0 - 6.0).
_ONLINE_X16 = (
  0x4000, 0x3FC0, 0x3FE0, 0x3F80, 0x4000, 0x3FA0, 0x3FC0, 0x3FE0,
  0x40A0, 0x40C0, 0x40B0, 0x4090, 0x40B8, 0x40A8, 0x4080, 0x40B0,
)
_ONLINE_X13 = _ONLINE_X16[:13]

#   norm (N=16): exact hand-computable ZERO-ERROR positive case:
#     X has 6x(1+1/128), 6x(1-1/128), 4x(1.0) -> mean=1.0, var=3/65536, eps=1/65536,
#     std=sqrt(4/65536)=1/128 exact, (X[i]-mean)/std in {-1, 0, +1}, scales & shifts multiples of 1/8
#     -> every single output lane equals exact mathematical LayerNorm with err == 0!
_NORM_X16 = (
  0x3F81, 0x3F7E, 0x3F80, 0x3F81, 0x3F7E, 0x3F81, 0x3F7E, 0x3F80,
  0x3F7E, 0x3F81, 0x3F81, 0x3F7E, 0x3F80, 0x3F81, 0x3F7E, 0x3F80,
)
_NORM_B16 = (
  # Row 0: scale[0..15]
  0x3FA0, 0x3FC0, 0x3FE0, 0x4000, 0x3F60, 0x3F40, 0x3F20, 0x3F00,
  0x4010, 0x4020, 0x3EE0, 0x3EC0, 0x3FA0, 0x3FC0, 0x3FE0, 0x3F40,
  # Row 1: shift[0..15]
  0x3E80, 0xBE80, 0x3F00, 0xBF00, 0x3E00, 0xBE00, 0x3EC0, 0xBEC0,
  0x3E80, 0xBE80, 0x3E00, 0xBE00, 0x3F00, 0xBF00, 0x3E80, 0xBE80,
)


def _softmax_reasons(vals: Sequence[int]) -> tuple[tuple[int, str], ...]:
  out: list[tuple[int, str]] = []
  for i in range(len(vals)):
    if i == 0:
      out.append((i, "+100.0 max-stability witness (naive exp overflows FP32)"))
    elif i == 1:
      out.append((i, "-80.0 clamp witness (z=-180 clamps at z_floor=-20.0 -> +0.0)"))
    else:
      out.append((i, "high-logit neighbor sharing probability mass"))
  return tuple(out)


def _online_reasons(vals: Sequence[int]) -> tuple[tuple[int, str], ...]:
  out: list[tuple[int, str]] = []
  for i in range(len(vals)):
    if i < 8:
      out.append((i, "window 0 logit (local max m_0 = 2.0)"))
    elif i == 9:
      out.append((i, "window 1 peak m_1 = 6.0 forcing online rescale exp_approx(2.0 - 6.0)"))
    else:
      out.append((i, "window 1 logit"))
  return tuple(out)


_NORM_X16_PINS, _NORM_X16_WHY = _pin_list(
  _NORM_X16, "exact zero-error LayerNorm: mean=1, var=3/65536, eps=1/65536, std=1/128"
)
_NORM_B16_PINS, _NORM_B16_WHY = _pin_list(
  _NORM_B16, "exact zero-error LayerNorm affine scale/shift row"
)

CASE_TABLE: tuple[dict[str, Any], ...] = (
  {
    "name": "softmax",
    "family": "softmax",
    "variant": "full",
    "kernel": "K-RVV-SOFTMAX",
    "inputs": (
      InputSpec(
        "X",
        0xC050_0001,
        N_FULL,
        tuple(enumerate(_SOFTMAX_X16)),
        _softmax_reasons(_SOFTMAX_X16),
      ),
    ),
  },
  {
    "name": "softmax_tail",
    "family": "softmax",
    "variant": "tail",
    "kernel": "K-RVV-SOFTMAX-TAIL",
    "inputs": (
      InputSpec(
        "X",
        0xC050_0101,
        N_TAIL,
        tuple(enumerate(_SOFTMAX_X13)),
        _softmax_reasons(_SOFTMAX_X13),
      ),
    ),
  },
  {
    "name": "softmax_online",
    "family": "softmax_online",
    "variant": "full",
    "kernel": "K-RVV-SOFTMAX-ONLINE",
    "inputs": (
      InputSpec(
        "X",
        0xC050_0002,
        N_FULL,
        tuple(enumerate(_ONLINE_X16)),
        _online_reasons(_ONLINE_X16),
      ),
    ),
  },
  {
    "name": "softmax_online_tail",
    "family": "softmax_online",
    "variant": "tail",
    "kernel": "K-RVV-SOFTMAX-ONLINE-TAIL",
    "inputs": (
      InputSpec(
        "X",
        0xC050_0102,
        N_TAIL,
        tuple(enumerate(_ONLINE_X13)),
        _online_reasons(_ONLINE_X13),
      ),
    ),
  },
  {
    "name": "norm",
    "family": "norm",
    "variant": "full",
    "kernel": "K-RVV-NORM",
    "inputs": (
      InputSpec("X", 0xC050_0003, N_FULL, _NORM_X16_PINS, _NORM_X16_WHY),
      InputSpec("B", 0xC050_0004, 2 * N_FULL, _NORM_B16_PINS, _NORM_B16_WHY),
    ),
  },
  {
    "name": "norm_tail",
    "family": "norm",
    "variant": "tail",
    "kernel": "K-RVV-NORM-TAIL",
    "inputs": (
      InputSpec(
        "X",
        0xC050_0103,
        N_TAIL,
        ((0, 0x4040), (12, 0xC000)),
        ((0, "+3.0 tail-window non-trivial spread"), (12, "-2.0 last active tail lane")),
      ),
      InputSpec(
        "B",
        0xC050_0104,
        2 * N_TAIL,
        ((0, 0x3FC0), (13, 0xBE80)),
        ((0, "scale[0]=1.5"), (13, "shift[0]=-0.25")),
      ),
    ),
  },
)


# ---------------------------------------------------------------------------
# Layer (a): C047 bitwise instruction-chain replay
# ---------------------------------------------------------------------------
def _widen(bits: int) -> int:
  widened, nv = bf16_to_fp32_bits(bits)
  if nv:
    raise ScenarioError("WIDEN_SNAN", hex(bits))
  return widened


def exp_approx_fp32(
  z_bits: int,
  *,
  z_floor_bits: int = _Z_FLOOR_BITS,
  scale_bits: int = _SCALE_BITS,
  coeffs_bits: Sequence[int] = _COEFF_BITS,
  squarings: int = _SQUARINGS,
) -> tuple[int, int]:
  """Replay one scalar/broadcast lane of CN_EXP_APPROX via C047 bitwise FP32 RNE ops."""
  flags = 0
  r_clamp = rvv_fp32.fminmax_s(z_bits, z_floor_bits, is_max=True)
  flags |= r_clamp.fflags_delta
  r_u = fmul_s(r_clamp.bits, scale_bits, insn_rm=FRM_RNE, csr_frm=FRM_RNE)
  u = r_u.bits
  flags |= r_u.fflags_delta
  p = coeffs_bits[-1]
  for c in reversed(coeffs_bits[:-1]):
    rm = fmul_s(p, u, insn_rm=FRM_RNE, csr_frm=FRM_RNE)
    flags |= rm.fflags_delta
    ra = fadd_s(rm.bits, c, insn_rm=FRM_RNE, csr_frm=FRM_RNE)
    p = ra.bits
    flags |= ra.fflags_delta
  for _ in range(squarings):
    rs = fmul_s(p, p, insn_rm=FRM_RNE, csr_frm=FRM_RNE)
    p = rs.bits
    flags |= rs.fflags_delta
  return p, flags


def _exp_approx_vec(
  z_lanes: Sequence[int],
  *,
  z_floor_bits: int = _Z_FLOOR_BITS,
  scale_bits: int = _SCALE_BITS,
  coeffs_bits: Sequence[int] = _COEFF_BITS,
  squarings: int = _SQUARINGS,
) -> tuple[tuple[int, ...], int]:
  n = len(z_lanes)
  flags = 0
  r_clamp = rvv_fp32.vfmax_vv(z_lanes, [z_floor_bits] * n)
  flags |= r_clamp.fflags_delta
  r_u = rvv_fp32.vfmul_vv(r_clamp.lanes, [scale_bits] * n, frm=FRM_RNE)
  u = r_u.lanes
  flags |= r_u.fflags_delta
  p: tuple[int, ...] = tuple([coeffs_bits[-1]] * n)
  for c in reversed(coeffs_bits[:-1]):
    rm = rvv_fp32.vfmul_vv(p, u, frm=FRM_RNE)
    flags |= rm.fflags_delta
    ra = rvv_fp32.vfadd_vv(rm.lanes, [c] * n, frm=FRM_RNE)
    p = ra.lanes
    flags |= ra.fflags_delta
  for _ in range(squarings):
    rs = rvv_fp32.vfmul_vv(p, p, frm=FRM_RNE)
    p = rs.lanes
    flags |= rs.fflags_delta
  return p, flags


@dataclass(frozen=True)
class CaseReplay:
  name: str
  family: str
  variant: str
  kernel: str
  n: int
  inputs: tuple[InputSpec, ...]
  output_values: tuple[int, ...]
  output_sha256: str
  rvv_flags_delta: int
  rvv_flags_breakdown: dict[str, int]

  @property
  def output_bytes(self) -> bytes:
    return bf16_bytes(self.output_values)


def replay_case(
  case: Mapping[str, Any],
  *,
  coeffs_bits: Sequence[int] = _COEFF_BITS,
  omit_online_rescale: bool = False,
  omit_norm_eps: bool = False,
) -> CaseReplay:
  """Execute the sealed instruction sequence via C047 pure-integer bitwise oracles."""
  family = case["family"]
  n = family_n(family, case["variant"])
  inputs = tuple(case["inputs"])
  tensors = {spec.binding: spec.elements() for spec in inputs}
  wx = [_widen(v) for v in tensors["X"]]
  flags = 0

  if family == "softmax":
    m = FP32_NEG_INF
    for v in wx:
      rm = rvv_fp32.fminmax_s(m, v, is_max=True)
      m = rm.bits
      flags |= rm.fflags_delta
    s = 0
    for v in wx:
      rz = fsub_s(v, m, insn_rm=FRM_RNE, csr_frm=FRM_RNE)
      flags |= rz.fflags_delta
      ep, fe = exp_approx_fp32(rz.bits, coeffs_bits=coeffs_bits)
      flags |= fe
      ra = fadd_s(s, ep, insn_rm=FRM_RNE, csr_frm=FRM_RNE)
      s = ra.bits
      flags |= ra.fflags_delta
    out_lanes: list[int] = []
    for chunk in (wx[:8], wx[8:]):
      rz_v = rvv_fp32.vfsub_vv(chunk, [m] * len(chunk), frm=FRM_RNE)
      flags |= rz_v.fflags_delta
      ep_v, fe = _exp_approx_vec(rz_v.lanes, coeffs_bits=coeffs_bits)
      flags |= fe
      rq_v = rvv_fp32.vfdiv_vv(ep_v, [s] * len(chunk), frm=FRM_RNE)
      flags |= rq_v.fflags_delta
      rn_v = rvv_fp32.vfncvtbf16_f_f_w(rq_v.lanes, frm=FRM_RNE)
      flags |= rn_v.fflags_delta
      out_lanes.extend(rn_v.lanes)
    out = tuple(out_lanes)
  elif family == "softmax_online":
    m_run = FP32_NEG_INF
    d_run = 0
    for chunk in (wx[:8], wx[8:]):
      m_loc = FP32_NEG_INF
      for v in chunk:
        rm = rvv_fp32.fminmax_s(m_loc, v, is_max=True)
        m_loc = rm.bits
        flags |= rm.fflags_delta
      rm_new = rvv_fp32.fminmax_s(m_run, m_loc, is_max=True)
      m_new = rm_new.bits
      flags |= rm_new.fflags_delta
      if omit_online_rescale:
        d_rescaled = d_run
      else:
        rz_m = fsub_s(m_run, m_new, insn_rm=FRM_RNE, csr_frm=FRM_RNE)
        flags |= rz_m.fflags_delta
        alpha, fa = exp_approx_fp32(rz_m.bits, coeffs_bits=coeffs_bits)
        flags |= fa
        rd_sc = fmul_s(d_run, alpha, insn_rm=FRM_RNE, csr_frm=FRM_RNE)
        d_rescaled = rd_sc.bits
        flags |= rd_sc.fflags_delta
      d_loc = 0
      for v in chunk:
        rz = fsub_s(v, m_new, insn_rm=FRM_RNE, csr_frm=FRM_RNE)
        flags |= rz.fflags_delta
        ep, fe = exp_approx_fp32(rz.bits, coeffs_bits=coeffs_bits)
        flags |= fe
        ra = fadd_s(d_loc, ep, insn_rm=FRM_RNE, csr_frm=FRM_RNE)
        d_loc = ra.bits
        flags |= ra.fflags_delta
      rt = fadd_s(d_rescaled, d_loc, insn_rm=FRM_RNE, csr_frm=FRM_RNE)
      d_run = rt.bits
      flags |= rt.fflags_delta
      m_run = m_new
    out_lanes = []
    for chunk in (wx[:8], wx[8:]):
      rz_v = rvv_fp32.vfsub_vv(chunk, [m_run] * len(chunk), frm=FRM_RNE)
      flags |= rz_v.fflags_delta
      ep_v, fe = _exp_approx_vec(rz_v.lanes, coeffs_bits=coeffs_bits)
      flags |= fe
      rq_v = rvv_fp32.vfdiv_vv(ep_v, [d_run] * len(chunk), frm=FRM_RNE)
      flags |= rq_v.fflags_delta
      rn_v = rvv_fp32.vfncvtbf16_f_f_w(rq_v.lanes, frm=FRM_RNE)
      flags |= rn_v.fflags_delta
      out_lanes.extend(rn_v.lanes)
    out = tuple(out_lanes)
  elif family == "norm":
    wb = [_widen(v) for v in tensors["B"]]
    scales = wb[:n]
    shifts = wb[n:]
    n_f32 = _N_F32_BITS[n]
    acc = 0
    for v in wx:
      ra = fadd_s(acc, v, insn_rm=FRM_RNE, csr_frm=FRM_RNE)
      acc = ra.bits
      flags |= ra.fflags_delta
    rmean = rvv_fp32.fdiv_s(acc, n_f32, frm=FRM_RNE)
    mean = rmean.bits
    flags |= rmean.fflags_delta
    vacc = 0
    for v in wx:
      rd = fsub_s(v, mean, insn_rm=FRM_RNE, csr_frm=FRM_RNE)
      flags |= rd.fflags_delta
      rsq = fmul_s(rd.bits, rd.bits, insn_rm=FRM_RNE, csr_frm=FRM_RNE)
      flags |= rsq.fflags_delta
      ra = fadd_s(vacc, rsq.bits, insn_rm=FRM_RNE, csr_frm=FRM_RNE)
      vacc = ra.bits
      flags |= ra.fflags_delta
    rvar = rvv_fp32.fdiv_s(vacc, n_f32, frm=FRM_RNE)
    flags |= rvar.fflags_delta
    if omit_norm_eps:
      ve = rvar.bits
    else:
      rve = fadd_s(rvar.bits, _EPS_BITS, insn_rm=FRM_RNE, csr_frm=FRM_RNE)
      ve = rve.bits
      flags |= rve.fflags_delta
    std = _HERON_SEED_BITS
    for _ in range(_HERON_STEPS):
      rq = rvv_fp32.fdiv_s(ve, std, frm=FRM_RNE)
      flags |= rq.fflags_delta
      rt = fadd_s(std, rq.bits, insn_rm=FRM_RNE, csr_frm=FRM_RNE)
      flags |= rt.fflags_delta
      rh = fmul_s(rt.bits, _HALF_BITS, insn_rm=FRM_RNE, csr_frm=FRM_RNE)
      std = rh.bits
      flags |= rh.fflags_delta
    out_lanes = []
    for lo, hi in ((0, 8), (8, n)):
      chunk = wx[lo:hi]
      sc = scales[lo:hi]
      sh = shifts[lo:hi]
      rd_v = rvv_fp32.vfsub_vv(chunk, [mean] * len(chunk), frm=FRM_RNE)
      flags |= rd_v.fflags_delta
      rnrm_v = rvv_fp32.vfdiv_vv(rd_v.lanes, [std] * len(chunk), frm=FRM_RNE)
      flags |= rnrm_v.fflags_delta
      rmul_v = rvv_fp32.vfmul_vv(rnrm_v.lanes, sc, frm=FRM_RNE)
      flags |= rmul_v.fflags_delta
      radd_v = rvv_fp32.vfadd_vv(rmul_v.lanes, sh, frm=FRM_RNE)
      flags |= radd_v.fflags_delta
      rnar_v = rvv_fp32.vfncvtbf16_f_f_w(radd_v.lanes, frm=FRM_RNE)
      flags |= rnar_v.fflags_delta
      out_lanes.extend(rnar_v.lanes)
    out = tuple(out_lanes)
  else:
    raise ScenarioError("UNKNOWN_FAMILY", family)

  out_bytes = bf16_bytes(out)
  return CaseReplay(
    name=case["name"],
    family=family,
    variant=case["variant"],
    kernel=case["kernel"],
    n=n,
    inputs=inputs,
    output_values=out,
    output_sha256=_sha256_hex(out_bytes),
    rvv_flags_delta=flags & RVV_FFLAGS_MASK,
    rvv_flags_breakdown={
      "nv": 1 if flags & FLAG_NV else 0,
      "dz": 1 if flags & FLAG_DZ else 0,
      "of": 1 if flags & FLAG_OF else 0,
      "uf": 1 if flags & FLAG_UF else 0,
      "nx": 1 if flags & FLAG_NX else 0,
    },
  )


# ---------------------------------------------------------------------------
# Layer (b): pure-integer / Fraction exact math sanity reference (ZERO float)
# ---------------------------------------------------------------------------
_EXP_TAYLOR_EPS = Fraction(1, 2**140)
_SQRT_SHIFT = 80


def _bf16_to_frac(bits: int) -> Fraction:
  _, _, val = decode_bf16(bits)
  if val is None:
    raise ScenarioError("NON_FINITE_VALUE", hex(bits))
  return val


def _exp_unit_frac(r: Fraction) -> Fraction:
  """Exact rational exp(r) for 0 <= r <= 1 via Taylor series to < 2^-140."""
  total = Fraction(0)
  term = Fraction(1)
  k = 0
  while True:
    total += term
    k += 1
    term = term * r / k
    if term < _EXP_TAYLOR_EPS and k > 4:
      return total


@lru_cache(maxsize=1)
def _euler_e_frac() -> Fraction:
  return _exp_unit_frac(Fraction(1))


def exact_exp_rational(z: Fraction) -> Fraction:
  """Exact rational exp(z) for z <= 0 using z = -k + r, r in [0, 1), exp(z) = exp(r) / e^k."""
  if z > 0:
    raise ScenarioError("EXP_DOMAIN_POSITIVE", str(z))
  if z == 0:
    return Fraction(1)
  neg = -z
  k = neg.numerator // neg.denominator
  r = z + k
  if r < 0:
    k += 1
    r = z + k
  return _exp_unit_frac(r) / (_euler_e_frac() ** k)


def exact_softmax_rational(x_bf16: Sequence[int]) -> tuple[Fraction, ...]:
  """Exact mathematical softmax(X) in pure Fraction arithmetic (zero float, zero libm)."""
  xs = [_bf16_to_frac(b) for b in x_bf16]
  m = max(xs)
  exps = [exact_exp_rational(x - m) for x in xs]
  denom = sum(exps, Fraction(0))
  return tuple(e / denom for e in exps)


def exact_isqrt_rational(v: Fraction) -> Fraction:
  """Exact rational sqrt(v) to 2^-80 precision via integer math.isqrt (exact for dyadic squares)."""
  if v < 0:
    raise ScenarioError("SQRT_NEGATIVE", str(v))
  scaled = (v.numerator << (2 * _SQRT_SHIFT)) // v.denominator
  return Fraction(math.isqrt(scaled), 1 << _SQRT_SHIFT)


def exact_norm_rational(x_bf16: Sequence[int], b_bf16: Sequence[int]) -> tuple[Fraction, ...]:
  """Exact mathematical LayerNorm((X - mean) / sqrt(var + eps) * scale + shift) in Fraction."""
  n = len(x_bf16)
  xs = [_bf16_to_frac(v) for v in x_bf16]
  scales = [_bf16_to_frac(v) for v in b_bf16[:n]]
  shifts = [_bf16_to_frac(v) for v in b_bf16[n:]]
  mean = sum(xs, Fraction(0)) / n
  var = sum(((x - mean) * (x - mean) for x in xs), Fraction(0)) / n
  eps = Fraction(1, 1 << 16)
  std = exact_isqrt_rational(var + eps)
  return tuple(((xs[i] - mean) / std) * scales[i] + shifts[i] for i in range(n))


def _floor_log2_frac(value: Fraction) -> int:
  e = value.numerator.bit_length() - value.denominator.bit_length()
  while Fraction(2) ** e > value:
    e -= 1
  while Fraction(2) ** (e + 1) <= value:
    e += 1
  return e


def check_input_domain(
  family: str,
  tensors: Mapping[str, Sequence[int]],
  domain: Mapping[str, Any] | None = None,
) -> None:
  """Verify every BF16 input is finite and X lies within reduction_bounds.domain."""
  if family not in REDUCTION_BOUNDS_BY_FAMILY:
    raise ScenarioError("UNKNOWN_FAMILY", family)
  dom = REDUCTION_BOUNDS_BY_FAMILY[family]["domain"] if domain is None else domain
  x_min = _bf16_to_frac(int(dom["x_min_bf16_hex"], 16))
  x_max = _bf16_to_frac(int(dom["x_max_bf16_hex"], 16))
  for idx, bits in enumerate(tensors["X"]):
    val = _bf16_to_frac(bits)
    if not (x_min <= val <= x_max):
      raise ScenarioError(
        "INPUT_OUT_OF_DOMAIN",
        (
          f"{family}.X[{idx}]=0x{bits:04x} outside declared domain "
          f"[{dom['x_min_bf16_hex']}, {dom['x_max_bf16_hex']}]"
        ),
      )
  if "B" in tensors:
    for bits in tensors["B"]:
      _bf16_to_frac(bits)


def norm_fp32_bf16_forward_bound(
  xs: Sequence[Fraction],
  scales: Sequence[Fraction],
  shifts: Sequence[Fraction],
  idx: int,
  exact_lane: Fraction,
  got_lane: Fraction,
) -> Fraction:
  """First-principles conditioned IEEE-754 FP32 two-pass + BF16 RNE forward rounding bound.

  v12 seals no whole-domain constant error bound for norm; under high-leverage mean/affine
  cancellation within [-256, +256], two-pass FP32 mean rounding is amplified by |scale|/std.
  """
  n = len(xs)
  u32 = Fraction(1, 1 << 24)
  mu = sum(xs, Fraction(0)) / n
  var = sum(((x - mu) * (x - mu) for x in xs), Fraction(0)) / n
  eps = Fraction(1, 1 << 16)
  std = exact_isqrt_rational(var + eps)
  sum_abs_x = sum((abs(x) for x in xs), Fraction(0))
  delta_mu = (n + 1) * u32 * (sum_abs_x / n)
  d_all = [x - mu for x in xs]
  delta_d_all = [delta_mu + u32 * (abs(x) + abs(mu) + delta_mu) for x in xs]
  delta_ve = (
    sum((2 * abs(d) * dd + dd * dd for d, dd in zip(d_all, delta_d_all)), Fraction(0)) / n
    + (n + 4) * u32 * (var + eps)
  )
  delta_std = delta_ve / (2 * std) + 5 * u32 * std
  std_lo = max(std - delta_std, Fraction(1, 512))
  d_i = d_all[idx]
  dd_i = delta_d_all[idx]
  w_i = (d_i / std) * scales[idx]
  delta_q_i = (dd_i * std + abs(d_i) * delta_std) / (std * std_lo) + u32 * (abs(d_i) + dd_i) / std_lo
  delta_w_i = abs(scales[idx]) * delta_q_i + u32 * (abs(w_i) + abs(scales[idx]) * delta_q_i)
  delta_y_f32 = delta_w_i + u32 * (abs(w_i) + delta_w_i + abs(shifts[idx]))
  half_ulp_bf16 = Fraction(2) ** (
    _floor_log2_frac(max(abs(exact_lane) + delta_y_f32, abs(got_lane), Fraction(2) ** -126)) - 8
  )
  return delta_y_f32 + half_ulp_bf16 + Fraction(1, 1 << 133)


def math_sanity_check(
  family: str,
  variant: str,
  tensors: Mapping[str, Sequence[int]],
  output_values: Sequence[int],
  *,
  max_abs_error: Fraction = Fraction(1, 256),
) -> Fraction:
  """Verify Layer (b) math sanity; returns worst absolute rational error across all lanes."""
  check_input_domain(family, tensors)
  got = [_bf16_to_frac(b) for b in output_values]
  if family in ("softmax", "softmax_online"):
    exact = exact_softmax_rational(tensors["X"])
    worst = max((abs(g - e) for g, e in zip(got, exact, strict=True)), default=Fraction(0))
    if worst > max_abs_error:
      raise ScenarioError(
        "APPROX_BOUND_EXCEEDED",
        (
          f"{family}/{variant}: worst abs error {_format_rational_9dp(worst)} "
          f"exceeds sealed bound {_format_rational_9dp(max_abs_error)}"
        ),
      )
    return worst
  if family == "norm":
    n = len(tensors["X"])
    xs = [_bf16_to_frac(v) for v in tensors["X"]]
    scales = [_bf16_to_frac(v) for v in tensors["B"][:n]]
    shifts = [_bf16_to_frac(v) for v in tensors["B"][n:]]
    exact = exact_norm_rational(tensors["X"], tensors["B"])
    worst = Fraction(0)
    for idx, (g, e) in enumerate(zip(got, exact, strict=True)):
      err = abs(g - e)
      worst = max(worst, err)
      if variant == "full":
        if err != 0:
          raise ScenarioError(
            "NORM_EXACT_CASE_VIOLATED",
            f"norm[{idx}]: got={_format_rational_9dp(g)} != exact={_format_rational_9dp(e)}",
          )
      else:
        bound = norm_fp32_bf16_forward_bound(xs, scales, shifts, idx, e, g)
        if err > bound:
          raise ScenarioError(
            "NORM_BOUND_EXCEEDED",
            f"norm_tail[{idx}]: err={_format_rational_9dp(err)} > bound={_format_rational_9dp(bound)}",
          )
    return worst
  raise ScenarioError("UNKNOWN_FAMILY", family)


# ---------------------------------------------------------------------------
# scenario document: canonical build, strict validation, pin re-derivation
# ---------------------------------------------------------------------------
def _input_count(family: str, binding: str, n: int) -> int:
  if family == "norm" and binding == "B":
    return 2 * n
  return n


def _binding_window(family: str, binding: str, n: int) -> int:
  if binding == "Y":
    return 2 * n
  return 2 * _input_count(family, binding, n)


def build_case_document(replay: CaseReplay) -> dict[str, Any]:
  family, n = replay.family, replay.n
  binary = family == "norm"
  inputs = []
  for spec in replay.inputs:
    block_values = spec.elements()
    blob = bf16_bytes(block_values)
    why_by_index = dict(spec.why)
    inputs.append(
      {
        "binding": spec.binding,
        "generator": INPUT_GENERATOR,
        "seed": spec.seed,
        "count": spec.count,
        "logical_shape": [2, n] if (family == "norm" and spec.binding == "B") else [n],
        "storage": "row_major",
        "bytes": len(blob),
        "sha256": _sha256_hex(blob),
        "pinned": [{"index": i, "bits": f"{bits:04x}", "why": why_by_index[i]} for i, bits in spec.pinned],
      }
    )
  bases = {"X": X_BASE, "B": B_BASE, "Y": Y_BASE}
  names = ["X", "B", "Y"] if binary else ["X", "Y"]
  bindings = {
    name: {
      "base_iova": bases[name],
      "window_bytes": _binding_window(family, name, n),
      "permissions": "w" if name == "Y" else "r",
    }
    for name in names
  }
  out_bytes = replay.output_bytes
  out_offset = FRAME_OUT_BINARY if binary else FRAME_OUT_UNARY
  case_doc: dict[str, Any] = {
    "name": replay.name,
    "family": family,
    "variant": replay.variant,
    "kernel": replay.kernel,
    "launch": {"slot": "A"},
    "package_dir": package_dir_for(family, replay.variant),
    "equation": EQUATIONS[family],
    "reduction_bounds": dict(REDUCTION_BOUNDS_BY_FAMILY[family]),
    "n": n,
    "blocking": {"frm": FRM_RNE, "vl": n, "state_window": STATE_WINDOW},
    "bindings": bindings,
    "frame": {
      "in0_offset": FRAME_IN0,
      "in1_offset": FRAME_IN1 if binary else None,
      "out_offset": out_offset,
      "scratch_offset": out_offset + 1024,
      "scratch_bytes": SCRATCH_BYTES[family],
    },
    "input": {"blocks": inputs},
    "expect": {
      "outcome": "pass",
      "output": {"binding": "Y", "bytes": len(out_bytes), "sha256": replay.output_sha256},
      "rvv_flags_delta": dict(sorted(replay.rvv_flags_breakdown.items())),
      "witness": dict(sorted(witness_for(family, n).items())),
    },
  }
  if family in ("softmax", "softmax_online"):
    case_doc["approximation"] = dict(APPROXIMATION)
  return case_doc


def build_scenario_document() -> dict[str, Any]:
  cases = []
  expected = {}
  for case in CASE_TABLE:
    replay = replay_case(case)
    cases.append(build_case_document(replay))
    expected[replay.name] = {
      "schema": EXPECTED_SCHEMA,
      "output_bf16_hex": replay.output_bytes.hex(),
      "rvv_flags_delta": replay.rvv_flags_delta,
    }
  return {
    "schema": SCENARIO_SCHEMA,
    "name": SCENARIO_NAME,
    "oracle": {
      "module": "hardware/coral_nexus/verification/oracle/softmax_norm_scenarios.py",
      "entry": "oracle_main w5softmax",
      "numeric_profile": NUMERIC_PROFILE,
      "generator": INPUT_GENERATOR,
    },
    "package_root": DEFAULT_PACKAGE_ROOT,
    "expected_blob": expected,
    "cases": cases,
    "budget": {"max_cycles": 4000000},
  }


_TOP_KEYS = {"schema", "name", "oracle", "package_root", "expected_blob", "cases", "budget"}
_CASE_KEYS_BASE = {
  "name",
  "family",
  "variant",
  "kernel",
  "launch",
  "package_dir",
  "equation",
  "reduction_bounds",
  "n",
  "blocking",
  "bindings",
  "frame",
  "input",
  "expect",
}
_BLOCK_KEYS = {
  "binding",
  "generator",
  "seed",
  "count",
  "logical_shape",
  "storage",
  "bytes",
  "sha256",
  "pinned",
}


def plan_from_case(case: Mapping[str, Any]) -> dict[str, Any]:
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
  n = case.get("n")
  if n != family_n(family, variant):
    raise ScenarioError("BAD_N", f"{name}: n={n!r}")
  specs = []
  for block in case["input"]["blocks"]:
    pinned = tuple(sorted((int(cell["index"]), int(cell["bits"], 16)) for cell in block.get("pinned", ())))
    why = tuple(sorted((int(cell["index"]), str(cell["why"])) for cell in block.get("pinned", ())))
    specs.append(
      InputSpec(
        binding=str(block["binding"]),
        seed=int(block.get("seed", 0)),
        count=int(block["count"]),
        pinned=pinned,
        why=why,
      )
    )
  return {
    "name": name,
    "family": family,
    "variant": variant,
    "kernel": case.get("kernel", ""),
    "n": n,
    "inputs": tuple(specs),
  }


def validate_scenario(document: Any) -> list[dict[str, Any]]:
  if not isinstance(document, dict):
    raise ScenarioError("BAD_DOCUMENT", type(document).__name__)
  unknown = set(document) - _TOP_KEYS
  if unknown:
    raise ScenarioError("UNKNOWN_FIELD", f"${sorted(unknown)}")
  if document.get("schema") != SCENARIO_SCHEMA:
    raise ScenarioError("BAD_SCHEMA", repr(document.get("schema")))
  if document.get("name") != SCENARIO_NAME:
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
  plans: list[dict[str, Any]] = []
  seen: set[str] = set()
  for index, case in enumerate(cases):
    if not isinstance(case, dict):
      raise ScenarioError("BAD_CASE", f"$cases[{index}]")
    family = case.get("family")
    allowed = _CASE_KEYS_BASE | ({"approximation"} if family in ("softmax", "softmax_online") else set())
    unknown = set(case) - allowed
    if unknown:
      raise ScenarioError("UNKNOWN_FIELD", f"$cases[{index}].{sorted(unknown)}")
    if not isinstance(case.get("launch"), dict) or set(case["launch"]) != {"slot"}:
      raise ScenarioError("BAD_LAUNCH", f"$cases[{index}].launch")
    if case["launch"]["slot"] not in ("A", "B"):
      raise ScenarioError("BAD_SLOT", repr(case["launch"]["slot"]))
    want_dir = package_dir_for(str(family), str(case.get("variant")))
    if case.get("package_dir") != want_dir:
      raise ScenarioError("BAD_PACKAGE_DIR", f"$cases[{index}].package_dir")
    if case.get("equation") != EQUATIONS.get(str(family)):
      raise ScenarioError("EQUATION_DRIFT", f"$cases[{index}].equation")
    if case.get("reduction_bounds") != REDUCTION_BOUNDS_BY_FAMILY.get(str(family)):
      raise ScenarioError("REDUCTION_BOUNDS_DRIFT", f"$cases[{index}].reduction_bounds")
    if family in ("softmax", "softmax_online") and case.get("approximation") != APPROXIMATION:
      raise ScenarioError("APPROXIMATION_DRIFT", f"$cases[{index}].approximation")
    blocking = case.get("blocking")
    if not isinstance(blocking, dict) or set(blocking) != {"frm", "vl", "state_window"}:
      raise ScenarioError("BAD_BLOCKING", f"$cases[{index}].blocking")
    if (
      blocking["frm"] != FRM_RNE
      or blocking["vl"] != case.get("n")
      or blocking["state_window"] != STATE_WINDOW
    ):
      raise ScenarioError("BAD_BLOCKING_VALUES", f"$cases[{index}].blocking")
    plan = plan_from_case(case)
    if plan["name"] in seen:
      raise ScenarioError("DUPLICATE_CASE", plan["name"])
    seen.add(plan["name"])
    _validate_case_geometry(index, case, plan)
    plans.append(plan)
  want = {f"{fam}" for fam in FAMILIES} | {f"{fam}_tail" for fam in FAMILIES}
  if seen != want:
    raise ScenarioError("MISSING_CASES", str(sorted(want - seen)))
  return plans


def _validate_case_geometry(index: int, case: Mapping[str, Any], plan: Mapping[str, Any]) -> None:
  path = f"$cases[{index}]"
  family, n = plan["family"], plan["n"]
  binary = family == "norm"
  bindings = case.get("bindings")
  want_names = ["X", "B", "Y"] if binary else ["X", "Y"]
  if not isinstance(bindings, dict) or sorted(bindings) != sorted(want_names):
    raise ScenarioError("BAD_BINDINGS", f"{path}.bindings")
  for name, spec in bindings.items():
    if not isinstance(spec, dict) or set(spec) != {"base_iova", "window_bytes", "permissions"}:
      raise ScenarioError("BAD_BINDING", f"{path}.bindings.{name}")
    want_base = {"X": X_BASE, "B": B_BASE, "Y": Y_BASE}[name]
    if spec["base_iova"] != want_base:
      raise ScenarioError("BAD_BASE_IOVA", f"{path}.bindings.{name}.base_iova")
    if spec["window_bytes"] != _binding_window(family, name, n):
      raise ScenarioError("WINDOW_NOT_LOGICAL", f"{path}.bindings.{name}")
    if spec["permissions"] != ("w" if name == "Y" else "r"):
      raise ScenarioError("BAD_PERMISSION", f"{path}.bindings.{name}.permissions")
  blocks = case.get("input")
  if not isinstance(blocks, dict) or not isinstance(blocks.get("blocks"), list) or not blocks["blocks"]:
    raise ScenarioError("BAD_INPUT_BLOCKS", f"{path}.input.blocks")
  for j, block in enumerate(blocks["blocks"]):
    if not isinstance(block, dict) or set(block) != _BLOCK_KEYS:
      raise ScenarioError("BAD_INPUT_BLOCK", f"{path}.input.blocks[{j}]")
    bpath = f"{path}.input.blocks[{j}]"
    name = block["binding"]
    if name not in bindings or "r" not in bindings[name]["permissions"]:
      raise ScenarioError("UNBOUND_INPUT", f"{bpath}.binding {name!r}")
    count = block["count"]
    if not isinstance(count, int) or count != _input_count(family, name, n):
      raise ScenarioError("BAD_COUNT", f"{bpath}.count")
    if block["bytes"] != count * 2 or bindings[name]["window_bytes"] != count * 2:
      raise ScenarioError("INPUT_SIZE_MISMATCH", bpath)
    _hex64(block["sha256"])
  frame = case.get("frame")
  out_offset = FRAME_OUT_BINARY if binary else FRAME_OUT_UNARY
  want_frame = {
    "in0_offset": FRAME_IN0,
    "in1_offset": FRAME_IN1 if binary else None,
    "out_offset": out_offset,
    "scratch_offset": out_offset + 1024,
    "scratch_bytes": SCRATCH_BYTES[family],
  }
  if frame != want_frame:
    raise ScenarioError("BAD_FRAME_LAYOUT", f"{path}.frame")
  expect = case.get("expect")
  if not isinstance(expect, dict) or set(expect) != {"outcome", "output", "rvv_flags_delta", "witness"}:
    raise ScenarioError("BAD_EXPECT", f"{path}.expect")
  if expect["outcome"] != "pass":
    raise ScenarioError("BAD_OUTCOME", f"{path}.expect.outcome")
  out = expect["output"]
  if not isinstance(out, dict) or set(out) != {"binding", "bytes", "sha256"}:
    raise ScenarioError("BAD_EXPECT_OUTPUT", f"{path}.expect.output")
  if out["binding"] != "Y" or out["bytes"] != 2 * n:
    raise ScenarioError("OUTPUT_SIZE_MISMATCH", f"{path}.expect.output")
  _hex64(out["sha256"])
  flags = expect["rvv_flags_delta"]
  if (
    not isinstance(flags, dict)
    or set(flags) != {"dz", "nv", "nx", "of", "uf"}
    or any(v not in (0, 1) for v in flags.values())
  ):
    raise ScenarioError("BAD_FLAGS", f"{path}.expect.rvv_flags_delta")
  witness = expect["witness"]
  if (
    not isinstance(witness, dict)
    or not witness
    or any(not isinstance(v, int) or v < 0 for v in witness.values())
  ):
    raise ScenarioError("BAD_WITNESS", f"{path}.expect.witness")


def _format_rational_9dp(value: Fraction) -> str:
  """Format a non-negative rational in pure integer math (exact '0' or 9-digit fixed-point)."""
  if value == 0:
    return "0"
  scaled = (value.numerator * 1_000_000_000) // value.denominator
  return f"{scaled // 1_000_000_000}.{scaled % 1_000_000_000:09d}"


def check_scenario_pins(document: Mapping[str, Any]) -> dict[str, Any]:
  """Re-derive every case through BOTH ISA bitwise replay and exact rational math sanity."""
  plans = validate_scenario(document)
  by_name = {case["name"]: case for case in document["cases"]}
  expected_blob = document.get("expected_blob")
  if not isinstance(expected_blob, dict) or set(expected_blob) != {p["name"] for p in plans}:
    raise ScenarioError("BAD_EXPECTED_BLOB", "expected_blob must carry exactly the six cases")
  report: dict[str, Any] = {"schema": "cn_w5softmax_pincheck/v1", "cases": {}}
  for plan in plans:
    case = by_name[plan["name"]]
    replay = replay_case(plan)
    tensors = {spec.binding: spec.elements() for spec in plan["inputs"]}
    input_digests = {b.binding: _sha256_hex(bf16_bytes(tensors[b.binding])) for b in replay.inputs}
    for block_doc in case["input"]["blocks"]:
      if block_doc["sha256"] != input_digests[block_doc["binding"]]:
        raise ScenarioError("INPUT_PIN_MISMATCH", f"{replay.name}.{block_doc['binding']}")
    check_input_domain(plan["family"], tensors, case["reduction_bounds"]["domain"])
    expect = case["expect"]
    if expect["output"]["sha256"] != replay.output_sha256:
      raise ScenarioError("OUTPUT_PIN_MISMATCH", replay.name)
    if expect["rvv_flags_delta"] != dict(sorted(replay.rvv_flags_breakdown.items())):
      raise ScenarioError("RVV_FLAGS_PIN_MISMATCH", replay.name)
    if expect["witness"] != dict(sorted(witness_for(plan["family"], replay.n).items())):
      raise ScenarioError("WITNESS_PIN_MISMATCH", replay.name)
    blob = expected_blob[replay.name]
    if not isinstance(blob, dict) or blob.get("schema") != EXPECTED_SCHEMA:
      raise ScenarioError("BAD_EXPECTED_ENTRY", replay.name)
    if blob.get("output_bf16_hex") != replay.output_bytes.hex():
      raise ScenarioError("EXPECTED_BYTES_MISMATCH", replay.name)
    if blob.get("rvv_flags_delta") != replay.rvv_flags_delta:
      raise ScenarioError("EXPECTED_FLAGS_MISMATCH", replay.name)
    approx_bound = Fraction(
      APPROXIMATION["max_abs_error"]["numerator"], APPROXIMATION["max_abs_error"]["denominator"]
    )
    worst = math_sanity_check(
      plan["family"], plan["variant"], tensors, replay.output_values, max_abs_error=approx_bound
    )
    report["cases"][replay.name] = {
      "inputs": input_digests,
      "output_sha256": replay.output_sha256,
      "rvv_flags_delta": replay.rvv_flags_delta,
      "math_sanity_worst_abs_error": _format_rational_9dp(worst),
    }
  return report


# ---------------------------------------------------------------------------
# cosim driver entry: one scenario file -> six ready-to-run expected cases
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class BindingSpec:
  name: str
  base_iova: int
  size_bytes: int
  permissions: str


@dataclass(frozen=True)
class CosimCase:
  name: str
  family: str
  variant: str
  kernel: str
  n: int
  launch_slot: str
  package_root: str
  package_dir: str
  equation: str
  bindings: tuple[BindingSpec, ...]
  frame: dict[str, Any]
  table_source: dict[str, Any] | None
  approximation: dict[str, Any] | None
  reduction_bounds: dict[str, Any]
  input_bytes: dict[str, bytes]
  output_binding: str
  expected_output_bytes: bytes
  rvv_flags_delta: int
  rvv_flags_breakdown: dict[str, int]
  witness: dict[str, int]
  max_cycles: int


def load_cases(scenario_path: Path | str) -> tuple[CosimCase, ...]:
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
      BindingSpec(name, spec["base_iova"], spec["window_bytes"], spec["permissions"])
      for name, spec in case["bindings"].items()
    )
    inputs: dict[str, bytes] = {}
    plan = plan_from_case(case)
    for block in case["input"]["blocks"]:
      spec = next(s for s in plan["inputs"] if s.binding == block["binding"])
      blob = bf16_bytes(spec.elements())
      if hashlib.sha256(blob).hexdigest() != block["sha256"] or len(blob) != block["bytes"]:
        raise ScenarioError("INPUT_REGENERATION_MISMATCH", f"{case['name']}.{block['binding']}")
      inputs[block["binding"]] = blob
    out_blob = bytes.fromhex(blob_by_case[case["name"]]["output_bf16_hex"])
    expect = case["expect"]
    if len(out_blob) != expect["output"]["bytes"] or _sha256_hex(out_blob) != expect["output"]["sha256"]:
      raise ScenarioError("OUTPUT_BLOB_MISMATCH", case["name"])
    cases.append(
      CosimCase(
        name=case["name"],
        family=case["family"],
        variant=case["variant"],
        kernel=case["kernel"],
        n=case["n"],
        launch_slot=case["launch"]["slot"],
        package_root=package_root,
        package_dir=case["package_dir"],
        equation=case["equation"],
        bindings=bindings,
        frame=dict(case["frame"]),
        table_source=None,
        approximation=dict(case["approximation"]) if "approximation" in case else None,
        reduction_bounds=dict(case["reduction_bounds"]),
        input_bytes=inputs,
        output_binding=expect["output"]["binding"],
        expected_output_bytes=out_blob,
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
        rvv_flags_breakdown=dict(expect["rvv_flags_delta"]),
        witness=dict(expect["witness"]),
        max_cycles=max_cycles,
      )
    )
  return tuple(cases)


def package_json_path(case: CosimCase) -> Path:
  return Path(case.package_root) / case.package_dir / case.launch_slot / "package.json"


def write_scenario_files(scenario_path: Path, *, indent: int = 2) -> dict[str, Any]:
  import yaml

  document = build_scenario_document()
  report = check_scenario_pins(document)
  header = (
    "# C050 / W5 softmax, online softmax & LayerNorm kernel smoke contract (six cases: three\n"
    "# families x full(N=16)/_tail(N=13)).\n"
    "# ORACLE-PRODUCED EXPECTATIONS, NOT RUN EVIDENCE: every input block, expected output byte,\n"
    "# RVV IEEE flags delta and math-sanity bound below is re-derived by the independent C047/C050\n"
    "# pure-integer/Fraction oracle (hardware/.../oracle/softmax_norm_scenarios.py; zero float,\n"
    "# zero libm, never reads DUT RTL). A PASS exists only as a run-level seal written by cn cosim\n"
    "# against real Tiles; this file never claims one.\n"
    "# Binding windows are the EXACT logical extents; package_root is not a pin (the official run\n"
    "# copies this file with a new archive root).\n"
    "# Regenerate byte-identically: python oracle_main.py w5softmax --write --scenario <this path>.\n"
  )
  scenario_path.parent.mkdir(parents=True, exist_ok=True)
  scenario_path.write_text(
    header + yaml.safe_dump(document, sort_keys=False, default_flow_style=False, width=100, indent=indent),
    encoding="utf-8",
  )
  return report


__all__ = [
  "APPROXIMATION",
  "B_BASE",
  "CASE_TABLE",
  "DEFAULT_PACKAGE_ROOT",
  "EQUATIONS",
  "EXPECTED_SCHEMA",
  "FAMILIES",
  "INPUT_GENERATOR",
  "MAX_SEQUENCE_LEN",
  "NUMERIC_PROFILE",
  "N_FULL",
  "N_TAIL",
  "REDUCTION_BOUNDS_BY_FAMILY",
  "SCENARIO_NAME",
  "SCENARIO_SCHEMA",
  "SCRATCH_BYTES",
  "STATE_WINDOW",
  "X_BASE",
  "Y_BASE",
  "BindingSpec",
  "CaseReplay",
  "CosimCase",
  "InputSpec",
  "ScenarioError",
  "bf16_bytes",
  "build_case_document",
  "build_scenario_document",
  "check_input_domain",
  "check_scenario_pins",
  "exact_exp_rational",
  "exact_isqrt_rational",
  "exact_norm_rational",
  "exact_softmax_rational",
  "exp_approx_fp32",
  "family_n",
  "load_cases",
  "math_sanity_check",
  "norm_fp32_bf16_forward_bound",
  "package_dir_for",
  "package_json_path",
  "plan_from_case",
  "replay_case",
  "validate_scenario",
  "witness_for",
  "write_scenario_files",
]
