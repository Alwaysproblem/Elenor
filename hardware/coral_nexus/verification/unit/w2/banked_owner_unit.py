"""C041 banked_register owner unit: ORIGINAL 0203 RED vs clean GREEN on the real Mlu writeback.

ONE source-controlled ScalaTest filter of ``W2_02_rf_bank_spec.scala`` runs twice against one
fresh materialization of the locked ``coralnpu`` source inside the locked builder image
(``--network=none``, offline W2 Bazel caches, ``--nocache_test_results``):

  green  the unmodified production ``Mlu.scala`` / ``SCore.scala``;
  red    the ORIGINAL ``patches/w2/mutants/0203-tie-owner-const.patch`` (both declared
         files), applied with ``git apply`` and reversed afterwards.

The test drives the REAL ``Mlu`` with two accepted same-x5 MUL requests: a matched ctx0
control (zero tag) and a Context 1 owner with a nonzero tag, and prints one versioned
observation (``BANKED_OWNER_UNIT_OBS {...}``, ``banked_owner_unit_obs/v1``) of the accepted
request owner and the pre-edge writeback sample (rd.valid, rd, data, full OwnerTag) before
it asserts. Only the owner comparison is ``BANKED_WRITEBACK_OWNER_MISMATCH``.

Runner    ``python banked_owner_unit.py --out DIR`` -> ``DIR/receipt.json`` (DIR must not
          exist). Exit 0 verified pair, 2 receipt written but unverified, 1 infrastructure.
Verifier  ``verify_owner_unit(Path("DIR/receipt.json")) -> dict``: OSError when a pinned or
          committed file is missing, ValueError on any contradiction; never runs Bazel.
          It re-hashes every pinned file and committed input, checks the materialized tree
          against its manifest, re-applies the committed patch with ``git apply`` in a private
          temporary tree to the recorded before copies and compares both after copies.
Comparator ``classify_owner_observation(obs) -> dict``: pure check of one observation.

Generic plumbing (pinned-file view, strict JSON, tree digest, docker-command check) is
imported from ``t11_prefix_unit`` unchanged.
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
RUNNER_REL = "hardware/coral_nexus/verification/unit/w2/banked_owner_unit.py"
SPEC_REL = "hardware/coral_nexus/verification/unit/w2/W2_02_rf_bank_spec.scala"
LOCK_REL = t11.LOCK_REL
OVERLAY_REL = t11.OVERLAY_REL
IMAGE_LOCK_REL = t11.IMAGE_LOCK_REL
MUTANT_NAME = "0203-tie-owner-const"
PATCH_REL = f"hardware/coral_nexus/patches/w2/mutants/{MUTANT_NAME}.patch"
MUTANT_SHA256 = "a99eba7718be32a65981ac04e63755aa1e096ab176a6301df0610fc448ff7e1b"
CACHE_REL = t11.CACHE_REL
CACHE_ENTRIES = t11.CACHE_ENTRIES

CASE_ID = "banked_register"
TARGET = "//hdl/chisel/src/coralnpu:w2_02_rf_bank_spec"
SPEC_CLASS = "coralnpu.W2_02_RfBankSpec"
TEST_FILTER = (
  "Real Mlu returns each accepted same-x5 MUL request OwnerTag at writeback (banked_register owner unit)"
)
FOCUSED_ASSERTION = "BANKED_WRITEBACK_OWNER_MISMATCH"
OBS_PREFIX = "BANKED_OWNER_UNIT_OBS"
OBS_SCHEMA = "banked_owner_unit_obs/v1"
RECEIPT_SCHEMA = "banked_owner_unit_receipt/v1"
VERIFY_SCHEMA = "banked_owner_unit_verify/v1"

WORK_SOURCE = "coralnpu"
SPEC_WORK_PATH = "hdl/chisel/src/coralnpu/verification/w2/W2_02_rf_bank_spec.scala"
MUTATED = {
  "Mlu": "hdl/chisel/src/coralnpu/scalar/Mlu.scala",
  "SCore": "hdl/chisel/src/coralnpu/scalar/SCore.scala",
}
TREE_ROOT = t11.TREE_ROOT
MANIFEST_REL = t11.MANIFEST_REL
TREE_SKIP = t11.TREE_SKIP
TESTLOGS = "/tmp/bazel-testlogs/hdl/chisel/src/coralnpu/w2_02_rf_bank_spec"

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
  f"--output_user_root={t11.BAZEL_OUTPUT_USER_ROOT}",
  "test",
  *BAZEL_COMMON_ARGS,
  TARGET,
)
STAGES = ("green", "red")
EXPECTED_RC = {"green": 0, "red": 3}
EXPECTED_VERDICT = {"green": "MATCH", "red": "STUCK_ZERO"}

# The two accepted requests the spec drives (independent Python copy of its constants).
OWNER_KEYS = ("ctx_slot", "ctx_generation", "owner_op_seq", "subop_id")
ZERO_OWNER = dict.fromkeys(OWNER_KEYS, 0)
CASES: tuple[dict[str, Any], ...] = (
  {"label": "ctx0_control", "lane": 0, "rd": 5, "rs1": 6, "rs2": 7, "owner": dict(ZERO_OWNER)},
  {
    "label": "ctx1_owner",
    "lane": 1,
    "rd": 5,
    "rs1": 0x1234,
    "rs2": 0x5678,
    "owner": {"ctx_slot": 1, "ctx_generation": 0x2A5, "owner_op_seq": 0x1F3, "subop_id": 2},
  },
)
MLU_LATENCY = 2  # accept edge -> stage2 queue -> stage3 queue -> rd.valid
OP_KEYS = frozenset(
  {
    "label",
    "lane",
    "op",
    "rd",
    "rs1",
    "rs2",
    "expected_data",
    "request_owner",
    "accepted_beat",
    "accepted_owner",
    "wb_beat",
    "wb_rd",
    "wb_data",
    "wb_owner",
    "extra_writebacks",
  }
)
OBS_KEYS = frozenset({"schema", "spec", "ops"})
SPEC_MARKERS = (
  rf'"{re.escape(TEST_FILTER)}"\s+in\s+\{{',
  r"class\s+W2_02_RfBankSpec\s+extends\s+AnyFreeSpec",
  r"simulate\(new\s+Mlu\(makeParams\(2\)\)\)",
  rf'private\s+val\s+OwnerObsPrefix\s*=\s*"{OBS_PREFIX}"',
  rf'private\s+val\s+OwnerObsSchema\s*=\s*"{re.escape(OBS_SCHEMA)}"',
  rf'private\s+val\s+OwnerMismatchId\s*=\s*"{FOCUSED_ASSERTION}"',
  r'MluOwnerCase\("ctx0_control",\s*0,\s*5,\s*BigInt\(6\),\s*BigInt\(7\),\s*OwnerVal\(0,\s*0,\s*0,\s*0\)\)',
  r'MluOwnerCase\("ctx1_owner",\s*1,\s*5,\s*BigInt\(0x1234\),\s*BigInt\(0x5678\),\s*'
  r"OwnerVal\(1,\s*0x2a5,\s*0x1f3,\s*2\)\)",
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
INPUT_PATHS = {
  "spec": SPEC_REL,
  "sources_lock": LOCK_REL,
  "overlay": OVERLAY_REL,
  "image_lock": IMAGE_LOCK_REL,
  "patch": PATCH_REL,
}
WORK_KEYS = frozenset(
  {"root", "manifest", "work_tree_digest_before", "work_tree_digest_after", "work_tree_changed"}
)


def _src_copy(key: str, state: str) -> str:
  return f"sources/{key}.{state}.scala"


SHARED_FILES = (
  "inside.sh",
  "materialize.log",
  "runner.log",
  "sources/patch.sha256",
  MANIFEST_REL,
  *(_src_copy(key, state) for key in MUTATED for state in ("before", "after", "restored")),
)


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
        "unapply_check_rc_file": "red/unapply-check.rc",
        "unapply_rc_file": "red/unapply.rc",
        "unapply_log": "red/unapply.log",
        "restored_sha256": "red/restored.sha256",
      }
    )
  return files


def _fail(message: str) -> Never:
  raise ValueError(f"banked_owner_unit: {message}")


# --------------------------------------------------------------------------------------
# Observation comparator
# --------------------------------------------------------------------------------------


def _owner(value: Any, what: str) -> dict[str, int]:
  if type(value) is not dict or set(value) != set(OWNER_KEYS):
    _fail(f"{what} {value!r} is not a full OwnerTag {list(OWNER_KEYS)}")
  for key in OWNER_KEYS:
    if type(value[key]) is not int or value[key] < 0:
      _fail(f"{what}.{key} {value[key]!r} must be a non-negative int")
  return value


def _int(op: dict[str, Any], key: str, what: str) -> int:
  if type(op[key]) is not int or op[key] < 0:
    _fail(f"{what}.{key} {op[key]!r} must be a non-negative int (sample missing?)")
  return op[key]


def classify_owner_observation(obs: Any) -> dict[str, Any]:
  """Classify one BANKED_OWNER_UNIT_OBS payload.

  Returns {"verdict": "MATCH"} when both writebacks return their accepted owner, or
  {"verdict": "STUCK_ZERO", "mismatch": {...}} when the ctx0 control matches and the
  Context 1 writeback returns the all-zero owner with correct opcode, rd and data. Any
  other shape (missing sample, wrong data/rd, wrong accepted owner, latency, extra
  writebacks, control mismatch, partial or wrong nonzero owner) raises ValueError.
  """
  t11._require_keys(obs, OBS_KEYS, "observation")
  t11._require_str(obs, "schema", OBS_SCHEMA, "observation")
  t11._require_str(obs, "spec", "W2_02_RfBankSpec", "observation")
  ops = obs["ops"]
  if type(ops) is not list or len(ops) != len(CASES):
    _fail(f"observation.ops must list exactly {len(CASES)} operations")
  previous_wb = -1
  mismatch = None
  for case, op in zip(CASES, ops, strict=True):
    what = f"observation op {case['label']}"
    t11._require_keys(op, OP_KEYS, what)
    t11._require_str(op, "label", case["label"], what)
    t11._require_str(op, "op", "MUL", what)
    for key in ("lane", "rd", "rs1", "rs2"):
      t11._require_int(op, key, case[key], what)
    expected_data = (case["rs1"] * case["rs2"]) & 0xFFFFFFFF
    t11._require_int(op, "expected_data", expected_data, what)
    if _owner(op["request_owner"], f"{what}.request_owner") != case["owner"]:
      _fail(f"{what}.request_owner {op['request_owner']!r} is not the driven {case['owner']!r}")
    if _owner(op["accepted_owner"], f"{what}.accepted_owner") != case["owner"]:
      _fail(f"{what}.accepted_owner {op['accepted_owner']!r} is not the request owner")
    accepted = _int(op, "accepted_beat", what)
    wb_beat = _int(op, "wb_beat", what)
    if accepted <= previous_wb:
      _fail(f"{what} accepted at beat {accepted}, before the previous writeback (samples out of order)")
    if wb_beat - accepted != MLU_LATENCY:
      _fail(f"{what} writeback beat {wb_beat} is not accept beat {accepted} + {MLU_LATENCY}")
    previous_wb = wb_beat
    t11._require_int(op, "extra_writebacks", 0, what)
    if _int(op, "wb_rd", what) != case["rd"] or _int(op, "wb_data", what) != expected_data:
      _fail(
        f"{what} writeback rd={op['wb_rd']!r} data={op['wb_data']!r} "
        f"!= rd={case['rd']} data={expected_data}"
      )
    observed = _owner(op["wb_owner"], f"{what}.wb_owner")
    if observed == case["owner"]:
      continue
    if case["owner"] == ZERO_OWNER or observed != ZERO_OWNER:
      _fail(
        f"{what} writeback owner {observed!r} is neither the accepted {case['owner']!r} nor stuck-at-zero"
      )
    mismatch = {
      "label": case["label"],
      "op": "MUL",
      "rd": case["rd"],
      "data": expected_data,
      "expected_owner": dict(case["owner"]),
      "observed_owner": dict(observed),
    }
  if mismatch is None:
    return {"verdict": "MATCH"}
  return {"verdict": "STUCK_ZERO", "mismatch": mismatch}


def _owner_text(owner: dict[str, int]) -> str:
  return "slot{ctx_slot}/gen{ctx_generation}/seq{owner_op_seq}/sub{subop_id}".format(**owner)


# --------------------------------------------------------------------------------------
# Runner
# --------------------------------------------------------------------------------------


def _fence_inputs() -> dict[str, Any]:
  fence = {key: {"path": rel, "sha256": t11._sha256_file(REPO / rel)} for key, rel in INPUT_PATHS.items()}
  if fence["patch"]["sha256"] != MUTANT_SHA256:
    raise SystemExit(f"error: {PATCH_REL} is not the original {MUTANT_NAME} patch")
  fence["patch"]["name"] = MUTANT_NAME
  fence["image_lock"]["tag"] = json.loads((REPO / IMAGE_LOCK_REL).read_text())["tag"]
  spec = (REPO / SPEC_REL).read_text()
  if not all(re.search(marker, spec) for marker in SPEC_MARKERS):
    raise SystemExit(f"error: {SPEC_REL} does not carry the focused banked_register owner case")
  return fence


def _inside_script() -> str:
  common = " ".join(shlex.quote(arg) for arg in BAZEL_COMMON_ARGS)
  srcs = " ".join(f'"{path}"' for path in MUTATED.values())
  copy = "\n".join(f'  cp "{path}" "/out/sources/{key}.$1.scala"' for key, path in MUTATED.items())
  return f"""#!/usr/bin/env bash
# C041 banked_register owner unit pair inside the locked image (--network=none). Green and
# red run the IDENTICAL Bazel command; red differs only by the original {MUTANT_NAME} patch.
set -uo pipefail
export GIT_CEILING_DIRECTORIES=/work
export HOME=/tmp
cd /work/{WORK_SOURCE}
SPEC={SPEC_WORK_PATH}
PATCH=/mutants/{MUTANT_NAME}.patch
BZL=(bazel --output_user_root={t11.BAZEL_OUTPUT_USER_ROOT})
COMMON=({common})
mkdir /out/sources /out/green /out/red
sha256sum "$PATCH" > /out/sources/patch.sha256
snap() {{
{copy}
}}
snap before
stage() {{
  local s=$1
  sha256sum {srcs} "$SPEC" > "/out/$s/sources.sha256"
  date -u +%Y-%m-%dT%H:%M:%SZ > "/out/$s/started.utc"
  local rc=0
  "${{BZL[@]}}" test "${{COMMON[@]}}" {TARGET} > "/out/$s/bazel.log" 2>&1 || rc=$?
  printf '%s\\n' "$rc" > "/out/$s/bazel.rc"
  date -u +%Y-%m-%dT%H:%M:%SZ > "/out/$s/finished.utc"
  if [ -d {TESTLOGS} ]; then
    mkdir "/out/$s/testlogs"
    cp -a {TESTLOGS}/. "/out/$s/testlogs/"
  fi
}}
stage green
git apply --check --verbose "$PATCH" > /out/red/apply.log 2>&1
rc=$?; printf '%s\\n' "$rc" > /out/red/apply-check.rc; [ "$rc" = 0 ] || exit 91
git apply --verbose --whitespace=nowarn "$PATCH" >> /out/red/apply.log 2>&1
rc=$?; printf '%s\\n' "$rc" > /out/red/apply.rc; [ "$rc" = 0 ] || exit 92
snap after
stage red
git apply -R --check --verbose "$PATCH" > /out/red/unapply.log 2>&1
rc=$?; printf '%s\\n' "$rc" > /out/red/unapply-check.rc; [ "$rc" = 0 ] || exit 93
git apply -R --verbose --whitespace=nowarn "$PATCH" >> /out/red/unapply.log 2>&1
rc=$?; printf '%s\\n' "$rc" > /out/red/unapply.rc; [ "$rc" = 0 ] || exit 94
snap restored
sha256sum {srcs} "$SPEC" > /out/red/restored.sha256
exit 0
"""


def _observation_lines(text: str) -> list[str]:
  return [
    line[len(OBS_PREFIX) + 1 :]
    for line in (t11._ANSI_SGR.sub("", raw) for raw in text.split("\n"))
    if line.startswith(OBS_PREFIX + " ")
  ]


def run(out: Path) -> dict[str, Any]:
  if Path(__file__).resolve() != REPO / RUNNER_REL:
    raise SystemExit(f"error: run {RUNNER_REL} from the repository checkout")
  cache = REPO / CACHE_REL
  for entry in CACHE_ENTRIES:
    if not (cache / entry).is_dir():
      raise SystemExit(f"error: missing offline Bazel cache directory {cache / entry}")
  out = Path(out).resolve()
  out.mkdir(parents=True, exist_ok=False)  # one attempt per directory, never a retry
  started = t11._now_utc()
  _fence_inputs()
  work = out / TREE_ROOT
  mat = subprocess.run(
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
  (out / "materialize.log").write_text(mat.stdout + mat.stderr, encoding="utf-8")
  if mat.returncode != 0:
    raise SystemExit(f"error: materialize failed, see {out / 'materialize.log'}")
  manifest = json.loads((work / "materialize_manifest.json").read_text(encoding="utf-8"))
  entries_before = t11._tree_entries(work, TREE_SKIP)
  tree_before = t11._tree_digest(entries_before)
  if tree_before != manifest["work_tree_digest"]:
    raise SystemExit("error: tree digest algorithm drifted from sources_tool.tree_digest")
  (out / "inside.sh").write_text(_inside_script(), encoding="utf-8")
  command = t11._docker_command(
    out, work, cache, REPO / Path(PATCH_REL).parent, _fence_inputs()["image_lock"]["tag"]
  )
  proc = subprocess.run(command, capture_output=True, text=True, check=False)
  (out / "runner.log").write_text(proc.stdout + proc.stderr, encoding="utf-8")
  fence = _fence_inputs()
  entries_after = t11._tree_entries(work, TREE_SKIP)
  stages: dict[str, Any] = {}
  for stage in STAGES:
    files = _stage_files(stage)
    test_log = out / files["test_log"]
    if test_log.is_file():
      lines = _observation_lines(test_log.read_text(encoding="utf-8"))
      if len(lines) == 1:
        (out / files["observation"]).write_text(lines[0] + "\n", encoding="utf-8")
    rc_file = out / files["rc_file"]
    rc = int(rc_file.read_text(encoding="utf-8").strip()) if rc_file.is_file() else None
    stages[stage] = {"patched": stage == "red", "bazel_rc": rc, **files}
  mutated = {}
  for key, path in MUTATED.items():
    after = out / _src_copy(key, "after")
    mutated[key] = {
      "work_path": path,
      "before_sha256": entries_before[f"{WORK_SOURCE}/{path}"],
      "after_sha256": t11._sha256_file(after) if after.is_file() else None,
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
    "inputs": {**fence, "mutated_sources": mutated},
    "caches": {"root": CACHE_REL, "entries": list(CACHE_ENTRIES)},
    "test_command": list(TEST_COMMAND),
    "docker_command": command,
    "docker_rc": proc.returncode,
    "work": {
      "root": TREE_ROOT,
      "manifest": MANIFEST_REL,
      "work_tree_digest_before": tree_before,
      "work_tree_digest_after": t11._tree_digest(entries_after),
      "work_tree_changed": sorted(
        rel
        for rel in set(entries_before) | set(entries_after)
        if entries_before.get(rel) != entries_after.get(rel)
      ),
    },
    "files": t11._pinned_files(out),
    "stages": stages,
    "started_utc": started,
    "finished_utc": t11._now_utc(),
  }
  (out / "receipt.json").write_text(json.dumps(receipt, indent=2, sort_keys=True) + "\n", encoding="utf-8")
  return receipt


# --------------------------------------------------------------------------------------
# Verifier
# --------------------------------------------------------------------------------------


def _check_junit(data: bytes, stage: str) -> str:
  """The ONE focused testcase of the spec; returns the red ScalaTest assertion message."""
  what = f"{stage} JUnit"
  try:
    root = ET.fromstring(data)
  except ET.ParseError as exc:
    _fail(f"{what} does not parse: {exc}")
  suites = [suite for suite in root.iter("testsuite") if suite.get("name") == SPEC_CLASS]
  if root.tag != "testsuites" or len(suites) != 1:
    _fail(f"{what} does not carry exactly one {SPEC_CLASS} suite")
  for other in root.iter("testsuite"):
    if other is not suites[0] and (
      other.get("tests") != "0" or next(other.iter("testcase"), None) is not None
    ):
      _fail(f"{what} executed another suite {other.get('name')!r}")
  suite = suites[0]
  failures = "1" if stage == "red" else "0"
  if (suite.get("tests"), suite.get("failures"), suite.get("errors")) != ("1", failures, "0"):
    _fail(f"{what} counts tests/failures/errors are not 1/{failures}/0")
  props = {prop.get("name"): prop.get("value") or "" for prop in suite.iter("property")}
  if not props.get("RULES_SCALA_ARGS_FILE", "").endswith(
    "hdl/chisel/src/coralnpu/w2_02_rf_bank_spec_scalatest.args"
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
  return t11._ANSI_SGR.sub("", failed[0].get("message") or "")


_RED_MESSAGE = re.compile(
  rf"{FOCUSED_ASSERTION}: op=(?P<label>\w+) lane=(?P<lane>\d+) opcode=MUL rd=(?P<rd>\d+) "
  r"data=(?P<data>\d+) expected_owner=(?P<expected>slot\d+/gen\d+/seq\d+/sub\d+) "
  r"observed_owner=(?P<observed>slot\d+/gen\d+/seq\d+/sub\d+); "
  r"Mlu writeback owner differs from the accepted request owner"
  r"(?: \(W2_02_rf_bank_spec\.scala:\d+\))?"
)


def _git_apply_copies(before: dict[str, bytes], patch: bytes) -> dict[str, bytes]:
  """Committed patch applied with git apply to the recorded before copies (private tree)."""
  with tempfile.TemporaryDirectory(prefix="banked_owner_unit-") as tmp:
    root = Path(tmp)
    for key, path in MUTATED.items():
      (root / path).parent.mkdir(parents=True, exist_ok=True)
      (root / path).write_bytes(before[key])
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
        _fail(f"git {args[0]} of the committed patch on the before copies failed: {proc.stderr.strip()}")
    return {key: (root / path).read_bytes() for key, path in MUTATED.items()}


def verify_owner_unit(receipt_path: Path) -> dict[str, Any]:
  """Independently revalidate the ORIGINAL 0203 RED vs clean GREEN owner unit pair."""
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
    _fail("test_command is not the single source-controlled noncached filter command")
  runner = t11._require_keys(receipt["runner"], frozenset({"path", "sha256"}), "runner")
  t11._require_str(runner, "path", RUNNER_REL, "runner")
  if runner["sha256"] != t11._sha256_file(Path(__file__).resolve()):
    _fail("runner.sha256 does not match the committed banked_owner_unit.py")
  docker = receipt["docker_command"]
  if type(docker) is not list or not all(type(item) is str for item in docker):
    _fail("docker_command must be a list of strings")
  t11._check_docker_command(docker)
  t11._require_int(receipt, "docker_rc", 0, "receipt")
  caches = t11._require_keys(receipt["caches"], frozenset({"root", "entries"}), "caches")
  if caches != {"root": CACHE_REL, "entries": list(CACHE_ENTRIES)}:
    _fail("caches are not the offline W2 Bazel caches")
  work = t11._require_keys(receipt["work"], WORK_KEYS, "work")
  if work["root"] != TREE_ROOT or work["manifest"] != MANIFEST_REL:
    _fail("work root/manifest are not the canonical ones")
  if work["work_tree_digest_before"] != work["work_tree_digest_after"] or work["work_tree_changed"] != []:
    _fail(f"materialized tree changed during the run: {work['work_tree_changed']!r}")
  inputs = t11._require_keys(receipt["inputs"], frozenset(INPUT_PATHS) | {"mutated_sources"}, "inputs")
  for key, rel in INPUT_PATHS.items():
    extra = {"patch": {"name"}, "image_lock": {"tag"}}.get(key, set())
    entry = t11._require_keys(inputs[key], frozenset({"path", "sha256"} | extra), f"inputs.{key}")
    t11._require_str(entry, "path", rel, f"inputs.{key}")
    committed = REPO / rel
    if not committed.is_file():
      raise OSError(f"banked_owner_unit: committed input missing: {committed}")
    if entry["sha256"] != t11._sha256_file(committed):
      _fail(f"inputs.{key} {rel} changed since the pair was produced")
  if inputs["patch"]["sha256"] != MUTANT_SHA256 or inputs["patch"]["name"] != MUTANT_NAME:
    _fail(f"inputs.patch is not the original {MUTANT_NAME} patch {MUTANT_SHA256}")
  if inputs["image_lock"]["tag"] != json.loads((REPO / IMAGE_LOCK_REL).read_text(encoding="utf-8"))["tag"]:
    _fail("inputs.image_lock.tag is not the committed builder image")
  mutated = t11._require_keys(inputs["mutated_sources"], frozenset(MUTATED), "inputs.mutated_sources")
  for key, path in MUTATED.items():
    rec = t11._require_keys(mutated[key], frozenset({"work_path", "before_sha256", "after_sha256"}), key)
    t11._require_str(rec, "work_path", path, f"inputs.mutated_sources.{key}")
    t11._require_hex(rec["before_sha256"], f"{key}.before_sha256")
    t11._require_hex(rec["after_sha256"], f"{key}.after_sha256")
    if rec["before_sha256"] == rec["after_sha256"]:
      _fail(f"the red stage did not change {path}")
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
  manifest = t11._load_json_strict(pinned.read(MANIFEST_REL), MANIFEST_REL)
  if (
    type(manifest) is not dict
    or manifest.get("schema") != t11.MANIFEST_SCHEMA
    or manifest.get("lock") != LOCK_REL
  ):
    _fail("materialize manifest is not the committed lock's record")
  if f"{WORK_SOURCE}:{SPEC_WORK_PATH}" not in manifest.get("overlay_applied", []):
    _fail("materialize manifest does not overlay the spec")
  tree = t11._tree_entries(root / TREE_ROOT, TREE_SKIP)
  digest = t11._tree_digest(tree)
  if digest != manifest.get("work_tree_digest") or digest != work["work_tree_digest_after"]:
    _fail("materialized tree digest no longer matches the manifest")
  if tree.get(f"{WORK_SOURCE}/{SPEC_WORK_PATH}") != inputs["spec"]["sha256"]:
    _fail("materialized spec is not the committed spec")
  # Patch binding: after == git apply(committed original patch, before) for BOTH files.
  sums = t11._parse_sha256sum(pinned.text("sources/patch.sha256"), "sources/patch.sha256")
  if list(sums.values()) != [MUTANT_SHA256]:
    _fail("the red sources were produced with a different patch")
  before = {key: pinned.read(_src_copy(key, "before")) for key in MUTATED}
  applied = _git_apply_copies(before, (REPO / PATCH_REL).read_bytes())
  for key, path in MUTATED.items():
    rec = mutated[key]
    after = pinned.read(_src_copy(key, "after"))
    if (
      tree.get(f"{WORK_SOURCE}/{path}") != rec["before_sha256"]
      or t11._sha256(before[key]) != rec["before_sha256"]
    ):
      _fail(f"{key}.scala before copy is not the materialized production source")
    if t11._sha256(after) != rec["after_sha256"] or applied[key] != after:
      _fail(f"{key}.scala after is not the production source plus the committed {MUTANT_NAME} patch")
    if pinned.read(_src_copy(key, "restored")) != before[key]:
      _fail(f"{key}.scala was not restored after the red stage")
  stages = receipt["stages"]
  if type(stages) is not dict or set(stages) != set(STAGES):
    _fail(f"stages must be exactly {list(STAGES)!r}")
  results: dict[str, dict[str, Any]] = {}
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
    console = pinned.plain(record["console_log"])
    if (
      "(cached)" in console
      or re.search(rf"^{re.escape(TARGET)}\s+{'FAILED' if stage == 'red' else 'PASSED'}\b", console, re.M)
      is None
    ):
      _fail(
        f"{stage} console log does not report a fresh {TARGET} {'FAILED' if stage == 'red' else 'PASSED'}"
      )
    for stamp in ("started_utc", "finished_utc"):
      if re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z\n", pinned.text(record[stamp])) is None:
        _fail(f"{stage} {stamp} is not a UTC timestamp")
    expected_sources = {
      path: mutated[key]["after_sha256" if stage == "red" else "before_sha256"]
      for key, path in MUTATED.items()
    }
    expected_sources[SPEC_WORK_PATH] = inputs["spec"]["sha256"]
    if (
      t11._parse_sha256sum(pinned.text(record["sources_sha256"]), f"{stage} sources.sha256")
      != expected_sources
    ):
      _fail(f"{stage} sources.sha256 does not pin the {stage} sources")
    message = _check_junit(pinned.read(record["junit"]), stage)
    test_log = pinned.plain(record["test_log"])
    log_obs = _observation_lines(test_log)
    if len(log_obs) != 1 or pinned.read(record["observation"]) != (log_obs[0] + "\n").encode("utf-8"):
      _fail(f"{stage} observation.json is not the single observation of its test log")
    if set(_observation_lines(console)) != {log_obs[0]}:
      _fail(f"{stage} console log does not carry the same single observation")
    if "Total number of tests run: 1" not in test_log.split("\n"):
      _fail(f"{stage} test log did not run exactly one test")
    result = classify_owner_observation(
      t11._load_json_strict(pinned.read(record["observation"]), "observation")
    )
    if result["verdict"] != EXPECTED_VERDICT[stage]:
      _fail(
        f"{stage} observation is {result['verdict']}, expected {EXPECTED_VERDICT[stage]} (swapped stages?)"
      )
    if stage == "red":
      match = _RED_MESSAGE.fullmatch(message)
      if match is None:
        _fail(f"red JUnit failure is not the named {FOCUSED_ASSERTION} assertion: {message!r}")
      mis = result["mismatch"]
      lane = next(case["lane"] for case in CASES if case["label"] == mis["label"])
      for key, value in (
        ("label", mis["label"]),
        ("lane", str(lane)),
        ("rd", str(mis["rd"])),
        ("data", str(mis["data"])),
        ("expected", _owner_text(mis["expected_owner"])),
        ("observed", _owner_text(mis["observed_owner"])),
      ):
        if match.group(key) != value:
          _fail(f"red failure message {key}={match.group(key)!r} contradicts the observation {value!r}")
      if not any(line.strip().startswith(message) for line in test_log.split("\n")):
        _fail("red test log does not carry the JUnit failure message")
      for key, expected in (
        ("apply_check_rc_file", 0),
        ("apply_rc_file", 0),
        ("unapply_check_rc_file", 0),
        ("unapply_rc_file", 0),
      ):
        t11._check_rc_file(pinned, record[key], expected, f"red {key}")
      restored = t11._parse_sha256sum(pinned.text(record["restored_sha256"]), "red restored.sha256")
      if restored != {
        **{path: mutated[key]["before_sha256"] for key, path in MUTATED.items()},
        SPEC_WORK_PATH: inputs["spec"]["sha256"],
      }:
        _fail("red restored.sha256 does not pin the pristine sources")
    results[stage] = result
  if pinned.text(stages["green"]["finished_utc"]) > pinned.text(stages["red"]["started_utc"]):
    _fail("red stage did not run after the green stage")
  return {
    "schema": VERIFY_SCHEMA,
    "complete": True,
    "verdict": "RED_GREEN_PAIR",
    "target": TARGET,
    "test_filter": TEST_FILTER,
    "test_command": list(TEST_COMMAND),
    "spec": {"path": SPEC_REL, "sha256": inputs["spec"]["sha256"]},
    "spec_class": SPEC_CLASS,
    "case_id": CASE_ID,
    "focused_assertion": FOCUSED_ASSERTION,
    "mutant": {"name": MUTANT_NAME, "path": PATCH_REL, "sha256": MUTANT_SHA256},
    "stages": {
      "green": {"patched": False, "bazel_rc": 0, "verdict": "GREEN", "failure": None},
      "red": {
        "patched": True,
        "bazel_rc": 3,
        "verdict": "RED",
        "failure": FOCUSED_ASSERTION,
        "mismatch": results["red"]["mismatch"],
      },
    },
    "receipt": {"path": str(receipt_path), "sha256": t11._sha256(raw)},
  }


def main(argv: list[str] | None = None) -> int:
  parser = argparse.ArgumentParser(
    description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
  )
  parser.add_argument("--out", required=True, type=Path, help="fresh receipt directory (must not exist)")
  args = parser.parse_args(argv)
  try:
    run(args.out)
  except SystemExit as exc:
    print(exc, file=sys.stderr)
    return 1
  except (OSError, KeyError, ValueError) as exc:
    print(f"error: {exc}", file=sys.stderr)
    return 1
  try:
    result = verify_owner_unit(args.out / "receipt.json")
  except (OSError, ValueError) as exc:
    print(f"UNVERIFIED {args.out / 'receipt.json'}: {exc}", file=sys.stderr)
    return 2
  print(json.dumps(result, indent=2, sort_keys=True))
  return 0


if __name__ == "__main__":
  raise SystemExit(main())
