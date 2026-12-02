"""G2 must distinguish missing upstream proof from a contradictory or altered receipt."""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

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
  return _terminal_state(path, {0: data})


def _terminal_state(path: Path, outputs: dict[int, int]) -> dict[str, str]:
  """One drained Context per entry: register stream plus its own output bytes."""
  (path / "rtl").mkdir()
  events = [{"schema": "cn_probe_arch/v1", "tile": 0}]
  for ctx, data in outputs.items():
    events += [
      {
        "event": "launch",
        "edge": 1,
        "ctx": ctx,
        "ctx_generation": 0,
        "owner": {"tile_id": 0, "ctx_slot": ctx, "ctx_generation": 0},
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
      {"event": "drain", "edge": 13, "ctx": ctx, "ctx_generation": 0},
      {"event": "rf", "edge": 13, "ctx": ctx, "regs": [0] * 5 + [data] + [0] * 26},
      {"event": "fpr", "edge": 13, "ctx": ctx, "regs": [0] * 32},
      {"event": "csr", "edge": 13, "ctx": ctx, "fflags": 0, "frm": 0, "fcsr": 0},
    ]
  events.append({"event": "end", "records": len(events) + 1, "complete": True})
  (path / "rtl/arch_raw.jsonl").write_text("".join(json.dumps(e) + "\n" for e in events))
  pins = {"rtl/arch_raw.jsonl": gate.digest(path / "rtl/arch_raw.jsonl")}
  for ctx, data in outputs.items():
    name = f"ctx{ctx}-g0.actual.bin"
    (path / name).write_bytes(data.to_bytes(4, "little"))
    pins[name] = gate.digest(path / name)
  return pins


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


def _publish_plan(case: Path, scenario: Path, *, variant: str = "P1") -> Path:
  root = case.parent
  files = {
    "capture": "run_end.json",
    "checker": "graded-checker.json",
    "launch_spec": "oracle-launch.json",
    "oracle": "oracle.json",
  }
  row = {
    "name": case.name,
    "variant": variant,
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


def _suffix_evidence() -> tuple[list[dict], dict, list[tuple[int, int, int]], list[tuple[int, int, int]]]:
  """The measured companion shape: one held suffix instruction changed at record 3."""
  canonical = [(k, 4 * k, (0x7D005073, 0x7D105073, 0x00052283, 0x00728293)[k]) for k in range(4)]
  observed = [*canonical]
  observed[3] = (3, 0xC, 0x00628293)
  held = [
    {
      "code": "held_payload_changed",
      "ctx_slot": 0,
      "edge": 1115,
      "deformed": [
        {
          "suffix_lane": 3,
          "expected": {"pc": 12, "instruction": 0x00728293},
          "observed": {"pc": 12, "instruction": 0x00628293},
        }
      ],
    }
  ]
  oracle = {
    "diffs": [
      {
        "owner": "ctx0_gen0",
        "record": 3,
        "op_seq": 3,
        "kind": "RECORD_FIELD_MISMATCH",
        "field": "instruction",
        "pc": "0x0000000c",
        "expected": "0x00728293",
        "observed": "0x00628293",
        "grade": "FAIL",
      },
      {
        "owner": "ctx0_gen0",
        "record": 3,
        "op_seq": 3,
        "kind": "RECORD_FIELD_MISMATCH",
        "field": "scalar_data_low32",
        "expected": "0x8",
        "observed": "0x7",
        "grade": "FAIL",
      },
      {"owner": "ctx0_gen0", "record": None, "op_seq": None, "kind": "MEMORY_MISMATCH", "grade": "FAIL"},
    ]
  }
  return held, oracle, canonical, observed


def test_held_suffix_joins_the_deformed_instruction_to_spike() -> None:
  held, oracle, canonical, observed = _suffix_evidence()
  joined = gate.held_suffix_deformation(held, oracle, canonical, observed, "ctx0_gen0")
  assert joined == {3: (1115, 0xC, 0x00728293, 0xC, 0x00628293)}


@pytest.mark.parametrize(
  "defect",
  [
    "oracle_absent",
    "oracle_wrong_word",
    "oracle_wrong_record",
    "peer_diff",
    "prefix_record_altered",
    "retirement_unchanged",
    "change_before_prefix",
    "foreign_finding",
  ],
)
def test_suffix_evidence_must_join_both_causal_ends(defect: str) -> None:
  held, oracle, canonical, observed = _suffix_evidence()
  defect_changes = {
    "oracle_absent": lambda: oracle["diffs"].pop(0),
    "oracle_wrong_word": lambda: oracle["diffs"][0].update(observed="0x00628290"),
    "oracle_wrong_record": lambda: oracle["diffs"][0].update(record=4, op_seq=4),
    "peer_diff": lambda: oracle["diffs"].append(
      {"owner": "ctx1_gen0", "kind": "RECORD_FIELD_MISMATCH", "grade": "FAIL"}
    ),
    "prefix_record_altered": lambda: observed.__setitem__(0, (0, 0, 0x00728293)),
    "retirement_unchanged": lambda: observed.__setitem__(3, canonical[3]),
    "change_before_prefix": lambda: held[0].update(edge=1000),
    "foreign_finding": lambda: held.append({"code": "non_prefix_accept", "ctx_slot": 0, "edge": 1116}),
  }
  if defect in ("change_before_prefix", "foreign_finding"):
    # _held_suffix_changes classifies these before the join.
    defect_changes[defect]()
    with pytest.raises((ValueError, gate.Missing)):
      gate._held_suffix_changes({"violations": held, "violation_count": len(held)}, 0, 1114, 1247)
    return
  defect_changes[defect]()
  with pytest.raises(ValueError):
    gate.held_suffix_deformation(held, oracle, canonical, observed, "ctx0_gen0")


def test_hidden_or_missing_t11_evidence_never_receives_credit(tmp_path: Path) -> None:
  held, *_ = _suffix_evidence()
  with pytest.raises(gate.Rejected, match="truncated"):
    gate._held_suffix_changes({"violations": held, "violation_count": 65}, 0, 1114, 1247)
  with pytest.raises(gate.Missing, match="prefix_unit"):
    gate._prefix_unit_proof("partial_accept", tmp_path / "proof.json", {})
  original = gate.H / "patches/w2/mutants/0302-nonprefix-dispatch.patch"
  case = {"witness": {"detects_mutants": [original.name, "0302b-held-suffix-deformation.patch"]}}
  with pytest.raises(gate.Rejected, match="declared counterexample"):
    gate._counterexample("partial_accept", case, {"mutation": {"name": original.stem}}, original)


def test_aggregate_end_is_not_proof_of_controlled_native_completion(tmp_path: Path) -> None:
  scenario = tmp_path / "scenario.yaml"
  scenario.write_text(json.dumps({"target": "cs1_c2"}))
  attempt = _case_attempt(tmp_path / "load", 7, scenario)
  seal = attempt / "run_end.json"
  assert gate.native_capture(seal)[1]["verdict"] == "PASS"
  end = json.loads(seal.read_bytes())
  end["schema"] = "cn_native_run_end/v1"
  del end["controlled_completion"]
  seal.write_text(json.dumps(end))
  with pytest.raises(gate.Rejected):
    gate.native_capture(seal)


def test_blocked_plan_seal_cannot_be_promoted_by_its_passing_rows(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  from checkers.runner import check_archive

  scenario = tmp_path / "scenarios/nativescalar_c1.yaml"
  scenario.parent.mkdir()
  case = {"name": "load", "owners": [{"ctx_slot": 0}], "witness": {"t_ids": ["T-01"]}}
  scenario.write_text(json.dumps({"target": "cs1_c1", "cases": [case]}))
  monkeypatch.setattr(gate, "W2", tmp_path)
  attempt = _case_attempt(tmp_path / "run/load", 7, scenario)
  check_archive(attempt / "trace", out=attempt / "graded-checker.json")
  manifest = _publish_plan(attempt, scenario)
  assert gate.native(manifest, 1)["cases"] == 1

  # Both outer hashes are valid; it is the verdict that disagrees with the case set.
  report, end = (manifest.with_name(name) for name in ("report.json", "run_end.json"))
  report.write_text(json.dumps({**json.loads(report.read_bytes()), "verdict": "BLOCKED"}))
  end.write_text(
    json.dumps({**json.loads(end.read_bytes()), "verdict": "BLOCKED", "report_sha256": gate.digest(report)})
  )
  with pytest.raises(gate.Rejected):
    gate.native(manifest, 1)


def test_t11_cannot_pass_on_retirements_and_w7_without_an_issue_window(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  from checkers.runner import check_archive

  scenario = tmp_path / "scenarios/nativescalar_c1.yaml"
  scenario.parent.mkdir()
  case_name = "partial_accept_unit_ready_jitter"
  case = {
    "name": case_name,
    "owners": [{"ctx_slot": 0, "slot": "A"}],
    "seed": 41015,
    "inject": {"issue_ready_jitter_cycles": 128},
    "witness": {"t_ids": ["T-11"]},
  }
  scenario.write_text(json.dumps({"target": "cs1_c1", "cases": [case]}))
  monkeypatch.setattr(gate, "W2", tmp_path)
  attempt = _case_attempt(tmp_path / "run" / case_name, 7, scenario)
  assert check_archive(attempt / "trace", out=attempt / "graded-checker.json")["g2_pass"]
  assert json.loads((attempt / "oracle.json").read_bytes())["verdict"] == "PASS"
  with pytest.raises(ValueError, match=r"(?i)T-?11|partial.accept|issue.*probe"):
    gate.native(_publish_plan(attempt, scenario), 1)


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


TIMING_KERNEL = "hardware/coral_nexus/verification/unit/w2/nativescalar/nativescalar_c2_dual.mlir"
TIMING_RELEASE = "hardware/coral_nexus/verification/scenarios/t58_cold_warm.yaml"


def _store_streams(
  early: bool, lag: int = 1, base: int = 700, payload: int = 0, skip: int = 1, dispatch: int | None = None
) -> tuple[list[dict], list[dict]]:
  """Probe rows and retirement rows of two Contexts executing the same eight stores 20 edges apart.

  ``early`` models the owner-blind ROB: store ``k`` retires ``lag`` edges after the delivery of
  store ``max(k - skip, 0)`` of its own partition instead of one edge after its own completion; ``lag=0``
  shifts the whole stream one edge early. ``dispatch`` records each store's accepted dispatch lane
  that many edges before its LSU acceptance.
  """
  sources = {(c, k): base + 20 * k + 5 * c for c in (0, 1) for k in range(8)}
  delivered = {key: edge + 32 for key, edge in sources.items()}
  rows: list[dict] = [{"schema": "cn_probe_issue/v1", "tile": 0, "lanes": 4}]
  for (c, k), edge in sources.items():
    for event, at in (("store_completion_source", edge), ("store_completion_delivered", delivered[c, k])):
      rows.append(
        {"edge": at, "event": event, "ctx_slot": c, "ctx_generation": 0, "op_seq": 4 + 3 * k, "subop_id": 0}
      )
    if dispatch is not None:
      rows.append(
        {
          "edge": edge - dispatch,
          "event": "issue_edge",
          "issue_ctx": c,
          "lanes": [
            {
              "lane": 0,
              "valid": 1,
              "ready": 1,
              "pc": 0x1010 + 12 * k,
              "inst": 0x40552023,
              "op_seq": 4 + 3 * k,
            },
            *([{"lane": 1, "valid": 0, "ready": 0, "pc": 0, "inst": 0, "op_seq": 0}] * 3),
          ],
        }
      )
  rows = [rows[0], *sorted(rows[1:], key=lambda row: row["edge"])]
  rows.append({"event": "end", "records": len(rows) + 1, "complete": True})
  retirements: list[dict[str, Any]] = []
  for c in (0, 1):
    for k in range(8):
      edge = delivered[c, max(k - skip, 0)] + lag if early and k else delivered[c, k] + 1
      if early and lag == 0 and k == 0:
        # The whole stream is reported one edge early: store 0 sits on its own delivery edge.
        edge = delivered[c, k]
      words = [c, 0, 4 + 3 * k, 0, 0x1010 + 12 * k, 0x40552023, 127, payload + k, *([0] * 8)]
      retirements.append({"tile": 0, "lane": 0, "edge_ordinal": edge, "words": words})
  retirements.sort(key=lambda r: (r["edge_ordinal"], r["words"][0]))
  return rows, retirements


def _seal(path: Path, report: dict) -> None:
  """Re-seal run_end and the oracle attestation after a capture's report or manifest changed."""
  end = json.loads((path / "run_end.json").read_bytes())
  end.update(
    verdict=report["verdict"],
    manifest_sha256=gate.digest(path / "manifest.json"),
    report_sha256=gate.digest(path / "report.json"),
  )
  (path / "run_end.json").write_text(json.dumps(end))
  oracle = json.loads((path / "oracle.json").read_bytes())
  oracle["run"] = {
    "run_end": {"sha256": gate.digest(path / "run_end.json")},
    "retirements": {"sha256": gate.digest(path / "retirements.jsonl")},
  }
  (path / "oracle.json").write_text(json.dumps(oracle))


def _store_attempt(
  path: Path,
  scenario: Path,
  *,
  early: bool = False,
  lag: int = 1,
  base: int = 700,
  payload: int = 0,
  output: int = 9,
  library_sha: str = "a" * 64,
  witness: bool = True,
  stale: str | None = None,
  tamper=None,
  skip: int = 1,
  dispatch: int | None = None,
) -> Path:
  """One sealed two-Context capture of the committed store completion delay case."""
  from pipeline_validator.cosim.abi import NativeRetirement
  from pipeline_validator.cosim.native_store_completion import check_store_completions

  path.mkdir(parents=True)
  pins = _terminal_state(path, {0: 7, 1: output})
  rows, retirements = _store_streams(early, lag, base, payload, skip, dispatch)
  (path / "rtl/issue_raw.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
  retire = path / "retirements.jsonl"
  retire.write_text("".join(json.dumps(r) + "\n" for r in retirements))
  lanes = [(0, NativeRetirement(r["lane"], r["edge_ordinal"], tuple(r["words"]))) for r in retirements]
  trace = scalar_run(path / "trace", backend="rtl")
  evidence_path = trace / "evidence.json"
  evidence = json.loads(evidence_path.read_bytes())
  evidence["ports"]["0"]["library_path"] = str(path / "libcn_cosim.so")
  evidence_path.write_text(json.dumps(evidence))
  manifest: dict[str, Any] = {
    "scenario": {"name": "nativescalar_c2", "case": "load", "sha256": gate.digest(scenario)},
    "config": {"target": "cs1_c2", "sha256": gate.digest(gate.H / "configs/cs1_c2.yaml")},
    "kernel_mlir": {"sha256": gate.digest(gate.ROOT / TIMING_KERNEL)},
    "release_scenario": {"sha256": gate.digest(gate.ROOT / TIMING_RELEASE)},
    "packages": {
      "A": {"package_hash": "1" * 64, "image_sha256": "3" * 64},
      "B": {"package_hash": "2" * 64, "image_sha256": "4" * 64},
    },
    "machine": {"backend": "rtl", "context_count": 2, "num_tiles": 1, "rtl_tile_mask": 1},
    "library": {"sha256": library_sha},
    "owners": [
      {
        "tile": 0,
        "ctx_slot": c,
        "ctx_generation": 0,
        "slot": "B",
        "observed_l2": {},
        "output": {"base_iova": 0x200000 + c * 0x300000, "length": 4},
      }
      for c in (0, 1)
    ],
    "seed": 11,
  }
  if stale == "scenario":
    manifest["scenario"]["sha256"] = "f" * 64
  (path / "manifest.json").write_text(json.dumps(manifest))
  report = {
    "scope": "native_execution_capture",
    "verdict": "FAIL" if early else "PASS",
    "failures": [gate.T02_FAILURE] if early else [],
    "credit_ok": True,
    "message_seq_complete": True,
    "unclosed": [],
    "golden": {"bytes_equal": True},
    "bp_status": {"0": {"fatal_code": 0}},
    "max_simultaneous_accepted": 2,
    "trace_evidence_sha256": gate.digest(evidence_path),
    "retire_records": {"count": len(retirements), "sha256": gate.digest(retire)},
    "terminal_state_sha256": pins,
  }
  if witness:
    report["store_completion"] = check_store_completions(path / "rtl/issue_raw.jsonl", 32, lanes)
    report["issue_raw_sha256"] = gate.digest(path / "rtl/issue_raw.jsonl")
  (path / "report.json").write_text(json.dumps(report))
  (path / "run_end.json").write_text(
    json.dumps({"schema": "cn_cosim_run_end/v1", "controlled_completion": True})
  )
  (path / "oracle-launch.json").write_text(json.dumps({"run": {"dir": str(path)}}))
  (path / "oracle.json").write_text(
    json.dumps(
      {
        "schema": "cn_native_oracle_report/v1",
        "exit_code": 0,
        "verdict": "PASS",
        "blocked": [],
        "diffs": [],
        "launch_spec": {"sha256": gate.digest(path / "oracle-launch.json")},
        "run": {},
      }
    )
  )
  _seal(path, report)
  if tamper:
    tamper(path)
  return path


def _edit_report(path: Path, edit) -> None:
  report = json.loads((path / "report.json").read_bytes())
  edit(report)
  (path / "report.json").write_text(json.dumps(report))
  _seal(path, report)


def _edit_oracle(path: Path, *, verdict: str, exit_code: int, diffs: list[dict]) -> None:
  oracle = json.loads((path / "oracle.json").read_bytes())
  oracle.update(verdict=verdict, exit_code=exit_code, diffs=diffs)
  (path / "oracle.json").write_text(json.dumps(oracle))


def _graded(case: Path) -> None:
  from checkers.runner import check_archive

  check_archive(case / "trace", out=case / "graded-checker.json")


def _timing_scenario(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
  scenario = tmp_path / "scenarios/nativescalar_c2.yaml"
  scenario.parent.mkdir()
  patch = gate.H / "patches/w2/mutants/0202-pc-key-store.patch"
  scenario.write_text(
    json.dumps(
      {
        "name": "nativescalar_c2",
        "target": "cs1_c2",
        "release_scenario": TIMING_RELEASE,
        "release": {
          "package_hash": {"A": "1" * 64, "B": "2" * 64},
          "image_sha256": {"A": "3" * 64, "B": "4" * 64},
        },
        "cases": [
          {
            "name": "load",
            "kernel_mlir": TIMING_KERNEL,
            "seed": 11,
            "owners": [{"ctx_slot": 0, "slot": "B"}, {"ctx_slot": 1, "slot": "B"}],
            "inject": {"store_completion_delay_cycles": 32},
            "witness": {"t_ids": ["T-02"], "detects_mutants": [patch.name]},
          }
        ],
      }
    )
  )
  monkeypatch.setattr(gate, "W2", tmp_path)
  return scenario, patch


def _mutant_library(tmp_path: Path) -> str:
  lib = tmp_path / "mutant.so"
  lib.write_bytes(b"negative fixture model")
  return gate.digest(lib)


def _timing_proof(
  tmp_path: Path, scenario: Path, patch: Path, negative: Path, *, oracle_case: Path | None = None
) -> tuple[Path, Path]:
  """The committed delay-mode plan, its passing control and one same-PC store negative."""
  from checkers.runner import mutate_archive

  green = tmp_path / "positive/load"
  _graded(green)
  baseline = _publish_plan(green, scenario, variant="PN")
  defects = tmp_path / f"defects-{negative.parent.name}"
  mutate_archive(green / "trace", defects)
  build = tmp_path / "build_meta.json"
  build.write_text(
    json.dumps(
      {
        "target": "cs1_c2",
        "library_sha256": _mutant_library(tmp_path),
        "mutation": {"name": patch.stem, "sha256": gate.digest(patch)},
      }
    )
  )
  source = oracle_case or negative
  shutil.copyfile(source / "oracle.json", negative / "graded-negative.json")
  shutil.copyfile(source / "oracle-launch.json", negative / "selected-spec.json")
  proof = tmp_path / "proof.json"
  proof.write_text(
    json.dumps(
      {
        "schema": "cn_g2_mutation_proof/v1",
        "baseline_manifest_sha256": gate.digest(baseline),
        "trace_receipt": _ref(defects / "mutation_receipt.json"),
        "mutants": [
          {
            "name": "same_pc_store",
            "case": "load",
            "run_end": _ref(negative / "run_end.json"),
            "build_meta": _ref(build),
            "patch": _ref(patch),
            "library": _ref(tmp_path / "mutant.so"),
            "oracle": _ref(negative / "graded-negative.json"),
            "launch_spec": _ref(negative / "selected-spec.json"),
          }
        ],
      }
    )
  )
  return proof, baseline


def test_timing_only_kill_needs_another_store_completion_in_the_same_partition(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  scenario, patch = _timing_scenario(tmp_path, monkeypatch)
  _store_attempt(tmp_path / "positive/load", scenario)
  _graded(tmp_path / "positive/load")
  # Every per-case check of the passing delay-mode control succeeds; only the P1/PN pair is absent.
  with pytest.raises(gate.Rejected, match="missing P1/PN case"):
    gate.native(_publish_plan(tmp_path / "positive/load", scenario, variant="PN"), 2)
  lib = _mutant_library(tmp_path)
  negative = _store_attempt(tmp_path / "negative/load", scenario, early=True, library_sha=lib)
  proof, baseline = _timing_proof(tmp_path, scenario, patch, negative)
  checked = gate.mutations(proof, baseline)
  assert checked["same_pc_store"] == "KILLED"
  assert all(checked[k] == "MISSING" for k in gate.PHENOMENA if k != "same_pc_store")
  # The ROB latches a borrowed readiness: a later retirement on the same pulse is still the mutant.
  lagged = _store_attempt(tmp_path / "lagged/load", scenario, early=True, lag=15, library_sha=lib)
  proof, baseline = _timing_proof(tmp_path, scenario, patch, lagged)
  assert gate.mutations(proof, baseline)["same_pc_store"] == "KILLED"
  # A delivery seen on the retire edge itself cannot have crossed the ROB pipe first.
  same_edge = _store_attempt(tmp_path / "same-edge/load", scenario, early=True, lag=0, library_sha=lib)
  proof, baseline = _timing_proof(tmp_path, scenario, patch, same_edge)
  with pytest.raises(gate.Rejected, match="while that store was live"):
    gate.mutations(proof, baseline)


def test_native_delay_mode_case_must_retire_stores_after_their_own_completion(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  scenario, _ = _timing_scenario(tmp_path, monkeypatch)

  def claim_healthy(report: dict) -> None:
    report.update(verdict="PASS", failures=[])

  early = _store_attempt(
    tmp_path / "early/load", scenario, early=True, base=800, tamper=lambda p: _edit_report(p, claim_healthy)
  )
  _graded(early)
  with pytest.raises(ValueError, match="T02: a store retired before its own completion"):
    gate.native(_publish_plan(early, scenario, variant="PN"), 2)
  swapped = _store_attempt(
    tmp_path / "swapped/load",
    scenario,
    tamper=lambda p: shutil.copyfile(early / "rtl/issue_raw.jsonl", p / "rtl/issue_raw.jsonl"),
  )
  _graded(swapped)
  with pytest.raises(ValueError, match="issue stream does not match"):
    gate.native(_publish_plan(swapped, scenario, variant="PN"), 2)


@pytest.mark.parametrize(
  "variant, expected",
  [
    ("survived", "SURVIVED"),
    ("behavioural", "passing negative oracle"),
    ("pre_delay", "recapture"),
    ("no_refs", "needs its own oracle"),
    ("foreign_oracle", "oracle run_end"),
    ("raw_swap", "issue stream does not match"),
    ("retire_swap", "native retirement stream changed"),
    ("extra_failure", "store timing alone"),
    ("witness_tampered", "recomputed store-completion witness differs"),
    ("architecture", "retired architecture"),
    ("outputs", "final output bytes"),
    ("oracle_fail_without_diff", "passing negative oracle"),
    ("positive_oracle_fail", "positive oracle"),
    ("positive_oracle_outside", "case evidence outside the run"),
    ("stale_scenario", "not the committed case"),
    ("unlive_borrow", "while that store was live"),
    ("dispatch_live", "KILLED"),
  ],
)
def test_timing_negative_credit_needs_the_intact_committed_control(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch, variant: str, expected: str
) -> None:
  scenario, patch = _timing_scenario(tmp_path, monkeypatch)
  stale = "scenario" if variant == "stale_scenario" else None
  green = _store_attempt(tmp_path / "positive/load", scenario, stale=stale)
  lib = _mutant_library(tmp_path)
  kwargs: dict[str, Any] = {"early": True, "library_sha": lib, "stale": stale}
  oracle_case = None
  if variant == "survived":
    # Same architecture and passing oracle, but no store retired early: the delay mode is ineffective.
    kwargs.update(early=False, base=800)
  elif variant == "pre_delay":
    # A receipt sealed before the timing control existed carries no witness to recompute.
    kwargs.update(early=False, witness=False)
  elif variant in {"raw_swap", "retire_swap"}:
    name = "rtl/issue_raw.jsonl" if variant == "raw_swap" else "retirements.jsonl"
    kwargs.update(base=800, tamper=lambda path: shutil.copyfile(green / name, path / name))
  elif variant == "extra_failure":
    kwargs["tamper"] = lambda path: _edit_report(
      path, lambda report: report["failures"].append("HBM output differs from golden")
    )
  elif variant == "witness_tampered":
    kwargs["tamper"] = lambda path: _edit_report(
      path, lambda report: report["store_completion"]["early_retirements"].clear()
    )
  elif variant == "architecture":
    kwargs["payload"] = 1
  elif variant == "outputs":
    kwargs["output"] = 11
  elif variant == "foreign_oracle":
    oracle_case = _store_attempt(tmp_path / "other/load", scenario, library_sha=lib)
  elif variant == "unlive_borrow":
    # Stores two apart retire on one pulse: nothing this store lived through made it ready.
    kwargs["skip"] = 2
  elif variant == "dispatch_live":
    # The same borrow is real once the store's accepted dispatch shows it was already in the ROB.
    kwargs.update(skip=2, dispatch=60)
  negative = _store_attempt(tmp_path / "negative/load", scenario, **kwargs)
  if variant in {"behavioural", "oracle_fail_without_diff"}:
    diffs = [] if variant == "oracle_fail_without_diff" else [{"kind": "RECORD_FIELD_MISMATCH"}]
    _edit_oracle(negative, verdict="FAIL", exit_code=1, diffs=diffs)
  if variant == "positive_oracle_fail":
    _edit_oracle(green, verdict="FAIL", exit_code=1, diffs=[{"kind": "RECORD_FIELD_MISMATCH"}])
  proof, baseline = _timing_proof(tmp_path, scenario, patch, negative, oracle_case=oracle_case)
  if variant == "no_refs":
    document = json.loads(proof.read_bytes())
    for key in ("oracle", "launch_spec"):
      del document["mutants"][0][key]
    proof.write_text(json.dumps(document))
  if variant == "positive_oracle_outside":
    # A path named by a manifest is only trusted inside the selected case directory.
    outside = tmp_path / "outside-oracle.json"
    shutil.copyfile(green / "oracle.json", outside)
    root = tmp_path / "positive"
    manifest = json.loads((root / "manifest.json").read_bytes())
    manifest["cases"][0]["artifact_refs"]["oracle"] = _ref(outside)
    report = json.loads((root / "report.json").read_bytes())
    report["cases"] = manifest["cases"]
    (root / "manifest.json").write_text(json.dumps(manifest))
    (root / "report.json").write_text(json.dumps(report))
    end = json.loads((root / "run_end.json").read_bytes())
    end.update(
      manifest_sha256=gate.digest(root / "manifest.json"), report_sha256=gate.digest(root / "report.json")
    )
    (root / "run_end.json").write_text(json.dumps(end))
    document = json.loads(proof.read_bytes())
    document["baseline_manifest_sha256"] = gate.digest(root / "manifest.json")
    proof.write_text(json.dumps(document))
  if expected in {"KILLED", "SURVIVED"}:
    assert gate.mutations(proof, baseline)["same_pc_store"] == expected
  elif expected in {"recapture", "needs its own oracle"}:
    with pytest.raises(gate.Missing, match=expected):
      gate.mutations(proof, baseline)
  else:
    with pytest.raises(ValueError, match=expected):
      gate.mutations(proof, baseline)


def _t09_scenario(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
  scenario = tmp_path / "scenarios/nativescalar_c2.yaml"
  scenario.parent.mkdir(exist_ok=True)
  patch = gate.H / "patches/w2/mutants/0501-retire-coupled-to-stalled-peer.patch"
  scenario.write_text(
    json.dumps(
      {
        "name": "nativescalar_c2",
        "target": "cs1_c2",
        "release_scenario": TIMING_RELEASE,
        "release": {
          "package_hash": {"A": "1" * 64, "B": "2" * 64},
          "image_sha256": {"A": "3" * 64, "B": "4" * 64},
        },
        "cases": [
          {
            "name": "held",
            "kernel_mlir": TIMING_KERNEL,
            "seed": 41024,
            "owners": [{"ctx_slot": 0, "slot": "A"}, {"ctx_slot": 1, "slot": "B"}],
            "expect": {
              "per_owner": [
                {"ctx_slot": 0, "ctx_generation": 0, "retire_records": 1},
                {"ctx_slot": 1, "ctx_generation": 0, "retire_records": 1},
              ]
            },
            "inject": {"hold_scalar_load_cycles": 4},
            "witness": {"t_ids": ["T-09"], "detects_mutants": [patch.name]},
          }
        ],
      }
    )
  )
  monkeypatch.setattr(gate, "W2", tmp_path)
  return scenario, patch


def _t09_attempt(
  path: Path,
  scenario: Path,
  *,
  coupled: bool = False,
  library_sha: str = "a" * 64,
  corrupt_w7: bool = False,
  peer_edge_offset: int = 0,
) -> Path:
  """One sealed two-Context T-09 held-head capture with real issue_raw, retirements, trace and oracle."""
  from checkers.runner import MUTANTS, mutate_archive

  from pipeline_validator.cosim.abi import NativeRetirement
  from pipeline_validator.cosim.native_retire_head import check_retire_head

  path.mkdir(parents=True)
  pins = _terminal_state(path, {0: 1, 1: 2})
  if corrupt_w7:
    healthy = path / "_healthy_trace"
    scalar_run(healthy, backend="rtl")
    mutated = path / "_mutated_trace"
    mutate_archive(healthy, mutated)
    seq_gap = next(m for m in MUTANTS if m.id == "seq_gap")
    shutil.copytree(mutated / seq_gap.id, path / "trace")
    shutil.rmtree(healthy)
    shutil.rmtree(mutated)
  else:
    scalar_run(path / "trace", backend="rtl")
  evidence_path = path / "trace/evidence.json"

  lw_x5 = 0x00052283  # lw x5, 0(a0)
  addi_x5 = 0x00728293  # addi x5, x5, 7
  key = 2 << 8  # ctx=0, gen=0, op_seq=2, subop=0
  issue_rows: list[dict[str, Any]] = [
    {"schema": "cn_probe_issue/v1", "tile": 0},
    {"event": "scalar_load_accepted", "edge": 100, "key": key, "pc": 8},
    {
      "event": "scalar_head_hold",
      "edge": 110,
      "stage": 1,
      "head_live": 1,
      "head_key": key,
      "head_pc": 8,
      "rsp_key": key,
      "rsp_pc": 8,
      "inst": lw_x5,
      "data": 1,
    },
    *[
      {
        "event": "scalar_head_hold",
        "edge": edge,
        "stage": 2,
        "head_live": 1,
        "head_key": key,
        "head_pc": 8,
        "rsp_key": key,
        "rsp_pc": 8,
        "inst": lw_x5,
        "data": 1,
      }
      for edge in (111, 112, 113)
    ],
    {
      "event": "scalar_head_hold",
      "edge": 114,
      "stage": 6,
      "head_live": 1,
      "head_key": key,
      "head_pc": 8,
      "rsp_key": key,
      "rsp_pc": 8,
      "inst": lw_x5,
      "data": 1,
    },
  ]
  issue_rows.append({"event": "end", "records": len(issue_rows) + 1, "complete": True})
  issue_path = path / "rtl/issue_raw.jsonl"
  issue_path.write_text("".join(json.dumps(r) + "\n" for r in issue_rows))

  peer_edge = (115 + peer_edge_offset) if coupled else 112
  retire_rows: list[dict[str, Any]] = [
    {
      "tile": 0,
      "lane": 0,
      "edge_ordinal": peer_edge,
      "words": [1, 0, 0, 0, 0x1000, addi_x5, 5, 2, *([0] * 8)],
    },
    {"tile": 0, "lane": 0, "edge_ordinal": 114, "words": [0, 0, 2, 0, 8, lw_x5, 5, 1, *([0] * 8)]},
  ]
  retire_rows.sort(key=lambda r: r["edge_ordinal"])
  retire_path = path / "retirements.jsonl"
  retire_path.write_text("".join(json.dumps(r) + "\n" for r in retire_rows))
  lanes = [
    (r["tile"], NativeRetirement(r["lane"], r["edge_ordinal"], tuple(r["words"]))) for r in retire_rows
  ]
  retire_head = check_retire_head(issue_path, 4, lanes)

  manifest: dict[str, Any] = {
    "scenario": {"name": "nativescalar_c2", "case": "held", "sha256": gate.digest(scenario)},
    "config": {"target": "cs1_c2", "sha256": gate.digest(gate.H / "configs/cs1_c2.yaml")},
    "kernel_mlir": {"sha256": gate.digest(gate.ROOT / TIMING_KERNEL)},
    "release_scenario": {"sha256": gate.digest(gate.ROOT / TIMING_RELEASE)},
    "packages": {
      "A": {"package_hash": "1" * 64, "image_sha256": "3" * 64},
      "B": {"package_hash": "2" * 64, "image_sha256": "4" * 64},
    },
    "machine": {"backend": "rtl", "context_count": 2, "num_tiles": 1, "rtl_tile_mask": 1},
    "library": {"sha256": library_sha},
    "owners": [
      {
        "tile": 0,
        "ctx_slot": c,
        "ctx_generation": 0,
        "slot": "A" if c == 0 else "B",
        "observed_l2": {},
        "output": {"base_iova": 0x200000 + c * 64, "length": 4},
      }
      for c in (0, 1)
    ],
    "seed": 41024,
  }
  (path / "manifest.json").write_text(json.dumps(manifest))
  report = {
    "scope": "native_execution_capture",
    "verdict": "FAIL" if coupled else "PASS",
    "failures": (
      ["T09: peer did not retire its stream while the same scalar ROB head was held"] if coupled else []
    ),
    "credit_ok": True,
    "message_seq_complete": True,
    "unclosed": [],
    "golden": {"bytes_equal": True},
    "bp_status": {"0": {"fatal_code": 0}},
    "max_simultaneous_accepted": 2,
    "trace_evidence_sha256": gate.digest(evidence_path),
    "retire_records": {"count": len(retire_rows), "sha256": gate.digest(retire_path)},
    "terminal_state_sha256": pins,
    "retire_head": retire_head,
  }
  (path / "report.json").write_text(json.dumps(report))
  (path / "run_end.json").write_text(
    json.dumps({"schema": "cn_cosim_run_end/v1", "controlled_completion": True})
  )
  (path / "oracle-launch.json").write_text(json.dumps({"run": {"dir": str(path)}}))
  (path / "oracle.json").write_text(
    json.dumps(
      {
        "schema": "cn_native_oracle_report/v1",
        "exit_code": 0,
        "verdict": "PASS",
        "blocked": [],
        "diffs": [],
        "owners": [
          {"owner": {"owner": "ctx0_gen0"}, "status": "PASS"},
          {"owner": {"owner": "ctx1_gen0"}, "status": "PASS"},
        ],
        "launch_spec": {"sha256": gate.digest(path / "oracle-launch.json")},
        "run": {},
      }
    )
  )
  _seal(path, report)
  return path


@pytest.mark.parametrize(
  "variant, outcome, match",
  [
    ("killed", "KILLED", ""),
    ("survived", "SURVIVED", ""),
    ("missing_oracle_ref", "BLOCKED", "needs its own oracle and launch_spec"),
    ("missing_launch_spec_ref", "BLOCKED", "needs its own oracle and launch_spec"),
    ("missing_oracle_file", "BLOCKED", "missing artifact"),
    ("missing_w7_evidence", "BLOCKED", "missing artifact"),
    ("missing_w7_member", "BLOCKED", "missing W7 trace artifact"),
    ("foreign_oracle", "FAIL", "oracle run_end"),
    ("oracle_fail", "FAIL", "passing negative Spike oracle"),
    ("oracle_owner_fail", "FAIL", "passing negative Spike oracle"),
    ("tampered_w7_member", "FAIL", "W7 C1-C3 recheck"),
    ("w7_fail", "FAIL", "W7 C1-C3 recheck"),
  ],
)
def test_t09_independent_retire_requires_collateral_oracle_and_w7(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch, variant: str, outcome: str, match: str
) -> None:
  from checkers.runner import mutate_archive

  scenario, patch = _t09_scenario(tmp_path, monkeypatch)
  green = _t09_attempt(tmp_path / "positive/held", scenario, coupled=False)
  _graded(green)
  baseline = _publish_plan(green, scenario, variant="PN")
  lib = _mutant_library(tmp_path)
  negative = _t09_attempt(
    tmp_path / "negative/held",
    scenario,
    coupled=(variant != "survived"),
    library_sha=lib,
    corrupt_w7=(variant == "w7_fail"),
  )
  if variant == "oracle_fail":
    _edit_oracle(negative, verdict="FAIL", exit_code=1, diffs=[{"kind": "RECORD_FIELD_MISMATCH"}])
  elif variant == "oracle_owner_fail":
    doc = json.loads((negative / "oracle.json").read_bytes())
    doc["owners"][1]["status"] = "FAIL"
    (negative / "oracle.json").write_text(json.dumps(doc))
  oracle_source = (
    _t09_attempt(tmp_path / "other/held", scenario, coupled=True, library_sha=lib, peer_edge_offset=1)
    if variant == "foreign_oracle"
    else negative
  )
  shutil.copyfile(oracle_source / "oracle.json", negative / "graded-negative.json")
  shutil.copyfile(oracle_source / "oracle-launch.json", negative / "selected-spec.json")

  defects = tmp_path / "defects"
  mutate_archive(green / "trace", defects)
  build = tmp_path / "build_meta.json"
  build.write_text(
    json.dumps(
      {
        "target": "cs1_c2",
        "library_sha256": lib,
        "mutation": {"name": patch.stem, "sha256": gate.digest(patch)},
      }
    )
  )
  row: dict[str, Any] = {
    "name": "independent_retire",
    "case": "held",
    "run_end": _ref(negative / "run_end.json"),
    "build_meta": _ref(build),
    "patch": _ref(patch),
    "library": _ref(tmp_path / "mutant.so"),
    "oracle": _ref(negative / "graded-negative.json"),
    "launch_spec": _ref(negative / "selected-spec.json"),
  }
  if variant == "missing_oracle_ref":
    del row["oracle"]
  elif variant == "missing_launch_spec_ref":
    del row["launch_spec"]
  elif variant == "missing_oracle_file":
    (negative / "graded-negative.json").unlink()
  elif variant == "missing_w7_evidence":
    (negative / "trace/evidence.json").unlink()
  elif variant == "missing_w7_member":
    (negative / "trace/window.json").unlink()
  elif variant == "tampered_w7_member":
    (negative / "trace/window.json").write_text("{}\n")
  proof = tmp_path / "proof.json"
  proof.write_text(
    json.dumps(
      {
        "schema": "cn_g2_mutation_proof/v1",
        "baseline_manifest_sha256": gate.digest(baseline),
        "trace_receipt": _ref(defects / "mutation_receipt.json"),
        "mutants": [row],
      }
    )
  )
  index = tmp_path / "inputs.json"
  index.write_text(
    json.dumps(
      {
        "schema": "cn_g2_inputs/v1",
        "inputs": [
          {"kind": "nativescalar_c2", **_ref(baseline)},
          {"kind": "mutation_proof", **_ref(proof)},
        ],
      }
    )
  )

  if outcome in {"KILLED", "SURVIVED"}:
    assert gate.mutations(proof, baseline)["independent_retire"] == outcome
  elif outcome == "BLOCKED":
    with pytest.raises(gate.Missing, match=match):
      gate.mutations(proof, baseline)
    monkeypatch.setattr(gate, "native", lambda *_args, **_kwargs: {"target": "cs1_c2"})
    evaluated = gate.evaluate(index)
    assert evaluated["verdict"] == "BLOCKED"
    assert not evaluated["errors"]
    assert any(match in b for b in evaluated["blocked"])
  else:
    with pytest.raises(ValueError, match=match):
      gate.mutations(proof, baseline)
    monkeypatch.setattr(gate, "native", lambda *_args, **_kwargs: {"target": "cs1_c2"})
    evaluated = gate.evaluate(index)
    assert evaluated["verdict"] == "FAIL"
    assert any(match in e for e in evaluated["errors"])
