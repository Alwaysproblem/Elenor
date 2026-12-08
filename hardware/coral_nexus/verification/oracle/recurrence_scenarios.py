"""C051 / W5 bounded scan & recurrence state RVV scenarios: pure-integer/Fraction oracle producer.

Families (each one ``full`` (N=8) and one ``_tail`` (N=5) variant = four sealed cases):

  recurrence  (T=8, max_steps=8, state_window=8):
              Y[t,i] = narrow_rne(recurrence_fma_rne(s_init_f32, B[0:t+1,i], X[0:t+1,i]))
              S_{-1}[i] = +0.0; S_t[i] = fma_rne(widen(B[t,i]), S_{t-1}[i], widen(X[t,i]));
              Y[t,i] = narrow_rne(S_t[i]), fp_ops_per_step = {vfmacc.vv: 1, vfncvtbf16.f.f.w: 1}
  scan        (T=16, max_steps=16, state_window=8, reassociation=forbidden):
              Y[t,i] = narrow_rne(scan_add_rne(s_init_f32, X[0:t+1,i]))
              S_{-1}[i] = +0.0; S_t[i] = fadd_rne(S_{t-1}[i], widen(X[t,i]));
              Y[t,i] = narrow_rne(S_t[i]), fp_ops_per_step = {vfadd.vv: 1, vfncvtbf16.f.f.w: 1}

Verification layers (C051 / W5-03):
  (a) ISA bitwise replay: replays the exact sealed RVV instruction order through C047 pure-integer
      bitwise oracles (`bitwise_rvv_fp32.vfmacc_vv`, `vfadd_vv`, `vfncvtbf16_f_f_w`) to emit exact
      expected output bytes, RVV IEEE `fflags` ledger, and exact per-op retire witnesses.
  (b) Equation & math sanity layer: pure-integer / `fractions.Fraction` exact step-by-step state
      evolution verifies:
        - all inputs are finite BF16 within `recurrence_bounds.domain` (`check_input_domain`);
        - output states match the declared step-by-step RNE equation (`output_state == eq(inputs)`);
        - `scan_prefix` (16x8 full, 128 cells) achieves exact zero rational error (err == 0) across
          all 128 output states while distinguishing from KV byte-copy (`Y != X`);
        - all four cases satisfy first-principles IEEE-754 FP32 recurrence + BF16 RNE forward
          rounding bounds (`recurrence_fp32_bf16_forward_bound`).

Invariants:
  - Pure Python integer / `fractions.Fraction` math ONLY; ZERO `float`, `numpy`, or `libm`.
  - NEVER reads DUT RTL sources and NEVER grades a DUT run (expectation producer only).
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Any

import bitwise_rvv_fp32 as rvv_fp32
import vme_kernel_scenarios as _w5vme
from bitwise_bf16_f32 import bf16_to_fp32_bits, decode_bf16
from bitwise_scalar import FLAG_DZ, FLAG_NV, FLAG_NX, FLAG_OF, FLAG_UF, FRM_RNE

SCENARIO_SCHEMA = "cn_w5_recurrence_kernel_smoke/v1"
EXPECTED_SCHEMA = "cn_w5_recurrence_expected/v1"
INPUT_GENERATOR = "cn_w5_recurrence_input/v1"
NUMERIC_PROFILE = "w3_bf16_fp32_rod_v1"
SCENARIO_NAME = "w5_recurrence_smoke"
DEFAULT_PACKAGE_ROOT = "out/coral_nexus/C051/packages"

N_FULL = 8
N_TAIL = 5
STATE_WINDOW = 8
STEPS_BY_FAMILY: dict[str, int] = {"recurrence": 8, "scan": 16}
RVV_FFLAGS_MASK = FLAG_NV | FLAG_DZ | FLAG_OF | FLAG_UF | FLAG_NX

FAMILIES = ("recurrence", "scan")

SCRATCH_BYTES: dict[str, int] = {
  "recurrence": 544,
  "scan": 544,
}

EQUATIONS: dict[str, str] = {
  "recurrence": "Y[t,i] = narrow_rne(recurrence_fma_rne(s_init_f32, B[0:t+1,i], X[0:t+1,i]))",
  "scan": "Y[t,i] = narrow_rne(scan_add_rne(s_init_f32, X[0:t+1,i]))",
}

RECURRENCE_BOUNDS_BY_FAMILY: dict[str, dict[str, Any]] = {
  "recurrence": {
    "max_steps": 8,
    "state_window": STATE_WINDOW,
    "reassociation": "forbidden",
    "domain": {
      "x_min_bf16_hex": "c280",
      "x_max_bf16_hex": "4280",
      "alpha_min_bf16_hex": "bf80",
      "alpha_max_bf16_hex": "3f80",
    },
    "initial_state": {"state_f32_hex": "00000000"},
    "fp_ops_per_step": {"vfmacc.vv": 1, "vfncvtbf16.f.f.w": 1},
  },
  "scan": {
    "max_steps": 16,
    "state_window": STATE_WINDOW,
    "reassociation": "forbidden",
    "domain": {"x_min_bf16_hex": "c380", "x_max_bf16_hex": "4380"},
    "initial_state": {"state_f32_hex": "00000000"},
    "fp_ops_per_step": {"vfadd.vv": 1, "vfncvtbf16.f.f.w": 1},
  },
}

X_BASE = 0x100000
B_BASE = 0x120000
Y_BASE = 0x200000
FRAME_IN0 = 0
FRAME_IN1 = 1024
FRAME_OUT_UNARY = 1024
FRAME_OUT_BINARY = 2048


class ScenarioError(Exception):
  """Coded failure for an invalid cn_w5_recurrence_kernel_smoke/v1 document or plan."""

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
  stem = "recurrence_kv" if family == "recurrence" else "scan_prefix"
  return stem if variant == "full" else f"{stem}_tail"


def case_name_for(family: str, variant: str) -> str:
  return package_dir_for(family, variant)


def kernel_id_for(family: str, variant: str) -> str:
  base = "K-RVV-RECURRENCE" if family == "recurrence" else "K-RVV-SCAN"
  return base if variant == "full" else f"{base}-TAIL"


def family_n(family: str, variant: str) -> int:
  del family
  return N_FULL if variant == "full" else N_TAIL


def family_steps(family: str) -> int:
  return STEPS_BY_FAMILY[family]


def witness_for(family: str, steps: int) -> dict[str, int]:
  """Exact retired key-op instruction counts per family (decode_form authority)."""
  if family == "recurrence":
    table = {
      "vfmacc.vv": steps,
      "vfncvtbf16.f.f.w": steps,
      "vle32.v": 1 + 2 * steps,
      "vse16.v": steps,
    }
  elif family == "scan":
    table = {
      "vfadd.vv": steps,
      "vfncvtbf16.f.f.w": steps,
      "vle32.v": 1 + steps,
      "vse16.v": steps,
    }
  else:
    raise ScenarioError("UNKNOWN_FAMILY", family)
  return dict(sorted(table.items()))


# ---------------------------------------------------------------------------
# rational helpers (pure int / Fraction, zero float)
# ---------------------------------------------------------------------------
def bf16_bits_to_rational(bits: int) -> Fraction:
  kind, _sign, val = decode_bf16(bits)
  if kind in ("snan", "qnan", "inf") or val is None:
    raise ScenarioError("NON_FINITE_BF16", f"0x{bits:04x}")
  return val


def _bf16_from_quarter_int(q: int) -> int:
  """Encode exact signed dyadic integer multiple of 1/4 (|q| <= 255) into BF16 u16."""
  if q == 0:
    return 0x0000
  sign = 1 if q < 0 else 0
  mag = -q if q < 0 else q
  msb = mag.bit_length() - 1
  # value = mag * 2^-2 = (mag / 2^msb) * 2^(msb - 2)
  exp = (msb - 2) + 127
  if msb <= 7:
    mant = (mag << (7 - msb)) & 0x7F
  else:
    shift = msb - 7
    if mag & ((1 << shift) - 1):
      raise ValueError(f"quarter-int {q} is not exact in BF16")
    mant = (mag >> shift) & 0x7F
  return (sign << 15) | (exp << 7) | mant


def _in_domain_lcg_bf16(seed: int, count: int, *, alpha_scale: bool = False) -> list[int]:
  """Generate deterministic finite BF16 values strictly inside the family domain.

  Uses pure integer arithmetic (zero float): for X values, uses small dyadic fractions in
  [-4.0, +4.0]; for alpha values, uses dyadic fractions in [-7/8, +7/8] (strictly within [-1, 1]).
  """
  raw = _w5vme.generate_bf16_tensor(seed, count)
  out: list[int] = []
  for idx, bits in enumerate(raw):
    # Mix bits deterministically to a small signed integer without leaving the declared domain.
    code = ((bits * 37 + idx * 17 + seed) & 0x1F) - 16  # [-16, +15]
    if alpha_scale:
      # Map to [-7/8, +7/8] in 1/8 steps: exact BF16 in [-0.875, +0.875]
      step = ((code + 16) % 15) - 7  # [-7, +7]
      if step == 0:
        out.append(0x0000)
      else:
        sign = 1 if step < 0 else 0
        mag = -step if step < 0 else step
        msb = mag.bit_length() - 1
        exp = (msb - 3) + 127
        mant = (mag << (7 - msb)) & 0x7F
        out.append((sign << 15) | (exp << 7) | mant)
    else:
      # Map to [-4.0, +3.75] in 1/4 steps plus odd-precision BF16 values for non-trivial NX
      if idx % 3 == 0:
        # 1 + (1..15)/128 with sign: tests rounding and NX accumulation
        sign = 1 if (code < 0) else 0
        frac = ((abs(code) % 15) + 1) & 0x7F
        exp = 127 + (idx % 3) - 1  # exponents -1, 0, +1 -> [0.5, 4.0)
        out.append((sign << 15) | (exp << 7) | frac)
      else:
        out.append(_bf16_from_quarter_int(code))
  return out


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


def _pin_all(
  values: Sequence[int], reason: str
) -> tuple[tuple[tuple[int, int], ...], tuple[tuple[int, str], ...]]:
  return (
    tuple((i, v) for i, v in enumerate(values)),
    tuple((i, reason) for i in range(len(values))),
  )


def _build_recurrence_full_inputs() -> tuple[list[int], list[int]]:
  """T=8, N=8 inputs with pinned distinguishing lanes 0..2 and deterministic in-domain lanes 3..7."""
  t_steps, n = 8, 8
  x_vals = _in_domain_lcg_bf16(0x5101, t_steps * n, alpha_scale=False)
  b_vals = _in_domain_lcg_bf16(0x5102, t_steps * n, alpha_scale=True)
  # Lane 0: exact dyadic geometric series alpha=0.5 (0x3f00), x=1.0 (0x3f80) -> S_7 = 255/128 (0x3fff)
  for t in range(t_steps):
    x_vals[t * n + 0] = 0x3F80
    b_vals[t * n + 0] = 0x3F00
  # Lane 1: FMA-vs-unfused AND full-FP32-state distinguishing trajectory:
  #   t=0: alpha=0.0, x=1.0            -> S_0 = 1.0 (0x3f800000)
  #   t=1: alpha=1.0, x=2^-23 (0x3400) -> S_1 = 1 + 2^-23 (0x3f800001)
  #   t=2: alpha=1+2^-7 (0x3f81), x=-(1+2^-7) (0xbf81)
  #        fused fma_rne  -> (1+2^-7)*2^-23 = 0x34010000 -> BF16 0x3401
  #        unfused mul+add -> 0x34000000 -> BF16 0x3400
  #        BF16-truncated S_1 -> +0.0 -> BF16 0x0000
  #        KV byte-copy -> X[2,1] = 0xbf81
  # Note: alpha=1+2^-7 would exceed |alpha|<=1.0; use alpha=0.5+2^-8 (0x3f01) and x=-(0.5+2^-8) (0xbf01)!
  # Wait: check alpha=0.5+2^-8 = (1+2^-7)*2^-1 (0x3f01 <= 1.0!), x=-(0.5+2^-8) (0xbf01):
  #   exact prod = (1+2^-7)*2^-1 * (1+2^-23) = 2^-1 * (1 + 2^-7 + 2^-23 + 2^-30)
  #   fused fma_rne  -> (1+2^-7)*2^-24 = 0x33810000 -> BF16 0x3381!
  #   unfused mul+add -> 2^-24 = 0x33800000 -> BF16 0x3380!
  #   BF16-truncated S_1 -> 0x0000!
  #   KV byte-copy -> 0xbf01!
  #   AND |alpha| = 0.50390625 <= 1.0 (strictly inside domain [-1.0, +1.0])!
  lane1_x = [0x3F80, 0x3400, 0xBF01, 0x3F80, 0xBF00, 0x4000, 0x3E80, 0xBF80]
  lane1_b = [0x0000, 0x3F80, 0x3F01, 0x3F00, 0x3F00, 0xBF00, 0x3E80, 0x3F00]
  for t in range(t_steps):
    x_vals[t * n + 1] = lane1_x[t]
    b_vals[t * n + 1] = lane1_b[t]
  # Lane 2: alternating-sign damping alpha=-0.5 (0xbf00), x=2.0 (0x4000)
  for t in range(t_steps):
    x_vals[t * n + 2] = 0x4000
    b_vals[t * n + 2] = 0xBF00
  return x_vals, b_vals


def _build_recurrence_tail_inputs() -> tuple[list[int], list[int]]:
  """T=8, N=5 tail inputs with zero-gate reset, FMA lane, and sub-row store coverage."""
  t_steps, n = 8, 5
  x_vals = _in_domain_lcg_bf16(0x5111, t_steps * n, alpha_scale=False)
  b_vals = _in_domain_lcg_bf16(0x5112, t_steps * n, alpha_scale=True)
  # Lane 0: zero-gate reset at t=4 (alpha=0 resets state cleanly to x_4)
  for t in range(t_steps):
    x_vals[t * n + 0] = 0x3F80 if t < 4 else 0x4040  # 1.0 then 3.0
    b_vals[t * n + 0] = 0x0000 if t == 4 else 0x3F00  # reset at t=4, else 0.5
  # Lane 1: same in-domain fused-FMA distinguishing trajectory
  lane1_x = [0x3F80, 0x3400, 0xBF01, 0x4000, 0xBF80, 0x3F00, 0x4020, 0xBE80]
  lane1_b = [0x0000, 0x3F80, 0x3F01, 0x3F00, 0xBF00, 0x3F00, 0x3E80, 0x3F00]
  for t in range(t_steps):
    x_vals[t * n + 1] = lane1_x[t]
    b_vals[t * n + 1] = lane1_b[t]
  return x_vals, b_vals


def _build_scan_full_inputs() -> list[int]:
  """T=16, N=8 exact zero-error positive case: every partial sum is exact in BF16 (err == 0)."""
  t_steps, n = 16, 8
  # Signed quarter-integers in [-6, +6] (-1.5 .. +1.5) over 16 steps => |partial_sum| <= 24.0
  # Every partial sum is a multiple of 1/4 with |m| <= 96 <= 255 -> 100% exact in FP32 AND BF16!
  pattern = [1, 2, -1, 3, 2, -2, 4, -1, 3, -3, 2, 1, -2, 4, -1, 2]
  x_vals: list[int] = []
  for t in range(t_steps):
    for i in range(n):
      # Vary per lane so every lane has a distinct non-trivial trajectory with non-zero steps
      q = pattern[(t + i) % len(pattern)] + (1 if (i % 2 == 0 and t % 4 == 0) else 0)
      if q == 0:
        q = 1
      x_vals.append(_bf16_from_quarter_int(q))
  return x_vals


def _build_scan_tail_inputs() -> list[int]:
  """T=16, N=5 tail inputs with explicit left-to-right vs tree-reassociation distinguishing lane 0."""
  t_steps, n = 16, 5
  x_vals = _in_domain_lcg_bf16(0x5121, t_steps * n, alpha_scale=False)
  # Lane 0: [1.0, 2^-24, 2^-24, -1.0, ...]
  #   In-order left-to-right FP32 RNE: ((1.0 + 2^-24) + 2^-24) - 1.0 = (1.0 + 2^-24) - 1.0 = +0.0 (0x0000)
  #   Reassociated tree (1 + 2^-24) + (2^-24 - 1) = +2^-24 (0x3380)
  #   Reassociated 1 + (2^-24 + 2^-24) - 1 = +2^-23 (0x3400)
  lane0 = [
    0x3F80,  # +1.0
    0x3380,  # +2^-24
    0x3380,  # +2^-24
    0xBF80,  # -1.0  -> Y[3,0] = 0x0000 in-order vs 0x3380 / 0x3400 reassociated!
    0x4000,  # +2.0
    0x3F00,  # +0.5
    0xBF40,  # -0.75
    0x3F80,  # +1.0
    0x3E80,  # +0.25
    0x4020,  # +2.5
    0xBF80,  # -1.0
    0x3F40,  # +0.75
    0x3FC0,  # +1.5
    0xBE80,  # -0.25
    0x4000,  # +2.0
    0xBF00,  # -0.5
  ]
  for t in range(t_steps):
    x_vals[t * n + 0] = lane0[t]
  return x_vals


def _build_case_table() -> tuple[dict[str, Any], ...]:
  rec_x, rec_b = _build_recurrence_full_inputs()
  rec_tx, rec_tb = _build_recurrence_tail_inputs()
  scan_x = _build_scan_full_inputs()
  scan_tx = _build_scan_tail_inputs()

  rx_p, rx_w = _pin_all(rec_x, "recurrence_kv_x_in_domain_with_exact_and_fma_lanes")
  rb_p, rb_w = _pin_all(rec_b, "recurrence_kv_alpha_in_domain_with_exact_and_fma_lanes")
  rtx_p, rtx_w = _pin_all(rec_tx, "recurrence_kv_tail_x_in_domain_with_reset_and_fma_lanes")
  rtb_p, rtb_w = _pin_all(rec_tb, "recurrence_kv_tail_alpha_in_domain_with_reset_and_fma_lanes")
  sx_p, sx_w = _pin_all(scan_x, "scan_prefix_exact_dyadic_zero_error_128_cells")
  stx_p, stx_w = _pin_all(scan_tx, "scan_prefix_tail_non_associative_order_distinguishing")

  return (
    {
      "name": "recurrence_kv",
      "family": "recurrence",
      "variant": "full",
      "kernel": "K-RVV-RECURRENCE",
      "steps": 8,
      "n": N_FULL,
      "inputs": (
        InputSpec("X", 0x5101, 64, rx_p, rx_w),
        InputSpec("B", 0x5102, 64, rb_p, rb_w),
      ),
    },
    {
      "name": "recurrence_kv_tail",
      "family": "recurrence",
      "variant": "tail",
      "kernel": "K-RVV-RECURRENCE-TAIL",
      "steps": 8,
      "n": N_TAIL,
      "inputs": (
        InputSpec("X", 0x5111, 40, rtx_p, rtx_w),
        InputSpec("B", 0x5112, 40, rtb_p, rtb_w),
      ),
    },
    {
      "name": "scan_prefix",
      "family": "scan",
      "variant": "full",
      "kernel": "K-RVV-SCAN",
      "steps": 16,
      "n": N_FULL,
      "inputs": (InputSpec("X", 0x5120, 128, sx_p, sx_w),),
    },
    {
      "name": "scan_prefix_tail",
      "family": "scan",
      "variant": "tail",
      "kernel": "K-RVV-SCAN-TAIL",
      "steps": 16,
      "n": N_TAIL,
      "inputs": (InputSpec("X", 0x5121, 80, stx_p, stx_w),),
    },
  )


CASE_TABLE: tuple[dict[str, Any], ...] = _build_case_table()


# ---------------------------------------------------------------------------
# Layer 1: ISA bitwise replay (sealed instruction sequence via C047 oracles)
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class BlockDigest:
  binding: str
  bytes_count: int
  sha256: str


@dataclass(frozen=True)
class CaseReplay:
  name: str
  family: str
  variant: str
  kernel: str
  steps: int
  n: int
  inputs: tuple[BlockDigest, ...]
  output_values: tuple[int, ...]
  output_bytes: bytes
  output_sha256: str
  rvv_flags_delta: int
  rvv_flags_breakdown: dict[str, int]
  witness: dict[str, int]


def _flags_breakdown(flags: int) -> dict[str, int]:
  return {
    "dz": 1 if (flags & FLAG_DZ) else 0,
    "nv": 1 if (flags & FLAG_NV) else 0,
    "nx": 1 if (flags & FLAG_NX) else 0,
    "of": 1 if (flags & FLAG_OF) else 0,
    "uf": 1 if (flags & FLAG_UF) else 0,
  }


def replay_case(plan: Mapping[str, Any]) -> CaseReplay:
  family = str(plan["family"])
  variant = str(plan["variant"])
  steps = int(plan["steps"])
  n = int(plan["n"])
  tensors: dict[str, tuple[int, ...]] = {}
  block_digests: list[BlockDigest] = []
  for spec in plan["inputs"]:
    elems = spec.elements()
    tensors[spec.binding] = elems
    raw = bf16_bytes(elems)
    block_digests.append(BlockDigest(spec.binding, len(raw), _sha256_hex(raw)))

  state_init = int(RECURRENCE_BOUNDS_BY_FAMILY[family]["initial_state"]["state_f32_hex"], 16)
  state = [state_init] * n
  flags = 0
  out_bf16: list[int] = []

  if family == "recurrence":
    x_all = tensors["X"]
    b_all = tensors["B"]
    for t in range(steps):
      x_f32 = []
      b_f32 = []
      for i in range(n):
        xb, xf = bf16_to_fp32_bits(x_all[t * n + i])
        bb, bf = bf16_to_fp32_bits(b_all[t * n + i])
        flags |= xf | bf
        x_f32.append(xb)
        b_f32.append(bb)
      # vfmacc.vv vd(x_t), vs1(alpha_t), vs2(s_{t-1}) -> fma_rne(alpha_t, s_{t-1}, x_t)
      step_res = rvv_fp32.vfmacc_vv(x_f32, b_f32, state, frm=FRM_RNE)
      flags |= step_res.fflags_delta
      state = list(step_res.lanes)
      nar = rvv_fp32.vfncvtbf16_f_f_w(state, frm=FRM_RNE)
      flags |= nar.fflags_delta
      out_bf16.extend(nar.lanes)
  elif family == "scan":
    x_all = tensors["X"]
    for t in range(steps):
      x_f32 = []
      for i in range(n):
        xb, xf = bf16_to_fp32_bits(x_all[t * n + i])
        flags |= xf
        x_f32.append(xb)
      # vfadd.vv vd(s_{t-1}), vs2(s_{t-1}), vs1(x_t) -> fadd_rne(s_{t-1}, x_t)
      step_res = rvv_fp32.vfadd_vv(state, x_f32, frm=FRM_RNE)
      flags |= step_res.fflags_delta
      state = list(step_res.lanes)
      nar = rvv_fp32.vfncvtbf16_f_f_w(state, frm=FRM_RNE)
      flags |= nar.fflags_delta
      out_bf16.extend(nar.lanes)
  else:
    raise ScenarioError("UNKNOWN_FAMILY", family)

  flags &= RVV_FFLAGS_MASK
  out_bytes = bf16_bytes(out_bf16)
  return CaseReplay(
    name=str(plan["name"]),
    family=family,
    variant=variant,
    kernel=str(plan["kernel"]),
    steps=steps,
    n=n,
    inputs=tuple(block_digests),
    output_values=tuple(out_bf16),
    output_bytes=out_bytes,
    output_sha256=_sha256_hex(out_bytes),
    rvv_flags_delta=flags,
    rvv_flags_breakdown=_flags_breakdown(flags),
    witness=witness_for(family, steps),
  )


# ---------------------------------------------------------------------------
# Layer 2: Domain check, exact rational evolution & forward rounding bound
# ---------------------------------------------------------------------------
def check_input_domain(
  family: str, tensors: Mapping[str, Sequence[int]], domain: Mapping[str, str]
) -> None:
  """Enforce finite BF16 inputs strictly inside the family's sealed recurrence_bounds.domain."""
  x_min = bf16_bits_to_rational(int(domain["x_min_bf16_hex"], 16))
  x_max = bf16_bits_to_rational(int(domain["x_max_bf16_hex"], 16))
  for idx, bits in enumerate(tensors["X"]):
    kind, _sign, val = decode_bf16(bits)
    if kind in ("snan", "qnan", "inf") or val is None:
      raise ScenarioError("INPUT_OUT_OF_DOMAIN", f"{family}: X[{idx}]=0x{bits:04x} is non-finite")
    if not (x_min <= val <= x_max):
      raise ScenarioError(
        "INPUT_OUT_OF_DOMAIN",
        f"{family}: X[{idx}]=0x{bits:04x} ({val}) outside [{x_min}, {x_max}]",
      )
  if family == "recurrence":
    a_min = bf16_bits_to_rational(int(domain["alpha_min_bf16_hex"], 16))
    a_max = bf16_bits_to_rational(int(domain["alpha_max_bf16_hex"], 16))
    for idx, bits in enumerate(tensors["B"]):
      kind, _sign, val = decode_bf16(bits)
      if kind in ("snan", "qnan", "inf") or val is None:
        raise ScenarioError("INPUT_OUT_OF_DOMAIN", f"{family}: B[{idx}]=0x{bits:04x} is non-finite")
      if not (a_min <= val <= a_max):
        raise ScenarioError(
          "INPUT_OUT_OF_DOMAIN",
          f"{family}: B[{idx}]=0x{bits:04x} ({val}) outside [{a_min}, {a_max}]",
        )


def exact_state_trajectory(
  family: str, steps: int, n: int, tensors: Mapping[str, Sequence[int]]
) -> list[Fraction]:
  """Exact rational step-by-step state trajectory S_t^{exact}[i] (pure Fraction, zero float)."""
  state = [Fraction(0)] * n
  traj: list[Fraction] = []
  x_rat = [bf16_bits_to_rational(v) for v in tensors["X"]]
  if family == "recurrence":
    b_rat = [bf16_bits_to_rational(v) for v in tensors["B"]]
    for t in range(steps):
      for i in range(n):
        state[i] = b_rat[t * n + i] * state[i] + x_rat[t * n + i]
        traj.append(state[i])
  elif family == "scan":
    for t in range(steps):
      for i in range(n):
        state[i] = state[i] + x_rat[t * n + i]
        traj.append(state[i])
  else:
    raise ScenarioError("UNKNOWN_FAMILY", family)
  return traj


def recurrence_fp32_bf16_forward_bound(
  family: str, steps: int, n: int, tensors: Mapping[str, Sequence[int]]
) -> list[Fraction]:
  """First-principles IEEE-754 FP32 recurrence + BF16 RNE narrowing forward error bound per cell.

  At each step t, one FP32 RNE FMA/ADD introduces relative error <= u_f32 = 2^-24 on |S_t| (plus
  half FP32 min subnormal 2^-150), propagated through subsequent |alpha_u| factors. Final BF16 RNE
  narrowing adds <= u_bf16 = 2^-8 relative error (plus half BF16 min subnormal 2^-134).
  """
  u_f32 = Fraction(1, 1 << 24)
  eta_f32 = Fraction(1, 1 << 150)
  u_bf16 = Fraction(1, 1 << 8)
  eta_bf16 = Fraction(1, 1 << 134)

  state_exact = [Fraction(0)] * n
  state_err = [Fraction(0)] * n
  bounds: list[Fraction] = []
  x_rat = [bf16_bits_to_rational(v) for v in tensors["X"]]
  b_rat = [bf16_bits_to_rational(v) for v in tensors["B"]] if family == "recurrence" else None

  for t in range(steps):
    for i in range(n):
      a_abs = abs(b_rat[t * n + i]) if b_rat is not None else Fraction(1)
      a_val = b_rat[t * n + i] if b_rat is not None else Fraction(1)
      exact_next = a_val * state_exact[i] + x_rat[t * n + i]
      # Propagated error + one FP32 rounding step on exact_next
      prop = a_abs * state_err[i]
      s_bound = (1 + u_f32) * prop + u_f32 * abs(exact_next) + eta_f32
      state_exact[i] = exact_next
      state_err[i] = s_bound
      # Final BF16 RNE narrowing error
      y_bound = (1 + u_bf16) * s_bound + u_bf16 * abs(exact_next) + eta_bf16
      bounds.append(y_bound)
  return bounds


def math_sanity_check(
  family: str,
  variant: str,
  steps: int,
  n: int,
  tensors: Mapping[str, Sequence[int]],
  output_bf16: Sequence[int],
) -> Fraction:
  """Verify universal domain & exact-trajectory forward rounding bounds for any legal input."""
  check_input_domain(family, tensors, RECURRENCE_BOUNDS_BY_FAMILY[family]["domain"])
  exact = exact_state_trajectory(family, steps, n, tensors)
  bounds = recurrence_fp32_bf16_forward_bound(family, steps, n, tensors)
  if len(output_bf16) != len(exact):
    raise ScenarioError("OUTPUT_LENGTH_MISMATCH", f"{len(output_bf16)} != {len(exact)}")
  worst = Fraction(0)
  for idx, (bits, ex, bound) in enumerate(zip(output_bf16, exact, bounds)):
    got = bf16_bits_to_rational(bits)
    err = abs(got - ex)
    if err > worst:
      worst = err
    if err > bound:
      raise ScenarioError(
        "EQUATION_BOUND_EXCEEDED",
        f"{family}/{variant}[{idx}]: err={err} > forward_bound={bound} (got={got}, exact={ex})",
      )
  return worst


_CANONICAL_BY_NAME: dict[str, dict[str, Any]] = {entry["name"]: entry for entry in CASE_TABLE}


def _is_canonical_case_inputs(plan: Mapping[str, Any]) -> bool:
  canonical = _CANONICAL_BY_NAME.get(str(plan.get("name", "")))
  if canonical is None:
    return False
  if (
    canonical["family"] != plan.get("family")
    or canonical["variant"] != plan.get("variant")
    or canonical["steps"] != plan.get("steps")
    or canonical["n"] != plan.get("n")
  ):
    return False
  got_inputs = plan.get("inputs", ())
  want_inputs = canonical["inputs"]
  if len(got_inputs) != len(want_inputs):
    return False
  return all(
    g.binding == w.binding and g.elements() == w.elements() for g, w in zip(got_inputs, want_inputs)
  )


def check_canonical_vector_properties(
  plan: Mapping[str, Any],
  tensors: Mapping[str, Sequence[int]],
  output_bf16: Sequence[int],
  worst: Fraction,
) -> None:
  """Enforce pinned acceptance-vector properties (exact zero-error scan_prefix & anti-copy)
  exclusively on the designated canonical acceptance vectors, never on arbitrary legal inputs."""
  family = str(plan["family"])
  variant = str(plan["variant"])
  if family == "scan" and variant == "full" and worst != 0:
    raise ScenarioError(
      "EXACT_SCAN_MISMATCH",
      f"canonical scan_prefix must have exact zero error across all 128 cells (got worst={worst})",
    )
  if tuple(output_bf16) == tuple(tensors["X"]):
    raise ScenarioError(
      "DEGENERATE_KV_COPY", f"canonical {family}/{variant}: output equals raw input X"
    )


# ---------------------------------------------------------------------------
# scenario document generation & strict validation
# ---------------------------------------------------------------------------
def build_case_document(plan: Mapping[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
  replay = replay_case(plan)
  family = replay.family
  variant = replay.variant
  steps = replay.steps
  n = replay.n
  binary = family == "recurrence"
  tensors = {spec.binding: spec.elements() for spec in plan["inputs"]}
  math_sanity_check(family, variant, steps, n, tensors, replay.output_values)
  out_offset = FRAME_OUT_BINARY if binary else FRAME_OUT_UNARY
  bindings: dict[str, Any] = {
    "X": {"base_iova": X_BASE, "window_bytes": 2 * steps * n, "permissions": "r"},
  }
  if binary:
    bindings["B"] = {"base_iova": B_BASE, "window_bytes": 2 * steps * n, "permissions": "r"}
  bindings["Y"] = {"base_iova": Y_BASE, "window_bytes": 2 * steps * n, "permissions": "w"}

  blocks = []
  for spec, digest in zip(plan["inputs"], replay.inputs):
    blocks.append(
      {
        "binding": spec.binding,
        "seed": spec.seed,
        "count": spec.count,
        "bytes": digest.bytes_count,
        "sha256": digest.sha256,
        "pinned": [
          {"index": idx, "bf16": f"0x{val:04x}", "why": why}
          for (idx, val), (_, why) in zip(spec.pinned, spec.why)
        ],
      }
    )

  rb = RECURRENCE_BOUNDS_BY_FAMILY[family]
  case_doc: dict[str, Any] = {
    "name": replay.name,
    "family": family,
    "variant": variant,
    "kernel": replay.kernel,
    "steps": steps,
    "n": n,
    "package_dir": package_dir_for(family, variant),
    "equation": EQUATIONS[family],
    "recurrence_bounds": {
      "max_steps": rb["max_steps"],
      "state_window": rb["state_window"],
      "reassociation": rb["reassociation"],
      "domain": dict(rb["domain"]),
      "initial_state": dict(rb["initial_state"]),
      "fp_ops_per_step": dict(rb["fp_ops_per_step"]),
    },
    "launch": {"slot": "A"},
    "bindings": bindings,
    "frame": {
      "in0_offset": FRAME_IN0,
      "in1_offset": FRAME_IN1 if binary else None,
      "out_offset": out_offset,
      "scratch_offset": out_offset + 1024,
      "scratch_bytes": SCRATCH_BYTES[family],
    },
    "input": {"generator": INPUT_GENERATOR, "blocks": blocks},
    "expect": {
      "outcome": "pass",
      "output": {"binding": "Y", "bytes": len(replay.output_bytes), "sha256": replay.output_sha256},
      "rvv_flags_delta": dict(sorted(replay.rvv_flags_breakdown.items())),
      "witness": dict(sorted(replay.witness.items())),
    },
  }
  expected_entry = {
    "schema": EXPECTED_SCHEMA,
    "output_bf16_hex": replay.output_bytes.hex(),
    "rvv_flags_delta": replay.rvv_flags_delta,
  }
  return case_doc, expected_entry


def build_scenario_document(*, package_root: str = DEFAULT_PACKAGE_ROOT) -> dict[str, Any]:
  cases: list[dict[str, Any]] = []
  expected_blob: dict[str, Any] = {}
  for plan in CASE_TABLE:
    replay = replay_case(plan)
    tensors = {spec.binding: spec.elements() for spec in plan["inputs"]}
    worst = math_sanity_check(
      replay.family, replay.variant, replay.steps, replay.n, tensors, replay.output_values
    )
    check_canonical_vector_properties(plan, tensors, replay.output_values, worst)
    case_doc, exp = build_case_document(plan)
    cases.append(case_doc)
    expected_blob[plan["name"]] = exp
  return {
    "schema": SCENARIO_SCHEMA,
    "name": SCENARIO_NAME,
    "numeric_profile_id": NUMERIC_PROFILE,
    "target": "cs1_c2",
    "package_root": package_root,
    "budget": {"max_cycles": 120000},
    "cases": cases,
    "expected_blob": expected_blob,
  }


def plan_from_case(case: Mapping[str, Any]) -> dict[str, Any]:
  family = str(case.get("family", ""))
  variant = str(case.get("variant", ""))
  if family not in FAMILIES or variant not in ("full", "tail"):
    raise ScenarioError("BAD_FAMILY_VARIANT", f"{family!r}/{variant!r}")
  want_name = case_name_for(family, variant)
  want_kernel = kernel_id_for(family, variant)
  want_dir = package_dir_for(family, variant)
  if (
    case.get("name") != want_name
    or case.get("kernel") != want_kernel
    or case.get("package_dir") != want_dir
  ):
    raise ScenarioError(
      "BAD_CASE_IDENTITY",
      f"case identity mismatch: got (name={case.get('name')!r}, family={family!r}, "
      f"variant={variant!r}, kernel={case.get('kernel')!r}, package_dir={case.get('package_dir')!r}), "
      f"expected (name={want_name!r}, kernel={want_kernel!r}, package_dir={want_dir!r})",
    )
  blocks = case["input"]["blocks"]
  specs: list[InputSpec] = []
  for block in blocks:
    pinned = tuple((int(item["index"]), int(str(item["bf16"]), 16)) for item in block["pinned"])
    why = tuple((int(item["index"]), str(item["why"])) for item in block["pinned"])
    specs.append(InputSpec(str(block["binding"]), int(block["seed"]), int(block["count"]), pinned, why))
  return {
    "name": want_name,
    "family": family,
    "variant": variant,
    "kernel": want_kernel,
    "steps": int(case["steps"]),
    "n": int(case["n"]),
    "inputs": tuple(specs),
  }


def validate_scenario(document: Mapping[str, Any]) -> list[dict[str, Any]]:
  if not isinstance(document, Mapping) or document.get("schema") != SCENARIO_SCHEMA:
    got_schema = document.get("schema") if isinstance(document, Mapping) else None
    raise ScenarioError("BAD_SCHEMA", repr(got_schema))
  want_top = {
    "schema",
    "name",
    "numeric_profile_id",
    "target",
    "package_root",
    "budget",
    "cases",
    "expected_blob",
  }
  if set(document) != want_top:
    raise ScenarioError("BAD_TOP_FIELDS", str(sorted(document)))
  if document["name"] != SCENARIO_NAME or document["numeric_profile_id"] != NUMERIC_PROFILE:
    raise ScenarioError("BAD_HEADER", "name/numeric_profile_id mismatch")
  if document["target"] != "cs1_c2":
    raise ScenarioError("BAD_TARGET", repr(document["target"]))
  if not isinstance(document["package_root"], str) or not document["package_root"].strip():
    raise ScenarioError("BAD_PACKAGE_ROOT", repr(document["package_root"]))
  budget = document["budget"]
  if (
    not isinstance(budget, Mapping)
    or set(budget) != {"max_cycles"}
    or type(budget["max_cycles"]) is not int
    or budget["max_cycles"] < 1
  ):
    raise ScenarioError("BAD_BUDGET", repr(budget))
  cases = document["cases"]
  if not isinstance(cases, list) or len(cases) != len(CASE_TABLE):
    raise ScenarioError("BAD_CASES", f"expected {len(CASE_TABLE)} cases")
  plans: list[dict[str, Any]] = []
  seen: set[str] = set()
  for idx, case in enumerate(cases):
    path = f"cases[{idx}]"
    _validate_case_shape(case, path)
    if case["name"] in seen:
      raise ScenarioError("DUPLICATE_CASE", case["name"])
    seen.add(case["name"])
    plans.append(plan_from_case(case))
  if seen != {p["name"] for p in CASE_TABLE}:
    raise ScenarioError("BAD_CASE_SET", str(sorted(seen)))
  return plans


def _validate_case_shape(case: Any, path: str) -> None:
  if not isinstance(case, Mapping):
    raise ScenarioError("BAD_CASE", path)
  want_keys = {
    "name",
    "family",
    "variant",
    "kernel",
    "steps",
    "n",
    "package_dir",
    "equation",
    "recurrence_bounds",
    "launch",
    "bindings",
    "frame",
    "input",
    "expect",
  }
  if set(case) != want_keys:
    raise ScenarioError("BAD_CASE_FIELDS", f"{path}: {sorted(case)}")
  family = case["family"]
  variant = case["variant"]
  if family not in FAMILIES or variant not in ("full", "tail"):
    raise ScenarioError("BAD_FAMILY_VARIANT", f"{path}: {family}/{variant}")
  want_name = case_name_for(family, variant)
  if case["name"] != want_name:
    raise ScenarioError(
      "BAD_CASE_IDENTITY",
      f"{path}.name: {case['name']!r} != {want_name!r} for ({family}, {variant})",
    )
  steps = case["steps"]
  n = case["n"]
  if type(steps) is not int or steps != family_steps(family):
    raise ScenarioError("BAD_STEPS", f"{path}.steps")
  if type(n) is not int or n != family_n(family, variant):
    raise ScenarioError("BAD_N", f"{path}.n")
  if case["kernel"] != kernel_id_for(family, variant):
    raise ScenarioError("BAD_KERNEL", f"{path}.kernel")
  if case["package_dir"] != package_dir_for(family, variant):
    raise ScenarioError("BAD_PACKAGE_DIR", f"{path}.package_dir")
  if case["equation"] != EQUATIONS[family]:
    raise ScenarioError("EQUATION_MISMATCH", f"{path}.equation")
  if case["recurrence_bounds"] != RECURRENCE_BOUNDS_BY_FAMILY[family]:
    raise ScenarioError("RECURRENCE_BOUNDS_MISMATCH", f"{path}.recurrence_bounds")
  if case["launch"] != {"slot": "A"}:
    raise ScenarioError("BAD_LAUNCH", f"{path}.launch")
  binary = family == "recurrence"
  want_bindings = {
    "X": {"base_iova": X_BASE, "window_bytes": 2 * steps * n, "permissions": "r"},
    **({"B": {"base_iova": B_BASE, "window_bytes": 2 * steps * n, "permissions": "r"}} if binary else {}),
    "Y": {"base_iova": Y_BASE, "window_bytes": 2 * steps * n, "permissions": "w"},
  }
  if case["bindings"] != want_bindings:
    raise ScenarioError("BAD_BINDINGS", f"{path}.bindings")
  out_offset = FRAME_OUT_BINARY if binary else FRAME_OUT_UNARY
  want_frame = {
    "in0_offset": FRAME_IN0,
    "in1_offset": FRAME_IN1 if binary else None,
    "out_offset": out_offset,
    "scratch_offset": out_offset + 1024,
    "scratch_bytes": SCRATCH_BYTES[family],
  }
  if case["frame"] != want_frame:
    raise ScenarioError("BAD_FRAME_LAYOUT", f"{path}.frame")
  inp = case["input"]
  if (
    not isinstance(inp, Mapping)
    or set(inp) != {"generator", "blocks"}
    or inp["generator"] != INPUT_GENERATOR
  ):
    raise ScenarioError("BAD_INPUT", f"{path}.input")
  blocks = inp["blocks"]
  want_in = ["X", "B"] if binary else ["X"]
  got_bindings = (
    [b.get("binding") for b in blocks if isinstance(b, Mapping)] if isinstance(blocks, list) else None
  )
  if got_bindings != want_in:
    raise ScenarioError("BAD_INPUT_BLOCKS", f"{path}.input.blocks")
  for j, block in enumerate(blocks):
    bpath = f"{path}.input.blocks[{j}]"
    if set(block) != {"binding", "seed", "count", "bytes", "sha256", "pinned"}:
      raise ScenarioError("BAD_INPUT_BLOCK", bpath)
    if block["count"] != steps * n or block["bytes"] != 2 * steps * n:
      raise ScenarioError("INPUT_SIZE_MISMATCH", bpath)
    _hex64(block["sha256"])
  expect = case["expect"]
  if not isinstance(expect, Mapping) or set(expect) != {"outcome", "output", "rvv_flags_delta", "witness"}:
    raise ScenarioError("BAD_EXPECT", f"{path}.expect")
  if expect["outcome"] != "pass":
    raise ScenarioError("BAD_OUTCOME", f"{path}.expect.outcome")
  out = expect["output"]
  if not isinstance(out, Mapping) or set(out) != {"binding", "bytes", "sha256"}:
    raise ScenarioError("BAD_EXPECT_OUTPUT", f"{path}.expect.output")
  if out["binding"] != "Y" or out["bytes"] != 2 * steps * n:
    raise ScenarioError("OUTPUT_SIZE_MISMATCH", f"{path}.expect.output")
  _hex64(out["sha256"])
  flags = expect["rvv_flags_delta"]
  if (
    not isinstance(flags, Mapping)
    or set(flags) != {"dz", "nv", "nx", "of", "uf"}
    or any(v not in (0, 1) for v in flags.values())
  ):
    raise ScenarioError("BAD_FLAGS", f"{path}.expect.rvv_flags_delta")
  witness = expect["witness"]
  if (
    not isinstance(witness, Mapping)
    or not witness
    or any(type(v) is not int or v < 0 for v in witness.values())
  ):
    raise ScenarioError("BAD_WITNESS", f"{path}.expect.witness")


def _format_rational_9dp(value: Fraction) -> str:
  if value == 0:
    return "0"
  scaled = (value.numerator * 1_000_000_000) // value.denominator
  return f"{scaled // 1_000_000_000}.{scaled % 1_000_000_000:09d}"


def check_scenario_pins(document: Mapping[str, Any]) -> dict[str, Any]:
  """Re-derive every case through ISA bitwise replay, domain check & equation consistency."""
  plans = validate_scenario(document)
  by_name = {case["name"]: case for case in document["cases"]}
  expected_blob = document.get("expected_blob")
  if not isinstance(expected_blob, Mapping) or set(expected_blob) != {p["name"] for p in plans}:
    raise ScenarioError("BAD_EXPECTED_BLOB", "expected_blob must carry exactly the four cases")
  report: dict[str, Any] = {"schema": "cn_w5recurrence_pincheck/v1", "cases": {}}
  for plan in plans:
    case = by_name[plan["name"]]
    replay = replay_case(plan)
    tensors = {spec.binding: spec.elements() for spec in plan["inputs"]}
    input_digests = {b.binding: _sha256_hex(bf16_bytes(tensors[b.binding])) for b in replay.inputs}
    for block_doc in case["input"]["blocks"]:
      if block_doc["sha256"] != input_digests[block_doc["binding"]]:
        raise ScenarioError("INPUT_PIN_MISMATCH", f"{replay.name}.{block_doc['binding']}")
    check_input_domain(plan["family"], tensors, case["recurrence_bounds"]["domain"])
    expect = case["expect"]
    if expect["output"]["sha256"] != replay.output_sha256:
      raise ScenarioError("OUTPUT_PIN_MISMATCH", replay.name)
    if expect["rvv_flags_delta"] != dict(sorted(replay.rvv_flags_breakdown.items())):
      raise ScenarioError("RVV_FLAGS_PIN_MISMATCH", replay.name)
    if expect["witness"] != dict(sorted(witness_for(plan["family"], replay.steps).items())):
      raise ScenarioError("WITNESS_PIN_MISMATCH", replay.name)
    blob = expected_blob[replay.name]
    if not isinstance(blob, Mapping) or blob.get("schema") != EXPECTED_SCHEMA:
      raise ScenarioError("BAD_EXPECTED_ENTRY", replay.name)
    if blob.get("output_bf16_hex") != replay.output_bytes.hex():
      raise ScenarioError("EXPECTED_BYTES_MISMATCH", replay.name)
    if blob.get("rvv_flags_delta") != replay.rvv_flags_delta:
      raise ScenarioError("EXPECTED_FLAGS_MISMATCH", replay.name)
    worst = math_sanity_check(
      plan["family"], plan["variant"], replay.steps, replay.n, tensors, replay.output_values
    )
    if _is_canonical_case_inputs(plan):
      check_canonical_vector_properties(plan, tensors, replay.output_values, worst)
    report["cases"][replay.name] = {
      "inputs": input_digests,
      "output_sha256": replay.output_sha256,
      "rvv_flags_delta": replay.rvv_flags_delta,
      "math_sanity_worst_abs_error": _format_rational_9dp(worst),
    }
  return report


# ---------------------------------------------------------------------------
# cosim driver entry: one scenario file -> four ready-to-run expected cases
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
  steps: int
  n: int
  launch_slot: str
  package_root: str
  package_dir: str
  equation: str
  bindings: tuple[BindingSpec, ...]
  frame: dict[str, Any]
  table_source: dict[str, Any] | None
  approximation: dict[str, Any] | None
  reduction_bounds: dict[str, Any] | None
  recurrence_bounds: dict[str, Any]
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
        steps=case["steps"],
        n=case["n"],
        launch_slot=case["launch"]["slot"],
        package_root=package_root,
        package_dir=case["package_dir"],
        equation=case["equation"],
        bindings=bindings,
        frame=dict(case["frame"]),
        table_source=None,
        approximation=None,
        reduction_bounds=None,
        recurrence_bounds=dict(case["recurrence_bounds"]),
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
    "# C051 / W5 bounded scan & recurrence state kernel smoke contract (four cases: recurrence_kv\n"
    "# T=8 full(N=8)/_tail(N=5) + scan_prefix T=16 full(N=8)/_tail(N=5)).\n"
    "# ORACLE-PRODUCED EXPECTATIONS, NOT RUN EVIDENCE: every input block, expected output byte,\n"
    "# RVV IEEE flags delta, per-step FP witness and exact rational trajectory check below is\n"
    "# re-derived by the independent C047/C051 pure-integer/Fraction oracle\n"
    "# (hardware/.../oracle/recurrence_scenarios.py; zero float, zero libm, never reads DUT RTL).\n"
    "# A PASS exists only as a run-level seal written by cn cosim against real Tiles.\n"
    "# Regenerate byte-identically: python oracle_main.py w5recurrence --write --scenario <this path>.\n"
  )
  scenario_path.parent.mkdir(parents=True, exist_ok=True)
  scenario_path.write_text(
    header + yaml.safe_dump(document, sort_keys=False, default_flow_style=False, width=100, indent=indent),
    encoding="utf-8",
  )
  return report


__all__ = [
  "B_BASE",
  "CASE_TABLE",
  "DEFAULT_PACKAGE_ROOT",
  "EQUATIONS",
  "EXPECTED_SCHEMA",
  "FAMILIES",
  "INPUT_GENERATOR",
  "NUMERIC_PROFILE",
  "N_FULL",
  "N_TAIL",
  "RECURRENCE_BOUNDS_BY_FAMILY",
  "SCENARIO_NAME",
  "SCENARIO_SCHEMA",
  "SCRATCH_BYTES",
  "STATE_WINDOW",
  "STEPS_BY_FAMILY",
  "X_BASE",
  "Y_BASE",
  "BindingSpec",
  "CaseReplay",
  "CosimCase",
  "InputSpec",
  "ScenarioError",
  "bf16_bits_to_rational",
  "bf16_bytes",
  "build_case_document",
  "build_scenario_document",
  "check_input_domain",
  "check_scenario_pins",
  "exact_state_trajectory",
  "family_n",
  "family_steps",
  "kernel_id_for",
  "load_cases",
  "math_sanity_check",
  "package_dir_for",
  "package_json_path",
  "plan_from_case",
  "recurrence_fp32_bf16_forward_bound",
  "replay_case",
  "validate_scenario",
  "witness_for",
  "write_scenario_files",
]
