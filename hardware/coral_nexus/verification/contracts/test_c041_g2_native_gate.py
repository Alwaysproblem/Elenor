"""G2 must distinguish missing upstream proof from a contradictory or altered receipt."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from hardware.coral_nexus.verification import g2_native_gate as gate
from hardware.coral_nexus.verification.contracts.test_w7_c041_checkers import scalar_run


def test_uncontrolled_or_inconsistent_run_cannot_be_promoted(tmp_path: Path) -> None:
  manifest = tmp_path / "manifest.json"
  report = tmp_path / "report.json"
  end = tmp_path / "run_end.json"
  manifest.write_text("{}")
  report.write_text('{"verdict":"PASS"}')
  seal = {
    "schema": "cn_cosim_run_end/v1",
    "controlled_completion": False,
    "verdict": "PASS",
    "manifest_sha256": gate.digest(manifest),
    "report_sha256": gate.digest(report),
  }
  end.write_text(json.dumps(seal))
  with pytest.raises(gate.Rejected, match="uncontrolled completion"):
    gate.sealed(manifest)
  report.write_text('{"verdict":"BLOCKED"}')
  end.write_text(json.dumps({**seal, "controlled_completion": True, "report_sha256": gate.digest(report)}))
  with pytest.raises(gate.Rejected, match="conflicting verdicts"):
    gate.sealed(manifest)


def test_missing_and_retampered_inputs_have_distinct_verdicts(tmp_path: Path) -> None:
  index = tmp_path / "inputs.json"
  artifact = tmp_path / "receipt.json"
  artifact.write_text("{}")
  index.write_text(
    json.dumps(
      {
        "schema": "cn_g2_inputs/v1",
        "inputs": [{"kind": "c038_release", "path": artifact.name, "sha256": gate.digest(artifact)}],
      }
    )
  )
  artifact.unlink()
  result = gate.evaluate(index)
  assert result["verdict"] == "BLOCKED" and not result["errors"]
  artifact.write_text('{"verdict":"PASS"}')
  result = gate.evaluate(index)
  assert result["verdict"] == "FAIL" and "wrong digest" in result["errors"][0]


def _ref(path: Path) -> dict[str, str]:
  return {"path": str(path), "sha256": gate.digest(path)}


def _terminal_sidecars(path: Path, data: int) -> dict[str, str]:
  (path / "rtl").mkdir()
  events = [
    {"schema": "cn_probe_arch/v1", "tile": 0},
    {
      "event": "launch",
      "edge": 1,
      "ctx": 0,
      "ctx_generation": 0,
      "owner": {"tile_id": 0, "ctx_slot": 0, "ctx_generation": 0},
      "window_valid": 1,
      "window_base": [0] * 16,
      "window_bytes": [1] * 16,
      "stripe": 1,
      "reserved": 16,
      "arena_generation": 1,
      "place_valid": 1,
      "first_owner_op_seq": 0,
      "pc": 0,
      "a0_valid": 1,
      "a0": 65536,
      "window_cpu_base": 65536,
    },
    {"event": "drain", "edge": 13, "ctx": 0, "ctx_generation": 0},
    {"event": "rf", "edge": 13, "ctx": 0, "regs": [0] * 5 + [data] + [0] * 26},
    {"event": "fpr", "edge": 13, "ctx": 0, "regs": [0] * 32},
    {"event": "csr", "edge": 13, "ctx": 0, "fflags": 0, "frm": 0, "fcsr": 0},
  ]
  events.append({"event": "end", "records": len(events) + 1, "complete": True})
  (path / "rtl/arch_raw.jsonl").write_text("".join(json.dumps(e) + "\n" for e in events))
  (path / "ctx0-g0.actual.bin").write_bytes(data.to_bytes(4, "little"))
  return {name: gate.digest(path / name) for name in ("rtl/arch_raw.jsonl", "ctx0-g0.actual.bin")}


def _case_attempt(path: Path, data: int, scenario: Path, *, library_sha: str = "a" * 64) -> Path:
  """Same case, two different executions. Each trace is independently usable by the W7 checker."""
  path.mkdir(parents=True)
  pins = _terminal_sidecars(path, data)
  trace = scalar_run(path / "trace", backend="rtl")
  evidence_path = trace / "evidence.json"
  evidence = json.loads(evidence_path.read_bytes())
  evidence["ports"]["0"]["library_path"] = str(path / "libcn_cosim.so")
  evidence_path.write_text(json.dumps(evidence))
  retirements = path / "retirements.jsonl"
  retirements.write_text(
    json.dumps(
      {"tile": 0, "lane": 0, "edge_ordinal": 12, "words": [0, 0, 0, 0, 8, 336515, 5, data, *([0] * 8)]}
    )
    + "\n"
  )
  manifest, report, end = (path / f"{name}.json" for name in ("manifest", "report", "run_end"))
  target = json.loads(scenario.read_bytes())["target"]
  manifest.write_text(
    json.dumps(
      {
        "scenario": {"case": path.name, "sha256": gate.digest(scenario)},
        "config": {"target": target},
        "machine": {"backend": "rtl", "context_count": int(target[-1]), "num_tiles": 1, "rtl_tile_mask": 1},
        "library": {"sha256": library_sha},
        "owners": [
          {
            "tile": 0,
            "ctx_slot": 0,
            "ctx_generation": 0,
            "observed_l2": {},
            "output": {"base_iova": 0x200000, "length": 4},
          }
        ],
        "kernel_mlir": {},
        "packages": {},
        "seed": 11,
      }
    )
  )
  report.write_text(
    json.dumps(
      {
        "scope": "native_execution_capture",
        "verdict": "PASS",
        "credit_ok": True,
        "message_seq_complete": True,
        "unclosed": [],
        "golden": {"bytes_equal": True},
        "bp_status": {"0": {"fatal_code": 0}},
        "max_simultaneous_accepted": 1,
        "trace_evidence_sha256": gate.digest(evidence_path),
        "retire_records": {"count": 1, "sha256": gate.digest(retirements)},
        "terminal_state_sha256": pins,
      }
    )
  )
  end.write_text(
    json.dumps(
      {
        "schema": "cn_cosim_run_end/v1",
        "verdict": "PASS",
        "controlled_completion": True,
        "manifest_sha256": gate.digest(manifest),
        "report_sha256": gate.digest(report),
      }
    )
  )
  spec = path / "oracle-launch.json"
  spec.write_text(json.dumps({"run": {"dir": str(path)}}))
  (path / "oracle.json").write_text(
    json.dumps(
      {
        "schema": "cn_native_oracle_report/v1",
        "exit_code": 0,
        "verdict": "PASS",
        "blocked": [],
        "diffs": [],
        "launch_spec": {"sha256": gate.digest(spec)},
        "run": {
          "run_end": {"sha256": gate.digest(end)},
          "retirements": {"sha256": gate.digest(retirements)},
        },
      }
    )
  )
  return path


def _publish_plan(case: Path, scenario: Path) -> Path:
  root = case.parent
  files = {
    "capture": "run_end.json",
    "checker": "graded-checker.json",
    "launch_spec": "oracle-launch.json",
    "oracle": "oracle.json",
  }
  row = {
    "name": case.name,
    "variant": "P1",
    "verdict": "PASS",
    "artifact_refs": {name: _ref(case / file) for name, file in files.items()},
  }
  manifest, report = root / "manifest.json", root / "report.json"
  target = json.loads(scenario.read_bytes())["target"]
  manifest.write_text(
    json.dumps(
      {
        "schema": "cn_native_run_manifest/v1",
        "target": target,
        "cases": [row],
        "scenario_sha256": gate.digest(scenario),
        "config_sha256": gate.digest(gate.H / f"configs/{target}.yaml"),
      }
    )
  )
  report.write_text(
    json.dumps(
      {
        "schema": "cn_native_run_report/v1",
        "target": target,
        "cases": [row],
        "verdict": "PASS",
        "failed": [],
        "blocked": [],
      }
    )
  )
  (root / "run_end.json").write_text(
    json.dumps(
      {
        "schema": "cn_native_run_end/v1",
        "verdict": "PASS",
        "manifest_sha256": gate.digest(manifest),
        "report_sha256": gate.digest(report),
      }
    )
  )
  return manifest


@pytest.mark.parametrize(
  "swap",
  [
    "oracle_and_spec",
    "retirements_attestation",
    "trace_archive",
    "rtl/arch_raw.jsonl",
    "ctx0-g0.actual.bin",
  ],
)
def test_foreign_evidence_fails_even_with_a_valid_local_seal(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch, swap: str
) -> None:
  from checkers.runner import check_archive

  scenario = tmp_path / "scenarios/nativescalar_c1.yaml"
  scenario.parent.mkdir()
  scenario.write_text(
    json.dumps(
      {
        "target": "cs1_c1",
        "cases": [{"name": "load", "owners": [{"ctx_slot": 0}], "witness": {"t_ids": ["T-01"]}}],
      }
    )
  )
  monkeypatch.setattr(gate, "W2", tmp_path)
  a = _case_attempt(tmp_path / "a/load", 7, scenario)
  b = _case_attempt(tmp_path / "b/load", 7 if swap == "oracle_and_spec" else 9, scenario)
  for case in (a, b):
    check_archive(case / "trace", out=case / "graded-checker.json")
    assert gate.native(_publish_plan(case, scenario), 1)["variants"] == ["P1"]
  if swap == "trace_archive":
    (a / "trace").rename(a / "original-trace")
    shutil.copytree(b / "trace", a / "trace")
    shutil.copyfile(b / "graded-checker.json", a / "graded-checker.json")
    assert check_archive(a / "trace")[
      "g2_pass"
    ]  # internally consistent, including the copied checker verdict
    error = "trace evidence"
  elif swap in {"rtl/arch_raw.jsonl", "ctx0-g0.actual.bin"}:
    import yaml

    from hardware.coral_nexus.verification.unit.w2.c041_grade import measured_dump
    from pipeline_validator.cosim.native_scalar_plan import parse_native_plan
    from pipeline_validator.cosim.run import load_cs1_target

    # Both register streams parse, and both owner output files have the expected length.
    real_plan = gate.H / "verification/unit/w2/scenarios/nativescalar_c1.yaml"
    case_spec = parse_native_plan(
      yaml.safe_load(real_plan.read_bytes()), load_cs1_target(gate.H / "configs/cs1_c1.yaml")
    ).cases[0]
    for selected in (a, b):
      manifest, report = gate.native_capture(selected / "run_end.json")
      dump = measured_dump(case_spec, selected, manifest, report)
      assert dump["owners"][0]["gpr"]["x5"] == (7 if selected == a else 9)
    shutil.copyfile(b / swap, a / swap)  # nothing else is exchanged, including the seal and existing oracle
    error = "terminal sidecar digest mismatch"
    manifest, report = gate.sealed(a / "manifest.json")
    with pytest.raises(ValueError, match=error):
      measured_dump(case_spec, a, manifest, report)
  else:
    other = json.loads((b / "oracle.json").read_bytes())
    shutil.copyfile(b / "oracle-launch.json", a / "oracle-launch.json")
    assert gate.digest(a / "oracle-launch.json") == other["launch_spec"]["sha256"]
    if swap == "retirements_attestation":
      other["run"]["run_end"]["sha256"] = gate.digest(a / "run_end.json")
    (a / "oracle.json").write_text(json.dumps(other))
    error = "run_end" if swap == "oracle_and_spec" else "retirements"
  # Even recomputing the aggregate's refs and seal must not detach the verdict from A's bytes.
  with pytest.raises(ValueError, match=error):
    gate.native(_publish_plan(a, scenario), 1)


def test_mutation_cannot_borrow_another_runs_negative_oracle(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  from checkers.runner import check_archive, mutate_archive

  scenario = tmp_path / "scenarios/nativescalar_c2.yaml"
  scenario.parent.mkdir()
  patch = gate.H / "patches/w2/mutants/0202-pc-key-store.patch"
  scenario.write_text(
    json.dumps(
      {"target": "cs1_c2", "cases": [{"name": "load", "witness": {"detects_mutants": [patch.name]}}]}
    )
  )
  monkeypatch.setattr(gate, "W2", tmp_path)
  base = _case_attempt(tmp_path / "positive/load", 7, scenario)
  check_archive(base / "trace", out=base / "graded-checker.json")
  baseline = _publish_plan(base, scenario)
  mutate_archive(base / "trace", tmp_path / "defects")
  lib = tmp_path / "mutant.so"
  lib.write_bytes(b"negative fixture model")
  neg = _case_attempt(tmp_path / "negative/load", 9, scenario, library_sha=gate.digest(lib))
  other = _case_attempt(tmp_path / "foreign/load", 8, scenario, library_sha=gate.digest(lib))
  build = tmp_path / "build_meta.json"
  build.write_text(
    json.dumps(
      {
        "target": "cs1_c2",
        "library_sha256": gate.digest(lib),
        "mutation": {"name": patch.stem, "sha256": gate.digest(patch)},
      }
    )
  )
  proof = tmp_path / "proof.json"

  def publish(oracle_case: Path) -> None:
    oracle = json.loads((oracle_case / "oracle.json").read_bytes())
    oracle.update(verdict="FAIL", exit_code=1, diffs=[{"kind": "RECORD_FIELD_MISMATCH"}])
    (neg / "graded-negative.json").write_text(json.dumps(oracle))
    shutil.copyfile(oracle_case / "oracle-launch.json", neg / "selected-spec.json")
    proof.write_text(
      json.dumps(
        {
          "schema": "cn_g2_mutation_proof/v1",
          "baseline_manifest_sha256": gate.digest(baseline),
          "trace_receipt": _ref(tmp_path / "defects/mutation_receipt.json"),
          "mutants": [
            {
              "name": "same_pc_store",
              "case": "load",
              "run_end": _ref(neg / "run_end.json"),
              "build_meta": _ref(build),
              "patch": _ref(patch),
              "library": _ref(lib),
              "oracle": _ref(neg / "graded-negative.json"),
              "launch_spec": _ref(neg / "selected-spec.json"),
            }
          ],
        }
      )
    )

  publish(neg)
  assert gate.mutations(proof, baseline)["same_pc_store"] == "KILLED"
  publish(other)
  with pytest.raises(ValueError, match="oracle run_end"):
    gate.mutations(proof, baseline)
