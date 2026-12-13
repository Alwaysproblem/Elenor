"""AT-02: independent, read-only N3 two-program grading, shared by launch and replay."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from hardware.coral_nexus.verification.checkers import cu_regrade as replay
from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError, fail, read_pair, uint
from hardware.coral_nexus.verification.checkers.cu_multi_check import check_multi
from pipeline_validator.cosim.cu_asymmetric import AsymmetricLaunch, AsymmetricSchedule, H
from pipeline_validator.cosim.cu_capture import file_sha256
from pipeline_validator.cosim.cu_tasks import check_task_events
from pipeline_validator.cosim.run import CosimInputError
from pipeline_validator.package import PackageError


@contextmanager
def _capture_errors(path: Path) -> Iterator[None]:
  try:
    yield
  except CaptureError:
    raise
  except (CosimInputError, PackageError) as exc:
    raise CaptureError("input_error", f"{path}: {exc}") from exc
  except (OSError, KeyError, IndexError, AttributeError, TypeError, ValueError, StopIteration) as exc:
    raise CaptureError("INCOMPLETE", f"{path}: missing or malformed asymmetric evidence: {exc}") from exc


def _success(launch: AsymmetricLaunch, dest: Path, name: str) -> dict:
  normal, passive = dest / "normal", dest / "passive"
  for run in (normal, passive):
    if not replay.same_json(replay._extract_identity(run / "manifest.json"), launch.identity):
      raise CaptureError("input_error", f"{run}: identity differs from independently resolved launch")
  services = replay._read_json_object(passive / "services.json")
  if not replay.same_json(services, replay._read_json_object(normal / "services.json")):
    fail("passive observation changed the asymmetric service transcript")
  rows, window = read_pair(normal, passive, instances=3)
  status = window["status"]["0"]
  pending = (
    "accepted_but_unreturned_credit",
    "staged_pending",
    "message_seq_gap_seen",
    "proto_err",
    "fatal_code",
  )
  if (
    services["residual_pending"] != []
    or services["unclosed"] != []
    or any(uint(status, k) for k in pending)
    or not uint(status, "setup_total")
    or uint(status, "setup_committed") != status["setup_total"]
  ):
    raise CaptureError("INCOMPLETE", f"{dest}: unclosed services, link credit or native endpoint")
  if services["faults"] != [] or uint(services, "cycles") != uint(window, "group_end_cycle"):
    fail("fault or service window mismatch on successful asymmetric launch")
  replay.check_delay_services(launch.inject, services)
  expected = sum(sum(audit["effective_forms"].values()) for audit in launch.progress.values())
  if uint(services, "retirements") != expected or uint(status, "retire_records") != expected:
    fail("retirement count differs from the admitted ELF programs")
  replay.check_admissions(
    launch.program, tuple(launch.cases), window, services, multi=True, programs=launch.programs
  )
  admissions = {(a["owner"]["ctx_slot"], a["owner"]["ctx_generation"]): a for a in window["admissions"]}
  check_task_events(services["task_events"], admissions)
  witnesses = check_multi(
    rows,
    window,
    instances=3,
    asymmetric=name,
    kernels=launch.kernels,
    programs=launch.programs,
    progress=launch.progress,
    cases=launch.cases,
    external=services["requests"],
    retirements=passive / "retirements.jsonl",
    injection=launch.inject or None,
  )
  if witnesses["asymmetric"]["retirement_identity_sha256"] != services["retirement_identity_sha256"]:
    fail("asymmetric retirement identity differs from the native journal")
  return witnesses


def grade_case(launch: AsymmetricLaunch, dest: Path, *, name: str, base: dict | None) -> dict:
  """Grade one fresh pair. Controls consume the independently graded dual/base witnesses."""
  with _capture_errors(dest):
    replay._check_case_directory(dest)
    plan = launch.identity["scenario"]
    if (
      plan["name"] != name
      or not replay.same_json(plan["pins"], tuple(launch.cases))
      or not replay.same_json(plan["inject"], launch.inject)
    ):
      fail("asymmetric launch differs from its ordered plan")
    if name in ("cancel0", "cancel1"):
      from hardware.coral_nexus.verification.checkers.cu_terminals_check import regrade_asymmetric_cancel

      return regrade_asymmetric_cancel(launch, dest)
    if name == "base":
      if launch.inject != {}:
        fail("unexpected asymmetric baseline stimulus")
      return _success(launch, dest, name)
    if name not in ("hold", "reversed") or plan["mode"] != "dual":
      raise CaptureError("input_error", f"unscheduled asymmetric control {name!r}")
    if base is None:
      raise CaptureError("INCOMPLETE", "missing asymmetric dual/base witnesses")
    expected = replay.quad_hold({"witnesses": base}) if name == "hold" else {}
    if not replay.same_json(launch.inject, expected):
      fail("control stimulus differs from the first accepted baseline drain")
    witnesses = _success(launch, dest, name)
    # Do not equate the two Tasks' program lengths or the global interleaving.
    for ctx, task in witnesses["tasks"].items():
      if task["retirement_identity_sha256"] != base["tasks"][ctx]["retirement_identity_sha256"]:
        fail(f"ctx{ctx}: architectural execution changed under asymmetric pressure")
    replay._compare_pool_control(base, witnesses, name, launch.inject)
    return witnesses


def regrade_plan(scenario: Path, out: Path, *, library: Path) -> dict:
  """Reconstruct every cold launch from its sealed sources; reports are comparison targets only."""
  with _capture_errors(out):
    schedule = AsymmetricSchedule(
      replay._read_scenario(scenario), scenario, H / "configs/cu_c2_n3.yaml", library
    )
    expected_manifest = schedule.manifest()
    manifest, published, report_sha, manifest_sha = replay._check_run_seal(
      out, manifest_keys=frozenset(expected_manifest)
    )
    if expected_manifest["library_sha256"] != file_sha256(library) or not replay.same_json(
      manifest, expected_manifest
    ):
      raise CaptureError("input_error", f"{out}: manifest differs from resolved releases or library")
    if set(published) != {"verdict", "runs"}:
      raise CaptureError("input_error", f"{out}: unexpected run report fields")
    variants = tuple(schedule.variants())
    replay._check_run_members(out, published, [f"{mode}/{name}" for mode, name in variants])
    cases = {}
    base = None
    for mode, name in variants:
      key = f"{mode}/{name}"
      dest = out / key
      launch = schedule.compile(mode, name, base)
      report = replay._read_json_object(dest / "report.json")
      evidence = replay._check_evidence_files(dest)
      replay._check_published_digests(report, dest / "report.json", dest, evidence)
      witnesses = grade_case(launch, dest, name=name, base=base)
      if key == "dual/base":
        base = witnesses
      services = replay._read_json_object(dest / "passive/services.json")
      window = replay._read_json_object(dest / "passive/window.json")
      result = {
        "verdict": "PASS",
        "witnesses": witnesses,
        "inject": launch.inject,
        "edges_sha256": evidence["passive/edges.jsonl"],
        "evidence_sha256": evidence,
        **{k: services[k] for k in ("retirements", "retirement_identity_sha256", "cycles", "withheld")},
        **{k: window[k] for k in ("outputs", "flags", "admissions")},
      }
      if not replay.same_json(report, result) or not replay.same_json(published["runs"][key], result):
        fail(f"{key}: published result differs from the recomputed asymmetric capture")
      cases[key] = result
    return {
      "schema": replay.REGRADE_SCHEMA,
      "verdict": "PASS",
      "target": schedule.target["name"],
      "instances": schedule.instances,
      "cases": cases,
      "report_sha256": report_sha,
      "manifest_sha256": manifest_sha,
    }
