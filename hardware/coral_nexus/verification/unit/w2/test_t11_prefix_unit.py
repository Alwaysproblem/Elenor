"""C041/T-11: the original 0302 unit receipt is revalidated from its pinned evidence, never trusted.

A synthetic but digest-consistent RED/GREEN pair is built from the committed spec, the committed
patch and the pristine Decode.scala of the sources lock. Every test then breaks exactly one thing.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest

from hardware.coral_nexus.verification.unit.w2 import t11_prefix_unit as unit


def _obs(stage: str) -> dict[str, Any]:
  mask = unit.EXPECTED_MASK[stage]
  fires = [c == "1" for c in mask[::-1]]  # lane0..lane3
  lanes = []
  for i, fire in enumerate(fires):
    lanes.append(
      {
        "lane": i,
        "valid": True,
        "fire": fire,
        "pc": unit.BUNDLE_BASE + 4 * i,
        "inst": unit.BUNDLE_WORDS[i],
        "op_seq": sum(fires[:i]),
        "owner_slot": 0,
        "alu_valid": fire and i != unit.MUL_LANE,
        "mlu_valid": False,
        "mlu_ready": False,
        "mlu_fire": False,
      }
    )
  return {
    "schema": unit.OBS_SCHEMA,
    "spec": "W2_03_DispatchPrefixSpec",
    "beat": 5,
    "sel_valid": True,
    "sel_ctx": 0,
    "fire_mask": mask,
    "mask_order": unit.MASK_ORDER,
    "lanes": lanes,
  }


def _flag(value: object) -> str:
  return "true" if value else "false"


def _failure(obs: dict[str, Any]) -> str:
  mul = obs["lanes"][unit.MUL_LANE]
  flag = _flag
  return (
    f"{unit.FOCUSED_ASSERTION}: fire_mask={obs['fire_mask']} expected={unit.EXPECTED_MASK['green']} "
    f"sel_ctx={obs['sel_ctx']} sel_valid={flag(obs['sel_valid'])} "
    f"lanes_valid={''.join('1' if lane['valid'] else '0' for lane in obs['lanes'][::-1])} "
    f"mul_lane={unit.MUL_LANE} mul_fire={flag(mul['fire'])} mul_mlu_valid={flag(mul['mlu_valid'])} "
    f"mul_mlu_ready={flag(mul['mlu_ready'])} mul_mlu_fire={flag(mul['mlu_fire'])}; "
    "suffix lanes popped at the dispatch bundle without unit acceptance (non-prefix issue)"
  )


def _junit(stage: str, message: str) -> str:
  case = f'<testcase name="{unit.TEST_FILTER}" classname="{unit.SPEC_CLASS}" time="1.0">'
  failure = (
    ""
    if stage == "green"
    else '<failure type="class org.scalatest.exceptions.TestFailedException" '
    f'message="{message}"></failure>'
  )
  body = case + failure + "\n</testcase>"
  return (
    '<?xml version="1.0" encoding="UTF-8" ?>\n<testsuites>\n<testsuite errors="0" '
    f'failures="{1 if stage == "red" else 0}" hostname="unknown" name="{unit.SPEC_CLASS}" tests="1" '
    'time="1.0" timestamp="2026-11-30T00:00:00">\n<properties>\n<property name="RULES_SCALA_ARGS_FILE" '
    'value="_main/hdl/chisel/src/coralnpu/w2_03_dispatch_prefix_spec_scalatest.args">\n</property>\n'
    f"</properties>\n{body}\n<system-out><![CDATA[]]></system-out>\n<system-err><![CDATA[]]></system-err>\n"
    "</testsuite>\n</testsuites>\n"
  )


def _console(stage: str, obs_line: str) -> str:
  status = "FAILED" if stage == "red" else "PASSED"
  summary = "1 fails locally." if stage == "red" else "1 test passes."
  completion = (
    "INFO: Build completed, 1 test FAILED, 1 total actions"
    if stage == "red"
    else "INFO: Build completed successfully, 1 total actions"
  )
  return (
    f"Analyzing: target {unit.TARGET} (1 packages loaded, 1 targets configured).\n"
    "INFO: Found 1 test target...\n"
    f"{unit.OBS_PREFIX} {obs_line}\n{unit.TARGET}   {status} in 1.2s\n\n"
    f"Executed 1 out of 1 test: {summary}\n{completion}\n"
  )


def _test_log(stage: str, obs_line: str, message: str) -> str:
  lines = [
    'exec ${PAGER:-/usr/bin/less} "$0" || exit 1',
    f"Executing tests from {unit.TARGET}",
    "\x1b[36mRun starting. Expected test count is: 1\x1b[0m",
    f"{unit.OBS_PREFIX} {obs_line}",
  ]
  if stage == "red":
    lines += [
      f"- {unit.TEST_FILTER} *** FAILED *** (1 second)",
      f"  {message}",
      "  org.scalatest.exceptions.TestFailedException:",
      "Tests: succeeded 0, failed 1, canceled 0, ignored 0, pending 0",
    ]
  else:
    lines += [
      f"- {unit.TEST_FILTER} (1 second)",
      "All tests passed.",
      "Tests: succeeded 1, failed 0, canceled 0, ignored 0, pending 0",
    ]
  return "\n".join([*lines, "Total number of tests run: 1", ""]) + "\n"


@pytest.fixture(scope="module")
def production_decode(tmp_path_factory: pytest.TempPathFactory) -> bytes:
  """Use the actual pinned, overlaid W2 source; never maintain a second copy of Decode.scala."""
  import sys

  work = tmp_path_factory.mktemp("t11-input") / "work"
  subprocess.run(
    [
      sys.executable,
      str(unit.H / "scripts/lib/sources_tool.py"),
      "materialize",
      "--lock",
      str(unit.REPO / unit.LOCK_REL),
      "--sources",
      "coralnpu",
      "--out",
      str(work),
    ],
    check=True,
    capture_output=True,
  )
  return (work / unit.WORK_SOURCE / unit.MUTATED_WORK_PATH).read_bytes()


@pytest.fixture
def receipt(tmp_path: Path, production_decode: bytes) -> Path:
  """Synthetic logs for rejection tests; not physical evidence for the gate."""
  out = tmp_path / "pair"
  out.mkdir()
  tree = out / unit.TREE_ROOT / unit.WORK_SOURCE
  decode = tree / unit.MUTATED_WORK_PATH
  decode.parent.mkdir(parents=True)
  decode.write_bytes(production_decode)
  for rel in (unit.SPEC_WORK_PATH, unit.HELPERS_WORK_PATH):
    (tree / rel).parent.mkdir(parents=True, exist_ok=True)
    committed = unit.REPO / (unit.SPEC_REL if rel == unit.SPEC_WORK_PATH else unit.HELPERS_REL)
    (tree / rel).write_bytes(committed.read_bytes())
  patch = unit.REPO / unit.PATCH_REL
  (out / "sources").mkdir()
  (out / "sources/patch.sha256").write_text(
    f"{unit._sha256_file(patch)}  /mutants/{unit.MUTANT_NAME}.patch\n"
  )
  (out / "sources/Decode.before.scala").write_bytes(decode.read_bytes())
  # cn unit places this scratch tree under the live checkout. Match the real runner:
  # git must not discover the outer repository and silently skip subdirectory paths.
  patch_env = {**os.environ, "GIT_CEILING_DIRECTORIES": str(tree.parent.resolve())}
  subprocess.run(["git", "apply", "--whitespace=nowarn", str(patch)], cwd=tree, env=patch_env, check=True)
  (out / "sources/Decode.after.scala").write_bytes(decode.read_bytes())
  subprocess.run(
    ["git", "apply", "-R", "--whitespace=nowarn", str(patch)], cwd=tree, env=patch_env, check=True
  )
  (out / "sources/Decode.restored.scala").write_bytes(decode.read_bytes())
  (out / "inside.sh").write_text(unit._inside_script(), encoding="utf-8")
  (out / "materialize.log").write_text("materialized synthetic tree\n")
  (out / "runner.log").write_text("")
  entries = unit._tree_entries(out / unit.TREE_ROOT, unit.TREE_SKIP)
  digest = unit._tree_digest(entries)
  (out / unit.MANIFEST_REL).write_text(
    json.dumps(
      {
        "schema": unit.MANIFEST_SCHEMA,
        "lock": unit.LOCK_REL,
        "overlay_applied": [
          f"{unit.WORK_SOURCE}:{unit.SPEC_WORK_PATH}",
          f"{unit.WORK_SOURCE}:{unit.HELPERS_WORK_PATH}",
        ],
        "patches_applied": [],
        "sources": {},
        "work_tree_digest": digest,
      }
    )
  )
  fence = unit._fence_inputs()
  messages: dict[str, str] = {}
  for index, stage in enumerate(unit.STAGES):
    obs = _obs(stage)
    obs_line = json.dumps(obs)
    message = _failure(obs) if stage == "red" else ""
    messages[stage] = message
    (out / stage / "testlogs").mkdir(parents=True)
    (out / stage / "bazel.log").write_text(_console(stage, obs_line))
    (out / stage / "bazel.rc").write_text(f"{unit.EXPECTED_RC[stage]}\n")
    (out / stage / "started.utc").write_text(f"2026-11-30T00:00:0{index * 2}Z\n")
    (out / stage / "finished.utc").write_text(f"2026-11-30T00:00:0{index * 2 + 1}Z\n")
    (out / stage / "sources.sha256").write_text(
      "".join(
        f"{value}  {key}\n"
        for key, value in {
          unit.MUTATED_WORK_PATH: unit._sha256_file(
            out / "sources" / ("Decode.after.scala" if stage == "red" else "Decode.before.scala")
          ),
          unit.SPEC_WORK_PATH: fence["spec"]["sha256"],
          unit.HELPERS_WORK_PATH: fence["instruction_helpers"]["sha256"],
        }.items()
      )
    )
    (out / stage / "testlogs/test.log").write_text(_test_log(stage, obs_line, message))
    (out / stage / "testlogs/test.xml").write_text(_junit(stage, message))
    (out / stage / "observation.json").write_text(obs_line + "\n")
  (out / "red/apply-check.rc").write_text("0\n")
  (out / "red/apply.rc").write_text("0\n")
  (out / "red/apply.log").write_text("Applied patch cleanly\n")
  diff = subprocess.run(
    [
      "diff",
      "-u",
      "--label",
      "/out/sources/Decode.before.scala",
      "--label",
      unit.MUTATED_WORK_PATH,
      str(out / "sources/Decode.before.scala"),
      str(out / "sources/Decode.after.scala"),
    ],
    capture_output=True,
    text=True,
    check=False,
  )
  assert diff.returncode == 1
  (out / "red/applied.patch").write_text(diff.stdout)
  (out / "red/applied-diff.rc").write_text("1\n")
  (out / "red/unapply-check.rc").write_text("0\n")
  (out / "red/unapply.rc").write_text("0\n")
  (out / "red/unapply.log").write_text("Reversed patch cleanly\n")
  (out / "red/restored.sha256").write_text("restored\n")
  stages = {}
  for stage in unit.STAGES:
    rc_file = out / stage / "bazel.rc"
    stages[stage] = {
      "patched": stage == "red",
      "bazel_rc": int(rc_file.read_text()),
      **unit._stage_files(stage),
    }
  image = json.loads((unit.REPO / unit.IMAGE_LOCK_REL).read_text())["tag"]
  document = {
    "schema": unit.RECEIPT_SCHEMA,
    "case_id": unit.CASE_ID,
    "target": unit.TARGET,
    "spec_class": unit.SPEC_CLASS,
    "test_filter": unit.TEST_FILTER,
    "focused_assertion": unit.FOCUSED_ASSERTION,
    "observation_schema": unit.OBS_SCHEMA,
    "runner": {"path": unit.RUNNER_REL, "sha256": unit._sha256_file(Path(unit.__file__))},
    "inputs": {
      **fence,
      "mutated_source": {
        "work_path": unit.MUTATED_WORK_PATH,
        "before_sha256": unit._sha256_file(out / "sources/Decode.before.scala"),
        "after_sha256": unit._sha256_file(out / "sources/Decode.after.scala"),
      },
    },
    "caches": {"root": unit.CACHE_REL, "entries": list(unit.CACHE_ENTRIES)},
    "test_command": list(unit.TEST_COMMAND),
    "docker_command": unit._docker_command(
      out, out / unit.TREE_ROOT, unit.REPO / unit.CACHE_REL, unit.REPO / Path(unit.PATCH_REL).parent, image
    ),
    "docker_rc": 0,
    "work": {
      "root": unit.TREE_ROOT,
      "manifest": unit.MANIFEST_REL,
      "work_tree_digest_before": digest,
      "work_tree_digest_after": digest,
      "work_tree_changed": [],
    },
    "files": unit._pinned_files(out),
    "stages": stages,
    "started_utc": "2026-11-30T00:00:00Z",
    "finished_utc": "2026-11-30T00:00:09Z",
  }
  path = out / "receipt.json"
  path.write_text(json.dumps(document, indent=2, sort_keys=True) + "\n")
  return path


def _rehash(receipt: Path) -> None:
  """Keep a tampered file admissible by its digest record, so the semantic check must catch it."""
  document = json.loads(receipt.read_bytes())
  document["files"] = unit._pinned_files(receipt.parent)
  receipt.write_text(json.dumps(document, indent=2, sort_keys=True) + "\n")


def test_complete_pair_is_the_original_0302_red_against_the_clean_green(receipt: Path) -> None:
  result = unit.verify_prefix_unit(receipt)
  assert result["verdict"] == "RED_GREEN_PAIR"
  assert (result["stages"]["green"]["fire_mask"], result["stages"]["red"]["fire_mask"]) == ("0011", "1111")
  assert result["mutant"] == {
    "name": "0302-nonprefix-dispatch",
    "path": unit.PATCH_REL,
    "sha256": unit.MUTANT_SHA256,
  }


def test_missing_receipt_is_absent_evidence(tmp_path: Path) -> None:
  with pytest.raises(OSError):
    unit.verify_prefix_unit(tmp_path / "absent/receipt.json")


@pytest.mark.parametrize(
  "defect",
  [
    "tampered_file",
    "swapped_stages",
    "generic_failure",
    "wrong_mask",
    "unit_ready",
    "two_observations",
    "cached_result",
    "skipped_test",
    "second_testcase",
    "test_error",
    "wrong_patch",
    "after_not_pristine_plus_patch",
    "tree_altered",
    "stage_time_swapped",
    "extra_key",
    "bool_as_int",
    "runner_substituted",
    "peer_bundle",
  ],
)
def test_incomplete_or_foreign_pair_is_refused(receipt: Path, defect: str) -> None:
  root = receipt.parent
  green, red = root / "green", root / "red"
  if defect == "tampered_file":
    (green / "testlogs/test.log").write_text((green / "testlogs/test.log").read_text() + "edited\n")
  elif defect == "swapped_stages":
    for name in ("testlogs/test.log", "testlogs/test.xml", "observation.json"):
      first, second = green / name, red / name
      a, b = first.read_bytes(), second.read_bytes()
      first.write_bytes(b)
      second.write_bytes(a)
    _rehash(receipt)
  elif defect == "generic_failure":
    message = "some other assertion failed"
    (red / "testlogs/test.log").write_text(_test_log("red", json.dumps(_obs("red")), message))
    (red / "testlogs/test.xml").write_text(_junit("red", message))
    _rehash(receipt)
  elif defect == "wrong_mask":
    obs = _obs("green")
    obs["lanes"][2]["fire"] = True
    obs["fire_mask"] = "0111"
    obs["lanes"][3]["op_seq"] = 3
    (green / "observation.json").write_text(json.dumps(obs) + "\n")
    (green / "testlogs/test.log").write_text(_test_log("green", json.dumps(obs), ""))
    (green / "bazel.log").write_text(_console("green", json.dumps(obs)))
    _rehash(receipt)
  elif defect == "unit_ready":
    obs = _obs("red")
    obs["lanes"][2]["mlu_ready"] = True
    (red / "observation.json").write_text(json.dumps(obs) + "\n")
    (red / "testlogs/test.log").write_text(_test_log("red", json.dumps(obs), _failure(obs)))
    (red / "testlogs/test.xml").write_text(_junit("red", _failure(obs)))
    (red / "bazel.log").write_text(_console("red", json.dumps(obs)))
    _rehash(receipt)
  elif defect == "two_observations":
    log = green / "testlogs/test.log"
    log.write_text(log.read_text() + f"{unit.OBS_PREFIX} {json.dumps(_obs('green'))}\n")
    _rehash(receipt)
  elif defect == "cached_result":
    log = green / "bazel.log"
    log.write_text(log.read_text().replace("PASSED in 1.2s", "PASSED in 1.2s (cached)"))
    _rehash(receipt)
  elif defect == "skipped_test":
    path = green / "testlogs/test.xml"
    path.write_text(path.read_text().replace("</testcase>", "<skipped></skipped></testcase>"))
    _rehash(receipt)
  elif defect == "second_testcase":
    path = green / "testlogs/test.xml"
    path.write_text(
      path.read_text().replace(
        "</testcase>", f'</testcase><testcase name="other" classname="{unit.SPEC_CLASS}"/>'
      )
    )
    _rehash(receipt)
  elif defect == "test_error":
    path = red / "testlogs/test.xml"
    path.write_text(path.read_text().replace("</testcase>", "<error></error></testcase>"))
    _rehash(receipt)
  elif defect == "wrong_patch":
    (root / "sources/patch.sha256").write_text(
      f"{unit._sha256_file(unit.REPO / unit.SPEC_REL)}  /mutants/other.patch\n"
    )
    _rehash(receipt)
  elif defect == "after_not_pristine_plus_patch":
    path = root / "sources/Decode.after.scala"
    path.write_text(path.read_text() + "\n// an extra hand edit\n")
    document = json.loads(receipt.read_bytes())
    document["inputs"]["mutated_source"]["after_sha256"] = unit._sha256_file(path)
    receipt.write_text(json.dumps(document, indent=2, sort_keys=True) + "\n")
    _rehash(receipt)
  elif defect == "tree_altered":
    (root / unit.TREE_ROOT / unit.WORK_SOURCE / unit.MUTATED_WORK_PATH).write_text("class Gone\n")
  elif defect == "stage_time_swapped":
    (green / "started.utc").write_text("2026-11-30T00:00:08Z\n")
    (green / "finished.utc").write_text("2026-11-30T00:00:09Z\n")
    _rehash(receipt)
  elif defect == "extra_key":
    document = json.loads(receipt.read_bytes())
    document["note"] = "extra"
    receipt.write_text(json.dumps(document, indent=2, sort_keys=True) + "\n")
  elif defect == "bool_as_int":
    document = json.loads(receipt.read_bytes())
    document["stages"]["green"]["bazel_rc"] = False
    receipt.write_text(json.dumps(document, indent=2, sort_keys=True) + "\n")
  elif defect == "runner_substituted":
    document = json.loads(receipt.read_bytes())
    document["runner"]["sha256"] = "0" * 64
    receipt.write_text(json.dumps(document, indent=2, sort_keys=True) + "\n")
  else:
    obs = _obs("red")
    obs["lanes"][3]["inst"] ^= 1
    (red / "observation.json").write_text(json.dumps(obs) + "\n")
    (red / "testlogs/test.log").write_text(_test_log("red", json.dumps(obs), _failure(obs)))
    (red / "testlogs/test.xml").write_text(_junit("red", _failure(obs)))
    (red / "bazel.log").write_text(_console("red", json.dumps(obs)))
    _rehash(receipt)
  with pytest.raises((ValueError, OSError)):
    unit.verify_prefix_unit(receipt)
