"""Independent C047 expectations for the one-Tile CU programs, not DUT evidence.

The checked-in YAML is a pin, not a source of trusted answers. Recreate inputs,
intermediate drains, outputs and both flag ledgers without a package or simulator.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, replace
from functools import cache
from pathlib import Path
from typing import Any

import bitwise_rvv_fp32 as rvv
import bitwise_vme_matmul as matrix
import vme_kernel_scenarios as vme
import yaml
from bitwise_scalar import FRM_RNE
from w3_malignant_scenarios import BF16_MAX, BF16_ONE, BF16_POS_ZERO, BF16_SNAN, BF16_TWO

SCENARIO_SCHEMA = "cn_cu_oracle/v1"
TASK_SCHEMA = "cn_cu_task_oracle/v1"
EXPECTED_SCHEMA = "cn_cu_expected/v1"

# The full C048 equation already specifies K-major A[k,m], B[k,n], ascending
# TK2 product trees, ROD accumulation and the row-major RNE BF16 drain.
_MATMUL = vme.plan_from_case(next(row for row in vme.CASE_TABLE if row["name"] == "matmul_kblock"))
_SCALE = 0x40000000  # FP32 2
_BIAS = 0x3F800000  # FP32 1
# The first two lanes give opposite tie-to-even decisions after the add;
# the third cancels to +0. Neither eight-lane subrange can stand in for the other.
_X_RANGES = (
  (0x3B00, 0x3BC0, 0xBF00, 0xBF80, 0x3FC0, 0xC010, 0xBC00, 0x4080),
  (0xBF40, 0x3F40, 0xBFA0, 0x3E80, 0xC0A0, 0x42BE, 0x4381, 0xC301),
)


@dataclass(frozen=True)
class CuCase:
  inputs: dict[str, bytes]
  outputs: dict[str, bytes]
  vme_flags: int
  rvv_flags: int
  pairs: int
  blocks: int
  inplace: bool
  drain_sha256: str | None = None  # C is private to the Frame, never an output binding.
  chain_pairs: tuple[int, ...] = ()
  chain_vme_flags: tuple[int, ...] = ()
  chain_rvv_flags: tuple[int, ...] = ()
  chain_last_tn: tuple[int, ...] = ()


def _affine() -> CuCase:
  y = bytearray()
  flags = 0
  for lanes in _X_RANGES:
    wide = [bits << 16 for bits in lanes]
    product = rvv.vfmul_vv(wide, [_SCALE] * len(lanes), frm=FRM_RNE)
    total = rvv.vfadd_vv(product.lanes, [_BIAS] * len(lanes), frm=FRM_RNE)
    out = rvv.vfncvtbf16_f_f_w(total.lanes, frm=FRM_RNE)
    flags |= product.fflags_delta | total.fflags_delta | out.fflags_delta
    y.extend(vme.bf16_bytes(out.lanes))
  x = b"".join(vme.bf16_bytes(lanes) for lanes in _X_RANGES)
  return CuCase({"X": x}, {"Y": bytes(y)}, 0, flags, pairs=0, blocks=0, inplace=False)


def _operands(block_id: int) -> dict[str, list[int]]:
  p = _MATMUL.problem
  seed = 0xC005_0001 + 2 * block_id
  a = list(vme.generate_bf16_tensor(seed, p.k * p.m))
  b = list(vme.generate_bf16_tensor(seed + 1, p.k * p.n))

  # Deliberate cancellation after a half-ULP addition at 1. Row 0 rounds
  # inside a TK2 tree, row 1 in the accumulator, row 2 inside the *next*
  # tree (a serial reduction gives a different residual). Remaining pairs
  # cancel. Columns 0 and 1 give opposite signs, so returning C fails even
  # for the in-place variant. Each block has a different scale and LCG data.
  prefixes = (
    (0x3F80, 0x3380, 0xBF00, 0xBF00),
    (0x3F00, 0x3F00, 0x3300, 0x3300, 0xBF00, 0xBF00),
    (0x3F00, 0x3F00, 0xBF80, 0x3300),
  )
  for row, prefix in enumerate(prefixes):
    a[row :: p.m] = prefix + (0x3F80, 0xBF80) * ((p.k - len(prefix)) // 2)
  scale = (127 + block_id) << 7
  b[0 :: p.n] = [scale] * p.k
  b[1 :: p.n] = [scale | 0x8000] * p.k
  return {"MAT_A": a, "MAT_B": b}


def _active_nan(block_id: int) -> dict[str, list[int]]:
  operands = _operands(block_id)
  # The full-width role must take NV in its last MAC. The drain contains
  # quiet NaNs in this column; vfmax with a numeric zero returns +0.
  p = _MATMUL.problem
  operands["MAT_B"][(p.k - _MATMUL.k_step) * p.n + 12] = BF16_SNAN
  return operands


def _unit_operands(seed: int, last_tn: int) -> dict[str, list[int]]:
  # Signed unit and double-unit products keep every partial sum in [-128,128],
  # so the BF16 drain is exact. Only an unmasked poison can raise NV.
  def signed_units(key: int, count: int) -> list[int]:
    return [
      (word & 0x8000) | (BF16_TWO if word & 1 else BF16_ONE)
      for word in vme.generate_bf16_tensor(key, count)
    ]

  p = _MATMUL.problem
  a = signed_units(seed, p.k * p.m)
  b = signed_units(seed + 1, p.k * p.n)
  a[0 :: p.m] = [BF16_ONE] * p.k
  # Row zero shows 32 vs 30 across the tail boundary. The full-width control
  # retains the same marked columns as its TN=12 counterpart.
  boundary = 12 if last_tn == p.n else last_tn
  for col in (boundary - 1, boundary):
    b[col :: p.n] = [BF16_ONE] * p.k
  for col in range(last_tn, p.n):
    b[(p.k - _MATMUL.k_step) * p.n + col] = BF16_SNAN
  return {"MAT_A": a, "MAT_B": b}


def _overflow_operands(seed: int, last_tn: int) -> dict[str, list[int]]:
  operands = _unit_operands(seed, last_tn)
  p = _MATMUL.problem
  a, b = operands["MAT_A"], operands["MAT_B"]
  # OVF-MUL-01: the first TK2 tree overflows at (1,1) from finite inputs.
  # Zero the other k=0 crosses so no other cell overflows. Later terms are
  # finite and cannot cancel +Inf. Restore row zero's unit sum at k=1.
  a[: p.m] = [BF16_POS_ZERO] * p.m
  b[: p.n] = [BF16_POS_ZERO] * p.n
  a[1] = b[1] = BF16_MAX
  a[p.m] = BF16_TWO
  return operands


def _inexact_tail(block_id: int, last_tn: int) -> dict[str, list[int]]:
  operands = _operands(block_id)
  p = _MATMUL.problem
  a, b = operands["MAT_A"], operands["MAT_B"]
  # Row zero straddles TN with 64 + 1/64 (NX on narrowing) and exactly 60.
  # Poison the second K lane, not the first as in the other Task's tail.
  a[0 :: p.m] = [BF16_TWO] * p.k
  for col in range(last_tn - 1, p.n):
    b[col :: p.n] = [BF16_ONE] * p.k
    if col >= last_tn:
      b[(p.k - 1) * p.n + col] = BF16_SNAN
  b[last_tn - 1] = BF16_ONE + 1
  return operands


def _matmul(operands: dict[str, list[int]], last_tn: int) -> tuple[tuple[int, ...], int, int]:
  p = _MATMUL.problem
  if last_tn == p.n:
    mat = vme.replay_case(_MATMUL, tensors=operands)
    return mat.output_values, mat.vme_flags_delta, mat.rvv_flags_delta

  # TIL-01: the shorter final MAC preserves the previous FP32 accumulator
  # outside TN. Neither zero-padding nor narrowing the entire drain models it.
  a, b = operands["MAT_A"], operands["MAT_B"]
  acc = ((0,) * p.n,) * p.m
  flags = 0
  for k, tk, _ in _MATMUL.k_steps():
    tn = last_tn if k + tk == p.k else p.n
    rows = [a[k * p.m + r : (k + tk) * p.m : p.m] for r in range(p.m)]
    cols = [b[k * p.n + c : (k + tk) * p.n : p.n] for c in range(tn)]
    step = matrix.vtfmm_tile(acc, rows, cols, tm=p.m, tn=tn, tk=tk, frm=FRM_RNE)
    acc = step.tile
    flags |= step.fflags_delta
  drain = rvv.vfncvtbf16_f_f_w([value for row in acc for value in row], frm=FRM_RNE)
  return drain.lanes, flags, drain.fflags_delta


def _fusion(
  *blocks: dict[str, list[int]], inplace: bool = False, final_tns: tuple[int, ...] = ()
) -> CuCase:
  a, b, y = bytearray(), bytearray(), bytearray()
  drains = hashlib.sha256()
  vme_flags = rvv_flags = 0
  p = _MATMUL.problem
  final_tns = final_tns or (p.n,) * len(blocks)
  pairs, vme_by_chain, rvv_by_chain = [], [], []
  for operands, last_tn in zip(blocks, final_tns, strict=True):
    # Each independent block seeds +0, not the preceding block's accumulator.
    values, matrix_flags, drain_flags = _matmul(operands, last_tn)
    a.extend(vme.bf16_bytes(operands["MAT_A"]))
    b.extend(vme.bf16_bytes(operands["MAT_B"]))
    drains.update(vme.bf16_bytes(values))
    wide = [bits << 16 for bits in values]
    relu = rvv.vfmax_vv(wide, [0] * len(wide))
    out = rvv.vfncvtbf16_f_f_w(relu.lanes, frm=FRM_RNE)
    y.extend(vme.bf16_bytes(out.lanes))
    pairs.append(p.m * (p.n * (p.k - _MATMUL.k_step) + last_tn * _MATMUL.k_step))
    vme_by_chain.append(matrix_flags)
    rvv_by_chain.append(drain_flags | relu.fflags_delta | out.fflags_delta)
    vme_flags |= matrix_flags
    rvv_flags |= rvv_by_chain[-1]
  return CuCase(
    {"A": bytes(a), "B": bytes(b)},
    {"Y": bytes(y)},
    vme_flags,
    rvv_flags,
    pairs=sum(pairs),
    blocks=len(blocks),
    inplace=inplace,
    drain_sha256=drains.hexdigest(),
    chain_pairs=tuple(pairs),
    chain_vme_flags=tuple(vme_by_chain),
    chain_rvv_flags=tuple(rvv_by_chain),
    chain_last_tn=final_tns,
  )


def _pins(bindings: dict[str, bytes]) -> dict[str, Any]:
  return {
    name: {"bytes": len(blob), "sha256": hashlib.sha256(blob).hexdigest(), "bf16_le_hex": blob.hex()}
    for name, blob in bindings.items()
  }


def _case_document(case: CuCase) -> dict[str, Any]:
  equation: dict[str, Any]
  if case.blocks:
    equation = {
      "formula": "C[m,n] = BF16(sum_k A[k,m]*B[k,n]); Y = max(C,+0)",
      **_MATMUL.shapes,
      "k_step": _MATMUL.k_step,
      "drain_sha256": case.drain_sha256,
    }
  else:
    equation = {
      "formula": "Y = BF16(a*X+b)",
      "a_fp32_bits": _SCALE,
      "b_fp32_bits": _BIAS,
      "lanes_per_range": len(_X_RANGES[0]),
      "ranges": len(_X_RANGES),
    }
  return {
    "equation": equation,
    "blocks": case.blocks,
    "inplace": case.inplace,
    "inputs": _pins(case.inputs),
    "expect": {
      "schema": EXPECTED_SCHEMA,
      "outputs": _pins(case.outputs),
      "pairs": case.pairs,
      "vme_flags": case.vme_flags,
      "rvv_flags": case.rvv_flags,
    },
  }


def _task_cases(*, quad: bool) -> dict[str, CuCase]:
  full, tail = _MATMUL.problem.n, 12
  if quad:
    # Both owners execute the same ELF (TN=16,12). Their (VME,RVV) ledgers
    # distinguish all four chains: (NV,NX), (OF,0), (0,0), (0,NX).
    return {
      "cu_dual_chain.ctx0": _fusion(
        _active_nan(7), _overflow_operands(0xC014_0001, tail), final_tns=(full, tail)
      ),
      "cu_dual_chain.ctx1": _fusion(
        _unit_operands(0xC014_0003, full), _inexact_tail(8, tail), final_tns=(full, tail)
      ),
    }
  return {
    "cu_pair_task.ctx0": _fusion(_active_nan(4)),
    "cu_pair_task.ctx1": _fusion(_overflow_operands(0xC007_0001, full)),
    "cu_dual_chain.ctx0": _fusion(
      _active_nan(5), _overflow_operands(0xC007_0003, tail), final_tns=(full, tail)
    ),
    "cu_pipeline3.ctx0": _fusion(
      _active_nan(6),
      _overflow_operands(0xC009_0001, tail),
      _unit_operands(0xC009_0003, 8),
      final_tns=(full, tail, 8),
    ),
  }


@cache
def _replay(*, tasks: bool = False, quad: bool = False) -> tuple[dict[str, CuCase], dict[str, Any]]:
  if tasks:
    cases = _task_cases(quad=quad)
    pins = {name: _case_document(case) for name, case in cases.items()}
    for name, case in cases.items():
      pins[name]["equation"]["formula"] = (
        "C[m,n] = BF16(sum_k A[k,m]*B[k,n]); omit final TK2 if n >= last_tn; Y = max(C,+0)"
      )
      pins[name]["chains"] = {
        f"chain{i}": {
          "last_tn": tn,
          "pairs": case.chain_pairs[i],
          "vme_flags": case.chain_vme_flags[i],
          "rvv_flags": case.chain_rvv_flags[i],
        }
        for i, tn in enumerate(case.chain_last_tn)
      }
    return cases, {
      "schema": TASK_SCHEMA,
      "oracle": {
        "entry": "oracle_main cu --quad" if quad else "oracle_main cu --tasks",
        "numeric_profile": vme.NUMERIC_PROFILE,
        "frm": FRM_RNE,
      },
      "cases": pins,
    }
  cases = {
    "cu_affine_frame": _affine(),
    "cu_fuse_matmul_relu": _fusion(_operands(0)),
    "cu_fuse_inplace": _fusion(_operands(1), inplace=True),
    "cu_fuse_pingpong": _fusion(_operands(2), _operands(3)),
  }
  return cases, {
    "schema": SCENARIO_SCHEMA,
    "oracle": {"entry": "oracle_main cu", "numeric_profile": vme.NUMERIC_PROFILE, "frm": FRM_RNE},
    "cases": {name: _case_document(case) for name, case in cases.items()},
  }


class _PinLoader(yaml.SafeLoader):
  def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict[Any, Any]:
    mapping = super().construct_mapping(node, deep=deep)
    if len(mapping) != len(node.value):
      raise ValueError(f"duplicate CU oracle key at {node.start_mark}")
    return mapping


def _compare(actual: object, expected: object, path: str) -> None:
  # All pins are mappings or scalars. In particular True is not the integer 1.
  if isinstance(expected, dict):
    if isinstance(actual, dict) and actual.keys() == expected.keys():
      for key, value in expected.items():
        _compare(actual[key], value, f"{path}.{key}")
      return
  elif type(actual) is type(expected) and actual == expected:
    return
  raise ValueError(f"CU oracle pin mismatch: {path}")


def _checked(path: Path, *, tasks: bool = False, quad: bool = False) -> dict[str, CuCase]:
  try:
    document = yaml.load(path.read_text(encoding="utf-8"), Loader=_PinLoader)
  except yaml.YAMLError as exc:
    raise ValueError(f"invalid CU oracle YAML: {exc}") from exc
  cases, expected = _replay(tasks=tasks, quad=quad)
  _compare(document, expected, "$")
  return cases


def _copy_case(cases: dict[str, CuCase], name: str) -> CuCase:
  if name not in cases:
    raise ValueError(f"unknown CU oracle case: {name}")
  case = cases[name]
  return replace(case, inputs=case.inputs.copy(), outputs=case.outputs.copy())


def load_case(path: Path, name: str) -> CuCase:
  """Verify the entire file on every launch. Never expose mutable cached maps."""
  return _copy_case(_checked(path), name)


def load_task_case(path: Path, name: str, ctx: int, *, quad: bool = False) -> CuCase:
  """Select independent input bytes and expectations by logical role, never by physical instance."""
  if type(ctx) is not int or ctx not in (0, 1):
    raise ValueError(f"invalid CU Context: {ctx!r}")
  return _copy_case(_checked(path, tasks=True, quad=quad), f"{name}.ctx{ctx}")


def scenario_report(
  path: Path, *, write: bool = False, tasks: bool = False, quad: bool = False
) -> dict[str, Any]:
  tasks = tasks or quad
  if write:
    cases, document = _replay(tasks=tasks, quad=quad)
    path.parent.mkdir(parents=True, exist_ok=True)
    option = " --quad" if quad else " --tasks" if tasks else ""
    header = (
      f"# C047 expectations only. Regenerate: python oracle_main.py cu{option} --scenario <path> --write\n"
    )
    path.write_text(header + yaml.safe_dump(document, sort_keys=False, width=100), encoding="utf-8")
  else:
    cases = _checked(path, tasks=tasks, quad=quad)
  return {
    "written" if write else "scenario": str(path),
    "schema": TASK_SCHEMA if tasks else SCENARIO_SCHEMA,
    "cases": {
      name: {
        "output_sha256": hashlib.sha256(case.outputs["Y"]).hexdigest(),
        "pairs": case.pairs,
        "vme_flags": case.vme_flags,
        "rvv_flags": case.rvv_flags,
      }
      for name, case in cases.items()
    },
  }
