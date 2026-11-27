"""C040a real-owner endpoint: C1/C2 RTL mutations and live Group differential."""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

W1 = Path(__file__).resolve().parent
H = W1.parents[2]
REPO = W1.parents[4]
W4 = W1.parent / "w4"
sys.path.insert(0, str(W4))
sys.path.insert(0, str(H / "scripts/lib"))

import gen_memory_params as memory_params  # noqa: E402
from w4_rtl_harness import Bench, Slice, check_verdicts, run_slice, selected_target  # noqa: E402

from pipeline_validator.cosim import wire  # noqa: E402
from pipeline_validator.cosim.tile_port import BoundaryMessage  # noqa: E402

SVH = H / "protocol/generated/cn_offsets.svh"
BUILDER = H / "sim/cabi/build_cn_ctrl_endpoint_unit.sh"
DRIVER = REPO / "pipeline_validator/tests/c040a_native_cases.py"
BENCH = Bench(
  top="tb_ctrl_endpoint",
  sources=(
    "memory/c029_params_pkg.sv",
    "w6/c033_event_pkg.sv",
    "w6/c034_reset_pkg.sv",
    "w1/c040_endpoint_pkg.sv",
    "w1/cn_t2g_fifo.sv",
    "memory/slot_frame.sv",
    "memory/arena_ledger.sv",
    "memory/l1_bank.sv",
    "w6/terminal_store.sv",
    "w6/reset_endpoint.sv",
    "w1/tile_ctrl_endpoint.sv",
    "w1/tb/tb_ctrl_endpoint.sv",
  ),
  contexts=(1, 2),
  args_by_context={1: "-I/out -CFLAGS -O0", 2: "-I/out -CFLAGS -O0"},
  timeout_s=30,
)
FRAME = re.compile(r"^C040A_FRAME channel=(\d+) words=(\d+) frame=([0-9a-f]+)$", re.M)
PYTHON_INPUTS = (
  Path(__file__),
  DRIVER,
  REPO / "pipeline_validator/cosim/admission.py",
  REPO / "pipeline_validator/cosim/retirement.py",
  REPO / "pipeline_validator/cosim/rtl_backend.py",
  REPO / "pipeline_validator/cosim/abi.py",
  REPO / "pipeline_validator/cosim/wire.py",
  REPO / "pipeline_validator/tile_group.py",
  REPO / "pipeline_validator/tests/w1_lifecycle.py",
  REPO / "pipeline_validator/tests/test_w1_admission.py",
)


@contextmanager
def stage_header(out: Path, _labels: Sequence[str]) -> Iterator[None]:
  (out / "cn_offsets.svh").write_bytes(SVH.read_bytes())
  yield


@pytest.fixture(scope="module")
def endpoint_evidence(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
  return run_slice(
    Slice(
      name="c040acontrol",
      benches=(BENCH,),
      mutant_globs=("ctrl-*.patch",),
      mutant_bench=BENCH,
      min_mutants=3,
      assert_markers=("C040A_ASSERT", "C029_ASSERT", "C033_ASSERT"),
      rtl_dir=H / "rtl",
      mutants_dir=W1 / "mutants",
      service=stage_header,
      host_sources=(Path(__file__), SVH, H / "protocol/PROTOCOL_FREEZE.json"),
    ),
    tmp_path_factory,
  )


def test_control_endpoint_real_owners_and_mutations(endpoint_evidence: dict[str, Any]) -> None:
  check_verdicts(endpoint_evidence, pass_marker="C040A_PASS")
  decoded = {}
  for case in endpoint_evidence["positive"]:
    text = (endpoint_evidence["path"] / f"{case['label']}.log").read_text()
    sequences: dict[int, list[int]] = {0: [], 1: []}
    types = set()
    wait_cases = {1001: "WAIT_CONTROL_RESOURCE", 1031: "WAIT_SLOT", 1062: "WAIT_CONTROL_RESOURCE"}
    if case["context_count"] == 2:
      wait_cases[1032] = "WAIT_CAPACITY"
    for channel, words, packed in FRAME.findall(text):
      ch, count = int(channel), int(words)
      assert 4 <= count <= 17
      blob = int(packed, 16).to_bytes(136, "little")[: count * 8]
      message = BoundaryMessage.from_wire(blob, expected_port=(ch, wire.DIRS.index("T2G")))
      sequences[ch].append(message.message_seq)
      types.add(message.message_type)
      if message.message_type == "ACK" and message.fields["outcome"] == "WAIT":
        txn = int(message.fields["txn_id"])
        if txn in wait_cases:
          assert message.fields["wait_reason"] == wait_cases.pop(txn)
    assert {
      "ACK",
      "RESOURCE_UPDATE",
      "RETIRE_READY",
      "TASK_COMPLETION",
      "RESET_PHASE_ACK",
      "PHASE_SIGNAL",
    } <= types
    assert not wait_cases, wait_cases
    for observed in sequences.values():
      assert observed == list(range(len(observed)))
    decoded[case["label"]] = {"types": sorted(types), "counts": {k: len(v) for k, v in sequences.items()}}
  (endpoint_evidence["path"] / "decoded-frames.json").write_text(json.dumps(decoded, indent=2) + "\n")


@pytest.fixture(scope="module")
def group_evidence(tmp_path_factory: pytest.TempPathFactory) -> dict[int, dict]:
  memory_params.check()
  target = selected_target()
  counts = sorted(
    {int(memory_params.parameters()["C1_CONTEXTS"]), int(target["constraints"]["context_count"])}
  )
  root = tmp_path_factory.mktemp("c040agroup")
  before = {
    str(path.relative_to(REPO)): hashlib.sha256(path.read_bytes()).hexdigest() for path in PYTHON_INPUTS
  }
  prefix = Path(sys.prefix).resolve()
  image = json.loads((H / "env/image.lock").read_text())["tag"]
  results = {}
  for contexts in counts:
    build = root / f"build-c{contexts}"
    compiled = subprocess.run(
      ["bash", str(BUILDER), "--contexts", str(contexts), "--out", str(build)],
      capture_output=True,
      text=True,
      check=False,
      timeout=300,
    )
    (root / f"build-c{contexts}.log").write_text(compiled.stdout + compiled.stderr)
    assert compiled.returncode == 0, f"build failed: {build}\n{compiled.stderr}"
    command = [
      "docker",
      "run",
      "--rm",
      "--network=none",
      "--user",
      f"{os.getuid()}:{os.getgid()}",
      "-e",
      "HOME=/tmp",
      "-e",
      "PYTHONDONTWRITEBYTECODE=1",
      "-v",
      f"{REPO}:/repo:ro",
      "-v",
      f"{prefix}:{prefix}:ro",
      "-v",
      f"{root}:/out",
      "-w",
      "/repo",
      image,
      str(prefix / "bin/python"),
      "-m",
      "pipeline_validator.tests.c040a_native_cases",
      f"/out/build-c{contexts}/libcn_ctrl_endpoint_unit.so",
      str(contexts),
      f"/out/cases-c{contexts}",
    ]
    run = subprocess.run(command, capture_output=True, text=True, check=False, timeout=180)
    (root / f"group-c{contexts}.log").write_text(run.stdout + run.stderr)
    assert run.returncode == 0, f"live Group failed: {root}\n{run.stdout}\n{run.stderr}"
    assert f"C040A_GROUP_PASS contexts={contexts}" in run.stdout
    results[contexts] = json.loads((root / f"cases-c{contexts}/c040a.json").read_text())
  after = {
    str(path.relative_to(REPO)): hashlib.sha256(path.read_bytes()).hexdigest() for path in PYTHON_INPUTS
  }
  (root / "python-inputs.json").write_text(json.dumps({"before": before, "after": after}, indent=2) + "\n")
  assert before == after, "Python coordinator inputs changed during the native proof"
  return results


def test_same_group_coordinator_against_real_control_owners(group_evidence: dict[int, dict]) -> None:
  for contexts, result in group_evidence.items():
    assert result["evidence_tier"] == "unit_ctrl_endpoint_rtl" and result["contexts"] == contexts
    expected = {"normal", "before", "after", "failed_hold", "r1"}
    if contexts == 2:
      expected |= {"r2", "reuse"}
    assert set(result["scenarios"]) == expected
    for scenario in result["scenarios"].values():
      assert scenario["outcome"] == scenario["reference"]
      assert scenario["outcome"]["unclosed"] == []
      assert scenario["wire"]["fixture_flags"] == 0
      assert scenario["wire"]["backend_kind"] == "rtl"
