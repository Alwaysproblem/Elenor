"""Positive and negative mutation tests for the V4-01 requirement traceability matrix."""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

import pytest
import yaml

from hardware.coral_nexus.verification.matrix.cu_v4_traceability import (
  DEFAULT_MATRIX,
  REPO,
  TraceabilityError,
  validate_traceability,
)


def _load() -> dict[str, Any]:
  doc = yaml.safe_load(DEFAULT_MATRIX.read_bytes())
  assert isinstance(doc, dict)
  return doc


def test_committed_v4_traceability_matrix_passes() -> None:
  report = validate_traceability(_load(), repo=REPO)
  assert report["pass"] is True
  assert report["counts"]["five_example_pairs"] == 15
  assert report["counts"]["per_instance_lmd_witnesses"] == 10
  assert report["counts"]["continuous_cancel_reset_rows"] == 4
  assert report["counts"]["cards"] == 28
  assert report["counts"]["requirements_traced"] == 8 + 11 + 24 + 6


def test_rejects_missing_or_tampered_example_pair_and_slot_swap() -> None:
  doc = copy.deepcopy(_load())
  doc["mandatory_independent_groups"]["five_examples_15_pairs"].pop()
  with pytest.raises(TraceabilityError, match="15 example pairs"):
    validate_traceability(doc, repo=REPO)

  doc2 = copy.deepcopy(_load())
  doc2["mandatory_independent_groups"]["five_examples_15_pairs"][0]["useful_macs_per_ctx"] = 999
  with pytest.raises(TraceabilityError, match="useful_macs_per_ctx mismatch"):
    validate_traceability(doc2, repo=REPO)

  doc3 = copy.deepcopy(_load())
  doc3["mandatory_independent_groups"]["five_examples_slot_swap_controls"][1]["example"] = "cu_n4_pow"
  with pytest.raises(TraceabilityError, match="bad/dup swap example"):
    validate_traceability(doc3, repo=REPO)

  doc4 = copy.deepcopy(_load())
  doc4["mandatory_independent_groups"]["five_examples_slot_swap_controls"][0]["swapped_slots"] = {
    "ctx0": "A",
    "ctx1": "B",
  }
  with pytest.raises(TraceabilityError, match="swapped_slots"):
    validate_traceability(doc4, repo=REPO)


def test_rejects_dropped_or_tampered_four_mac_gate() -> None:
  doc = copy.deepcopy(_load())
  doc["mandatory_independent_groups"]["four_mac_gate"][0]["required_distinct_instances"] = [0, 1, 2]
  with pytest.raises(TraceabilityError, match="four_mac_gate"):
    validate_traceability(doc, repo=REPO)

  doc2 = copy.deepcopy(_load())
  doc2["mandatory_independent_groups"]["four_mac_gate"][0]["policy_schema"] = "cn_cu_setup_policy/v2"
  with pytest.raises(TraceabilityError, match="four_mac_gate must use policy v4"):
    validate_traceability(doc2, repo=REPO)

  doc3 = copy.deepcopy(_load())
  doc3["mandatory_independent_groups"]["four_mac_gate"][0]["mode"] = "injected"
  with pytest.raises(TraceabilityError, match="dual_2plus2_uninjected"):
    validate_traceability(doc3, repo=REPO)


def test_rejects_missing_or_duplicate_physical_instance_from_triple_lmd() -> None:
  doc = copy.deepcopy(_load())
  doc["mandatory_independent_groups"]["per_instance_triple_lmd"][3]["required_instances"].pop()
  with pytest.raises(TraceabilityError, match="unique required_instances"):
    validate_traceability(doc, repo=REPO)

  doc2 = copy.deepcopy(_load())
  doc2["mandatory_independent_groups"]["per_instance_triple_lmd"][1]["required_instances"][1][
    "instance"
  ] = 0
  with pytest.raises(TraceabilityError, match="duplicate instance index"):
    validate_traceability(doc2, repo=REPO)


def test_rejects_bench_only_or_downgraded_reset_substitute() -> None:
  doc = copy.deepcopy(_load())
  doc["mandatory_independent_groups"]["continuous_cancel_reset_reuse"][3]["same_dut_continuous"] = False
  with pytest.raises(TraceabilityError, match="same_dut_continuous"):
    validate_traceability(doc, repo=REPO)

  doc2 = copy.deepcopy(_load())
  doc2["mandatory_independent_groups"]["continuous_cancel_reset_reuse"][3]["provider"] = "cu_exec_r5_n4"
  with pytest.raises(TraceabilityError, match="bad cancel provider"):
    validate_traceability(doc2, repo=REPO)


def test_rejects_aggregate_pass_padding_and_unknown_row() -> None:
  doc = copy.deepcopy(_load())
  doc["requirement_traceability"][0]["rows"] = ["ALL_PASS"]
  with pytest.raises(TraceabilityError, match="forbidden PASS padding"):
    validate_traceability(doc, repo=REPO)

  doc2 = copy.deepcopy(_load())
  doc2["requirement_traceability"][0]["rows"] = ["nonexistent_row_id"]
  with pytest.raises(TraceabilityError, match="unknown row id"):
    validate_traceability(doc2, repo=REPO)


def test_rejects_missing_requirement_orphaned_row_or_missing_generalization() -> None:
  doc = copy.deepcopy(_load())
  doc["requirement_traceability"] = [
    r for r in doc["requirement_traceability"] if r["requirement_id"] != "P1-05"
  ]
  with pytest.raises(TraceabilityError, match="P1-05"):
    validate_traceability(doc, repo=REPO)

  doc2 = copy.deepcopy(_load())
  doc2["requirement_traceability"][0]["counterexamples"] = []
  with pytest.raises(TraceabilityError, match="counterexample"):
    validate_traceability(doc2, repo=REPO)

  doc3 = copy.deepcopy(_load())
  for entry in doc3["requirement_traceability"]:
    entry["rows"] = [rid for rid in entry["rows"] if rid != "ex1_pow_slot_swap"]
  with pytest.raises(TraceabilityError, match="orphaned non-legacy rows"):
    validate_traceability(doc3, repo=REPO)

  doc4 = copy.deepcopy(_load())
  doc4["additional_verification_rows"]["generalization_rows"] = [
    r
    for r in doc4["additional_verification_rows"]["generalization_rows"]
    if r["id"] != "gen_matmul_rvv_matmul_alt_layout"
  ]
  with pytest.raises(TraceabilityError, match="gen_matmul_rvv_matmul_alt_layout"):
    validate_traceability(doc4, repo=REPO)


def test_rejects_missing_or_fabricated_legacy_rejection_code() -> None:
  doc = copy.deepcopy(_load())
  doc["legacy_versions_and_seals"]["legacy_rejection_sets"]["package_loader_codes"]["cu_progress.py"].pop()
  with pytest.raises(TraceabilityError, match="legacy rejection codes missing"):
    validate_traceability(doc, repo=REPO)

  doc2 = copy.deepcopy(_load())
  doc2["legacy_versions_and_seals"]["legacy_rejection_sets"]["package_loader_codes"]["seal.py"].pop()
  with pytest.raises(TraceabilityError, match="legacy rejection codes missing"):
    validate_traceability(doc2, repo=REPO)

  doc3 = copy.deepcopy(_load())
  doc3["legacy_versions_and_seals"]["legacy_rejection_sets"]["package_loader_codes"]["seal.py"].append(
    "CU_FAKE_CODE"
  )
  with pytest.raises(TraceabilityError, match="fabricated/unknown rejection codes"):
    validate_traceability(doc3, repo=REPO)

  doc4 = copy.deepcopy(_load())
  doc4["legacy_versions_and_seals"]["version_families"]["new_cu_v4"]["additive_package_rejection_codes"][
    "cu_policy_contract.py"
  ].append("CU_TARGET")
  with pytest.raises(TraceabilityError, match="duplicate legacy set"):
    validate_traceability(doc4, repo=REPO)

  doc5 = copy.deepcopy(_load())
  doc5["legacy_versions_and_seals"]["version_families"]["new_cu_v4"]["additive_package_rejection_codes"][
    "cu_policy_contract.py"
  ].append("CU_FAKE_V4_CODE")
  with pytest.raises(TraceabilityError, match="fabricated/unknown rejection codes"):
    validate_traceability(doc5, repo=REPO)


def test_rejects_legacy_row_filling_v4_requirements() -> None:
  for req_id in ("AT-01", "CU-04", "MAT-08", "P1-03"):
    doc = copy.deepcopy(_load())
    entry = next(r for r in doc["requirement_traceability"] if r["requirement_id"] == req_id)
    entry["rows"].append("legacy_reg_cs1_matmul_dual")
    with pytest.raises(TraceabilityError, match="legacy regression row cannot satisfy"):
      validate_traceability(doc, repo=REPO)

  doc_only_leg = copy.deepcopy(_load())
  cu05 = next(r for r in doc_only_leg["requirement_traceability"] if r["requirement_id"] == "CU-05")
  cu05["rows"] = ["legacy_reg_cs1_matmul_dual"]
  with pytest.raises(TraceabilityError, match="at least one non-legacy v4 row"):
    validate_traceability(doc_only_leg, repo=REPO)


def test_rejects_perf_threshold_d_variant_or_missing_profile_workload() -> None:
  doc = copy.deepcopy(_load())
  doc["additional_verification_rows"]["facts_only_profile_experiments"]["authority"]["thresholds"] = {
    "min_gain": 1.1
  }
  with pytest.raises(TraceabilityError, match="thresholds must be null"):
    validate_traceability(doc, repo=REPO)

  doc2 = copy.deepcopy(_load())
  doc2["legacy_versions_and_seals"]["version_families"]["excluded_targets"][0]["executable"] = True
  with pytest.raises(TraceabilityError, match="cu_c2_n3_rvv"):
    validate_traceability(doc2, repo=REPO)

  doc3 = copy.deepcopy(_load())
  doc3["additional_verification_rows"]["facts_only_profile_experiments"]["providers"]["D"] = {
    "target": "cu_c2_n3_rvv",
    "rvv": "enhanced",
  }
  with pytest.raises(TraceabilityError, match="profile providers must be"):
    validate_traceability(doc3, repo=REPO)

  doc4 = copy.deepcopy(_load())
  doc4["additional_verification_rows"]["facts_only_profile_experiments"]["workloads"][0]["variants"].append(
    "D"
  )
  with pytest.raises(TraceabilityError, match="D-variant"):
    validate_traceability(doc4, repo=REPO)

  doc5 = copy.deepcopy(_load())
  doc5["additional_verification_rows"]["facts_only_profile_experiments"]["authority"][
    "forbid_theoretical_peak_as_measured"
  ] = False
  with pytest.raises(TraceabilityError, match="forbid_theoretical_peak_as_measured"):
    validate_traceability(doc5, repo=REPO)


def test_rejects_tampered_pins_resources_and_v4_table_budget() -> None:
  doc = copy.deepcopy(_load())
  doc["authority_pins"]["documents"]["cu_requirements"]["sha256"] = "0" * 64
  with pytest.raises(TraceabilityError, match="sha256 mismatch"):
    validate_traceability(doc, repo=REPO)

  doc_arch = copy.deepcopy(_load())
  doc_arch["authority_pins"]["materialized_tree"]["coralnpu_archive_sha256"] = "0" * 64
  with pytest.raises(TraceabilityError, match="coralnpu_archive_sha256 mismatch"):
    validate_traceability(doc_arch, repo=REPO)

  doc_t13 = copy.deepcopy(_load())
  doc_t13["authority_pins"]["documents"]["route_a_acceptance_review"]["sha256"] = "0" * 64
  with pytest.raises(TraceabilityError, match="sha256 mismatch"):
    validate_traceability(doc_t13, repo=REPO)

  doc2 = copy.deepcopy(_load())
  doc2["target_resources_n1_to_n4"]["cu_targets"]["cu_c2_n4"]["am_banks_per_instance"] = 1
  with pytest.raises(TraceabilityError, match="am_banks_per_instance mismatch"):
    validate_traceability(doc2, repo=REPO)

  doc3 = copy.deepcopy(_load())
  doc3["target_resources_n1_to_n4"]["legacy_a"]["vme_instances"] = 4
  with pytest.raises(TraceabilityError, match="cs1_c2: vme_instances mismatch"):
    validate_traceability(doc3, repo=REPO)

  doc4 = copy.deepcopy(_load())
  doc4["target_resources_n1_to_n4"]["excluded_enhanced_rvv"]["rvv_service_variant"] = "original"
  with pytest.raises(TraceabilityError, match="cu_c2_n3_rvv: rvv_service_variant mismatch"):
    validate_traceability(doc4, repo=REPO)

  doc5 = copy.deepcopy(_load())
  doc5["target_resources_n1_to_n4"]["budget_invariants"]["v4_table_max_bytes"] = 9528
  with pytest.raises(TraceabilityError, match="TBD_IN_V4_02"):
    validate_traceability(doc5, repo=REPO)

  doc6 = copy.deepcopy(_load())
  doc6["legacy_versions_and_seals"]["legacy_rejection_sets"]["route_a_audit_controls_r1_to_r9"] = ["x"] * 9
  with pytest.raises(TraceabilityError, match="expected R1_"):
    validate_traceability(doc6, repo=REPO)


def test_rejects_forged_status_in_progress_downstream_or_removed_user_gate() -> None:
  doc = copy.deepcopy(_load())
  doc["mandatory_independent_groups"]["five_examples_15_pairs"][0]["status"] = "PASS"
  with pytest.raises(TraceabilityError, match="must be NOT_STARTED"):
    validate_traceability(doc, repo=REPO)

  doc_row_ip = copy.deepcopy(_load())
  doc_row_ip["mandatory_independent_groups"]["five_examples_15_pairs"][0]["status"] = "IN_PROGRESS"
  with pytest.raises(TraceabilityError, match="must be NOT_STARTED"):
    validate_traceability(doc_row_ip, repo=REPO)

  doc_card_ip = copy.deepcopy(_load())
  doc_card_ip["card_dependency_graph"][1]["status"] = "IN_PROGRESS"
  with pytest.raises(TraceabilityError, match="V4-02: downstream card must be NOT_STARTED"):
    validate_traceability(doc_card_ip, repo=REPO)

  doc2 = copy.deepcopy(_load())
  doc2["signoff_boundaries"]["final_signoff_requires_explicit_user_trace_review"] = False
  with pytest.raises(TraceabilityError, match="final_signoff_requires_explicit_user_trace_review"):
    validate_traceability(doc2, repo=REPO)

  doc3 = copy.deepcopy(_load())
  doc3["signoff_boundaries"]["non_goals"].pop()
  with pytest.raises(TraceabilityError, match="non_goals"):
    validate_traceability(doc3, repo=REPO)


def test_rejects_card_dependency_cycle_serial_skip_and_missing_card() -> None:
  doc = copy.deepcopy(_load())
  doc["card_dependency_graph"][1]["depends_on"] = ["V4-01", "V4-03"]
  with pytest.raises(TraceabilityError, match="cycle detected"):
    validate_traceability(doc, repo=REPO)

  doc_skip = copy.deepcopy(_load())
  v4_20 = next(c for c in doc_skip["card_dependency_graph"] if c["card"] == "V4-20")
  v4_20["depends_on"] = ["V4-14", "V4-18"]
  with pytest.raises(TraceabilityError, match="violates Plan §8 serial execution"):
    validate_traceability(doc_skip, repo=REPO)

  doc2 = copy.deepcopy(_load())
  doc2["card_dependency_graph"].pop()
  with pytest.raises(TraceabilityError, match="28 cards"):
    validate_traceability(doc2, repo=REPO)


def test_cli_check_writes_receipt(tmp_path: Path) -> None:
  from hardware.coral_nexus.verification.matrix.cu_v4_traceability import main

  out = tmp_path / "receipt.json"
  rc = main(["--check", "--out", str(out)])
  assert rc == 0
  assert out.is_file()
