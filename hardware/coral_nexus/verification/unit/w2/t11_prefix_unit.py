"""W2-03 T-11 focused partial-accept unit pair: ORIGINAL 0302 RED vs clean GREEN.

ONE source-controlled ScalaTest filter, executed twice against one fresh materialization of
the locked ``coralnpu`` source inside the locked builder image (``--network=none``, offline
Bazel W2 caches):

  green  — the unmodified ``Decode.scala``;
  red    — the ORIGINAL ``patches/w2/mutants/0302-nonprefix-dispatch.patch`` (never edited,
           never regenerated), applied with ``git apply`` and reversed afterwards.

Both stages run the identical command

  bazel --output_user_root=/tmp/ob test -c opt ... --test_output=all \\
      --nocache_test_results --flaky_test_attempts=1 --test_arg=-z \\
      --test_arg=<the source-controlled test name> \\
      //hdl/chisel/src/coralnpu:w2_03_dispatch_prefix_spec

and leave the raw Bazel console log, the test log and the scalatest JUnit XML under
``<out>/<stage>/``. The spec prints ONE versioned physical observation per run
(``T11_PREFIX_UNIT_OBS {...}``, ``t11_prefix_unit_obs/v1``): the scheduler-selected
Context and, per lane, valid / fire / pc / inst word / owner_op_seq / owner slot and the
ALU/MUL unit handshake, sampled at the dispatch bundle before the advancing edge.

Runner    ``python t11_prefix_unit.py --out DIR`` -> ``DIR/receipt.json`` (DIR must not
          exist: one attempt per directory, never a retry). Exit 0 = verified pair,
          2 = receipt written but the pair does not verify, 1 = infrastructure refusal.
Verifier  ``verify_prefix_unit(Path("DIR/receipt.json")) -> dict``; raises ValueError on
          any inconsistency (digest, stage swap, wrong or ambiguous test, generic or
          resigned failure, wrong or missing fire mask / MUL-not-ready condition, skip,
          error, compile failure, bool-as-int) and OSError on a missing pinned file. It
          re-hashes every pinned file, re-hashes the committed spec / patch / lock
          inputs, re-derives the mutated source from the committed patch bytes and
          recomputes the materialized tree digest; it never runs Bazel.

Receipt (``t11_prefix_unit_receipt/v1``), every byte-bearing file pinned in ``files`` as
``{"sha256": <hex>, "bytes": <int>}`` relative to DIR::

  schema, case_id ("partial_accept"), target, spec_class, test_filter,
  focused_assertion, observation_schema
  runner            {path, sha256}                      this file
  inputs            {spec, instruction_helpers, sources_lock, overlay, image_lock,
                     patch, mutated_source}            committed paths + sha256; the patch
                     must be the original 9794f108...; mutated_source carries the
                     materialized before/after sha256 of Decode.scala
  caches            {root, entries}                     offline Bazel cache dirs
  test_command      [str]                               the identical command of both stages
  docker_command    [str]                               the locked-image invocation
  docker_rc         int
  work              {root, manifest, work_tree_digest_before, work_tree_digest_after,
                     work_tree_changed}                materialized tree fence
  files             {relpath: {sha256, bytes}}         all evidence except work/coralnpu/**
  stages.green      {patched: false, bazel_rc: 0, console_log, rc_file, started_utc,
                     finished_utc, sources_sha256, test_log, junit, observation}
  stages.red        same keys with patched: true, bazel_rc: 3 plus apply/unapply rc files,
                     logs, applied_diff and restored_sha256
  started_utc, finished_utc
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import xml.etree.ElementTree as ET
from collections.abc import Set as AbstractSet
from pathlib import Path
from typing import Any, Never

REPO = Path(__file__).resolve().parents[5]
H = REPO / "hardware/coral_nexus"
sys.path.insert(0, str(H / "scripts/lib"))

import sources_tool  # noqa: E402

RUNNER_REL = "hardware/coral_nexus/verification/unit/w2/t11_prefix_unit.py"

_ANSI_SGR = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
SPEC_REL = "hardware/coral_nexus/verification/unit/w2/W2_03_dispatch_prefix_spec.scala"
HELPERS_REL = "hardware/coral_nexus/verification/unit/w2/W2_03_instruction_helpers.scala"
LOCK_REL = "hardware/coral_nexus/env/sources.lock"
OVERLAY_REL = "hardware/coral_nexus/env/overlay.yaml"
IMAGE_LOCK_REL = "hardware/coral_nexus/env/image.lock"
MUTANT_NAME = "0302-nonprefix-dispatch"
PATCH_REL = f"hardware/coral_nexus/patches/w2/mutants/{MUTANT_NAME}.patch"
MUTANT_SHA256 = "9794f10887421ddb72f39e9e19604fd26757f38bc0eccd7953c366b399bd74d7"
CACHE_REL = "out/coral_nexus/cache/w2_bazel"
CACHE_ENTRIES = ("disk", "repo", "vendor")

CASE_ID = "partial_accept"
TARGET = "//hdl/chisel/src/coralnpu:w2_03_dispatch_prefix_spec"
SPEC_CLASS = "coralnpu.W2_03_DispatchPrefixSpec"
TEST_FILTER = "Partial accept holds suffix payload stable across long unit ready jitter"
FOCUSED_ASSERTION = "T11_PREFIX_NONPREFIX_CONSUMPTION"
OBS_PREFIX = "T11_PREFIX_UNIT_OBS"
OBS_SCHEMA = "t11_prefix_unit_obs/v1"
RECEIPT_SCHEMA = "t11_prefix_unit_receipt/v1"
VERIFY_SCHEMA = "t11_prefix_unit_verify/v1"
MANIFEST_SCHEMA = sources_tool.MANIFEST_SCHEMA

WORK_SOURCE = "coralnpu"
MUTATED_WORK_PATH = "hdl/chisel/src/coralnpu/scalar/Decode.scala"
SPEC_WORK_PATH = "hdl/chisel/src/coralnpu/verification/w2/W2_03_dispatch_prefix_spec.scala"
HELPERS_WORK_PATH = "hdl/chisel/src/coralnpu/verification/w2/W2_03_instruction_helpers.scala"
TREE_ROOT = "work"
MANIFEST_REL = f"{TREE_ROOT}/materialize_manifest.json"
TREE_SKIP = {"materialize_manifest.json"}  # written after the manifest digest was taken

BAZEL_OUTPUT_USER_ROOT = "/tmp/ob"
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
TEST_COMMAND = ("bazel", f"--output_user_root={BAZEL_OUTPUT_USER_ROOT}", "test", *BAZEL_COMMON_ARGS, TARGET)
STAGES = ("green", "red")
EXPECTED_MASK = {"green": "0011", "red": "1111"}
EXPECTED_RC = {"green": 0, "red": 3}

# The first line ctx0 offers in the focused test: addi x5, addi x6, mul x7 (x5*x6), addi x8.
LANE_COUNT = 4
MUL_LANE = 2
BUNDLE_BASE = 0x2000


def _addi(rd: int, rs1: int, imm: int) -> int:
  return ((imm & 0xFFF) << 20) | (rs1 << 15) | (rd << 7) | 0x13


def _mul(rd: int, rs1: int, rs2: int) -> int:
  return (1 << 25) | (rs2 << 20) | (rs1 << 15) | (rd << 7) | 0x33


BUNDLE_WORDS = (_addi(5, 0, 1), _addi(6, 0, 2), _mul(7, 5, 6), _addi(8, 0, 7))

# Source-controlled identity of the focused case; checked on the committed spec by the
# runner and on the pinned spec copy by the verifier.
SPEC_MARKERS = (
  rf'"{re.escape(TEST_FILTER)}"\s+in\s+\{{',
  r"class\s+W2_03_DispatchPrefixSpec\s+extends\s+AnyFreeSpec",
  rf'private\s+val\s+ObsPrefix\s*=\s*"{re.escape(OBS_PREFIX)}"',
  rf'private\s+val\s+ObsSchema\s*=\s*"{re.escape(OBS_SCHEMA)}"',
  rf'private\s+val\s+NonprefixFailureId\s*=\s*"{re.escape(FOCUSED_ASSERTION)}"',
  r"val\s+base0\s*=\s*BigInt\(0x2000\)",
  r"base0\s*->\s*line\(addi\(5,\s*0,\s*1\),\s*addi\(6,\s*0,\s*2\),\s*mul\(7,\s*5,\s*6\),"
  r"\s*addi\(8,\s*0,\s*7\)\),",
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
  {"spec", "instruction_helpers", "sources_lock", "overlay", "image_lock", "patch", "mutated_source"}
)
WORK_KEYS = frozenset(
  {"root", "manifest", "work_tree_digest_before", "work_tree_digest_after", "work_tree_changed"}
)
INPUT_EXTRA_KEYS = {"image_lock": frozenset({"tag"}), "patch": frozenset({"name"})}
FILE_RECORD_KEYS = frozenset({"sha256", "bytes"})
LANE_KEYS = frozenset(
  {
    "lane",
    "valid",
    "fire",
    "pc",
    "inst",
    "op_seq",
    "owner_slot",
    "alu_valid",
    "mlu_valid",
    "mlu_ready",
    "mlu_fire",
  }
)
OBS_KEYS = frozenset({"schema", "spec", "beat", "sel_valid", "sel_ctx", "fire_mask", "mask_order", "lanes"})
MASK_ORDER = "lane3,lane2,lane1,lane0"
SHARED_FILES = (
  "inside.sh",
  "materialize.log",
  "runner.log",
  "sources/patch.sha256",
  "sources/Decode.before.scala",
  "sources/Decode.after.scala",
  "sources/Decode.restored.scala",
  MANIFEST_REL,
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


def _now_utc() -> str:
  return dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _sha256(data: bytes) -> str:
  return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
  with path.open("rb") as src:
    return hashlib.file_digest(src, "sha256").hexdigest()


def _tree_entries(root: Path, skip: AbstractSet[str] = frozenset()) -> dict[str, str]:
  """sources_tool.tree_digest's entries in ITS order (sorted Path objects), optionally
  excluding root-level files such as the manifest written after its digest was taken.
  """
  entries: dict[str, str] = {}
  for path in sorted(root.rglob("*")):
    rel = path.relative_to(root).as_posix()
    if rel in skip:
      continue
    if path.is_symlink():
      entries[rel] = "symlink:" + os.readlink(path)
    elif path.is_file():
      entries[rel] = _sha256_file(path)
  return entries


def _tree_digest(entries: dict[str, str]) -> str:
  """sources_tool.tree_digest over an insertion-ordered entries mapping."""
  digest = hashlib.sha256()
  for rel, file_hash in entries.items():
    digest.update(rel.encode())
    digest.update(b"\0")
    digest.update(file_hash.encode())
    digest.update(b"\0")
  return digest.hexdigest()


def _spec_markers_present(text: str) -> bool:
  return all(re.search(marker, text) for marker in SPEC_MARKERS)


def _fence_inputs() -> dict[str, Any]:
  """Digests of the committed inputs the pair is bound to (also re-read by the verifier)."""
  paths = {
    "spec": SPEC_REL,
    "instruction_helpers": HELPERS_REL,
    "sources_lock": LOCK_REL,
    "overlay": OVERLAY_REL,
    "patch": PATCH_REL,
  }
  fence: dict[str, Any] = {}
  for key, rel in paths.items():
    fence[key] = {"path": rel, "sha256": _sha256_file(REPO / rel)}
  if fence["patch"]["sha256"] != MUTANT_SHA256:
    raise SystemExit(
      f"error: {PATCH_REL} is not the original {MUTANT_NAME} patch "
      f"({fence['patch']['sha256']} != {MUTANT_SHA256})"
    )
  fence["patch"]["name"] = MUTANT_NAME
  image_lock = json.loads((REPO / IMAGE_LOCK_REL).read_text())
  fence["image_lock"] = {
    "path": IMAGE_LOCK_REL,
    "sha256": _sha256_file(REPO / IMAGE_LOCK_REL),
    "tag": image_lock["tag"],
  }
  if not _spec_markers_present((REPO / SPEC_REL).read_text()):
    raise SystemExit(f"error: {SPEC_REL} does not carry the focused T-11 partial-accept case")
  return fence


def _inside_script() -> str:
  common = " ".join(shlex.quote(arg) for arg in BAZEL_COMMON_ARGS)
  return f"""#!/usr/bin/env bash
# W2-03 T-11 focused partial-accept pair. Runs INSIDE the locked builder image with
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
HELP={HELPERS_WORK_PATH}
PATCH=/mutants/{MUTANT_NAME}.patch
TARGET={TARGET}
TESTLOGS=/tmp/bazel-testlogs/hdl/chisel/src/coralnpu/w2_03_dispatch_prefix_spec
BZL=(bazel --output_user_root={BAZEL_OUTPUT_USER_ROOT})
COMMON=({common})
mkdir /out/sources /out/green /out/red
sha256sum "$PATCH" > /out/sources/patch.sha256
cp "$SRC" /out/sources/Decode.before.scala
stage() {{
  local s=$1
  sha256sum "$SRC" "$SPEC" "$HELP" > "/out/$s/sources.sha256"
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
cp "$SRC" /out/sources/Decode.after.scala
diff -u /out/sources/Decode.before.scala "$SRC" > /out/applied.tmp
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
cp "$SRC" /out/sources/Decode.restored.scala
sha256sum "$SRC" "$SPEC" "$HELP" > /out/red/restored.sha256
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


def _write_observation(test_log: Path, dest: Path) -> int:
  """Copy the single T11_PREFIX_UNIT_OBS payload of a test log to dest (0 or >1: no file)."""
  lines = [
    _ANSI_SGR.sub("", line)[len(OBS_PREFIX) + 1 :]
    for line in test_log.read_text(encoding="utf-8", errors="strict").split("\n")
    if _ANSI_SGR.sub("", line).startswith(OBS_PREFIX + " ")
  ]
  if len(lines) == 1:
    dest.write_text(lines[0] + "\n", encoding="utf-8")
  return len(lines)


def _pinned_files(out: Path) -> dict[str, dict[str, Any]]:
  files: dict[str, dict[str, Any]] = {}
  for path in sorted(out.rglob("*")):
    if path.is_symlink() or not path.is_file():
      continue
    rel = path.relative_to(out).as_posix()
    if rel == "receipt.json" or rel.startswith(f"{TREE_ROOT}/{WORK_SOURCE}/"):
      continue
    files[rel] = {"sha256": _sha256_file(path), "bytes": path.stat().st_size}
  return files


def run(out: Path) -> dict[str, Any]:
  """Materialize, run the green and red stages in the locked image, write the receipt."""
  if Path(__file__).resolve() != REPO / RUNNER_REL:
    raise SystemExit(f"error: run {RUNNER_REL} from the repository checkout")
  if shutil.which("docker") is None:
    raise SystemExit("error: the locked Docker builder is required")
  cache = REPO / CACHE_REL
  for entry in CACHE_ENTRIES:
    if not (cache / entry).is_dir():
      raise SystemExit(f"error: missing offline Bazel cache directory {cache / entry}")
  out = Path(out).resolve()
  out.mkdir(parents=True, exist_ok=False)  # one attempt per directory, never a retry
  started = _now_utc()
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
  entries_before = _tree_entries(work, TREE_SKIP)
  tree_before = _tree_digest(entries_before)
  if tree_before != manifest["work_tree_digest"]:
    raise SystemExit("error: tree digest algorithm drifted from sources_tool.tree_digest")
  (out / "inside.sh").write_text(_inside_script(), encoding="utf-8")
  command = _docker_command(out, work, cache, REPO / Path(PATCH_REL).parent, fence["image_lock"]["tag"])
  proc = subprocess.run(command, capture_output=True, text=True, check=False)
  (out / "runner.log").write_text(proc.stdout + proc.stderr, encoding="utf-8")
  after = _fence_inputs()
  entries_after = _tree_entries(work, TREE_SKIP)
  tree_after = _tree_digest(entries_after)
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
      _write_observation(test_log, out / files["observation"])
    rc_file = out / files["rc_file"]
    rc = int(rc_file.read_text(encoding="utf-8").strip()) if rc_file.is_file() else None
    stage_records[stage] = {"patched": stage == "red", "bazel_rc": rc, **files}
  receipt = {
    "schema": RECEIPT_SCHEMA,
    "case_id": CASE_ID,
    "target": TARGET,
    "spec_class": SPEC_CLASS,
    "test_filter": TEST_FILTER,
    "focused_assertion": FOCUSED_ASSERTION,
    "observation_schema": OBS_SCHEMA,
    "runner": {"path": RUNNER_REL, "sha256": _sha256_file(Path(__file__).resolve())},
    "inputs": {
      **after,
      "mutated_source": {
        "work_path": MUTATED_WORK_PATH,
        "before_sha256": entries_before[f"{WORK_SOURCE}/{MUTATED_WORK_PATH}"],
        "after_sha256": _sha256_file(out / "sources/Decode.after.scala")
        if (out / "sources/Decode.after.scala").is_file()
        else None,
      },
    },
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
    "files": _pinned_files(out),
    "stages": stage_records,
    "started_utc": started,
    "finished_utc": _now_utc(),
  }
  (out / "receipt.json").write_text(json.dumps(receipt, indent=2, sort_keys=True) + "\n", encoding="utf-8")
  return receipt


# --------------------------------------------------------------------------------------
# Verifier (never runs Bazel; independent of the runner's bookkeeping)
# --------------------------------------------------------------------------------------


def _fail(message: str) -> Never:
  raise ValueError(f"t11_prefix_unit: {message}")


def _is_int(value: Any) -> bool:
  return type(value) is int


def _require_keys(obj: Any, keys: frozenset[str], what: str) -> dict[str, Any]:
  if type(obj) is not dict:
    _fail(f"{what} must be an object")
  if set(obj) != set(keys):
    _fail(f"{what} keys {sorted(set(obj) ^ set(keys))} differ from the {what} schema")
  return obj


def _require_str(obj: dict[str, Any], key: str, value: str, what: str) -> None:
  if type(obj[key]) is not str or obj[key] != value:
    _fail(f"{what}.{key} {obj[key]!r} != {value!r}")


def _require_int(obj: dict[str, Any], key: str, value: int, what: str) -> None:
  if not _is_int(obj[key]) or obj[key] != value:
    _fail(f"{what}.{key} {obj[key]!r} must be the int {value}")


def _require_bool(obj: dict[str, Any], key: str, value: bool, what: str) -> None:
  if type(obj[key]) is not bool or obj[key] is not value:
    _fail(f"{what}.{key} {obj[key]!r} must be the bool {value}")


def _require_hex(value: Any, what: str) -> str:
  if type(value) is not str or re.fullmatch(r"[0-9a-f]{64}", value) is None:
    _fail(f"{what} {value!r} is not a sha256 hex digest")
  return value


def _pairs_no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
  obj: dict[str, Any] = {}
  for key, value in pairs:
    if key in obj:
      _fail(f"duplicate JSON key {key!r}")
    obj[key] = value
  return obj


def _reject_constant(name: str) -> Any:
  _fail(f"non-finite JSON constant {name}")


def _load_json_strict(data: bytes, what: str) -> Any:
  try:
    return json.loads(
      data.decode("utf-8"), object_pairs_hook=_pairs_no_duplicates, parse_constant=_reject_constant
    )
  except (UnicodeDecodeError, json.JSONDecodeError) as exc:
    _fail(f"{what} is not valid UTF-8 JSON: {exc}")


def _apply_unified_diff(before: bytes, patch: bytes) -> bytes:
  """Apply one git-style unified diff (no fuzz, no whitespace fixes) like `git apply`.

  Supports the context search of git apply: a hunk is placed at its stated line or, failing
  that, at the nearest matching position (forward before backward).
  """
  try:
    text = patch.decode("utf-8")
  except UnicodeDecodeError as exc:
    _fail(f"patch is not UTF-8: {exc}")
  lines = text.split("\n")
  if lines and lines[-1] == "":
    lines.pop()
  index = 0
  while index < len(lines) and not lines[index].startswith("diff --git "):
    if lines[index].startswith(("diff ", "Index: ", "=== ")):
      break
    index += 1
  if index == len(lines):
    _fail("patch has no file header")
  header = re.fullmatch(r"diff --git a/(.+) b/\1", lines[index])
  if header is None or header.group(1) != MUTATED_WORK_PATH:
    _fail(f"patch touches {header.group(1) if header else lines[index]!r}, not {MUTATED_WORK_PATH}")
  index += 1
  while index < len(lines) and lines[index].startswith(("--- ", "+++ ", "index ", "old mode", "new mode")):
    index += 1
  src = before.splitlines(keepends=True)
  out: list[bytes] = []
  consumed = 0
  while index < len(lines):
    hunk = re.fullmatch(r"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@.*", lines[index])
    if hunk is None:
      _fail(f"malformed hunk header {lines[index]!r}")
    old_start = int(hunk.group(1))
    old_count = int(hunk.group(2)) if hunk.group(2) is not None else 1
    index += 1
    old: list[bytes] = []
    new: list[bytes] = []
    while index < len(lines) and not lines[index].startswith("@@ "):
      line = lines[index]
      if line.startswith("\\ No newline at end of file"):
        index += 1
        continue
      if line == "":
        line = " "  # an empty context line may carry no trailing space
      if line[0] not in " +-":
        _fail(f"malformed hunk line {line!r}")
      if line[0] in " -":
        old.append(line[1:].encode("utf-8") + b"\n")
      if line[0] in " +":
        new.append(line[1:].encode("utf-8") + b"\n")
      index += 1
    if len(old) != old_count:
      _fail(f"hunk declares {old_count} old lines, carries {len(old)}")
    if not old:
      _fail("hunk without context or removed lines cannot be placed")
    position = None
    for delta in range(0, len(src) + 1):
      for candidate in (old_start - 1 + delta, old_start - 1 - delta):
        if (
          0 <= candidate
          and candidate + len(old) <= len(src)
          and src[candidate : candidate + len(old)] == old
        ):
          position = candidate
          break
      if position is not None:
        break
    if position is None:
      _fail("patch hunk does not apply to the materialized source")
    if position < consumed:
      _fail("patch hunks overlap")
    out.extend(src[consumed:position])
    out.extend(new)
    consumed = position + len(old)
  out.extend(src[consumed:])
  return b"".join(out)


class _Pinned:
  """Digest-checked view of the receipt directory."""

  def __init__(self, root: Path, files: dict[str, Any]) -> None:
    self.root = root
    self.files = files
    self.cache: dict[str, bytes] = {}

  def check_all(self) -> None:
    for rel, record in self.files.items():
      _require_keys(record, FILE_RECORD_KEYS, f"files[{rel!r}]")
      _require_hex(record["sha256"], f"files[{rel!r}].sha256")
      if not _is_int(record["bytes"]) or record["bytes"] < 0:
        _fail(f"files[{rel!r}].bytes {record['bytes']!r} must be a non-negative int")
      self.read(rel)

  def read(self, rel: str) -> bytes:
    if rel not in self.files:
      _fail(f"{rel!r} is not a pinned file of the receipt")
    if rel in self.cache:
      return self.cache[rel]
    path = self.root / rel
    if path.is_symlink() or not path.is_file():
      raise OSError(f"t11_prefix_unit: pinned file missing: {path}")
    data = path.read_bytes()
    if _sha256(data) != self.files[rel]["sha256"] or len(data) != self.files[rel]["bytes"]:
      _fail(f"pinned file {rel!r} does not match its recorded digest/size")
    self.cache[rel] = data
    return data

  def text(self, rel: str) -> str:
    try:
      return self.read(rel).decode("utf-8")
    except UnicodeDecodeError as exc:
      _fail(f"{rel} is not UTF-8: {exc}")

  def plain(self, rel: str) -> str:
    """Decoded text without ANSI SGR sequences: ScalaTest and Bazel colour a real TTY-less log too."""
    return _ANSI_SGR.sub("", self.text(rel))


def _check_rel(rel: str) -> None:
  parts = rel.split("/")
  if not rel or rel.startswith("/") or ".." in parts or any(part in ("", ".") for part in parts):
    _fail(f"evidence path {rel!r} is not a clean relative path")


def _check_rc_file(pinned: _Pinned, rel: str, expected: int, what: str) -> None:
  text = pinned.text(rel)
  if re.fullmatch(r"\d+\n", text) is None:
    _fail(f"{what} {rel} is not a return-code file: {text!r}")
  value = int(text)
  if value != expected:
    _fail(f"{what} {rel} is {value}, expected {expected}")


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
  if re.search(r"^INFO: Build completed, 1 test FAILED, \d+ total actions$", text, re.M) is None:
    if stage == "red":
      _fail(f"{what} lacks the Bazel '1 test FAILED' completion line")
    elif re.search(r"^INFO: Build completed successfully, \d+ total actions$", text, re.M) is None:
      _fail(f"{what} lacks the Bazel success completion line")


def _check_junit(data: bytes, stage: str) -> str:
  """Validate the scalatest JUnit of the ONE focused test; return the failure message (red)."""
  what = f"{stage} JUnit"
  try:
    root = ET.fromstring(data)
  except ET.ParseError as exc:
    _fail(f"{what} does not parse: {exc}")
  if root.tag != "testsuites":
    _fail(f"{what} root is <{root.tag}>, expected <testsuites>")
  suites = list(root.iter("testsuite"))
  focused = [suite for suite in suites if suite.get("name") == SPEC_CLASS]
  if len(focused) != 1:
    _fail(f"{what} carries {len(focused)} suites named {SPEC_CLASS}, expected exactly one")
  for other in suites:
    if other is focused[0]:
      continue
    if other.get("tests") != "0" or next(other.iter("testcase"), None) is not None:
      _fail(f"{what} executed another suite {other.get('name')!r} (ambiguous test filter)")
  suite = focused[0]
  failures = "1" if stage == "red" else "0"
  expected_attrs = {"tests": "1", "failures": failures, "errors": "0"}
  for key, value in expected_attrs.items():
    if suite.get(key) != value:
      _fail(f"{what} suite {key}={suite.get(key)!r}, expected {value!r}")
  cases = list(suite.iter("testcase"))
  if len(cases) != 1:
    _fail(f"{what} carries {len(cases)} testcases, expected exactly the focused one")
  case = cases[0]
  if case.get("name") != TEST_FILTER or case.get("classname") != SPEC_CLASS:
    _fail(f"{what} testcase is {case.get('classname')!r}.{case.get('name')!r}, not the focused test")
  if next(suite.iter("skipped"), None) is not None:
    _fail(f"{what} records a skipped test")
  if next(suite.iter("error"), None) is not None:
    _fail(f"{what} records a test error (exception, not a behavioral assertion failure)")
  failed = list(case.iter("failure"))
  properties = {prop.get("name"): prop.get("value") or "" for prop in suite.iter("property")}
  if not properties.get("RULES_SCALA_ARGS_FILE", "").endswith(
    "hdl/chisel/src/coralnpu/w2_03_dispatch_prefix_spec_scalatest.args"
  ):
    _fail(f"{what} was not produced by the {TARGET} scalatest target")
  if stage == "green":
    if failed:
      _fail(f"{what} records a failure on the clean source")
    return ""
  if len(failed) != 1:
    _fail(f"{what} carries {len(failed)} failure elements, expected exactly one")
  if failed[0].get("type") != "class org.scalatest.exceptions.TestFailedException":
    _fail(f"{what} failure type {failed[0].get('type')!r} is not a ScalaTest assertion failure")
  message = _ANSI_SGR.sub("", failed[0].get("message") or "")
  return message


def _check_test_log(text: str, stage: str, message: str) -> list[str]:
  what = f"{stage} test log"
  lines = text.split("\n")
  if f"Executing tests from {TARGET}" not in lines:
    _fail(f"{what} was not written by the {TARGET} Bazel test wrapper")
  if "Run starting. Expected test count is: 1" not in lines:
    _fail(f"{what} did not run exactly one test")
  if "Total number of tests run: 1" not in lines:
    _fail(f"{what} did not complete exactly one test")
  test_lines = [line for line in lines if line.startswith("- ")]
  failed_line = f"- {TEST_FILTER} *** FAILED *** ("
  passed_line = f"- {TEST_FILTER} ("
  if stage == "red":
    if not any(line.startswith(failed_line) for line in test_lines):
      _fail(f"{what} lacks the '*** FAILED ***' line of the focused test: {test_lines!r}")
    if "All tests passed." in lines:
      _fail(f"{what} claims 'All tests passed.' for the red stage")
    if "Tests: succeeded 0, failed 1, canceled 0, ignored 0, pending 0" not in lines:
      _fail(f"{what} does not total exactly one failed test")
    if not any(line.strip().startswith(message) for line in lines):
      _fail(f"{what} does not carry the JUnit failure message as its own line")
    if not any(
      re.fullmatch(r"\s*org\.scalatest\.exceptions\.TestFailedException(?::.*)?", line) for line in lines
    ):
      _fail(f"{what} lacks the TestFailedException line of the focused failure")
  else:
    if not any(line.startswith(passed_line) and "*** FAILED ***" not in line for line in test_lines):
      _fail(f"{what} lacks the passing line of the focused test: {test_lines!r}")
    if "All tests passed." not in lines:
      _fail(f"{what} lacks 'All tests passed.'")
    if "Tests: succeeded 1, failed 0, canceled 0, ignored 0, pending 0" not in lines:
      _fail(f"{what} does not total exactly one passed test")
  if len(test_lines) != 1:
    _fail(f"{what} lists {len(test_lines)} test lines, expected exactly the focused one")
  observations = [line[len(OBS_PREFIX) + 1 :] for line in lines if line.startswith(OBS_PREFIX + " ")]
  if len(observations) != 1:
    _fail(f"{what} carries {len(observations)} {OBS_PREFIX} observations, expected exactly one")
  return observations


def _check_observation(obs: Any, stage: str) -> None:
  what = f"{stage} observation"
  _require_keys(obs, OBS_KEYS, what)
  _require_str(obs, "schema", OBS_SCHEMA, what)
  _require_str(obs, "spec", "W2_03_DispatchPrefixSpec", what)
  _require_str(obs, "mask_order", MASK_ORDER, what)
  if not _is_int(obs["beat"]) or obs["beat"] < 0:
    _fail(f"{what}.beat {obs['beat']!r} must be a non-negative int")
  _require_bool(obs, "sel_valid", True, what)
  if not _is_int(obs["sel_ctx"]) or obs["sel_ctx"] != 0:
    _fail(f"{what}.sel_ctx {obs['sel_ctx']!r} must be ctx0, the launched owner")
  lanes = obs["lanes"]
  if type(lanes) is not list or len(lanes) != LANE_COUNT:
    _fail(f"{what}.lanes must list exactly {LANE_COUNT} lanes")
  for i, lane in enumerate(lanes):
    lane_what = f"{what} lane {i}"
    _require_keys(lane, LANE_KEYS, lane_what)
    _require_int(lane, "lane", i, lane_what)
    _require_bool(lane, "valid", True, lane_what)
    _require_int(lane, "pc", BUNDLE_BASE + 4 * i, lane_what)
    _require_int(lane, "inst", BUNDLE_WORDS[i], lane_what)
    # Scheduler.laneOpSeq(i) = owner base + lanes BELOW i that fired in THIS beat (green
    # 0011 -> [0, 1, 2, 2], red 1111 -> [0, 1, 2, 3]); derived from the sampled fires.
    _require_int(lane, "op_seq", sum(1 for lower in lanes[:i] if lower["fire"]), lane_what)
    _require_int(lane, "owner_slot", 0, lane_what)
    _require_bool(lane, "mlu_ready", False, f"{lane_what} (MUL unit must not be ready)")
    _require_bool(lane, "mlu_fire", False, lane_what)
    if type(lane["fire"]) is not bool:
      _fail(f"{lane_what}.fire {lane['fire']!r} must be a bool")
    if type(lane["alu_valid"]) is not bool or type(lane["mlu_valid"]) is not bool:
      _fail(f"{lane_what} unit request flags must be bools")
  mask = "".join("1" if lane["fire"] else "0" for lane in reversed(lanes))
  if obs["fire_mask"] != mask:
    _fail(f"{what}.fire_mask {obs['fire_mask']!r} does not match its lanes {mask!r}")
  if mask != EXPECTED_MASK[stage]:
    _fail(
      f"{what} fire mask {mask!r} != {EXPECTED_MASK[stage]!r} (the {stage} stage is not the expected one)"
    )


def _parse_sha256sum(text: str, what: str) -> dict[str, str]:
  sums: dict[str, str] = {}
  for line in text.split("\n"):
    if line == "":
      continue
    match = re.fullmatch(r"([0-9a-f]{64})  (.+)", line)
    if match is None or match.group(2) in sums:
      _fail(f"{what} is not a clean sha256sum listing: {line!r}")
    sums[match.group(2)] = match.group(1)
  return sums


def verify_prefix_unit(receipt_path: Path) -> dict[str, Any]:
  """Independently revalidate the ORIGINAL 0302 focused RED vs clean GREEN unit pair."""
  receipt_path = Path(receipt_path)
  raw = receipt_path.read_bytes()  # OSError: missing receipt is never credit
  root = receipt_path.resolve().parent
  receipt = _load_json_strict(raw, "receipt")
  _require_keys(receipt, RECEIPT_KEYS, "receipt")
  for key, value in (
    ("schema", RECEIPT_SCHEMA),
    ("case_id", CASE_ID),
    ("target", TARGET),
    ("spec_class", SPEC_CLASS),
    ("test_filter", TEST_FILTER),
    ("focused_assertion", FOCUSED_ASSERTION),
    ("observation_schema", OBS_SCHEMA),
  ):
    _require_str(receipt, key, value, "receipt")
  if receipt["test_command"] != list(TEST_COMMAND):
    _fail(f"test_command {receipt['test_command']!r} is not the single source-controlled filter command")
  runner = _require_keys(receipt["runner"], frozenset({"path", "sha256"}), "runner")
  _require_str(runner, "path", RUNNER_REL, "runner")
  _require_hex(runner["sha256"], "runner.sha256")
  if runner["sha256"] != _sha256_file(Path(__file__).resolve()):
    _fail("runner.sha256 does not match the committed t11_prefix_unit.py")
  docker = receipt["docker_command"]
  if type(docker) is not list or not all(type(item) is str for item in docker):
    _fail("docker_command must be a list of strings")
  _check_docker_command(docker)
  _require_int(receipt, "docker_rc", 0, "receipt")
  caches = _require_keys(receipt["caches"], frozenset({"root", "entries"}), "caches")
  _require_str(caches, "root", CACHE_REL, "caches")
  if caches["entries"] != list(CACHE_ENTRIES):
    _fail(f"caches.entries {caches['entries']!r} != {list(CACHE_ENTRIES)!r}")
  work = _require_keys(receipt["work"], WORK_KEYS, "work")
  _require_str(work, "root", TREE_ROOT, "work")
  _require_str(work, "manifest", MANIFEST_REL, "work")
  _require_hex(work["work_tree_digest_before"], "work.work_tree_digest_before")
  _require_hex(work["work_tree_digest_after"], "work.work_tree_digest_after")
  if work["work_tree_digest_before"] != work["work_tree_digest_after"] or work["work_tree_changed"] != []:
    _fail(f"materialized tree changed during the run: {work['work_tree_changed']!r}")
  inputs = _require_keys(receipt["inputs"], INPUT_KEYS, "inputs")
  for key, rel in (
    ("spec", SPEC_REL),
    ("instruction_helpers", HELPERS_REL),
    ("sources_lock", LOCK_REL),
    ("overlay", OVERLAY_REL),
    ("image_lock", IMAGE_LOCK_REL),
    ("patch", PATCH_REL),
  ):
    entry = inputs[key]
    _require_keys(
      entry, frozenset({"path", "sha256"} | INPUT_EXTRA_KEYS.get(key, frozenset())), f"inputs.{key}"
    )
    _require_str(entry, "path", rel, f"inputs.{key}")
    _require_hex(entry["sha256"], f"inputs.{key}.sha256")
    committed = REPO / rel
    if not committed.is_file():
      raise OSError(f"t11_prefix_unit: committed input missing: {committed}")
    if entry["sha256"] != _sha256_file(committed):
      _fail(f"inputs.{key} {rel} changed since the pair was produced")
  if inputs["patch"]["sha256"] != MUTANT_SHA256 or inputs["patch"]["name"] != MUTANT_NAME:
    _fail(f"inputs.patch is not the original {MUTANT_NAME} patch {MUTANT_SHA256}")
  image_lock = json.loads((REPO / IMAGE_LOCK_REL).read_text(encoding="utf-8"))
  if inputs["image_lock"]["tag"] != image_lock["tag"]:
    _fail("inputs.image_lock.tag is not the committed builder image")
  mutated = _require_keys(
    receipt["inputs"]["mutated_source"],
    frozenset({"work_path", "before_sha256", "after_sha256"}),
    "inputs.mutated_source",
  )
  _require_str(mutated, "work_path", MUTATED_WORK_PATH, "inputs.mutated_source")
  _require_hex(mutated["before_sha256"], "inputs.mutated_source.before_sha256")
  _require_hex(mutated["after_sha256"], "inputs.mutated_source.after_sha256")
  if mutated["before_sha256"] == mutated["after_sha256"]:
    _fail("the red stage did not change the mutated source")
  files = receipt["files"]
  if type(files) is not dict:
    _fail("files must be an object")
  for rel in files:
    _check_rel(rel)
    if rel == "receipt.json" or rel.startswith(f"{TREE_ROOT}/{WORK_SOURCE}/"):
      _fail(f"{rel!r} must not be pinned in files")
  pinned = _Pinned(root, files)
  pinned.check_all()
  for rel in SHARED_FILES:
    pinned.read(rel)
  if pinned.read("inside.sh") != _inside_script().encode("utf-8"):
    _fail("inside.sh is not the canonical two-stage script")
  if pinned.read("materialize.log") == b"":
    _fail("materialize.log is empty")
  # Materialized tree fence: the manifest pins the pristine tree; it must still be there.
  manifest = _load_json_strict(pinned.read(MANIFEST_REL), MANIFEST_REL)
  if (
    type(manifest) is not dict
    or manifest.get("schema") != MANIFEST_SCHEMA
    or manifest.get("lock") != LOCK_REL
  ):
    _fail("materialize manifest is not the committed lock's cn_materialize_manifest/v1 record")
  for entry in (f"{WORK_SOURCE}:{SPEC_WORK_PATH}", f"{WORK_SOURCE}:{HELPERS_WORK_PATH}"):
    if entry not in manifest.get("overlay_applied", []):
      _fail(f"materialize manifest does not overlay {entry}")
  tree = _tree_entries(root / TREE_ROOT, TREE_SKIP)
  digest = _tree_digest(tree)
  if digest != manifest.get("work_tree_digest") or digest != work["work_tree_digest_after"]:
    _fail("materialized tree digest no longer matches the manifest (tree altered after the run)")
  if tree.get(f"{WORK_SOURCE}/{MUTATED_WORK_PATH}") != mutated["before_sha256"]:
    _fail("materialized Decode.scala is not the recorded pristine source")
  if tree.get(f"{WORK_SOURCE}/{SPEC_WORK_PATH}") != inputs["spec"]["sha256"]:
    _fail("materialized spec is not the committed spec")
  if tree.get(f"{WORK_SOURCE}/{HELPERS_WORK_PATH}") != inputs["instruction_helpers"]["sha256"]:
    _fail("materialized instruction helpers are not the committed ones")
  # Patch binding: the mutated source must be exactly pristine + the ORIGINAL patch bytes.
  patch = pinned.read("sources/patch.sha256")
  sums = _parse_sha256sum(patch.decode("utf-8", errors="strict"), "sources/patch.sha256")
  if list(sums.values()) != [MUTANT_SHA256]:
    _fail(f"the patched Decode.scala was produced with {list(sums.values())!r}, not the original patch")
  before = pinned.read("sources/Decode.before.scala")
  after = pinned.read("sources/Decode.after.scala")
  restored = pinned.read("sources/Decode.restored.scala")
  if _sha256(before) != mutated["before_sha256"] or _sha256(after) != mutated["after_sha256"]:
    _fail("Decode.scala before/after copies do not match the recorded digests")
  if restored != before:
    _fail("Decode.scala was not restored to the pristine source after the red stage")
  if _apply_unified_diff(before, (REPO / PATCH_REL).read_bytes()) != after:
    _fail("Decode.scala after is not the pristine source plus the committed 0302 patch")
  # Stages.
  stages = receipt["stages"]
  if type(stages) is not dict or set(stages) != set(STAGES):
    _fail(f"stages must be exactly {list(STAGES)!r}")
  observations: dict[str, Any] = {}
  messages: dict[str, str] = {}
  for stage in STAGES:
    record = _require_keys(
      stages[stage], frozenset({"patched", "bazel_rc"}) | set(_stage_files(stage)), f"stages.{stage}"
    )
    _require_bool(record, "patched", stage == "red", f"stages.{stage}")
    _require_int(record, "bazel_rc", EXPECTED_RC[stage], f"stages.{stage}")
    for key, rel in _stage_files(stage).items():
      _require_str(record, key, rel, f"stages.{stage}")
      pinned.read(rel)
    _check_rc_file(pinned, record["rc_file"], record["bazel_rc"], f"{stage} bazel return code")
    console = pinned.plain(record["console_log"])
    _check_console_log(console, stage)
    started = pinned.text(record["started_utc"])
    finished = pinned.text(record["finished_utc"])
    if (
      re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z\n", started) is None
      or re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z\n", finished) is None
    ):
      _fail(f"{stage} timestamps are not UTC seconds")
    sources = _parse_sha256sum(pinned.text(record["sources_sha256"]), f"{stage} sources.sha256")
    expected_sources = {
      MUTATED_WORK_PATH: mutated["after_sha256"] if stage == "red" else mutated["before_sha256"],
      SPEC_WORK_PATH: inputs["spec"]["sha256"],
      HELPERS_WORK_PATH: inputs["instruction_helpers"]["sha256"],
    }
    if sources != expected_sources:
      _fail(f"{stage} sources.sha256 {sources!r} does not pin the {stage} sources {expected_sources!r}")
    junit_message = _check_junit(pinned.read(record["junit"]), stage)
    test_log = pinned.plain(record["test_log"])
    observations[stage] = _check_test_log(test_log, stage, junit_message)
    if pinned.read(record["observation"]) != (observations[stage][0] + "\n").encode("utf-8"):
      _fail(f"{stage} observation.json is not the single observation of its test log")
    console_observations = [
      line[len(OBS_PREFIX) + 1 :] for line in console.split("\n") if line.startswith(OBS_PREFIX + " ")
    ]
    if not console_observations or set(console_observations) != {observations[stage][0]}:
      _fail(f"{stage} console log does not carry the same single observation")
    obs = _load_json_strict(pinned.read(record["observation"]), f"{stage} observation")
    _check_observation(obs, stage)
    if stage == "red":
      match = re.fullmatch(
        rf"{re.escape(FOCUSED_ASSERTION)}: fire_mask=(?P<mask>[01]{{4}}) expected=(?P<expected>[01]{{4}}) "
        r"sel_ctx=(?P<ctx>\d+) sel_valid=(?P<sel>true|false) lanes_valid=(?P<valid>[01]{4}) "
        r"mul_lane=(?P<mullane>\d+) mul_fire=(?P<mulfire>true|false) "
        r"mul_mlu_valid=(?P<mulvalid>true|false) "
        r"mul_mlu_ready=(?P<mulready>true|false) mul_mlu_fire=(?P<mulfire2>true|false); "
        r"suffix lanes popped at the dispatch bundle without unit acceptance \(non-prefix issue\)"
        r"(?: \(W2_03_dispatch_prefix_spec\.scala:\d+\))?",
        junit_message,
      )
      if match is None:
        _fail(f"red JUnit failure is not the named {FOCUSED_ASSERTION} failure: {junit_message!r}")
      lanes = obs["lanes"]
      expectations = {
        "mask": obs["fire_mask"],
        "expected": EXPECTED_MASK["green"],
        "ctx": str(obs["sel_ctx"]),
        "sel": "true" if obs["sel_valid"] else "false",
        "valid": "".join("1" if lane["valid"] else "0" for lane in reversed(lanes)),
        "mullane": str(MUL_LANE),
        "mulfire": "true" if lanes[MUL_LANE]["fire"] else "false",
        "mulvalid": "true" if lanes[MUL_LANE]["mlu_valid"] else "false",
        "mulready": "true" if lanes[MUL_LANE]["mlu_ready"] else "false",
        "mulfire2": "true" if lanes[MUL_LANE]["mlu_fire"] else "false",
      }
      for key, value in expectations.items():
        if match.group(key) != value:
          _fail(f"red failure message {key}={match.group(key)!r} contradicts the observation {value!r}")
      messages[stage] = junit_message
      for key, expected in (
        ("apply_check_rc_file", 0),
        ("apply_rc_file", 0),
        ("applied_diff_rc_file", 1),
        ("unapply_check_rc_file", 0),
        ("unapply_rc_file", 0),
      ):
        _check_rc_file(pinned, record[key], expected, f"red {key}")
      applied = pinned.text(record["applied_diff"])
      if "--- /out/sources/Decode.before.scala" not in applied or f"+++ {MUTATED_WORK_PATH}" not in applied:
        _fail("red applied.patch is not the before/after diff of the mutated source")
  green_obs = _load_json_strict(pinned.read(stages["green"]["observation"]), "green observation")
  red_obs = _load_json_strict(pinned.read(stages["red"]["observation"]), "red observation")
  for i in range(LANE_COUNT):
    # owner_op_seq is that per-beat prefix popcount and legitimately differs between the
    # stages; only the payload and the owner must be the same offered bundle.
    for key in ("pc", "inst", "owner_slot"):
      if green_obs["lanes"][i][key] != red_obs["lanes"][i][key]:
        _fail(f"green and red did not observe the same offered bundle (lane {i} {key})")
  # Stage timestamps have one-second resolution and the red stage starts within
  # milliseconds of the green stage's finish, so equality is a valid sequential order.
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
        "fire_mask": EXPECTED_MASK["green"],
        "failure": None,
      },
      "red": {
        "patched": True,
        "bazel_rc": EXPECTED_RC["red"],
        "verdict": "RED",
        "fire_mask": EXPECTED_MASK["red"],
        "failure": FOCUSED_ASSERTION,
      },
    },
    "verdict": "RED_GREEN_PAIR",
    "receipt": {"path": str(receipt_path), "sha256": _sha256(raw)},
  }


def _check_docker_command(command: list[str]) -> None:
  def value(flag: str) -> list[str]:
    return [command[i + 1] for i, item in enumerate(command[:-1]) if item == flag]

  if command[:2] != ["docker", "run"] or "--rm" not in command or "--network=none" not in command:
    _fail("docker_command is not a `docker run --rm --network=none` invocation")
  if re.fullmatch(r"\d+:\d+", (value("--user") or [""])[0]) is None:
    _fail("docker_command does not run as the invoking uid:gid")
  if value("-e") != ["HOME=/tmp"]:
    _fail("docker_command must set HOME=/tmp")
  mounts = value("-v")
  expected = {":/bcache", ":/work", ":/out", ":/mutants:ro"}
  if {mount[mount.index(":") :] for mount in mounts} != expected or any(
    not mount[: mount.index(":")].startswith("/") for mount in mounts
  ):
    _fail(f"docker_command mounts {mounts!r} are not the offline cache, work, out and mutants mounts")
  if command[-4:] != [
    json.loads((REPO / IMAGE_LOCK_REL).read_text(encoding="utf-8"))["tag"],
    "bash",
    "-l",
    "/out/inside.sh",
  ]:
    _fail("docker_command does not execute inside.sh with bash -l in the committed builder image")
  for item in command:
    if item.startswith("--privileged") or item.startswith("--pid") or item.startswith("--network"):
      if item != "--network=none":
        _fail(f"docker_command carries a loosening flag {item!r}")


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
    result = verify_prefix_unit(args.out / "receipt.json")
  except (OSError, ValueError) as exc:
    print(f"UNVERIFIED {args.out / 'receipt.json'}: {exc}", file=sys.stderr)
    return 2
  print(json.dumps(result, indent=2, sort_keys=True))
  return 0


if __name__ == "__main__":
  raise SystemExit(main())
