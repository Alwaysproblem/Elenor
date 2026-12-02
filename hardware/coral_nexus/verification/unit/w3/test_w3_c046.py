"""C046 (W3-04) registered unit suite for VME BF16 numeric path, drain & cancel settlement.

Invoked by `cn unit --suite w3 --config hardware/coral_nexus/configs/cs1_c2.yaml --out <dir>`.
Runs against REAL post-0401 `RvvCore` + `Zvt` + C044 `vme_region_lease` + C033 `event_table`
+ C031 `lsu_mslot`:
  1. `tb_bf16_exec.sv`: all 30 C011 cell / tk_sequence / ablation KAT vectors bitwise
     0-tolerance + `til_tail_9x11` (99 inside / 157 outside) + controlled drain & T-62
     strict cycle order (`compute_done <= state_committed <= output_visible <= state_free
     <= region_done <= event`).
  2. `tb_bf16_narrow.sv`: all 5 C011 narrowing KAT vectors on real `vfncvtbf16.f.f.w`
     + dual-Context VME-vs-RVV flag isolation.
  3. `tb_mode_fault.sv`: 3 mandatory mode-fault groups (A: illegal fsrc_fmt full-FP32 /
     FP16 !altfmt / INT8 disabled; B: FP32-MAC seed/drain orthogonality; C: frm in {7,5,6}).
  4. `tb_cancel.sv`: 3 mandatory cancel groups (G1: stop new launch; G2: in-flight MT/LSU
     isolation + fail-terminal EV_ERROR; G3: N=1 peer RVV continuation + handoff).
  5. 4 paired fail-first RTL mutants (all 4 MUST be killed).
"""

from __future__ import annotations

import importlib.util
import os
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[5]
H_ROOT = REPO_ROOT / "hardware/coral_nexus"
DRIVER_PATH = H_ROOT / "rtl/vme/unit/c046_tb_driver.py"
PATCH_0401 = H_ROOT / "patches/w3/0401-vme-bf16-gate-drain.patch"
G0_MATRIX_MD = H_ROOT / "verification/numerics/w3_04_g0_matrix.md"


def _load_driver() -> Any:
  spec = importlib.util.spec_from_file_location("c046_tb_driver", DRIVER_PATH)
  assert spec is not None and spec.loader is not None
  mod = importlib.util.module_from_spec(spec)
  spec.loader.exec_module(mod)
  return mod


@pytest.fixture(scope="module")
def c046_report(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
  base = tmp_path_factory.mktemp("c046_w3")
  out_dir = Path(os.environ["CN_W3_C046_OUT"]) if "CN_W3_C046_OUT" in os.environ else base
  driver = _load_driver()
  return dict(driver.run_all(out_dir, include_mutants=True))


def test_c046_artifacts_present() -> None:
  assert PATCH_0401.is_file()
  assert G0_MATRIX_MD.is_file()
  for tb in ("tb_bf16_exec.sv", "tb_bf16_narrow.sv", "tb_mode_fault.sv", "tb_cancel.sv"):
    assert (H_ROOT / "rtl/vme/unit" / tb).is_file()
  for m in (
    "0401-bypass-fsrc-fmt-gate.patch",
    "0401-t62-reorder-done-commit.patch",
    "0401-cancel-allows-mt-write.patch",
    "0401-cancel-allows-new-launch.patch",
  ):
    assert (H_ROOT / "patches/w3/mutants" / m).is_file()


def test_c046_bf16_exec_kat_tail_and_t62_drain(c046_report: dict[str, Any]) -> None:
  ex = c046_report["clean"]["exec"]
  assert ex["sim_exit_code"] == 0
  assert ex["overall_pass"] is True
  assert ex["kat_total"] == 30
  assert ex["kat_passed"] == 30
  assert ex["kat_failed"] == 0
  assert ex["tail_pass"] is True
  assert ex["tail_inside_ok"] == 99
  assert ex["tail_outside_ok"] == 157
  assert ex["drain_t62_pass"] is True
  assert ex["state_free_held_owner"] is True
  assert ex["drain_l1_bf16_hex"] == "0x4000"
  assert (
    ex["t_compute_done"]
    <= ex["t_state_committed"]
    <= ex["t_output_visible"]
    <= ex["t_state_free"]
    <= ex["t_region_done"]
    <= ex["t_event"]
  )
  assert ex["t_owner_rebind"] >= ex["t_region_done"] > ex["t_state_free"]


def test_c046_bf16_narrow_and_flag_separation(c046_report: dict[str, Any]) -> None:
  nr = c046_report["clean"]["narrow"]
  assert nr["sim_exit_code"] == 0
  assert nr["overall_pass"] is True
  assert nr["narrow_total"] == 5
  assert nr["narrow_passed"] == 5
  assert nr["narrow_failed"] == 0
  assert nr["dual_ctx_sep_pass"] is True


def test_c046_mode_fault_three_groups(c046_report: dict[str, Any]) -> None:
  mf = c046_report["clean"]["mode_fault"]
  assert mf["sim_exit_code"] == 0
  assert mf["overall_pass"] is True
  assert mf["group_a1_full_fp32_pass"] is True
  assert mf["group_a2_fp16_no_altfmt_pass"] is True
  assert mf["group_a3_int8_disabled_pass"] is True
  assert mf["group_b1_fp32_seed_drain_ortho_pass"] is True
  assert mf["group_c_frm_total"] == 3
  assert mf["group_c_frm_passed"] == 3
  assert mf["group_c_frm_failed"] == 0


def test_c046_cancel_three_groups(c046_report: dict[str, Any]) -> None:
  cn = c046_report["clean"]["cancel"]
  assert cn["sim_exit_code"] == 0
  assert cn["overall_pass"] is True
  assert cn["cancel_g1_stop_new_launch_pass"] is True
  assert cn["cancel_g2_inflight_mt_lsu_pass"] is True
  assert cn["cancel_g3_n1_peer_rvv_pass"] is True


def test_c046_paired_mutants_all_killed(c046_report: dict[str, Any]) -> None:
  kills = c046_report["mutant_kills"]
  mres = c046_report["mutant_results"]
  assert kills["bypass_fsrc_fmt_gate"] is True
  assert mres["bypass_fsrc_fmt_gate"]["group_a1_full_fp32_pass"] is False
  assert mres["bypass_fsrc_fmt_gate"]["group_b1_fp32_seed_drain_ortho_pass"] is False
  assert kills["t62_reorder_done_commit"] is True
  assert (
    mres["t62_reorder_done_commit"]["t_compute_done"]
    > mres["t62_reorder_done_commit"]["t_state_committed"]
  )
  assert kills["cancel_allows_mt_write"] is True
  assert mres["cancel_allows_mt_write"]["cancel_g2_inflight_mt_lsu_pass"] is False
  assert kills["cancel_allows_new_launch"] is True
  assert mres["cancel_allows_new_launch"]["cancel_g1_stop_new_launch_pass"] is False
  assert c046_report["overall_pass"] is True
