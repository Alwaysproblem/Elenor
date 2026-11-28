"""C040e cosim harness tests: schema, verdict semantics, INCOMPLETE semantics, CLI wiring.

Deterministic and isolated: every case runs at function boundaries with small explicit inputs.
No RTL library exists in this environment and none is fabricated here; the validation refusals
that precede any RTL construction are exercised through the real ``run_cosim`` entry, and the
verdict/closure logic is exercised through the pure helpers the harness itself calls.
"""

from __future__ import annotations

import hashlib
import json
import struct
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

from pipeline_validator import cli
from pipeline_validator.cosim import run as cosim_run
from pipeline_validator.cosim.incomplete import (
  SCHEMA as INCOMPLETE_SCHEMA,
  IncompleteError,
  build_incomplete_document,
  load_incomplete,
  write_incomplete,
)
from pipeline_validator.cosim.run import (
  CosimInputError,
  classify_run,
  compare_bytes_exact,
  evaluate_verdict,
  evidence_tier,
  run_cosim,
  trusted_setup_for,
  validate_scenario,
)

REPO = Path(__file__).resolve().parents[2]
SCENARIOS = REPO / "hardware/coral_nexus/verification/scenarios"
POSITIVE_YAML = SCENARIOS / "one_tile_scalar_smoke.yaml"
NEGATIVE_YAML = SCENARIOS / "one_tile_scalar_bad_digest.yaml"
CS1_C2 = REPO / "hardware/coral_nexus/configs/cs1_c2.yaml"


def positive_document() -> dict:
  return yaml.safe_load(POSITIVE_YAML.read_text())


# ---------------------------------------------------------------------------
# scenario schema validation
# ---------------------------------------------------------------------------


def test_committed_positive_and_negative_scenarios_validate() -> None:
  positive = validate_scenario(positive_document())
  assert positive.expect_outcome == "pass"
  assert positive.expect_retire_records == 36
  assert positive.input_bytes == struct.pack("<8i", *range(1, 9))
  assert positive.output_bytes == struct.pack("<8i", *range(8, 16))
  assert positive.launch_slot == "A"
  assert not positive.negative
  negative = validate_scenario(yaml.safe_load(NEGATIVE_YAML.read_text()))
  assert negative.negative
  assert negative.expect_retire_records is None
  assert negative.inject_program_byte_offset == 0
  assert negative.expect_sequencer_faulted is True


def test_schema_version_and_unknown_keys_are_rejected() -> None:
  doc = positive_document()
  doc["schema"] = "cn_program_scenario/v1"
  with pytest.raises(CosimInputError, match="schema"):
    validate_scenario(doc)
  doc = positive_document()
  doc["unexpected"] = 1
  with pytest.raises(CosimInputError, match="unknown keys"):
    validate_scenario(doc)
  with pytest.raises(CosimInputError, match="top level"):
    validate_scenario([1, 2])


@pytest.mark.parametrize(
  "missing",
  ["kernel_mlir", "release_scenario", "package_root", "launch", "input", "output", "expect", "budget"],
)
def test_missing_required_keys_are_rejected(missing: str) -> None:
  doc = positive_document()
  del doc[missing]
  with pytest.raises(CosimInputError, match="missing required key"):
    validate_scenario(doc)


def test_golden_lane_digest_mismatch_is_rejected() -> None:
  doc = positive_document()
  doc["input"]["values_i32"] = [1, 2, 3, 4, 5, 6, 7, 9]  # digest still pins the original lanes
  with pytest.raises(CosimInputError, match="pinned digest"):
    validate_scenario(doc)


def test_input_output_binding_distinctness_and_lane_types() -> None:
  doc = positive_document()
  doc["output"]["binding"] = doc["input"]["binding"]
  with pytest.raises(CosimInputError, match="distinct"):
    validate_scenario(doc)
  doc = positive_document()
  doc["input"]["values_i32"] = []
  with pytest.raises(CosimInputError, match="non-empty"):
    validate_scenario(doc)
  doc = positive_document()
  doc["input"]["values_i32"][0] = 1 << 31
  with pytest.raises(CosimInputError, match="i32"):
    validate_scenario(doc)
  doc = positive_document()
  doc["input"]["values_i32"][0] = True
  with pytest.raises(CosimInputError, match="i32"):
    validate_scenario(doc)


def test_outcome_contract_shapes_are_enforced() -> None:
  # positive must pin the exact retire count
  doc = positive_document()
  del doc["expect"]["retire_records"]
  with pytest.raises(CosimInputError, match="retire_records"):
    validate_scenario(doc)
  # positive may not expect a faulted terminal
  doc = positive_document()
  doc["expect"]["terminal"]["sequencer_faulted"] = True
  with pytest.raises(CosimInputError, match="golden smoke never faults"):
    validate_scenario(doc)
  # negative may not pin an exact retire count: execution is never legally authorized
  doc = yaml.safe_load(NEGATIVE_YAML.read_text())
  doc["expect"]["retire_records"] = 0
  with pytest.raises(CosimInputError, match="never authorizes execution"):
    validate_scenario(doc)
  # negative must expect the faulted terminal when the drain completes
  doc = yaml.safe_load(NEGATIVE_YAML.read_text())
  doc["expect"]["terminal"]["sequencer_faulted"] = False
  with pytest.raises(CosimInputError, match="must fault"):
    validate_scenario(doc)
  # unknown outcome strings are rejected
  doc = positive_document()
  doc["expect"]["outcome"] = "incomplete"
  with pytest.raises(CosimInputError, match="outcome"):
    validate_scenario(doc)


def test_inject_shape_and_outcome_linkage() -> None:
  # corruption is only legal under the negative outcome
  doc = positive_document()
  doc["inject"] = {"corrupt_program_text_byte": {"offset": 0}}
  with pytest.raises(CosimInputError, match="fault_or_incomplete"):
    validate_scenario(doc)
  # unknown inject shapes are rejected
  doc = yaml.safe_load(NEGATIVE_YAML.read_text())
  doc["inject"] = {"corrupt_program_text_byte": {"offset": 0, "xor": 1}}
  with pytest.raises(CosimInputError, match="corrupt_program_text_byte"):
    validate_scenario(doc)
  doc = yaml.safe_load(NEGATIVE_YAML.read_text())
  doc["inject"]["corrupt_program_text_byte"]["offset"] = -1
  with pytest.raises(CosimInputError, match="offset"):
    validate_scenario(doc)


# ---------------------------------------------------------------------------
# byte-exact comparison and verdict helpers
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# suppress_retire_authorization injection (C040e required RETIRE-disconnect negative)
# ---------------------------------------------------------------------------

RETIRE_NEGATIVE_YAML = SCENARIOS / "one_tile_scalar_retire_disconnect.yaml"


def test_committed_retire_disconnect_scenario_validates() -> None:
  doc = yaml.safe_load(RETIRE_NEGATIVE_YAML.read_text())
  scen = validate_scenario(doc)
  assert scen.negative
  assert scen.suppress_retire_authorization
  assert scen.inject_program_byte_offset is None
  # no protocol violation exists in this mutation: the sequencer must stay healthy
  assert scen.expect_sequencer_faulted is False


def test_suppress_retire_injection_shape_is_enforced() -> None:
  # suppression under a positive outcome is rejected like any injection
  doc = positive_document()
  doc["inject"] = {"suppress_retire_authorization": True}
  with pytest.raises(CosimInputError, match="fault_or_incomplete"):
    validate_scenario(doc)
  # the value must be exactly true
  doc = yaml.safe_load(RETIRE_NEGATIVE_YAML.read_text())
  doc["inject"] = {"suppress_retire_authorization": 1}
  with pytest.raises(CosimInputError, match="exactly true"):
    validate_scenario(doc)
  # exactly one injection kind per scenario: both kinds together are rejected
  doc = yaml.safe_load(RETIRE_NEGATIVE_YAML.read_text())
  doc["inject"] = {"suppress_retire_authorization": True, "corrupt_program_text_byte": {"offset": 0}}
  with pytest.raises(CosimInputError, match="exactly one injection kind"):
    validate_scenario(doc)
  # unknown kinds are rejected
  doc = yaml.safe_load(RETIRE_NEGATIVE_YAML.read_text())
  doc["inject"] = {"drop_random_frames": True}
  with pytest.raises(CosimInputError, match="corrupt_program_text_byte"):
    validate_scenario(doc)
  # a faulted sequencer expectation contradicts the no-fault mutation semantics
  doc = yaml.safe_load(RETIRE_NEGATIVE_YAML.read_text())
  doc["expect"]["terminal"]["sequencer_faulted"] = True
  with pytest.raises(CosimInputError, match="retire-disconnect"):
    validate_scenario(doc)


def test_compare_bytes_exact_is_exact() -> None:
  expected = struct.pack("<8i", *range(8, 16))
  assert compare_bytes_exact(expected, expected) == ()
  one_off = bytearray(expected)
  one_off[5] ^= 0x01
  failures = compare_bytes_exact(expected, bytes(one_off))
  assert len(failures) == 1 and "byte 5" in failures[0]
  assert f"0x{one_off[5]:02x}" in failures[0]


def test_compare_bytes_exact_never_zero_fills_uninitialised() -> None:
  expected = struct.pack("<8i", *range(8, 16))
  failures = compare_bytes_exact(expected, None)
  assert failures and "uninitialised" in failures[0]
  short = compare_bytes_exact(expected, expected[:8])
  assert any("length mismatch" in failure for failure in short)


def test_compare_bytes_exact_caps_the_mismatch_listing() -> None:
  expected = bytes(64)
  actual = bytes([0xFF]) * 64
  failures = compare_bytes_exact(expected, actual)
  assert len(failures) == 17  # 16 shown plus the overflow summary
  assert failures[-1].startswith("... and 48 further")


def test_evaluate_verdict_precedence() -> None:
  assert evaluate_verdict(faulted=True, golden_failures=("x",), negative=False) == "FAULT"
  assert evaluate_verdict(faulted=False, golden_failures=("x",), negative=False) == "FAIL"
  assert evaluate_verdict(faulted=False, golden_failures=(), negative=False) == "PASS"
  # a negative expectation makes a clean PASS impossible by construction
  assert evaluate_verdict(faulted=False, golden_failures=(), negative=True) == "FAIL"
  assert evaluate_verdict(faulted=True, golden_failures=(), negative=True) == "FAULT"


def test_evidence_tier_mapping() -> None:
  assert evidence_tier(1, 0x1, "rtl") == "one_tile_rtl"
  assert evidence_tier(4, 0xF, "rtl") == "four_tile_rtl"
  assert evidence_tier(4, 0x1, "rtl") == "mixed_debug_only"
  assert evidence_tier(4, 0x5, "rtl") == "mixed_debug_only"


# ---------------------------------------------------------------------------
# INCOMPLETE classification precedence
# ---------------------------------------------------------------------------


def classify(**overrides) -> tuple[str | None, str]:
  base: dict[str, Any] = {
    "run_error_kind": None,
    "run_error": None,
    "fatal_latched": False,
    "done": True,
    "credit_closed": True,
    "seq_closed": True,
    "staged_clear": True,
    "unclosed": [],
    "budget_cycles": 100,
  }
  base.update(overrides)
  return classify_run(**base)


def test_classify_run_controlled_completion() -> None:
  assert classify() == (None, "")


def test_classify_run_timeout() -> None:
  verdict, cause = classify(done=False)
  assert verdict == "INCOMPLETE_TIMEOUT"
  assert "budget 100" in cause


def test_classify_run_fatal_precedence_over_timeout_and_closure() -> None:
  verdict, _ = classify(
    run_error_kind="fatal", run_error=RuntimeError("boom"), done=False, credit_closed=False
  )
  assert verdict == "INCOMPLETE_FATAL"
  verdict, _ = classify(fatal_latched=True, done=False, credit_closed=False)
  assert verdict == "INCOMPLETE_FATAL"


def test_classify_run_protocol_error_is_not_a_crash_report() -> None:
  verdict, cause = classify(run_error_kind="protocol", run_error=ValueError("ledger"))
  assert verdict == "INCOMPLETE_PROTOCOL"
  assert "ValueError" in cause


def test_classify_run_broken_closure_beats_residual_objects() -> None:
  verdict, cause = classify(credit_closed=False, unclosed=["live_backings=1"])
  assert verdict == "INCOMPLETE_UNCLOSED"
  assert "credit closure" in cause
  verdict, cause = classify(seq_closed=False)
  assert verdict == "INCOMPLETE_UNCLOSED"
  assert "message-sequence" in cause
  verdict, cause = classify(staged_clear=False)
  assert verdict == "INCOMPLETE_UNCLOSED"
  assert "staged transport" in cause
  verdict, cause = classify(unclosed=["live_backings=1"])
  assert verdict == "INCOMPLETE_UNCLOSED"
  assert "unclosed ledger" in cause


# ---------------------------------------------------------------------------
# incomplete.json document semantics
# ---------------------------------------------------------------------------


def sample_document() -> dict:
  return build_incomplete_document(
    verdict="INCOMPLETE_TIMEOUT",
    cause="cycle budget exhausted",
    cycle=5000,
    budget_cycles=100,
    timed_out=True,
    credit_closed=True,
    seq_closed=False,
    bp_status={"0": {"fatal_code": 0, "message_seq_gap_seen": 1, "tick_count": 5000}},
    unclosed=["live_backings=2"],
    residual_pending=[
      {
        "state": "admission_ticket",
        "tile_id": 0,
        "txn_id": 3,
        "ticket_state": "FINAL_COMMIT",
        "ctx_slot": 0,
      }
    ],
    retire_records_collected=12,
  )


def test_write_incomplete_refuses_beside_a_seal_or_an_earlier_diagnosis(tmp_path: Path) -> None:
  """One verdict per evidence directory: a stale PASS seal never sits beside a new diagnosis."""
  doc = sample_document()
  sealed = tmp_path / "sealed"
  sealed.mkdir()
  (sealed / "run_end.json").write_text('{"verdict": "PASS"}\n')
  with pytest.raises(IncompleteError, match="single-attempt"):
    write_incomplete(sealed, doc)
  assert [p.name for p in sealed.iterdir()] == ["run_end.json"]
  diagnosed = tmp_path / "diagnosed"
  assert write_incomplete(diagnosed, doc).name == "incomplete.json"
  with pytest.raises(IncompleteError, match="single-attempt"):
    write_incomplete(diagnosed, doc)


def test_incomplete_document_roundtrip_and_no_run_end_seal(tmp_path: Path) -> None:
  doc = sample_document()
  assert doc["schema"] == INCOMPLETE_SCHEMA
  assert doc["verdict_family"] == "INCOMPLETE"
  assert doc["run_end_seal"] == "absent"
  path = write_incomplete(tmp_path, doc)
  loaded = load_incomplete(path)
  assert loaded == json.loads(path.read_text())
  # the seal files must not exist: absence of run_end.json IS the incomplete signal
  assert not (tmp_path / "run_end.json").exists()
  assert not (tmp_path / "report.json").exists()
  assert not (tmp_path / "manifest.json").exists()


def test_incomplete_document_is_deterministic(tmp_path: Path) -> None:
  doc = sample_document()
  first = write_incomplete(tmp_path / "a", doc).read_bytes()
  second = write_incomplete(tmp_path / "b", sample_document()).read_bytes()
  assert first == second


def test_incomplete_document_rejects_bad_verdict_state_and_types() -> None:
  with pytest.raises(IncompleteError, match="verdict"):
    build_incomplete_document(
      verdict="PASS",
      cause="x",
      cycle=0,
      budget_cycles=1,
      timed_out=False,
      credit_closed=True,
      seq_closed=True,
      bp_status={},
      unclosed=[],
      residual_pending=[],
      retire_records_collected=0,
    )
  doc = sample_document()
  doc["schema"] = "wrong"
  with pytest.raises(IncompleteError, match="schema"):
    write_incomplete(Path("/tmp/unused-cosim-test"), doc)
  with pytest.raises(IncompleteError, match="state"):
    build_incomplete_document(
      verdict="INCOMPLETE_TIMEOUT",
      cause="x",
      cycle=0,
      budget_cycles=1,
      timed_out=True,
      credit_closed=True,
      seq_closed=True,
      bp_status={},
      unclosed=[],
      residual_pending=[{"state": "invented_state"}],
      retire_records_collected=0,
    )


# ---------------------------------------------------------------------------
# trusted setup derivation
# ---------------------------------------------------------------------------


def test_trusted_setup_uses_only_loader_verified_fields() -> None:
  text = bytes(range(144))
  package_hash = hashlib.sha256(b"package").hexdigest()
  loaded = SimpleNamespace(
    text=text,
    package_hash=package_hash,
    view={
      "binding_manifest": {
        "kernels": [
          {
            "kernel_version": 1,
            "linked_slot": {"program_id": 1, "text_base": 0},
          }
        ]
      },
      "image": {"entry": 0},
    },
  )
  setup = trusted_setup_for(loaded)
  assert setup.program_id == 1 and setup.version == 1
  assert setup.package_hash == bytes.fromhex(package_hash)
  assert setup.text_sha256 == hashlib.sha256(text).digest()
  assert setup.slot_address == setup.text_base == 0
  assert setup.entry_pc == 0
  assert setup.program_epoch == 0
  # B-slot placement: text_base 4096 keeps the entry inside the text
  loaded.view["binding_manifest"]["kernels"][0]["linked_slot"]["text_base"] = 4096
  loaded.view["image"]["entry"] = 4096
  setup = trusted_setup_for(loaded)
  assert setup.slot_address == 4096 and setup.entry_pc == 4096


# ---------------------------------------------------------------------------
# run_cosim validation refusals (real entry, no RTL library involved)
# ---------------------------------------------------------------------------


def test_run_cosim_refuses_non_rtl_backend(tmp_path: Path) -> None:
  rc = run_cosim(POSITIVE_YAML, backend="stub", rtl_tile_mask=0x1, config=CS1_C2, out=tmp_path)
  assert rc == 3
  assert list(tmp_path.iterdir()) == []


def test_run_cosim_refuses_a_reused_evidence_directory(
  tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
  """A rerun into a used directory could leave the previous PASS seal beside a new INCOMPLETE
  diagnosis, or keep a stale PASS seal when the rerun fails before writing: refuse up front,
  by name, before any other input refusal."""
  out = tmp_path / "out"
  out.mkdir()
  (out / "run_end.json").write_text('{"verdict": "PASS"}\n')
  rc = run_cosim(POSITIVE_YAML, backend="rtl", rtl_tile_mask=0x1, config=CS1_C2, out=out)
  assert rc == 3
  assert "single-attempt" in capsys.readouterr().err
  assert [p.name for p in out.iterdir()] == ["run_end.json"]


def test_run_cosim_refuses_mask_outside_target(tmp_path: Path) -> None:
  rc = run_cosim(POSITIVE_YAML, backend="rtl", rtl_tile_mask=0x2, config=CS1_C2, out=tmp_path)
  assert rc == 3  # cs1_c2 has tile_count 1: bit 1 names no tile of this target


def test_run_cosim_refuses_missing_library_without_writing_anything(tmp_path: Path) -> None:
  missing = tmp_path / "no_such_library.so"
  rc = run_cosim(
    POSITIVE_YAML, backend="rtl", rtl_tile_mask=0x1, config=CS1_C2, out=tmp_path / "out", library=missing
  )
  assert rc == 3
  assert not (tmp_path / "out").exists() or list((tmp_path / "out").iterdir()) == []


def test_run_cosim_refuses_non_cs1_config(tmp_path: Path) -> None:
  p0 = REPO / "hardware/coral_nexus/configs/p0_coral.yaml"
  rc = run_cosim(POSITIVE_YAML, backend="rtl", rtl_tile_mask=0x1, config=p0, out=tmp_path)
  assert rc == 3


def test_run_cosim_refuses_malformed_scenario(tmp_path: Path) -> None:
  doc = positive_document()
  doc["schema"] = "cn_program_scenario/v1"
  bad = tmp_path / "bad.yaml"
  bad.write_text(yaml.safe_dump(doc))
  rc = run_cosim(bad, backend="rtl", rtl_tile_mask=0x1, config=CS1_C2, out=tmp_path / "out")
  assert rc == 3
  rc = run_cosim(tmp_path / "missing.yaml", backend="rtl", rtl_tile_mask=0x1, config=CS1_C2, out=tmp_path)
  assert rc == 3


# ---------------------------------------------------------------------------
# CLI wiring
# ---------------------------------------------------------------------------


def test_cli_cosim_requires_mask_config_out() -> None:
  with pytest.raises(SystemExit) as exc:
    cli.main(["--cosim-scenario", "x.yaml"])
  assert exc.value.code == 2
  with pytest.raises(SystemExit) as exc:
    cli.main(["--cosim-scenario", "x.yaml", "--rtl-tile-mask", "0x1"])
  assert exc.value.code == 2


def test_cli_cosim_conflicts_with_paged_attention_scenario() -> None:
  with pytest.raises(SystemExit) as exc:
    cli.main(
      [
        "--cosim-scenario",
        "x.yaml",
        "--scenario",
        "y.yaml",
        "--rtl-tile-mask",
        "0x1",
        "--cosim-config",
        "c.yaml",
        "--cosim-out",
        "o",
      ]
    )
  assert exc.value.code == 2


def test_cli_cosim_rejects_bad_mask_literal() -> None:
  with pytest.raises(SystemExit) as exc:
    cli.main(
      [
        "--cosim-scenario",
        "x.yaml",
        "--rtl-tile-mask",
        "banana",
        "--cosim-config",
        "c.yaml",
        "--cosim-out",
        "o",
      ]
    )
  assert exc.value.code == 2


def test_cli_cosim_dispatches_with_exact_arguments(monkeypatch, tmp_path: Path) -> None:
  calls = []

  def fake_run_cosim(scenario, backend, rtl_tile_mask, config, out, library=None):
    calls.append(
      {
        "scenario": scenario,
        "backend": backend,
        "rtl_tile_mask": rtl_tile_mask,
        "config": config,
        "out": out,
        "library": library,
      }
    )
    return 0

  monkeypatch.setattr(cosim_run, "run_cosim", fake_run_cosim)
  rc = cli.main(
    [
      "--cosim-scenario",
      "scen.yaml",
      "--cosim-backend",
      "rtl",
      "--rtl-tile-mask",
      "0x1",
      "--cosim-config",
      "cfg.yaml",
      "--cosim-out",
      "outdir",
    ]
  )
  assert rc == 0
  (call,) = calls
  assert call["scenario"] == Path("scen.yaml")
  assert call["backend"] == "rtl"
  assert call["rtl_tile_mask"] == 1
  assert call["config"] == Path("cfg.yaml")
  assert call["out"] == Path("outdir")
  assert call["library"] is None


def test_cli_cosim_hex_and_decimal_masks(monkeypatch) -> None:
  masks = []

  def fake_run_cosim(scenario, backend, rtl_tile_mask, config, out, library=None):
    masks.append(rtl_tile_mask)
    return 2

  monkeypatch.setattr(cosim_run, "run_cosim", fake_run_cosim)
  base = ["--cosim-scenario", "s", "--cosim-config", "c", "--cosim-out", "o"]
  assert cli.main([*base, "--rtl-tile-mask", "0x1"]) == 2  # INCOMPLETE propagates verbatim
  assert cli.main([*base, "--rtl-tile-mask", "1"]) == 2
  assert masks == [1, 1]


def test_cli_cosim_flags_rejected_without_scenario() -> None:
  with pytest.raises(SystemExit) as exc:
    cli.main(["--rtl-tile-mask", "0x1", "--list"])
  assert exc.value.code == 2


def test_cli_list_still_works_without_cosim(capsys) -> None:
  assert cli.main(["--list"]) == 0
  assert "pow" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# module sanity: the harness never links the unit stub path by accident
# ---------------------------------------------------------------------------


def test_harness_default_library_is_not_the_unit_stub() -> None:
  assert "stub" not in cosim_run.DEFAULT_LIBRARY.name
  assert cosim_run.DEFAULT_LIBRARY.name == "libcn_cosim.so"
