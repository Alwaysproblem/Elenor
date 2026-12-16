"""Same-residency contrasts over eight independently regraded original-C pairs, never a gate."""

from __future__ import annotations

from collections.abc import Mapping

from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError, fail, uint
from hardware.coral_nexus.verification.checkers.cu_fused3_check import ASSEMBLIES
from hardware.coral_nexus.verification.checkers.cu_gate_files_v2 import digest, hex_id
from hardware.coral_nexus.verification.checkers.cu_workloads_check import _indexed_by_owner

_TEMPS = ("cold", "warm")
_CELLS = ("S0", "V0", "S1", "V1")
_TARGET = "cu_c2_n3"
_RELEASES = {cell: f"{_TARGET}/{ASSEMBLIES[cell]}" for cell in _CELLS}
_AXES = ("task_window_edges", "enqueue_through_ack")
_DIAGNOSTIC = {"perf_verdict": "facts_only", "threshold_evaluated": False, "e3": "NOT_EVALUATED"}


def _distinct(seen: set[str], label: str, value: str, size: int = 64) -> None:
  if hex_id(value, label, size) in seen:
    raise CaptureError("input_error", f"reused {label} across original-C controls")
  seen.add(value)


def _identify(cell: str, temp: str, session: dict, report: dict, seen: set[str]) -> None:
  subject, work = session["subject"], report["workload"]
  if (
    session["schema"] != "cn_cu_fused3_diagnostic/v1"
    or subject["schema"] != "cn_cu_fused3_inputs/v1"
    or report["schema"] != "cn_cu_fused3_report/v1"
    or work["schema"] != "cn_cu_workload_report/v2"
    or not cell == subject["cell"] == report["cell"]
    or not temp == subject["temperature"] == work["temperature"]
    or not digest(subject) == session["inputs_sha256"] == report["inputs_sha256"]
    or session["batch"] != work["batch"]
    or work["target"] != _TARGET
    or (work["variant"], work["workload"], work["row"]) != ("C", "fused", "C_fused")
  ):
    raise CaptureError("input_error", f"{cell}/{temp}: crossed original-C identity")
  for scope in (report, work):
    if (
      scope["verdict"] != "PASS"
      or scope["threshold_evaluated"] is not False
      or scope["perf_verdict"] != "facts_only"
      or scope["e3"] != "NOT_EVALUATED"
    ):
      raise CaptureError("input_error", "expected successful facts-only original-C diagnostic")
  _distinct(seen, "batch", session["batch"], 32)
  for mode in ("normal", "passive"):
    _distinct(seen, f"{mode} run", work["runs"][mode], 32)
  if len(work["runs"]) != 2 or report["overlap"]["run"] != work["vme_edges"]["run"]:
    raise CaptureError("input_error", "foreign pair or physical run")
  _distinct(seen, "physical run", report["overlap"]["run"])
  if temp == "cold":
    _distinct(seen, "supply run", session["supply_run"], 32)
    if report["supply"]["run"] != session["supply_run"]:
      raise CaptureError("input_error", "foreign cold supply run")
  elif session["supply_run"] is not None or report["supply"] is not None:
    raise CaptureError("input_error", "cold supply in a primed session")


def _software(subject: dict, base: dict, program: dict) -> dict:
  inputs, reference = subject["inputs"], base["inputs"]
  builds = inputs["builds"]
  releases = inputs["releases"]
  original, selected = _RELEASES["S0"], _RELEASES[subject["cell"]]
  if _TARGET not in builds or {original, selected} - releases.keys():
    raise CaptureError("INCOMPLETE", "missing original-C build or release")
  if (
    inputs["schema"] != "cn_cu_workload_inputs/v2"
    or builds.keys() != {_TARGET}
    or any(inputs[k] != reference[k] for k in ("builds", "tree_sha256", "observation_sha256"))
    or any(subject[k] != base[k] for k in ("numeric_profile_sha256", "oracle_sha256"))
    or releases.keys() != {original, selected}
    or releases[original] != reference["releases"][original]
  ):
    raise CaptureError("input_error", "different provider, build, contract or original S0 control")
  release = releases[selected]
  files = {"release.yaml", "slot_freeze.json", "A/image.elf", "B/image.elf"}
  if files - release.keys():
    raise CaptureError("INCOMPLETE", "missing two-slot release member")
  if release.keys() != files:
    raise CaptureError("input_error", "expected one complete two-slot release per cell")
  return {"binding_sha256": subject["binding_sha256"], "package_hash": program["package_hash"], **release}


def _owners(work: dict, overlap: dict, warm: bool) -> dict:
  waves = work["wave_windows"]
  flags = _indexed_by_owner(work, "flags")
  arch = _indexed_by_owner(work, "architectural_flags")
  times = [*overlap["priming"], overlap]
  if not len(times) == len(waves) == len(flags) == len(arch) == 1 + int(warm):
    raise CaptureError("INCOMPLETE", "expected a single measured owner and warm-only priming owner")
  installed = waves[0]["program"]
  result: dict[str, int] = {}
  for i, wave in enumerate(waves):
    owner = wave["ctx_slot"], wave["ctx_generation"]
    prime = i < int(warm)
    p = wave["program"]
    if (
      owner != (0, times[i]["generation"])
      or owner not in flags
      or owner not in arch
      or wave["wave_id"] != ("prime_fused" if prime else "fused")
      or wave["warmup"] is not prime
      or p["kind"] != ("hit" if i else "install")
      or p["slot"] != 0
      or any(p[k] != installed[k] for k in installed if k not in ("kind", "acquire_edge"))
    ):
      raise CaptureError("input_error", "crossed generation, installation or priming identity")
    f = flags[owner]
    if f["task_key"]["dispatch_ordinal"] != i or (
      f["program_id"],
      f["program_version"],
      f["program_epoch"],
      f["package_hash"],
    ) != (p["program_id"], p["version"], p["epoch"], p["package_hash"]):
      raise CaptureError("input_error", "flags from a different dispatch or program")
    current = {"vme": f["vme"], "rvv": f["rvv"], "architectural": arch[owner]["rvv"]}
    if not f["flags_valid"] or not f["vme_valid"] or (i and current != result):
      fail("invalid or changed owner flags across priming and measurement")
    result = current
    first, last = uint(wave, "admission_edge"), uint(wave, "final_l2_ack_edge")
    if (
      not 0 < uint(wave, "enqueue_edge") <= first <= p["acquire_edge"] < last
      or (not i and not p["acquire_edge"] <= p["install_edge"] <= p["ready_edge"] < last)
      or (prime and not last <= f["edge_ordinal"] < waves[-1]["enqueue_edge"])
      or wave["edges"] != last - first + 1
    ):
      fail("invalid install interval or contaminated primary window")
  return result


def _facts(report: dict, warm: bool) -> dict:
  work, overlap, values = report["workload"], report["overlap"], report["postprocessing"]
  flags = _owners(work, overlap, warm)
  wave = work["wave_windows"][-1]
  vme, rvv = work["vme_edges"], work["rvv_service"]
  if (
    work["total_tasks"] != 1
    or values["priming_checked"] != int(warm)
    or any(work[k] != wave[k] for k in ("admission_edge", "final_l2_ack_edge"))
    or uint(work, "task_window_edges") != wave["edges"]
    or uint(work, "enqueue_through_ack") != wave["final_l2_ack_edge"] - wave["enqueue_edge"] + 1
    or (uint(work, "program_bytes") == 0) != warm
  ):
    fail("primary spans or installation bytes include the wrong wave")
  if (
    not work["useful_macs"] == wave["useful_macs"] == vme["useful_macs"] == vme["m_valid_lanes"] == 24576
    or not work["useful_output_elements"] == overlap["relu_elements"] == 768
    or not work["l2_read_bytes"] == wave["l2_read_bytes"] == 6144
    or not work["l2_write_bytes"] == wave["l2_write_bytes"] == 1536
    or work["total_l2_bytes"] != 7680
    or work["intermediate_l2_bytes"]
    or work["intermediate_transfers"]
    or rvv["active_arithmetic_by_wave"] != {"fused": 2304}
    or work["outputs_sha256"] != {"fused": work["final_y_sha256"]}
    or [b["block_id"] for b in values["blocks"]] != [0, 1, 2]
  ):
    fail("different primary three-block work, traffic or output")
  return {
    **{
      k: work[k]
      for k in (
        *_AXES,
        "batch",
        "runs",
        "group_cycles",
        "program_bytes",
        "admission_edge",
        "final_l2_ack_edge",
        "useful_macs",
        "useful_output_elements",
        "l2_read_bytes",
        "l2_write_bytes",
        "total_l2_bytes",
        "final_y_sha256",
      )
    },
    "enqueue_edge": wave["enqueue_edge"],
    "program": wave["program"],
    "flags": flags,
    "blocks": values["blocks"],
    "falu_elements": rvv["active_arithmetic_by_wave"]["fused"],
    "issue_edges": rvv["issue_edges"],
    "dual_issue_edges": rvv["dual_issue_edges"],
    "m_fires": vme["m_fires"],
    "macs_by_instance": vme["by_instance"],
    **{
      k: overlap[k]
      for k in (
        "run",
        "generation",
        "mac_edges",
        "last_mac_edge",
        "wait_edges",
        "first_relu_issue",
        "relu_issue_edges",
        "relu_uops",
        "relu_elements",
      )
    },
    "common_edges": {k: overlap["pairs"][k]["count"] for k in ("C0_C1", "C1_C2")},
    "cold_bridge": None if warm else report["supply"]["bridge"],
  }


def _contrasts(cells: dict, axis: str) -> dict[str, int]:
  s0, v0, s1, v1 = (cells[cell][axis] for cell in _CELLS)
  deltas = {"V0-S0": v0 - s0, "V1-S1": v1 - s1, "S1-S0": s1 - s0, "V1-V0": v1 - v0}
  interaction = deltas["V1-S1"] - deltas["V0-S0"]
  if interaction != deltas["V1-V0"] - deltas["S1-S0"]:
    fail(f"{axis}: inconsistent interaction between widening and scheduling")
  return {**deltas, "interaction": interaction}


def compare_controls(rows: Mapping[tuple[str, str], tuple[dict, dict]]) -> dict:
  """Consume fresh invocation/grade results; raw authentication belongs to the pair regrader."""
  required = {(c, t) for c in _CELLS for t in _TEMPS}
  if rows.keys() - required:
    raise CaptureError("input_error", "unknown original-C cell or temperature")
  if required - rows.keys():
    raise CaptureError("INCOMPLETE", "missing original-C cell or temperature")
  seen: set[str] = set()
  artifacts: set[str] = set()
  software: dict[str, dict] = {}
  temperatures: dict[str, dict] = {}
  try:
    base = rows["S0", "cold"][0]["subject"]
    for temp in _TEMPS:
      warm = temp == "warm"
      schedule = rows["S0", temp][0]["subject"]["schedule_sha256"]
      seeds = {
        f"w{i}_{k}": base["input_bytes_sha256"][f"w0_{k}"] for i in range(1 + int(warm)) for k in "AB"
      }
      cells: dict[str, dict] = {}
      for cell in _CELLS:
        session, report = rows[cell, temp]
        _identify(cell, temp, session, report, seen)
        subject = session["subject"]
        if subject["schedule_sha256"] != schedule or subject["input_bytes_sha256"] != seeds:
          raise CaptureError("input_error", f"{cell}/{temp}: changed schedule or input bytes")
        facts = cells[cell] = _facts(report, warm)
        image = _software(subject, base, facts["program"])
        if not warm:
          for name, value in image.items():
            _distinct(artifacts, name, value)
          software[cell] = image
        elif image != software[cell]:
          raise CaptureError("input_error", f"{cell}: software changed across temperatures")
        reference = temperatures["cold"]["cells"]["S0"] if warm else cells["S0"]
        for key in ("blocks", "flags", "final_y_sha256"):
          if facts[key] != reference[key]:
            fail(f"{cell}/{temp}: {key} differs from original S0")
      contrasts = {axis: _contrasts(cells, axis) for axis in _AXES}
      temperatures[temp] = {
        "cells": cells,
        "contrasts": contrasts,
        "regressions": {
          axis: [k for k, delta in values.items() if k != "interaction" and delta > 0]
          for axis, values in contrasts.items()
        },
        "regressions_vs_s0": {
          axis: [cell for cell in _CELLS if cells[cell][axis] > cells["S0"][axis]] for axis in _AXES
        },
      }
  except (KeyError, IndexError, TypeError, AttributeError) as exc:
    raise CaptureError("INCOMPLETE", f"missing original-C comparison evidence: {exc}") from exc
  return {
    "schema": "cn_cu_fused3_comparison/v1",
    **_DIAGNOSTIC,
    "software": software,
    "temperatures": temperatures,
  }
