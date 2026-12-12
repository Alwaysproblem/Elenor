"""W6 stimuli cannot weaken a frozen schedule or redirect cancellation across owners."""

from __future__ import annotations

import pytest
import yaml

from pipeline_validator.cosim.abi import CN_RETIRE_WORD_NAMES, NativeRetirement
from pipeline_validator.cosim.cu_terminals import (
  CASES,
  NATIVE_CASES,
  TerminalJournal,
  load_case,
  resolve_case,
  stimulus,
)
from pipeline_validator.cosim.run import REPO_ROOT, CosimInputError


@pytest.mark.parametrize(
  ("section", "changes"),
  [
    ("inject", {"mode": "ctx0"}),
    ("inject", {"ctx": False}),
    ("inject", {"trigger": "first_mac"}),
    ("inject", {"trigger_edge": 20}),
    ("inject", {"hold_cycles": 0}),
    ("inject", {"plan_sha256": "0" * 64}),
    ("inject", {"release_sha256": "0" * 64}),
    ("native", {"terminals": 1}),
    ("native", {"late_drops": False}),
    ("unit", {"failed_chains": 0}),
  ],
)
def test_case_cannot_borrow_a_single_pin_or_weaken_closure(section, changes):
  case = load_case(CASES["U4-b"])
  target = case["inject"] if section == "inject" else case["expect"][section]
  target.update(changes)
  with pytest.raises(CosimInputError, match="W6"):
    resolve_case(case)


@pytest.mark.parametrize("ctx", [0, 1])
def test_quad_cancel_cannot_be_redirected_to_its_peer_or_borrow_the_u4_plan(ctx):
  case = load_case(NATIVE_CASES[f"Q4-{ctx}"])
  case["inject"]["ctx"] = 1 - ctx
  with pytest.raises(CosimInputError, match="W6 stimulus"):
    resolve_case(case)
  other = load_case(CASES["U4-b"])
  case["inject"] = other["inject"] | {"ctx": ctx}
  with pytest.raises(CosimInputError, match="W6 stimulus"):
    resolve_case(case)


@pytest.mark.parametrize("ctx", [0, 1])
def test_a_native_quad_cancel_has_no_bench_hold_input(ctx):
  case = load_case(NATIVE_CASES[f"Q4-{ctx}"])
  case["inject"]["hold_cycles"] = 5
  with pytest.raises(CosimInputError, match="W6 stimulus"):
    resolve_case(case)


def test_bench_cases_keep_their_hold_input():
  case = load_case(CASES["U4-a"])
  del case["inject"]["hold_cycles"]
  with pytest.raises(CosimInputError, match="W6 stimulus"):
    resolve_case(case)


def test_duplicate_case_does_not_select_a_different_experiment(tmp_path):
  path = tmp_path / "cancel.yaml"
  path.write_text("case: U4-a\n" + CASES["U4-d"].read_text())
  with pytest.raises(CosimInputError, match="duplicate YAML key"):
    load_case(path)


@pytest.mark.parametrize("root", ["/tmp", "out/../packages", "out//packages"])
def test_release_relocation_cannot_escape_the_plan_contract(root):
  case = load_case(CASES["U4-a"])
  case["inject"]["package_root"] = root
  with pytest.raises(CosimInputError, match="package_root"):
    resolve_case(case)


def test_relocated_case_cannot_fall_back_to_the_plan_package(tmp_path):
  case = load_case(CASES["U4-c"])
  case["inject"]["package_root"] = "hardware/coral_nexus/kernels"
  path = tmp_path / "relocated.yaml"
  path.write_text(yaml.safe_dump(case))
  relocated = load_case(path)
  with pytest.raises(CosimInputError, match="W6 release member: release.yaml"):
    resolve_case(relocated)


def test_stale_generation_follows_the_refill_not_the_first_use_of_the_frame():
  case = load_case(CASES["U4-c"])
  binding = REPO_ROOT / "hardware/coral_nexus/kernels/bindings/cu_pipeline3.yaml"
  kernel = yaml.safe_load(binding.read_bytes())["manifest_kernel"]
  actions = kernel["setup_policy"]["actions"]
  first, _, refill = sorted(
    (i for i, action in enumerate(actions) if action.get("binding") == 0),
    key=lambda i: actions[i]["l2_offset"],
  )
  actions[first], actions[refill] = actions[refill], actions[first]
  chosen = actions[stimulus(case, kernel)["action"]]
  assert chosen["frame_offset"] == actions[refill]["frame_offset"]
  assert chosen["l2_offset"] == 2 * chosen["byte_length"]


def _retired(ctx: int, edge: int, instruction: int, *, trap: int = 0) -> NativeRetirement:
  fields = {"ctx_slot": ctx, "ctx_generation": 9 + ctx, "instruction": instruction, "trap": trap}
  return NativeRetirement(ctx * 8, edge, tuple(fields.get(name, 0) for name in CN_RETIRE_WORD_NAMES))


def test_dual_trigger_requires_both_macs_and_does_not_follow_the_last_retiring_context():
  journal = TerminalJournal(load_case(CASES["U4-b"])["inject"], ())
  mac = 0xF20010F7
  journal.retired(_retired(0, 20, mac))
  journal.retired(_retired(0, 22, mac))
  journal.retired(_retired(1, 25, mac, trap=1))
  assert journal.trigger is None
  journal.retired(_retired(1, 30, mac))
  journal.retired(_retired(1, 42, mac))
  assert journal.trigger is not None
  assert journal.trigger["edge_ordinal"] == 30
  assert journal.trigger["words"][0:2] == [1, 10]


def test_drain_cancel_cannot_trigger_on_an_earlier_matrix_operation():
  journal = TerminalJournal(load_case(CASES["U4-a"])["inject"], ())
  journal.retired(_retired(0, 15, 0x43E06057))  # VTZERO
  journal.retired(_retired(0, 21, 0xF20010F7))  # VTFMM
  journal.retired(_retired(0, 26, 0x43F06257))  # VTMV.V.T v4
  assert journal.trigger is not None
  assert journal.trigger["edge_ordinal"] == 26
