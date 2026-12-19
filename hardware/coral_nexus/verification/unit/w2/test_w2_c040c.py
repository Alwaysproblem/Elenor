"""C040c actual Core -> owner transport -> C031 bank -> native retirement."""

from __future__ import annotations

import hashlib
import json
import os
import shlex
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import c040c_scalar_lsu_params as params

W2 = Path(__file__).resolve().parent
REPO = W2.parents[4]
H = REPO / "hardware/coral_nexus"
CACHE = REPO / "out/coral_nexus/cache/w2_bazel"
TARGET = "//hdl/chisel/src/coralnpu:w2_05_scalar_lsu_spec"
MUTANTS = (
  "0401-wrong-context.patch",
  "0401-credit-early-release.patch",
  "0401-credit-never-release.patch",
)


def _pins() -> dict[str, str]:
  paths = [
    Path(__file__), W2 / "c040c_scalar_lsu_params.py", W2 / "W2_05_scalar_lsu_spec.scala",
    W2 / "c040c_bank_bridge.sv", H / "patches/w4/0401-scalar-memory-export.patch",
    W2 / "W2_05_scalar_float_lsu_spec.scala", H / "patches/w4/0402-scalar-float-load-test.patch",
    H / "patches/series", H / "env/overlay.yaml", H / "env/sources.lock",
    H / "protocol/PROTOCOL_FREEZE.json",
  ]
  paths += [H / "rtl/scalar" / name for name in (
    "NexusScalarLsu.scala", "NexusScalarMemory.scala", "NexusScalarLsuParams.scala",
    "NexusScalarCoreEmit.scala",
  )]
  paths += [H / "rtl/memory" / name for name in (
    "c029_params_pkg.sv", "c031_lsu_pkg.sv", "l1_bank.sv", "cu_v4_cross_order_gate.sv", "lsu_mslot.sv",
  )]
  paths += [H / "patches/w4/mutants" / name for name in MUTANTS]
  return {str(p.relative_to(REPO)): hashlib.sha256(p.read_bytes()).hexdigest() for p in paths}


def check_evidence(evidence: Path) -> None:
  """Grade executed JUnit cases, never compiler failures or assertion-message wording."""
  c2 = "C2 real Core same-PC same-rd ownership and credit reuse"
  mask = "C048 normal read beat mask covers same-row cells outside the lead window"
  expected = {c2, "C1 real Core same-PC same-rd ownership and credit reuse", mask}

  def bank_cases(xml: str) -> dict[str, ET.Element]:
    cases = list(ET.parse(evidence / xml).iter("testcase"))
    by_name = {case.attrib["name"]: case for case in cases}
    assert set(by_name) == expected and len(cases) == len(expected), xml
    assert all(case.find("error") is None and case.find("skipped") is None for case in cases), xml
    return by_name

  assert all(case.find("failure") is None for case in bank_cases("green.xml").values())
  log = (evidence / "green.log").read_text()
  for n in (1, 2):
    assert f"C040C_BANK_PASS contexts={n} requests={21*n} retired={27*n}" in log
    header = (evidence / f"VNexusScalarCoreC{n}_parameters.h").read_text()
    defines = {}
    for line in header.splitlines():
      fields = line.split()
      if len(fields) == 3 and fields[0] == "#define":
        defines[fields[1]] = fields[2]
    assert defines["KP_useRetirementBuffer"] == defines["KP_externalScalarLsu"] == "true"
  floating = list(ET.parse(evidence / "float.xml").getroot().iter("testcase"))
  assert len(floating) == 1 and floating[0].find("failure") is None
  assert "C040C_FLOAT_PASS cases=3" in (evidence / "float.log").read_text()
  for index, name in enumerate(MUTANTS):
    assert int((evidence / f"red-{index}.rc").read_text()) != 0, f"escaped mutant: {name}"
    cases = bank_cases(f"red-{index}.xml")
    failure = cases[c2].find("failure")
    assert failure is not None and failure.attrib["type"].endswith(
      ("FailedExpectationException", "AssertionFailed", "TestFailedException")
    ), name
    assert cases[mask].find("failure") is None, name
    assert "C040C_BANK_PASS contexts=2 " not in (evidence / f"red-{index}.log").read_text(), name


def test_real_core_bank_and_owner_credit_mutants(tmp_path: Path) -> None:
  params.check()
  evidence = tmp_path / "evidence"
  evidence.mkdir()
  work = tmp_path / "work"
  before = _pins()
  (evidence / "source-sha256.before.json").write_text(json.dumps(before, indent=2, sort_keys=True) + "\n")
  materialize = subprocess.run(
    [sys.executable, str(H / "scripts/lib/sources_tool.py"), "materialize", "--lock",
     str(H / "env/sources.lock"), "--sources", "coralnpu", "--out", str(work)],
    capture_output=True, text=True, check=False,
  )  # fmt: skip
  (evidence / "materialize.log").write_text(materialize.stdout + materialize.stderr)
  assert materialize.returncode == 0, materialize.stderr
  for directory in ("disk", "repo", "vendor"):
    assert (CACHE / directory).is_dir(), f"missing offline Bazel cache: {directory}"
  image = json.loads((H / "env/image.lock").read_text())["tag"]
  commands = [
    "set -euo pipefail", "export GIT_CEILING_DIRECTORIES=/work", "cd /work/coralnpu",
    "trap 'rc=$?; for f in /tmp/ob/*/server/jvm.out; do "
    'if test -f "$f"; then cp "$f" /out/bazel-jvm.log; fi; done; '
    "if test -f /sys/fs/cgroup/memory.events; then "
    'cat /sys/fs/cgroup/memory.events > /out/cgroup-memory.events; fi; exit "$rc"\' EXIT',
    'BZL="bazel --output_user_root=/tmp/ob"',
    'COMMON="-c opt --disk_cache=/bcache/disk --repository_cache=/bcache/repo '
    '--vendor_dir=/bcache/vendor --symlink_prefix=/tmp/bazel- --test_output=all"',
    f"$BZL test $COMMON {TARGET} > /out/green.log 2>&1",
    "cp /tmp/bazel-testlogs/hdl/chisel/src/coralnpu/w2_05_scalar_lsu_spec/test.xml /out/green.xml",
  ]
  for index, name in enumerate(MUTANTS):
    patch = shlex.quote("/cn/patches/w4/mutants/" + name)
    commands += [
      f"git apply --check {patch}", f"git apply {patch}", "rc=0",
      f"$BZL test $COMMON {TARGET} > /out/red-{index}.log 2>&1 || rc=$?",
      f'printf "%s\\n" "$rc" > /out/red-{index}.rc',
      "cp /tmp/bazel-testlogs/hdl/chisel/src/coralnpu/w2_05_scalar_lsu_spec/test.xml "
      f"/out/red-{index}.xml",
      f"git apply -R {patch}",
    ]
  commands += [
    f"$BZL test $COMMON {TARGET} //hdl/chisel/src/coralnpu:w2_04_helper_issue_spec "
    "> /out/final.log 2>&1",
    "$BZL test $COMMON //hdl/chisel/src/coralnpu:w2_05_scalar_float_lsu_spec > /out/float.log 2>&1",
    "cp /tmp/bazel-testlogs/hdl/chisel/src/coralnpu/w2_05_scalar_float_lsu_spec/test.xml /out/float.xml",
    "$BZL build $COMMON //hdl/chisel/src/coralnpu:nexus_scalar_core_c1_emit_verilog "
    "//hdl/chisel/src/coralnpu:nexus_scalar_core_c2_emit_verilog > /out/emit.log 2>&1",
    "cp /tmp/bazel-bin/hdl/chisel/src/coralnpu/NexusScalarCoreC*.sv /out/",
    "cp /tmp/bazel-bin/hdl/chisel/src/coralnpu/VNexusScalarCoreC*_parameters.h /out/",
  ]
  run = subprocess.run(
    ["docker", "run", "--rm", "--network=none", "--user", f"{os.getuid()}:{os.getgid()}",
     "-e", "HOME=/tmp", "-v", f"{CACHE}:/bcache", "-v", f"{work}:/work",
     "-v", f"{evidence}:/out", "-v", f"{H}:/cn:ro", image, "bash", "-lc", "\n".join(commands)],
    capture_output=True, text=True, check=False,
  )  # fmt: skip
  (evidence / "runner.log").write_text(run.stdout + run.stderr)
  (evidence / "source-sha256.json").write_text(
    json.dumps({"before": before, "after": _pins()}, indent=2, sort_keys=True) + "\n"
  )
  assert run.returncode == 0, f"C040c runner failed: {evidence}\n{run.stderr}"
  assert _pins() == before, "C040c inputs changed during acceptance"
  check_evidence(evidence)
