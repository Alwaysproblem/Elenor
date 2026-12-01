"""Single-case negative capture/grade driver for C041 native RTL mutants.

``cn cosim`` refuses a mutation-bearing build on purpose; the negative control captures ONE
witness case whose declarative ``witness.detects_mutants`` names the mutant the presented
library was built with. The capture runs inside the locked builder, the grade on the host
with the independent Spike oracle. Both stages validate the ``cn_cosim_build/v1`` receipt
before touching any output: the mutation must be present, named by the case witness, hashed
to the exact committed patch bytes; target, context count and the constraints fingerprint
must be the canonical production C2 ones; and the library bytes must match the receipt — at
grade time additionally the sealed capture manifest's pin, so a substituted separately valid
same-mutant library is refused.

Exit codes: 0 PASS / 1 measured FAIL / 2 incomplete or blocked / 3 input refusal. Exit 1 is
measured evidence against the mutated RTL, not a kill claim by itself; a clean 0 grade means
the mutation survived detection. All grading artifacts are exclusive-create, and re-grading
is refused before any write, so existing sealed evidence is never modified.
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

from pipeline_validator.cosim.abi import CnAbiError  # noqa: E402
from pipeline_validator.cosim.native_scalar_plan import (  # noqa: E402
  NativeCase,
  NativePlan,
  parse_native_plan,
)
from pipeline_validator.cosim.run import MANIFEST_SCHEMA, RUN_END_SCHEMA, load_cs1_target  # noqa: E402
from pipeline_validator.package import PackageError  # noqa: E402

H = ROOT / "hardware" / "coral_nexus"
SCENARIO = H / "verification" / "unit" / "w2" / "scenarios" / "nativescalar_c2.yaml"
CONFIG = H / "configs" / "cs1_c2.yaml"

# Everything the host grade writes inside the case directory or next to it. A re-grade must
# be refused before ANY of these is touched: the grade output and the sealed capture layer
# are single-use evidence.
GRADE_OUTPUTS = (
  "graded-checker.json",
  "arch_dump.json",
  "capture-case.json",
  "oracle-launch.json",
  "oracle",
)


def sha256_file(path: Path) -> str:
  return hashlib.sha256(path.read_bytes()).hexdigest()


def read_json(path: Path) -> dict[str, Any]:
  value = json.loads(path.read_bytes())
  if not isinstance(value, dict):
    raise ValueError(f"{path}: not a JSON object")
  return value


def negative_build(case: NativeCase, target: dict[str, Any], library: Path) -> dict[str, Any]:
  """Validate the mutation-bearing build receipt against the case witness and the library bytes."""
  if not library.is_file():
    raise ValueError(f"missing native library: {library}")
  meta_path = library.with_name("build_meta.json")
  if not meta_path.is_file():
    raise ValueError(f"missing build receipt {meta_path} (build with cn build --verification-mutant)")
  meta = read_json(meta_path)
  if meta.get("schema") != "cn_cosim_build/v1":
    raise ValueError(f"{meta_path}: not a cn_cosim_build/v1 receipt")
  if meta.get("target") != target["name"]:
    raise ValueError(
      f"{meta_path}: target {meta.get('target')!r} is not the production C2 target {target['name']!r}"
    )
  if meta.get("context_count") != target["constraints"]["context_count"]:
    raise ValueError(f"{meta_path}: context count differs from the canonical C2 target")
  if meta.get("constraints_sha256") != target["fingerprints"]["constraints_sha256"]:
    raise ValueError(f"{meta_path}: constraints fingerprint differs from the canonical C2 target")
  if meta.get("library_sha256") != sha256_file(library):
    raise ValueError(f"{library}: bytes differ from the build receipt digest")
  mutation = meta.get("mutation")
  if not isinstance(mutation, dict) or sorted(mutation) != ["name", "sha256"]:
    raise ValueError(f"{meta_path}: not a mutant build (a positive library is not negative evidence)")
  if not all(isinstance(mutation[key], str) for key in ("name", "sha256")):
    raise ValueError(f"{meta_path}: ill-typed mutation name or digest")
  entries = case.witness.get("detects_mutants")
  if not isinstance(entries, list) or not all(isinstance(entry, str) for entry in entries):
    raise ValueError(f"{case.name}: the scenario declares no witness.detects_mutants for it")
  witnesses = {Path(entry).stem: entry for entry in entries}
  if len(witnesses) != len(entries):
    raise ValueError(f"{case.name}: duplicate mutant stem in witness.detects_mutants")
  name = mutation["name"]
  if name not in witnesses:
    raise ValueError(f"{case.name}: mutant {name!r} is not a witness.detects_mutants entry of this case")
  patch = ROOT / witnesses[name]
  if not patch.is_file() or not patch.resolve().is_relative_to(ROOT):
    raise ValueError(f"{case.name}: missing committed mutant patch {witnesses[name]}")
  if mutation["sha256"] != sha256_file(patch):
    raise ValueError(f"{meta_path}: mutation digest differs from the committed patch {patch.name}")
  return mutation


def parse_case(name: str) -> tuple[NativePlan, NativeCase, dict[str, Any]]:
  target = load_cs1_target(CONFIG)
  plan = parse_native_plan(yaml.safe_load(SCENARIO.read_bytes()), target)
  matches = [case for case in plan.cases if case.name == name]
  if len(matches) != 1:
    raise ValueError(f"{name}: not exactly one case of the canonical C2 native scenario")
  return plan, matches[0], target


def capture(args: argparse.Namespace) -> int:
  plan, case, target = parse_case(args.case)
  negative_build(case, target, args.library)
  directory = args.out / case.name
  if directory.exists():
    raise ValueError(f"{directory}: capture output exists; negative evidence is single-attempt")
  from pipeline_validator.cosim.native_scalar import capture_case

  return capture_case(plan, case, SCENARIO, CONFIG, args.library, directory)


def grade(args: argparse.Namespace) -> int:
  plan, case, target = parse_case(args.case)
  negative_build(case, target, args.library)
  directory = args.out / case.name
  # Refuse re-grading ahead of every other check, so a second grade can never modify or add
  # to sealed evidence.
  grade_row = args.out / f"{case.name}.grade.json"
  present = [name for name in GRADE_OUTPUTS if (directory / name).exists()]
  if grade_row.exists() or present:
    raise ValueError(
      f"{case.name}: grade output already exists ({present or [grade_row.name]}); re-grade refused"
    )
  from hardware.coral_nexus.verification.unit.w2.c041_grade import (
    NativeLoopError,
    grade_case,
    sealed,
    write_doc,
  )

  # Admission validates the exact seal before the first write: run_end must be the real
  # cn_cosim_run_end/v1 schema with controlled_completion strictly true (a truthy "false"
  # string is not completion), sealed() then pins the manifest/report digests and verdict,
  # and the report must be a finished native_execution_capture in PASS or FAIL.
  end = read_json(directory / "run_end.json")
  if end.get("schema") != RUN_END_SCHEMA or end.get("controlled_completion") is not True:
    raise ValueError(f"{case.name}: not a controlled native execution run end")
  manifest, report = sealed(directory)
  if report.get("scope") != "native_execution_capture" or report.get("verdict") not in ("PASS", "FAIL"):
    raise ValueError(f"{case.name}: not a completed native execution capture")
  if manifest.get("schema") != MANIFEST_SCHEMA:
    raise ValueError(f"{case.name}: capture manifest is not {MANIFEST_SCHEMA}")
  try:
    pins = {
      "library": manifest["library"]["sha256"],
      "scenario": manifest["scenario"]["sha256"],
      "config": manifest["config"]["sha256"],
    }
    pinned_case = manifest["scenario"]["case"]
    pinned_target = manifest["config"]["target"]
  except (KeyError, TypeError) as exc:
    raise ValueError(f"{case.name}: capture manifest lacks the required pins: {exc}") from exc
  if pinned_case != case.name or pinned_target != target["name"]:
    raise ValueError(f"{case.name}: capture manifest pins a different case or target")
  if pins["scenario"] != sha256_file(SCENARIO) or pins["config"] != sha256_file(CONFIG):
    raise ValueError(f"{case.name}: capture was produced from a different scenario or config")
  if pins["library"] != sha256_file(args.library):
    raise ValueError(f"{case.name}: the presented library differs from the captured library pin")
  try:
    row = grade_case(args.out, case, plan, CONFIG)
  except (OSError, KeyError, TypeError, ValueError, NativeLoopError) as exc:
    # Same contract as the plan grader: a capture that cannot be measured is BLOCKED evidence,
    # never a retry — the exclusive-create row ends this attempt either way.
    row = {"name": case.name, "verdict": "BLOCKED", "reason": f"{type(exc).__name__}: {exc}"}
  write_doc(grade_row, row)
  print(json.dumps(row, indent=2, sort_keys=True, allow_nan=False))
  return {"PASS": 0, "FAIL": 1, "BLOCKED": 2}[row["verdict"]]


def main(argv: list[str] | None = None) -> int:
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument("stage", choices=["capture", "grade"])
  parser.add_argument("--case", required=True, help="witness case of the canonical C2 native scenario")
  parser.add_argument(
    "--library", type=Path, required=True, help="mutant libcn_cosim.so with its build_meta.json"
  )
  parser.add_argument(
    "--out", type=Path, required=True, help="evidence root; the case capture lives at <out>/<case>"
  )
  args = parser.parse_args(argv)
  args.out = args.out.resolve()
  args.library = args.library.resolve()
  try:
    if args.stage == "capture":
      return capture(args)
    return grade(args)
  except (ValueError, OSError, KeyError, PackageError, CnAbiError) as exc:
    print(f"c041-negative: {exc}", file=sys.stderr)
    return 3


if __name__ == "__main__":
  sys.exit(main())
