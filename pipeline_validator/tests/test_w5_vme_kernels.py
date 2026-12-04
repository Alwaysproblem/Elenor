"""C048 / W5-03: oracle-driven VME kernel scenarios, tensor equations and build rejections.

Card pass-condition mapping (design/coral_nexus_tile/execution/G3_compute.md, C048 step 3):

  eight-case scenario regenerates bitwise from the oracle ... test_scenario_is_oracle_generated
  real tensor equations hold in exact rational arithmetic . test_drained_outputs_satisfy_the_equations
  handwritten/tampered pins are refused ................. test_tampered_pin_is_refused
  unknown fields / dropped cases are refused ............ test_schema_is_strict
  build reject: f32 output masquerading as bf16 .......... test_build_rejects_f32_output_dtype
  build reject: missing ins/outs views .................. test_build_rejects_missing_views
  INT8 runtime rejection reuses the W3 policy store ..... test_int8_runtime_rejection_is_w3_owned

HOST-SIDE ONLY: this module grades the SCENARIO against the independent C047 integer oracle and
the BUILD against the sealed `cn_package/v1` contract. It never imports RTL, never drives a Tile
and never substitutes software results for a DUT -- a PASS here is not oneTile cosim evidence;
that seal belongs to independent `cn cosim` runs against the native C2 RTL.
"""

from __future__ import annotations

import copy
import json
import subprocess
import sys
from fractions import Fraction
from functools import lru_cache
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO = Path(__file__).resolve().parents[2]
H = REPO / "hardware/coral_nexus"
ORACLE_DIR = H / "verification/oracle"
SCENARIO = H / "verification/scenarios/w5_matmul_smoke.yaml"
BINDINGS = H / "kernels/bindings"
CONFIG = H / "configs/cs1_c2.yaml"

if str(ORACLE_DIR) not in sys.path:
  sys.path.insert(0, str(ORACLE_DIR))

import vme_kernel_scenarios as w5s  # noqa: E402

CASE_NAMES = tuple(f"{family}{suffix}" for family in w5s.FAMILIES for suffix in ("", "_tail"))


def _document() -> dict[str, Any]:
  return yaml.safe_load(SCENARIO.read_text(encoding="utf-8"))


def _plan_of(document: dict[str, Any], name: str) -> w5s.CasePlan:
  case = next(case for case in document["cases"] if case["name"] == name)
  seeds = {block["binding"]: block["seed"] for block in case["input"]["blocks"]}
  return w5s.plan_from_case({**case, "seeds": seeds})


def _refuses(mutate, code: str) -> None:
  broken = copy.deepcopy(_document())
  mutate(broken)
  with pytest.raises(w5s.ScenarioError) as caught:
    w5s.check_scenario_pins(broken)
  assert caught.value.code == code, (caught.value.code, str(caught.value))


# ----------------------------------------------------------------- scenario vs oracle
def test_scenario_is_oracle_generated() -> None:
  """The committed eight cases are byte-identical to a fresh oracle regeneration."""
  document = _document()
  assert document["schema"] == w5s.SCENARIO_SCHEMA
  assert [case["name"] for case in document["cases"]] == list(CASE_NAMES)
  assert document == w5s.build_scenario_document()
  report = w5s.check_scenario_pins(document)
  assert sorted(report["cases"]) == sorted(CASE_NAMES)
  for name, entry in report["cases"].items():
    # The declared rounding chain keeps every cell within its proven bound ...
    assert entry["equation_worst_of_bound"].endswith("<= 1"), (name, entry)
    # ... the VME ledger stays clean (OF|NV only) and the RNE drain is inexact (NX = 0x1).
    assert entry["vme_flags_delta"] == 0, (name, entry)
    assert entry["rvv_flags_delta"] == 0x1, (name, entry)


def test_cosim_loader_serves_the_eight_cases() -> None:
  cases = w5s.load_cases(SCENARIO)
  assert tuple(case.name for case in cases) == CASE_NAMES
  for case in cases:
    assert case.launch_slot == "A"
    assert case.package_root == w5s.DEFAULT_PACKAGE_ROOT
    assert w5s.package_json_path(case) == Path(w5s.DEFAULT_PACKAGE_ROOT) / case.name / "A" / "package.json"
    # inputs/outputs are keyed by GLOBAL BINDING NAME and fill their declared windows exactly.
    by_name = {binding.name: binding for binding in case.bindings}
    assert set(case.input_bytes) | {case.output_binding} == set(by_name)
    for name, blob in case.input_bytes.items():
      assert len(blob) == by_name[name].size_bytes
      assert "r" in by_name[name].permissions
    assert len(case.expected_output_bytes) == by_name[case.output_binding].size_bytes
    assert "w" in by_name[case.output_binding].permissions


def test_drained_outputs_satisfy_the_equations() -> None:
  """Every output cell equals the DECLARED tensor equation within the rounding-chain bound.

  Two layers stay separate on purpose: the replay (instruction semantics: vtfmm ROD trees, ROD
  accumulates, RNE narrowing) produces the bits; the equation layer re-derives the exact value
  in rational arithmetic and a LOCAL bf16 decoder maps the produced bits back to a rational.
  """

  def rational(bf16_bits: int) -> Fraction:
    sign = (bf16_bits >> 15) & 1
    exp = (bf16_bits >> 7) & 0xFF
    man = bf16_bits & 0x7F
    if exp == 0:
      mag = Fraction(man, 1 << 7) * Fraction(1, 2) ** 126
    else:
      mag = (1 + Fraction(man, 1 << 7)) * Fraction(2) ** (exp - 127)
    return -mag if sign else mag

  document = _document()
  checked = 0
  for name in CASE_NAMES:
    plan = _plan_of(document, name)
    replay = w5s.replay_case(plan)
    tensors = {block.binding: block.values for block in replay.inputs}
    problem = plan.problem
    for r in range(problem.m):
      for c in range(problem.n):
        exact = w5s.exact_cell_value(plan, tensors, r, c)
        got = rational(replay.output_values[r * problem.n + c])
        bound = w5s.equation_error_bound(plan, tensors, r, c, exact, got)
        assert abs(got - exact) <= bound, (name, r, c, float(got), float(exact))
        checked += 1
  assert checked == sum(
    (_plan_of(document, name).problem.m * _plan_of(document, name).problem.n) for name in CASE_NAMES
  )


@pytest.mark.parametrize("defect", ["none", "exchange_equal_shape_inputs", "duplicate_mfe"])
def test_frame_launch_preserves_operand_identity_and_multiplicity(defect: str) -> None:
  from pipeline_validator.compiled_program import serialize_compiled_program
  from pipeline_validator.compiler import compile_program
  from pipeline_validator.config import HardwareConfig, SimConfig
  from pipeline_validator.execution_ir import GlobalBinding
  from pipeline_validator.package import PackageError, verify_control_plane
  from pipeline_validator.workload_ir import parse_workload_ir

  spec = yaml.safe_load((BINDINGS / "matmul_kblock.yaml").read_text())
  kernel = spec["manifest_kernel"]
  case = next(c for c in w5s.load_cases(SCENARIO) if c.name == "matmul_kblock")
  bindings = {
    b.name: GlobalBinding(b.name, b.base_iova, b.size_bytes, b.permissions) for b in case.bindings
  }
  source = (H / "kernels/library/matmul/matmul_kblock.mlir").read_text()
  if defect == "duplicate_mfe":
    load = next(line for line in source.splitlines() if "tile.load.async" in line)
    event, expression = load.strip().split(" = ", 1)
    expression = expression.partition(": !tile.event")[0] + ': !tile.event<"duplicate_load">'
    wait = f"tile.await {event}"
    source = source.replace(wait, f"{wait}\n    %duplicate = {expression}\n    tile.await %duplicate", 1)
  elif defect == "exchange_equal_shape_inputs":
    a, b = kernel["ins"]
    assert a["shape"] == b["shape"] and a["handle"] != b["handle"]
    a["handle"], b["handle"] = b["handle"], a["handle"]

  hw, sim = HardwareConfig(), SimConfig(fidelity="runtime")
  program = compile_program(parse_workload_ir(source), hw, sim, binding_assumptions=bindings)
  package = {
    "binding_manifest": {"kernels": [kernel]},
    "control_plane": {
      "schema_version": program.schema_version,
      "compiler_abi": program.compiler_abi,
      "artifact_hash": program.artifact_hash,
    },
  }
  compiled = serialize_compiled_program(program)
  if defect == "none":
    verify_control_plane(package, compiled, hw=hw, sim=sim, actual_bindings=bindings)
  else:
    with pytest.raises(PackageError, match="VME_VIEWS_MISMATCH"):
      verify_control_plane(package, compiled, hw=hw, sim=sim, actual_bindings=bindings)


# ----------------------------------------------------------------- tamper negatives
def test_tampered_pin_is_refused() -> None:
  _refuses(
    lambda d: d["expected_blob"]["qk_transpose"].update(
      output_bf16_hex="00" + d["expected_blob"]["qk_transpose"]["output_bf16_hex"][2:]
    ),
    "EXPECTED_BYTES_MISMATCH",
  )
  _refuses(
    lambda d: d["cases"][0]["input"]["blocks"][0].update(
      seed=d["cases"][0]["input"]["blocks"][0]["seed"] + 1
    ),
    "INPUT_PIN_MISMATCH",
  )
  _refuses(lambda d: d["cases"][2]["expect"]["output"].update(sha256="0" * 64), "OUTPUT_PIN_MISMATCH")
  _refuses(lambda d: d["cases"][3]["expect"]["rvv_flags_delta"].update(nx=0), "RVV_FLAGS_PIN_MISMATCH")
  _refuses(lambda d: d["cases"][4]["expect"].update(vtfmm_steps=1), "STEPS_PIN_MISMATCH")
  _refuses(lambda d: d["cases"][6]["expect"].update(kd01_cells=3), "KD01_PIN_MISMATCH")


def test_schema_is_strict() -> None:
  _refuses(lambda d: d.update(extra=1), "UNKNOWN_FIELD")
  _refuses(lambda d: d["cases"][0].update(package_dir="elsewhere"), "BAD_PACKAGE_DIR")
  _refuses(lambda d: d["cases"].pop(), "BAD_CASE_COUNT")
  _refuses(lambda d: d["cases"][1].update(variant="full"), "BAD_CASE_NAME")
  _refuses(lambda d: d["cases"][5]["blocking"].update(seed="tile_load"), "BAD_SEED_METHOD")
  _refuses(lambda d: d["cases"][7]["blocking"].update(tile_m=9), "TILE_MISMATCH")


# ----------------------------------------------------------------- build rejections (two of three)
def _run_cn_package(binding: Path, out: Path) -> subprocess.CompletedProcess:
  return subprocess.run(
    [
      "bash",
      str(H / "scripts/cn.sh"),
      "package",
      "--binding",
      str(binding),
      "--config",
      str(CONFIG),
      "--out",
      str(out),
    ],
    capture_output=True,
    text=True,
    timeout=600,
    cwd=REPO,
  )


@pytest.mark.parametrize("case_name", ["matmul_kblock", "conv_im2col_tail"])
def test_build_rejects_f32_output_dtype(case_name: str, tmp_path: Path) -> None:
  """Negative 1 of 3: an output view declared f32 while masquerading as the bf16 tensor path
  is refused at BUILD time by the sealed contract (`external_f32_output: forbidden`)."""
  source = BINDINGS / f"{case_name}.yaml"
  broken = yaml.safe_load(source.read_text())
  for view in broken["manifest_kernel"]["outs"]:
    view["dtype"] = "f32"
  path = tmp_path / f"{case_name}_f32_out.yaml"
  path.write_text(yaml.safe_dump(broken, sort_keys=False))
  result = _run_cn_package(path, tmp_path / "pkg_f32")
  assert result.returncode == 1, (result.returncode, result.stdout, result.stderr)
  assert "EXTERNAL_DTYPE_FORBIDDEN" in result.stdout + result.stderr


@pytest.mark.parametrize("case_name", ["qk_transpose", "av_product_tail"])
@pytest.mark.parametrize(("empty", "code"), [(False, "MISSING_FIELD"), (True, "MISSING_VIEWS")])
def test_build_rejects_missing_views(case_name: str, empty: bool, code: str, tmp_path: Path) -> None:
  """Negative 2 of 3: a kernel without explicit ins/outs is refused at BUILD time -- views are
  never inferred from an op name, buffer order or an adjacent DMA (CMP-19)."""
  source = BINDINGS / f"{case_name}.yaml"
  broken = yaml.safe_load(source.read_text())
  for side in ("ins", "outs"):
    if empty:
      broken["manifest_kernel"][side] = []
    else:
      broken["manifest_kernel"].pop(side)
  path = tmp_path / f"{case_name}_no_views.yaml"
  path.write_text(yaml.safe_dump(broken, sort_keys=False))
  result = _run_cn_package(path, tmp_path / f"pkg_{code}")
  assert result.returncode == 1, (result.returncode, result.stdout, result.stderr)
  assert code in result.stdout + result.stderr


# ----------------------------------------------------------------- INT8 rejection reuses W3
@lru_cache(maxsize=1)
def _compiled_text() -> str:
  from pipeline_validator.compiled_program import serialize_compiled_program
  from pipeline_validator.compiler import compile_program
  from pipeline_validator.config import HardwareConfig, SimConfig
  from pipeline_validator.workloads import PowWorkload

  hw = HardwareConfig()
  return serialize_compiled_program(
    compile_program(PowWorkload(num_group_chunks=1, hw=hw).module, hw, SimConfig(fidelity="runtime"))
  )


def test_int8_runtime_rejection_is_w3_owned() -> None:
  """Negative 3 of 3 (runtime, NOT rebuilt here): an INT8 tensor-path hit is a hardware
  DISABLED_MODE fault of the W3-sealed policy store. This host check proves the fail-closed
  loading the hardware relies on: the compiled policy words carry INT8 with enabled=false, so
  any INT8 use faults in the Tile. The runtime rejection itself is W3's accepted evidence
  (rtl/vme/unit tb_vme_policy), deliberately reused, not reimplemented."""
  import hashlib

  from pipeline_validator.compiled_program import parse_compiled_program
  from pipeline_validator.package import seal
  from pipeline_validator.package.vme_policy import compile_vme_policy, decode_policy_words
  from pipeline_validator.tests.test_w5_package import EXAMPLE, IMAGE, SEMANTIC

  pkg = json.loads(EXAMPLE.read_text())
  pkg["image"]["bytes_sha256"] = hashlib.sha256(IMAGE).hexdigest()
  program = parse_compiled_program(_compiled_text())
  pkg["control_plane"] = {
    "schema_version": program.schema_version,
    "compiler_abi": program.compiler_abi,
    "artifact_hash": program.artifact_hash,
    "source_hash": program.source_hash,
  }
  sealed = seal(pkg, compiled_text=_compiled_text(), **SEMANTIC())
  policy = compile_vme_policy(sealed)
  assert policy.mode_table_name == "reference"
  decoded = decode_policy_words(policy.to_setup_words())
  int8 = [mode for mode in decoded["modes"] if mode["mtwiden"] == 3]
  assert int8 and int8[0]["enabled"] is False
