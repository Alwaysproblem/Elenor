"""Independent CU gate v2: authority, full enrollment, raw identities, functional replay, then E3.

Only measurements from a single externally witnessed launch are eligible. There is no code path
from an index-supplied score, row status or previously published report to a positive verdict.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from hardware.coral_nexus.scripts.lib.cu_validation_cases import WORKLOAD_SUITES
from hardware.coral_nexus.verification.checkers import (
  cu_gate_functional_v2 as functional,
  cu_gate_metrics_v2 as metrics,
  cu_gate_peak_v2 as peaks,
  cu_gate_review_v2 as review,
  cu_gate_samples_v2 as samples,
  cu_gate_subject_v2 as subject,
  cu_regrade,
)
from hardware.coral_nexus.verification.checkers.cu_ablation_check import grade_ablation_suite
from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError, fail
from hardware.coral_nexus.verification.checkers.cu_gate_files_v2 import digest, fields, hex_id, resolve
from hardware.coral_nexus.verification.checkers.cu_workload_run import PreparedRow
from hardware.coral_nexus.verification.checkers.cu_workloads_check import grade_suite
from hardware.coral_nexus.verification.contracts import (
  cu_perf_observation_v2 as obs,
  cu_perf_work_v2 as work,
)
from hardware.coral_nexus.verification.contracts.cu_perf_observation_v1 import ObservationError
from pipeline_validator.cosim.cu_exec_abi import CuExecError
from pipeline_validator.cosim.run import CosimInputError
from pipeline_validator.package import PackageError

_OUTPUT = "cn_cu_gates/v2"
_PRIORITY = ("PASS", "INCOMPLETE", "FAIL", "input_error")


@dataclass(slots=True)
class _Audit:
  rows: dict[samples.Key, dict] = field(default_factory=dict)
  issues: list[dict] = field(default_factory=list)
  receipts: dict[str, Any] = field(default_factory=dict)

  def record(self, verdict: str, reason: str, key: samples.Key | None = None) -> None:
    if verdict not in _PRIORITY[1:]:
      raise ValueError(f"invalid gate error {verdict}")
    issue = {"verdict": verdict, "reason": reason}
    if key is not None:
      self.rows[key].update(issue)
      issue.update(samples.coordinates(key))
    self.issues.append(issue)

  def finish(self, score: dict | None = None) -> dict:
    verdict = max((v["verdict"] for v in self.issues), key=_PRIORITY.index, default="PASS")
    result = {
      "schema": _OUTPUT,
      "verdict": verdict,
      "e3": "NOT_EVALUATED",
      "threshold_evaluated": False,
      "required_rows": list(metrics.ROW_IDS),
      "required_pairs": len(metrics.ROW_IDS) * 6,
      "rows": list(self.rows.values()),
      "errors": self.issues,
      **self.receipts,
    }
    if score is None and not self.issues:
      raise CaptureError("INCOMPLETE", "missing reconstructed comparison result")
    if score is not None:
      if (
        self.issues
        or len(self.rows) != result["required_pairs"]
        or any(row["verdict"] != "PASS" for row in self.rows.values())
      ):
        raise CaptureError("INCOMPLETE", "cannot score an ineligible batch")
      result.update(verdict=score["verdict"], e3=score["e3"], threshold_evaluated=True, performance=score)
    return result


def _roster(audit: _Audit, root: Path, index: dict, approval: review.Approval) -> samples.Roster:
  keys = samples.required()
  audit.rows = {
    key: {**samples.coordinates(key), "verdict": "INCOMPLETE", "state": "not_replayed"} for key in keys
  }
  roster = samples.enroll(root, index, approval, keys)
  for key, row in audit.rows.items():
    row.update(roster.planned[key])
    observed = roster.supplied.get(key)
    if observed is None:
      audit.record("INCOMPLETE", "missing required sample", key)
      continue
    status = observed["status"]
    row["state"] = status
    if status != "captured":
      audit.record(
        "FAIL" if status == "failed" else "INCOMPLETE", f"failed or unfinished attempt: {status}", key
      )
  return roster


def _pair_facts(report: dict) -> dict:
  # The detailed verdict can always be reconstructed from the pinned raw members. Surface the
  # actual endpoints and per-owner service facts, not a ratio copied from the submitted tree.
  fields = (
    "admission_edge",
    "final_l2_ack_edge",
    "task_window_edges",
    "enqueue_through_ack",
    "steady_window",
    "group_cycles",
    "total_tasks",
    "useful_macs",
    "useful_output_elements",
    "final_y_sha256",
    "l2_read_bytes",
    "l2_write_bytes",
    "program_bytes",
    "intermediate_l2_bytes",
    "wave_windows",
    "partition",
    "intervals",
    "cross_block_counts",
    "witnesses",
    "instance_activity_histogram",
  )
  result = {k: report[k] for k in fields if k in report}
  if "vme_edges" in report:
    result["vme"] = {k: v for k, v in report["vme_edges"].items() if k != "blocks"}
  if "rvv_service" in report:
    result["rvv"] = {k: v for k, v in report["rvv_service"].items() if k != "including_priming"}
  if "operands" in report:
    result["operand_stalls"] = report["operands"]["stalls"]
  if "prefetch" in report:
    result["measured_frame_overlap"] = report["prefetch"]["measured_overlap_edges"]
  return result


def _calibrations(
  root: Path, approval: review.Approval, roster: samples.Roster, study: subject.Study
) -> dict[work.Target, tuple[work.Window, ...]]:
  token = fields(roster.enrollment["calibration"], {"path", "sha256"}, "calibration reference")
  document = review._document(resolve(root, token["path"]), hex_id(token["sha256"], "calibration digest"))
  if not isinstance(document, dict):
    raise CaptureError("input_error", "invalid calibration record")
  subject._same(subject.artifact(approval, "peak_evidence"), peaks.recipe(document), "calibration recipe")
  if document["batch"] in roster.nonces:
    raise CaptureError("input_error", "candidate session reused for calibration")
  targets = {peaks.target_for(item) for item in study.prepared.values() if item.row.cu}
  qualified = peaks.calibrations(root, document, targets)
  if peaks.calibration_nonces(root, document) & (roster.nonces | {document["batch"]}):
    raise CaptureError("input_error", "calibration nonce reused as measurement or functional session")
  return qualified


def _functional(root: Path, index: dict, approval: review.Approval, roster: samples.Roster) -> dict:
  enrollment = roster.enrollment
  result = functional.regrade(
    root,
    approval.batch,
    approval.subject_sha256,
    approval.registration_sha256,
    approval.launch_nonce,
    enrollment["functional"],
    index["functional"],
  )
  tree = enrollment["inventory"]["tree_sha256"]
  builds = enrollment["inventory"]["builds"]
  for name, row in result["rows"].items():
    if row["verdict"] != "PASS":
      continue
    provider = "cu_exec_r5_n3" if name == "quota_r5" else row["target"]
    if row["work_tree_digest"] != tree or (
      provider != "cu_c2_n4" and builds.get(provider) != row["build_sha256"]
    ):
      raise CaptureError("input_error", f"{name}: substituted functional provider or materialization")
  if result["verdict"] == "PASS":
    floor = functional.requirements()
    if result["rows"].keys() != floor["rows"].keys() or result["at"] != dict.fromkeys(floor["at"], "PASS"):
      raise CaptureError("INCOMPLETE", "missing or failed AT prerequisite")
  return result


def _controls(reports: dict[samples.Key, dict], study: subject.Study) -> None:
  """Recheck cross-row obligations on the same repetition, never a best-of population."""
  for temp in ("cold", "warm"):
    for rep in (1, 2, 3):
      for suite in (*WORKLOAD_SUITES, "ablation"):
        plan = []
        evidence = {}
        for (key, t), item in study.prepared.items():
          if t == temp and key.startswith(suite + "/") and item.row.variant != "D":
            plan.append(item.row)
            evidence[item.row.name] = reports[key, t, rep]
        if suite == "ablation":
          grade_ablation_suite(tuple(plan), evidence)
        else:
          grade_suite(tuple(plan), evidence)
      for variant in ("C", "D"):
        left, right, dual = (
          reports[f"dual_contention/{variant}_{m}", temp, rep] for m in ("ctx0", "ctx1", "dual")
        )
        if dual["outputs_sha256"] != left["outputs_sha256"] | right["outputs_sha256"]:
          fail("different dual and solo private outputs")
        solo, both = (reports[f"rvv_steady/{variant}_{m}", temp, rep] for m in ("single", "dual"))
        if solo["outputs_sha256"]["ctx0"] != both["outputs_sha256"]["ctx0"]:
          fail("RVV owner output changed with contention")


def _score(
  root: Path,
  index: dict,
  audit: _Audit,
  approval: review.Approval,
  roster: samples.Roster,
  study: subject.Study,
) -> dict | None:
  locations: dict[samples.Key, tuple[PreparedRow, Path]] = {}
  seen: set[tuple[int, int]] = set()
  for key in audit.rows:
    name, temp, _ = key
    try:
      item = samples.bind_trial(study.prepared[name, temp], approval, roster.planned[key])
      path = samples.preflight(root, item, key, roster.supplied[key], seen)
      locations[key] = item, path
      audit.rows[key]["state"] = "identified"
    except CaptureError as exc:
      audit.record(exc.verdict, str(exc), key)
  if audit.issues:
    return None
  prerequisites = _functional(root, index, approval, roster)
  audit.receipts["functional"] = prerequisites
  if prerequisites["verdict"] != "PASS":
    audit.record(prerequisites["verdict"], "functional prerequisites did not pass")
  reconstructed: dict[samples.Key, dict] = {}
  trials = []
  for key, (item, path) in locations.items():
    name, temp, rep = key
    try:
      report = cu_regrade.regrade_workload_pair(item, path, ablation=name.startswith("ablation/"))
      samples.check_charges(item, path, report)
      conditions = subject.control(item, report)
      trial = obs.Sample(
        approval.batch,
        approval.registration_sha256,
        name,
        temp,
        rep,
        report["runs"]["normal"],
        report["runs"]["passive"],
        conditions,
        report["task_window_edges"],
        report["enqueue_through_ack"],
        report["verdict"],
      )
      if trial.functional != "PASS":
        fail("functional reader did not accept this sample")
      audit.rows[key].update(
        verdict="PASS",
        state="regraded",
        facts=_pair_facts(report),
        evidence_sha256=digest(roster.supplied[key]["members"]),
      )
      trials.append(trial)
      reconstructed[key] = report
    except CaptureError as exc:
      audit.record(exc.verdict, str(exc), key)
    except (CosimInputError, CuExecError, PackageError, yaml.YAMLError) as exc:
      audit.record("input_error", str(exc), key)
    except (KeyError, IndexError, ValueError, TypeError, OSError, StopIteration) as exc:
      audit.record("INCOMPLETE", f"malformed paired evidence: {exc}", key)
  if audit.issues:
    return None
  _controls(reconstructed, study)
  calibration = _calibrations(root, approval, roster, study)
  utilization = {}
  for key, (item, path) in locations.items():
    if not item.row.cu:
      continue
    try:
      target = peaks.target_for(item)
      utilization[key] = peaks.measure(item, path, reconstructed[key], calibration[target])
    except CaptureError as exc:
      audit.record(exc.verdict, str(exc), key)
  if audit.issues:
    return None
  return metrics.judge(
    batch=approval.batch,
    registration_sha256=approval.registration_sha256,
    rows=study.controls,
    samples=trials,
    thresholds=approval.thresholds,
    utilization=utilization,
    functional=prerequisites["verdict"],
  )


def evaluate_measurement(index_path: Path, index: dict) -> dict:
  """Only an independent, previously authorized, complete measurement may return an E3 decision."""
  audit = _Audit()
  try:
    if not __debug__ or index_path.is_symlink():
      raise CaptureError("input_error", "verified regular index and full Python invariant checks required")
    root = index_path.resolve().parent
    approval = review.authenticate(root, index)
    audit.receipts.update(
      batch=approval.batch,
      subject_sha256=approval.subject_sha256,
      registration_sha256=approval.registration_sha256,
      launch_nonce=approval.launch_nonce,
      enrollment_sha256=approval.enrollment_sha256,
      close_sha256=approval.evidence_sha256,
    )
    roster = _roster(audit, root, index, approval)
    if audit.issues:
      return audit.finish()
    study = subject.prepare_study(root, approval, roster.enrollment["inventory"])
    score = _score(root, index, audit, approval, roster, study)
    return audit.finish(score)
  except CaptureError as exc:
    audit.record(exc.verdict, str(exc))
  except ObservationError as exc:
    audit.record(exc.code if exc.code in _PRIORITY[1:] else "INCOMPLETE", exc.detail)
  except (CosimInputError, CuExecError, PackageError, yaml.YAMLError) as exc:
    audit.record("input_error", str(exc))
  except OSError as exc:
    audit.record("INCOMPLETE", f"missing evidence: {exc}")
  except (KeyError, IndexError, TypeError, ValueError, StopIteration, RecursionError) as exc:
    audit.record("input_error", f"invalid measurement structure: {exc}")
  return audit.finish()
