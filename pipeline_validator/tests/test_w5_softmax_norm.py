"""C050 / W5 softmax, online softmax & LayerNorm kernel scenarios: dual-layer verification & refusals.

Card pass-condition mapping:
  six-case scenario regenerates bitwise from the oracle ............ test_scenario_is_oracle_generated
  equations, approximation & reduction_bounds match contract ....... test_equations_approximation_and_bounds_match_contract
  dual-layer math sanity (exact rational softmax & zero-err norm) .. test_dual_layer_math_sanity
  distinguishing patterns (max-stability, online rescale, affine) .. test_patterns_are_distinguishing
  tampered scenario pins are refused ............................... test_tampered_pins_are_refused
  out-of-domain X refused even with regenerated pins ............... test_out_of_domain_x_is_refused_even_with_regenerated_pins
  norm_tail conditioned cancellation & corrupt rejection ........... test_norm_tail_conditioned_cancellation_and_corrupt_rejection
  single-case wrappers refuse cross-family oracle scenarios ........ test_wrapper_refuses_cross_family_oracle_scenario
  build refuses missing equation/approx/bounds & out-of-bound N .... test_build_refuses_missing_or_out_of_bound_fields

HOST-SIDE ONLY: grades the scenario & sealed bindings against the C047/C050 pure-integer/Fraction
oracle and production `cn package`. OneTile RTL cosim evidence lives in independent `cn cosim` runs.
"""

from __future__ import annotations

import copy
import subprocess
import sys
from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest
import yaml

from pipeline_validator.package import binding_ir

REPO = Path(__file__).resolve().parents[2]
H = REPO / "hardware/coral_nexus"
ORACLE_DIR = H / "verification/oracle"
BINDINGS = H / "kernels/bindings"
CONFIG = H / "configs/cs1_c2.yaml"
SCENARIO = H / "verification/scenarios/w5_softmax_smoke.yaml"

if str(ORACLE_DIR) not in sys.path:
  sys.path.insert(0, str(ORACLE_DIR))

import softmax_norm_scenarios as w5sm  # noqa: E402
from bitwise_scalar import FP32_POS_INF  # noqa: E402

CASE_NAMES = tuple(f"{family}{suffix}" for family in w5sm.FAMILIES for suffix in ("", "_tail"))


def _document() -> dict[str, Any]:
  return yaml.safe_load(SCENARIO.read_text(encoding="utf-8"))


def _plan(name: str) -> dict[str, Any]:
  case = next(case for case in _document()["cases"] if case["name"] == name)
  return w5sm.plan_from_case(case)


def _refuses(mutate: Any, code: str) -> None:
  broken = copy.deepcopy(_document())
  mutate(broken)
  with pytest.raises(w5sm.ScenarioError) as caught:
    w5sm.check_scenario_pins(broken)
  assert caught.value.code == code, (caught.value.code, str(caught.value))


def _cn_package(binding: Path, out: Path) -> subprocess.CompletedProcess[str]:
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
    check=False,
  )


# ----------------------------------------------------------------- scenario vs oracle
def test_scenario_is_oracle_generated() -> None:
  """The committed six cases are byte-identical to a fresh oracle regeneration."""
  document = _document()
  assert document["schema"] == w5sm.SCENARIO_SCHEMA
  assert [case["name"] for case in document["cases"]] == list(CASE_NAMES)
  assert document == w5sm.build_scenario_document()
  report = w5sm.check_scenario_pins(document)
  assert sorted(report["cases"]) == sorted(CASE_NAMES)
  assert report["cases"]["norm"]["math_sanity_worst_abs_error"] == "0"


def test_equations_approximation_and_bounds_match_contract() -> None:
  """Equations, exp approximation parameters and reduction bounds match the sealed W5 contract."""
  contract_eq = binding_ir.canonical_equations()
  contract_approx = binding_ir.canonical_approximation()
  document = _document()
  for case in document["cases"]:
    family = case["family"]
    assert case["equation"] == contract_eq[family]
    assert case["reduction_bounds"] == binding_ir.canonical_reduction_bounds(family)
    if family in ("softmax", "softmax_online"):
      assert case["approximation"] == contract_approx
    else:
      assert "approximation" not in case


def test_cosim_loader_serves_all_six_cases() -> None:
  cases = w5sm.load_cases(SCENARIO)
  assert tuple(case.name for case in cases) == CASE_NAMES
  for case in cases:
    assert case.launch_slot == "A"
    assert case.reduction_bounds == binding_ir.canonical_reduction_bounds(case.family)
    by_name = {b.name: b for b in case.bindings}
    assert set(case.input_bytes) | {case.output_binding} == set(by_name)
    for name, blob in case.input_bytes.items():
      assert len(blob) == by_name[name].size_bytes
      assert "r" in by_name[name].permissions
    assert len(case.expected_output_bytes) == by_name[case.output_binding].size_bytes
    assert case.witness and all(v > 0 for v in case.witness.values())


# ----------------------------------------------------------------- dual-layer math sanity
def test_dual_layer_math_sanity() -> None:
  """Layer (b) independently checks mathematical softmax(X) and LayerNorm(X, scale, shift) in
  pure Fraction arithmetic: ISA bitwise agreement alone cannot approve a wrong exp polynomial."""
  bound = Fraction(
    w5sm.APPROXIMATION["max_abs_error"]["numerator"],
    w5sm.APPROXIMATION["max_abs_error"]["denominator"],
  )
  for name in CASE_NAMES:
    plan = _plan(name)
    replay = w5sm.replay_case(plan)
    tensors = {spec.binding: spec.elements() for spec in plan["inputs"]}
    worst = w5sm.math_sanity_check(
      plan["family"], plan["variant"], tensors, replay.output_values, max_abs_error=bound
    )
    if name == "norm":
      assert worst == 0, f"norm full must be exact zero error, got {worst}"
    elif plan["family"] in ("softmax", "softmax_online"):
      assert worst <= bound, (name, worst, bound)

  # Anti-self-consistency proof: a bogus polynomial (c1 = 0.0 instead of 1.0) produces consistent
  # ISA bitwise replay bytes, yet Layer (b) rejects it against exact mathematical softmax(X).
  bad_coeffs = (0x3F800000, 0x00000000, 0x3F000000, 0x3E2AAAAB, 0x3D2AAAAB)
  for name in ("softmax", "softmax_online"):
    plan = _plan(name)
    bogus = w5sm.replay_case(plan, coeffs_bits=bad_coeffs)
    tensors = {spec.binding: spec.elements() for spec in plan["inputs"]}
    with pytest.raises(w5sm.ScenarioError) as caught:
      w5sm.math_sanity_check(
        plan["family"], plan["variant"], tensors, bogus.output_values, max_abs_error=bound
      )
    assert caught.value.code == "APPROX_BOUND_EXCEEDED"


# ----------------------------------------------------------------- distinguishing patterns
def test_patterns_are_distinguishing() -> None:
  """Pinned vectors actively distinguish max-subtraction stability, online rescaling, and norm affine/eps."""
  # 1. softmax/softmax_tail: naive unshifted exp(+100.0) overflows FP32 to +Inf (breaking Inf/Inf).
  for name in ("softmax", "softmax_tail"):
    plan = _plan(name)
    x = plan["inputs"][0].elements()
    assert x[0] == 0x42C8  # +100.0
    # Unshifted, unclamped 4-term Taylor exp_approx(+100.0) overflows FP32 to +Inf!
    v, _ = w5sm.exp_approx_fp32(w5sm._widen(x[0]), z_floor_bits=0xFF800000)
    assert v == FP32_POS_INF
    # Yet the stabilized replay produces finite, bounded probabilities summing near 1.0.
    replay = w5sm.replay_case(plan)
    assert all(b not in (0x7F80, 0xFF80, 0x7FC0) for b in replay.output_values)
    assert replay.output_values[0] > 0 and replay.output_values[1] < 0x3400

  # 2. softmax_online/softmax_online_tail: omitting d_0 * exp(m_0 - m_1) breaks math sanity.
  for name in ("softmax_online", "softmax_online_tail"):
    plan = _plan(name)
    good = w5sm.replay_case(plan)
    no_rescale = w5sm.replay_case(plan, omit_online_rescale=True)
    assert no_rescale.output_values != good.output_values
    tensors = {spec.binding: spec.elements() for spec in plan["inputs"]}
    with pytest.raises(w5sm.ScenarioError) as caught:
      w5sm.math_sanity_check(plan["family"], plan["variant"], tensors, no_rescale.output_values)
    assert caught.value.code == "APPROX_BOUND_EXCEEDED"

  # 3. norm: omitting eps or swapping scale/shift rows changes the output bytes.
  norm_plan = _plan("norm")
  good_norm = w5sm.replay_case(norm_plan)
  no_eps = w5sm.replay_case(norm_plan, omit_norm_eps=True)
  assert no_eps.output_values != good_norm.output_values
  b_orig = norm_plan["inputs"][1].elements()
  b_swapped = b_orig[16:] + b_orig[:16]
  swapped_plan = {
    **norm_plan,
    "inputs": (
      norm_plan["inputs"][0],
      w5sm.InputSpec("B", 0, 32, tuple(enumerate(b_swapped)), tuple((i, "swap") for i in range(32))),
    ),
  }
  assert w5sm.replay_case(swapped_plan).output_values != good_norm.output_values


# ----------------------------------------------------------------- tampered scenario refusals
def test_tampered_pins_are_refused() -> None:
  def flip_output(doc: dict[str, Any]) -> None:
    hexed = doc["expected_blob"]["softmax"]["output_bf16_hex"]
    doc["expected_blob"]["softmax"]["output_bf16_hex"] = (
      ("00" if hexed[:2] != "00" else "ff") + hexed[2:]
    )

  def flip_flags(doc: dict[str, Any]) -> None:
    doc["cases"][0]["expect"]["rvv_flags_delta"]["nx"] = 0

  def flip_witness(doc: dict[str, Any]) -> None:
    doc["cases"][0]["expect"]["witness"]["vfdiv.vv"] = 1

  def flip_approx(doc: dict[str, Any]) -> None:
    doc["cases"][0]["approximation"]["squarings"] = 5

  def flip_bounds(doc: dict[str, Any]) -> None:
    doc["cases"][2]["reduction_bounds"]["state_window"] = 4

  _refuses(flip_output, "EXPECTED_BYTES_MISMATCH")
  _refuses(flip_flags, "RVV_FLAGS_PIN_MISMATCH")
  _refuses(flip_witness, "WITNESS_PIN_MISMATCH")
  _refuses(flip_approx, "APPROXIMATION_DRIFT")
  _refuses(flip_bounds, "REDUCTION_BOUNDS_DRIFT")


def test_out_of_domain_x_is_refused_even_with_regenerated_pins(tmp_path: Path) -> None:
  """Out-of-domain X (e.g. +512.0 = 0x4400 outside [-256, +256]) must be refused even when all
  SHA-256, flags, witness and expected_blob pins are regenerated cleanly."""
  doc = copy.deepcopy(_document())
  plan = {
    **_plan("softmax"),
    "inputs": (
      w5sm.InputSpec(
        "X",
        0xC050_0001,
        w5sm.N_FULL,
        tuple((i, 0x4400) for i in range(w5sm.N_FULL)),
        tuple((i, "+512.0 out-of-domain test") for i in range(w5sm.N_FULL)),
      ),
    ),
  }
  replay = w5sm.replay_case(plan)
  doc["cases"][0] = w5sm.build_case_document(replay)
  doc["expected_blob"]["softmax"] = {
    "schema": w5sm.EXPECTED_SCHEMA,
    "output_bf16_hex": replay.output_bytes.hex(),
    "rvv_flags_delta": replay.rvv_flags_delta,
  }
  with pytest.raises(w5sm.ScenarioError) as caught:
    w5sm.check_scenario_pins(doc)
  assert caught.value.code == "INPUT_OUT_OF_DOMAIN"

  bad_yaml = tmp_path / "ood.yaml"
  bad_yaml.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
  with pytest.raises(w5sm.ScenarioError) as caught_load:
    w5sm.load_cases(bad_yaml)
  assert caught_load.value.code == "INPUT_OUT_OF_DOMAIN"

  with pytest.raises(w5sm.ScenarioError) as caught_sanity:
    w5sm.math_sanity_check("softmax", "full", {"X": (0x4400,) * w5sm.N_FULL}, replay.output_values)
  assert caught_sanity.value.code == "INPUT_OUT_OF_DOMAIN"

  with pytest.raises(w5sm.ScenarioError) as caught_neg:
    w5sm.check_input_domain("norm", {"X": (0xC400,) * w5sm.N_FULL, "B": (0x3F80,) * (2 * w5sm.N_FULL)})
  assert caught_neg.value.code == "INPUT_OUT_OF_DOMAIN"

  with pytest.raises(w5sm.ScenarioError) as caught_nan:
    w5sm.check_input_domain("softmax", {"X": (0x7FC0,) + (0x3F80,) * (w5sm.N_FULL - 1)})
  assert caught_nan.value.code == "NON_FINITE_VALUE"


def test_norm_tail_conditioned_cancellation_and_corrupt_rejection() -> None:
  """In-domain affine cancellation on norm_tail (X=[128]*12+[129], scale=256, shift=74) matches
  the exact ISA replay (0x3de2) and satisfies the first-principles conditioned forward rounding
  bound, while corrupting the output is still rejected with NORM_BOUND_EXCEEDED."""
  cx = (0x4300,) * 12 + (0x4301,)
  cb = (0x4380,) * w5sm.N_TAIL + (0x4294,) * w5sm.N_TAIL
  plan = {
    "name": "norm_tail",
    "family": "norm",
    "variant": "tail",
    "kernel": "K-RVV-NORM-TAIL",
    "inputs": (
      w5sm.InputSpec("X", 0xC050_0103, w5sm.N_TAIL, tuple(enumerate(cx)), tuple((i, "cancel") for i in range(13))),
      w5sm.InputSpec("B", 0xC050_0104, 2 * w5sm.N_TAIL, tuple(enumerate(cb)), tuple((i, "cancel") for i in range(26))),
    ),
  }
  replay = w5sm.replay_case(plan)
  assert replay.output_values[0] == 0x3DE2
  tensors = {"X": cx, "B": cb}
  exact = w5sm.exact_norm_rational(cx, cb)
  lane0_err = abs(w5sm._bf16_to_frac(replay.output_values[0]) - exact[0])
  assert lane0_err > Fraction(3, 1000)

  worst = w5sm.math_sanity_check("norm", "tail", tensors, replay.output_values)
  assert worst >= lane0_err

  doc = copy.deepcopy(_document())
  doc["cases"][5] = w5sm.build_case_document(replay)
  doc["expected_blob"]["norm_tail"] = {
    "schema": w5sm.EXPECTED_SCHEMA,
    "output_bf16_hex": replay.output_bytes.hex(),
    "rvv_flags_delta": replay.rvv_flags_delta,
  }
  report = w5sm.check_scenario_pins(doc)
  assert "norm_tail" in report["cases"]

  corrupt = (0x4000, *replay.output_values[1:])
  with pytest.raises(w5sm.ScenarioError) as caught:
    w5sm.math_sanity_check("norm", "tail", tensors, corrupt)
  assert caught.value.code == "NORM_BOUND_EXCEEDED"


def test_wrapper_refuses_cross_family_oracle_scenario(tmp_path: Path) -> None:
  """cn_softmax_onetile/v1 refuses a C049 w5_rvv_smoke oracle (e.g. pow), and cn_rvv_onetile/v1
  symmetrically refuses a C050 w5_softmax_smoke oracle."""
  from pipeline_validator.cosim.run import EXIT_ERROR, run_cosim

  softmax_wrong = tmp_path / "softmax_wrong_family.yaml"
  softmax_wrong.write_text(
    yaml.safe_dump(
      {
        "schema": "cn_softmax_onetile/v1",
        "oracle_scenario": "hardware/coral_nexus/verification/scenarios/w5_rvv_smoke.yaml",
        "package_root": "out/coral_nexus/C050/packages",
        "cases": ["pow"],
        "max_cycles": 10000,
      },
      sort_keys=False,
    ),
    encoding="utf-8",
  )
  out_a = tmp_path / "out_softmax_wrong"
  assert run_cosim(softmax_wrong, "rtl", 1, CONFIG, out_a) == EXIT_ERROR
  assert not (out_a / "cs1_manifest.json").exists()

  rvv_wrong = tmp_path / "rvv_wrong_family.yaml"
  rvv_wrong.write_text(
    yaml.safe_dump(
      {
        "schema": "cn_rvv_onetile/v1",
        "oracle_scenario": "hardware/coral_nexus/verification/scenarios/w5_softmax_smoke.yaml",
        "package_root": "out/coral_nexus/C050/packages",
        "cases": ["softmax"],
        "max_cycles": 10000,
      },
      sort_keys=False,
    ),
    encoding="utf-8",
  )
  out_b = tmp_path / "out_rvv_wrong"
  assert run_cosim(rvv_wrong, "rtl", 1, CONFIG, out_b) == EXIT_ERROR
  assert not (out_b / "cs1_manifest.json").exists()


# ----------------------------------------------------------------- build-time negative refusals
@pytest.mark.parametrize(
  ("stem", "mutate", "needle"),
  [
    ("softmax_online", lambda mk: mk.pop("equation"), "equation"),
    ("softmax_online", lambda mk: mk.pop("approximation"), "approximation"),
    ("softmax_online", lambda mk: mk["approximation"].pop("coefficients_f32_hex"), "coefficients_f32_hex"),
    (
      "softmax_online",
      lambda mk: mk["approximation"].__setitem__("max_abs_error", {"numerator": 1, "denominator": 8}),
      "approximation_mismatch",
    ),
    ("softmax_online", lambda mk: mk.pop("reduction_bounds"), "reduction_bounds"),
    ("softmax_online", lambda mk: mk["reduction_bounds"].pop("state_window"), "state_window"),
    ("norm", lambda mk: mk["reduction_bounds"].pop("initial_state"), "initial_state"),
    (
      "softmax",
      lambda mk: (
        mk["ins"][0].__setitem__("shape", [17]),
        mk["outs"][0].__setitem__("shape", [17]),
        mk["launch_descriptors"][0].__setitem__("bytes", 34),
        mk["launch_descriptors"][1].__setitem__("bytes", 34),
      ),
      "reduction_bounds_mismatch",
    ),
  ],
)
def test_build_refuses_missing_or_out_of_bound_fields(
  stem: str, mutate: Any, needle: str, tmp_path: Path
) -> None:
  binding = yaml.safe_load((BINDINGS / f"{stem}.yaml").read_text())
  mutate(binding["manifest_kernel"])
  mutant = tmp_path / f"{stem}.yaml"
  mutant.write_text(yaml.safe_dump(binding))
  out = tmp_path / "refused"
  built = _cn_package(mutant, out)
  assert built.returncode == 1 and needle in built.stderr.lower(), built.stderr
  assert not list(out.rglob("package.json")) and not (out / "release.yaml").exists()
