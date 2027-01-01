"""Controlled production negative-mutation runner, raw receipts & offline hard-gate verifier (R27).

Replaces self-reported `negative_mutation_gate.json` checks with:
1. An independent, pre-fixed authoritative catalog (`NEGATIVE_GATE_CATALOG`) covering all 23
   original r3 negative IDs PLUS 18 round-2 P0/P1 & hardening counterexamples (41 exact IDs total),
   each bound to a single exact expected verdict/exit code (`FAIL`/1, `INCOMPLETE`/2, or
   `input_error`/3), exact production verifier entrypoint, and characteristic reason tokens.
2. A reproducible controlled mutation runner (`run_negative_mutation_gate`) that runs clean baseline
   controls (`PASS`, exit 0), mutates isolated temp copies dynamically by semantic predicate (zero
   hardcoded sample line numbers), invokes real production verifiers with a hang/timeout guard, and
   writes per-case raw receipts (`gates/negative_mutation_raw/<case_id>.json`) + aggregated summary
   (`gates/negative_mutation_gate.json`, schema `cn_cu_v4_negative_mutation_gate/v2`) bound to the
   current batch (`v4_25/receipt.json`, witness, `builds_sync` materialization, `gate_g1_cu`,
   `formal/v4_24`, and verifier source digests in `tools/repo_snapshot/`).
3. A pure-offline hard-gate verifier (`verify_negative_mutation_gate`) that never trusts JSON
   `expected_verdicts`/`expected_substr`, verifies every per-case raw receipt + batch provenance +
   source/verifier digests, rejects non-official narrow-test batches unless explicitly authorized,
   and live-re-executes lightweight G1/formal negative controls.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import shutil
import signal
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import yaml

from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError
from hardware.coral_nexus.verification.checkers.cu_v4_derived_trace import sha256_file
from hardware.coral_nexus.verification.checkers.cu_v4_example_check import (
  verify_ex5_matmul_add_matmul,
  verify_kloop_preload_slices,
)
from hardware.coral_nexus.verification.checkers.cu_v4_examples_verifier import (
  _DEFAULT_SLOTS_BY_MODE,
  EXAMPLE_SPECS,
  VerifierError,
  _check_at03_raw,
  _check_cancel_reset_raw,
  _check_four_mac_raw,
  _check_general_v4_raw,
  _check_legacy_cs1_matmul_raw,
  _check_legacy_cs1_rvv_raw,
  _check_refusal_evidence,
  _check_repair_w4_cross_raw,
  _check_triple_lmd_raw,
  _const_oracle,
  _expected_general_params,
  _prepare_launch_from_root,
  evaluate_example_oracle,
  load_and_verify_witness,
  validate_g1_gate_report,
)
from hardware.coral_nexus.verification.checkers.cu_v4_general_check import check_v4_general_pair
from hardware.coral_nexus.verification.checkers.cu_v4_profile_verifier import (
  ACTIVE_V6_FREEZE_CANDIDATE_SHA256,
)
from hardware.coral_nexus.verification.checkers.cu_v4_r07_r08_check import (
  HISTORICAL_PUBLISHED_R3_WITNESS_SHA256,
  validate_witness_approval_and_contracts,
)
from hardware.coral_nexus.verification.checkers.cu_v4_regrade import regrade_v4_pair
from hardware.coral_nexus.verification.oracle.cu_v4_arch_oracle import (
  build_four_mac_flat_inputs,
  build_triple_lmd_flat_inputs,
)
from pipeline_validator.config import _StrictHwYamlLoader

NEGATIVE_GATE_SCHEMA_V2 = "cn_cu_v4_negative_mutation_gate/v2"
NEGATIVE_RECEIPT_SCHEMA_V1 = "cn_cu_v4_negative_mutation_receipt/v1"
BATCH_MODE_OFFICIAL = "official"
BATCH_MODE_NARROW_TEST = "narrow_test_non_official"

VERDICT_EXIT_MAP: dict[str, int] = {"PASS": 0, "FAIL": 1, "INCOMPLETE": 2, "input_error": 3}

VERIFIER_SNAPSHOT_FILES: tuple[str, ...] = (
  "hardware/coral_nexus/verification/checkers/cu_edges_check.py",
  "hardware/coral_nexus/verification/checkers/cu_multi_check.py",
  "hardware/coral_nexus/verification/checkers/cu_pipeline_check.py",
  "hardware/coral_nexus/verification/checkers/cu_regrade.py",
  "hardware/coral_nexus/verification/checkers/cu_terminal_credits.py",
  "hardware/coral_nexus/verification/checkers/cu_v4_archive_verifier.py",
  "hardware/coral_nexus/verification/checkers/cu_v4_bookmark_check.py",
  "hardware/coral_nexus/verification/checkers/cu_v4_boundary_check.py",
  "hardware/coral_nexus/verification/checkers/cu_v4_cancel_check.py",
  "hardware/coral_nexus/verification/checkers/cu_v4_derived_contracts.py",
  "hardware/coral_nexus/verification/checkers/cu_v4_derived_trace.py",
  "hardware/coral_nexus/verification/checkers/cu_v4_example_check.py",
  "hardware/coral_nexus/verification/checkers/cu_v4_examples_verifier.py",
  "hardware/coral_nexus/verification/checkers/cu_v4_general_check.py",
  "hardware/coral_nexus/verification/checkers/cu_v4_negative_gate.py",
  "hardware/coral_nexus/verification/checkers/cu_v4_perfetto_sql_audit.py",
  "hardware/coral_nexus/verification/checkers/cu_v4_physical_join.py",
  "hardware/coral_nexus/verification/checkers/cu_v4_probe_check.py",
  "hardware/coral_nexus/verification/checkers/cu_v4_profile_verifier.py",
  "hardware/coral_nexus/verification/checkers/cu_v4_r07_r08_check.py",
  "hardware/coral_nexus/verification/checkers/cu_v4_r27_gate_check.py",
  "hardware/coral_nexus/verification/checkers/cu_v4_refusal_check.py",
  "hardware/coral_nexus/verification/checkers/cu_v4_regrade.py",
  "hardware/coral_nexus/verification/checkers/cu_v4_return_check.py",
  "hardware/coral_nexus/verification/checkers/cu_v4_row_contracts.py",
  "hardware/coral_nexus/verification/checkers/cu_v4_w4_evidence.py",
  "hardware/coral_nexus/verification/checkers/cu_v4_window_evidence.py",
  "hardware/coral_nexus/verification/gates.py",
  "hardware/coral_nexus/verification/oracle/cu_v4_arch_oracle.py",
  "hardware/coral_nexus/verification/oracle/cu_v4_example_inputs.py",
  "hardware/coral_nexus/verification/oracle/cu_v4_oracle.py",
  "hardware/coral_nexus/verification/unit/cu/collect_v4_refusals.py",
  "hardware/coral_nexus/verification/unit/cu/stage_v4_r27_gates.py",
)

FORBIDDEN_INFRA_TOKENS: tuple[str, ...] = (
  "timed out",
  "sigterm",
  "sigkill",
  "command not found",
  "traceback (most recent call last)",
  "case execution timed out",
)


@dataclass(frozen=True)
class NegativeCaseSpec:
  """Authoritative pre-fixed contract for one R27 negative mutation case."""

  case_id: str
  review_item: str
  tier: Literal["legacy_23", "p0_p1_round2"]
  target_relpath: str
  verifier_entrypoint: str
  mutation_kind: str
  expected_verdict: Literal["FAIL", "INCOMPLETE", "input_error"]
  expected_exit_code: int
  required_tokens: tuple[str, ...]
  allow_timeout_word: bool = False


NEGATIVE_GATE_CATALOG: tuple[NegativeCaseSpec, ...] = (
  # --- Legacy 23 exact IDs ---
  NegativeCaseSpec(
    case_id="R01_cancel_y_1bit_flip_resigned",
    review_item="R01",
    tier="legacy_23",
    target_relpath="v4_25/architecture/cancel_reset_reuse_n1/mid_dma_load",
    verifier_entrypoint="cu_v4_examples_verifier._check_cancel_reset_raw",
    mutation_kind="flip_ctx0_y_byte0_both_sides_resigned",
    expected_verdict="FAIL",
    expected_exit_code=1,
    required_tokens=("oracle mismatch", "ctx0_Y"),
  ),
  NegativeCaseSpec(
    case_id="R02_cancel_w6_incarnation_tamper",
    review_item="R02",
    tier="legacy_23",
    target_relpath="v4_25/architecture/cancel_reset_reuse_n4_bilateral/ctx0_first_cancel",
    verifier_entrypoint="cu_v4_examples_verifier._check_cancel_reset_raw",
    mutation_kind="tamper_mfe_w6_terminal_incarnation",
    expected_verdict="FAIL",
    expected_exit_code=1,
    required_tokens=("ctx0_first_cancel", "late_obligation_crosses_owner_or_gen"),
  ),
  NegativeCaseSpec(
    case_id="R03_triple_lmd_edges_compute_clear",
    review_item="R03",
    tier="legacy_23",
    target_relpath="v4_25/architecture/triple_lmd_n1/full_pool",
    verifier_entrypoint="cu_v4_examples_verifier._check_triple_lmd_raw",
    mutation_kind="clear_edges_compute_on_preload_mac_edge",
    expected_verdict="FAIL",
    expected_exit_code=1,
    required_tokens=("edges/stall_and_am", "edges.compute=0"),
  ),
  NegativeCaseSpec(
    case_id="R03_triple_lmd_stall_and_am_operand_group_tamper",
    review_item="R03",
    tier="legacy_23",
    target_relpath="v4_25/architecture/triple_lmd_n1/full_pool",
    verifier_entrypoint="cu_v4_examples_verifier._check_triple_lmd_raw",
    mutation_kind="flip_stall_and_am_preload_mac_operand_group",
    expected_verdict="FAIL",
    expected_exit_code=1,
    required_tokens=("preload_mac", "group"),
  ),
  NegativeCaseSpec(
    case_id="R03_triple_lmd_stall_and_am_bank_tamper",
    review_item="R03",
    tier="legacy_23",
    target_relpath="v4_25/architecture/triple_lmd_n1/full_pool",
    verifier_entrypoint="cu_v4_examples_verifier._check_triple_lmd_raw",
    mutation_kind="flip_stall_and_am_preload_mac_bank",
    expected_verdict="FAIL",
    expected_exit_code=1,
    required_tokens=("preload_mac", "bank"),
  ),
  NegativeCaseSpec(
    case_id="R03_ex3_edges_operand_group_tamper",
    review_item="R03",
    tier="legacy_23",
    target_relpath="v4_25/runs/cu_n4_matmul_kloop/dual",
    verifier_entrypoint="cu_v4_general_check.check_v4_general_pair",
    mutation_kind="flip_edges_operand_consume_operand_group",
    expected_verdict="FAIL",
    expected_exit_code=1,
    required_tokens=("operand_group",),
  ),
  NegativeCaseSpec(
    case_id="R03_four_mac_y_1bit_flip_resigned",
    review_item="R03",
    tier="legacy_23",
    target_relpath="v4_25/architecture/four_mac_n4_2plus2/default_2plus2",
    verifier_entrypoint="cu_v4_examples_verifier._check_four_mac_raw",
    mutation_kind="flip_four_mac_ctx0_y_both_sides_resigned",
    expected_verdict="FAIL",
    expected_exit_code=1,
    required_tokens=("ctx0_Y.bin", "independent oracle mismatch"),
  ),
  NegativeCaseSpec(
    case_id="R04_ex5_edges_compute_a_flip",
    review_item="R04",
    tier="legacy_23",
    target_relpath="v4_25/architecture/gen_ex5_stage2_local_preload_control/dual",
    verifier_entrypoint="cu_v4_examples_verifier._check_general_v4_raw",
    mutation_kind="flip_ex5_edges_compute_a_word",
    expected_verdict="FAIL",
    expected_exit_code=1,
    required_tokens=("edges.compute.a",),
  ),
  NegativeCaseSpec(
    case_id="R04_ex5_stall_and_am_pe_b_flip",
    review_item="R04",
    tier="legacy_23",
    target_relpath="v4_25/runs/cu_n4_matmul_add_matmul/dual",
    verifier_entrypoint="cu_v4_example_check.verify_ex5_matmul_add_matmul",
    mutation_kind="flip_ex5_stall_and_am_pe_b_word",
    expected_verdict="FAIL",
    expected_exit_code=1,
    required_tokens=("stall_and_am pe_b mismatch",),
  ),
  NegativeCaseSpec(
    case_id="R04_ex5_stall_and_am_pe_a_flip",
    review_item="R04",
    tier="legacy_23",
    target_relpath="v4_25/runs/cu_n4_matmul_add_matmul/dual",
    verifier_entrypoint="cu_v4_example_check.verify_ex5_matmul_add_matmul",
    mutation_kind="flip_ex5_stall_and_am_pe_a_word",
    expected_verdict="FAIL",
    expected_exit_code=1,
    required_tokens=("stall_and_am pe_a mismatch",),
  ),
  NegativeCaseSpec(
    case_id="R04_ex5_w4_bank_write_byte_flip",
    review_item="R04",
    tier="legacy_23",
    target_relpath="v4_25/runs/cu_n4_matmul_add_matmul/dual",
    verifier_entrypoint="cu_v4_example_check.verify_ex5_matmul_add_matmul",
    mutation_kind="flip_ex5_w4_bank_write_payload_byte",
    expected_verdict="FAIL",
    expected_exit_code=1,
    required_tokens=("bank_write byte mismatch",),
  ),
  NegativeCaseSpec(
    case_id="R04_ex3_missing_producer_kind",
    review_item="R04",
    tier="legacy_23",
    target_relpath="v4_25/runs/cu_n4_matmul_kloop/dual",
    verifier_entrypoint="cu_v4_general_check.check_v4_general_pair",
    mutation_kind="drop_producer_kind_from_stall_and_am_row",
    expected_verdict="INCOMPLETE",
    expected_exit_code=2,
    required_tokens=("producer_kind",),
  ),
  NegativeCaseSpec(
    case_id="R05_ex1_op_seq_tamper",
    review_item="R05",
    tier="legacy_23",
    target_relpath="v4_25/runs/cu_n4_pow/dual",
    verifier_entrypoint="cu_v4_regrade.regrade_v4_pair",
    mutation_kind="tamper_uce_issue_retire_op_seq",
    expected_verdict="FAIL",
    expected_exit_code=1,
    required_tokens=("retire", "op_seq"),
  ),
  NegativeCaseSpec(
    case_id="R05_ex1_task_id_tamper",
    review_item="R05",
    tier="legacy_23",
    target_relpath="v4_25/runs/cu_n4_pow/dual",
    verifier_entrypoint="cu_v4_regrade.regrade_v4_pair",
    mutation_kind="tamper_boundary_admitted_task_id",
    expected_verdict="FAIL",
    expected_exit_code=1,
    required_tokens=("commitment",),
  ),
  NegativeCaseSpec(
    case_id="R06_at04_reason_code_tamper",
    review_item="R06",
    tier="legacy_23",
    target_relpath="v4_25/architecture/at04_v4_entry_and_move_ownership",
    verifier_entrypoint="cu_v4_examples_verifier._check_refusal_evidence",
    mutation_kind="tamper_bad_move_carrier_reason_code",
    expected_verdict="FAIL",
    expected_exit_code=1,
    required_tokens=("reason_code", "FAKE_OK_CODE"),
  ),
  NegativeCaseSpec(
    case_id="R06_at04_side_effect_tamper",
    review_item="R06",
    tier="legacy_23",
    target_relpath="v4_25/architecture/at04_v4_entry_and_move_ownership",
    verifier_entrypoint="cu_v4_examples_verifier._check_refusal_evidence",
    mutation_kind="tamper_runtime_write_readonly_illegal_write_count",
    expected_verdict="FAIL",
    expected_exit_code=1,
    required_tokens=("illegal_write_count",),
  ),
  NegativeCaseSpec(
    case_id="R07_dropped_order_qp",
    review_item="R07",
    tier="legacy_23",
    target_relpath="v4_25/architecture/repair_p1_01_dynamic_order_and_select",
    verifier_entrypoint="cu_v4_examples_verifier._check_general_v4_raw",
    mutation_kind="drop_order_qp_from_case_index",
    expected_verdict="FAIL",
    expected_exit_code=1,
    required_tokens=("subcase set mismatch", "order_qp"),
  ),
  NegativeCaseSpec(
    case_id="R07_invalid_extra_checker",
    review_item="R07",
    tier="legacy_23",
    target_relpath="v4_25/architecture/at03_v4_custom_fusion_and_general_programs",
    verifier_entrypoint="cu_v4_examples_verifier._check_at03_raw",
    mutation_kind="set_bogus_extra_checker_in_case_index",
    expected_verdict="FAIL",
    expected_exit_code=1,
    required_tokens=("extra_checker", "bogus_unknown_checker"),
  ),
  NegativeCaseSpec(
    case_id="R11_legacy_cs1_matmul_y_flip",
    review_item="R11",
    tier="legacy_23",
    target_relpath="v4_25/architecture/legacy/cs1_c2_matmul_dual",
    verifier_entrypoint="cu_v4_examples_verifier._check_legacy_cs1_matmul_raw",
    mutation_kind="flip_legacy_cs1_matmul_ctx0_y_byte0",
    expected_verdict="FAIL",
    expected_exit_code=1,
    required_tokens=("independent oracle mismatch", "ctx0"),
  ),
  NegativeCaseSpec(
    case_id="R11_legacy_cs1_rvv_y_flip_resigned",
    review_item="R11",
    tier="legacy_23",
    target_relpath="v4_25/architecture/legacy/cs1_c2_rvv_smoke",
    verifier_entrypoint="cu_v4_examples_verifier._check_legacy_cs1_rvv_raw",
    mutation_kind="flip_legacy_cs1_rvv_pow_output_byte0_resigned",
    expected_verdict="FAIL",
    expected_exit_code=1,
    required_tokens=("independent oracle mismatch", "output.bin"),
  ),
  NegativeCaseSpec(
    case_id="R11_g1_cu_missing_required_check",
    review_item="R11",
    tier="legacy_23",
    target_relpath="gates/gate_g1_cu/g1_gate_report.json",
    verifier_entrypoint="cu_v4_examples_verifier.validate_g1_gate_report",
    mutation_kind="drop_cu_seal_check_from_g1_cu_report",
    expected_verdict="FAIL",
    expected_exit_code=1,
    required_tokens=("REQUIRED_G1_CHECKS", "cu.seal"),
  ),
  NegativeCaseSpec(
    case_id="R24_w4_cross_path_payload_byte_flip",
    review_item="R24",
    tier="legacy_23",
    target_relpath="v4_25/architecture/repair_w4_cross_path_ordering",
    verifier_entrypoint="cu_v4_examples_verifier._check_repair_w4_cross_raw",
    mutation_kind="flip_w4_triad_scalar_req_payload_byte0",
    expected_verdict="FAIL",
    expected_exit_code=1,
    required_tokens=("w4_payload", "bank_write byte mismatch"),
  ),
  NegativeCaseSpec(
    case_id="R24_w4_cross_path_vle16_rsp_flip_resigned",
    review_item="R24",
    tier="legacy_23",
    target_relpath="v4_25/architecture/repair_w4_cross_path_ordering",
    verifier_entrypoint="cu_v4_examples_verifier._check_repair_w4_cross_raw",
    mutation_kind="flip_w4_triad_vec_rsp_payload_byte0",
    expected_verdict="FAIL",
    expected_exit_code=1,
    required_tokens=("w4_payload", "vec_rsp", "bank_read_deliver"),
  ),
  # --- Round-2 P0 / P1 & Hardening Cases (18 cases) ---
  NegativeCaseSpec(
    case_id="R01_cancel_alias_y_and_corrupt_official_y",
    review_item="R01",
    tier="p0_p1_round2",
    target_relpath="v4_25/architecture/cancel_reset_reuse_n1/active_mac",
    verifier_entrypoint="cu_v4_examples_verifier._check_cancel_reset_raw",
    mutation_kind="add_alias_y_rename_keys_and_corrupt_official_ctx0_y",
    expected_verdict="input_error",
    expected_exit_code=3,
    required_tokens=("unwitnessed extra file", "Y.bin"),
  ),
  NegativeCaseSpec(
    case_id="R01_cancel_omit_official_y_keep_alias",
    review_item="R01",
    tier="p0_p1_round2",
    target_relpath="v4_25/architecture/cancel_reset_reuse_n1/active_mac",
    verifier_entrypoint="cu_v4_examples_verifier._check_cancel_reset_raw",
    mutation_kind="delete_official_ctx0_y_keep_valid_alias_y",
    expected_verdict="input_error",
    expected_exit_code=3,
    required_tokens=("unwitnessed extra file", "Y.bin"),
  ),
  NegativeCaseSpec(
    case_id="R01_cancel_missing_gen2_inputs",
    review_item="R01",
    tier="p0_p1_round2",
    target_relpath="v4_25/architecture/cancel_reset_reuse_n1/active_mac",
    verifier_entrypoint="cu_v4_examples_verifier._check_cancel_reset_raw",
    mutation_kind="delete_gen2_inputs_directory",
    expected_verdict="INCOMPLETE",
    expected_exit_code=2,
    required_tokens=("missing gen2_inputs",),
  ),
  NegativeCaseSpec(
    case_id="R02_cancel_chain_open_after_freeze",
    review_item="R02",
    tier="p0_p1_round2",
    target_relpath="v4_25/architecture/cancel_reset_reuse_n1/active_mac",
    verifier_entrypoint="cu_v4_examples_verifier._check_cancel_reset_raw",
    mutation_kind="move_gen1_chain_open_after_cancel_freeze_edge",
    expected_verdict="FAIL",
    expected_exit_code=1,
    required_tokens=("action accepted after freeze",),
  ),
  NegativeCaseSpec(
    case_id="R02_cancel_error_to_done_tamper",
    review_item="R02",
    tier="p0_p1_round2",
    target_relpath="v4_25/architecture/cancel_reset_reuse_n1/active_mac",
    verifier_entrypoint="cu_v4_examples_verifier._check_cancel_reset_raw",
    mutation_kind="relabel_post_cancel_error_terminal_to_done",
    expected_verdict="FAIL",
    expected_exit_code=1,
    required_tokens=("active_mac", "late_obligation_crosses_owner_or_gen"),
  ),
  NegativeCaseSpec(
    case_id="R03_triple_lmd_parent_tag_tamper",
    review_item="R03",
    tier="p0_p1_round2",
    target_relpath="v4_25/architecture/triple_lmd_n1/full_pool",
    verifier_entrypoint="cu_v4_examples_verifier._check_triple_lmd_raw",
    mutation_kind="tamper_stall_and_am_parent_tag_to_deadbeef",
    expected_verdict="FAIL",
    expected_exit_code=1,
    required_tokens=("parent_tag=0xdeadbeef", "uce_issue E2"),
  ),
  NegativeCaseSpec(
    case_id="R03_triple_lmd_mac_gen_tamper",
    review_item="R03",
    tier="p0_p1_round2",
    target_relpath="v4_25/architecture/triple_lmd_n4_2plus2/full_pool",
    verifier_entrypoint="cu_v4_examples_verifier._check_triple_lmd_raw",
    mutation_kind="tamper_stall_and_am_preload_mac_group_generation",
    expected_verdict="FAIL",
    expected_exit_code=1,
    required_tokens=("group_generation 42", "active_gen"),
  ),
  NegativeCaseSpec(
    case_id="R04_ex5_w4_bank_read_deliver_byte_flip",
    review_item="R04",
    tier="p0_p1_round2",
    target_relpath="v4_25/runs/cu_n4_matmul_add_matmul/dual",
    verifier_entrypoint="cu_v4_example_check.verify_ex5_matmul_add_matmul",
    mutation_kind="flip_ex5_w4_bank_read_deliver_byte6",
    expected_verdict="FAIL",
    expected_exit_code=1,
    required_tokens=("bank_read_deliver byte mismatch", "lane=6"),
  ),
  NegativeCaseSpec(
    case_id="R05_ex1_scalar_return_source_tamper",
    review_item="R05",
    tier="p0_p1_round2",
    target_relpath="v4_25/runs/cu_n4_pow/dual",
    verifier_entrypoint="cu_v4_regrade.regrade_v4_pair",
    mutation_kind="relabel_scalar_lsu_return_source_to_vme_rt",
    expected_verdict="FAIL",
    expected_exit_code=1,
    required_tokens=("return source 'vme_rt' forbidden", "scalar_lsu"),
  ),
  NegativeCaseSpec(
    case_id="R06_at04_hold_write_baseline_edge_tamper",
    review_item="R06",
    tier="p0_p1_round2",
    target_relpath="v4_25/architecture/at04_v4_entry_and_move_ownership",
    verifier_entrypoint="cu_v4_examples_verifier._check_refusal_evidence",
    mutation_kind="weaken_hold_write_baseline_edge_to_1",
    expected_verdict="FAIL",
    expected_exit_code=1,
    required_tokens=("base_outbound_submit_edge=1",),
  ),
  NegativeCaseSpec(
    case_id="R06_at04_missing_live_rtl_controls",
    review_item="R06",
    tier="p0_p1_round2",
    target_relpath="v4_25/architecture/at04_v4_entry_and_move_ownership",
    verifier_entrypoint="cu_v4_examples_verifier._check_refusal_evidence",
    mutation_kind="delete_live_rtl_valid_controls_for_binding_select_oob",
    expected_verdict="INCOMPLETE",
    expected_exit_code=2,
    required_tokens=("missing", "raw control dir"),
  ),
  NegativeCaseSpec(
    case_id="R07_six_cell_vrf_preload_swap",
    review_item="R07",
    tier="p0_p1_round2",
    target_relpath="v4_25/architecture/gen_matmul_rvv_left_and_right_vrf_preload",
    verifier_entrypoint="cu_v4_examples_verifier._check_general_v4_raw",
    mutation_kind="swap_left_local_vrf_and_left_local_preload_subcases",
    expected_verdict="input_error",
    expected_exit_code=3,
    required_tokens=("witness pin",),
  ),
  NegativeCaseSpec(
    case_id="R08_tail_12x11x5_snan_zeroed",
    review_item="R08",
    tier="p0_p1_round2",
    target_relpath="v4_25/architecture/gen_non_square_two_axis_and_tail_12x11x5",
    verifier_entrypoint="cu_v4_examples_verifier._check_general_v4_raw",
    mutation_kind="zero_all_0x7f81_snan_halfwords_in_tail_12x11x5_w4",
    expected_verdict="FAIL",
    expected_exit_code=1,
    required_tokens=("sNaN scratch prefill",),
  ),
  NegativeCaseSpec(
    case_id="R18_ex2_vrf_balanced_chain_swap",
    review_item="R18",
    tier="p0_p1_round2",
    target_relpath="v4_25/runs/cu_n4_matmul/dual",
    verifier_entrypoint="cu_v4_general_check.check_v4_general_pair",
    mutation_kind="swap_chain_ids_across_two_same_owner_vrf_mac_rows",
    expected_verdict="FAIL",
    expected_exit_code=1,
    required_tokens=("MAC chain mismatch", "E2 chain"),
  ),
  NegativeCaseSpec(
    case_id="R24_w4_triad_frame_gen_tamper",
    review_item="R24",
    tier="p0_p1_round2",
    target_relpath="v4_25/architecture/repair_w4_cross_path_ordering",
    verifier_entrypoint="cu_v4_examples_verifier._check_repair_w4_cross_raw",
    mutation_kind="bump_w4_triad_read_txn_frame_generation_1_to_2",
    expected_verdict="FAIL",
    expected_exit_code=1,
    required_tokens=("w4_payload", "unadmitted frame_generation"),
  ),
  NegativeCaseSpec(
    case_id="R11_g1_cu_zero_seal_rejected",
    review_item="R11",
    tier="p0_p1_round2",
    target_relpath="gates/gate_g1_cu/g1_gate_report.json",
    verifier_entrypoint="cu_v4_examples_verifier.validate_g1_gate_report",
    mutation_kind="replace_g1_cu_seal_with_all_zeros",
    expected_verdict="FAIL",
    expected_exit_code=1,
    required_tokens=("cu.seal", "missing expected seal"),
  ),
  NegativeCaseSpec(
    case_id="R27_formal_spec_timeout_not_kill",
    review_item="R27",
    tier="p0_p1_round2",
    target_relpath="formal/v4_24",
    verifier_entrypoint="cu_v4_r27_gate_check.verify_v4_24_formal",
    mutation_kind="replace_v4_24_spec_mutant_log_with_timeout_text",
    expected_verdict="FAIL",
    expected_exit_code=1,
    required_tokens=("timeout", "s2_drop_cap_spec.log"),
    allow_timeout_word=True,
  ),
  NegativeCaseSpec(
    case_id="R27_missing_raw_formal_artifact_incomplete",
    review_item="R27",
    tier="p0_p1_round2",
    target_relpath="formal/v4_24",
    verifier_entrypoint="cu_v4_r27_gate_check.verify_v4_24_formal",
    mutation_kind="delete_formal_v4_24_layer2_log",
    expected_verdict="INCOMPLETE",
    expected_exit_code=2,
    required_tokens=("missing required archive member", "formal/v4_24/layer2.log"),
  ),
)

NEGATIVE_CATALOG_BY_ID: dict[str, NegativeCaseSpec] = {s.case_id: s for s in NEGATIVE_GATE_CATALOG}
LEGACY_23_IDS: frozenset[str] = frozenset(s.case_id for s in NEGATIVE_GATE_CATALOG if s.tier == "legacy_23")
ROUND2_P0_P1_IDS: frozenset[str] = frozenset(
  s.case_id for s in NEGATIVE_GATE_CATALOG if s.tier == "p0_p1_round2"
)


class _CaseTimeoutError(RuntimeError):
  pass


def _is_hex64(val: Any) -> bool:
  return isinstance(val, str) and len(val) == 64 and all(c in "0123456789abcdef" for c in val)


def _sha256_bytes(data: bytes) -> str:
  return hashlib.sha256(data).hexdigest()


def _write_json(path: Path, doc: Any) -> None:
  path.parent.mkdir(parents=True, exist_ok=True)
  path.write_text(json.dumps(doc, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _copy_regular_file_writable(src: Path, dst: Path) -> None:
  """Copy one regular file into a brand-new independent writable file without copying source mode."""
  if src.is_symlink() or not src.is_file():
    raise ValueError(f"writable copy requires a regular file (no symlinks): {src}")
  dst.parent.mkdir(parents=True, exist_ok=True)
  with src.open("rb") as fsrc, dst.open("wb") as fdst:
    shutil.copyfileobj(fsrc, fdst)


def _copy_tree_writable(src: Path, dst: Path) -> None:
  """Copy a directory tree into fresh writable subdirs and independent writable regular files."""
  if src.is_symlink() or not src.is_dir():
    raise ValueError(f"writable copy requires a regular directory (no symlinks): {src}")
  dst.mkdir(parents=True, exist_ok=True)
  for dirpath, dirnames, filenames in os.walk(src):
    cur_src = Path(dirpath)
    rel_dir = cur_src.relative_to(src)
    cur_dst = dst / rel_dir if rel_dir != Path(".") else dst
    cur_dst.mkdir(parents=True, exist_ok=True)
    for dname in sorted(dirnames):
      sp_d = cur_src / dname
      if sp_d.is_symlink():
        raise ValueError(f"symlink directory forbidden in writable copy: {sp_d}")
      (cur_dst / dname).mkdir(parents=True, exist_ok=True)
    for fname in sorted(filenames):
      _copy_regular_file_writable(cur_src / fname, cur_dst / fname)


def _file_rec(path: Path, relpath: str, origin: str) -> dict[str, Any]:
  return {"relpath": relpath, "origin": origin, "sha256": sha256_file(path), "bytes": path.stat().st_size}


def _rewrite_jsonl(
  path: Path, transform: Callable[[list[dict[str, Any]]], tuple[list[dict[str, Any]], str]]
) -> tuple[str, str, str]:
  """Read bounded JSONL (header + rows + trailer), transform rows, preserve header/trailer."""
  before = sha256_file(path)
  lines = path.read_text(encoding="utf-8").splitlines()
  if len(lines) < 3:
    raise RuntimeError(f"JSONL too short to mutate: {path}")
  hdr = lines[0]
  trailer = lines[-1]
  rows = [json.loads(ln) for ln in lines[1:-1]]
  new_rows, summary = transform(rows)
  out_lines = [hdr, *(json.dumps(r, separators=(",", ":")) for r in new_rows), trailer]
  path.write_text("\n".join(out_lines) + "\n", encoding="utf-8")
  after = sha256_file(path)
  if after == before:
    raise RuntimeError(f"mutation produced no byte change on {path}: {summary}")
  return before, after, summary


def _refresh_pair_report_digests(pair_dir: Path) -> None:
  """Refresh report.json evidence_sha256/edges_sha256/outputs so mutations test semantic checks."""
  rep_p = pair_dir / "report.json"
  if not rep_p.is_file():
    return
  rep = json.loads(rep_p.read_text(encoding="utf-8"))
  ev = rep.get("evidence_sha256")
  if isinstance(ev, dict):
    for rel in list(ev.keys()):
      fp = pair_dir / rel
      if fp.is_file():
        ev[rel] = sha256_file(fp)
    if "edges_sha256" in rep and "passive/edges.jsonl" in ev:
      rep["edges_sha256"] = ev["passive/edges.jsonl"]
  outs = rep.get("outputs")
  if isinstance(outs, dict):
    for k in list(outs.keys()):
      fp = pair_dir / "passive" / f"{k}.bin"
      if fp.is_file():
        outs[k] = sha256_file(fp)
  _write_json(rep_p, rep)


def _flip_hex_byte(hex_str: str, byte_idx: int) -> str:
  buf = bytearray.fromhex(hex_str)
  if byte_idx >= len(buf):
    raise RuntimeError(f"byte_idx {byte_idx} out of range for {len(buf)}B payload")
  buf[byte_idx] ^= 1
  return buf.hex()


def _run_with_timeout(fn: Callable[[], Any], timeout_sec: float) -> tuple[str, int, bool, str, str, int]:
  """Invoke a production verifier callable with hang/timeout protection and verdict extraction."""
  t0 = time.monotonic()
  use_alarm = timeout_sec > 0 and hasattr(signal, "SIGALRM")
  prev_handler: Any = None
  if use_alarm:

    def _on_alarm(_signum: int, _frame: Any) -> None:
      raise _CaseTimeoutError(f"case execution timed out after {timeout_sec:.1f}s")

    try:
      prev_handler = signal.signal(signal.SIGALRM, _on_alarm)
      signal.setitimer(signal.ITIMER_REAL, timeout_sec)
    except ValueError:
      use_alarm = False
  try:
    res = fn()
    elapsed_ms = int((time.monotonic() - t0) * 1000)
    if isinstance(res, tuple) and len(res) == 2 and isinstance(res[1], list):
      errs = res[1]
      if not errs:
        return "PASS", 0, False, "", "", elapsed_ms
      verds = [str(v) for v, _ in errs]
      if "input_error" in verds:
        v_out = "input_error"
      elif "FAIL" in verds:
        v_out = "FAIL"
      elif "INCOMPLETE" in verds:
        v_out = "INCOMPLETE"
      else:
        v_out = "FAIL"
      detail = "; ".join(f"{v}: {m}" for v, m in errs)
      return v_out, VERDICT_EXIT_MAP[v_out], False, "VerifyErrors", detail, elapsed_ms
    return "PASS", 0, False, "", "", elapsed_ms
  except _CaseTimeoutError as exc:
    return "TIMEOUT", -1, True, type(exc).__name__, str(exc), int((time.monotonic() - t0) * 1000)
  except VerifierError as exc:
    v_str = str(exc.verdict)
    rc = VERDICT_EXIT_MAP.get(v_str, 1)
    return v_str, rc, False, type(exc).__name__, str(exc), int((time.monotonic() - t0) * 1000)
  except CaptureError as exc:
    v_str = str(exc.verdict)
    rc = VERDICT_EXIT_MAP.get(v_str, 1)
    return v_str, rc, False, type(exc).__name__, str(exc), int((time.monotonic() - t0) * 1000)
  except PermissionError:
    raise
  except Exception as exc:
    return (
      "FAIL",
      1,
      False,
      type(exc).__name__,
      f"{type(exc).__name__}: {exc}",
      int((time.monotonic() - t0) * 1000),
    )
  finally:
    if use_alarm:
      signal.setitimer(signal.ITIMER_REAL, 0.0)
      signal.signal(signal.SIGALRM, prev_handler)


def _load_witness_for_negatives(
  witness_path: Path,
  *,
  allow_draft_for_narrow_test: bool,
  allow_historical_r3_for_narrow_test: bool = False,
  tmp_dir: Path,
) -> tuple[dict[str, Any], str]:
  raw_sha = sha256_file(witness_path)
  if raw_sha == HISTORICAL_PUBLISHED_R3_WITNESS_SHA256:
    if not allow_historical_r3_for_narrow_test:
      raise ValueError(
        f"refusing historical published r3 witness {witness_path} in official mode "
        "(strict new batches require an approved strict_v4_25_r07_r08 witness)"
      )
    loaded, _ = load_and_verify_witness(
      witness_path, raw_sha, tmp_dir / "wit_hist_E", allow_historical_regrade=True
    )
    return loaded["architecture_scope"], raw_sha
  doc = yaml.safe_load(witness_path.read_bytes())
  if not isinstance(doc, Mapping):
    raise ValueError(f"invalid V4-25 witness YAML: {witness_path}")
  if doc.get("registration_status") != "APPROVED":
    if not allow_draft_for_narrow_test:
      raise ValueError(
        f"refusing unapproved witness {witness_path} in official mode "
        f"(registration_status={doc.get('registration_status')!r})"
      )
    doc = copy.deepcopy(dict(doc))
    doc["registration_status"] = "APPROVED"
    doc["approved_by"] = "narrow-test-in-memory-non-official"
  validate_witness_approval_and_contracts(doc, witness_sha256=raw_sha, allow_historical_regrade=False)
  return dict(doc["architecture_scope"]), raw_sha


_NARROW_PERSISTED_INPUT_SPECS: tuple[tuple[str, str, str, str, Callable[[], dict[str, bytes]]], ...] = (
  (
    "triple_lmd_n1",
    "v4_n1",
    "architecture/triple_lmd_n1",
    "full_pool_inputs",
    lambda: build_triple_lmd_flat_inputs("triple_lmd_n1"),
  ),
  (
    "triple_lmd_n4_2plus2",
    "v4_n4",
    "architecture/triple_lmd_n4_2plus2",
    "full_pool_inputs",
    lambda: build_triple_lmd_flat_inputs("triple_lmd_n4_2plus2"),
  ),
  ("four_mac_n4_2plus2", "v4_n4", "architecture/four_mac_n4_2plus2", "inputs", build_four_mac_flat_inputs),
)


def _prepare_narrow_arch_persisted_inputs(
  v4_25_root: Path, work: Path, *, precapture_dir: Path | None
) -> tuple[dict[str, Path], dict[str, dict[str, str]]]:
  """Narrow-test ONLY: stage temp persisted raw inputs for r3 rows predating BLOCKER-1 persistence.

  NEVER invoked in official mode (`batch_mode == "official"`). Does NOT modify `v4_25_root`.
  Each overlaid raw input is later authenticated against strict witness `input_sha256` pins.
  """
  roots_by_row: dict[str, Path] = {}
  overlaid_shas: dict[str, dict[str, str]] = {}
  for row_id, build_key, row_rel, in_subdir, builder in _NARROW_PERSISTED_INPUT_SPECS:
    if (v4_25_root / row_rel / in_subdir).is_dir():
      continue
    stage_root = work / "narrow_arch_roots" / row_id
    _copy_minimal_v4_25_shell(v4_25_root, stage_root, builds=(build_key,), extra_relpaths=(row_rel,))
    dst_in = stage_root / row_rel / in_subdir
    dst_in.mkdir(parents=True, exist_ok=True)
    src_pre_in = (precapture_dir / row_rel / in_subdir) if precapture_dir is not None else None
    row_shas: dict[str, str] = {}
    if src_pre_in is not None and src_pre_in.is_dir():
      for fp in sorted(src_pre_in.glob("*.bin")):
        if fp.is_symlink() or not fp.is_file():
          raise ValueError(f"narrow precapture input must be regular file: {fp}")
        shutil.copyfile(fp, dst_in / fp.name)
        row_shas[fp.stem] = sha256_file(dst_in / fp.name)
    else:
      for nm, blob in sorted(builder().items()):
        dp = dst_in / f"{nm}.bin"
        dp.write_bytes(blob)
        row_shas[nm] = sha256_file(dp)
    if not row_shas:
      raise RuntimeError(f"narrow persisted inputs overlay produced empty input set for {row_id}")
    roots_by_row[row_id] = stage_root
    overlaid_shas[f"{row_rel}/{in_subdir}"] = row_shas
  return roots_by_row, overlaid_shas


def _compute_verifier_source_digests(source_root: Path) -> dict[str, str]:
  digests: dict[str, str] = {}
  for rel in VERIFIER_SNAPSHOT_FILES:
    fp = source_root / rel
    if not fp.is_file():
      raise FileNotFoundError(f"missing verifier source file for provenance binding: {fp}")
    digests[rel] = sha256_file(fp)
  return digests


def _read_v4_25_materialization(v4_25_root: Path) -> tuple[str, str]:
  mat_p = v4_25_root / "builds_sync/v4_n4/work/materialize_manifest.json"
  if not mat_p.is_file():
    raise FileNotFoundError(f"missing v4_25 builds_sync materialize_manifest: {mat_p}")
  mat_sha = sha256_file(mat_p)
  mat_doc = json.loads(mat_p.read_text(encoding="utf-8"))
  tree_dig = str(mat_doc.get("work_tree_digest", ""))
  if not _is_hex64(tree_dig):
    raise ValueError(f"invalid work_tree_digest in {mat_p}")
  return mat_sha, tree_dig


def _copy_minimal_v4_25_shell(
  v4_25_src: Path, dst: Path, *, builds: Sequence[str] = (), extra_relpaths: Sequence[str] = ()
) -> None:
  _copy_tree_writable(v4_25_src / "configs", dst / "configs")
  for b in builds:
    _copy_tree_writable(v4_25_src / f"builds_sync/{b}", dst / f"builds_sync/{b}")
  for rel in extra_relpaths:
    sp = v4_25_src / rel
    dp = dst / rel
    if sp.is_dir():
      _copy_tree_writable(sp, dp)
    elif sp.is_file():
      _copy_regular_file_writable(sp, dp)


def _stage_formal_v4_24_copy(v4_24_src: Path, repo_root: Path, dst_root: Path) -> None:
  """Stage an isolated minimal root containing formal/v4_24 + its 4 snapshot sources."""
  from hardware.coral_nexus.verification.unit.cu.stage_v4_r27_gates import _stage_v4_24

  _stage_v4_24(dst_root, v4_24_src)
  aud = json.loads((dst_root / "formal/v4_24/audit.json").read_text(encoding="utf-8"))
  l1, l2 = aud["layers"]["layer1"], aud["layers"]["layer2"]
  for rel in (l1["rtl_path"], l1["spec_path"], l1["rewrite_path"], l2["lean_path"]):
    dp = dst_root / "tools/repo_snapshot" / rel
    _copy_regular_file_writable(repo_root / rel, dp)


def _load_example_bundle(v4_25_root: Path, ex_name: str) -> dict[str, Any]:
  spec = EXAMPLE_SPECS[ex_name]
  logical_by_ctx = {
    c: {
      t: (v4_25_root / "inputs" / ex_name / "logical" / f"ctx{c}_{t}.bin").read_bytes()
      for t in spec.input_names
    }
    for c in (0, 1)
  }
  ora = evaluate_example_oracle(ex_name, logical_by_ctx)
  scen_p = v4_25_root / "plans" / ex_name / "dual.yaml"
  scen_doc = yaml.load(scen_p.read_bytes(), Loader=_StrictHwYamlLoader)
  cfg = v4_25_root / "configs/cu_c2_n4.yaml"
  lib = v4_25_root / "build/libcn_cosim.so"
  if not lib.is_file():
    lib = v4_25_root / "builds_sync/v4_n4/libcn_cosim.so"
  launch = _prepare_launch_from_root(scen_doc, scen_p, v4_25_root, cfg, lib)
  exp_macs, exp_seeds, exp_banks = _expected_general_params(ex_name, "dual")
  exp_slots = {(c, 0): _DEFAULT_SLOTS_BY_MODE["dual"][c] for c in (0, 1)}
  return {
    "ora": ora,
    "launch": launch,
    "exp_macs": exp_macs,
    "exp_seeds": exp_seeds,
    "exp_banks": exp_banks,
    "exp_slots": exp_slots,
    "oracle_fn": _const_oracle({c: ora.expected_by_ctx[c] for c in (0, 1)}),
  }


def _run_example_general(
  bundle: Mapping[str, Any], run_dir: Path, *, kloop: bool = False
) -> dict[str, Any]:
  rep = check_v4_general_pair(
    bundle["launch"],
    run_dir,
    oracle=bundle["oracle_fn"],
    expected_chain_macs_by_owner=bundle["exp_macs"],
    expected_slots_by_owner=bundle["exp_slots"],
    expected_seed_count_by_owner=bundle["exp_seeds"],
    expected_reused_banks_by_owner=bundle["exp_banks"],
  )
  if kloop:
    verify_kloop_preload_slices(run_dir, bundle["launch"], rep)
  return rep


def _run_example_regrade(bundle: Mapping[str, Any], run_dir: Path) -> dict[str, Any]:
  return regrade_v4_pair(
    bundle["launch"], run_dir, oracle=bundle["oracle_fn"], expected_slots_by_owner=bundle["exp_slots"]
  )


def run_negative_mutation_gate(
  *,
  v4_25_root: Path,
  v4_25_witness: Path,
  g1_cu_report_path: Path,
  v4_24_dir: Path,
  out_gates_dir: Path,
  repo_root: Path,
  narrow_test_at04_overlay: Path | None = None,
  allow_draft_witness_for_narrow_test: bool = False,
  allow_narrow_test: bool = False,
  narrow_test_precapture_dir: Path | None = None,
  case_timeout_sec: float = 120.0,
) -> dict[str, Any]:
  """Execute all 41 controlled production negative mutations and emit raw per-case receipts + summary."""
  from hardware.coral_nexus.verification.checkers.cu_v4_r27_gate_check import verify_v4_24_formal

  is_narrow = (
    allow_narrow_test
    or (narrow_test_at04_overlay is not None)
    or allow_draft_witness_for_narrow_test
    or (narrow_test_precapture_dir is not None)
  )
  batch_mode = BATCH_MODE_NARROW_TEST if is_narrow else BATCH_MODE_OFFICIAL

  rec_p = v4_25_root / "receipt.json"
  if not rec_p.is_file():
    raise FileNotFoundError(f"missing V4-25 receipt.json: {rec_p}")
  mat_sha, tree_dig = _read_v4_25_materialization(v4_25_root)
  v4_24_aud_p = (
    v4_24_dir / "formal/audit.json"
    if (v4_24_dir / "formal/audit.json").is_file()
    else (v4_24_dir / "audit.json")
  )
  if not v4_24_aud_p.is_file():
    raise FileNotFoundError(f"missing V4-24 audit.json under {v4_24_dir}")
  if not g1_cu_report_path.is_file():
    raise FileNotFoundError(f"missing gate_g1_cu/g1_gate_report.json: {g1_cu_report_path}")

  at04_root = narrow_test_at04_overlay if narrow_test_at04_overlay is not None else v4_25_root
  at04_origin = "narrow_test_overlay" if narrow_test_at04_overlay is not None else "v4_25"

  verifier_shas = _compute_verifier_source_digests(repo_root)

  with tempfile.TemporaryDirectory(prefix="r27_neg_gate_") as td:
    work = Path(td)
    arch_spec, witness_sha = _load_witness_for_negatives(
      v4_25_witness,
      allow_draft_for_narrow_test=allow_draft_witness_for_narrow_test,
      allow_historical_r3_for_narrow_test=is_narrow,
      tmp_dir=work,
    )

    narrow_arch_roots: dict[str, Path] = {}
    narrow_persisted_shas: dict[str, dict[str, str]] = {}
    if is_narrow:
      narrow_arch_roots, narrow_persisted_shas = _prepare_narrow_arch_persisted_inputs(
        v4_25_root, work, precapture_dir=narrow_test_precapture_dir
      )

    batch_binding: dict[str, Any] = {
      "batch_mode": batch_mode,
      "official_delivery_eligible": not is_narrow,
      "v4_25_receipt_sha256": sha256_file(rec_p),
      "v4_25_witness_sha256": witness_sha,
      "work_tree_digest": tree_dig,
      "materialize_manifest_sha256": mat_sha,
      "g1_cu_report_sha256": sha256_file(g1_cu_report_path),
      "v4_24_audit_sha256": sha256_file(v4_24_aud_p),
      "verifier_source_sha256": verifier_shas,
    }
    if is_narrow:
      overlays: dict[str, Any] = {}
      if narrow_test_at04_overlay is not None:
        idx_p = (
          narrow_test_at04_overlay / "architecture/at04_v4_entry_and_move_ownership/refusals_index.json"
        )
        overlays["at04_refusals_index_sha256"] = sha256_file(idx_p) if idx_p.is_file() else None
      if allow_draft_witness_for_narrow_test:
        overlays["witness_draft_sha256"] = witness_sha
      if narrow_persisted_shas:
        overlays["arch_persisted_inputs_sha256"] = narrow_persisted_shas
      batch_binding["narrow_test_overlays"] = overlays

    # Pre-load reusable example bundles (Ex1, Ex2, Ex3, Ex5)
    ex_bundles = {
      ex: _load_example_bundle(v4_25_root, ex)
      for ex in ("cu_n4_pow", "cu_n4_matmul", "cu_n4_matmul_kloop", "cu_n4_matmul_add_matmul")
    }
    ex5_clean_rep: dict[str, Any] | None = None

    # Clean baseline controls cache (run ONCE per unique clean group -> proves unmutated target PASSES!)
    clean_cache: dict[str, dict[str, Any]] = {}

    def _ensure_clean(group_key: str, fn: Callable[[], Any]) -> dict[str, Any]:
      if group_key in clean_cache:
        return clean_cache[group_key]
      v, rc, to, et, det, ems = _run_with_timeout(fn, case_timeout_sec)
      if v != "PASS" or rc != 0 or to:
        raise RuntimeError(
          f"clean baseline control {group_key!r} failed before mutation: verdict={v} rc={rc} "
          f"timed_out={to} err={et}: {det}"
        )
      rec = {"verdict": "PASS", "exit_code": 0, "elapsed_ms": ems, "shared_group": group_key}
      clean_cache[group_key] = rec
      return rec

    # Run Ex5 clean regrade once so Ex5 specialized checks can reuse clean report deterministically
    def _clean_ex5() -> Any:
      nonlocal ex5_clean_rep
      ex5_dir = v4_25_root / "runs/cu_n4_matmul_add_matmul/dual"
      ex5_clean_rep = _run_example_regrade(ex_bundles["cu_n4_matmul_add_matmul"], ex5_dir)
      return verify_ex5_matmul_add_matmul(
        ex5_dir,
        ex_bundles["cu_n4_matmul_add_matmul"]["launch"],
        ex5_clean_rep,
        expected_intermediates_by_ctx=ex_bundles["cu_n4_matmul_add_matmul"]["ora"].intermediates_by_ctx,
        stage2_preload=False,
      )

    # Row specs matching cu_v4_examples_verifier.py
    rs_cancel_n1 = {
      "id": "cancel_reset_reuse_n1",
      "raw_relpath": "architecture/cancel_reset_reuse_n1",
      "cancel_points": ["mid_dma_load", "active_mac"],
    }
    rs_cancel_n4 = {
      "id": "cancel_reset_reuse_n4_bilateral",
      "raw_relpath": "architecture/cancel_reset_reuse_n4_bilateral",
      "cancel_points": [
        "ctx0_first_cancel",
        "ctx1_first_cancel",
        "bilateral_simultaneous_cancel_and_poison",
      ],
    }
    rs_triple_n1 = {
      "id": "triple_lmd_n1",
      "raw_relpath": "architecture/triple_lmd_n1",
      "required_instances": [0],
    }
    rs_triple_n4 = {
      "id": "triple_lmd_n4_2plus2",
      "raw_relpath": "architecture/triple_lmd_n4_2plus2",
      "required_instances": [0, 1, 2, 3],
    }
    rs_four_mac = {"id": "four_mac_n4_2plus2", "raw_relpath": "architecture/four_mac_n4_2plus2"}
    rs_p1_01 = {
      "id": "repair_p1_01_dynamic_order_and_select",
      "raw_relpath": "architecture/repair_p1_01_dynamic_order_and_select",
    }
    rs_at03 = {
      "id": "at03_v4_custom_fusion_and_general_programs",
      "raw_relpath": "architecture/at03_v4_custom_fusion_and_general_programs",
    }
    rs_at04 = {
      "id": "at04_v4_entry_and_move_ownership",
      "raw_relpath": "architecture/at04_v4_entry_and_move_ownership",
    }
    rs_six_cell = {
      "id": "gen_matmul_rvv_left_and_right_vrf_preload",
      "raw_relpath": "architecture/gen_matmul_rvv_left_and_right_vrf_preload",
    }
    rs_tail = {
      "id": "gen_non_square_two_axis_and_tail_12x11x5",
      "raw_relpath": "architecture/gen_non_square_two_axis_and_tail_12x11x5",
    }
    rs_w4_triad = {
      "id": "repair_w4_cross_path_ordering",
      "raw_relpath": "architecture/repair_w4_cross_path_ordering",
    }
    rs_ex5_s2_pre = {
      "id": "gen_ex5_stage2_local_preload_control",
      "raw_relpath": "architecture/gen_ex5_stage2_local_preload_control",
    }
    rs_leg_mm = {"id": "legacy_reg_cs1_c2_matmul", "raw_relpath": "architecture/legacy/cs1_c2_matmul_dual"}
    rs_leg_rvv = {
      "id": "legacy_reg_cs1_c2_rvv_smoke",
      "raw_relpath": "architecture/legacy/cs1_c2_rvv_smoke",
    }

    # Isolated clean formal v4_24 root
    clean_v24_root = work / "clean_v24"
    _stage_formal_v4_24_copy(v4_24_dir, repo_root, clean_v24_root)

    def _exec_one(spec: NegativeCaseSpec) -> dict[str, Any]:
      cid = spec.case_id
      cwork = work / f"case_{cid}"
      cwork.mkdir(parents=True, exist_ok=True)
      src_files: list[dict[str, Any]] = []
      changed_files: list[dict[str, Any]] = []
      diff_summary = ""
      clean_rec: dict[str, Any]
      run_fn: Callable[[], Any]

      # --- R01 cases ---
      if cid == "R01_cancel_y_1bit_flip_resigned":
        clean_rec = _ensure_clean(
          "cancel_n1", lambda: _check_cancel_reset_raw(v4_25_root, rs_cancel_n1, arch_spec, {}, {}, set())
        )
        _copy_minimal_v4_25_shell(
          v4_25_root,
          cwork,
          builds=("v4_n1",),
          extra_relpaths=("architecture/_cancel_pkgs", "architecture/cancel_reset_reuse_n1"),
        )
        cp = cwork / "architecture/cancel_reset_reuse_n1/mid_dma_load"
        for side in ("normal", "passive"):
          yp = cp / side / "ctx0_Y.bin"
          rel = f"v4_25/architecture/cancel_reset_reuse_n1/mid_dma_load/{side}/ctx0_Y.bin"
          src_files.append(_file_rec(v4_25_root / rel[6:], rel, "v4_25"))
          b0 = sha256_file(yp)
          buf = bytearray(yp.read_bytes())
          buf[0] ^= 1
          yp.write_bytes(bytes(buf))
          a0 = sha256_file(yp)
          changed_files.append(
            {"relpath": rel, "action": "modified", "before_sha256": b0, "after_sha256": a0}
          )
          svc_p = cp / side / "services.json"
          svc = json.loads(svc_p.read_text(encoding="utf-8"))
          svc["gen2_result"]["output_sha256"]["ctx0_Y"] = a0
          _write_json(svc_p, svc)
          win_p = cp / side / "window.json"
          win = json.loads(win_p.read_text(encoding="utf-8"))
          win["outputs"]["ctx0_Y"] = a0
          _write_json(win_p, win)
        rep_p = cp / "report.json"
        if rep_p.is_file():
          rep = json.loads(rep_p.read_text(encoding="utf-8"))
          g2r = rep.get("gen2_result")
          if (
            isinstance(g2r, dict)
            and isinstance(g2r.get("output_sha256"), dict)
            and "ctx0_Y" in g2r["output_sha256"]
          ):
            g2r["output_sha256"]["ctx0_Y"] = changed_files[0]["after_sha256"]
            _write_json(rep_p, rep)
        diff_summary = (
          "Flipped byte 0 of ctx0_Y.bin on both normal & passive and re-signed services/window/report"
        )
        run_fn = lambda: _check_cancel_reset_raw(cwork, rs_cancel_n1, arch_spec, {}, {}, set())

      elif cid in ("R01_cancel_alias_y_and_corrupt_official_y", "R01_cancel_omit_official_y_keep_alias"):
        clean_rec = _ensure_clean(
          "cancel_n1", lambda: _check_cancel_reset_raw(v4_25_root, rs_cancel_n1, arch_spec, {}, {}, set())
        )
        _copy_minimal_v4_25_shell(
          v4_25_root,
          cwork,
          builds=("v4_n1",),
          extra_relpaths=("architecture/_cancel_pkgs", "architecture/cancel_reset_reuse_n1"),
        )
        am = cwork / "architecture/cancel_reset_reuse_n1/active_mac"
        for side in ("normal", "passive"):
          orig_y = am / side / "ctx0_Y.bin"
          alias_y = am / side / "Y.bin"
          rel_y = f"v4_25/architecture/cancel_reset_reuse_n1/active_mac/{side}/ctx0_Y.bin"
          rel_a = f"v4_25/architecture/cancel_reset_reuse_n1/active_mac/{side}/Y.bin"
          src_files.append(_file_rec(v4_25_root / rel_y[6:], rel_y, "v4_25"))
          shutil.copyfile(orig_y, alias_y)
          changed_files.append(
            {
              "relpath": rel_a,
              "action": "added",
              "before_sha256": None,
              "after_sha256": sha256_file(alias_y),
            }
          )
          svc_p = am / side / "services.json"
          svc = json.loads(svc_p.read_text(encoding="utf-8"))
          svc["gen2_result"]["output_sha256"] = {"Y": svc["gen2_result"]["output_sha256"]["ctx0_Y"]}
          _write_json(svc_p, svc)
          win_p = am / side / "window.json"
          win = json.loads(win_p.read_text(encoding="utf-8"))
          win["outputs"] = {"Y": win["outputs"]["ctx0_Y"]}
          _write_json(win_p, win)
        if cid == "R01_cancel_alias_y_and_corrupt_official_y":
          py = am / "passive/ctx0_Y.bin"
          b0 = sha256_file(py)
          buf = bytearray(py.read_bytes())
          buf[0] ^= 1
          py.write_bytes(bytes(buf))
          changed_files.append(
            {
              "relpath": "v4_25/architecture/cancel_reset_reuse_n1/active_mac/passive/ctx0_Y.bin",
              "action": "modified",
              "before_sha256": b0,
              "after_sha256": sha256_file(py),
            }
          )
          diff_summary = (
            "Added alias Y.bin, renamed services/window keys ctx0_Y->Y, corrupted passive ctx0_Y.bin byte 0"
          )
        else:
          for side in ("normal", "passive"):
            oy = am / side / "ctx0_Y.bin"
            b0 = sha256_file(oy)
            oy.unlink()
            changed_files.append(
              {
                "relpath": f"v4_25/architecture/cancel_reset_reuse_n1/active_mac/{side}/ctx0_Y.bin",
                "action": "deleted",
                "before_sha256": b0,
                "after_sha256": None,
              }
            )
          diff_summary = (
            "Deleted official ctx0_Y.bin on both sides while keeping valid alias Y.bin & renamed keys"
          )
        run_fn = lambda: _check_cancel_reset_raw(cwork, rs_cancel_n1, arch_spec, {}, {}, set())

      elif cid == "R01_cancel_missing_gen2_inputs":
        clean_rec = _ensure_clean(
          "cancel_n1", lambda: _check_cancel_reset_raw(v4_25_root, rs_cancel_n1, arch_spec, {}, {}, set())
        )
        _copy_minimal_v4_25_shell(
          v4_25_root,
          cwork,
          builds=("v4_n1",),
          extra_relpaths=("architecture/_cancel_pkgs", "architecture/cancel_reset_reuse_n1"),
        )
        g2_dir = cwork / "architecture/cancel_reset_reuse_n1/active_mac/gen2_inputs"
        for fp in sorted(g2_dir.glob("*")):
          if fp.is_file():
            rel = f"v4_25/architecture/cancel_reset_reuse_n1/active_mac/gen2_inputs/{fp.name}"
            src_files.append(_file_rec(v4_25_root / rel[6:], rel, "v4_25"))
            changed_files.append(
              {"relpath": rel, "action": "deleted", "before_sha256": sha256_file(fp), "after_sha256": None}
            )
        shutil.rmtree(g2_dir)
        diff_summary = "Removed gen2_inputs/ directory from active_mac"
        run_fn = lambda: _check_cancel_reset_raw(cwork, rs_cancel_n1, arch_spec, {}, {}, set())

      # --- R02 cases ---
      elif cid == "R02_cancel_w6_incarnation_tamper":
        clean_rec = _ensure_clean(
          "cancel_n4", lambda: _check_cancel_reset_raw(v4_25_root, rs_cancel_n4, arch_spec, {}, {}, set())
        )
        _copy_minimal_v4_25_shell(
          v4_25_root,
          cwork,
          builds=("v4_n4",),
          extra_relpaths=("architecture/_cancel_pkgs", "architecture/cancel_reset_reuse_n4_bilateral"),
        )
        rel = (
          "v4_25/architecture/cancel_reset_reuse_n4_bilateral/ctx0_first_cancel/passive/probe/mfe_w6.jsonl"
        )
        src_files.append(_file_rec(v4_25_root / rel[6:], rel, "v4_25"))

        def _mut_w6_inc(rows: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], str]:
          for r in rows:
            if r.get("event_kind") == "terminal_store" and r.get("terminal_id") is not None:
              tid = int(str(r["terminal_id"]), 0)
              r["terminal_id"] = hex(tid ^ 0x100)
              return (
                rows,
                f"XORed terminal_id incarnation bits on first terminal_store at edge {r.get('edge')}",
              )
          raise RuntimeError("no terminal_store row found in mfe_w6.jsonl")

        b0, a0, diff_summary = _rewrite_jsonl(cwork / rel[6:], _mut_w6_inc)
        changed_files.append(
          {"relpath": rel, "action": "modified", "before_sha256": b0, "after_sha256": a0}
        )
        run_fn = lambda: _check_cancel_reset_raw(cwork, rs_cancel_n4, arch_spec, {}, {}, set())

      elif cid == "R02_cancel_chain_open_after_freeze":
        clean_rec = _ensure_clean(
          "cancel_n1", lambda: _check_cancel_reset_raw(v4_25_root, rs_cancel_n1, arch_spec, {}, {}, set())
        )
        _copy_minimal_v4_25_shell(
          v4_25_root,
          cwork,
          builds=("v4_n1",),
          extra_relpaths=("architecture/_cancel_pkgs", "architecture/cancel_reset_reuse_n1"),
        )
        bnd_rel = "v4_25/architecture/cancel_reset_reuse_n1/active_mac/passive/boundary.json"
        edg_rel = "v4_25/architecture/cancel_reset_reuse_n1/active_mac/passive/edges.jsonl"
        src_files.append(_file_rec(v4_25_root / bnd_rel[6:], bnd_rel, "v4_25"))
        src_files.append(_file_rec(v4_25_root / edg_rel[6:], edg_rel, "v4_25"))
        bnd = json.loads((cwork / bnd_rel[6:]).read_text(encoding="utf-8"))
        cancel_msgs = [m for m in bnd.get("messages", []) if m.get("type") == "CANCEL_TASK"]
        if not cancel_msgs:
          raise RuntimeError("no CANCEL_TASK message in active_mac boundary.json")
        cancel_edge = int(cancel_msgs[0]["edge"])

        def _mut_chain_open(rows: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], str]:
          moved: dict[str, Any] | None = None
          src_e = -1
          for r in rows:
            if int(r.get("edge", -1)) < cancel_edge and r.get("transport"):
              for idx, tr in enumerate(r["transport"]):
                if tr.get("stage") == "chain_open":
                  moved = r["transport"].pop(idx)
                  src_e = int(r["edge"])
                  break
            if moved is not None:
              break
          if moved is None:
            raise RuntimeError("no pre-cancel chain_open found in edges.jsonl")
          target_e = cancel_edge + 3
          placed = False
          for r in rows:
            if int(r.get("edge", -1)) >= target_e:
              r.setdefault("transport", []).append(moved)
              target_e = int(r["edge"])
              placed = True
              break
          if not placed:
            raise RuntimeError("no post-cancel edge row found in edges.jsonl")
          return (
            rows,
            f"Relocated Gen-1 chain_open from edge {src_e} to post-cancel edge {target_e} "
            f"(cancel={cancel_edge})",
          )

        b0, a0, diff_summary = _rewrite_jsonl(cwork / edg_rel[6:], _mut_chain_open)
        changed_files.append(
          {"relpath": edg_rel, "action": "modified", "before_sha256": b0, "after_sha256": a0}
        )
        run_fn = lambda: _check_cancel_reset_raw(cwork, rs_cancel_n1, arch_spec, {}, {}, set())

      elif cid == "R02_cancel_error_to_done_tamper":
        clean_rec = _ensure_clean(
          "cancel_n1", lambda: _check_cancel_reset_raw(v4_25_root, rs_cancel_n1, arch_spec, {}, {}, set())
        )
        _copy_minimal_v4_25_shell(
          v4_25_root,
          cwork,
          builds=("v4_n1",),
          extra_relpaths=("architecture/_cancel_pkgs", "architecture/cancel_reset_reuse_n1"),
        )
        bnd_rel = "v4_25/architecture/cancel_reset_reuse_n1/active_mac/passive/boundary.json"
        w6_rel = "v4_25/architecture/cancel_reset_reuse_n1/active_mac/passive/probe/mfe_w6.jsonl"
        edg_rel = "v4_25/architecture/cancel_reset_reuse_n1/active_mac/passive/edges.jsonl"
        src_files.append(_file_rec(v4_25_root / bnd_rel[6:], bnd_rel, "v4_25"))
        src_files.append(_file_rec(v4_25_root / w6_rel[6:], w6_rel, "v4_25"))
        src_files.append(_file_rec(v4_25_root / edg_rel[6:], edg_rel, "v4_25"))
        bnd = json.loads((cwork / bnd_rel[6:]).read_text(encoding="utf-8"))
        cancel_edge = int(
          next(m for m in bnd.get("messages", []) if m.get("type") == "CANCEL_TASK")["edge"]
        )
        target_err_edge = -1

        def _mut_w6_err(rows: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], str]:
          nonlocal target_err_edge
          for r in rows:
            if (
              r.get("event_kind") == "terminal_store"
              and int(r.get("w6_state", -1)) == 2
              and int(r.get("edge", -1)) > cancel_edge
            ):
              r["w6_state"] = 1
              target_err_edge = int(r["edge"])
              return (
                rows,
                f"Changed post-cancel terminal_store w6_state 2(error)->1(done) at edge {target_err_edge}",
              )
          raise RuntimeError("no post-cancel w6_state=2 terminal_store found in mfe_w6.jsonl")

        b0, a0, diff_summary = _rewrite_jsonl(cwork / w6_rel[6:], _mut_w6_err)
        changed_files.append(
          {"relpath": w6_rel, "action": "modified", "before_sha256": b0, "after_sha256": a0}
        )

        def _mut_edg_err(rows: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], str]:
          hits = 0
          for r in rows:
            if int(r.get("edge", -1)) == target_err_edge:
              for tr in r.get("transport") or ():
                if tr.get("token_kind") == "w6_store" and tr.get("terminal_state") == "error":
                  tr["terminal_state"] = "done"
                  hits += 1
          return rows, f"Synced {hits} w6_store edge row(s) error->done at edge {target_err_edge}"

        if target_err_edge > 0:
          try:
            eb0, ea0, _ = _rewrite_jsonl(cwork / edg_rel[6:], _mut_edg_err)
            changed_files.append(
              {"relpath": edg_rel, "action": "modified", "before_sha256": eb0, "after_sha256": ea0}
            )
          except RuntimeError:
            pass
        run_fn = lambda: _check_cancel_reset_raw(cwork, rs_cancel_n1, arch_spec, {}, {}, set())

      # --- R03 Triple-LMD cases ---
      elif cid in (
        "R03_triple_lmd_edges_compute_clear",
        "R03_triple_lmd_stall_and_am_operand_group_tamper",
        "R03_triple_lmd_stall_and_am_bank_tamper",
        "R03_triple_lmd_parent_tag_tamper",
      ):
        tn1_src = narrow_arch_roots.get("triple_lmd_n1", v4_25_root)
        clean_rec = _ensure_clean(
          "triple_n1", lambda: _check_triple_lmd_raw(tn1_src, rs_triple_n1, arch_spec, {}, {}, set())
        )
        _copy_minimal_v4_25_shell(
          tn1_src, cwork, builds=("v4_n1",), extra_relpaths=("architecture/triple_lmd_n1",)
        )
        st_rel = "v4_25/architecture/triple_lmd_n1/full_pool/passive/probe/stall_and_am.jsonl"
        ed_rel = "v4_25/architecture/triple_lmd_n1/full_pool/passive/edges.jsonl"
        if cid == "R03_triple_lmd_edges_compute_clear":
          src_files.append(_file_rec(v4_25_root / st_rel[6:], st_rel, "v4_25"))
          src_files.append(_file_rec(v4_25_root / ed_rel[6:], ed_rel, "v4_25"))
          st_rows = [
            json.loads(ln) for ln in (cwork / st_rel[6:]).read_text(encoding="utf-8").splitlines()[1:-1]
          ]
          pm_edge = next(int(r["edge"]) for r in st_rows if r.get("source_delivery_kind") == "preload_mac")

          def _mut_clear_comp(rows: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], str]:
            for r in rows:
              if int(r.get("edge", -1)) == pm_edge and r.get("compute"):
                r["compute"] = []
                return rows, f"Cleared edges.jsonl compute[] on first preload_mac edge {pm_edge}"
            raise RuntimeError(f"no compute row at edge {pm_edge}")

          b0, a0, diff_summary = _rewrite_jsonl(cwork / ed_rel[6:], _mut_clear_comp)
          changed_files.append(
            {"relpath": ed_rel, "action": "modified", "before_sha256": b0, "after_sha256": a0}
          )
        else:
          src_files.append(_file_rec(v4_25_root / st_rel[6:], st_rel, "v4_25"))

          def _mut_st_n1(rows: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], str]:
            for r in rows:
              if r.get("source_delivery_kind") == "preload_mac":
                if cid == "R03_triple_lmd_stall_and_am_operand_group_tamper":
                  old = int(r["operand_group"])
                  r["operand_group"] = old ^ 1
                  return (
                    rows,
                    f"Flipped operand_group {old}->{old ^ 1} on first preload_mac edge {r['edge']}",
                  )
                if cid == "R03_triple_lmd_stall_and_am_bank_tamper":
                  old = int(r["bank"])
                  r["bank"] = old ^ 1
                  return rows, f"Flipped bank {old}->{old ^ 1} on first preload_mac edge {r['edge']}"
                if cid == "R03_triple_lmd_parent_tag_tamper":
                  old_tag = str(r.get("parent_tag"))
                  r["parent_tag"] = "0xdeadbeef"
                  return (
                    rows,
                    f"Tampered parent_tag {old_tag}->0xdeadbeef on first preload_mac edge {r['edge']}",
                  )
            raise RuntimeError("no preload_mac row in triple_lmd_n1 stall_and_am.jsonl")

          b0, a0, diff_summary = _rewrite_jsonl(cwork / st_rel[6:], _mut_st_n1)
          changed_files.append(
            {"relpath": st_rel, "action": "modified", "before_sha256": b0, "after_sha256": a0}
          )
        _refresh_pair_report_digests(cwork / "architecture/triple_lmd_n1/full_pool")
        run_fn = lambda: _check_triple_lmd_raw(cwork, rs_triple_n1, arch_spec, {}, {}, set())

      elif cid == "R03_triple_lmd_mac_gen_tamper":
        tn4_src = narrow_arch_roots.get("triple_lmd_n4_2plus2", v4_25_root)
        clean_rec = _ensure_clean(
          "triple_n4", lambda: _check_triple_lmd_raw(tn4_src, rs_triple_n4, arch_spec, {}, {}, set())
        )
        _copy_minimal_v4_25_shell(
          tn4_src, cwork, builds=("v4_n4",), extra_relpaths=("architecture/triple_lmd_n4_2plus2",)
        )
        st_rel = "v4_25/architecture/triple_lmd_n4_2plus2/full_pool/passive/probe/stall_and_am.jsonl"
        src_files.append(_file_rec(v4_25_root / st_rel[6:], st_rel, "v4_25"))

        def _mut_mac_gen(rows: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], str]:
          for r in rows:
            if r.get("source_delivery_kind") == "preload_mac" and r.get("group_generation") is not None:
              old_g = str(r["group_generation"])
              r["group_generation"] = "0x2a"
              return rows, f"Tampered preload_mac group_generation {old_g}->0x2a at edge {r['edge']}"
          raise RuntimeError("no preload_mac group_generation row found in triple_lmd_n4")

        b0, a0, diff_summary = _rewrite_jsonl(cwork / st_rel[6:], _mut_mac_gen)
        _refresh_pair_report_digests(cwork / "architecture/triple_lmd_n4_2plus2/full_pool")
        changed_files.append(
          {"relpath": st_rel, "action": "modified", "before_sha256": b0, "after_sha256": a0}
        )
        run_fn = lambda: _check_triple_lmd_raw(cwork, rs_triple_n4, arch_spec, {}, {}, set())

      elif cid == "R03_four_mac_y_1bit_flip_resigned":
        fm_src = narrow_arch_roots.get("four_mac_n4_2plus2", v4_25_root)
        clean_rec = _ensure_clean(
          "four_mac", lambda: _check_four_mac_raw(fm_src, rs_four_mac, arch_spec, {}, {}, set())
        )
        _copy_minimal_v4_25_shell(
          fm_src, cwork, builds=("v4_n4",), extra_relpaths=("architecture/four_mac_n4_2plus2",)
        )
        d2 = cwork / "architecture/four_mac_n4_2plus2/default_2plus2"
        for side in ("normal", "passive"):
          rel = f"v4_25/architecture/four_mac_n4_2plus2/default_2plus2/{side}/ctx0_Y.bin"
          src_files.append(_file_rec(v4_25_root / rel[6:], rel, "v4_25"))
          yp = d2 / side / "ctx0_Y.bin"
          b0 = sha256_file(yp)
          buf = bytearray(yp.read_bytes())
          buf[0] ^= 1
          yp.write_bytes(bytes(buf))
          a0 = sha256_file(yp)
          changed_files.append(
            {"relpath": rel, "action": "modified", "before_sha256": b0, "after_sha256": a0}
          )
          wp = d2 / side / "window.json"
          w = json.loads(wp.read_text(encoding="utf-8"))
          if isinstance(w.get("outputs"), dict) and "ctx0_Y" in w["outputs"]:
            w["outputs"]["ctx0_Y"] = a0
            _write_json(wp, w)
        _refresh_pair_report_digests(d2)
        diff_summary = (
          "Flipped byte 0 of default_2plus2 ctx0_Y.bin on both sides and re-signed window/report"
        )
        run_fn = lambda: _check_four_mac_raw(cwork, rs_four_mac, arch_spec, {}, {}, set())

      # --- Ex3 (R03 / R04) ---
      elif cid in ("R03_ex3_edges_operand_group_tamper", "R04_ex3_missing_producer_kind"):
        clean_rec = _ensure_clean(
          "ex3_dual",
          lambda: _run_example_general(
            ex_bundles["cu_n4_matmul_kloop"], v4_25_root / "runs/cu_n4_matmul_kloop/dual", kloop=True
          ),
        )
        run_copy = cwork / "ex3_dual"
        _copy_tree_writable(v4_25_root / "runs/cu_n4_matmul_kloop/dual", run_copy)
        if cid == "R03_ex3_edges_operand_group_tamper":
          rel = "v4_25/runs/cu_n4_matmul_kloop/dual/passive/edges.jsonl"
          src_files.append(_file_rec(v4_25_root / rel[6:], rel, "v4_25"))

          def _mut_ex3_og(rows: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], str]:
            for r in rows:
              for op in r.get("operand") or ():
                if op.get("stage") == "consume" and "operand_group" in op:
                  old = int(op["operand_group"])
                  op["operand_group"] = old ^ 1
                  return rows, f"Flipped operand.consume operand_group {old}->{old ^ 1} at edge {r['edge']}"
            raise RuntimeError("no operand.consume row found in ex3 edges.jsonl")

          b0, a0, diff_summary = _rewrite_jsonl(run_copy / "passive/edges.jsonl", _mut_ex3_og)
          changed_files.append(
            {"relpath": rel, "action": "modified", "before_sha256": b0, "after_sha256": a0}
          )
        else:
          rel = "v4_25/runs/cu_n4_matmul_kloop/dual/passive/probe/stall_and_am.jsonl"
          src_files.append(_file_rec(v4_25_root / rel[6:], rel, "v4_25"))

          def _mut_ex3_pk(rows: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], str]:
            for r in rows:
              if "producer_kind" in r:
                del r["producer_kind"]
                return rows, f"Removed producer_kind from first preload_fill row at edge {r['edge']}"
            raise RuntimeError("no producer_kind row found in ex3 stall_and_am.jsonl")

          b0, a0, diff_summary = _rewrite_jsonl(run_copy / "passive/probe/stall_and_am.jsonl", _mut_ex3_pk)
          changed_files.append(
            {"relpath": rel, "action": "modified", "before_sha256": b0, "after_sha256": a0}
          )
        run_fn = lambda: _run_example_general(ex_bundles["cu_n4_matmul_kloop"], run_copy, kloop=True)

      # --- Ex5 (R04: 5 cases) ---
      elif cid == "R04_ex5_edges_compute_a_flip":
        clean_rec = _ensure_clean(
          "ex5_s2_preload",
          lambda: _check_general_v4_raw(v4_25_root, rs_ex5_s2_pre, arch_spec, {}, {}, set()),
        )
        _copy_minimal_v4_25_shell(
          v4_25_root,
          cwork,
          builds=("v4_n4",),
          extra_relpaths=("architecture/gen_ex5_stage2_local_preload_control",),
        )
        rel = "v4_25/architecture/gen_ex5_stage2_local_preload_control/dual/passive/edges.jsonl"
        src_files.append(_file_rec(v4_25_root / rel[6:], rel, "v4_25"))

        def _mut_ex5_ca(rows: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], str]:
          for r in rows:
            for cm in r.get("compute") or ():
              a_val = cm.get("a")
              if isinstance(a_val, list) and a_val:
                cm["a"][0] = int(a_val[0]) ^ 1
                return rows, f"Flipped bit 0 of edges.compute.a[0] at edge {r['edge']}"
          raise RuntimeError("no edges.compute.a found in gen_ex5_stage2_local_preload_control edges.jsonl")

        b0, a0, diff_summary = _rewrite_jsonl(cwork / rel[6:], _mut_ex5_ca)
        _refresh_pair_report_digests(cwork / "architecture/gen_ex5_stage2_local_preload_control/dual")
        changed_files.append(
          {"relpath": rel, "action": "modified", "before_sha256": b0, "after_sha256": a0}
        )
        run_fn = lambda: _check_general_v4_raw(cwork, rs_ex5_s2_pre, arch_spec, {}, {}, set())

      elif cid in (
        "R04_ex5_stall_and_am_pe_b_flip",
        "R04_ex5_stall_and_am_pe_a_flip",
        "R04_ex5_w4_bank_write_byte_flip",
        "R04_ex5_w4_bank_read_deliver_byte_flip",
      ):
        clean_rec = _ensure_clean("ex5_dual", _clean_ex5)
        assert ex5_clean_rep is not None
        run_copy = cwork / "ex5_dual"
        _copy_tree_writable(v4_25_root / "runs/cu_n4_matmul_add_matmul/dual", run_copy)
        if cid in ("R04_ex5_stall_and_am_pe_b_flip", "R04_ex5_stall_and_am_pe_a_flip"):
          rel = "v4_25/runs/cu_n4_matmul_add_matmul/dual/passive/probe/stall_and_am.jsonl"
          src_files.append(_file_rec(v4_25_root / rel[6:], rel, "v4_25"))
          fld = "pe_b" if cid.endswith("pe_b_flip") else "pe_a"

          def _mut_ex5_pe(rows: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], str]:
            for r in rows:
              arr = r.get(fld)
              if (
                r.get("source_delivery_kind") in ("vrf_mac", "preload_mac")
                and r.get("chain") in (2, 3)
                and isinstance(arr, list)
                and arr
              ):
                arr[0] = int(arr[0]) ^ 1
                return rows, f"Flipped bit 0 of Stage-2 stall_and_am.{fld}[0] at edge {r['edge']}"
            raise RuntimeError(f"no Stage-2 MAC row with {fld} found in ex5 stall_and_am.jsonl")

          b0, a0, diff_summary = _rewrite_jsonl(run_copy / "passive/probe/stall_and_am.jsonl", _mut_ex5_pe)
          changed_files.append(
            {"relpath": rel, "action": "modified", "before_sha256": b0, "after_sha256": a0}
          )
        else:
          rel = "v4_25/runs/cu_n4_matmul_add_matmul/dual/passive/probe/w4_payload.jsonl"
          src_files.append(_file_rec(v4_25_root / rel[6:], rel, "v4_25"))
          want_pk = "bank_write" if cid == "R04_ex5_w4_bank_write_byte_flip" else "bank_read_deliver"
          byte_pos = 0 if want_pk == "bank_write" else 6

          def _mut_ex5_w4(rows: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], str]:
            for r in rows:
              phex = r.get("payload_hex", "")
              if (
                r.get("path_kind") == want_pk and isinstance(phex, str) and len(phex) >= (byte_pos + 1) * 2
              ):
                r["payload_hex"] = _flip_hex_byte(phex, byte_pos)
                return rows, f"Flipped byte {byte_pos} of first {want_pk} payload at edge {r['edge']}"
            raise RuntimeError(f"no {want_pk} payload row found in ex5 w4_payload.jsonl")

          b0, a0, diff_summary = _rewrite_jsonl(run_copy / "passive/probe/w4_payload.jsonl", _mut_ex5_w4)
          changed_files.append(
            {"relpath": rel, "action": "modified", "before_sha256": b0, "after_sha256": a0}
          )
        run_fn = lambda: verify_ex5_matmul_add_matmul(
          run_copy,
          ex_bundles["cu_n4_matmul_add_matmul"]["launch"],
          ex5_clean_rep,
          expected_intermediates_by_ctx=ex_bundles["cu_n4_matmul_add_matmul"]["ora"].intermediates_by_ctx,
          stage2_preload=False,
        )

      # --- Ex1 (R05: 3 cases) ---
      elif cid in (
        "R05_ex1_op_seq_tamper",
        "R05_ex1_task_id_tamper",
        "R05_ex1_scalar_return_source_tamper",
      ):
        clean_rec = _ensure_clean(
          "ex1_dual",
          lambda: _run_example_regrade(ex_bundles["cu_n4_pow"], v4_25_root / "runs/cu_n4_pow/dual"),
        )
        run_copy = cwork / "ex1_dual"
        _copy_tree_writable(v4_25_root / "runs/cu_n4_pow/dual", run_copy)
        if cid == "R05_ex1_op_seq_tamper":
          rel = "v4_25/runs/cu_n4_pow/dual/passive/probe/uce_issue.jsonl"
          src_files.append(_file_rec(v4_25_root / rel[6:], rel, "v4_25"))

          def _mut_op_seq(rows: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], str]:
            for r in rows:
              if r.get("stage") == "retire" and r.get("op_seq") is not None:
                old = int(r["op_seq"])
                r["op_seq"] = old + 777
                return rows, f"Tampered uce_issue retire op_seq {old}->{old + 777} at edge {r['edge']}"
            raise RuntimeError("no retire row in ex1 uce_issue.jsonl")

          b0, a0, diff_summary = _rewrite_jsonl(run_copy / "passive/probe/uce_issue.jsonl", _mut_op_seq)
          changed_files.append(
            {"relpath": rel, "action": "modified", "before_sha256": b0, "after_sha256": a0}
          )
        elif cid == "R05_ex1_task_id_tamper":
          for side in ("normal", "passive"):
            rel = f"v4_25/runs/cu_n4_pow/dual/{side}/window.json"
            src_files.append(_file_rec(v4_25_root / rel[6:], rel, "v4_25"))
            wp = run_copy / f"{side}/window.json"
            b0 = sha256_file(wp)
            win = json.loads(wp.read_text(encoding="utf-8"))
            adms = win.get("admissions") or []
            ow = adms[0].get("owner") if adms and isinstance(adms[0], dict) else None
            if not isinstance(ow, dict) or not isinstance(ow.get("task_key"), dict):
              raise RuntimeError(f"no window.admissions[0].owner.task_key in ex1/{side}")
            ow["task_key"]["task_id"] = int(ow["task_key"]["task_id"]) + 99
            _write_json(wp, win)
            a0 = sha256_file(wp)
            changed_files.append(
              {"relpath": rel, "action": "modified", "before_sha256": b0, "after_sha256": a0}
            )
          _refresh_pair_report_digests(run_copy)
          diff_summary = "Tampered window.admissions[0].task_key.task_id (+99) on both normal & passive ex1"
        else:
          rel = "v4_25/runs/cu_n4_pow/dual/passive/probe/uce_issue.jsonl"
          src_files.append(_file_rec(v4_25_root / rel[6:], rel, "v4_25"))

          def _mut_ret_src(rows: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], str]:
            for r in rows:
              if r.get("stage") == "return" and r.get("return_source") == "scalar_lsu":
                r["return_source"] = "vme_rt"
                return rows, f"Relabeled scalar_lsu return_source->vme_rt at edge {r['edge']}"
            raise RuntimeError("no scalar_lsu return row found in ex1 uce_issue.jsonl")

          b0, a0, diff_summary = _rewrite_jsonl(run_copy / "passive/probe/uce_issue.jsonl", _mut_ret_src)
          changed_files.append(
            {"relpath": rel, "action": "modified", "before_sha256": b0, "after_sha256": a0}
          )
        run_fn = lambda: _run_example_regrade(ex_bundles["cu_n4_pow"], run_copy)

      # --- Ex2 (R18 balanced chain swap) ---
      elif cid == "R18_ex2_vrf_balanced_chain_swap":
        clean_rec = _ensure_clean(
          "ex2_dual",
          lambda: _run_example_general(ex_bundles["cu_n4_matmul"], v4_25_root / "runs/cu_n4_matmul/dual"),
        )
        run_copy = cwork / "ex2_dual"
        _copy_tree_writable(v4_25_root / "runs/cu_n4_matmul/dual", run_copy)
        rel = "v4_25/runs/cu_n4_matmul/dual/passive/probe/stall_and_am.jsonl"
        src_files.append(_file_rec(v4_25_root / rel[6:], rel, "v4_25"))

        def _mut_chain_swap(rows: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], str]:
          first_idx: int | None = None
          first_ctx: int | None = None
          first_ch: int | None = None
          for idx, r in enumerate(rows):
            if r.get("source_delivery_kind") == "vrf_mac" and r.get("chain") is not None:
              ctx = int(r["owner"]["ctx_slot"])
              ch = int(r["chain"])
              if first_idx is None:
                first_idx, first_ctx, first_ch = idx, ctx, ch
              elif ctx == first_ctx and ch != first_ch:
                rows[first_idx]["chain"], rows[idx]["chain"] = ch, first_ch
                return (
                  rows,
                  f"Balanced chain swap ctx{ctx} chains {first_ch}<->{ch} at edges "
                  f"{rows[first_idx]['edge']}/{r['edge']}",
                )
          raise RuntimeError("could not find two distinct same-owner vrf_mac chains in ex2")

        b0, a0, diff_summary = _rewrite_jsonl(
          run_copy / "passive/probe/stall_and_am.jsonl", _mut_chain_swap
        )
        _refresh_pair_report_digests(run_copy)
        changed_files.append(
          {"relpath": rel, "action": "modified", "before_sha256": b0, "after_sha256": a0}
        )
        run_fn = lambda: _run_example_general(ex_bundles["cu_n4_matmul"], run_copy)

      # --- R06 AT-04 cases (4 cases) ---
      elif cid in (
        "R06_at04_reason_code_tamper",
        "R06_at04_side_effect_tamper",
        "R06_at04_hold_write_baseline_edge_tamper",
        "R06_at04_missing_live_rtl_controls",
      ):
        clean_rec = _ensure_clean(
          "at04_refusals", lambda: _check_refusal_evidence(at04_root, rs_at04, arch_spec, {}, {}, set())
        )
        _copy_tree_writable(at04_root / "configs", cwork / "configs")
        _copy_tree_writable(
          at04_root / "architecture/at04_v4_entry_and_move_ownership",
          cwork / "architecture/at04_v4_entry_and_move_ownership",
        )
        ad = cwork / "architecture/at04_v4_entry_and_move_ownership"
        if cid == "R06_at04_reason_code_tamper":
          fname = "bad_move_carrier_zero_transfer.json"
          rel = f"v4_25/architecture/at04_v4_entry_and_move_ownership/{fname}"
          src_files.append(_file_rec(at04_root / rel[6:], rel, at04_origin))
          fp = ad / fname
          b0 = sha256_file(fp)
          obj = json.loads(fp.read_text(encoding="utf-8"))
          obj["reason_code"] = "FAKE_OK_CODE"
          _write_json(fp, obj)
          diff_summary = "Tampered bad_move_carrier reason_code -> FAKE_OK_CODE"
          changed_files.append(
            {"relpath": rel, "action": "modified", "before_sha256": b0, "after_sha256": sha256_file(fp)}
          )
        elif cid == "R06_at04_side_effect_tamper":
          fname = "runtime_write_readonly_zero_transfer.json"
          rel = f"v4_25/architecture/at04_v4_entry_and_move_ownership/{fname}"
          src_files.append(_file_rec(at04_root / rel[6:], rel, at04_origin))
          fp = ad / fname
          b0 = sha256_file(fp)
          obj = json.loads(fp.read_text(encoding="utf-8"))
          obj["zero_illegal_side_effects"]["illegal_write_count"] = 1
          _write_json(fp, obj)
          diff_summary = "Set zero_illegal_side_effects.illegal_write_count = 1"
          changed_files.append(
            {"relpath": rel, "action": "modified", "before_sha256": b0, "after_sha256": sha256_file(fp)}
          )
        elif cid == "R06_at04_hold_write_baseline_edge_tamper":
          fname = "runtime_hold_write_stall_release_single_submit.json"
          rel = f"v4_25/architecture/at04_v4_entry_and_move_ownership/{fname}"
          src_files.append(_file_rec(at04_root / rel[6:], rel, at04_origin))
          fp = ad / fname
          b0 = sha256_file(fp)
          obj = json.loads(fp.read_text(encoding="utf-8"))
          if isinstance(obj.get("live_observed"), dict):
            obj["live_observed"]["base_outbound_submit_edge"] = 1
          else:
            obj["base_outbound_submit_edge"] = 1
          _write_json(fp, obj)
          diff_summary = "Forged hold_write live_observed.base_outbound_submit_edge to 1"
          changed_files.append(
            {"relpath": rel, "action": "modified", "before_sha256": b0, "after_sha256": sha256_file(fp)}
          )
        else:
          fname = "runtime_binding_select_oob_zero_transfer.json"
          rel = f"v4_25/architecture/at04_v4_entry_and_move_ownership/{fname}"
          src_files.append(_file_rec(at04_root / rel[6:], rel, at04_origin))
          obj = json.loads((ad / fname).read_text(encoding="utf-8"))
          ctrl_rel = None
          vc = (obj.get("live_observed") or {}).get("valid_controls")
          if isinstance(vc, Mapping) and vc:
            first_v = next(iter(vc.values()))
            if isinstance(first_v, Mapping):
              ctrl_rel = first_v.get("capture_relpath")
          target_rm = (ad / str(ctrl_rel)) if ctrl_rel else (ad / "live_rtl")
          if not target_rm.exists():
            target_rm = ad / "live_rtl"
          rm_files = sorted(p for p in target_rm.rglob("*") if p.is_file())
          for rf in rm_files[:3]:
            rrel = f"v4_25/architecture/at04_v4_entry_and_move_ownership/{rf.relative_to(ad).as_posix()}"
            changed_files.append(
              {"relpath": rrel, "action": "deleted", "before_sha256": sha256_file(rf), "after_sha256": None}
            )
          shutil.rmtree(target_rm)
          diff_summary = f"Deleted raw AT-04 live_rtl valid control capture ({target_rm.name})"
        run_fn = lambda: _check_refusal_evidence(cwork, rs_at04, arch_spec, {}, {}, set())

      # --- R07 & R08 cases ---
      elif cid == "R07_dropped_order_qp":
        clean_rec = _ensure_clean(
          "p1_01", lambda: _check_general_v4_raw(v4_25_root, rs_p1_01, arch_spec, {}, {}, set())
        )
        _copy_minimal_v4_25_shell(
          v4_25_root,
          cwork,
          builds=("v4_n4",),
          extra_relpaths=("architecture/repair_p1_01_dynamic_order_and_select",),
        )
        rel = "v4_25/architecture/repair_p1_01_dynamic_order_and_select/case_index.json"
        src_files.append(_file_rec(v4_25_root / rel[6:], rel, "v4_25"))
        fp = cwork / rel[6:]
        b0 = sha256_file(fp)
        ci = json.loads(fp.read_text(encoding="utf-8"))
        ci["subcases"].pop("order_qp")
        _write_json(fp, ci)
        diff_summary = "Dropped required subcase order_qp from repair_p1_01 case_index.json"
        changed_files.append(
          {"relpath": rel, "action": "modified", "before_sha256": b0, "after_sha256": sha256_file(fp)}
        )
        run_fn = lambda: _check_general_v4_raw(cwork, rs_p1_01, arch_spec, {}, {}, set())

      elif cid == "R07_invalid_extra_checker":
        clean_rec = _ensure_clean(
          "at03", lambda: _check_at03_raw(v4_25_root, rs_at03, arch_spec, {}, {}, set())
        )
        _copy_minimal_v4_25_shell(
          v4_25_root,
          cwork,
          builds=("v4_n1", "v4_n4"),
          extra_relpaths=(
            "architecture/at03_v4_custom_fusion_and_general_programs",
            "architecture/gen_matmul_rvv_left_and_right_vrf_preload/case_index.json",
            "architecture/gen_chained_matmul_ab_c/case_index.json",
            "architecture/gen_confluence_ab_plus_cd/case_index.json",
            "architecture/gen_non_square_two_axis_and_tail_12x11x5/case_index.json",
          ),
        )
        rel = "v4_25/architecture/at03_v4_custom_fusion_and_general_programs/case_index.json"
        src_files.append(_file_rec(v4_25_root / rel[6:], rel, "v4_25"))
        fp = cwork / rel[6:]
        b0 = sha256_file(fp)
        ci = json.loads(fp.read_text(encoding="utf-8"))
        ci["subcases"]["non_builtin_affine_inplace"]["extra_checker"] = "bogus_unknown_checker"
        _write_json(fp, ci)
        diff_summary = "Set extra_checker='bogus_unknown_checker' on AT-03 non_builtin_affine_inplace"
        changed_files.append(
          {"relpath": rel, "action": "modified", "before_sha256": b0, "after_sha256": sha256_file(fp)}
        )
        run_fn = lambda: _check_at03_raw(cwork, rs_at03, arch_spec, {}, {}, set())

      elif cid == "R07_six_cell_vrf_preload_swap":
        clean_rec = _ensure_clean(
          "six_cell", lambda: _check_general_v4_raw(v4_25_root, rs_six_cell, arch_spec, {}, {}, set())
        )
        _copy_minimal_v4_25_shell(
          v4_25_root,
          cwork,
          builds=("v4_n4",),
          extra_relpaths=("architecture/gen_matmul_rvv_left_and_right_vrf_preload",),
        )
        rel = "v4_25/architecture/gen_matmul_rvv_left_and_right_vrf_preload/case_index.json"
        src_files.append(_file_rec(v4_25_root / rel[6:], rel, "v4_25"))
        fp = cwork / rel[6:]
        b0 = sha256_file(fp)
        ci = json.loads(fp.read_text(encoding="utf-8"))
        ci["subcases"]["left_local_vrf"], ci["subcases"]["left_local_preload"] = (
          ci["subcases"]["left_local_preload"],
          ci["subcases"]["left_local_vrf"],
        )
        _write_json(fp, ci)
        diff_summary = "Swapped left_local_vrf <-> left_local_preload mappings in 6-cell case_index.json"
        changed_files.append(
          {"relpath": rel, "action": "modified", "before_sha256": b0, "after_sha256": sha256_file(fp)}
        )
        run_fn = lambda: _check_general_v4_raw(cwork, rs_six_cell, arch_spec, {}, {}, set())

      elif cid == "R08_tail_12x11x5_snan_zeroed":
        clean_rec = _ensure_clean(
          "tail_row", lambda: _check_general_v4_raw(v4_25_root, rs_tail, arch_spec, {}, {}, set())
        )
        _copy_minimal_v4_25_shell(
          v4_25_root,
          cwork,
          builds=("v4_n4",),
          extra_relpaths=("architecture/gen_non_square_two_axis_and_tail_12x11x5",),
        )
        rel = (
          "v4_25/architecture/gen_non_square_two_axis_and_tail_12x11x5"
          "/tail_12x11x5/passive/probe/w4_payload.jsonl"
        )
        src_files.append(_file_rec(v4_25_root / rel[6:], rel, "v4_25"))

        def _mut_zero_snan(rows: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], str]:
          hits = 0
          for r in rows:
            phex = r.get("payload_hex", "")
            if isinstance(phex, str) and "817f" in phex.lower():
              raw = bytearray.fromhex(phex)
              changed_row = False
              for off in range(0, len(raw) - 1, 2):
                if raw[off] == 0x81 and raw[off + 1] == 0x7F:
                  raw[off] = 0
                  raw[off + 1] = 0
                  changed_row = True
              if changed_row:
                r["payload_hex"] = raw.hex()
                hits += 1
          if hits == 0:
            raise RuntimeError("no 0x7f81 sNaN payload rows found in tail_12x11x5 w4_payload.jsonl")
          return rows, f"Zeroed 0x7f81 sNaN halfwords across {hits} W4 rows in tail_12x11x5"

        b0, a0, diff_summary = _rewrite_jsonl(cwork / rel[6:], _mut_zero_snan)
        _refresh_pair_report_digests(
          cwork / "architecture/gen_non_square_two_axis_and_tail_12x11x5/tail_12x11x5"
        )
        changed_files.append(
          {"relpath": rel, "action": "modified", "before_sha256": b0, "after_sha256": a0}
        )
        run_fn = lambda: _check_general_v4_raw(cwork, rs_tail, arch_spec, {}, {}, set())

      # --- R24 W4 cross-path triad cases (3 cases) ---
      elif cid in (
        "R24_w4_cross_path_payload_byte_flip",
        "R24_w4_cross_path_vle16_rsp_flip_resigned",
        "R24_w4_triad_frame_gen_tamper",
      ):
        clean_rec = _ensure_clean(
          "w4_triad", lambda: _check_repair_w4_cross_raw(v4_25_root, rs_w4_triad, arch_spec, {}, {}, set())
        )
        _copy_minimal_v4_25_shell(
          v4_25_root,
          cwork,
          builds=("v4_n4",),
          extra_relpaths=("architecture/repair_w4_cross_path_ordering",),
        )
        rel = (
          "v4_25/architecture/repair_w4_cross_path_ordering/ex5_raw_triad/passive/probe/w4_payload.jsonl"
        )
        src_files.append(_file_rec(v4_25_root / rel[6:], rel, "v4_25"))

        def _mut_triad(rows: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], str]:
          if cid == "R24_w4_cross_path_payload_byte_flip":
            for r in rows:
              if r.get("path_kind") == "scalar_req" and len(r.get("payload_hex", "")) >= 2:
                r["payload_hex"] = _flip_hex_byte(r["payload_hex"], 0)
                return rows, f"Flipped byte 0 of first scalar_req payload at edge {r['edge']}"
            raise RuntimeError("no scalar_req row in ex5_raw_triad w4_payload.jsonl")
          if cid == "R24_w4_cross_path_vle16_rsp_flip_resigned":
            for r in reversed(rows):
              if r.get("path_kind") == "vec_rsp" and len(r.get("payload_hex", "")) >= 2:
                r["payload_hex"] = _flip_hex_byte(r["payload_hex"], 0)
                return rows, f"Flipped byte 0 of last vec_rsp payload at edge {r['edge']}"
            raise RuntimeError("no vec_rsp row in ex5_raw_triad w4_payload.jsonl")
          # R24_w4_triad_frame_gen_tamper: bump frame_generation on an entire read req_id group
          target_rid: str | None = None
          for r in rows:
            if r.get("path_kind") == "bank_read_issue" and r.get("req_id") is not None:
              target_rid = str(r["req_id"])
              break
          if target_rid is None:
            raise RuntimeError("no bank_read_issue row in ex5_raw_triad w4_payload.jsonl")
          req_hi = int(target_rid, 0) >> 8
          hits = 0
          for r in rows:
            rid_s = r.get("req_id")
            if rid_s is not None and (
              int(str(rid_s), 0) == int(target_rid, 0) or (int(str(rid_s), 0) >> 8) == req_hi
            ):
              if r.get("path_kind") in ("vec_req", "bank_read_issue", "bank_read_deliver", "vec_rsp"):
                fg = int(str(r.get("frame_generation", "0x1")), 0)
                r["frame_generation"] = hex(fg + 1)
                hits += 1
          return (
            rows,
            f"Bumped frame_generation +1 across {hits} rows of read txn group req_hi={hex(req_hi)}",
          )

        b0, a0, diff_summary = _rewrite_jsonl(cwork / rel[6:], _mut_triad)
        _refresh_pair_report_digests(cwork / "architecture/repair_w4_cross_path_ordering/ex5_raw_triad")
        changed_files.append(
          {"relpath": rel, "action": "modified", "before_sha256": b0, "after_sha256": a0}
        )
        run_fn = lambda: _check_repair_w4_cross_raw(cwork, rs_w4_triad, arch_spec, {}, {}, set())

      # --- R11 Legacy + G1 cases (4 cases) ---
      elif cid == "R11_legacy_cs1_matmul_y_flip":
        clean_rec = _ensure_clean(
          "legacy_mm", lambda: _check_legacy_cs1_matmul_raw(v4_25_root, rs_leg_mm, arch_spec, {}, {}, set())
        )
        _copy_minimal_v4_25_shell(
          v4_25_root,
          cwork,
          builds=("cs1_c2_vme",),
          extra_relpaths=(
            "architecture/legacy/cs1_c2_matmul_dual",
            "architecture/legacy/packages_cs1_matmul",
            "architecture/legacy/matmul_dual_scenario.yaml",
          ),
        )
        yp = cwork / "architecture/legacy/cs1_c2_matmul_dual/ctx0/ctx0_Y.bin"
        if not yp.is_file():
          cands = sorted((cwork / "architecture/legacy/cs1_c2_matmul_dual/ctx0").glob("*.bin"))
          if not cands:
            raise RuntimeError("no .bin output in legacy cs1_c2_matmul_dual/ctx0")
          yp = cands[0]
        rel = f"v4_25/architecture/legacy/cs1_c2_matmul_dual/ctx0/{yp.name}"
        src_files.append(_file_rec(v4_25_root / rel[6:], rel, "v4_25"))
        b0 = sha256_file(yp)
        buf = bytearray(yp.read_bytes())
        buf[0] ^= 1
        yp.write_bytes(bytes(buf))
        a0 = sha256_file(yp)
        changed_files.append(
          {"relpath": rel, "action": "modified", "before_sha256": b0, "after_sha256": a0}
        )
        diff_summary = f"Flipped byte 0 of legacy cs1_c2 matmul ctx0/{yp.name}"
        run_fn = lambda: _check_legacy_cs1_matmul_raw(cwork, rs_leg_mm, arch_spec, {}, {}, set())

      elif cid == "R11_legacy_cs1_rvv_y_flip_resigned":
        clean_rec = _ensure_clean(
          "legacy_rvv", lambda: _check_legacy_cs1_rvv_raw(v4_25_root, rs_leg_rvv, arch_spec, {}, {}, set())
        )
        _copy_minimal_v4_25_shell(
          v4_25_root,
          cwork,
          builds=("cs1_c2_vme",),
          extra_relpaths=(
            "architecture/legacy/cs1_c2_rvv_smoke",
            "architecture/legacy/packages_cs1_rvv",
            "architecture/legacy/w5_rvv_smoke_scenario.yaml",
          ),
        )
        rel = "v4_25/architecture/legacy/cs1_c2_rvv_smoke/pow/output.bin"
        src_files.append(_file_rec(v4_25_root / rel[6:], rel, "v4_25"))
        yp = cwork / rel[6:]
        b0 = sha256_file(yp)
        buf = bytearray(yp.read_bytes())
        buf[0] ^= 1
        yp.write_bytes(bytes(buf))
        a0 = sha256_file(yp)
        changed_files.append(
          {"relpath": rel, "action": "modified", "before_sha256": b0, "after_sha256": a0}
        )
        pow_dir = cwork / "architecture/legacy/cs1_c2_rvv_smoke/pow"
        for meta_fn in ("manifest.json", "report.json"):
          mp = pow_dir / meta_fn
          if mp.is_file():
            txt = mp.read_text(encoding="utf-8")
            if b0 in txt:
              mp.write_text(txt.replace(b0, a0), encoding="utf-8")
        re_p = pow_dir / "run_end.json"
        if re_p.is_file():
          re_doc = json.loads(re_p.read_text(encoding="utf-8"))
          if (pow_dir / "manifest.json").is_file():
            re_doc["manifest_sha256"] = sha256_file(pow_dir / "manifest.json")
          if (pow_dir / "report.json").is_file():
            re_doc["report_sha256"] = sha256_file(pow_dir / "report.json")
          _write_json(re_p, re_doc)
        diff_summary = (
          "Flipped byte 0 of legacy cs1_c2 rvv/pow/output.bin and re-signed manifest/report/run_end"
        )
        run_fn = lambda: _check_legacy_cs1_rvv_raw(cwork, rs_leg_rvv, arch_spec, {}, {}, set())

      elif cid in ("R11_g1_cu_missing_required_check", "R11_g1_cu_zero_seal_rejected"):
        g1_doc = json.loads(g1_cu_report_path.read_text(encoding="utf-8"))
        clean_rec = _ensure_clean(
          "g1_cu_gate",
          lambda: validate_g1_gate_report(
            g1_doc,
            want_scope="cu",
            expected_cu_seal=ACTIVE_V6_FREEZE_CANDIDATE_SHA256,
            label="gates/gate_g1_cu",
          ),
        )
        rel = "gates/gate_g1_cu/g1_gate_report.json"
        src_files.append(_file_rec(g1_cu_report_path, rel, "gates"))
        mut_doc = copy.deepcopy(g1_doc)
        if cid == "R11_g1_cu_missing_required_check":
          mut_doc["checks"] = [c for c in mut_doc["checks"] if c.get("check") != "cu.seal"]
          diff_summary = "Removed cu.seal entry from gates/gate_g1_cu/g1_gate_report.json checks"
        else:
          for c in mut_doc["checks"]:
            if c.get("check") == "cu.seal":
              c["detail"] = "0" * 64
          diff_summary = "Replaced cu.seal detail with all-zero 64-hex string"
        mut_p = cwork / "g1_gate_report.json"
        _write_json(mut_p, mut_doc)
        changed_files.append(
          {
            "relpath": rel,
            "action": "modified",
            "before_sha256": sha256_file(g1_cu_report_path),
            "after_sha256": sha256_file(mut_p),
          }
        )
        run_fn = lambda: validate_g1_gate_report(
          mut_doc,
          want_scope="cu",
          expected_cu_seal=ACTIVE_V6_FREEZE_CANDIDATE_SHA256,
          label="gates/gate_g1_cu",
        )

      # --- R27 Formal cases (2 cases) ---
      elif cid in ("R27_formal_spec_timeout_not_kill", "R27_missing_raw_formal_artifact_incomplete"):
        clean_rec = _ensure_clean("formal_v4_24", lambda: verify_v4_24_formal(clean_v24_root))
        mroot = cwork / "root"
        _copy_tree_writable(clean_v24_root / "formal/v4_24", mroot / "formal/v4_24")
        if cid == "R27_formal_spec_timeout_not_kill":
          rel = "formal/v4_24/mutants_spec/s2_drop_cap_spec.log"
          sp = mroot / rel
          src_files.append(_file_rec(clean_v24_root / rel, rel, "formal"))
          b0 = sha256_file(sp)
          sp.write_text("unexpected timeout\n", encoding="utf-8")
          a0 = sha256_file(sp)
          diff_summary = "Replaced formal/v4_24/mutants_spec/s2_drop_cap_spec.log with timeout-only text"
          changed_files.append(
            {"relpath": rel, "action": "modified", "before_sha256": b0, "after_sha256": a0}
          )
        else:
          rel = "formal/v4_24/layer2.log"
          sp = mroot / rel
          src_files.append(_file_rec(clean_v24_root / rel, rel, "formal"))
          b0 = sha256_file(sp)
          sp.unlink()
          diff_summary = "Deleted required formal/v4_24/layer2.log"
          changed_files.append(
            {"relpath": rel, "action": "deleted", "before_sha256": b0, "after_sha256": None}
          )
        run_fn = lambda: verify_v4_24_formal(mroot, snapshot_root=clean_v24_root / "tools/repo_snapshot")

      else:
        raise ValueError(f"unhandled negative case id: {cid}")

      # Execute mutated run with timeout guard
      verdict, rc, timed_out, err_type, raw_detail, elapsed_ms = _run_with_timeout(run_fn, case_timeout_sec)

      # Enforce strict contract immediately so runner never produces fake PASS
      if timed_out:
        raise RuntimeError(
          f"negative case {cid} timed out ({raw_detail}); timeout cannot count as rejection"
        )
      if verdict != spec.expected_verdict or rc != spec.expected_exit_code:
        raise RuntimeError(
          f"negative case {cid} verdict/rc mismatch: got ({verdict}, {rc}), "
          f"expected ({spec.expected_verdict}, {spec.expected_exit_code}); detail={raw_detail!r}"
        )
      low = raw_detail.lower()
      for tok in spec.required_tokens:
        if tok.lower() not in low:
          raise RuntimeError(
            f"negative case {cid} missing required reason token {tok!r}; detail={raw_detail!r}"
          )
      for bad in FORBIDDEN_INFRA_TOKENS:
        if bad in low and not (spec.allow_timeout_word and "timeout" in bad):
          raise RuntimeError(f"negative case {cid} contains forbidden infra token {bad!r}: {raw_detail!r}")
      if not changed_files:
        raise RuntimeError(f"negative case {cid} recorded empty mutation_diff")

      return {
        "schema": NEGATIVE_RECEIPT_SCHEMA_V1,
        "case_id": cid,
        "review_item": spec.review_item,
        "tier": spec.tier,
        "target_relpath": spec.target_relpath,
        "verifier_entrypoint": spec.verifier_entrypoint,
        "mutation_kind": spec.mutation_kind,
        "batch_binding": batch_binding,
        "source_files": sorted(src_files, key=lambda x: x["relpath"]),
        "clean_control": clean_rec,
        "mutation_diff": {"summary": diff_summary, "changed_files": changed_files},
        "mutated_result": {
          "verdict": verdict,
          "exit_code": rc,
          "timed_out": False,
          "elapsed_ms": elapsed_ms,
          "error_type": err_type,
          "raw_detail": raw_detail,
        },
      }

    raw_dir = out_gates_dir / "negative_mutation_raw"
    if raw_dir.exists():
      shutil.rmtree(raw_dir)
    raw_dir.mkdir(parents=True, exist_ok=True)

    case_summaries: list[dict[str, Any]] = []
    for spec in NEGATIVE_GATE_CATALOG:
      receipt = _exec_one(spec)
      rp = raw_dir / f"{spec.case_id}.json"
      _write_json(rp, receipt)
      case_summaries.append(
        {
          "id": spec.case_id,
          "review_item": spec.review_item,
          "tier": spec.tier,
          "target_relpath": spec.target_relpath,
          "verifier_entrypoint": spec.verifier_entrypoint,
          "mutation_kind": spec.mutation_kind,
          "rejected": True,
          "verdict": receipt["mutated_result"]["verdict"],
          "exit_code": receipt["mutated_result"]["exit_code"],
          "timed_out": False,
          "detail": receipt["mutated_result"]["raw_detail"],
          "raw_receipt_relpath": f"gates/negative_mutation_raw/{spec.case_id}.json",
          "raw_receipt_sha256": sha256_file(rp),
        }
      )

  gate_doc: dict[str, Any] = {
    "schema": NEGATIVE_GATE_SCHEMA_V2,
    "pass": True,
    "catalog_size": len(NEGATIVE_GATE_CATALOG),
    "legacy_23_count": len(LEGACY_23_IDS),
    "round2_p0_p1_count": len(ROUND2_P0_P1_IDS),
    "total_cases": len(case_summaries),
    "rejected_cases": len(case_summaries),
    "batch_binding": batch_binding,
    "cases": case_summaries,
  }
  _write_json(out_gates_dir / "negative_mutation_gate.json", gate_doc)
  return gate_doc


# ---------------------------------------------------------------------------
# Pure-offline hard-gate verifier (called by cu_v4_r27_gate_check.py)
# ---------------------------------------------------------------------------


def _live_verify_lightweight_negatives(root: Path, errs: list[tuple[str, str]]) -> dict[str, bool]:
  """Live-re-execute lightweight G1/formal negative controls directly against `root` (~15ms)."""
  from hardware.coral_nexus.verification.checkers.cu_v4_r27_gate_check import (
    V4_24_LAYER1_MUTANTS,
    V4_24_LAYER2_MUTANTS,
    verify_v4_24_formal,
  )

  checks: dict[str, bool] = {}
  g1_p = root / "gates/gate_g1_cu/g1_gate_report.json"
  if g1_p.is_symlink():
    errs.append(("input_error", "symlink forbidden: gates/gate_g1_cu/g1_gate_report.json"))
  elif g1_p.is_file():
    try:
      g1_doc = json.loads(g1_p.read_text(encoding="utf-8"))
      # 1) Missing cu.seal check
      m1 = copy.deepcopy(g1_doc)
      m1["checks"] = [c for c in m1.get("checks", []) if c.get("check") != "cu.seal"]
      v1, rc1, _, _, d1, _ = _run_with_timeout(
        lambda: validate_g1_gate_report(
          m1, want_scope="cu", expected_cu_seal=ACTIVE_V6_FREEZE_CANDIDATE_SHA256, label="gates/gate_g1_cu"
        ),
        5.0,
      )
      ok1 = v1 == "FAIL" and rc1 == 1 and "cu.seal" in d1
      checks["live_g1_cu_missing_check"] = ok1
      if not ok1:
        errs.append(("FAIL", f"live G1 missing cu.seal negative failed: ({v1}, {rc1}, {d1!r})"))
      # 2) Zeroed cu.seal detail
      m2 = copy.deepcopy(g1_doc)
      for c in m2.get("checks", []):
        if c.get("check") == "cu.seal":
          c["detail"] = "0" * 64
      v2, rc2, _, _, d2, _ = _run_with_timeout(
        lambda: validate_g1_gate_report(
          m2, want_scope="cu", expected_cu_seal=ACTIVE_V6_FREEZE_CANDIDATE_SHA256, label="gates/gate_g1_cu"
        ),
        5.0,
      )
      ok2 = v2 == "FAIL" and rc2 == 1 and "missing expected seal" in d2
      checks["live_g1_cu_zero_seal"] = ok2
      if not ok2:
        errs.append(("FAIL", f"live G1 zero-seal negative failed: ({v2}, {rc2}, {d2!r})"))
    except PermissionError:
      raise
    except (OSError, ValueError) as exc:
      errs.append(("FAIL", f"live G1 negative check could not parse gate_g1_cu: {exc}"))

  v24_dir = root / "formal/v4_24"
  v24_aud = v24_dir / "audit.json"
  v24_l2 = v24_dir / "layer2.log"
  v24_s2 = v24_dir / "mutants_spec/s2_drop_cap_spec.log"
  if (
    v24_dir.is_symlink()
    or (v24_dir / "mutants_rtl").is_symlink()
    or (v24_dir / "mutants_spec").is_symlink()
    or v24_aud.is_symlink()
    or v24_l2.is_symlink()
    or v24_s2.is_symlink()
  ):
    errs.append(("input_error", "symlink forbidden under formal/v4_24/"))
  elif v24_aud.is_file() and v24_l2.is_file() and v24_s2.is_file():
    v24_req_rels: tuple[str, ...] = (
      "audit.json",
      "leaf_green_cold_result.json",
      "leaf_green_cold_audit.json",
      "leaf_green_cold_build.json",
      "leaf_green_cold_proof.json",
      "layer2.log",
      *(f"mutants_rtl/{m}_result.json" for m in V4_24_LAYER1_MUTANTS),
      *(f"mutants_spec/{s}.log" for s in V4_24_LAYER2_MUTANTS),
    )
    snap_root = root / "tools/repo_snapshot"
    with tempfile.TemporaryDirectory(prefix="r27_live_v24_") as td:
      troot = Path(td) / "r"
      has_symlink = False
      for rel in v24_req_rels:
        sp = v24_dir / rel
        if sp.is_symlink():
          errs.append(("input_error", f"symlink forbidden: formal/v4_24/{rel}"))
          has_symlink = True
          continue
        if sp.is_file():
          _copy_regular_file_writable(sp, troot / "formal/v4_24" / rel)
      if not has_symlink:
        # 3) Timeout text in spec mutant log -> FAIL (reuses read-only root/tools/repo_snapshot)
        s2_tmp = troot / "formal/v4_24/mutants_spec/s2_drop_cap_spec.log"
        s2_tmp.write_text("unexpected timeout\n", encoding="utf-8")
        _, e3 = verify_v4_24_formal(troot, snapshot_root=snap_root)
        ok3 = any(v == "FAIL" and "timeout" in m.lower() for v, m in e3)
        checks["live_formal_spec_timeout"] = ok3
        if not ok3:
          errs.append(("FAIL", f"live formal spec timeout negative failed: {e3!r}"))
        # 4) Missing layer2.log -> INCOMPLETE (restore s2_drop_cap_spec.log into writable file first)
        _copy_regular_file_writable(v24_s2, s2_tmp)
        (troot / "formal/v4_24/layer2.log").unlink()
        _, e4 = verify_v4_24_formal(troot, snapshot_root=snap_root)
        ok4 = any(v == "INCOMPLETE" and "layer2.log" in m for v, m in e4)
        checks["live_formal_missing_layer2"] = ok4
        if not ok4:
          errs.append(("FAIL", f"live formal missing layer2.log negative failed: {e4!r}"))
  return checks


def verify_negative_mutation_gate(
  root: Path, *, batch_mat_sha: str | None, batch_tree_dig: str | None, allow_narrow_test: bool = False
) -> tuple[dict[str, Any], list[tuple[str, str]]]:
  """Strictly verify v2 negative_mutation_gate.json + all 41 per-case raw receipts + provenance."""
  errs: list[tuple[str, str]] = []
  neg_p = root / "gates/negative_mutation_gate.json"
  raw_dir = root / "gates/negative_mutation_raw"

  if not neg_p.is_file():
    errs.append(("INCOMPLETE", "missing required archive member: gates/negative_mutation_gate.json"))
    return {"rejected": 0, "total": 0, "pass": False}, errs

  try:
    neg = json.loads(neg_p.read_text(encoding="utf-8"))
  except (OSError, ValueError) as exc:
    errs.append(("FAIL", f"malformed gates/negative_mutation_gate.json: {exc}"))
    return {"rejected": 0, "total": 0, "pass": False}, errs

  if not isinstance(neg, Mapping):
    errs.append(("FAIL", "gates/negative_mutation_gate.json root must be a JSON object"))
    return {"rejected": 0, "total": 0, "pass": False}, errs

  if neg.get("schema") != NEGATIVE_GATE_SCHEMA_V2 or neg.get("pass") is not True:
    errs.append(
      (
        "FAIL",
        f"gates/negative_mutation_gate.json requires schema={NEGATIVE_GATE_SCHEMA_V2!r} and pass=True "
        f"(got schema={neg.get('schema')!r}, pass={neg.get('pass')!r}; "
        "stale v1/r3 self-reported gate rejected)",
      )
    )

  # 1. Verify batch_binding against actual archive files & tools/repo_snapshot
  bb = neg.get("batch_binding")
  batch_mode = str(bb.get("batch_mode", "")) if isinstance(bb, Mapping) else ""
  if not isinstance(bb, Mapping):
    errs.append(("FAIL", "gates/negative_mutation_gate.json missing required batch_binding"))
  else:
    if batch_mode == BATCH_MODE_OFFICIAL:
      if bb.get("official_delivery_eligible") is not True:
        errs.append(
          ("FAIL", "negative_mutation_gate official batch_mode must have official_delivery_eligible=True")
        )
      if "narrow_test_overlays" in bb:
        errs.append(("FAIL", "negative_mutation_gate official batch_mode forbids narrow_test_overlays"))
      if bb.get("v4_25_witness_sha256") == HISTORICAL_PUBLISHED_R3_WITNESS_SHA256:
        errs.append(
          ("FAIL", "negative_mutation_gate official batch_mode forbids historical published r3 witness")
        )
    elif batch_mode == BATCH_MODE_NARROW_TEST:
      if bb.get("official_delivery_eligible") is not False:
        errs.append(("FAIL", "narrow_test_non_official batch must mark official_delivery_eligible=False"))
      if not allow_narrow_test:
        errs.append(
          (
            "FAIL",
            "gates/negative_mutation_gate.json batch_mode='narrow_test_non_official' is not eligible "
            "for official archive verification",
          )
        )
    else:
      errs.append(("FAIL", f"gates/negative_mutation_gate.json invalid batch_mode={batch_mode!r}"))

    # Cross-check v4_25/receipt.json, builds_sync, gate_g1_cu, formal/v4_24, witness
    for lbl, rel, key in (
      ("v4_25/receipt.json", "v4_25/receipt.json", "v4_25_receipt_sha256"),
      (
        "gates/gate_g1_cu/g1_gate_report.json",
        "gates/gate_g1_cu/g1_gate_report.json",
        "g1_cu_report_sha256",
      ),
      ("formal/v4_24/audit.json", "formal/v4_24/audit.json", "v4_24_audit_sha256"),
    ):
      want = bb.get(key)
      fp = root / rel
      if not _is_hex64(want):
        errs.append(("FAIL", f"negative_mutation_gate batch_binding missing valid {key}"))
      elif fp.is_file() and sha256_file(fp) != want:
        errs.append(("FAIL", f"negative_mutation_gate batch_binding.{key} != {lbl} ({sha256_file(fp)})"))
      elif not fp.is_file():
        errs.append(("INCOMPLETE", f"missing required archive member for negative gate binding: {lbl}"))

    if not _is_hex64(bb.get("v4_25_witness_sha256")):
      errs.append(("FAIL", "negative_mutation_gate batch_binding missing valid v4_25_witness_sha256"))
    else:
      wit_dir = root / "witnesses"
      if wit_dir.is_dir():
        w25s = sorted(wit_dir.glob("witness-v4-25-*.yaml"))
        if not w25s:
          errs.append(("INCOMPLETE", "missing required archive member: witnesses/witness-v4-25-*.yaml"))
        elif len(w25s) > 1:
          errs.append(
            ("FAIL", f"ambiguous multiple V4-25 witnesses under witnesses/: {[p.name for p in w25s]}")
          )
        elif sha256_file(w25s[0]) != bb.get("v4_25_witness_sha256"):
          errs.append(("FAIL", f"negative_mutation_gate v4_25_witness_sha256 != witnesses/{w25s[0].name}"))

    if batch_tree_dig and bb.get("work_tree_digest") != batch_tree_dig:
      errs.append(
        (
          "FAIL",
          f"negative_mutation_gate work_tree_digest {bb.get('work_tree_digest')} != batch {batch_tree_dig}",
        )
      )
    if batch_mat_sha and bb.get("materialize_manifest_sha256") != batch_mat_sha:
      errs.append(
        (
          "FAIL",
          f"negative_mutation_gate materialize_manifest_sha256 {bb.get('materialize_manifest_sha256')} "
          f"!= batch {batch_mat_sha}",
        )
      )

    # Cross-check verifier source digests against tools/repo_snapshot/
    vshas = bb.get("verifier_source_sha256")
    snap = root / "tools/repo_snapshot"
    if not isinstance(vshas, Mapping):
      errs.append(("FAIL", "negative_mutation_gate verifier_source_sha256 missing required checker map"))
    elif set(vshas.keys()) != set(VERIFIER_SNAPSHOT_FILES):
      missing_v = sorted(set(VERIFIER_SNAPSHOT_FILES) - set(vshas.keys()))
      extra_v = sorted(set(vshas.keys()) - set(VERIFIER_SNAPSHOT_FILES))
      errs.append(
        (
          "FAIL",
          f"negative_mutation_gate verifier_source_sha256 checker set mismatch: "
          f"missing={missing_v[:5]} ({len(missing_v)}), extra={extra_v[:5]} ({len(extra_v)})",
        )
      )
    else:
      for rel in VERIFIER_SNAPSHOT_FILES:
        wsha = vshas.get(rel)
        if not _is_hex64(wsha):
          errs.append(("FAIL", f"negative_mutation_gate invalid verifier digest for {rel}"))
          continue
        sp = snap / rel
        if not sp.is_file():
          errs.append(("INCOMPLETE", f"missing verifier source in snapshot: tools/repo_snapshot/{rel}"))
        elif sha256_file(sp) != wsha:
          errs.append(
            (
              "FAIL",
              f"negative_mutation_gate verifier_source_sha256 drift on {rel}: "
              f"receipt={wsha} != snapshot={sha256_file(sp)}",
            )
          )

  # 2. Independently load & verify EVERY per-case raw receipt against NEGATIVE_GATE_CATALOG
  full_v4_25_present = (root / "v4_25/runs").is_dir() and (root / "v4_25/architecture").is_dir()
  recomp_cases: dict[str, dict[str, Any]] = {}
  valid_count = 0

  if not raw_dir.is_dir():
    errs.append(("INCOMPLETE", "missing required archive directory: gates/negative_mutation_raw"))
  else:
    extra_raw = sorted(p.stem for p in raw_dir.glob("*.json") if p.stem not in NEGATIVE_CATALOG_BY_ID)
    if extra_raw:
      errs.append(("FAIL", f"unexpected extra files in gates/negative_mutation_raw/: {extra_raw[:5]}"))

  for spec in NEGATIVE_GATE_CATALOG:
    cid = spec.case_id
    r_rel = f"gates/negative_mutation_raw/{cid}.json"
    rp = root / r_rel
    if not rp.is_file():
      errs.append(("INCOMPLETE", f"missing required archive member: {r_rel}"))
      continue
    try:
      rec = json.loads(rp.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
      errs.append(("FAIL", f"malformed negative raw receipt {r_rel}: {exc}"))
      continue
    if not isinstance(rec, Mapping):
      errs.append(("FAIL", f"invalid JSON object in {r_rel}"))
      continue

    case_ok = True
    if rec.get("schema") != NEGATIVE_RECEIPT_SCHEMA_V1:
      errs.append(("FAIL", f"{cid}: invalid raw receipt schema {rec.get('schema')!r}"))
      case_ok = False
    for fk, want_v in (
      ("case_id", spec.case_id),
      ("review_item", spec.review_item),
      ("tier", spec.tier),
      ("target_relpath", spec.target_relpath),
      ("verifier_entrypoint", spec.verifier_entrypoint),
      ("mutation_kind", spec.mutation_kind),
    ):
      if rec.get(fk) != want_v:
        errs.append(("FAIL", f"{cid}: raw receipt {fk}={rec.get(fk)!r} != catalog {want_v!r}"))
        case_ok = False

    if isinstance(bb, Mapping) and rec.get("batch_binding") != bb:
      errs.append(("FAIL", f"{cid}: raw receipt batch_binding differs from negative_mutation_gate.json"))
      case_ok = False

    # Clean baseline control MUST have PASSED (exit 0)
    cc = rec.get("clean_control")
    if not isinstance(cc, Mapping) or cc.get("verdict") != "PASS" or cc.get("exit_code") != 0:
      errs.append(("FAIL", f"{cid}: clean_control did not PASS before mutation: {cc!r}"))
      case_ok = False

    # Source files provenance check
    sfiles = rec.get("source_files")
    if not isinstance(sfiles, list) or not sfiles:
      errs.append(("FAIL", f"{cid}: raw receipt missing non-empty source_files provenance"))
      case_ok = False
    else:
      for sf in sfiles:
        if (
          not isinstance(sf, Mapping)
          or not _is_hex64(sf.get("sha256"))
          or not isinstance(sf.get("relpath"), str)
        ):
          errs.append(("FAIL", f"{cid}: malformed source_files entry {sf!r}"))
          case_ok = False
          continue
        orig = str(sf.get("origin", ""))
        srel = str(sf["relpath"])
        if orig == "narrow_test_overlay":
          if not (allow_narrow_test and batch_mode == BATCH_MODE_NARROW_TEST):
            errs.append(("FAIL", f"{cid}: narrow_test_overlay source forbidden in official mode ({srel})"))
            case_ok = False
        elif orig in ("gates", "formal"):
          sp = root / srel
          if not sp.is_file():
            errs.append(("INCOMPLETE", f"{cid}: missing source file in archive: {srel}"))
            case_ok = False
          elif sha256_file(sp) != sf["sha256"]:
            errs.append(("FAIL", f"{cid}: source file sha256 drift on {srel}"))
            case_ok = False
        elif orig == "v4_25":
          sp = root / srel
          if sp.is_file():
            if sha256_file(sp) != sf["sha256"]:
              errs.append(("FAIL", f"{cid}: source file sha256 drift on {srel}"))
              case_ok = False
          elif full_v4_25_present:
            errs.append(("INCOMPLETE", f"{cid}: missing v4_25 source file in archive: {srel}"))
            case_ok = False
        else:
          errs.append(("FAIL", f"{cid}: invalid source_files origin {orig!r}"))
          case_ok = False

    # Mutation diff must prove real byte-level mutation happened
    mdiff = rec.get("mutation_diff")
    cfiles = mdiff.get("changed_files") if isinstance(mdiff, Mapping) else None
    if (
      not isinstance(mdiff, Mapping)
      or not isinstance(cfiles, list)
      or not cfiles
      or not str(mdiff.get("summary", "")).strip()
    ):
      errs.append(("FAIL", f"{cid}: missing mutation_diff summary/changed_files"))
      case_ok = False
    else:
      for cf in cfiles:
        if not isinstance(cf, Mapping):
          errs.append(("FAIL", f"{cid}: malformed changed_files entry"))
          case_ok = False
          continue
        act = cf.get("action")
        bsha, asha = cf.get("before_sha256"), cf.get("after_sha256")
        if act == "modified":
          if not (_is_hex64(bsha) and _is_hex64(asha) and bsha != asha):
            errs.append(("FAIL", f"{cid}: modified file lacks distinct before/after sha256"))
            case_ok = False
        elif act == "deleted":
          if not (_is_hex64(bsha) and asha is None):
            errs.append(("FAIL", f"{cid}: deleted file lacks valid before_sha256/None after"))
            case_ok = False
        elif act == "added":
          if not (bsha is None and _is_hex64(asha)):
            errs.append(("FAIL", f"{cid}: added file lacks valid None before/after_sha256"))
            case_ok = False
        else:
          errs.append(("FAIL", f"{cid}: invalid mutation_diff action {act!r}"))
          case_ok = False

    # Mutated result strictly checked against authoritative NEGATIVE_GATE_CATALOG (NOT JSON fields!)
    mres = rec.get("mutated_result")
    if not isinstance(mres, Mapping):
      errs.append(("FAIL", f"{cid}: raw receipt missing mutated_result"))
      case_ok = False
    else:
      verd = str(mres.get("verdict", ""))
      rc_v = mres.get("exit_code")
      tout = mres.get("timed_out")
      det = str(mres.get("raw_detail", ""))
      if tout is not False:
        errs.append(
          ("FAIL", f"{cid}: timed_out={tout!r} != False (hang/timeout cannot count as rejection)")
        )
        case_ok = False
      if verd != spec.expected_verdict or rc_v != spec.expected_exit_code:
        errs.append(
          (
            "FAIL",
            f"{cid}: verdict/exit_code=({verd!r}, {rc_v!r}) != catalog "
            f"({spec.expected_verdict!r}, {spec.expected_exit_code!r})",
          )
        )
        case_ok = False
      if not det.strip():
        errs.append(("FAIL", f"{cid}: empty raw_detail"))
        case_ok = False
      else:
        low = det.lower()
        for tok in spec.required_tokens:
          if tok.lower() not in low:
            errs.append(("FAIL", f"{cid}: raw_detail missing catalog required token {tok!r}"))
            case_ok = False
        for bad in FORBIDDEN_INFRA_TOKENS:
          if bad in low and not (spec.allow_timeout_word and "timeout" in bad):
            errs.append(("FAIL", f"{cid}: raw_detail contains forbidden infra/hang token {bad!r}"))
            case_ok = False

    if case_ok:
      valid_count += 1
    recomp_cases[cid] = {
      "id": cid,
      "review_item": spec.review_item,
      "tier": spec.tier,
      "target_relpath": spec.target_relpath,
      "verifier_entrypoint": spec.verifier_entrypoint,
      "mutation_kind": spec.mutation_kind,
      "rejected": case_ok,
      "verdict": mres.get("verdict") if isinstance(mres, Mapping) else None,
      "exit_code": mres.get("exit_code") if isinstance(mres, Mapping) else None,
      "timed_out": mres.get("timed_out") if isinstance(mres, Mapping) else None,
      "detail": mres.get("raw_detail") if isinstance(mres, Mapping) else None,
      "raw_receipt_relpath": r_rel,
      "raw_receipt_sha256": sha256_file(rp),
    }

  # 3. Cross-check aggregated gates/negative_mutation_gate.json against exact catalog & raw receipts
  cases = neg.get("cases")
  if not isinstance(cases, list):
    errs.append(("FAIL", "gates/negative_mutation_gate.json missing cases list"))
  else:
    want_ids = [s.case_id for s in NEGATIVE_GATE_CATALOG]
    got_ids = [str(c.get("id", "")) for c in cases if isinstance(c, Mapping)]
    if len(got_ids) != len(set(got_ids)):
      errs.append(("FAIL", "gates/negative_mutation_gate.json contains duplicate case IDs"))
    if set(got_ids) != set(want_ids):
      missing_ids = sorted(set(want_ids) - set(got_ids))
      extra_ids = sorted(set(got_ids) - set(want_ids))
      errs.append(
        (
          "FAIL",
          f"gates/negative_mutation_gate.json exact ID set mismatch: "
          f"missing={missing_ids[:5]} ({len(missing_ids)}), extra={extra_ids[:5]} ({len(extra_ids)})",
        )
      )
    if (
      neg.get("catalog_size") != len(NEGATIVE_GATE_CATALOG)
      or neg.get("total_cases") != len(NEGATIVE_GATE_CATALOG)
      or neg.get("rejected_cases") != len(NEGATIVE_GATE_CATALOG)
      or neg.get("legacy_23_count") != len(LEGACY_23_IDS)
      or neg.get("round2_p0_p1_count") != len(ROUND2_P0_P1_IDS)
    ):
      errs.append(
        (
          "FAIL",
          f"gates/negative_mutation_gate.json counts mismatch vs catalog ({len(NEGATIVE_GATE_CATALOG)})",
        )
      )
    for c in cases:
      if not isinstance(c, Mapping):
        errs.append(("FAIL", "gates/negative_mutation_gate.json contains non-object case"))
        continue
      cid = str(c.get("id", ""))
      exp_c = recomp_cases.get(cid)
      if exp_c is None:
        continue
      for k in (
        "review_item",
        "tier",
        "target_relpath",
        "verifier_entrypoint",
        "mutation_kind",
        "verdict",
        "exit_code",
        "timed_out",
        "detail",
        "raw_receipt_relpath",
        "raw_receipt_sha256",
      ):
        if c.get(k) != exp_c.get(k):
          errs.append(("FAIL", f"gates/negative_mutation_gate.json case {cid} field {k!r} != raw receipt"))
      if c.get("rejected") is not True:
        errs.append(("FAIL", f"gates/negative_mutation_gate.json case {cid} rejected != True"))

  # 4. Live-recheck fast self-contained G1 & formal negatives
  live_checks = _live_verify_lightweight_negatives(root, errs)

  return {
    "schema": neg.get("schema"),
    "batch_mode": batch_mode,
    "official_delivery_eligible": bool(
      isinstance(bb, Mapping) and bb.get("official_delivery_eligible") is True
    ),
    "rejected": valid_count,
    "total": len(NEGATIVE_GATE_CATALOG),
    "legacy_23_verified": sum(
      1
      for s in NEGATIVE_GATE_CATALOG
      if s.tier == "legacy_23" and recomp_cases.get(s.case_id, {}).get("rejected")
    ),
    "round2_p0_p1_verified": sum(
      1
      for s in NEGATIVE_GATE_CATALOG
      if s.tier == "p0_p1_round2" and recomp_cases.get(s.case_id, {}).get("rejected")
    ),
    "live_lightweight_checks": live_checks,
    "pass": len(errs) == 0 and valid_count == len(NEGATIVE_GATE_CATALOG),
  }, errs


__all__ = [
  "BATCH_MODE_NARROW_TEST",
  "BATCH_MODE_OFFICIAL",
  "LEGACY_23_IDS",
  "NEGATIVE_CATALOG_BY_ID",
  "NEGATIVE_GATE_CATALOG",
  "NEGATIVE_GATE_SCHEMA_V2",
  "NEGATIVE_RECEIPT_SCHEMA_V1",
  "ROUND2_P0_P1_IDS",
  "VERIFIER_SNAPSHOT_FILES",
  "NegativeCaseSpec",
  "run_negative_mutation_gate",
  "verify_negative_mutation_gate",
]
