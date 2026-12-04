"""C045 (W3-03) registered unit suite for VME per-kernel policy store & seed/chain checks.

Invoked by `cn unit --suite w3 --config hardware/coral_nexus/configs/cs1_c2.yaml --out <dir>`.
Runs:
  1. `tb_vme_policy.sv`: REAL Python Loader (`pipeline_validator/package/vme_policy.py`)
     -> C040e `program_bridge` -> C039 `install_service` (real SHA-256) -> C030
     `l1_program_port` -> C045 `vme_policy_store` -> C045 `vme_decl_front` -> post-0302
     `RvvCore` (reference/tail/custom C048 templates, CLEARED->restore, INT8 disabled,
     field bounds, narrowing frm, invalidation, bad digest, non-protocol FP flags).
  2. `tb_chain_decl.sv`: REAL `vme_policy_store` + `vme_region_lease` + C033 `event_table`
     + `vme_decl_front` + `RvvCore` (seed/chain FIRST/CONTINUE/FINAL/FIRST|FINAL,
     post-FINAL drain whitelist, END ordering, F1..F8 positive+negative pairs, A7 OBS).
  3. 4 paired fail-first RTL mutants (each MUST FAIL its targeted assertions).
"""

from __future__ import annotations

import importlib.util
import os
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[5]
H_ROOT = REPO_ROOT / "hardware/coral_nexus"
DRIVER_PATH = H_ROOT / "rtl/vme/unit/c045_tb_driver.py"
POLICY_RTL = H_ROOT / "rtl/vme/vme_policy_store.sv"
DECL_FRONT_RTL = H_ROOT / "rtl/vme/vme_decl_front.sv"
ADAPTER_RTL = H_ROOT / "rtl/vme/vme_program_policy_adapter.sv"
PATCH_0302 = H_ROOT / "patches/w3/0302-vme-policy-store.patch"

def _load_driver() -> Any:
  spec = importlib.util.spec_from_file_location("c045_tb_driver", DRIVER_PATH)
  assert spec is not None and spec.loader is not None
  mod = importlib.util.module_from_spec(spec)
  spec.loader.exec_module(mod)
  return mod


@pytest.fixture(scope="module")
def c045_report(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
  base = tmp_path_factory.mktemp("c045_w3")
  out_dir = Path(os.environ["CN_W3_C045_OUT"]) if "CN_W3_C045_OUT" in os.environ else base
  driver = _load_driver()
  return dict(driver.run_all(out_dir, include_mutants=True))


def test_c045_artifacts_present() -> None:
  assert POLICY_RTL.is_file()
  assert DECL_FRONT_RTL.is_file()
  assert ADAPTER_RTL.is_file()
  assert PATCH_0302.is_file()
  assert (H_ROOT / "rtl/vme/unit/tb_vme_policy.sv").is_file()
  assert (H_ROOT / "rtl/vme/unit/tb_chain_decl.sv").is_file()
  for name in (
    "0302-global-whitelist-bypass.patch",
    "0302-cleared-no-restore-check.patch",
    "0302-vtzero-skip-mtd-align.patch",
    "0302-chain-skip-seed-check.patch",
    "0302-final-skip-drain-whitelist.patch",
  ):
    assert (H_ROOT / "patches/w3/mutants" / name).is_file()


def test_c045_policy_install_chain_and_table_driven_modes_pass(c045_report: dict[str, Any]) -> None:
  assert len(c045_report["adapter_rtl_sha256"]) == 64
  assert c045_report["loader_bundle"]["service_policy_setups_emitted"] == 5
  pol = c045_report["policy_clean"]
  cases = pol["cases"]
  assert cases["01_install_chain_ref_and_tail"]["pass"] is True
  assert cases["01_install_chain_ref_and_tail"]["pre_ready_closed"] is True
  assert cases["02_per_slot_table_driven_dual_ctx"]["pass"] is True
  assert cases["02_per_slot_table_driven_dual_ctx"]["tail_ok"] is True
  assert cases["02_per_slot_table_driven_dual_ctx"]["ref_rej_tail"] is True
  assert cases["02_per_slot_table_driven_dual_ctx"]["tail_rej_tk2"] is True
  assert cases["03_cleared_interblock_vset_and_restore"]["pass"] is True
  assert cases["03_cleared_interblock_vset_and_restore"]["restore_ok"] is True
  assert cases["03_cleared_interblock_vset_and_restore"]["missing_restore_rej"] is True
  assert cases["03_cleared_interblock_vset_and_restore"]["vset_in_asm_rej"] is True
  c4 = cases["04_int8_disabled_bounds_transition_frm"]
  assert c4["pass"] is True
  assert c4["int8_rej"] is True
  assert c4["bad_trans_rej"] is True
  assert c4["clamp_rej"] is True
  assert c4["narrow_ok"] is True and c4["narrow_bad_frm_rej"] is True and c4["frdyn_rej"] is True
  assert c4["arith_not_proto_fault"] is True and (c4["observed_fflags"] & 0x08) != 0
  c5 = cases["05_invalidate_bad_digest_and_c048_custom_template"]
  assert c5["pass"] is True and c5["inv_closed"] is True and c5["bad_digest_rej"] is True
  assert c5["c048_ok"] is True
  c6 = cases["06_vtzero_mtd_alignment"]
  assert c6["pass"] is True and c6["seed1_fp32_rej"] is True
  assert c6["seed2_bf16_rej"] is True and c6["seed4_ok"] is True


def test_c045_chain_decl_drain_whitelist_and_f1_to_f8_pass(c045_report: dict[str, Any]) -> None:
  chn = c045_report["chain_clean"]
  assert chn["overall_pass"] is True
  assert chn["sim_exit_code"] == 0
  cases = chn["cases"]
  assert cases["01_chain_full_lifecycle_pos"]["pass"] is True
  assert cases["01_chain_full_lifecycle_pos"]["final_no_rel"] is True
  assert cases["01_chain_full_lifecycle_pos"]["end_no_rel"] is True
  assert cases["02_single_step_first_final_and_seed"]["pass"] is True
  assert cases["02_single_step_first_final_and_seed"]["unseed_partial_neg"] is True
  assert cases["03_f7_chain_order_and_drain_wl"]["pass"] is True
  assert cases["04_f1_f2_f3_f4_pairs"]["pass"] is True
  assert cases["05_f5_f6_f8_and_a7_obs"]["pass"] is True
  pmu = chn["pmu"]
  for fg in ("f1", "f2", "f3", "f4", "f5", "f6", "f7", "f8"):
    assert pmu[fg] > 0, f"missing A7 OBS count for {fg}"
  assert pmu["redirect_sticky"] > 0 and pmu["drain_ops"] >= 3


def test_c045_paired_mutants_all_killed(c045_report: dict[str, Any]) -> None:
  kills = c045_report["mutant_kills"]
  assert kills["global_whitelist_bypass"] is True
  assert kills["cleared_no_restore_check"] is True
  assert kills["chain_skip_seed_check"] is True
  assert kills["final_skip_drain_whitelist"] is True
  assert kills["vtzero_skip_mtd_align"] is True
  assert c045_report["overall_pass"] is True
