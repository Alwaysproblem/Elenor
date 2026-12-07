"""C043 (W3-02) registered unit suite for RVV cfg, flags, LSU owner path, and cancel.

Invoked by `cn unit --suite w3 --config hardware/coral_nexus/configs/cs1_c2.yaml --out <dir>`.
Runs all four C043 testbench groups inside the locked builder container (`--network=none`):
  1. Group 1 (cfg): per-Context vtype/mtype/vl settlement, kmax/tm clamping, vill rules,
     accept-beat frm sampling immunity, runtime frm in {5,6,7} rejection, disabled INT8
     rejection, C044 ctx_config_state_o export, and C045 mode_policy_reject_i hook.
  2. Group 2 (flags): full 5-bit RVV FP flags {NV,DZ,OF,UF,NX}, strict ordered ROB
     retirement merge, and per-owner FCSR write/clear attribution.
  3. Group 3 (LSU): RVV masked/unmasked vle/vse + Zvt vtle/vtse over REAL C031 lsu_mslot
     and C029 l1_bank with explicit owner/txn/gen tags, backpressure/OOO isolation.
  4. Group 4 (cancel): non-destructive in-flight cancel + C031 credit conservation +
     unaccepted purge + peer survival until Group fail-stop + same-beat ctx_generation
     invalidation.
  5. Paired negative proofs:
     - `0202-cancel-clear-inflight.patch` MUST FAIL Group 4 (in-flight lost / unmatched rsp).
     - `0202-strip-lsu-rsp-owner.patch` MUST FAIL Group 3 (wrong owner attribution).
"""

from __future__ import annotations

import importlib.util
import os
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[5]
DRIVER_PATH = REPO_ROOT / "hardware/coral_nexus/rtl/vme/unit/c043_tb_driver.py"
PATCH_0202 = REPO_ROOT / "hardware/coral_nexus/patches/w3/0202-rvv-cfg-flags-lsu-cancel.patch"
MUTANT_CANCEL = REPO_ROOT / "hardware/coral_nexus/patches/w3/mutants/0202-cancel-clear-inflight.patch"
MUTANT_OWNER = REPO_ROOT / "hardware/coral_nexus/patches/w3/mutants/0202-strip-lsu-rsp-owner.patch"
MUTANT_PARENT = REPO_ROOT / "hardware/coral_nexus/patches/w3/mutants/0202-strip-parent-key.patch"


def _load_driver() -> Any:
  spec = importlib.util.spec_from_file_location("c043_tb_driver", DRIVER_PATH)
  assert spec is not None and spec.loader is not None
  mod = importlib.util.module_from_spec(spec)
  spec.loader.exec_module(mod)
  return mod


@pytest.fixture(scope="module")
def c043_report(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
  base = tmp_path_factory.mktemp("c043_w3")
  out_dir = base
  if "CN_W3_OUT" in os.environ:
    out_dir = Path(os.environ["CN_W3_OUT"])
  elif base.parent.name.startswith("pytest"):
    out_dir = base.parent.parent / "c043_w3"
  driver = _load_driver()
  return dict(driver.run_all(out_dir, include_c1=True, include_mutants=True))


def test_c043_artifacts_present() -> None:
  assert PATCH_0202.is_file()
  assert MUTANT_CANCEL.is_file()
  assert MUTANT_OWNER.is_file()
  assert DRIVER_PATH.is_file()
  assert (REPO_ROOT / "hardware/coral_nexus/rtl/vme/unit/tb_rvv_cfg_flags.sv").is_file()
  assert (REPO_ROOT / "hardware/coral_nexus/rtl/vme/unit/tb_rvv_lsu_owner.sv").is_file()
  assert (REPO_ROOT / "hardware/coral_nexus/rtl/vme/unit/tb_rvv_owner_cancel.sv").is_file()
  assert MUTANT_PARENT.is_file()


def test_c043_cfg_and_flags_c2_pass(c043_report: dict[str, Any]) -> None:
  r = c043_report["cfg_flags_c2"]
  assert r["overall_pass"] is True
  assert r["sim_exit_code"] == 0
  cases = r["cases"]
  assert cases["1a_cfg_settle"]["pass"] is True
  assert cases["1b_frm_snap"]["pass"] is True
  assert cases["1b_frm_snap"]["rtz_hex"] == "0x3f800000"
  assert cases["1b_frm_snap"]["rup_hex"] == "0x3f800001"
  assert cases["1c_frm_illegal"]["pass"] is True
  assert cases["1c_frm_illegal"]["traps"] == 3
  assert cases["1d_mode_hooks"]["pass"] is True
  assert cases["2a_all5_flags"]["pass"] is True
  assert cases["2a_all5_flags"]["ctx0_fflags"] == 0x1D
  assert cases["2a_all5_flags"]["ctx1_fflags"] == 0x03
  assert cases["2b_ordered_rob"]["pass"] is True
  assert cases["2b_ordered_rob"]["mid_ledger"] == 0
  assert cases["2b_ordered_rob"]["first_fflags"] == 0x08
  assert cases["2b_ordered_rob"]["second_fflags"] == 0x03
  assert cases["2c_fcsr_owner"]["pass"] is True
  assert cases["2c_fcsr_owner"]["ctx0_after"] == 0
  assert cases["2c_fcsr_owner"]["ctx1_after"] == 0x10


def test_c043_cfg_and_flags_c1_sanity_pass(c043_report: dict[str, Any]) -> None:
  r = c043_report["cfg_flags_c1"]
  assert r is not None
  assert r["overall_pass"] is True
  assert r["sim_exit_code"] == 0


def test_c043_lsu_owner_real_c031_pass(c043_report: dict[str, Any]) -> None:
  r = c043_report["lsu_owner_c2"]
  assert r["overall_pass"] is True
  assert r["sim_exit_code"] == 0
  cases = r["cases"]
  assert cases["3a_rvv_masked"]["pass"] is True
  assert cases["3b_bp_ooo"]["pass"] is True
  assert cases["3b_bp_ooo"]["ctx1_first"] is True
  assert cases["3b_bp_ooo"]["unmatched_rsp"] == 0
  assert cases["3c_vme_lsu"]["pass"] is True
  assert cases["3c_vme_lsu"]["foreign_owner_errs"] >= 1
  cons = r["c031_conservation"]
  assert cons["inv_err"] is False
  assert cons["out0"] == 0 and cons["out1"] == 0
  assert cons["acc0"] == cons["term0"] and cons["acc1"] == cons["term1"]


def test_c043_owner_cancel_and_ctx_gen_pass(c043_report: dict[str, Any]) -> None:
  r = c043_report["owner_cancel_c2"]
  assert r["overall_pass"] is True
  assert r["sim_exit_code"] == 0
  cases = r["cases"]
  c4a = cases["4a_cancel_inflight"]
  assert c4a["pass"] is True
  assert c4a["inflight_after_cancel"] == 1
  assert c4a["c031_out_after_cancel"] == 4
  assert c4a["unmatched_rsp"] == 0
  assert c4a["peer_done_before_c0"] is True
  assert c4a["ctx0_v4"] == "0xaaaa0001"
  assert c4a["ctx1_v4"] == "0x22220010"
  c4b = cases["4b_ctx_gen_inval"]
  assert c4b["pass"] is True
  assert c4b["inflight_same_beat"] == 0
  assert c4b["stale_drops"] >= 1
  assert c4b["gen2_val"] == "0x22227777"


def test_c043_mutant_cancel_clear_inflight_fails(c043_report: dict[str, Any]) -> None:
  m = c043_report["mutant_cancel_clear_inflight"]
  assert m is not None
  assert m["overall_pass"] is False
  assert m["sim_exit_code"] != 0
  c4a = m["cases"]["4a_cancel_inflight"]
  assert c4a["pass"] is False
  assert c4a["inflight_after_cancel"] == 0
  assert c4a["unmatched_rsp"] >= 1


def test_c043_parent_key_round_trip_pass(c043_report: dict[str, Any]) -> None:
  r = c043_report["lsu_owner_c2"]
  cases = r["cases"]
  assert cases["3d_ctx1_parent"]["pass"] is True
  assert cases["3e_parent_ooo"]["pass"] is True
  assert cases["3f_parent_reject"]["pass"] is True
  assert cases["3g_parent_stale"]["pass"] is True
  assert cases["3h_vme_parent"]["pass"] is True
  assert cases["3i_parent_predp_hold"]["pass"] is True
  assert cases["3j_predp_foreign_head"]["pass"] is True
  assert cases["3j_predp_foreign_head"]["foreign_unmatched"] == 1


def test_c043_mutant_strip_parent_key_fails(c043_report: dict[str, Any]) -> None:
  m = c043_report["mutant_strip_parent_key"]
  assert m["overall_pass"] is False
  assert m["cases"]["3f_parent_reject"]["pass"] is False


def test_c043_mutant_strip_lsu_rsp_owner_fails(c043_report: dict[str, Any]) -> None:
  m = c043_report["mutant_strip_lsu_rsp_owner"]
  assert m is not None
  assert m["overall_pass"] is False
  assert m["sim_exit_code"] != 0
  assert m["cases"]["3b_bp_ooo"]["pass"] is False or m["cases"]["3c_vme_lsu"]["pass"] is False
  assert c043_report["overall_pass"] is True
