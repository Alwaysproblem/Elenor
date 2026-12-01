"""C041 old_fetch focused unit: ORIGINAL 0303 RED vs clean GREEN on PerCtxFetchMux.

ONE source-controlled ScalaTest filter, executed twice against one fresh materialization of
the locked ``coralnpu`` source inside the locked builder image (``--network=none``, offline
Bazel W2 caches):

  green  — the unmodified ``PerCtxFetchMux.scala``;
  red    — the ORIGINAL ``patches/w2/mutants/0303-pc-only-fetch.patch`` (never edited,
           never regenerated), applied with ``git apply`` and reversed afterwards.

Both stages execute the identical Bazel test command on
``//hdl/chisel/src/coralnpu:w2_03_fetch_epoch_spec`` with ``--nocache_test_results`` and
``--flaky_test_attempts=1``, testing ONLY ``same PC identity is not accepted across
redirects``. After two redirects away from and back to ``0x100``, the old-epoch response
for ``0x100`` arrives at the ledger head and the spec emits ONE versioned observation
(``OLD_FETCH_UNIT_OBS {...}``, ``old_fetch_unit_obs/v1``) before the typed
``OLD_FETCH_STALE_SAME_PC_ACCEPTED`` assertion.

Runner    ``python old_fetch_unit.py --out DIR`` -> ``DIR/receipt.json`` (DIR must not
          exist). Exit 0 = verified pair, 2 = receipt written but unverified, 1 = refusal.
Verifier  ``python old_fetch_unit.py --verify DIR/receipt.json`` or
          ``verify_old_fetch_unit(Path("DIR/receipt.json")) -> dict``; never runs Bazel.
          Re-hashes every pinned file, re-hashes the committed spec / patch / lock inputs,
          re-applies the committed patch bytes to the recorded pristine ``PerCtxFetchMux.scala``
          with ``git apply``, recomputes the materialized tree digest and checks the
          focused observation and JUnit/log evidence of both stages.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Never

sys.path.insert(0, str(Path(__file__).resolve().parent))

import t11_prefix_unit as t11

REPO = t11.REPO
H = t11.H
RUNNER_REL = "hardware/coral_nexus/verification/unit/w2/old_fetch_unit.py"
SPEC_REL = "hardware/coral_nexus/verification/unit/w2/W2_03_fetch_epoch_spec.scala"
OVERLAY_SOURCE_REL = "hardware/coral_nexus/rtl/scalar/PerCtxFetchMux.scala"
LOCK_REL = t11.LOCK_REL
OVERLAY_REL = t11.OVERLAY_REL
IMAGE_LOCK_REL = t11.IMAGE_LOCK_REL
MUTANT_NAME = "0303-pc-only-fetch"
PATCH_REL = "hardware/coral_nexus/patches/w2/mutants/0303-pc-only-fetch.patch"
MUTANT_SHA256 = "adc14a4e95dc82aa5bf6bedd7fcc46fa5ad862489e40a924c8dd5bcda0d602a1"
CACHE_REL = t11.CACHE_REL
CACHE_ENTRIES = t11.CACHE_ENTRIES

CASE_ID = "old_fetch"
TARGET = "//hdl/chisel/src/coralnpu:w2_03_fetch_epoch_spec"
SPEC_CLASS = "coralnpu.W2_03_FetchEpochSpec"
TEST_FILTER = "same PC identity is not accepted across redirects"
FOCUSED_ASSERTION = "OLD_FETCH_STALE_SAME_PC_ACCEPTED"
OBS_PREFIX = "OLD_FETCH_UNIT_OBS"
OBS_SCHEMA = "old_fetch_unit_obs/v1"
RECEIPT_SCHEMA = "old_fetch_unit_receipt/v1"
VERIFY_SCHEMA = "old_fetch_unit_verify/v1"

WORK_SOURCE = "coralnpu"
MUTATED_WORK_PATH = "hdl/chisel/src/coralnpu/scalar/PerCtxFetchMux.scala"
SPEC_WORK_PATH = "hdl/chisel/src/coralnpu/verification/w2/W2_03_fetch_epoch_spec.scala"
TREE_ROOT = t11.TREE_ROOT
MANIFEST_REL = t11.MANIFEST_REL
TREE_SKIP = t11.TREE_SKIP
BAZEL_OUTPUT_USER_ROOT = t11.BAZEL_OUTPUT_USER_ROOT

BAZEL_COMMON_ARGS = (
  "-c",
  "opt",
  "--disk_cache=/bcache/disk",
  "--repository_cache=/bcache/repo",
  "--vendor_dir=/bcache/vendor",
  "--symlink_prefix=/tmp/bazel-",
  "--test_output=all",
  "--nocache_test_results",
  "--flaky_test_attempts=1",
  "--test_arg=-z",
  f"--test_arg={TEST_FILTER}",
)
TEST_COMMAND = (
  "bazel",
  f"--output_user_root={BAZEL_OUTPUT_USER_ROOT}",
  "test",
  *BAZEL_COMMON_ARGS,
  TARGET,
)
STAGES = ("green", "red")
EXPECTED_RC = {"green": 0, "red": 3}


def _line_word0(base: int) -> int:
  """Independent copy of W2_03_FetchEpochSpec.lineWords(base)(0): NOP + (base >> 2) * 0x100."""
  return 0x13 + (base >> 2) * 0x100


# The focused case's source-controlled inputs (independent copies of the spec constants).
PC_SAME = 0x100
OLD_LINE_BASE = 0xA00
OLD_WORD0 = _line_word0(OLD_LINE_BASE)  # 0x00028013 (163859)

#: Source-controlled identity of the focused case; checked on the spec by the runner and
#: on the pinned spec copy by the verifier.
SPEC_MARKERS = (
  rf'"{re.escape(TEST_FILTER)}"\s+in\s+\{{',
  r"class\s+W2_03_FetchEpochSpec\s+extends\s+AnyFreeSpec",
  rf'private\s+val\s+OldFetchObsPrefix\s*=\s*"{re.escape(OBS_PREFIX)}"',
  rf'private\s+val\s+OldFetchObsSchema\s*=\s*"{re.escape(OBS_SCHEMA)}"',
  rf'private\s+val\s+OldFetchFailureId\s*=\s*"{re.escape(FOCUSED_ASSERTION)}"',
  r"ep\.pulseStart\(0,\s*0x100\)",
  r"ep\.pulseRedirect\(0,\s*0x300\)",
  r"ep\.pulseRedirect\(0,\s*0x100\)",
  r"val\s+oldWords\s*=\s*lineWords\(0xA00\)",
  r"ep\.respond\(kOld,\s*lineData\(p,\s*oldWords\)\)",
)

RECEIPT_KEYS = frozenset(
  {
    "schema",
    "case_id",
    "target",
    "spec_class",
    "test_filter",
    "focused_assertion",
    "observation_schema",
    "runner",
    "inputs",
    "caches",
    "test_command",
    "docker_command",
    "docker_rc",
    "work",
    "files",
    "stages",
    "started_utc",
    "finished_utc",
  }
)
INPUT_KEYS = frozenset(
  {"spec", "sources_lock", "overlay", "image_lock", "patch", "mutated_source"}
)
WORK_KEYS = frozenset(
  {"root", "manifest", "work_tree_digest_before", "work_tree_digest_after", "work_tree_changed"}
)
INPUT_EXTRA_KEYS = {"image_lock": frozenset({"tag"}), "patch": frozenset({"name"})}
OBS_KEYS = frozenset(
  {
    "schema",
    "spec",
    "pc",
    "old_word0",
    "lane0_valid",
    "lane0_addr",
    "lane0_inst",
    "stale_rejected",
  }
)
SHARED_FILES = (
  "inside.sh",
  "materialize.log",
  "runner.log",
  "sources/patch.sha256",
  "sources/PerCtxFetchMux.before.scala",
  "sources/PerCtxFetchMux.after.scala",
  "sources/PerCtxFetchMux.restored.scala",
  MANIFEST_REL,
)


def _fail(message: str) -> Never:
  raise ValueError(f"old_fetch_unit: {message}")


def _spec_markers_present(text: str) -> bool:
  return all(re.search(marker, text) for marker in SPEC_MARKERS)


def _stage_files(stage: str) -> dict[str, str]:
  files = {
    "console_log": f"{stage}/bazel.log",
    "rc_file": f"{stage}/bazel.rc",
    "started_utc": f"{stage}/started.utc",
    "finished_utc": f"{stage}/finished.utc",
    "sources_sha256": f"{stage}/sources.sha256",
    "test_log": f"{stage}/testlogs/test.log",
    "junit": f"{stage}/testlogs/test.xml",
    "observation": f"{stage}/observation.json",
  }
  if stage == "red":
    files.update(
      {
        "apply_check_rc_file": "red/apply-check.rc",
        "apply_rc_file": "red/apply.rc",
        "apply_log": "red/apply.log",
        "applied_diff": "red/applied.patch",
        "applied_diff_rc_file": "red/applied-diff.rc",
        "unapply_check_rc_file": "red/unapply-check.rc",
        "unapply_rc_file": "red/unapply.rc",
        "unapply_log": "red/unapply.log",
        "restored_sha256": "red/restored.sha256",
      }
    )
  return files


# --------------------------------------------------------------------------------------
# Runner
# --------------------------------------------------------------------------------------


def _fence_inputs() -> dict[str, Any]:
  paths = {
    "spec": SPEC_REL,
    "sources_lock": LOCK_REL,
    "overlay": OVERLAY_REL,
    "patch": PATCH_REL,
  }
  fence: dict[str, Any] = {}
  for key, rel in paths.items():
    fence[key] = {"path": rel, "sha256": t11._sha256_file(REPO / rel)}
  if fence["patch"]["sha256"] != MUTANT_SHA256:
    raise SystemExit(
      f"error: {PATCH_REL} is not the original {MUTANT_NAME} patch "
      f"({fence['patch']['sha256']} != {MUTANT_SHA256})"
    )
  fence["patch"]["name"] = MUTANT_NAME
  image_lock = json.loads((REPO / IMAGE_LOCK_REL).read_text(encoding="utf-8"))
  fence["image_lock"] = {
    "path": IMAGE_LOCK_REL,
    "sha256": t11._sha256_file(REPO / IMAGE_LOCK_REL),
    "tag": image_lock["tag"],
  }
  if not _spec_markers_present((REPO / SPEC_REL).read_text(encoding="utf-8")):
    raise SystemExit(f"error: {SPEC_REL} does not carry the focused old-fetch case")
  return fence


def _inside_script() -> str:
  common = " ".join(shlex.quote(arg) for arg in BAZEL_COMMON_ARGS)
  return f"""#!/usr/bin/env bash
# C041 old_fetch focused unit pair. Runs INSIDE the locked builder image with
# --network=none against one fresh materialization. The green and red stages execute the
# IDENTICAL Bazel test command and differ only in the original {MUTANT_NAME} patch state
# of {MUTATED_WORK_PATH}: applied with git apply after the green run, reversed after the
# red run. Nothing is retried and no test result is taken from the cache.
set -uo pipefail
export GIT_CEILING_DIRECTORIES=/work
export HOME=/tmp
cd /work/{WORK_SOURCE}
SRC={MUTATED_WORK_PATH}
SPEC={SPEC_WORK_PATH}
PATCH=/mutants/{MUTANT_NAME}.patch
TARGET={TARGET}
TESTLOGS=/tmp/bazel-testlogs/hdl/chisel/src/coralnpu/w2_03_fetch_epoch_spec
BZL=(bazel --output_user_root={BAZEL_OUTPUT_USER_ROOT})
COMMON=({common})
mkdir /out/sources /out/green /out/red
sha256sum "$PATCH" > /out/sources/patch.sha256
cp "$SRC" /out/sources/PerCtxFetchMux.before.scala
stage() {{
  local s=$1
  sha256sum "$SRC" "$SPEC" > "/out/$s/sources.sha256"
  date -u +%Y-%m-%dT%H:%M:%SZ > "/out/$s/started.utc"
  local rc=0
  "${{BZL[@]}}" test "${{COMMON[@]}}" "$TARGET" > "/out/$s/bazel.log" 2>&1 || rc=$?
  printf '%s\\n' "$rc" > "/out/$s/bazel.rc"
  date -u +%Y-%m-%dT%H:%M:%SZ > "/out/$s/finished.utc"
  if [ -d "$TESTLOGS" ]; then
    mkdir "/out/$s/testlogs"
    cp -a "$TESTLOGS"/. "/out/$s/testlogs/"
  else
    printf 'missing %s\\n' "$TESTLOGS" > "/out/$s/testlogs.missing"
  fi
}}
stage green
git apply --check --verbose "$PATCH" > /out/red/apply.log 2>&1
rc=$?
printf '%s\\n' "$rc" > /out/red/apply-check.rc
[ "$rc" = 0 ] || exit 91
git apply --verbose --whitespace=nowarn "$PATCH" >> /out/red/apply.log 2>&1
rc=$?
printf '%s\\n' "$rc" > /out/red/apply.rc
[ "$rc" = 0 ] || exit 92
cp "$SRC" /out/sources/PerCtxFetchMux.after.scala
diff -u /out/sources/PerCtxFetchMux.before.scala "$SRC" > /out/applied.tmp
printf '%s\\n' "$?" > /out/red/applied-diff.rc
mv /out/applied.tmp /out/red/applied.patch
stage red
git apply -R --check --verbose "$PATCH" > /out/red/unapply.log 2>&1
rc=$?
printf '%s\\n' "$rc" > /out/red/unapply-check.rc
[ "$rc" = 0 ] || exit 93
git apply -R --verbose --whitespace=nowarn "$PATCH" >> /out/red/unapply.log 2>&1
rc=$?
printf '%s\\n' "$rc" > /out/red/unapply.rc
[ "$rc" = 0 ] || exit 94
cp "$SRC" /out/sources/PerCtxFetchMux.restored.scala
sha256sum "$SRC" "$SPEC" > /out/red/restored.sha256
exit 0
"""


def _docker_command(out: Path, work: Path, cache: Path, mutants: Path, image: str) -> list[str]:
  return [
    "docker",
    "run",
    "--rm",
    "--network=none",
    "--user",
    f"{os.getuid()}:{os.getgid()}",
    "-e",
    "HOME=/tmp",
    "-v",
    f"{cache}:/bcache",
    "-v",
    f"{work}:/work",
    "-v",
    f"{out}:/out",
    "-v",
    f"{mutants}:/mutants:ro",
    image,
    "bash",
    "-l",
    "/out/inside.sh",
  ]


def _observation_lines(text: str) -> list[str]:
  return [
    t11._ANSI_SGR.sub("", line)[len(OBS_PREFIX) + 1 :]
    for line in text.split("\n")
    if t11._ANSI_SGR.sub("", line).startswith(OBS_PREFIX + " ")
  ]


def run(out: Path) -> dict[str, Any]:
  """Materialize, run the green and red stages in the locked image, write the receipt."""
  if Path(__file__).resolve() != REPO / RUNNER_REL:
    raise SystemExit(f"error: run {RUNNER_REL} from the repository checkout")
  if not t11.shutil.which("docker"):
    raise SystemExit("error: the locked Docker builder is required")
  cache = REPO / CACHE_REL
  for entry in CACHE_ENTRIES:
    if not (cache / entry).is_dir():
      raise SystemExit(f"error: missing offline Bazel cache directory {cache / entry}")
  out = Path(out).resolve()
  out.mkdir(parents=True, exist_ok=False)
  started = t11._now_utc()
  fence = _fence_inputs()
  work = out / TREE_ROOT
  materialize = subprocess.run(
    [
      sys.executable,
      str(H / "scripts/lib/sources_tool.py"),
      "materialize",
      "--lock",
      str(REPO / LOCK_REL),
      "--sources",
      WORK_SOURCE,
      "--out",
      str(work),
    ],
    capture_output=True,
    text=True,
    check=False,
  )
  (out / "materialize.log").write_text(materialize.stdout + materialize.stderr, encoding="utf-8")
  if materialize.returncode != 0:
    raise SystemExit(f"error: materialize failed, see {out / 'materialize.log'}")
  manifest = json.loads((work / "materialize_manifest.json").read_text(encoding="utf-8"))
  entries_before = t11._tree_entries(work, TREE_SKIP)
  tree_before = t11._tree_digest(entries_before)
  if tree_before != manifest["work_tree_digest"]:
    raise SystemExit("error: tree digest algorithm drifted from sources_tool.tree_digest")
  if entries_before.get(f"{WORK_SOURCE}/{MUTATED_WORK_PATH}") != t11._sha256_file(
    REPO / OVERLAY_SOURCE_REL
  ):
    raise SystemExit(
      f"error: materialized {MUTATED_WORK_PATH} does not match {OVERLAY_SOURCE_REL}"
    )
  (out / "inside.sh").write_text(_inside_script(), encoding="utf-8")
  command = _docker_command(
    out, work, cache, REPO / Path(PATCH_REL).parent, fence["image_lock"]["tag"]
  )
  proc = subprocess.run(command, capture_output=True, text=True, check=False)
  (out / "runner.log").write_text(proc.stdout + proc.stderr, encoding="utf-8")
  after = _fence_inputs()
  entries_after = t11._tree_entries(work, TREE_SKIP)
  tree_after = t11._tree_digest(entries_after)
  changed = sorted(
    rel
    for rel in set(entries_before) | set(entries_after)
    if entries_before.get(rel) != entries_after.get(rel)
  )
  stage_records: dict[str, Any] = {}
  for stage in STAGES:
    files = _stage_files(stage)
    test_log = out / files["test_log"]
    if test_log.is_file():
      lines = _observation_lines(test_log.read_text(encoding="utf-8"))
      if len(lines) == 1:
        (out / files["observation"]).write_text(lines[0] + "\n", encoding="utf-8")
    rc_file = out / files["rc_file"]
    rc = int(rc_file.read_text(encoding="utf-8").strip()) if rc_file.is_file() else None
    stage_records[stage] = {"patched": stage == "red", "bazel_rc": rc, **files}
  mutated = {
    "work_path": MUTATED_WORK_PATH,
    "before_sha256": entries_before[f"{WORK_SOURCE}/{MUTATED_WORK_PATH}"],
    "after_sha256": (
      t11._sha256_file(out / "sources/PerCtxFetchMux.after.scala")
      if (out / "sources/PerCtxFetchMux.after.scala").is_file()
      else None
    ),
  }
  receipt = {
    "schema": RECEIPT_SCHEMA,
    "case_id": CASE_ID,
    "target": TARGET,
    "spec_class": SPEC_CLASS,
    "test_filter": TEST_FILTER,
    "focused_assertion": FOCUSED_ASSERTION,
    "observation_schema": OBS_SCHEMA,
    "runner": {"path": RUNNER_REL, "sha256": t11._sha256_file(Path(__file__).resolve())},
    "inputs": {**after, "mutated_source": mutated},
    "caches": {"root": CACHE_REL, "entries": list(CACHE_ENTRIES)},
    "test_command": list(TEST_COMMAND),
    "docker_command": command,
    "docker_rc": proc.returncode,
    "work": {
      "root": TREE_ROOT,
      "manifest": MANIFEST_REL,
      "work_tree_digest_before": tree_before,
      "work_tree_digest_after": tree_after,
      "work_tree_changed": changed,
    },
    "files": t11._pinned_files(out),
    "stages": stage_records,
    "started_utc": started,
    "finished_utc": t11._now_utc(),
  }
  (out / "receipt.json").write_text(
    json.dumps(receipt, indent=2, sort_keys=True) + "\n", encoding="utf-8"
  )
  return receipt


# --------------------------------------------------------------------------------------
# Verifier (never runs Bazel; independent of the runner's bookkeeping)
# --------------------------------------------------------------------------------------


def _check_junit(data: bytes, stage: str) -> str:
  """The ONE focused testcase of the spec; returns the red ScalaTest assertion message."""
  what = f"{stage} JUnit"
  try:
    root = ET.fromstring(data)
  except ET.ParseError as exc:
    _fail(f"{what} does not parse: {exc}")
  if root.tag != "testsuites":
    _fail(f"{what} root is <{root.tag}>, expected <testsuites>")
  suites = [suite for suite in root.iter("testsuite") if suite.get("name") == SPEC_CLASS]
  if len(suites) != 1:
    _fail(f"{what} does not carry exactly one {SPEC_CLASS} suite")
  for other in root.iter("testsuite"):
    if other is not suites[0] and (
      other.get("tests") != "0" or next(other.iter("testcase"), None) is not None
    ):
      _fail(f"{what} executed another suite {other.get('name')!r} (ambiguous test filter)")
  suite = suites[0]
  failures = "1" if stage == "red" else "0"
  if (suite.get("tests"), suite.get("failures"), suite.get("errors")) != ("1", failures, "0"):
    _fail(f"{what} counts tests/failures/errors are not 1/{failures}/0")
  props = {prop.get("name"): prop.get("value") or "" for prop in suite.iter("property")}
  if not props.get("RULES_SCALA_ARGS_FILE", "").endswith(
    "hdl/chisel/src/coralnpu/w2_03_fetch_epoch_spec_scalatest.args"
  ):
    _fail(f"{what} was not produced by {TARGET}")
  cases = list(suite.iter("testcase"))
  if len(cases) != 1 or cases[0].get("name") != TEST_FILTER or cases[0].get("classname") != SPEC_CLASS:
    _fail(f"{what} does not carry exactly the focused testcase")
  if next(suite.iter("skipped"), None) is not None or next(suite.iter("error"), None) is not None:
    _fail(f"{what} records a skipped test or an error (not a behavioral assertion)")
  failed = list(cases[0].iter("failure"))
  if stage == "green":
    if failed:
      _fail(f"{what} records a failure on the clean source")
    return ""
  if len(failed) != 1 or failed[0].get("type") != "class org.scalatest.exceptions.TestFailedException":
    _fail(f"{what} is not exactly one ScalaTest assertion failure")
  message = t11._ANSI_SGR.sub("", failed[0].get("message") or "")
  if not message:
    _fail(f"{what} failure message is empty")
  return message


def _check_console_log(text: str, stage: str) -> None:
  what = f"{stage} console log"
  if re.search(rf"^Analyzing: target {re.escape(TARGET)} ", text, re.M) is None:
    _fail(f"{what} did not analyze {TARGET}")
  if "INFO: Found 1 test target..." not in text:
    _fail(f"{what} does not report exactly one test target")
  if "(cached)" in text:
    _fail(f"{what} took a test result from the cache")
  statuses = re.findall(rf"^{re.escape(TARGET)}\s+(\S+)(?: in [^\n]*)?$", text, re.M)
  if statuses != ["FAILED" if stage == "red" else "PASSED"]:
    _fail(f"{what} test status {statuses!r} is not a single {'FAILED' if stage == 'red' else 'PASSED'}")
  executed = re.findall(r"^Executed 1 out of 1 test: (.*)$", text, re.M)
  if executed != ["1 fails locally." if stage == "red" else "1 test passes."]:
    _fail(f"{what} execution summary {executed!r}")
  if stage == "red":
    if re.search(r"^INFO: Build completed, 1 test FAILED, \d+ total actions$", text, re.M) is None:
      _fail(f"{what} lacks the Bazel '1 test FAILED' completion line")
  elif re.search(r"^INFO: Build completed successfully, \d+ total actions$", text, re.M) is None:
    _fail(f"{what} lacks the Bazel success completion line")


def _check_test_log(text: str, stage: str, message: str) -> str:
  what = f"{stage} test log"
  lines = text.split("\n")
  if f"Executing tests from {TARGET}" not in lines:
    _fail(f"{what} was not written by the {TARGET} Bazel test wrapper")
  if "Run starting. Expected test count is: 1" not in lines:
    _fail(f"{what} did not run exactly one test")
  if "Total number of tests run: 1" not in lines:
    _fail(f"{what} did not complete exactly one test")
  test_lines = [line for line in lines if line.startswith("- ")]
  if len(test_lines) != 1:
    _fail(f"{what} lists {len(test_lines)} test lines, expected exactly the focused one")
  if stage == "red":
    if not any(line.startswith(f"- {TEST_FILTER} *** FAILED *** (") for line in test_lines):
      _fail(f"{what} lacks the '*** FAILED ***' line of the focused test: {test_lines!r}")
    if "All tests passed." in lines:
      _fail(f"{what} claims 'All tests passed.' for the red stage")
    if "Tests: succeeded 0, failed 1, canceled 0, ignored 0, pending 0" not in lines:
      _fail(f"{what} does not total exactly one failed test")
    if not any(line.strip().startswith(message) for line in lines):
      _fail(f"{what} does not carry the JUnit failure message as its own line")
    if not any(
      re.fullmatch(r"\s*org\.scalatest\.exceptions\.TestFailedException(?::.*)?", line)
      for line in lines
    ):
      _fail(f"{what} lacks the TestFailedException line of the focused failure")
  else:
    if not any(
      line.startswith(f"- {TEST_FILTER} (") and "*** FAILED ***" not in line for line in test_lines
    ):
      _fail(f"{what} lacks the passing line of the focused test: {test_lines!r}")
    if "All tests passed." not in lines:
      _fail(f"{what} lacks 'All tests passed.'")
    if "Tests: succeeded 1, failed 0, canceled 0, ignored 0, pending 0" not in lines:
      _fail(f"{what} does not total exactly one passed test")
  observations = [line[len(OBS_PREFIX) + 1 :] for line in lines if line.startswith(OBS_PREFIX + " ")]
  if len(observations) != 1:
    _fail(f"{what} carries {len(observations)} {OBS_PREFIX} observations, expected exactly one")
  return observations[0]


def _check_observation(obs: Any, stage: str) -> None:
  what = f"{stage} observation"
  t11._require_keys(obs, OBS_KEYS, what)
  t11._require_str(obs, "schema", OBS_SCHEMA, what)
  t11._require_str(obs, "spec", "W2_03_FetchEpochSpec", what)
  t11._require_int(obs, "pc", PC_SAME, what)
  t11._require_int(obs, "old_word0", OLD_WORD0, what)
  for key in ("lane0_addr", "lane0_inst"):
    if not t11._is_int(obs[key]) or obs[key] < 0:
      _fail(f"{what}.{key} {obs[key]!r} must be a non-negative int")
  if stage == "green":
    t11._require_bool(obs, "lane0_valid", False, what)
    t11._require_int(obs, "stale_rejected", 1, what)
  else:
    t11._require_bool(obs, "lane0_valid", True, what)
    t11._require_int(obs, "lane0_addr", PC_SAME, what)
    t11._require_int(obs, "lane0_inst", OLD_WORD0, what)
    t11._require_int(obs, "stale_rejected", 0, what)


# ScalaTest `assert(cond, clue)` prepends its macro boolean explanation before `clue`.
_RED_MESSAGE = re.compile(
  r"(?:[^\n]+\s+)?"
  rf"{re.escape(FOCUSED_ASSERTION)}: stale same-PC response at pc=0x100 was accepted "
  r"\(lane0_valid=(?P<lane0_valid>true|false) "
  r"lane0_addr=0x(?P<lane0_addr>[0-9a-f]+) "
  r"lane0_inst=0x(?P<lane0_inst>[0-9a-f]+) "
  r"stale_rejected=(?P<stale_rejected>\d+)\)"
  r"(?: \(W2_03_fetch_epoch_spec\.scala:\d+\))?"
)


def _apply_patch(before: bytes, patch: bytes) -> bytes:
  """Committed patch applied with git apply to the recorded before copy (private tree)."""
  with tempfile.TemporaryDirectory(prefix="old_fetch_unit-") as tmp:
    root = Path(tmp)
    (root / MUTATED_WORK_PATH).parent.mkdir(parents=True)
    (root / MUTATED_WORK_PATH).write_bytes(before)
    (root / "mutant.patch").write_bytes(patch)
    for args in (["init", "-q"], ["apply", "--whitespace=nowarn", "mutant.patch"]):
      proc = subprocess.run(
        ["git", *args],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
        env={**os.environ, "GIT_CEILING_DIRECTORIES": tmp},
      )
      if proc.returncode != 0:
        _fail(f"git {args[0]} of the committed patch on the before copy failed: {proc.stderr.strip()}")
    return (root / MUTATED_WORK_PATH).read_bytes()


def verify_old_fetch_unit(receipt_path: Path) -> dict[str, Any]:
  """Independently revalidate the ORIGINAL 0303 focused RED vs clean GREEN unit pair."""
  receipt_path = Path(receipt_path)
  raw = receipt_path.read_bytes()
  root = receipt_path.resolve().parent
  receipt = t11._load_json_strict(raw, "receipt")
  t11._require_keys(receipt, RECEIPT_KEYS, "receipt")
  for key, value in (
    ("schema", RECEIPT_SCHEMA),
    ("case_id", CASE_ID),
    ("target", TARGET),
    ("spec_class", SPEC_CLASS),
    ("test_filter", TEST_FILTER),
    ("focused_assertion", FOCUSED_ASSERTION),
    ("observation_schema", OBS_SCHEMA),
  ):
    t11._require_str(receipt, key, value, "receipt")
  if receipt["test_command"] != list(TEST_COMMAND):
    _fail("test_command is not the single source-controlled filter command")
  runner = t11._require_keys(receipt["runner"], frozenset({"path", "sha256"}), "runner")
  t11._require_str(runner, "path", RUNNER_REL, "runner")
  t11._require_hex(runner["sha256"], "runner.sha256")
  if runner["sha256"] != t11._sha256_file(Path(__file__).resolve()):
    _fail("runner.sha256 does not match the committed old_fetch_unit.py")
  docker = receipt["docker_command"]
  if type(docker) is not list or not all(type(item) is str for item in docker):
    _fail("docker_command must be a list of strings")
  t11._check_docker_command(docker)
  t11._require_int(receipt, "docker_rc", 0, "receipt")
  caches = t11._require_keys(receipt["caches"], frozenset({"root", "entries"}), "caches")
  t11._require_str(caches, "root", CACHE_REL, "caches")
  if caches["entries"] != list(CACHE_ENTRIES):
    _fail(f"caches.entries {caches['entries']!r} != {list(CACHE_ENTRIES)!r}")
  work = t11._require_keys(receipt["work"], WORK_KEYS, "work")
  t11._require_str(work, "root", TREE_ROOT, "work")
  t11._require_str(work, "manifest", MANIFEST_REL, "work")
  t11._require_hex(work["work_tree_digest_before"], "work.work_tree_digest_before")
  t11._require_hex(work["work_tree_digest_after"], "work.work_tree_digest_after")
  if work["work_tree_digest_before"] != work["work_tree_digest_after"] or work["work_tree_changed"] != []:
    _fail(f"materialized tree changed during the run: {work['work_tree_changed']!r}")
  inputs = t11._require_keys(receipt["inputs"], INPUT_KEYS, "inputs")
  for key, rel in (
    ("spec", SPEC_REL),
    ("sources_lock", LOCK_REL),
    ("overlay", OVERLAY_REL),
    ("image_lock", IMAGE_LOCK_REL),
    ("patch", PATCH_REL),
  ):
    entry = t11._require_keys(
      inputs[key], frozenset({"path", "sha256"} | INPUT_EXTRA_KEYS.get(key, frozenset())), f"inputs.{key}"
    )
    t11._require_str(entry, "path", rel, f"inputs.{key}")
    t11._require_hex(entry["sha256"], f"inputs.{key}.sha256")
    committed = REPO / rel
    if not committed.is_file():
      raise OSError(f"old_fetch_unit: committed input missing: {committed}")
    if entry["sha256"] != t11._sha256_file(committed):
      _fail(f"inputs.{key} {rel} changed since the pair was produced")
  if not _spec_markers_present((REPO / SPEC_REL).read_text(encoding="utf-8")):
    _fail(f"committed {SPEC_REL} does not carry the focused old-fetch markers")
  if inputs["patch"]["sha256"] != MUTANT_SHA256 or inputs["patch"]["name"] != MUTANT_NAME:
    _fail(f"inputs.patch is not the original {MUTANT_NAME} patch {MUTANT_SHA256}")
  if inputs["image_lock"]["tag"] != json.loads((REPO / IMAGE_LOCK_REL).read_text(encoding="utf-8"))["tag"]:
    _fail("inputs.image_lock.tag is not the committed builder image")
  mutated = t11._require_keys(
    inputs["mutated_source"],
    frozenset({"work_path", "before_sha256", "after_sha256"}),
    "inputs.mutated_source",
  )
  t11._require_str(mutated, "work_path", MUTATED_WORK_PATH, "inputs.mutated_source")
  t11._require_hex(mutated["before_sha256"], "inputs.mutated_source.before_sha256")
  t11._require_hex(mutated["after_sha256"], "inputs.mutated_source.after_sha256")
  if mutated["before_sha256"] == mutated["after_sha256"]:
    _fail("the red stage did not change the mutated source")
  files = receipt["files"]
  if type(files) is not dict:
    _fail("files must be an object")
  for rel in files:
    t11._check_rel(rel)
    if rel == "receipt.json" or rel.startswith(f"{TREE_ROOT}/{WORK_SOURCE}/"):
      _fail(f"{rel!r} must not be pinned in files")
  pinned = t11._Pinned(root, files)
  pinned.check_all()
  for rel in SHARED_FILES:
    pinned.read(rel)
  if pinned.read("inside.sh") != _inside_script().encode("utf-8"):
    _fail("inside.sh is not the canonical two-stage script")
  if pinned.read("materialize.log") == b"":
    _fail("materialize.log is empty")
  manifest = t11._load_json_strict(pinned.read(MANIFEST_REL), MANIFEST_REL)
  if (
    type(manifest) is not dict
    or manifest.get("schema") != t11.MANIFEST_SCHEMA
    or manifest.get("lock") != LOCK_REL
  ):
    _fail("materialize manifest is not the committed lock's cn_materialize_manifest/v1 record")
  for overlay_entry in (f"{WORK_SOURCE}:{MUTATED_WORK_PATH}", f"{WORK_SOURCE}:{SPEC_WORK_PATH}"):
    if overlay_entry not in manifest.get("overlay_applied", []):
      _fail(f"materialize manifest does not overlay {overlay_entry}")
  tree = t11._tree_entries(root / TREE_ROOT, TREE_SKIP)
  digest = t11._tree_digest(tree)
  if digest != manifest.get("work_tree_digest") or digest != work["work_tree_digest_after"]:
    _fail("materialized tree digest no longer matches the manifest (tree altered after the run)")
  if tree.get(f"{WORK_SOURCE}/{MUTATED_WORK_PATH}") != mutated["before_sha256"]:
    _fail("materialized PerCtxFetchMux.scala is not the recorded pristine source")
  if tree.get(f"{WORK_SOURCE}/{SPEC_WORK_PATH}") != inputs["spec"]["sha256"]:
    _fail("materialized spec is not the committed spec")
  # Patch binding: the mutated source must be exactly pristine + the ORIGINAL patch bytes.
  sums = t11._parse_sha256sum(
    pinned.text("sources/patch.sha256"), "sources/patch.sha256"
  )
  if list(sums.values()) != [MUTANT_SHA256]:
    _fail(
      f"the patched PerCtxFetchMux.scala was produced with {list(sums.values())!r}, "
      "not the original patch"
    )
  before = pinned.read("sources/PerCtxFetchMux.before.scala")
  after = pinned.read("sources/PerCtxFetchMux.after.scala")
  restored = pinned.read("sources/PerCtxFetchMux.restored.scala")
  committed_overlay_source = REPO / OVERLAY_SOURCE_REL
  if not committed_overlay_source.is_file():
    raise OSError(f"old_fetch_unit: committed overlay source missing: {committed_overlay_source}")
  committed_before = committed_overlay_source.read_bytes()
  if before != committed_before or mutated["before_sha256"] != t11._sha256(committed_before):
    _fail(f"PerCtxFetchMux.scala before copy is not the committed {OVERLAY_SOURCE_REL}")
  if t11._sha256(before) != mutated["before_sha256"] or t11._sha256(after) != mutated["after_sha256"]:
    _fail("PerCtxFetchMux.scala before/after copies do not match the recorded digests")
  if restored != before:
    _fail("PerCtxFetchMux.scala was not restored to the pristine source after the red stage")
  if _apply_patch(before, (REPO / PATCH_REL).read_bytes()) != after:
    _fail("PerCtxFetchMux.scala after is not the pristine source plus the committed 0303 patch")
  stages = receipt["stages"]
  if type(stages) is not dict or set(stages) != set(STAGES):
    _fail(f"stages must be exactly {list(STAGES)!r}")
  observations: dict[str, Any] = {}
  for stage in STAGES:
    record = t11._require_keys(
      stages[stage], frozenset({"patched", "bazel_rc"}) | set(_stage_files(stage)), f"stages.{stage}"
    )
    t11._require_bool(record, "patched", stage == "red", f"stages.{stage}")
    t11._require_int(record, "bazel_rc", EXPECTED_RC[stage], f"stages.{stage}")
    for key, rel in _stage_files(stage).items():
      t11._require_str(record, key, rel, f"stages.{stage}")
      pinned.read(rel)
    t11._check_rc_file(pinned, record["rc_file"], record["bazel_rc"], f"{stage} bazel return code")
    _check_console_log(pinned.plain(record["console_log"]), stage)
    started = pinned.text(record["started_utc"])
    finished = pinned.text(record["finished_utc"])
    if (
      re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z\n", started) is None
      or re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z\n", finished) is None
    ):
      _fail(f"{stage} timestamps are not UTC seconds")
    sources = t11._parse_sha256sum(pinned.text(record["sources_sha256"]), f"{stage} sources.sha256")
    expected_sources = {
      MUTATED_WORK_PATH: mutated["after_sha256"] if stage == "red" else mutated["before_sha256"],
      SPEC_WORK_PATH: inputs["spec"]["sha256"],
    }
    if sources != expected_sources:
      _fail(f"{stage} sources.sha256 {sources!r} does not pin the {stage} sources {expected_sources!r}")
    junit_message = _check_junit(pinned.read(record["junit"]), stage)
    observation = _check_test_log(pinned.plain(record["test_log"]), stage, junit_message)
    if pinned.read(record["observation"]) != (observation + "\n").encode("utf-8"):
      _fail(f"{stage} observation.json is not the single observation of its test log")
    console_observations = _observation_lines(pinned.plain(record["console_log"]))
    if not console_observations or set(console_observations) != {observation}:
      _fail(f"{stage} console log does not carry the same single observation")
    obs = t11._load_json_strict(pinned.read(record["observation"]), f"{stage} observation")
    _check_observation(obs, stage)
    observations[stage] = obs
    if stage == "red":
      match = _RED_MESSAGE.fullmatch(junit_message)
      if match is None:
        _fail(f"red JUnit failure is not the named {FOCUSED_ASSERTION} failure: {junit_message!r}")
      expectations = {
        "lane0_valid": "true" if obs["lane0_valid"] else "false",
        "lane0_addr": f"{obs['lane0_addr']:x}",
        "lane0_inst": f"{obs['lane0_inst']:x}",
        "stale_rejected": str(obs["stale_rejected"]),
      }
      for key, value in expectations.items():
        if match.group(key) != value:
          _fail(f"red failure message {key}={match.group(key)!r} contradicts the observation {value!r}")
      for key, expected in (
        ("apply_check_rc_file", 0),
        ("apply_rc_file", 0),
        ("applied_diff_rc_file", 1),
        ("unapply_check_rc_file", 0),
        ("unapply_rc_file", 0),
      ):
        t11._check_rc_file(pinned, record[key], expected, f"red {key}")
      applied = pinned.text(record["applied_diff"])
      if (
        "--- /out/sources/PerCtxFetchMux.before.scala" not in applied
        or f"+++ {MUTATED_WORK_PATH}" not in applied
      ):
        _fail("red applied.patch is not the before/after diff of the mutated source")
      restored_sums = t11._parse_sha256sum(
        pinned.text(record["restored_sha256"]), "red restored.sha256"
      )
      if restored_sums != {
        MUTATED_WORK_PATH: mutated["before_sha256"],
        SPEC_WORK_PATH: inputs["spec"]["sha256"],
      }:
        _fail("red restored.sha256 does not pin the pristine sources")
  for key in ("pc", "old_word0"):
    if observations["green"][key] != observations["red"][key]:
      _fail(f"green and red did not observe the same {key} identity")
  if pinned.text(stages["green"]["finished_utc"]) > pinned.text(stages["red"]["started_utc"]):
    _fail("red stage did not run after the green stage (swapped stages)")
  return {
    "schema": VERIFY_SCHEMA,
    "complete": True,
    "target": TARGET,
    "test_filter": TEST_FILTER,
    "test_command": list(TEST_COMMAND),
    "spec": {"path": SPEC_REL, "sha256": inputs["spec"]["sha256"]},
    "spec_class": SPEC_CLASS,
    "case_id": CASE_ID,
    "focused_assertion": FOCUSED_ASSERTION,
    "mutant": {"name": MUTANT_NAME, "path": PATCH_REL, "sha256": inputs["patch"]["sha256"]},
    "stages": {
      "green": {
        "patched": False,
        "bazel_rc": EXPECTED_RC["green"],
        "verdict": "GREEN",
        "observation": observations["green"],
        "failure": None,
      },
      "red": {
        "patched": True,
        "bazel_rc": EXPECTED_RC["red"],
        "verdict": "RED",
        "observation": observations["red"],
        "failure": FOCUSED_ASSERTION,
      },
    },
    "verdict": "RED_GREEN_PAIR",
    "receipt": {"path": str(receipt_path), "sha256": t11._sha256(raw)},
  }


def main(argv: list[str] | None = None) -> int:
  parser = argparse.ArgumentParser(
    description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
  )
  group = parser.add_mutually_exclusive_group(required=True)
  group.add_argument("--out", type=Path, help="fresh receipt directory (must not exist)")
  group.add_argument("--verify", type=Path, metavar="RECEIPT", help="existing receipt.json to verify")
  args = parser.parse_args(argv)
  if args.verify is not None:
    try:
      result = verify_old_fetch_unit(args.verify)
    except (OSError, ValueError) as exc:
      print(f"UNVERIFIED {args.verify}: {exc}", file=sys.stderr)
      return 2
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0
  try:
    run(args.out)
  except SystemExit as exc:
    print(exc, file=sys.stderr)
    return 1
  except (OSError, KeyError, ValueError) as exc:
    print(f"error: {exc}", file=sys.stderr)
    return 1
  try:
    result = verify_old_fetch_unit(args.out / "receipt.json")
  except (OSError, ValueError) as exc:
    print(f"UNVERIFIED {args.out / 'receipt.json'}: {exc}", file=sys.stderr)
    return 2
  print(json.dumps(result, indent=2, sort_keys=True))
  return 0


if __name__ == "__main__":
  raise SystemExit(main())
