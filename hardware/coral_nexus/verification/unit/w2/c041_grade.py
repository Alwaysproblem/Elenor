"""Host half of ``cn cosim`` for native scalar cases: attest capture, grade, then seal results.

The simulator container never runs Docker-in-Docker or declares an architectural comparison
from byte equality alone. The host can invoke the independently pinned Spike reference.

Everything entered into the architectural dump is measured capture evidence: the Group's own
banked-L2 byte samples and the post-run HBM output bytes, stamped with the DUT's final posedge.
Registers, CSRs, the launch observation and the Frame bytes come from the C041 architectural
probe (the ``rtl/arch_raw.jsonl`` sidecar normalized by ``c041_arch_probe``) when the capture
produced one. They are never inferred from the retire stream or the oracle; a capture without
probe evidence reports those components as the explicit NON_PASS observations they are.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path
from typing import Any

import yaml

W2 = Path(__file__).resolve().parent
ROOT = W2.parents[4]
for _path in (str(ROOT), str(W2)):
  if _path not in sys.path:
    sys.path.insert(0, _path)

from c041_arch_probe import ProbeError, read_arch_dump  # noqa: E402

from pipeline_validator.cosim.native_scalar_plan import (  # noqa: E402
  NativeCase,
  NativePlan,
  parse_native_plan,
)
from pipeline_validator.cosim.run import load_cs1_target  # noqa: E402

sys.path.insert(0, str(ROOT / "hardware" / "coral_nexus" / "verification"))
from checkers import runner  # noqa: E402

from hardware.coral_nexus.verification.capture_links import (  # noqa: E402
  verify_oracle_links,
  verify_trace_link,
)
from hardware.coral_nexus.verification.unit.w2.W2_05_native_loop import (  # noqa: E402
  NativeLoopError,
  run as run_oracle,
)

ARCH_DUMP_SCHEMA = "cn_native_arch_dump/v1"


def sha(path: Path) -> str:
  return hashlib.sha256(path.read_bytes()).hexdigest()


def read_doc(path: Path) -> dict[str, Any]:
  value = json.loads(path.read_bytes())
  if not isinstance(value, dict):
    raise ValueError(f"not a JSON object: {path}")
  return value


def write_doc(path: Path, doc: dict[str, Any]) -> None:
  # No grader retries can overwrite an earlier verdict or modify the capture layer's seal.
  with path.open("x", encoding="utf-8") as stream:
    json.dump(doc, stream, indent=2, sort_keys=True, allow_nan=False)
    stream.write("\n")


def ref(directory: Path, path: Path) -> dict[str, str]:
  return {"path": path.relative_to(directory).as_posix(), "sha256": sha(path)}


def sealed(directory: Path) -> tuple[dict, dict]:
  end = read_doc(directory / "run_end.json")
  if (directory / "incomplete.json").exists() or not end.get("controlled_completion"):
    raise ValueError(f"{directory}: mixed or incomplete execution")
  for name in ("manifest", "report"):
    if end.get(name + "_sha256") != sha(directory / (name + ".json")):
      raise ValueError(f"{directory}: {name} not sealed")
  report = read_doc(directory / "report.json")
  if end["verdict"] != report["verdict"]:
    raise ValueError(f"{directory}: verdict mismatch")
  return read_doc(directory / "manifest.json"), report


def measured_dump(case: NativeCase, directory: Path, manifest: dict, report: dict) -> dict:
  """Assemble the honest architectural dump: the measured owner keys and memory bytes only.

  `sampled_edge_ordinal` is the DUT's final posedge from the sealed report: the byte evidence
  was captured at or before the controlled end of the run and the HBM output exactly at it.
  Entries carry no registers, CSRs, launch or Frame observations; none exist in this capture
  and none may be reconstructed.
  """
  per_owner = case.expect.get("per_owner")
  if not isinstance(per_owner, list):
    raise ValueError(f"{case.name}: the scenario declares no per_owner launch contract")
  declared: dict[tuple[int, int], dict] = {}
  for item in per_owner:
    key = (item["ctx_slot"], item["ctx_generation"])
    if key in declared or "first_op_seq" not in item:
      raise ValueError(f"{case.name}: ambiguous or incomplete per_owner entry for {key}")
    declared[key] = item
  posedge = report["bp_status"]["0"]["posedge_count"]
  entries: dict[tuple[int, int, int], dict] = {}
  owners: list[dict] = []
  for record in manifest["owners"]:
    owner_key: tuple[int, int, int] = (record["tile"], record["ctx_slot"], record["ctx_generation"])
    if owner_key in entries:
      raise ValueError(f"{case.name}: duplicate accepted owner key {owner_key}")
    if (owner_key[1], owner_key[2]) not in declared:
      raise ValueError(f"{case.name}: accepted owner {owner_key} outside the declared launch contract")
    memory = [dict(observation) for observation in record["observed_l2"].values()]
    prefix = f"ctx{owner_key[1]}-g{owner_key[2]}"
    actual = (directory / f"{prefix}.actual.bin").read_bytes()
    output = record["output"]
    if len(actual) != output["length"]:
      raise ValueError(f"{case.name}/{prefix}: actual output length differs from the sealed receipt")
    memory.append(
      {
        "kind": "hbm",
        "address": output["base_iova"],
        "length": len(actual),
        "hex": actual.hex(),
        "sha256": hashlib.sha256(actual).hexdigest(),
      }
    )
    entry: dict[str, Any] = {
      "tile": owner_key[0],
      "ctx_slot": owner_key[1],
      "ctx_generation": owner_key[2],
      "sampled_edge_ordinal": posedge,
      "memory": memory,
      "provenance": {
        "l2": "banked L2 byte samples the Group read back during the accepted window",
        "hbm": "post-run HBM read of the output range at the final posedge",
      },
    }
    entries[owner_key] = entry
    owners.append(entry)

  probe_path = directory / "rtl/arch_raw.jsonl"
  if probe_path.is_file():
    try:
      probe = read_arch_dump(probe_path)
    except ProbeError as exc:
      raise ValueError(f"{case.name}: architectural probe rejected: {exc}") from exc
    if probe.get("schema") != ARCH_DUMP_SCHEMA:
      raise ValueError(f"{case.name}: probe dump schema {probe.get('schema')!r} != {ARCH_DUMP_SCHEMA!r}")
    if probe.get("drain_missing"):
      raise ValueError(
        f"{case.name}: the probe records a drain on a malformed owner: {probe['drain_missing']}"
      )
    probe_entries: dict[tuple[int, int, int], dict] = {}
    for pentry in probe.get("owners") or []:
      if not isinstance(pentry, dict):
        raise ValueError(f"{case.name}: malformed probe owner entry")
      ptile, pctx, pgen = (pentry.get("tile"), pentry.get("ctx_slot"), pentry.get("ctx_generation"))
      if not (isinstance(ptile, int) and isinstance(pctx, int) and isinstance(pgen, int)):
        raise ValueError(f"{case.name}: probe owner key is not integer-typed: {pentry.get('tile')!r}")
      probe_key = (ptile, pctx, pgen)
      if probe_key in probe_entries:
        raise ValueError(f"{case.name}: duplicate probe owner key {probe_key}")
      probe_entries[probe_key] = pentry
    for accepted_key in entries:
      if accepted_key not in probe_entries:
        raise ValueError(f"{case.name}: the probe never observed accepted owner {accepted_key}")
    for probe_key, pentry in probe_entries.items():
      base_entry = entries.get(probe_key)
      if base_entry is None:
        raise ValueError(f"{case.name}: probe owner {probe_key} was never accepted in the capture")
      launch = pentry.get("launch") or {}
      measured_first = launch.get("first_owner_op_seq")
      want_first = declared[(probe_key[1], probe_key[2])]["first_op_seq"]
      if measured_first is not None and measured_first != want_first:
        raise ValueError(
          f"{case.name}: probe first_owner_op_seq {measured_first} for owner {probe_key} "
          f"differs from the declared contract {want_first}"
        )
      # Register, CSR, launch and Frame evidence replaces the unobserved placeholders; the
      # measured L2/HBM bytes stay, and the probe's own drain-edge stamp refines the stamp.
      merged: dict[str, Any] = dict(base_entry)
      for field in ("gpr", "fpr", "csrs", "launch"):
        if field in pentry:
          merged[field] = pentry[field]
      merged["memory"] = base_entry["memory"] + list(pentry.get("memory") or [])
      if pentry.get("sampled_edge_ordinal") is not None:
        merged["sampled_edge_ordinal"] = pentry["sampled_edge_ordinal"]
      merged["provenance"] = {**base_entry.get("provenance", {}), **pentry.get("provenance", {})}
      idx = owners.index(base_entry)
      owners[idx] = merged
      entries[probe_key] = merged
  return {"schema": ARCH_DUMP_SCHEMA, "owners": owners}


def grade_case(root: Path, case: NativeCase, plan: NativePlan, config: Path) -> dict[str, Any]:
  directory = root / case.name
  manifest, report = sealed(directory)
  if report["verdict"] not in ("PASS", "FAIL") or report.get("scope") != "native_execution_capture":
    raise ValueError(f"{case.name}: not a completed native execution capture")
  verify_trace_link(directory, report)
  # The checker is re-run fresh from the sealed raw trace archive: captures may
  # precede the current checkers, and grading must judge what the archive shows
  # with the checker implementation of this tree. The capture's own
  # trace/checker_report.json is never modified.
  graded_checker = directory / "graded-checker.json"
  try:
    checks = runner.check_archive(directory / "trace", out=graded_checker)
  except Exception as exc:
    raise ValueError(f"{case.name}: the sealed trace archive cannot be re-judged: {exc}") from exc
  if checks.get("schema") != "cn_checker_report/v1":
    raise ValueError(f"{case.name}: not a C1/C2/C3 report")
  checker = graded_checker
  checked = [checks.get("t_verdict")]
  dump = measured_dump(case, directory, manifest, report)
  owners = []
  binding = case.binding
  if not binding:
    raise ValueError(f"{case.name}: missing reference binding")
  per_owner = case.expect["per_owner"]
  for record in manifest["owners"]:
    tile, ctx, gen = (record[k] for k in ("tile", "ctx_slot", "ctx_generation"))
    prefix = f"ctx{ctx}-g{gen}"
    declared = next(item for item in per_owner if (item["ctx_slot"], item["ctx_generation"]) == (ctx, gen))
    output = record["output"]
    inp = record["input"]
    owners.append(
      {
        "tile": tile,
        "ctx_slot": ctx,
        "ctx_generation": gen,
        "first_owner_op_seq": declared["first_op_seq"],
        "package": {
          "binding": binding,
          "freeze": case.package_root + "/slot_freeze.json",
          "slot": record["slot"],
        },
        "address_env": {"frame_guest_va": record["frame_guest_va"], "frame_bytes": record["frame_bytes"]},
        "l2": {
          "input": {"address": inp["base_iova"], "length": inp["length"]},
          "output": {"address": output["base_iova"], "length": output["length"]},
        },
        "input": {"file": f"{prefix}.input.bin", "sha256": inp["sha256"]},
        "expected_output": {"file": f"{prefix}.expected.bin", "sha256": output["sha256"]},
      }
    )
  write_doc(directory / "arch_dump.json", dump)
  for owner in owners:
    owner["observed"] = {"arch_dump": ref(directory, directory / "arch_dump.json")}
  variant = "PN" if report["max_simultaneous_accepted"] > 1 else "P1"
  capture = {
    "schema": "cn_capture_case_report/v1",
    "variant": variant,
    "case_name": case.name,
    "capture_seal": {
      "retirements_sha256": sha(directory / "retirements.jsonl"),
      "arch_dump_sha256": sha(directory / "arch_dump.json"),
    },
    "run_end": ref(directory, directory / "run_end.json"),
  }
  write_doc(directory / "capture-case.json", capture)
  spec_path = directory / "oracle-launch.json"
  write_doc(
    spec_path,
    {
      "schema": "cn_native_oracle_launch/v1",
      "run": {"dir": "."},
      "target": {"config": str(config.resolve())},
      "case": {
        "variant": variant,
        "report": "capture-case.json",
        "sha256": sha(directory / "capture-case.json"),
      },
      "owners": owners,
    },
  )
  oracle_rc = run_oracle(spec_path, directory / "oracle")
  oracle = directory / "oracle/oracle_report.json"
  oracle_report = read_doc(oracle)
  verify_oracle_links(directory, spec_path, oracle_report)
  if oracle_rc != oracle_report["exit_code"]:
    raise ValueError(f"{case.name}: inconsistent oracle exit")
  checked.append(oracle_report["verdict"])
  capture_verdict = report["verdict"]
  if (
    capture_verdict == "PASS"
    and checked == ["PASS", "PASS"]
    and checks.get("g2_pass")
    and not oracle_report["blocked"]
  ):
    verdict = "PASS"
  elif capture_verdict == "FAIL" or "FAIL" in checked:
    verdict = "FAIL"
  else:
    verdict = "BLOCKED"
  row = {
    "name": case.name,
    "verdict": verdict,
    "variant": variant,
    "artifact_refs": {
      k: ref(root, p)
      for k, p in [
        ("capture", directory / "run_end.json"),
        ("arch_dump", directory / "arch_dump.json"),
        ("checker", checker),
        ("oracle", oracle),
        ("launch_spec", spec_path),
      ]
    },
    "checker_verdict": checked[0],
    "oracle_verdict": checked[1],
    "capture_verdict": capture_verdict,
  }
  if capture_verdict == "FAIL":
    row["capture_failures"] = report.get("failures") or []
  return row


def grade_plan(scenario: Path, config: Path, root: Path) -> int:
  capture = read_doc(root / "capture.json")
  plan = parse_native_plan(yaml.safe_load(scenario.read_bytes()), load_cs1_target(config))
  if (
    capture.get("target") != plan.target
    or capture.get("scenario_sha256") != sha(scenario)
    or set(capture["exit_codes"]) != {c.name for c in plan.cases}
  ):
    raise ValueError("capture index does not match the specified native plan")
  rows = []
  for case in plan.cases:
    try:
      rc = capture["exit_codes"][case.name]
      if rc == 0 or rc == 1:
        # A completed capture is graded either way: a FAIL capture is measured DUT evidence,
        # not a blocked case, and the oracle explains it record by record.
        row = grade_case(root, case, plan, config)
      else:
        row = {
          "name": case.name,
          "verdict": "BLOCKED",
          "capture_exit": rc,
          "reason": case.blocked_reason or "capture did not complete",
        }
    except (OSError, KeyError, TypeError, ValueError, NativeLoopError) as exc:
      row = {"name": case.name, "verdict": "BLOCKED", "reason": f"{type(exc).__name__}: {exc}"}
    rows.append(row)
  blocked = [r["name"] for r in rows if r["verdict"] == "BLOCKED"]
  failed = [r["name"] for r in rows if r["verdict"] == "FAIL"]
  verdict = "FAIL" if failed else "BLOCKED" if blocked else "PASS"
  manifest = {
    "schema": "cn_native_run_manifest/v1",
    "target": plan.target,
    "scenario": plan.name,
    "scenario_sha256": sha(scenario),
    "config_sha256": sha(config),
    "capture": ref(root, root / "capture.json"),
    "cases": rows,
  }
  write_doc(root / "manifest.json", manifest)
  report = {
    "schema": "cn_native_run_report/v1",
    "target": plan.target,
    "verdict": verdict,
    "scope": "oracle_and_trace",
    "blocked": blocked,
    "failed": failed,
    "cases": rows,
  }
  write_doc(root / "report.json", report)
  write_doc(
    root / "run_end.json",
    {
      "schema": "cn_native_run_end/v1",
      "verdict": verdict,
      "manifest_sha256": sha(root / "manifest.json"),
      "report_sha256": sha(root / "report.json"),
    },
  )
  print(f"native-loop {plan.target}: {verdict}; failed={failed}, blocked={blocked}")
  return {"PASS": 0, "FAIL": 1, "BLOCKED": 2}[verdict]


if __name__ == "__main__":
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument("--scenario", type=Path, required=True)
  parser.add_argument("--config", type=Path, required=True)
  parser.add_argument("--out", type=Path, required=True)
  args = parser.parse_args()
  try:
    sys.exit(grade_plan(args.scenario, args.config, args.out))
  except (ValueError, OSError, KeyError) as exc:
    print(f"native-loop: {exc}", file=sys.stderr)
    sys.exit(3)
