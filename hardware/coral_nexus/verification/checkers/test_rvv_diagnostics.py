"""Capture or regrade an optimized W7 control with pre-arbiter and vector-bus diagnostics."""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import replace
from pathlib import Path
from uuid import uuid4

import yaml

from hardware.coral_nexus.verification.checkers import cu_fused3_check as fused
from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError, fail
from hardware.coral_nexus.verification.checkers.cu_gate_files_v2 import (
  digest,
  hex_id,
  json_object,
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
from hardware.coral_nexus.verification.checkers.rvv_service_check import grade_supply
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
  # G leaves the ordered issue exception off, so only H reads the v2 wait stream.
  waits = grade_waits(wait, passive, workload, run=run, last_edge=last, trial="H" if trial == "H" else "R")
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


def _execute(args: argparse.Namespace) -> dict:
  if not __debug__:
    raise CaptureError("input_error", "independent replay requires assertions")
  folder = args.out
  if args.describe:
    if folder or args.inputs_sha256:
      raise CaptureError("input_error", "inspection does not capture or replay")
  elif not folder or not args.inputs_sha256:
    raise CaptureError("input_error", "require --out and the independent --inputs-sha256")
  warm = args.temperature == "warm"
  prior = _readback(folder, warm) if args.replay else None
  batch = hex_id(prior.get("batch"), "diagnostic batch", 32) if prior is not None else uuid4().hex
  item, subject = _prepare(args, batch)
  pin = digest(subject)
  if args.describe:
    return {"inputs_sha256": pin, "subject": subject}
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
  published = _publish(folder / "report.json", report, args.replay)
  return {
    **{k: report[k] for k in ("case", "temperature", "run", "verdict", "perf_verdict", "e3")},
    **({"trial": args.trial} if args.trial != "R" else {}),
    "inputs_sha256": pin,
    "report_sha256": published,
    "edges": report["work"]["workload"]["task_window_edges"],
  }


def main(argv: list[str] | None = None) -> int:
  parser = argparse.ArgumentParser(description=__doc__)
  mode = parser.add_mutually_exclusive_group()
  mode.add_argument("--describe", action="store_true")
  mode.add_argument("--replay", action="store_true")
  parser.add_argument("--case", choices=("V0", "V1", "single", "dual"), required=True)
  parser.add_argument(
    "--trial",
    choices=("R", "H", "G"),
    default="R",
    help="R: original; H: retiring vset; G: final-read publication",
  )
  parser.add_argument("--temperature", choices=("cold", "warm"), required=True)
  parser.add_argument("--inputs-sha256")
  parser.add_argument("--out", type=Path)
  for name in ("builds", "packages"):
    parser.add_argument(f"--{name}", type=Path, required=True)
  args = parser.parse_args(argv)
  try:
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


if __name__ == "__main__":
  sys.exit(main())
