"""C042 (W3-02) registered unit suite for multi-Context RVV/VME owner isolation.

Exercises:
  1. Direct unit TBs: `tb_rvv_rob_slice.sv` and `tb_rvv_owner_cancel.sv`.
  2. Full `RvvCore` multi-Context TB `tb_vme_pcctx.sv` on clean RTL (C2 all 5
     directed cases (a)-(e) with exact write-event sequences & fflags bitmaps,
     plus C1 single-Context sanity).
  3. Paired negative proof: applies `patches/w3/mutants/0201-strip-fifo-owner.patch`
     (strips `owner_id` on `u_alu_rs`) and proves cases (a) and (d) FAIL on the
     same Verilator harness while clean RTL passes.
"""

from __future__ import annotations

import importlib.util
import os
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[5]
DRIVER_PATH = REPO_ROOT / "hardware/coral_nexus/rtl/vme/percontext/tb_driver.py"
PATCH_SERIES_W3 = REPO_ROOT / "hardware/coral_nexus/patches/w3/series"
PATCH_0201 = REPO_ROOT / "hardware/coral_nexus/patches/w3/0201-rvv-owner-context.patch"
MUTANT_PATCH = REPO_ROOT / "hardware/coral_nexus/patches/w3/mutants/0201-strip-fifo-owner.patch"


def _load_driver() -> Any:
  spec = importlib.util.spec_from_file_location("c042_tb_driver", DRIVER_PATH)
  assert spec is not None and spec.loader is not None
  mod = importlib.util.module_from_spec(spec)
  spec.loader.exec_module(mod)
  return mod


@pytest.fixture(scope="module")
def c042_report(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
  base = tmp_path_factory.mktemp("c042_w3")
  # If invoked via `cn unit --out <dir>`, mirror reports into `<dir>/c042_w3`
  # so evidence lands directly under $EVIDENCE/unit without touching source tree.
  out_dir = base
  if base.parent.name.startswith("pytest"):
    out_dir = base.parent.parent / "c042_w3"
  elif "CN_W3_OUT" in os.environ:
    out_dir = Path(os.environ["CN_W3_OUT"])

  driver = _load_driver()
  return dict(driver.run_all(out_dir, include_c1=True, include_mutant=True))


def test_c042_w3_artifacts_present() -> None:
  assert PATCH_SERIES_W3.is_file()
  assert PATCH_0201.is_file()
  assert MUTANT_PATCH.is_file()
  series_text = PATCH_SERIES_W3.read_text()
  assert "coralnpu:w3/0201-rvv-owner-context.patch" in series_text
  assert "rvv_backend.sv" in series_text
  assert "rvv_backend_rob.sv" in series_text
  assert "rvv_backend_vrf.sv" in series_text


def test_c042_direct_unit_tbs_pass(c042_report: dict[str, Any]) -> None:
  unit_tbs = c042_report["unit_tbs"]
  assert unit_tbs["exit_code"] == 0
  assert unit_tbs["rob_slice_pass"] is True
  assert unit_tbs["rob_slice_wrap2_pass"] is True
  assert unit_tbs["owner_cancel_pass"] is True


def test_c042_pcctx_c2_all_five_cases_pass(c042_report: dict[str, Any]) -> None:
  c2 = c042_report["pcctx_clean_c2"]
  assert c2["context_count"] == 2
  assert c2["all_pass"] is True
  cases = c2["cases"]
  assert cases["a_same_rd_dual_write"]["pass"] is True
  assert cases["a_same_rd_dual_write"]["wr_ctx0"] == 2
  assert cases["a_same_rd_dual_write"]["wr_ctx1"] == 2
  assert cases["b_fflags_no_merge"]["pass"] is True
  assert cases["b_fflags_no_merge"]["ctx0_fflags"] == 0x10
  assert cases["b_fflags_no_merge"]["ctx1_fflags"] == 0x03
  assert cases["c_rob_slice_no_hol"]["pass"] is True
  assert cases["c_rob_slice_no_hol"]["ctx1_retired_before_release"] >= 4
  assert cases["d_single_ctx_cancel"]["pass"] is True
  assert cases["d_single_ctx_cancel"]["ctx0_fflags"] == 0x00
  assert cases["d_single_ctx_cancel"]["ctx1_fflags"] == 0x03
  assert cases["e_directed_flush"]["pass"] is True
  assert cases["e_directed_flush"]["saw_stale_div_wb"] is True
  assert cases["e_directed_flush"]["ctx0_wr_before_lsu_release"] == 0
  assert cases["f_epoch_rollover_quiesce"]["pass"] is True
  assert cases["f_epoch_rollover_quiesce"]["ctx1_completed_while_blocked"] is True
  assert cases["f_epoch_rollover_quiesce"]["ctx0_wr_after_stale_lsu"] == 0


def test_c042_pcctx_c2_reduced_width_epoch_rollover_quiesce(c042_report: dict[str, Any]) -> None:
  w2 = c042_report["pcctx_rollover_w2_c2"]
  assert w2["context_count"] == 2
  assert w2["flush_gen_width"] == 2
  assert w2["all_pass"] is True
  f_case = w2["cases"]["f_epoch_rollover_quiesce"]
  assert f_case["pass"] is True
  assert f_case["flush_gen_width"] == 2
  assert f_case["rollover_flushes"] == 4
  assert f_case["ctx1_completed_while_blocked"] is True
  assert f_case["ctx0_wr_after_stale_lsu"] == 0
  e_case = w2["cases"]["e_directed_flush"]
  assert e_case["pass"] is True
  assert e_case["saw_stale_div_wb"] is True
  assert e_case["ctx0_wr_before_lsu_release"] == 0


def test_c042_pcctx_c1_sanity_pass(c042_report: dict[str, Any]) -> None:
  c1 = c042_report["pcctx_clean_c1"]
  assert c1 is not None
  assert c1["context_count"] == 1
  assert c1["all_pass"] is True
  assert c1["cases"]["a_same_rd_dual_write"]["pass"] is True
  assert c1["cases"]["b_fflags_no_merge"]["pass"] is True
  assert c1["cases"]["b_fflags_no_merge"]["ctx0_fflags"] == 0x10


def test_c042_owner_strip_fifo_mutant_fails_a_and_d(c042_report: dict[str, Any]) -> None:
  mut = c042_report["pcctx_mutant_c2"]
  assert mut is not None
  assert mut["all_pass"] is False
  cases = mut["cases"]
  assert cases["a_same_rd_dual_write"]["pass"] is False
  assert cases["d_single_ctx_cancel"]["pass"] is False
  assert c042_report["mutant_killed_a_and_d"] is True
  assert c042_report["overall_pass"] is True
