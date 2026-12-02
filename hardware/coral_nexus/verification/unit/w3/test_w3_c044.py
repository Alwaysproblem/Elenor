"""C044 (W3-03) registered unit suite for `vme_region_lease` (E1 pre-queue park & E2 consume).

Invoked via:
  cn unit --suite w3 --config hardware/coral_nexus/configs/cs1_c2.yaml --out <EVIDENCE/unit>

Verifies:
  1. All 12 mandatory C044 injection cases (normal / contention / conflict / redirect /
     cancel-fault across grant / park / wake / state_free / region_done / fail-terminal)
     with exact cell-by-cell waiter-bitmap, terminal-bitmap, and W6 event_table status
     checks against `tb_region_expectations.md`, plus D-29 N=2 interface RR sanity.
  2. Real post-0301 `RvvCore` E2 accept-consume + C043 `ctx_config_state_o` mode_snapshot
     + real C033 `event_table` (`EV_KIND_REGION_DONE`) integration.
  3. All 4 paired negative mutants (must FAIL their targeted cases):
     - `0301-waiter-on-accepted.patch` ("accepted 后才登记 waiter" -> livelock)
     - `0301-cancel-direct-release.patch` ("grant 后 cancel 不经失败终态结算直接释放" -> leak)
     - `0301-cancel-publishes-region-done.patch` ("取消路径误发布成功 region_done" -> wrong terminal)
     - `0301-queue-before-park.patch` ("先入队再 park" -> HOL / parked E2 accept error)
"""

from __future__ import annotations

import importlib.util
import os
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[5]
H_ROOT = REPO_ROOT / "hardware/coral_nexus"
DRIVER_PATH = H_ROOT / "rtl/vme/unit/tb_driver.py"
LEASE_RTL = H_ROOT / "rtl/vme/vme_region_lease.sv"
PATCH_0301 = H_ROOT / "patches/w3/0301-vme-region-lease.patch"
EXPECTATIONS_MD = H_ROOT / "verification/unit/w3/tb_region_expectations.md"


def _load_driver() -> Any:
  spec = importlib.util.spec_from_file_location("c044_tb_driver", DRIVER_PATH)
  assert spec is not None and spec.loader is not None
  mod = importlib.util.module_from_spec(spec)
  spec.loader.exec_module(mod)
  return mod


@pytest.fixture(scope="module")
def c044_report(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
  base = tmp_path_factory.mktemp("c044_w3")
  env_out = os.environ.get("CN_UNIT_OUT_DIR", "")
  out_dir = Path(env_out) / "c044_w3" if env_out else base
  driver = _load_driver()
  return dict(driver.run_all(out_dir, include_mutants=True))


def test_c044_artifacts_present() -> None:
  assert LEASE_RTL.is_file()
  assert PATCH_0301.is_file()
  assert EXPECTATIONS_MD.is_file()
  assert DRIVER_PATH.is_file()
  assert (H_ROOT / "rtl/vme/unit/tb_vme_region_lease.sv").is_file()
  driver = _load_driver()
  for name, mp in driver.MUTANTS.items():
    assert mp.is_file(), f"missing mutant patch {name}: {mp}"
  md_text = EXPECTATIONS_MD.read_text()
  for cid in driver.MANDATORY_EXPECTATIONS:
    assert cid in md_text, f"{cid} missing from tb_region_expectations.md"
  assert "N=1_only" in md_text


def test_c044_all_12_mandatory_cases_and_expectations_pass(c044_report: dict[str, Any]) -> None:
  clean = c044_report["clean"]
  assert clean["sim_exit_code"] == 0
  assert clean["overall_pass"] is True
  assert clean["expectation_errors"] == []
  cases = clean["cases"]
  assert len([k for k in cases if not k.startswith("13_")]) == 12

  c1 = cases["01_normal_single_grant_done"]
  assert c1["u1_no_early_bind"] is True
  assert c1["u2_no_early_consume"] is True
  assert c1["sfree_no_release"] is True
  assert c1["pmu"]["grant"] == 1 and c1["pmu"]["region_done"] == 1 and c1["pmu"]["consume"] == 2

  c2 = cases["02_normal_stall_keeps_pending"]
  assert c2["stall_ok"] is True
  assert c2["pmu"]["grant"] == 1 and c2["pmu"]["consume"] == 2

  c3 = cases["03_contention_e1_park_wake_fifo"]
  assert c3["park_ok"] is True and c3["snap_ok"] is True
  assert c3["no_hol_ok"] is True and c3["sfree_still_parked"] is True
  assert c3["wake_ok"] is True
  assert c3["rvv_parked_err"] == 0 and c3["rvv_e2_while_parked"] == 0

  c4 = cases["04_contention_same_cycle_release_req"]
  assert c4["no_double_grant"] is True and c4["woke_next"] is True

  c5 = cases["05_contention_fifo_ordering_c3"]
  assert c5["ctx2_first_ok"] is True and c5["ctx1_second_ok"] is True

  c6 = cases["06_contention_w6_backpressure"]
  assert c6["held_during_bp"] is True and c6["wake_after_w6_ack"] is True


def test_c044_conflicts_redirect_and_cancel_settlement_pass(c044_report: dict[str, Any]) -> None:
  cases = c044_report["clean"]["cases"]

  c7 = cases["07_conflict_armed_and_nested_fault"]
  assert c7["armed_flt_ok"] is True and c7["nested_flt_ok"] is True and c7["f1_flt_ok"] is True
  assert c7["pmu"]["region_done"] == 0

  c8 = cases["08_conflict_ordering_violations"]
  assert (
    c8["f_sfree_no_end"] is True
    and c8["f_sfree_outst"] is True
    and c8["f_rdone_no_sfree"] is True
    and c8["f_touch_after_end"] is True
  )
  assert c8["pmu"]["region_done"] == 0

  c9 = cases["09_redirect_armed_parked_granted"]
  assert c9["redir_armed_ok"] is True and c9["redir_parked_ok"] is True and c9["redir_grant_ok"] is True

  c10 = cases["10_cancel_parked_no_resume"]
  assert c10["cancel_parked_ok"] is True and c10["no_resume_ok"] is True
  assert c10["terminal_ctx1"] == "FAILED" and c10["pmu"]["wake"] == 0

  c11 = cases["11_cancel_grant_before_accept"]
  assert (
    c11["drain_held_before_ack"] is True
    and c11["reuse_refused"] is True
    and c11["fail_term_ev_ok"] is True
    and c11["no_success_rdone"] is True
    and c11["peer_woke_ok"] is True
  )
  assert c11["w6_ev_ctx0"] == "EV_ERROR" and c11["w6_ev_ctx1"] == "EV_DONE"

  c12 = cases["12_cancel_active_inflight_gen_guard"]
  assert (
    c12["held_while_inflight"] is True
    and c12["gen_bypass_refused"] is True
    and c12["settled_then_fail_ev"] is True
    and c12["peer_done_ok"] is True
  )
  assert c12["w6_ev_ctx0"] == "EV_ERROR" and c12["w6_ev_ctx1"] == "EV_DONE"

  c13 = cases["13_iface_n2_rr_free_instance"]
  assert c13["pass"] is True and c13["n_scope"] == "N>1_iface_only"


def test_c044_mutant_waiter_on_accepted_livelock_fails(c044_report: dict[str, Any]) -> None:
  m = c044_report["mutants"]["waiter_on_accepted"]
  assert m["sim_exit_code"] != 0
  assert c044_report["mutant_kills"]["waiter_on_accepted"] is True
  assert m["cases"]["03_contention_e1_park_wake_fifo"]["pass"] is False
  assert m["cases"]["03_contention_e1_park_wake_fifo"]["waiter_bitmap_peak"] == "00"


def test_c044_mutant_cancel_direct_release_leak_fails(c044_report: dict[str, Any]) -> None:
  m = c044_report["mutants"]["cancel_direct_release"]
  assert m["sim_exit_code"] != 0
  assert c044_report["mutant_kills"]["cancel_direct_release"] is True
  assert m["cases"]["11_cancel_grant_before_accept"]["drain_held_before_ack"] is False
  assert m["cases"]["12_cancel_active_inflight_gen_guard"]["held_while_inflight"] is False


def test_c044_mutant_cancel_publishes_region_done_fails(c044_report: dict[str, Any]) -> None:
  m = c044_report["mutants"]["cancel_publishes_region_done"]
  assert m["sim_exit_code"] != 0
  assert c044_report["mutant_kills"]["cancel_publishes_region_done"] is True
  assert m["cases"]["11_cancel_grant_before_accept"]["w6_ev_ctx0"] == "EV_DONE"
  assert m["cases"]["12_cancel_active_inflight_gen_guard"]["w6_ev_ctx0"] == "EV_DONE"


def test_c044_mutant_queue_before_park_hol_fails(c044_report: dict[str, Any]) -> None:
  m = c044_report["mutants"]["queue_before_park"]
  assert m["sim_exit_code"] != 0
  assert c044_report["mutant_kills"]["queue_before_park"] is True
  assert m["cases"]["03_contention_e1_park_wake_fifo"]["rvv_e2_while_parked"] >= 1
  assert c044_report["overall_pass"] is True
