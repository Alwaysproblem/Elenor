"""C017 message_seq continuity mutation proof (`cn unit --suite w1`).

`message_seq` is contiguous-from-0 per (tile, channel, direction); the harness verdict reads the
C driver's `message_seq_gap_seen` and `run.py`'s `seq_closed` closure. This test proves neither
layer is vacuous: the `CN_STUB_FLAG_SEQ_FLIP` mutation makes the stub emit its first MEMORY frame
with `seq == 1` (one skipped number, no replay) and both the C driver and the Python backend
mirror MUST latch, while the positive control (`seq == 0`) MUST NOT.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
H = REPO / "hardware/coral_nexus"
BUILD_SCRIPT = H / "sim/cabi/build_cn_abi_stub.sh"
IMAGE = json.loads((H / "env/image.lock").read_text())["tag"]
CACHE = REPO / "out/coral_nexus/cache/cn_abi_stub"

HAVE_DOCKER = shutil.which("docker") is not None and (
  subprocess.run(["docker", "info"], capture_output=True).returncode == 0
)


def _ensure_build() -> None:
  proc = subprocess.run(["bash", str(BUILD_SCRIPT)], capture_output=True, text=True, check=False)
  if proc.returncode != 0:
    pytest.fail(f"stub library build failed: {proc.stderr[-800:]}")


def test_seq_flip_mutation_is_detected_by_both_layers_and_positive_control_is_clean(
  tmp_path: Path,
) -> None:
  if not HAVE_DOCKER:
    pytest.skip("docker daemon unavailable")
  _ensure_build()
  cmd = [
    "docker",
    "run",
    "--rm",
    "--user",
    f"{os.getuid()}:{os.getgid()}",
    "--env",
    "HOME=/tmp",
    "-v",
    f"{REPO}:/repo:ro",
    "-v",
    f"{CACHE.resolve()}:/stub:ro",
    "-v",
    f"{tmp_path.resolve()}:/out",
    "-w",
    "/repo",
    IMAGE,
    "python3",
    "/repo/hardware/coral_nexus/sim/cabi/in_container_seq_gap_verify.py",
    "/repo",
    "/stub/libcn_cosim_stub.so",
    "/out",
  ]
  run = subprocess.run(cmd, capture_output=True, text=True, timeout=600, check=False)
  assert run.returncode == 0, (run.stdout[-600:], run.stderr[-1200:])
  doc = json.loads((tmp_path / "seq_gap_verify.json").read_text())
  assert doc["schema"] == "cn_seq_gap_verify/v1"
  assert len(doc["passed"]) == 8
