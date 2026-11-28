"""C041 evidence join: the two target-specific native loops, real C040 smoke, C038 release and mutants.

The index is an explicit list of typed SHA-256 references; a sibling PASS file is never
implicitly discovered and trusted. All case report and capture seals are traversed.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from pathlib import Path
from typing import Any

import yaml

HERE = Path(__file__).resolve().parent
H = HERE.parent
ROOT = H.parents[1]
W2 = HERE / "unit/w2"
sys.path.insert(0, str(ROOT))

from hardware.coral_nexus.verification.capture_links import (  # noqa: E402
  terminal_state_pins,
  verify_oracle_links,
  verify_trace_link,
)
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


class Rejected(ValueError):
  pass


class Missing(ValueError):
  pass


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


def sealed(manifest_path: Path, *, accepted: tuple[str, ...] = ("PASS",)) -> tuple[dict, dict]:
  directory = manifest_path.parent
  require(manifest_path.name == "manifest.json", "reference must point to manifest.json")
  require(not (directory / "incomplete.json").exists(), f"{directory}: mixed or incomplete attempt")
  seal = read(directory / "run_end.json")
  require(digest(manifest_path) == seal["manifest_sha256"], f"{directory}: manifest seal")
  require(digest(directory / "report.json") == seal["report_sha256"], f"{directory}: report seal")
  report = read(directory / "report.json")
  require(report["verdict"] == seal["verdict"], f"{directory}: conflicting verdicts")
  if seal["schema"] == "cn_cosim_run_end/v1":
    require(seal.get("controlled_completion") is True, f"{directory}: uncontrolled completion")
  else:
    require(seal["schema"] == "cn_native_run_end/v1", f"{directory}: unknown completion seal")
  if report["verdict"] == "BLOCKED":
    raise Missing(f"{directory}: {report.get('blocked')}")
  require(report["verdict"] in accepted, f"{directory}: run verdict {report['verdict']}")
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
  manifest, report = sealed(seal.with_name("manifest.json"), accepted=accepted)
  require(report.get("scope") == "native_execution_capture", "not a native execution capture")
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


def native(path: Path, contexts: int) -> dict:
  from checkers.runner import check_archive

  target = f"cs1_c{contexts}"
  scenario = W2 / "scenarios" / f"nativescalar_c{contexts}.yaml"
  doc = yaml.safe_load(scenario.read_bytes())
  manifest, report = sealed(path)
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
  require(report["blocked"] == [] and report["failed"] == [], f"{target}: incomplete result set")
  cases = {c["name"]: c for c in doc["cases"]}
  rows = manifest["cases"]
  require(
    len(rows) == len(cases) > 0 and {r["name"] for r in rows} == set(cases) and rows == report["cases"],
    "native case set differs from the committed plan",
  )
  variants = set()
  libraries = set()
  for row in rows:
    if cases[row["name"]].get("status", "ready") == "blocked":
      raise Missing(f"{target}/{row['name']}: {cases[row['name']]['blocked_reason']}")
    require(row["verdict"] == "PASS", "native case did not pass")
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
    spec = cases[row["name"]]
    if "T-09" in spec["witness"]["t_ids"]:
      witness, expected = head_witness(refs["capture"].parent, spec)
      require(
        witness == recorded.get("retire_head") and witness["peer_retire_count"] == expected > 0,
        "T09 requires actual peer retirements with the identical live ROB head",
      )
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
  require(len(libraries) == 1, f"{target}: P1 and PN must use the same RTL library")
  require(variants == ({"P1"} if contexts == 1 else {"P1", "PN"}), f"{target}: missing P1/PN case")
  return {
    "target": target,
    "cases": len(cases),
    "variants": sorted(variants),
    "manifest_sha256": digest(path),
  }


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
    baselines[case["name"]] = (seal.parent, capture_manifest, recorded)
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
  specs = {
    case["name"]: case
    for case in yaml.safe_load((W2 / "scenarios/nativescalar_c2.yaml").read_bytes())["cases"]
  }
  for row in proof["mutants"]:
    name, case_name = row["name"], row["case"]
    require(name not in checked, f"duplicate mutant {name}")
    require(case_name in baselines, "negative control has no graded positive case")
    green_dir, green_manifest, green = baselines[case_name]
    require(name in PHENOMENA, f"unexpected RTL mutation {name}")
    build = read(resolve_ref(path.parent, row["build_meta"]))
    patch = resolve_ref(path.parent, row["patch"])
    require(
      build["mutation"]["name"] == PHENOMENA[name]
      and patch.name == PHENOMENA[name] + ".patch"
      and digest(patch) == digest(H / "patches/w2/mutants" / patch.name)
      and any(Path(p).name == patch.name for p in specs[case_name]["witness"].get("detects_mutants", [])),
      "mutation is not the case's declared counterexample",
    )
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
      control, expected = head_witness(green_dir, specs[case_name])
      witness, _ = head_witness(directory, specs[case_name])
      require(
        control == green.get("retire_head")
        and witness == recorded.get("retire_head")
        and control["peer_retire_count"] == expected > 0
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
