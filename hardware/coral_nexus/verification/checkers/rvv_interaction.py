"""T043-I/J: compare a pinned four-trial roster on regraded delivery windows. Facts only, never a gate.

Commit and ACK edges are the regraded ``wave_windows``: ``grade_boundary`` rebuilt them from the
accepted COMMIT and the L2 ``MEM_RSP`` of each owner's Y writes, both edges included. Only the W1
RETIRE edge is read here, for the tail after the last ACK. Retirements, flags, outputs, work,
traffic, programs and priming must be one fact set across the four trials. Wait and bridge counters
are never summed into a delivery number.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from operator import itemgetter
from pathlib import Path
from struct import Struct

from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError, events, fail, uint
from hardware.coral_nexus.verification.checkers.cu_gate_files_v2 import digest, json_object, sha
from hardware.coral_nexus.verification.checkers.cu_regrade import same_json
from hardware.coral_nexus.verification.checkers.cu_workloads_check import _indexed_by_owner
from hardware.coral_nexus.verification.checkers.rvv_at06_check import iter_retirements_raw
from hardware.coral_nexus.verification.checkers.rvv_trial import LSU_TRIALS, TRIALS
from pipeline_validator.cosim.abi import CN_RETIRE_WORD_NAMES

_FUSED = ("V0", "V1")  # the three-block CU programs; single and dual are the 4K RVV addition
_TARGET = "cu_c2_n3"
_Owner = tuple[int, int]
_PROGRAM = ("program_id", "version", "epoch", "package_hash", "slot", "local_handle")
_WORDS = Struct(f"<{len(CN_RETIRE_WORD_NAMES)}I")
_PAYLOAD = itemgetter(*CN_RETIRE_WORD_NAMES)
_DIAGNOSTIC = {"perf_verdict": "facts_only", "threshold_evaluated": False, "e3": "NOT_EVALUATED"}


def _owner(wave: dict) -> _Owner:
  return uint(wave, "ctx_slot", 1), uint(wave, "ctx_generation", 16)


def _facts_only(scope: dict, label: str) -> None:
  if (
    scope["verdict"] != "PASS"
    or scope["threshold_evaluated"] is not False
    or scope["perf_verdict"] != "facts_only"
    or scope["e3"] != "NOT_EVALUATED"
  ):
    raise CaptureError("input_error", f"{label}: expected a successful facts-only diagnostic")


def _contrasts(cells: Mapping[str, int], trials: tuple[str, ...]) -> dict[str, int]:
  """Signed DUT edges of the R, X, G, XG roster: negative is shorter. Zero and regressions are kept."""
  base, single, early, both = trials
  r, x, g, xg = (cells[t] for t in trials)
  return {
    f"{single}-{base}": x - r,
    f"{early}-{base}": g - r,
    f"{both}-{base}": xg - r,
    f"{both}-{single}-{early}+{base}": xg - x - g + r,
  }


def _identity(trial: str, session: dict, report: dict) -> tuple[str, str, dict]:
  """Only the authenticated invocation names the trial; R carries no trial field anywhere."""
  subject, work = session["subject"], report["work"]
  case, temp = subject["cell"], subject["temperature"]
  workload, selected = work["workload"], trial != "R"
  fused = case in _FUSED
  label = f"{case}/{temp}/{trial}"
  supply = work.get("supply")
  if (
    session["schema"] != "cn_rvv_diagnostic_run/v1"
    or report["schema"] != "cn_rvv_diagnostic/v1"
    or ("trial" in subject) != selected
    or ("trial" in report) != selected
    or subject.get("trial", "R") != trial
    or report.get("trial", "R") != trial
    or case not in (*_FUSED, "single", "dual")
    or temp not in ("cold", "warm")
    or subject["schema"] != ("cn_cu_fused3_inputs/v1" if fused else "cn_rvv_steady_inputs/v1")
    or case != report["case"]
    or not temp == report["temperature"] == workload["temperature"]
    or subject["inputs"]["builds"].keys() != {_TARGET}
    or workload["schema"] != "cn_cu_workload_report/v2"
    or workload["target"] != _TARGET
    or workload["workload"] != ("fused" if fused else "rvv_steady")
    or workload["row"] != ("C_fused" if fused else f"C_{case}")
    or workload["runs"].keys() != {"normal", "passive"}
    or not digest(subject) == session["inputs_sha256"] == report["inputs_sha256"]
    or session["run"] != report["run"]
    or session["batch"] != workload["batch"]
    or (supply is None) != (temp == "warm")
    or (supply is not None and supply["run"] != report["run"])
  ):
    raise CaptureError("input_error", f"{label}: crossed RVV trial, cell or identity")
  for scope, name in ((report, "report"), (workload, "workload")):
    _facts_only(scope, f"{label}/{name}")
  if fused:
    if (
      work["schema"] != "cn_cu_fused3_report/v1"
      or work["cell"] != case
      or work["inputs_sha256"] != report["inputs_sha256"]
      or work["overlap"]["run"] != workload["vme_edges"]["run"]
    ):
      raise CaptureError("input_error", f"{label}: crossed original-C fused evidence")
    _facts_only(work, f"{label}/fused")
  return case, temp, {k: v for k, v in subject.items() if k != "trial"}


def _retired(passive: Path, owners: set[_Owner], last: int) -> dict:
  """Compare all retirement words per owner, including priming. Timing and lane may differ."""
  hashes = {owner: hashlib.sha256() for owner in owners}
  counts = dict.fromkeys(owners, 0)
  for _, row in iter_retirements_raw(passive / "retirements.jsonl", first_edge=1, last_edge=last):
    owner = _owner(row)
    if row["op_seq"] != counts.get(owner):
      fail("retirement from an unadmitted owner or out of program order")
    hashes[owner].update(_WORDS.pack(*_PAYLOAD(row)))
    counts[owner] += 1
  if not all(counts.values()):
    raise CaptureError("INCOMPLETE", "missing owner retirements")
  return {
    f"ctx{c}_g{g}": {"instructions": n, "words_sha256": hashes[c, g].hexdigest()}
    for (c, g), n in counts.items()
  }


def _windows(report: dict, passive: Path) -> tuple[dict, dict]:
  """Add only the post-ACK tail, ending at W1 RETIRE (not the core's task_ret)."""
  work = report["work"]
  for name in ("boundary.json", "retirements.jsonl"):
    if sha(passive / name) != work["evidence_sha256"][f"passive/{name}"]:
      raise CaptureError("input_error", f"changed {name} after pair regrade")
  waves = _indexed_by_owner(work["workload"], "wave_windows")
  journal = json_object(passive / "boundary.json")
  retire = {}
  for msg in events(journal, "messages"):
    if msg["type"] == "RETIRE":
      key = _owner(msg["fields"])
      if key in retire or key not in waves:
        fail("extra W1 retirement")
      retire[key] = uint(msg, "edge")
  if retire.keys() != waves.keys():
    raise CaptureError("INCOMPLETE", "missing W1 retirement")
  result: dict[str, dict] = {"measured": {}, "priming": {}}
  for owner, w in waves.items():
    ctx, gen = owner
    part = "priming" if w["warmup"] else "measured"
    commit, ack, enqueue = w["admission_edge"], w["final_l2_ack_edge"], w["enqueue_edge"]
    for name in ("waits", "bridge"):
      ledger = report[name][part][str(ctx)]
      if (ledger["ctx_generation"], ledger["admission_edge"], ledger["final_l2_ack_edge"]) != (
        gen,
        commit,
        ack,
      ):
        fail(f"{name} and W1 disagree on {part} owner {owner}")
    if str(ctx) in result[part] or not enqueue <= commit <= ack <= retire[owner]:
      fail(f"ambiguous or misordered W1 window for {owner}")
    result[part][str(ctx)] = {
      "generation": gen,
      "enqueue": enqueue,
      "commit": commit,
      "ack": ack,
      "retire": retire[owner],
      "queue": commit - enqueue,
      "span": ack - commit + 1,
      "tail": retire[owner] - ack,
    }
  return result["measured"], result["priming"]


def _trial(trial: str, session: dict, report: dict, passive: Path) -> dict:
  case, temp, hardware = _identity(trial, session, report)
  warm = temp == "warm"
  label = f"{case}/{temp}/{trial}"
  workload = report["work"]["workload"]
  waves = events(workload, "wave_windows")
  owners, prime = _windows(report, passive)
  if len(owners) != (2 if case == "dual" else 1) or len(prime) != int(warm):
    raise CaptureError("INCOMPLETE", f"{label}: wrong measured or priming roster")
  first = min(c["commit"] for c in owners.values())
  ack = max(c["ack"] for c in owners.values())
  enqueue = min(c["enqueue"] for c in owners.values())
  retire = max(c["retire"] for c in owners.values())
  if (
    (first, ack) != (workload["admission_edge"], workload["final_l2_ack_edge"])
    or workload["task_window_edges"] != ack - first + 1
    or workload["enqueue_through_ack"] != ack - enqueue + 1
    or any(p["retire"] >= enqueue for p in prime.values())
  ):
    fail(f"{label}: inconsistent primary window or priming contamination")
  # Pair regrade checks the schedule, residency, flags and numerical oracle. Here
  # compare their time-independent facts, not arbitration or completion order.
  facts = {
    key: workload[key]
    for key in (
      "row",
      "useful_macs",
      "useful_output_elements",
      "l2_read_bytes",
      "l2_write_bytes",
      "total_l2_bytes",
      "intermediate_l2_bytes",
      "program_bytes",
      "outputs_sha256",
      "final_y_sha256",
    )
  }
  facts["active_arithmetic_by_wave"] = workload["rvv_service"]["active_arithmetic_by_wave"]
  if case in _FUSED:
    facts["macs_by_instance"] = workload["vme_edges"]["by_instance"]
  facts["waves"] = [
    {
      **{
        k: w[k]
        for k in (
          "ctx_slot",
          "ctx_generation",
          "wave_id",
          "warmup",
          "l2_read_bytes",
          "l2_write_bytes",
          "useful_macs",
        )
      },
      "program": {k: w["program"][k] for k in (*_PROGRAM, "kind")},
    }
    for w in waves
  ]
  for field in ("flags", "architectural_flags"):
    rows = _indexed_by_owner(workload, field)
    facts[field] = [{k: v for k, v in rows[o].items() if k != "edge_ordinal"} for o in sorted(rows)]
  facts["retirements"] = _retired(passive, {_owner(w) for w in waves}, workload["observation_window_edges"])
  return {
    "case": case,
    "temperature": temp,
    "hardware": hardware,
    "facts": facts,
    "run": session["run"],
    "batch": session["batch"],
    "primary": ack - first + 1,
    "enqueue_through_ack": ack - enqueue + 1,
    "enqueue": enqueue,
    "commit": first,
    "ack": ack,
    "retire": retire,
    "owners": owners,
    "priming": prime,
  }


def compare_trials(rows: Mapping[str, tuple[dict, dict, Path]], *, lsu: bool = False) -> dict:
  """Join the four trials of one case and temperature; raw authentication is the pair regrader's.

  The caller names the roster: R, H, G and HG, or with ``lsu`` R, J, G and JG. ``input_error``:
  crossed trial, case or identity, different hardware or inputs. ``INCOMPLETE``: missing evidence.
  ``FAIL``: a trial is not the R fact set or its windows disagree.
  """
  names = LSU_TRIALS if lsu else TRIALS
  if rows.keys() - set(names):
    raise CaptureError("input_error", f"expected only the {', '.join(names[:-1])} and {names[-1]} trials")
  if set(names) - rows.keys():
    raise CaptureError("INCOMPLETE", "missing RVV trial")
  try:
    trials = {trial: _trial(trial, *rows[trial]) for trial in names}
    base = trials["R"]
    for trial in names[1:]:
      other = trials[trial]
      if not same_json(other["hardware"], base["hardware"]):
        raise CaptureError("input_error", f"{trial}: hardware or inputs differ from R")
      changed = [name for name, fact in base["facts"].items() if not same_json(fact, other["facts"][name])]
      if changed:
        fail(f"{trial}: {', '.join(changed)} differ from R")
    owners: dict[str, dict] = {}
    for c, owner in base["owners"].items():
      span = {t: trials[t]["owners"][c]["span"] for t in names}
      owners[c] = {
        "generation": owner["generation"],
        **{k: {t: trials[t]["owners"][c][k] for t in names} for k in ("commit", "ack", "queue", "tail")},
        "ack_from_first_commit": {
          t: trials[t]["owners"][c]["ack"] - trials[t]["commit"] + 1 for t in names
        },
        "span": span,
        "contrasts": _contrasts(span, names),
      }
    primary = {t: trials[t]["primary"] for t in names}
    return {
      "schema": "cn_rvv_interaction_cell/v2" if lsu else "cn_rvv_interaction_cell/v1",
      **_DIAGNOSTIC,
      "case": base["case"],
      "temperature": base["temperature"],
      "primary": primary,
      "contrasts": _contrasts(primary, names),
      "enqueue_through_ack": {t: trials[t]["enqueue_through_ack"] for t in names},
      "trials": {
        t: {
          **{k: trials[t][k] for k in ("run", "batch", "enqueue", "commit", "ack", "retire", "priming")},
          "queue": trials[t]["commit"] - trials[t]["enqueue"],
          "tail": trials[t]["retire"] - trials[t]["ack"],
        }
        for t in names
      },
      "owners": owners,
      "shared": base["facts"],
    }
  except (KeyError, IndexError, TypeError, AttributeError) as exc:
    raise CaptureError("INCOMPLETE", f"missing RVV interaction evidence: {exc}") from exc
