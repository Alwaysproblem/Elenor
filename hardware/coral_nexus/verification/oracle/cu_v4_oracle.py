"""V4-17: Pure-integer independent bitwise oracle for cn_cu_setup_policy/v4 workloads.

Reuses the sealed C047 VME / RVV bitwise primitives (`bitwise_vme_matmul`, `bitwise_rvv_fp32`,
`bitwise_bf16_f32`, `bitwise_scalar`) using pure Python integers and `fractions.Fraction` ONLY
(zero `float`, `struct` float, `numpy`, or `scipy`).

Never reads DUT `setup_policy` as ground truth; evaluates independent mathematical specifications
and tracks separate per-owner `(vme_flags, rvv_flags)` via per-operation OR accumulation.
"""

from __future__ import annotations

import struct
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

_ORACLE_DIR = str(Path(__file__).resolve().parent)
if _ORACLE_DIR not in sys.path:
  sys.path.insert(0, _ORACLE_DIR)

from bitwise_bf16_f32 import (  # noqa: E402
  BF16_CANONICAL_QNAN,
  BF16_NEG_INF,
  BF16_NEG_MAX_NORM,
  BF16_POS_INF,
  BF16_POS_MAX_NORM,
  check_u16,
  check_u32,
  narrow_fp32_to_bf16,
)
from bitwise_rvv_fp32 import (  # noqa: E402
  vfadd_vv,
  vfmax_vv,
  vfmul_vv,
  vfncvtbf16_f_f_w,
  vfsub_vv,
)
from bitwise_scalar import (  # noqa: E402
  FFLAGS_MASK,
  FLAG_DZ,
  FLAG_NV,
  FLAG_NX,
  FLAG_OF,
  FLAG_UF,
  FRM_RNE,
)
from bitwise_vme_matmul import VME_EXPOSED_FLAGS_MASK, vtfmm_tile  # noqa: E402

from hardware.coral_nexus.verification.checkers.cu_regrade import CuExpected  # noqa: E402

BF16_POS_ZERO = 0x0000
BF16_NEG_ZERO = 0x8000
BF16_ONE = 0x3F80
BF16_NEG_ONE = 0xBF80
BF16_TWO = 0x4000
BF16_THREE = 0x4040
BF16_HALF = 0x3F00
BF16_QUARTER = 0x3E80
BF16_SNAN = 0x7F81
BF16_MAX = BF16_POS_MAX_NORM
BF16_NEG_MAX = BF16_NEG_MAX_NORM

FP32_POS_ZERO = 0x00000000
FP32_NEG_ZERO = 0x80000000
FP32_ONE = 0x3F800000
FP32_NEG_ONE = 0xBF800000
FP32_TWO = 0x40000000
FP32_THREE = 0x40400000
FP32_NEG_1P5 = 0xBFC00000
FP32_HALF = 0x3F000000
FP32_QUARTER = 0x3E800000

_VME_MASK = VME_EXPOSED_FLAGS_MASK  # 0x14 (FLAG_OF | FLAG_NV)


@dataclass
class OracleLedger:
  """Separate per-owner VME (`OF|NV`) and RVV (`NV|DZ|OF|UF|NX`) OR-accumulated flags."""

  vme_flags: int = 0
  rvv_flags: int = 0

  def add_vme(self, fflags_delta: int) -> None:
    self.vme_flags = (self.vme_flags | int(fflags_delta)) & _VME_MASK

  def add_rvv(self, fflags_delta: int) -> None:
    self.rvv_flags = (self.rvv_flags | int(fflags_delta)) & FFLAGS_MASK

  def as_tuple(self) -> tuple[int, int]:
    return (self.vme_flags, self.rvv_flags)


def bf16_from_int_quarter(n_quarters: int) -> int:
  """Pure-integer exact BF16 encoding of `n_quarters / 4` for small integer numerators."""
  if n_quarters == 0:
    return BF16_POS_ZERO
  sign = 1 if n_quarters < 0 else 0
  mag = -n_quarters if n_quarters < 0 else n_quarters
  # Value = mag * 2^-2. Find MSB position k such that 2^k <= mag < 2^(k+1).
  k = mag.bit_length() - 1
  exp = 127 + (k - 2)
  if exp <= 0 or exp >= 255:
    raise ValueError(f"bf16_from_int_quarter out of normal range: {n_quarters}")
  if k <= 7:
    sig = mag << (7 - k)
  else:
    shift = k - 7
    rem = mag & ((1 << shift) - 1)
    half = 1 << (shift - 1)
    q = mag >> shift
    if rem > half or (rem == half and (q & 1)):
      q += 1
    if q == 256:
      q >>= 1
      exp += 1
    sig = q
  return (sign << 15) | (exp << 7) | (sig & 0x7F)


def bf16_pack(lanes: Sequence[int]) -> bytes:
  """Pack validated BF16 uint16 lanes into little-endian bytes."""
  checked = [check_u16(v, f"bf16[{i}]") for i, v in enumerate(lanes)]
  return struct.pack(f"<{len(checked)}H", *checked)


def bf16_unpack(raw: bytes) -> tuple[int, ...]:
  """Unpack little-endian BF16 bytes into a tuple of uint16 lanes."""
  if len(raw) % 2 != 0:
    raise ValueError(f"BF16 buffer length {len(raw)} is not even")
  return struct.unpack(f"<{len(raw) // 2}H", raw)


def fp32_pack(lanes: Sequence[int]) -> bytes:
  """Pack validated FP32 uint32 lanes into little-endian bytes."""
  checked = [check_u32(v, f"fp32[{i}]") for i, v in enumerate(lanes)]
  return struct.pack(f"<{len(checked)}I", *checked)


def fp32_unpack(raw: bytes) -> tuple[int, ...]:
  """Unpack little-endian FP32 bytes into a tuple of uint32 lanes."""
  if len(raw) % 4 != 0:
    raise ValueError(f"FP32 buffer length {len(raw)} is not a multiple of 4")
  return struct.unpack(f"<{len(raw) // 4}I", raw)


def make_asymmetric_bf16_lanes(rows: int, cols: int, seed: int) -> tuple[int, ...]:
  """Deterministic asymmetric finite BF16 pattern (pure integer, zero float)."""
  out: list[int] = []
  for r in range(rows):
    for c in range(cols):
      q = ((r * 7 + c * 3 + seed * 5) % 13) - 6
      if q == 0:
        q = 1 if ((r + c + seed) & 1) == 0 else -1
      out.append(bf16_from_int_quarter(q))
  return tuple(out)


def eval_rvv_widen(bf16_lanes: Sequence[int]) -> tuple[int, ...]:
  """Hardware-exact integer BF16->FP32 bit widening (`vzext.vf2 + vsll.vi 16` / `lhu + slli 16`).

  Per R3-NOTE-2 and Plan §3.2/§5.2, integer widening performs a raw shift `(u16 << 16)` with
  ZERO floating-point flags and does NOT quieten sNaN; sNaN raises `FLAG_NV` strictly in the
  subsequent FP32 arithmetic or narrowing instruction.
  """
  return tuple((check_u16(b, f"widen[{i}]") << 16) & 0xFFFFFFFF for i, b in enumerate(bf16_lanes))


def eval_rvv_narrow(
  fp32_lanes: Sequence[int], ledger: OracleLedger, *, frm: int = FRM_RNE
) -> tuple[int, ...]:
  """RVV `vfncvtbf16.f.f.w` FP32->BF16 narrowing with full IEEE flags OR'd into `ledger`."""
  res = vfncvtbf16_f_f_w(fp32_lanes, frm=frm)
  ledger.add_rvv(res.fflags_delta)
  return res.lanes


def eval_rvv_binary(
  op: Literal["add", "sub", "mul", "max"],
  a_fp32: Sequence[int],
  b_fp32: Sequence[int],
  ledger: OracleLedger,
  *,
  frm: int = FRM_RNE,
) -> tuple[int, ...]:
  """Evaluate FP32 binary RVV vector op (`vfadd`/`vfsub`/`vfmul`/`vfmax`) and update `ledger`."""
  if op == "add":
    res = vfadd_vv(a_fp32, b_fp32, frm=frm)
  elif op == "sub":
    res = vfsub_vv(a_fp32, b_fp32, frm=frm)
  elif op == "mul":
    res = vfmul_vv(a_fp32, b_fp32, frm=frm)
  elif op == "max":
    res = vfmax_vv(a_fp32, b_fp32)
  else:
    raise ValueError(f"unsupported RVV binary op: {op!r}")
  ledger.add_rvv(res.fflags_delta)
  return res.lanes


def eval_rvv_affine_bf16(
  x_bf16: Sequence[int],
  scale_fp32_bits: int,
  bias_fp32_bits: int,
  ledger: OracleLedger,
  *,
  frm: int = FRM_RNE,
) -> tuple[int, ...]:
  """Evaluate `narrow_rne(fadd(fmul(widen(x), scale), bias))`."""
  n = len(x_bf16)
  w = eval_rvv_widen(x_bf16)
  s_vec = (check_u32(scale_fp32_bits, "scale_fp32_bits"),) * n
  b_vec = (check_u32(bias_fp32_bits, "bias_fp32_bits"),) * n
  scaled = eval_rvv_binary("mul", w, s_vec, ledger, frm=frm)
  shifted = eval_rvv_binary("add", scaled, b_vec, ledger, frm=frm)
  return eval_rvv_narrow(shifted, ledger, frm=frm)


def eval_rvv_relu_bf16(
  x_bf16: Sequence[int], ledger: OracleLedger, *, frm: int = FRM_RNE
) -> tuple[int, ...]:
  """Evaluate `narrow_rne(fmax(widen(x), +0.0))`."""
  w = eval_rvv_widen(x_bf16)
  zeros = (FP32_POS_ZERO,) * len(x_bf16)
  mx = eval_rvv_binary("max", w, zeros, ledger, frm=frm)
  return eval_rvv_narrow(mx, ledger, frm=frm)


def eval_rvv_square_bf16(
  x_bf16: Sequence[int], ledger: OracleLedger, *, frm: int = FRM_RNE
) -> tuple[int, ...]:
  """Evaluate `narrow_rne(fmul(widen(x), widen(x)))`."""
  w = eval_rvv_widen(x_bf16)
  sq = eval_rvv_binary("mul", w, w, ledger, frm=frm)
  return eval_rvv_narrow(sq, ledger, frm=frm)


def eval_rvv_add_bf16(
  a_bf16: Sequence[int], b_bf16: Sequence[int], ledger: OracleLedger, *, frm: int = FRM_RNE
) -> tuple[int, ...]:
  """Evaluate `narrow_rne(fadd(widen(a), widen(b)))`."""
  wa = eval_rvv_widen(a_bf16)
  wb = eval_rvv_widen(b_bf16)
  added = eval_rvv_binary("add", wa, wb, ledger, frm=frm)
  return eval_rvv_narrow(added, ledger, frm=frm)


def eval_vme_matmul_fp32(
  a_bytes: bytes,
  b_bytes: bytes,
  *,
  m: int,
  n: int,
  k: int,
  a_stride: int,
  b_stride: int,
  tk_schedule: Sequence[int],
  ledger: OracleLedger,
  frm: int = FRM_RNE,
  seed_acc: Sequence[Sequence[int]] | None = None,
) -> tuple[tuple[int, ...], ...]:
  """Bit-exact Coral NPU VME FP32 accumulator tile (`16x16`) following exact `tk_schedule`.

  `a_bytes` is K-major (`k` rows of `m` BF16s at byte stride `a_stride`).
  `b_bytes` is K-major (`k` rows of `n` BF16s at byte stride `b_stride`).
  Returns the full `16x16` FP32 accumulator tile (active submatrix `[0..m-1, 0..n-1]`).
  """
  if not (1 <= m <= 16 and 1 <= n <= 16):
    raise ValueError(f"matmul tile shape ({m}, {n}) outside 1..16")
  if k < 1:
    raise ValueError(f"matmul k must be >= 1, got {k}")
  if not tk_schedule or any(t not in (1, 2) for t in tk_schedule):
    raise ValueError(f"tk_schedule must contain only 1 or 2, got {tk_schedule!r}")
  if sum(tk_schedule) != k:
    raise ValueError(f"sum(tk_schedule)={sum(tk_schedule)} != k={k}")
  if a_stride < 2 * m or b_stride < 2 * n:
    raise ValueError(
      f"stride too small: a_stride={a_stride} (need {2 * m}), b_stride={b_stride} (need {2 * n})"
    )
  if (k - 1) * a_stride + 2 * m > len(a_bytes):
    raise ValueError(f"a_bytes length {len(a_bytes)} too small for k={k}, m={m}, a_stride={a_stride}")
  if (k - 1) * b_stride + 2 * n > len(b_bytes):
    raise ValueError(f"b_bytes length {len(b_bytes)} too small for k={k}, n={n}, b_stride={b_stride}")

  acc: tuple[tuple[int, ...], ...] = (
    tuple(tuple(check_u32(v, "seed_acc") for v in row) for row in seed_acc)
    if seed_acc is not None
    else ((0,) * 16,) * 16
  )
  kk = 0
  for tk in tk_schedule:
    a_tile = [[0] * tk for _ in range(16)]
    b_tile = [[0] * tk for _ in range(16)]
    for t in range(tk):
      a_row = struct.unpack_from(f"<{m}H", a_bytes, (kk + t) * a_stride)
      b_row = struct.unpack_from(f"<{n}H", b_bytes, (kk + t) * b_stride)
      for r in range(m):
        a_tile[r][t] = a_row[r]
      for c in range(n):
        b_tile[c][t] = b_row[c]
    step_res = vtfmm_tile(acc, a_tile, b_tile, tm=m, tn=n, tk=tk, frm=frm)
    acc = step_res.tile
    ledger.add_vme(step_res.fflags_delta)
    kk += tk
  return acc


def eval_vme_matmul_bf16(
  a_bytes: bytes,
  b_bytes: bytes,
  *,
  m: int,
  n: int,
  k: int,
  a_stride: int,
  b_stride: int,
  tk_schedule: Sequence[int],
  ledger: OracleLedger,
  frm: int = FRM_RNE,
  seed_acc: Sequence[Sequence[int]] | None = None,
) -> tuple[int, ...]:
  """Bit-exact Coral NPU VME matmul + row-by-row RNE BF16 narrow (`m*n` row-major BF16 u16s)."""
  acc = eval_vme_matmul_fp32(
    a_bytes,
    b_bytes,
    m=m,
    n=n,
    k=k,
    a_stride=a_stride,
    b_stride=b_stride,
    tk_schedule=tk_schedule,
    ledger=ledger,
    frm=frm,
    seed_acc=seed_acc,
  )
  out: list[int] = []
  for r in range(m):
    narrowed = eval_rvv_narrow(acc[r][:n], ledger, frm=frm)
    out.extend(narrowed)
  return tuple(out)


def eval_transpose_2d(lanes: Sequence[int], rows: int, cols: int) -> tuple[int, ...]:
  """Pure-index 2D transpose `(rows, cols) -> (cols, rows)` for arbitrary square/non-square matrices."""
  if rows < 1 or cols < 1:
    raise ValueError(f"invalid transpose shape ({rows}, {cols})")
  if len(lanes) != rows * cols:
    raise ValueError(f"transpose length {len(lanes)} != {rows}*{cols}")
  out: list[int] = []
  for c in range(cols):
    for r in range(rows):
      out.append(check_u16(lanes[r * cols + c], f"tr[{r},{c}]"))
  return tuple(out)


def eval_concat_2d(
  lhs: Sequence[int], l_shape: tuple[int, int], rhs: Sequence[int], r_shape: tuple[int, int], *, axis: int
) -> tuple[int, ...]:
  """2D BF16 concatenation along `axis=0` (row-stack) or `axis=1` (col-stack)."""
  lr, lc = l_shape
  rr, rc = r_shape
  if lr < 1 or lc < 1 or rr < 1 or rc < 1:
    raise ValueError(f"invalid concat shapes {l_shape}, {r_shape}")
  if len(lhs) != lr * lc or len(rhs) != rr * rc:
    raise ValueError("concat operand length mismatch")
  if axis == 0:
    if lc != rc:
      raise ValueError(f"concat axis=0 column mismatch: {lc} != {rc}")
    return tuple(check_u16(v, "lhs") for v in lhs) + tuple(check_u16(v, "rhs") for v in rhs)
  if axis == 1:
    if lr != rr:
      raise ValueError(f"concat axis=1 row mismatch: {lr} != {rr}")
    out: list[int] = []
    for r in range(lr):
      out.extend(check_u16(v, "lhs") for v in lhs[r * lc : (r + 1) * lc])
      out.extend(check_u16(v, "rhs") for v in rhs[r * rc : (r + 1) * rc])
    return tuple(out)
  raise ValueError(f"concat axis must be 0 or 1, got {axis}")


def eval_logical_pow_bf16(x_logical: bytes, ledger: OracleLedger, *, frm: int = FRM_RNE) -> bytes:
  """Independent logical BF16 square oracle: `Y[i] = narrow_rne(fmul(widen(X[i]), widen(X[i])))`.

  Operates directly on logical user bytes without importing or sharing any adapter index code.
  """
  lanes = bf16_unpack(x_logical)
  out_lanes = eval_rvv_square_bf16(lanes, ledger, frm=frm)
  return bf16_pack(out_lanes)


def eval_logical_matmul_bf16(
  a_logical: bytes,
  b_logical: bytes,
  *,
  m: int,
  n: int,
  k: int,
  tk_schedule: Sequence[int],
  ledger: OracleLedger,
  m_mask: int | None = None,
  n_masks: Sequence[int] | None = None,
  frm: int = FRM_RNE,
) -> bytes:
  """Independent logical row-major BF16 matmul oracle (`A[m,k] @ B[k,n] -> Y[m,n]`).

  Reads directly from logical row-major user inputs (`A[r, kk]` at `2*(r*k + kk)`, `B[kk, c]` at
  `2*(kk*n + c)`) and writes directly to logical row-major `Y[r, c]` at `2*(r*n + c)`. Never
  shares any indexing code with `cu_v4_adapter.py`, preventing pack/unpack same-bug cancellation.
  """
  if not (1 <= m <= 16) or n < 1 or k < 1:
    raise ValueError(f"invalid logical matmul shape ({m}, {n}, {k})")
  if len(a_logical) != 2 * m * k:
    raise ValueError(f"a_logical length {len(a_logical)} != 2*{m}*{k}")
  if len(b_logical) != 2 * k * n:
    raise ValueError(f"b_logical length {len(b_logical)} != 2*{k}*{n}")
  if not tk_schedule or any(t not in (1, 2) for t in tk_schedule) or sum(tk_schedule) != k:
    raise ValueError(f"invalid tk_schedule {tk_schedule!r} for k={k}")

  num_blocks = len(n_masks) if n_masks is not None else (n + 15) // 16
  active_rows = tuple(range(m)) if m_mask is None else tuple(i for i in range(16) if (m_mask >> i) & 1)
  if len(active_rows) != m:
    raise ValueError(f"m_mask 0x{m_mask or 0:x} active count {len(active_rows)} != m={m}")
  if active_rows != tuple(range(m)):
    raise ValueError(
      f"m_mask 0x{m_mask or 0:x} must be a contiguous prefix mask ((1<<{m})-1) matching VME MSETTM"
    )

  if n_masks is not None:
    if num_blocks < 1:
      raise ValueError("n_masks must be non-empty")
    block_col_lists = [tuple(j for j in range(16) if (mask >> j) & 1) for mask in n_masks]
    for b_idx, (mask, cols) in enumerate(zip(n_masks, block_col_lists, strict=True)):
      if cols != tuple(range(len(cols))):
        raise ValueError(
          f"n_masks[{b_idx}] 0x{mask:x} must be a contiguous prefix mask matching VME MSETTN"
        )
    if sum(len(cols) for cols in block_col_lists) != n:
      raise ValueError("n_masks active column total != n")
  else:
    block_col_lists = [tuple(range(min(16, n - 16 * b))) for b in range(num_blocks)]

  y_lanes = [0] * (m * n)
  col_base = 0
  for b_cols in block_col_lists:
    tn = len(b_cols)
    if tn == 0:
      continue
    acc: tuple[tuple[int, ...], ...] = ((0,) * 16,) * 16
    kk = 0
    for tk in tk_schedule:
      a_tile = [[0] * tk for _ in range(16)]
      b_tile = [[0] * tk for _ in range(16)]
      for t in range(tk):
        k_idx = kk + t
        for r_log, r_phys in enumerate(active_rows):
          a_tile[r_phys][t] = struct.unpack_from("<H", a_logical, 2 * (r_log * k + k_idx))[0]
        for c_off, c_phys in enumerate(b_cols):
          c_log = col_base + c_off
          b_tile[c_phys][t] = struct.unpack_from("<H", b_logical, 2 * (k_idx * n + c_log))[0]
      step_res = vtfmm_tile(
        acc, a_tile, b_tile, tm=max(active_rows) + 1, tn=max(b_cols) + 1, tk=tk, frm=frm
      )
      acc = step_res.tile
      ledger.add_vme(step_res.fflags_delta)
      kk += tk

    for r_log, r_phys in enumerate(active_rows):
      row_fp32 = tuple(acc[r_phys][c_phys] for c_phys in b_cols)
      row_bf16 = eval_rvv_narrow(row_fp32, ledger, frm=frm)
      for c_off, val in enumerate(row_bf16):
        y_lanes[r_log * n + col_base + c_off] = val
    col_base += tn

  return bf16_pack(y_lanes)


def eval_logical_matmul_relu_bf16(
  a_logical: bytes,
  b_logical: bytes,
  *,
  m: int,
  n: int,
  k: int,
  tk_schedule: Sequence[int],
  ledger: OracleLedger,
  m_mask: int | None = None,
  n_masks: Sequence[int] | None = None,
  frm: int = FRM_RNE,
) -> tuple[bytes, bytes]:
  """Independent logical Ex4 oracle: `C = N(M(A, B))`, `Y = N(fmax(W(C), +0.0))`.

  Operates directly on logical row-major user inputs without sharing any adapter indexing code.
  Accumulates VME flags + drain `narrow_rne` flags + RVV `vfmax.vv` + final `narrow_rne` flags
  into `ledger` and returns `(y_logical, c_logical)`.
  """
  c_logical = eval_logical_matmul_bf16(
    a_logical,
    b_logical,
    m=m,
    n=n,
    k=k,
    tk_schedule=tk_schedule,
    ledger=ledger,
    m_mask=m_mask,
    n_masks=n_masks,
    frm=frm,
  )
  y_lanes = eval_rvv_relu_bf16(bf16_unpack(c_logical), ledger, frm=frm)
  return bf16_pack(y_lanes), c_logical


def eval_logical_matmul_add_matmul_bf16(
  a_logical: bytes,
  b_logical: bytes,
  d_logical: bytes,
  w_logical: bytes,
  *,
  m: int = 16,
  n: int = 32,
  k1: int = 32,
  k2: int = 32,
  tk1_schedule: Sequence[int] = (2,) * 16,
  tk2_schedule: Sequence[int] = (2,) * 16,
  ledger: OracleLedger,
  m_mask: int | None = None,
  n_masks: Sequence[int] | None = None,
  frm: int = FRM_RNE,
) -> dict[str, bytes]:
  """Independent logical Ex5 oracle: `C=N(M(A,B))`, `T=N(fadd(W(C),W(D)))`, `TK=T^T`, `Y=N(M(T,W))`.

  Operates directly on logical row-major user inputs without sharing any adapter indexing code.
  Accumulates all VME and RVV flags across Stage 1, RVV Add, and Stage 2 into `ledger` and returns
  `{"C": c_logical, "T": t_logical, "TK": tk_k_major, "Y": y_logical}` where `TK[k, m] = T[m, k]`.
  """
  if len(d_logical) != 2 * m * k2:
    raise ValueError(f"d_logical length {len(d_logical)} != 2*{m}*{k2}")
  if len(w_logical) != 2 * k2 * n:
    raise ValueError(f"w_logical length {len(w_logical)} != 2*{k2}*{n}")

  c_logical = eval_logical_matmul_bf16(
    a_logical,
    b_logical,
    m=m,
    n=k2,
    k=k1,
    tk_schedule=tk1_schedule,
    ledger=ledger,
    m_mask=m_mask,
    n_masks=None,
    frm=frm,
  )
  t_lanes = eval_rvv_add_bf16(bf16_unpack(c_logical), bf16_unpack(d_logical), ledger, frm=frm)
  t_logical = bf16_pack(t_lanes)
  tk_lanes = eval_transpose_2d(t_lanes, m, k2)
  tk_k_major = bf16_pack(tk_lanes)
  y_logical = eval_logical_matmul_bf16(
    t_logical,
    w_logical,
    m=m,
    n=n,
    k=k2,
    tk_schedule=tk2_schedule,
    ledger=ledger,
    m_mask=m_mask,
    n_masks=n_masks,
    frm=frm,
  )
  return {"C": c_logical, "T": t_logical, "TK": tk_k_major, "Y": y_logical}


def make_expected(outputs: Mapping[str, bytes], ledger: OracleLedger) -> CuExpected:
  """Build a `CuExpected` entry from independent oracle output bytes and separate flag ledger."""
  return CuExpected(outputs=dict(outputs), vme_flags=ledger.vme_flags, rvv_flags=ledger.rvv_flags)


__all__ = [
  "BF16_CANONICAL_QNAN",
  "BF16_HALF",
  "BF16_MAX",
  "BF16_NEG_INF",
  "BF16_NEG_MAX",
  "BF16_NEG_ONE",
  "BF16_NEG_ZERO",
  "BF16_ONE",
  "BF16_POS_INF",
  "BF16_POS_ZERO",
  "BF16_QUARTER",
  "BF16_SNAN",
  "BF16_THREE",
  "BF16_TWO",
  "FLAG_DZ",
  "FLAG_NV",
  "FLAG_NX",
  "FLAG_OF",
  "FLAG_UF",
  "FP32_HALF",
  "FP32_NEG_1P5",
  "FP32_NEG_ONE",
  "FP32_NEG_ZERO",
  "FP32_ONE",
  "FP32_POS_ZERO",
  "FP32_QUARTER",
  "FP32_THREE",
  "FP32_TWO",
  "FRM_RNE",
  "OracleLedger",
  "bf16_from_int_quarter",
  "bf16_pack",
  "bf16_unpack",
  "eval_concat_2d",
  "eval_logical_matmul_add_matmul_bf16",
  "eval_logical_matmul_bf16",
  "eval_logical_matmul_relu_bf16",
  "eval_logical_pow_bf16",
  "eval_rvv_add_bf16",
  "eval_rvv_affine_bf16",
  "eval_rvv_binary",
  "eval_rvv_narrow",
  "eval_rvv_relu_bf16",
  "eval_rvv_square_bf16",
  "eval_rvv_widen",
  "eval_transpose_2d",
  "eval_vme_matmul_bf16",
  "eval_vme_matmul_fp32",
  "fp32_pack",
  "fp32_unpack",
  "make_asymmetric_bf16_lanes",
  "make_expected",
  "narrow_fp32_to_bf16",
]
