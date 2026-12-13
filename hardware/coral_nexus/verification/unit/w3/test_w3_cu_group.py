"""T006: standalone C2 phase routing for N=1..4, not physical VME execution."""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import pytest

W3 = Path(__file__).resolve().parent
W4 = W3.parent / "w4"
sys.path.insert(0, str(W4))
from w4_rtl_harness import Bench, Slice, check_verdicts, run_slice  # noqa: E402

BENCH = Bench(
  "tb_vme_phase_group",
  ("vme_phase_select.sv", "vme_phase_group.sv", "unit/tb_vme_phase_group.sv"),
  extra_sources=("-MAKEFLAGS", "OPT_FAST=-O0 OPT_SLOW=-O0"),
)
# A simulator failure in some other scenario does not kill the intended fault.
KILLS = {
  "t006-partial.patch": "partial pulses",
  "t006-n2-quota.patch": "quota_n2 pulses",
  "at02a-nested-group.patch": "one_more_each pulses",
  "t006-park-consume.patch": "park_e2 pulses",
  "t006-bypass.patch": "fifo pulses",
  "t006-double-use.patch": "exclusive pulses",
  "t006-phase-alias.patch": "phase_key pulses",
  "t006-first-terminal.patch": "partial_terminal pulses",
  "t006-cancel-free.patch": "cancel_active pulses",
  "t006-route-alias.patch": "slot_one_first binding",
}


def test_phase_group(tmp_path_factory: pytest.TempPathFactory) -> None:
  spec = Slice(
    "t006-group",
    (BENCH,),
    tuple(KILLS),
    BENCH,
    min_mutants=len(KILLS),
    rtl_dir=W3.parents[2] / "rtl/vme",
    mutants_dir=W3 / "mutants",
    host_sources=(Path(__file__), W4 / "w4_rtl_harness.py"),
    assert_markers=("T006_ASSERT",),
  )
  # The harness patches private RTL copies, fences source hashes and checks
  # each build exit before accepting an executed, non-watchdog assertion.
  evidence = run_slice(spec, tmp_path_factory)
  check_verdicts(evidence, pass_marker="T006_PASS")
  path = evidence["path"]
  log = (path / f"green-{BENCH.top}.log").read_text()
  sizes = re.findall(r"^T006_SIZE N=(\d+) edges=([1-9]\d*)$", log, re.M)
  assert sorted(int(n) for n, _ in sizes) == [1, 2, 3, 4], log
  kills = {}
  for case in evidence["negative"]:
    label, patch = case["label"], case["patch"]
    log = (path / f"{label}.log").read_text()
    marker = f"T006_ASSERT {KILLS[patch]} "
    lines = [s for s in log.splitlines() if ("%Error:" in s or "%Fatal:" in s) and marker in s]
    assert lines, f"{patch} did not trigger {marker!r}: {log[-2000:]}"
    kills[patch] = {"label": label, "assertion": lines[0]}
  matrix = {"edges_by_n": {n: int(count) for n, count in sizes}, "mutants": kills}
  (path / "phase_group.json").write_text(json.dumps(matrix, indent=2) + "\n")
