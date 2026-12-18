"""Independent read-only regrader for Route A (A/B/C without D, facts_only, E3 = NOT_EVALUATED).

Never opens a simulator or trusts runner summaries. Requires an external provenance witness
outside the submitted archive, recomputes subject_sha256 from verified builds, and independently
recomputes all 222 A/B/C pairs, 24 functional rows (11 ATs), both 24-pair peak calibration
campaigns, strict G1/G1_cu cn_gate/v1 reports, and live v1/v2 formal contract guards.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from fractions import Fraction
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

import yaml

from hardware.coral_nexus.protocol import cu_freeze
from hardware.coral_nexus.scripts.lib import cu_validation_cases as val_cases
from hardware.coral_nexus.verification import cu_gates
from hardware.coral_nexus.verification.checkers import (
  cu_ablation_check as ablation,
  cu_gate_functional_v2 as functional,
  cu_gate_peak_v2 as peaks,
  cu_gate_samples_v2 as samples,
  cu_gate_subject_v2 as subject,
  cu_gate_v2 as gate_v2,
  cu_n1_pe_check as n1_pe_check,
  cu_peak_plan as peak_plan,
  cu_peak_run as peak_run,
  cu_regrade,
  cu_workloads_check as workloads,
)
from hardware.coral_nexus.verification.checkers.cu_abc_facts_plan import (
  DENSE_STEADY_ROWS,
  GRADER_VERSION,
  INDEX_SCHEMA,
  N3_ABLATION_ROWS,
  PREREG_SHA256,
  PROVENANCE_MODES,
  RECEIPT_SCHEMA,
  SERVICE_KEYS,
  W6_FUNCTIONAL_RELEASE_PATHS,
  AbcStudy,
  bind_abc_trial,
  compute_subject_sha256,
  expected_comparisons,
  expected_non_d_rows,
  load_prereg,
  prepare_abc_study,
  read_pinned_json,
  required_abc_files,
  scan_route_a_policy,
  verify_external_witness,
)
from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError, events, fail
from hardware.coral_nexus.verification.checkers.cu_gate_files_v2 import (
  digest,
  fields,
  hex_id,
  json_object,
  resolve,
  sha,
)
from hardware.coral_nexus.verification.checkers.cu_n1_pe_stream import n1_pe_bound
from hardware.coral_nexus.verification.checkers.cu_regrade import same_json
from hardware.coral_nexus.verification.checkers.cu_workload_run import PreparedRow
from hardware.coral_nexus.verification.checkers.cu_workloads_check import REPO_ROOT
from hardware.coral_nexus.verification.contracts import (
  cu_perf_observation_v2 as obs,
  cu_perf_work_v2 as work,
)
from hardware.coral_nexus.verification.contracts.cu_perf_observation_v1 import ObservationError
from hardware.coral_nexus.verification.gates import (  # type: ignore[attr-defined]
  G1_STAGE,
  GATE_SCHEMA,
  REQUIRED_G1_CHECKS,
)
from pipeline_validator.cosim.cu_exec_abi import CuExecError
from pipeline_validator.cosim.run import CosimInputError
from pipeline_validator.package import PackageError

_MODES = ("normal", "passive")
_TEMPS = ("cold", "warm")
_REPS = (1, 2, 3)
_VERDICT_ORDER = ("PASS", "INCOMPLETE", "FAIL", "input_error")
_EXIT_CODES = {"FAIL": 1, "INCOMPLETE": 2, "input_error": 3}


def _ratio_json(value: Fraction) -> dict[str, Any]:
  return {"rational": [value.numerator, value.denominator], "decimal": round(float(value), 6)}


def verify_services_json(pair_dir: Path) -> dict[str, dict[str, Any]]:
  """Enforce strict 9-key services.json contract on BOTH normal and passive runs."""
  out: dict[str, dict[str, Any]] = {}
  for mode in _MODES:
    path = pair_dir / mode / "services.json"
    svc = json_object(path)
    if set(svc.keys()) != SERVICE_KEYS:
      extra = sorted(set(svc.keys()) - SERVICE_KEYS)
      missing = sorted(SERVICE_KEYS - set(svc.keys()))
      raise CaptureError(
        "input_error", f"{mode}/services.json key mismatch (extra={extra}, missing={missing})"
      )
    if svc["faults"] or svc["residual_pending"] or svc["unclosed"]:
      fail(f"{mode}/services.json recorded faults, residual_pending or unclosed work")
    out[mode] = svc
  return out


def _validate_steady_span(
  target: work.Target,
  run: str,
  blocks: list[work.Block] | tuple[work.Block, ...],
  fires: tuple[work.Fire, ...],
  report: dict[str, Any],
) -> int:
  steady = report.get("steady_window")
  if not isinstance(steady, dict) or steady.get("block_ids") != list(range(4, 12)) or len(blocks) != 16:
    raise CaptureError("INCOMPLETE", "incomplete predeclared long-K interior window")
  bounds = {b["id"]: b for b in events(steady, "blocks")}
  if bounds.keys() != set(range(16)):
    raise CaptureError("INCOMPLETE", "incomplete long-K block boundaries")
  first_edge = min(bounds[i]["first_edge"] for i in steady["block_ids"])
  last_edge = max(bounds[i]["last_edge"] for i in steady["block_ids"])
  if steady["first_edge"] != first_edge or steady["last_edge"] != last_edge:
    fail("cropped long-K interior window")
  if last_edge - first_edge + 1 != steady["edges"]:
    fail("wrong long-K interior edge count")
  interior = tuple(blocks[i] for i in steady["block_ids"])
  routes = {block.route for block in interior}
  selected = tuple(f for f in fires if f.route in routes)
  span = work.Window(target, run, first_edge, last_edge, interior, selected)
  actual = work.count_work(span)
  total = sum(actual)
  if total != 524_288 or total != steady["useful_macs"]:
    fail(f"steady physical MACs {total} differ from expected 524288 / {steady['useful_macs']}")
  return total


def extract_physical_work(
  row_id: str, item: PreparedRow, pair_dir: Path, report: dict[str, Any]
) -> dict[str, Any]:
  """Extract verified physical work per row without ever calling measure_work or forging peak."""
  if item.row.variant == "A":
    return {"source": "legacy_unobservable_N/A"}
  if not item.row.cu:
    return {"source": "pure_rvv_no_matrix_work"}

  passive = pair_dir / "passive"
  if n1_pe_bound(item):
    whole = n1_pe_check.grade_n1_pe(item, pair_dir, report)
    masks: Counter[str] = Counter()
    useful_macs = 0
    for fire in whole.fires:
      if fire.mask is None:
        raise CaptureError("INCOMPLETE", f"{row_id}: missing N1 physical byte mask")
      masks[f"{fire.mask:016x}"] += 1
      useful_macs += fire.valid_lanes
    if useful_macs != report["useful_macs"]:
      fail(f"{row_id}: N1 physical MACs {useful_macs} != report {report['useful_macs']}")
    result: dict[str, Any] = {
      "source": "n1_pe_physical_masks",
      "by_instance": [useful_macs],
      "useful_macs": useful_macs,
      "strips": len(whole.fires),
      "mask_histogram": dict(sorted(masks.items())),
    }
    if row_id in DENSE_STEADY_ROWS:
      result["steady_useful_macs"] = _validate_steady_span(
        whole.target, whole.run, whole.blocks, whole.fires, report
      )
    return result

  target = peaks.target_for(item)
  window = json_object(passive / "window.json")
  manifest = json_object(passive / "manifest.json")
  run = sha(passive / "manifest.json")
  first, last = report["admission_edge"], report["final_l2_ack_edge"]

  if row_id in N3_ABLATION_ROWS:
    blocks, fires = peaks._masked(passive, report, window, target)
    actual = work.count_work(work.Window(target, run, first, last, tuple(blocks), fires))
    granted = int(report["granted_instance"])
    expected_tuple = tuple(int(report["m_valid_lanes"]) if i == granted else 0 for i in range(3))
    if actual != expected_tuple or sum(actual) != report["useful_macs"]:
      fail(f"{row_id}: N3 ablation physical MACs {actual} != expected {expected_tuple}")
    return {
      "source": "multi_vme_ablation_masked",
      "by_instance": list(actual),
      "useful_macs": sum(actual),
      "fires": len(fires),
      "granted_instance": granted,
    }

  blocks, fires = peaks._original(item, passive, report, window, manifest, target)
  actual = work.count_work(work.Window(target, run, first, last, tuple(blocks), fires))
  if len(actual) != target.instances or sum(actual) != report["useful_macs"]:
    fail(f"{row_id}: multi-VME physical MACs {actual} != report {report['useful_macs']}")
  multi: dict[str, Any] = {
    "source": "multi_vme_physical_masks",
    "by_instance": list(actual),
    "useful_macs": sum(actual),
    "fires": len(fires),
  }
  if row_id in DENSE_STEADY_ROWS:
    multi["steady_useful_macs"] = _validate_steady_span(target, run, blocks, fires, report)
  return multi


def _verify_pair_members(
  root: Path, rel: str, item: PreparedRow, members: dict[str, str], seen_inodes: set[tuple[int, int]]
) -> Path:
  required = required_abc_files(item)
  if members.keys() - required:
    raise CaptureError("input_error", f"{rel}: unexpected raw members {sorted(members.keys() - required)}")
  if missing := required - members.keys():
    raise CaptureError("INCOMPLETE", f"{rel}: missing raw members {sorted(missing)}")
  for name in sorted(required):
    path = resolve(root, f"{rel}/{name}")
    st = path.stat()
    inode = (st.st_dev, st.st_ino)
    if inode in seen_inodes:
      raise CaptureError("input_error", f"{rel}/{name}: aliased raw member across runs or campaigns")
    seen_inodes.add(inode)
    if sha(path) != hex_id(members[name], f"{rel}/{name} digest"):
      raise CaptureError("input_error", f"{rel}/{name}: raw member changed after close")
  base = root / rel
  for path in base.rglob("*"):
    if path.is_symlink() or (not path.is_dir() and path.relative_to(base).as_posix() not in members):
      if path.name == "incomplete.json":
        raise CaptureError("INCOMPLETE", f"{rel}: incomplete marker present")
      raise CaptureError("input_error", f"{rel}: unwitnessed or symlinked file in raw capture")
  return base


def _pair_telemetry(report: dict[str, Any], physical: dict[str, Any]) -> dict[str, Any]:
  keep = (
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
    "partition",
    "intervals",
    "cross_block_counts",
    "instance_activity_histogram",
    "multi_instance_mac_edges",
    "granted_instance",
  )
  out: dict[str, Any] = {k: report[k] for k in keep if k in report}
  if "vme_edges" in report:
    out["vme_edges"] = {k: v for k, v in report["vme_edges"].items() if k != "blocks"}
  if "rvv_service" in report:
    out["rvv_service"] = {k: v for k, v in report["rvv_service"].items() if k != "including_priming"}
  if "operands" in report:
    out["operand_stalls"] = report["operands"]["stalls"]
  if "prefetch" in report:
    out["measured_frame_overlap"] = report["prefetch"]["measured_overlap_edges"]
  out["physical"] = physical
  return out


def evaluate_comparisons(
  series: dict[tuple[str, str], obs.Series], active_comps: list[dict[str, str]]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
  """Compare every registered pair across cold/warm, retaining the union of task & enqueue regressions."""
  comparisons_out: list[dict[str, Any]] = []
  regressions_out: list[dict[str, Any]] = []
  for temp in _TEMPS:
    for pair in active_comps:
      base_s = series[pair["baseline"], temp]
      cand_s = series[pair["candidate"], temp]
      cmp = obs.compare(base_s, cand_s)
      task_reg = cmp.throughput_gain < 0 or cmp.latency_regression > 0
      enqueue_reg = cmp.queued_latency_regression > 0
      enqueue_only_reg = enqueue_reg and not task_reg
      is_regression = task_reg or enqueue_reg
      item_out = {
        "temperature": temp,
        "baseline": pair["baseline"],
        "candidate": pair["candidate"],
        "axis": pair["axis"],
        "baseline_median_edges": base_s.edges,
        "candidate_median_edges": cand_s.edges,
        "baseline_enqueue_median": base_s.enqueue_through_ack,
        "candidate_enqueue_median": cand_s.enqueue_through_ack,
        "throughput_gain": _ratio_json(cmp.throughput_gain),
        "latency_regression": _ratio_json(cmp.latency_regression),
        "enqueue_latency_regression": _ratio_json(cmp.queued_latency_regression),
        "task_window_regression": task_reg,
        "enqueue_window_regression": enqueue_reg,
        "enqueue_only_regression": enqueue_only_reg,
        "regression": is_regression,
      }
      comparisons_out.append(item_out)
      if is_regression:
        regressions_out.append(item_out)
  return comparisons_out, regressions_out


def aggregate_steady_and_contention(
  rows_telemetry: dict[tuple[str, str, int], dict[str, Any]], task_series: dict[tuple[str, str], obs.Series]
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
  """Compute exact rational steady-window medians/ratios and dual_contention ratios."""
  steady_summary: dict[str, dict[str, Any]] = {}
  for row_id in sorted(DENSE_STEADY_ROWS):
    steady_summary[row_id] = {}
    for temp in _TEMPS:
      edges_list = [int(rows_telemetry[row_id, temp, rep]["steady_window"]["edges"]) for rep in _REPS]
      med = sorted(edges_list)[1]
      steady_summary[row_id][temp] = {
        "edges_by_rep": edges_list,
        "median_edges": med,
        "useful_macs": 524_288,
        "throughput_macs_per_edge": _ratio_json(Fraction(524_288, med)),
      }

  contention_summary: dict[str, dict[str, Any]] = {}
  for variant in ("A", "B", "pool_control", "C"):
    contention_summary[variant] = {}
    for temp in _TEMPS:
      c0 = task_series[f"dual_contention/{variant}_ctx0", temp].edges
      c1 = task_series[f"dual_contention/{variant}_ctx1", temp].edges
      dual = task_series[f"dual_contention/{variant}_dual", temp].edges
      ratio = Fraction(dual, c0 + c1)
      contention_summary[variant][temp] = {
        "ctx0_median_edges": c0,
        "ctx1_median_edges": c1,
        "dual_median_edges": dual,
        "dual_over_solo_sum": _ratio_json(ratio),
      }
  return steady_summary, contention_summary


def grade_measurements(
  root: Path,
  study: AbcStudy,
  batch: str,
  prereg_sha256: str,
  submitted_samples: list[dict[str, Any]],
  enrolled_measurements: dict[tuple[str, str, int], tuple[str, str]],
  seen_inodes: set[tuple[int, int]],
  seen_nonces: set[str],
  *,
  provenance: str,
  enrollment_sha256: str,
  launch_nonce: str,
  subject_sha256: str,
  session_nonces: set[str] | None = None,
) -> dict[str, Any]:
  """Independently regrade all 37 x 6 = 222 A/B/C normal/passive pairs against external enrollment."""
  if provenance not in PROVENANCE_MODES:
    raise CaptureError("input_error", f"invalid measurement provenance: {provenance!r}")
  expected_keys = [(r, t, rep) for r in expected_non_d_rows() for t in _TEMPS for rep in _REPS]
  if not isinstance(enrolled_measurements, dict) or set(enrolled_measurements) != set(expected_keys):
    raise CaptureError("input_error", "external measurement enrollment differs from 222-pair denominator")
  if not isinstance(submitted_samples, list):
    raise CaptureError("input_error", "submitted measurement samples must be a list")

  by_key: dict[tuple[str, str, int], dict[str, Any]] = {}
  for entry in submitted_samples:
    fields(
      entry,
      {"row", "temperature", "repetition", "normal_run", "passive_run", "status", "members"},
      "measurement sample",
    )
    key = (entry["row"], entry["temperature"], entry["repetition"])
    if (
      not isinstance(key[0], str)
      or key[1] not in _TEMPS
      or type(key[2]) is not int
      or key[2] not in _REPS
      or key not in set(expected_keys)
      or key in by_key
    ):
      raise CaptureError("input_error", f"unexpected or duplicate measurement key: {key}")
    if entry["status"] != "captured":
      verdict = "FAIL" if entry["status"] == "failed" else "INCOMPLETE"
      raise CaptureError(verdict, f"non-captured sample {key}: {entry['status']}")
    by_key[key] = entry
  if set(by_key) != set(expected_keys):
    missing = sorted(set(expected_keys) - set(by_key))
    raise CaptureError("INCOMPLETE", f"missing required measurement pairs ({len(missing)}): {missing[:5]}")

  reconstructed: dict[tuple[str, str, int], dict[str, Any]] = {}
  telemetry: dict[tuple[str, str, int], dict[str, Any]] = {}
  obs_samples: list[obs.Sample] = []

  for key in expected_keys:
    row_id, temp, rep = key
    record = by_key[key]
    normal_nonce = hex_id(record["normal_run"], f"{key} normal_run", 32)
    passive_nonce = hex_id(record["passive_run"], f"{key} passive_run", 32)
    expected_pair = enrolled_measurements[key]
    if (normal_nonce, passive_nonce) != expected_pair:
      raise CaptureError(
        "input_error",
        f"{key}: submitted nonces {(normal_nonce, passive_nonce)} differ from external enrollment",
      )
    for nonce in (normal_nonce, passive_nonce):
      if nonce in seen_nonces:
        raise CaptureError("input_error", f"reused session nonce in {key}: {nonce}")
      seen_nonces.add(nonce)
      if session_nonces is not None:
        session_nonces.add(nonce)

    if provenance == "pre_launch_witnessed":
      bound = bind_abc_trial(
        study.items[row_id, temp],
        prereg_sha256,
        rep,
        enrollment_sha256=enrollment_sha256,
        launch_nonce=launch_nonce,
        subject_sha256=subject_sha256,
      )
    else:
      bound = bind_abc_trial(study.items[row_id, temp], prereg_sha256, rep)

    rel = f"measurements/{row_id}/{temp}/{rep}"
    pair_dir = _verify_pair_members(root, rel, bound, record["members"], seen_inodes)

    prev_adm = None
    for mode, nonce in (("normal", normal_nonce), ("passive", passive_nonce)):
      manifest = json_object(pair_dir / mode / "manifest.json")
      admissions = manifest.get("admissions")
      if not isinstance(admissions, list) or not admissions:
        raise CaptureError("INCOMPLETE", f"{rel}/{mode}: missing admission evidence")
      if manifest.get("threshold_registration_sha256") is not None or "measurement" in manifest:
        raise CaptureError("input_error", f"{rel}/{mode}: forbidden threshold or measurement stamp")
      expected_manifest = bound.identity | {"mode": mode, "nonce": nonce, "admissions": admissions}
      if not same_json(manifest, expected_manifest):
        raise CaptureError("input_error", f"{rel}/{mode}: manifest identity mismatch")
      if prev_adm is not None and not same_json(prev_adm, admissions):
        raise CaptureError("input_error", f"{rel}: normal/passive admission mismatch")
      prev_adm = admissions

    verify_services_json(pair_dir)
    is_ablation = row_id.startswith("ablation/")
    report = cu_regrade.regrade_workload_pair(bound, pair_dir, ablation=is_ablation)
    samples.check_charges(bound, pair_dir, report)
    conditions = subject.control(bound, report)
    if (
      report["verdict"] != "PASS"
      or report.get("e3") != "NOT_EVALUATED"
      or report.get("threshold_evaluated")
    ):
      fail(f"{rel}: pair report did not pass facts_only functional replay")
    physical = extract_physical_work(row_id, bound, pair_dir, report)
    reconstructed[key] = report
    telemetry[key] = _pair_telemetry(report, physical)
    obs_samples.append(
      obs.Sample(
        batch=batch,
        registration_sha256=prereg_sha256,
        row=row_id,
        temperature=temp,
        repetition=rep,
        normal_run=normal_nonce,
        passive_run=passive_nonce,
        observed=conditions,
        edges=int(report["task_window_edges"]),
        enqueue_through_ack=int(report["enqueue_through_ack"]),
        functional="PASS",
      )
    )

  for temp in _TEMPS:
    for rep in _REPS:
      for suite in (*val_cases.WORKLOAD_SUITES, "ablation"):
        plan = []
        evidence = {}
        for (row_id, t), item in study.items.items():
          if t == temp and row_id.startswith(suite + "/"):
            plan.append(item.row)
            evidence[item.row.name] = reconstructed[row_id, temp, rep]
        if suite == "ablation":
          ablation.grade_ablation_suite(tuple(plan), evidence)
        else:
          workloads.grade_suite(tuple(plan), evidence)
      left, right, dual = (
        reconstructed[f"dual_contention/C_{m}", temp, rep] for m in ("ctx0", "ctx1", "dual")
      )
      if dual["outputs_sha256"] != left["outputs_sha256"] | right["outputs_sha256"]:
        fail(f"dual_contention/C ({temp}, rep={rep}): dual and solo outputs differ")
      solo, both = (reconstructed[f"rvv_steady/C_{m}", temp, rep] for m in ("single", "dual"))
      if solo["outputs_sha256"]["ctx0"] != both["outputs_sha256"]["ctx0"]:
        fail(f"rvv_steady/C ({temp}, rep={rep}): ctx0 output changed under contention")

  series = obs.summarize(batch, prereg_sha256, study.controls, obs_samples)
  active_comps, suspended_comps = expected_comparisons()
  comparisons_out, regressions_out = evaluate_comparisons(series, active_comps)

  rows_summary: dict[str, dict[str, Any]] = {}
  for row_id in expected_non_d_rows():
    rows_summary[row_id] = {}
    for temp in _TEMPS:
      s = series[row_id, temp]
      rows_summary[row_id][temp] = {
        "task_edges_by_rep": [telemetry[row_id, temp, rep]["task_window_edges"] for rep in _REPS],
        "task_median_edges": s.edges,
        "enqueue_by_rep": [telemetry[row_id, temp, rep]["enqueue_through_ack"] for rep in _REPS],
        "enqueue_median_edges": s.enqueue_through_ack,
        "work": study.controls[row_id].work,
        "throughput_per_edge": _ratio_json(s.throughput),
        "reps": {str(rep): telemetry[row_id, temp, rep] for rep in _REPS},
      }

  steady_summary, contention_summary = aggregate_steady_and_contention(telemetry, series)
  return {
    "verdict": "PASS",
    "active_rows_count": len(expected_non_d_rows()),
    "suspended_d_rows_count": 6,
    "pairs_verified": len(expected_keys),
    "comparisons_count": len(comparisons_out),
    "suspended_d_comparisons_count": len(suspended_comps),
    "task_window_regressions_count": sum(1 for c in comparisons_out if c["task_window_regression"]),
    "enqueue_window_regressions_count": sum(1 for c in comparisons_out if c["enqueue_window_regression"]),
    "enqueue_only_regressions_count": sum(1 for c in comparisons_out if c["enqueue_only_regression"]),
    "rows": rows_summary,
    "comparisons": comparisons_out,
    "regressions_retained": regressions_out,
    "steady_windows": steady_summary,
    "dual_contention": contention_summary,
  }


def grade_functional_section(
  root: Path,
  batch: str,
  subject_sha256: str,
  prereg_sha256: str,
  launch_nonce: str,
  enrolled_functional: dict[str, Any],
  submitted_functional: dict[str, Any],
  unified_tree_sha256: str,
  builds_meta: dict[str, dict[str, Any]],
  w6_release_pins: dict[str, str],
  seen_inodes: set[tuple[int, int]],
  seen_nonces: set[str],
  *,
  index_enrollment: dict[str, Any] | None = None,
  session_nonces: set[str] | None = None,
) -> dict[str, Any]:
  """Independently regrade all 24 functional rows (11 ATs) on the unified build tree."""
  expected_subject = compute_subject_sha256(unified_tree_sha256, builds_meta)
  if hex_id(subject_sha256, "functional subject_sha256") != expected_subject:
    raise CaptureError(
      "input_error",
      f"functional subject_sha256 {subject_sha256} differs from recomputed {expected_subject}",
    )
  if not isinstance(enrolled_functional, dict) or not isinstance(submitted_functional, dict):
    raise CaptureError("input_error", "functional enrollment and submission must be objects")
  if index_enrollment is not None and not same_json(index_enrollment, enrolled_functional):
    raise CaptureError("input_error", "index functional enrollment differs from external witness")

  result = functional.regrade(
    root, batch, expected_subject, prereg_sha256, launch_nonce, enrolled_functional, submitted_functional
  )
  floor = functional.requirements()
  rows_map = result.get("rows")
  at_map = result.get("at")
  if not isinstance(rows_map, dict) or not isinstance(at_map, dict):
    raise CaptureError("input_error", "functional.regrade returned malformed rows/at mapping")

  def _norm_verdict(val: object) -> str:
    return val if isinstance(val, str) and val in _VERDICT_ORDER else "input_error"

  all_verdicts = [_norm_verdict(result.get("verdict"))]
  all_verdicts.extend(
    _norm_verdict(row.get("verdict") if isinstance(row, dict) else None) for row in rows_map.values()
  )
  all_verdicts.extend(_norm_verdict(val) for val in at_map.values())
  worst = max(all_verdicts, key=_VERDICT_ORDER.index)

  if result.get("verdict") != "PASS":
    bad_rows = [k for k, v in rows_map.items() if not isinstance(v, dict) or v.get("verdict") != "PASS"]
    raise CaptureError(
      worst, f"functional matrix {worst} on rows {bad_rows[:6]}: {result.get('errors', [])[:4]}"
    )
  if set(rows_map) != set(floor["rows"]):
    extra = sorted(set(rows_map) - set(floor["rows"]))
    if extra:
      raise CaptureError("input_error", f"unexpected functional rows: {extra[:4]}")
    missing = sorted(set(floor["rows"]) - set(rows_map))
    raise CaptureError("INCOMPLETE", f"missing functional rows: {missing[:4]}")
  if set(at_map) != set(floor["at"]):
    extra_at = sorted(set(at_map) - set(floor["at"]))
    if extra_at:
      raise CaptureError("input_error", f"unexpected functional ATs: {extra_at[:4]}")
    missing_at = sorted(set(floor["at"]) - set(at_map))
    raise CaptureError("INCOMPLETE", f"missing functional ATs: {missing_at[:4]}")
  if worst != "PASS":
    bad_rows = [k for k, v in rows_map.items() if not isinstance(v, dict) or v.get("verdict") != "PASS"]
    bad_ats = {k: v for k, v in at_map.items() if v != "PASS"}
    raise CaptureError(
      worst,
      f"functional matrix {worst} on rows {bad_rows[:6]} / ATs {bad_ats}: {result.get('errors', [])[:4]}",
    )

  for name, row in result["rows"].items():
    provider = "cu_exec_r5_n3" if name == "quota_r5" else row["target"]
    expected = builds_meta[provider]
    if (
      row["work_tree_digest"] != unified_tree_sha256
      or row["build_sha256"] != expected["build_sha256"]
      or row["library_sha256"] != expected["library_sha256"]
    ):
      raise CaptureError(
        "input_error", f"functional/{name}: build or materialization differs from unified tree"
      )
    if name in W6_FUNCTIONAL_RELEASE_PATHS:
      pin_name, rel_release = W6_FUNCTIONAL_RELEASE_PATHS[name]
      expected_pin = hex_id(w6_release_pins.get(pin_name), f"w6_release_pins.{pin_name}")
      release_path = resolve(root, f"functional/{name}/{rel_release}")
      actual_pin = sha(release_path)
      if actual_pin != expected_pin:
        raise CaptureError(
          "input_error",
          f"functional/{name}: W6 release pin drift for {pin_name} ({actual_pin} != {expected_pin})",
        )
    run_root = root / "functional" / name / "run"
    for path in run_root.rglob("*"):
      if path.is_symlink():
        raise CaptureError("input_error", f"functional/{name}: symlinked raw capture")
      if path.is_file():
        st = path.stat()
        inode = (st.st_dev, st.st_ino)
        if inode in seen_inodes:
          raise CaptureError("input_error", f"functional/{name}: aliased raw file {path.name}")
        seen_inodes.add(inode)
  for nonce in result["runs"]:
    if nonce in seen_nonces:
      raise CaptureError("input_error", f"functional run reused nonce: {nonce}")
    seen_nonces.add(nonce)
    if session_nonces is not None:
      session_nonces.add(nonce)
  return {
    "verdict": "PASS",
    "rows_count": len(result["rows"]),
    "at": result["at"],
    "runs_count": len(result["runs"]),
    "w6_release_pins_verified": len(W6_FUNCTIONAL_RELEASE_PATHS),
    "rows": {
      name: {
        "verdict": row["verdict"],
        "target": row["target"],
        "build_sha256": row["build_sha256"],
        "work_tree_digest": row["work_tree_digest"],
        "facts_sha256": digest(row["facts"]),
      }
      for name, row in result["rows"].items()
    },
  }


def grade_peak_section(
  root: Path,
  builds_dir: Path,
  peak_packages_dir: Path,
  peak_section: dict[str, Any],
  enrolled_peaks: dict[str, dict[str, Any]],
  peak_close_reports: dict[str, dict[str, str]],
  unified_tree_sha256: str,
  builds_meta: dict[str, dict[str, Any]],
  seen_inodes: set[tuple[int, int]],
  seen_nonces: set[str],
  *,
  batch_launch_ids: set[str] | None = None,
  session_nonces: set[str] | None = None,
) -> dict[str, Any]:
  """Independently replay both 24-pair peak calibration campaigns (P & Q) against external witness."""
  fields(peak_section, {"peak_p", "peak_q"}, "peak_calibration section")
  fields(enrolled_peaks, {"peak_p", "peak_q"}, "enrolled_peaks")
  fields(peak_close_reports, {"peak_p", "peak_q"}, "peak_close_reports")
  expected_policies = {"peak_p": peak_run.DISPATCH_ORDER, "peak_q": peak_run.AFTER_PEER_INPUT}
  peak_providers = sorted({p.provider for p in peak_plan.PROGRAMS})
  campaigns_out: dict[str, Any] = {}

  for name, expected_policy in expected_policies.items():
    cfg = fields(peak_section[name], {"dir", "inputs_path", "inputs_sha256"}, f"peak.{name}")
    enr_camp = enrolled_peaks[name]
    close_camp = peak_close_reports[name]
    inputs_path = resolve(root, cfg["inputs_path"])
    inputs_sha = hex_id(cfg["inputs_sha256"], f"peak.{name}.inputs_sha256")
    if inputs_sha != enr_camp["inputs_sha256"]:
      raise CaptureError("input_error", f"peak.{name}: inputs_sha256 differs from external enrollment")
    plan, _ = read_pinned_json(inputs_path, inputs_sha, f"peak.{name}.inputs")
    out_dir_raw = root / cfg["dir"]
    if out_dir_raw.is_symlink():
      raise CaptureError("input_error", f"peak.{name}: symlinked campaign directory")
    if not out_dir_raw.exists():
      raise CaptureError("INCOMPLETE", f"peak.{name}: missing campaign directory")
    out_dir = out_dir_raw.resolve()
    if not out_dir.is_dir() or not out_dir.is_relative_to(root.resolve()):
      raise CaptureError("input_error", f"peak.{name}: invalid campaign directory")
    if inputs_path.resolve().is_relative_to(out_dir):
      raise CaptureError("input_error", f"peak.{name}: inputs.json must reside outside campaign dir")
    actual_policy = peak_run._launch_policy(plan)
    if actual_policy != expected_policy:
      raise CaptureError(
        "input_error", f"peak.{name}: expected policy {expected_policy}, got {actual_policy}"
      )
    plan_inputs = plan.get("inputs", {})
    if plan_inputs.get("tree_sha256") != unified_tree_sha256:
      raise CaptureError("input_error", f"peak.{name}: tree_sha256 differs from unified build tree")
    for prov in peak_providers:
      if plan_inputs.get("builds", {}).get(prov) != builds_meta[prov]["build_sha256"]:
        raise CaptureError("input_error", f"peak.{name}: build digest mismatch for {prov}")
    plan_batch = hex_id(plan.get("batch"), f"peak.{name}.batch", 32)
    if plan_batch != enr_camp["batch"]:
      raise CaptureError("input_error", f"peak.{name}: batch differs from external enrollment")
    if plan_batch in seen_nonces:
      raise CaptureError("input_error", f"peak.{name}: reused batch nonce {plan_batch}")
    seen_nonces.add(plan_batch)
    if batch_launch_ids is not None:
      batch_launch_ids.add(plan_batch)

    ns = argparse.Namespace(
      emit_sources=None,
      describe=False,
      capture=None,
      replay="all",
      after_peer_input=False,
      builds=builds_dir,
      packages=peak_packages_dir,
      inputs=inputs_path,
      inputs_sha256=inputs_sha,
      out=out_dir,
    )
    res = peak_run.execute(ns)
    if (
      res.get("schema") != "cn_cu_peak_diagnostics/v1"
      or res.get("perf_verdict") != "facts_only"
      or res.get("threshold_evaluated") is not False
      or res.get("e3") != "NOT_EVALUATED"
    ):
      raise CaptureError("input_error", f"peak.{name}: invalid facts_only replay output")

    reached_cases: list[str] = []
    not_reached_cases: list[dict[str, Any]] = []
    cases_summary: dict[str, dict[str, Any]] = {}
    if set(res["cases"]) != set(enr_camp["cases"]) or set(res["cases"]) != set(close_camp):
      raise CaptureError(
        "input_error",
        f"peak.{name}: replayed case roster differs from external enrollment/close witness",
      )
    for case_name, case_rec in sorted(res["cases"].items()):
      if case_name not in enr_camp["cases"] or case_name not in close_camp:
        raise CaptureError("input_error", f"peak.{name}/{case_name}: case absent from external witness")
      expected_runs = enr_camp["cases"][case_name]
      actual_runs = case_rec["runs"]
      if (
        actual_runs.get("normal") != expected_runs["normal_run"]
        or actual_runs.get("passive") != expected_runs["passive_run"]
      ):
        raise CaptureError(
          "input_error", f"peak.{name}/{case_name}: session nonces differ from external enrollment"
        )
      if case_rec.get("report_sha256") != close_camp[case_name]:
        raise CaptureError(
          "input_error", f"peak.{name}/{case_name}: report_sha256 differs from external close witness"
        )
      for mode_nonce in actual_runs.values():
        if mode_nonce in seen_nonces:
          raise CaptureError("input_error", f"peak.{name}/{case_name}: reused nonce {mode_nonce}")
        seen_nonces.add(mode_nonce)
        if session_nonces is not None:
          session_nonces.add(mode_nonce)
      phys = case_rec["physical"]
      sat = phys["saturation"]
      summary_entry = {
        "saturation": sat,
        "cadence_macs_per_edge": phys.get("cadence_macs_per_edge"),
        "theoretical_macs_per_edge": phys.get("theoretical_macs_per_edge"),
        "launch_intervals": phys.get("launch_intervals"),
        "launch_edges": phys.get("launch_edges"),
        "issue_edges": phys.get("issue_edges"),
        "retire_edges": phys.get("retire_edges"),
      }
      cases_summary[case_name] = summary_entry
      if sat == "REACHED":
        reached_cases.append(case_name)
      else:
        not_reached_cases.append({"case": case_name, **summary_entry})
    for path in out_dir.rglob("*"):
      if path.is_symlink():
        raise CaptureError("input_error", f"peak.{name}: symlinked raw file")
      if path.is_file():
        st = path.stat()
        inode = (st.st_dev, st.st_ino)
        if inode in seen_inodes:
          raise CaptureError("input_error", f"peak.{name}: aliased raw file {path.relative_to(out_dir)}")
        seen_inodes.add(inode)

    all_reached = bool(all(res["all_instances_reached"].values()))
    campaigns_out[name] = {
      "launch_policy": expected_policy,
      "batch": plan_batch,
      "inputs_sha256": inputs_sha,
      "sessions": res["sessions"],
      "cases_count": len(res["cases"]),
      "reached_count": len(reached_cases),
      "not_reached_count": len(not_reached_cases),
      "not_reached_cases": not_reached_cases,
      "cases": cases_summary,
      "all_instances_reached": res["all_instances_reached"],
      "peak_authorized": all_reached,
      "utilization_evaluated": False,
      "forbid_theoretical_peak_as_measured": True,
    }
  return campaigns_out


def _verify_g1_report(
  root: Path,
  label: str,
  ref: dict[str, Any],
  expected_cu_seal_sha256: str,
  seen_inodes: set[tuple[int, int]],
) -> dict[str, Any]:
  """Verify one cn_gate/v1 G1 or G1 --scope cu report strictly against production gate rules."""
  ref_obj = fields(ref, {"path", "sha256"}, f"g1_reports.{label}")
  path = resolve(root, ref_obj["path"])
  doc, actual_sha = read_pinned_json(
    path, ref_obj["sha256"], f"g1_reports.{label}", seen_inodes=seen_inodes, missing_verdict="INCOMPLETE"
  )
  expected_keys = {"schema", "stage", "evaluated_at", "pass", "exit_code", "checks"}
  if label == "G1_cu":
    expected_keys = expected_keys | {"scope"}
  fields(doc, expected_keys, f"{label} cn_gate/v1 report")
  if doc["schema"] != GATE_SCHEMA or doc["stage"] != G1_STAGE:
    raise CaptureError("input_error", f"{label}: expected schema={GATE_SCHEMA} stage={G1_STAGE}")
  if label == "G1_cu" and doc["scope"] != "cu":
    raise CaptureError("input_error", f"G1_cu: expected scope='cu', got {doc['scope']!r}")
  if not isinstance(doc["evaluated_at"], str) or not doc["evaluated_at"].strip():
    raise CaptureError("input_error", f"{label}: invalid evaluated_at timestamp")
  if type(doc["pass"]) is not bool or type(doc["exit_code"]) is not int:
    raise CaptureError("input_error", f"{label}: pass must be bool and exit_code must be int")

  checks = doc["checks"]
  if not isinstance(checks, list):
    raise CaptureError("input_error", f"{label}: checks must be a list")
  by_name: dict[str, dict[str, Any]] = {}
  for entry in checks:
    c = fields(entry, {"check", "ok", "detail"}, f"{label} check entry")
    if (
      not isinstance(c["check"], str)
      or type(c["ok"]) is not bool
      or not isinstance(c["detail"], str)
      or c["check"] in by_name
    ):
      raise CaptureError("input_error", f"{label}: malformed or duplicate check entry {c!r}")
    by_name[c["check"]] = c

  required_checks = {"gate.spec", *REQUIRED_G1_CHECKS}
  if label == "G1_cu":
    required_checks = required_checks | {"cu.seal"}
  if set(by_name) != required_checks:
    missing = sorted(required_checks - set(by_name))
    extra = sorted(set(by_name) - required_checks)
    raise CaptureError("input_error", f"{label}: check roster mismatch (missing={missing}, extra={extra})")

  failed_checks = [name for name, c in by_name.items() if c["ok"] is not True]
  if failed_checks:
    if doc["pass"] is True or doc["exit_code"] == 0:
      raise CaptureError(
        "input_error", f"{label}: top-level pass/exit_code contradicts failed checks {failed_checks}"
      )
    fail(f"{label}: archived gate report failed checks {failed_checks}")
  if doc["pass"] is not True or doc["exit_code"] != 0:
    fail(f"{label}: archived gate report did not pass (pass={doc['pass']}, exit_code={doc['exit_code']})")

  summary: dict[str, Any] = {
    "path": ref_obj["path"],
    "sha256": actual_sha,
    "schema": doc["schema"],
    "stage": doc["stage"],
    "scope": doc.get("scope"),
    "checks_count": len(by_name),
    "passed": True,
  }
  if label == "G1_cu":
    seal_detail = by_name["cu.seal"]["detail"]
    if seal_detail != expected_cu_seal_sha256:
      raise CaptureError(
        "input_error",
        f"G1_cu: cu.seal digest {seal_detail!r} differs from current freeze {expected_cu_seal_sha256!r}",
      )
    summary["cu_seal_sha256"] = seal_detail
  return summary


def verify_live_contract_guards(
  root: Path,
  index_path: Path,
  g1_refs: dict[str, Any],
  unified_tree_sha256: str,
  seen_inodes: set[tuple[int, int]],
) -> dict[str, Any]:
  """Run live v1/v2/G1/G1_cu contract and schema-isolation checks during offline replay."""
  freeze_body = cu_freeze.run("verify")
  plan_v1, _ = val_cases._expand_plan(
    root / val_cases.DEFAULT_PREREG, root / val_cases.DEFAULT_FUNCTIONAL, root=root
  )
  if len(plan_v1["rows"]) != 18 or plan_v1["performance"]["status"] != "refused":
    fail("v1 functional plan drifted from 18-row refused-performance boundary")
  with TemporaryDirectory(dir="/tmp") as tmpdir:
    try:
      val_cases.prepare(
        root / val_cases.DEFAULT_PREREG, Path(tmpdir) / "refused", require_performance=True, root=root
      )
    except val_cases.ValidationCaseError:
      pass
    else:
      fail("v1 prepare --require-performance unexpectedly succeeded")

    unwitnessed_idx = Path(tmpdir) / "unwitnessed_v2.json"
    unwitnessed_idx.write_text(
      json.dumps({"schema": cu_gates.MEASUREMENT_INDEX_SCHEMA}) + "\n", encoding="utf-8"
    )
    v2_res = gate_v2.evaluate_measurement(unwitnessed_idx, {"schema": cu_gates.MEASUREMENT_INDEX_SCHEMA})
    if (
      v2_res["verdict"] != "input_error"
      or v2_res["e3"] != "NOT_EVALUATED"
      or v2_res["required_pairs"] != 258
      or v2_res["threshold_evaluated"] is not False
    ):
      fail(f"unwitnessed v2 gate violated refusal contract: {v2_res}")

  iso = cu_gates.evaluate(index_path)
  if iso["verdict"] != "input_error":
    fail(f"frozen cu_gates.py failed schema isolation on Route A index: {iso['verdict']}")

  fields(g1_refs, {"G1", "G1_cu"}, "g1_reports")
  if g1_refs["G1"].get("path") == g1_refs["G1_cu"].get("path") or g1_refs["G1"].get("sha256") == g1_refs[
    "G1_cu"
  ].get("sha256"):
    raise CaptureError("input_error", "G1 and G1_cu must reference distinct gate reports")

  g1_summary: dict[str, Any] = {}
  for label in ("G1", "G1_cu"):
    g1_summary[label] = _verify_g1_report(
      root, label, g1_refs[label], freeze_body["candidate_sha256"], seen_inodes
    )

  return {
    "cu_freeze_verify": {
      "passed": True,
      "candidate_sha256": freeze_body["candidate_sha256"],
      "decision_sha256": freeze_body["decision_sha256"],
    },
    "v1_functional_rows": len(plan_v1["rows"]),
    "v1_require_performance_refused": True,
    "v2_unwitnessed_refused": {
      "verdict": v2_res["verdict"],
      "e3": v2_res["e3"],
      "required_pairs": v2_res["required_pairs"],
    },
    "route_a_schema_isolated_by_cu_gates": True,
    "g1_reports": g1_summary,
    "unified_tree_sha256": unified_tree_sha256,
  }


def _resolve_archive_dir(idx_root: Path, rel: object, label: str) -> Path:
  if not isinstance(rel, str) or not rel or "\\" in rel or "\x00" in rel:
    raise CaptureError("input_error", f"invalid {label} path")
  raw = idx_root / rel
  if raw.is_symlink():
    raise CaptureError("input_error", f"symlinked {label}: {rel}")
  if not raw.exists():
    raise CaptureError("INCOMPLETE", f"missing archive directory {label}: {rel}")
  resolved = raw.resolve()
  if not resolved.is_dir() or not resolved.is_relative_to(idx_root):
    raise CaptureError("input_error", f"invalid archive directory {label}: {rel}")
  return resolved


def grade_abc_archive(
  index_path: Path,
  *,
  witness_path: Path,
  witness_sha256: str,
  expected_prereg_sha256: str = PREREG_SHA256,
  root: Path = REPO_ROOT,
  now: int | None = None,
) -> dict[str, Any]:
  """Authenticate an external witness and recompute a complete Route A archive from raw files only."""
  if not __debug__ or index_path.is_symlink():
    raise CaptureError("input_error", "verified regular index and Python assertions required")

  seen_inodes: set[tuple[int, int]] = set()
  witness = verify_external_witness(
    witness_path, witness_sha256, index_path, expected_prereg_sha256, seen_inodes=seen_inodes, now=now
  )
  idx_root = index_path.resolve().parent
  index = witness.index_doc
  scan_route_a_policy(index, allow_null_thresholds=False, verdict="input_error")
  fields(
    index,
    {
      "schema",
      "prereg",
      "batch",
      "subject_sha256",
      "launch_nonce",
      "builds_dir",
      "packages_dir",
      "peak_packages_dir",
      "measurements",
      "functional",
      "peak_calibration",
      "g1_reports",
    },
    "Route A index",
  )
  if index["schema"] != INDEX_SCHEMA:
    raise CaptureError("input_error", f"expected schema {INDEX_SCHEMA}, got {index['schema']!r}")

  prereg_ref = fields(index["prereg"], {"path", "sha256"}, "index.prereg")
  prereg_path = resolve(root, prereg_ref["path"])
  prereg_doc, prereg_sha = load_prereg(prereg_path, expected_sha256=expected_prereg_sha256, root=root)
  if (
    prereg_sha != hex_id(prereg_ref["sha256"], "index.prereg.sha256") or prereg_sha != witness.prereg_sha256
  ):
    raise CaptureError("input_error", "prereg sha256 mismatch")

  batch = hex_id(index["batch"], "index.batch", 32)
  subject_sha = hex_id(index["subject_sha256"], "index.subject_sha256")
  launch_nonce = hex_id(index["launch_nonce"], "index.launch_nonce", 32)
  if (batch, subject_sha, launch_nonce) != (witness.batch, witness.subject_sha256, witness.launch_nonce):
    raise CaptureError("input_error", "index batch, subject_sha256 or launch_nonce differs from witness")

  builds_dir = _resolve_archive_dir(idx_root, index["builds_dir"], "builds_dir")
  packages_dir = _resolve_archive_dir(idx_root, index["packages_dir"], "packages_dir")
  peak_packages_dir = _resolve_archive_dir(idx_root, index["peak_packages_dir"], "peak_packages_dir")

  study = prepare_abc_study(builds_dir, packages_dir, batch, prereg_sha, include_n1_pe=True, root=root)
  computed_subject = compute_subject_sha256(study.tree_sha256, study.builds_meta)
  if computed_subject != witness.subject_sha256:
    raise CaptureError(
      "input_error", f"subject_sha256 {witness.subject_sha256} differs from recomputed {computed_subject}"
    )

  batch_launch_ids: set[str] = {batch, launch_nonce}
  meas_session_nonces: set[str] = set()
  func_session_nonces: set[str] = set()
  peak_session_nonces: set[str] = set()
  seen_nonces: set[str] = set(batch_launch_ids)

  meas_result = grade_measurements(
    idx_root,
    study,
    batch,
    prereg_sha,
    index["measurements"],
    witness.enrolled_measurements,
    seen_inodes,
    seen_nonces,
    provenance=witness.provenance,
    enrollment_sha256=witness.enrollment_sha256,
    launch_nonce=launch_nonce,
    subject_sha256=computed_subject,
    session_nonces=meas_session_nonces,
  )

  func_section = index["functional"]
  if not isinstance(func_section, dict) or not (
    {"submitted"} <= set(func_section) <= {"enrollment", "submitted"}
  ):
    raise CaptureError("input_error", "missing or unknown functional section fields")
  func_result = grade_functional_section(
    idx_root,
    batch,
    computed_subject,
    prereg_sha,
    launch_nonce,
    witness.enrolled_functional,
    func_section["submitted"],
    study.tree_sha256,
    study.builds_meta,
    prereg_doc["functional_matrix"]["w6_release_pins"],
    seen_inodes,
    seen_nonces,
    index_enrollment=func_section.get("enrollment"),
    session_nonces=func_session_nonces,
  )

  peak_result = grade_peak_section(
    idx_root,
    builds_dir,
    peak_packages_dir,
    index["peak_calibration"],
    witness.enrolled_peaks,
    witness.peak_close_reports,
    study.tree_sha256,
    study.builds_meta,
    seen_inodes,
    seen_nonces,
    batch_launch_ids=batch_launch_ids,
    session_nonces=peak_session_nonces,
  )
  guards_result = verify_live_contract_guards(
    root, index_path, index["g1_reports"], study.tree_sha256, seen_inodes
  )

  all_sessions = meas_session_nonces | func_session_nonces | peak_session_nonces
  assert not (all_sessions & batch_launch_ids)
  assert len(all_sessions) + len(batch_launch_ids) == len(seen_nonces)

  provenance_block: dict[str, Any] = {
    "mode": witness.provenance,
    "independent_sampling_proven": witness.provenance == "pre_launch_witnessed",
    "recomputable_from_raw": True,
    "witness_sha256": witness.witness_sha256,
    "enrollment_sha256": witness.enrollment_sha256,
    "close_index_sha256": witness.close_index_sha256,
  }
  if witness.provenance == "pre_launch_witnessed":
    provenance_block["enrolled_at"] = witness.enrolled_at
    provenance_block["closed_at"] = witness.closed_at

  receipt: dict[str, Any] = {
    "schema": RECEIPT_SCHEMA,
    "grader_version": GRADER_VERSION,
    "scope": prereg_doc["scope"],
    "perf_verdict": "facts_only",
    "threshold_evaluated": False,
    "e3": "NOT_EVALUATED",
    "d_variant": "suspended",
    "route_b_enabled": False,
    "forbid_theoretical_peak_as_measured": True,
    "provenance": provenance_block,
    "prereg_sha256": prereg_sha,
    "batch": batch,
    "subject_sha256": computed_subject,
    "launch_nonce": launch_nonce,
    "unified_tree_sha256": study.tree_sha256,
    "builds": study.builds_meta,
    "functional": func_result,
    "measurements": meas_result,
    "peak_calibration": peak_result,
    "contract_guards": guards_result,
    "global_isolation": {
      "unique_raw_inodes": len(seen_inodes),
      "unique_session_nonces": len(all_sessions),
      "session_breakdown": {
        "measurement_sessions": len(meas_session_nonces),
        "functional_runs": len(func_session_nonces),
        "peak_sessions": len(peak_session_nonces),
      },
      "unique_batch_and_launch_ids": len(batch_launch_ids),
      "total_unique_ids": len(seen_nonces),
    },
  }
  scan_route_a_policy(receipt, allow_null_thresholds=False, verdict="FAIL")
  return receipt


def main(argv: list[str] | None = None) -> int:
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument("--index", type=Path, required=True, help="Path to cn_cu_abc_facts_index/v1 JSON")
  parser.add_argument(
    "--witness", type=Path, required=True, help="External cn_cu_abc_facts_witness/v1 JSON outside archive"
  )
  parser.add_argument("--witness-sha256", required=True, help="Expected SHA-256 digest of --witness")
  parser.add_argument("--out", type=Path, default=None, help="Optional output path for receipt JSON")
  parser.add_argument("--root", type=Path, default=REPO_ROOT, help="Repository root")
  args = parser.parse_args(argv)
  try:
    receipt = grade_abc_archive(
      args.index,
      witness_path=args.witness,
      witness_sha256=args.witness_sha256,
      expected_prereg_sha256=PREREG_SHA256,
      root=args.root,
    )
    payload = json.dumps(receipt, sort_keys=True, indent=2) + "\n"
    if args.out is not None:
      args.out.parent.mkdir(parents=True, exist_ok=True)
      args.out.write_text(payload, encoding="utf-8")
    else:
      print(payload, end="")
    return 0
  except CaptureError as exc:
    print(f"{exc.verdict}: {exc}", file=sys.stderr)
    return _EXIT_CODES[exc.verdict]
  except ObservationError as exc:
    code = exc.code if exc.code in _EXIT_CODES else "input_error"
    print(f"{code}: {exc.detail}", file=sys.stderr)
    return _EXIT_CODES[code]
  except (PackageError, CuExecError, CosimInputError, yaml.YAMLError, ValueError) as exc:
    print(f"input_error: {exc}", file=sys.stderr)
    return 3
  except OSError as exc:
    print(f"INCOMPLETE: {exc}", file=sys.stderr)
    return 2


if __name__ == "__main__":
  sys.exit(main())
