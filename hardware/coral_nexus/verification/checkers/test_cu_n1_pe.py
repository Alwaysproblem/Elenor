"""T043-N: pair one original B row with an independent, opt-in physical PE stream."""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from collections import Counter
from dataclasses import asdict
from functools import partial
from pathlib import Path
from uuid import uuid4

import pytest
import yaml

from hardware.coral_nexus.verification.checkers.cu_ablation_check import ablation_rows
from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError, fail, iter_pair_rows
from hardware.coral_nexus.verification.checkers.cu_gate_files_v2 import (
  diagnostic_digests,
  digest,
  hex_id,
  json_object,
  resolve,
)
from hardware.coral_nexus.verification.checkers.cu_gate_samples_v2 import _required_files, check_charges
from hardware.coral_nexus.verification.checkers.cu_n1_pe_check import check_strip, grade_n1_pe
from hardware.coral_nexus.verification.checkers.cu_n1_pe_stream import (
  N1_PE_FILE,
  N1_PE_SCHEMA,
  iter_n1_pe_rows,
  with_n1_pe,
)
from hardware.coral_nexus.verification.checkers.cu_regrade import regrade_workload_pair
from hardware.coral_nexus.verification.checkers.cu_workload_plan import WorkloadRow, workload_rows
from hardware.coral_nexus.verification.checkers.cu_workload_run import (
  PreparedRow,
  capture_pair,
  inventory,
  prepare_row,
)
from hardware.coral_nexus.verification.checkers.test_cu_workloads import _publish
from hardware.coral_nexus.verification.checkers.test_rvv_supply import _session
from hardware.coral_nexus.verification.contracts import cu_perf_work_v2 as work
from hardware.coral_nexus.verification.contracts.cu_perf_observation_v1 import ObservationError
from pipeline_validator.cosim import abi
from pipeline_validator.cosim.cu_exec_abi import CuExecError
from pipeline_validator.cosim.run import CosimInputError
from pipeline_validator.package import PackageError

_SUITES = ("short_tail", "dual_contention", "fused", "dense_steady", "ablation")


def _row(suite: str, name: str, temperature: str) -> WorkloadRow:
  plan = ablation_rows(temperature) if suite == "ablation" else workload_rows(suite, temperature)
  for row in plan:
    if row.name == name and row.variant == "B" and row.cu:
      return row
  raise CaptureError("input_error", f"not an original N1 CU control: {suite}/{name}")


def _prepare(args: argparse.Namespace, batch: str) -> tuple[PreparedRow, dict]:
  row = _row(args.suite, args.row, args.temperature)
  inputs = inventory(args.builds, args.packages, (row,))
  item = with_n1_pe(prepare_row(row, args.builds, args.packages, inputs, batch))
  # A row named B_serial exists in two suites with different releases.
  scenario = dict(item.identity["scenario"])
  del scenario["batch"]
  return item, {"suite": args.suite, "inputs": inputs, "identity": item.identity | {"scenario": scenario}}


def _physical(window: work.Window, report: dict) -> dict:
  # Distinguish actual masks from the archived v1 count-only report. Never infer a peak.
  masks: Counter[str] = Counter()
  counts: Counter[work.Route] = Counter()
  for f in window.fires:
    if f.mask is None:
      raise CaptureError("INCOMPLETE", "missing PE mask")
    counts[f.route] += f.valid_lanes
    masks[f"{f.mask:016x}"] += 1
  old = report["vme_edges"]
  result = {
    "schema": N1_PE_SCHEMA,
    "target": asdict(window.target),
    "run": window.run,
    "parents": sum(len(b.steps) for b in window.blocks),
    "strips": len(window.fires),
    "mask_histogram": dict(sorted(masks.items())),
    "useful_macs": sum(counts.values()),
    "first": asdict(window.fires[0]),
    "last": asdict(window.fires[-1]),
  }
  if steady := report["steady_window"]:
    interior = sum(counts[window.blocks[i].route] for i in steady["block_ids"])
    if interior != steady["useful_macs"] or interior != old["steady_useful_macs"]:
      fail("steady physical masks differ from the registered interior work")
    result["steady_useful_macs"] = interior
  return result


def _record(item: PreparedRow, pair: Path, ablation: bool) -> dict:
  members = diagnostic_digests(pair, _required_files(item) | {f"passive/{N1_PE_FILE}"}, "N1 PE")
  report = regrade_workload_pair(item, pair, ablation=ablation)
  check_charges(item, pair, report)
  physical = _physical(grade_n1_pe(item, pair, report), report)
  return {
    "schema": "cn_cu_n1_pe_diagnostic/v1",
    "workload": report,
    "physical": physical,
    "evidence_sha256": members,
    "verdict": "PASS",
    "perf_verdict": "facts_only",
    "e3": "NOT_EVALUATED",
    "threshold_evaluated": False,
  }


def _execute(args: argparse.Namespace) -> dict:
  if not __debug__:
    raise CaptureError("input_error", "independent replay requires assertions")
  out = args.out
  if args.describe:
    if out is not None or args.inputs_sha256 is not None:
      raise CaptureError("input_error", "input inspection cannot capture or replay")
    _, subject = _prepare(args, uuid4().hex)
    return {"inputs_sha256": digest(subject), "subject": subject}
  if out is None or not args.inputs_sha256:
    raise CaptureError("input_error", "require --out and an external --inputs-sha256")
  if args.replay:
    batch = hex_id(json_object(resolve(out, "invocation.json")).get("batch"), "N1 PE batch", 32)
    resolve(out, "report.json")
    if (out / "incomplete.json").exists():
      raise CaptureError("INCOMPLETE", "incomplete N1 PE sample")
    if {p.name for p in out.iterdir()} != {"invocation.json", "pair", "report.json"} or (
      out / "pair"
    ).is_symlink():
      raise CaptureError("input_error", "unexpected or redirected N1 PE sample")
  else:
    batch = uuid4().hex
    if out.exists() and (not out.is_dir() or any(out.iterdir())):
      raise CaptureError("input_error", "refuse to overwrite an existing attempt")
  item, subject = _prepare(args, batch)
  if digest(subject) != args.inputs_sha256:
    raise CaptureError("input_error", "N1 PE launch differs from the external input lock")
  invocation = {
    "schema": "cn_cu_n1_pe_run/v1",
    "subject": subject,
    "batch": batch,
    "inputs_sha256": args.inputs_sha256,
  }
  if not args.replay:
    out.mkdir(parents=True, exist_ok=True)
  _publish(out / "invocation.json", invocation, args.replay)
  if not args.replay:
    with _session(None):
      capture_pair(item, out / "pair")
  report = _record(item, out / "pair", args.suite == "ablation")
  return {
    "report_sha256": _publish(out / "report.json", report, args.replay),
    "inputs_sha256": args.inputs_sha256,
    **{k: report[k] for k in ("verdict", "perf_verdict", "e3")},
    **{k: report["physical"][k] for k in ("run", "parents", "strips", "useful_macs")},
  }


def main(argv: list[str] | None = None) -> int:
  parser = argparse.ArgumentParser(description=__doc__)
  mode = parser.add_mutually_exclusive_group()
  mode.add_argument("--describe", action="store_true")
  mode.add_argument("--replay", action="store_true")
  parser.add_argument("--suite", choices=_SUITES, required=True)
  parser.add_argument("--row", required=True)
  parser.add_argument("--temperature", choices=("cold", "warm"), required=True)
  parser.add_argument("--inputs-sha256")
  parser.add_argument("--out", type=Path)
  for name in ("builds", "packages"):
    parser.add_argument(f"--{name}", type=Path, required=True)
  try:
    result = _execute(parser.parse_args(argv))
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
    print(f"INCOMPLETE: missing or malformed N1 diagnostic: {exc}", file=sys.stderr)
    return 2
  print(json.dumps(result, indent=2, sort_keys=True))
  return 0


def _framed(root: Path, edge: int, schema: str = N1_PE_SCHEMA, /, **limits: int) -> dict:
  raw = json.dumps({"scenario": {"n1_pe_schema": N1_PE_SCHEMA}, "mode": "passive"}).encode()
  (root / "manifest.json").write_bytes(raw)
  run = hashlib.sha256(raw).hexdigest()
  sample = {
    "edge": edge,
    "run": run,
    "tile": 0,
    "instance": 0,
    "owner": None,
    "phase_generation": None,
    "chain": None,
    "frontend": [],
    "compute": [],
  }
  line = json.dumps(sample)
  request = {
    "run": run,
    "max_edges": edge + 1,
    "max_edge_records": 1,
    "max_row_bytes": len(line),
    "max_total_bytes": len(line),
    **limits,
  }
  (root / "request.json").write_text(json.dumps(request))
  header = {
    "schema": schema,
    "run_identity_digest": run,
    "capture_request_digest": hashlib.sha256(json.dumps(request, sort_keys=True).encode()).hexdigest(),
  }
  (root / "n1_pe.jsonl").write_text(json.dumps(header) + "\n" + line + '\n{"complete":true,"records":1}\n')
  return {"first_edge": edge, "status": {"0": {"posedge_count": edge}}}


def test_n1_pe_last_edge_and_explicit_stream_identity(tmp_path: Path) -> None:
  edge = (1 << 32) - 1
  w = _framed(tmp_path, edge)
  assert [r["edge"] for r in iter_n1_pe_rows(tmp_path, w)] == [edge]
  (tmp_path / "n1_pe.jsonl").rename(tmp_path / "edges.jsonl")
  with pytest.raises(CaptureError, match="input_error"):
    list(iter_pair_rows(tmp_path, w, instances=1))
  with pytest.raises(CaptureError, match="INCOMPLETE"):
    list(iter_n1_pe_rows(tmp_path, w))
  w = _framed(tmp_path, edge, "cn_cu_edges/v1")
  with pytest.raises(CaptureError, match="input_error"):
    list(iter_n1_pe_rows(tmp_path, w))


@pytest.mark.parametrize(
  "change", ["max_edges", "max_row_bytes", "max_total_bytes", "overflow", "trailer", "extra"]
)
def test_n1_pe_no_partial_stream(tmp_path: Path, change: str) -> None:
  limits = {change: 1} if change.startswith("max_") else {}
  w = _framed(tmp_path, 1 << 32 if change == "overflow" else 8, **limits)
  path = tmp_path / "n1_pe.jsonl"
  if change == "trailer":
    path.write_bytes(path.read_bytes().split(b'{"complete"')[0])
  elif change == "extra":
    with path.open("ab") as f:
      f.write(b"\n")
  with pytest.raises(CaptureError, match="INCOMPLETE"):
    list(iter_n1_pe_rows(tmp_path, w))


@pytest.mark.parametrize(
  "change", ["rob_slot", "slot_generation", "owner", "count", "strip", "masked", "missing", "bool"]
)
def test_n1_pe_join_preserves_physical_and_counted_identity(change: str) -> None:
  # Valid 12x11x1 high-column quadrant: three live halfwords in each of two rows.
  route = work.Route((0, 1, 7, 31, 11, 4, 12, 3), 12, 0, 5, 0, 0)
  tag = (7 << 45) | (99 << 13) | (4 << 5) | (3 << 1) | 1
  mask = sum(3 << (32 * i + 4 * j) for i in range(2) for j in range(3))
  common = {"pe_block": 1, "strip": 1, "mt_index": 0, "valid_lanes": 6}
  sample = {**common, "tag": tag, "mask": mask}
  counted = {
    **common,
    "stage": "bf16_pe_accept",
    "op_seq": 99,
    "ctx_slot": 1,
    "ctx_generation": 7,
    "logical_chain": 0,
  }
  check = partial(check_strip, tag=tag, route=route, run="bound", edge=117)
  assert check(sample, counted) == work.Fire("bound", 117, route, 99, 1, 1, mask, 6)
  if change == "rob_slot":
    sample["tag"] ^= 1 << 1
  elif change == "slot_generation":
    sample["tag"] ^= 1 << 5
  elif change == "owner":
    counted["ctx_generation"] = 8
  elif change == "count":
    counted["valid_lanes"] = 5
  elif change == "strip":
    counted["strip"] = 2
  elif change == "masked":
    sample["mask"] ^= 3
  elif change == "missing":
    del sample["mask"]
  else:
    sample["strip"] = True
  with pytest.raises(CaptureError) as err:
    check(sample, counted)
  assert err.value.verdict == ("INCOMPLETE" if change in ("missing", "bool") else "FAIL")


def test_shifted_byte_pair_cannot_hide_behind_correct_lane_totals() -> None:
  # Build a 12x11 tail from physical coordinates, without _masks or a DUT count.
  target = work.Target("cu_c2_n1", "BF16-TAIL", "b" * 64, 1, work._targets()["cu_c2_n1"][1])
  route = work.Route((0, 0, 1, 2, 3, 4, 5, 6), 7, 0, 3, 0, 0)
  block = work.Block(route, 12, 11, 1, ((31, 0),))
  tag = (1 << 45) | (31 << 13)
  for shift in (False, True):
    fires = []
    for q in range(4):
      row, col = divmod(q, 2)
      for strip in range(4 if not row else 2):
        mask = sum(3 << (32 * i + 4 * j) for i in range(2) for j in range(3 if col else 8))
        lanes = 6 if col else 16
        if shift and q == 1 and strip == 0:
          mask ^= 3 | (3 << 12)
        common = {"pe_block": q, "strip": strip, "mt_index": 0, "valid_lanes": lanes}
        old = dict(common, stage="bf16_pe_accept", op_seq=31, ctx_slot=0, ctx_generation=1, logical_chain=0)
        fires.append(
          check_strip(
            dict(common, mask=mask, tag=tag),
            old,
            tag=tag,
            route=route,
            run="tail",
            edge=9 + row + col + strip,
          )
        )
    window = work.Window(target, "tail", 9, 13, (block,), tuple(sorted(fires, key=lambda f: f.edge)))
    if shift:
      with pytest.raises(ObservationError, match="wrong BF16 mask"):
        work.count_work(window)
    else:
      assert work.count_work(window) == (132,)


def test_n1_pe_does_not_authorize_other_workloads() -> None:
  for suite, name in (("short_tail", "A_single"), ("fused", "C_fused"), ("ablation", "serial")):
    with pytest.raises(CaptureError, match="input_error"):
      _row(suite, name, "cold")
  assert _row("ablation", "B_serial", "warm").programs != _row("dense_steady", "B_serial", "warm").programs


if __name__ == "__main__":
  raise SystemExit(main())
