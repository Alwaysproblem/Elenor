"""Dual-Context VME oracle scenario (C043): one sealed matmul kernel, two pinned Contexts.

The canonical ``cn_w5_vme_dual_smoke/v1`` document derives BOTH roles' expectations from
the independent C047 bitwise oracles, reusing ``vme_kernel_scenarios`` unchanged:

* role ``ctx0`` IS the sealed C048 ``matmul_kblock`` case (same LCG seeds, same expected
  bytes, same flags: VME ledger clean, RNE drain inexact -> RVV NX);
* role ``ctx1`` is an independent exact-dyadic operand set (``cn_w5_bf16_dyadic/v1``):
  finite, non-zero BF16 powers of two whose 32-term K accumulation and RNE narrowing are
  EXACT, so its twin flag ledgers must both read zero.

The two roles therefore carry distinguishable data AND distinguishable flags: a checker
that swaps the per-Context ledgers or output buffers cannot pass either role. This module
is an expectation producer only -- it never grades a DUT, never reads RTL and never
substitutes software results for hardware; the run-level PASS seal belongs to
``cn cosim`` against real Tiles.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[3]

if str(HERE) not in sys.path:
  sys.path.insert(0, str(HERE))

import vme_kernel_scenarios as w5s  # noqa: E402
from vme_kernel_scenarios import BindingSpec, ScenarioError  # noqa: E402

DUAL_SCHEMA = "cn_w5_vme_dual_smoke/v1"
EXPECTED_SCHEMA = w5s.EXPECTED_SCHEMA
DYADIC_GENERATOR = "cn_w5_bf16_dyadic/v1"
ORACLE_MODULE = "hardware/coral_nexus/verification/oracle/vme_dual_context_scenarios.py"
ORACLE_ENTRY = "python hardware/coral_nexus/verification/oracle/vme_dual_context_scenarios.py --write"
DEFAULT_BASE_SCENARIO = "hardware/coral_nexus/verification/scenarios/w5_matmul_smoke.yaml"
DEFAULT_PACKAGE_ROOT = "out/coral_nexus/C049/attempt-001/packages-final"
DUAL_CASE = "matmul_kblock"
DUAL_SHAPES = {"m": 16, "n": 16, "k": 32}
# Second-role HBM windows, disjoint from the base case's 0x100000/0x120000 inputs and
# 0x200000 output.
SECOND_INPUT_BASES = {"MAT_A1": 0x140000, "MAT_B1": 0x160000}
SECOND_OUTPUT_BASE = 0x210000
# Dyadic role parameters: A1[r][k] = 2**(BASE+ (r % ROW_MOD)), B1[k][c] = 2**BASE. Every
# product is a power of two, every partial sum stays under 6 significand bits, and each
# drained cell 2**(-7 + r % 4) is exactly representable in BF16: the whole chain is exact.
DYADIC_BASE_EXP2 = -6
DYADIC_ROW_MOD = 4

_TOP_KEYS = {
  "schema",
  "name",
  "oracle",
  "base_scenario",
  "case",
  "package_root",
  "second_input",
  "expected_blob",
  "budget",
}
_ORACLE_KEYS = {"module", "entry", "numeric_profile", "generators"}
_BLOCK_KEYS = {
  "binding",
  "rule",
  "base_exp2",
  "row_mod",
  "count",
  "logical_shape",
  "storage",
  "bytes",
  "sha256",
}


def bf16_exp2(exponent: int) -> int:
  """BF16 bit pattern of the finite normal 2**exponent (the only values this role uses)."""
  if not isinstance(exponent, int) or not -126 <= exponent <= 127:
    raise ScenarioError("BAD_EXP2", repr(exponent))
  return ((exponent + 127) & 0xFF) << 7


def dyadic_role_tensors(shapes: Mapping[str, int], base: int, row_mod: int) -> dict[str, tuple[int, ...]]:
  """The exact-dyadic operand tensors in the same flat layouts the replay reads.

  MAT_A is k-major (element (r, k) at ``k*M + r``, ``vme_kernel_scenarios._pair_operands``),
  MAT_B row-major (``k*N + c``).
  """
  k, m, n = shapes["k"], shapes["m"], shapes["n"]
  a = tuple(bf16_exp2(base + ((index % m) % row_mod)) for index in range(k * m))
  b = tuple(bf16_exp2(base) for _ in range(k * n))
  return {"MAT_A": a, "MAT_B": b}


def _base_case(base_path: Path) -> dict[str, Any]:
  document = yaml.safe_load(base_path.read_text(encoding="utf-8"))
  if not isinstance(document, dict) or document.get("schema") != w5s.SCENARIO_SCHEMA:
    raise ScenarioError("BAD_BASE_SCENARIO", str(base_path))
  case = next((c for c in document["cases"] if c["name"] == DUAL_CASE), None)
  if case is None:
    raise ScenarioError("UNKNOWN_CASE", f"{DUAL_CASE} not in {base_path}")
  if case["family"] != "matmul_kblock" or case["variant"] != "full" or dict(case["shapes"]) != DUAL_SHAPES:
    raise ScenarioError("BAD_DUAL_GEOMETRY", f"{DUAL_CASE} must be the canonical full 16x16x32 case")
  return case


def _replay_roles(base_path: Path) -> tuple[w5s.CaseReplay, w5s.CaseReplay]:
  case = _base_case(base_path)
  seeds = {block["binding"]: block["seed"] for block in case["input"]["blocks"]}
  replay0 = w5s.replay_case(w5s.plan_from_case({**case, "seeds": seeds}))
  tensors1 = dyadic_role_tensors(DUAL_SHAPES, DYADIC_BASE_EXP2, DYADIC_ROW_MOD)
  replay1 = w5s.replay_case(w5s.plan_from_case({**case, "seeds": {}}), tensors=tensors1)
  return replay0, replay1


def build_dual_document() -> dict[str, Any]:
  """Regenerate the canonical dual-role document from the C047 oracle models."""
  base_path = REPO / DEFAULT_BASE_SCENARIO
  replay0, replay1 = _replay_roles(base_path)
  base_case = _base_case(base_path)
  blocks = []
  for binding, values in dyadic_role_tensors(DUAL_SHAPES, DYADIC_BASE_EXP2, DYADIC_ROW_MOD).items():
    mirror = next(b for b in base_case["input"]["blocks"] if b["binding"] == binding)
    blocks.append(
      {
        "binding": f"{binding}1",
        "rule": "row_band" if binding == "MAT_A" else "constant",
        "base_exp2": DYADIC_BASE_EXP2,
        "row_mod": DYADIC_ROW_MOD,
        "count": len(values),
        "logical_shape": list(mirror["logical_shape"]),
        "storage": mirror["storage"],
        "bytes": len(values) * 2,
        "sha256": hashlib.sha256(w5s.bf16_bytes(values)).hexdigest(),
      }
    )
  bindings = {
    "MAT_A1": {"base_iova": SECOND_INPUT_BASES["MAT_A1"], "size_bytes": 1024, "permissions": "r"},
    "MAT_B1": {"base_iova": SECOND_INPUT_BASES["MAT_B1"], "size_bytes": 1024, "permissions": "r"},
    "MAT_C1": {"base_iova": SECOND_OUTPUT_BASE, "size_bytes": 512, "permissions": "w"},
  }
  return {
    "schema": DUAL_SCHEMA,
    "name": "w5_matmul_dual",
    "oracle": {
      "module": ORACLE_MODULE,
      "entry": ORACLE_ENTRY,
      "numeric_profile": w5s.NUMERIC_PROFILE,
      "generators": [w5s.INPUT_GENERATOR, DYADIC_GENERATOR],
    },
    "base_scenario": DEFAULT_BASE_SCENARIO,
    "case": DUAL_CASE,
    "package_root": DEFAULT_PACKAGE_ROOT,
    "second_input": {"generator": DYADIC_GENERATOR, "bindings": bindings, "blocks": blocks},
    "expected_blob": {
      "ctx0": {
        "schema": EXPECTED_SCHEMA,
        "output_bf16_hex": replay0.output_bytes.hex(),
        "vme_flags_delta": replay0.vme_flags_delta,
        "rvv_flags_delta": replay0.rvv_flags_delta,
      },
      "ctx1": {
        "schema": EXPECTED_SCHEMA,
        "output_bf16_hex": replay1.output_bytes.hex(),
        "vme_flags_delta": replay1.vme_flags_delta,
        "rvv_flags_delta": replay1.rvv_flags_delta,
      },
    },
    "budget": {"max_cycles": 30000},
  }


def _windows(bindings: Mapping[str, Mapping[str, int]]) -> list[tuple[int, int, str]]:
  return [
    (spec["base_iova"], spec["base_iova"] + spec["size_bytes"], name) for name, spec in bindings.items()
  ]


def check_dual_pins(document: Any) -> dict[str, Any]:
  """Strictly validate one ``cn_w5_vme_dual_smoke/v1`` document; every pin re-derived."""
  if not isinstance(document, dict) or document.get("schema") != DUAL_SCHEMA:
    raise ScenarioError(
      "BAD_SCHEMA", repr(document.get("schema") if isinstance(document, dict) else document)
    )
  if set(document) != _TOP_KEYS:
    raise ScenarioError("BAD_TOP_KEYS", str(sorted(set(document) ^ _TOP_KEYS)))
  if document["name"] != "w5_matmul_dual" or document["case"] != DUAL_CASE:
    raise ScenarioError("BAD_NAME", f"{document.get('name')!r}/{document.get('case')!r}")
  oracle = document["oracle"]
  if (
    not isinstance(oracle, dict)
    or set(oracle) != _ORACLE_KEYS
    or oracle["module"] != ORACLE_MODULE
    or oracle["entry"] != ORACLE_ENTRY
    or oracle["numeric_profile"] != w5s.NUMERIC_PROFILE
    or oracle["generators"] != [w5s.INPUT_GENERATOR, DYADIC_GENERATOR]
  ):
    raise ScenarioError("BAD_ORACLE_PINS", repr(oracle))
  base_rel = document["base_scenario"]
  if not isinstance(base_rel, str) or base_rel != DEFAULT_BASE_SCENARIO:
    raise ScenarioError("BAD_BASE_SCENARIO", repr(base_rel))
  base_path = REPO / base_rel
  if not base_path.is_file():
    raise ScenarioError("BASE_SCENARIO_MISSING", str(base_path))
  if not isinstance(document["package_root"], str) or not document["package_root"]:
    raise ScenarioError("BAD_PACKAGE_ROOT", repr(document.get("package_root")))
  budget = document["budget"]
  if (
    not isinstance(budget, dict)
    or set(budget) != {"max_cycles"}
    or type(budget["max_cycles"]) is not int
    or budget["max_cycles"] < 1
  ):
    raise ScenarioError("BAD_BUDGET", repr(budget))

  base_case = _base_case(base_path)
  replay0, replay1 = _replay_roles(base_path)
  report: dict[str, Any] = {"schema": "cn_w5_dual_pincheck/v1", "roles": {}}

  second = document["second_input"]
  if not isinstance(second, dict) or set(second) != {"generator", "bindings", "blocks"}:
    raise ScenarioError("BAD_SECOND_INPUT", repr(second))
  if second["generator"] != DYADIC_GENERATOR:
    raise ScenarioError("BAD_GENERATOR", repr(second.get("generator")))
  if not isinstance(second["bindings"], dict) or set(second["bindings"]) != {"MAT_A1", "MAT_B1", "MAT_C1"}:
    raise ScenarioError("BAD_SECOND_BINDINGS", repr(second.get("bindings")))
  tensors1 = dyadic_role_tensors(DUAL_SHAPES, DYADIC_BASE_EXP2, DYADIC_ROW_MOD)
  by_binding = {}
  if not isinstance(second["blocks"], list) or len(second["blocks"]) != 2:
    raise ScenarioError("BAD_SECOND_BLOCKS", repr(second.get("blocks")))
  for block in second["blocks"]:
    if not isinstance(block, dict) or set(block) != _BLOCK_KEYS:
      raise ScenarioError("BAD_BLOCK_KEYS", repr(block))
    binding = block["binding"]
    mirror_src = f"MAT_{binding[-2]}" if binding.endswith("1") else binding
    mirror = next(b for b in base_case["input"]["blocks"] if b["binding"] == mirror_src)
    if block["binding"] in by_binding:
      raise ScenarioError("DUPLICATE_BLOCK", binding)
    if (
      block["rule"] not in ("row_band", "constant")
      or (block["rule"] == "row_band") != (binding == "MAT_A1")
      or block["base_exp2"] != DYADIC_BASE_EXP2
      or block["row_mod"] != DYADIC_ROW_MOD
      or block["count"] != mirror["count"]
      or list(block["logical_shape"]) != list(mirror["logical_shape"])
      or block["storage"] != mirror["storage"]
      or block["bytes"] != mirror["bytes"]
    ):
      raise ScenarioError("BAD_BLOCK_SPEC", binding)
    values = tensors1[mirror_src]
    if block["sha256"] != hashlib.sha256(w5s.bf16_bytes(values)).hexdigest():
      raise ScenarioError("INPUT_PIN_MISMATCH", binding)
    by_binding[binding] = block
  base_bindings = dict(base_case["bindings"])
  for name, spec in second["bindings"].items():
    mirror_src = f"MAT_{name[-2]}"
    mirror = base_bindings[mirror_src]
    if (
      not isinstance(spec, dict)
      or set(spec) != {"base_iova", "size_bytes", "permissions"}
      or type(spec["base_iova"]) is not int
      or spec["size_bytes"] != mirror["size_bytes"]
      or spec["permissions"] != mirror["permissions"]
    ):
      raise ScenarioError("BAD_SECOND_BINDING_SPEC", name)
  all_windows = _windows({**base_bindings, **second["bindings"]})
  for index, (start_a, end_a, name_a) in enumerate(all_windows):
    for start_b, end_b, name_b in all_windows[index + 1 :]:
      if start_a < end_b and start_b < end_a:
        raise ScenarioError("OVERLAPPING_WINDOWS", f"{name_a}/{name_b}")

  blob = document["expected_blob"]
  if not isinstance(blob, dict) or set(blob) != {"ctx0", "ctx1"}:
    raise ScenarioError("BAD_EXPECTED_BLOB", repr(blob))
  for role, replay in (("ctx0", replay0), ("ctx1", replay1)):
    entry = blob[role]
    if not isinstance(entry, dict) or set(entry) != {
      "schema",
      "output_bf16_hex",
      "vme_flags_delta",
      "rvv_flags_delta",
    }:
      raise ScenarioError("BAD_EXPECTED_ENTRY", role)
    if entry["schema"] != EXPECTED_SCHEMA:
      raise ScenarioError("BAD_EXPECTED_SCHEMA", role)
    if entry["output_bf16_hex"] != replay.output_bytes.hex():
      raise ScenarioError("EXPECTED_BYTES_MISMATCH", role)
    if (
      entry["vme_flags_delta"] != replay.vme_flags_delta
      or entry["rvv_flags_delta"] != replay.rvv_flags_delta
    ):
      raise ScenarioError("EXPECTED_FLAGS_MISMATCH", role)
    report["roles"][role] = {
      "output_sha256": replay.output_sha256,
      "vme_flags_delta": replay.vme_flags_delta,
      "rvv_flags_delta": replay.rvv_flags_delta,
      "vtfmm_steps": replay.vtfmm_steps,
      "kd01_cells": replay.kd01_cells,
    }
  # The dyadic role's chain is exact by construction; anything else is a broken model.
  if replay1.vme_flags_delta or replay1.rvv_flags_delta or replay1.kd01_cells:
    raise ScenarioError("EXACT_ROLE_NOT_EXACT", f"{replay1.vme_flags_delta}/{replay1.rvv_flags_delta}")
  if replay1.vtfmm_steps != replay0.vtfmm_steps:
    raise ScenarioError("STEPS_PIN_MISMATCH", f"ctx1 {replay1.vtfmm_steps} vs ctx0 {replay0.vtfmm_steps}")
  # The acceptance's point: swapped ledgers or swapped buffers must be observable.
  if blob["ctx0"]["rvv_flags_delta"] == blob["ctx1"]["rvv_flags_delta"]:
    raise ScenarioError("FLAGS_NOT_DISTINGUISHABLE", "the two roles must carry different RVV flag deltas")
  if blob["ctx0"]["output_bf16_hex"] == blob["ctx1"]["output_bf16_hex"]:
    raise ScenarioError("DATA_NOT_DISTINGUISHABLE", "the two roles must carry different output bytes")
  return report


@dataclass(frozen=True)
class DualRole:
  """One pinned role: Context, disjoint globals, oracle-verified inputs and expectations."""

  context: int
  bindings: tuple[BindingSpec, ...]
  input_bytes: dict[str, bytes]
  output_binding: str
  expected_output_bytes: bytes
  vme_flags_delta: int
  rvv_flags_delta: int
  vtfmm_steps: int


@dataclass(frozen=True)
class DualCase:
  """Everything the dual-Context cosim driver needs; every expectation oracle-verified."""

  name: str
  kernel: str
  mode_table: str
  launch_slot: str
  package_dir: str
  package_root: str
  roles: tuple[DualRole, ...]
  max_cycles: int


def load_dual_case(scenario_path: Path | str, *, package_root: str | None = None) -> DualCase:
  """Load and fully verify a ``cn_w5_vme_dual_smoke/v1`` scenario for the cosim driver."""
  path = Path(scenario_path)
  document = yaml.safe_load(path.read_text(encoding="utf-8"))
  check_dual_pins(document)
  base = {case.name: case for case in w5s.load_cases(REPO / document["base_scenario"])}
  base_case = base[document["case"]]
  _replay0, replay1 = _replay_roles(REPO / document["base_scenario"])
  tensors1 = dyadic_role_tensors(DUAL_SHAPES, DYADIC_BASE_EXP2, DYADIC_ROW_MOD)
  second = document["second_input"]
  role0 = DualRole(
    context=0,
    bindings=base_case.bindings,
    input_bytes=dict(base_case.input_bytes),
    output_binding=base_case.output_binding,
    expected_output_bytes=base_case.expected_output_bytes,
    vme_flags_delta=base_case.vme_flags_delta,
    rvv_flags_delta=base_case.rvv_flags_delta,
    vtfmm_steps=base_case.vtfmm_steps,
  )
  bindings1 = tuple(
    BindingSpec(name, spec["base_iova"], spec["size_bytes"], spec["permissions"])
    for name, spec in second["bindings"].items()
  )
  role1 = DualRole(
    context=1,
    bindings=bindings1,
    input_bytes={"MAT_A1": w5s.bf16_bytes(tensors1["MAT_A"]), "MAT_B1": w5s.bf16_bytes(tensors1["MAT_B"])},
    output_binding="MAT_C1",
    expected_output_bytes=replay1.output_bytes,
    vme_flags_delta=replay1.vme_flags_delta,
    rvv_flags_delta=replay1.rvv_flags_delta,
    vtfmm_steps=replay1.vtfmm_steps,
  )
  return DualCase(
    name=base_case.name,
    kernel=base_case.kernel,
    mode_table=base_case.mode_table,
    launch_slot=base_case.launch_slot,
    package_dir=base_case.package_dir,
    package_root=package_root if package_root is not None else document["package_root"],
    roles=(role0, role1),
    max_cycles=int(document["budget"]["max_cycles"]),
  )


def write_scenario_files(scenario_path: Path, *, indent: int = 2) -> dict[str, Any]:
  """(Re)generate the canonical dual-role scenario YAML; returns the pin-check report."""
  document = build_dual_document()
  report = check_dual_pins(document)
  header = (
    "# C043 dual-Context VME acceptance contract (one sealed matmul_kblock kernel, two roles).\n"
    "# ORACLE-PRODUCED EXPECTATIONS, NOT RUN EVIDENCE: role ctx0 IS the canonical C048\n"
    "# matmul_kblock case (LCG inputs, RNE drain inexact -> RVV NX=1); role ctx1 is an\n"
    "# independent exact-dyadic operand set (finite non-zero BF16 powers of two, 32-term K\n"
    "# accumulation, fully exact chain -> both flag ledgers zero). Both roles' bytes and\n"
    "# flags are re-derived by the independent C047 integer oracle; a PASS exists only as a\n"
    "# run-level seal written by cn cosim against real Tiles. Grading runs against these\n"
    "# pins is the cosim checker's job.\n"
    "# Regenerate byte-identically: python hardware/coral_nexus/verification/oracle/"
    "vme_dual_context_scenarios.py --write --scenario <this path>.\n"
  )
  scenario_path.parent.mkdir(parents=True, exist_ok=True)
  scenario_path.write_text(
    header + yaml.safe_dump(document, sort_keys=False, default_flow_style=False, width=100, indent=indent),
    encoding="utf-8",
  )
  return report


def main(argv: list[str] | None = None) -> int:
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument(
    "--scenario", default=str(REPO / "hardware/coral_nexus/verification/scenarios/w5_matmul_dual.yaml")
  )
  parser.add_argument("--write", action="store_true", help="rewrite the scenario from the oracle model")
  args = parser.parse_args(argv)
  scenario = Path(args.scenario)
  if args.write:
    report = write_scenario_files(scenario)
    print(json.dumps({"written": str(scenario), "roles": sorted(report["roles"])}, indent=2))
    return 0
  document = yaml.safe_load(scenario.read_text(encoding="utf-8"))
  report = check_dual_pins(document)
  case = load_dual_case(scenario)
  print(
    json.dumps(
      {
        "scenario": str(scenario),
        "schema": document["schema"],
        "roles": {
          f"ctx{role.context}": {
            "output_sha256": report["roles"][f"ctx{role.context}"]["output_sha256"],
            "vme_flags_delta": role.vme_flags_delta,
            "rvv_flags_delta": role.rvv_flags_delta,
            "vtfmm_steps": role.vtfmm_steps,
            "bindings": {b.name: b.base_iova for b in role.bindings},
          }
          for role in case.roles
        },
      },
      indent=2,
      sort_keys=True,
    )
  )
  return 0


if __name__ == "__main__":
  sys.exit(main())
