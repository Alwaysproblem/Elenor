"""C041 old_fetch: the original 0303 unit receipt is revalidated from pinned evidence, never trusted."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[5]))

from hardware.coral_nexus.verification.unit.w2 import (
  old_fetch_unit as unit,
  t11_prefix_unit as t11,
)

PRISTINE_FETCH_MUX_REL = "hardware/coral_nexus/rtl/scalar/PerCtxFetchMux.scala"


def _obs(stage: str) -> dict[str, Any]:
  red = stage == "red"
  return {
    "schema": unit.OBS_SCHEMA,
    "spec": "W2_03_FetchEpochSpec",
    "pc": unit.PC_SAME,
    "old_word0": unit.OLD_WORD0,
    "lane0_valid": red,
    "lane0_addr": unit.PC_SAME if red else 0,
    "lane0_inst": unit.OLD_WORD0 if red else 0,
    "stale_rejected": 0 if red else 1,
  }


def _failure(obs: dict[str, Any], *, macro_prefix: str = "true was not false ") -> str:
  valid_text = "true" if obs["lane0_valid"] else "false"
  return (
    f"{macro_prefix}{unit.FOCUSED_ASSERTION}: stale same-PC response at pc=0x100 was accepted "
    f"(lane0_valid={valid_text} lane0_addr=0x{obs['lane0_addr']:x} "
    f"lane0_inst=0x{obs['lane0_inst']:x} stale_rejected={obs['stale_rejected']})"
  )


def _junit(stage: str, message: str) -> str:
  case = f'<testcase name="{unit.TEST_FILTER}" classname="{unit.SPEC_CLASS}" time="1.0">'
  if stage == "red":
    body = (
      f'{case}<failure message="{message}" '
      'type="class org.scalatest.exceptions.TestFailedException">'
      f"org.scalatest.exceptions.TestFailedException: {message}\n"
      "</failure></testcase>"
    )
  else:
    body = f"{case}</testcase>"
  failures = "1" if stage == "red" else "0"
  return (
    '<?xml version="1.0" encoding="UTF-8"?>\n'
    "<testsuites>"
    f'<testsuite name="{unit.SPEC_CLASS}" tests="1" failures="{failures}" errors="0">'
    "<properties>"
    '<property name="RULES_SCALA_ARGS_FILE" '
    'value="_main/hdl/chisel/src/coralnpu/w2_03_fetch_epoch_spec_scalatest.args"/>'
    "</properties>"
    f"{body}"
    "</testsuite></testsuites>\n"
  )


def _console(stage: str, obs_line: str) -> str:
  status = "FAILED" if stage == "red" else "PASSED"
  summary = "1 fails locally." if stage == "red" else "1 test passes."
  done = (
    "INFO: Build completed, 1 test FAILED, 6 total actions"
    if stage == "red"
    else "INFO: Build completed successfully, 6 total actions"
  )
  return (
    f"Analyzing: target {unit.TARGET} (0 packages loaded, 0 targets configured)\n"
    "INFO: Found 1 test target...\n"
    f"{unit.OBS_PREFIX} {obs_line}\n"
    f"{done}\n"
    f"{unit.TARGET} {status} in 1.2s\n"
    f"Executed 1 out of 1 test: {summary}\n"
  )


def _test_log(stage: str, obs_line: str, message: str) -> str:
  lines = [
    f"Executing tests from {unit.TARGET}",
    "Run starting. Expected test count is: 1",
    "W2_03_FetchEpochSpec:",
    f"{unit.OBS_PREFIX} {obs_line}",
  ]
  if stage == "red":
    lines.extend(
      [
        f"- {unit.TEST_FILTER} *** FAILED *** (120 milliseconds)",
        f"  {message} (W2_03_fetch_epoch_spec.scala:632)",
        "  org.scalatest.exceptions.TestFailedException:",
        "Tests: succeeded 0, failed 1, canceled 0, ignored 0, pending 0",
      ]
    )
  else:
    lines.extend(
      [
        f"- {unit.TEST_FILTER} (120 milliseconds)",
        "Tests: succeeded 1, failed 0, canceled 0, ignored 0, pending 0",
        "All tests passed.",
      ]
    )
  return "\n".join([*lines, "Total number of tests run: 1", ""]) + "\n"


@pytest.fixture
def receipt(tmp_path: Path) -> Path:
  """Synthetic receipt bundle using real pristine PerCtxFetchMux.scala + 0303 git apply."""
  out = tmp_path / "pair"
  out.mkdir()
  tree = out / unit.TREE_ROOT / unit.WORK_SOURCE
  fetch_mux = tree / unit.MUTATED_WORK_PATH
  fetch_mux.parent.mkdir(parents=True)
  before_bytes = (unit.REPO / PRISTINE_FETCH_MUX_REL).read_bytes()
  fetch_mux.write_bytes(before_bytes)
  spec_copy = tree / unit.SPEC_WORK_PATH
  spec_copy.parent.mkdir(parents=True, exist_ok=True)
  spec_copy.write_bytes((unit.REPO / unit.SPEC_REL).read_bytes())

  patch = unit.REPO / unit.PATCH_REL
  after_bytes = unit._apply_patch(before_bytes, patch.read_bytes())

  (out / "sources").mkdir()
  (out / "sources/patch.sha256").write_text(
    f"{t11._sha256_file(patch)}  /mutants/{unit.MUTANT_NAME}.patch\n", encoding="utf-8"
  )
  (out / "sources/PerCtxFetchMux.before.scala").write_bytes(before_bytes)
  (out / "sources/PerCtxFetchMux.after.scala").write_bytes(after_bytes)
  (out / "sources/PerCtxFetchMux.restored.scala").write_bytes(before_bytes)
  (out / "inside.sh").write_text(unit._inside_script(), encoding="utf-8")
  (out / "materialize.log").write_text("materialized synthetic tree\n", encoding="utf-8")
  (out / "runner.log").write_text("", encoding="utf-8")

  entries = t11._tree_entries(out / unit.TREE_ROOT, unit.TREE_SKIP)
  digest = t11._tree_digest(entries)
  (out / unit.MANIFEST_REL).write_text(
    json.dumps(
      {
        "schema": t11.MANIFEST_SCHEMA,
        "lock": unit.LOCK_REL,
        "overlay_applied": [
          f"{unit.WORK_SOURCE}:{unit.MUTATED_WORK_PATH}",
          f"{unit.WORK_SOURCE}:{unit.SPEC_WORK_PATH}",
        ],
        "patches_applied": [],
        "sources": {},
        "work_tree_digest": digest,
      }
    ),
    encoding="utf-8",
  )

  fence = unit._fence_inputs()
  before_sha = t11._sha256(before_bytes)
  after_sha = t11._sha256(after_bytes)
  for index, stage in enumerate(unit.STAGES):
    obs = _obs(stage)
    obs_line = json.dumps(obs)
    message = _failure(obs) if stage == "red" else ""
    (out / stage / "testlogs").mkdir(parents=True)
    (out / stage / "bazel.log").write_text(_console(stage, obs_line), encoding="utf-8")
    (out / stage / "bazel.rc").write_text(f"{unit.EXPECTED_RC[stage]}\n", encoding="utf-8")
    (out / stage / "started.utc").write_text(f"2026-12-01T00:00:0{index * 2}Z\n", encoding="utf-8")
    (out / stage / "finished.utc").write_text(
      f"2026-12-01T00:00:0{index * 2 + 1}Z\n", encoding="utf-8"
    )
    (out / stage / "sources.sha256").write_text(
      f"{after_sha if stage == 'red' else before_sha}  {unit.MUTATED_WORK_PATH}\n"
      f"{fence['spec']['sha256']}  {unit.SPEC_WORK_PATH}\n",
      encoding="utf-8",
    )
    (out / stage / "testlogs/test.log").write_text(
      _test_log(stage, obs_line, message), encoding="utf-8"
    )
    (out / stage / "testlogs/test.xml").write_text(_junit(stage, message), encoding="utf-8")
    (out / stage / "observation.json").write_text(obs_line + "\n", encoding="utf-8")

  (out / "red/apply-check.rc").write_text("0\n", encoding="utf-8")
  (out / "red/apply.rc").write_text("0\n", encoding="utf-8")
  (out / "red/apply.log").write_text("Applied patch cleanly\n", encoding="utf-8")
  diff = subprocess.run(
    [
      "diff",
      "-u",
      "--label",
      "/out/sources/PerCtxFetchMux.before.scala",
      "--label",
      unit.MUTATED_WORK_PATH,
      str(out / "sources/PerCtxFetchMux.before.scala"),
      str(out / "sources/PerCtxFetchMux.after.scala"),
    ],
    capture_output=True,
    text=True,
    check=False,
  )
  (out / "red/applied.patch").write_text(diff.stdout, encoding="utf-8")
  (out / "red/applied-diff.rc").write_text(f"{diff.returncode}\n", encoding="utf-8")
  (out / "red/unapply-check.rc").write_text("0\n", encoding="utf-8")
  (out / "red/unapply.rc").write_text("0\n", encoding="utf-8")
  (out / "red/unapply.log").write_text("Reversed patch cleanly\n", encoding="utf-8")
  (out / "red/restored.sha256").write_text(
    f"{before_sha}  {unit.MUTATED_WORK_PATH}\n{fence['spec']['sha256']}  {unit.SPEC_WORK_PATH}\n",
    encoding="utf-8",
  )

  stages = {
    stage: {
      "patched": stage == "red",
      "bazel_rc": unit.EXPECTED_RC[stage],
      **unit._stage_files(stage),
    }
    for stage in unit.STAGES
  }
  document = {
    "schema": unit.RECEIPT_SCHEMA,
    "case_id": unit.CASE_ID,
    "target": unit.TARGET,
    "spec_class": unit.SPEC_CLASS,
    "test_filter": unit.TEST_FILTER,
    "focused_assertion": unit.FOCUSED_ASSERTION,
    "observation_schema": unit.OBS_SCHEMA,
    "runner": {"path": unit.RUNNER_REL, "sha256": t11._sha256_file(unit.REPO / unit.RUNNER_REL)},
    "inputs": {
      **fence,
      "mutated_source": {
        "work_path": unit.MUTATED_WORK_PATH,
        "before_sha256": before_sha,
        "after_sha256": after_sha,
      },
    },
    "caches": {"root": unit.CACHE_REL, "entries": list(unit.CACHE_ENTRIES)},
    "test_command": list(unit.TEST_COMMAND),
    "docker_command": unit._docker_command(
      out,
      out / unit.TREE_ROOT,
      unit.REPO / unit.CACHE_REL,
      unit.REPO / Path(unit.PATCH_REL).parent,
      fence["image_lock"]["tag"],
    ),
    "docker_rc": 0,
    "work": {
      "root": unit.TREE_ROOT,
      "manifest": unit.MANIFEST_REL,
      "work_tree_digest_before": digest,
      "work_tree_digest_after": digest,
      "work_tree_changed": [],
    },
    "files": t11._pinned_files(out),
    "stages": stages,
    "started_utc": "2026-12-01T00:00:00Z",
    "finished_utc": "2026-12-01T00:00:04Z",
  }
  path = out / "receipt.json"
  path.write_text(json.dumps(document, indent=2, sort_keys=True) + "\n", encoding="utf-8")
  return path


def _rehash(receipt_path: Path) -> None:
  """Keep tampered files admissible by digest so the semantic verifier check must catch them."""
  document = json.loads(receipt_path.read_bytes())
  document["files"] = t11._pinned_files(receipt_path.parent)
  receipt_path.write_text(json.dumps(document, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def test_old_word0_matches_spec_line_words_formula() -> None:
  assert unit.OLD_WORD0 == 0x00028013 == 163859


def test_complete_pair_verifies_via_api_and_cli(
  receipt: Path, capsys: pytest.CaptureFixture[str]
) -> None:
  result = unit.verify_old_fetch_unit(receipt)
  assert result["schema"] == unit.VERIFY_SCHEMA
  assert result["complete"] is True
  assert result["case_id"] == "old_fetch"
  assert result["focused_assertion"] == unit.FOCUSED_ASSERTION
  assert result["mutant"] == {
    "name": unit.MUTANT_NAME,
    "path": unit.PATCH_REL,
    "sha256": unit.MUTANT_SHA256,
  }
  assert result["stages"]["green"]["verdict"] == "GREEN"
  assert result["stages"]["green"]["observation"]["lane0_valid"] is False
  assert result["stages"]["green"]["observation"]["stale_rejected"] == 1
  assert result["stages"]["red"]["verdict"] == "RED"
  assert result["stages"]["red"]["failure"] == unit.FOCUSED_ASSERTION
  assert result["stages"]["red"]["observation"]["lane0_valid"] is True
  assert result["stages"]["red"]["observation"]["lane0_addr"] == 0x100
  assert result["stages"]["red"]["observation"]["lane0_inst"] == unit.OLD_WORD0
  assert result["stages"]["red"]["observation"]["stale_rejected"] == 0
  assert result["verdict"] == "RED_GREEN_PAIR"

  rc = unit.main(["--verify", str(receipt)])
  captured = capsys.readouterr()
  assert rc == 0
  assert json.loads(captured.out) == result


def test_missing_receipt_raises_oserror(tmp_path: Path) -> None:
  with pytest.raises(OSError):
    unit.verify_old_fetch_unit(tmp_path / "absent/receipt.json")


@pytest.mark.parametrize(
  "defect",
  [
    "tampered_file",
    "swapped_stages",
    "stage_time_swapped",
    "wrong_patch_digest_file",
    "wrong_patch_digest_receipt",
    "after_not_pristine_plus_patch",
    "before_modified_outside_hunk_resealed",
    "missing_assertion_id",
    "contradictory_assertion_fields",
    "green_like_red_observation",
    "red_wrong_addr",
    "red_wrong_inst",
    "red_stale_incremented",
    "red_like_green_observation",
    "wrong_old_word0",
    "mutated_work_tree_left_dirty_disk",
    "mutated_work_tree_left_dirty_rehashed",
    "mutated_work_tree_left_dirty_manifest",
    "restored_copy_left_dirty",
    "cached_result",
    "skipped_test",
    "test_error",
    "second_testcase",
    "two_observations",
    "bool_as_int",
    "runner_substituted",
  ],
)
def test_adversarial_tampering_is_refused(
  receipt: Path, defect: str, capsys: pytest.CaptureFixture[str]
) -> None:
  root = receipt.parent
  green, red = root / "green", root / "red"
  if defect == "tampered_file":
    (green / "testlogs/test.log").write_text(
      (green / "testlogs/test.log").read_text(encoding="utf-8") + "edited\n", encoding="utf-8"
    )
  elif defect == "swapped_stages":
    for name in ("testlogs/test.log", "testlogs/test.xml", "observation.json"):
      first, second = green / name, red / name
      a, b = first.read_bytes(), second.read_bytes()
      first.write_bytes(b)
      second.write_bytes(a)
    _rehash(receipt)
  elif defect == "stage_time_swapped":
    (green / "started.utc").write_text("2026-12-01T00:00:08Z\n", encoding="utf-8")
    (green / "finished.utc").write_text("2026-12-01T00:00:09Z\n", encoding="utf-8")
    _rehash(receipt)
  elif defect == "wrong_patch_digest_file":
    (root / "sources/patch.sha256").write_text(
      f"{t11._sha256_file(unit.REPO / unit.SPEC_REL)}  /mutants/other.patch\n", encoding="utf-8"
    )
    _rehash(receipt)
  elif defect == "wrong_patch_digest_receipt":
    document = json.loads(receipt.read_bytes())
    document["inputs"]["patch"]["sha256"] = "0" * 64
    receipt.write_text(json.dumps(document, indent=2, sort_keys=True) + "\n", encoding="utf-8")
  elif defect == "after_not_pristine_plus_patch":
    path = root / "sources/PerCtxFetchMux.after.scala"
    path.write_text(path.read_text(encoding="utf-8") + "\n// extra hand edit\n", encoding="utf-8")
    after_sha = t11._sha256_file(path)
    spec_sha = t11._sha256_file(unit.REPO / unit.SPEC_REL)
    (red / "sources.sha256").write_text(
      f"{after_sha}  {unit.MUTATED_WORK_PATH}\n{spec_sha}  {unit.SPEC_WORK_PATH}\n",
      encoding="utf-8",
    )
    document = json.loads(receipt.read_bytes())
    document["inputs"]["mutated_source"]["after_sha256"] = after_sha
    receipt.write_text(json.dumps(document, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    _rehash(receipt)
  elif defect == "before_modified_outside_hunk_resealed":
    altered_before = (
      (root / "sources/PerCtxFetchMux.before.scala").read_bytes()
      + b"\n// extra edit outside 0303 hunk present in both stages\n"
    )
    altered_after = unit._apply_patch(altered_before, (unit.REPO / unit.PATCH_REL).read_bytes())
    before_sha = t11._sha256(altered_before)
    after_sha = t11._sha256(altered_after)
    spec_sha = t11._sha256_file(unit.REPO / unit.SPEC_REL)
    (root / unit.TREE_ROOT / unit.WORK_SOURCE / unit.MUTATED_WORK_PATH).write_bytes(altered_before)
    (root / "sources/PerCtxFetchMux.before.scala").write_bytes(altered_before)
    (root / "sources/PerCtxFetchMux.after.scala").write_bytes(altered_after)
    (root / "sources/PerCtxFetchMux.restored.scala").write_bytes(altered_before)
    (green / "sources.sha256").write_text(
      f"{before_sha}  {unit.MUTATED_WORK_PATH}\n{spec_sha}  {unit.SPEC_WORK_PATH}\n",
      encoding="utf-8",
    )
    (red / "sources.sha256").write_text(
      f"{after_sha}  {unit.MUTATED_WORK_PATH}\n{spec_sha}  {unit.SPEC_WORK_PATH}\n",
      encoding="utf-8",
    )
    (red / "restored.sha256").write_text(
      f"{before_sha}  {unit.MUTATED_WORK_PATH}\n{spec_sha}  {unit.SPEC_WORK_PATH}\n",
      encoding="utf-8",
    )
    diff = subprocess.run(
      [
        "diff",
        "-u",
        "--label",
        "/out/sources/PerCtxFetchMux.before.scala",
        "--label",
        unit.MUTATED_WORK_PATH,
        str(root / "sources/PerCtxFetchMux.before.scala"),
        str(root / "sources/PerCtxFetchMux.after.scala"),
      ],
      capture_output=True,
      text=True,
      check=False,
    )
    (red / "applied.patch").write_text(diff.stdout, encoding="utf-8")
    (red / "applied-diff.rc").write_text(f"{diff.returncode}\n", encoding="utf-8")
    altered_digest = t11._tree_digest(t11._tree_entries(root / unit.TREE_ROOT, unit.TREE_SKIP))
    manifest = json.loads((root / unit.MANIFEST_REL).read_bytes())
    manifest["work_tree_digest"] = altered_digest
    (root / unit.MANIFEST_REL).write_text(json.dumps(manifest), encoding="utf-8")
    document = json.loads(receipt.read_bytes())
    document["inputs"]["mutated_source"]["before_sha256"] = before_sha
    document["inputs"]["mutated_source"]["after_sha256"] = after_sha
    document["work"]["work_tree_digest_before"] = altered_digest
    document["work"]["work_tree_digest_after"] = altered_digest
    receipt.write_text(json.dumps(document, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    _rehash(receipt)
  elif defect == "missing_assertion_id":
    obs_line = json.dumps(_obs("red"))
    message = "Expected value: '0', Observed value: '1' (generic failure without assertion ID)"
    (red / "testlogs/test.log").write_text(_test_log("red", obs_line, message), encoding="utf-8")
    (red / "testlogs/test.xml").write_text(_junit("red", message), encoding="utf-8")
    _rehash(receipt)
  elif defect == "contradictory_assertion_fields":
    obs = _obs("red")
    obs_line = json.dumps(obs)
    wrong_msg_obs = {**obs, "lane0_inst": 0xDEADBEEF}
    message = _failure(wrong_msg_obs)
    (red / "testlogs/test.log").write_text(_test_log("red", obs_line, message), encoding="utf-8")
    (red / "testlogs/test.xml").write_text(_junit("red", message), encoding="utf-8")
    _rehash(receipt)
  elif defect in (
    "green_like_red_observation",
    "red_wrong_addr",
    "red_wrong_inst",
    "red_stale_incremented",
  ):
    obs = _obs("red")
    if defect == "green_like_red_observation":
      obs["lane0_valid"] = False
      obs["stale_rejected"] = 1
    elif defect == "red_wrong_addr":
      obs["lane0_addr"] = 0x300
    elif defect == "red_wrong_inst":
      obs["lane0_inst"] = 0x00000013
    else:
      obs["stale_rejected"] = 1
    obs_line = json.dumps(obs)
    message = _failure(obs)
    (red / "observation.json").write_text(obs_line + "\n", encoding="utf-8")
    (red / "testlogs/test.log").write_text(_test_log("red", obs_line, message), encoding="utf-8")
    (red / "testlogs/test.xml").write_text(_junit("red", message), encoding="utf-8")
    (red / "bazel.log").write_text(_console("red", obs_line), encoding="utf-8")
    _rehash(receipt)
  elif defect == "red_like_green_observation":
    obs = _obs("green")
    obs["lane0_valid"] = True
    obs_line = json.dumps(obs)
    (green / "observation.json").write_text(obs_line + "\n", encoding="utf-8")
    (green / "testlogs/test.log").write_text(_test_log("green", obs_line, ""), encoding="utf-8")
    (green / "bazel.log").write_text(_console("green", obs_line), encoding="utf-8")
    _rehash(receipt)
  elif defect == "wrong_old_word0":
    for stage in unit.STAGES:
      obs = _obs(stage)
      obs["old_word0"] = 0x00A00013
      if stage == "red":
        obs["lane0_inst"] = 0x00A00013
      obs_line = json.dumps(obs)
      message = _failure(obs) if stage == "red" else ""
      (root / stage / "observation.json").write_text(obs_line + "\n", encoding="utf-8")
      (root / stage / "testlogs/test.log").write_text(
        _test_log(stage, obs_line, message), encoding="utf-8"
      )
      (root / stage / "testlogs/test.xml").write_text(_junit(stage, message), encoding="utf-8")
      (root / stage / "bazel.log").write_text(_console(stage, obs_line), encoding="utf-8")
    _rehash(receipt)
  elif defect == "mutated_work_tree_left_dirty_disk":
    (root / unit.TREE_ROOT / unit.WORK_SOURCE / unit.MUTATED_WORK_PATH).write_bytes(
      (root / "sources/PerCtxFetchMux.after.scala").read_bytes()
    )
  elif defect == "mutated_work_tree_left_dirty_rehashed":
    (root / unit.TREE_ROOT / unit.WORK_SOURCE / unit.MUTATED_WORK_PATH).write_bytes(
      (root / "sources/PerCtxFetchMux.after.scala").read_bytes()
    )
    dirty_entries = t11._tree_entries(root / unit.TREE_ROOT, unit.TREE_SKIP)
    dirty_digest = t11._tree_digest(dirty_entries)
    manifest = json.loads((root / unit.MANIFEST_REL).read_bytes())
    manifest["work_tree_digest"] = dirty_digest
    (root / unit.MANIFEST_REL).write_text(json.dumps(manifest), encoding="utf-8")
    document = json.loads(receipt.read_bytes())
    document["work"]["work_tree_digest_before"] = dirty_digest
    document["work"]["work_tree_digest_after"] = dirty_digest
    receipt.write_text(json.dumps(document, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    _rehash(receipt)
  elif defect == "mutated_work_tree_left_dirty_manifest":
    document = json.loads(receipt.read_bytes())
    document["work"]["work_tree_changed"] = [f"{unit.WORK_SOURCE}/{unit.MUTATED_WORK_PATH}"]
    receipt.write_text(json.dumps(document, indent=2, sort_keys=True) + "\n", encoding="utf-8")
  elif defect == "restored_copy_left_dirty":
    (root / "sources/PerCtxFetchMux.restored.scala").write_bytes(
      (root / "sources/PerCtxFetchMux.after.scala").read_bytes()
    )
    _rehash(receipt)
  elif defect == "cached_result":
    log = green / "bazel.log"
    log.write_text(
      log.read_text(encoding="utf-8").replace("PASSED in 1.2s", "PASSED in 1.2s (cached)"),
      encoding="utf-8",
    )
    _rehash(receipt)
  elif defect == "skipped_test":
    path = green / "testlogs/test.xml"
    path.write_text(
      path.read_text(encoding="utf-8").replace("</testcase>", "<skipped></skipped></testcase>"),
      encoding="utf-8",
    )
    _rehash(receipt)
  elif defect == "test_error":
    path = red / "testlogs/test.xml"
    path.write_text(
      path.read_text(encoding="utf-8").replace("</testcase>", "<error></error></testcase>"),
      encoding="utf-8",
    )
    _rehash(receipt)
  elif defect == "second_testcase":
    path = green / "testlogs/test.xml"
    path.write_text(
      path.read_text(encoding="utf-8").replace(
        "</testcase>", f'</testcase><testcase name="other" classname="{unit.SPEC_CLASS}"/>'
      ),
      encoding="utf-8",
    )
    _rehash(receipt)
  elif defect == "two_observations":
    log = green / "testlogs/test.log"
    log.write_text(
      log.read_text(encoding="utf-8") + f"{unit.OBS_PREFIX} {json.dumps(_obs('green'))}\n",
      encoding="utf-8",
    )
    _rehash(receipt)
  elif defect == "bool_as_int":
    document = json.loads(receipt.read_bytes())
    document["stages"]["green"]["bazel_rc"] = False
    receipt.write_text(json.dumps(document, indent=2, sort_keys=True) + "\n", encoding="utf-8")
  else:
    assert defect == "runner_substituted"
    document = json.loads(receipt.read_bytes())
    document["runner"]["sha256"] = "0" * 64
    receipt.write_text(json.dumps(document, indent=2, sort_keys=True) + "\n", encoding="utf-8")

  with pytest.raises((ValueError, OSError)) as exc_info:
    unit.verify_old_fetch_unit(receipt)
  if defect == "before_modified_outside_hunk_resealed":
    assert "PerCtxFetchMux.scala before copy is not the committed" in str(exc_info.value)
  assert unit.main(["--verify", str(receipt)]) == 2
  capsys.readouterr()
