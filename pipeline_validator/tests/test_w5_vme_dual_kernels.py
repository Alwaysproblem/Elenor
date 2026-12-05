"""C043 dual-Context VME acceptance: oracle pins, schedule construction and graders.

Card pass-condition mapping (design/coral_nexus_tile/execution/G3_compute.md, C043):

  dual scenario regenerates bitwise from the C047 oracle .... test_dual_scenario_is_oracle_generated
  the dyadic role's chain is exact, non-zero, finite ...... test_role1_exact_dyadic_chain_is_flagless
  role ctx0 IS the canonical C048 single-task case ........ test_role0_is_the_canonical_single_case
  handwritten/tampered pins are refused ................... test_tampered_pin_is_refused
  swapped ledgers/buffers stay observable ................. test_roles_must_stay_distinguishable
  run-scenario fields are strict .......................... test_run_document_fields_are_strict
  schedule keeps the sealed kernel verbatim + roles verify . test_schedule_keeps_sealed_kernel_and_roles
  unexpected sealed control-plane shape is refused ........ test_schedule_refuses_unexpected_sealed_shape
  swapped/forged flags snapshots cannot pass .............. test_attribute_results_catches_swaps_and_forges
  retirements must match owners and sealed text .......... test_check_retirements_matches_owners_and_text
  dual acceptance requires overlapping lifetimes ......... test_check_overlap_requires_interleaving

HOST-SIDE ONLY: this module grades the SCENARIO against the independent C047 integer
oracle and the DRIVER's pure graders at their function boundaries. It never imports RTL,
never drives a Tile and never substitutes software results for a DUT -- a PASS here is not
oneTile cosim evidence; that seal belongs to independent `cn cosim` runs.
"""

from __future__ import annotations

import copy
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

REPO = Path(__file__).resolve().parents[2]
H = REPO / "hardware/coral_nexus"
ORACLE_DIR = H / "verification/oracle"
SCENARIO = H / "verification/scenarios/w5_matmul_dual.yaml"
BASE_SCENARIO = H / "verification/scenarios/w5_matmul_smoke.yaml"
RUN_SCENARIO = H / "verification/scenarios/matmul_dual_onetile.yaml"
PACKAGE_ROOT = REPO / "out/coral_nexus/C049/attempt-001/packages-final"
CONFIG = H / "configs/cs1_c2.yaml"

if str(ORACLE_DIR) not in sys.path:
  sys.path.insert(0, str(ORACLE_DIR))

import vme_dual_context_scenarios as dual  # noqa: E402
import vme_kernel_scenarios as w5s  # noqa: E402

from pipeline_validator.cosim.abi import CN_RETIRE_WORD_NAMES, NativeRetirement  # noqa: E402
from pipeline_validator.cosim.native_vme import grade_output  # noqa: E402
from pipeline_validator.cosim.native_vme_dual import (  # noqa: E402
  DualInputError,
  attribute_results,
  build_schedule_source,
  check_lifecycle_overlap,
  check_overlap,
  check_retirements,
  collect_lifetimes,
  dispatch_symbol,
  parse_run_document,
  sealed_context_name,
  split_sealed_module,
  verify_case_roles,
)

SEALED_PACKAGE = PACKAGE_ROOT / "matmul_kblock" / "A"


def _document() -> dict[str, Any]:
  return yaml.safe_load(SCENARIO.read_text(encoding="utf-8"))


def _refuses(mutate, code: str) -> None:
  broken = _document()
  mutate(broken)
  with pytest.raises(w5s.ScenarioError) as caught:
    dual.check_dual_pins(broken)
  assert caught.value.code == code, (caught.value.code, str(caught.value))


# ----------------------------------------------------------------- scenario vs oracle
def test_dual_scenario_is_oracle_generated() -> None:
  """The committed dual-role document is byte-identical to a fresh oracle regeneration."""
  document = _document()
  assert document["schema"] == dual.DUAL_SCHEMA
  assert document == dual.build_dual_document()
  report = dual.check_dual_pins(document)
  assert sorted(report["roles"]) == ["ctx0", "ctx1"]
  # ctx0 keeps the canonical case's inexact drain; ctx1's exact chain raises nothing.
  assert report["roles"]["ctx0"]["vme_flags_delta"] == 0
  assert report["roles"]["ctx0"]["rvv_flags_delta"] == 0x1
  assert report["roles"]["ctx1"]["vme_flags_delta"] == 0
  assert report["roles"]["ctx1"]["rvv_flags_delta"] == 0
  assert report["roles"]["ctx1"]["kd01_cells"] == 0
  assert report["roles"]["ctx1"]["vtfmm_steps"] == report["roles"]["ctx0"]["vtfmm_steps"] == 16


def test_role1_exact_dyadic_chain_is_flagless() -> None:
  """The dyadic role: finite non-zero powers of two, 32-term exact sums, zero ledgers."""
  case = dual.load_dual_case(SCENARIO)
  role1 = case.roles[1]
  for blob in role1.input_bytes.values():
    words = [blob[i : i + 2] for i in range(0, len(blob), 2)]
    assert all(w != b"\x00\x00" for w in words), "zero element in the dyadic operand"
    assert all((w[1] & 0x7F) not in (0x00, 0x7F) for w in words), "non-normal element"
  assert role1.vme_flags_delta == 0 and role1.rvv_flags_delta == 0
  # Independent exact-rational check of a few drained cells against the declared inputs.
  a1 = [int.from_bytes(role1.input_bytes["MAT_A1"][i : i + 2], "little") for i in range(0, 2048, 2)]
  b1 = [int.from_bytes(role1.input_bytes["MAT_B1"][i : i + 2], "little") for i in range(0, 2048, 2)]
  out = [int.from_bytes(role1.expected_output_bytes[i : i + 2], "little") for i in range(0, 512, 2)]
  for r in (0, 3, 7, 15):
    exact = sum(
      w5s.bf16_bits_to_rational(a1[k * 16 + r]) * w5s.bf16_bits_to_rational(b1[k * 16]) for k in range(32)
    )
    assert w5s.bf16_bits_to_rational(out[r * 16]) == exact, r


def test_role0_is_the_canonical_single_case() -> None:
  """Role ctx0 reuses the canonical C048 case's inputs, expected bytes and flags verbatim."""
  case = dual.load_dual_case(SCENARIO)
  canonical = {c.name: c for c in w5s.load_cases(BASE_SCENARIO)}["matmul_kblock"]
  role0 = case.roles[0]
  assert role0.input_bytes == dict(canonical.input_bytes)
  assert role0.expected_output_bytes == canonical.expected_output_bytes
  assert (role0.vme_flags_delta, role0.rvv_flags_delta) == (
    canonical.vme_flags_delta,
    canonical.rvv_flags_delta,
  )
  assert role0.vtfmm_steps == canonical.vtfmm_steps
  assert role0.bindings == canonical.bindings


def test_tampered_pin_is_refused() -> None:
  """A hand-edited pin anywhere in the dual document fails re-derivation."""

  def flip_second_input_sha(doc: dict[str, Any]) -> None:
    doc["second_input"]["blocks"][0]["sha256"] = "0" * 64

  def flip_ctx1_bytes(doc: dict[str, Any]) -> None:
    doc["expected_blob"]["ctx1"]["output_bf16_hex"] = "00" * 512

  def flip_ctx1_flags(doc: dict[str, Any]) -> None:
    doc["expected_blob"]["ctx1"]["rvv_flags_delta"] = 1

  def flip_ctx0_bytes(doc: dict[str, Any]) -> None:
    doc["expected_blob"]["ctx0"]["output_bf16_hex"] = doc["expected_blob"]["ctx1"]["output_bf16_hex"]

  def extra_key(doc: dict[str, Any]) -> None:
    doc["extra"] = 1

  def bad_base(doc: dict[str, Any]) -> None:
    doc["base_scenario"] = "hardware/coral_nexus/verification/scenarios/w5_rvv_smoke.yaml"

  def overlap(doc: dict[str, Any]) -> None:
    doc["second_input"]["bindings"]["MAT_A1"]["base_iova"] = 0x100000  # role-0 MAT_A window

  for mutate, code in (
    (flip_second_input_sha, "INPUT_PIN_MISMATCH"),
    (flip_ctx1_bytes, "EXPECTED_BYTES_MISMATCH"),
    (flip_ctx1_flags, "EXPECTED_FLAGS_MISMATCH"),
    (flip_ctx0_bytes, "EXPECTED_BYTES_MISMATCH"),
    (extra_key, "BAD_TOP_KEYS"),
    (bad_base, "BAD_BASE_SCENARIO"),
    (overlap, "OVERLAPPING_WINDOWS"),
  ):
    _refuses(mutate, code)


def test_roles_must_stay_distinguishable() -> None:
  """The acceptance's premise: the roles differ in data AND in both flag ledgers."""
  case = dual.load_dual_case(SCENARIO)
  role0, role1 = case.roles
  assert role0.rvv_flags_delta != role1.rvv_flags_delta, "identical RVV ledgers cannot catch a swap"
  assert role0.expected_output_bytes != role1.expected_output_bytes
  assert role0.input_bytes["MAT_A"] != role1.input_bytes["MAT_A1"]
  # And a pin edit that would equalize them is still refused by re-derivation first.

  def same_flags(doc: dict[str, Any]) -> None:
    doc["expected_blob"]["ctx1"]["rvv_flags_delta"] = doc["expected_blob"]["ctx0"]["rvv_flags_delta"]

  def same_bytes(doc: dict[str, Any]) -> None:
    doc["expected_blob"]["ctx1"]["output_bf16_hex"] = doc["expected_blob"]["ctx0"]["output_bf16_hex"]

  _refuses(same_flags, "EXPECTED_FLAGS_MISMATCH")
  _refuses(same_bytes, "EXPECTED_BYTES_MISMATCH")


# ----------------------------------------------------------------- run-scenario + schedule
def test_run_document_fields_are_strict() -> None:
  document = yaml.safe_load(RUN_SCENARIO.read_text(encoding="utf-8"))
  oracle, root, case, modes, budget = parse_run_document(document)
  assert oracle.is_file() and root.is_dir()
  assert (case, modes, budget) == ("matmul_kblock", ("ctx0", "ctx1", "dual"), 30000)
  for mutate in (
    lambda d: d.pop("modes"),
    lambda d: d.update(extra=1),
    lambda d: d.update(modes=["ctx2"]),
    lambda d: d.update(modes=["ctx0", "ctx0"]),
    lambda d: d.update(modes=[]),
    lambda d: d.update(max_cycles=0),
    lambda d: d.update(package_root="/etc"),
  ):
    broken = copy.deepcopy(document)
    mutate(broken)
    with pytest.raises(DualInputError, match="dual VME"):
      parse_run_document(broken)


def test_schedule_refuses_unexpected_sealed_shape() -> None:
  with pytest.raises(DualInputError):
    split_sealed_module("builtin.module {\n  tile.program @x {\n    tile.return\n  }\n}\n")
  with pytest.raises(DualInputError):
    dispatch_symbol("builtin.module {\n  nest.context @c {\n    nest.return\n  }\n}\n")


@pytest.mark.skipif(
  not (SEALED_PACKAGE / "compiled_program.json").is_file(), reason="sealed package absent"
)
def test_schedule_keeps_sealed_kernel_and_roles() -> None:
  """Every mode's schedule: sealed tile program verbatim, same context symbol, sealed roles."""
  from pipeline_validator.compiled_program import parse_compiled_program
  from pipeline_validator.compiler import compile_program
  from pipeline_validator.config import HardwareConfig, SimConfig
  from pipeline_validator.cosim.native_vme_dual import collect_dispatches
  from pipeline_validator.cosim.program_prepare import load_program_release
  from pipeline_validator.execution_ir import ExecTileGroupTask, GlobalBinding
  from pipeline_validator.loader import load_program
  from pipeline_validator.package.seal import check_vme_launch
  from pipeline_validator.workload_ir import parse_workload_ir

  release = load_program_release(
    SEALED_PACKAGE.parent / "release.yaml", SEALED_PACKAGE.parent, config_path=CONFIG
  )
  (kernel,) = release.packages["A"].view["binding_manifest"]["kernels"]
  sealed = parse_compiled_program((SEALED_PACKAGE / "compiled_program.json").read_text())
  check_vme_launch(kernel, sealed.entry)
  head = split_sealed_module(sealed.source_ir)
  symbol, context_name = dispatch_symbol(sealed.source_ir), sealed_context_name(sealed.source_ir)
  hw, sim = HardwareConfig().with_overrides(num_tiles=1), SimConfig(fidelity="full_memory", context_count=2)
  sealed_bindings = {
    name: GlobalBinding(b.name, b.base_iova, b.size_bytes, b.permissions)
    for name, b in release.bindings.items()
  }
  sealed_entry = load_program(
    compile_program(parse_workload_ir(sealed.source_ir), hw, sim, binding_assumptions=sealed_bindings),
    hw,
    sim,
    actual_bindings=sealed_bindings,
  ).compiled.entry
  sealed_role = check_vme_launch(kernel, sealed_entry)
  case = dual.load_dual_case(SCENARIO)
  for mode in ("ctx0", "ctx1", "dual"):
    roles = case.roles if mode == "dual" else (case.roles[0 if mode == "ctx0" else 1],)
    contexts = tuple(role.context for role in roles)
    bindings = {
      spec.name: GlobalBinding(spec.name, spec.base_iova, spec.size_bytes, spec.permissions)
      for role in roles
      for spec in role.bindings
    }
    source = build_schedule_source(
      sealed.source_ir,
      symbol,
      context_name,
      tuple((role.context, "1" if role.context else "") for role in roles),
    )
    assert source.startswith(head + "\n"), mode
    assert source.count("nest.context @") == 1 and f"nest.context @{context_name}" in source
    assert "tile.program" not in source[len(head) :], "schedule must not duplicate the kernel"
    entry = load_program(
      compile_program(parse_workload_ir(source), hw, sim, binding_assumptions=bindings),
      hw,
      sim,
      actual_bindings=bindings,
    ).compiled.entry
    assert isinstance(entry, ExecTileGroupTask)
    dispatches = collect_dispatches(entry)
    assert [role.context_id for _, _, role in dispatches] == list(contexts)
    assert verify_case_roles(dispatches, sealed_role, contexts) == []
    if mode == "ctx0":
      assert {n: bindings[n] for n in ("MAT_A", "MAT_B", "MAT_C")} == dict(release.bindings)


# ----------------------------------------------------------------- pure graders
def _owner(slot: int, task_id: int) -> dict[str, Any]:
  return {
    "ctx_slot": slot,
    "ctx_generation": 0,
    "task_key": {
      "context_handle": 0,
      "dispatch_ordinal": 0,
      "launch_generation": 0,
      "root_launch_generation": 0,
      "task_id": task_id,
    },
  }


def _result(slot: int, vme: int, rvv: int, *, task_id: int = 0, identity: bool = True) -> Any:
  return SimpleNamespace(
    ctx_slot=slot,
    ctx_generation=0,
    program_id=1 if identity else 9,
    program_version=1,
    program_epoch=0,
    slot_address=0,
    package_hash=b"\x01" * 32,
    task_key=SimpleNamespace(to_wire_fields=lambda: _owner(slot, task_id)["task_key"]),
    flags_valid=True,
    vme_valid=True,
    vme_flags=vme,
    rvv_flags=rvv,
  )


_SETUP = SimpleNamespace(
  program_id=1, version=1, program_epoch=0, slot_address=0, package_hash=b"\x01" * 32
)


def test_attribute_results_catches_swaps_and_forges() -> None:
  owners = {(0, 0): _owner(0, 0), (1, 0): _owner(1, 1)}
  # Swapped twin ledgers: ctx0 observes the exact role's zero flags, ctx1 the NX ledger.
  flags, errors = attribute_results(
    [_result(0, 0, 0, task_id=0), _result(1, 0, 1, task_id=1)], owners, _SETUP, (0, 1)
  )
  assert not errors and flags == {0: (0, 0), 1: (0, 1)}
  # Grading against the per-role expectations catches the swap on both sides.
  assert any("RVV IEEE flags" in e for e in grade_output(b"\x00\x00", b"\x00\x00", (0, 1), flags[0]))
  assert any("RVV IEEE flags" in e for e in grade_output(b"\x00\x00", b"\x00\x00", (0, 0), flags[1]))
  # A missing, duplicated, forged-key or foreign-image snapshot each fail on their own.
  for results, expected, needle in (
    ([_result(0, 0, 1)], (0, 1), "expected 2 terminal flags snapshots"),
    ([_result(0, 0, 1), _result(0, 0, 1, task_id=0)], (0, 1), "more than one terminal flags snapshot"),
    ([_result(0, 0, 1), _result(1, 0, 0, task_id=7)], (0, 1), "does not belong to an admitted owner"),
    (
      [_result(0, 0, 1), _result(1, 0, 0, identity=False)],
      (0, 1),
      "does not belong to the installed image",
    ),
    ([_result(2, 0, 1)], (0,), "no terminal flags snapshot"),
  ):
    _, errors = attribute_results(results, owners, _SETUP, expected)
    assert any(needle in e for e in errors), (needle, errors)


def _retirement(ctx: int, edge: int, pc: int, word: int, *, trap: int = 0) -> NativeRetirement:
  words = [0] * 16
  words[CN_RETIRE_WORD_NAMES.index("ctx_slot")] = ctx
  words[CN_RETIRE_WORD_NAMES.index("ctx_generation")] = 0
  words[CN_RETIRE_WORD_NAMES.index("pc")] = pc
  words[CN_RETIRE_WORD_NAMES.index("instruction")] = word
  words[CN_RETIRE_WORD_NAMES.index("trap")] = trap
  return NativeRetirement(lane=0, edge_ordinal=edge, words=tuple(words))


def test_check_retirements_matches_owners_and_text() -> None:
  owners = {(0, 0): _owner(0, 0), (1, 0): _owner(1, 1)}
  text = b"\x00" * 64
  text = text[:4] + (0xF20010F7).to_bytes(4, "little") + text[8:]  # one VTFMM at text_base+4
  vtfmm = int.from_bytes(text[4:8], "little")
  good = [
    (0, _retirement(0, 100, 4, vtfmm)),
    (0, _retirement(0, 110, 8, 0)),
    (0, _retirement(1, 120, 4, vtfmm)),
  ]
  stats, errors = check_retirements(good, owners, text, 0)
  assert errors == []
  assert stats[0]["vtfmm"] == 1 and stats[1]["vtfmm"] == 1
  assert stats[0]["retirements"] == 2 and stats[1]["retirements"] == 1
  assert stats[0]["first_edge"] == 100 and stats[1]["last_edge"] == 120
  for bad, needle in (
    ((0, _retirement(0, 130, 62, vtfmm)), "sealed text"),  # straddles the text end
    ((0, _retirement(0, 130, 4, vtfmm ^ 1)), "sealed text"),  # word differs from sealed bytes
    ((0, _retirement(0, 130, 4, vtfmm, trap=1)), "sealed text"),
    ((0, _retirement(2, 130, 4, vtfmm)), "sealed text"),  # not an admitted owner
  ):
    _, errors = check_retirements([bad], owners, text, 0)
    assert any(needle in e for e in errors), (bad[1].words, errors)


def test_check_overlap_requires_interleaving() -> None:
  interleaved = {
    0: {"first_edge": 100, "last_edge": 300, "retirements": 5, "vtfmm": 1},
    1: {"first_edge": 150, "last_edge": 400, "retirements": 5, "vtfmm": 1},
  }
  overlap, errors = check_overlap(interleaved, (0, 1))
  assert errors == [] and overlap["overlapped"] is True
  serialized = {0: interleaved[0], 1: {"first_edge": 400, "last_edge": 500, "retirements": 5, "vtfmm": 1}}
  overlap, errors = check_overlap(serialized, (0, 1))
  assert any("serialized" in e for e in errors) and overlap["overlapped"] is False
  overlap, errors = check_overlap(interleaved, (0,))
  assert errors == [] and overlap["overlapped"] is None


def _lifecycle_event(category: str, name: str, cycle: int, ctx: int, **extra: Any) -> dict[str, Any]:
  return {
    "track": "Tile0",
    "category": category,
    "name": name,
    "cycle": cycle,
    "args": {"ctx_slot": ctx, "ctx_generation": 0, **extra},
  }


def test_lifetimes_fold_and_require_intersection() -> None:
  owners = {(0, 0): _owner(0, 0), (1, 0): _owner(1, 1)}
  events = [
    _lifecycle_event("Cosim:Admission", "admission_accepted", 40, 0),
    _lifecycle_event("Boundary:Retirement", "retire_ready", 2900, 0),
    _lifecycle_event("Boundary:Retirement", "retire_authorized", 2910, 0),
    _lifecycle_event("Boundary:Retirement", "task_completion", 3000, 0, status="DONE"),
    _lifecycle_event("Cosim:Admission", "admission_accepted", 45, 1),
    _lifecycle_event("Boundary:Retirement", "task_completion", 3100, 1, status="DONE"),
    _lifecycle_event("Cosim:Admission", "admission_accepted", 99, 2),  # not an owner: dropped
  ]
  rows = collect_lifetimes(events, owners)
  assert set(rows) == {(0, 0), (1, 0)}
  report, errors = check_lifecycle_overlap(rows, (0, 1))
  assert errors == []
  assert report["lifetimes_overlapped"] is True
  assert report["effective_lifetimes"]["ctx0"]["accepted_cycle"] == 40
  assert report["effective_lifetimes"]["ctx1"]["completed_cycle"] == 3100


def test_lifetimes_catch_serialization_and_missing_terminals() -> None:
  owners = {(0, 0): _owner(0, 0), (1, 0): _owner(1, 1)}
  serialized = collect_lifetimes(
    [
      _lifecycle_event("Cosim:Admission", "admission_accepted", 40, 0),
      _lifecycle_event("Boundary:Retirement", "task_completion", 3000, 0, status="DONE"),
      _lifecycle_event("Cosim:Admission", "admission_accepted", 3100, 1),
      _lifecycle_event("Boundary:Retirement", "task_completion", 5000, 1, status="DONE"),
    ],
    owners,
  )
  report, errors = check_lifecycle_overlap(serialized, (0, 1))
  assert any("effective lifetimes never overlap" in e for e in errors)
  assert report["lifetimes_overlapped"] is False
  # A stall (no TASK_COMPLETION) and a non-DONE terminal each fail on their own.
  stalled = collect_lifetimes([_lifecycle_event("Cosim:Admission", "admission_accepted", 40, 1)], owners)
  _, errors = check_lifecycle_overlap(stalled, (1,))
  assert any("TASK_COMPLETION observations, expected 1" in e for e in errors)
  errored = collect_lifetimes(
    [
      _lifecycle_event("Cosim:Admission", "admission_accepted", 40, 0),
      _lifecycle_event("Cosim:Admission", "admission_accepted", 41, 0),
      _lifecycle_event("Boundary:Retirement", "task_completion", 3000, 0, status="ERROR"),
    ],
    owners,
  )
  _, errors = check_lifecycle_overlap(errored, (0,))
  assert any("FINAL ACCEPT observations, expected 1" in e for e in errors)
  assert any("expected 'DONE'" in e for e in errors)


def test_manifest_pins_the_schedule_and_both_roles() -> None:
  """The archived manifest names every role's bindings, input digests and expectations."""
  case = dual.load_dual_case(SCENARIO)
  document = _document()
  for role in case.roles:
    blob = document["expected_blob"][f"ctx{role.context}"]
    assert blob["output_bf16_hex"] == role.expected_output_bytes.hex()
    assert blob["vme_flags_delta"] == role.vme_flags_delta
    assert blob["rvv_flags_delta"] == role.rvv_flags_delta
  assert json.loads(json.dumps(sorted(b.name for b in case.roles[1].bindings))) == [
    "MAT_A1",
    "MAT_B1",
    "MAT_C1",
  ]
