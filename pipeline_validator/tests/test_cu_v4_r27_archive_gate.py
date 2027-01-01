"""Narrow positive & negative tests for the R27/P1 archive hard gate, v2 negative gate & staging CLI.

Exercises real read-only raw artifacts (never modifies historical out/ directories) and builds an
isomorphic 38/38 pre-capture bundle + strict witness draft dynamically in `tmp_path` (zero hardcoded
old draft or fixed attempt paths):
1. Controlled production negative-mutation gate (v2, 41 exact IDs = 23 legacy + 18 round-2 P0/P1):
   - Narrow-test staging on read-only `attempt-v4-25-r3 + attempt-v4-26-r3 + r06_p1_attempt_001 +
     temp isomorphic precapture/draft` explicitly labeled `narrow_test_non_official`
     (`official_delivery_eligible=False`):
     * Passes with `allow_narrow_test=True` (`41/41`, `R25 [9728, 17169]`, live G1/formal controls).
     * Rejected (`FAIL`, rc=1) by official `_verify_formal_and_gates(root)`!
   - Official mode fails closed on unapproved draft, historical r3 witness, r3 missing persisted
     raw inputs (BLOCKER-1), and `narrow_test_non_official` reuse.
   - Official-shaped staged batch (`batch_mode='official'`, `official_delivery_eligible=True`)
     passes official `_verify_formal_and_gates(root)` (`PASS`, rc=0) & CLI `verify` (rc=0).
2. Verifier snapshot closure & cold-replay hygiene (`VERIFIER_SNAPSHOT_FILES`, `run_v4_archive.py`):
   - Covers `cu_v4_row_contracts.py` and `oracle/cu_v4_arch_oracle.py` (and full P0/P1 checker set).
   - Missing snapshot member -> exact `INCOMPLETE` (2); drift -> `FAIL` (1); stale 15-file map -> `FAIL`.
   - `_stage_repo_snapshot` + `_stage_py_deps` passes isolated `python -I` cold import with zero host repo.
   - `_render_derived_readme` renders dynamic archive/witness filenames and never claims completed review.
3. Anti-empty-verification, verbatim `formal_mutants.json` counterexamples (asserting target semantic
   errors, never false-hitting `final_dependency_map` digest mismatch), missing raw artifacts
   (`INCOMPLETE`, rc=2), wrong JUnit ID/rc, stale DAG/R25/C022, and `BLOCKED` promotion.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

import pytest
import yaml

from hardware.coral_nexus.verification.checkers.cu_v4_archive_verifier import (
  REQUIRED_REVIEW_STATE,
  _verify_formal_and_gates,
  combine_verdicts,
)
from hardware.coral_nexus.verification.checkers.cu_v4_negative_gate import (
  BATCH_MODE_NARROW_TEST,
  BATCH_MODE_OFFICIAL,
  LEGACY_23_IDS,
  NEGATIVE_GATE_CATALOG,
  NEGATIVE_GATE_SCHEMA_V2,
  ROUND2_P0_P1_IDS,
  VERIFIER_SNAPSHOT_FILES,
  _copy_tree_writable,
  run_negative_mutation_gate,
  verify_negative_mutation_gate,
)
from hardware.coral_nexus.verification.checkers.cu_v4_r07_r08_check import (
  HISTORICAL_PUBLISHED_R3_WITNESS_SHA256,
  R07R08CheckError,
  validate_witness_approval_and_contracts,
)
from hardware.coral_nexus.verification.checkers.cu_v4_r27_gate_check import (
  MANDATORY_V4_LIVE_IDS,
  ONLY_ALLOWED_INAPPLICABLE_SKIP_ID,
  _read_batch_materialization,
  build_final_dependency_map,
  verify_r27_formal_and_gates,
)
from hardware.coral_nexus.verification.unit.cu.register_v4_25_witness import (
  PENDING_APPROVAL_SENTINEL,
  build_v4_25_witness_draft,
)
from hardware.coral_nexus.verification.unit.cu.run_v4_archive import (
  _render_derived_readme,
  _stage_py_deps,
  _stage_repo_snapshot,
)
from hardware.coral_nexus.verification.unit.cu.stage_v4_r27_gates import (
  main as stage_cli_main,
  stage_r27_formal_and_gates,
  verify_r27_root_cli,
)
from pipeline_validator.cosim.run import REPO_ROOT

_ATTEMPT_25_R3 = REPO_ROOT / "out/coral_nexus/n4-examples/attempt-v4-25-r3"
_ATTEMPT_26_R3 = REPO_ROOT / "out/coral_nexus/n4-examples/attempt-v4-26-r3"
_R3_WITNESS = REPO_ROOT / "out/coral_nexus/n4-examples/witness-v4-25-r3-external.yaml"
_BUILDS_SYNC_R3 = REPO_ROOT / "out/coral_nexus/n4-examples/builds_sync_r3"
_GATES_R3 = REPO_ROOT / "out/coral_nexus/n4-examples/gates_r3"
_W3_R3 = REPO_ROOT / "out/coral_nexus/n4-examples/w3_targeted_r3"
_COI_R3 = _BUILDS_SYNC_R3 / "coi_r3"
_V4_24 = REPO_ROOT / "out/coral_nexus/V4-24/attempt-001"
_LIVE_ATTEMPT_ROOT = REPO_ROOT / "out/coral_nexus/V4-fix"
_LIVE_ATTEMPT_RE = re.compile(r"^r27_live_attempt_(\d{3,})$")
_R06_AT04 = REPO_ROOT / "out/coral_nexus/V4-fix/r06_p1_attempt_001"


def _resolve_latest_r27_live_attempt(root: Path = _LIVE_ATTEMPT_ROOT) -> Path:
  """Select the single highest-numbered `r27_live_attempt_NNN` dir without fallback."""
  candidates: list[tuple[int, Path]] = []
  if root.is_dir():
    for entry in root.iterdir():
      if entry.is_symlink() or not entry.is_dir():
        continue
      match = _LIVE_ATTEMPT_RE.fullmatch(entry.name)
      if match is not None:
        candidates.append((int(match.group(1)), entry))
  if not candidates:
    return root / "r27_live_attempt_001"
  max_num = max(num for num, _ in candidates)
  top = [path for num, path in candidates if num == max_num]
  if len(top) != 1:
    raise RuntimeError(f"ambiguous latest r27_live_attempt dirs: {[p.name for p in sorted(top)]}")
  return top[0]


_LIVE_LATEST = _resolve_latest_r27_live_attempt()

_REAL_INPUTS_READY = all(
  p.exists()
  for p in (
    _ATTEMPT_25_R3,
    _ATTEMPT_26_R3,
    _R3_WITNESS,
    _BUILDS_SYNC_R3,
    _GATES_R3,
    _W3_R3,
    _COI_R3,
    _V4_24,
    _LIVE_LATEST,
    _R06_AT04,
  )
)


def _sha256_file(path: Path) -> str:
  return hashlib.sha256(path.read_bytes()).hexdigest()


def _write_json(path: Path, obj: Any) -> None:
  path.write_text(json.dumps(obj, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _clone_root(src: Path, dst: Path) -> Path:
  shutil.copytree(src, dst)
  return dst


def _run_official_gate(root: Path) -> tuple[str, int, dict[str, Any], list[tuple[str, str]]]:
  summary, errs = _verify_formal_and_gates(root)
  verdict, rc = combine_verdicts([v for v, _ in errs] or ["PASS"])
  return verdict, rc, summary, errs


def _run_narrow_gate(root: Path) -> tuple[str, int, dict[str, Any], list[tuple[str, str]]]:
  summary, errs = verify_r27_formal_and_gates(root, allow_narrow_test=True)
  verdict, rc = combine_verdicts([v for v, _ in errs] or ["PASS"])
  return verdict, rc, summary, errs


@pytest.fixture(scope="module")
def isomorphic_precapture_bundle(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
  """Build a fresh 38/38 pre-capture bundle + strict draft witness in tmp_path (zero fixed attempt)."""
  if not _REAL_INPUTS_READY:
    pytest.skip("R27 real read-only raw artifacts not present in workspace")
  base = tmp_path_factory.mktemp("r27_isomorphic_precapture")
  pre_dir = base / "precapture"
  draft_doc = build_v4_25_witness_draft(
    batch_id="v4-25-r4-pytest-isomorphic",
    attempt_id="attempt-v4-25-r4",
    launch_nonce="v4-25-r4-pytest-isomorphic-001",
    baseline_witness=_R3_WITNESS,
    baseline_witness_sha256=HISTORICAL_PUBLISHED_R3_WITNESS_SHA256,
    builds_sync_dir=_BUILDS_SYNC_R3,
    sources_report=_GATES_R3 / "sources_verify/sources_report.json",
    g1_cu_report=_GATES_R3 / "gate_g1_cu/g1_gate_report.json",
    prepare_arch_from_source=pre_dir,
  )
  assert draft_doc["registration_status"] == PENDING_APPROVAL_SENTINEL
  assert len(draft_doc["architecture_scope"]["rows"]) == 38
  # Unapproved draft MUST fail strict contract validation unmodified
  with pytest.raises(R07R08CheckError):
    validate_witness_approval_and_contracts(draft_doc, allow_historical_regrade=False)

  draft_path = base / "witness-v4-25-r4-draft.yaml"
  draft_path.write_text(yaml.safe_dump(draft_doc, sort_keys=False), encoding="utf-8")

  # Isomorphic approved copy strictly inside tmp_path (used ONLY for official-mode fail-closed tests)
  approved_doc = copy.deepcopy(draft_doc)
  approved_doc["registration_status"] = "APPROVED"
  approved_doc["approved_by"] = "pytest-isomorphic-approved-probe"
  validate_witness_approval_and_contracts(approved_doc, allow_historical_regrade=False)
  approved_path = base / "witness-v4-25-r4-approved-tmp.yaml"
  approved_path.write_text(yaml.safe_dump(approved_doc, sort_keys=False), encoding="utf-8")

  return {"precapture_dir": pre_dir, "draft_path": draft_path, "approved_path": approved_path}


@pytest.fixture(scope="module")
def staged_narrow_root(
  isomorphic_precapture_bundle: dict[str, Path], tmp_path_factory: pytest.TempPathFactory
) -> Path:
  """Real narrow-test staging on read-only r3 + r06 AT04 + fresh isomorphic temp precapture/draft."""
  root = tmp_path_factory.mktemp("r27_narrow_root")
  stage_r27_formal_and_gates(
    root,
    gates_src=_GATES_R3,
    live_rerun_src=_LIVE_LATEST,
    w3_src=_W3_R3,
    v4_24_dir=_V4_24,
    coi_dir=_COI_R3,
    coi_subdir="coi_r3",
    v4_25_src=_ATTEMPT_25_R3,
    v4_26_src=_ATTEMPT_26_R3,
    stage_snapshot=True,
    repo_root=REPO_ROOT,
    narrow_test_at04_overlay=_R06_AT04,
    narrow_test_witness_draft=isomorphic_precapture_bundle["draft_path"],
    narrow_test_precapture_dir=isomorphic_precapture_bundle["precapture_dir"],
    allow_narrow_test=True,
  )
  return root


@pytest.fixture(scope="module")
def staged_positive_root(staged_narrow_root: Path, tmp_path_factory: pytest.TempPathFactory) -> Path:
  """In-tmp_path official-shaped root (derived strictly in tmp_path for official-mode gate testing)."""
  root = _clone_root(staged_narrow_root, tmp_path_factory.mktemp("r27_official_root") / "root")
  neg_p = root / "gates/negative_mutation_gate.json"
  neg = json.loads(neg_p.read_text(encoding="utf-8"))
  bb = dict(neg["batch_binding"])
  bb["batch_mode"] = BATCH_MODE_OFFICIAL
  bb["official_delivery_eligible"] = True
  bb.pop("narrow_test_overlays", None)
  neg["batch_binding"] = bb
  for c in neg["cases"]:
    rp = root / c["raw_receipt_relpath"]
    rec = json.loads(rp.read_text(encoding="utf-8"))
    rec["batch_binding"] = bb
    for sf in rec["source_files"]:
      if sf["origin"] == "narrow_test_overlay":
        sf["origin"] = "v4_25"
    _write_json(rp, rec)
    c["raw_receipt_sha256"] = _sha256_file(rp)
  _write_json(neg_p, neg)
  _write_json(
    root / "formal/final_dependency_map.json", build_final_dependency_map(root, coi_subdir="coi_r3")
  )
  return root


def test_r27_narrow_test_passes_narrow_and_is_rejected_by_official_gate(staged_narrow_root: Path) -> None:
  # 0. VERIFIER_SNAPSHOT_FILES covers BLOCKER-1/2/3 additions
  assert "hardware/coral_nexus/verification/checkers/cu_v4_row_contracts.py" in VERIFIER_SNAPSHOT_FILES
  assert "hardware/coral_nexus/verification/oracle/cu_v4_arch_oracle.py" in VERIFIER_SNAPSHOT_FILES
  assert "hardware/coral_nexus/verification/gates.py" in VERIFIER_SNAPSHOT_FILES

  # 1. Narrow verify PASSES (rc=0) with all 41 cases (23 legacy + 18 round-2 P0/P1)
  v_n, rc_n, sum_n, err_n = _run_narrow_gate(staged_narrow_root)
  assert (v_n, rc_n) == ("PASS", 0), err_n
  ng = sum_n["negative_mutation_gate"]
  assert ng["schema"] == NEGATIVE_GATE_SCHEMA_V2
  assert ng["batch_mode"] == BATCH_MODE_NARROW_TEST
  assert ng["official_delivery_eligible"] is False
  assert ng["rejected"] == len(NEGATIVE_GATE_CATALOG) == 41
  assert ng["total"] == 41
  assert ng["legacy_23_verified"] == len(LEGACY_23_IDS) == 23
  assert ng["round2_p0_p1_verified"] == len(ROUND2_P0_P1_IDS) == 18
  assert ng["live_lightweight_checks"] == {
    "live_g1_cu_missing_check": True,
    "live_g1_cu_zero_seal": True,
    "live_formal_spec_timeout": True,
    "live_formal_missing_layer2": True,
  }
  neg_doc = json.loads(
    (staged_narrow_root / "gates/negative_mutation_gate.json").read_text(encoding="utf-8")
  )
  overlays = neg_doc["batch_binding"]["narrow_test_overlays"]
  assert set(overlays["arch_persisted_inputs_sha256"].keys()) == {
    "architecture/triple_lmd_n1/full_pool_inputs",
    "architecture/triple_lmd_n4_2plus2/full_pool_inputs",
    "architecture/four_mac_n4_2plus2/inputs",
  }
  dag_doc = json.loads(
    (staged_narrow_root / "formal/final_dependency_map.json").read_text(encoding="utf-8")
  )
  assert dag_doc["negative_mutation_gate_batch_mode"] == BATCH_MODE_NARROW_TEST
  assert dag_doc["official_delivery_eligible"] is False
  assert "NON-OFFICIAL" in dag_doc["card_dependency_closure"]["V4-25"]
  assert stage_cli_main(["verify", "--root", str(staged_narrow_root), "--allow-narrow-test"]) == 0

  # 2. Official archive verifier MUST REJECT narrow_test_non_official!
  v_o, rc_o, _, err_o = _run_official_gate(staged_narrow_root)
  assert (v_o, rc_o) == ("FAIL", 1), err_o
  assert any("narrow_test_non_official" in m for _, m in err_o), err_o
  assert any("final_dependency_map.json cannot certify non-official" in m for _, m in err_o), err_o
  assert stage_cli_main(["verify", "--root", str(staged_narrow_root)]) == 1


def test_r27_official_mode_fails_closed_on_r3_draft_historical_and_narrow_reuse(
  isomorphic_precapture_bundle: dict[str, Path], staged_narrow_root: Path, tmp_path: Path
) -> None:
  g1_cu = _GATES_R3 / "gate_g1_cu/g1_gate_report.json"

  # 1. Official mode refuses unapproved draft witness
  with pytest.raises(ValueError, match="refusing unapproved witness"):
    run_negative_mutation_gate(
      v4_25_root=_ATTEMPT_25_R3,
      v4_25_witness=isomorphic_precapture_bundle["draft_path"],
      g1_cu_report_path=g1_cu,
      v4_24_dir=_V4_24,
      out_gates_dir=tmp_path / "off_draft",
      repo_root=REPO_ROOT,
    )

  # 2. Official mode refuses historical published r3 witness
  with pytest.raises(ValueError, match="refusing historical published r3 witness"):
    run_negative_mutation_gate(
      v4_25_root=_ATTEMPT_25_R3,
      v4_25_witness=_R3_WITNESS,
      g1_cu_report_path=g1_cu,
      v4_24_dir=_V4_24,
      out_gates_dir=tmp_path / "off_hist",
      repo_root=REPO_ROOT,
    )

  # 3. Official mode on r3 even WITH approved strict witness fails closed on missing persisted inputs
  with pytest.raises(RuntimeError, match="missing persisted raw inputs directory"):
    run_negative_mutation_gate(
      v4_25_root=_ATTEMPT_25_R3,
      v4_25_witness=isomorphic_precapture_bundle["approved_path"],
      g1_cu_report_path=g1_cu,
      v4_24_dir=_V4_24,
      out_gates_dir=tmp_path / "off_r3_missing_inputs",
      repo_root=REPO_ROOT,
    )

  # 4. Official staging refuses reusing narrow_test_non_official negative gate and leaves no stale copy
  bad_off = tmp_path / "refuse_narrow_publish"
  with pytest.raises(RuntimeError, match="narrow_test_non_official"):
    stage_r27_formal_and_gates(
      bad_off,
      gates_src=_GATES_R3,
      live_rerun_src=_LIVE_LATEST,
      w3_src=_W3_R3,
      v4_24_dir=_V4_24,
      coi_dir=_COI_R3,
      coi_subdir="coi_r3",
      v4_25_src=_ATTEMPT_25_R3,
      v4_26_src=_ATTEMPT_26_R3,
      stage_snapshot=True,
      repo_root=REPO_ROOT,
      negative_gate_src=staged_narrow_root / "gates",
      allow_narrow_test=False,
    )
  assert not (bad_off / "gates/negative_mutation_gate.json").exists()
  assert not (bad_off / "gates/negative_mutation_raw").exists()


def test_r27_positive_full_recomputation_and_cli(staged_positive_root: Path) -> None:
  verdict, rc, summary, errs = _run_official_gate(staged_positive_root)
  assert (verdict, rc) == ("PASS", 0), errs
  jsum = summary["junit_reconciliation"]["summary"]
  assert jsum["baseline_suites"] == 6
  assert jsum["live_rerun_suites"] == 3
  assert jsum["live_rerun_passed"] == 47
  assert jsum["mandatory_v4_live_passed"] == 18
  assert jsum["mandatory_other_live_passed"] == 29
  assert jsum["still_uncovered_unique_ids"] == [ONLY_ALLOWED_INAPPLICABLE_SKIP_ID]
  assert summary["v4_24_formal"]["layer1"] == "PROVED"
  assert summary["v4_24_formal"]["layer2"] == "PROVED_PROTOCOL_SPEC"
  assert summary["v4_24_formal"]["layer3"] == "BLOCKED"
  assert summary["v4_24_formal"]["rtl_mutants_killed"] == 6
  assert summary["v4_24_formal"]["spec_mutants_killed"] == 3
  assert summary["v4_26_warm_reuse"]["whole_tile_temporal_classification"] == "BLOCKED"
  assert summary["v4_26_warm_reuse"]["r09_supply_arb_mutants_killed_count"] == 6
  assert summary["v4_26_warm_reuse"]["r26_warm_slot_reuse_mutant_killed"] is True
  assert summary["c022_equivalence"] == {
    "pass": True,
    "baseline_equal": True,
    "tile_pmu_equal": True,
    "scenarios": 4,
  }
  assert summary["r25_negative_check"] == {"pass": True, "measured_window": [9728, 17169]}
  assert summary["negative_mutation_gate"]["pass"] is True
  assert summary["negative_mutation_gate"]["rejected"] == 41
  assert summary["negative_mutation_gate"]["total"] == 41
  assert summary["negative_mutation_gate"]["batch_mode"] == BATCH_MODE_OFFICIAL
  assert summary["negative_mutation_gate"]["official_delivery_eligible"] is True
  assert summary["final_dependency_map"]["negative_mutation_gate_counts"] == {"rejected": 41, "total": 41}
  assert stage_cli_main(["verify", "--root", str(staged_positive_root)]) == 0


def test_r27_rejects_copied_old_r3_23_case_negative_gate_and_refuses_stale_staging(
  staged_positive_root: Path, tmp_path: Path
) -> None:
  """Copying old r3's 23-case negative_mutation_gate.json or stale verifier map MUST FAIL."""
  mut = _clone_root(staged_positive_root, tmp_path / "copied_r3")
  shutil.copyfile(_GATES_R3 / "negative_mutation_gate.json", mut / "gates/negative_mutation_gate.json")
  shutil.rmtree(mut / "gates/negative_mutation_raw")
  verdict, rc, _, errs = _run_official_gate(mut)
  assert (verdict, rc) == ("FAIL", 1), errs
  assert any("stale v1/r3" in m or "cn_cu_v4_negative_mutation_gate/v2" in m for _, m in errs), errs

  # Even if someone kept raw dir intact and only copied old r3 JSON -> FAIL
  mut2 = _clone_root(staged_positive_root, tmp_path / "copied_r3_with_raw")
  shutil.copyfile(_GATES_R3 / "negative_mutation_gate.json", mut2 / "gates/negative_mutation_gate.json")
  v2, rc2, _, e2 = _run_official_gate(mut2)
  assert (v2, rc2) == ("FAIL", 1), e2
  assert any("exact ID set mismatch" in m or "cn_cu_v4_negative_mutation_gate/v2" in m for _, m in e2), e2

  # Stale v2 receipt missing newly added BLOCKER-1/3 verifier files -> FAIL (cannot bypass snapshot)
  mut3 = _clone_root(staged_positive_root, tmp_path / "stale_verifier_map")
  neg_p3 = mut3 / "gates/negative_mutation_gate.json"
  neg3 = json.loads(neg_p3.read_text(encoding="utf-8"))
  neg3["batch_binding"]["verifier_source_sha256"].pop(
    "hardware/coral_nexus/verification/checkers/cu_v4_row_contracts.py"
  )
  neg3["batch_binding"]["verifier_source_sha256"].pop(
    "hardware/coral_nexus/verification/oracle/cu_v4_arch_oracle.py"
  )
  for c in neg3["cases"]:
    rp3 = mut3 / c["raw_receipt_relpath"]
    rec3 = json.loads(rp3.read_text(encoding="utf-8"))
    rec3["batch_binding"] = neg3["batch_binding"]
    _write_json(rp3, rec3)
    c["raw_receipt_sha256"] = _sha256_file(rp3)
  _write_json(neg_p3, neg3)
  _write_json(
    mut3 / "formal/final_dependency_map.json", build_final_dependency_map(mut3, coi_subdir="coi_r3")
  )
  v3, rc3, _, e3 = _run_official_gate(mut3)
  assert (v3, rc3) == ("FAIL", 1), e3
  assert any("verifier_source_sha256 checker set mismatch" in m for _, m in e3), e3

  # Staging without valid v2 negative_gate_src AND without full v4_25 captures MUST refuse stale r3 JSON
  min_v25 = tmp_path / "min_v25"
  min_v25.mkdir()
  shutil.copyfile(_ATTEMPT_25_R3 / "receipt.json", min_v25 / "receipt.json")
  for b in ("cs1_c2", "cs1_c2_vme", "r5_n1", "r5_n2", "v4_n1", "v4_n2", "v4_n3", "v4_n4"):
    for rel in ("build_meta.json", "library.sha256", "work/materialize_manifest.json"):
      dp = min_v25 / f"builds_sync/{b}/{rel}"
      dp.parent.mkdir(parents=True, exist_ok=True)
      shutil.copyfile(_ATTEMPT_25_R3 / f"builds_sync/{b}/{rel}", dp)
  with pytest.raises(RuntimeError, match="refusing to copy stale v1 r3 JSON"):
    stage_r27_formal_and_gates(
      tmp_path / "bad_stage",
      gates_src=_GATES_R3,
      live_rerun_src=_LIVE_LATEST,
      w3_src=_W3_R3,
      v4_24_dir=_V4_24,
      coi_dir=_COI_R3,
      coi_subdir="coi_r3",
      v4_25_src=min_v25,
      v4_26_src=_ATTEMPT_26_R3,
      stage_snapshot=True,
      repo_root=REPO_ROOT,
    )


def test_r27_rejects_negative_gate_tampering_allowlist_hang_noop_and_provenance_drift(
  staged_positive_root: Path, tmp_path: Path
) -> None:
  def _rehash_case_and_dag(root: Path, cid: str) -> None:
    rp = root / f"gates/negative_mutation_raw/{cid}.json"
    rec = json.loads(rp.read_text(encoding="utf-8"))
    neg_p = root / "gates/negative_mutation_gate.json"
    neg = json.loads(neg_p.read_text(encoding="utf-8"))
    for c in neg["cases"]:
      if c["id"] == cid:
        c["verdict"] = rec["mutated_result"]["verdict"]
        c["exit_code"] = rec["mutated_result"]["exit_code"]
        c["timed_out"] = rec["mutated_result"]["timed_out"]
        c["detail"] = rec["mutated_result"]["raw_detail"]
        c["raw_receipt_sha256"] = _sha256_file(rp)
    _write_json(neg_p, neg)
    _write_json(
      root / "formal/final_dependency_map.json", build_final_dependency_map(root, coi_subdir="coi_r3")
    )

  # 1. Wrong verdict (R01 alias expects exact 'input_error'/3, NOT wide allowlist 'FAIL'/1) -> FAIL
  m1 = _clone_root(staged_positive_root, tmp_path / "m_wrong_verdict")
  cid = "R01_cancel_alias_y_and_corrupt_official_y"
  rp = m1 / f"gates/negative_mutation_raw/{cid}.json"
  rec = json.loads(rp.read_text(encoding="utf-8"))
  rec["mutated_result"]["verdict"] = "FAIL"
  rec["mutated_result"]["exit_code"] = 1
  _write_json(rp, rec)
  _rehash_case_and_dag(m1, cid)
  v1, rc1, _, e1 = _run_official_gate(m1)
  assert (v1, rc1) == ("FAIL", 1)
  assert any("!= catalog ('input_error', 3)" in m for _, m in e1), e1

  # 2. Missing characteristic reason token -> FAIL
  m2 = _clone_root(staged_positive_root, tmp_path / "m_bad_reason")
  rp2 = m2 / f"gates/negative_mutation_raw/{cid}.json"
  rec2 = json.loads(rp2.read_text(encoding="utf-8"))
  rec2["mutated_result"]["raw_detail"] = "generic unrelated error"
  _write_json(rp2, rec2)
  _rehash_case_and_dag(m2, cid)
  v2, rc2, _, e2 = _run_official_gate(m2)
  assert (v2, rc2) == ("FAIL", 1)
  assert any("missing catalog required token" in m for _, m in e2), e2

  # 3. Hang / timed_out=True cannot count as rejection -> FAIL
  m3 = _clone_root(staged_positive_root, tmp_path / "m_timeout")
  cid3 = "R03_triple_lmd_parent_tag_tamper"
  rp3 = m3 / f"gates/negative_mutation_raw/{cid3}.json"
  rec3 = json.loads(rp3.read_text(encoding="utf-8"))
  rec3["mutated_result"]["timed_out"] = True
  _write_json(rp3, rec3)
  _rehash_case_and_dag(m3, cid3)
  v3, rc3, _, e3 = _run_official_gate(m3)
  assert (v3, rc3) == ("FAIL", 1)
  assert any("timed_out" in m for _, m in e3), e3

  # 4. Failed clean baseline control -> FAIL
  m4 = _clone_root(staged_positive_root, tmp_path / "m_clean_fail")
  rp4 = m4 / f"gates/negative_mutation_raw/{cid3}.json"
  rec4 = json.loads(rp4.read_text(encoding="utf-8"))
  rec4["clean_control"]["verdict"] = "FAIL"
  _write_json(rp4, rec4)
  _rehash_case_and_dag(m4, cid3)
  v4, rc4, _, e4 = _run_official_gate(m4)
  assert (v4, rc4) == ("FAIL", 1)
  assert any("clean_control did not PASS" in m for _, m in e4), e4

  # 5. No-op mutation_diff (before == after) -> FAIL
  m5 = _clone_root(staged_positive_root, tmp_path / "m_noop")
  rp5 = m5 / f"gates/negative_mutation_raw/{cid3}.json"
  rec5 = json.loads(rp5.read_text(encoding="utf-8"))
  rec5["mutation_diff"]["changed_files"][0]["after_sha256"] = rec5["mutation_diff"]["changed_files"][0][
    "before_sha256"
  ]
  _write_json(rp5, rec5)
  _rehash_case_and_dag(m5, cid3)
  v5, rc5, _, e5 = _run_official_gate(m5)
  assert (v5, rc5) == ("FAIL", 1)
  assert any("distinct before/after sha256" in m for _, m in e5), e5

  # 6. Verifier source drift in tools/repo_snapshot/ (incl. new BLOCKER-1/3 files!) -> FAIL
  for rel_ver in (
    "hardware/coral_nexus/verification/checkers/cu_v4_cancel_check.py",
    "hardware/coral_nexus/verification/checkers/cu_v4_row_contracts.py",
    "hardware/coral_nexus/verification/oracle/cu_v4_arch_oracle.py",
  ):
    m6 = _clone_root(staged_positive_root, tmp_path / f"m_drift_{Path(rel_ver).stem}")
    vsrc = m6 / "tools/repo_snapshot" / rel_ver
    vsrc.write_text(vsrc.read_text(encoding="utf-8") + "\n# modified verifier\n", encoding="utf-8")
    v6, rc6, _, e6 = _run_official_gate(m6)
    assert (v6, rc6) == ("FAIL", 1)
    assert any("verifier_source_sha256 drift" in m and rel_ver in m for _, m in e6), e6

  # 7. Batch binding v4_25_receipt_sha256 mismatch -> FAIL
  m7 = _clone_root(staged_positive_root, tmp_path / "m_batch_drift")
  rec25_p = m7 / "v4_25/receipt.json"
  rec25_p.write_text(rec25_p.read_text(encoding="utf-8") + "\n", encoding="utf-8")
  v7, rc7, _, e7 = _run_official_gate(m7)
  assert (v7, rc7) == ("FAIL", 1)
  assert any("v4_25_receipt_sha256" in m for _, m in e7), e7

  # 8. R11 P3 zeroed cu.seal in gates/gate_g1_cu -> FAIL (semantic token, not digest only!)
  m8 = _clone_root(staged_positive_root, tmp_path / "m_zero_seal")
  g1_p = m8 / "gates/gate_g1_cu/g1_gate_report.json"
  g1 = json.loads(g1_p.read_text(encoding="utf-8"))
  for c in g1["checks"]:
    if c["check"] == "cu.seal":
      c["detail"] = "0" * 64
  _write_json(g1_p, g1)
  v8, rc8, _, e8 = _run_official_gate(m8)
  assert (v8, rc8) == ("FAIL", 1)
  assert any("missing expected seal" in m for _, m in e8), e8

  # 9. Verbatim formal_mutants.json remove_g1_check (drop seal.joint) -> FAIL citing REQUIRED_G1_CHECKS
  m9 = _clone_root(staged_positive_root, tmp_path / "m_remove_g1_check")
  g1_plain_p = m9 / "gates/gate_g1/g1_gate_report.json"
  g1_plain = json.loads(g1_plain_p.read_text(encoding="utf-8"))
  g1_plain["checks"] = [c for c in g1_plain["checks"] if c.get("check") != "seal.joint"]
  _write_json(g1_plain_p, g1_plain)
  v9, rc9, _, e9 = _run_official_gate(m9)
  assert (v9, rc9) == ("FAIL", 1)
  assert any("REQUIRED_G1_CHECKS" in m and "seal.joint" in m for _, m in e9), e9

  # 10. Official batch_mode carrying narrow_test_overlays -> FAIL
  m10 = _clone_root(staged_positive_root, tmp_path / "m_official_with_overlays")
  neg10_p = m10 / "gates/negative_mutation_gate.json"
  neg10 = json.loads(neg10_p.read_text(encoding="utf-8"))
  neg10["batch_binding"]["narrow_test_overlays"] = {"witness_draft_sha256": "0" * 64}
  for c in neg10["cases"]:
    rp10 = m10 / c["raw_receipt_relpath"]
    r10 = json.loads(rp10.read_text(encoding="utf-8"))
    r10["batch_binding"] = neg10["batch_binding"]
    _write_json(rp10, r10)
    c["raw_receipt_sha256"] = _sha256_file(rp10)
  _write_json(neg10_p, neg10)
  _write_json(
    m10 / "formal/final_dependency_map.json", build_final_dependency_map(m10, coi_subdir="coi_r3")
  )
  v10, rc10, _, e10 = _run_official_gate(m10)
  assert (v10, rc10) == ("FAIL", 1)
  assert any("forbids narrow_test_overlays" in m for _, m in e10), e10


@pytest.mark.parametrize(
  "rel_target,semantic_token",
  [
    ("formal/final_dependency_map.json", "card_dependency_closure"),
    ("formal/v4_26_warm_reuse/audit.json", "whole_tile_temporal_classification must be BLOCKED"),
    ("gates/c022_equivalence/report.json", "c022_equivalence/report.json field"),
    ("gates/junit_reconciliation.json", "junit_reconciliation.json differs from raw 6+3 XML"),
    ("gates/negative_mutation_gate.json", "missing required batch_binding"),
    ("gates/r25_negative_check.json", "r25_negative_check.json field"),
  ],
)
def test_r27_rejects_pass_true_stub_counterexamples(
  staged_positive_root: Path, tmp_path: Path, rel_target: str, semantic_token: str
) -> None:
  """Verbatim formal_mutants.json 'empty_except_pass_and_schema' stubs MUST hit target semantic check."""
  mut = _clone_root(staged_positive_root, tmp_path / "mut")
  tp = mut / rel_target
  orig = json.loads(tp.read_text(encoding="utf-8"))
  tp.write_text(json.dumps({"schema": orig["schema"], "pass": True}) + "\n", encoding="utf-8")
  verdict, rc, _, errs = _run_official_gate(mut)
  assert (verdict, rc) == ("FAIL", 1), (rel_target, errs)
  # Ensure rejection hits the target semantic verifier itself, NOT just a final_dependency_map digest diff!
  target_errs = (
    errs
    if rel_target == "formal/final_dependency_map.json"
    else [(v, m) for v, m in errs if "final_dependency_map.json" not in m]
  )
  assert any(v == "FAIL" and semantic_token in m for v, m in target_errs), (rel_target, target_errs)


@pytest.mark.parametrize(
  "rel_target,payload,expect_substr",
  [
    ("formal/v4_24/leaf_green_cold_audit.json", "{}", "leaf_green_cold_audit.json"),
    ("formal/v4_24/leaf_green_cold_result.json", '{"ok":false,"status":"PASS"}', "ok=True"),
    ("formal/v4_24/mutants_rtl/m6_drop_both_ready_gate_result.json", "{}", "m6_drop_both_ready_gate"),
    ("formal/v4_24/mutants_spec/s2_drop_cap_spec.log", "unexpected timeout\n", "timeout"),
    ("formal/v4_24/mutants_spec/s2_drop_cap_spec.log", "", "empty spec mutant log"),
  ],
)
def test_r27_rejects_lean_formal_mutants_json_counterexamples(
  staged_positive_root: Path, tmp_path: Path, rel_target: str, payload: str, expect_substr: str
) -> None:
  """Exact formal_mutants.json Lean cold-audit/result/RTL-mutant/spec-timeout counterexamples MUST FAIL."""
  mut = _clone_root(staged_positive_root, tmp_path / "mut")
  (mut / rel_target).write_text(payload, encoding="utf-8")
  verdict, rc, _, errs = _run_official_gate(mut)
  assert (verdict, rc) == ("FAIL", 1), errs
  non_dag = [(v, m) for v, m in errs if "final_dependency_map.json" not in m]
  assert any(v == "FAIL" and expect_substr in m for v, m in non_dag), non_dag


@pytest.mark.parametrize(
  "missing_rel",
  [
    "formal/v4_24/audit.json",
    "formal/v4_24/layer2.log",
    "formal/coi_r3/v4_n1_mutant_coi_report.json",
    "formal/v4_26_warm_reuse/w3_raw/v4_15_last_use_multi.json",
    "formal/final_dependency_map.json",
    "gates/gate_g1_cu/g1_gate_report.json",
    "gates/junit/baseline/w3_targeted_r3.xml",
    "gates/junit/live_rerun/raw_junit/v4_exec_abi_live_4.xml",
    "gates/junit/live_rerun/logs/v4_exec_abi_live_4.rc",
    "gates/c022_equivalence/cur/l2-admission-wait.tile_pmu.json",
    "gates/c022_equivalence/ref/profile-reconfiguration.report.json",
    "gates/negative_mutation_gate.json",
    "gates/negative_mutation_raw/R01_cancel_alias_y_and_corrupt_official_y.json",
    "gates/r25_negative_check.json",
    "v4_25/receipt.json",
    "tools/repo_snapshot/hardware/coral_nexus/verification/checkers/cu_v4_row_contracts.py",
    "tools/repo_snapshot/hardware/coral_nexus/verification/oracle/cu_v4_arch_oracle.py",
  ],
)
def test_r27_missing_raw_artifact_returns_incomplete(
  staged_positive_root: Path, tmp_path: Path, missing_rel: str
) -> None:
  """Missing required raw artifacts MUST report pure INCOMPLETE (exit 2), naming exact missing path."""
  mut = _clone_root(staged_positive_root, tmp_path / "mut")
  (mut / missing_rel).unlink()
  rec, rc = verify_r27_root_cli(mut)
  assert (rec["verdict"], rc) == ("INCOMPLETE", 2), rec["errors"]
  assert not any(e["verdict"] == "FAIL" for e in rec["errors"]), rec["errors"]
  assert any(e["verdict"] == "INCOMPLETE" and missing_rel in e["message"] for e in rec["errors"]), rec[
    "errors"
  ]


def test_r27_rejects_wrong_source_and_materialization(staged_positive_root: Path, tmp_path: Path) -> None:
  m1 = _clone_root(staged_positive_root, tmp_path / "m_coi_src")
  p_top = m1 / "tools/repo_snapshot/hardware/coral_nexus/rtl/top/coral_tile_scalar_top.sv"
  p_top.write_text(p_top.read_text(encoding="utf-8") + "\n// tamper\n", encoding="utf-8")
  v1, rc1, _, e1 = _run_official_gate(m1)
  assert (v1, rc1) == ("FAIL", 1)
  assert any("coral_tile_scalar_top_sha256" in m for _, m in e1)

  m2 = _clone_root(staged_positive_root, tmp_path / "m_leaf_src")
  p_leaf = m2 / "tools/repo_snapshot/hardware/coral_nexus/rtl/vme/cu_v4_supply_arb_gate.sv"
  p_leaf.write_text(p_leaf.read_text(encoding="utf-8") + "\n// changed\n", encoding="utf-8")
  v2, rc2, _, e2 = _run_official_gate(m2)
  assert (v2, rc2) == ("FAIL", 1)
  assert any("leaf proof invalid" in m for _, m in e2)

  m3 = _clone_root(staged_positive_root, tmp_path / "m_dep_src")
  p_dep = m3 / "tools/repo_snapshot/pipeline_validator/cosim/native_cu.py"
  p_dep.write_text(p_dep.read_text(encoding="utf-8") + "\n# drift\n", encoding="utf-8")
  v3, rc3, _, e3 = _run_official_gate(m3)
  assert (v3, rc3) == ("FAIL", 1)
  assert any("identity_manifest source digest mismatch" in m for _, m in e3)


def test_r27_rejects_wrong_junit_id_and_bad_rc(staged_positive_root: Path, tmp_path: Path) -> None:
  m1 = _clone_root(staged_positive_root, tmp_path / "m_bad_id")
  xp = m1 / "gates/junit/live_rerun/raw_junit/v4_exec_abi_live_4.xml"
  xml_txt = xp.read_text(encoding="utf-8")
  assert "test_v4_live_cu_transport_staging_and_atomicity[1]" in xml_txt
  xp.write_text(
    xml_txt.replace("test_v4_live_cu_transport_staging_and_atomicity[1]", "test_fake_substitute[1]", 1),
    encoding="utf-8",
  )
  v1, rc1, _, e1 = _run_official_gate(m1)
  assert (v1, rc1) == ("FAIL", 1)
  assert any("missing mandatory V4 live test IDs" in m for _, m in e1)

  m2 = _clone_root(staged_positive_root, tmp_path / "m_bad_rc")
  (m2 / "gates/junit/live_rerun/logs/v4_exec_abi_live_4.rc").write_text("1\n", encoding="utf-8")
  v2, rc2, _, e2 = _run_official_gate(m2)
  assert (v2, rc2) == ("FAIL", 1)
  assert any("exit_code" in m or ".rc=1" in m for _, m in e2)
  assert len(MANDATORY_V4_LIVE_IDS) == 18


def test_r27_rejects_20_23_mismatch_stale_r25_window_c022_pmu_and_blocked_promotion(
  staged_positive_root: Path, tmp_path: Path
) -> None:
  m1 = _clone_root(staged_positive_root, tmp_path / "m_20_23")
  dag_p = m1 / "formal/final_dependency_map.json"
  dag = json.loads(dag_p.read_text(encoding="utf-8"))
  dag["card_dependency_closure"]["V4-25"] = "V4-25 58/58 PASS + 23/23 live negative-mutation rejections"
  _write_json(dag_p, dag)
  v1, rc1, _, e1 = _run_official_gate(m1)
  assert (v1, rc1) == ("FAIL", 1)
  assert any("41/41" in m for _, m in e1)

  m2 = _clone_root(staged_positive_root, tmp_path / "m_r25_subwin")
  r25_p = m2 / "gates/r25_negative_check.json"
  r25 = json.loads(r25_p.read_text(encoding="utf-8"))
  r25["measured_window"] = [10485, 17015]
  _write_json(r25_p, r25)
  v2, rc2, _, e2 = _run_official_gate(m2)
  assert (v2, rc2) == ("FAIL", 1)
  assert any("measured_window" in m for _, m in e2)

  m3 = _clone_root(staged_positive_root, tmp_path / "m_c022_pmu")
  pmu_p = m3 / "gates/c022_equivalence/cur/l2-admission-wait.tile_pmu.json"
  pmu = json.loads(pmu_p.read_text(encoding="utf-8"))
  first_tile = sorted(pmu)[0]
  first_grp = sorted(pmu[first_tile])[0]
  first_k = sorted(pmu[first_tile][first_grp])[0]
  pmu[first_tile][first_grp][first_k] += 1
  _write_json(pmu_p, pmu)
  v3, rc3, _, e3 = _run_official_gate(m3)
  assert (v3, rc3) == ("FAIL", 1)
  assert any("tile_pmu mismatch" in m for _, m in e3)

  m4 = _clone_root(staged_positive_root, tmp_path / "m_promote_blocked")
  w_p = m4 / "formal/v4_26_warm_reuse/audit.json"
  w = json.loads(w_p.read_text(encoding="utf-8"))
  w["leanhardware_boundary"]["whole_tile_temporal_classification"] = "PROVED"
  _write_json(w_p, w)
  v4, rc4, _, e4 = _run_official_gate(m4)
  assert (v4, rc4) == ("FAIL", 1)
  assert any("must be BLOCKED" in m for _, m in e4)


def test_r27_archive_snapshot_cold_imports_and_dynamic_readme_rendering(tmp_path: Path) -> None:
  """Verify repo_snapshot cold-import closure (zero host repo) and dynamic README rendering."""
  arch = tmp_path / "arch_cold"
  _stage_py_deps(arch)
  _stage_repo_snapshot(arch)

  snap = arch / "tools/repo_snapshot"
  for rel in VERIFIER_SNAPSHOT_FILES:
    assert (snap / rel).is_file(), f"repo_snapshot missing {rel}"

  # Isolated cold import strictly from tools/py_deps + tools/repo_snapshot (ZERO host repo on sys.path!)
  probe_code = (
    "import sys\n"
    "sys.path = [p for p in sys.path if 'coral-npu-nexus' not in p]\n"
    "sys.path.insert(0, sys.argv[1])\n"
    "sys.path.insert(0, sys.argv[2])\n"
    "mods = [\n"
    "  'hardware.coral_nexus.verification.checkers.cu_v4_archive_verifier',\n"
    "  'hardware.coral_nexus.verification.checkers.cu_v4_r27_gate_check',\n"
    "  'hardware.coral_nexus.verification.checkers.cu_v4_negative_gate',\n"
    "  'hardware.coral_nexus.verification.checkers.cu_v4_examples_verifier',\n"
    "  'hardware.coral_nexus.verification.checkers.cu_v4_profile_verifier',\n"
    "  'hardware.coral_nexus.verification.checkers.cu_v4_r07_r08_check',\n"
    "  'hardware.coral_nexus.verification.checkers.cu_v4_row_contracts',\n"
    "  'hardware.coral_nexus.verification.oracle.cu_v4_arch_oracle',\n"
    "  'hardware.coral_nexus.verification.unit.cu.stage_v4_r27_gates',\n"
    "]\n"
    "import importlib\n"
    "for name in mods:\n"
    "  m = importlib.import_module(name)\n"
    "  assert sys.argv[2] in str(m.__file__), f'host import leak: {m.__file__}'\n"
  )
  res = subprocess.run(
    [sys.executable, "-I", "-c", probe_code, str(arch / "tools/py_deps"), str(snap)],
    capture_output=True,
    text=True,
    check=False,
  )
  assert res.returncode == 0, f"cold import failed:\n{res.stderr}"

  # Dynamic README rendering: renders custom tar/witness names and never claims completed independent review
  def _stub_run(rid: str, group: str = "architecture") -> dict[str, Any]:
    return {
      "id": rid,
      "group": group,
      "case": rid.split("/")[0],
      "mode": rid.split("/")[-1],
      "perfetto_relpaths": [f"derived/{rid}.perfetto.json"],
      "trace_txt_relpath": f"derived/{rid}.trace.txt",
      "disasm_relpath": f"derived/{rid}.disasm.txt",
      "sql_audit_relpath": f"derived/{rid}.sql-audit.json",
      "raw_capture_relpath": f"v4_25/{rid}",
      "slots_summary": {"A": {"status": "executed"}},
      "sql_verdict": "PASS",
      "sql_q1_errors": 0,
      "sql_q2_count": 12,
      "sql_q3_count": 8,
      "sql_lmd_count": 24,
    }

  (arch / "gates").mkdir(parents=True, exist_ok=True)
  (arch / "formal").mkdir(parents=True, exist_ok=True)
  (arch / "gates/negative_mutation_gate.json").write_text("{}\n", encoding="utf-8")
  (arch / "formal/final_dependency_map.json").write_text("{}\n", encoding="utf-8")
  readme = _render_derived_readme(
    arch,
    [_stub_run("four_mac_n4_2plus2/default_2plus2"), _stub_run("triple_lmd_n4_2plus2/full_pool")],
    [],
    {},
    {},
    {"counts": {}, "regressions_retained": [], "suspended_d_rows": []},
    {"layers": {"layer1": {}, "layer2": {}, "layer3": {}}},
    {
      "_subdir": "coi_r4",
      "_label": "builds_sync_r4 (coi_r4)",
      "v4_n1": {"classification": "VERIFIED_ELABORATED_COI", "pass": True},
      "v4_n4": {"classification": "VERIFIED_ELABORATED_COI", "pass": True},
      "v4_n1_mut": {"classification": "COI_VIOLATION", "pass": False},
    },
    tar_name="/some/host/dir/archive-v4-27-r4.tar.gz",
    external_witness_name="/some/host/dir/witness-v4-27-r4-external.json",
  )
  assert REQUIRED_REVIEW_STATE in readme
  assert "独立复核已完成" not in readme
  assert "独立复核与用户最终签收均尚未完成" in readme
  assert "archive-v4-27-r4.tar.gz" in readme
  assert "witness-v4-27-r4-external.json" in readme
  assert "archive-v4-27-r2" not in readme
  assert "witness-v4-27-r2" not in readme
  assert "/some/host/dir" not in readme
  assert "../gates/negative_mutation_gate.json" in readme
  assert "../formal/final_dependency_map.json" in readme


def test_r27_verify_negative_mutation_gate_standalone_on_official_root(staged_positive_root: Path) -> None:
  errs: list[tuple[str, str]] = []
  mat_sha, tree_dig, _ = _read_batch_materialization(staged_positive_root, errs)
  assert not errs
  summ, nerrs = verify_negative_mutation_gate(
    staged_positive_root, batch_mat_sha=mat_sha, batch_tree_dig=tree_dig, allow_narrow_test=False
  )
  assert not nerrs
  assert summ["pass"] is True
  assert summ["rejected"] == len(NEGATIVE_GATE_CATALOG) == 41


def _normalize_tree_0444_0555(root: Path) -> None:
  """Normalize every regular file to 0o444 and every directory (bottom-up) to 0o555."""
  dirs: list[Path] = []
  for dirpath, dirnames, filenames in os.walk(root):
    cur = Path(dirpath)
    dirs.append(cur)
    for fn in filenames:
      fp = cur / fn
      if not fp.is_symlink():
        os.chmod(fp, 0o444)
    for dn in dirnames:
      dp = cur / dn
      if dp.is_symlink():
        continue
  for d in reversed(dirs):
    os.chmod(d, 0o555)


def _restore_tree_writable_for_cleanup(root: Path) -> None:
  if not root.exists():
    return
  for dirpath, _dirnames, filenames in os.walk(root):
    cur = Path(dirpath)
    os.chmod(cur, 0o755)
    for fn in filenames:
      fp = cur / fn
      if not fp.is_symlink():
        os.chmod(fp, 0o644)


def _snapshot_tree_metadata(root: Path) -> dict[str, tuple[int, int, str | None]]:
  snap: dict[str, tuple[int, int, str | None]] = {}
  for dirpath, _dirnames, filenames in os.walk(root):
    cur = Path(dirpath)
    rel_d = "." if cur == root else cur.relative_to(root).as_posix()
    st_d = os.lstat(cur)
    snap[f"dir:{rel_d}"] = (stat.S_IMODE(st_d.st_mode), st_d.st_ino, None)
    for fn in sorted(filenames):
      fp = cur / fn
      rel_f = fp.relative_to(root).as_posix()
      st_f = os.lstat(fp)
      digest = None if fp.is_symlink() else _sha256_file(fp)
      snap[f"file:{rel_f}"] = (stat.S_IMODE(st_f.st_mode), st_f.st_ino, digest)
  return snap


def test_r27_readonly_0444_0555_positive_negative_non_pollution_and_no_repo_snapshot_copy(
  staged_positive_root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  """Real 0444/0555 non-root replay passes live negatives & R25, cleans /tmp, and never mutates inputs."""
  assert os.geteuid() != 0, "0444/0555 non-root regression test must run as non-root caller UID"

  # 1. Positive case on normalized 0444/0555 root + forbid shutil.copytree + check /tmp cleanup
  ro_pos = _clone_root(staged_positive_root, tmp_path / "ro_pos")
  _normalize_tree_0444_0555(ro_pos)
  try:
    before_meta = _snapshot_tree_metadata(ro_pos)
    tmp_root = Path(tempfile.gettempdir())
    before_tmp = {p.name for p in tmp_root.iterdir() if p.name.startswith(("r27_live_v24_", "r25_recomp_"))}

    def _forbid_copytree(*args: Any, **kwargs: Any) -> Any:
      raise AssertionError(f"shutil.copytree must not be called in R27 verify: {args!r} {kwargs!r}")

    monkeypatch.setattr(shutil, "copytree", _forbid_copytree)
    verdict, rc, summary, errs = _run_official_gate(ro_pos)
    assert (verdict, rc) == ("PASS", 0), errs
    assert summary["negative_mutation_gate"]["live_lightweight_checks"] == {
      "live_g1_cu_missing_check": True,
      "live_g1_cu_zero_seal": True,
      "live_formal_spec_timeout": True,
      "live_formal_missing_layer2": True,
    }
    assert summary["r25_negative_check"] == {"pass": True, "measured_window": [9728, 17169]}

    after_meta = _snapshot_tree_metadata(ro_pos)
    assert after_meta == before_meta
    assert after_meta["file:formal/v4_24/mutants_spec/s2_drop_cap_spec.log"][0] == 0o444
    assert after_meta["dir:formal/v4_24/mutants_spec"][0] == 0o555
    assert after_meta["dir:tools/repo_snapshot"][0] == 0o555
    after_tmp = {p.name for p in tmp_root.iterdir() if p.name.startswith(("r27_live_v24_", "r25_recomp_"))}
    assert after_tmp == before_tmp
  finally:
    monkeypatch.undo()
    _restore_tree_writable_for_cleanup(ro_pos)

  # 2. Negative cases on real 0444/0555 roots: semantic tamper -> FAIL (1), missing layer2 -> INCOMPLETE (2)
  ro_timeout = _clone_root(staged_positive_root, tmp_path / "ro_neg_timeout")
  (ro_timeout / "formal/v4_24/mutants_spec/s2_drop_cap_spec.log").write_text(
    "unexpected timeout\n", encoding="utf-8"
  )
  _normalize_tree_0444_0555(ro_timeout)
  try:
    before_t = _snapshot_tree_metadata(ro_timeout)
    vt, rct, _, et = _run_official_gate(ro_timeout)
    assert (vt, rct) == ("FAIL", 1), et
    assert any(v == "FAIL" and "timeout" in m.lower() for v, m in et), et
    assert _snapshot_tree_metadata(ro_timeout) == before_t
  finally:
    _restore_tree_writable_for_cleanup(ro_timeout)

  ro_r25_bad = _clone_root(staged_positive_root, tmp_path / "ro_neg_r25")
  r25_p = ro_r25_bad / "gates/r25_negative_check.json"
  r25_doc = json.loads(r25_p.read_text(encoding="utf-8"))
  r25_doc["measured_window"] = [10485, 17015]
  _write_json(r25_p, r25_doc)
  _normalize_tree_0444_0555(ro_r25_bad)
  try:
    before_r = _snapshot_tree_metadata(ro_r25_bad)
    vr, rcr, _, er = _run_official_gate(ro_r25_bad)
    assert (vr, rcr) == ("FAIL", 1), er
    assert any(v == "FAIL" and "measured_window" in m for v, m in er), er
    assert _snapshot_tree_metadata(ro_r25_bad) == before_r
  finally:
    _restore_tree_writable_for_cleanup(ro_r25_bad)

  # 3. _copy_tree_writable copies 0444/0555 source into writable independent inodes & cleans cleanly
  src_ro = tmp_path / "helper_src_ro"
  (src_ro / "sub").mkdir(parents=True)
  (src_ro / "sub/item.txt").write_text("original\n", encoding="utf-8")
  _normalize_tree_0444_0555(src_ro)
  try:
    orig_st = os.lstat(src_ro / "sub/item.txt")
    orig_sha = _sha256_file(src_ro / "sub/item.txt")
    with tempfile.TemporaryDirectory(prefix="r27_helper_chk_") as td:
      dst_w = Path(td) / "copy"
      _copy_tree_writable(src_ro, dst_w)
      cp_f = dst_w / "sub/item.txt"
      cp_st = os.lstat(cp_f)
      assert cp_st.st_ino != orig_st.st_ino
      assert stat.S_IMODE(cp_st.st_mode) & stat.S_IWUSR
      cp_f.write_text("mutated\n", encoding="utf-8")
      cp_f.unlink()
    assert _sha256_file(src_ro / "sub/item.txt") == orig_sha
    assert stat.S_IMODE(os.lstat(src_ro / "sub/item.txt").st_mode) == 0o444
  finally:
    _restore_tree_writable_for_cleanup(src_ro)


@pytest.mark.parametrize(
  "missing_rel",
  [
    "formal/v4_24/audit.json",
    "formal/v4_24/mutants_spec/s2_drop_cap_spec.log",
    "gates/gate_g1_cu/g1_gate_report.json",
    "v4_25/receipt.json",
    "v4_26/profile/receipt.json",
    "v4_26/profile/runs/ablation/both_double/warm/rep1/passive/window.json",
    "v4_26/profile/runs/ablation/both_double/warm/rep1/passive/manifest.json",
    "v4_26/profile/runs/ablation/both_double/warm/rep1/normal/window.json",
  ],
)
def test_r27_readonly_missing_critical_members_never_derive_fail(
  staged_positive_root: Path, tmp_path: Path, missing_rel: str
) -> None:
  """Critical missing members under 0444/0555 roots MUST stay pure INCOMPLETE (2), zero derived FAIL."""
  mut = _clone_root(staged_positive_root, tmp_path / "ro_miss")
  (mut / missing_rel).unlink()
  _normalize_tree_0444_0555(mut)
  try:
    rec, rc = verify_r27_root_cli(mut)
    assert (rec["verdict"], rc) == ("INCOMPLETE", 2), rec["errors"]
    assert not any(e["verdict"] == "FAIL" for e in rec["errors"]), rec["errors"]
    assert any(e["verdict"] == "INCOMPLETE" for e in rec["errors"]), rec["errors"]
  finally:
    _restore_tree_writable_for_cleanup(mut)


def test_r27_composite_precedence_3_gt_1_gt_2_gt_0_without_suppressing_independent_errors(
  staged_positive_root: Path, tmp_path: Path
) -> None:
  """Missing R25/formal files MUST NOT suppress independent FAIL (1) or input_error (3) errors."""
  # 1. Missing R25 passive/window.json (INCOMPLETE=2) + tampered r25_negative_check (FAIL=1) -> FAIL (1)
  m1 = _clone_root(staged_positive_root, tmp_path / "comp_12_r25")
  (m1 / "v4_26/profile/runs/ablation/both_double/warm/rep1/passive/window.json").unlink()
  r25_p = m1 / "gates/r25_negative_check.json"
  r25_doc = json.loads(r25_p.read_text(encoding="utf-8"))
  r25_doc["zero_prime_D_control_pass"] = False
  _write_json(r25_p, r25_doc)
  rec1, rc1 = verify_r27_root_cli(m1)
  assert (rec1["verdict"], rc1) == ("FAIL", 1), rec1["errors"]
  vset1 = {e["verdict"] for e in rec1["errors"]}
  assert {"INCOMPLETE", "FAIL"}.issubset(vset1), rec1["errors"]

  # 2. Missing formal/v4_24/audit.json (INCOMPLETE=2) + zeroed cu.seal (FAIL=1) -> FAIL (1)
  m2 = _clone_root(staged_positive_root, tmp_path / "comp_12_g1")
  (m2 / "formal/v4_24/audit.json").unlink()
  g1_p = m2 / "gates/gate_g1_cu/g1_gate_report.json"
  g1_doc = json.loads(g1_p.read_text(encoding="utf-8"))
  for c in g1_doc["checks"]:
    if c.get("check") == "cu.seal":
      c["detail"] = "0" * 64
  _write_json(g1_p, g1_doc)
  rec2, rc2 = verify_r27_root_cli(m2)
  assert (rec2["verdict"], rc2) == ("FAIL", 1), rec2["errors"]
  vset2 = {e["verdict"] for e in rec2["errors"]}
  assert {"INCOMPLETE", "FAIL"}.issubset(vset2), rec2["errors"]

  # 3. Symlink in R25 boundary.json (input_error=3) + tampered r25_negative_check (FAIL=1)
  #    + missing layer2.log (INCOMPLETE=2) -> input_error (3) with all 3 independent errors preserved!
  m3 = _clone_root(staged_positive_root, tmp_path / "comp_312")
  bnd_p = m3 / "v4_26/profile/runs/ablation/both_double/warm/rep1/passive/boundary.json"
  bnd_target = tmp_path / "outside_boundary.json"
  shutil.copyfile(bnd_p, bnd_target)
  bnd_p.unlink()
  bnd_p.symlink_to(bnd_target)
  r25_p3 = m3 / "gates/r25_negative_check.json"
  r25_doc3 = json.loads(r25_p3.read_text(encoding="utf-8"))
  r25_doc3["zero_prime_D_control_pass"] = False
  _write_json(r25_p3, r25_doc3)
  (m3 / "formal/v4_24/layer2.log").unlink()
  rec3, rc3 = verify_r27_root_cli(m3)
  assert (rec3["verdict"], rc3) == ("input_error", 3), rec3["errors"]
  vset3 = {e["verdict"] for e in rec3["errors"]}
  assert {"input_error", "FAIL", "INCOMPLETE"}.issubset(vset3), rec3["errors"]
