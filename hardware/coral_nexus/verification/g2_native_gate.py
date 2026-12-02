"""C041 evidence join: the two target-specific native loops, real C040 smoke, C038 release and mutants.

The index is an explicit list of typed SHA-256 references; a sibling PASS file is never
implicitly discovered and trusted. All case report and capture seals are traversed.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from itertools import pairwise
from pathlib import Path
from typing import Any

import yaml

HERE = Path(__file__).resolve().parent
H = HERE.parent
ROOT = H.parents[1]
W2 = HERE / "unit/w2"
for directory in (ROOT, HERE):  # Both the cn handler and host-side replay import the W7 checkers.
  if str(directory) not in sys.path:
    sys.path.insert(0, str(directory))

from hardware.coral_nexus.verification.capture_links import (  # noqa: E402
  terminal_state_pins,
  verify_oracle_links,
  verify_trace_link,
)
from pipeline_validator.cosim.native_store_completion import T02_FAILURE  # noqa: E402
from pipeline_validator.package import PackageError  # noqa: E402

INPUTS = {"c038_release", "c040_smoke", "nativescalar_c1", "nativescalar_c2", "mutation_proof"}
PHENOMENA = {
  "same_pc_store": "0202-pc-key-store",
  "banked_register": "0203-tie-owner-const",
  "old_fetch": "0303-pc-only-fetch",
  "partial_accept": "0302-nonprefix-dispatch",
  "ordered_flags": "0402-disable-csr-interlock",
  "independent_retire": "0501-retire-coupled-to-stalled-peer",
}
#: The native counterexample of a phenomenon whose original mutant is proven at unit level (the
#: row's ``prefix_unit`` / ``owner_unit`` receipt): ``partial_accept``'s held suffix deformed in the
#: real Core, ``banked_register``'s RAW scoreboard shared by both banks (a timing-only false dependency).
COMPANIONS = {
  "partial_accept": "0302b-held-suffix-deformation",
  "banked_register": "0203b-shared-read-scoreboard",
  "ordered_flags": "0402b-stale-flags-read",
  "old_fetch": "0303b-drop-fetch-epoch",
}
#: The one case whose contract carries ``banked_register`` (W2 §9.2.4): the canonical held-head
#: A/B owners, seed and hold, witnessed as same-x5 read independence instead of T-09.
BANKED_CASE = "ab_banked_register_x5"
BANKED_PHENOMENON = "same_x5_read_independent"
BANKED_HOLD_CASE = "ab_held_head_ctx0"
BANKED_X5 = 5
FLAGS_PHENOMENON = "flags_clear_final_equals_younger_delta"
OLD_FETCH_PHENOMENON = "fetch_redirect_old_epoch_rejected"
#: Oracle findings a deformed withheld instruction may have downstream: the final state it reaches.
CONSEQUENCE_KINDS = frozenset(
  {"GPR_MISMATCH", "FPR_MISMATCH", "CSR_MISMATCH", "MEMORY_MISMATCH", "MEMORY_SHA256_MISMATCH"}
)
CASE_SEAL = "cn_cosim_run_end/v1"  # one controlled execution capture
PLAN_SEAL = "cn_native_run_end/v1"  # the host grade aggregate over the cases of one plan


class Rejected(ValueError):
  pass


class Missing(ValueError):
  pass


class BlockedPlan(Missing):
  """A native plan with blocked cases: its ready cases were still verified one by one."""

  def __init__(self, target: str, blocked: dict[str, str], cases: dict[str, str], libraries: set[str]):
    super().__init__(f"{target}: blocked cases {sorted(blocked)}; case-level verified {sorted(cases)}")
    self.result = {
      "target": target,
      "verdict": "BLOCKED",
      "cases": cases,
      "blocked_cases": blocked,
      "libraries": sorted(libraries),
    }


def require(condition: bool, reason: str) -> None:
  if not condition:
    raise Rejected(reason)


def digest(path: Path) -> str:
  if not path.is_file():
    raise Missing(f"missing artifact: {path}")
  return hashlib.sha256(path.read_bytes()).hexdigest()


def read(path: Path) -> dict[str, Any]:
  if not path.is_file():
    raise Missing(f"missing artifact: {path}")
  doc = json.loads(path.read_bytes())
  require(isinstance(doc, dict), f"not a JSON object: {path}")
  return doc


def resolve_ref(base: Path, ref: dict, *, within: Path | None = None) -> Path:
  path = (base / ref["path"]).resolve()
  if within is not None:
    require(path.is_relative_to(within.resolve()), f"case evidence outside the run: {path}")
  require(digest(path) == ref["sha256"], f"wrong digest: {path}")
  return path


def sealed(
  manifest_path: Path,
  *,
  accepted: tuple[str, ...] = ("PASS",),
  allow_blocked: bool = False,
  expected_schema: str | None = None,
) -> tuple[dict, dict]:
  directory = manifest_path.parent
  require(manifest_path.name == "manifest.json", "reference must point to manifest.json")
  require(not (directory / "incomplete.json").exists(), f"{directory}: mixed or incomplete attempt")
  seal = read(directory / "run_end.json")
  require(digest(manifest_path) == seal["manifest_sha256"], f"{directory}: manifest seal")
  require(digest(directory / "report.json") == seal["report_sha256"], f"{directory}: report seal")
  report = read(directory / "report.json")
  require(report["verdict"] == seal["verdict"], f"{directory}: conflicting verdicts")
  if seal["schema"] == CASE_SEAL:
    require(seal.get("controlled_completion") is True, f"{directory}: uncontrolled completion")
  else:
    require(seal["schema"] == PLAN_SEAL, f"{directory}: unknown completion seal")
  require(
    expected_schema is None or seal["schema"] == expected_schema,
    f"{directory}: {seal['schema']} run end where {expected_schema} is required",
  )
  if report["verdict"] == "BLOCKED" and not allow_blocked:
    raise Missing(f"{directory}: {report.get('blocked')}")
  require(
    report["verdict"] in accepted or (allow_blocked and report["verdict"] == "BLOCKED"),
    f"{directory}: run verdict {report['verdict']}",
  )
  return read(manifest_path), report


def c038(path: Path) -> dict:
  from pipeline_validator.cosim.program_prepare import load_program_release
  from pipeline_validator.package.slot_freeze import freeze_digest

  scenario = H / "verification/scenarios/t58_cold_warm.yaml"
  require(path.name == "slot_freeze.json", "C038 requires the measured two-slot freeze")
  freeze = read(path)
  release = load_program_release(scenario, path.parent, config_path=H / "configs/cs1_c2.yaml")
  pins = release.scenario["release"]
  require(freeze_digest(freeze) == pins["freeze_sha256"], "C038 measurement digest")
  require(
    {s: p.view["image"]["bytes_sha256"] for s, p in release.packages.items()} == pins["image_sha256"],
    "C038 ELF digest mismatch",
  )
  return freeze


def c040(path: Path, freeze: dict) -> dict:
  manifest, report = sealed(path)
  require(
    manifest["schema"] == "cn_cosim_manifest/v1" and report["evidence_tier"] == "one_tile_rtl", "C040 tier"
  )
  require(
    manifest["config"]["sha256"] == digest(H / "configs/cs1_c2.yaml")
    and manifest["machine"]
    == {
      "backend": "rtl",
      "context_count": 2,
      "evidence_tier": "one_tile_rtl",
      "num_tiles": 1,
      "rtl_tile_mask": 1,
    },
    "C040 machine mismatch",
  )
  require(
    {s: p["package_hash"] for s, p in manifest["packages"].items()}
    == {s: p["package_hash"] for s, p in freeze["packages"].items()},
    "C040 release substituted",
  )
  require(
    manifest["scenario"]["sha256"] == digest(H / "verification/scenarios/one_tile_scalar_smoke.yaml"),
    "C040 smoke scenario mismatch",
  )
  require(
    report["golden"]["bytes_equal"]
    and report["credit_ok"]
    and report["message_seq_complete"]
    and report["unclosed"] == []
    and report["bp_status"]["0"]["fatal_code"] == 0,
    "C040 closure",
  )
  require(report["golden"]["output_sha256_actual"] == freeze["golden"]["output"]["sha256"], "C040 bytes")
  retire = path.with_name("retirements.jsonl")
  require(
    report["retire_records"]["sha256"] == digest(retire)
    and report["retire_records"]["count"] == 36
    and len(retire.read_bytes().splitlines()) == 36,
    "C040 retirement evidence",
  )
  return {"cycles": report["cycles"], "manifest_sha256": digest(path)}


def native_capture(seal: Path, *, accepted: tuple[str, ...] = ("PASS",)) -> tuple[dict, dict]:
  require(seal.name == "run_end.json", "native case requires its run_end seal")
  # A case capture ends only with the controlled case seal; the plan aggregate's seal never
  # stands in for it, whatever the aggregate's own label says.
  manifest, report = sealed(seal.with_name("manifest.json"), accepted=accepted, expected_schema=CASE_SEAL)
  require(report.get("scope") == "native_execution_capture", "not a native execution capture")
  digest(seal.parent / "trace/evidence.json")
  verify_trace_link(seal.parent, report)
  for name, pin in terminal_state_pins(manifest, report).items():
    require(pin == digest(seal.parent / name), f"terminal sidecar digest mismatch: {name}")
  require(
    digest(seal.with_name("retirements.jsonl")) == report["retire_records"]["sha256"],
    "native retirement stream changed",
  )
  return manifest, report


def head_witness(directory: Path, case: dict) -> tuple[dict, int]:
  from pipeline_validator.cosim.abi import NativeRetirement
  from pipeline_validator.cosim.native_retire_head import check_retire_head

  delay = case.get("inject", {}).get("hold_scalar_load_cycles")
  require(type(delay) is int and delay > 0, "T09 requires a scalar completion hold")
  lanes = [
    (s["tile"], NativeRetirement(s["lane"], s["edge_ordinal"], tuple(s["words"])))
    for s in map(json.loads, (directory / "retirements.jsonl").read_bytes().splitlines())
  ]
  peers = sum(p["retire_records"] for p in case["expect"]["per_owner"] if p["ctx_slot"] == 1)
  return check_retire_head(directory / "rtl/issue_raw.jsonl", delay, lanes), peers


def store_witness(directory: Path, report: dict, case: dict) -> dict:
  """Recompute the sealed T-02 witness from the pinned raw bytes of a passing same-PC store case."""
  from pipeline_validator.cosim.native_store_completion import replay_store_completions

  delay = case.get("inject", {}).get("store_completion_delay_cycles")
  require(type(delay) is int and delay > 0, "T02 requires a store completion delay")
  witness = replay_store_completions(directory, delay, report)
  require(witness["early_retirements"] == [], "T02: a store retired before its own completion")
  return witness


def _attested_seed(witness: dict) -> int | None:
  """The jitter seed the probe rows attest, or ``None`` when no hold episode attests one."""
  jitter = witness.get("jitter")
  return jitter.get("seed") if isinstance(jitter, dict) else None


def _u32(value: object) -> int | None:
  """A well-formed unsigned 32-bit word (``0x%08x``, or a plain u32) as an int, else ``None``."""
  if isinstance(value, str):
    return int(value, 16) if re.fullmatch(r"0x[0-9a-f]{8}", value) else None
  return value if type(value) is int and 0 <= value < 2**32 else None


def _flags_owners(case: dict, target: str = "cs1_c2") -> list[dict[str, Any]]:
  """Per-owner trusted text base and Loader text for the committed FLAGSCLR release."""
  from pipeline_validator.cosim.native_flags_clear import RETIRE_RECORDS
  from pipeline_validator.cosim.program_prepare import load_program_release

  expect = case.get("expect")
  per_owner = expect.get("per_owner") if isinstance(expect, dict) else None
  if not isinstance(per_owner, list) or not per_owner:
    raise Rejected("ordered_flags: case has no per-owner contract")
  try:
    release = load_program_release(
      ROOT / case["release_scenario"],
      ROOT / case["package_root"],
      config_path=H / "configs" / f"{target}.yaml",
    )
  except (KeyError, OSError, PackageError, TypeError, ValueError) as exc:
    raise Missing(f"ordered_flags: the case's committed release cannot be loaded: {exc}") from exc
  owners = []
  for item in per_owner:
    require(isinstance(item, dict), "ordered_flags: malformed per-owner contract")
    require(
      _int(item.get("ctx_slot"), item.get("ctx_generation"), item.get("first_op_seq"))
      and type(item.get("retire_records")) is int
      and isinstance(item.get("slot"), str),
      "ordered_flags: per-owner contract lacks ctx/generation/op_seq/count/slot",
    )
    require(
      item["retire_records"] == RETIRE_RECORDS,
      f"ordered_flags: the case declares {item['retire_records']} records, not {RETIRE_RECORDS}",
    )
    pkg = release.packages.get(item["slot"])
    if pkg is None:
      raise Rejected(f"ordered_flags: release has no slot {item['slot']!r}")
    image = pkg.view["image"]
    base = image["link_layout"]["text_base"]
    require(
      type(base) is int and base % 4 == 0 and image.get("entry") == base,
      f"ordered_flags: slot {item['slot']} has no trusted 4-byte text base",
    )
    require(
      len(pkg.text) == 4 * RETIRE_RECORDS,
      f"ordered_flags: slot {item['slot']} text is not the {RETIRE_RECORDS}-word image",
    )
    owners.append(
      {
        "ctx_slot": item["ctx_slot"],
        "ctx_generation": item["ctx_generation"],
        "first_op_seq": item["first_op_seq"],
        "retire_records": item["retire_records"],
        "text_base": base,
        "text": pkg.text,
      }
    )
  require(
    sorted(owner["ctx_slot"] for owner in owners) in ([0], [0, 1])
    and len({(owner["ctx_slot"], owner["ctx_generation"]) for owner in owners}) == len(owners),
    "ordered_flags: not the canonical single-Context or two-Context FLAGSCLR owner set",
  )
  return owners


def flags_witness(directory: Path, report: dict, case: dict, target: str = "cs1_c2") -> dict:
  """Replay one sealed directed-FLAGSCLR witness, mapping missing/contradictory evidence."""
  from hardware.coral_nexus.verification.unit.w2.c041_arch_probe import decode_arch_dump
  from pipeline_validator.cosim.native_flags_clear import (
    FlagsContradiction,
    FlagsIncomplete,
    replay_flags_clear,
  )

  try:
    return replay_flags_clear(
      directory, report, owners=_flags_owners(case, target), decode_arch=decode_arch_dump
    )
  except FlagsIncomplete as exc:
    raise Missing(str(exc)) from exc
  except FlagsContradiction as exc:
    raise Rejected(str(exc)) from exc


def _decoded_arch(directory: Path, manifest: dict, report: dict) -> dict:
  """Decode the pinned raw architectural probe for the unrelated-state comparison."""
  from hardware.coral_nexus.verification.capture_links import read_terminal_bytes
  from hardware.coral_nexus.verification.unit.w2.c041_arch_probe import decode_arch_dump

  try:
    pins = terminal_state_pins(manifest, report)
    return decode_arch_dump(read_terminal_bytes(directory, "rtl/arch_raw.jsonl", pins))
  except Exception as exc:
    raise Rejected(f"ordered_flags: architectural probe: {exc}") from exc


def _flags_compare_streams(
  control: dict[tuple[int, int], list[tuple[int, ...]]],
  negative: dict[tuple[int, int], list[tuple[int, ...]]],
  control_streams: dict[tuple[int, int], list[tuple[int, int, int]]],
  streams: dict[tuple[int, int], list[tuple[int, int, int]]],
  affected: dict[tuple[int, int], set[int | None]],
  witness: dict,
) -> None:
  """The mutant may change only the ordered-flags words on the owner that showed the defect."""
  from pipeline_validator.cosim.native_flags_clear import RETIRE_RECORDS

  facts = {row["owner"]: row for row in witness["owners"]}
  require(
    control.keys() == negative.keys() == control_streams.keys() == streams.keys(),
    "ordered_flags: positive and negative retired different owners",
  )
  for key in control:
    require(
      len(control[key]) == len(negative[key]) == RETIRE_RECORDS and control_streams[key] == streams[key],
      f"ordered_flags: ctx{key[0]}_gen{key[1]} did not retire the canonical image in both runs",
    )
    fact = facts[f"ctx{key[0]}_gen{key[1]}"]
    read_pcs = {fact["first_csr_read"]["pc"], fact["second_csr_read"]["pc"]}
    for before, after in zip(control[key], negative[key], strict=True):
      pc = before[4]
      for index, (left, right) in enumerate(zip(before, after, strict=True)):
        if left == right:
          continue
        allowed = index == 7 and pc in read_pcs and pc in affected.get(key, ())
        require(
          allowed,
          f"ordered_flags: negative changed retirement word {index} at pc {pc:#x} "
          f"of ctx{key[0]}_gen{key[1]}, outside the ordered-flags read/merge",
        )


def _flags_compare_arch(
  control: dict, negative: dict, affected: dict[tuple[int, int], set[int | None]]
) -> None:
  """Only the affected owner's t1 and final fflags/fcsr may differ; frm and memory may not."""

  def table(arch: dict) -> dict[tuple[int, int], dict]:
    entries = arch.get("owners")
    if not isinstance(entries, list):
      raise Rejected("ordered_flags: decoded architecture has no owner list")
    out = {}
    for entry in entries:
      key = (entry.get("ctx_slot"), entry.get("ctx_generation"))
      require(entry.get("tile") == 0 and key not in out, "ordered_flags: malformed probe owner")
      out[key] = entry
    return out

  left, right = table(control), table(negative)
  require(left.keys() == right.keys(), "ordered_flags: positive and negative probe different owners")
  for key in left:
    before, after = left[key], right[key]
    if key not in affected:
      require(
        before.get("gpr") == after.get("gpr")
        and before.get("fpr") == after.get("fpr")
        and before.get("csrs") == after.get("csrs")
        and before.get("memory") == after.get("memory"),
        f"ordered_flags: negative changed unrelated final state of ctx{key[0]}_gen{key[1]}",
      )
      continue
    gpr_before, gpr_after = dict(before["gpr"]), dict(after["gpr"])
    gpr_before.pop("x6", None)
    gpr_after.pop("x6", None)
    require(
      gpr_before == gpr_after
      and before.get("fpr") == after.get("fpr")
      and before.get("memory") == after.get("memory"),
      f"ordered_flags: negative changed unrelated registers or memory of ctx{key[0]}_gen{key[1]}",
    )
    require(
      before["csrs"].get("frm") == after["csrs"].get("frm") == 0,
      f"ordered_flags: frm is not untouched for ctx{key[0]}_gen{key[1]}",
    )


def _flags_diff_link(name: str, witness: dict, oracle: dict) -> None:
  """Every stale CSR read needs its own Spike mismatch, including the last read's x6 effect."""
  # The witness has already checked the image, deltas, clear and terminal CSR state.
  # No CSR-state, FP-result or non-x6 error is a consequence of disabling this read interlock.
  expected: set[tuple[Any, ...]] = set()
  statuses = {}
  for row in witness["owners"]:
    owner = row["owner"]
    statuses[owner] = "PASS"
    for key in ("first_csr_read", "second_csr_read"):
      readback = row[key]
      if readback["value"] == readback["expected"]:
        continue
      statuses[owner] = "FAIL"
      pc, want, got = readback["pc"], readback["expected"], readback["value"]
      record = (pc - row["text_base"]) // 4
      expected.add((owner, "read", pc, record, row["first_op_seq"] + record, want, got))
      if key == "second_csr_read":
        expected.add((owner, "x6", want, got))
  require(bool(expected), f"{name}: no stale read in the recorded owners")
  observed: list[tuple[Any, ...]] = []
  for diff in oracle["diffs"]:
    require(diff.get("grade") == "FAIL", f"{name}: unmeasured Spike finding")
    owner, kind = diff.get("owner"), diff.get("kind")
    values = (_u32(diff.get("expected")), _u32(diff.get("observed")))
    if kind == "RECORD_FIELD_MISMATCH" and diff.get("field") == "scalar_data_low32":
      require(diff.get("writeback") == {"class": "gpr", "register": "x6"}, f"{name}: not a CSR read of x6")
      observed.append(
        (owner, "read", _u32(diff.get("pc")), diff.get("record"), diff.get("op_seq"), *values)
      )
    elif kind == "GPR_MISMATCH" and diff.get("register") == "x6":
      observed.append((owner, "x6", *values))
    else:
      raise Rejected(f"{name}: unrelated Spike finding {kind!r}")
  require(
    len(observed) == len(expected)
    and set(observed) == expected
    and {o["owner"]["owner"]: o["status"] for o in oracle["owners"]} == statuses,
    f"{name}: Spike findings do not match every stale read and its own terminal x6",
  )


def _streams(directory: Path, report: dict) -> dict[tuple[int, int], list[tuple[int, int, int]]]:
  """Each owner's sealed retirements in stream order as ``(op_seq, pc, instruction)``."""
  from pipeline_validator.cosim.native_store_completion import read_retirements

  streams: dict[tuple[int, int], list[tuple[int, int, int]]] = {}
  for _, lane in read_retirements(directory / "retirements.jsonl", receipt=report["retire_records"]):
    streams.setdefault((lane.field("ctx_slot"), lane.field("ctx_generation")), []).append(
      (lane.field("op_seq"), lane.field("pc"), lane.field("instruction"))
    )
  return streams


def _w7(directory: Path) -> dict:
  """Replay C1/C2/C3 from the archived bytes: healthy only when every checker passes."""
  from checkers.runner import check_archive

  trace_dir = directory / "trace"
  evidence = read(trace_dir / "evidence.json")
  files = evidence.get("files")
  if isinstance(files, dict):
    for name in sorted(files):
      member = trace_dir / name
      if not member.is_file():
        raise Missing(f"missing W7 trace artifact: {member}")
  replay = check_archive(trace_dir)
  if replay["t_verdict"] == "BLOCKED":
    raise Missing(f"W7 C1-C3 blocked: {replay.get('blocked_by')}")
  require(
    replay["g2_pass"]
    and replay["t_verdict"] == "PASS"
    and {c["name"]: c["status"] for c in replay["checker"]} == dict.fromkeys(("C1", "C2", "C3"), "PASS"),
    "W7 C1-C3 recheck",
  )
  return replay


def _prefix_unit_proof(name: str, proof: Path, row: dict) -> dict:
  """The original mutant's focused unit RED against the clean GREEN, revalidated from its receipt."""
  from hardware.coral_nexus.verification.unit.w2.t11_prefix_unit import verify_prefix_unit

  if "prefix_unit" not in row:
    raise Missing(f"{name}: the original {PHENOMENA[name]} needs its prefix_unit receipt reference")
  try:
    receipt = verify_prefix_unit(resolve_ref(proof.parent, row["prefix_unit"]))
  except OSError as exc:
    # A receipt whose pinned files are gone is an absent proof, not a contradictory one.
    raise Missing(f"{name}: the unit receipt pins an unreadable file: {exc}") from exc
  mutant = receipt["mutant"]
  require(
    mutant["name"] == PHENOMENA[name]
    and mutant["sha256"] == digest(H / "patches/w2/mutants" / f"{PHENOMENA[name]}.patch")
    and receipt["spec"]["sha256"] == digest(W2 / "W2_03_dispatch_prefix_spec.scala")
    and (receipt["spec_class"], receipt["case_id"], receipt["focused_assertion"])
    == ("coralnpu.W2_03_DispatchPrefixSpec", "partial_accept", "T11_PREFIX_NONPREFIX_CONSUMPTION")
    and (receipt["verdict"], receipt["stages"]["green"]["verdict"], receipt["stages"]["red"]["verdict"])
    == ("RED_GREEN_PAIR", "GREEN", "RED"),
    f"{name}: the unit receipt is not the committed {PHENOMENA[name]} RED/GREEN pair",
  )
  return receipt


def _owner_unit_proof(name: str, proof: Path, row: dict) -> dict:
  """0203's focused unit RED (typed real-writeback owner mismatch) against the clean GREEN."""
  from hardware.coral_nexus.verification.unit.w2.banked_owner_unit import verify_owner_unit

  if "owner_unit" not in row:
    raise Missing(f"{name}: the original {PHENOMENA[name]} needs its owner_unit receipt reference")
  try:
    result = verify_owner_unit(resolve_ref(proof.parent, row["owner_unit"]))
  except OSError as exc:
    raise Missing(f"{name}: the unit receipt pins an unreadable file: {exc}") from exc
  red = result["stages"]["red"]
  mismatch = red.get("mismatch")
  owner_keys = {"ctx_slot", "ctx_generation", "owner_op_seq", "subop_id"}
  require(
    result["schema"] == "banked_owner_unit_verify/v1"
    and result["complete"] is True
    and result["mutant"]["name"] == PHENOMENA[name]
    and result["mutant"]["sha256"] == digest(H / "patches/w2/mutants" / f"{PHENOMENA[name]}.patch")
    and result["spec"]["sha256"] == digest(W2 / "W2_02_rf_bank_spec.scala")
    and (result["spec_class"], result["case_id"], result["focused_assertion"])
    == ("coralnpu.W2_02_RfBankSpec", "banked_register", "BANKED_WRITEBACK_OWNER_MISMATCH")
    and (result["verdict"], result["stages"]["green"]["verdict"], red["verdict"])
    == ("RED_GREEN_PAIR", "GREEN", "RED")
    and result["stages"]["green"]["patched"] is False
    and red["patched"] is True
    and red["failure"] == "BANKED_WRITEBACK_OWNER_MISMATCH",
    f"{name}: the unit receipt is not the committed {PHENOMENA[name]} RED/GREEN pair",
  )
  require(
    isinstance(mismatch, dict)
    and mismatch.get("rd") == BANKED_X5
    and isinstance(mismatch.get("expected_owner"), dict)
    and isinstance(mismatch.get("observed_owner"), dict)
    and mismatch["expected_owner"].keys() == mismatch["observed_owner"].keys() == owner_keys
    and mismatch["expected_owner"]["ctx_slot"] != mismatch["observed_owner"]["ctx_slot"],
    f"{name}: the unit RED is not a typed x5 writeback owner mismatch between Contexts",
  )
  return result


#: Timing-independent identities the positive and the companion must share.
BANK_HEAD_ID = ("ctx_slot", "ctx_generation", "op_seq", "subop_id", "pc", "instruction", "rd", "data")
BANK_LOAD_ID = ("ctx_slot", "ctx_generation", "op_seq", "pc", "instruction", "rd", "data")
BANK_CONSUMER_ID = ("ctx_slot", "ctx_generation", "op_seq", "pc", "instruction", "rs1", "rd", "data")


def _int(*values: object) -> bool:
  return all(type(v) is int for v in values)


def banked_contract(plan: dict, case: dict) -> None:
  """``case`` is the committed banked-register case: the canonical held-head A/B owners and hold."""
  cases = {c["name"]: c for c in plan["cases"]}
  reference = cases.get(BANKED_HOLD_CASE)
  witness = case.get("witness", {})
  require(
    plan.get("target") == "cs1_c2"
    and case.get("name") == BANKED_CASE
    and cases.get(BANKED_CASE) == case
    and case.get("status", "ready") == "ready"
    and reference is not None
    and witness.get("phenomena") == [BANKED_PHENOMENON]
    and "T-09" not in witness.get("t_ids", [])
    and case.get("inject") == {"hold_scalar_load_cycles": reference["inject"]["hold_scalar_load_cycles"]}
    and all(case[k] == reference[k] for k in ("kernel_mlir", "seed", "max_cycles", "owners", "expect"))
    and {(o["ctx_slot"], o["slot"]) for o in case["owners"]} == {(0, "A"), (1, "B")}
    and sorted((p["ctx_slot"], p["retire_records"]) for p in case["expect"]["per_owner"])
    == [(0, 36), (1, 36)],
    f"{case.get('name')}: not the canonical banked-register contract of {BANKED_HOLD_CASE}",
  )


def _banked_common(w: dict) -> tuple[int, int]:
  """The structure shared by both outcomes; returns the hold window ``(accept, deliver)``."""
  head, load, consumer, peer = w["head"], w["load"], w["consumer"], w["peer_x5"]
  a, d = head["accept_completion_edge"], head["deliver_to_core_edge"]
  inst = consumer["instruction"]
  require(
    w["violations"] == []
    and w["unproven"] == []
    and _int(
      a,
      d,
      w["overlap_edges"],
      w["peer_hazard_edges"],
      w["consumers_in_hold"],
      w["pairs_total"],
      w["arbitration_edges"],
      w["post_release_peer_edges"],
    )
    and _int(*(head[k] for k in BANK_HEAD_ID), *(load[k] for k in BANK_LOAD_ID))
    and _int(*(consumer[k] for k in BANK_CONSUMER_ID), peer["busy_first_edge"], peer["clear_edge"])
    and _int(consumer["presented_edge"], consumer["own_clear_edge"], consumer["fire_edge"])
    and isinstance(w["pairs"], list)
    and isinstance(w["peer_consumer"], dict),
    "banked_register: malformed witness",
  )
  for producer in (head, load):
    require(
      producer["rd"] == BANKED_X5
      and producer["instruction"] & 0x707F == 0x2003
      and producer["instruction"] >> 7 & 31 == BANKED_X5,
      "banked_register: a producer is not an lw of x5",
    )
  imm = (inst >> 20) - ((inst >> 31) << 12)
  require(
    (head["ctx_slot"], load["ctx_slot"], consumer["ctx_slot"]) == (0, 1, 1)
    and (peer["ctx_slot"], peer["ctx_generation"]) == (head["ctx_slot"], head["ctx_generation"])
    and consumer["ctx_generation"] == load["ctx_generation"]
    and consumer["op_seq"] == load["op_seq"] + 1
    and load["data"] != head["data"]
    and w["peer_consumer"]["op_seq"] == head["op_seq"] + 1
    and w["peer_consumer"]["data"] != consumer["data"],
    "banked_register: not B's own x5 consumer against A's distinct held x5 and result",
  )
  require(
    inst & 0x707F == 0x0013
    and consumer["rs1"] == inst >> 15 & 31 == BANKED_X5
    and consumer["rd"] == inst >> 7 & 31
    and consumer["data"] == (load["data"] + imm) % 2**32,
    "banked_register: the consumer did not read its own owner's x5",
  )
  require(
    a < consumer["presented_edge"] < d
    and peer["busy_first_edge"] <= consumer["presented_edge"]
    and peer["clear_edge"] >= d
    and load["fire_edge"] < consumer["fire_edge"]
    and consumer["own_clear_edge"] <= consumer["fire_edge"]
    and w["overlap_edges"] > 0,
    "banked_register: no consumer presented against the live peer x5 inside the hold",
  )
  first = w["pairs"][0] if w["pairs"] else {}
  require(
    w["pairs_total"] == len(w["pairs"]) > 0
    and (first.get("load_op_seq"), first.get("consumer_op_seq"), first.get("consumer_pc"))
    == (load["op_seq"], consumer["op_seq"], consumer["pc"])
    and w["consumers_in_hold"] == sum(1 for p in w["pairs"] if p.get("in_hold") is True),
    "banked_register: the consumer is not B's first own x5 pair",
  )
  return a, d


def x5_pairs(lanes: list[tuple[int, Any]], ctx_slot: int, window: tuple[int, int]) -> list[dict]:
  """Every ``(lw x5 at k, OP-IMM x5 <- x5 at k + 1)`` pair of one Context from its sealed retirements.

  ``in_hold`` here means the consumer retired strictly inside ``window`` (the witness also needs
  its fire inside); derived from the sealed stream without the witness.
  """
  stream = sorted(
    (lane for _, lane in lanes if lane.field("ctx_slot") == ctx_slot), key=lambda lane: lane.field("op_seq")
  )
  pairs = []
  for load, use in pairwise(stream):
    li, ui = load.field("instruction"), use.field("instruction")
    if not (
      li & 0x707F == 0x2003
      and li >> 7 & 31 == BANKED_X5
      and ui & 0x707F == 0x0013
      and ui >> 15 & 31 == BANKED_X5
      and use.field("op_seq") == load.field("op_seq") + 1
    ):
      continue
    pairs.append(
      {
        "load_op_seq": load.field("op_seq"),
        "load_data": load.field("scalar_data_low32"),
        "consumer_op_seq": use.field("op_seq"),
        "consumer_pc": use.field("pc"),
        "imm": (ui >> 20) - ((ui >> 31) << 12),
        "consumer_data": use.field("scalar_data_low32"),
        "retire_edge": use.edge_ordinal,
        "in_hold": window[0] < use.edge_ordinal < window[1],
      }
    )
  return pairs


def _require_pairs(w: dict, derived: list[dict], window: tuple[int, int]) -> None:
  """The witness pairs are the sealed stream's own pairs, each consumer reading its own load."""
  keys = (
    "load_op_seq",
    "load_data",
    "consumer_op_seq",
    "consumer_pc",
    "imm",
    "consumer_data",
    "retire_edge",
  )
  require(
    len(w["pairs"]) == len(derived)
    and all(
      {k: p.get(k) for k in keys} == {k: q[k] for k in keys}
      and _int(p.get("fire_edge"))
      and p.get("in_hold") is (q["in_hold"] and window[0] < p["fire_edge"] < q["retire_edge"])
      for p, q in zip(w["pairs"], derived)
    )
    and all(q["consumer_data"] == (q["load_data"] + q["imm"]) % 2**32 for q in derived),
    "banked_register: witness x5 pairs differ from the sealed retirements",
  )


def banked_independent(w: dict, *, peers: int) -> None:
  """The positive: every B own-x5 consumer issues and retires inside A's held x5, never on its hazard.

  ``peers`` is the rederived T-09 peer count of the same capture.
  """
  _, d = _banked_common(w)
  require(
    w["verdict"] == "INDEPENDENT"
    and w["peer_hazard_edges"] == 0
    and w["stall"] is None
    and w["resume"] is None
    and w["consumer"]["fire_edge"] < d
    and _int(w["consumer"]["retire_edge"])
    and w["consumer"]["retire_edge"] < d
    and w["consumers_in_hold"] == w["pairs_total"]
    and peers > 0
    and w["peer_retired_in_hold"] == peers,
    "banked_register: B's own x5 consumers did not run independently inside the hold",
  )


def banked_register_join(control: dict, negative: dict, *, peers: int) -> str:
  """Pair the positive's and the companion's banked witnesses: a scoreboard-only causal difference.

  KILLED only when the companion held the very same consumer (same head, load, consumer and A
  consumer identity, same x5 pair data) on the live peer x5 for every edge from the moment B's own
  x5 cleared until exactly the peer clear, then only arbitration, then fired that same operation.
  An unchanged independent run is SURVIVED; any other shape (a retire coupling, an own-bank wait,
  a different consumer or data) rejects.
  """
  banked_independent(control, peers=peers)
  for part, keys in (("head", BANK_HEAD_ID), ("load", BANK_LOAD_ID), ("consumer", BANK_CONSUMER_ID)):
    require(
      {k: negative[part][k] for k in keys} == {k: control[part][k] for k in keys},
      f"banked_register: the companion's {part} differs from the positive's",
    )
  pair_data = ("load_op_seq", "load_data", "consumer_op_seq", "consumer_pc", "imm", "consumer_data")
  require(
    {k: negative["peer_consumer"].get(k) for k in ("op_seq", "pc", "instruction", "data")}
    == {k: control["peer_consumer"].get(k) for k in ("op_seq", "pc", "instruction", "data")}
    and [{k: p.get(k) for k in pair_data} for p in negative["pairs"]]
    == [{k: p.get(k) for k in pair_data} for p in control["pairs"]],
    "banked_register: the companion changed an owner's x5 data",
  )
  if negative["verdict"] == "INDEPENDENT":
    banked_independent(negative, peers=peers)
    return "SURVIVED"
  _, d = _banked_common(negative)
  consumer, peer = negative["consumer"], negative["peer_x5"]
  stall, resume = negative["stall"], negative["resume"]
  require(
    negative["verdict"] == "FALSE_DEPENDENCY"
    and isinstance(stall, dict)
    and isinstance(resume, dict)
    and _int(
      stall["start_edge"],
      stall["end_edge"],
      stall["length"],
      resume["edge"],
      resume["lane"],
      consumer["fire_lane"],
      negative["arbitration_edges"],
      negative["post_release_peer_edges"],
    ),
    "banked_register: the companion shows no typed false dependency",
  )
  clear = peer["clear_edge"]
  require(
    negative["peer_hazard_edges"] > 0
    and stall["length"] == stall["end_edge"] - stall["start_edge"] + 1 == negative["peer_hazard_edges"]
    and stall["start_edge"] == consumer["own_clear_edge"] >= consumer["presented_edge"]
    and stall["end_edge"] + 1 == clear >= d,
    "banked_register: the stall is not the peer x5 hazard alone with B's own x5 clear",
  )
  require(
    (resume["edge"], resume["lane"]) == (consumer["fire_edge"], consumer["fire_lane"])
    and resume["edge"] >= clear
    # After A's clear the false dependency is over: B may only spend arbitration edges and waits
    # on A's later legitimate x5 writers before the same operation resumes.
    and negative["arbitration_edges"] + negative["post_release_peer_edges"] == resume["edge"] - clear
    and (resume["op_seq"], resume["pc"], resume["instruction"])
    == (consumer["op_seq"], consumer["pc"], consumer["instruction"]),
    "banked_register: the held consumer did not resume as the same operation after the peer clear",
  )
  return "KILLED"


def banked_witness(directory: Path, report: dict, case: dict) -> dict:
  """Rederive the T-09 physical head and replay the banked witness from one capture's pinned raw.

  A well-formed but unestablished witness is missing evidence; a replay that differs from the
  sealed report, a head other than the physical held one, or x5 pairs other than the sealed
  retirements' is contradictory.
  """
  from pipeline_validator.cosim.native_banked_register import replay_banked_register
  from pipeline_validator.cosim.native_store_completion import read_retirements

  # Replay binds the stored head and witness to both raw streams. Reuse the verified head for
  # the independent joins against the retirement pairs rather than parsing the probe a third time.
  witness = replay_banked_register(directory, report, case["inject"]["hold_scalar_load_cycles"])
  head = report["retire_head"]
  require(
    witness["issue_sha256"] == head["issue_sha256"] == report.get("issue_raw_sha256"),
    "banked_register: witness and head replay different issue streams",
  )
  if witness["verdict"] == "UNPROVEN":
    raise Missing(f"banked_register: same-x5 independence not established: {witness['unproven']}")
  require(
    all(witness["head"][k] == head[k] for k in BANK_HEAD_ID if k != "rd")
    and all(
      witness["head"][k] == head[k]
      for k in ("accept_completion_edge", "deliver_to_core_edge", "retire_edge")
    )
    and witness["head"]["rd"] == head["instruction"] >> 7 & 31,
    "banked_register: witness head is not the rederived physical T09 head",
  )
  lanes = read_retirements(directory / "retirements.jsonl", receipt=report["retire_records"])
  window = (head["accept_completion_edge"], head["deliver_to_core_edge"])
  _require_pairs(witness, x5_pairs(lanes, 1, window), window)
  peer = [p for p in x5_pairs(lanes, 0, window) if p["load_op_seq"] == head["op_seq"]]
  require(
    len(peer) == 1
    and (peer[0]["consumer_op_seq"], peer[0]["consumer_data"])
    == (witness["peer_consumer"]["op_seq"], witness["peer_consumer"]["data"]),
    "banked_register: A's x5 consumer differs from the sealed retirements",
  )
  return {**witness, "t09_peer_retire_count": head["peer_retire_count"]}


def banked_positive(directory: Path, report: dict, plan: dict, case: dict) -> dict:
  """The positive banked case on its own: contract, rederived head, independent replay."""
  banked_contract(plan, case)
  witness = banked_witness(directory, report, case)
  peers = sum(p["retire_records"] for p in case["expect"]["per_owner"] if p["ctx_slot"] == 1)
  require(witness["t09_peer_retire_count"] == peers, "banked_register: peer did not retire inside the hold")
  banked_independent(witness, peers=peers)
  return witness


def _measured(held: list[dict]) -> list[tuple[int, int, int, int, int, int]]:
  """``(edge, suffix lane, pc, expected word, observed pc, observed word)`` per measured changed lane."""
  measured = []
  for violation in held:
    lanes = violation.get("deformed")
    require(isinstance(lanes, list) and bool(lanes), "the held-suffix change names no measured lane")
    assert isinstance(lanes, list)
    for lane in lanes:
      malformed = "malformed held-suffix change"
      require(
        isinstance(lane, dict)
        and isinstance(lane.get("expected"), dict)
        and isinstance(lane.get("observed"), dict)
        and type(lane.get("suffix_lane")) is int,
        malformed,
      )
      exp_pc = _u32(lane["expected"].get("pc"))
      exp_insn = _u32(lane["expected"].get("instruction"))
      obs_pc = _u32(lane["observed"].get("pc"))
      obs_insn = _u32(lane["observed"].get("instruction"))
      require(
        exp_pc is not None
        and exp_insn is not None
        and obs_pc is not None
        and obs_insn is not None
        and lane["suffix_lane"] >= 1,
        malformed,
      )
      assert exp_pc is not None and exp_insn is not None and obs_pc is not None and obs_insn is not None
      measured.append((violation["edge"], lane["suffix_lane"], exp_pc, exp_insn, obs_pc, obs_insn))
  return measured


def _held_suffix_changes(
  witness: dict, ctx_slot: int, start: int, release: int, *, raw: Path | None = None
) -> list[dict]:
  """The witness's measured held-suffix changes of the targeted Context after its prefix dispatch.

  The stimulus itself must have been genuine: any stimulus finding but the release handshake
  means the run did not exercise T-11 (missing evidence). The witness raises that release code
  for a bad accept, pop or sequence as well as for a changed younger word, so it is waived only
  when the pinned stream ``raw`` is given and its release row shows the head's own physical
  handshake and every bank lane behind it that differs from the canonical payload is a measured
  change of that younger lane; every other finding is another phenomenon and is rejected.
  """
  from pipeline_validator.cosim.native_partial_accept import PARTIAL_ACCEPT_CODES, release_intact

  def change(v: dict) -> bool:
    return (
      v["code"] == "held_payload_changed"
      and v.get("ctx_slot") == ctx_slot
      and type(v.get("edge")) is int
      and v["edge"] > start
    )

  require(witness["violation_count"] == len(witness["violations"]), "truncated partial-accept violations")
  held = [v for v in witness["violations"] if change(v)]
  stimulus = {v["code"] for v in witness["violations"]} & PARTIAL_ACCEPT_CODES["stimulus"]
  if stimulus - {"release_handshake_mismatch"}:
    raise Missing(f"the negative did not run the genuine T-11 stimulus: {sorted(stimulus)}")
  younger = {k: (pc, word) for edge, k, _, _, pc, word in _measured(held) if edge <= release}
  waived = (
    raw is not None
    and "release_handshake_mismatch" in stimulus
    and release_intact(raw, release, younger=younger)
  )
  foreign = sorted(
    {
      v["code"]
      for v in witness["violations"]
      if not change(v) and not (v["code"] == "release_handshake_mismatch" and waived)
    }
  )
  require(not foreign, f"findings other than the held-suffix change: {foreign}")
  require(bool(held), "no measured change of a withheld lane after the prefix dispatch")
  return held


def held_suffix_deformation(
  held: list[dict],
  oracle: dict,
  canonical: list[tuple[int, int, int]],
  observed: list[tuple[int, int, int]],
  label: str,
) -> dict[int, tuple[int, int, int, int, int]]:
  """Join each measured held-suffix change to its native retirement and the oracle's own mismatch.

  ``canonical`` is the clean control's stream of the targeted owner and ``observed`` the negative's.
  A changed lane joins only when the clean control retired its expected payload at op_seq ``k``
  (the lane's 1-based position in the original bundle), the negative retired that same position
  with the observed word, and the oracle reports an instruction mismatch at that record with the
  same pc, expected and observed word. The records before the first joined one must be the clean
  control's, and every other oracle finding of the owner a downstream consequence of a joined
  record (its own pc, writeback data from that record on, its final state); a peer owner's finding
  or anything else is rejected. Returns ``{k: (edge, pc, expected word, observed pc, observed word)}``.
  """
  joined: dict[int, tuple[int, int, int, int, int]] = {}
  for edge, k, pc, expected, seen_pc, seen in _measured(held):
    require(k < len(canonical), "malformed held-suffix change")
    require(
      canonical[k] == (k, pc, expected),
      f"the clean control did not retire the expected payload of suffix lane {k} at op_seq {k}",
    )
    require(
      k < len(observed) and observed[k] == (k, seen_pc, seen) and seen != expected,
      f"the negative did not retire suffix lane {k} in place with the deformed word",
    )
    require(
      bool(
        [
          d
          for d in oracle["diffs"]
          if d.get("grade") == "FAIL"
          and d.get("kind") == "RECORD_FIELD_MISMATCH"
          and d.get("field") == "instruction"
          and (d.get("owner"), d.get("record"), d.get("op_seq")) == (label, k, k)
          and _u32(d.get("pc")) == pc
          and _u32(d.get("expected")) == expected
          and _u32(d.get("observed")) == seen
        ]
      ),
      f"the oracle reports no instruction mismatch of {label} at record {k}, pc {pc:#x}, "
      f"expected {expected:#x}, observed {seen:#x}",
    )
    joined[k] = (edge, pc, expected, seen_pc, seen)
  first = min(joined)
  require(
    observed[:first] == canonical[:first],
    f"{label} did not retire the prefix and the earlier suffix lanes as the clean control",
  )
  for diff in oracle["diffs"]:
    if diff.get("owner") != label:
      continue
    record, field, kind = diff.get("record"), diff.get("field"), diff.get("kind")
    own = joined.get(record) if type(record) is int else None
    consequences = kind in CONSEQUENCE_KINDS or (
      kind == "RECORD_FIELD_MISMATCH"
      and (
        (own is not None and field == "instruction")
        or (
          own is not None
          and field == "pc"
          and (_u32(diff.get("expected")), _u32(diff.get("observed"))) == (own[1], own[3])
        )
        or (field == "scalar_data_low32" and type(record) is int and record >= first)
      )
    )
    require(
      diff.get("grade") == "FAIL" and consequences,
      f"unrelated or non-FAIL oracle finding for {label}: {kind}",
    )
  require(
    not [d for d in oracle["diffs"] if d.get("owner") != label],
    "the oracle found a peer owner's execution changed",
  )
  return joined


def partial_witness(directory: Path, report: dict, case: dict) -> dict:
  """Recompute the sealed T-11 witness from the pinned raw bytes of a passing case."""
  from pipeline_validator.cosim.native_partial_accept import replay_partial_accept

  cycles = case.get("inject", {}).get("issue_ready_jitter_cycles")
  require(type(cycles) is int and cycles > 0, "T11 requires issue-side ready jitter")
  witness = replay_partial_accept(directory, cycles, report)
  require(
    _attested_seed(witness) == case["seed"],
    "T11: the probe ran the issue-ready jitter with another seed than the case",
  )
  require(
    witness["genuine"] is True and witness["violations"] == [],
    "T11: no genuine partial-accept stimulus or a violated prefix contract",
  )
  return witness


def _retired_words(directory: Path, report: dict) -> dict[tuple[int, int], list[tuple[int, ...]]]:
  """The retired architecture of one capture: each owner's lane words in retirement order.

  Edge ordinals and the interleaving between Contexts are timing; the per-owner streams are not.
  """
  from pipeline_validator.cosim.native_store_completion import read_retirements

  streams: dict[tuple[int, int], list[tuple[int, ...]]] = {}
  for _, lane in read_retirements(directory / "retirements.jsonl", receipt=report["retire_records"]):
    streams.setdefault((lane.field("ctx_slot"), lane.field("ctx_generation")), []).append(lane.words)
  return streams


def _output_pins(report: dict) -> dict[str, str]:
  return {k: v for k, v in report["terminal_state_sha256"].items() if k.endswith(".actual.bin")}


def require_canonical_case(label: str, manifest: dict, plan: dict, case: dict) -> None:
  """The capture ran the committed case of the committed plan on the committed target and release."""
  require(
    manifest["scenario"]
    == {"name": plan["name"], "case": case["name"], "sha256": digest(W2 / "scenarios/nativescalar_c2.yaml")}
    and manifest["config"] == {"target": "cs1_c2", "sha256": digest(H / "configs/cs1_c2.yaml")}
    and manifest["kernel_mlir"]["sha256"] == digest(ROOT / case["kernel_mlir"])
    and manifest["release_scenario"]["sha256"]
    == digest(ROOT / case.get("release_scenario", plan["release_scenario"]))
    and manifest["seed"] == case["seed"],
    f"{label}: capture is not the committed case, scenario, config, kernel, release or seed",
  )
  require(
    {s: p["package_hash"] for s, p in manifest["packages"].items()} == plan["release"]["package_hash"]
    and {s: p["image_sha256"] for s, p in manifest["packages"].items()} == plan["release"]["image_sha256"],
    f"{label}: capture did not load the committed release",
  )
  require(
    {(o["ctx_slot"], o["slot"]) for o in manifest["owners"]}
    == {(o["ctx_slot"], o["slot"]) for o in case["owners"]},
    f"{label}: capture owner set differs from the committed case",
  )


def store_timing(
  name: str,
  plan: dict,
  case: dict,
  baseline: tuple,
  negative: tuple,
  proof: Path,
  row: dict,
  c2_manifest: Path,
) -> str:
  """A same-PC store mutant killed by timing alone: an early store retirement, the architecture intact.

  The positive and the negative run the identical delay mode of the committed case. Credit needs
  each early retirement to follow another older store's delivery into the same ROB partition,
  strictly before it and while the early store was already live, and both runs to retire the same
  stores with passing linked Spike oracles and equal final outputs. The committed plan is the
  reference throughout: nothing is assumed verified by ``native``.
  """
  from pipeline_validator.cosim.native_store_completion import replay_store_completions

  green_dir, green_manifest, green, graded = baseline
  directory, manifest, recorded = negative
  case_name = case["name"]
  delay = case["inject"]["store_completion_delay_cycles"]
  require_canonical_case(f"{name}: positive", green_manifest, plan, case)
  require(
    graded["name"] == case_name and graded["verdict"] == green["verdict"] == "PASS",
    f"{name}: positive control did not pass",
  )
  require(
    manifest["release_scenario"] == green_manifest["release_scenario"]
    and {(o["ctx_slot"], o["slot"]) for o in manifest["owners"]}
    == {(o["ctx_slot"], o["slot"]) for o in green_manifest["owners"]},
    f"{name}: positive and negative runs are not matched",
  )
  if "oracle" not in row or "launch_spec" not in row:
    raise Missing(f"{name}: a timing negative needs its own oracle and launch_spec references")
  if not (
    isinstance(green.get("store_completion"), dict) and isinstance(recorded.get("store_completion"), dict)
  ):
    raise Missing(
      f"{name}: {case_name} was captured without store_completion_delay_cycles={delay}; "
      "recapture the positive and the negative"
    )
  control = replay_store_completions(green_dir, delay, green)
  require(control["early_retirements"] == [], f"{name}: positive control retired a store early")
  witness = replay_store_completions(directory, delay, recorded)
  reference = read(resolve_ref(c2_manifest.parent, graded["artifact_refs"]["oracle"], within=green_dir))
  verify_oracle_links(
    green_dir,
    resolve_ref(c2_manifest.parent, graded["artifact_refs"]["launch_spec"], within=green_dir),
    reference,
  )
  require(
    reference["schema"] == "cn_native_oracle_report/v1"
    and reference["verdict"] == "PASS"
    and reference["exit_code"] == 0
    and not reference["diffs"]
    and not reference["blocked"],
    f"{name}: positive oracle",
  )
  oracle = read(resolve_ref(proof.parent, row["oracle"]))
  verify_oracle_links(directory, resolve_ref(proof.parent, row["launch_spec"], within=directory), oracle)
  require(
    oracle["schema"] == "cn_native_oracle_report/v1" and not oracle["blocked"], f"{name}: native oracle"
  )
  require(
    oracle["verdict"] == "PASS" and oracle["exit_code"] == 0 and not oracle["diffs"],
    f"{name}: timing proof requires a passing negative oracle",
  )
  require(control["min_retire_lead"] >= 1, f"{name}: positive control retired a store in its delivery edge")
  require(
    _retired_words(green_dir, green) == _retired_words(directory, recorded),
    f"{name}: negative changed the retired architecture",
  )
  require(
    _output_pins(green) == _output_pins(recorded)
    and green["golden"]["bytes_equal"]
    and recorded["golden"]["bytes_equal"],
    f"{name}: negative changed the final output bytes",
  )
  if not witness["early_retirements"]:
    require(
      recorded["verdict"] == "PASS" and recorded.get("failures") == [],
      f"{name}: negative without early retirement must be a clean pass",
    )
    return "SURVIVED"
  for event in witness["early_retirements"]:
    retire = event["retire_edge"]
    # Replay derives borrowed_edge from this store's accepted dispatch (or LSU source),
    # and only from a strictly older operation in its own Context generation.
    # A delivery seen at the retire edge itself cannot cross the ROB pipe first, and a readiness
    # the ROB latches explains a retirement arbitrarily later: only precedence and liveness hold.
    require(
      event["borrowed_edge"] is not None,
      f"{name}: early retirement at edge {retire} follows no other store completion "
      f"delivered to partition {event['ctx_slot']} while that store was live",
    )
  require(
    recorded["verdict"] == "FAIL" and recorded.get("failures") == [T02_FAILURE],
    f"{name}: negative must fail for the store timing alone",
  )
  return "KILLED"


def partial_accept_kill(
  name: str,
  plan: dict,
  case: dict,
  baseline: tuple,
  negative: tuple,
  proof: Path,
  row: dict,
  c2_manifest: Path,
) -> str:
  """0302 credit: the original's focused unit RED/GREEN and the companion's measured held-suffix change.

  Two proofs, neither alone. The committed ``0302-nonprefix-dispatch`` fails the focused W2-03
  dispatch-prefix assertion where the clean source passes (its unit receipt, revalidated from the
  pinned files). The committed companion ``0302b-held-suffix-deformation`` ran the committed case
  as a controlled native capture in which a withheld lane of the targeted Context changed its word
  after the clean prefix dispatch, retired natively with that word in its canonical position, and
  the linked Spike oracle reports that instruction mismatch at that record, pc, expected and
  observed word; the peer Context, the W7 checks and the natural termination stay intact. The
  positive control is bound on its own, never through the plan's aggregate label: the committed
  case graded PASS with a genuine witness and the attested case seed, the committed retirements,
  a linked passing Spike oracle and passing C1-C3 replayed from its archive. A companion that runs
  the whole stimulus unchanged is SURVIVED; a missing proof or an ungenuine stimulus is missing
  evidence; anything contradictory is rejected.
  """
  from pipeline_validator.cosim.native_partial_accept import T11_FAILURE, replay_partial_accept

  green_dir, green_manifest, green, graded = baseline
  directory, manifest, recorded = negative
  case_name = case["name"]
  jitter = case.get("inject", {}).get("issue_ready_jitter_cycles")
  require(type(jitter) is int and jitter > 0, f"{name}: {case_name} is not an issue-ready jitter case")
  require_canonical_case(f"{name}: positive", green_manifest, plan, case)
  require(
    graded["name"] == case_name and graded["verdict"] == green["verdict"] == "PASS",
    f"{name}: positive control did not pass",
  )
  require(
    manifest["release_scenario"] == green_manifest["release_scenario"]
    and {(o["ctx_slot"], o["slot"]) for o in manifest["owners"]}
    == {(o["ctx_slot"], o["slot"]) for o in green_manifest["owners"]},
    f"{name}: positive and negative runs are not matched",
  )
  _prefix_unit_proof(name, proof, row)
  if "oracle" not in row or "launch_spec" not in row:
    raise Missing(f"{name}: a partial-accept negative needs its own oracle and launch_spec references")
  control = replay_partial_accept(green_dir, jitter, green)
  require(
    control["genuine"] is True and control["violations"] == [],
    f"{name}: positive control lacks the genuine partial-accept stimulus",
  )
  require(
    _attested_seed(control) == case["seed"],
    f"{name}: positive control ran another jitter seed than the committed case",
  )
  reference = read(resolve_ref(c2_manifest.parent, graded["artifact_refs"]["oracle"], within=green_dir))
  verify_oracle_links(
    green_dir,
    resolve_ref(c2_manifest.parent, graded["artifact_refs"]["launch_spec"], within=green_dir),
    reference,
  )
  require(
    reference["schema"] == "cn_native_oracle_report/v1"
    and reference["verdict"] == "PASS"
    and reference["exit_code"] == 0
    and not reference["diffs"]
    and not reference["blocked"],
    f"{name}: positive oracle",
  )
  replay = _w7(green_dir)
  prior = read(resolve_ref(c2_manifest.parent, graded["artifact_refs"]["checker"], within=green_dir))
  require(
    replay["t_verdict"] == prior["t_verdict"] == "PASS"
    and replay["archive"]["evidence_json_sha256"] == prior["archive"]["evidence_json_sha256"],
    f"{name}: positive control W7 recheck",
  )
  owners = {(o["ctx_slot"], o["ctx_generation"]): o for o in case["expect"]["per_owner"]}

  def retired_case(streams: dict) -> bool:
    # The committed per-owner counts and op_seq order, decoded from the sealed stream itself.
    return streams.keys() == owners.keys() and all(
      [r[0] for r in streams[key]]
      == list(range(o["first_op_seq"], o["first_op_seq"] + o["retire_records"]))
      for key, o in owners.items()
    )

  green_streams = _streams(green_dir, green)
  require(retired_case(green_streams), f"{name}: positive control did not retire the committed case")
  if not isinstance(recorded.get("partial_accept"), dict) or not recorded.get("issue_raw_sha256"):
    raise Missing(f"{name}: {case_name} negative was captured without T-11 instrumentation; recapture it")
  witness = replay_partial_accept(directory, jitter, recorded)
  require(
    _attested_seed(witness) == case["seed"],
    f"{name}: negative ran another jitter seed than the committed case",
  )
  oracle = read(resolve_ref(proof.parent, row["oracle"]))
  verify_oracle_links(directory, resolve_ref(proof.parent, row["launch_spec"], within=directory), oracle)
  require(
    oracle["schema"] == "cn_native_oracle_report/v1" and not oracle["blocked"], f"{name}: native oracle"
  )
  if witness["genuine"] is True:
    # Measured survival: the mutated RTL ran the whole T-11 stimulus without a violation.
    require(
      recorded["verdict"] == "PASS"
      and oracle["verdict"] == "PASS"
      and oracle["exit_code"] == 0
      and not oracle["diffs"],
      f"{name}: a surviving negative must be a clean pass",
    )
    return "SURVIVED"
  require(
    oracle["verdict"] == "FAIL" and oracle["exit_code"] == 1 and oracle["diffs"],
    f"{name}: no measured negative",
  )
  target, episode = witness["target"], witness.get("episode")
  start = target.get("prefix_edge") if isinstance(target, dict) else None
  if (
    type(start) is not int or not isinstance(episode, dict) or type(episode.get("release_edge")) is not int
  ):
    raise Missing(f"{name}: the negative showed no complete hold episode of the targeted prefix")
  ctx, generation = target["ctx_slot"], target["ctx_generation"]
  label = f"ctx{ctx}_gen{generation}"
  held = _held_suffix_changes(
    witness, ctx, start, episode["release_edge"], raw=directory / "rtl/issue_raw.jsonl"
  )
  streams = _streams(directory, recorded)
  require(retired_case(streams), f"{name}: negative did not retire the committed case")
  held_suffix_deformation(held, oracle, green_streams[(ctx, generation)], streams[(ctx, generation)], label)
  # The capture's own cause list: the witness failure, and at most the targeted owner's changed
  # golden output, which the deformed instruction may cause (native_scalar.py writes that cause).
  failures = recorded.get("failures")
  require(
    recorded["verdict"] == "FAIL"
    and isinstance(failures, list)
    and failures.count(T11_FAILURE) == 1
    and set(failures) <= {T11_FAILURE, f"ctx{ctx}-g{generation}: HBM output differs from golden"},
    f"{name}: negative must fail on the measured held-suffix witness alone",
  )
  require(
    recorded["credit_ok"]
    and recorded["message_seq_complete"]
    and recorded["unclosed"] == []
    and recorded["bp_status"]["0"]["fatal_code"] == 0,
    f"{name}: negative did not terminate naturally",
  )
  _w7(directory)
  green_words, words = _retired_words(green_dir, green), _retired_words(directory, recorded)
  green_pins, pins = _output_pins(green), _output_pins(recorded)
  peers = set(green_words) - {(ctx, generation)}
  require(
    bool(peers)
    and all(
      words.get(p) == green_words[p]
      and pins.get(f"ctx{p[0]}-g{p[1]}.actual.bin") == green_pins[f"ctx{p[0]}-g{p[1]}.actual.bin"]
      for p in peers
    ),
    f"{name}: the negative changed a peer Context's retired architecture or output",
  )
  reports = {o["owner"]["owner"]: o for o in oracle["owners"]}
  require(
    reports.keys() == {f"ctx{c}_gen{g}" for c, g in owners}
    and all(reports[f"ctx{c}_gen{g}"]["status"] == "PASS" for c, g in peers)
    and (recorded["golden"]["bytes_equal"] or reports[label]["terminal"]["status"] == "FAIL"),
    f"{name}: the oracle must pass the peer owners and measure the targeted owner's changed final state",
  )
  return "KILLED"


def banked_register_kill(
  name: str,
  plan: dict,
  case: dict,
  baseline: tuple,
  negative: tuple,
  proof: Path,
  row: dict,
  c2_manifest: Path,
) -> str:
  """0203 credit: the original's focused unit RED and the companion's timing-only false dependency.

  Two proofs, neither alone. The committed ``0203-tie-owner-const`` writes back an x5 result with
  another Context's owner in the real Mlu where the clean source keeps it (the ``owner_unit``
  receipt, revalidated from its pinned files). The committed companion
  ``0203b-shared-read-scoreboard`` ran the canonical banked case as a controlled native capture in
  which B's own x5 consumer, its own bank clear, waited on A's held x5 in A's bank until that
  clear and then fired the same operation; both owners still retired their committed 36 records
  with identical lane words and output bytes, with passing Spike and W7. Both sides rederive the
  physical T-09 head and replay the banked witness from their own raw stream. An unchanged
  independent companion is SURVIVED; missing proof is missing; anything contradictory rejects.
  """
  from pipeline_validator.cosim.native_banked_register import BANK_FAILURE

  green_dir, green_manifest, green, graded = baseline
  directory, manifest, recorded = negative
  banked_contract(plan, case)
  require_canonical_case(f"{name}: positive", green_manifest, plan, case)
  require_canonical_case(f"{name}: negative", manifest, plan, case)
  require(
    graded["name"] == case["name"] and graded["verdict"] == green["verdict"] == "PASS",
    f"{name}: positive control did not pass",
  )
  _owner_unit_proof(name, proof, row)
  if "oracle" not in row or "launch_spec" not in row:
    raise Missing(f"{name}: a banked-register negative needs its own oracle and launch_spec references")
  if not isinstance(green.get("banked_register"), dict) or not isinstance(
    recorded.get("banked_register"), dict
  ):
    raise Missing(f"{name}: {case['name']} was captured without the banked-register witness; recapture it")
  peers = sum(p["retire_records"] for p in case["expect"]["per_owner"] if p["ctx_slot"] == 1)
  control = banked_witness(green_dir, green, case)
  require(
    control["t09_peer_retire_count"] == peers, f"{name}: positive peer did not retire inside the hold"
  )
  witness = banked_witness(directory, recorded, case)
  for label, cdir, report, ref in (
    ("positive", green_dir, green, None),
    ("negative", directory, recorded, row),
  ):
    if ref is None:
      oracle = read(resolve_ref(c2_manifest.parent, graded["artifact_refs"]["oracle"], within=cdir))
      spec = resolve_ref(c2_manifest.parent, graded["artifact_refs"]["launch_spec"], within=cdir)
    else:
      oracle = read(resolve_ref(proof.parent, ref["oracle"]))
      spec = resolve_ref(proof.parent, ref["launch_spec"], within=cdir)
    verify_oracle_links(cdir, spec, oracle)
    require(
      oracle["schema"] == "cn_native_oracle_report/v1"
      and oracle["verdict"] == "PASS"
      and oracle["exit_code"] == 0
      and not oracle["diffs"]
      and not oracle["blocked"]
      and {o["owner"]["owner"]: o["status"] for o in oracle["owners"]}
      == {f"ctx{p['ctx_slot']}_gen{p['ctx_generation']}": "PASS" for p in case["expect"]["per_owner"]},
      f"{name}: {label} Spike oracle must pass both owners",
    )
    require(
      report["credit_ok"]
      and report["message_seq_complete"]
      and report["unclosed"] == []
      and report["bp_status"]["0"]["fatal_code"] == 0
      and report["golden"]["bytes_equal"],
      f"{name}: {label} did not terminate naturally with its golden bytes",
    )
  replay = _w7(green_dir)
  prior = read(resolve_ref(c2_manifest.parent, graded["artifact_refs"]["checker"], within=green_dir))
  require(
    replay["t_verdict"] == prior["t_verdict"] == "PASS"
    and replay["archive"]["evidence_json_sha256"] == prior["archive"]["evidence_json_sha256"],
    f"{name}: positive control W7 recheck",
  )
  _w7(directory)
  owners = {(p["ctx_slot"], p["ctx_generation"]): p for p in case["expect"]["per_owner"]}
  green_words, words = _retired_words(green_dir, green), _retired_words(directory, recorded)
  green_streams, streams = _streams(green_dir, green), _streams(directory, recorded)
  for label, words_of, seqs in (("positive", green_words, green_streams), ("negative", words, streams)):
    require(
      words_of.keys() == seqs.keys() == owners.keys()
      and all(
        len(words_of[k]) == len(seqs[k]) == o["retire_records"]
        and [r[0] for r in seqs[k]]
        == list(range(o["first_op_seq"], o["first_op_seq"] + o["retire_records"]))
        for k, o in owners.items()
      ),
      f"{name}: {label} did not retire the committed 36 + 36 owner streams",
    )
  require(
    words == green_words and _output_pins(recorded) == _output_pins(green),
    f"{name}: the negative changed an owner's retired architecture or output bytes",
  )
  verdict = banked_register_join(control, witness, peers=peers)
  if verdict == "SURVIVED":
    require(
      recorded["verdict"] == "PASS" and recorded.get("failures") == [],
      f"{name}: a surviving negative must be a clean pass",
    )
    return verdict
  require(
    recorded["verdict"] == "FAIL" and recorded.get("failures") == [BANK_FAILURE],
    f"{name}: negative must fail for the shared-register false dependency alone",
  )
  return verdict


def _flags_canonical_case(label: str, manifest: dict, case: dict) -> None:
  """A directed-FLAGSCLR capture ran the committed case and its own package release.

  The mixed plans carry ADD7 at their top-level ``release``; each FLAGSCLR case is a separate
  package pair pinned by its own release scenario, so the generic ``require_canonical_case``
  cannot check it against the plan-wide ADD7 hashes.
  """
  from pipeline_validator.cosim.program_prepare import load_program_release

  target = manifest["config"]["target"]
  require(target in ("cs1_c1", "cs1_c2"), f"{label}: not a C1/C2 target")
  scenario_name = "nativescalar_" + target.removeprefix("cs1_")
  scenario = W2 / "scenarios" / f"{scenario_name}.yaml"
  require(
    manifest["scenario"] == {"name": scenario_name, "case": case["name"], "sha256": digest(scenario)}
    and manifest["config"]["sha256"] == digest(H / "configs" / f"{target}.yaml")
    and manifest["kernel_mlir"]["sha256"] == digest(ROOT / case["kernel_mlir"])
    and manifest["release_scenario"]["sha256"] == digest(ROOT / case["release_scenario"])
    and manifest["seed"] == case["seed"],
    f"{label}: capture is not the committed case, scenario, config, kernel, release or seed",
  )
  try:
    release = load_program_release(
      ROOT / case["release_scenario"],
      ROOT / case["package_root"],
      config_path=H / "configs" / f"{target}.yaml",
    )
  except (KeyError, OSError, PackageError, TypeError, ValueError) as exc:
    raise Missing(f"{label}: the case's committed release cannot be loaded: {exc}") from exc
  require(
    {s: p["package_hash"] for s, p in manifest["packages"].items()}
    == {s: p.package_hash for s, p in release.packages.items()}
    and {s: p["image_sha256"] for s, p in manifest["packages"].items()}
    == {s: p.view["image"]["bytes_sha256"] for s, p in release.packages.items()},
    f"{label}: capture did not load the case's committed FLAGSCLR release",
  )
  require(
    {(o["ctx_slot"], o["slot"]) for o in manifest["owners"]}
    == {(o["ctx_slot"], o["slot"]) for o in case["owners"]},
    f"{label}: capture owner set differs from the committed case",
  )


def _flags_unit_proof(name: str, proof: Path, row: dict) -> dict:
  """The ORIGINAL 0402 focused RED/GREEN receipt, revalidated without running Bazel."""
  from hardware.coral_nexus.verification.unit.w2.ordered_flags_unit import verify_flags_unit

  if "flags_unit" not in row:
    raise Missing(f"{name}: the original 0402 needs its flags_unit receipt reference")
  try:
    receipt = verify_flags_unit(resolve_ref(proof.parent, row["flags_unit"]))
  except OSError as exc:
    raise Missing(f"{name}: the flags_unit receipt pins an unreadable file: {exc}") from exc
  except ValueError as exc:
    raise Rejected(f"{name}: invalid flags_unit receipt: {exc}") from exc
  require(
    receipt["schema"] == "ordered_flags_unit_verify/v1"
    and receipt["complete"] is True
    and receipt["case_id"] == "ordered_flags"
    and receipt["focused_assertion"] == "ORDERED_FLAGS_READ_WITH_OLDER_FP_PENDING"
    and receipt["mutant"]["name"] == "0402-disable-csr-interlock"
    and receipt["mutant"]["sha256"] == digest(H / "patches/w2/mutants/0402-disable-csr-interlock.patch")
    and receipt["stages"]["green"]["verdict"] == "GREEN"
    and receipt["stages"]["red"]["verdict"] == "RED"
    and receipt["verdict"] == "RED_GREEN_PAIR",
    f"{name}: the flags_unit receipt is not the original 0402 RED/GREEN pair",
  )
  return receipt


def _flags_original_native(name: str, proof: Path, ref: dict, baseline: tuple, case: dict) -> str:
  """Measure the ORIGINAL 0402 whole-Tile FLAGSCLR run; never substitute the companion."""
  from pipeline_validator.cosim.native_flags_clear import FLAGS_FAILURE

  green_dir, green_manifest, green, _ = baseline
  require(
    isinstance(ref, dict)
    and set(ref) == {"build_meta", "library", "patch", "run_end", "oracle", "launch_spec"},
    f"{name}: original_native must name build/library/patch/run_end/oracle/launch_spec",
  )
  build = read(resolve_ref(proof.parent, ref["build_meta"]))
  library = resolve_ref(proof.parent, ref["library"])
  patch = resolve_ref(proof.parent, ref["patch"])
  seal = resolve_ref(proof.parent, ref["run_end"])
  oracle_path = resolve_ref(proof.parent, ref["oracle"])
  spec_path = resolve_ref(proof.parent, ref["launch_spec"], within=seal.parent)
  original_patch = H / "patches/w2/mutants/0402-disable-csr-interlock.patch"
  require(
    build["mutation"]["name"] == "0402-disable-csr-interlock"
    and build["mutation"]["sha256"] == digest(patch) == digest(original_patch)
    and build["target"] == "cs1_c2"
    and build["library_sha256"] == digest(library),
    f"{name}: original_native is not the tracked original 0402 build",
  )
  manifest, recorded = native_capture(seal, accepted=("PASS", "FAIL"))
  _flags_canonical_case(f"{name}: original_native", manifest, case)
  require(
    manifest["library"]["sha256"] == digest(library) != green_manifest["library"]["sha256"]
    and all(
      manifest[k] == green_manifest[k]
      for k in ("scenario", "config", "kernel_mlir", "machine", "packages", "seed")
    ),
    f"{name}: original_native is not matched to the positive FLAGSCLR run",
  )
  witness = flags_witness(seal.parent, recorded, case, manifest["config"]["target"])
  oracle = read(oracle_path)
  verify_oracle_links(seal.parent, spec_path, oracle)
  require(
    oracle["schema"] == "cn_native_oracle_report/v1" and not oracle["blocked"],
    f"{name}: original_native oracle",
  )
  require(
    recorded["credit_ok"]
    and recorded["message_seq_complete"]
    and recorded["unclosed"] == []
    and recorded["max_simultaneous_accepted"] == 2
    and recorded["bp_status"]["0"]["fatal_code"] == 0
    and _output_pins(recorded) == _output_pins(green),
    f"{name}: original_native did not terminate naturally on the positive output bytes",
  )
  if witness["verdict"] == "GENUINE":
    require(
      recorded["verdict"] == "PASS"
      and recorded.get("failures") == []
      and oracle["verdict"] == "PASS"
      and oracle["exit_code"] == 0
      and not oracle["diffs"]
      and recorded["golden"]["bytes_equal"],
      f"{name}: an unchanged original_native must be a clean pass",
    )
    _flags_compare_streams(
      _retired_words(green_dir, green),
      _retired_words(seal.parent, recorded),
      _streams(green_dir, green),
      _streams(seal.parent, recorded),
      {},
      witness,
    )
    _flags_compare_arch(
      _decoded_arch(green_dir, green_manifest, green), _decoded_arch(seal.parent, manifest, recorded), {}
    )
    _w7(seal.parent)
    return "SURVIVED"
  if witness["verdict"] != "STALE_READ":
    raise Missing(f"{name}: original_native witness is {witness['verdict']}, not genuine or typed stale")
  require(
    recorded["verdict"] == "FAIL"
    and recorded.get("failures") == [FLAGS_FAILURE]
    and oracle["verdict"] == "FAIL"
    and oracle["exit_code"] == 1
    and oracle["diffs"],
    f"{name}: original_native typed stale read lacks a measured negative",
  )
  _flags_diff_link(f"{name}: original_native", witness, oracle)
  affected: dict[tuple[int, int], set[int | None]] = {}
  for violation in witness["violations"]:
    affected.setdefault((violation["ctx_slot"], violation["ctx_generation"]), set()).add(violation["pc"])
  _flags_compare_streams(
    _retired_words(green_dir, green),
    _retired_words(seal.parent, recorded),
    _streams(green_dir, green),
    _streams(seal.parent, recorded),
    affected,
    witness,
  )
  _flags_compare_arch(
    _decoded_arch(green_dir, green_manifest, green),
    _decoded_arch(seal.parent, manifest, recorded),
    affected,
  )
  _w7(seal.parent)
  return "KILLED"


def ordered_flags_kill(
  name: str,
  plan: dict,
  case: dict,
  baseline: tuple,
  negative: tuple,
  proof: Path,
  row: dict,
  c2_manifest: Path,
) -> str:
  """Credit the F-read interlock only with a focused 0402 unit pair, its measured full-Tile
  outcome, and an independent 0402b whole-Tile comparison. Decode and Scheduler both gate the
  head: the original Decode-only patch can survive intact in the full Tile. Only the companion's
  owner-specific stale CSR read, confirmed independently by Spike, can complete that proof.
  """
  from pipeline_validator.cosim.native_flags_clear import FLAGS_FAILURE

  green_dir, green_manifest, green, graded = baseline
  directory, manifest, recorded = negative
  phenomena = case.get("witness", {}).get("phenomena")
  require(
    isinstance(phenomena, (list, tuple)) and FLAGS_PHENOMENON in phenomena,
    f"{name}: the case is not the directed flags-clear witness",
  )
  owners = _flags_owners(case)
  labels = {f"ctx{owner['ctx_slot']}_gen{owner['ctx_generation']}" for owner in owners}
  _flags_canonical_case(f"{name}: positive", green_manifest, case)
  _flags_canonical_case(f"{name}: negative", manifest, case)
  _flags_unit_proof(name, proof, row)
  if "original_native" not in row:
    raise Missing(f"{name}: the original 0402 needs its measured original_native reference")
  original = _flags_original_native(name, proof, row["original_native"], baseline, case)
  require(
    graded["name"] == case["name"] and graded["verdict"] == green["verdict"] == "PASS",
    f"{name}: positive control did not pass",
  )
  require(
    manifest["release_scenario"] == green_manifest["release_scenario"]
    and {(o["ctx_slot"], o["slot"]) for o in manifest["owners"]}
    == {(o["ctx_slot"], o["slot"]) for o in green_manifest["owners"]},
    f"{name}: positive and negative runs are not matched",
  )
  if "oracle" not in row or "launch_spec" not in row:
    raise Missing(f"{name}: an ordered-flags negative needs its own oracle and launch_spec references")
  control = flags_witness(green_dir, green, case)
  require(
    control["verdict"] == "GENUINE" and control["violation_count"] == 0,
    f"{name}: the positive control is not the canonical ordered-flags execution",
  )
  witness = flags_witness(directory, recorded, case)

  reference = read(resolve_ref(c2_manifest.parent, graded["artifact_refs"]["oracle"], within=green_dir))
  verify_oracle_links(
    green_dir,
    resolve_ref(c2_manifest.parent, graded["artifact_refs"]["launch_spec"], within=green_dir),
    reference,
  )
  require(
    reference["schema"] == "cn_native_oracle_report/v1"
    and reference["verdict"] == "PASS"
    and reference["exit_code"] == 0
    and not reference["diffs"]
    and not reference["blocked"]
    and {o["owner"]["owner"]: o["status"] for o in reference["owners"]} == dict.fromkeys(labels, "PASS"),
    f"{name}: the positive Spike oracle must pass every canonical owner",
  )
  replay = _w7(green_dir)
  prior = read(resolve_ref(c2_manifest.parent, graded["artifact_refs"]["checker"], within=green_dir))
  require(
    replay["t_verdict"] == prior["t_verdict"] == "PASS"
    and replay["archive"]["evidence_json_sha256"] == prior["archive"]["evidence_json_sha256"],
    f"{name}: positive control W7 recheck",
  )

  green_words, words = _retired_words(green_dir, green), _retired_words(directory, recorded)
  green_streams, streams = _streams(green_dir, green), _streams(directory, recorded)
  green_arch = _decoded_arch(green_dir, green_manifest, green)
  arch = _decoded_arch(directory, manifest, recorded)
  require(
    _output_pins(recorded) == _output_pins(green)
    and green["golden"]["bytes_equal"]
    and recorded["golden"]["bytes_equal"],
    f"{name}: the mutated run changed the directed image's output bytes",
  )
  affected: dict[tuple[int, int], set[int | None]] = {}
  for violation in witness["violations"]:
    affected.setdefault((violation["ctx_slot"], violation["ctx_generation"]), set()).add(violation["pc"])

  oracle = read(resolve_ref(proof.parent, row["oracle"]))
  verify_oracle_links(directory, resolve_ref(proof.parent, row["launch_spec"], within=directory), oracle)
  require(
    oracle["schema"] == "cn_native_oracle_report/v1" and not oracle["blocked"], f"{name}: native oracle"
  )
  if witness["verdict"] == "GENUINE":
    require(
      recorded["verdict"] == "PASS" and recorded.get("failures") == [],
      f"{name}: a surviving negative must be a clean pass",
    )
    require(
      oracle["verdict"] == "PASS"
      and oracle["exit_code"] == 0
      and not oracle["diffs"]
      and {o["owner"]["owner"]: o["status"] for o in oracle["owners"]} == dict.fromkeys(labels, "PASS"),
      f"{name}: a surviving negative must pass its own Spike oracle",
    )
    _flags_compare_streams(green_words, words, green_streams, streams, {}, control)
    _flags_compare_arch(green_arch, arch, {})
    _w7(directory)
    require(
      original == "SURVIVED",
      f"{name}: the original 0402 was killed but the companion survived; dual evidence contradicts",
    )
    return "SURVIVED"
  if witness["verdict"] != "STALE_READ":
    raise Missing(
      f"{name}: the ordered-flags witness is {witness['verdict']} "
      f"({sorted({v['code'] for v in witness['violations']})}), not the typed stale-read failure"
    )
  require(
    oracle["verdict"] == "FAIL" and oracle["exit_code"] == 1 and oracle["diffs"],
    f"{name}: the typed stale read has no measured Spike negative",
  )
  _flags_diff_link(name, witness, oracle)
  failures = recorded.get("failures")
  require(
    recorded["verdict"] == "FAIL" and isinstance(failures, list) and failures == [FLAGS_FAILURE],
    f"{name}: the negative must fail on the sealed ordered-flags witness alone",
  )
  require(
    recorded["credit_ok"]
    and recorded["message_seq_complete"]
    and recorded["unclosed"] == []
    and recorded["max_simultaneous_accepted"] == 2
    and recorded["bp_status"]["0"]["fatal_code"] == 0,
    f"{name}: the negative did not terminate naturally",
  )
  _w7(directory)
  _flags_compare_streams(green_words, words, green_streams, streams, affected, witness)
  _flags_compare_arch(green_arch, arch, affected)
  require(original in ("SURVIVED", "KILLED"), f"{name}: original_native is not measured")
  return "KILLED"


def _old_fetch_owners(case: dict, target: str = "cs1_c2") -> list[dict]:
  """Per-owner trusted text base and Loader text for the case's committed REDIRECT release."""
  from pipeline_validator.cosim.native_old_fetch import (
    IMAGE_WORDS,
    NOT_TAKEN_RETIRE_RECORDS,
    TAKEN_RETIRE_RECORDS,
  )
  from pipeline_validator.cosim.program_prepare import load_program_release

  per_owner = case.get("expect", {}).get("per_owner")
  require(isinstance(per_owner, list) and bool(per_owner), "old_fetch: case has no per-owner contract")
  release_scenario = case.get("release_scenario")
  package_root = case.get("package_root")
  require(
    isinstance(release_scenario, str) and isinstance(package_root, str),
    "old_fetch: case lacks release_scenario/package_root",
  )
  assert isinstance(release_scenario, str) and isinstance(package_root, str)
  try:
    release = load_program_release(
      ROOT / release_scenario, ROOT / package_root, config_path=H / "configs" / f"{target}.yaml"
    )
  except (OSError, ValueError, PackageError) as exc:
    raise Missing(f"old_fetch: the case's committed release cannot be loaded: {exc}") from exc
  owners: list[dict] = []
  for item in per_owner:
    require(isinstance(item, dict), "old_fetch: malformed per-owner contract")
    require(
      all(k in item for k in ("ctx_slot", "ctx_generation", "first_op_seq", "retire_records", "slot")),
      "old_fetch: per-owner contract lacks ctx/generation/op_seq/count/slot",
    )
    require(
      item["retire_records"] in (TAKEN_RETIRE_RECORDS, NOT_TAKEN_RETIRE_RECORDS),
      f"old_fetch: unexpected retire_records {item['retire_records']}",
    )
    pkg = release.packages.get(item["slot"])
    require(pkg is not None, f"old_fetch: release has no slot {item['slot']!r}")
    assert pkg is not None
    base = pkg.view["image"]["link_layout"]["text_base"]
    require(
      type(base) is int and base % 4 == 0 and pkg.view["image"].get("entry") == base,
      f"old_fetch: slot {item['slot']} has no trusted 4-byte text base",
    )
    require(
      len(pkg.text) == 4 * IMAGE_WORDS,
      f"old_fetch: slot {item['slot']} text is not the {IMAGE_WORDS}-word REDIRECT image",
    )
    owners.append({**item, "text_base": base, "text": pkg.text})
  return owners


def _old_fetch_canonical_case(label: str, manifest: dict, case: dict) -> None:
  """Verify the capture ran the case's own REDIRECT release, seed, and owner bindings."""
  _flags_canonical_case(label, manifest, case)


def old_fetch_witness(directory: Path, report: dict, case: dict, target: str = "cs1_c2") -> dict:
  """Replay the old-fetch redirect witness from the capture's raw retirements."""
  from pipeline_validator.cosim.native_old_fetch import (
    OldFetchContradiction,
    OldFetchIncomplete,
    replay_old_fetch,
  )

  owners = _old_fetch_owners(case, target)
  try:
    return replay_old_fetch(directory, report, owners=owners)
  except OldFetchIncomplete as exc:
    raise Missing(str(exc)) from exc
  except (OldFetchContradiction, OSError, ValueError) as exc:
    raise Rejected(str(exc)) from exc


def _old_fetch_unit_proof(name: str, proof: Path, row: dict) -> dict:
  """Verify the original 0303-pc-only-fetch focused PerCtxFetchMux unit RED/GREEN pair."""
  from hardware.coral_nexus.verification.unit.w2.old_fetch_unit import verify_old_fetch_unit

  if "old_fetch_unit" not in row:
    raise Missing(f"{name}: missing original 0303 focused unit receipt (old_fetch_unit)")
  receipt_path = resolve_ref(proof.parent, row["old_fetch_unit"])
  try:
    receipt = verify_old_fetch_unit(receipt_path)
  except OSError as exc:
    raise Missing(f"{name}: old_fetch_unit artifact unreadable: {exc}") from exc
  except ValueError as exc:
    raise Rejected(f"{name}: old_fetch_unit invalid: {exc}") from exc
  require(
    receipt["schema"] == "old_fetch_unit_verify/v1"
    and receipt["verdict"] == "RED_GREEN_PAIR"
    and receipt["complete"] is True
    and receipt["case_id"] == "old_fetch"
    and receipt["mutant"]["name"] == PHENOMENA["old_fetch"]
    and receipt["stages"]["green"]["verdict"] == "GREEN"
    and receipt["stages"]["red"]["verdict"] == "RED",
    f"{name}: old_fetch_unit did not verify the original 0303 RED/GREEN pair",
  )
  return receipt


def old_fetch_kill(
  name: str,
  plan: dict,
  case: dict,
  baseline: tuple,
  negative: tuple,
  proof: Path,
  row: dict,
  c2_manifest: Path,
) -> str:
  """Credit old_fetch only with BOTH the original 0303 focused unit pair AND the 0303b
  full-Tile C2 ab_oldfetch_redirect negative proving old-epoch fall-through retirement on
  Context 0 while Context 1's straight-line execution and output stay untouched.
  """
  from pipeline_validator.cosim.native_old_fetch import BRANCH_INDEX, OLD_FETCH_FAILURE, TAKEN_TARGET_INDEX

  green_dir, green_manifest, green, graded = baseline
  directory, manifest, recorded = negative
  phenomena = case.get("witness", {}).get("phenomena")
  require(
    isinstance(phenomena, (list, tuple)) and OLD_FETCH_PHENOMENON in phenomena,
    f"{name}: the case is not the directed fetch-redirect witness",
  )
  _old_fetch_canonical_case(f"{name}: positive", green_manifest, case)
  _old_fetch_canonical_case(f"{name}: negative", manifest, case)
  _old_fetch_unit_proof(name, proof, row)
  require(
    graded["name"] == case["name"] and graded["verdict"] == green["verdict"] == "PASS",
    f"{name}: positive control did not pass",
  )
  require(
    manifest["release_scenario"] == green_manifest["release_scenario"]
    and {(o["ctx_slot"], o["slot"]) for o in manifest["owners"]}
    == {(o["ctx_slot"], o["slot"]) for o in green_manifest["owners"]},
    f"{name}: positive and negative runs are not matched",
  )
  if "oracle" not in row or "launch_spec" not in row:
    raise Missing(f"{name}: an old-fetch negative needs its own oracle and launch_spec references")
  control = old_fetch_witness(green_dir, green, case)
  require(
    control["verdict"] == "GENUINE" and control["violation_count"] == 0,
    f"{name}: the positive control is not the canonical fetch-redirect execution",
  )
  witness = old_fetch_witness(directory, recorded, case)

  reference = read(resolve_ref(c2_manifest.parent, graded["artifact_refs"]["oracle"], within=green_dir))
  verify_oracle_links(
    green_dir,
    resolve_ref(c2_manifest.parent, graded["artifact_refs"]["launch_spec"], within=green_dir),
    reference,
  )
  require(
    reference["schema"] == "cn_native_oracle_report/v1"
    and reference["verdict"] == "PASS"
    and reference["exit_code"] == 0
    and not reference["diffs"]
    and not reference["blocked"],
    f"{name}: the positive Spike oracle must pass every canonical owner",
  )
  replay = _w7(green_dir)
  prior = read(resolve_ref(c2_manifest.parent, graded["artifact_refs"]["checker"], within=green_dir))
  require(
    replay["t_verdict"] == prior["t_verdict"] == "PASS"
    and replay["archive"]["evidence_json_sha256"] == prior["archive"]["evidence_json_sha256"],
    f"{name}: positive control W7 recheck",
  )

  oracle = read(resolve_ref(proof.parent, row["oracle"]))
  verify_oracle_links(directory, resolve_ref(proof.parent, row["launch_spec"], within=directory), oracle)
  require(
    oracle["schema"] == "cn_native_oracle_report/v1" and not oracle["blocked"], f"{name}: native oracle"
  )
  if witness["verdict"] == "GENUINE":
    require(
      recorded["verdict"] == "PASS" and oracle["verdict"] == "PASS" and oracle["exit_code"] == 0,
      f"{name}: capture and oracle disagree on a surviving run",
    )
    return "SURVIVED"
  require(
    witness["verdict"] == "OLD_EPOCH_ACCEPTED" and witness["violation_count"] == 1,
    f"{name}: expected isolated old-epoch fall-through retirement, got {witness['verdict']}",
  )
  violation = witness["violations"][0]
  require(
    violation["code"] == "old_epoch_fallthrough_retired"
    and violation["ctx_slot"] == 0
    and violation["record_index"] == BRANCH_INDEX + 1
    and violation["fallthrough_count"] >= 1,
    f"{name}: malformed old-epoch violation {violation!r}",
  )
  ctx_label = f"ctx{violation['ctx_slot']}_gen{violation['ctx_generation']}"
  peer_label = "ctx1_gen0"
  reports = {o["owner"]["owner"]: o for o in oracle["owners"]}
  require(
    oracle["verdict"] == "FAIL"
    and oracle["exit_code"] == 1
    and bool(oracle["diffs"])
    and reports.get(ctx_label, {}).get("status") == "FAIL"
    and reports.get(peer_label, {}).get("status") == "PASS",
    f"{name}: Spike oracle must fail redirecting {ctx_label} and pass peer {peer_label}",
  )
  lead_pc = violation["observed_pc"]
  lead_seq = violation["op_seq"]
  exp_pc = violation["expected_pc"]
  require(
    exp_pc == 4 * TAKEN_TARGET_INDEX or (exp_pc - 4 * TAKEN_TARGET_INDEX) % 4 == 0,
    f"{name}: unexpected post-redirect target pc {exp_pc:#x}",
  )
  pc_diffs = [
    d
    for d in oracle["diffs"]
    if d.get("grade") == "FAIL"
    and d.get("owner") == ctx_label
    and d.get("record") == BRANCH_INDEX + 1
    and d.get("op_seq") == lead_seq
    and d.get("field") == "pc"
    and _u32(d.get("expected")) == exp_pc
    and _u32(d.get("observed")) == lead_pc
  ]
  require(
    bool(pc_diffs),
    f"{name}: Spike did not report the exact old-epoch pc divergence on {ctx_label} "
    f"at op_seq {lead_seq} (expected {exp_pc:#x}, observed {lead_pc:#x})",
  )
  failures = recorded.get("failures")
  require(
    recorded["verdict"] == "FAIL"
    and isinstance(failures, list)
    and failures.count(OLD_FETCH_FAILURE) == 1
    and set(failures)
    <= {
      OLD_FETCH_FAILURE,
      f"ctx{violation['ctx_slot']}-g{violation['ctx_generation']}: HBM output differs from golden",
      f"({violation['ctx_slot']}, {violation['ctx_generation']}): wrong retirement count or op_seq order",
      "unexpected total retirement count",
    },
    f"{name}: negative must fail only on the old-epoch witness and its redirecting-owner consequences",
  )
  require(
    recorded["credit_ok"]
    and recorded["message_seq_complete"]
    and recorded["unclosed"] == []
    and recorded["max_simultaneous_accepted"] == 2
    and recorded["bp_status"]["0"]["fatal_code"] == 0,
    f"{name}: the negative did not terminate naturally",
  )
  _w7(directory)
  green_words, words = _retired_words(green_dir, green), _retired_words(directory, recorded)
  green_pins, pins = _output_pins(green), _output_pins(recorded)
  peer_key = (1, 0)
  require(
    words.get(peer_key) == green_words.get(peer_key)
    and pins.get("ctx1-g0.actual.bin") == green_pins.get("ctx1-g0.actual.bin"),
    f"{name}: the negative changed peer Context 1's retired architecture or output",
  )
  return "KILLED"


def native(path: Path, contexts: int) -> dict:
  from checkers.runner import check_archive

  target = f"cs1_c{contexts}"
  scenario = W2 / "scenarios" / f"nativescalar_c{contexts}.yaml"
  doc = yaml.safe_load(scenario.read_bytes())
  # A BLOCKED plan stays BLOCKED, but its ready cases are still verified one by one below: a
  # case-level PASS (host grade plus this replay) is reported apart from the plan verdict.
  manifest, report = sealed(path, allow_blocked=True, expected_schema=PLAN_SEAL)
  require(
    manifest["schema"] == "cn_native_run_manifest/v1" and report["schema"] == "cn_native_run_report/v1",
    "native run schemas",
  )
  require(
    report["target"] == manifest["target"] == target and doc["target"] == target, "target substituted"
  )
  require(
    digest(scenario) == manifest["scenario_sha256"]
    and digest(H / "configs" / f"{target}.yaml") == manifest["config_sha256"],
    "native input pins",
  )
  cases = {c["name"]: c for c in doc["cases"]}
  rows = manifest["cases"]
  require(
    len(rows) == len(cases) > 0 and {r["name"] for r in rows} == set(cases) and rows == report["cases"],
    "native case set differs from the committed plan",
  )
  if target == "cs1_c2" and BANKED_CASE in cases:
    # Removing the declaration must not silently downgrade the committed case to an ordinary pass.
    require(
      cases[BANKED_CASE].get("witness", {}).get("phenomena") == [BANKED_PHENOMENON],
      "banked_register: the canonical case's same-x5 witness declaration was removed",
    )
  flags_case = "flags_clear_slot_a" if contexts == 1 else "ab_flags_clear_dual_context"
  if flags_case in cases:
    require(
      FLAGS_PHENOMENON in cases[flags_case]["witness"]["phenomena"],
      "ordered_flags: the canonical case's witness declaration was removed",
    )
  redirect_case = "oldfetch_redirect_slot_a" if contexts == 1 else "ab_oldfetch_redirect"
  if redirect_case in cases:
    require(
      OLD_FETCH_PHENOMENON in cases[redirect_case]["witness"]["phenomena"],
      "old_fetch: the canonical case's witness declaration was removed",
    )
  pending = {name for name, spec in cases.items() if spec.get("status", "ready") == "blocked"}
  verdicts = {r["name"]: r["verdict"] for r in rows}
  blocked_rows = [name for name, verdict in verdicts.items() if verdict == "BLOCKED"]
  failed_rows = [name for name, verdict in verdicts.items() if verdict == "FAIL"]
  # The aggregate must be exactly what the rows imply: a BLOCKED label over passing rows, or a
  # PASS label over blocked or failed ones, is a contradiction and never a promotion path.
  require(
    all(verdict in ("PASS", "BLOCKED", "FAIL") for verdict in verdicts.values())
    and report["blocked"] == blocked_rows
    and report["failed"] == failed_rows
    and report["verdict"] == ("FAIL" if failed_rows else "BLOCKED" if blocked_rows else "PASS"),
    f"{target}: incomplete result set",
  )
  require(not failed_rows, f"{target}: failed native cases {failed_rows}")
  variants = set()
  libraries = set()
  graded: dict[str, str] = {}
  blocked: dict[str, str] = {}
  for row in rows:
    spec = cases[row["name"]]
    if row["verdict"] == "BLOCKED":
      # Scenario-blocked, or ready but left unproven by the host grade: never a measured failure.
      blocked[row["name"]] = str(row.get("reason") or spec.get("blocked_reason") or "not graded")
      continue
    require(
      row["name"] not in pending and row["verdict"] == "PASS",
      f"{target}/{row['name']}: native case graded {row['verdict']}",
    )
    refs = {
      k: resolve_ref(path.parent, v, within=path.parent / row["name"])
      for k, v in row["artifact_refs"].items()
    }
    capture, recorded = native_capture(refs["capture"])
    libraries.add(capture["library"]["sha256"])
    require(
      capture["config"]["target"] == target
      and capture["machine"]["context_count"] == contexts
      and capture["machine"]["backend"] == "rtl"
      and capture["machine"]["num_tiles"] == capture["machine"]["rtl_tile_mask"] == 1,
      "invalid oneTile capture",
    )
    require(
      capture["scenario"]["sha256"] == manifest["scenario_sha256"]
      and capture["scenario"]["case"] == row["name"],
      "cross-case capture substitution",
    )
    require(
      recorded["credit_ok"]
      and recorded["message_seq_complete"]
      and recorded["unclosed"] == []
      and recorded["bp_status"]["0"]["fatal_code"] == 0
      and recorded["golden"]["bytes_equal"],
      "closure/bytes",
    )
    require(recorded["retire_records"]["count"] > 0, "empty native retirement stream")
    if "T-09" in spec["witness"]["t_ids"]:
      witness, expected = head_witness(refs["capture"].parent, spec)
      require(
        witness == recorded.get("retire_head") and witness["peer_retire_count"] == expected > 0,
        "T09 requires actual peer retirements with the identical live ROB head",
      )
    if spec.get("inject", {}).get("store_completion_delay_cycles"):
      store_witness(refs["capture"].parent, recorded, spec)
    if spec.get("inject", {}).get("issue_ready_jitter_cycles"):
      partial_witness(refs["capture"].parent, recorded, spec)
    if spec.get("witness", {}).get("phenomena") == [BANKED_PHENOMENON]:
      banked_positive(refs["capture"].parent, recorded, doc, spec)
    if FLAGS_PHENOMENON in (spec.get("witness", {}).get("phenomena") or []):
      # The mixed plan's ADD7 release is not this case's release; reread the FLAGSCLR release
      # and require the positive witness even when another case leaves the plan BLOCKED.
      _flags_canonical_case(f"{target}/{row['name']}", capture, spec)
      positive = flags_witness(refs["capture"].parent, recorded, spec, target)
      require(
        positive["verdict"] == "GENUINE" and positive["violation_count"] == 0,
        f"{target}/{row['name']}: positive FLAGSCLR witness is not genuine",
      )
    if OLD_FETCH_PHENOMENON in (spec.get("witness", {}).get("phenomena") or []):
      _old_fetch_canonical_case(f"{target}/{row['name']}", capture, spec)
      positive_redirect = old_fetch_witness(refs["capture"].parent, recorded, spec, target)
      require(
        positive_redirect["verdict"] == "GENUINE" and positive_redirect["violation_count"] == 0,
        f"{target}/{row['name']}: positive REDIRECT witness is not genuine",
      )
    elif "release_scenario" in spec and "package_root" in spec:
      _flags_canonical_case(f"{target}/{row['name']}", capture, spec)
    oracle = read(refs["oracle"])
    require(
      oracle["schema"] == "cn_native_oracle_report/v1"
      and oracle["exit_code"] == 0
      and oracle["verdict"] == "PASS"
      and not oracle["blocked"]
      and not oracle["diffs"],
      "native oracle",
    )
    verify_oracle_links(refs["capture"].parent, refs["launch_spec"], oracle)
    # Replay C1/C2/C3 from the actual archived bytes, not from the producer's success flag.
    checks = check_archive(refs["capture"].parent / "trace")
    prior = read(refs["checker"])
    require(
      checks["g2_pass"]
      and checks["t_scope"] == "mandatory"
      and checks["t_verdict"] == prior["t_verdict"] == "PASS"
      and checks["archive"]["evidence_json_sha256"] == prior["archive"]["evidence_json_sha256"]
      and {c["name"]: c["status"] for c in checks["checker"]} == dict.fromkeys(("C1", "C2", "C3"), "PASS"),
      "independent C1-C3 recheck",
    )
    expected_owners = {o["ctx_slot"] for o in cases[row["name"]]["owners"]}
    require({o["ctx_slot"] for o in capture["owners"]} == expected_owners, "native capture owner set")
    variant = "PN" if recorded["max_simultaneous_accepted"] > 1 else "P1"
    require(
      variant == row["variant"] and (len(expected_owners) < 2 or variant == "PN"), "serialized native case"
    )
    variants.add(variant)
    graded[row["name"]] = "PASS"
  # Verified positives expose their library even when the plan stays blocked: mixed RTL is a defect.
  require(len(libraries) <= 1, f"{target}: P1 and PN must use the same RTL library")
  if blocked:
    raise BlockedPlan(target, blocked, graded, libraries)
  require(variants == ({"P1"} if contexts == 1 else {"P1", "PN"}), f"{target}: missing P1/PN case")
  return {
    "target": target,
    "cases": len(cases),
    "variants": sorted(variants),
    "manifest_sha256": digest(path),
  }


def _counterexample(name: str, case: dict, build: dict, patch: Path) -> None:
  """The row's patch is the phenomenon's committed, case-declared counterexample.

  A phenomenon with a native companion (``COMPANIONS``) is captured with that companion's patch
  while the case declares both it and the original, whose proof is the unit receipt.
  """
  native = COMPANIONS.get(name, PHENOMENA[name])
  declared = {Path(p).name for p in case["witness"].get("detects_mutants", [])}
  require(
    build["mutation"]["name"] == native
    and patch.name == native + ".patch"
    and digest(patch) == digest(H / "patches/w2/mutants" / patch.name)
    and declared >= {PHENOMENA[name] + ".patch", native + ".patch"},
    "mutation is not the case's declared counterexample",
  )


def mutations(path: Path, c2_manifest: Path) -> dict:
  from checkers.runner import MUTANTS, MUTATION_SCHEMA, check_archive

  proof = read(path)
  require(
    proof["schema"] == "cn_g2_mutation_proof/v1"
    and proof["baseline_manifest_sha256"] == digest(c2_manifest),
    "wrong mutation baseline",
  )
  receipt_path = resolve_ref(path.parent, proof["trace_receipt"])
  receipt = read(receipt_path)
  require(
    receipt["schema"] == MUTATION_SCHEMA and receipt["all_killed"] and receipt["source_unchanged"],
    "incomplete trace mutation receipt",
  )
  baselines = {}
  sources = set()
  for case in read(c2_manifest)["cases"]:
    if case["verdict"] != "PASS":
      continue
    seal = resolve_ref(
      c2_manifest.parent, case["artifact_refs"]["capture"], within=c2_manifest.parent / case["name"]
    )
    capture_manifest, recorded = native_capture(seal)
    # A mutant derived from an unrelated but independently valid archive is not evidence.
    sources.add(recorded["trace_evidence_sha256"])
    baselines[case["name"]] = (seal.parent, capture_manifest, recorded, case)
  specifications = {m.id: m for m in MUTANTS}
  checked = {}
  for mutant in receipt["mutants"]:
    name = mutant["id"]
    require(name in specifications and name not in checked, f"invalid trace mutation: {name}")
    spec = specifications[name]
    directory = receipt_path.parent / name
    require(digest(directory / "checker_report.json") == mutant["report_sha256"], "mutant report digest")
    provenance = read(directory / "evidence.json")["mutation"]
    require(
      provenance["defective_copy"] and provenance["derived_from_evidence_json_sha256"] in sources,
      "mutant is not derived from a captured C2 window",
    )
    replay = check_archive(directory)
    findings = {
      f["code"]
      for c in replay["checker"]
      if c["name"] == spec.checker
      for f in c["findings"]
      if f["severity"] == "fail"
    }
    require(
      replay["t_verdict"] == "FAIL"
      and not replay["archive_findings"]
      and mutant["killed"]
      and not findings.isdisjoint(spec.codes),
      f"{name}: missing behavioral failure",
    )
    checked[name] = "KILLED"
  plan = yaml.safe_load((W2 / "scenarios/nativescalar_c2.yaml").read_bytes())
  specs = {case["name"]: case for case in plan["cases"]}
  for row in proof["mutants"]:
    name, case_name = row["name"], row["case"]
    require(name not in checked, f"duplicate mutant {name}")
    if name in ("ordered_flags", "old_fetch") and case_name not in baselines:
      # A declared row whose positive directed case did not grade PASS is absent
      # instrumentation, never an oracle-FAIL substitute.
      checked[name] = "MISSING"
      continue
    require(case_name in baselines, "negative control has no graded positive case")
    green_dir, green_manifest, green, _ = baselines[case_name]
    require(name in PHENOMENA, f"unexpected RTL mutation {name}")
    build = read(resolve_ref(path.parent, row["build_meta"]))
    patch = resolve_ref(path.parent, row["patch"])
    _counterexample(name, specs[case_name], build, patch)
    require(build["mutation"]["sha256"] == digest(patch) and build["target"] == "cs1_c2", "not mutant RTL")
    require(build["library_sha256"] == digest(resolve_ref(path.parent, row["library"])), "mutant library")
    seal = resolve_ref(path.parent, row["run_end"])
    directory = seal.parent
    manifest, recorded = native_capture(seal, accepted=("FAIL", "PASS"))
    require(
      manifest["library"]["sha256"] == build["library_sha256"] != green_manifest["library"]["sha256"]
      and all(
        manifest[k] == green_manifest[k]
        for k in ("scenario", "config", "kernel_mlir", "machine", "packages", "seed")
      ),
      "native positive and negative runs are not matched",
    )
    if name == "independent_retire":
      if not isinstance(row.get("oracle"), dict) or not isinstance(row.get("launch_spec"), dict):
        raise Missing(
          f"{name}: an independent-retire negative needs its own oracle and launch_spec references"
        )
      oracle = read(resolve_ref(path.parent, row["oracle"]))
      spec_path = resolve_ref(path.parent, row["launch_spec"], within=directory)
      verify_oracle_links(directory, spec_path, oracle)
      expected_owners = {
        f"ctx{p['ctx_slot']}_gen{p['ctx_generation']}": "PASS"
        for p in specs[case_name].get("expect", {}).get("per_owner", [])
      }
      require(
        oracle["schema"] == "cn_native_oracle_report/v1"
        and oracle["verdict"] == "PASS"
        and oracle["exit_code"] == 0
        and not oracle["diffs"]
        and not oracle["blocked"]
        and (
          not expected_owners
          or {o["owner"]["owner"]: o["status"] for o in oracle.get("owners", [])} == expected_owners
        ),
        f"{name}: retirement coupling proof requires a passing negative Spike oracle",
      )
      _w7(directory)
      control, expected = head_witness(green_dir, specs[case_name])
      witness, _ = head_witness(directory, specs[case_name])
      require(
        control == green.get("retire_head")
        and witness == recorded.get("retire_head")
        and control["peer_retire_count"] == expected > 0
        and recorded["credit_ok"]
        and recorded["message_seq_complete"]
        and recorded["unclosed"] == []
        and recorded["bp_status"]["0"]["fatal_code"] == 0
        and recorded["golden"]["bytes_equal"]
        and recorded["retire_records"]["count"] == green["retire_records"]["count"]
        and all(
          witness[k] == control[k]
          for k in ("ctx_generation", "op_seq", "pc", "instruction", "data", "head_live_samples")
        ),
        "retirement coupling must isolate an intact, held load and preserve final execution",
      )
      checked[name] = (
        "KILLED" if witness["peer_retire_count"] == 0 and recorded["verdict"] == "FAIL" else "SURVIVED"
      )
    elif name == "same_pc_store" and specs[case_name].get("inject", {}).get(
      "store_completion_delay_cycles"
    ):
      checked[name] = store_timing(
        name,
        plan,
        specs[case_name],
        baselines[case_name],
        (directory, manifest, recorded),
        path,
        row,
        c2_manifest,
      )
    elif name == "partial_accept":
      checked[name] = partial_accept_kill(
        name,
        plan,
        specs[case_name],
        baselines[case_name],
        (directory, manifest, recorded),
        path,
        row,
        c2_manifest,
      )
    elif name == "banked_register":
      checked[name] = banked_register_kill(
        name,
        plan,
        specs[case_name],
        baselines[case_name],
        (directory, manifest, recorded),
        path,
        row,
        c2_manifest,
      )
    elif name == "ordered_flags":
      try:
        checked[name] = ordered_flags_kill(
          name,
          plan,
          specs[case_name],
          baselines[case_name],
          (directory, manifest, recorded),
          path,
          row,
          c2_manifest,
        )
      except Missing:
        # Absent capture instrumentation, an unlinked oracle, or unproven coverage is missing
        # evidence, never a kill and never the generic oracle-FAIL fallback.
        checked[name] = "MISSING"
    elif name == "old_fetch":
      try:
        checked[name] = old_fetch_kill(
          name,
          plan,
          specs[case_name],
          baselines[case_name],
          (directory, manifest, recorded),
          path,
          row,
          c2_manifest,
        )
      except Missing:
        checked[name] = "MISSING"
    elif recorded["verdict"] == "PASS" and (
      digest(directory / "retirements.jsonl") == digest(green_dir / "retirements.jsonl")
      and recorded["terminal_state_sha256"] == green["terminal_state_sha256"]
    ):
      checked[name] = "SURVIVED"
    else:
      # No credit for a different end time, an unsealed crash, or a self-reported verdict.
      oracle = read(resolve_ref(path.parent, row["oracle"]))
      spec_path = resolve_ref(path.parent, row["launch_spec"], within=directory)
      verify_oracle_links(directory, spec_path, oracle)
      require(
        oracle["schema"] == "cn_native_oracle_report/v1"
        and oracle["verdict"] == "FAIL"
        and oracle["exit_code"] == 1
        and oracle["diffs"]
        and not oracle["blocked"],
        f"{name}: no measured negative",
      )
      checked[name] = "KILLED"
  for name in (PHENOMENA.keys() | specifications.keys()) - checked.keys():
    checked[name] = "MISSING"
  return checked


def evaluate(index_path: Path) -> dict:
  checks: dict[str, Any] = {}
  blocked: list[str] = []
  errors: list[str] = []
  gate = {
    "schema": "cn_g2_gate/v1",
    "verdict": "BLOCKED",
    "checks": checks,
    "blocked": blocked,
    "errors": errors,
  }
  try:
    index = read(index_path)
    require(index["schema"] == "cn_g2_inputs/v1", "wrong G2 input schema")
    sources: dict[str, Path] = {}
    for row in index["inputs"]:
      kind = row["kind"]
      require(kind in INPUTS and kind not in sources, f"unknown or duplicate G2 input {kind}")
      sources[kind] = resolve_ref(index_path.parent, row)
    for kind in sorted(INPUTS - sources.keys()):
      blocked.append(f"missing input {kind}")
    release = None
    for kind in ("c038_release", "c040_smoke", "nativescalar_c1", "nativescalar_c2", "mutation_proof"):
      if kind not in sources:
        continue
      try:
        if kind == "c038_release":
          release = c038(sources[kind])
          checks[kind] = {"sha256": digest(sources[kind])}
        elif kind == "c040_smoke":
          if release is None:
            raise Missing("requires a verified c038_release")
          checks[kind] = c040(sources[kind], release)
        elif kind == "mutation_proof":
          if "nativescalar_c2" not in sources:
            raise Missing("requires the nativescalar_c2 manifest")
          checks[kind] = mutations(sources[kind], sources["nativescalar_c2"])
          for name, status in checks[kind].items():
            if status == "MISSING":
              blocked.append(f"missing directed negative proof: {name}")
            elif status != "KILLED":
              errors.append(f"required mutation {name}: {status}")
        else:
          checks[kind] = native(sources[kind], 1 if kind == "nativescalar_c1" else 2)
      except Missing as exc:
        blocked.append(f"{kind}: {exc}")
        if isinstance(exc, BlockedPlan):
          # The case-level verdicts of a blocked plan stay visible; the plan itself is not verified.
          checks[kind] = exc.result
      except (KeyError, TypeError, ValueError, OSError, PackageError) as exc:
        errors.append(f"{kind}: {exc}")
  except Missing as exc:
    blocked.append(str(exc))
  except (KeyError, TypeError, ValueError, OSError, PackageError) as exc:
    errors.append(str(exc))
  gate["verdict"] = "FAIL" if errors else "BLOCKED" if blocked or set(checks) != INPUTS else "PASS"
  return gate


def main() -> int:
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument("--out", required=True, type=Path)
  parser.add_argument("--evidence-index", type=Path)
  args = parser.parse_args()
  args.out.mkdir(parents=True, exist_ok=True)
  index = args.evidence_index or args.out / "inputs.json"
  if index.is_dir():
    index = index / "inputs.json"
  gate = evaluate(index)
  if not gate["errors"] and index.is_file() and index.resolve() != (args.out / "inputs.json").resolve():
    source = read(index)
    for item in source["inputs"]:
      item["path"] = os.path.relpath((index.parent / item["path"]).resolve(), args.out)
    (args.out / "inputs.json").write_text(json.dumps(source, indent=2, sort_keys=True) + "\n")
  (args.out / "cs1_g2.json").write_text(json.dumps(gate, indent=2, sort_keys=True) + "\n")
  print(json.dumps(gate, indent=2))
  return {"PASS": 0, "FAIL": 1, "BLOCKED": 2}[gate["verdict"]]


if __name__ == "__main__":
  sys.exit(main())
