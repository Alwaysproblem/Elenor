"""V4-26: Container live RTL smoke test for peak n4/vme3, Row 7 MFE prefetch, Row 8 last-use."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
import yaml

from hardware.coral_nexus.verification.checkers.cu_quota_check import check_v4_last_use_quota
from hardware.coral_nexus.verification.checkers.cu_v4_boundary_check import (
  BoundaryLimits,
  grade_v4_boundary,
)
from hardware.coral_nexus.verification.checkers.cu_v4_peak_diag import grade_v4_peak_pair
from hardware.coral_nexus.verification.checkers.cu_v4_profile_kernels import (
  build_all_packages,
  peak_case_map,
  profile_row_map,
)
from hardware.coral_nexus.verification.checkers.cu_v4_profile_verifier import (
  _read_jsonl_body,
  _sha256_file,
  _verify_outputs_and_flags,
  check_row8_last_use_phase_causality,
)
from hardware.coral_nexus.verification.unit.cu.run_v4_profile import _run_pair_job
from pipeline_validator.cosim.cu_capture import V4_PROBE_STREAMS
from pipeline_validator.cosim.program_prepare import load_program_release
from pipeline_validator.package.binding_ir import H

V4_BUILD_ROOT_ENV = os.environ.get("CN_CU_V4_BUILD_ROOT")
BUILDS_SYNC: Path | None = Path(V4_BUILD_ROOT_ENV) if V4_BUILD_ROOT_ENV else None


def _has_rtl_libs() -> bool:
  return BUILDS_SYNC is not None and all(
    (BUILDS_SYNC / k / "libcn_cosim.so").is_file() for k in ("v4_n1", "v4_n3", "v4_n4")
  )


def _can_dlopen() -> bool:
  if not _has_rtl_libs() or BUILDS_SYNC is None:
    return False
  import ctypes

  try:
    ctypes.CDLL(str(BUILDS_SYNC / "v4_n4/libcn_cosim.so"))
    return True
  except OSError:
    return False


@pytest.mark.skipif(
  not _can_dlopen(),
  reason=(
    "CN_CU_V4_BUILD_ROOT not set (run inside coral-nexus-builder:c002 with synchronized v4_n1..4 builds)"
  ),
)
def test_live_rtl_peak_n4_vme3_and_row8_last_use(tmp_path: Path) -> None:
  assert BUILDS_SYNC is not None
  pkgs_dir = tmp_path / "packages"
  p_case = peak_case_map()["cu_c2_n4_vme3_tk2_peak_q"]
  r8 = profile_row_map("cold")["control_w1_last_use/n3_last_use"]
  needed = {(p_case.target, p) for p in p_case.programs} | {(r8.config, p) for p in r8.programs}
  build_all_packages(pkgs_dir, only_pairs=needed)

  b_lim = {"max_beats": 262_144, "max_tickets": 512, "max_file_bytes": 256 << 20}
  e_lim = {
    "max_edges": 1 << 20,
    "max_edge_records": 1 << 20,
    "max_row_bytes": 16 << 10,
    "max_total_bytes": 512 << 20,
  }
  p_lim = {s: dict(e_lim) for s in V4_PROBE_STREAMS}

  # 1. Peak cu_c2_n4/vme3 BF16-MAC-TK2 peak_q
  pk_dir = tmp_path / "peak_vme3_q"
  res = _run_pair_job(
    {
      "kind": "peak",
      "id": p_case.name,
      "temperature": "cold",
      "label": p_case.name,
      "pair_dir": str(pk_dir),
      "builds_dir": str(BUILDS_SYNC),
      "packages_dir": str(pkgs_dir),
      "batch_id": "1" * 32,
      "launch_nonce": "2" * 32,
      "registration_sha256": "a" * 64,
      "normal_nonce": "3" * 32,
      "passive_nonce": "4" * 32,
      "boundary_limits": b_lim,
      "edge_limits": e_lim,
      "probe_limits": p_lim,
    }
  )
  assert res["status"] == "OK", res
  slot_pkgs = {
    slot: load_program_release(
      pkgs_dir / p_case.target / prog / "release.yaml",
      pkgs_dir / p_case.target / prog,
      config_path=H / f"configs/{p_case.target}.yaml",
    ).packages[slot]
    for slot, prog in zip("AB", p_case.programs, strict=True)
  }
  brep = grade_v4_boundary(
    pk_dir / "normal",
    pk_dir / "passive",
    waves=p_case.waves,
    packages=slot_pkgs,
    workload="peak",
    temperature="cold",
    expected_program_epoch=0,
    limits=BoundaryLimits(**b_lim),
    provider_kind=p_case.provider_kind,
  )
  _verify_outputs_and_flags(pk_dir, p_case.to_profile_row(), slot_pkgs)
  target_cfg = yaml.safe_load((H / f"configs/{p_case.target}.yaml").read_bytes())
  diag = grade_v4_peak_pair(
    case=p_case,
    pair=pk_dir,
    boundary_report=brep,
    target=target_cfg,
    library_sha256=_sha256_file(BUILDS_SYNC / "v4_n4/libcn_cosim.so"),
    packages=slot_pkgs,
    run_sha256=_sha256_file(pk_dir / "passive/manifest.json"),
  )
  assert diag["held_through_grant"] is True
  assert diag["held_through_work"] is True
  assert diag["companion_vme2_events_during_vme3_burst"] == 0
  assert diag["r5_verified_parents"] == 16

  # 2. Row 8 n3_last_use early overlap
  r8_dir = tmp_path / "r8_n3_lu"
  res8 = _run_pair_job(
    {
      "kind": "measurement",
      "id": r8.row_key,
      "temperature": "cold",
      "label": r8.row_key,
      "pair_dir": str(r8_dir),
      "builds_dir": str(BUILDS_SYNC),
      "packages_dir": str(pkgs_dir),
      "batch_id": "1" * 32,
      "launch_nonce": "2" * 32,
      "registration_sha256": "a" * 64,
      "normal_nonce": "5" * 32,
      "passive_nonce": "6" * 32,
      "boundary_limits": b_lim,
      "edge_limits": e_lim,
      "probe_limits": p_lim,
    }
  )
  assert res8["status"] == "OK", res8
  w1_rows = _read_jsonl_body(r8_dir / "passive/probe/w1_budget.jsonl")
  qres = check_v4_last_use_quota(w1_rows, instances=3, require_early_overlap=True)
  assert len(qres["early_overlap_pairs"]) >= 1
  caus = check_row8_last_use_phase_causality(w1_rows)
  assert caus["checked_owners"] == 2
