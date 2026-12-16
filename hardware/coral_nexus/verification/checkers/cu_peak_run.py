"""T043-P/Q: generate W5 sources, pin the cold roster, capture or regrade VME diagnostics.

No candidate or performance authority. A successful command means the data are usable;
`saturation` reports separately whether *all* requested launches sustained the nominal rate.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from dataclasses import replace
from pathlib import Path
from uuid import uuid4

import yaml

from hardware.coral_nexus.verification.checkers.cu_edges_check import (
  CaptureError,
  events,
  fail,
  iter_pair_rows,
  owner_key,
  read_r5_entry,
  uint,
)
from hardware.coral_nexus.verification.checkers.cu_execution_check import _r5_waits, _store_masks
from hardware.coral_nexus.verification.checkers.cu_gate_files_v2 import (
  diagnostic_digests,
  digest,
  fields,
  hex_id,
  json_object,
  resolve,
  sha,
)
from hardware.coral_nexus.verification.checkers.cu_gate_peak_v2 import _PROFILE, geometry
from hardware.coral_nexus.verification.checkers.cu_gate_samples_v2 import (
  _PROBES,
  _required_files,
  check_charges,
)
from hardware.coral_nexus.verification.checkers.cu_n1_check import _check_services
from hardware.coral_nexus.verification.checkers.cu_n1_pe_stream import N1_PE_FILE, with_n1_pe
from hardware.coral_nexus.verification.checkers.cu_peak_cases import accumulators, check_programs, make_row
from hardware.coral_nexus.verification.checkers.cu_peak_check import physical
from hardware.coral_nexus.verification.checkers.cu_peak_cohort import (
  AFTER_PEER_INPUT,
  DISPATCH_ORDER,
  check_cohort,
)
from hardware.coral_nexus.verification.checkers.cu_peak_plan import EXPERIMENTS, PROGRAMS, Experiment
from hardware.coral_nexus.verification.checkers.cu_peak_rates import cadence
from hardware.coral_nexus.verification.checkers.cu_peak_sources import sources
from hardware.coral_nexus.verification.checkers.cu_regrade import same_json
from hardware.coral_nexus.verification.checkers.cu_workload_run import (
  PreparedRow,
  capture_pair,
  inventory,
  prepare_row,
)
from hardware.coral_nexus.verification.checkers.cu_workloads_check import ORACLE_DIR, grade_envelope
from hardware.coral_nexus.verification.checkers.rvv_at06_check import iter_retirements_raw
from hardware.coral_nexus.verification.checkers.rvv_supply_join import _issues
from hardware.coral_nexus.verification.checkers.test_cu_workloads import _publish
from hardware.coral_nexus.verification.checkers.test_rvv_supply import _session
from hardware.coral_nexus.verification.contracts import (
  cu_perf_observation_v2 as observation,
  cu_perf_work_v2 as work,
)
from hardware.coral_nexus.verification.contracts.cu_perf_observation_v1 import ObservationError
from pipeline_validator.cosim import abi
from pipeline_validator.cosim.cu_exec_abi import CuExecError
from pipeline_validator.cosim.run import CosimInputError
from pipeline_validator.package import PackageError

_CASES = {x.name: x for x in EXPERIMENTS}
_SCHEMA = "cn_cu_peak_diagnostic_inputs/v1"
_FACTS = {"perf_verdict": "facts_only", "threshold_evaluated": False, "e3": "NOT_EVALUATED"}


def emit(dest: Path) -> dict:
  """Write only into a new tree to be overlaid on a disposable package workspace."""
  if dest.exists() or dest.is_symlink():
    raise CaptureError("input_error", "refuse to reuse the program source directory")
  files = {}
  for p in PROGRAMS:
    for rel, content in sources(p).items():
      path = dest / rel
      path.parent.mkdir(parents=True, exist_ok=True)
      with path.open("x", encoding="utf-8") as stream:
        stream.write(content)
      files[rel] = sha(path)
  return {"sources": files, "programs": {p.name: p.target for p in PROGRAMS}}


def _oracle() -> str:
  files = [Path(__file__).with_name(f"cu_peak_{part}.py") for part in ("plan", "cases")]
  files.extend(
    ORACLE_DIR / f"{name}.py"
    for name in (
      "bitwise_scalar",
      "bitwise_bf16_f32",
      "bitwise_vme_matmul",
      "bitwise_rvv_fp32",
      "vme_kernel_scenarios",
    )
  )
  return digest({p.name: sha(p) for p in files})


def _prepare(
  case: Experiment,
  args: argparse.Namespace,
  inputs: dict,
  batch: str,
  *,
  launch_policy: str = DISPATCH_ORDER,
) -> PreparedRow:
  row = make_row(case)
  p = case.program
  item = prepare_row(row, args.builds, args.packages, inputs, batch)
  if p.n == 1:
    item = with_n1_pe(item)
  check_programs(case, item)
  ident = item.identity
  if ident["numeric_profile_sha256"] != _PROFILE or row.provider != p.provider:
    raise CaptureError("input_error", "foreign calibration provider or numerical contract")
  target = work.Target(p.target, p.mode, ident["library_sha256"], p.n, item.target["capabilities_sha256"])
  role = {
    "mode": p.mode,
    "instance": case.instance,
    "launch_policy": launch_policy,
    "geometry": geometry(target),
    "text": {s: hashlib.sha256(image.text).hexdigest() for s, image in item.images.items()},
    "expected": {
      w.wave_id: {
        "Y": hashlib.sha256(w.case.outputs["Y"]).hexdigest(),
        "vme": w.case.vme_flags,
        "rvv": w.case.rvv_flags,
        "macs": w.case.useful_macs,
      }
      for w in row.waves
    },
  }
  return replace(
    item, identity=ident | {"scenario": ident["scenario"] | {"probe": role}, "oracle_sha256": _oracle()}
  )


def describe(args: argparse.Namespace, *, launch_policy: str = DISPATCH_ORDER) -> dict:
  batch = uuid4().hex
  inputs = inventory(args.builds, args.packages, tuple(map(make_row, EXPERIMENTS)))
  cases = {
    x.name: _prepare(x, args, inputs, batch, launch_policy=launch_policy).identity for x in EXPERIMENTS
  }
  return {"schema": _SCHEMA, "batch": batch, "inputs": inputs, "cases": cases}


def _plan(path: Path, pin: str) -> dict:
  if sha(path) != hex_id(pin, "external input digest"):
    raise CaptureError("input_error", "diagnostic plan differs from the external lock")
  plan = fields(json_object(path), {"schema", "batch", "inputs", "cases"}, "diagnostic plan")
  if plan["schema"] != _SCHEMA:
    raise CaptureError("input_error", "wrong diagnostic input version")
  hex_id(plan["batch"], "diagnostic batch", 32)
  fields(plan["cases"], set(_CASES), "diagnostic roster")
  inputs = fields(
    plan["inputs"], {"schema", "observation_sha256", "tree_sha256", "builds", "releases"}, "inputs"
  )
  if (
    inputs["schema"] != "cn_cu_workload_inputs/v2"
    or inputs["observation_sha256"] != observation.CONTRACT_SHA256
  ):
    raise CaptureError("input_error", "different diagnostic observation contract")
  fields(inputs["builds"], {p.provider for p in PROGRAMS}, "providers")
  fields(inputs["releases"], {f"{p.target}/{p.name}" for p in PROGRAMS}, "programs")
  for release in inputs["releases"].values():
    fields(release, {"release.yaml", "slot_freeze.json", "A/image.elf", "B/image.elf"}, "sealed assets")
  return plan


def _launch_policy(plan: dict) -> str:
  """The one launch policy a complete locked roster fixes. A partial roster opens nothing."""
  policies = set()
  for name, identity in plan["cases"].items():
    try:
      value = identity["scenario"]["probe"]["launch_policy"]
    except (KeyError, TypeError) as exc:
      raise CaptureError("input_error", f"{name}: locked identity declares no launch policy") from exc
    if value not in (DISPATCH_ORDER, AFTER_PEER_INPUT):
      raise CaptureError("input_error", f"{name}: unknown launch policy {value!r}")
    policies.add(value)
  if len(policies) != 1:
    raise CaptureError("input_error", "diagnostic roster mixes launch policies")
  return policies.pop()


def _issue_times(
  passive: Path, last: int, owner: int, seqs: list[int], sites: dict[tuple[int, int], int]
) -> tuple[dict, dict[tuple[int, int], int]]:
  """MAC timings and, per (Context, phase index), the accepted edge of each sealed carrier."""
  # Cold sessions use each Context at most once. An op_seq is unique only within its Context.
  timeline = {}
  for edge, record in iter_retirements_raw(passive / "retirements.jsonl", first_edge=1, last_edge=last):
    timeline[record["ctx_slot"], record["op_seq"]] = record["pc"], record["instruction"], edge
  issued, retired, signalled = {}, {}, {}
  next_seq = [0, 0]
  for dense, _ in _issues(passive / "probe/issue_raw.jsonl", last):
    ctx, edge = uint(dense, "issue_ctx", 1), dense["edge"]
    lanes = events(dense, "lanes")
    if len(lanes) != 4:
      raise CaptureError("INCOMPLETE", "missing C041 issue lanes")
    for i, lane in enumerate(lanes):
      if uint(lane, "lane", 2) != i or uint(lane, "ready", 1) > uint(lane, "valid", 1):
        fail("inconsistent C041 issue lane")
      if not lane["ready"]:
        continue
      seq, pc = uint(lane, "op_seq", 32), uint(lane, "pc", 32)
      if seq != next_seq[ctx]:
        fail("noncontiguous C041 issue order in cold calibration")
      next_seq[ctx] += 1
      row = timeline.pop((ctx, seq), None)
      if not row or row[:2] != (pc, uint(lane, "inst", 32)) or row[2] < edge:
        fail("issue is foreign, duplicated or disagrees with retirement")
      if ctx == owner and seq in seqs:
        issued[seq], retired[seq] = edge, row[2]
      index = sites.get((ctx, pc))
      if index is not None:
        if (ctx, index) in signalled:
          fail("phase signal carrier accepted more than once")
        signalled[ctx, index] = edge
  if timeline:
    raise CaptureError("INCOMPLETE", "retired instruction without C041 issue")
  if list(issued) != seqs:
    fail("reordered probe MAC issue")
  return {"issue_edges": list(issued.values()), "retire_edges": list(retired.values())}, signalled


def _phase_sites(item: PreparedRow) -> dict[tuple[int, int], int]:
  """(Context, PC) -> phase index of every sealed phase.signal carrier of every wave."""
  sites = {}
  for w in item.row.waves:
    base = item.images[w.slot].view["image"]["link_layout"]["text_base"]
    for site in item.progress[w.slot]["helper_sites"]:
      if site["csr"] == "nexus.phase.signal" and site["operand"] in (0, 1):
        sites[w.ctx, base + site["pc"]] = site["operand"]
  return sites


def _services(
  case: Experiment, item: PreparedRow, passive: Path, window: dict, signalled: dict[tuple[int, int], int]
) -> tuple[dict, list[dict]]:
  """Validate the tile-wide buses once, independently of per-instance PE attribution."""
  n = item.target["capabilities"]["physical_instance_count"]
  work_by_ctx = {w.ctx: w.case.useful_macs for w in item.row.waves}
  common = []
  closures: dict[int, list[dict]] = {ctx: [] for ctx in work_by_ctx}
  # Cross-check D before narrowing or ReLU can erase an accumulator error.
  # The N1 observer does not export this path; Y and flags are still mandatory.
  expected: dict[tuple[int, int], tuple[int, ...]] = {}
  observed = 0
  if n > 1:
    for wave in item.row.waves:
      program = case.programs["AB".index(wave.slot)]
      for i, block in enumerate(accumulators(program, peer=wave.wave_id == "peer")):
        expected[wave.ctx, i] = block
  for row in iter_pair_rows(passive, window, instances=n):
    if n > 1:
      for beat in events(row, "D"):
        key = owner_key(row["owner"])[1], uint(beat, "logical_chain", 6)
        # cu_am_readout may prefetch a later row's low columns. The physical
        # reader proves per-row uniqueness/order; compare the actual coordinate.
        index = uint(beat, "row", 4) * case.program.tn + uint(beat, "column", 4)
        block = expected.get(key, ())
        if index >= len(block) or block[index] != uint(beat, "data", 32):
          fail("AM readout differs from the independent FP32 accumulator")
        observed += 1
    if row["instance"]:
      continue
    if n > 1:
      # The two cold Tasks may run different programs and have different event
      # tables. Never interpret a peer WAIT through the probe's setup_policy.
      for event in events(row, "closure"):
        if event["stage"] in ("sf", "w6", "wait", "wait_release"):
          ctx = uint(event, "ctx_slot", 1)
          if ctx not in closures:
            fail("unadmitted calibration closure")
          closures[ctx].append({"edge": row["edge"], "closure": [event]})
      del row["closure"]
    common.append(row)
  if observed != sum(map(len, expected.values())):
    raise CaptureError("INCOMPLETE", "missing physical AM readout words")
  facts = _check_services(common, window["admissions"], work=work_by_ctx, outcome="done", multi=n > 1)
  settled = {}
  if n > 1:
    for w in item.row.waves:
      actions = [a for a in facts["actions"] if owner_key(a["owner"])[1] == w.ctx]
      policy = item.images[w.slot].view["binding_manifest"]["kernels"][0]["setup_policy"]
      settled[w.wave_id] = _r5_waits(closures[w.ctx], actions, policy)
  result: dict = {"event_counts": facts["counts"], "wait_releases": settled, "am_words": observed}
  if item.row.provider != item.row.target:
    result["frame_store_bytes"] = _r5_writes(item, passive, window, facts["frame_bases"])
  # A P1 phase sample is the acceptance of that owner's sealed carrier, never a displaced edge.
  if {(owner_key(p["owner"])[1], p["index"]): p["edge"] for p in facts["phases"]} != signalled:
    fail("P1 phase signal differs from the accepted phase.signal carrier")
  return result, facts["phases"]


def _r5_writes(item: PreparedRow, passive: Path, window: dict, bases: dict[int, int]) -> int:
  n = item.target["capabilities"]["physical_instance_count"]
  entries, writes = read_r5_entry(
    passive / "probe/r5_entry.jsonl", instances=n, last_edge=window["status"]["0"]["posedge_count"]
  )
  if any(e["perturb"] for e in entries):
    raise CaptureError("input_error", "R5 calibration was perturbed")
  generations = {a["owner"]["ctx_slot"]: a["owner"]["ctx_generation"] for a in window["admissions"]}
  if bases.keys() != {w.ctx for w in item.row.waves} or {x["ctx_slot"] for x in writes} != bases.keys():
    fail("R5 Frame store roster differs from admitted Tasks")
  for wave in item.row.waves:
    ctx, slot = wave.ctx, wave.slot
    gen, base = generations[ctx], bases[ctx]
    _store_masks(
      [w for w in writes if w["ctx_slot"] == ctx],
      item.progress[slot]["vector_stores"],
      {ctx: base},
      {ctx: gen},
      item.images[slot].view["image"]["link_layout"]["text_base"],
    )
  return sum(w["enables"].bit_count() for w in writes)


def grade(case: Experiment, item: PreparedRow, pair: Path) -> dict:
  files = _required_files(item) | {f"passive/probe/{f}" for f in _PROBES}
  if case.program.n == 1:
    files.add(f"passive/{N1_PE_FILE}")
  if case.program.r5:
    files.add("passive/probe/r5_entry.jsonl")
  hashes = diagnostic_digests(pair, files, "peak")
  passive = pair / "passive"
  service = json_object(passive / "services.json")
  if service.keys() != {
    "arch_retire_rvv_flags",
    "cycles",
    "faults",
    "group_dma",
    "residual_pending",
    "retirements",
    "task_events",
    "unclosed",
    "reservations",
  }:
    raise CaptureError("input_error", "unknown or missing calibration service evidence")
  report, window = grade_envelope(item, pair)
  if uint(report, "group_cycles") > item.budget:
    raise CaptureError("INCOMPLETE", "calibration runtime budget exceeded")
  check_charges(item, pair, report)
  sample, ledger = physical(case, item, pair, report, window)
  fact = cadence(case, sample)
  if (
    fact["library_sha256"] != item.identity["library_sha256"]
    or fact["run"] != hashes["passive/manifest.json"]
  ):
    fail("physical stream differs from the authenticated session")
  times, signalled = _issue_times(
    passive,
    report["observation_window_edges"],
    sample.blocks[0].route.owner[1],
    fact["op_seq"],
    _phase_sites(item),
  )
  fact.update(times)
  if any(
    a > b or b > c
    for a, b, c in zip(fact["issue_edges"], fact["launch_edges"], fact["retire_edges"], strict=True)
  ):
    fail("PE acceptance outside probe issue and retirement")
  services, phases = _services(case, item, passive, window, signalled)
  services.update(
    check_cohort(
      policy=item.identity["scenario"]["probe"]["launch_policy"],
      case=case,
      report=report,
      window=window,
      messages=json_object(passive / "boundary.json")["messages"],
      task_events=service["task_events"],
      phases=phases,
    )
  )
  return {
    "schema": "cn_cu_peak_diagnostic/v1",
    "workload": report,
    "physical": fact,
    "ledger": ledger,
    "services": services,
    "evidence_sha256": hashes,
    "verdict": "PASS",
    **_FACTS,
  }


def _one(case: Experiment, plan: dict, args: argparse.Namespace, launch_policy: str) -> dict:
  item = _prepare(case, args, plan["inputs"], plan["batch"], launch_policy=launch_policy)
  if not same_json(item.identity, plan["cases"][case.name]):
    raise CaptureError("input_error", f"{case.name}: launch differs from locked identity")
  out = args.out / case.name
  pair = out / "pair"
  if args.capture:
    if out.exists() or out.is_symlink():
      raise CaptureError("input_error", "refuse to overwrite a calibration attempt")
    out.mkdir(parents=True)
    with _session(None):
      capture_pair(item, pair)
  else:
    resolve(args.out, f"{case.name}/report.json")
    if (out / "incomplete.json").exists():
      raise CaptureError("INCOMPLETE", "interrupted calibration")
    if pair.is_symlink() or {p.name for p in out.iterdir()} != {"report.json", "pair"}:
      raise CaptureError("input_error", "unexpected diagnostic files or redirected pair")
  record = grade(case, item, pair) | {"inputs_sha256": args.inputs_sha256}
  return {
    "report_sha256": _publish(out / "report.json", record, not args.capture),
    "runs": record["workload"]["runs"],
    "physical": record["physical"],
  }


def execute(args: argparse.Namespace, *, after_peer_input: bool = False) -> dict:
  if not __debug__:
    raise CaptureError("input_error", "independent replay requires assertions")
  if after_peer_input and not args.describe:
    raise CaptureError("input_error", "--after-peer-input only selects a described launch policy")
  if args.emit_sources:
    if any((args.builds, args.packages, args.out, args.inputs, args.inputs_sha256)):
      raise CaptureError("input_error", "source export may not run a sample")
    return emit(args.emit_sources)
  if not args.builds or not args.packages:
    raise CaptureError("input_error", "require --builds and --packages")
  if args.describe:
    if any((args.inputs, args.inputs_sha256, args.out)):
      raise CaptureError("input_error", "description does not accept an existing run")
    return describe(args, launch_policy=AFTER_PEER_INPUT if after_peer_input else DISPATCH_ORDER)
  if not args.inputs or not args.inputs_sha256 or not args.out:
    raise CaptureError("input_error", "require --out, --inputs and --inputs-sha256")
  plan = _plan(args.inputs, args.inputs_sha256)
  policy = _launch_policy(plan)
  name = args.capture or args.replay
  if name != "all":
    return _one(_CASES[name], plan, args, policy) | _FACTS
  names = {p.name for p in args.out.iterdir()}
  if _CASES.keys() - names:
    raise CaptureError("INCOMPLETE", "missing one or more calibration pairs")
  if names - _CASES.keys():
    raise CaptureError("input_error", "unexpected case outside calibration roster")
  seen = {plan["batch"]}
  members: set[tuple[int, int]] = set()
  probes = {}
  groups: dict[str, list[str]] = {}
  for case in EXPERIMENTS:
    row = _one(case, plan, args, policy)
    for path in (args.out / case.name).rglob("*"):
      info = path.stat()
      inode = info.st_dev, info.st_ino
      if inode in members:
        raise CaptureError("input_error", "shared raw calibration member across trials")
      members.add(inode)
    for nonce in row["runs"].values():
      if nonce in seen:
        raise CaptureError("input_error", "reused calibration session")
      seen.add(nonce)
    probes[case.name] = row
    groups.setdefault(case.program.name, []).append(row["physical"]["saturation"])
  return {
    "schema": "cn_cu_peak_diagnostics/v1",
    "batch": plan["batch"],
    "inputs_sha256": args.inputs_sha256,
    "sessions": len(seen) - 1,
    "cases": probes,
    **_FACTS,
    "all_instances_reached": {k: all(s == "REACHED" for s in v) for k, v in groups.items()},
  }


def main(argv: list[str] | None = None) -> int:
  parser = argparse.ArgumentParser(description=__doc__)
  mode = parser.add_mutually_exclusive_group(required=True)
  mode.add_argument("--emit-sources", type=Path, metavar="NEW_DIR")
  mode.add_argument("--describe", action="store_true")
  mode.add_argument("--capture", choices=tuple(_CASES))
  mode.add_argument("--replay", choices=(*_CASES, "all"))
  parser.add_argument(
    "--after-peer-input",
    action="store_true",
    help="with --describe, hold the probe's FINAL until a dual-chain peer releases its inputs",
  )
  for option in ("builds", "packages", "inputs", "out"):
    parser.add_argument(f"--{option}", type=Path)
  parser.add_argument("--inputs-sha256")
  try:
    args = parser.parse_args(argv)
    result = execute(args, after_peer_input=args.after_peer_input)
  except CaptureError as exc:
    print(exc, file=sys.stderr)
    return {"FAIL": 1, "INCOMPLETE": 2, "input_error": 3}[exc.verdict]
  except (CuExecError, CosimInputError, PackageError, yaml.YAMLError) as exc:
    print(f"input_error: {exc}", file=sys.stderr)
    return 3
  except abi.CnAbiError as exc:
    print(exc, file=sys.stderr)
    return 1 if exc.code == "DUT_FATAL" else 3
  except ObservationError as exc:
    print(exc, file=sys.stderr)
    return {"FAIL": 1, "INCOMPLETE": 2, "input_error": 3}[exc.code]
  except (OSError, KeyError, IndexError, TypeError, ValueError, StopIteration) as exc:
    print(f"INCOMPLETE: missing or malformed calibration evidence: {exc}", file=sys.stderr)
    return 2
  print(json.dumps(result, indent=2, sort_keys=True))
  return 0


if __name__ == "__main__":
  sys.exit(main())
