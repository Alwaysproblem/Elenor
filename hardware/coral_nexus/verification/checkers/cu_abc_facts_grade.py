"""Independent read-only regrader for Route A (A/B/C without D, facts_only, E3 = NOT_EVALUATED).

Never opens a simulator or trusts runner summaries. Recomputes all 222 A/B/C pairs, 24 functional
rows (11 ATs), both 24-pair peak calibration campaigns, and live v1/v2 formal contract guards.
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
  INDEX_SCHEMA,
  N3_ABLATION_ROWS,
  RECEIPT_SCHEMA,
  SERVICE_KEYS,
  AbcStudy,
  bind_abc_trial,
  expected_comparisons,
  expected_non_d_rows,
  load_prereg,
  prepare_abc_study,
  required_abc_files,
  scan_route_a_policy,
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

_MODES = ("normal", "passive")
_TEMPS = ("cold", "warm")
_REPS = (1, 2, 3)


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
  seen_inodes: set[tuple[int, int]],
  seen_nonces: set[str],
) -> dict[str, Any]:
  """Independently regrade all 37 x 6 = 222 A/B/C normal/passive pairs and compute exact medians/ratios."""
  expected_keys = [(r, t, rep) for r in expected_non_d_rows() for t in _TEMPS for rep in _REPS]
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
    for nonce in (normal_nonce, passive_nonce):
      if nonce in seen_nonces:
        raise CaptureError("input_error", f"reused session nonce in {key}: {nonce}")
      seen_nonces.add(nonce)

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
  comparisons_out: list[dict[str, Any]] = []
  regressions_out: list[dict[str, Any]] = []
  for temp in _TEMPS:
    for pair in active_comps:
      base_s = series[pair["baseline"], temp]
      cand_s = series[pair["candidate"], temp]
      cmp = obs.compare(base_s, cand_s)
      is_regression = cmp.throughput_gain < 0 or cmp.latency_regression > 0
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
        "regression": is_regression,
      }
      comparisons_out.append(item_out)
      if is_regression:
        regressions_out.append(item_out)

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
  func_section: dict[str, Any],
  unified_tree_sha256: str,
  builds_meta: dict[str, dict[str, Any]],
  seen_inodes: set[tuple[int, int]],
  seen_nonces: set[str],
) -> dict[str, Any]:
  """Independently regrade all 24 functional rows (11 ATs) on the unified build tree."""
  fields(func_section, {"enrollment", "submitted"}, "functional section")
  result = functional.regrade(
    root,
    batch,
    subject_sha256,
    prereg_sha256,
    launch_nonce,
    func_section["enrollment"],
    func_section["submitted"],
  )
  floor = functional.requirements()
  if (
    result["verdict"] != "PASS"
    or set(result["rows"]) != set(floor["rows"])
    or result["at"] != dict.fromkeys(floor["at"], "PASS")
  ):
    fail(f"functional matrix did not pass all 24 rows / 11 ATs: {result['errors'][:4]}")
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
  return {
    "verdict": "PASS",
    "rows_count": len(result["rows"]),
    "at": result["at"],
    "runs_count": len(result["runs"]),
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
  unified_tree_sha256: str,
  builds_meta: dict[str, dict[str, Any]],
  seen_inodes: set[tuple[int, int]],
  seen_nonces: set[str],
) -> dict[str, Any]:
  """Independently replay both 24-pair peak calibration campaigns (P & Q) without hardcoding miss counts."""
  fields(peak_section, {"peak_p", "peak_q"}, "peak_calibration section")
  expected_policies = {"peak_p": peak_run.DISPATCH_ORDER, "peak_q": peak_run.AFTER_PEER_INPUT}
  peak_providers = sorted({p.provider for p in peak_plan.PROGRAMS})
  campaigns_out: dict[str, Any] = {}

  for name, expected_policy in expected_policies.items():
    cfg = fields(peak_section[name], {"dir", "inputs_path", "inputs_sha256"}, f"peak.{name}")
    inputs_path = resolve(root, cfg["inputs_path"])
    inputs_sha = hex_id(cfg["inputs_sha256"], f"peak.{name}.inputs_sha256")
    if sha(inputs_path) != inputs_sha:
      raise CaptureError("input_error", f"peak.{name}: inputs.json digest mismatch")
    plan = json_object(inputs_path)
    out_dir = resolve(root, cfg["dir"]) if (root / cfg["dir"]).is_file() else (root / cfg["dir"]).resolve()
    if not out_dir.is_dir() or out_dir.is_symlink() or not out_dir.is_relative_to(root.resolve()):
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
    if plan_batch in seen_nonces:
      raise CaptureError("input_error", f"peak.{name}: reused batch nonce {plan_batch}")
    seen_nonces.add(plan_batch)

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
    for case_name, case_rec in sorted(res["cases"].items()):
      for mode_nonce in case_rec["runs"].values():
        if mode_nonce in seen_nonces:
          raise CaptureError("input_error", f"peak.{name}/{case_name}: reused nonce {mode_nonce}")
        seen_nonces.add(mode_nonce)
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


def verify_live_contract_guards(
  root: Path, index_path: Path, g1_refs: dict[str, Any], unified_tree_sha256: str
) -> dict[str, Any]:
  """Run live v1/v2/G1 contract and schema-isolation checks during offline replay."""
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

  g1_summary: dict[str, Any] = {}
  fields(g1_refs, {"G1", "G1_cu"}, "g1_reports")
  for label in ("G1", "G1_cu"):
    ref = fields(g1_refs[label], {"path", "sha256"}, f"g1_reports.{label}")
    path = resolve(root, ref["path"])
    if sha(path) != hex_id(ref["sha256"], f"g1_reports.{label}.sha256"):
      raise CaptureError("input_error", f"{label} report digest mismatch")
    doc = json_object(path)
    passed = doc.get("pass") is True or doc.get("verdict") == "PASS" or doc.get("status") == "PASS"
    if not passed:
      fail(f"{label} archived gate report did not pass")
    g1_summary[label] = {"path": ref["path"], "sha256": ref["sha256"], "passed": True}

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


def grade_abc_archive(index_path: Path, *, root: Path = REPO_ROOT) -> dict[str, Any]:
  """Authenticate and recompute a complete Route A archive from raw files only."""
  if not __debug__ or index_path.is_symlink():
    raise CaptureError("input_error", "verified regular index and Python assertions required")
  idx_root = index_path.resolve().parent
  index = json_object(index_path)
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
  prereg_doc, prereg_sha = load_prereg(prereg_path, root=root)
  if prereg_sha != hex_id(prereg_ref["sha256"], "index.prereg.sha256"):
    raise CaptureError("input_error", "prereg sha256 mismatch")

  batch = hex_id(index["batch"], "index.batch", 32)
  subject_sha = hex_id(index["subject_sha256"], "index.subject_sha256")
  launch_nonce = hex_id(index["launch_nonce"], "index.launch_nonce", 32)
  if batch == launch_nonce:
    raise CaptureError("input_error", "batch and launch_nonce must be distinct")

  builds_dir = (idx_root / index["builds_dir"]).resolve()
  packages_dir = (idx_root / index["packages_dir"]).resolve()
  peak_packages_dir = (idx_root / index["peak_packages_dir"]).resolve()
  for d in (builds_dir, packages_dir, peak_packages_dir):
    if not d.is_dir() or d.is_symlink() or not d.is_relative_to(idx_root):
      raise CaptureError("input_error", f"invalid archive directory: {d}")

  study = prepare_abc_study(builds_dir, packages_dir, batch, prereg_sha, include_n1_pe=True, root=root)
  seen_inodes: set[tuple[int, int]] = set()
  seen_nonces: set[str] = {batch, launch_nonce}

  meas_result = grade_measurements(
    idx_root, study, batch, prereg_sha, index["measurements"], seen_inodes, seen_nonces
  )
  func_result = grade_functional_section(
    idx_root,
    batch,
    subject_sha,
    prereg_sha,
    launch_nonce,
    index["functional"],
    study.tree_sha256,
    study.builds_meta,
    seen_inodes,
    seen_nonces,
  )
  peak_result = grade_peak_section(
    idx_root,
    builds_dir,
    peak_packages_dir,
    index["peak_calibration"],
    study.tree_sha256,
    study.builds_meta,
    seen_inodes,
    seen_nonces,
  )
  guards_result = verify_live_contract_guards(root, index_path, index["g1_reports"], study.tree_sha256)

  receipt: dict[str, Any] = {
    "schema": RECEIPT_SCHEMA,
    "scope": prereg_doc["scope"],
    "perf_verdict": "facts_only",
    "threshold_evaluated": False,
    "e3": "NOT_EVALUATED",
    "d_variant": "suspended",
    "route_b_enabled": False,
    "forbid_theoretical_peak_as_measured": True,
    "prereg_sha256": prereg_sha,
    "batch": batch,
    "subject_sha256": subject_sha,
    "launch_nonce": launch_nonce,
    "unified_tree_sha256": study.tree_sha256,
    "builds": study.builds_meta,
    "functional": func_result,
    "measurements": meas_result,
    "peak_calibration": peak_result,
    "contract_guards": guards_result,
    "global_isolation": {"unique_raw_inodes": len(seen_inodes), "unique_session_nonces": len(seen_nonces)},
  }
  scan_route_a_policy(receipt, allow_null_thresholds=False, verdict="FAIL")
  return receipt


def main(argv: list[str] | None = None) -> int:
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument("--index", type=Path, required=True, help="Path to cn_cu_abc_facts_index/v1 JSON")
  parser.add_argument("--out", type=Path, default=None, help="Optional output path for receipt JSON")
  parser.add_argument("--root", type=Path, default=REPO_ROOT, help="Repository root")
  args = parser.parse_args(argv)
  try:
    receipt = grade_abc_archive(args.index, root=args.root)
    payload = json.dumps(receipt, sort_keys=True, indent=2) + "\n"
    if args.out is not None:
      args.out.parent.mkdir(parents=True, exist_ok=True)
      args.out.write_text(payload, encoding="utf-8")
    else:
      print(payload, end="")
    return 0
  except CaptureError as exc:
    print(f"{exc.verdict}: {exc}", file=sys.stderr)
    return {"FAIL": 1, "INCOMPLETE": 2, "input_error": 3}[exc.verdict]
  except (ObservationError, ValueError) as exc:
    print(f"input_error: {exc}", file=sys.stderr)
    return 3


if __name__ == "__main__":
  sys.exit(main())
