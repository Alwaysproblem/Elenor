"""C040b acceptance: the patched Core issues the Nexus scalar-helper carriers through io.nexus.

Focused entry for `w2_04_helper_issue_spec` only (it does not execute C026, C027 or C028).
Per attempt: the generated Scala consumer of the helper CSR addresses is checked first (a
missing or stale consumer fails closed), then one work root is materialized, then — inside
the locked builder — RED mutations before the GREEN spec, then the Core, CoreAxi and
CoreTlul elaborations. A mutation counts only as a ScalaTest behavioral failure of the test
it targets; a build failure, a timeout or the target's pass record in the red log is not a
kill.

The runner is idempotent against integration order. The C040b overlay files are copied into
the work root when the materialized tree lacks them and must be byte-identical when it
already carries them, and `w2/0405-helper-csr-export.patch` is applied only when the series
has not applied it yet. Retain --basetemp under a fresh card attempt.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

import pytest

W2 = Path(__file__).resolve().parent
REPO = W2.parents[4]
H = REPO / "hardware/coral_nexus"
sys.path.insert(0, str(W2))

import c040b_helper_params as helper_params  # noqa: E402

CACHE = REPO / "out/coral_nexus/cache/w2_bazel"
PREFIX = "//hdl/chisel/src/coralnpu:"
TARGET = "w2_04_helper_issue_spec"
# The bare Core, the legacy CoreAxi wrapper (helper carriers tie off to RSP_FAULT) and the
# CoreTlul wrapper that instantiates CoreAxi. They must all still elaborate.
ELABORATIONS = (
  "core_mini_cc_library_emit_verilog",
  "core_mini_verification_axi_cc_library_emit_verilog",
  "rvv_core_mini_tlul_cc_library_emit_verilog",
)
PATCH = H / "patches/w2/0405-helper-csr-export.patch"
# (mutant patch, ScalaTest -z filter of the test that must fail, pass tag it must not emit)
MUTANTS = (
  ("0405-ready-ignored.patch", "stall with a stable payload", "issue"),
  ("0405-wrong-rd-accepted.patch", "wrong rd carrier", "wrong-rd-carrier"),
  ("0405-park-ignored.patch", "WAIT parks younger issue", "park"),
)
# Repository file -> path inside the derived coralnpu tree (the env/overlay.yaml entries).
OVERLAY = (
  ("rtl/scalar/NexusHelper.scala", "hdl/chisel/src/coralnpu/scalar/NexusHelper.scala"),
  ("rtl/scalar/NexusHelperParams.scala", "hdl/chisel/src/coralnpu/scalar/NexusHelperParams.scala"),
  ("rtl/scalar/BankedRf.scala", "hdl/chisel/src/coralnpu/scalar/BankedRf.scala"),
  ("rtl/scalar/Scheduler.scala", "hdl/chisel/src/coralnpu/scalar/Scheduler.scala"),
  (
    "rtl/scalar/RetirementPartitionBank.scala",
    "hdl/chisel/src/coralnpu/scalar/RetirementPartitionBank.scala",
  ),
  (
    "verification/unit/w2/W2_04_helper_issue_spec.scala",
    "hdl/chisel/src/coralnpu/verification/w2/W2_04_helper_issue_spec.scala",
  ),
)
PASS_RE = re.compile(
  r"^C040B_HELPER_PASS (\S+) contexts=(\d+) handshakes=(\d+) fires=(\d+) retires=(\d+)$", re.M
)
# tag -> (Context count, adapter handshakes, lane pops, partition dequeues). Handshakes and
# pops follow from the programs; dequeues are pinned only where one Context is ever active
# (the debug retire stream shows one partition per beat).
EXPECTED_PASS = {
  "issue": (2, 6, 16, None),
  "wrong-rd-carrier": (2, 0, 1, 2),
  "read-modify-write-carrier": (2, 0, 1, 2),
  "adapter-fault-verdict": (2, 1, 1, 2),
  "adapter-pass-verdict": (2, 1, 1, 2),
  "park": (2, 4, 12, None),
  "c1": (1, 2, 3, 3),
}
TEST_CASES = len(EXPECTED_PASS)


def _sha(path: Path) -> str:
  return hashlib.sha256(path.read_bytes()).hexdigest()


def _cases(path: Path) -> list[ET.Element]:
  assert path.is_file(), f"missing executed JUnit evidence: {path}"
  return list(ET.parse(path).getroot().iter("testcase"))


def _fenced() -> dict[str, str]:
  files = [
    Path(__file__),
    W2 / "c040b_helper_params.py",
    PATCH,
    H / "protocol/PROTOCOL_FREEZE.json",
    H / "protocol/generated/cn_layout.json",
    H / "protocol/scalar_helper_abi_v1.json",
    H / "rtl/scalar/c038_scalar_pkg.sv",
    H / "env/sources.lock",
    H / "env/overlay.yaml",
    H / "patches/series",
    H / "patches/w2/0405-helper-csr-export.patch",
  ]
  files += [H / src for src, _ in OVERLAY]
  files += [H / "patches/w2/mutants" / patch for patch, _, _ in MUTANTS]
  return {str(path.relative_to(REPO)): _sha(path) for path in files}


@pytest.fixture(scope="module")
def c040b_evidence(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
  assert shutil.which("docker"), "C040b requires the locked Docker builder"
  helper_params.check()
  base = tmp_path_factory.mktemp("c040b")
  evidence = base / "evidence"
  evidence.mkdir()
  work = base / "work"
  fenced = _fenced()
  materialize = subprocess.run(
    [sys.executable, str(H / "scripts/lib/sources_tool.py"), "materialize", "--lock",
     str(H / "env/sources.lock"), "--sources", "coralnpu", "--out", str(work)],
    capture_output=True, text=True, check=False,
  )  # fmt: skip
  (evidence / "materialize.log").write_text(materialize.stdout + materialize.stderr)
  assert materialize.returncode == 0, materialize.stderr
  for directory in ("disk", "repo", "vendor"):
    assert (CACHE / directory).is_dir(), f"missing offline Bazel cache: {directory}"

  # Idempotent integration: overlay files, then the series patch.
  tree = work / "coralnpu"
  staged: list[str] = []
  for src_rel, dst_rel in OVERLAY:
    src = H / src_rel
    dst = tree / dst_rel
    if dst.exists():
      assert dst.read_bytes() == src.read_bytes(), f"{dst_rel}: the work root carries a stale copy"
      staged.append(f"overlay.yaml:{dst_rel}")
    else:
      shutil.copy2(src, dst)
      staged.append(f"runner:{dst_rel}")
  git_env = {**os.environ, "GIT_CEILING_DIRECTORIES": str(tree.resolve().parent)}
  forward = subprocess.run(
    ["git", "apply", "--check", "--verbose", str(PATCH.resolve())],
    cwd=tree,
    env=git_env,
    capture_output=True,
    text=True,
    check=False,
  )
  if forward.returncode == 0 and "Skipped patch" not in forward.stderr:
    applied = subprocess.run(
      ["git", "apply", "--whitespace=nowarn", "--verbose", str(PATCH.resolve())],
      cwd=tree,
      env=git_env,
      capture_output=True,
      text=True,
      check=False,
    )
    assert applied.returncode == 0 and "Skipped patch" not in applied.stderr, applied.stderr
    staged.append(f"runner:{PATCH.name}")
  else:
    reverse = subprocess.run(
      ["git", "apply", "-R", "--check", str(PATCH.resolve())],
      cwd=tree,
      env=git_env,
      capture_output=True,
      text=True,
      check=False,
    )
    assert reverse.returncode == 0, (
      f"{PATCH.name} neither applies to the work root nor is already applied: {forward.stderr}"
    )
    staged.append(f"series:{PATCH.name}")
  (evidence / "stage.json").write_text(json.dumps(staged, indent=2) + "\n")

  image = json.loads((H / "env/image.lock").read_text())["tag"]
  labels = PREFIX + TARGET
  script = [
    "set -euo pipefail",
    "export GIT_CEILING_DIRECTORIES=/work",
    "cd /work/coralnpu",
    'BZL="bazel --output_user_root=/tmp/ob"',
    'COMMON="-c opt --disk_cache=/bcache/disk --repository_cache=/bcache/repo '
    '--vendor_dir=/bcache/vendor --symlink_prefix=/tmp/bazel- --test_output=all"',
    f"$BZL build $COMMON {labels} > /out/spec-build.log 2>&1",
  ]
  for index, (patch, case_filter, _tag) in enumerate(MUTANTS):
    mutation = shlex.quote("/mutants/" + patch)
    script.extend(
      [
        f"git apply --check {mutation}",
        f"git apply --whitespace=nowarn {mutation}",
        "rc=0",
        f"$BZL test $COMMON --test_arg=-z --test_arg={shlex.quote(case_filter)} "
        f"{labels} > /out/red-{index}.log 2>&1 || rc=$?",
        f'printf "%s\\n" "$rc" > /out/red-{index}.rc',
        f"cp /tmp/bazel-testlogs/hdl/chisel/src/coralnpu/{TARGET}/test.xml /out/red-{index}.xml",
        f"git apply -R --check {mutation}",
        f"git apply -R --whitespace=nowarn {mutation}",
      ]
    )
  script.extend(
    [
      "rc=0",
      f"$BZL test $COMMON {labels} > /out/green.log 2>&1 || rc=$?",
      'printf "%s\\n" "$rc" > /out/green.rc',
      f"cp /tmp/bazel-testlogs/hdl/chisel/src/coralnpu/{TARGET}/test.xml /out/{TARGET}.xml",
      f"cp /tmp/bazel-testlogs/hdl/chisel/src/coralnpu/{TARGET}/test.log /out/{TARGET}.log",
    ]
  )
  for name in ELABORATIONS:
    script.extend(
      [
        "rc=0",
        f"$BZL build $COMMON {PREFIX}{name} > /out/{name}.log 2>&1 || rc=$?",
        f'printf "%s\\n" "$rc" > /out/{name}.rc',
      ]
    )
  command = [
    "docker", "run", "--rm", "--network=none", "--user", f"{os.getuid()}:{os.getgid()}",
    "-e", "HOME=/tmp", "-v", f"{CACHE.resolve()}:/bcache", "-v", f"{work.resolve()}:/work",
    "-v", f"{evidence.resolve()}:/out", "-v", f"{H / 'patches/w2/mutants'}:/mutants:ro",
    image, "bash", "-lc", "\n".join(script),
  ]  # fmt: skip
  run = subprocess.run(command, capture_output=True, text=True, check=False)
  (evidence / "runner.log").write_text(run.stdout + run.stderr)
  (evidence / "source-sha256.json").write_text(
    json.dumps({"before": fenced, "after": _fenced()}, indent=2, sort_keys=True) + "\n"
  )
  assert run.returncode == 0, f"C040b runner failed: {evidence}\n{run.stderr}"
  assert _fenced() == fenced, "a C040b input changed while the attempt ran"
  return {"path": evidence, "staged": staged}


def test_c040b_mutants_fail_on_behavior(c040b_evidence: dict[str, Any]) -> None:
  evidence = c040b_evidence["path"]
  for index, (patch, _case_filter, tag) in enumerate(MUTANTS):
    label = f"red-{index}"
    rc = int((evidence / f"{label}.rc").read_text())
    log = (evidence / f"{label}.log").read_text()
    assert rc == 3, f"{patch}: not a Bazel test failure ({rc})\n{log[-6000:]}"
    assert "*** FAILED ***" in log, f"{patch}: no executed Scala failure"
    assert (
      "FailedExpectationException" in log
      or "TestFailedException" in log
      or re.search(r"\*\*\* FAILED \*\*\*[^\n]*\n[^\n]*(?:did not equal|was not|failed)", log)
    ), f"{patch}: failure is not a behavioral assertion\n{log[-6000:]}"
    cases = _cases(evidence / f"{label}.xml")
    assert cases and any(case.find("failure") is not None for case in cases), patch
    assert not any(case.find("skipped") is not None for case in cases), patch
    assert f"C040B_HELPER_PASS {tag} " not in log, f"{patch}: the mutated test still passed"


def test_c040b_helper_issue_spec_passes(c040b_evidence: dict[str, Any]) -> None:
  evidence = c040b_evidence["path"]
  green = (evidence / "green.log").read_text()
  assert int((evidence / "green.rc").read_text()) == 0, green[-10000:]
  assert re.search(rf"^{re.escape(PREFIX + TARGET)}\s+.*\bPASSED\b", green, re.M), green[-4000:]
  log = (evidence / f"{TARGET}.log").read_text()
  count = re.search(r"Total number of tests run: (\d+)", log)
  assert count and int(count[1]) == TEST_CASES and "All tests passed." in log, log[-8000:]
  cases = _cases(evidence / f"{TARGET}.xml")
  assert len(cases) == TEST_CASES, [case.attrib["name"] for case in cases]
  for case in cases:
    assert case.find("failure") is None and case.find("error") is None, case.attrib
    assert case.find("skipped") is None, case.attrib
  # One pass record per test, each bound to the program it ran; never hard-coded by the DUT.
  passes = PASS_RE.findall(log)
  assert sorted(row[0] for row in passes) == sorted(EXPECTED_PASS), passes
  for tag, contexts, handshakes, fires, retires in passes:
    expected = EXPECTED_PASS[tag]
    assert (int(contexts), int(handshakes), int(fires)) == expected[:3], (tag, passes)
    assert expected[3] is None or int(retires) == expected[3], (tag, passes)


def test_c040b_core_and_legacy_wrappers_elaborate(c040b_evidence: dict[str, Any]) -> None:
  evidence = c040b_evidence["path"]
  for name in ELABORATIONS:
    assert int((evidence / f"{name}.rc").read_text()) == 0, (evidence / f"{name}.log").read_text()[-8000:]
  (evidence / "result.json").write_text(
    json.dumps(
      {
        "card": "C040b",
        "target": TARGET,
        "test_cases": TEST_CASES,
        "mutants": [patch for patch, _, _ in MUTANTS],
        "elaborations": list(ELABORATIONS),
        "staged": c040b_evidence["staged"],
      },
      indent=2,
    )
    + "\n"
  )
