"""Comparison edge cases using only the downstream projections of regraded pairs."""

from __future__ import annotations

import pytest

from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError
from hardware.coral_nexus.verification.checkers.cu_fused3_check import ASSEMBLIES
from hardware.coral_nexus.verification.checkers.cu_fused3_compare import compare_controls
from hardware.coral_nexus.verification.checkers.cu_gate_files_v2 import digest


def _release(cell: str) -> dict:
  files = ("release.yaml", "slot_freeze.json", "A/image.elf", "B/image.elf")
  return {f"cu_c2_n3/{ASSEMBLIES[cell]}": {name: digest([cell, name]) for name in files}}


def _row(cell: str, temp: str, duration: int, queue: int) -> tuple[dict, dict]:
  warm = temp == "warm"
  batch = digest([cell, temp])[:32]
  supply = digest([batch, "supply"])[:32] if not warm else None
  subject = {
    "schema": "cn_cu_fused3_inputs/v1",
    "cell": cell,
    "temperature": temp,
    "binding_sha256": digest(cell),
    "inputs": {
      "schema": "cn_cu_workload_inputs/v2",
      "builds": {"cu_c2_n3": digest("build")},
      "releases": _release("S0") | _release(cell),
      "tree_sha256": digest("tree"),
      "observation_sha256": digest("contract"),
    },
    "numeric_profile_sha256": digest("profile"),
    "oracle_sha256": digest("oracle"),
    "schedule_sha256": digest(temp),
    "input_bytes_sha256": {f"w{i}_{k}": digest(k) for k in "AB" for i in range(1 + int(warm))},
  }
  session = {
    "schema": "cn_cu_fused3_diagnostic/v1",
    "batch": batch,
    "subject": subject,
    "inputs_sha256": digest(subject),
    "supply_run": supply,
  }
  scope = {
    "perf_verdict": "facts_only",
    "threshold_evaluated": False,
    "e3": "NOT_EVALUATED",
    "verdict": "PASS",
  }
  volume = {"useful_macs": 24576, "l2_read_bytes": 6144, "l2_write_bytes": 1536}
  # A new session may assign different handles, epochs and generations. The warm
  # hit must still identify its own install, not one from the cold session.
  program = {
    "package_hash": digest([cell, "package"]),
    "program_id": 1,
    "version": 1,
    "epoch": int(warm),
    "local_handle": queue,
    "slot": 0,
    "install_edge": 103,
    "ready_edge": 150 + queue,
  }
  waves, snapshots, architectural = [], [], []
  for i in range(1 + int(warm)):
    first = 100 + 2000 * i
    prime = warm and not i
    size = 1500 if prime else duration
    owner = {"ctx_slot": 0, "ctx_generation": i + 3}
    waves.append(
      {
        **volume,
        **owner,
        "wave_id": "prime_fused" if prime else "fused",
        "warmup": prime,
        "program": {**program, "kind": "hit" if i else "install", "acquire_edge": first + 1},
        "enqueue_edge": first - queue,
        "admission_edge": first,
        "final_l2_ack_edge": first + size - 1,
        "edges": size,
      }
    )
    snapshots.append(
      {
        **owner,
        "program_id": 1,
        "program_version": 1,
        "program_epoch": program["epoch"],
        "package_hash": program["package_hash"],
        "task_key": {"dispatch_ordinal": i},
        "edge_ordinal": first + size,
        "flags_valid": True,
        "vme_valid": True,
        "vme": 16,
        "rvv": 1,
      }
    )
    architectural.append({**owner, "rvv": 17})
  run, y = digest([batch, "pe"]), digest("Y")
  work = {
    **scope,
    **volume,
    "schema": "cn_cu_workload_report/v2",
    "target": "cu_c2_n3",
    "row": "C_fused",
    "variant": "C",
    "workload": "fused",
    "temperature": temp,
    "batch": batch,
    "runs": {k: digest([batch, k])[:32] for k in ("normal", "passive")},
    "admission_edge": first,
    "final_l2_ack_edge": first + duration - 1,
    "task_window_edges": duration,
    "enqueue_through_ack": duration + queue,
    "program_bytes": 0 if warm else 1024,
    "wave_windows": waves,
    "total_tasks": 1,
    "group_cycles": first + duration + queue,
    "total_l2_bytes": 7680,
    "intermediate_l2_bytes": 0,
    "intermediate_transfers": [],
    "useful_output_elements": 768,
    "flags": snapshots[::-1],
    "architectural_flags": architectural,
    "final_y_sha256": y,
    "outputs_sha256": {"fused": y},
    "vme_edges": {
      "run": run,
      "useful_macs": 24576,
      "m_valid_lanes": 24576,
      "m_fires": 768,
      "by_instance": {"0": 24576, "1": 0, "2": 0},
    },
    "rvv_service": {
      "active_arithmetic_by_wave": {"fused": 2304},
      "issue_edges": 576,
      "dual_issue_edges": 0,
    },
  }
  return session, {
    **scope,
    "schema": "cn_cu_fused3_report/v1",
    "cell": cell,
    "inputs_sha256": digest(subject),
    "workload": work,
    "supply": None if warm else {"run": supply, "bridge": {"peak_outstanding": 1}},
    "postprocessing": {
      "priming_checked": int(warm),
      "blocks": [
        {"block_id": j, "c_sha256": digest(j), "y_sha256": digest([j]), "tk2_flags": [0] * 16}
        for j in range(3)
      ],
    },
    "overlap": {
      "run": run,
      "generation": waves[-1]["ctx_generation"],
      "priming": [{"generation": 3}] if warm else [],
      "mac_edges": 286,
      "last_mac_edge": first + 300,
      "first_relu_issue": first + 400,
      "wait_edges": [first + n for n in (110, 220, 330)],
      "relu_uops": 192,
      "relu_elements": 768,
      "relu_issue_edges": 192,
      "pairs": {"C0_C1": {"count": 0}, "C1_C2": {"count": 0}},
    },
  }


@pytest.fixture
def rows() -> dict:
  # Deliberately not ordered by cell or temperature. Group cycles include the prime.
  cells = ("S0", "V0", "S1", "V1")
  durations = {"warm": (900, 890, 865, 905), "cold": (1000, 980, 1040, 1005)}
  queues = {"warm": (20, 40, 30, 10), "cold": (25, 45, 5, 10)}
  return {
    (cell, temp): _row(cell, temp, durations[temp][i], queues[temp][i])
    for i, cell in reversed(list(enumerate(cells)))
    for temp in durations
  }


def test_benefit_reverses_with_residency_or_queueing(rows: dict) -> None:
  result = compare_controls(rows)["temperatures"]
  task, queued = "task_window_edges", "enqueue_through_ack"
  cold, warm = result["cold"], result["warm"]
  assert cold["contrasts"][task] == {
    "V0-S0": -20,
    "V1-S1": -35,
    "S1-S0": 40,
    "V1-V0": 25,
    "interaction": -15,
  }
  assert warm["contrasts"][task] == {
    "V0-S0": -10,
    "V1-S1": 40,
    "S1-S0": -35,
    "V1-V0": 15,
    "interaction": 50,
  }
  assert cold["contrasts"][queued] == {
    "V0-S0": 0,
    "V1-S1": -30,
    "S1-S0": 20,
    "V1-V0": -10,
    "interaction": -30,
  }
  assert warm["contrasts"][queued] == {
    "V0-S0": 10,
    "V1-S1": 20,
    "S1-S0": -25,
    "V1-V0": -15,
    "interaction": 10,
  }
  assert cold["regressions"] == {task: ["S1-S0", "V1-V0"], queued: ["S1-S0"]}
  assert warm["regressions"] == {task: ["V1-S1", "V1-V0"], queued: ["V0-S0", "V1-S1"]}
  assert cold["regressions_vs_s0"] == {task: ["S1", "V1"], queued: ["S1"]}
  assert warm["regressions_vs_s0"] == {task: ["V1"], queued: ["V0"]}


def test_missing_or_foreign_coordinate_cannot_replace_a_control(rows: dict) -> None:
  lost = rows.pop(("V1", "warm"))
  with pytest.raises(CaptureError, match="INCOMPLETE"):
    compare_controls(rows)
  rows["D", "warm"] = lost
  with pytest.raises(CaptureError, match="input_error"):
    compare_controls(rows)


@pytest.mark.parametrize("change", ["provider", "oracle", "input", "schedule", "unused_slot", "alias"])
def test_internally_pinned_sessions_still_need_a_common_subject(rows: dict, change: str) -> None:
  for temp in ("cold", "warm") if change == "alias" else ("warm",):
    session, report = rows["V1", temp]
    subject = session["subject"]
    inputs = subject["inputs"]
    release = inputs["releases"][f"cu_c2_n3/{ASSEMBLIES['V1']}"]
    if change == "provider":
      inputs["builds"]["cu_c2_n3"] = digest("other build")
    elif change == "oracle":
      subject["oracle_sha256"] = digest("other oracle")
    elif change == "input":
      subject["input_bytes_sha256"]["w1_B"] = digest("other data")
    elif change == "schedule":
      subject["schedule_sha256"] = digest("cold")
    elif change == "unused_slot":
      release["B/image.elf"] = digest("other B")
    else:
      release["B/image.elf"] = inputs["releases"][f"cu_c2_n3/{ASSEMBLIES['S0']}"]["A/image.elf"]
    session["inputs_sha256"] = report["inputs_sha256"] = digest(subject)
  with pytest.raises(CaptureError, match="input_error"):
    compare_controls(rows)


@pytest.mark.parametrize(
  "change", ["crossed", "duplicate", "warm_supply", "handle", "generation", "threshold"]
)
def test_cannot_pool_unrelated_observations(rows: dict, change: str) -> None:
  session, report = rows["S1", "warm"]
  work = report["workload"]
  if change == "crossed":
    rows["S1", "warm"] = session, rows["S1", "cold"][1]
  elif change == "duplicate":
    work["runs"]["passive"] = rows["V0", "cold"][1]["workload"]["runs"]["normal"]
  elif change == "warm_supply":
    report["supply"] = rows["S1", "cold"][1]["supply"]
  elif change == "handle":
    work["wave_windows"][1]["program"]["local_handle"] += 1
  elif change == "generation":
    report["overlap"]["generation"] = report["overlap"]["priming"][0]["generation"]
  else:
    work["threshold_evaluated"] = True
  with pytest.raises(CaptureError, match="input_error"):
    compare_controls(rows)


@pytest.mark.parametrize("change", ["C", "TK2", "ledger", "prime", "queue", "bytes", "traffic", "work"])
def test_final_y_and_architectural_or_are_insufficient(rows: dict, change: str) -> None:
  report = rows["V0", "warm"][1]
  work = report["workload"]
  block = report["postprocessing"]["blocks"][2]
  if change == "C":
    block["c_sha256"] = digest("changed negative C before ReLU")
  elif change == "TK2":
    block["tk2_flags"][7] = 16
  elif change == "ledger":
    for flags in work["flags"]:
      flags.update(rvv=17, vme=0)
  elif change == "prime":
    work["admission_edge"] = work["wave_windows"][0]["admission_edge"]
    work["task_window_edges"] = work["final_l2_ack_edge"] - work["admission_edge"] + 1
  elif change == "queue":
    work["enqueue_through_ack"] -= 1
  elif change == "bytes":
    work["program_bytes"] = 1024
  elif change == "traffic":
    work["l2_write_bytes"] += 8
    work["l2_read_bytes"] -= 8
  else:
    work["rvv_service"]["active_arithmetic_by_wave"] = {"fused": 1536, "prime_fused": 768}
  with pytest.raises(CaptureError, match="FAIL"):
    compare_controls(rows)
