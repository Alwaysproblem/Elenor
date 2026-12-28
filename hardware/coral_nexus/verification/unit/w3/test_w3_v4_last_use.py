"""V4-15/V4-26 (P2-01 · CU-03, CU-08): Standalone Verilator TBs + 7 W3/W1 RTL mutants (MULTI, V4_N1, EP)."""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import pytest

W3 = Path(__file__).resolve().parent
H = W3.parents[2]
sys.path.insert(0, str(W3.parent / "w4"))
from w4_rtl_harness import Bench, Slice, check_verdicts, run_slice  # noqa: E402

SVH = H / "protocol/generated/cn_offsets.svh"

V4_15_W3_KILLS = {
  "v4-15-drop-enable.patch": "drop_enable:",
  "v4-15-drop-ord-match.patch": "drop_ord_match:",
  "v4-15-drop-wait-mask.patch": "drop_wait_mask:",
  "v4-15-drop-lockout.patch": "drop_lockout:",
  "v4-26-drop-warm-phase-done-clear.patch": "warm_slot_reuse:",
}

V4_15_EP_KILLS = {
  "v4-15-drop-rpt-final-order.patch": "rpt_final_order:",
  "v4-15-drop-alive-cancel.patch": "alive_cancel:",
}

V4_15_W3_COMMON_RTL = (
  "memory/c029_params_pkg.sv",
  "w6/c033_event_pkg.sv",
  "w6/completion_bus.sv",
  "w6/wait_record.sv",
  "w6/event_table.sv",
  "memory/c032_mfe_pkg.sv",
  "w1/c040_endpoint_pkg.sv",
  "scalar/c038_scalar_pkg.sv",
  "scalar/cu_move_span.sv",
  "scalar/cu_move_submit.sv",
  "top/helper_mfe_order.sv",
  "top/cu_move_ledger.sv",
  "vme/vme_region_lease.sv",
  "vme/vme_policy_store.sv",
  "vme/vme_phase_select.sv",
  "vme/vme_phase_group.sv",
  "vme/vme_settle_tracker.sv",
  "top/cu_v4_end_gate.sv",
  "top/cu_v4_last_use_gate.sv",
  "top/cu_tile_issue.sv",
)

V4_15_MULTI_BENCH = Bench(
  "tb_cu_v4_last_use",
  (*V4_15_W3_COMMON_RTL, "vme/cu_route_gate.sv", "vme/cu_parent_route.sv", "top/tb/tb_cu_v4_last_use.sv"),
  extra_sources=(
    "+define+CN_CU_EXEC_N1",
    "+define+CN_CU_MULTI",
    "+define+CN_CU_INSTANCES=3",
    "+define+CN_CU_R5_EXEC",
    "+define+CN_CU_V4_EXEC",
    "-I/work/coralnpu/nexus/protocol",
    "-I/work/coralnpu/nexus/scalar",
    "-MAKEFLAGS",
    "OPT_FAST=-O0 OPT_SLOW=-O0",
  ),
)

V4_15_N1_BENCH = Bench(
  "tb_cu_v4_last_use",
  (
    *V4_15_W3_COMMON_RTL,
    "vme/cu_r5_mode_gate.sv",
    "vme/cu_v4_n1_select_gate.sv",
    "vme/cu_r5_parent_check.sv",
    "top/tb/tb_cu_v4_last_use.sv",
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

V4_15_EP_BENCH = Bench(
  "tb_cu_v4_last_use_ep",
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
    "top/tb/tb_cu_v4_last_use_ep.sv",
  ),
  extra_sources=(
    "+define+CN_CU_EXEC_N1",
    "+define+CN_CU_V4_EXEC",
    "-I/work/coralnpu/nexus/protocol",
    "-MAKEFLAGS",
    "OPT_FAST=-O0 OPT_SLOW=-O0",
  ),
)


def _run_slice(
  tmp_path_factory: pytest.TempPathFactory,
  mode: str,
  bench: Bench,
  kills: dict[str, str],
  cmp_sources: tuple[str, ...],
) -> None:
  spec = Slice(
    f"v4-15-last-use-{mode.lower()}",
    (bench,),
    tuple(kills),
    bench,
    min_mutants=len(kills),
    rtl_dir=H / "rtl",
    mutants_dir=W3 / "mutants",
    post_toolchain_steps=tuple(f"cmp nexus/{src} /rtl/{src}" for src in cmp_sources),
    host_sources=(Path(__file__), W3.parent / "w4/w4_rtl_harness.py", SVH),
    assert_markers=("V4_15_ASSERT",),
  )
  evidence = run_slice(spec, tmp_path_factory)
  check_verdicts(evidence, pass_marker="V4_15_PASS")
  root = evidence["path"]
  [green] = evidence["positive"]
  log = (root / f"{green['label']}.log").read_text()
  assert f"V4_15_PASS {bench.top} {mode}" in log and "V4_15_ASSERT" not in log
  matrix = {}
  for case in evidence["negative"]:
    patch, label = case["patch"], case["label"]
    mlog = (root / f"{label}.log").read_text()
    hits = re.findall(r"%(?:Error|Fatal):[^\n]*V4_15_ASSERT ([^\n]+)", mlog)
    assert hits and hits[0].startswith(f"{kills[patch]} ") and "V4_15_PASS" not in mlog, (
      mode,
      patch,
      hits,
      mlog[-2000:],
    )
    matrix[patch] = {"label": label, "assertion": hits[0]}
  assert set(matrix) == set(kills)
  (root / f"v4_15_last_use_{mode.lower()}.json").write_text(
    json.dumps(
      {"schema": "cn_v4_15_last_use_unit/v1", "mode": mode, "green": green["label"], "mutants": matrix},
      indent=2,
    )
    + "\n"
  )


def test_cu_v4_last_use_multi(tmp_path_factory: pytest.TempPathFactory) -> None:
  _run_slice(
    tmp_path_factory,
    "MULTI",
    V4_15_MULTI_BENCH,
    V4_15_W3_KILLS,
    ("top/cu_v4_last_use_gate.sv", "top/cu_tile_issue.sv", "vme/vme_phase_group.sv"),
  )


def test_cu_v4_last_use_n1(tmp_path_factory: pytest.TempPathFactory) -> None:
  _run_slice(
    tmp_path_factory,
    "V4_N1",
    V4_15_N1_BENCH,
    V4_15_W3_KILLS,
    ("top/cu_v4_last_use_gate.sv", "top/cu_tile_issue.sv", "vme/vme_phase_group.sv"),
  )


def test_cu_v4_last_use_endpoint(tmp_path_factory: pytest.TempPathFactory) -> None:
  _run_slice(tmp_path_factory, "ENDPOINT", V4_15_EP_BENCH, V4_15_EP_KILLS, ("w1/tile_ctrl_endpoint.sv",))
