"""Capture or regrade an optimized W7 control with pre-arbiter and vector-bus diagnostics."""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import replace
from pathlib import Path
from uuid import uuid4

import pytest
import yaml

from hardware.coral_nexus.verification.checkers import cu_fused3_check as fused
from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError, fail
from hardware.coral_nexus.verification.checkers.cu_gate_files_v2 import (
  digest,
  fields,
  hex_id,
  json_object,
  ref,
  resolve,
  sha,
)
from hardware.coral_nexus.verification.checkers.cu_gate_samples_v2 import check_charges
from hardware.coral_nexus.verification.checkers.cu_regrade import regrade_workload_pair, same_json
from hardware.coral_nexus.verification.checkers.cu_workload_plan import workload_rows
from hardware.coral_nexus.verification.checkers.cu_workload_run import (
  PreparedRow,
  capture_pair,
  inventory,
  prepare_row,
)
from hardware.coral_nexus.verification.checkers.rvv_bridge_check import grade_bridge
from hardware.coral_nexus.verification.checkers.rvv_interaction import compare_trials
from hardware.coral_nexus.verification.checkers.rvv_service_check import grade_supply
from hardware.coral_nexus.verification.checkers.rvv_trial import ALL_TRIALS, LSU_TRIALS, TRIALS
from hardware.coral_nexus.verification.checkers.rvv_wait_check import grade_waits
from hardware.coral_nexus.verification.checkers.test_cu_workloads import _publish
from hardware.coral_nexus.verification.checkers.test_rvv_supply import _session
from hardware.coral_nexus.verification.contracts.cu_perf_observation_v1 import ObservationError
from pipeline_validator.cosim import abi
from pipeline_validator.cosim.cu_exec_abi import CuExecError
from pipeline_validator.cosim.run import CosimInputError
from pipeline_validator.package import PackageError

# T043-F0 pins all four members of each release, including the unused placement.
_RELEASES = {
  "cs1_c2/rvv_fadd_4096": "8b80f05089336611a0e8da50d7568f08660bde035b74794c658ac35a863ff74a",
  "cu_c2_n3/cu_fused3_combined_n3": "45f9accb55c1a592e0073a5d67e2f1bf9b36e66daab8d4c48c3ed871c03d3260",
  "cu_c2_n3/cu_fused3_full_n3": "bf02e2cbbbeac6c71a08fa013c89500e72107a1a3c624a4b04ce42009adae380",
  "cu_c2_n3/cu_fused3_widen_n3": "e6630fcf86c4f1c6e0821c38e6d97fe85a24591eca402719005949cd808b87f9",
}
_WAIT = "rvv_wait.jsonl"
_SUPPLY = "rvv_supply.jsonl"
_CASES = ("V0", "V1", "single", "dual")
_TEMPERATURES = ("cold", "warm")
# The externally pinned schema alone selects the trial roster and the interaction result schema.
_ROSTERS = {"cn_rvv_controls/v1": (TRIALS, False), "cn_rvv_controls/v2": (LSU_TRIALS, True)}


def _prepare(args: argparse.Namespace, batch: str) -> tuple[PreparedRow, dict]:
  case = args.case
  if case in ("V0", "V1"):
    item, subject = fused.prepare(case, args.temperature, args.builds, args.packages, batch)
  else:
    (row,) = (r for r in workload_rows("rvv_steady", args.temperature) if r.name == f"C_{case}")
    inputs = inventory(args.builds, args.packages, (row,))
    item = prepare_row(row, args.builds, args.packages, inputs, batch)
    subject = {
      "schema": "cn_rvv_steady_inputs/v1",
      "cell": case,
      "temperature": args.temperature,
      "inputs": inputs,
      "schedule_sha256": item.identity["scenario"]["schedule_sha256"],
      "oracle_sha256": item.identity["oracle_sha256"],
      "input_bytes_sha256": item.identity["inputs_sha256"],
      "numeric_profile_sha256": item.identity["numeric_profile_sha256"],
    }
  for name, pins in subject["inputs"]["releases"].items():
    if digest(pins) != _RELEASES.get(name):
      raise CaptureError("input_error", f"{name} is not the reviewed optimized release")
  if (
    item.row.target != "cu_c2_n3"
    or item.identity["threshold_registration_sha256"] is not None
    or "measurement" in item.identity
  ):
    raise CaptureError("input_error", "expected a non-candidate dual-FALU diagnostic")
  if args.trial != "R":
    # Bind the selection before opening either session. Do not change the published R identity.
    scenario = item.identity["scenario"] | {"rvv_trial": args.trial}
    item = replace(item, identity=item.identity | {"scenario": scenario})
    subject = subject | {"trial": args.trial}
  return item, subject


def _record(item: PreparedRow, subject: dict, folder: Path, run: str) -> dict:
  pair = folder / "pair"
  passive = pair / "passive"
  warm = item.row.temperature == "warm"
  # Only the authenticated invocation names the trial. Never infer it from a stream header,
  # a wait-stream version or an observed timing.
  trial = subject.get("trial", "R")
  # Keep the original cold join (one generation) and its exact archived file set intact.
  if item.row.cu:
    report = fused.grade(item, subject, pair)
  else:
    evidence = fused._evidence(pair, item)
    workload = regrade_workload_pair(item, pair, ablation=False)
    check_charges(item, pair, workload)
    if workload["useful_output_elements"] != 4096 * len(item.row.measured):
      fail("incomplete 4K vector result")
    report = {"workload": workload, "evidence_sha256": evidence}
    if not warm:
      image = item.images["A"]
      targets = {
        w.ctx: (image.view["image"]["link_layout"]["text_base"], image.text) for w in item.row.measured
      }
      facts = grade_supply(
        passive, run=run, programs=targets, expected_elements=dict.fromkeys(targets, 8192), trial=trial
      )
      if facts["bridge"]["injected_hold_edges"]:
        fail("unexpected forced stall in 4K control")
      report["supply"] = {k: facts[k] for k in ("run", "service", "by_owner", "bridge")}
  workload = report["workload"]
  last = workload["observation_window_edges"]
  wait = resolve(folder, _WAIT)
  supply = resolve(folder if warm else passive / "probe", _SUPPLY)
  waits = grade_waits(wait, passive, workload, run=run, last_edge=last, trial=trial)
  bridge = grade_bridge(supply, passive, workload, run=run, last_edge=last, trial=trial)
  expected = {str(w.ctx) for w in item.row.measured}
  if waits["measured"].keys() != expected or bridge["measured"].keys() != expected:
    raise CaptureError("INCOMPLETE", "missing measured owner for wait or bridge evidence")
  return {
    "schema": "cn_rvv_diagnostic/v1",
    **({"trial": trial} if trial != "R" else {}),
    "case": subject["cell"],
    "temperature": item.row.temperature,
    "inputs_sha256": digest(subject),
    "run": run,
    "wait_sha256": sha(wait),
    "supply_sha256": sha(supply) if warm else report["evidence_sha256"]["passive/probe/rvv_supply.jsonl"],
    "work": report,
    "waits": waits,
    "bridge": bridge,
    "verdict": "PASS",
    "perf_verdict": "facts_only",
    "threshold_evaluated": False,
    "e3": "NOT_EVALUATED",
  }


def _readback(folder: Path, warm: bool) -> dict:
  names = {"invocation.json", "pair", _WAIT, "report.json"}
  if warm:
    names.add(_SUPPLY)
  actual = {p.name for p in folder.iterdir()}
  if names - actual or "incomplete.json" in actual:
    raise CaptureError("INCOMPLETE", "incomplete diagnostic sample")
  if actual - names or (folder / "pair").is_symlink():
    raise CaptureError("input_error", "unexpected file or redirected diagnostic pair")
  resolve(folder, "report.json")
  return json_object(resolve(folder, "invocation.json"))


def _pair(args: argparse.Namespace, prior: dict | None) -> tuple[dict, dict, str]:
  folder = args.out
  warm = args.temperature == "warm"
  batch = hex_id(prior.get("batch"), "diagnostic batch", 32) if prior is not None else uuid4().hex
  item, subject = _prepare(args, batch)
  pin = digest(subject)
  # A replay must verify the same subject before it can inspect any timing evidence.
  if pin != args.inputs_sha256:
    raise CaptureError("input_error", "wrong diagnostic inputs: case, temperature, release or build")
  run = digest([batch, subject, item.identity])[:32]
  session = {
    "schema": "cn_rvv_diagnostic_run/v1",
    "inputs_sha256": pin,
    "batch": batch,
    "subject": subject,
    "run": run,
  }
  if prior is not None:
    if not same_json(prior, session):
      raise CaptureError("input_error", "diagnostic run differs from authenticated inputs")
  else:
    folder.mkdir(parents=True, exist_ok=True)
    if any(folder.iterdir()):
      raise CaptureError("input_error", "refuse to replace an existing attempt")
    _publish(folder / "invocation.json", session, False)
    with _session(run, waits=True):
      capture_pair(item, folder / "pair")
    for name in (_WAIT, _SUPPLY) if warm else (_WAIT,):
      resolve(folder / "pair/passive/probe", name).rename(folder / name)
  report = _record(item, subject, folder, run)
  return session, report, _publish(folder / "report.json", report, prior is not None)


def _execute(args: argparse.Namespace) -> dict:
  if not __debug__:
    raise CaptureError("input_error", "independent replay requires assertions")
  if args.describe:
    if args.out or args.inputs_sha256:
      raise CaptureError("input_error", "inspection does not capture or replay")
    _, subject = _prepare(args, uuid4().hex)
    return {"inputs_sha256": digest(subject), "subject": subject}
  if not args.out or not args.inputs_sha256:
    raise CaptureError("input_error", "require --out and the independent --inputs-sha256")
  prior = _readback(args.out, args.temperature == "warm") if args.replay else None
  _, report, published = _pair(args, prior)
  return {
    **{k: report[k] for k in ("case", "temperature", "run", "verdict", "perf_verdict", "e3")},
    **({"trial": args.trial} if args.trial != "R" else {}),
    "inputs_sha256": report["inputs_sha256"],
    "report_sha256": published,
    "edges": report["work"]["workload"]["task_window_edges"],
  }


_Selection = tuple[Path, dict, str]


def _roster(path: Path, pin: str) -> tuple[bool, dict[tuple[str, str], dict[str, _Selection]]]:
  """Authenticate the complete experiment before replaying any long edge streams."""
  if not __debug__:
    raise CaptureError("input_error", "independent replay requires assertions")
  index = fields(json_object(path), {"schema", "samples"}, "RVV control index")
  # The pinned schema and digest fix the roster before any sample is opened.
  selected = _ROSTERS.get(index["schema"]) if isinstance(index["schema"], str) else None
  if selected is None or digest(index) != pin:
    raise CaptureError("input_error", "wrong RVV control index schema or external digest")
  trials, lsu = selected
  root = path.parent
  samples = fields(index["samples"], set(_CASES), "workload roster")
  roster: dict[tuple[str, str], dict[str, _Selection]] = {}
  directories: set[Path] = set()
  files: set[tuple[int, int]] = set()
  identities: set[str] = set()
  for case in _CASES:
    both = fields(samples[case], set(_TEMPERATURES), "residency roster")
    for temp in _TEMPERATURES:
      controls = fields(both[temp], set(trials), "RVV trial roster")
      group = roster[case, temp] = {}
      for trial in trials:
        record = fields(controls[trial], {"invocation", "report_sha256"}, "trial reference")
        invocation = ref(root, record["invocation"])
        out = invocation.parent
        if invocation.name != "invocation.json" or out.parent != root / "runs" or out in directories:
          raise CaptureError("input_error", "expected distinct runs/<sample>/invocation.json files")
        directories.add(out)
        prior = _readback(out, temp == "warm")
        subject = prior.get("subject")
        if not isinstance(subject, dict) or (
          subject.get("cell"),
          subject.get("temperature"),
          subject.get("trial", "R"),
        ) != (case, temp, trial):
          raise CaptureError("input_error", "crossed workload, residency or RVV trial")
        expected = hex_id(record["report_sha256"], "trial report")
        if sha(out / "report.json") != expected:
          raise CaptureError("input_error", "trial report differs from the external pin")
        ids = [prior.get("batch"), prior.get("run")]
        for mode in ("normal", "passive"):
          ids.append(json_object(resolve(out, f"pair/{mode}/manifest.json")).get("nonce"))
        for value in ids:
          token = hex_id(value, "RVV control identity", 32)
          if token in identities:
            raise CaptureError("input_error", "reused RVV control identity")
          identities.add(token)
        for member in out.rglob("*"):
          if member.is_symlink():
            raise CaptureError("input_error", "redirected RVV control member")
          info = member.stat()
          if (info.st_dev, info.st_ino) in files:
            raise CaptureError("input_error", "shared RVV control member")
          files.add((info.st_dev, info.st_ino))
        group[trial] = out, prior, expected
  if set((root / "runs").iterdir()) != directories:
    raise CaptureError("input_error", "unlisted RVV control attempt")
  return lsu, roster


def _compare_group(case: str, temp: str, group: dict[str, _Selection], *, lsu: bool) -> dict:
  rows = {}
  for trial, (out, prior, expected) in group.items():
    stage = out.parent.parent
    args = argparse.Namespace(
      case=case,
      temperature=temp,
      trial=trial,
      builds=stage / "libs",
      packages=stage / "packages",
      out=out,
      inputs_sha256=prior["inputs_sha256"],
    )
    session, report, actual = _pair(args, prior)
    if actual != expected:
      raise CaptureError("input_error", "trial report changed during comparison")
    rows[trial] = session, report, out / "pair/passive"
  return compare_trials(rows, lsu=lsu)


def _compare(path: Path, pin: str) -> dict:
  lsu, roster = _roster(path, pin)
  return {
    "schema": "cn_rvv_interaction/v2" if lsu else "cn_rvv_interaction/v1",
    "inputs_sha256": pin,
    "samples": {
      f"{case}-{temp}": _compare_group(case, temp, group, lsu=lsu) for (case, temp), group in roster.items()
    },
    "verdict": "PASS",
    "perf_verdict": "facts_only",
    "threshold_evaluated": False,
    "e3": "NOT_EVALUATED",
  }


def main(argv: list[str] | None = None) -> int:
  parser = argparse.ArgumentParser(description=__doc__)
  mode = parser.add_mutually_exclusive_group()
  mode.add_argument("--describe", action="store_true")
  mode.add_argument("--replay", action="store_true")
  mode.add_argument("--compare", type=Path, help="Read-only four-trial index; paths relative to the index")
  parser.add_argument("--case", choices=_CASES)
  parser.add_argument(
    "--trial",
    choices=ALL_TRIALS,
    help=(
      "R (default): original; H: retiring vset; G: final-read publication; HG: both; "
      "J: LSU credit gate; JG: J and G"
    ),
  )
  parser.add_argument("--temperature", choices=_TEMPERATURES)
  parser.add_argument("--inputs-sha256")
  parser.add_argument("--out", type=Path)
  for name in ("builds", "packages"):
    parser.add_argument(f"--{name}", type=Path)
  args = parser.parse_args(argv)
  try:
    sample = (args.case, args.temperature, args.builds, args.packages)
    if args.compare:
      if any((*sample, args.trial, args.out)) or not args.inputs_sha256:
        raise CaptureError("input_error", "--compare takes only an index and its external --inputs-sha256")
      result = _compare(args.compare, args.inputs_sha256)
    else:
      if not all(sample):
        raise CaptureError("input_error", "require --case, --temperature, --builds and --packages")
      args.trial = args.trial or "R"
      result = _execute(args)
  except CaptureError as exc:
    print(exc, file=sys.stderr)
    return {"FAIL": 1, "INCOMPLETE": 2, "input_error": 3}[exc.verdict]
  except (CuExecError, CosimInputError, PackageError, ObservationError, yaml.YAMLError) as exc:
    print(f"input_error: {exc}", file=sys.stderr)
    return 3
  except abi.CnAbiError as exc:
    print(exc, file=sys.stderr)
    return 1 if exc.code == "DUT_FATAL" else 3
  except (OSError, KeyError, IndexError, TypeError, ValueError, StopIteration) as exc:
    print(f"INCOMPLETE: missing or malformed diagnostic evidence: {exc}", file=sys.stderr)
    return 2
  print(json.dumps(result, indent=2, sort_keys=True))
  return 0


def test_replay_does_not_borrow_cold_supply_for_primed_run(tmp_path: Path, capsys) -> None:
  (tmp_path / "pair/passive/probe").mkdir(parents=True)
  (tmp_path / "pair/passive/probe" / _SUPPLY).touch()
  for member in ("invocation.json", "report.json", _WAIT):
    (tmp_path / member).touch()
  base = [
    "--case",
    "V0",
    "--builds",
    ".",
    "--packages",
    ".",
    "--replay",
    "--out",
    str(tmp_path),
    "--inputs-sha256",
    "d" * 64,
  ]
  assert main([*base, "--temperature", "warm"]) == 2
  assert "incomplete diagnostic sample" in capsys.readouterr().err
  (tmp_path / _SUPPLY).touch()
  assert main([*base, "--temperature", "cold"]) == 3
  assert "unexpected file" in capsys.readouterr().err


def test_comparison_requires_an_external_pin_and_cannot_capture(tmp_path: Path, capsys) -> None:
  path = tmp_path / "controls.json"
  index = {"schema": "cn_rvv_controls/v1", "samples": {}}
  path.write_text(json.dumps(index))
  args = ["--compare", str(path), "--inputs-sha256"]
  unexpected = tmp_path / "new"
  assert main([*args, digest(index), "--out", str(unexpected)]) == 3
  assert not unexpected.exists() and "--compare takes only" in capsys.readouterr().err
  assert main([*args, "d" * 64]) == 3
  assert "external digest" in capsys.readouterr().err
  assert main([*args, digest(index)]) == 3
  assert "workload roster" in capsys.readouterr().err


@pytest.mark.parametrize(("version", "factor"), [(1, "H"), (2, "J")])
@pytest.mark.parametrize(
  ("change", "reason"),
  [
    ("relabel", "crossed workload"),
    ("reused", "reused RVV control identity"),
    ("alias", "shared RVV control member"),
    ("unlisted", "unlisted RVV control attempt"),
    ("dropped", "RVV trial roster"),
    ("mixed", "RVV trial roster"),
  ],
)
def test_joint_comparison_refuses_reselected_controls(
  tmp_path: Path, change: str, reason: str, version: int, factor: str
) -> None:
  # Only the index boundary is exercised. Each rejection must precede regrading.
  samples: dict = {}
  both = factor + "G"
  for case in _CASES:
    samples[case] = {}
    for temp in _TEMPERATURES:
      group = samples[case][temp] = {}
      for trial in ("R", factor, "G", both):
        label = f"{case}-{temp}-{trial}"
        folder = tmp_path / "runs" / label
        folder.mkdir(parents=True)
        target = label == f"dual-warm-{both}"
        subject = {"cell": case, "temperature": temp}
        if trial != "R":
          subject["trial"] = factor if target and change == "relabel" else trial
        session = {"subject": subject, "run": digest(label)[:32], "batch": digest([label])[:32]}
        invocation = folder / "invocation.json"
        invocation.write_text(json.dumps(session))
        for mode in ("normal", "passive"):
          manifest = folder / "pair" / mode / "manifest.json"
          manifest.parent.mkdir(parents=True)
          source = "dual-warm-G" if target and change == "reused" else label
          manifest.write_text(json.dumps({"nonce": digest([source, mode])[:32]}))
        wait = folder / _WAIT
        if target and change == "alias":
          wait.hardlink_to(tmp_path / f"runs/dual-warm-{factor}" / _WAIT)
        else:
          wait.touch()
        if temp == "warm":
          (folder / _SUPPLY).touch()
        report = folder / "report.json"
        report.write_text("{}")
        group[trial] = {
          "invocation": {"path": invocation.relative_to(tmp_path).as_posix(), "sha256": sha(invocation)},
          "report_sha256": sha(report),
        }
  if change == "dropped":
    del samples["dual"]["warm"][both]
  if change == "mixed":
    group = samples["dual"]["warm"]
    group["HG" if version == 2 else "JG"] = group.pop(both)
  if change == "unlisted":
    (tmp_path / "runs/another-attempt").mkdir()
  index = {"schema": f"cn_rvv_controls/v{version}", "samples": samples}
  path = tmp_path / "controls.json"
  path.write_text(json.dumps(index))
  with pytest.raises(CaptureError, match=f"input_error: .*{reason}"):
    _compare(path, digest(index))


def _dual_controls(root: Path, factor: str = "H") -> dict:
  """Post-replay projections. Per-trial origin, retirement order and slower peer all vary."""
  rows = {}
  scope = {
    "verdict": "PASS",
    "perf_verdict": "facts_only",
    "threshold_evaluated": False,
    "e3": "NOT_EVALUATED",
  }
  for trial, start, a, b in (
    (factor + "G", 90, 57, 82),
    (factor, 60, 79, 102),
    ("G", 30, 80, 75),
    ("R", 50, 87, 97),
  ):
    dest = root / trial
    dest.mkdir()
    label = {} if trial == "R" else {"trial": trial}
    batch, run = digest([trial, "batch"])[:32], digest([trial, "run"])[:32]
    subject = {
      **label,
      "cell": "dual",
      "temperature": "cold",
      "schema": "cn_rvv_steady_inputs/v1",
      "inputs": {"builds": {"cu_c2_n3": digest("same build")}},
    }
    session = {
      "schema": "cn_rvv_diagnostic_run/v1",
      "batch": batch,
      "run": run,
      "subject": subject,
      "inputs_sha256": digest(subject),
    }
    waves, flags, retires, messages = [], [], [], []
    measured: dict = {}
    for ctx, span in enumerate((a, b)):
      c = start + 3 * ctx
      owner = {"ctx_slot": ctx, "ctx_generation": 5 + ctx}
      window = {**owner, "admission_edge": c, "final_l2_ack_edge": c + span - 1}
      measured[str(ctx)] = window
      program = {
        "program_id": 1,
        "version": 1,
        "epoch": 4,
        "package_hash": digest("program"),
        "slot": 0,
        "local_handle": 0,
        "kind": "hit" if ctx else "install",
      }
      waves.append(
        {
          **window,
          "program": program,
          "wave_id": f"ctx{ctx}",
          "warmup": False,
          "enqueue_edge": c - 4,
          "l2_read_bytes": 16384,
          "l2_write_bytes": 8192,
          "useful_macs": 0,
        }
      )
      flags.append({**owner, "rvv": 1 + 4 * ctx})
      messages.append({"type": "RETIRE", "fields": owner, "edge": c + span + 2})
      words = [ctx, 5 + ctx, 0, 0, 0, 0x13, 127, 0, 0, 0, 0, 0, 0, 0, 0, 0]
      retires.append({"tile": 0, "edge_ordinal": c + span - 4, "lane": 8 * ctx, "words": words})
    (dest / "boundary.json").write_text(json.dumps({"messages": messages}))
    (dest / "retirements.jsonl").write_text(
      "".join(
        json.dumps(row) + "\n" for row in sorted(retires, key=lambda x: (x["edge_ordinal"], x["lane"]))
      )
    )
    primary = max(a, 3 + b)
    work = {
      **scope,
      "schema": "cn_cu_workload_report/v2",
      "target": "cu_c2_n3",
      "row": "C_dual",
      "temperature": "cold",
      "workload": "rvv_steady",
      "batch": batch,
      "wave_windows": waves,
      "runs": {m: digest([batch, m])[:32] for m in ("normal", "passive")},
      "architectural_flags": flags,
      "flags": [],
      "admission_edge": start,
      "final_l2_ack_edge": start + primary - 1,
      "observation_window_edges": start + primary + 9,
      "enqueue_through_ack": primary + 4,
      "task_window_edges": primary,
      "l2_read_bytes": 32768,
      "l2_write_bytes": 16384,
      "total_l2_bytes": 49152,
      "useful_macs": 0,
      "useful_output_elements": 8192,
      "intermediate_l2_bytes": 0,
      "program_bytes": 128,
      "outputs_sha256": {f"ctx{i}": digest(i) for i in range(2)},
      "final_y_sha256": digest("Y"),
      "rvv_service": {"active_arithmetic_by_wave": {"ctx0": 8192, "ctx1": 8192}},
    }
    pins = {f"passive/{f.name}": sha(f) for f in dest.iterdir()}
    report = {
      **scope,
      **label,
      "schema": "cn_rvv_diagnostic/v1",
      "run": run,
      "case": "dual",
      "temperature": "cold",
      "inputs_sha256": digest(subject),
      "waits": {"measured": measured},
      "bridge": {"measured": measured},
      "work": {"workload": work, "evidence_sha256": pins, "supply": {"run": run}},
    }
    rows[trial] = session, report, dest
  return rows


def test_interaction_keeps_peer_regressions_and_excludes_queue_and_tail(tmp_path: Path) -> None:
  result = compare_trials(_dual_controls(tmp_path))
  assert result["primary"] == {"R": 100, "H": 105, "G": 80, "HG": 85}
  assert result["contrasts"] == {"H-R": 5, "G-R": -20, "HG-R": -15, "HG-H-G+R": 0}
  assert result["owners"]["0"]["contrasts"]["HG-H-G+R"] == -15
  assert result["owners"]["1"]["ack_from_first_commit"]["HG"] == 85
  assert result["owners"]["1"]["span"]["HG"] == 82
  assert result["trials"]["HG"]["tail"] == 3
  assert result["enqueue_through_ack"]["HG"] == 89


def test_lsu_controls_keep_the_first_commit_and_cannot_replace_the_ordered_trial(tmp_path: Path) -> None:
  rows = _dual_controls(tmp_path, "J")
  with pytest.raises(CaptureError, match="input_error: expected only"):
    compare_trials(rows)
  result = compare_trials(rows, lsu=True)
  assert result["primary"] == {"R": 100, "J": 105, "G": 80, "JG": 85}
  assert result["contrasts"] == {"J-R": 5, "G-R": -20, "JG-R": -15, "JG-J-G+R": 0}
  peer = result["owners"]["1"]
  assert (peer["ack_from_first_commit"]["JG"], peer["span"]["JG"]) == (85, 82)
  assert result["owners"]["0"]["contrasts"]["JG-J-G+R"] == -15
  del rows["J"]
  with pytest.raises(CaptureError, match="INCOMPLETE: missing RVV trial"):
    compare_trials(rows, lsu=True)


@pytest.mark.parametrize("change", ["flags", "retired_value", "owner", "tail"])
def test_interaction_rejects_wrong_owner_evidence_even_after_rehash(tmp_path: Path, change: str) -> None:
  rows = _dual_controls(tmp_path)
  _, report, dest = rows["HG"]
  if change == "flags":
    report["work"]["workload"]["architectural_flags"][0]["rvv"] = 5
  elif change == "owner":
    report["waits"]["measured"]["1"]["ctx_generation"] += 1
  elif change == "tail":
    path = dest / "boundary.json"
    journal = json_object(path)
    journal["messages"][0]["edge"] = report["work"]["workload"]["admission_edge"]
    path.write_text(json.dumps(journal))
  else:
    path = dest / "retirements.jsonl"
    records = [json.loads(line) for line in path.read_text().splitlines()]
    records[-1]["words"][7] ^= 1
    path.write_text("".join(json.dumps(r) + "\n" for r in records))
  for path in dest.iterdir():
    report["work"]["evidence_sha256"][f"passive/{path.name}"] = sha(path)
  with pytest.raises(CaptureError, match="FAIL:"):
    compare_trials(rows)


if __name__ == "__main__":
  sys.exit(main())
