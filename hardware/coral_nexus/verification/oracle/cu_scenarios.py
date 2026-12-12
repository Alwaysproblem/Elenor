"""T005: independent C047 expectations for the one-Tile CU programs, not DUT evidence.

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
import vme_kernel_scenarios as vme
import yaml
from bitwise_scalar import FRM_RNE

SCENARIO_SCHEMA = "cn_cu_oracle/v1"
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


def _fusion(*block_ids: int, inplace: bool = False) -> CuCase:
  a, b, y = bytearray(), bytearray(), bytearray()
  drains = hashlib.sha256()
  vme_flags = rvv_flags = 0
  for block_id in block_ids:
    # Each independent block seeds +0, not the preceding block's accumulator.
    mat = vme.replay_case(_MATMUL, tensors=_operands(block_id))
    lhs, rhs = mat.inputs
    a.extend(vme.bf16_bytes(lhs.values))
    b.extend(vme.bf16_bytes(rhs.values))
    drains.update(mat.output_bytes)
    wide = [bits << 16 for bits in mat.output_values]
    relu = rvv.vfmax_vv(wide, [0] * len(wide))
    out = rvv.vfncvtbf16_f_f_w(relu.lanes, frm=FRM_RNE)
    y.extend(vme.bf16_bytes(out.lanes))
    vme_flags |= mat.vme_flags_delta
    rvv_flags |= mat.rvv_flags_delta | relu.fflags_delta | out.fflags_delta
  p = _MATMUL.problem
  return CuCase(
    {"A": bytes(a), "B": bytes(b)},
    {"Y": bytes(y)},
    vme_flags,
    rvv_flags,
    pairs=len(block_ids) * p.m * p.n * p.k,
    blocks=len(block_ids),
    inplace=inplace,
    drain_sha256=drains.hexdigest(),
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


@cache
def _replay() -> tuple[dict[str, CuCase], dict[str, Any]]:
  cases = {
    "cu_affine_frame": _affine(),
    "cu_fuse_matmul_relu": _fusion(0),
    "cu_fuse_inplace": _fusion(1, inplace=True),
    "cu_fuse_pingpong": _fusion(2, 3),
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


def _checked(path: Path) -> dict[str, CuCase]:
  try:
    document = yaml.load(path.read_text(encoding="utf-8"), Loader=_PinLoader)
  except yaml.YAMLError as exc:
    raise ValueError(f"invalid CU oracle YAML: {exc}") from exc
  cases, expected = _replay()
  _compare(document, expected, "$")
  return cases


def load_case(path: Path, name: str) -> CuCase:
  """Verify the entire file on every launch. Never expose mutable cached maps."""
  cases = _checked(path)
  if name not in cases:
    raise ValueError(f"unknown CU oracle case: {name}")
  case = cases[name]
  return replace(case, inputs=case.inputs.copy(), outputs=case.outputs.copy())


def scenario_report(path: Path, *, write: bool = False) -> dict[str, Any]:
  if write:
    cases, document = _replay()
    path.parent.mkdir(parents=True, exist_ok=True)
    header = "# C047 expectations only. Regenerate: python oracle_main.py cu --scenario <path> --write\n"
    path.write_text(header + yaml.safe_dump(document, sort_keys=False, width=100), encoding="utf-8")
  else:
    cases = _checked(path)
  return {
    "written" if write else "scenario": str(path),
    "schema": SCENARIO_SCHEMA,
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
