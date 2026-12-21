"""V4-16 (AT-07): Standalone Verilator TB + 6 W6/W1/W5 RTL mutants for cancel/reset/reuse."""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import pytest

W6 = Path(__file__).resolve().parent
H = W6.parents[2]
sys.path.insert(0, str(W6.parent / "w4"))
from w4_rtl_harness import Bench, Slice, check_verdicts, run_slice  # noqa: E402

SVH = H / "protocol/generated/cn_offsets.svh"

V4_16_KILLS = {
  "v4-16-drop-ctx-gen-eq.patch": "cancel_conflict:",
  "v4-16-drop-stale-route.patch": "stale_cancel_route:",
  "v4-16-drop-retire-meta.patch": "C040A_ASSERT",
  "v4-16-drop-poison-same-cycle.patch": "same_cycle_poison:",
  "v4-16-drop-dup-resume-guard.patch": "dup_resume_poison:",
  "v4-16-drop-tables-inv-priority.patch": "tables_same_edge_inv:",
}

V4_16_BENCH = Bench(
  "tb_cu_v4_cancel_reuse",
  (
    "memory/c029_params_pkg.sv",
    "w6/c033_event_pkg.sv",
    "w6/c034_reset_pkg.sv",
    "w1/c040_endpoint_pkg.sv",
    "w1/cn_t2g_fifo.sv",
    "memory/slot_frame.sv",
    "memory/arena_ledger.sv",
    "w6/terminal_store.sv",
    "w6/reset_endpoint.sv",
    "w6/cu_v4_late_echo_gate.sv",
    "w1/tile_ctrl_endpoint.sv",
    "top/ctrl_fwd_consumer.sv",
    "top/program_bridge.sv",
    "w5/install_service.sv",
    "top/cu_exec_tables.sv",
    "w6/completion_bus.sv",
    "w6/wait_record.sv",
    "w6/event_table.sv",
    "w6/tb/tb_cu_v4_cancel_reuse.sv",
  ),
  extra_sources=(
    "+define+CN_CU_EXEC_N1",
    "+define+CN_CU_R5_EXEC",
    "+define+CN_CU_V4_EXEC",
    "-I/work/coralnpu/nexus/protocol",
    "-I/work/coralnpu/nexus/scalar",
    "-MAKEFLAGS",
    "OPT_FAST=-O0 OPT_SLOW=-O0",
  ),
)


def test_w6_v4_cancel_reuse(tmp_path_factory: pytest.TempPathFactory) -> None:
  cmp_sources = (
    "w6/cu_v4_late_echo_gate.sv",
    "w1/tile_ctrl_endpoint.sv",
    "top/ctrl_fwd_consumer.sv",
    "w5/install_service.sv",
    "top/program_bridge.sv",
    "top/cu_exec_tables.sv",
    "w6/event_table.sv",
  )
  spec = Slice(
    "v4-16-cancel-reuse",
    (V4_16_BENCH,),
    tuple(V4_16_KILLS),
    V4_16_BENCH,
    min_mutants=len(V4_16_KILLS),
    rtl_dir=H / "rtl",
    mutants_dir=W6 / "mutants",
    post_toolchain_steps=tuple(f"cmp nexus/{src} /rtl/{src}" for src in cmp_sources),
    host_sources=(Path(__file__), W6.parent / "w4/w4_rtl_harness.py", SVH),
    assert_markers=("V4_16_ASSERT", "C040A_ASSERT"),
  )
  evidence = run_slice(spec, tmp_path_factory)
  check_verdicts(evidence, pass_marker="V4_16_PASS")
  root = evidence["path"]
  [green] = evidence["positive"]
  log = (root / f"{green['label']}.log").read_text()
  assert "V4_16_PASS tb_cu_v4_cancel_reuse" in log and "V4_16_ASSERT" not in log
  matrix = {}
  for case in evidence["negative"]:
    patch, label = case["patch"], case["label"]
    mlog = (root / f"{label}.log").read_text()
    expected = V4_16_KILLS[patch]
    hits = re.findall(r"%(?:Error|Fatal):[^\n]*(?:V4_16_ASSERT|C040A_ASSERT)[^\n]*", mlog)
    assert hits and expected in hits[0] and "V4_16_PASS" not in mlog, (patch, hits, mlog[-2000:])
    matrix[patch] = {"label": label, "assertion": hits[0]}
  assert set(matrix) == set(V4_16_KILLS)
  (root / "v4_16_cancel_reuse_unit.json").write_text(
    json.dumps(
      {"schema": "cn_v4_16_cancel_reuse_unit/v1", "green": green["label"], "mutants": matrix}, indent=2
    )
    + "\n"
  )
