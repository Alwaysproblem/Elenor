"""V4-25: Pure-integer deterministic input catalog and independent oracle for N=4 examples & AT-06.

Strictly zero `float` and zero `struct.pack("<f", ...)` anywhere in this module (enforced by AST tests).
All floating-point/BF16 arithmetic delegates 100% to `cu_v4_oracle.py` (pure integer/Fraction) and
all physical tensor packing/unpacking delegates 100% to `cu_v4_adapter.py`.

Separation of concerns:
- `build_example_inputs(...)` returns ONLY logical & packed physical input bytes (ZERO expected outputs
  or flags) and is safe to invoke during `prepare`.
- `evaluate_example_oracle(...)` independently evaluates pure-integer mathematical expectations and
  intermediates and is ONLY invoked during `verify` (never during `prepare` or DUT execution).
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from hardware.coral_nexus.verification.checkers.cu_regrade import CuExpected
from hardware.coral_nexus.verification.oracle.cu_v4_adapter import (
  pack_a,
  pack_b,
  pack_d,
  pack_identity,
  pack_w,
  pack_y,
  unpack_identity,
  unpack_y,
)
from hardware.coral_nexus.verification.oracle.cu_v4_oracle import (
  BF16_HALF,
  BF16_MAX,
  BF16_NEG_ONE,
  BF16_ONE,
  BF16_POS_ZERO,
  BF16_QUARTER,
  BF16_SNAN,
  BF16_TWO,
  OracleLedger,
  bf16_from_int_quarter,
  bf16_pack,
  bf16_unpack,
  eval_logical_matmul_add_matmul_bf16,
  eval_logical_matmul_bf16,
  eval_logical_matmul_relu_bf16,
  eval_logical_pow_bf16,
  eval_rvv_add_bf16,
  make_asymmetric_bf16_lanes,
  make_expected,
)

FORMAL_EXAMPLES: tuple[str, ...] = (
  "cu_n4_pow",
  "cu_n4_matmul",
  "cu_n4_matmul_kloop",
  "cu_n4_matmul_relu",
  "cu_n4_matmul_add_matmul",
)

SUPPORTED_INPUT_SPECS: tuple[str, ...] = ("default_v4_25", "alt_unseen_v1")

# Exact pure-integer BF16 bit constants (no float literals)
_BF16_2P127 = 0x7F00  # 2^127 (square overflows to +Inf -> FLAG_OF | FLAG_NX)
_BF16_4 = 0x4080  # +4.0
_BF16_NEG_2 = 0xC000  # -2.0
_BF16_8 = 0x4100  # +8.0
_BF16_2M4 = 0x3D80  # +2^-4
_BF16_2M8 = 0x3B80  # +2^-8
_BF16_2M9 = 0x3B00  # +2^-9
_BF16_2M10 = 0x3A80  # +2^-10
_BF16_POS_2M68 = 0x1D80  # +2^-68
_BF16_NEG_2M68 = 0x9D80  # -2^-68


@dataclass(frozen=True)
class ExampleSpec:
  name: str
  row_prefix: str
  binding_path: str
  task_pairs: int
  useful_macs_per_ctx: int
  output_bytes_per_ctx: int
  input_names: tuple[str, ...]
  output_names: tuple[str, ...]
  default_max_cycles: int
  default_epoch: int
  shapes: Mapping[str, tuple[int, ...]]


EXAMPLE_SPECS: dict[str, ExampleSpec] = {
  "cu_n4_pow": ExampleSpec(
    name="cu_n4_pow",
    row_prefix="ex1_pow",
    binding_path="hardware/coral_nexus/kernels/bindings/cu_n4_pow.yaml",
    task_pairs=0,
    useful_macs_per_ctx=0,
    output_bytes_per_ctx=16,
    input_names=("X",),
    output_names=("Y",),
    default_max_cycles=120000,
    default_epoch=2501,
    shapes={"X": (8,), "Y": (8,)},
  ),
  "cu_n4_matmul": ExampleSpec(
    name="cu_n4_matmul",
    row_prefix="ex2_matmul",
    binding_path="hardware/coral_nexus/kernels/bindings/cu_n4_matmul.yaml",
    task_pairs=2,
    useful_macs_per_ctx=16384,
    output_bytes_per_ctx=1024,
    input_names=("A", "B"),
    output_names=("Y",),
    default_max_cycles=250000,
    default_epoch=2502,
    shapes={"A": (16, 32), "B": (32, 32), "Y": (16, 32)},
  ),
  "cu_n4_matmul_kloop": ExampleSpec(
    name="cu_n4_matmul_kloop",
    row_prefix="ex3_matmul_kloop",
    binding_path="hardware/coral_nexus/kernels/bindings/cu_n4_matmul_kloop.yaml",
    task_pairs=2,
    useful_macs_per_ctx=131072,
    output_bytes_per_ctx=1024,
    input_names=("A", "B"),
    output_names=("Y",),
    default_max_cycles=600000,
    default_epoch=2503,
    shapes={"A": (16, 256), "B": (256, 32), "Y": (16, 32)},
  ),
  "cu_n4_matmul_relu": ExampleSpec(
    name="cu_n4_matmul_relu",
    row_prefix="ex4_matmul_relu",
    binding_path="hardware/coral_nexus/kernels/bindings/cu_n4_matmul_relu.yaml",
    task_pairs=2,
    useful_macs_per_ctx=16384,
    output_bytes_per_ctx=1024,
    input_names=("A", "B"),
    output_names=("Y",),
    default_max_cycles=150000,
    default_epoch=2504,
    shapes={"A": (16, 32), "B": (32, 32), "Y": (16, 32)},
  ),
  "cu_n4_matmul_add_matmul": ExampleSpec(
    name="cu_n4_matmul_add_matmul",
    row_prefix="ex5_matmul_add_matmul",
    binding_path="hardware/coral_nexus/kernels/bindings/cu_n4_matmul_add_matmul.yaml",
    task_pairs=2,
    useful_macs_per_ctx=32768,
    output_bytes_per_ctx=1024,
    input_names=("A", "B", "D", "W"),
    output_names=("Y",),
    default_max_cycles=250000,
    default_epoch=2505,
    shapes={"A": (16, 32), "B": (32, 32), "D": (16, 32), "W": (32, 32), "Y": (16, 32)},
  ),
}


@dataclass(frozen=True)
class ExampleInputBundle:
  """Inputs-only bundle (ZERO expected outputs or flags)."""

  example: str
  input_spec_id: str
  logical_by_ctx: dict[int, dict[str, bytes]]
  packed_by_ctx: dict[int, dict[str, bytes]]
  logical_sha256: dict[str, dict[str, str]]
  packed_sha256: dict[str, dict[str, str]]


@dataclass(frozen=True)
class ExampleOracleBundle:
  """Independent pure-integer oracle output bundle (used ONLY during `verify`)."""

  example: str
  expected_by_ctx: dict[int, CuExpected]
  logical_y_by_ctx: dict[int, bytes]
  intermediates_by_ctx: dict[int, dict[str, bytes]]


def _sha256(data: bytes) -> str:
  return hashlib.sha256(data).hexdigest()


def _ex1_logical(spec_id: str) -> dict[int, dict[str, bytes]]:
  if spec_id == "default_v4_25":
    x0 = bf16_pack(
      [
        BF16_ONE,
        BF16_TWO,
        bf16_from_int_quarter(-3),
        bf16_from_int_quarter(10),
        _BF16_2P127,
        BF16_QUARTER,
        bf16_from_int_quarter(-12),
        bf16_from_int_quarter(5),
      ]
    )
    x1 = bf16_pack(
      [BF16_ONE, BF16_TWO, BF16_HALF, BF16_NEG_ONE, BF16_SNAN, _BF16_4, BF16_QUARTER, _BF16_NEG_2]
    )
  elif spec_id == "alt_unseen_v1":
    x0 = bf16_pack(
      [
        bf16_from_int_quarter(6),
        bf16_from_int_quarter(-5),
        _BF16_2P127,
        bf16_from_int_quarter(9),
        BF16_HALF,
        bf16_from_int_quarter(-7),
        bf16_from_int_quarter(11),
        BF16_NEG_ONE,
      ]
    )
    x1 = bf16_pack(
      [_BF16_4, BF16_NEG_ONE, BF16_SNAN, BF16_HALF, BF16_QUARTER, BF16_TWO, _BF16_NEG_2, BF16_ONE]
    )
  else:
    raise ValueError(f"unsupported input_spec_id: {spec_id!r}")
  return {0: {"X": x0}, 1: {"X": x1}}


def _ex2_logical(spec_id: str) -> dict[int, dict[str, bytes]]:
  if spec_id == "default_v4_25":
    s0, s1_a, s1_b = 0, 41, 53
    ov_r, ov_c, ov_k = 3, 21, 5
  elif spec_id == "alt_unseen_v1":
    s0, s1_a, s1_b = 3, 67, 79
    ov_r, ov_c, ov_k = 7, 19, 9
  else:
    raise ValueError(f"unsupported input_spec_id: {spec_id!r}")

  a0 = [
    bf16_from_int_quarter(4 * ((((r * 5 + kk * 3 + 1 + s0) % 5) - 2) or 1))
    for r in range(16)
    for kk in range(32)
  ]
  b0 = [
    bf16_from_int_quarter(4 * ((((kk * 7 + c * 3 + 2 + s0) % 5) - 2) or -1))
    for kk in range(32)
    for c in range(32)
  ]
  for r in range(16):
    a0[r * 32 + ov_k] = _BF16_2P127 if r == ov_r else BF16_POS_ZERO
  for c in range(32):
    b0[ov_k * 32 + c] = _BF16_2P127 if c == ov_c else BF16_POS_ZERO

  a1 = list(make_asymmetric_bf16_lanes(16, 32, seed=s1_a))
  b1 = list(make_asymmetric_bf16_lanes(32, 32, seed=s1_b))
  a1[0 * 32 + 0] = BF16_ONE
  b1[0 * 32 + 0] = BF16_ONE
  a1[0 * 32 + 1] = _BF16_2M10
  b1[1 * 32 + 0] = BF16_ONE
  return {0: {"A": bf16_pack(a0), "B": bf16_pack(b0)}, 1: {"A": bf16_pack(a1), "B": bf16_pack(b1)}}


def _ex3_logical(spec_id: str) -> dict[int, dict[str, bytes]]:
  """Pure-integer 16x32x256 K-loop inputs across all 8 K slices (zero float)."""
  if spec_id == "default_v4_25":
    bias0, bias1 = 0, 0
  elif spec_id == "alt_unseen_v1":
    bias0, bias1 = 2, 3
  else:
    raise ValueError(f"unsupported input_spec_id: {spec_id!r}")

  a0 = [BF16_POS_ZERO] * (16 * 256)
  b0 = [BF16_POS_ZERO] * (256 * 32)
  for s in range(8):
    k0 = s * 32
    for r in range(16):
      q = ((r + s + 1 + bias0) % 5) - 2
      a0[r * 256 + k0] = bf16_from_int_quarter(q)
    for c in range(32):
      q = ((c * 3 + s + 1 + bias0) % 7) - 3
      b0[k0 * 32 + c] = bf16_from_int_quarter(q)
  # OVF-MUL-01 at row 0, col 0, slice 7 (k=255): 2^127 * 2^127 -> +Inf (vme=FLAG_OF, rvv=0)
  a0[0 * 256 + 255] = _BF16_2P127
  b0[255 * 32 + 0] = _BF16_2P127

  a1 = [BF16_POS_ZERO] * (16 * 256)
  b1 = [BF16_POS_ZERO] * (256 * 32)
  for s in range(8):
    k0 = s * 32 + 1
    for r in range(16):
      q2 = (((r * 5 + s + 2 + bias1) % 7) - 3) * 2
      a1[r * 256 + k0] = bf16_from_int_quarter(q2)
    for c in range(32):
      q2 = (((c + 2 * s + 1 + bias1) % 5) - 2) * 2
      b1[k0 * 32 + c] = bf16_from_int_quarter(q2)
  # Exact RVV narrow NX on row 1, col 17 (B1): 8.0 + 2^-8 -> inexact RNE narrow
  a1[1 * 256 + 0] = _BF16_8
  b1[0 * 32 + 17] = BF16_ONE
  a1[1 * 256 + 2] = _BF16_2M8
  b1[2 * 32 + 17] = BF16_ONE
  return {0: {"A": bf16_pack(a0), "B": bf16_pack(b0)}, 1: {"A": bf16_pack(a1), "B": bf16_pack(b1)}}


def _ex4_logical(spec_id: str) -> dict[int, dict[str, bytes]]:
  if spec_id == "default_v4_25":
    bias0, bias1 = 0, 0
    neg_r, neg_c = 1, 1
  elif spec_id == "alt_unseen_v1":
    bias0, bias1 = 2, 1
    neg_r, neg_c = 2, 3
  else:
    raise ValueError(f"unsupported input_spec_id: {spec_id!r}")

  a0 = [BF16_POS_ZERO] * (16 * 32)
  b0 = [BF16_POS_ZERO] * (32 * 32)
  for k_idx in (2, 4, 6, 8):
    for r in range(1, 16):
      q = ((r * 3 + k_idx + bias0) % 5) - 2
      if q == 0:
        q = 2 if ((r + k_idx) & 1) == 0 else -2
      a0[r * 32 + k_idx] = bf16_from_int_quarter(q * 2)
    for c in range(1, 32):
      q = ((c * 7 + k_idx + bias0) % 5) - 2
      if q == 0:
        q = -2 if ((c + k_idx) & 1) == 0 else 2
      b0[k_idx * 32 + c] = bf16_from_int_quarter(q * 2)
  a0[0 * 32 + 0] = BF16_MAX
  b0[0 * 32 + 0] = BF16_MAX

  a1 = [BF16_POS_ZERO] * (16 * 32)
  b1 = [BF16_POS_ZERO] * (32 * 32)
  for k_idx in (2, 4, 6, 8):
    for r in range(16):
      if r == neg_r:
        continue
      q = ((r * 7 + k_idx + 1 + bias1) % 5) - 2
      if q == 0:
        q = -2 if ((r + k_idx) & 1) == 0 else 2
      a1[r * 32 + k_idx] = bf16_from_int_quarter(q * 2)
    for c in range(32):
      q = ((c * 3 + k_idx + 2 + bias1) % 5) - 2
      if q == 0:
        q = 2 if ((c + k_idx) & 1) == 0 else -2
      b1[k_idx * 32 + c] = bf16_from_int_quarter(q * 2)
  # Isolated signed-zero + intermediate-narrow witness at (neg_r, neg_c), k=0:
  # M = -2^-136 (vme=0) -> C = -0.0 (0x8000, rvv=UF|NX) -> ReLU Y = +0.0 (0x0000)
  a1[neg_r * 32 + 0] = _BF16_NEG_2M68
  b1[0 * 32 + neg_c] = _BF16_POS_2M68
  return {0: {"A": bf16_pack(a0), "B": bf16_pack(b0)}, 1: {"A": bf16_pack(a1), "B": bf16_pack(b1)}}


def _ex5_logical(spec_id: str) -> dict[int, dict[str, bytes]]:
  if spec_id == "default_v4_25":
    b0_off, b1_off = 0, 0
  elif spec_id == "alt_unseen_v1":
    b0_off, b1_off = 1, 2
  else:
    raise ValueError(f"unsupported input_spec_id: {spec_id!r}")

  a0 = [BF16_POS_ZERO] * (16 * 32)
  b0 = [BF16_POS_ZERO] * (32 * 32)
  d0 = [BF16_POS_ZERO] * (16 * 32)
  w0 = [BF16_POS_ZERO] * (32 * 32)
  for k1 in (2, 4, 6):
    for m in range(1, 16):
      q = 2 if ((m * 3 + k1 + b0_off) % 3 == 0) else (-2 if ((m + k1) & 1) else 4)
      a0[m * 32 + k1] = bf16_from_int_quarter(q)
    for k2 in range(1, 32):
      q = -2 if ((k2 * 5 + k1 + b0_off) % 3 == 0) else (2 if ((k2 + k1) & 1) else 4)
      b0[k1 * 32 + k2] = bf16_from_int_quarter(q)
  for m in range(1, 16):
    for k2 in range(1, 32):
      if (m + 2 * k2 + b0_off) % 3 == 0:
        d0[m * 32 + k2] = BF16_HALF if m < k2 else BF16_NEG_ONE
      elif (m * 7 + k2 + b0_off) % 5 == 0:
        d0[m * 32 + k2] = BF16_ONE
  for k2 in (2, 5, 11, 15, 16, 19, 25, 31):
    for n in range(1, 32):
      q = 2 if ((k2 * 3 + n * 7 + b0_off) % 4 == 0) else (-2 if ((k2 + n) & 1) else 0)
      if q != 0:
        w0[k2 * 32 + n] = bf16_from_int_quarter(q)
  d0[0 * 32 + 0] = BF16_MAX
  w0[0 * 32 + 0] = BF16_MAX

  a1 = [BF16_POS_ZERO] * (16 * 32)
  b1 = [BF16_POS_ZERO] * (32 * 32)
  d1 = [BF16_POS_ZERO] * (16 * 32)
  w1 = [BF16_POS_ZERO] * (32 * 32)
  for k1 in (4, 6, 8):
    for m in range(3, 16):
      q = -2 if ((m * 7 + k1 + b1_off) % 3 == 0) else (4 if ((m + k1) & 1) else 2)
      a1[m * 32 + k1] = bf16_from_int_quarter(q)
    for k2 in range(4, 32):
      q = 2 if ((k2 * 7 + k1 + 1 + b1_off) % 3 == 0) else (-2 if ((k2 + k1) & 1) else 4)
      b1[k1 * 32 + k2] = bf16_from_int_quarter(q)
  for m in range(3, 16):
    for k2 in range(4, 32):
      if (2 * m + k2 + b1_off) % 3 == 0:
        d1[m * 32 + k2] = BF16_ONE if m > k2 else BF16_HALF
      elif (m * 3 + k2 * 7 + b1_off) % 5 == 0:
        d1[m * 32 + k2] = BF16_NEG_ONE
  for k2 in (4, 7, 13, 15, 16, 19, 23, 31):
    for n in range(3, 32):
      q = -2 if ((k2 * 5 + n * 3 + b1_off) % 4 == 0) else (2 if ((k2 + n) & 1) else 0)
      if q != 0:
        w1[k2 * 32 + n] = bf16_from_int_quarter(q)

  # Witness 1 (C-narrow sensitivity) at (m=1, k2=1, n=1)
  a1[1 * 32 + 0] = BF16_ONE
  a1[1 * 32 + 1] = _BF16_2M4
  b1[0 * 32 + 1] = BF16_ONE
  b1[1 * 32 + 1] = _BF16_2M4
  d1[1 * 32 + 1] = _BF16_2M8
  w1[1 * 32 + 1] = BF16_ONE
  # Witness 2 (T-narrow sensitivity) at (m=2, k2=2, n=2)
  a1[2 * 32 + 2] = BF16_ONE
  b1[2 * 32 + 2] = BF16_ONE
  b1[2 * 32 + 3] = _BF16_2M8
  d1[2 * 32 + 2] = _BF16_2M8
  w1[2 * 32 + 2] = BF16_ONE
  w1[3 * 32 + 2] = BF16_ONE

  return {
    0: {"A": bf16_pack(a0), "B": bf16_pack(b0), "D": bf16_pack(d0), "W": bf16_pack(w0)},
    1: {"A": bf16_pack(a1), "B": bf16_pack(b1), "D": bf16_pack(d1), "W": bf16_pack(w1)},
  }


def pack_example_inputs(
  example_name: str, logical_by_ctx: Mapping[int, Mapping[str, bytes]]
) -> dict[int, dict[str, bytes]]:
  """Pack logical inputs into physical DUT tensors via `cu_v4_adapter`."""
  packed: dict[int, dict[str, bytes]] = {}
  for ctx, tensors in logical_by_ctx.items():
    if example_name == "cu_n4_pow":
      packed[ctx] = {"X": pack_identity(tensors["X"], shape=(8,), tensor_name=f"X_ctx{ctx}").physical_bytes}
    elif example_name in ("cu_n4_matmul", "cu_n4_matmul_relu"):
      packed[ctx] = {
        "A": pack_a(tensors["A"], m=16, k=32, tensor_name=f"A_ctx{ctx}").physical_bytes,
        "B": pack_b(tensors["B"], k=32, n=32, tensor_name=f"B_ctx{ctx}").physical_bytes,
      }
    elif example_name == "cu_n4_matmul_kloop":
      packed[ctx] = {
        "A": pack_a(tensors["A"], m=16, k=256, tensor_name=f"A_ctx{ctx}").physical_bytes,
        "B": pack_b(tensors["B"], k=256, n=32, tensor_name=f"B_ctx{ctx}").physical_bytes,
      }
    elif example_name == "cu_n4_matmul_add_matmul":
      packed[ctx] = {
        "A": pack_a(tensors["A"], m=16, k=32, tensor_name=f"A_ctx{ctx}").physical_bytes,
        "B": pack_b(tensors["B"], k=32, n=32, tensor_name=f"B_ctx{ctx}").physical_bytes,
        "D": pack_d(tensors["D"], m=16, n=32, tensor_name=f"D_ctx{ctx}").physical_bytes,
        "W": pack_w(tensors["W"], k=32, n=32, tensor_name=f"W_ctx{ctx}").physical_bytes,
      }
    else:
      raise ValueError(f"unknown formal example: {example_name!r}")
  return packed


def unpack_example_output(example_name: str, physical_y: bytes, *, ctx: int = 0) -> bytes:
  """Unpack physical DUT output `Y` back into logical user layout."""
  if example_name == "cu_n4_pow":
    return unpack_identity(physical_y, shape=(8,), tensor_name=f"Y_ctx{ctx}").logical_bytes
  if example_name in ("cu_n4_matmul", "cu_n4_matmul_kloop", "cu_n4_matmul_relu", "cu_n4_matmul_add_matmul"):
    return unpack_y(physical_y, m=16, n=32, tensor_name=f"Y_ctx{ctx}").logical_bytes
  raise ValueError(f"unknown formal example: {example_name!r}")


def build_example_inputs(example_name: str, input_spec_id: str = "default_v4_25") -> ExampleInputBundle:
  """Build pure-integer logical & packed inputs for one formal example (ZERO expected outputs)."""
  if example_name == "cu_n4_pow":
    logical = _ex1_logical(input_spec_id)
  elif example_name == "cu_n4_matmul":
    logical = _ex2_logical(input_spec_id)
  elif example_name == "cu_n4_matmul_kloop":
    logical = _ex3_logical(input_spec_id)
  elif example_name == "cu_n4_matmul_relu":
    logical = _ex4_logical(input_spec_id)
  elif example_name == "cu_n4_matmul_add_matmul":
    logical = _ex5_logical(input_spec_id)
  else:
    raise ValueError(f"unknown formal example: {example_name!r}")

  packed = pack_example_inputs(example_name, logical)
  logical_sha = {
    f"ctx{c}": {k: _sha256(v) for k, v in sorted(d.items())} for c, d in sorted(logical.items())
  }
  packed_sha = {f"ctx{c}": {k: _sha256(v) for k, v in sorted(d.items())} for c, d in sorted(packed.items())}
  return ExampleInputBundle(
    example=example_name,
    input_spec_id=input_spec_id,
    logical_by_ctx=logical,
    packed_by_ctx=packed,
    logical_sha256=logical_sha,
    packed_sha256=packed_sha,
  )


def evaluate_example_oracle(
  example_name: str, logical_inputs_by_ctx: Mapping[int, Mapping[str, bytes]]
) -> ExampleOracleBundle:
  """Pure-integer independent oracle evaluation (NEVER called during `prepare` or DUT execution)."""
  expected_by_ctx: dict[int, CuExpected] = {}
  logical_y_by_ctx: dict[int, bytes] = {}
  intermediates_by_ctx: dict[int, dict[str, bytes]] = {}

  for ctx, tensors in sorted(logical_inputs_by_ctx.items()):
    led = OracleLedger()
    if example_name == "cu_n4_pow":
      y_log = eval_logical_pow_bf16(tensors["X"], led)
      y_phys = pack_identity(y_log, shape=(8,), tensor_name=f"Y_ctx{ctx}").physical_bytes
      expected_by_ctx[ctx] = make_expected({"Y": y_phys}, led)
      logical_y_by_ctx[ctx] = y_log
      intermediates_by_ctx[ctx] = {}
    elif example_name == "cu_n4_matmul":
      y_log = eval_logical_matmul_bf16(
        tensors["A"], tensors["B"], m=16, n=32, k=32, tk_schedule=(2,) * 16, ledger=led
      )
      y_phys = pack_y(y_log, m=16, n=32, tensor_name=f"Y_ctx{ctx}").physical_bytes
      expected_by_ctx[ctx] = make_expected({"Y": y_phys}, led)
      logical_y_by_ctx[ctx] = y_log
      intermediates_by_ctx[ctx] = {}
    elif example_name == "cu_n4_matmul_kloop":
      y_log = eval_logical_matmul_bf16(
        tensors["A"], tensors["B"], m=16, n=32, k=256, tk_schedule=(2,) * 128, ledger=led
      )
      y_phys = pack_y(y_log, m=16, n=32, tensor_name=f"Y_ctx{ctx}").physical_bytes
      expected_by_ctx[ctx] = make_expected({"Y": y_phys}, led)
      logical_y_by_ctx[ctx] = y_log
      intermediates_by_ctx[ctx] = {}
    elif example_name == "cu_n4_matmul_relu":
      y_log, c_log = eval_logical_matmul_relu_bf16(
        tensors["A"], tensors["B"], m=16, n=32, k=32, tk_schedule=(2,) * 16, ledger=led
      )
      y_phys = pack_y(y_log, m=16, n=32, tensor_name=f"Y_ctx{ctx}").physical_bytes
      expected_by_ctx[ctx] = make_expected({"Y": y_phys}, led)
      logical_y_by_ctx[ctx] = y_log
      intermediates_by_ctx[ctx] = {"C": c_log, "Y": y_log}
    elif example_name == "cu_n4_matmul_add_matmul":
      res = eval_logical_matmul_add_matmul_bf16(
        tensors["A"], tensors["B"], tensors["D"], tensors["W"], ledger=led
      )
      y_log = res["Y"]
      y_phys = pack_y(y_log, m=16, n=32, tensor_name=f"Y_ctx{ctx}").physical_bytes
      expected_by_ctx[ctx] = make_expected({"Y": y_phys}, led)
      logical_y_by_ctx[ctx] = y_log
      intermediates_by_ctx[ctx] = {
        "C": res["C"],
        "D": tensors["D"],
        "T": res["T"],
        "TK": res["TK"],
        "Y": y_log,
      }
    else:
      raise ValueError(f"unknown formal example: {example_name!r}")

  return ExampleOracleBundle(
    example=example_name,
    expected_by_ctx=expected_by_ctx,
    logical_y_by_ctx=logical_y_by_ctx,
    intermediates_by_ctx=intermediates_by_ctx,
  )


# ---------------------------------------------------------------------------
# Pure-Integer AT-06a (Tail-Mask + Differing Configs + Dual-Side RVV Access)
# and AT-06b (Same-Owner RVV + Independent Matrix Overlap) Inputs & Oracles
# ---------------------------------------------------------------------------


def build_at06a_tail_diffcfg_inputs() -> dict[int, dict[str, bytes]]:
  """Pure-integer inputs for AT-06a dual-context pure-RVV v4 run.

  - ctx0 (Slot A, `e32,m2`, `vl=5 < VLMAX=8`): 8 BF16 elements (16B) where lanes 0..4 are active
    (lane 2 = `2^127` -> square overflows to `+Inf`, setting `FLAG_OF|FLAG_NX`), and inactive tail
    lanes 5..7 hold BF16 `sNaN` (`0x7F81`) which MUST NOT raise `FLAG_NV`!
  - ctx1 (Slot B, `e32,m1`, `vl=4`, differing `vtype` and `vl`): two 4-element BF16 vectors `X, B`
    (8B each) where lane 1 holds active `sNaN` (`0x7F81`) and other lanes are exact powers-of-2
    -> `vfadd.vv` + `vfncvtbf16.f.f.w` sets `FLAG_NV` ONLY (`OF=NX=0`)!
  """
  x0 = bf16_pack(
    [
      BF16_ONE,
      BF16_TWO,
      _BF16_2P127,
      bf16_from_int_quarter(-3),
      bf16_from_int_quarter(6),
      BF16_SNAN,
      BF16_SNAN,
      BF16_SNAN,
    ]
  )
  x1 = bf16_pack([BF16_ONE, BF16_SNAN, BF16_TWO, BF16_HALF])
  b1 = bf16_pack([BF16_TWO, BF16_ONE, BF16_NEG_ONE, BF16_HALF])
  return {0: {"X": x0}, 1: {"X": x1, "B": b1}}


def evaluate_at06a_tail_diffcfg_oracle(
  inputs_by_ctx: Mapping[int, Mapping[str, bytes]],
) -> dict[int, CuExpected]:
  """Pure-integer oracle for AT-06a: ctx0 active lanes `0..4` square (10B), ctx1 4-lane add (8B)."""
  out: dict[int, CuExpected] = {}
  if 0 in inputs_by_ctx:
    led0 = OracleLedger()
    # Active prefix ONLY: lanes 0..4 (10 bytes); tail lanes 5..7 MUST NOT affect result or flags.
    y0 = eval_logical_pow_bf16(inputs_by_ctx[0]["X"][:10], led0)
    out[0] = make_expected({"Y": y0}, led0)
  if 1 in inputs_by_ctx:
    led1 = OracleLedger()
    y1_lanes = eval_rvv_add_bf16(
      bf16_unpack(inputs_by_ctx[1]["X"]), bf16_unpack(inputs_by_ctx[1]["B"]), led1
    )
    out[1] = make_expected({"Y": bf16_pack(y1_lanes)}, led1)
  return out


def build_at06b_same_owner_overlap_inputs() -> dict[int, dict[str, bytes]]:
  """Pure-integer inputs for AT-06b (same-owner RVV + independent matrix overlap, zero float).

  - ctx0: 16x16x32 K-major A, B with `(r=0,c=0)` accumulating `1.0 + 2^-9` (`0x3F80*0x3F80 +
    0x3F80*0x3B00`) -> exact `FLAG_NX` (0x01) on narrow, `vme_flags = 0`.
  - ctx1: 16x16x32 K-major A, B with exact small integers at `k=0` -> exact `(vme=0, rvv=0)`
    (plus distinct non-zero outer-product Y proving zero flag crosstalk with ctx0).
  """
  a0 = [BF16_POS_ZERO] * (32 * 16)
  b0 = [BF16_POS_ZERO] * (32 * 16)
  a0[0 * 16 + 0] = BF16_ONE
  a0[1 * 16 + 0] = BF16_ONE
  b0[0 * 16 + 0] = BF16_ONE
  b0[1 * 16 + 0] = _BF16_2M9  # 2^-9 exact BF16 (replaces float 1.0/512.0!)

  a1 = [BF16_POS_ZERO] * (32 * 16)
  b1 = [BF16_POS_ZERO] * (32 * 16)
  for r in range(16):
    a1[0 * 16 + r] = bf16_from_int_quarter(4 * (r - 5))
  for c in range(16):
    b1[0 * 16 + c] = bf16_from_int_quarter(4 * (3 - c))
  return {0: {"A": bf16_pack(a0), "B": bf16_pack(b0)}, 1: {"A": bf16_pack(a1), "B": bf16_pack(b1)}}


def evaluate_at06b_same_owner_overlap_oracle(
  inputs_by_ctx: Mapping[int, Mapping[str, bytes]],
) -> dict[int, CuExpected]:
  """Pure-integer oracle for AT-06b `cu_pair_task`-layout (16x16x32 K-major + ReLU) on ctx0 & ctx1."""
  from hardware.coral_nexus.verification.oracle.cu_v4_oracle import eval_rvv_relu_bf16, eval_vme_matmul_bf16

  out: dict[int, CuExpected] = {}
  for ctx, tensors in sorted(inputs_by_ctx.items()):
    led = OracleLedger()
    c_lanes = eval_vme_matmul_bf16(
      tensors["A"],
      tensors["B"],
      m=16,
      n=16,
      k=32,
      a_stride=32,
      b_stride=32,
      tk_schedule=(2,) * 16,
      ledger=led,
    )
    y_lanes = eval_rvv_relu_bf16(c_lanes, led)
    out[ctx] = make_expected({"Y": bf16_pack(y_lanes)}, led)
  return out


def flat_inputs_for_mode(packed_by_ctx: Mapping[int, Mapping[str, bytes]], mode: str) -> dict[str, bytes]:
  """Map per-context packed tensors to `cn_cu_v4_onetile/v1` scenario flat input names."""
  pins = (0,) if mode == "ctx0" else ((1,) if mode == "ctx1" else (0, 1))
  flat: dict[str, bytes] = {}
  for ctx in pins:
    prefix = "" if ctx == 0 else f"ctx{ctx}_"
    for name, payload in packed_by_ctx[ctx].items():
      flat[f"{prefix}{name}"] = payload
  return flat


def summarize_spec_dict(spec: ExampleSpec) -> dict[str, Any]:
  return {
    "name": spec.name,
    "row_prefix": spec.row_prefix,
    "binding_path": spec.binding_path,
    "task_pairs": spec.task_pairs,
    "useful_macs_per_ctx": spec.useful_macs_per_ctx,
    "output_bytes_per_ctx": spec.output_bytes_per_ctx,
    "input_names": list(spec.input_names),
    "output_names": list(spec.output_names),
    "default_max_cycles": spec.default_max_cycles,
    "default_epoch": spec.default_epoch,
  }
