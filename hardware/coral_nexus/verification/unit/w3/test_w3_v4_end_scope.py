"""V4-14 (P1-05 · CU-03, CU-06): Standalone Verilator TB + 6 compilable RTL mutants (MULTI & V4_N1)."""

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

V4_14_KILLS = {
  "v4-14-drop-store-fence.patch": "store_fence:",
  "v4-14-drop-mfe-conflict.patch": "mfe_conflict:",
  "v4-14-drop-chain-engine.patch": "chain_engine:",
  "v4-14-block-disjoint-mfe.patch": "disjoint_mfe:",
  "v4-14-block-peer-mfe.patch": "peer_mfe:",
  "v4-14-narrow-abort.patch": "abort_narrow:",
}

V4_14_COMMON_RTL = (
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

V4_14_MULTI_BENCH = Bench(
  "tb_cu_v4_end_scope",
  (*V4_14_COMMON_RTL, "vme/cu_route_gate.sv", "vme/cu_parent_route.sv", "top/tb/tb_cu_v4_end_scope.sv"),
  extra_sources=(
    "+define+CN_CU_EXEC_N1",
    "+define+CN_CU_MULTI",
    "+define+CN_CU_INSTANCES=4",
    "+define+CN_CU_R5_EXEC",
    "+define+CN_CU_V4_EXEC",
    "-I/work/coralnpu/nexus/protocol",
    "-I/work/coralnpu/nexus/scalar",
    "-MAKEFLAGS",
    "OPT_FAST=-O0 OPT_SLOW=-O0",
  ),
)

V4_14_N1_BENCH = Bench(
  "tb_cu_v4_end_scope",
  (
    *V4_14_COMMON_RTL,
    "vme/cu_r5_mode_gate.sv",
    "vme/cu_v4_n1_select_gate.sv",
    "vme/cu_r5_parent_check.sv",
    "top/tb/tb_cu_v4_end_scope.sv",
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


def _run_mode(tmp_path_factory: pytest.TempPathFactory, mode: str, bench: Bench) -> None:
  spec = Slice(
    f"v4-14-end-scope-{mode.lower()}",
    (bench,),
    tuple(V4_14_KILLS),
    bench,
    min_mutants=len(V4_14_KILLS),
    rtl_dir=H / "rtl",
    mutants_dir=W3 / "mutants",
    post_toolchain_steps=tuple(
      f"cmp nexus/{src} /rtl/{src}"
      for src in (
        "top/cu_v4_end_gate.sv",
        "top/cu_tile_issue.sv",
        "vme/vme_settle_tracker.sv",
        "vme/cu_parent_route.sv",
        "vme/cu_r5_parent_check.sv",
      )
    ),
    host_sources=(Path(__file__), W3.parent / "w4/w4_rtl_harness.py", H / "rtl/scalar/cu_r5_modes.svh"),
    assert_markers=("V4_14_ASSERT",),
  )
  evidence = run_slice(spec, tmp_path_factory)
  check_verdicts(evidence, pass_marker="V4_14_PASS")
  root = evidence["path"]
  [green] = evidence["positive"]
  log = (root / f"{green['label']}.log").read_text()
  assert f"V4_14_PASS tb_cu_v4_end_scope {mode}" in log and "V4_14_ASSERT" not in log
  matrix = {}
  for case in evidence["negative"]:
    patch, label = case["patch"], case["label"]
    mlog = (root / f"{label}.log").read_text()
    hits = re.findall(r"%(?:Error|Fatal):[^\n]*V4_14_ASSERT ([^\n]+)", mlog)
    assert hits and hits[0].startswith(f"{V4_14_KILLS[patch]} ") and "V4_14_PASS" not in mlog, (
      mode,
      patch,
      hits,
      mlog[-2000:],
    )
    matrix[patch] = {"label": label, "assertion": hits[0]}
  assert set(matrix) == set(V4_14_KILLS)
  (root / f"v4_14_end_scope_{mode.lower()}.json").write_text(
    json.dumps(
      {"schema": "cn_v4_14_end_scope_unit/v1", "mode": mode, "green": green["label"], "mutants": matrix},
      indent=2,
    )
    + "\n"
  )


def test_cu_v4_end_scope_multi(tmp_path_factory: pytest.TempPathFactory) -> None:
  _run_mode(tmp_path_factory, "MULTI", V4_14_MULTI_BENCH)


def test_cu_v4_end_scope_n1(tmp_path_factory: pytest.TempPathFactory) -> None:
  _run_mode(tmp_path_factory, "V4_N1", V4_14_N1_BENCH)
