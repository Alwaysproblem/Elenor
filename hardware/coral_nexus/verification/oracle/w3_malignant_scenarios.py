"""C053 / W3-05 malignant numeric BF16 VME scenarios (C047 pure-integer oracle producer).

Derives directed malignant BF16 test vectors for unmodified sealed C052 VME packages
(`matmul_kblock` under `reference` TK=2, and `matmul_kblock_tail` under `c048_tm12` TK=1).

Invariants:
  - Pure integer / `fractions.Fraction` arithmetic via the sealed C047 instruction oracles
    (`bitwise_vme_matmul.vtfmm_tile`, `bitwise_rvv_fp32.vfncvtbf16_f_f_w`). Zero `float`,
    zero `numpy`, zero hand-written expected output bits, zero DUT RTL inspection.
  - Explicitly exercises:
      * OVF-ACC-01 / KD-01 straight overflow (`+max + max -> +FP32_MAX -> RNE +Inf`, RVV OF|NX)
      * OVF-ACC-01 / KD-01 subtract-back (`+max + max - max -> +0x7B80` finite normal vs raw
        IEEE/Spike `+Inf`, AND `-max - max + max -> 0xFB80` vs raw `-Inf`), proving KD-01
        max-normal saturation directly in HBM output bytes
      * OVF-MUL-01 (`max_bf16 * max_bf16 -> +Inf`, VME OF)
      * SPC-01 (`+Inf * 0 -> qNaN` NV, `sNaN * 1 -> qNaN` NV, `+Inf + (-Inf) -> qNaN` NV,
        `qNaN * 1 -> qNaN` quiet)
      * ROD-01 / JAM-01 (sticky bit jamming into 26-bit grid changes downstream RNE tie)
      * RNE tie-to-even (even vs odd mantissa)
      * CAN-01 (`+x + (-x) -> +0.0`)
      * SUB-01 (BF16 subnormal input and subnormal result)
  - Never relaxes KD-01: normative expected bytes strictly follow `w3_numeric_profile_v1.yaml`
    (`max-normal` saturation). Raw Spike/IEEE `±Inf` divergence is recorded only as an explicit
    diagnostic list (`kd01_divergent_cells`).
"""

from __future__ import annotations

import argparse
import hashlib
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

ORACLE_DIR = Path(__file__).resolve().parent
if str(ORACLE_DIR) not in sys.path:
  sys.path.insert(0, str(ORACLE_DIR))

import bitwise_rvv_fp32 as rvv_fp32  # noqa: E402
import bitwise_vme_matmul as vme_mm  # noqa: E402
from bitwise_scalar import (  # noqa: E402
  FLAG_NV,
  FLAG_NX,
  FLAG_OF,
  FRM_RNE,
)
from vme_kernel_scenarios import (  # noqa: E402
  CasePlan,
  CaseReplay,
  MatrixProblem,
  ScenarioError,
  bf16_bytes,
  replay_case,
)

SCENARIO_SCHEMA = "cn_w3_vme_e2e/v1"
MALIGNANT_KIND = "malignant_numeric"
NUMERIC_PROFILE = "w3_bf16_fp32_rod_v1"

# Exact BF16 bit constants (pure integers).
BF16_POS_ZERO = 0x0000
BF16_NEG_ZERO = 0x8000
BF16_ONE = 0x3F80
BF16_NEG_ONE = 0xBF80
BF16_TWO = 0x4000
BF16_ONE_PLUS_ULP = 0x3F81
BF16_HALF_ULP_AT_ONE = 0x3B80  # 2^-8 (exact half-ULP of BF16 1.0)
BF16_MAX = 0x7F7F
BF16_NEG_MAX = 0xFF7F
BF16_POS_INF = 0x7F80
BF16_NEG_INF = 0xFF80
BF16_QNAN = 0x7FC0
BF16_SNAN = 0x7F81
BF16_MIN_SUB = 0x0001  # 2^-133
BF16_MIN_NORM = 0x0080  # 2^-126
BF16_HUNDRED = 0x42C8
BF16_NEG_HUNDRED = 0xC2C8
BF16_THREE = 0x4040
BF16_NEG_THREE = 0xC040


@dataclass(frozen=True)
class MalignantBinding:
  name: str
  base_iova: int
  size_bytes: int
  permissions: str


@dataclass(frozen=True)
class MalignantCase:
  name: str
  package_dir: str
  kernel: str
  mode_table: str
  launch_slot: str
  shapes: dict[str, int]
  k_step: int
  bindings: tuple[MalignantBinding, ...]
  input_bytes: dict[str, bytes]
  output_binding: str
  expected_output_bytes: bytes
  vme_flags_delta: int
  rvv_flags_delta: int
  vtfmm_steps: int
  kd01_cells: int
  kd01_divergent_cells: tuple[dict[str, Any], ...]
  max_cycles: int


def _sha256_hex(data: bytes) -> str:
  return hashlib.sha256(data).hexdigest()


def _raw_spike_replay(plan: CasePlan, tensors: Mapping[str, Sequence[int]]) -> tuple[int, ...]:
  """Replay the same blocking plan replacing KD-01 max-normal saturation with raw IEEE ±Inf.

  Used ONLY to identify HBM-visible cells where normative `w3_numeric_profile_v1` diverges from
  raw IEEE/Spike `±Inf` (`kd01_divergent_cells`). Never used as expected DUT output.
  """
  p = plan.problem
  out_flat: list[int] = [0] * (p.m * p.n)
  for r0, c0, tm, tn in plan.tiles:
    acc: list[list[int]] = [[0] * vme_mm.VME_TE for _ in range(vme_mm.VME_TE)]
    for k0, tk, lane_mask in plan.k_steps():
      lane_k = tuple(min(k0 + i, p.k - 1) for i in range(tk))
      for r in range(tm):
        for c in range(tn):
          pairs = tuple(
            (tensors["MAT_A"][lane_k[i] * p.m + (r0 + r)], tensors["MAT_B"][lane_k[i] * p.n + (c0 + c)])
            for i in range(tk)
          )
          cell = vme_mm.vtfmm_cell(acc[r][c], pairs, tk=tk, lane_mask=lane_mask, frm=FRM_RNE)
          # Raw Spike/IEEE model takes kd01_raw_ref_bits (±Inf) when KD-01 triggered.
          acc[r][c] = cell.kd01_raw_ref_bits if cell.kd01_triggered else cell.bits
    live_fp32 = [acc[r][c] for r in range(tm) for c in range(tn)]
    drained = rvv_fp32.vfncvtbf16_f_f_w(live_fp32, frm=FRM_RNE)
    for idx, bits in enumerate(drained.lanes):
      r, c = divmod(idx, tn)
      out_flat[(r0 + r) * p.n + (c0 + c)] = bits
  return tuple(out_flat)


def build_matmul_kblock_malignant_tensors() -> dict[str, tuple[int, ...]]:
  """Construct directed 16x16x32 BF16 malignant inputs (`MAT_A` k-major [32,16], `MAT_B` [32,16])."""
  m, n, k = 16, 16, 32
  a = [BF16_POS_ZERO] * (k * m)
  b = [BF16_POS_ZERO] * (k * n)

  def set_a(row: int, kk: int, val: int) -> None:
    a[kk * m + row] = val

  def set_b(kk: int, col: int, val: int) -> None:
    b[kk * n + col] = val

  # k=0,2,4: KD-01 OVF-ACC-01 straight overflow (0,0), positive subtract-back (0,1),
  # and negative subtract-back (1,1).
  set_a(0, 0, BF16_MAX)
  set_a(0, 2, BF16_MAX)
  set_a(0, 4, BF16_NEG_MAX)
  set_a(1, 0, BF16_NEG_MAX)
  set_a(1, 2, BF16_NEG_MAX)
  set_a(1, 4, BF16_MAX)
  set_b(0, 0, BF16_ONE)
  set_b(2, 0, BF16_ONE)
  # col 0 has B[4,0]=0 -> (0,0) stays at +FP32_MAX -> RNE narrows to +Inf (RVV OF|NX).
  set_b(0, 1, BF16_ONE)
  set_b(2, 1, BF16_ONE)
  set_b(4, 1, BF16_ONE)
  # col 1 subtracts back at k=4 -> (0,1)=0x7C00 vs raw +Inf, (1,1)=0xFC00 vs raw -Inf.

  # k=6: OVF-MUL-01 (2,2): max_bf16 * max_bf16 -> +Inf, VME OF.
  set_a(2, 6, BF16_MAX)
  set_b(6, 2, BF16_MAX)

  # k=8: SPC-01 Inf * 0 -> qNaN (3,3), VME NV.
  set_a(3, 8, BF16_POS_INF)
  set_b(8, 3, BF16_POS_ZERO)

  # k=10: SPC-01 sNaN * 1.0 -> qNaN (4,4), VME NV.
  set_a(4, 10, BF16_SNAN)
  set_b(10, 4, BF16_ONE)

  # k=12,13: SPC-01 +Inf + (-Inf) -> qNaN (5,5), VME NV.
  set_a(5, 12, BF16_POS_INF)
  set_b(12, 5, BF16_ONE)
  set_a(5, 13, BF16_NEG_INF)
  set_b(13, 5, BF16_ONE)

  # k=14: SPC-01 qNaN * 1.0 -> qNaN (6,6), quiet.
  set_a(6, 14, BF16_QNAN)
  set_b(14, 6, BF16_ONE)

  # k=16,17,18: ROD-01 / JAM-01 (7,7): (1.0 + 2^-126) in ROD jams sticky LSB -> + 2^-8 rounds UP to 0x3F81.
  set_a(7, 16, BF16_ONE)
  set_b(16, 7, BF16_ONE)
  set_a(7, 17, BF16_MIN_NORM)
  set_b(17, 7, BF16_ONE)
  set_a(7, 18, BF16_HALF_ULP_AT_ONE)
  set_b(18, 7, BF16_ONE)

  # k=20,21: RNE exact tie-to-even: (8,8) 1.0 + 2^-8 -> 0x3F80; (8,9) (1+ulp) + 2^-8 -> 0x3F82.
  set_a(8, 20, BF16_ONE)
  set_a(8, 21, BF16_HALF_ULP_AT_ONE)
  set_b(20, 8, BF16_ONE)
  set_b(21, 8, BF16_ONE)
  set_a(9, 20, BF16_ONE_PLUS_ULP)
  set_a(9, 21, BF16_HALF_ULP_AT_ONE)
  set_b(20, 9, BF16_ONE)
  set_b(21, 9, BF16_ONE)

  # k=22,23: CAN-01 exact cancellation (10,10): +100.0 + (-100.0) -> +0.0.
  set_a(10, 22, BF16_HUNDRED)
  set_b(22, 10, BF16_ONE)
  set_a(10, 23, BF16_NEG_HUNDRED)
  set_b(23, 10, BF16_ONE)

  # k=24: SUB-01 subnormal input & product (11,11): 2^-133 * 2.0 -> 2^-132 (0x0002).
  set_a(11, 24, BF16_MIN_SUB)
  set_b(24, 11, BF16_TWO)

  # k=26..31: Multi-step finite normal chain touching last TK2 blocks and corner (15,15).
  for kk in range(26, 32):
    set_a(15, kk, BF16_THREE if (kk % 2 == 0) else BF16_ONE)
    set_b(kk, 15, BF16_ONE if (kk < 30) else BF16_TWO)

  return {"MAT_A": tuple(a), "MAT_B": tuple(b)}


def build_matmul_kblock_tail_malignant_tensors() -> dict[str, tuple[int, ...]]:
  """Construct directed 12x11x5 BF16 malignant inputs for `matmul_kblock_tail` (`c048_tm12`)."""
  m, n, k = 12, 11, 5
  a = [BF16_POS_ZERO] * (k * m)
  b = [BF16_POS_ZERO] * (k * n)

  def set_a(row: int, kk: int, val: int) -> None:
    a[kk * m + row] = val

  def set_b(kk: int, col: int, val: int) -> None:
    b[kk * n + col] = val

  # k=0,1,2: KD-01 straight overflow (0,0), positive subtract-back (0,1), negative subtract-back (1,1).
  set_a(0, 0, BF16_MAX)
  set_a(0, 1, BF16_MAX)
  set_a(0, 2, BF16_NEG_MAX)
  set_a(1, 0, BF16_NEG_MAX)
  set_a(1, 1, BF16_NEG_MAX)
  set_a(1, 2, BF16_MAX)
  set_b(0, 0, BF16_ONE)
  set_b(1, 0, BF16_ONE)
  set_b(0, 1, BF16_ONE)
  set_b(1, 1, BF16_ONE)
  set_b(2, 1, BF16_ONE)

  # k=3: OVF-MUL-01 (2,2), SPC-01 Inf*0 (3,3), SPC-01 sNaN*1 (4,4).
  set_a(2, 3, BF16_MAX)
  set_b(3, 2, BF16_MAX)
  set_a(3, 3, BF16_POS_INF)
  set_b(3, 3, BF16_POS_ZERO)
  set_a(4, 3, BF16_SNAN)
  set_b(3, 4, BF16_ONE)

  # k=0,1,2 on (5,5): ROD-01 / JAM-01 -> (1.0 + 2^-126) + 2^-8 -> 0x3F81.
  set_a(5, 0, BF16_ONE)
  set_b(0, 5, BF16_ONE)
  set_a(5, 1, BF16_MIN_NORM)
  set_b(1, 5, BF16_ONE)
  set_a(5, 2, BF16_HALF_ULP_AT_ONE)
  set_b(2, 5, BF16_ONE)

  # k=0,1 on (6,6): CAN-01 (+100 + -100 -> +0.0).
  set_a(6, 0, BF16_HUNDRED)
  set_b(0, 6, BF16_ONE)
  set_a(6, 1, BF16_NEG_HUNDRED)
  set_b(1, 6, BF16_ONE)

  # k=4: SUB-01 (7,7) and tail-edge boundary cell (11,10).
  set_a(7, 4, BF16_MIN_SUB)
  set_b(4, 7, BF16_TWO)
  set_a(11, 0, BF16_ONE_PLUS_ULP)
  set_a(11, 4, BF16_HALF_ULP_AT_ONE)
  set_b(0, 10, BF16_ONE)
  set_b(4, 10, BF16_ONE)

  return {"MAT_A": tuple(a), "MAT_B": tuple(b)}


_CASE_SPECS: tuple[dict[str, Any], ...] = (
  {
    "name": "matmul_kblock_malignant",
    "package_dir": "matmul_kblock",
    "variant": "full",
    "kernel": "K-MATMUL-KBLOCK",
    "mode_table": "reference",
    "launch_slot": "A",
    "shapes": {"m": 16, "n": 16, "k": 32},
    "k_step": 2,
    "tile": 16,
    "max_cycles": 60000,
    "bindings": (
      ("MAT_A", 0x100000, 1024, "r"),
      ("MAT_B", 0x120000, 1024, "r"),
      ("MAT_C", 0x200000, 512, "w"),
    ),
    "builder": build_matmul_kblock_malignant_tensors,
  },
  {
    "name": "matmul_kblock_tail_malignant",
    "package_dir": "matmul_kblock_tail",
    "variant": "tail",
    "kernel": "K-MATMUL-KBLOCK-TAIL",
    "mode_table": "c048_tm12",
    "launch_slot": "A",
    "shapes": {"m": 12, "n": 11, "k": 5},
    "k_step": 1,
    "tile": 12,
    "max_cycles": 60000,
    "bindings": (
      ("MAT_A", 0x100000, 120, "r"),
      ("MAT_B", 0x120000, 110, "r"),
      ("MAT_C", 0x200000, 264, "w"),
    ),
    "builder": build_matmul_kblock_tail_malignant_tensors,
  },
)


def _plan_for(spec: Mapping[str, Any]) -> CasePlan:
  s = spec["shapes"]
  tile = int(spec["tile"])
  return CasePlan(
    name=str(spec["package_dir"]),
    family="matmul_kblock",
    variant=str(spec["variant"]),
    kernel=str(spec["kernel"]),
    mode_table=str(spec["mode_table"]),
    shapes=dict(s),
    odd_k="none",
    k_step=int(spec["k_step"]),
    seeds={},
    problem=MatrixProblem(m=int(s["m"]), n=int(s["n"]), k=int(s["k"])),
    tile_m=tile,
    tile_n=tile,
  )


def derive_malignant_cases() -> tuple[MalignantCase, ...]:
  """Re-derive every malignant case strictly through the C047 bitwise oracle."""
  out: list[MalignantCase] = []
  for spec in _CASE_SPECS:
    plan = _plan_for(spec)
    tensors = spec["builder"]()
    replay: CaseReplay = replay_case(plan, tensors=tensors)
    raw_spike = _raw_spike_replay(plan, tensors)
    n = plan.problem.n
    divergent: list[dict[str, Any]] = []
    for idx, (norm_bits, spike_bits) in enumerate(zip(replay.output_values, raw_spike, strict=True)):
      if norm_bits != spike_bits:
        r, c = divmod(idx, n)
        divergent.append(
          {
            "row": r,
            "col": c,
            "normative_bf16_hex": f"{norm_bits:04x}",
            "raw_spike_bf16_hex": f"{spike_bits:04x}",
          }
        )
    # Anti-vacuous contract assertions on the derived expectations.
    if replay.vme_flags_delta != (FLAG_OF | FLAG_NV):
      raise ScenarioError(
        "MALIGNANT_VME_FLAGS",
        f"{spec['name']}: expected VME OF|NV (0x14), got {replay.vme_flags_delta:#04x}",
      )
    if (replay.rvv_flags_delta & (FLAG_OF | FLAG_NX)) != (FLAG_OF | FLAG_NX):
      raise ScenarioError(
        "MALIGNANT_RVV_FLAGS",
        f"{spec['name']}: expected RVV OF|NX bits (0x05), got {replay.rvv_flags_delta:#04x}",
      )
    if len(divergent) < 2:
      raise ScenarioError(
        "MALIGNANT_KD01_DIVERGENCE",
        f"{spec['name']}: expected >=2 HBM-visible KD-01 divergent cells, got {len(divergent)}",
      )
    # Confirm key directed cells survived without accidental NaN cross-talk:
    # (+max_bf16 + max_bf16 - max_bf16) under KD-01 max-normal saturation = +0x7B80 (2^120),
    # whereas raw IEEE/Spike yields +Inf (0x7F80); negative counterpart = 0xFB80 vs 0xFF80.
    out_vals = replay.output_values
    if out_vals[0 * n + 1] != 0x7B80 or out_vals[1 * n + 1] != 0xFB80:
      raise ScenarioError(
        "MALIGNANT_KD01_CELL",
        f"{spec['name']}: expected (0,1)=0x7B80 and (1,1)=0xFB80, "
        f"got {out_vals[0 * n + 1]:#06x}, {out_vals[1 * n + 1]:#06x}",
      )
    bindings = tuple(
      MalignantBinding(name, base, size, perms) for name, base, size, perms in spec["bindings"]
    )
    input_bytes = {name: bf16_bytes(vals) for name, vals in tensors.items()}
    out.append(
      MalignantCase(
        name=str(spec["name"]),
        package_dir=str(spec["package_dir"]),
        kernel=str(spec["kernel"]),
        mode_table=str(spec["mode_table"]),
        launch_slot=str(spec["launch_slot"]),
        shapes=dict(spec["shapes"]),
        k_step=int(spec["k_step"]),
        bindings=bindings,
        input_bytes=input_bytes,
        output_binding="MAT_C",
        expected_output_bytes=replay.output_bytes,
        vme_flags_delta=replay.vme_flags_delta,
        rvv_flags_delta=replay.rvv_flags_delta,
        vtfmm_steps=replay.vtfmm_steps,
        kd01_cells=replay.kd01_cells,
        kd01_divergent_cells=tuple(divergent),
        max_cycles=int(spec["max_cycles"]),
      )
    )
  return tuple(out)


def build_scenario_document(
  *, package_root: str = "out/coral_nexus/C053/attempt-002/packages"
) -> dict[str, Any]:
  cases = derive_malignant_cases()
  rows: list[dict[str, Any]] = []
  for case in cases:
    rows.append(
      {
        "name": case.name,
        "package_dir": case.package_dir,
        "kernel": case.kernel,
        "mode_table": case.mode_table,
        "launch_slot": case.launch_slot,
        "shapes": case.shapes,
        "k_step": case.k_step,
        "max_cycles": case.max_cycles,
        "bindings": {
          b.name: {"base_iova": b.base_iova, "size_bytes": b.size_bytes, "permissions": b.permissions}
          for b in case.bindings
        },
        "inputs": {
          name: {"bf16_hex": blob.hex(), "bytes": len(blob), "sha256": _sha256_hex(blob)}
          for name, blob in case.input_bytes.items()
        },
        "expect": {
          "outcome": "pass",
          "output_binding": case.output_binding,
          "output_bf16_hex": case.expected_output_bytes.hex(),
          "output_bytes": len(case.expected_output_bytes),
          "output_sha256": _sha256_hex(case.expected_output_bytes),
          "vme_flags_delta": case.vme_flags_delta,
          "rvv_flags_delta": case.rvv_flags_delta,
          "vtfmm_steps": case.vtfmm_steps,
          "kd01_cells": case.kd01_cells,
          "kd01_divergent_cells": list(case.kd01_divergent_cells),
        },
      }
    )
  return {
    "schema": SCENARIO_SCHEMA,
    "name": "w3_vme_malignant_numeric",
    "kind": MALIGNANT_KIND,
    "oracle": {
      "module": "hardware/coral_nexus/verification/oracle/w3_malignant_scenarios.py",
      "numeric_profile": NUMERIC_PROFILE,
      "kd_refs": ["KD-01", "KD-02", "KD-03", "KD-04"],
    },
    "package_root": package_root,
    "max_cycles": 60000,
    "cases": rows,
  }


def load_w3_malignant_cases(path: Path) -> tuple[MalignantCase, ...]:
  """Load and verify a committed `w3_vme_malignant_numeric.yaml` against C047 re-derivation."""
  doc = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
  if (
    not isinstance(doc, Mapping)
    or doc.get("schema") != SCENARIO_SCHEMA
    or doc.get("kind") != MALIGNANT_KIND
  ):
    raise ScenarioError("BAD_SCHEMA", f"{path}: expected {SCENARIO_SCHEMA} kind={MALIGNANT_KIND}")
  derived = {c.name: c for c in derive_malignant_cases()}
  raw_cases = doc.get("cases")
  if not isinstance(raw_cases, list) or not raw_cases:
    raise ScenarioError("BAD_CASES", f"{path}: missing cases")
  loaded: list[MalignantCase] = []
  for row in raw_cases:
    name = row.get("name")
    if name not in derived:
      raise ScenarioError("UNKNOWN_CASE", f"{path}: unknown malignant case {name!r}")
    ref = derived[name]
    exp = row.get("expect") or {}
    if (
      exp.get("output_bf16_hex") != ref.expected_output_bytes.hex()
      or exp.get("output_sha256") != _sha256_hex(ref.expected_output_bytes)
      or exp.get("vme_flags_delta") != ref.vme_flags_delta
      or exp.get("rvv_flags_delta") != ref.rvv_flags_delta
      or exp.get("vtfmm_steps") != ref.vtfmm_steps
      or exp.get("kd01_cells") != ref.kd01_cells
      or exp.get("kd01_divergent_cells") != list(ref.kd01_divergent_cells)
    ):
      raise ScenarioError("PIN_MISMATCH", f"{path}:{name}: pinned expectations disagree with C047 oracle")
    inputs = row.get("inputs") or {}
    for bname, blob in ref.input_bytes.items():
      inp = inputs.get(bname) or {}
      if inp.get("bf16_hex") != blob.hex() or inp.get("sha256") != _sha256_hex(blob):
        raise ScenarioError("INPUT_PIN_MISMATCH", f"{path}:{name}.{bname}: input bytes mismatch")
    loaded.append(ref)
  return tuple(loaded)


def check_malignant_pins(path: Path) -> list[str]:
  """Return error list (empty == all pins match independent C047 oracle re-derivation)."""
  try:
    cases = load_w3_malignant_cases(path)
  except (OSError, yaml.YAMLError, ScenarioError) as exc:
    return [str(exc)]
  if {c.name for c in cases} != {"matmul_kblock_malignant", "matmul_kblock_tail_malignant"}:
    return [f"incomplete malignant case set: {[c.name for c in cases]}"]
  return []


def main(argv: Sequence[str] | None = None) -> int:
  parser = argparse.ArgumentParser(description="Generate or verify C053 malignant VME numeric scenarios.")
  parser.add_argument("--write", type=Path, default=None, help="Write scenario YAML to this path.")
  parser.add_argument("--check", type=Path, default=None, help="Verify pinned YAML against C047 oracle.")
  parser.add_argument(
    "--package-root",
    default="out/coral_nexus/C053/attempt-002/packages",
    help="Repo-relative package_root embedded in generated YAML.",
  )
  args = parser.parse_args(argv)
  if args.write is not None:
    doc = build_scenario_document(package_root=args.package_root)
    header = (
      "# C053 / W3-05 malignant BF16 VME numeric scenario (full reference + tail c048_tm12).\n"
      "# ORACLE-PRODUCED EXPECTATIONS via C047 pure-integer bitwise oracle (zero float/numpy).\n"
      "# Regenerate: python hardware/coral_nexus/verification/oracle/w3_malignant_scenarios.py"
      " --write <path>\n"
    )
    args.write.parent.mkdir(parents=True, exist_ok=True)
    args.write.write_text(header + yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    print(f"wrote {args.write}")
    return 0
  if args.check is not None:
    errs = check_malignant_pins(args.check)
    if errs:
      for err in errs:
        print(f"FAIL: {err}", file=sys.stderr)
      return 1
    print(f"OK: {args.check} matches C047 oracle")
    return 0
  for case in derive_malignant_cases():
    print(
      f"{case.name}: vme={case.vme_flags_delta:#04x} rvv={case.rvv_flags_delta:#04x} "
      f"kd01_cells={case.kd01_cells} divergent={len(case.kd01_divergent_cells)} "
      f"sha256={_sha256_hex(case.expected_output_bytes)}"
    )
  return 0


if __name__ == "__main__":
  raise SystemExit(main())
