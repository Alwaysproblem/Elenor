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

from c041_arch_probe import ProbeError, decode_arch_dump  # noqa: E402

from pipeline_validator.cosim.native_banked_register import (  # noqa: E402
  BANK_FAILURE,
  BANK_UNPROVEN,
  replay_banked_register,
)
from pipeline_validator.cosim.native_flags_clear import (  # noqa: E402
  FLAGS_FAILURE,
  replay_flags_clear,
)
from pipeline_validator.cosim.native_old_fetch import (  # noqa: E402
  OLD_FETCH_FAILURE,
  replay_old_fetch,
)
from pipeline_validator.cosim.native_partial_accept import (  # noqa: E402
  PARTIAL_ACCEPT_CODES,
  T11_FAILURE,
  replay_partial_accept,
)
from pipeline_validator.cosim.native_scalar_plan import (  # noqa: E402
  NativeCase,
  NativePlan,
  parse_native_plan,
)
from pipeline_validator.cosim.native_store_completion import (  # noqa: E402
  T02_FAILURE,
  replay_store_completions,
)
from pipeline_validator.cosim.run import load_cs1_target  # noqa: E402

sys.path.insert(0, str(ROOT / "hardware" / "coral_nexus" / "verification"))
from checkers import runner  # noqa: E402

from hardware.coral_nexus.verification.capture_links import (  # noqa: E402
  read_terminal_bytes,
  terminal_state_pins,
  verify_oracle_links,
  verify_trace_link,
)
from hardware.coral_nexus.verification.unit.w2.W2_05_native_loop import (  # noqa: E402
  NativeLoopError,
  run as run_oracle,
)

ARCH_DUMP_SCHEMA = "cn_native_arch_dump/v1"
BANKED_PHENOMENON = "same_x5_read_independent"
FLAGS_PHENOMENON = "flags_clear_final_equals_younger_delta"
OLD_FETCH_PHENOMENON = "fetch_redirect_old_epoch_rejected"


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
  """Assemble the terminal oracle inputs from verified RTL bytes and sealed Group observations."""
  pins = terminal_state_pins(manifest, report)
  raw = read_terminal_bytes(directory, "rtl/arch_raw.jsonl", pins)
  try:
    probe = decode_arch_dump(raw)
  except ProbeError as exc:
    raise ValueError(f"{case.name}: architectural probe rejected: {exc}") from exc
  if probe.get("schema") != ARCH_DUMP_SCHEMA or probe.get("drain_missing"):
    raise ValueError(f"{case.name}: architectural probe has invalid schema or missing drain")
  per_owner = case.expect.get("per_owner")
  if not isinstance(per_owner, list):
    raise ValueError(f"{case.name}: the scenario declares no per_owner launch contract")
  declared: dict[tuple[int, int], dict] = {}
  for item in per_owner:
    key = (item["ctx_slot"], item["ctx_generation"])
    if key in declared or "first_op_seq" not in item:
      raise ValueError(f"{case.name}: ambiguous or incomplete per_owner entry for {key}")
    declared[key] = item
  probe_entries = {(p["tile"], p["ctx_slot"], p["ctx_generation"]): p for p in probe["owners"]}
  if len(probe_entries) != len(probe["owners"]):
    raise ValueError(f"{case.name}: duplicate architectural probe owner")
  owners: list[dict] = []
  for record in manifest["owners"]:
    owner_key: tuple[int, int, int] = (record["tile"], record["ctx_slot"], record["ctx_generation"])
    entry = probe_entries.pop(owner_key, None)
    if entry is None:
      raise ValueError(f"{case.name}: architectural probe does not match accepted owner {owner_key}")
    if (owner_key[1], owner_key[2]) not in declared:
      raise ValueError(f"{case.name}: accepted owner {owner_key} outside the declared launch contract")
    if entry["launch"]["first_owner_op_seq"] != declared[owner_key[1:]]["first_op_seq"]:
      raise ValueError(f"{case.name}: measured first_owner_op_seq differs for {owner_key}")
    memory = [dict(observation) for observation in record["observed_l2"].values()]
    name = f"ctx{owner_key[1]}-g{owner_key[2]}.actual.bin"
    actual = read_terminal_bytes(directory, name, pins)
    output = record["output"]
    if len(actual) != output["length"]:
      raise ValueError(f"{case.name}/{name}: actual output length differs from the sealed receipt")
    memory.append(
      {
        "kind": "hbm",
        "address": output["base_iova"],
        "length": len(actual),
        "hex": actual.hex(),
        "sha256": pins[name],
      }
    )
    entry["memory"] = memory + entry["memory"]
    entry["provenance"].update(
      l2="banked L2 byte samples read during the accepted window",
      hbm="post-run HBM read of the output range at the final posedge",
    )
    owners.append(entry)
  if probe_entries:
    raise ValueError(f"{case.name}: probe contains owners not accepted in the capture")
  return {"schema": ARCH_DUMP_SCHEMA, "owners": owners}


def _flags_owners(case: NativeCase, config: Path) -> list[dict[str, Any]]:
  """Per-owner trusted text base and Loader text for the case's committed FLAGSCLR release."""
  from pipeline_validator.cosim.program_prepare import load_program_release

  release = load_program_release(ROOT / case.release_scenario, ROOT / case.package_root, config_path=config)
  owners = []
  for declared in case.expect["per_owner"]:
    pkg = release.packages[declared["slot"]]
    base = pkg.view["image"]["link_layout"]["text_base"]
    if type(base) is not int or base % 4 or pkg.view["image"].get("entry") != base:
      raise ValueError(f"{case.name}: slot {declared['slot']} has no trusted text base")
    owners.append({**declared, "text_base": base, "text": pkg.text})
  return owners


def grade_case(root: Path, case: NativeCase, plan: NativePlan, config: Path) -> dict[str, Any]:
  directory = root / case.name
  manifest, report = sealed(directory)
  if report["verdict"] not in ("PASS", "FAIL") or report.get("scope") != "native_execution_capture":
    raise ValueError(f"{case.name}: not a completed native execution capture")
  verify_trace_link(directory, report)
  if delay := case.inject.get("store_completion_delay_cycles"):
    witness = replay_store_completions(directory, delay, report)
    early = bool(witness["early_retirements"])
    if early != (T02_FAILURE in report["failures"]) or (early and report["verdict"] != "FAIL"):
      raise ValueError(f"{case.name}: capture verdict contradicts measured store retirement order")
  genuine, codes = True, set()
  if jitter := case.inject.get("issue_ready_jitter_cycles"):
    # Recomputed from the pinned raw bytes and the sealed retirement stream. A typed violation is
    # measured DUT evidence; a finding that only concerns the stimulus itself (the hold did not
    # engage, its handshake or seed denial was not observed) leaves the claim unproven instead.
    partial = replay_partial_accept(directory, jitter, report)
    codes = {v["code"] for v in partial["violations"]}
    if (partial["jitter"] or {}).get("seed") != case.seed:
      raise ValueError(f"{case.name}: the probe does not attest the case seed for the issue-ready jitter")
    if bool(codes) != (T11_FAILURE in report["failures"]) or (codes and report["verdict"] != "FAIL"):
      raise ValueError(f"{case.name}: capture verdict contradicts the measured partial-accept witness")
    genuine = partial["genuine"] is True and not codes
  banked = case.witness.get("phenomena") == [BANKED_PHENOMENON]
  banked_verdict = None
  banked_unproven = False
  banked_witness: dict[str, Any] = {}
  if banked:
    if not isinstance(report.get("banked_register"), dict) or not report.get("issue_raw_sha256"):
      raise ValueError(f"{case.name}: captured without the banked-register witness; recapture it")
    try:
      banked_witness = replay_banked_register(directory, report, case.inject["hold_scalar_load_cycles"])
    except (OSError, KeyError, TypeError, ValueError) as exc:
      raise ValueError(f"{case.name}: inconsistent banked-register evidence: {exc}") from exc
    banked_verdict = banked_witness["verdict"]
    failures = report.get("failures")
    if not isinstance(failures, list):
      raise ValueError(f"{case.name}: capture failures are not a list")
    # The capture verdict must be the one its own measured witness implies; the witness itself is
    # replayed above from the pinned raw bytes, never read from the report. An unrelated measured
    # failure stays a FAIL: only the banked causes are contradicted by the witness verdict.
    if report["verdict"] != ("FAIL" if failures else "PASS"):
      raise ValueError(f"{case.name}: capture verdict contradicts its own failure list")
    if banked_verdict == "INDEPENDENT":
      if BANK_FAILURE in failures or BANK_UNPROVEN in failures:
        raise ValueError(f"{case.name}: capture verdict contradicts an independent same-x5 witness")
    elif banked_verdict == "FALSE_DEPENDENCY":
      if report["verdict"] != "FAIL" or failures.count(BANK_FAILURE) != 1 or BANK_UNPROVEN in failures:
        raise ValueError(f"{case.name}: capture verdict contradicts the measured false dependency")
    elif banked_verdict == "UNPROVEN":
      if report["verdict"] != "FAIL" or failures.count(BANK_UNPROVEN) != 1 or BANK_FAILURE in failures:
        raise ValueError(f"{case.name}: capture verdict contradicts the unproven same-x5 witness")
      # BLOCKED only when nothing else failed: a real independent failure is never hidden.
      banked_unproven = set(failures) == {BANK_UNPROVEN}
    else:
      raise ValueError(f"{case.name}: unknown banked-register verdict {banked_verdict!r}")
  phenomena = case.witness.get("phenomena")
  flags_case = isinstance(phenomena, (list, tuple)) and FLAGS_PHENOMENON in phenomena
  flags_witness: dict[str, Any] = {}
  flags_ok = True
  if flags_case:
    # The directed FLAGSCLR image is straight-line and retires exactly 41 canonical words per
    # owner. Replay the sealed raw arch and retirement stream; a complete but coherent wrong
    # merge is measured evidence, while missing or contradictory instrumentation blocks.
    flags_witness = replay_flags_clear(
      directory, report, owners=_flags_owners(case, config), decode_arch=decode_arch_dump
    )
    flags_ok = flags_witness["verdict"] == "GENUINE"
    failures = report.get("failures")
    if not isinstance(failures, list):
      raise ValueError(f"{case.name}: capture failures are not a list")
    if flags_ok:
      if FLAGS_FAILURE in failures:
        raise ValueError(f"{case.name}: capture verdict contradicts a genuine ordered-flags witness")
    elif report["verdict"] != "FAIL" or failures.count(FLAGS_FAILURE) != 1:
      raise ValueError(f"{case.name}: capture verdict contradicts the measured ordered-flags witness")
  old_fetch_case = isinstance(phenomena, (list, tuple)) and OLD_FETCH_PHENOMENON in phenomena
  old_fetch_witness: dict[str, Any] = {}
  old_fetch_ok = True
  if old_fetch_case:
    old_fetch_witness = replay_old_fetch(directory, report, owners=_flags_owners(case, config))
    old_fetch_ok = old_fetch_witness["verdict"] == "GENUINE"
    failures = report.get("failures")
    if not isinstance(failures, list):
      raise ValueError(f"{case.name}: capture failures are not a list")
    if old_fetch_ok:
      if OLD_FETCH_FAILURE in failures:
        raise ValueError(f"{case.name}: capture verdict contradicts a genuine old-fetch witness")
    elif report["verdict"] != "FAIL" or failures.count(OLD_FETCH_FAILURE) != 1:
      raise ValueError(f"{case.name}: capture verdict contradicts the measured old-fetch witness")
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
  # Unproven only when the T-11 witness is the capture's sole failure: an independent measured
  # failure (golden bytes, retirement count, ...) is never hidden behind a missing stimulus.
  unproven = (
    not genuine and codes <= PARTIAL_ACCEPT_CODES["stimulus"] and set(report["failures"]) <= {T11_FAILURE}
  )
  if "FAIL" in checked or (capture_verdict == "FAIL" and not unproven and not banked_unproven):
    verdict = "FAIL"
  elif (
    capture_verdict == "PASS"
    and checked == ["PASS", "PASS"]
    and checks.get("g2_pass")
    and not oracle_report["blocked"]
    and genuine
    and (not banked or banked_verdict == "INDEPENDENT")
    and flags_ok
    and old_fetch_ok
  ):
    verdict = "PASS"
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
  if jitter:
    row["partial_accept"] = {"genuine": genuine, "violations": sorted(codes)}
    if verdict == "BLOCKED":
      row["reason"] = (
        "T11: the issue-ready hold stimulus was not established"
        if unproven
        else "T11 witness replayed, but capture, checker or oracle did not pass"
      )
  if banked:
    row["banked_register"] = {"verdict": banked_verdict, "unproven": banked_witness.get("unproven", [])}
    if verdict == "BLOCKED":
      row["reason"] = (
        "banked_register: same-x5 independence was not established"
        if banked_unproven
        else "banked witness replayed, but capture, checker or oracle did not pass"
      )
  if flags_case:
    row["flags_clear"] = {"verdict": flags_witness["verdict"], "violations": flags_witness["violations"]}
    if verdict == "BLOCKED":
      row["reason"] = "flags_clear: the ordered witness did not support a PASS"
  if old_fetch_case:
    row["old_fetch"] = {
      "verdict": old_fetch_witness["verdict"],
      "violations": old_fetch_witness["violations"],
    }
    if verdict == "BLOCKED":
      row["reason"] = "old_fetch: the redirect witness did not support a PASS"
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
