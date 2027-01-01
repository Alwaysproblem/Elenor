"""Targeted R07 & R08 P1 acceptance tests (anti-downgrade, strict pins, real r3/AT-04, mutants).

Zero RTL simulation, zero full batch, zero full suite:
- R07 anti-downgrade & strict registration:
  * New full-scope witnesses MUST carry `registration_mode: strict_v4_25_r07_r08`, complete
    non-empty real-slot `program` pins (`release_yaml_sha256`, `slot_freeze_sha256`, `elf_sha256`,
    `package_hash`, `policy_sha256`), complete `input_sha256` pins for all 24 general subcases and
    all 4 `triple_lmd` subcases (including composed `release_A`/`release_B` on N=3), and AT-04
    pre-capture control pins.
  * Deleting `registration_mode`, passing `arch_spec={}`, emptying `program:{}` / `input_sha256:{}`,
    or omitting any executed slot/input fails closed (`input_error`, exit 3).
  * Single published historical r3 witness digest (`15869389...`) is allowed ONLY for readonly
    historical re-evaluation (never `prepare` or `readonly=False`), and the original R01
    `alias-input` counterexample reaches `cancel_reset_reuse_n1/active_mac` and fails on `Y.bin`.
- R07 6-cell `{left,right,dual} x {vrf,preload}` + triple-LMD + AT-04 positive & negative controls:
  * Pristine real r3 rows (11 general + 4 triple-LMD) and new AT-04 controls pass strict pins.
  * Balanced 6-cell swap, left/right role swap, wrong ELF/policy/package/input pins, composed N=3
    slot B tamper/swap, empty/unknown/weakened `triple_lmd` `subcases` all fail precisely.
- R08 A1 split tail witnesses (`12x11x5` `5xTK1` sNaN prefill/non-overwrite/readback/masks +
  active-sNaN NV contrast, and `16x16x5` `TK2+TK2+TK1` per-parent count/order/width/MAC/PE/return).
"""

from __future__ import annotations

import copy
import hashlib
import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError
from hardware.coral_nexus.verification.checkers.cu_v4_examples_verifier import (
  VerifierError,
  _check_at03_raw,
  _check_at04_raw,
  _check_at06_rvv_raw,
  _check_cancel_reset_raw,
  _check_general_v4_raw,
  _check_last_use_raw,
  _check_legacy_cs1_matmul_raw,
  _check_legacy_cs1_rvv_raw,
  _check_legacy_g1_gates_raw,
  _check_refusal_evidence,
  _check_repair_p1_05_raw,
  _check_triple_lmd_raw,
  _prepare_launch_from_root,
  load_and_verify_witness,
  prepare_v4_examples,
  verify_v4_examples_and_matrix,
)
from hardware.coral_nexus.verification.checkers.cu_v4_r07_r08_check import (
  AUTHORITATIVE_AMENDMENTS_SHA256,
  BF16_SNAN_U16,
  HISTORICAL_PUBLISHED_R3_WITNESS_SHA256,
  REQUIRED_GENERAL_SUBCASE_CONTRACTS,
  REQUIRED_TRIPLE_LMD_CONTRACTS,
  R07R08CheckError,
  _expected_pe_shapes_for_parent,
  resolve_general_row_contracts,
  resolve_triple_lmd_row_contract,
  validate_witness_approval_and_contracts,
  verify_tail_subcase_r08,
)
from hardware.coral_nexus.verification.checkers.cu_v4_regrade import regrade_v4_pair
from hardware.coral_nexus.verification.checkers.cu_v4_row_contracts import (
  CANCEL_PRECAPTURE_SPECS,
  validate_full_38_row_coverage,
)
from hardware.coral_nexus.verification.oracle.cu_v4_arch_oracle import build_triple_lmd_flat_inputs
from hardware.coral_nexus.verification.unit.cu.collect_v4_architecture import (
  collect_generalization_and_repairs,
  prepare_r07_precapture_bundle,
)
from hardware.coral_nexus.verification.unit.cu.collect_v4_refusals import collect_at04_refusals
from hardware.coral_nexus.verification.unit.cu.register_v4_25_witness import (
  PENDING_APPROVAL_SENTINEL,
  build_v4_25_witness_draft,
)
from pipeline_validator.cosim.run import REPO_ROOT, CosimInputError

R3_ROOT = REPO_ROOT / "out/coral_nexus/n4-examples/attempt-v4-25-r3"
R3_WITNESS = REPO_ROOT / "out/coral_nexus/n4-examples/witness-v4-25-r3-external.yaml"
BUILDS_SYNC_R3 = REPO_ROOT / "out/coral_nexus/n4-examples/builds_sync_r3"
GATES_R3_SOURCES = REPO_ROOT / "out/coral_nexus/n4-examples/gates_r3/sources_verify/sources_report.json"
GATES_R3_G1_CU = REPO_ROOT / "out/coral_nexus/n4-examples/gates_r3/gate_g1_cu/g1_gate_report.json"
NEW_AT04_ROOT = REPO_ROOT / "out/coral_nexus/V4-fix/r06_p1_attempt_001"
ALIAS_INPUT = REPO_ROOT / "out/coral_nexus/V4-review-a445c91-7n9h2p_v/alias-input"
R4_DRAFT_DIR = REPO_ROOT / "out/coral_nexus/V4-fix/r07_final_precapture_attempt_001"
R4_PRECAPTURE_MAP = R4_DRAFT_DIR / "precapture/arch_precapture_map.yaml"
R4_PRECAPTURE_PKGS = R4_DRAFT_DIR / "precapture/packages"
R4_DRAFT_PATH = R4_DRAFT_DIR / "witness-v4-25-r4-draft.yaml"
REG_SCRIPT = REPO_ROOT / "hardware/coral_nexus/verification/unit/cu/register_v4_25_witness.py"

_SIX_CELL_ROW = {
  "id": "gen_matmul_rvv_left_and_right_vrf_preload",
  "raw_relpath": "architecture/gen_matmul_rvv_left_and_right_vrf_preload",
}
_TAIL_ROW = {
  "id": "gen_non_square_two_axis_and_tail_12x11x5",
  "raw_relpath": "architecture/gen_non_square_two_axis_and_tail_12x11x5",
}
_AT03_ROW = {
  "id": "at03_v4_custom_fusion_and_general_programs",
  "raw_relpath": "architecture/at03_v4_custom_fusion_and_general_programs",
}
_AT04_ROW = {
  "id": "at04_v4_entry_and_move_ownership",
  "raw_relpath": "architecture/at04_v4_entry_and_move_ownership",
}
_P101_ROW = {
  "id": "repair_p1_01_dynamic_order_and_select",
  "raw_relpath": "architecture/repair_p1_01_dynamic_order_and_select",
}
_TRIPLE_N1_ROW = {
  "id": "triple_lmd_n1",
  "raw_relpath": "architecture/triple_lmd_n1",
  "required_instances": [0],
}
_TRIPLE_N3_ROW = {
  "id": "triple_lmd_n3_2plus1",
  "raw_relpath": "architecture/triple_lmd_n3_2plus1",
  "required_instances": [0, 1, 2],
}
_TRIPLE_N4_ROW = {
  "id": "triple_lmd_n4_2plus2",
  "raw_relpath": "architecture/triple_lmd_n4_2plus2",
  "required_instances": [0, 1, 2, 3],
}


def _sha256_bytes(b: bytes) -> str:
  return hashlib.sha256(b).hexdigest()


def _sha256_file(p: Path) -> str:
  return _sha256_bytes(p.read_bytes())


_CACHED_STRICT_DRAFT: dict[str, Any] | None = None


def _approved_strict_witness_doc(tmp_path: Path) -> tuple[dict[str, Any], dict[str, Any]]:
  """Build an in-memory approved strict witness copy (never persisted as an approved delivery)."""
  global _CACHED_STRICT_DRAFT
  if _CACHED_STRICT_DRAFT is None:
    if R4_PRECAPTURE_MAP.is_file() and R4_PRECAPTURE_PKGS.is_dir():
      _CACHED_STRICT_DRAFT = build_v4_25_witness_draft(
        batch_id="v4-25-r4-pytest-batch",
        attempt_id="attempt-v4-25-r4",
        launch_nonce="v4-25-r4-pytest-nonce-0001",
        baseline_witness=R3_WITNESS,
        baseline_witness_sha256=HISTORICAL_PUBLISHED_R3_WITNESS_SHA256,
        builds_sync_dir=BUILDS_SYNC_R3,
        sources_report=GATES_R3_SOURCES,
        g1_cu_report=GATES_R3_G1_CU,
        packages_dir=R4_PRECAPTURE_PKGS,
        arch_precapture_map=R4_PRECAPTURE_MAP,
      )
    else:
      _CACHED_STRICT_DRAFT = build_v4_25_witness_draft(
        batch_id="v4-25-r4-pytest-batch",
        attempt_id="attempt-v4-25-r4",
        launch_nonce="v4-25-r4-pytest-nonce-0001",
        baseline_witness=R3_WITNESS,
        baseline_witness_sha256=HISTORICAL_PUBLISHED_R3_WITNESS_SHA256,
        builds_sync_dir=BUILDS_SYNC_R3,
        sources_report=GATES_R3_SOURCES,
        g1_cu_report=GATES_R3_G1_CU,
        prepare_arch_from_source=tmp_path / "src_precapture",
      )
  approved = copy.deepcopy(_CACHED_STRICT_DRAFT)
  approved["registration_status"] = "APPROVED"
  approved["approved_by"] = "pytest-in-memory-strict-probe"
  validate_witness_approval_and_contracts(approved, allow_historical_regrade=False)
  return approved, approved["architecture_scope"]


def _stage_triple_with_inputs(tmp_path: Path, name: str, row_id: str, bkey: str) -> Path:
  root = _stage_arch_row(tmp_path, name, row_id, (bkey,))
  in_dir = root / "architecture" / row_id / "full_pool_inputs"
  in_dir.mkdir(parents=True, exist_ok=True)
  for nm, data in build_triple_lmd_flat_inputs(row_id).items():
    (in_dir / f"{nm}.bin").write_bytes(data)
  return root


def _historical_r3_arch_spec(tmp_path: Path) -> dict[str, Any]:
  loaded, sha = load_and_verify_witness(
    R3_WITNESS, HISTORICAL_PUBLISHED_R3_WITNESS_SHA256, tmp_path / "hist_E", allow_historical_regrade=True
  )
  assert sha == HISTORICAL_PUBLISHED_R3_WITNESS_SHA256
  return loaded["architecture_scope"]


def _stage_arch_row(tmp_path: Path, name: str, row_id: str, builds: tuple[str, ...] = ("v4_n4",)) -> Path:
  """Create a minimal isolated copy of one r3 architecture row with symlink-free configs & builds."""
  root = tmp_path / name
  shutil.copytree(R3_ROOT / "configs", root / "configs")
  for bkey in builds:
    src_b = R3_ROOT / "builds_sync" / bkey
    dst_b = root / "builds_sync" / bkey
    dst_b.mkdir(parents=True, exist_ok=True)
    for fn in ("libcn_cosim.so", "build_meta.json", "provider_readback.json"):
      if (src_b / fn).is_file():
        shutil.copy2(src_b / fn, dst_b / fn)
    mat_src = src_b / "work/materialize_manifest.json"
    if mat_src.is_file():
      (dst_b / "work").mkdir(parents=True, exist_ok=True)
      shutil.copy2(mat_src, dst_b / "work/materialize_manifest.json")
  shutil.copytree(R3_ROOT / "architecture" / row_id, root / "architecture" / row_id)
  return root


def _stage_new_at04(tmp_path: Path, name: str) -> Path:
  """Stage new AT-04 controls + r3 N=1..4 v4_entry & builds_sync libraries."""
  root = tmp_path / name
  shutil.copytree(NEW_AT04_ROOT / "configs", root / "configs")
  shutil.copytree(
    NEW_AT04_ROOT / "architecture/at04_v4_entry_and_move_ownership",
    root / "architecture/at04_v4_entry_and_move_ownership",
  )
  for n in (1, 2, 3, 4):
    shutil.copytree(
      R3_ROOT / f"architecture/at01_v4_single_ctx_multi_vme/n{n}",
      root / f"architecture/at01_v4_single_ctx_multi_vme/n{n}",
    )
    bdir = root / f"builds_sync/v4_n{n}"
    bdir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(BUILDS_SYNC_R3 / f"v4_n{n}/libcn_cosim.so", bdir / "libcn_cosim.so")
  return root


def _refresh_report_evidence_sha(cap_dir: Path) -> None:
  rep_p = cap_dir / "report.json"
  if not rep_p.is_file():
    return
  rep = json.loads(rep_p.read_text(encoding="utf-8"))
  ev = rep.get("evidence_sha256")
  if isinstance(ev, dict):
    for rel_k in list(ev):
      fp = cap_dir / rel_k
      if fp.is_file():
        ev[rel_k] = _sha256_file(fp)
    rep_p.write_text(json.dumps(rep, indent=2, sort_keys=True) + "\n", encoding="utf-8")


# ---------------------------------------------------------------------------
# 1. R07 Controlled External Witness Generator, Strict Pins & Anti-Self-Sign
# ---------------------------------------------------------------------------


@pytest.mark.skipif(
  not (R3_WITNESS.is_file() and BUILDS_SYNC_R3.is_dir()),
  reason="read-only r3 baseline or builds_sync_r3 not present",
)
def test_r07_controlled_witness_generator_strict_pins_and_anti_circularity(tmp_path: Path) -> None:
  """Draft witness requires complete pre-capture pins, refuses captures/self-sign, never creates <E>."""
  target_attempt = tmp_path / "nonexistent-attempt-v4-25-r4"
  if R4_PRECAPTURE_MAP.is_file() and R4_PRECAPTURE_PKGS.is_dir():
    pre_map = R4_PRECAPTURE_MAP
    pkgs_arg = R4_PRECAPTURE_PKGS
  else:
    pre_dir = tmp_path / "fresh_precapture"
    pre_map = prepare_r07_precapture_bundle(pre_dir, build_five_example_packages=True)
    pkgs_arg = pre_dir / "packages"

  # A. Refuses omitting --arch-precapture-map / --prepare-arch-from-source (no empty-pin draft!).
  no_map_cli = subprocess.run(
    [
      sys.executable,
      str(REG_SCRIPT),
      "--out",
      str(tmp_path / "bad_no_map.yaml"),
      "--attempt-root",
      str(target_attempt),
      "--batch-id",
      "v4-25-r4-test-batch",
      "--attempt-id",
      "attempt-v4-25-r4",
      "--launch-nonce",
      "v4-25-r4-nonce-0001",
      "--baseline-witness",
      str(R3_WITNESS),
      "--baseline-witness-sha256",
      HISTORICAL_PUBLISHED_R3_WITNESS_SHA256,
    ],
    capture_output=True,
    text=True,
    check=False,
  )
  assert no_map_cli.returncode == 3, f"expected exit 3 when pre-capture pins omitted: {no_map_cli.stderr}"

  # B. Refuses writing draft inside --attempt-root (R1) AND does not create target_attempt!
  inside_cli = subprocess.run(
    [
      sys.executable,
      str(REG_SCRIPT),
      "--out",
      str(target_attempt / "witness_bad.yaml"),
      "--attempt-root",
      str(target_attempt),
      "--batch-id",
      "v4-25-r4-test-batch",
      "--attempt-id",
      "attempt-v4-25-r4",
      "--launch-nonce",
      "v4-25-r4-nonce-0001",
      "--baseline-witness",
      str(R3_WITNESS),
      "--baseline-witness-sha256",
      HISTORICAL_PUBLISHED_R3_WITNESS_SHA256,
      "--builds-sync-dir",
      str(BUILDS_SYNC_R3),
      "--sources-report",
      str(GATES_R3_SOURCES),
      "--g1-cu-report",
      str(GATES_R3_G1_CU),
      "--packages-dir",
      str(pkgs_arg),
      "--arch-precapture-map",
      str(pre_map),
    ],
    capture_output=True,
    text=True,
    check=False,
  )
  assert inside_cli.returncode == 3, f"expected R1 exit 3: {inside_cli.stderr}"
  assert not target_attempt.exists(), "register_v4_25_witness must NEVER create target attempt_root!"

  # C. Generates full strict draft outside target_attempt using r3 witness + builds_sync_r3 + precapture.
  draft_p = tmp_path / "witness-v4-25-r4-draft.yaml"
  ok_cli = subprocess.run(
    [
      sys.executable,
      str(REG_SCRIPT),
      "--out",
      str(draft_p),
      "--attempt-root",
      str(target_attempt),
      "--batch-id",
      "v4-25-r4-test-batch",
      "--attempt-id",
      "attempt-v4-25-r4",
      "--launch-nonce",
      "v4-25-r4-nonce-0001",
      "--baseline-witness",
      str(R3_WITNESS),
      "--baseline-witness-sha256",
      HISTORICAL_PUBLISHED_R3_WITNESS_SHA256,
      "--builds-sync-dir",
      str(BUILDS_SYNC_R3),
      "--sources-report",
      str(GATES_R3_SOURCES),
      "--g1-cu-report",
      str(GATES_R3_G1_CU),
      "--packages-dir",
      str(pkgs_arg),
      "--arch-precapture-map",
      str(pre_map),
    ],
    capture_output=True,
    text=True,
    check=False,
  )
  assert ok_cli.returncode == 0, ok_cli.stderr
  assert not target_attempt.exists(), "formal target attempt_root must remain uncreated!"
  cli_out = json.loads(ok_cli.stdout)
  assert cli_out["status"] == PENDING_APPROVAL_SENTINEL
  assert cli_out["self_signed"] is False
  assert cli_out["general_subcase_rows"] == len(REQUIRED_GENERAL_SUBCASE_CONTRACTS)
  assert cli_out["general_subcases_pinned"] == 24
  assert cli_out["triple_lmd_rows"] == len(REQUIRED_TRIPLE_LMD_CONTRACTS)
  assert cli_out["triple_lmd_subcases_pinned"] == 4
  assert cli_out["arch_oracle_groups"] == 4
  assert cli_out["arch_oracle_units_pinned"] == 8
  assert cli_out["at04_policy_artifacts_pinned"] == 2
  assert cli_out["at04_live_rtl_controls_pinned"] == 8

  draft_doc = yaml.safe_load(draft_p.read_bytes())
  prov = draft_doc["registration_provenance"]
  assert prov["raw_capture_streams_read"] is False
  assert prov["builds_sync_verified"] is True
  assert prov["sources_report_verified"] is True
  assert prov["packages_verified"] is True

  # Unapproved draft MUST be rejected by load_and_verify_witness!
  with pytest.raises(VerifierError, match=r"unapproved|APPROVED") as exc_draft:
    load_and_verify_witness(draft_p, cli_out["draft_sha256"], target_attempt)
  assert exc_draft.value.exit_code == 3

  # Once independently approved, 6-cell + triple-LMD (with persisted inputs) + new AT-04 ALL PASS!
  approved_doc = copy.deepcopy(draft_doc)
  approved_doc["registration_status"] = "APPROVED"
  approved_doc["approved_by"] = "independent-reviewer-test"
  app_p = tmp_path / "witness-v4-25-r4-approved.yaml"
  app_bytes = yaml.safe_dump(approved_doc, sort_keys=False).encode("utf-8")
  app_p.write_bytes(app_bytes)
  loaded, _sha = load_and_verify_witness(app_p, _sha256_bytes(app_bytes), target_attempt)
  arch_spec = loaded["architecture_scope"]
  if R3_ROOT.is_dir():
    res_six = _check_general_v4_raw(R3_ROOT, _SIX_CELL_ROW, arch_spec, {}, {}, set())
    assert res_six["verdict"] == "PASS"
    assert res_six["cross_subcase_invariants"]["distinct_six_cell_elfs"] == 6
    # Raw r3 triple_lmd lacks persisted inputs -> MUST fail closed (INCOMPLETE) under strict mode!
    with pytest.raises(VerifierError, match="missing persisted raw inputs") as exc_miss_in:
      _check_triple_lmd_raw(R3_ROOT, _TRIPLE_N1_ROW, arch_spec, {}, {}, set())
    assert exc_miss_in.value.exit_code == 2
    # Staged copies with persisted inputs pass strict mode!
    tn1_staged = _stage_triple_with_inputs(tmp_path, "tn1_strict_ok", "triple_lmd_n1", "v4_n1")
    res_tn1 = _check_triple_lmd_raw(tn1_staged, _TRIPLE_N1_ROW, arch_spec, {}, {}, set())
    assert res_tn1["verdict"] == "PASS" and res_tn1["subcases"]["full_pool"]["triple_by_inst"] == {"0": 6}
    tn3_staged = _stage_triple_with_inputs(tmp_path, "tn3_strict_ok", "triple_lmd_n3_2plus1", "v4_n3")
    res_tn3 = _check_triple_lmd_raw(tn3_staged, _TRIPLE_N3_ROW, arch_spec, {}, {}, set())
    assert res_tn3["verdict"] == "PASS" and res_tn3["subcases"]["full_pool"]["triple_by_inst"] == {
      "0": 4,
      "1": 6,
      "2": 6,
    }
  if NEW_AT04_ROOT.is_dir() and R3_ROOT.is_dir():
    at04_staged = _stage_new_at04(tmp_path, "at04_pristine")
    res_at04 = _check_at04_raw(at04_staged, _AT04_ROW, arch_spec, {}, {}, set())
    assert res_at04["verdict"] == "PASS"
    assert res_at04["at04_control_pins"] == {"policy_artifacts_pinned": 2, "live_rtl_controls_pinned": 8}

  # D. Anti-circularity: captured attempt directory or passive/ path MUST fail closed!
  if R3_ROOT.is_dir():
    with pytest.raises(VerifierError, match="forbidden capture artifact"):
      build_v4_25_witness_draft(
        batch_id="v4-25-r4-bad-pre",
        attempt_id="attempt-v4-25-r4-bad-pre",
        launch_nonce="v4-25-r4-bad-pre-nonce",
        precapture_root=R3_ROOT,
        arch_precapture_map=pre_map,
      )
    bad_map_p = tmp_path / "bad_arch_map.yaml"
    bad_map_p.write_text(
      yaml.safe_dump(
        {
          "subcase_contracts": {
            "gen_matmul_rvv_left_and_right_vrf_preload": {
              "left_local_preload": {
                "release_dir": str(
                  R3_ROOT
                  / "architecture/gen_matmul_rvv_left_and_right_vrf_preload/left_local_preload/passive"
                ),
                "inputs_dir": str(
                  R3_ROOT
                  / "architecture/gen_matmul_rvv_left_and_right_vrf_preload/left_local_preload_inputs"
                ),
              }
            }
          },
          "triple_lmd_contracts": {},
        }
      ),
      encoding="utf-8",
    )
    with pytest.raises(VerifierError, match="capture/raw-stream"):
      build_v4_25_witness_draft(
        batch_id="v4-25-r4-bad-map",
        attempt_id="attempt-v4-25-r4-bad",
        launch_nonce="v4-25-r4-bad-nonce",
        baseline_witness=R3_WITNESS,
        baseline_witness_sha256=HISTORICAL_PUBLISHED_R3_WITNESS_SHA256,
        arch_precapture_map=bad_map_p,
      )


# ---------------------------------------------------------------------------
# 2. R07 Anti-Downgrade, Empty-Pin Rejection & Single Historical Digest Gate
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not R3_WITNESS.is_file(), reason="read-only r3 witness not present")
def test_r07_anti_downgrade_empty_pins_and_removed_registration_rejected(tmp_path: Path) -> None:
  """Deleting registration_mode, passing {}, or emptying/omitting program/input pins MUST fail."""
  doc, _arch_spec = _approved_strict_witness_doc(tmp_path)

  mutations: list[tuple[str, Any]] = [
    ("delete_registration_mode", lambda d: d.pop("registration_mode")),
    ("none_registration_mode", lambda d: d.__setitem__("registration_mode", None)),
    ("empty_architecture_scope", lambda d: d.__setitem__("architecture_scope", {})),
    ("drop_subcase_contracts", lambda d: d["architecture_scope"].pop("subcase_contracts")),
    ("empty_subcase_contracts", lambda d: d["architecture_scope"].__setitem__("subcase_contracts", {})),
    ("drop_triple_lmd_contracts", lambda d: d["architecture_scope"].pop("triple_lmd_contracts")),
    (
      "empty_triple_lmd_contracts",
      lambda d: d["architecture_scope"].__setitem__("triple_lmd_contracts", {}),
    ),
    ("drop_at04_control_pins", lambda d: d["architecture_scope"].pop("at04_control_pins")),
    ("empty_at04_control_pins", lambda d: d["architecture_scope"].__setitem__("at04_control_pins", {})),
    (
      "spoof_historical_marker_in_yaml",
      lambda d: d["architecture_scope"].__setitem__(
        "__r07_historical_regrade_marker__", HISTORICAL_PUBLISHED_R3_WITNESS_SHA256
      ),
    ),
    (
      "remove_six_cell_program_pin",
      lambda d: d["architecture_scope"]["subcase_contracts"]["gen_matmul_rvv_left_and_right_vrf_preload"][
        "left_local_vrf"
      ].pop("program"),
    ),
    (
      "empty_six_cell_program_pin",
      lambda d: d["architecture_scope"]["subcase_contracts"]["gen_matmul_rvv_left_and_right_vrf_preload"][
        "left_local_vrf"
      ].__setitem__("program", {}),
    ),
    (
      "empty_program_slots",
      lambda d: d["architecture_scope"]["subcase_contracts"]["gen_matmul_rvv_left_and_right_vrf_preload"][
        "left_local_vrf"
      ]["program"].__setitem__("slots", {}),
    ),
    (
      "partial_slot_pin_missing_policy",
      lambda d: d["architecture_scope"]["subcase_contracts"]["gen_matmul_rvv_left_and_right_vrf_preload"][
        "left_local_vrf"
      ]["program"]["slots"]["A"].pop("policy_sha256"),
    ),
    (
      "unknown_slot_pin_key",
      lambda d: d["architecture_scope"]["subcase_contracts"]["gen_matmul_rvv_left_and_right_vrf_preload"][
        "left_local_vrf"
      ]["program"]["slots"]["A"].__setitem__("bogus_hash", "0" * 64),
    ),
    (
      "missing_executed_slot_b_on_dual",
      lambda d: d["architecture_scope"]["subcase_contracts"]["gen_ex5_stage2_local_preload_control"][
        "dual"
      ]["program"]["slots"].pop("B"),
    ),
    (
      "remove_six_cell_input_sha256",
      lambda d: d["architecture_scope"]["subcase_contracts"]["gen_matmul_rvv_left_and_right_vrf_preload"][
        "right_local_preload"
      ].pop("input_sha256"),
    ),
    (
      "empty_six_cell_input_sha256",
      lambda d: d["architecture_scope"]["subcase_contracts"]["gen_matmul_rvv_left_and_right_vrf_preload"][
        "right_local_preload"
      ].__setitem__("input_sha256", {}),
    ),
    (
      "missing_input_key_B",
      lambda d: d["architecture_scope"]["subcase_contracts"]["gen_matmul_rvv_left_and_right_vrf_preload"][
        "right_local_preload"
      ]["input_sha256"].pop("B"),
    ),
    (
      "remove_triple_n1_program",
      lambda d: d["architecture_scope"]["triple_lmd_contracts"]["triple_lmd_n1"]["subcases"][
        "full_pool"
      ].pop("program"),
    ),
    (
      "remove_triple_n3_slot_b_program",
      lambda d: d["architecture_scope"]["triple_lmd_contracts"]["triple_lmd_n3_2plus1"]["subcases"][
        "full_pool"
      ]["program"]["slots"].pop("B"),
    ),
    (
      "remove_triple_n3_input_sha256",
      lambda d: d["architecture_scope"]["triple_lmd_contracts"]["triple_lmd_n3_2plus1"]["subcases"][
        "full_pool"
      ].pop("input_sha256"),
    ),
    (
      "missing_triple_n2_ctx1_input",
      lambda d: d["architecture_scope"]["triple_lmd_contracts"]["triple_lmd_n2_1plus1"]["subcases"][
        "full_pool"
      ]["input_sha256"].pop("ctx1_B"),
    ),
    (
      "duplicate_six_cell_elf_pin",
      lambda d: d["architecture_scope"]["subcase_contracts"]["gen_matmul_rvv_left_and_right_vrf_preload"][
        "right_local_vrf"
      ]["program"]["slots"]["A"].__setitem__(
        "elf_sha256",
        d["architecture_scope"]["subcase_contracts"]["gen_matmul_rvv_left_and_right_vrf_preload"][
          "left_local_vrf"
        ]["program"]["slots"]["A"]["elf_sha256"],
      ),
    ),
    (
      "identical_n3_composed_slot_a_and_b",
      lambda d: d["architecture_scope"]["triple_lmd_contracts"]["triple_lmd_n3_2plus1"]["subcases"][
        "full_pool"
      ]["program"]["slots"].__setitem__(
        "B",
        copy.deepcopy(
          d["architecture_scope"]["triple_lmd_contracts"]["triple_lmd_n3_2plus1"]["subcases"]["full_pool"][
            "program"
          ]["slots"]["A"]
        ),
      ),
    ),
    ("unapproved_prefix", lambda d: d.__setitem__("approved_by", "PENDING_LATER")),
    ("self_signed_true", lambda d: d.__setitem__("self_signed", True)),
    (
      "empty_triple_subs",
      lambda d: d["architecture_scope"]["triple_lmd_contracts"]["triple_lmd_n1"].__setitem__(
        "subcases", {}
      ),
    ),
    (
      "weaken_preload_to_vrf",
      lambda d: d["architecture_scope"]["subcase_contracts"]["gen_matmul_rvv_left_and_right_vrf_preload"][
        "left_local_preload"
      ].__setitem__("chain_sources", ["vrf"]),
    ),
    (
      "weaken_tail_schedule",
      lambda d: d["architecture_scope"]["subcase_contracts"]["gen_non_square_two_axis_and_tail_12x11x5"][
        "tail_16x16x5_221"
      ]["tail_contract"].__setitem__("tk_schedule", [1, 1, 1, 1, 1]),
    ),
  ]
  for name, mutate in mutations:
    m = copy.deepcopy(doc)
    mutate(m)
    with pytest.raises(R07R08CheckError) as exc:
      validate_witness_approval_and_contracts(m, allow_historical_regrade=True)
    assert exc.value.verdict == "input_error", f"{name}: got {exc.value.verdict}"

  # Deleting registration_mode via load_and_verify_witness MUST fail even in historical mode!
  stripped = copy.deepcopy(doc)
  stripped.pop("registration_mode")
  stripped_p = tmp_path / "stripped_reg_mode.yaml"
  stripped_b = yaml.safe_dump(stripped, sort_keys=False).encode("utf-8")
  stripped_p.write_bytes(stripped_b)
  with pytest.raises(VerifierError, match="requires registration_mode") as exc_strip:
    load_and_verify_witness(
      stripped_p, _sha256_bytes(stripped_b), tmp_path / "e_strip", allow_historical_regrade=True
    )
  assert exc_strip.value.exit_code == 3

  # Passing `{}` directly to row contract resolvers or raw checkers MUST fail closed (input_error)!
  with pytest.raises(R07R08CheckError, match="strict registration required") as e_rg:
    resolve_general_row_contracts("gen_matmul_rvv_left_and_right_vrf_preload", {})
  assert e_rg.value.verdict == "input_error"
  with pytest.raises(R07R08CheckError, match="strict registration required") as e_rt:
    resolve_triple_lmd_row_contract("triple_lmd_n1", {})
  assert e_rt.value.verdict == "input_error"
  if R3_ROOT.is_dir():
    with pytest.raises(VerifierError, match="strict registration required") as e_cg:
      _check_general_v4_raw(R3_ROOT, _SIX_CELL_ROW, {}, {}, {}, set())
    assert e_cg.value.exit_code == 3
    with pytest.raises(VerifierError, match="strict registration required") as e_ct:
      _check_triple_lmd_raw(R3_ROOT, _TRIPLE_N1_ROW, {}, {}, {}, set())
    assert e_ct.value.exit_code == 3


@pytest.mark.skipif(
  not (R3_WITNESS.is_file() and R3_ROOT.is_dir() and ALIAS_INPUT.is_dir()),
  reason="read-only r3 witness, r3 root, or alias-input counterexample not present",
)
def test_r07_historical_r3_digest_readonly_only_and_r01_alias_reaches_target_check(tmp_path: Path) -> None:
  """Published r3 digest (15869389...) is readonly-historical-only and lets R01 alias reach target."""
  # 1. Default load_and_verify_witness (allow_historical_regrade=False) & prepare MUST reject r3!
  with pytest.raises(VerifierError, match="ONLY for readonly historical re-evaluation") as exc_def:
    load_and_verify_witness(R3_WITNESS, HISTORICAL_PUBLISHED_R3_WITNESS_SHA256, tmp_path / "new_E")
  assert exc_def.value.exit_code == 3

  with pytest.raises(VerifierError, match="ONLY for readonly historical re-evaluation") as exc_prep:
    prepare_v4_examples(
      tmp_path / "new_prep_E", R3_WITNESS, HISTORICAL_PUBLISHED_R3_WITNESS_SHA256, check_disasm=False
    )
  assert exc_prep.value.exit_code == 3

  # 2. A 1-byte modified copy of r3 witness (digest != 15869389...) MUST fail even in historical mode!
  r3_mod = yaml.safe_load(R3_WITNESS.read_bytes())
  r3_mod["batch_id"] = "forged-r3-clone-batch"
  r3_mod_p = tmp_path / "forged_r3.yaml"
  r3_mod_b = yaml.safe_dump(r3_mod, sort_keys=False).encode("utf-8")
  r3_mod_p.write_bytes(r3_mod_b)
  with pytest.raises(VerifierError, match="requires registration_mode") as exc_mod:
    load_and_verify_witness(
      r3_mod_p, _sha256_bytes(r3_mod_b), tmp_path / "hist_mod_E", allow_historical_regrade=True
    )
  assert exc_mod.value.exit_code == 3

  # 3. Real top-level verify_v4_examples_and_matrix on minimal isolated r3 + alias-input overlay:
  #    - readonly=False MUST reject historical r3 witness!
  #    - readonly=True MUST authenticate historical r3 witness, REACH cancel_reset_reuse_n1/active_mac,
  #      and fail with exact R01 `unwitnessed extra file in normal/: Y.bin` (input_error, exit 3)!
  iso = tmp_path / "iso_r3_alias"
  for sub in ("sources", "configs", "packages", "inputs", "plans"):
    shutil.copytree(R3_ROOT / sub, iso / sub)
  for bsub in ("build", "builds_sync"):
    shutil.copytree(R3_ROOT / bsub, iso / bsub)
  for pkg in ("v4_25_n1_mid_dma_load", "v4_25_n1_active_mac"):
    shutil.copytree(R3_ROOT / "architecture/_cancel_pkgs" / pkg, iso / "architecture/_cancel_pkgs" / pkg)
  shutil.copytree(
    R3_ROOT / "architecture/cancel_reset_reuse_n1", iso / "architecture/cancel_reset_reuse_n1"
  )
  shutil.rmtree(iso / "architecture/cancel_reset_reuse_n1/active_mac")
  shutil.copytree(ALIAS_INPUT, iso / "architecture/cancel_reset_reuse_n1/active_mac")

  shutil.copy2(R3_ROOT / "receipt.json", iso / "receipt.json")

  with pytest.raises(VerifierError, match="ONLY for readonly historical re-evaluation") as exc_rw:
    verify_v4_examples_and_matrix(iso, R3_WITNESS, HISTORICAL_PUBLISHED_R3_WITNESS_SHA256, readonly=False)
  assert exc_rw.value.exit_code == 3

  receipt, rc = verify_v4_examples_and_matrix(
    iso, R3_WITNESS, HISTORICAL_PUBLISHED_R3_WITNESS_SHA256, readonly=True, compare_receipt=True
  )
  assert rc == 3 and receipt["verdict"] == "input_error"
  assert not any(e.get("scope") == "compare_receipt" for e in receipt["errors"])
  c_row = receipt["architecture_and_at_rows"]["cancel_reset_reuse_n1"]
  assert c_row["verdict"] == "input_error"
  assert "Y.bin" in c_row["reason"] and "unwitnessed extra file" in c_row["reason"]


# ---------------------------------------------------------------------------
# 3. R07 Real-Copy Mutants: Six-Cell Swaps, Wrong Program/Input Pins, AT-04, Triple-LMD
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not R3_ROOT.is_dir(), reason="read-only r3 captures not present")
def test_r07_six_cell_swaps_and_external_program_input_pin_mutants(tmp_path: Path) -> None:
  """Balanced 6-cell swap, left/right swap, wrong ELF/policy/input pins, AT-03 N, dyn2order, AT-04."""
  _doc, strict_arch = _approved_strict_witness_doc(tmp_path)
  hist_arch = _historical_r3_arch_spec(tmp_path)

  # 1. Balanced swap of ALL THREE VRF <-> PRELOAD pairs (directories + scenarios).
  root = _stage_arch_row(tmp_path, "six_swap", "gen_matmul_rvv_left_and_right_vrf_preload")
  base = root / "architecture/gen_matmul_rvv_left_and_right_vrf_preload"
  for role in ("left_local", "right_local", "dual_local"):
    v_dir, p_dir = base / f"{role}_vrf", base / f"{role}_preload"
    tmp_d = base / f"_{role}_tmp"
    v_dir.rename(tmp_d)
    p_dir.rename(v_dir)
    tmp_d.rename(p_dir)
    v_sc, p_sc = base / f"{role}_vrf_scenario.yaml", base / f"{role}_preload_scenario.yaml"
    tmp_s = base / f"_{role}_tmp.yaml"
    v_sc.rename(tmp_s)
    p_sc.rename(v_sc)
    tmp_s.rename(p_sc)

  # Caught under strict external pins (input_error on input/program pin or FAIL on source mode):
  with pytest.raises(VerifierError) as exc_swap_strict:
    _check_general_v4_raw(root, _SIX_CELL_ROW, strict_arch, {}, {}, set())
  assert exc_swap_strict.value.exit_code in (1, 3)

  # Also caught purely by inline semantic source check under historical r3 regrade (FAIL exit 1):
  with pytest.raises(
    VerifierError, match=r"source='(vrf|preload)' != required '(preload|vrf)'"
  ) as exc_swap_hist:
    _check_general_v4_raw(root, _SIX_CELL_ROW, hist_arch, {}, {}, set())
  assert exc_swap_hist.value.exit_code == 1

  # 2. Swapping left_local_vrf <-> right_local_vrf -> caught on both strict pins AND inline role DAG!
  lr_root = _stage_arch_row(tmp_path, "lr_swap", "gen_matmul_rvv_left_and_right_vrf_preload")
  lr_base = lr_root / "architecture/gen_matmul_rvv_left_and_right_vrf_preload"
  for suffix in ("", "_scenario.yaml"):
    l_p, r_p, t_p = (
      lr_base / f"left_local_vrf{suffix}",
      lr_base / f"right_local_vrf{suffix}",
      lr_base / f"_lr_tmp{suffix}",
    )
    l_p.rename(t_p)
    r_p.rename(l_p)
    t_p.rename(r_p)
  with pytest.raises(VerifierError) as exc_lr_strict:
    _check_general_v4_raw(lr_root, _SIX_CELL_ROW, strict_arch, {}, {}, set())
  assert exc_lr_strict.value.exit_code in (1, 3)
  with pytest.raises(VerifierError, match=r"chain_inputs=\('external', 'local'\) != required"):
    _check_general_v4_raw(lr_root, _SIX_CELL_ROW, hist_arch, {}, {}, set())

  # 3. Wrong external program ELF / policy / package / input pins on 6-cell -> input_error (exit 3).
  for label, mut in (
    (
      "bad_elf",
      lambda a: a["subcase_contracts"]["gen_matmul_rvv_left_and_right_vrf_preload"]["left_local_vrf"][
        "program"
      ]["slots"]["A"].__setitem__("elf_sha256", "0" * 64),
    ),
    (
      "bad_policy",
      lambda a: a["subcase_contracts"]["gen_matmul_rvv_left_and_right_vrf_preload"]["left_local_preload"][
        "program"
      ]["slots"]["A"].__setitem__("policy_sha256", "1" * 64),
    ),
    (
      "bad_package_hash",
      lambda a: a["subcase_contracts"]["gen_matmul_rvv_left_and_right_vrf_preload"]["dual_local_preload"][
        "program"
      ]["slots"]["A"].__setitem__("package_hash", "2" * 64),
    ),
    (
      "bad_input",
      lambda a: a["subcase_contracts"]["gen_matmul_rvv_left_and_right_vrf_preload"]["right_local_preload"][
        "input_sha256"
      ].__setitem__("B", "3" * 64),
    ),
  ):
    bad_arch = copy.deepcopy(strict_arch)
    mut(bad_arch)
    with pytest.raises(VerifierError, match=r"!= witness pin") as exc_pin:
      _check_general_v4_raw(R3_ROOT, _SIX_CELL_ROW, bad_arch, {}, {}, set())
    assert exc_pin.value.exit_code == 3, f"{label}: got {exc_pin.value.exit_code}"

  # 4. Wrong N on AT-03 N=1 subcase -> FAIL!
  at03_root = _stage_arch_row(
    tmp_path, "at03_bad_n", "at03_v4_custom_fusion_and_general_programs", ("v4_n1", "v4_n4")
  )
  ci_p = at03_root / "architecture/at03_v4_custom_fusion_and_general_programs/case_index.json"
  ci = json.loads(ci_p.read_text(encoding="utf-8"))
  ci["subcases"]["non_builtin_affine_inplace_n1"]["instances"] = 4
  ci_p.write_text(json.dumps(ci, indent=2), encoding="utf-8")
  with pytest.raises(VerifierError, match="instances=4 != 1"):
    _check_at03_raw(at03_root, _AT03_ROW, strict_arch, {}, {}, set())

  # 5. Dynamic 2-order: swapping order_qp to reuse order_pq capture (same S=0) -> FAIL!
  p101_root = _stage_arch_row(tmp_path, "p101_same_s", "repair_p1_01_dynamic_order_and_select")
  p101_base = p101_root / "architecture/repair_p1_01_dynamic_order_and_select"
  shutil.copy2(p101_base / "order_pq_scenario.yaml", p101_base / "order_qp_scenario.yaml")
  with pytest.raises(VerifierError, match="selector S=0 != required 1"):
    _check_general_v4_raw(p101_root, _P101_ROW, strict_arch, {}, {}, set())

  # 6. AT-04 strict control pin tamper -> input_error (exit 3)!
  if NEW_AT04_ROOT.is_dir():
    at04_mut = _stage_new_at04(tmp_path, "at04_bad_pin")
    bad_at04_arch = copy.deepcopy(strict_arch)
    bad_at04_arch["at04_control_pins"]["live_rtl_inputs_sha256"]["binding_select_ctrl_sel0"]["S"] = "4" * 64
    with pytest.raises(
      VerifierError, match=r"AT-04 control binding_select_ctrl_sel0.*!= witness pin"
    ) as e4:
      _check_at04_raw(at04_mut, _AT04_ROW, bad_at04_arch, {}, {}, set())
    assert e4.value.exit_code == 3


@pytest.mark.skipif(not R3_ROOT.is_dir(), reason="read-only r3 captures not present")
def test_r07_triple_lmd_composed_pins_and_empty_subcases_rejected(tmp_path: Path) -> None:
  """Clearing triple_lmd `subcases`, wrong N=3 composed slot B pin, or wrong input pin MUST fail."""
  _doc, strict_arch = _approved_strict_witness_doc(tmp_path)

  # 1. Empty `subcases: {}` on BOTH triple_lmd_n1 AND triple_lmd_n4_2plus2 -> FAIL!
  for rid, row_spec, bkey in (
    ("triple_lmd_n1", _TRIPLE_N1_ROW, "v4_n1"),
    ("triple_lmd_n4_2plus2", _TRIPLE_N4_ROW, "v4_n4"),
  ):
    root = _stage_arch_row(tmp_path, f"empty_{rid}", rid, (bkey,))
    ci_p = root / "architecture" / rid / "case_index.json"
    ci = json.loads(ci_p.read_text(encoding="utf-8"))
    ci["subcases"] = {}
    ci_p.write_text(json.dumps(ci, indent=2), encoding="utf-8")
    with pytest.raises(VerifierError, match="empty or missing triple_lmd subcases") as exc:
      _check_triple_lmd_raw(root, row_spec, strict_arch, {}, {}, set())
    assert exc.value.exit_code == 1

  # 2. Extra unknown subcase rejected; stripped collector oracle_outputs_sha256 is ignored while
  #    missing persisted raw inputs fail closed (INCOMPLETE) in strict mode!
  root_u = _stage_triple_with_inputs(tmp_path, "extra_tn1", "triple_lmd_n1", "v4_n1")
  ci_u = root_u / "architecture/triple_lmd_n1/case_index.json"
  doc_u = json.loads(ci_u.read_text(encoding="utf-8"))
  doc_u["subcases"]["extra_bogus"] = copy.deepcopy(doc_u["subcases"]["full_pool"])
  ci_u.write_text(json.dumps(doc_u, indent=2), encoding="utf-8")
  with pytest.raises(VerifierError, match="subcase roster mismatch"):
    _check_triple_lmd_raw(root_u, _TRIPLE_N1_ROW, strict_arch, {}, {}, set())

  doc_u["subcases"].pop("extra_bogus")
  doc_u["subcases"]["full_pool"].pop("oracle_outputs_sha256")
  doc_u["subcases"]["full_pool"].pop("oracle_flags")
  doc_u["subcases"]["full_pool"].pop("expected_dir")
  ci_u.write_text(json.dumps(doc_u, indent=2), encoding="utf-8")
  assert _check_triple_lmd_raw(root_u, _TRIPLE_N1_ROW, strict_arch, {}, {}, set())["verdict"] == "PASS"

  shutil.rmtree(root_u / "architecture/triple_lmd_n1/full_pool_inputs")
  with pytest.raises(VerifierError, match="missing persisted raw inputs") as exc_no_in:
    _check_triple_lmd_raw(root_u, _TRIPLE_N1_ROW, strict_arch, {}, {}, set())
  assert exc_no_in.value.exit_code == 2

  # 3. Composed triple_lmd_n3_2plus1: wrong slot B ELF/policy/release or ctx1_A input pin -> 3!
  root_n3_ok = _stage_triple_with_inputs(tmp_path, "pin_n3", "triple_lmd_n3_2plus1", "v4_n3")
  for lbl, mut in (
    (
      "n3_bad_slot_b_elf",
      lambda a: a["triple_lmd_contracts"]["triple_lmd_n3_2plus1"]["subcases"]["full_pool"]["program"][
        "slots"
      ]["B"].__setitem__("elf_sha256", "a" * 64),
    ),
    (
      "n3_bad_slot_b_policy",
      lambda a: a["triple_lmd_contracts"]["triple_lmd_n3_2plus1"]["subcases"]["full_pool"]["program"][
        "slots"
      ]["B"].__setitem__("policy_sha256", "b" * 64),
    ),
    (
      "n3_bad_slot_b_release_yaml",
      lambda a: a["triple_lmd_contracts"]["triple_lmd_n3_2plus1"]["subcases"]["full_pool"]["program"][
        "slots"
      ]["B"].__setitem__("release_yaml_sha256", "c" * 64),
    ),
    (
      "n3_bad_ctx1_a_input",
      lambda a: a["triple_lmd_contracts"]["triple_lmd_n3_2plus1"]["subcases"]["full_pool"][
        "input_sha256"
      ].__setitem__("ctx1_A", "d" * 64),
    ),
  ):
    bad_a = copy.deepcopy(strict_arch)
    mut(bad_a)
    with pytest.raises(VerifierError, match=r"!= (witness|external witness) pin") as exc_n3:
      _check_triple_lmd_raw(root_n3_ok, _TRIPLE_N3_ROW, bad_a, {}, {}, set())
    assert exc_n3.value.exit_code == 3, f"{lbl}: got {exc_n3.value.exit_code}"

  # 4. Swapping composed release_A <-> release_B on triple_lmd_n3_2plus1 -> FAIL!
  root_n3s = _stage_triple_with_inputs(tmp_path, "swap_n3", "triple_lmd_n3_2plus1", "v4_n3")
  ci_n3 = root_n3s / "architecture/triple_lmd_n3_2plus1/case_index.json"
  doc_n3 = json.loads(ci_n3.read_text(encoding="utf-8"))
  rel_map = doc_n3["subcases"]["full_pool"]["release_relpath"]
  rel_map["A"], rel_map["B"] = rel_map["B"], rel_map["A"]
  ci_n3.write_text(json.dumps(doc_n3, indent=2), encoding="utf-8")
  with pytest.raises(VerifierError, match=r"policy read bindings|chain sources") as exc_n3s:
    _check_triple_lmd_raw(root_n3s, _TRIPLE_N3_ROW, strict_arch, {}, {}, set())
  assert exc_n3s.value.exit_code == 1


# ---------------------------------------------------------------------------
# 4. R08 Pristine A1 Split Tail Witnesses + 52-Record sNaN Zeroing & Per-Parent Mutants
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not R3_ROOT.is_dir(), reason="read-only r3 captures not present")
def test_r08_pristine_tail_and_52_record_snan_zeroing_mutant(tmp_path: Path) -> None:
  """Pristine A1 tail witnesses pass under strict pins; 52-record sNaN zeroing (`tail_mutation`) fails."""
  _doc, strict_arch = _approved_strict_witness_doc(tmp_path)
  pristine = _check_general_v4_raw(R3_ROOT, _TAIL_ROW, strict_arch, {}, {}, set())
  assert pristine["verdict"] == "PASS"
  t12 = pristine["subcases"]["tail_12x11x5"]["r08_tail"]
  assert t12["tk_schedule"] == [1, 1, 1, 1, 1]
  assert [p["macs"] for p in t12["parents"]] == [132, 132, 132, 132, 132]
  assert t12["vme_flags"] == 0 and t12["w4_snan_tail"]["snan_readbacks"] == 10
  assert t12["inactive_pe_snan_arrivals"] > 0 and t12["active_pe_snan_arrivals"] == 0
  t12a = pristine["subcases"]["tail_12x11x5_active_snan"]["r08_tail"]
  assert t12a["vme_flags"] == 16 and t12a["active_pe_snan_arrivals"] > 0
  t16 = pristine["subcases"]["tail_16x16x5_221"]["r08_tail"]
  assert t16["tk_schedule"] == [2, 2, 1]
  assert [p["macs"] for p in t16["parents"]] == [512, 512, 256]

  # Counterexample 1: Reproduce exact 52-record sNaN zeroing (`tail_mutation.json`) on isolated copy!
  root = _stage_arch_row(tmp_path, "snan_zero52", "gen_non_square_two_axis_and_tail_12x11x5")
  tdir = root / "architecture/gen_non_square_two_axis_and_tail_12x11x5/tail_12x11x5"
  w4_p = tdir / "passive/probe/w4_payload.jsonl"
  new_lines: list[str] = []
  edited_records = 0
  for raw_line in w4_p.read_text(encoding="utf-8").splitlines():
    if "817f" in raw_line:
      new_lines.append(raw_line.replace("817f", "0000"))
      edited_records += 1
    else:
      new_lines.append(raw_line)
  assert edited_records == 52, f"expected exact 52 sNaN W4 records, found {edited_records}"
  w4_p.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
  _refresh_report_evidence_sha(tdir)

  with pytest.raises(VerifierError, match="sNaN scratch prefill bytes") as exc_52:
    _check_general_v4_raw(root, _TAIL_ROW, strict_arch, {}, {}, set())
  assert exc_52.value.exit_code == 1


@pytest.mark.skipif(not R3_ROOT.is_dir(), reason="read-only r3 captures not present")
def test_r08_pe_snan_and_per_parent_width_return_mutants_rejected(tmp_path: Path) -> None:
  """Inactive PE sNaN zeroing, TK2->TK1 mode tamper, missing vme_rt, and PE word flip all fail."""
  _doc, strict_arch = _approved_strict_witness_doc(tmp_path)
  hist_arch = _historical_r3_arch_spec(tmp_path)

  # 1. Zero inactive `pe_b` sNaN words (`32641` -> `0`) on tail_12x11x5 stall_and_am.jsonl -> FAIL!
  r_pe = _stage_arch_row(tmp_path, "pe_snan_zero", "gen_non_square_two_axis_and_tail_12x11x5")
  t12_dir = r_pe / "architecture/gen_non_square_two_axis_and_tail_12x11x5/tail_12x11x5"
  st_p = t12_dir / "passive/probe/stall_and_am.jsonl"
  st_lines = st_p.read_text(encoding="utf-8").splitlines()
  mut_st: list[str] = []
  hits = 0
  for ln in st_lines:
    if str(BF16_SNAN_U16) in ln:
      obj = json.loads(ln)
      if isinstance(obj.get("pe_b"), list):
        obj["pe_b"] = [0 if x == BF16_SNAN_U16 else x for x in obj["pe_b"]]
        hits += 1
      mut_st.append(json.dumps(obj, separators=(",", ":")))
    else:
      mut_st.append(ln)
  assert hits > 0
  st_p.write_text("\n".join(mut_st) + "\n", encoding="utf-8")
  _refresh_report_evidence_sha(t12_dir)
  with pytest.raises(VerifierError, match="expected sNaN 0x7f81 arrival at PE"):
    _check_general_v4_raw(r_pe, _TAIL_ROW, strict_arch, {}, {}, set())

  # 2. Tamper parent[0] `frontend.mode.mtype` on tail_16x16x5_221 (`16450` TK2 -> `16418` TK1) -> FAIL!
  r_wd = _stage_arch_row(tmp_path, "tk_width_tamper", "gen_non_square_two_axis_and_tail_12x11x5")
  t16_dir = r_wd / "architecture/gen_non_square_two_axis_and_tail_12x11x5/tail_16x16x5_221"
  ed_p = t16_dir / "passive/edges.jsonl"
  ed_lines = ed_p.read_text(encoding="utf-8").splitlines()
  changed = False
  for i, ln in enumerate(ed_lines):
    if '"mtype":16450' in ln and not changed:
      ed_lines[i] = ln.replace('"mtype":16450', '"mtype":16418', 1)
      changed = True
  assert changed
  ed_p.write_text("\n".join(ed_lines) + "\n", encoding="utf-8")
  _refresh_report_evidence_sha(t16_dir)
  with pytest.raises(VerifierError, match=r"decoded mtype=16418.*!= required \(tm=16, tk=2"):
    _check_general_v4_raw(r_wd, _TAIL_ROW, strict_arch, {}, {}, set())

  # 3. Drop `uce_issue.return(vme_rt)` on parent[2] (`0x86086`) with clean seq/trailer -> FAIL!
  r_rt = _stage_arch_row(tmp_path, "drop_vme_rt", "gen_non_square_two_axis_and_tail_12x11x5")
  t16_rt = r_rt / "architecture/gen_non_square_two_axis_and_tail_12x11x5/tail_16x16x5_221"
  uce_p = t16_rt / "passive/probe/uce_issue.jsonl"
  u_lines = uce_p.read_text(encoding="utf-8").splitlines()
  kept: list[str] = [u_lines[0]]
  dropped = 0
  seq_i = 0
  for ln in u_lines[1:-1]:
    obj = json.loads(ln)
    if (
      obj.get("stage") == "return"
      and obj.get("return_source") == "vme_rt"
      and obj.get("parent_tag") == "0x86086"
    ):
      dropped += 1
      continue
    obj["seq"] = seq_i
    seq_i += 1
    kept.append(json.dumps(obj, separators=(",", ":")))
  assert dropped == 1
  tr = json.loads(u_lines[-1])
  tr["records"] = seq_i
  kept.append(json.dumps(tr, separators=(",", ":")))
  uce_p.write_text("\n".join(kept) + "\n", encoding="utf-8")
  _refresh_report_evidence_sha(t16_rt)
  with pytest.raises(
    (VerifierError, CaptureError), match=r"missing vme_rt return|missing return|vme_rt"
  ) as exc_rt:
    _check_general_v4_raw(r_rt, _TAIL_ROW, strict_arch, {}, {}, set())
  assert isinstance(exc_rt.value, (VerifierError, CaptureError))
  assert exc_rt.value.verdict == "FAIL"

  # 4. Wrong parent order (`TK1+TK2+TK2` vs real `TK2+TK2+TK1`) + direct R08 drop_vme_rt check -> FAIL!
  t16_src = R3_ROOT / "architecture/gen_non_square_two_axis_and_tail_12x11x5"
  t16_sc = yaml.safe_load((t16_src / "tail_16x16x5_221_scenario.yaml").read_bytes())
  t16_launch = _prepare_launch_from_root(
    t16_sc,
    t16_src / "tail_16x16x5_221_scenario.yaml",
    R3_ROOT,
    R3_ROOT / "configs/cu_c2_n4.yaml",
    R3_ROOT / "builds_sync/v4_n4/libcn_cosim.so",
  )
  t16_rep = regrade_v4_pair(t16_launch, t16_src / "tail_16x16x5_221", oracle=None, verify_published=False)
  with pytest.raises(R07R08CheckError, match=r"decoded mtype=16450.*!= required \(tm=16, tk=1"):
    verify_tail_subcase_r08(
      row_id="gen_non_square_two_axis_and_tail_12x11x5",
      sname="tail_16x16x5_221",
      tail_contract={
        "m": 16,
        "n": 16,
        "k": 5,
        "family": "reference",
        "tk_schedule": [1, 2, 2],
        "per_parent_macs": [256, 512, 512],
        "snan_prefill": False,
        "require_nv": False,
      },
      cap_dir=t16_src / "tail_16x16x5_221",
      launch=t16_launch,
      rep=t16_rep,
    )
  with pytest.raises(R07R08CheckError, match=r"missing return|vme_rt|R03 physical join") as exc_rt_dir:
    verify_tail_subcase_r08(
      row_id="gen_non_square_two_axis_and_tail_12x11x5",
      sname="tail_16x16x5_221",
      tail_contract=REQUIRED_GENERAL_SUBCASE_CONTRACTS["gen_non_square_two_axis_and_tail_12x11x5"][
        "tail_16x16x5_221"
      ]["tail_contract"],
      cap_dir=t16_rt,
      launch=t16_launch,
      rep=t16_rep,
    )
  assert exc_rt_dir.value.verdict == "FAIL"

  # 5. Active-sNaN contrast broken: replacing tail_12x11x5_active_snan with clean tail_12x11x5 -> FAIL!
  r_nv = _stage_arch_row(tmp_path, "no_nv_contrast", "gen_non_square_two_axis_and_tail_12x11x5")
  nv_base = r_nv / "architecture/gen_non_square_two_axis_and_tail_12x11x5"
  shutil.rmtree(nv_base / "tail_12x11x5_active_snan")
  shutil.copytree(nv_base / "tail_12x11x5", nv_base / "tail_12x11x5_active_snan")
  shutil.copy2(nv_base / "tail_12x11x5_scenario.yaml", nv_base / "tail_12x11x5_active_snan_scenario.yaml")
  for side in ("normal", "passive"):
    mp = nv_base / "tail_12x11x5_active_snan" / side / "manifest.json"
    md = json.loads(mp.read_text(encoding="utf-8"))
    md["nonce"] = f"mut-nv-contrast-{side}-0001"
    mp.write_text(json.dumps(md, indent=2, sort_keys=True) + "\n", encoding="utf-8")
  with pytest.raises(VerifierError, match=r"expected NV flag|VME NV flag|active-sNaN"):
    _check_general_v4_raw(r_nv, _TAIL_ROW, hist_arch, {}, {}, set())


def test_r08_unseen_geometry_pe_shape_math() -> None:
  """Verify general `(M, N, TK)` PE active-mask geometry works on unseen non-template shapes."""
  sh_10_13_1 = _expected_pe_shapes_for_parent(10, 13, 1)
  assert sum(v[0] for v in sh_10_13_1.values()) == 10 * 13 * 1
  assert all(mask.bit_count() == 2 * lanes for lanes, mask in sh_10_13_1.values())

  sh_14_9_2 = _expected_pe_shapes_for_parent(14, 9, 2)
  assert sum(v[0] for v in sh_14_9_2.values()) == 14 * 9 * 2
  assert all(mask.bit_count() == 2 * lanes for lanes, mask in sh_14_9_2.values())


# ---------------------------------------------------------------------------
# 5. BLOCKER-2 (A1-A6, B3, E3, amendments_pinned.yaml) & BLOCKER-3 (38/38 & Dual-Slot A/B)
# ---------------------------------------------------------------------------


@pytest.mark.skipif(
  not (R3_WITNESS.is_file() and R3_ROOT.is_dir() and BUILDS_SYNC_R3.is_dir()),
  reason="read-only r3 witness / captures / builds_sync_r3 not present",
)
def test_blocker2_a1_to_a6_b3_e3_and_amendments_pinning(tmp_path: Path) -> None:
  """Close all BLOCKER-2 empirical counterexamples (A1-A6, B3, E3) & formal prepare/verify amendments."""
  doc, _strict_arch = _approved_strict_witness_doc(tmp_path)

  # A1-A6: every single auth/downgrade bypass MUST be rejected with input_error (exit 3)!
  blocker2_mutations: list[tuple[str, Any]] = [
    ("A1_rename_scope_custom", lambda d: d.__setitem__("scope", "v4_25_custom_bypass")),
    ("A1_rename_scope_test_fixture", lambda d: d.__setitem__("scope", "test_fixture_bypass")),
    (
      "A2_forged_amendments_sha",
      lambda d: d["architecture_scope"]["amendments_ref"].__setitem__("sha256", "a" * 64),
    ),
    ("A2_missing_amendments_ref", lambda d: d["architecture_scope"].pop("amendments_ref")),
    ("A3_zero_cu_seal", lambda d: d["architecture_scope"].__setitem__("expected_cu_seal_sha256", "0" * 64)),
    ("A3_missing_cu_seal", lambda d: d["architecture_scope"].pop("expected_cu_seal_sha256")),
    ("A4_missing_provenance", lambda d: d.pop("registration_provenance")),
    (
      "A4_raw_capture_read_true",
      lambda d: d["registration_provenance"].__setitem__("raw_capture_streams_read", True),
    ),
    ("A4_wrong_generator", lambda d: d["registration_provenance"].__setitem__("generator", "forged.py")),
    ("A5_embedded_draft_self_signed", lambda d: d.__setitem__("approved_by", "ok_DRAFT_SELF_SIGNED")),
    ("A5_embedded_placeholder", lambda d: d.__setitem__("approved_by", "reviewer_PLACEHOLDER")),
    ("A5_embedded_tbd", lambda d: d.__setitem__("approved_by", "alice_TBD")),
    ("A5_embedded_pending", lambda d: d.__setitem__("approved_by", "reviewer_PENDING")),
    ("A5_embedded_self_signed", lambda d: d.__setitem__("approved_by", "my-self-signed")),
    ("A6_missing_slot_b_example_pkg", lambda d: d["packages"]["cu_n4_pow"]["slots"].pop("B")),
    (
      "A6_identical_slot_ab_example_pkg",
      lambda d: d["packages"]["cu_n4_pow"]["slots"].__setitem__(
        "B", copy.deepcopy(d["packages"]["cu_n4_pow"]["slots"]["A"])
      ),
    ),
    ("A6_missing_build_cs1_c2", lambda d: d["builds"].pop("cs1_c2")),
    ("A6_missing_example_ex5", lambda d: d["examples"].pop("cu_n4_matmul_add_matmul")),
    ("A6_missing_mode_slot_swap", lambda d: d["examples"]["cu_n4_pow"]["modes"].remove("slot_swap")),
  ]
  for name, mutate in blocker2_mutations:
    m = copy.deepcopy(doc)
    mutate(m)
    wp = tmp_path / f"b2_{name}.yaml"
    wb = yaml.safe_dump(m, sort_keys=False).encode("utf-8")
    wp.write_bytes(wb)
    with pytest.raises(VerifierError) as exc:
      load_and_verify_witness(wp, _sha256_bytes(wb), tmp_path / f"e_{name}")
    assert exc.value.exit_code == 3, f"{name}: expected exit 3, got {exc.value.exit_code}: {exc.value}"

  # B3: _check_legacy_g1_gates_raw fails closed without non-zero expected_cu_seal_sha256!
  with pytest.raises(VerifierError, match="strict registration required") as exc_b3:
    _check_legacy_g1_gates_raw(
      R3_ROOT, {"id": "legacy_reg_g1_and_g1_cu_seals", "raw_relpath": "gates"}, {}, {}, {}, set()
    )
  assert exc_b3.value.exit_code == 3

  # E3: _check_at04_raw fails closed without at04_control_pins!
  if NEW_AT04_ROOT.is_dir():
    at04_staged = _stage_new_at04(tmp_path, "at04_e3_closed")
    with pytest.raises(VerifierError, match="strict registration required for AT-04") as exc_e3:
      _check_at04_raw(at04_staged, _AT04_ROW, {}, {}, {}, set())
    assert exc_e3.value.exit_code == 3

  # Formal prepare_v4_examples pins <E>/plans/amendments_pinned.yaml (0444) & verify enforces it!
  prep_root = tmp_path / "formal_prep_r4"
  shutil.copytree(R3_ROOT / "sources", prep_root / "sources")
  shutil.copytree(R3_ROOT / "build", prep_root / "build")
  shutil.copytree(R3_ROOT / "builds_sync", prep_root / "builds_sync")
  shutil.copytree(
    R4_PRECAPTURE_PKGS if R4_PRECAPTURE_PKGS.is_dir() else R3_ROOT / "packages", prep_root / "packages"
  )
  app_w = tmp_path / "approved_r4_outside.yaml"
  app_b = yaml.safe_dump(doc, sort_keys=False).encode("utf-8")
  app_w.write_bytes(app_b)
  app_sha = _sha256_bytes(app_b)

  prep = prepare_v4_examples(prep_root, app_w, app_sha, check_disasm=False)
  assert prep["state"] == "PREPARED_NOT_RUN"
  assert prep["amendments_pinned_sha256"] == AUTHORITATIVE_AMENDMENTS_SHA256
  assert prep["precapture_contract_checks"]["checked"] is True
  am_pin = prep_root / "plans/amendments_pinned.yaml"
  assert am_pin.is_file() and _sha256_file(am_pin) == AUTHORITATIVE_AMENDMENTS_SHA256
  assert (am_pin.stat().st_mode & 0o777) == 0o444

  # Deleting plans/amendments_pinned.yaml -> verify fails closed (INCOMPLETE, exit 2)!
  am_pin.chmod(0o644)
  am_pin.unlink()
  with pytest.raises(VerifierError, match=r"plans/amendments_pinned\.yaml") as exc_am_miss:
    verify_v4_examples_and_matrix(prep_root, app_w, app_sha, readonly=True)
  assert exc_am_miss.value.exit_code == 2

  # Tampering plans/amendments_pinned.yaml -> verify fails closed (input_error, exit 3)!
  am_pin.write_text("tampered: true\n", encoding="utf-8")
  with pytest.raises(
    VerifierError, match=r"amendments_pinned\.yaml.*amendments_ref mismatch"
  ) as exc_am_tamp:
    verify_v4_examples_and_matrix(prep_root, app_w, app_sha, readonly=True)
  assert exc_am_tamp.value.exit_code == 3

  for p in prep_root.rglob("*"):
    if not p.is_symlink():
      p.chmod(0o755 if p.is_dir() else 0o644)


@pytest.mark.skipif(not R3_ROOT.is_dir(), reason="read-only r3 captures not present")
def test_blocker3_dual_slot_ab_and_full_38_row_precapture_pins(tmp_path: Path) -> None:
  """Verify real dual-slot A/B checks (even single-slot runs) & external pins across all 38 rows."""
  doc, strict_arch = _approved_strict_witness_doc(tmp_path)
  hist_arch = _historical_r3_arch_spec(tmp_path)
  validate_full_38_row_coverage(strict_arch)
  assert len(strict_arch["rows"]) == 38

  # 1. Single-ctx general subcase (left_local_vrf executes slot A only):
  #    a) Dropping slots.B from witness subcase_contracts fails validation!
  bad_drop_b = copy.deepcopy(doc)
  bad_drop_b["architecture_scope"]["subcase_contracts"]["gen_matmul_rvv_left_and_right_vrf_preload"][
    "left_local_vrf"
  ]["program"]["slots"].pop("B")
  with pytest.raises(R07R08CheckError, match=r"slot.*'B'"):
    validate_witness_approval_and_contracts(bad_drop_b, allow_historical_regrade=False)

  #    b) Corrupting unused slot B image.elf on disk MUST fail under BOTH strict AND historical!
  r_sb = _stage_arch_row(tmp_path, "gen_slot_b_corrupt", "gen_matmul_rvv_left_and_right_vrf_preload")
  elf_b = next(
    (r_sb / "architecture/gen_matmul_rvv_left_and_right_vrf_preload/pkg_left_local_vrf").rglob(
      "B/image.elf"
    )
  )
  raw_b = bytearray(elf_b.read_bytes())
  raw_b[0] ^= 0xFF
  elf_b.write_bytes(bytes(raw_b))
  for arch_mode in (strict_arch, hist_arch):
    with pytest.raises((VerifierError, CosimInputError), match=r"IMAGE_BYTES_MISMATCH|slot B|seal|ELF"):
      _check_general_v4_raw(r_sb, _SIX_CELL_ROW, arch_mode, {}, {}, set())

  # 2. Cancel points (11 points):
  #    a) Single-slot cancel point N=1 slot B ELF corruption MUST fail!
  r_cb = tmp_path / "cancel_slot_b_corrupt"
  shutil.copytree(R3_ROOT / "configs", r_cb / "configs")
  shutil.copytree(R3_ROOT / "builds_sync/v4_n1", r_cb / "builds_sync/v4_n1")
  for pkg in ("v4_25_n1_mid_dma_load", "v4_25_n1_active_mac"):
    shutil.copytree(R3_ROOT / "architecture/_cancel_pkgs" / pkg, r_cb / "architecture/_cancel_pkgs" / pkg)
  shutil.copytree(
    R3_ROOT / "architecture/cancel_reset_reuse_n1", r_cb / "architecture/cancel_reset_reuse_n1"
  )
  c_row = {
    "id": "cancel_reset_reuse_n1",
    "raw_relpath": "architecture/cancel_reset_reuse_n1",
    "cancel_points": list(CANCEL_PRECAPTURE_SPECS["cancel_reset_reuse_n1"]),
  }
  assert _check_cancel_reset_raw(r_cb, c_row, strict_arch, {}, {}, set())["verdict"] == "PASS"
  c_elf_b = r_cb / "architecture/_cancel_pkgs/v4_25_n1_active_mac/rel_v4_25_n1_active_mac_n1/B/image.elf"
  cb_raw = bytearray(c_elf_b.read_bytes())
  cb_raw[0] ^= 0xFF
  c_elf_b.write_bytes(bytes(cb_raw))
  with pytest.raises(VerifierError, match=r"IMAGE_BYTES_MISMATCH|slot B|seal|ELF"):
    _check_cancel_reset_raw(r_cb, c_row, strict_arch, {}, {}, set())

  #    b) Cancel Gen-1 and Gen-2 input pin mismatches -> input_error (exit 3)!
  for gkey in ("gen1_input_sha256", "gen2_input_sha256"):
    bad_c = copy.deepcopy(strict_arch)
    bad_c["cancel_contracts"]["cancel_reset_reuse_n1"]["active_mac"][gkey]["A"] = "0" * 64
    with pytest.raises(VerifierError, match="witness pin") as exc_cg:
      _check_cancel_reset_raw(R3_ROOT, c_row, bad_c, {}, {}, set())
    assert exc_cg.value.exit_code == 3

  # 3. AT-06, P1-05, P2-01, P1-02, AT-02a, Legacy CS1 matmul/RVV pin tampers -> input_error (exit 3)!
  bad_at06 = copy.deepcopy(strict_arch)
  for cname in ("n2_at06a_tail_diffcfg", "n4_at06a_tail_diffcfg"):
    bad_at06["arch_row_contracts"]["at06_v4_original_rvv_functional_and_overlap"]["captures"][cname][
      "input_sha256"
    ]["X"] = "1" * 64
  with pytest.raises(VerifierError, match="witness pin") as e_at06:
    _check_at06_rvv_raw(
      R3_ROOT,
      {
        "id": "at06_v4_original_rvv_functional_and_overlap",
        "raw_relpath": "architecture/at06_v4_original_rvv_functional_and_overlap",
      },
      bad_at06,
      {},
      {},
      set(),
    )
  assert e_at06.value.exit_code == 3

  bad_p105 = copy.deepcopy(strict_arch)
  bad_p105["arch_row_contracts"]["repair_p1_05_narrowed_end_scope"]["peer_dual_input_sha256"]["ctx1_A"] = (
    "2" * 64
  )
  with pytest.raises(VerifierError, match="witness pin") as e_p105:
    _check_repair_p1_05_raw(
      R3_ROOT,
      {
        "id": "repair_p1_05_narrowed_end_scope",
        "raw_relpath": "architecture/repair_p1_05_narrowed_end_scope",
      },
      bad_p105,
      {},
      {},
      set(),
    )
  assert e_p105.value.exit_code == 3

  bad_p201 = copy.deepcopy(strict_arch)
  bad_p201["arch_row_contracts"]["repair_p2_01_last_use_w1_reclaim"]["controls"]["n3_whole_task"][
    "program"
  ]["slots"]["B"]["elf_sha256"] = "3" * 64
  with pytest.raises(VerifierError, match="witness pin") as e_p201:
    _check_last_use_raw(
      R3_ROOT,
      {
        "id": "repair_p2_01_last_use_w1_reclaim",
        "raw_relpath": "architecture/repair_p2_01_last_use_w1_reclaim",
      },
      bad_p201,
      {},
      {},
      set(),
    )
  assert e_p201.value.exit_code == 3

  bad_p102 = copy.deepcopy(strict_arch)
  bad_p102["arch_row_contracts"]["repair_p1_02_general_value_dag_and_widen"]["refusals"][
    "dead_chain_unreachable"
  ]["policy_artifact_sha256"] = "4" * 64
  with pytest.raises(VerifierError, match="pin") as e_p102:
    _check_refusal_evidence(
      R3_ROOT,
      {
        "id": "repair_p1_02_general_value_dag_and_widen",
        "raw_relpath": "architecture/repair_p1_02_general_value_dag_and_widen",
      },
      bad_p102,
      {},
      {},
      set(),
    )
  assert e_p102.value.exit_code == 3

  bad_mm = copy.deepcopy(strict_arch)
  bad_mm["legacy_contracts"]["legacy_reg_cs1_matmul_dual"]["package"]["slots"]["B"]["elf_sha256"] = "5" * 64
  with pytest.raises(VerifierError, match="witness pin") as e_mm:
    _check_legacy_cs1_matmul_raw(
      R3_ROOT,
      {"id": "legacy_reg_cs1_matmul_dual", "raw_relpath": "architecture/legacy/cs1_c2_matmul_dual"},
      bad_mm,
      {},
      {},
      set(),
    )
  assert e_mm.value.exit_code == 3

  bad_rvv = copy.deepcopy(strict_arch)
  bad_rvv["legacy_contracts"]["legacy_reg_cs1_rvv_smoke"]["cases"]["pow"]["input_sha256"]["X"] = "6" * 64
  with pytest.raises(VerifierError, match="witness pin") as e_rvv:
    _check_legacy_cs1_rvv_raw(
      R3_ROOT,
      {"id": "legacy_reg_cs1_rvv_smoke", "raw_relpath": "architecture/legacy/cs1_c2_rvv_smoke"},
      bad_rvv,
      {},
      {},
      set(),
    )
  assert e_rvv.value.exit_code == 3

  # 4. Composite row ref tamper -> rejected!
  bad_comp = copy.deepcopy(doc)
  bad_comp["architecture_scope"]["composite_row_refs"]["at07_v4_cancel_reset_and_same_slot_reuse"][
    "child_rows"
  ].pop()
  with pytest.raises(R07R08CheckError, match="composite_row_refs"):
    validate_witness_approval_and_contracts(bad_comp, allow_historical_regrade=False)


def test_collector_resume_preserves_tail_row_and_at04_missing_pow_fails_fast(tmp_path: Path) -> None:
  """§5.1 resume skips completed tail row without wiping it; §5.2 missing cu_n4_pow fails fast."""
  # §5.2: missing cu_n4_pow/A/package.json MUST raise FileNotFoundError (no silent sr_rel fallback!).
  empty_pkgs = tmp_path / "empty_pkgs"
  empty_pkgs.mkdir()
  with pytest.raises(FileNotFoundError, match="cu_n4_pow"):
    collect_at04_refusals(tmp_path / "out_at04", builds_dir=BUILDS_SYNC_R3, packages_dir=empty_pkgs)

  # §5.1: pre-populated complete `case_index.json` for all rows in collect_generalization_and_repairs
  # MUST NOT wipe `gen_non_square_two_axis_and_tail_12x11x5` when `resume=True`!
  res_root = tmp_path / "resume_root"
  row_subcases = {
    "gen_ex5_stage2_local_preload_control": ("dual",),
    "gen_matmul_rvv_matmul_alt_layout": ("ctx0",),
    "gen_non_builtin_affine_and_ex3_ex4_controls": (
      "non_builtin_affine_oop",
      "ex3_serial_vrf_ctrl",
      "ex4_inplace_dual",
      "ex4_pure_matmul_ctrl",
    ),
    "gen_matmul_rvv_left_and_right_vrf_preload": (
      "left_local_vrf",
      "left_local_preload",
      "right_local_vrf",
      "right_local_preload",
      "dual_local_vrf",
      "dual_local_preload",
    ),
    "gen_chained_matmul_ab_c": ("vrf_chain",),
    "gen_confluence_ab_plus_cd": ("confluence",),
    "at03_v4_custom_fusion_and_general_programs": (
      "non_builtin_affine_inplace",
      "non_builtin_affine_inplace_n1",
    ),
    "repair_p1_01_dynamic_order_and_select": ("order_pq", "order_qp"),
    "repair_p1_03_independent_first_group": ("kloop_fg1",),
    "repair_p1_04_n1_dual_am_no_selector": None,
    "repair_p1_05_narrowed_end_scope": None,
    "repair_w4_cross_path_ordering": ("ex5_raw_triad",),
    "gen_non_square_two_axis_and_tail_12x11x5": (
      "non_square_8x16_concat",
      "tail_12x11x5",
      "tail_12x11x5_active_snan",
      "tail_16x16x5_221",
    ),
  }
  for rid, subs in row_subcases.items():
    rdir = res_root / "architecture" / rid
    rdir.mkdir(parents=True, exist_ok=True)
    doc_ci: dict[str, Any] = {"subcases": {s: {} for s in subs}} if subs is not None else {"ok": True}
    (rdir / "case_index.json").write_text(json.dumps(doc_ci), encoding="utf-8")
  sentinel = res_root / "architecture/gen_non_square_two_axis_and_tail_12x11x5/sentinel_keep.txt"
  sentinel.write_text("must-survive-resume", encoding="utf-8")
  collect_generalization_and_repairs(res_root, resume=True)
  assert sentinel.is_file() and sentinel.read_text(encoding="utf-8") == "must-survive-resume"
