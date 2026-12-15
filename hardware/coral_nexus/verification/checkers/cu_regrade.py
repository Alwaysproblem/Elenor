"""Read-only offline regrade for CU input-only captures, directed oneTile and W6 terminal runs.

Never treats report.json as an oracle: recomputes witnesses, outputs, flags,
retirements, admissions and control comparisons from the raw paired captures,
scenario, canonical target config, Loader-verified package and independent
C047 oracle, then compares published reports against the recomputation.
"""

from __future__ import annotations

import hashlib
import struct
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

import yaml

from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError, fail, read_pair, uint
from hardware.coral_nexus.verification.checkers.cu_execution_check import check_execution, check_r5_delivery
from hardware.coral_nexus.verification.checkers.cu_multi_check import check_multi
from hardware.coral_nexus.verification.checkers.cu_n1_check import check_n1
from hardware.coral_nexus.verification.checkers.cu_selection_check import (
  Selection,
  check_rejection,
  resolve_selections,
)
from hardware.coral_nexus.verification.checkers.cu_terminals_check import (
  TerminalCapture,
  read_terminal_capture,
  regrade_terminals,
)
from pipeline_validator.config import _StrictHwYamlLoader
from pipeline_validator.cosim import abi
from pipeline_validator.cosim.cu_capture import EVIDENCE, PASSIVE_ONLY, evidence_digests, file_sha256
from pipeline_validator.cosim.cu_execution import CuProgram
from pipeline_validator.cosim.cu_launch import CuLaunch, CuSchedule, InputLaunch, stimuli, terminal_kwargs
from pipeline_validator.cosim.cu_plan import QUAD_DRAIN_HOLD
from pipeline_validator.cosim.cu_tasks import check_reservation, check_task_events, output_bindings
from pipeline_validator.cosim.cu_terminals import NATIVE_CASES, resolve_case, stimulus
from pipeline_validator.cosim.native_vme import grade_output
from pipeline_validator.cosim.native_vme_dual import check_retirements, collect_dispatches
from pipeline_validator.cosim.run import REPO_ROOT, CosimInputError
from pipeline_validator.package import PackageError, parse_strict
from pipeline_validator.package.binding_ir import canonical
from pipeline_validator.package.cu_operand import operand_stream
from pipeline_validator.package.cu_progress import report_digest

if TYPE_CHECKING:
  from hardware.coral_nexus.verification.checkers.cu_workload_run import PreparedRow

REGRADE_SCHEMA = "cn_cu_regrade/v1"
ASYMMETRIC_SCHEMA = "cn_cu_asymmetric_onetile/v1"
RUN_END_SCHEMA = "cn_cu_run_end/v1"
REJECT_KINDS = frozenset({"out_of_range", "stale_generation", "write_readonly"})

_RUN_END_KEYS = frozenset({"schema", "verdict", "report_sha256", "manifest_sha256"})
_MANIFEST_KEYS = frozenset(
  {"scenario_sha256", "library_sha256", "config_sha256", "release_sha256", "oracle_sha256"}
)
_BUILD_KEYS = ("library_sha256", "build_sha256", "work_tree_digest", "source")


def same_json(left: Any, right: Any) -> bool:
  """Equality in the published JSON form. A recomputed witness still has int keys while the
  published one was read from disk; ten or more int keys also sort differently once strings."""
  left_form = canonical(parse_strict(canonical(left).decode()))
  right_form = canonical(parse_strict(canonical(right).decode()))
  return left_form == right_form


def regrade_workload_pair(prepared: PreparedRow, dest: Path, *, ablation: bool) -> dict:
  """Recompute from the Loader-bound plan and raw pair, never from a runner's row report.

  Functional regrade only. The v2 gate checks the prior enrollment before entering this reader.
  """
  from hardware.coral_nexus.verification.checkers.cu_ablation_check import grade_ablation_cell
  from hardware.coral_nexus.verification.checkers.cu_workloads_check import grade_workload

  for mode in ("normal", "passive"):
    path = dest / mode
    _check_case_directory(path)
    if not same_json(_extract_identity(path / "manifest.json"), prepared.identity):
      raise CaptureError("input_error", f"{mode}: wrong build, program, schedule or sample identity")
    services = _read_json_object(path / "services.json")
    if "injection" in services or services.get("withheld") or services.get("debug"):
      raise CaptureError("input_error", "perturbed observation is not a normal measurement")
    if "measurement" in prepared.identity and services.keys() != {
      "arch_retire_rvv_flags",
      "cycles",
      "faults",
      "group_dma",
      "reservations",
      "residual_pending",
      "retirements",
      "task_events",
      "unclosed",
    }:
      raise CaptureError("input_error", "unknown or missing measurement service evidence")
  report = grade_ablation_cell(prepared, dest) if ablation else grade_workload(prepared, dest)
  if prepared.row.cu and prepared.row.workload == "short_tail":
    from hardware.coral_nexus.verification.checkers.cu_edges_check import read_r5_entry

    events, _ = read_r5_entry(
      dest / "passive/probe/r5_entry.jsonl",
      instances=prepared.target["capabilities"]["physical_instance_count"],
      last_edge=report["observation_window_edges"],
    )
    if any(event["perturb"] for event in events):
      raise CaptureError("input_error", "R5 generation perturbation in measurement")
  if uint(report, "group_cycles") > prepared.budget:
    raise CaptureError("INCOMPLETE", "registered runtime budget exceeded")
  return report


def retirement_identity(retirements: Sequence[tuple[int, abi.NativeRetirement]]) -> str:
  """Preserve architectural order, not the edge/lane packing affected by a stall."""
  digest = hashlib.sha256()
  for tile, record in retirements:
    digest.update(
      struct.pack(
        "<7I",
        tile,
        record.field("ctx_slot"),
        record.field("ctx_generation"),
        record.field("op_seq"),
        record.field("subop_id"),
        record.field("pc"),
        record.field("instruction"),
      )
    )
  return digest.hexdigest()


def target_access(witness: dict[str, Any], inject: dict[str, Any]) -> dict[str, Any]:
  """Choose a dynamic instruction, not an edge, from the unperturbed order."""
  if inject["stimulus"] == "hold_write":
    return witness["blocks"][-1]["postprocessing"][-1]["store"]
  keys = {m["move_key"] for m in witness["moves"] if m["name"] == inject["binding"]}
  for block in witness["blocks"]:
    for group in block.get("operands", ()):
      if group["move_key"] in keys and group["refetches"]:
        return group["reads"][-1]
  raise CosimInputError("overlap needs a sealed re-fetch of the requested input")


def resolve_overlap_inject(
  inject: dict[str, Any], base_witnesses: dict[str, Any], *, stream: bool
) -> dict[str, Any]:
  if inject.get("kind") != "overlap":
    return inject
  operand = (
    base_witnesses["pipeline"]["targets"][inject["stimulus"]]
    if stream
    else target_access(base_witnesses, inject)["op_seq"]
  )
  return inject | {"operand": operand}


def check_hold(witness: dict[str, Any], holds: list[dict[str, Any]], inject: dict[str, Any]) -> None:
  access = target_access(witness, inject)
  if len(holds) != inject["hold"] or any(
    h["op_seq"] != inject["operand"]
    or any(
      h[k] != access[k]
      for k in ("ctx_slot", "ctx_generation", "op_seq", "subop", "address", "length", "write")
    )
    for h in holds
  ):
    fail("missing or misattributed vector backpressure")
  edges = [h["edge"] for h in holds]
  if edges[-1] - edges[0] + 1 != len(edges):
    fail("interrupted vector hold")
  waits: list[int] = []
  for move in witness["moves"]:
    if move["inbound"] == access["write"]:
      continue
    if not move["frame_offset"] <= access["offset"] < move["frame_offset"] + move["length"]:
      continue
    waits.extend(set(move["order_wait_edges"]).intersection(edges))
  if not waits:
    fail("no conflicting helper waited during the old vector hold")
  witness["backpressure"] = {"held": edges, "order_wait": sorted(waits), "op_seq": access["op_seq"]}


def grade_n1(
  rows: list[dict[str, Any]],
  window: dict[str, Any],
  cases: dict[int, Any],
  kernel: dict[str, Any],
  actual: dict[str, Any],
  progress: dict[str, Any],
  inject: dict[str, Any],
) -> dict[str, Any]:
  """Shared N=1 grader for both online run_plan and offline regrade."""
  ((ctx, case),) = cases.items()
  expected_reject = inject.get("kind") in REJECT_KINDS
  faults = actual["faults"]
  rejected = bool(faults)
  if rejected != expected_reject:
    fail(f"fault outcome mismatch: expected_reject={expected_reject}, faults={faults}")
  facts = check_n1(
    rows,
    window["admissions"],
    work={ctx: 0 if rejected else case.pairs},
    outcome="fault" if rejected else "done",
  )
  if rejected:
    if (
      len(faults) != 1
      or faults[0]["code"] != "INVALID_DESCRIPTOR"
      or actual["requests"]
      or window["flags"]
      or window["outputs"]
    ):
      fail(f"expected pre-accept descriptor rejection, got {faults}, requests={len(actual['requests'])}")
    fault = facts["helpers"][-1]
    if (
      facts["actions"]
      or facts["vectors"]
      or fault["stage"] != "fault"
      or fault["action"] != inject["action"]
      or fault["op_seq"] != faults[0]["aux0"]
    ):
      fail("rejected descriptor affected the Frame or faulted at another site")
    return {"rejected": fault, "faults": faults}
  witnesses = check_execution(
    facts,
    window["admissions"][0],
    kernel,
    blocks=case.blocks,
    inplace=case.inplace,
    outputs=case.outputs,
    external=actual["requests"],
    incarnations=progress["event_incarnations"],
  )
  if inject.get("kind") == "overlap":
    check_hold(witnesses, facts["holds"], inject)
  elif facts["holds"]:
    fail("unsolicited testbench hold")
  return witnesses


def check_delay_services(inject: dict[str, Any], services: dict[str, Any]) -> None:
  """Verify persisted memory delay and withheld-beat evidence against the scheduled inject."""
  delay_edges = inject.get("edges", 0)
  delays = services["delays"]
  withheld = services["withheld"]
  if delay_edges:
    if not delays or not withheld:
      fail("scheduled memory backpressure did not reach the link")
    for entry in delays:
      if entry["release"] != entry["first"] + delay_edges:
        fail("wrong release deadline in persisted memory delay journal")
    if "l2_offset" in inject and (
      withheld < delay_edges
      or any("accepted" not in d or "edge" not in d or d["accepted"] < d["release"] for d in delays)
    ):
      fail("incomplete pipeline input delay or missing P1 acceptance")
  elif delays or withheld:
    fail("unexpected memory delay or withheld beat on unperturbed run")


def check_pipeline_replay(base: dict[str, Any], run: dict[str, Any]) -> None:
  for field in ("admissions", "retirements", "retirement_identity_sha256", "outputs", "flags"):
    if run[field] != base[field]:
      fail(f"pipeline perturbation changed {field}")
  pipeline = run["witnesses"]["pipeline"]
  baseline = base["witnesses"]["pipeline"]
  targets, original = pipeline["targets"], baseline["targets"]
  if any(targets[key] != original[key] for key in ("hold_read", "hold_consume")):
    fail("old operand operation changed under backpressure")
  if run["inject"]["kind"] == "delay_read" and targets["delay_read"] <= original["delay_read"]:
    fail("late input did not delay the final block's L1 completion")
  # A hold counter alone does not prove that the actual old reader or PE
  # was delayed. In particular, a MAC can be waiting on internal Zvt state.
  stimulus_name = run["inject"].get("stimulus")
  if stimulus_name == "hold_read":
    if pipeline["halves"][0]["last_response"] <= baseline["halves"][0]["last_response"]:
      fail("held A0 response did not delay half release")
  elif stimulus_name == "hold_consume":
    old, held = baseline["groups"][0], pipeline["groups"][0]
    if held["first_pe"][-1] <= old["first_pe"][-1] or held["release"] <= old["release"]:
      fail("held final C0 MAC did not delay PE acceptance and group release")


def quad_hold(base: dict[str, Any]) -> dict[str, Any]:
  # The first drain E2 wins the one-shot stimulus. Derive the dynamic sequence
  # from the cold run, not the ELF address or a fixed physical allocation.
  drains = [
    (parent["e2"], int(ctx), chain["entry"]["action"], parent["op_seq"])
    for ctx, task in base["witnesses"]["tasks"].items()
    for chain in task["chains"]
    for parent in chain["parents"]
    if parent["step"] == "drain"
  ]
  edge, ctx, action, seq = min(drains)
  if sum(first == edge for first, *_ in drains) != 1:
    raise CosimInputError("quad drain hold is ambiguous: two first drains were accepted together")
  return {"kind": "hold_drain", "ctx": ctx, "action": action, "operand": seq, "hold": QUAD_DRAIN_HOLD}


def compare_quad(base: dict[str, Any], control: dict[str, Any], name: str) -> None:
  def flags(result: dict[str, Any]) -> dict[int, dict[str, Any]]:
    return {row["ctx_slot"]: row for row in result["flags"]}

  if (
    control["outputs"] != base["outputs"]
    or control["retirements"] != base["retirements"]
    or flags(control) != flags(base)
  ):
    fail("quad perturbation changed the workload, output or architectural flags")
  _compare_pool_control(base["witnesses"], control["witnesses"], name, control.get("inject", {}))


def _compare_pool_control(base: dict, control: dict, name: str, inject: dict) -> None:
  """Compare actual grants and returns, never just the order of dispatch requests."""
  def grants(result: dict) -> list[int]:
    tasks = result["tasks"]
    return sorted(
      (int(c) for c in tasks), key=lambda c: tasks[c if c in tasks else str(c)]["phase"]["accepted"]
    )

  if name == "hold":
    def delivered(result: dict[str, Any]) -> int:
      task = next(t for c, t in result["tasks"].items() if int(c) == inject["ctx"])
      return next(
        p["delivered"]
        for chain in task["chains"]
        for p in chain["parents"]
        if p["step"] == "drain" and p["op_seq"] == inject["operand"]
      )

    # A stimulus that left timing alone proves nothing about backpressure.
    if delivered(control) <= delivered(base):
      fail("the held drain was not delayed relative to the baseline")
  elif name == "reversed":
    if grants(control) != grants(base)[::-1]:
      fail("reversing the dispatch did not reverse the actual phase grants")
    base_tasks = base["tasks"]
    control_tasks = control["tasks"]
    for c, task in base_tasks.items():
      other = control_tasks[c if c in control_tasks else str(c)]
      if set(task["phase"]["mapping"]) == set(other["phase"]["mapping"]):
        fail("a fixed Context partition survived reversal of the phase grants")
  else:
    fail(f"quad perturbation without a dedicated comparison: {name}")


def check_retries(rolled_back: list[dict], accepted: dict[int, tuple[int, dict]]) -> None:
  """A pre-FINAL charge must close before a fresh transaction for that same Task."""
  seen = {txn for txn, _ in accepted.values()}
  if len(seen) != len(accepted):
    fail("reused W1 transaction")
  for record in rolled_back:
    txn = uint(record, "txn_id")
    ctx = uint(record, "ctx_slot", 1)
    stages = record["resolved"]
    if (
      not txn
      or txn in seen
      or ctx not in accepted
      or txn >= accepted[ctx][0]
      or not same_json(record["task_key"], accepted[ctx][1])
      or set(stages) != {"TASK_PLAN", "TASK_COMMIT", "TICKET_ROLLBACK"}
      or stages["TASK_PLAN"] != "ACCEPTED"
      or stages["TASK_COMMIT"] not in ("STALE", "WAIT")
      or stages["TICKET_ROLLBACK"] != "COMPENSATED"
    ):
      fail("unproved W1 rollback or crossed retry")
    seen.add(txn)


def check_admissions(
  program: CuProgram,
  pins: tuple[int, ...],
  window: dict[str, Any],
  services: dict[str, Any],
  *,
  multi: bool,
  programs: dict[int, CuProgram] | None = None,
  require_overlap: bool = True,
) -> None:
  """Reconcile ordered dispatches with W1 capacity, private L2 backing and PROGRAM pins."""
  tasks = window["admissions"]
  dispatches = collect_dispatches(program.entry)
  expected = [(i, role.context_id) for i, _, role in dispatches]
  actual = [(t["owner"]["task_key"]["dispatch_ordinal"], t["owner"]["ctx_slot"]) for t in tasks]
  if sorted(actual) != expected or tuple(ctx for _, ctx in expected) != pins:
    fail("admissions differ from ordered pinned dispatches")
  if multi:
    private = services["private_l2"]
    authorized = {
      (t["owner"]["ctx_slot"], t["owner"]["ctx_generation"], b["binding_id"], b["binding_generation"])
      for t in tasks
      for b in t["bindings"]
    }
    backing = {(b["ctx_slot"], b["ctx_generation"], b["binding_id"], b["generation"]) for b in private}
    if (
      len(private) != len(authorized)
      or len({b["backing_id"] for b in private if b["backing_id"] and b["allocation_id"]}) != len(private)
      or backing != authorized
    ):
      fail("missing or aliased private L2 backing")
  capacity = services["capacity"]
  live, closed = capacity["admitted"], capacity["closed"]
  count = len(tasks)
  if programs is not None and (
    not multi
    or tuple(programs) != pins
    or program.slots_by_context != {c: p.slot for c, p in programs.items()}
    or len({p.setup.slot_address for p in programs.values()}) != count
    or len({p.image.package_hash for p in programs.values()}) != count
  ):
    fail("composite dispatch does not bind a distinct PROGRAM to each owner")
  selected = programs if programs is not None else dict.fromkeys(pins, program)
  pairs = {
    ctx: p.image.view["binding_manifest"]["kernels"][0]["setup_policy"]["task_pairs"]
    for ctx, p in selected.items()
  }
  retries = [] if require_overlap else capacity["rolled_back"]
  if (
    len(live) != count
    or (require_overlap and len(live[-1]["holders"]) != count)
    or (require_overlap and live[-1]["used_pairs"] != sum(pairs.values()))
    or (require_overlap and len({h["txn_id"] for h in live[-1]["holders"]}) != count)
    or closed["holders"]
    or closed["used_pairs"]
    or closed["used_terminals"]
    or closed["reserves"] != count + len(retries)
    or closed["releases"] != count + len(retries)
  ):
    fail("incomplete W1 capacity closure")
  refs: list[dict[str, Any]] | None = None
  if multi:
    prog = services["program"]
    refs = prog["admitted"]
    if len(refs) != count or prog["releases"] != count:
      fail("incomplete PROGRAM reference closure")
    if programs is not None and len({uint(ref, "ready_seq") for ref in refs}) != count:
      fail("distinct PROGRAM installs require independent READY messages")
  accepted: dict[int, tuple[int, dict]] = {}
  for index, (task, snapshot) in enumerate(zip(tasks, live, strict=True)):
    owner = task["owner"]
    ctx = owner["ctx_slot"]
    setup = selected[ctx].setup
    charged = live[-1] if require_overlap else snapshot
    holders = [h for h in charged["holders"] if h["owner"] == owner and h["state"] == "accepted"]
    if len(holders) != 1:
      fail("wrong admitted owner in W1 capacity snapshot")
    if refs is not None:
      ref = refs[index]
      if (
        ref["owner"] != owner
        or ref["epoch"] != setup.program_epoch
        or ref["slot_address"] != setup.slot_address
        or ref["bytes_served"] != setup.text_bytes
        or not 1 <= uint(ref, "refs") <= (1 if programs is not None else count)
      ):
        fail("wrong admitted owner or PROGRAM pin")
    txn = holders[0]["txn_id"]
    accepted[ctx] = txn, owner["task_key"]
    check_reservation(snapshot, owner, setup, program.target, pairs[ctx], txn)
    if programs is not None and snapshot is not live[-1]:
      # The first Task's acceptance alone cannot prove its original charge
      # was still held when the other, differently-sized Task was admitted.
      check_reservation(live[-1], owner, setup, program.target, pairs[ctx], txn)
  if not require_overlap:
    check_retries(retries, accepted)


def _read_json_object(path: Path) -> dict[str, Any]:
  if not path.is_file():
    raise CaptureError("INCOMPLETE", f"missing artifact: {path}")
  try:
    doc = parse_strict(path.read_text())
  except (OSError, UnicodeDecodeError, PackageError) as exc:
    raise CaptureError("INCOMPLETE", f"malformed JSON {path}: {exc}") from exc
  if not isinstance(doc, dict):
    raise CaptureError("INCOMPLETE", f"expected JSON object in {path}")
  return doc


def _read_retirements(path: Path) -> list[tuple[int, abi.NativeRetirement]]:
  if not path.is_file():
    raise CaptureError("INCOMPLETE", f"missing retirements stream: {path}")
  try:
    raw_lines = path.read_text().splitlines()
  except (OSError, UnicodeDecodeError) as exc:
    raise CaptureError("INCOMPLETE", f"unreadable retirements stream {path}: {exc}") from exc
  records: list[tuple[int, abi.NativeRetirement]] = []
  for lineno, line in enumerate(raw_lines, 1):
    try:
      row = parse_strict(line)
      if not isinstance(row, dict):
        raise CaptureError("INCOMPLETE", f"{path}:{lineno}: expected JSON object")
      tile = uint(row, "tile")
      lane = uint(row, "lane", 4)
      edge = uint(row, "edge_ordinal")
      words = row["words"]
      if (
        type(words) is not list
        or len(words) != len(abi.CN_RETIRE_WORD_NAMES)
        or any(type(w) is not int or not 0 <= w < 1 << 32 for w in words)
      ):
        fail(f"{path}:{lineno}: invalid retirement words")
      records.append((tile, abi.NativeRetirement(lane=lane, edge_ordinal=edge, words=tuple(words))))
    except CaptureError:
      raise
    except (KeyError, TypeError, ValueError, PackageError) as exc:
      raise CaptureError("INCOMPLETE", f"{path}:{lineno}: malformed retirement record: {exc}") from exc
  return records


def _read_scenario(scenario: Path) -> dict[str, Any]:
  if not scenario.is_file():
    raise CaptureError("INCOMPLETE", f"missing scenario: {scenario}")
  try:
    # The strict loader the runner and the W6 case loader already use. Line numbers in config.py
    # are sealed protocol anchors, so this must not add a helper above them.
    doc = yaml.load(scenario.read_bytes(), Loader=_StrictHwYamlLoader)
  except (OSError, ValueError, yaml.YAMLError) as exc:
    raise CaptureError("input_error", f"invalid scenario {scenario}: {exc}") from exc
  if not isinstance(doc, dict):
    raise CaptureError("input_error", f"expected scenario mapping in {scenario}")
  return doc


def _build_schedule(
  scenario: Path,
  *,
  library: Path | None,
  config: Path | None = None,
  require_library: bool,
  doc: dict[str, Any] | None = None,
) -> CuSchedule:
  if doc is None:
    doc = _read_scenario(scenario)
  if doc.get("schema") != "cn_cu_onetile/v1" and not (
    "schema" not in doc and isinstance(doc.get("case"), str) and doc["case"] in NATIVE_CASES
  ):
    raise CaptureError("input_error", f"unsupported scenario schema in {scenario}")
  try:
    if "schema" in doc:
      plan_doc = doc
    else:
      plan_doc, _, _ = resolve_case(doc)
    target_name = plan_doc.get("target")
    if not isinstance(target_name, str) or not target_name:
      raise CosimInputError(f"invalid target in {scenario}")
    resolved_config = (
      REPO_ROOT / "hardware/coral_nexus/configs" / f"{target_name}.yaml" if config is None else config
    )
    return CuSchedule(doc, scenario, resolved_config, library, 1, require_library=require_library)
  except CosimInputError as exc:
    raise CaptureError("input_error", str(exc)) from exc
  except (OSError, PackageError) as exc:
    raise CaptureError("INCOMPLETE", f"missing or malformed scenario artifact: {exc}") from exc


def _check_run_seal(
  out: Path, *, manifest_keys: frozenset[str] = _MANIFEST_KEYS
) -> tuple[dict[str, Any], dict[str, Any], str, str]:
  if not out.is_dir():
    raise CaptureError("INCOMPLETE", f"missing run directory: {out}")
  incomplete = out / "incomplete.json"
  if incomplete.exists():
    raise CaptureError("INCOMPLETE", f"incomplete run marker present: {incomplete}")
  run_end_path = out / "run_end.json"
  run_end = _read_json_object(run_end_path)
  if run_end.get("schema") != RUN_END_SCHEMA:
    raise CaptureError(
      "input_error", f"{run_end_path}: wrong schema {run_end.get('schema')!r}, expected {RUN_END_SCHEMA!r}"
    )
  missing_keys = sorted(_RUN_END_KEYS - set(run_end))
  if missing_keys:
    raise CaptureError("INCOMPLETE", f"{run_end_path}: missing fields {', '.join(missing_keys)}")
  extra_keys = sorted(set(run_end) - _RUN_END_KEYS)
  if extra_keys:
    raise CaptureError("input_error", f"{run_end_path}: unexpected fields {', '.join(extra_keys)}")
  verdict = run_end["verdict"]
  if verdict == "INCOMPLETE":
    raise CaptureError("INCOMPLETE", f"{run_end_path}: run verdict is INCOMPLETE")
  if verdict != "PASS":
    fail(f"{run_end_path}: run verdict is {verdict!r}, expected 'PASS'")
  report_path = out / "report.json"
  manifest_path = out / "manifest.json"
  for required in (report_path, manifest_path):
    if not required.is_file():
      raise CaptureError("INCOMPLETE", f"missing sealed run file: {required}")
  report_sha = file_sha256(report_path)
  manifest_sha = file_sha256(manifest_path)
  if run_end["report_sha256"] != report_sha:
    raise CaptureError("input_error", f"{run_end_path}: report_sha256 does not match {report_path}")
  if run_end["manifest_sha256"] != manifest_sha:
    raise CaptureError("input_error", f"{run_end_path}: manifest_sha256 does not match {manifest_path}")
  top_report = _read_json_object(report_path)
  top_manifest = _read_json_object(manifest_path)
  top_verdict = top_report.get("verdict")
  if top_verdict == "INCOMPLETE":
    raise CaptureError("INCOMPLETE", f"{report_path}: verdict is INCOMPLETE")
  if top_verdict != "PASS":
    fail(f"{report_path}: verdict is {top_verdict!r}, expected 'PASS'")
  if not isinstance(top_report.get("runs"), dict):
    raise CaptureError("INCOMPLETE", f"{report_path}: missing or invalid 'runs' mapping")
  missing_manifest = sorted(manifest_keys - set(top_manifest))
  if missing_manifest:
    raise CaptureError("INCOMPLETE", f"{manifest_path}: missing fields {', '.join(missing_manifest)}")
  extra_manifest = sorted(set(top_manifest) - manifest_keys)
  if extra_manifest:
    raise CaptureError("input_error", f"{manifest_path}: unexpected fields {', '.join(extra_manifest)}")
  return top_manifest, top_report, report_sha, manifest_sha


def _check_evidence_files(dest: Path) -> dict[str, str]:
  for run in ("normal", "passive"):
    for member in EVIDENCE:
      path = dest / run / member
      if not path.is_file():
        raise CaptureError("INCOMPLETE", f"missing raw evidence file: {path}")
  for member in PASSIVE_ONLY:
    path = dest / "passive" / member
    if not path.is_file():
      raise CaptureError("INCOMPLETE", f"missing raw evidence file: {path}")
  return evidence_digests(dest)


def _check_published_digests(
  report: dict[str, Any], report_path: Path, dest: Path, actual_evidence: dict[str, str]
) -> None:
  if "edges_sha256" not in report or "evidence_sha256" not in report:
    raise CaptureError("INCOMPLETE", f"{report_path}: missing edges_sha256 or evidence_sha256")
  published_evidence = report["evidence_sha256"]
  if not isinstance(published_evidence, dict):
    raise CaptureError("INCOMPLETE", f"{report_path}: invalid evidence_sha256 mapping")
  actual_edges = actual_evidence["passive/edges.jsonl"]
  if report["edges_sha256"] != actual_edges:
    raise CaptureError(
      "input_error", f"{dest / 'passive/edges.jsonl'}: digest differs from {report_path} edges_sha256"
    )
  missing_members = sorted(set(actual_evidence) - set(published_evidence))
  if missing_members:
    raise CaptureError(
      "INCOMPLETE", f"{report_path}: incomplete evidence_sha256 missing {', '.join(missing_members)}"
    )
  extra_members = sorted(set(published_evidence) - set(actual_evidence))
  if extra_members:
    raise CaptureError(
      "input_error", f"{report_path}: unexpected evidence_sha256 keys {', '.join(extra_members)}"
    )
  for member, digest in actual_evidence.items():
    if published_evidence[member] != digest:
      raise CaptureError(
        "input_error", f"{dest / member}: digest differs from {report_path} evidence_sha256[{member!r}]"
      )


def _extract_identity(manifest_path: Path) -> dict[str, Any]:
  manifest = _read_json_object(manifest_path)
  for field in ("mode", "admissions", "nonce"):
    if field not in manifest:
      raise CaptureError("INCOMPLETE", f"{manifest_path}: missing field {field!r}")
    del manifest[field]
  return manifest


def _build_identity(identity: dict[str, Any]) -> dict[str, Any]:
  return {key: identity[key] for key in _BUILD_KEYS}


def _resolve_base_identity(
  resolved_base: dict[str, Any] | None, base_identity: dict[str, Any] | None, dest: Path
) -> dict[str, Any] | None:
  if base_identity is not None:
    return base_identity
  if resolved_base is None:
    return None
  candidate = resolved_base.get("build_identity")
  if isinstance(candidate, dict):
    missing = [key for key in _BUILD_KEYS if not candidate.get(key)]
    if missing:
      raise CaptureError(
        "INCOMPLETE", f"{dest}: base build_identity missing field(s): {', '.join(missing)}"
      )
    return candidate
  sibling_manifest = dest.with_name("base") / "passive/manifest.json"
  base_ev = resolved_base.get("evidence_sha256")
  base_manifest_sha = base_ev.get("passive/manifest.json") if isinstance(base_ev, dict) else None
  if (
    isinstance(base_manifest_sha, str)
    and sibling_manifest.is_file()
    and file_sha256(sibling_manifest) == base_manifest_sha
  ):
    return _extract_identity(sibling_manifest)
  raise CaptureError(
    "INCOMPLETE", f"{dest}: base result lacks authenticated build_identity for cross-run verification"
  )


def _check_build_match(identity: dict[str, Any], base_identity: dict[str, Any] | None, dest: Path) -> None:
  if base_identity is None:
    return
  for key in _BUILD_KEYS:
    if identity.get(key) != base_identity.get(key):
      fail(f"{dest}: cross-run stitching detected: {key!r} differs from base capture")


def _authenticate_identity(
  schedule: CuSchedule,
  mode: str,
  launch: CuLaunch,
  inject: dict[str, Any],
  dest: Path,
  *,
  base_identity: dict[str, Any] | None,
) -> tuple[dict[str, Any], dict[str, Any]]:
  normal_id = _extract_identity(dest / "normal/manifest.json")
  passive_id = _extract_identity(dest / "passive/manifest.json")
  if not same_json(normal_id, passive_id):
    raise CaptureError("input_error", f"{dest}: normal and passive manifest identities differ")
  for key in _BUILD_KEYS:
    if key not in passive_id or not passive_id[key]:
      raise CaptureError("INCOMPLETE", f"{dest / 'passive/manifest.json'}: missing build field {key!r}")
  _check_build_match(passive_id, base_identity, dest)
  if schedule.library is not None:
    expected = schedule.identity(mode, launch, inject)
  else:
    expected = schedule.identity_without_library(mode, launch, inject, passive_id)
  if set(passive_id) != set(expected):
    missing = sorted(set(expected) - set(passive_id))
    if missing:
      raise CaptureError(
        "INCOMPLETE", f"{dest / 'passive/manifest.json'}: missing identity fields {', '.join(missing)}"
      )
    extra = sorted(set(passive_id) - set(expected))
    raise CaptureError(
      "input_error", f"{dest / 'passive/manifest.json'}: unexpected identity fields {', '.join(extra)}"
    )
  for field, expected_val in expected.items():
    if not same_json(passive_id[field], expected_val):
      raise CaptureError(
        "input_error",
        f"{dest / 'passive/manifest.json'}: identity field {field!r} differs from resolved plan",
      )
  return expected, passive_id


def _check_n1_outputs_and_retirements(
  dest: Path,
  launch: CuLaunch,
  window: dict[str, Any],
  retirements: Sequence[tuple[int, abi.NativeRetirement]],
) -> None:
  admissions = {(a["owner"]["ctx_slot"], a["owner"]["ctx_generation"]): a for a in window["admissions"]}
  image = launch.program.image
  text_base = image.view["image"]["link_layout"]["text_base"]
  stats, errors = check_retirements(retirements, admissions, image.text, text_base)
  if errors or stats.keys() != launch.cases.keys():
    fail(f"{dest}: missing or invalid sealed retirement: {errors}")
  grade_results(dest, window, launch.cases, multi=False)


@dataclass(frozen=True)
class CuExpected:
  """Independent answer for one Context, with names local to its sealed role."""

  outputs: dict[str, bytes]
  vme_flags: int
  rvv_flags: int


def _owner_flags(window: dict) -> dict[int, tuple[int, int]]:
  owners = {
    (uint(row["owner"], "ctx_slot", 1), uint(row["owner"], "ctx_generation", 16))
    for row in window["admissions"]
  }
  result: dict[int, tuple[int, int]] = {}
  for row in window["flags"]:
    ctx = uint(row, "ctx_slot", 1)
    if ctx in result or (ctx, uint(row, "ctx_generation", 16)) not in owners:
      fail("flag snapshot differs from admitted owner")
    result[ctx] = uint(row, "vme", 5), uint(row, "rvv", 5)
  if len(result) != len(window["admissions"]):
    raise CaptureError("INCOMPLETE", "missing terminal flags")
  return result


def grade_results(dest: Path, window: dict, cases: dict[int, Any], *, multi: bool) -> None:
  """Compare after both handles are closed. Equal flag values never identify a producer."""
  flags = _owner_flags(window)
  if flags.keys() != cases.keys() or any(type(ctx) is not int for ctx in cases):
    fail("oracle Contexts differ from admitted owners")
  expected = {
    (f"ctx{ctx}_{key}" if multi else key): (ctx, data)
    for ctx, case in cases.items()
    for key, data in case.outputs.items()
  }
  if not expected or expected.keys() != window["outputs"].keys():
    fail(f"{dest}: output bindings differ from independent oracle")
  for name, (ctx, data) in expected.items():
    path = dest / "passive" / f"{name}.bin"
    if not path.is_file():
      raise CaptureError("INCOMPLETE", f"missing output bytes: {path}")
    want = cases[ctx].vme_flags, cases[ctx].rvv_flags
    if not isinstance(data, bytes) or any(type(f) is not int or not 0 <= f < 32 for f in want):
      raise CaptureError("input_error", "invalid independent oracle answer")
    errors = grade_output(data, path.read_bytes(), want, flags[ctx])
    if errors:
      fail(f"{dest}: {name}: {errors[:3]}")


def _linked_path(progress: dict) -> Iterator[int]:
  """Expand only the disjoint bounded loops accepted by the linked-word proof."""
  start = 0
  for loop in progress["loops"]:
    yield from range(start, loop["header_offset"], 4)
    start = loop["branch_offset"] + 4
    for _ in range(loop["trip_count"]):
      yield from range(loop["header_offset"], start, 4)
  yield from range(start, 4 * progress["instruction_count"], 4)


def _check_retired_path(
  launch: InputLaunch,
  retired: list[tuple[int, abi.NativeRetirement]],
  deliveries: list[dict],
  pins: tuple[int, ...],
  plans: dict[int, Selection],
) -> None:
  progress = launch.progress
  expected = {ctx: enumerate(_linked_path(progress)) for ctx in pins}
  waits = {
    (ctx, r["action"], r["incarnation"]): r["wait_seq"]
    for ctx in pins
    for r in (plans[ctx].progress if plans else progress)["deliveries"]
  }
  # The WAIT itself may retire before an ACK. It is its *successor* that cannot cross
  # the pending token. Static ordinals start at one and native op_seq starts at zero.
  barriers = {
    (r["ctx_slot"], waits[r["ctx_slot"], r["action"], r["incarnation"]]): r["published"] for r in deliveries
  }
  if len(barriers) != len(waits):
    fail("missing per-owner output WAIT")
  previous = dict.fromkeys(pins, 0)
  base = launch.program.setup.text_base
  for _, record in retired:
    ctx, seq = record.field("ctx_slot"), record.field("op_seq")
    if (
      next(expected[ctx], None) != (seq, record.field("pc") - base)
      or record.edge_ordinal < previous[ctx]
    ):
      fail("retirement differs from the linked dynamic path")
    previous[ctx] = record.edge_ordinal
    if record.edge_ordinal < barriers.pop((ctx, seq), 0):
      fail("instruction after output WAIT retired before the matching terminal")
  if plans and any(plan.rejected for plan in plans.values()):
    # Multi-VME isolates the faulting ROB entry. N1 instead retires it as a trap.
    multi = launch.program.target["capabilities"]["physical_instance_count"] > 1
    if len(retired) != progress["selection"]["submit_seq"] - int(multi):
      fail("fault retirement did not stop at the selected submit")
  elif barriers or any(next(path, None) is not None for path in expected.values()):
    raise CaptureError("INCOMPLETE", "missing retirement from the linked dynamic path")


def regrade_inputs(
  launch: InputLaunch,
  dest: Path,
  *,
  oracle: Callable[[Mapping[str, bytes]], dict[int, CuExpected]] | None = None,
) -> dict:
  """Reopen a raw pair without running the DUT or trusting any published verdict.

  The caller supplies the independent calculation, never a path from the scenario.
  This checks functional results only; a raw pair is not a W7 measurement.
  """
  normal, passive = dest / "normal", dest / "passive"
  program = launch.program
  instances = program.target["capabilities"]["physical_instance_count"]
  multi = instances > 1
  kernel = program.image.view["binding_manifest"]["kernels"][0]
  if report_digest(launch.progress) != kernel["cu_progress"]["sha256"]:
    raise CaptureError("input_error", "unverified CU progress proof")
  expected_inputs = {name: hashlib.sha256(data).hexdigest() for name, data in launch.inputs.items()}
  if expected_inputs != launch.identity["inputs_sha256"]:
    raise CaptureError("input_error", "input bytes changed since launch resolution")
  for run in (normal, passive):
    if not same_json(_extract_identity(run / "manifest.json"), launch.identity):
      raise CaptureError("input_error", f"{run}: wrong release, schedule, build or input identity")
  rows, window = read_pair(normal, passive, instances=instances)
  services = _read_json_object(normal / "services.json")
  if not same_json(services, _read_json_object(passive / "services.json")):
    fail("passive observation changed the service transcript")
  writable = output_bindings(program)
  pins = tuple(writable)
  retired = _read_retirements(passive / "retirements.jsonl")
  try:
    if services["residual_pending"] or services["unclosed"]:
      raise CaptureError("INCOMPLETE", "unsettled CU services")
    plans = resolve_selections(launch, pins)
    rejected = next((p for p in plans.values() if p.rejected), None)
    if "injection" in services or services["cycles"] != window["group_end_cycle"]:
      fail("injected or inconsistent input-only completion window")
    check_admissions(program, pins, window, services, multi=multi, require_overlap=False)
    owners = {(a["owner"]["ctx_slot"], a["owner"]["ctx_generation"]): a for a in window["admissions"]}
    if rejected is None:
      if services["faults"]:
        fail("unexpected input-only fault")
      check_task_events(services["task_events"], owners)
      successful = retired
    else:
      check_rejection(rejected, window, services)
      if any(path.suffix == ".bin" for run in (normal, passive) for path in run.iterdir()):
        fail("unexpected output file on fault")
      if multi:
        # The full ordinary prefix and the isolated, unretired faulting entry
        # are authenticated independently below using the P1 closure stream.
        successful = retired
      else:
        tile, trap = retired[-1]
        offset = trap.field("pc") - program.setup.text_base
        if (
          tile
          or (trap.field("ctx_slot"), trap.field("ctx_generation")) not in owners
          or trap.field("trap") != 1
          or trap.field("subop_id")
          or not 0 <= offset <= len(program.image.text) - 4
          or struct.unpack_from("<I", program.image.text, offset)[0] != trap.field("instruction")
        ):
          fail("selection rejection lacks a matching sealed trap")
        successful = retired[:-1]
    stats, errors = check_retirements(successful, owners, program.image.text, program.setup.text_base)
    if (
      errors
      or stats.keys() != writable.keys()
      or len(retired) != services["retirements"]
      or len(retired) != window["status"]["0"]["retire_records"]
    ):
      fail("retirements differ from admitted program or completion counts")
    delivery, slices, reuse = check_r5_delivery(
      rows, window, launch, services["requests"], retired, passive, plans
    )
    _check_retired_path(launch, retired, delivery, pins, plans)
    if rejected is not None:
      return {
        "verdict": "FAULT",
        "execution": "FAULT",
        "numerics": "NOT_EVALUATED",
        "performance": "NOT_EVALUATED",
        "faults": services["faults"],
        "outputs": window["outputs"],
        "flags": window["flags"],
        "retirements": len(retired),
        "cycles": services["cycles"],
      }
    sizes = {name: b.size_bytes for views in writable.values() for name, b in views.items()}
    if sizes.keys() != window["outputs"].keys() or any(
      (passive / f"{name}.bin").stat().st_size != size for name, size in sizes.items()
    ):
      fail("output names or extents differ from writable bindings")
    if oracle is None:
      _owner_flags(window)
  except (KeyError, IndexError, OSError, TypeError, AttributeError) as exc:
    raise CaptureError("INCOMPLETE", f"missing or malformed CU evidence: {exc}") from exc
  if oracle is not None:
    grade_results(dest, window, oracle(MappingProxyType(launch.inputs)), multi=multi)
  grade = "NOT_EVALUATED" if oracle is None else "PASS"
  return {
    "verdict": grade,
    "execution": "DONE",
    "numerics": grade,
    "performance": "NOT_EVALUATED",
    "deliveries": delivery,
    **({"selections": [plans[c].witness(c) for c in pins]} if plans else {}),
    **({"slices": slices} if slices is not None else {}),
    **({"frame_reuse": reuse} if reuse is not None else {}),
    "outputs": window["outputs"],
    "flags": window["flags"],
    "retirements": len(retired),
    "cycles": services["cycles"],
  }


def _check_published_case(
  report: dict[str, Any],
  report_path: Path,
  *,
  witnesses: dict[str, Any],
  window: dict[str, Any],
  services: dict[str, Any],
  inject: dict[str, Any],
  require_extended: bool,
) -> None:
  for field in ("witnesses", "flags", "outputs", "retirements", "cycles", "withheld"):
    if field not in report:
      raise CaptureError("INCOMPLETE", f"{report_path}: missing required field {field!r}")
  if not same_json(report["witnesses"], witnesses):
    fail(f"{report_path}: published witnesses differ from recomputed capture")
  if report["flags"] != window["flags"]:
    fail(f"{report_path}: published flags differ from window.json")
  if report["outputs"] != window["outputs"]:
    fail(f"{report_path}: published outputs differ from window.json")
  if report["retirements"] != services["retirements"]:
    fail(f"{report_path}: published retirements differ from services.json")
  if report["cycles"] != services["cycles"]:
    fail(f"{report_path}: published cycles differ from services.json")
  if report["withheld"] != services["withheld"]:
    fail(f"{report_path}: published withheld differs from services.json")
  if require_extended:
    for field in ("admissions", "inject", "retirement_identity_sha256"):
      if field not in report:
        raise CaptureError("INCOMPLETE", f"{report_path}: missing required field {field!r}")
  if "admissions" in report and report["admissions"] != window["admissions"]:
    fail(f"{report_path}: published admissions differ from window.json")
  if "inject" in report and not same_json(report["inject"], inject):
    fail(f"{report_path}: published inject differs from resolved schedule")
  if "retirement_identity_sha256" in report and report["retirement_identity_sha256"] != services.get(
    "retirement_identity_sha256"
  ):
    fail(f"{report_path}: published retirement_identity_sha256 differs from services.json")


def _regrade_missing_policy(
  dest: Path, inject: dict[str, Any], *, published_top: dict[str, Any] | None
) -> dict[str, Any]:
  report_path = dest / "report.json"
  report = _read_json_object(report_path)
  if published_top is not None and not same_json(published_top, report):
    fail(f"{report_path}: case report differs from top-level report.json")
  expected = {
    "kind": "missing_policy",
    "drive_rc": abi.CN_ERR_STATE,
    "posedge_count": 0,
    "verdict": "REJECTED_BEFORE_DRIVE",
  }
  if report != expected:
    fail(f"{report_path}: missing_policy report differs from pre-drive refusal contract")
  return {
    "kind": "missing_policy",
    "verdict": "REJECTED_BEFORE_DRIVE",
    "drive_rc": abi.CN_ERR_STATE,
    "posedge_count": 0,
    "evidence_sha256": {},
    "inject": inject,
  }


@dataclass(slots=True)
class AuthenticatedMulti:
  """Authenticated raw multi-instance pair and recomputed witnesses for mutation sweeps."""

  rows: list[dict[str, Any]]
  window: dict[str, Any]
  positive: dict[str, Any]
  check_args: dict[str, Any]
  edges_sha256: str
  retirements_sha256: str
  base_edges_sha256: str | None
  stream: bool
  instances: int


def _check_case_directory(dest: Path) -> None:
  if not dest.is_dir():
    raise CaptureError("INCOMPLETE", f"missing case directory: {dest}")
  for marker in (
    dest / "incomplete.json",
    dest / "normal/incomplete.json",
    dest / "passive/incomplete.json",
  ):
    if marker.exists():
      raise CaptureError("INCOMPLETE", f"incomplete capture marker present: {marker}")


def _regrade_case_inner(
  schedule: CuSchedule,
  mode: str,
  name: str,
  dest: Path,
  *,
  launch: CuLaunch | None = None,
  inject: dict[str, Any] | None = None,
  base: dict[str, Any] | None = None,
  base_identity: dict[str, Any] | None = None,
  published_top: dict[str, Any] | None = None,
  retain_multi: bool = False,
) -> tuple[dict[str, Any], dict[str, Any] | None, AuthenticatedMulti | None]:
  if mode not in schedule.modes:
    raise CaptureError("input_error", f"{dest}: unscheduled mode {mode!r}")
  _check_case_directory(dest)

  instances = schedule.instances
  multi = instances > 1
  w6 = schedule.w6

  # Resolve launch, inject and base dependence independently of report.json.
  resolved_base = base
  resolved_base_identity = base_identity
  try:
    if launch is None or inject is None:
      if w6 is not None:
        if name != w6["case"]:
          raise CaptureError("input_error", f"{dest}: unexpected W6 case {name!r}")
        launch = schedule.compile(mode) if launch is None else launch
        inject = stimulus(w6, launch.kernel)
      elif instances == 4 and mode == "dual" and name in ("hold", "reversed"):
        if resolved_base is None:
          base_dest = dest.with_name("base")
          if not base_dest.is_dir():
            raise CaptureError("INCOMPLETE", f"missing base case {base_dest} required for {dest}")
          resolved_base, resolved_base_identity, _ = _regrade_case_inner(schedule, mode, "base", base_dest)
        if name == "hold":
          launch = schedule.compile(mode) if launch is None else launch
          inject = quad_hold(resolved_base)
        else:
          launch = schedule.compile(mode, reverse=True)
          inject = {}
      else:
        launch = schedule.compile(mode) if launch is None else launch
        planned = dict(stimuli(schedule.doc, launch.kernel, mode))
        if name not in planned:
          raise CaptureError("input_error", f"{dest}: unscheduled case {mode}/{name}")
        inject = dict(planned[name])
        stream = operand_stream(launch.kernel["setup_policy"])
        needs_base = inject.get("kind") == "overlap" or (stream and name != "base")
        if needs_base and resolved_base is None:
          base_dest = dest.with_name("base")
          if not base_dest.is_dir():
            raise CaptureError("INCOMPLETE", f"missing base case {base_dest} required for {dest}")
          resolved_base, resolved_base_identity, _ = _regrade_case_inner(
            schedule, mode, "base", base_dest, launch=launch
          )
        if inject.get("kind") == "overlap":
          assert resolved_base is not None
          inject = resolve_overlap_inject(inject, resolved_base["witnesses"], stream=stream)
  except CosimInputError as exc:
    raise CaptureError("input_error", str(exc)) from exc

  if inject.get("kind") == "missing_policy":
    return _regrade_missing_policy(dest, inject, published_top=published_top), None, None

  resolved_base_identity = _resolve_base_identity(resolved_base, resolved_base_identity, dest)
  # Authenticate case report presence and raw evidence digests before parsing edges.jsonl,
  # so a tampered byte in edges.jsonl or any raw member surfaces as input_error.
  report_path = dest / "report.json"
  report = _read_json_object(report_path)
  actual_evidence = _check_evidence_files(dest)
  _check_published_digests(report, report_path, dest, actual_evidence)
  if published_top is not None:
    _check_published_digests(published_top, dest.parents[1] / "report.json", dest, actual_evidence)
  verdict = report.get("verdict")
  if verdict == "INCOMPLETE":
    raise CaptureError("INCOMPLETE", f"{report_path}: case verdict is INCOMPLETE")
  if verdict != "PASS":
    fail(f"{report_path}: case verdict is {verdict!r}, expected 'PASS'")

  expected_identity, passive_identity = _authenticate_identity(
    schedule, mode, launch, inject, dest, base_identity=resolved_base_identity
  )

  normal, passive = dest / "normal", dest / "passive"
  normal_services = _read_json_object(normal / "services.json")
  services = _read_json_object(passive / "services.json")
  if not same_json(normal_services, services):
    fail(f"{dest}: passive observation changed services.json")

  stream = operand_stream(launch.kernel["setup_policy"])
  require_extended = stream or w6 is not None or instances == 4
  pins = tuple(launch.cases)

  # Grade raw capture pair through the production checkers.
  retained: AuthenticatedMulti | None = None
  if w6 is not None:
    witnesses = regrade_terminals(normal, passive, **launch.grading_inputs(expected_identity, w6))
    window = _read_json_object(passive / "window.json")
    rows: list[dict[str, Any]] | None = None
  else:
    rows, window = read_pair(normal, passive, instances=instances)

  try:
    if services["residual_pending"] or services["unclosed"]:
      raise CaptureError(
        "INCOMPLETE",
        f"{passive / 'services.json'}: residual_pending={services['residual_pending']} "
        f"unclosed={services['unclosed']}",
      )
    if services["cycles"] != window["group_end_cycle"]:
      fail(f"{dest}: services.json cycles differs from window.json group_end_cycle")
    retirements = _read_retirements(passive / "retirements.jsonl")
    if (
      services["retirements"] != len(retirements)
      or services["retirements"] != window["status"]["0"]["retire_records"]
    ):
      fail(f"{dest}: retirement count differs across services.json, window.json and retirements.jsonl")
    if require_extended:
      actual_ret_id = retirement_identity(retirements)
      if services.get("retirement_identity_sha256") != actual_ret_id:
        fail(f"{dest}: services.json retirement_identity_sha256 differs from retirements.jsonl")
    check_admissions(launch.program, pins, window, services, multi=multi)
    check_delay_services(inject, services)

    if w6 is not None:
      if window["flags"] or window["outputs"]:
        fail(f"{dest}: cancelled W6 Task emitted flags or outputs")
    elif not multi:
      expected_reject = inject.get("kind") in REJECT_KINDS
      if not expected_reject:
        if services["faults"]:
          fail(f"{dest}: unexpected DUT fault: {services['faults']}")
        _check_n1_outputs_and_retirements(dest, launch, window, retirements)
      assert rows is not None
      witnesses = grade_n1(rows, window, launch.cases, launch.kernel, services, launch.progress, inject)
    else:
      if services["faults"]:
        fail(f"{dest}: unexpected DUT fault: {services['faults']}")
      admissions_map = {
        (a["owner"]["ctx_slot"], a["owner"]["ctx_generation"]): a for a in window["admissions"]
      }
      check_task_events(services["task_events"], admissions_map)
      if instances == 4 and services["retirements"] != len(pins) * sum(
        launch.progress["effective_forms"].values()
      ):
        fail(f"{dest}: quad retirement count differs from effective ELF forms")
      injection = (
        inject | {"delays": services["delays"], "withheld": services["withheld"]}
        if stream
        else inject or None
      )
      check_args: dict[str, Any] = {
        "instances": instances,
        "programs": dict.fromkeys(pins, launch.program),
        "kernels": dict.fromkeys(pins, launch.kernel),
        "cases": launch.cases,
        "progress": dict.fromkeys(pins, launch.progress),
        "external": services["requests"],
        "retirements": passive / "retirements.jsonl",
        "injection": injection,
      }
      assert rows is not None
      witnesses = check_multi(rows, window, **check_args)
      if (
        instances == 4
        and witnesses["quad"]["retirement_identity_sha256"] != services["retirement_identity_sha256"]
      ):
        fail(f"{dest}: quad retirement identity differs from services.json")
      if retain_multi:
        retained = AuthenticatedMulti(
          rows=rows,
          window=window,
          positive=witnesses,
          check_args=check_args,
          edges_sha256=actual_evidence["passive/edges.jsonl"],
          retirements_sha256=actual_evidence["passive/retirements.jsonl"],
          base_edges_sha256=None if resolved_base is None else resolved_base["edges_sha256"],
          stream=stream,
          instances=instances,
        )
  except CaptureError:
    raise
  except (KeyError, IndexError, TypeError, ValueError) as exc:
    raise CaptureError("INCOMPLETE", f"{dest}: missing or malformed persisted field: {exc}") from exc

  if published_top is not None and not same_json(published_top, report):
    fail(f"{report_path}: case report differs from top-level report.json")
  _check_published_case(
    report,
    report_path,
    witnesses=witnesses,
    window=window,
    services=services,
    inject=inject,
    require_extended=require_extended,
  )

  result: dict[str, Any] = {
    "witnesses": witnesses,
    "evidence_sha256": actual_evidence,
    "edges_sha256": actual_evidence["passive/edges.jsonl"],
    "outputs": window["outputs"],
    "flags": window["flags"],
    "cycles": services["cycles"],
    "retirements": services["retirements"],
    "inject": inject,
    "withheld": services["withheld"],
    "admissions": window["admissions"],
    "build_identity": _build_identity(passive_identity),
  }
  if require_extended:
    result["retirement_identity_sha256"] = services["retirement_identity_sha256"]
  if stream and inject and w6 is None:
    if resolved_base is None:
      raise CaptureError("INCOMPLETE", f"{dest}: missing base result for pipeline control comparison")
    check_pipeline_replay(resolved_base, result)
  if instances == 4 and w6 is None and name != "base":
    if resolved_base is None:
      raise CaptureError("INCOMPLETE", f"{dest}: missing base result for quad control comparison")
    compare_quad(resolved_base, result, name)

  return result, passive_identity, retained


def regrade_case(
  scenario: Path, dest: Path, *, base: dict[str, Any] | None = None, library: Path | None = None
) -> dict[str, Any]:
  """Read-only regrade of one case directory (<run>/<mode>/<name>)."""
  schedule = _build_schedule(scenario, library=library, require_library=library is not None)
  result, _, _ = _regrade_case_inner(schedule, dest.parent.name, dest.name, dest, base=base)
  return result


def authenticate_multi_case(
  scenario: Path, dest: Path, *, base: dict[str, Any] | None = None, library: Path | None = None
) -> AuthenticatedMulti:
  """Authenticate a multi-instance pair and retain its rows for mutation sweeps."""
  schedule = _build_schedule(scenario, library=library, require_library=library is not None)
  if schedule.instances <= 1 or schedule.w6 is not None:
    raise CaptureError("input_error", f"{scenario}: expected a multi-instance oneTile scenario")
  _, _, retained = _regrade_case_inner(
    schedule, dest.parent.name, dest.name, dest, base=base, retain_multi=True
  )
  assert retained is not None
  return retained


def authenticate_terminal_case(
  scenario: Path, config: Path, library: Path, dest: Path
) -> tuple[TerminalCapture, dict[str, Any]]:
  """Authenticate a W6 terminal pair through production regrade and return capture for mutations."""
  schedule = _build_schedule(scenario, library=library, config=config, require_library=True)
  if schedule.w6 is None:
    raise CaptureError("input_error", f"{scenario}: expected a W6 terminal scenario")
  graded, _, _ = _regrade_case_inner(schedule, dest.parent.name, dest.name, dest)
  kwargs = terminal_kwargs(scenario, config, library)
  capture = read_terminal_capture(dest / "normal", dest / "passive", **kwargs)
  return capture, graded


def _check_run_members(out: Path, top_report: dict, expected_keys: list[str]) -> None:
  published_runs: dict[str, Any] = top_report["runs"]
  missing_cases = [k for k in expected_keys if k not in published_runs]
  if missing_cases:
    raise CaptureError(
      "INCOMPLETE", f"{out / 'report.json'}: missing expected case(s): {', '.join(missing_cases)}"
    )
  expected_set = set(expected_keys)
  extra_cases = sorted(set(published_runs) - expected_set)
  if extra_cases:
    raise CaptureError(
      "input_error", f"{out / 'report.json'}: unexpected extra case(s): {', '.join(extra_cases)}"
    )

  expected_modes = {key.partition("/")[0] for key in expected_keys}
  for child in sorted(out.iterdir()):
    if not child.is_dir():
      continue
    if child.name not in expected_modes:
      raise CaptureError("input_error", f"{child}: unexpected mode directory outside schedule")
    for sub in sorted(child.iterdir()):
      if sub.is_dir() and f"{child.name}/{sub.name}" not in expected_set:
        raise CaptureError("input_error", f"{sub}: unexpected case directory outside schedule")
  for key in expected_keys:
    if not (out / key).is_dir():
      raise CaptureError("INCOMPLETE", f"missing expected case directory: {out / key}")


def regrade_plan(scenario: Path, out: Path, *, library: Path) -> dict[str, Any]:
  """Read-only regrade of a sealed oneTile, asymmetric AT-02 or W6 run directory."""
  doc = _read_scenario(scenario)
  if doc.get("schema") == ASYMMETRIC_SCHEMA:
    from hardware.coral_nexus.verification.checkers import cu_asymmetric_check

    return cu_asymmetric_check.regrade_plan(scenario, out, library=library)
  top_manifest, top_report, report_sha, manifest_sha = _check_run_seal(out)
  if not library.is_file():
    raise CaptureError("input_error", f"missing library: {library}")
  schedule = _build_schedule(scenario, library=library, require_library=True, doc=doc)
  actual_lib_sha = file_sha256(library)
  if schedule.meta is None or schedule.meta.get("library_sha256") != actual_lib_sha:
    raise CaptureError("input_error", f"{library}: digest differs from build receipt")
  expected_manifest = {
    "scenario_sha256": schedule.scenario_sha256,
    "library_sha256": actual_lib_sha,
    "config_sha256": file_sha256(schedule.config),
    "release_sha256": file_sha256(schedule.root / "release.yaml"),
    "oracle_sha256": file_sha256(schedule.oracle_path),
  }
  for field, expected_digest in expected_manifest.items():
    if top_manifest[field] != expected_digest:
      raise CaptureError(
        "input_error", f"{out / 'manifest.json'}: {field} differs from independently recomputed digest"
      )

  # Derive expected cases strictly from the scenario and schedule, never from report.json.
  launches: dict[str, CuLaunch] = {}
  expected_keys: list[str] = []
  for mode in schedule.modes:
    try:
      launch = schedule.compile(mode)
    except CosimInputError as exc:
      raise CaptureError("input_error", str(exc)) from exc
    launches[mode] = launch
    if schedule.w6 is not None:
      expected_keys.append(f"{mode}/{schedule.w6['case']}")
    else:
      try:
        names = [name for name, _ in stimuli(schedule.doc, launch.kernel, mode)]
      except CosimInputError as exc:
        raise CaptureError("input_error", str(exc)) from exc
      expected_keys.extend(f"{mode}/{name}" for name in names)
      if schedule.instances == 4 and mode == "dual":
        expected_keys.extend(("dual/hold", "dual/reversed"))

  _check_run_members(out, top_report, expected_keys)
  published_runs = top_report["runs"]

  cases: dict[str, dict[str, Any]] = {}
  identities: dict[str, dict[str, Any] | None] = {}
  for mode in schedule.modes:
    try:
      variant_iter = schedule.variants(mode, launch=launches[mode])
      for name, inject, launch in variant_iter:
        key = f"{mode}/{name}"
        stream = operand_stream(launch.kernel["setup_policy"])
        if inject.get("kind") == "overlap":
          inject = resolve_overlap_inject(inject, cases[f"{mode}/base"]["witnesses"], stream=stream)
        elif inject.get("kind") == "hold_drain":
          inject = quad_hold(cases["dual/base"])
        published_case = published_runs[key]
        if not isinstance(published_case, dict):
          raise CaptureError("INCOMPLETE", f"{out / 'report.json'}: runs[{key!r}] is not an object")
        base_result = None if name == "base" else cases.get(f"{mode}/base")
        base_id = None if name == "base" else identities.get(f"{mode}/base")
        graded, passive_id, _ = _regrade_case_inner(
          schedule,
          mode,
          name,
          out / key,
          launch=launch,
          inject=inject,
          base=base_result,
          base_identity=base_id,
          published_top=published_case,
        )
        cases[key] = graded
        identities[key] = passive_id
    except CosimInputError as exc:
      raise CaptureError("input_error", str(exc)) from exc

  return {
    "schema": REGRADE_SCHEMA,
    "verdict": "PASS",
    "target": schedule.target_name,
    "instances": schedule.instances,
    "cases": cases,
    "report_sha256": report_sha,
    "manifest_sha256": manifest_sha,
  }
