"""R27/P1 Archive Hard Gate: raw-artifact recomputation for formal, COI, W3, C022, JUnit, R25 & DAG.

Never trusts cached `pass: true` summaries. Recomputes and cross-checks:
1. LeanHardware V4-24 leaf cold replay, audit axioms, 6 RTL & 3 spec mutant kills, unchanged-source
   reuse, and strict `BLOCKED` whole-Tile boundary (rejects `{}`, fake ok/status, timeout/empty logs).
2. Elaborated COI (`v4_n1`, `v4_n4`, `v4_n1_mutant`) bound to `tools/repo_snapshot/` & `builds_sync/`.
3. Warm-slot reuse audit (`formal/v4_26_warm_reuse/audit.json`) recomputed from raw W3 receipts & XML,
   preserving `whole_tile_temporal_classification == "BLOCKED"`.
4. JUnit reconciliation recomputed from 6 baseline raw XMLs + 3 live-rerun raw XMLs (47/47 live PASS,
   18 mandatory V4 IDs + 29 setup/c048 IDs, ONLY `prefill_attention` inapplicable with `decode_kv`),
   plus live commands, exit codes, stdout logs, source digests, and library/materialization digests.
5. C022 equivalence recomputed from raw `cur/` & `ref/` reports + per-Tile PMUs + `baseline_python.json`.
6. Negative mutation gate (41 exact catalog IDs: 23 legacy + 18 round-2 P0/P1, all rejected) + R25
   negative check recomputed live on `v4_26/profile/runs/ablation/both_double/warm/rep1` using true
   COMMIT-ACK main window.
7. Dynamic `formal/final_dependency_map.json` cross-checked against actual archive inputs (41/41 parity).
"""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import re
import shutil
import tempfile
import xml.etree.ElementTree as ET
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError
from hardware.coral_nexus.verification.checkers.cu_v4_boundary_check import replay_v4_boundary_windows
from hardware.coral_nexus.verification.checkers.cu_v4_derived_trace import resolve_stream_path, sha256_file
from hardware.coral_nexus.verification.checkers.cu_v4_examples_verifier import (
  VerifierError,
  validate_g1_gate_report,
)
from hardware.coral_nexus.verification.checkers.cu_v4_negative_gate import (
  BATCH_MODE_OFFICIAL,
  NEGATIVE_GATE_CATALOG,
  verify_negative_mutation_gate,
)
from hardware.coral_nexus.verification.checkers.cu_v4_profile_verifier import (
  ACTIVE_V6_FREEZE_CANDIDATE_SHA256,
  ProfileVerifyError,
  check_row6_ablation_overlaps,
)

BASELINE_JUNIT_SUITES: tuple[str, ...] = (
  "contracts",
  "cu",
  "cu_v4_rtl_container",
  "host_pipeline_validator",
  "w3_targeted_r3",
  "w7",
)
LIVE_RERUN_SPECS: tuple[tuple[str, int], ...] = (
  ("v4_exec_abi_live_4", 4),
  ("v4_scenario_regrade_live_14", 14),
  ("remaining_setup_and_c048_live_29", 29),
)
MANDATORY_V4_LIVE_IDS: frozenset[str] = frozenset(
  {
    "pipeline_validator.tests.test_cu_v4_exec_abi::test_v4_live_cu_transport_staging_and_atomicity[1]",
    "pipeline_validator.tests.test_cu_v4_exec_abi::test_v4_live_cu_transport_staging_and_atomicity[2]",
    "pipeline_validator.tests.test_cu_v4_exec_abi::test_v4_live_cu_transport_staging_and_atomicity[3]",
    "pipeline_validator.tests.test_cu_v4_exec_abi::test_v4_live_cu_transport_staging_and_atomicity[4]",
    "pipeline_validator.tests.test_cu_v4_scenario_and_regrade"
    "::test_live_v4_formal_scenarios_n1_to_n4_slots_and_regrade[1-affine-ctx0-pins0-slots0]",
    "pipeline_validator.tests.test_cu_v4_scenario_and_regrade"
    "::test_live_v4_formal_scenarios_n1_to_n4_slots_and_regrade[1-matmul-ctx0-pins2-slots2]",
    "pipeline_validator.tests.test_cu_v4_scenario_and_regrade"
    "::test_live_v4_formal_scenarios_n1_to_n4_slots_and_regrade[1-matmul-ctx1-pins1-slots1]",
    "pipeline_validator.tests.test_cu_v4_scenario_and_regrade"
    "::test_live_v4_formal_scenarios_n1_to_n4_slots_and_regrade[2-matmul-dual-pins3-slots3]",
    "pipeline_validator.tests.test_cu_v4_scenario_and_regrade"
    "::test_live_v4_formal_scenarios_n1_to_n4_slots_and_regrade[3-matmul-dual-pins4-slots4]",
    "pipeline_validator.tests.test_cu_v4_scenario_and_regrade"
    "::test_live_v4_formal_scenarios_n1_to_n4_slots_and_regrade[4-affine-dual-pins5-slots5]",
    "pipeline_validator.tests.test_cu_v4_scenario_and_regrade"
    "::test_live_v4_formal_scenarios_n1_to_n4_slots_and_regrade[4-matmul-ctx0-pins6-slots6]",
    "pipeline_validator.tests.test_cu_v4_scenario_and_regrade"
    "::test_live_v4_formal_scenarios_n1_to_n4_slots_and_regrade[4-matmul-ctx1-pins7-slots7]",
    "pipeline_validator.tests.test_cu_v4_scenario_and_regrade"
    "::test_live_v4_formal_scenarios_n1_to_n4_slots_and_regrade[4-matmul-dual-pins8-slots8]",
    "pipeline_validator.tests.test_cu_v4_scenario_and_regrade"
    "::test_live_v4_formal_scenarios_n1_to_n4_slots_and_regrade[4-matmul-dual-pins9-slots9]",
    "pipeline_validator.tests.test_cu_v4_scenario_and_regrade"
    "::test_live_v4_formal_scenarios_n1_to_n4_slots_and_regrade[4-matmul-dual-pins10-slots10]",
    "pipeline_validator.tests.test_cu_v4_scenario_and_regrade"
    "::test_live_v4_formal_scenarios_n1_to_n4_slots_and_regrade[4-matmul-dual-pins11-slots11]",
    "pipeline_validator.tests.test_cu_v4_scenario_and_regrade"
    "::test_live_v4_n4_composed_heterogeneous_two_release_dual",
    "pipeline_validator.tests.test_cu_v4_scenario_and_regrade"
    "::test_live_v4_n4_truncated_tail_negatives_and_error_refusals",
  }
)
MANDATORY_OTHER_LIVE_IDS: frozenset[str] = frozenset(
  {
    "pipeline_validator.tests.test_c048_vme_native_abi::test_v2_only_stub_library_reports_missing_capability",
    "pipeline_validator.tests.test_cu_setup_abi::test_atomic_table_reject_leaves_nothing_committed",
    "pipeline_validator.tests.test_cu_setup_abi::test_attach_without_bind_is_unbound",
    "pipeline_validator.tests.test_cu_setup_abi::test_bind_rehash_refuses_lying_digest",
    "pipeline_validator.tests.test_cu_setup_abi::test_cannot_arm_or_bind_over_an_existing_pre_edge_drive",
    "pipeline_validator.tests.test_cu_setup_abi::test_negotiation_identity_and_caps_chain",
    "pipeline_validator.tests.test_cu_setup_abi::test_positive_vector_replay_and_dut_anchor",
    "pipeline_validator.tests.test_cu_setup_abi::test_r5_native_atomic_pair[1]",
    "pipeline_validator.tests.test_cu_setup_abi::test_r5_native_atomic_pair[2]",
    "pipeline_validator.tests.test_cu_setup_abi::test_r5_native_atomic_pair[3]",
    "pipeline_validator.tests.test_cu_setup_abi::test_r5_native_atomic_pair[4]",
    "pipeline_validator.tests.test_cu_setup_abi"
    "::test_reject_matrix_zero_side_effect[body_digest-<lambda>-BODY_DIGEST]",
    "pipeline_validator.tests.test_cu_setup_abi"
    "::test_reject_matrix_zero_side_effect[class_above_mask_width-<lambda>-CLASS_UNSUPPORTED]",
    "pipeline_validator.tests.test_cu_setup_abi"
    "::test_reject_matrix_zero_side_effect[class_pending-<lambda>-CLASS_EXECUTE_PENDING]",
    "pipeline_validator.tests.test_cu_setup_abi"
    "::test_reject_matrix_zero_side_effect[class_unknown-<lambda>-CLASS_UNSUPPORTED]",
    "pipeline_validator.tests.test_cu_setup_abi::test_reject_matrix_zero_side_effect[flags-<lambda>-FLAGS]",
    "pipeline_validator.tests.test_cu_setup_abi"
    "::test_reject_matrix_zero_side_effect[generation-<lambda>-GENERATION]",
    "pipeline_validator.tests.test_cu_setup_abi"
    "::test_reject_matrix_zero_side_effect[identity-<lambda>-IDENTITY]",
    "pipeline_validator.tests.test_cu_setup_abi"
    "::test_reject_matrix_zero_side_effect[library_digest-<lambda>-LIBRARY_DIGEST]",
    "pipeline_validator.tests.test_cu_setup_abi::test_reject_matrix_zero_side_effect[magic-<lambda>-MAGIC]",
    "pipeline_validator.tests.test_cu_setup_abi"
    "::test_reject_matrix_zero_side_effect[placement-<lambda>-PLACEMENT]",
    "pipeline_validator.tests.test_cu_setup_abi"
    "::test_reject_matrix_zero_side_effect[provider_caps-<lambda>-PROVIDER_CAPS_DIGEST]",
    "pipeline_validator.tests.test_cu_setup_abi::test_reject_matrix_zero_side_effect[slot-<lambda>-SLOT]",
    "pipeline_validator.tests.test_cu_setup_abi"
    "::test_reject_matrix_zero_side_effect[target_unbound-<lambda>-TARGET_UNBOUND]",
    "pipeline_validator.tests.test_cu_setup_abi"
    "::test_reject_matrix_zero_side_effect[truncated-<lambda>-TRUNCATED]",
    "pipeline_validator.tests.test_cu_setup_abi"
    "::test_reject_matrix_zero_side_effect[version-<lambda>-VERSION]",
    "pipeline_validator.tests.test_cu_setup_abi::test_state_rejects_second_attach_and_after_tick",
    "pipeline_validator.tests.test_cu_setup_abi::test_v2_only_stub_library_reports_no_capability",
    "pipeline_validator.tests.test_cu_setup_abi::test_version_size_canaries_write_nothing",
  }
)
ONLY_ALLOWED_INAPPLICABLE_SKIP_ID = (
  "pipeline_validator.tests.test_transformer_multicontext"
  "::test_merge_and_refill_obey_partition_phases[prefill_attention]"
)
ALLOWED_SKIP_SIBLING_ID = (
  "pipeline_validator.tests.test_transformer_multicontext"
  "::test_merge_and_refill_obey_partition_phases[decode_kv]"
)
ALLOWED_SKIP_REASON = "split-KV partition handoff is decode-specific"
REQUIRED_IDENTITY_DEP_FILES: frozenset[str] = frozenset(
  {
    "pipeline_validator/tests/test_cu_v4_exec_abi.py",
    "pipeline_validator/tests/test_cu_v4_scenario_and_regrade.py",
    "pipeline_validator/tests/test_cu_setup_abi.py",
    "pipeline_validator/tests/test_c048_vme_native_abi.py",
    "pipeline_validator/tests/test_transformer_multicontext.py",
    "pipeline_validator/cosim/native_cu.py",
    "hardware/coral_nexus/verification/checkers/cu_v4_regrade.py",
    "hardware/coral_nexus/env/sources.lock",
    "hardware/coral_nexus/patches/series",
    "hardware/coral_nexus/protocol/CU_PROTOCOL_FREEZE.v6.json",
    "hardware/coral_nexus/protocol/cu_exec_v4.json",
  }
)
W3_EXPECTED_TESTS: frozenset[str] = frozenset(
  {
    "hardware.coral_nexus.verification.unit.w3.test_w3_v4_last_use::test_cu_v4_last_use_multi",
    "hardware.coral_nexus.verification.unit.w3.test_w3_v4_last_use::test_cu_v4_last_use_n1",
    "hardware.coral_nexus.verification.unit.w3.test_w3_v4_last_use::test_cu_v4_last_use_endpoint",
    "hardware.coral_nexus.verification.unit.w3.test_w3_v4_supply_arb::test_cu_v4_supply_arb",
  }
)
W3_RECEIPT_CONTRACTS: dict[str, dict[str, Any]] = {
  "last_use_endpoint": {
    "filename": "v4_15_last_use_endpoint.json",
    "schema": "cn_v4_15_last_use_unit/v1",
    "mode": "ENDPOINT",
    "green": "green-tb_cu_v4_last_use_ep",
    "mutants": {
      "v4-15-drop-rpt-final-order.patch": "rpt_final_order",
      "v4-15-drop-alive-cancel.patch": "alive_cancel",
    },
  },
  "last_use_multi": {
    "filename": "v4_15_last_use_multi.json",
    "schema": "cn_v4_15_last_use_unit/v1",
    "mode": "MULTI",
    "green": "green-tb_cu_v4_last_use",
    "mutants": {
      "v4-15-drop-enable.patch": "drop_enable",
      "v4-15-drop-ord-match.patch": "drop_ord_match",
      "v4-15-drop-wait-mask.patch": "drop_wait_mask",
      "v4-15-drop-lockout.patch": "drop_lockout",
      "v4-26-drop-warm-phase-done-clear.patch": "warm_slot_reuse",
    },
  },
  "last_use_v4_n1": {
    "filename": "v4_15_last_use_v4_n1.json",
    "schema": "cn_v4_15_last_use_unit/v1",
    "mode": "V4_N1",
    "green": "green-tb_cu_v4_last_use",
    "mutants": {
      "v4-15-drop-enable.patch": "drop_enable",
      "v4-15-drop-ord-match.patch": "drop_ord_match",
      "v4-15-drop-wait-mask.patch": "drop_wait_mask",
      "v4-15-drop-lockout.patch": "drop_lockout",
      "v4-26-drop-warm-phase-done-clear.patch": "warm_slot_reuse",
    },
  },
  "supply_arb": {
    "filename": "v4_24_supply_arb.json",
    "schema": "cn_v4_24_supply_arb_unit/v1",
    "mode": None,
    "green": "green-tb_cu_v4_supply_arb",
    "mutants": {
      "v4-24-drop-streak-cap.patch": "streak_cap",
      "v4-24-drop-dir-flip.patch": "dir_flip",
      "v4-24-drop-wrap-guard.patch": "wrap_guard",
      "v4-24-drop-contradiction.patch": "contradiction",
      "v4-24-drop-enable-guard.patch": "enable_guard",
      "v4-24-drop-both-ready.patch": "both_ready_gate",
    },
  },
}
C022_SCENARIOS: tuple[str, ...] = (
  "l2-admission-wait",
  "transformer-prefill-attention",
  "transformer-prefill-attention-baseline",
  "profile-reconfiguration",
)
C022_ARCH_KEYS: tuple[str, ...] = (
  "completed",
  "cycles",
  "credit_invariant_ok",
  "checks",
  "device",
  "engine_active",
  "events",
  "gather_fidelity",
  "makespan",
  "name",
  "profile",
  "reason",
  "scheduler",
  "stall_breakdown",
  "stall_categories",
  "stream_counters",
  "task_leases",
  "traffic",
  "utilization",
  "arenas",
)
V4_24_LAYER1_MUTANTS: tuple[str, ...] = (
  "m1_drop_streak_cap",
  "m2_drop_dir_flip_guard",
  "m3_drop_wrap_guard",
  "m4_drop_contradiction_guard",
  "m5_drop_enable_clear_guard",
  "m6_drop_both_ready_gate",
)
V4_24_LAYER2_MUTANTS: tuple[str, ...] = (
  "s1_drop_wrap_guard_spec",
  "s2_drop_cap_spec",
  "s3_asymmetric_hint_spec",
)
STANDARD_LEAN_AXIOMS: frozenset[str] = frozenset({"propext", "Classical.choice", "Quot.sound"})
SYNC_BUILD_TARGETS: tuple[str, ...] = (
  "cs1_c2",
  "cs1_c2_vme",
  "r5_n1",
  "r5_n2",
  "v4_n1",
  "v4_n2",
  "v4_n3",
  "v4_n4",
)
REQUIRED_NEGATIVE_GATE_REVIEW_ITEMS: frozenset[str] = frozenset(
  s.review_item for s in NEGATIVE_GATE_CATALOG
)
MIN_NEGATIVE_GATE_CASES = len(NEGATIVE_GATE_CATALOG)
REQUIRED_CARD_CLOSURE_KEYS: tuple[str, ...] = (
  "V4-01..V4-07",
  "V4-08..V4-16",
  "V4-17..V4-23",
  "V4-24",
  "V4-25",
  "V4-26",
  "V4-27",
  "V4-28",
)
_RE_AXIOM_LINE = re.compile(r"^'([^']+)' depends on axioms: \[([^\]]*)\]$")
_RE_SPEC_ERR_LINE = re.compile(r"([A-Za-z0-9_.-]+\.lean):\d+:\d+:\s*error:\s*(.+)$", re.MULTILINE)
_LEAN_PROOF_KILL_TOKENS: tuple[str, ...] = (
  "Tactic `decide` proved that the proposition",
  "unsolved goals",
  "`simp` made no progress",
  "Tactic `rewrite` failed",
  "Tactic `unfold` failed",
  "'change' tactic failed",
  "type mismatch",
)
_FORBIDDEN_TIMEOUT_ONLY_TOKENS: tuple[str, ...] = (
  "unexpected timeout",
  "timed out",
  "command not found",
  "no such file or directory",
  "sigterm",
  "sigkill",
)


def _is_hex64(val: Any) -> bool:
  return isinstance(val, str) and len(val) == 64 and all(c in "0123456789abcdef" for c in val)


def _load_json(path: Path, label: str, errs: list[tuple[str, str]]) -> dict[str, Any] | None:
  if not path.is_file():
    errs.append(("INCOMPLETE", f"missing required archive member: {label}"))
    return None
  try:
    obj = json.loads(path.read_text(encoding="utf-8"))
  except (OSError, ValueError) as exc:
    errs.append(("FAIL", f"malformed JSON {label}: {exc}"))
    return None
  if not isinstance(obj, dict):
    errs.append(("FAIL", f"invalid JSON object root in {label}"))
    return None
  return obj


def _parse_axiom_lines(text: str) -> dict[str, list[str]]:
  found: dict[str, list[str]] = {}
  for line in text.splitlines():
    m = _RE_AXIOM_LINE.match(line.strip())
    if m:
      ax = [a.strip() for a in m.group(2).split(",") if a.strip()]
      found[m.group(1)] = ax
  return found


def _read_batch_materialization(
  root: Path, errs: list[tuple[str, str]]
) -> tuple[str | None, str | None, dict[str, Any] | None]:
  """Read and cross-check `v4_25/builds_sync/*/work/materialize_manifest.json` consistency."""
  mat_shas: set[str] = set()
  tree_digs: set[str] = set()
  ref_doc: dict[str, Any] | None = None
  found_targets: set[str] = set()
  for tgt in SYNC_BUILD_TARGETS:
    mp = root / f"v4_25/builds_sync/{tgt}/work/materialize_manifest.json"
    if not mp.is_file():
      continue
    found_targets.add(tgt)
    raw = mp.read_bytes()
    mat_shas.add(hashlib.sha256(raw).hexdigest())
    try:
      doc = json.loads(raw.decode("utf-8"))
    except ValueError as exc:
      errs.append(("FAIL", f"malformed materialize_manifest.json for {tgt}: {exc}"))
      continue
    if isinstance(doc, dict) and _is_hex64(doc.get("work_tree_digest")):
      tree_digs.add(str(doc["work_tree_digest"]))
      if ref_doc is None:
        ref_doc = doc
    else:
      errs.append(("FAIL", f"materialize_manifest.json for {tgt} missing valid work_tree_digest"))
  if not {"v4_n1", "v4_n4"}.issubset(found_targets):
    errs.append(
      ("INCOMPLETE", "missing required v4_25/builds_sync/{v4_n1,v4_n4}/work/materialize_manifest.json")
    )
    return None, None, None
  if len(mat_shas) != 1 or len(tree_digs) != 1:
    errs.append(
      ("FAIL", f"inconsistent materialize_manifest across v4_25/builds_sync: shas={sorted(mat_shas)}")
    )
    return None, None, ref_doc
  return next(iter(mat_shas)), next(iter(tree_digs)), ref_doc


def _pmu_total(doc: Mapping[str, Any]) -> int:
  return sum(
    int(v)
    for tile in doc.values()
    if isinstance(tile, Mapping)
    for group in tile.values()
    if isinstance(group, Mapping)
    for v in group.values()
  )


# ---------------------------------------------------------------------------
# 1. JUnit raw XML parser & authoritative 6+3 reconciliation
# ---------------------------------------------------------------------------


def parse_junit_xml_raw(path: Path) -> dict[str, Any]:
  """Parse a raw JUnit XML file without trusting any cached summary."""
  tree = ET.parse(path)
  root = tree.getroot()
  cases: list[dict[str, Any]] = []
  counts = {"pass": 0, "skip": 0, "fail": 0, "error": 0}
  for tc in root.iter("testcase"):
    classname = tc.attrib.get("classname", "")
    name = tc.attrib.get("name", "")
    cid = f"{classname}::{name}"
    skipped = tc.find("skipped")
    failure = tc.find("failure")
    error = tc.find("error")
    if failure is not None:
      status = "fail"
      detail = failure.attrib.get("message", "") or (failure.text or "")[:400]
    elif error is not None:
      status = "error"
      detail = error.attrib.get("message", "") or (error.text or "")[:400]
    elif skipped is not None:
      status = "skip"
      detail = skipped.attrib.get("message", "") or (skipped.text or "")
    else:
      status = "pass"
      detail = ""
    counts[status] += 1
    entry: dict[str, Any] = {"id": cid, "status": status, "time": float(tc.attrib.get("time", "0") or 0.0)}
    if detail:
      entry["detail"] = detail
    cases.append(entry)
  return {
    "sha256": sha256_file(path),
    "bytes": path.stat().st_size,
    "counts": counts,
    "total": len(cases),
    "cases": cases,
  }


def recompute_junit_reconciliation(
  baseline_xmls: Mapping[str, Path],
  live_xmls: Mapping[str, Path],
  *,
  live_exit_codes: Mapping[str, int] | None = None,
) -> tuple[dict[str, Any], list[tuple[str, str]]]:
  """Recompute full 6-baseline + 3-live-rerun JUnit reconciliation strictly from raw XML files."""
  errs: list[tuple[str, str]] = []
  baseline_summary: dict[str, Any] = {}
  baseline_passed: set[str] = set()
  baseline_skipped: list[tuple[str, str, str]] = []
  baseline_skip_reason: dict[str, str] = {}
  w3_passed_ids: set[str] = set()

  for suite in BASELINE_JUNIT_SUITES:
    xp = baseline_xmls.get(suite)
    if xp is None or not xp.is_file():
      errs.append(("INCOMPLETE", f"R27 missing raw baseline JUnit XML: gates/junit/baseline/{suite}.xml"))
      continue
    try:
      parsed = parse_junit_xml_raw(xp)
    except (OSError, ET.ParseError, ValueError) as exc:
      errs.append(("FAIL", f"R27 malformed baseline JUnit XML {suite}: {exc}"))
      continue
    if parsed["total"] == 0:
      errs.append(("FAIL", f"R27 empty baseline JUnit XML: {suite}"))
      continue
    if parsed["counts"]["fail"] > 0 or parsed["counts"]["error"] > 0:
      errs.append(("FAIL", f"R27 baseline JUnit {suite} has failures/errors: {parsed['counts']}"))
    baseline_summary[suite] = {
      "relpath": f"gates/junit/baseline/{suite}.xml",
      "sha256": parsed["sha256"],
      "counts": parsed["counts"],
      "total": parsed["total"],
    }
    for c in parsed["cases"]:
      if c["status"] == "pass":
        baseline_passed.add(c["id"])
        if suite == "w3_targeted_r3":
          w3_passed_ids.add(c["id"])
      elif c["status"] == "skip":
        baseline_skipped.append((suite, c["id"], c.get("detail", "")))
        baseline_skip_reason.setdefault(c["id"], c.get("detail", ""))

  if "w3_targeted_r3" in baseline_summary and w3_passed_ids != W3_EXPECTED_TESTS:
    errs.append(
      (
        "FAIL",
        f"R27 w3_targeted_r3 XML test IDs mismatch: missing={sorted(W3_EXPECTED_TESTS - w3_passed_ids)}, "
        f"extra={sorted(w3_passed_ids - W3_EXPECTED_TESTS)}",
      )
    )

  live_summary: dict[str, Any] = {}
  live_by_id: dict[str, dict[str, Any]] = {}
  live_passed: set[str] = set()
  for run_name, want_count in LIVE_RERUN_SPECS:
    xp = live_xmls.get(run_name)
    if xp is None or not xp.is_file():
      errs.append(
        (
          "INCOMPLETE",
          f"R27 missing raw live-rerun JUnit XML: gates/junit/live_rerun/raw_junit/{run_name}.xml",
        )
      )
      continue
    try:
      parsed = parse_junit_xml_raw(xp)
    except (OSError, ET.ParseError, ValueError) as exc:
      errs.append(("FAIL", f"R27 malformed live-rerun JUnit XML {run_name}: {exc}"))
      continue
    rc_val = None if live_exit_codes is None else live_exit_codes.get(run_name)
    if rc_val is not None and rc_val != 0:
      errs.append(("FAIL", f"R27 live-rerun {run_name} exit_code={rc_val} != 0"))
    if parsed["counts"]["fail"] > 0 or parsed["counts"]["error"] > 0 or parsed["counts"]["skip"] > 0:
      errs.append(("FAIL", f"R27 live-rerun {run_name} must be 100% pass: {parsed['counts']}"))
    if parsed["counts"]["pass"] != want_count or parsed["total"] != want_count:
      errs.append(
        (
          "FAIL",
          f"R27 live-rerun {run_name} pass/total={parsed['counts']['pass']}/{parsed['total']} "
          f"!= {want_count}",
        )
      )
    live_summary[run_name] = {
      "relpath": f"gates/junit/live_rerun/raw_junit/{run_name}.xml",
      "sha256": parsed["sha256"],
      "exit_code": 0 if rc_val is None else rc_val,
      "counts": parsed["counts"],
      "total": parsed["total"],
    }
    live_run_ids = {c["id"] for c in parsed["cases"] if c["status"] == "pass"}
    if run_name == "v4_exec_abi_live_4":
      want_run_ids = {i for i in MANDATORY_V4_LIVE_IDS if "test_cu_v4_exec_abi::" in i}
    elif run_name == "v4_scenario_regrade_live_14":
      want_run_ids = {i for i in MANDATORY_V4_LIVE_IDS if "test_cu_v4_scenario_and_regrade::" in i}
    else:
      want_run_ids = set(MANDATORY_OTHER_LIVE_IDS)
    if live_run_ids != want_run_ids:
      errs.append(
        (
          "FAIL",
          f"R27 live-rerun {run_name} ID set mismatch: "
          f"missing={sorted(want_run_ids - live_run_ids)[:3]}, "
          f"extra={sorted(live_run_ids - want_run_ids)[:3]}",
        )
      )
    for c in parsed["cases"]:
      cid = c["id"]
      if cid in live_by_id:
        errs.append(("FAIL", f"R27 duplicate JUnit ID across live-rerun XMLs: {cid}"))
        continue
      live_by_id[cid] = {"run": run_name, **c}
      if c["status"] == "pass":
        live_passed.add(cid)

  if len(live_summary) == len(LIVE_RERUN_SPECS):
    missing_v4 = sorted(MANDATORY_V4_LIVE_IDS - live_passed)
    if missing_v4:
      errs.append(("FAIL", f"R27 missing mandatory V4 live test IDs ({len(missing_v4)}): {missing_v4[:4]}"))
    missing_other = sorted(MANDATORY_OTHER_LIVE_IDS - live_passed)
    if missing_other:
      errs.append(
        (
          "FAIL",
          f"R27 missing mandatory setup/c048 live test IDs ({len(missing_other)}): {missing_other[:4]}",
        )
      )
    expected_live_all = MANDATORY_V4_LIVE_IDS | MANDATORY_OTHER_LIVE_IDS
    unexpected_live = sorted(live_passed - expected_live_all)
    if unexpected_live:
      errs.append(("FAIL", f"R27 unexpected/substituted live JUnit IDs: {unexpected_live[:4]}"))

  baseline_skipped_unique = {cid for _, cid, _ in baseline_skipped}
  combined_passed = baseline_passed | live_passed
  still_uncovered = sorted(baseline_skipped_unique - combined_passed)
  if len(baseline_summary) == len(BASELINE_JUNIT_SUITES) and len(live_summary) == len(LIVE_RERUN_SPECS):
    if still_uncovered != [ONLY_ALLOWED_INAPPLICABLE_SKIP_ID]:
      errs.append(
        (
          "FAIL",
          f"R27 uncovered skipped JUnit IDs must be strictly [{ONLY_ALLOWED_INAPPLICABLE_SKIP_ID}], "
          f"got {still_uncovered[:5]}",
        )
      )
    else:
      reason = baseline_skip_reason.get(ONLY_ALLOWED_INAPPLICABLE_SKIP_ID, "")
      if ALLOWED_SKIP_REASON not in reason:
        errs.append(("FAIL", f"R27 prefill_attention skip reason mismatch: {reason!r}"))
      if ALLOWED_SKIP_SIBLING_ID not in combined_passed:
        errs.append(("FAIL", f"R27 required decode_kv sibling did not pass: {ALLOWED_SKIP_SIBLING_ID}"))

  covered_entries = sum(1 for _, cid, _ in baseline_skipped if cid in combined_passed)
  v4_per_id = {
    cid: {"run": live_by_id[cid]["run"], "status": live_by_id[cid]["status"]}
    for cid in sorted(MANDATORY_V4_LIVE_IDS)
    if cid in live_by_id
  }
  other_per_id: dict[str, Any] = {
    cid: {
      "adjudication": "NARROW_LIVE_CONTAINER_RUN",
      "run": live_by_id[cid]["run"],
      "status": live_by_id[cid]["status"],
    }
    for cid in sorted(MANDATORY_OTHER_LIVE_IDS)
    if cid in live_by_id
  }
  other_per_id[ONLY_ALLOWED_INAPPLICABLE_SKIP_ID] = {
    "adjudication": "DESIGN_INAPPLICABLE_PARAM_SKIP",
    "baseline_skip_reason": baseline_skip_reason.get(ONLY_ALLOWED_INAPPLICABLE_SKIP_ID, ""),
    "sibling_decode_kv_passed": ALLOWED_SKIP_SIBLING_ID in combined_passed,
    "status": "skip_by_design_not_env",
  }

  doc: dict[str, Any] = {
    "schema": "cn_cu_v4_junit_reconciliation/v2",
    "pass": len(errs) == 0,
    "baseline_xml": baseline_summary,
    "live_rerun_xml": live_summary,
    "summary": {
      "baseline_suites": len(baseline_summary),
      "live_rerun_suites": len(live_summary),
      "total_unique_passed": len(combined_passed),
      "baseline_skip_entries": len(baseline_skipped),
      "baseline_skip_entries_covered_after_live": covered_entries,
      "baseline_skip_entries_still_uncovered": len(baseline_skipped) - covered_entries,
      "live_rerun_passed": len(live_passed),
      "mandatory_v4_live_passed": len(MANDATORY_V4_LIVE_IDS & live_passed),
      "mandatory_other_live_passed": len(MANDATORY_OTHER_LIVE_IDS & live_passed),
      "design_inapplicable_skips": 1 if still_uncovered == [ONLY_ALLOWED_INAPPLICABLE_SKIP_ID] else 0,
      "still_uncovered_unique_ids": still_uncovered,
    },
    "mandatory_v4_per_id": v4_per_id,
    "other_remaining_per_id": other_per_id,
  }
  return doc, errs


# ---------------------------------------------------------------------------
# 2. C022 raw cur/ref report + per-Tile PMU + normalized baseline recomputation
# ---------------------------------------------------------------------------


def recompute_c022_equivalence(
  c022_dir: Path, baseline_ref_path: Path
) -> tuple[dict[str, Any], list[tuple[str, str]]]:
  """Recompute C022 equivalence strictly from raw cur/ref reports, per-Tile PMUs & baseline_python.json."""
  errs: list[tuple[str, str]] = []
  ref_baseline = _load_json(
    baseline_ref_path, "tools/repo_snapshot/hardware/coral_nexus/protocol/baseline_python.json", errs
  )
  actual_baseline = _load_json(
    c022_dir / "actual_baseline.json", "gates/c022_equivalence/actual_baseline.json", errs
  )

  pmu_scenarios: dict[str, Any] = {}
  pmu_all_ok = True
  report_digests: dict[str, dict[str, str]] = {}
  baseline_diffs: list[str] = []

  for sc in C022_SCENARIOS:
    cur_rep_p = c022_dir / f"cur/{sc}.report.json"
    ref_rep_p = c022_dir / f"ref/{sc}.report.json"
    cur_pmu_p = c022_dir / f"cur/{sc}.tile_pmu.json"
    ref_pmu_p = c022_dir / f"ref/{sc}.tile_pmu.json"
    for p, rel in (
      (cur_rep_p, f"gates/c022_equivalence/cur/{sc}.report.json"),
      (ref_rep_p, f"gates/c022_equivalence/ref/{sc}.report.json"),
      (cur_pmu_p, f"gates/c022_equivalence/cur/{sc}.tile_pmu.json"),
      (ref_pmu_p, f"gates/c022_equivalence/ref/{sc}.tile_pmu.json"),
    ):
      if not p.is_file():
        errs.append(("INCOMPLETE", f"missing required archive member: {rel}"))
    if not (cur_rep_p.is_file() and ref_rep_p.is_file() and cur_pmu_p.is_file() and ref_pmu_p.is_file()):
      pmu_all_ok = False
      continue

    try:
      cur_raw = json.loads(cur_rep_p.read_text(encoding="utf-8"))
      ref_raw = json.loads(ref_rep_p.read_text(encoding="utf-8"))
      cur_pmu = json.loads(cur_pmu_p.read_text(encoding="utf-8"))
      ref_pmu = json.loads(ref_pmu_p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
      errs.append(("FAIL", f"C022 malformed raw JSON for {sc}: {exc}"))
      pmu_all_ok = False
      continue

    cur_rep = cur_raw[0] if isinstance(cur_raw, list) and cur_raw else cur_raw
    ref_rep = ref_raw[0] if isinstance(ref_raw, list) and ref_raw else ref_raw
    if not isinstance(cur_rep, Mapping) or not isinstance(ref_rep, Mapping):
      errs.append(("FAIL", f"C022 invalid report structure for {sc}"))
      pmu_all_ok = False
      continue
    if not isinstance(cur_pmu, Mapping) or not isinstance(ref_pmu, Mapping):
      errs.append(("FAIL", f"C022 invalid tile_pmu structure for {sc}"))
      pmu_all_ok = False
      continue

    report_digests[sc] = {
      "cur_report_sha256": sha256_file(cur_rep_p),
      "ref_report_sha256": sha256_file(ref_rep_p),
      "cur_tile_pmu_sha256": sha256_file(cur_pmu_p),
      "ref_tile_pmu_sha256": sha256_file(ref_pmu_p),
    }

    # Recompute exact per-Tile PMU comparison (matching scripts/lib/tile_pmu_witness/compare.py)
    tiles = sorted(ref_pmu.keys())
    total_cnt = _pmu_total(ref_pmu)
    nonempty = (
      tiles == ["0", "1", "2", "3"]
      and total_cnt > 0
      and all(isinstance(t, Mapping) and any(bool(v) for v in t.values()) for t in ref_pmu.values())
    )
    equal = ref_pmu == cur_pmu
    if not nonempty or not equal:
      pmu_all_ok = False
      errs.append(("FAIL", f"C022 tile_pmu mismatch/empty for {sc}: equal={equal}, nonempty={nonempty}"))
    pmu_scenarios[sc] = {
      "equal": equal,
      "nonempty_telemetry": nonempty,
      "tiles": tiles,
      "counter_total": total_cnt,
      "per_tile_total": {tile: _pmu_total({tile: data}) for tile, data in sorted(ref_pmu.items())},
    }

    # Recompute architectural equivalence between raw cur and ref reports
    for ak in C022_ARCH_KEYS:
      if cur_rep.get(ak) != ref_rep.get(ak):
        msg = f"{sc}.cur_vs_ref.{ak}"
        baseline_diffs.append(msg)
        errs.append(("FAIL", f"C022 raw cur/ref report architectural diff on {msg}"))

    # Cross-check raw cur report core metrics against actual_baseline.json
    if isinstance(actual_baseline, Mapping):
      ab_sc = (actual_baseline.get("scenarios") or {}).get(sc)
      if not isinstance(ab_sc, Mapping):
        errs.append(("FAIL", f"C022 actual_baseline.json missing scenario {sc}"))
      else:
        for fk, rv in (
          ("completed", bool(cur_rep.get("completed"))),
          ("cycles", int(cur_rep.get("cycles", -1))),
          ("credit_invariant_ok", bool(cur_rep.get("credit_invariant_ok", True))),
          ("checks", cur_rep.get("checks") or {}),
          ("pmu", cur_rep.get("pmu") or (cur_rep.get("summary") or {}).get("pmu") or {}),
        ):
          if ab_sc.get(fk) != rv:
            msg = f"{sc}.cur_vs_actual_baseline.{fk}"
            baseline_diffs.append(msg)
            errs.append(("FAIL", f"C022 raw cur report != actual_baseline on {msg}"))

  baseline_equal = False
  if ref_baseline is not None and actual_baseline is not None:
    if actual_baseline.get("schema") != "cn_python_tileport_baseline/v1":
      errs.append(("FAIL", f"C022 actual_baseline schema invalid: {actual_baseline.get('schema')!r}"))
    if ref_baseline != actual_baseline:
      baseline_diffs.append("actual_baseline != baseline_python.json")
      errs.append(("FAIL", "C022 actual_baseline.json differs from pinned baseline_python.json"))
    else:
      baseline_equal = len(baseline_diffs) == 0

  tile_pmu_compare = {
    "schema": "cn_tile_pmu_witness/v1",
    "pass": pmu_all_ok and len(pmu_scenarios) == len(C022_SCENARIOS),
    "scenarios": pmu_scenarios,
  }
  report = {
    "schema": "cn_c022_equivalence_report/v1",
    "pass": baseline_equal and tile_pmu_compare["pass"] and len(errs) == 0,
    "baseline_equal": baseline_equal,
    "baseline_diffs": baseline_diffs,
    "baseline_reference_path": "hardware/coral_nexus/protocol/baseline_python.json",
    "scenarios": list(C022_SCENARIOS),
    "tile_pmu_equal": tile_pmu_compare["pass"],
    "tile_pmu_compare": tile_pmu_compare,
    "raw_digests": report_digests,
  }
  return report, errs


# ---------------------------------------------------------------------------
# 3. R25 live negative check recomputation from raw warm ablation capture
# ---------------------------------------------------------------------------


def _r25_exc_verdict(exc: BaseException) -> str:
  """Preserve Plan §9.3 structured verdicts (`input_error`, `FAIL`, `INCOMPLETE`) from R25 helpers."""
  for attr in ("verdict", "code"):
    val = getattr(exc, attr, None)
    if isinstance(val, str) and val in ("input_error", "FAIL", "INCOMPLETE"):
      return val
  if isinstance(exc, FileNotFoundError):
    return "INCOMPLETE"
  return "FAIL"


def _materialize_plain_capture_dir(src_pair: Path, dst_pair: Path) -> None:
  """Copy a raw pair into fresh writable dirs/files, decompressing `.jsonl.gz` to plain `.jsonl`."""
  for side in ("normal", "passive"):
    sdir = src_pair / side
    if sdir.is_symlink() or not sdir.is_dir():
      raise CaptureError("input_error", f"R25 {side} capture directory must be a real dir: {sdir}")
    ddir = dst_pair / side
    ddir.mkdir(parents=True, exist_ok=True)
    for dirpath, dirnames, filenames in os.walk(sdir):
      cur_src = Path(dirpath)
      rel_dir = cur_src.relative_to(sdir)
      cur_dst = ddir / rel_dir if rel_dir != Path(".") else ddir
      cur_dst.mkdir(parents=True, exist_ok=True)
      for dname in sorted(dirnames):
        sp_d = cur_src / dname
        if sp_d.is_symlink():
          raise CaptureError("input_error", f"R25 symlink directory forbidden: {side}/{rel_dir / dname}")
        (cur_dst / dname).mkdir(parents=True, exist_ok=True)
      for fname in sorted(filenames):
        fp = cur_src / fname
        if fp.is_symlink() or not fp.is_file():
          raise CaptureError("input_error", f"R25 non-regular file forbidden: {side}/{rel_dir / fname}")
        if fname.endswith(".jsonl.gz"):
          out_p = cur_dst / fname[:-3]
          with gzip.open(fp, "rb") as src_f, out_p.open("wb") as dst_f:
            shutil.copyfileobj(src_f, dst_f)
        else:
          out_p = cur_dst / fname
          with fp.open("rb") as src_f, out_p.open("wb") as dst_f:
            shutil.copyfileobj(src_f, dst_f)


def recompute_r25_negative_check(
  pair_dir: Path, *, instances: int = 3
) -> tuple[dict[str, Any], list[tuple[str, str]]]:
  """Recompute R25 warm-vs-measured ablation negative check strictly on true COMMIT-ACK main window."""
  errs: list[tuple[str, str]] = []
  passive = pair_dir / "passive"
  normal = pair_dir / "normal"
  if (
    pair_dir.is_symlink()
    or passive.is_symlink()
    or normal.is_symlink()
    or (passive / "boundary.json").is_symlink()
  ):
    return {}, [("input_error", f"R25 symlink forbidden in raw capture pair: {pair_dir.name}")]
  if not (passive.is_dir() and normal.is_dir() and (passive / "boundary.json").is_file()):
    return {}, [("INCOMPLETE", f"R25 missing raw capture pair: {pair_dir.name}")]
  edges_src, _ = resolve_stream_path(passive, "edges.jsonl")
  stall_src, _ = resolve_stream_path(passive / "probe", "stall_and_am.jsonl")
  if edges_src is None or stall_src is None:
    return {}, [("INCOMPLETE", "R25 missing edges.jsonl(.gz) or stall_and_am.jsonl(.gz)")]

  try:
    brep = replay_v4_boundary_windows(passive)
  except PermissionError:
    raise
  except Exception as exc:
    return {}, [(_r25_exc_verdict(exc), f"R25 boundary replay failed: {exc}")]
  waves = brep.get("wave_windows") or []
  if len(waves) < 2:
    return {}, [("FAIL", f"R25 warm ablation pair expected >=2 waves (prime+measured), got {len(waves)}")]
  hit_waves = [
    w for w in waves if isinstance(w.get("program"), Mapping) and w["program"].get("kind") == "hit"
  ]
  if not hit_waves:
    return {}, [("FAIL", "R25 warm ablation pair missing measured warm-hit wave")]

  m_win = (
    min(int(w["admission_edge"]) for w in hit_waves),
    max(int(w["final_l2_ack_edge"]) for w in hit_waves),
  )
  m_owners = {(int(w["ctx_slot"]), int(w["ctx_generation"])) for w in hit_waves}

  with tempfile.TemporaryDirectory(prefix="r25_recomp_") as td:
    tmp_pair = Path(td) / "pair"
    try:
      _materialize_plain_capture_dir(pair_dir, tmp_pair)
    except PermissionError:
      raise
    except CaptureError as exc:
      return {}, [(_r25_exc_verdict(exc), f"R25 capture materialization failed: {exc}")]
    edges_p = tmp_pair / "passive/edges.jsonl"
    orig_lines = edges_p.read_text(encoding="utf-8").splitlines(keepends=True)

    try:
      clean = check_row6_ablation_overlaps(
        tmp_pair, "both_double", n=instances, measured_window=m_win, measured_owners=m_owners
      )
    except PermissionError:
      raise
    except Exception as exc:
      return {}, [(_r25_exc_verdict(exc), f"R25 clean check_row6_ablation_overlaps failed: {exc}")]
    if int(clean.get("cross_LMD_edges", 0)) <= 0 or int(clean.get("prime_cross_LMD_edges", 0)) <= 0:
      errs.append(
        (
          "FAIL",
          f"R25 requires both measured and prime LMD > 0: "
          f"measured={clean.get('cross_LMD_edges')}, prime={clean.get('prime_cross_LMD_edges')}",
        )
      )

    def _mutate_edges(mode: str) -> int:
      cleared = 0
      out_lines: list[str] = [orig_lines[0]]
      sample_set = {int(e) for e in clean.get("sample_lmd_edges", ())}
      for ln in orig_lines[1:]:
        obj = json.loads(ln)
        if obj.get("trailer") is True or "edge" not in obj:
          out_lines.append(ln)
          continue
        e = int(obj["edge"])
        ow = obj.get("owner")
        in_meas = (
          m_win[0] <= e <= m_win[1]
          and isinstance(ow, Mapping)
          and (int(ow["ctx_slot"]), int(ow["ctx_generation"])) in m_owners
        )
        if mode == "zero_measured_D" and in_meas and obj.get("D"):
          obj["D"] = []
          cleared += 1
          out_lines.append(json.dumps(obj, separators=(",", ":")) + "\n")
        elif mode == "zero_prime_D" and (not in_meas) and obj.get("D"):
          obj["D"] = []
          cleared += 1
          out_lines.append(json.dumps(obj, separators=(",", ":")) + "\n")
        elif mode == "zero_measured_triple_M" and in_meas and e in sample_set and obj.get("compute"):
          obj["compute"] = []
          cleared += 1
          out_lines.append(json.dumps(obj, separators=(",", ":")) + "\n")
        else:
          out_lines.append(ln)
      edges_p.write_text("".join(out_lines), encoding="utf-8")
      return cleared

    # Negative 1: Zero measured D while prime LMD stays intact -> MUST FAIL!
    cleared_d = _mutate_edges("zero_measured_D")
    mut_verdict = "PASS"
    mut_detail = ""
    try:
      check_row6_ablation_overlaps(
        tmp_pair, "both_double", n=instances, measured_window=m_win, measured_owners=m_owners
      )
      errs.append(("FAIL", "R25 negative (zero measured D with prime intact) unexpectedly PASSED"))
    except ProfileVerifyError as exc:
      mut_verdict = exc.code
      mut_detail = exc.detail
      if exc.code != "FAIL" or "missing required measured" not in mut_detail:
        errs.append(("FAIL", f"R25 negative wrong verdict/detail: {exc.code}: {mut_detail}"))

    # Negative 2: Zero measured M on triple edges -> MUST FAIL!
    cleared_m = _mutate_edges("zero_measured_triple_M")
    mut_m_verdict = "PASS"
    try:
      check_row6_ablation_overlaps(
        tmp_pair, "both_double", n=instances, measured_window=m_win, measured_owners=m_owners
      )
      errs.append(("FAIL", "R25 negative (zero measured M with prime intact) unexpectedly PASSED"))
    except ProfileVerifyError as exc:
      mut_m_verdict = exc.code
      if exc.code != "FAIL":
        errs.append(("FAIL", f"R25 zero_measured_triple_M wrong verdict: {exc.code}"))

    # Positive control: Zero ONLY prime D -> MUST PASS with prime_cross_LMD_edges == 0!
    cleared_prime_d = _mutate_edges("zero_prime_D")
    prime_zero_ok = False
    try:
      pzero = check_row6_ablation_overlaps(
        tmp_pair, "both_double", n=instances, measured_window=m_win, measured_owners=m_owners
      )
      prime_zero_ok = (
        pzero.get("cross_LMD_edges") == clean.get("cross_LMD_edges")
        and pzero.get("prime_cross_LMD_edges") == 0
      )
      if not prime_zero_ok:
        errs.append(("FAIL", f"R25 zero_prime_D control unexpected counts: {pzero}"))
    except PermissionError:
      raise
    except Exception as exc:
      errs.append((_r25_exc_verdict(exc), f"R25 zero_prime_D control failed: {exc}"))

  doc: dict[str, Any] = {
    "schema": "cn_cu_v4_r25_negative_check/v1",
    "pass": len(errs) == 0,
    "pair_relpath": "profile/runs/ablation/both_double/warm/rep1",
    "window_basis": "boundary_commit_to_remote_ack",
    "instances": instances,
    "measured_owners": [list(o) for o in sorted(m_owners)],
    "measured_window": [m_win[0], m_win[1]],
    "clean_result": clean,
    "mutated_cleared_measured_D_rows": cleared_d,
    "mutated_verdict": mut_verdict,
    "mutated_detail": mut_detail,
    "mutated_cleared_measured_M_rows": cleared_m,
    "mutated_M_verdict": mut_m_verdict,
    "zero_prime_D_cleared_rows": cleared_prime_d,
    "zero_prime_D_control_pass": prime_zero_ok,
  }
  return doc, errs


# ---------------------------------------------------------------------------
# 4. W3 targeted mutant receipts & formal/v4_26_warm_reuse recomputation
# ---------------------------------------------------------------------------


def recompute_warm_reuse_audit(
  w3_raw_dir: Path, w3_junit_xml: Path
) -> tuple[dict[str, Any], list[tuple[str, str]]]:
  """Recompute `formal/v4_26_warm_reuse/audit.json` from raw W3 mutant receipts + W3 JUnit XML."""
  errs: list[tuple[str, str]] = []
  bounded: dict[str, Any] = {}
  w3_digests: dict[str, str] = {}

  for key, spec in W3_RECEIPT_CONTRACTS.items():
    rp = w3_raw_dir / spec["filename"]
    obj = _load_json(rp, f"formal/v4_26_warm_reuse/w3_raw/{spec['filename']}", errs)
    if obj is None:
      continue
    w3_digests[key] = sha256_file(rp)
    if obj.get("schema") != spec["schema"] or obj.get("green") != spec["green"]:
      errs.append(("FAIL", f"W3 raw receipt {spec['filename']} schema/green mismatch"))
    if spec["mode"] is not None and obj.get("mode") != spec["mode"]:
      errs.append(
        ("FAIL", f"W3 raw receipt {spec['filename']} mode {obj.get('mode')!r} != {spec['mode']!r}")
      )
    muts = obj.get("mutants")
    if not isinstance(muts, Mapping) or set(muts.keys()) != set(spec["mutants"].keys()):
      errs.append(("FAIL", f"W3 raw receipt {spec['filename']} mutant set mismatch"))
    else:
      for pname, want_tok in spec["mutants"].items():
        mrec = muts.get(pname)
        if not isinstance(mrec, Mapping):
          errs.append(("FAIL", f"W3 {spec['filename']} mutant {pname} malformed"))
          continue
        asrt = str(mrec.get("assertion", ""))
        lbl = str(mrec.get("label", ""))
        if not lbl.startswith("red-") or want_tok not in asrt:
          errs.append(("FAIL", f"W3 {spec['filename']} mutant {pname} did not hit {want_tok!r}: {mrec!r}"))
        if any(bad in asrt.lower() for bad in _FORBIDDEN_TIMEOUT_ONLY_TOKENS):
          errs.append(
            ("FAIL", f"W3 {spec['filename']} mutant {pname} contains timeout/infra error: {asrt!r}")
          )
    bounded[key] = obj

  w3_sha = ""
  if not w3_junit_xml.is_file():
    errs.append(("INCOMPLETE", "missing required W3 JUnit XML: gates/junit/baseline/w3_targeted_r3.xml"))
  else:
    w3_sha = sha256_file(w3_junit_xml)
    try:
      wp = parse_junit_xml_raw(w3_junit_xml)
      passed_ids = {c["id"] for c in wp["cases"] if c["status"] == "pass"}
      if wp["counts"]["fail"] > 0 or wp["counts"]["error"] > 0 or passed_ids != W3_EXPECTED_TESTS:
        errs.append(("FAIL", f"W3 JUnit XML did not pass all 4 expected tests: {wp['counts']}"))
    except (OSError, ET.ParseError, ValueError) as exc:
      errs.append(("FAIL", f"W3 JUnit XML malformed: {exc}"))

  r26_multi_ok = "last_use_multi" in bounded and "v4-26-drop-warm-phase-done-clear.patch" in (
    bounded["last_use_multi"].get("mutants") or {}
  )
  r26_n1_ok = "last_use_v4_n1" in bounded and "v4-26-drop-warm-phase-done-clear.patch" in (
    bounded["last_use_v4_n1"].get("mutants") or {}
  )
  r09_cnt = len((bounded.get("supply_arb") or {}).get("mutants") or {})

  audit: dict[str, Any] = {
    "schema": "cn_cu_v4_26_warm_reuse_formal_audit/v1",
    "pass": len(errs) == 0,
    "review_items": ["R09", "R26", "R27"],
    "leanhardware_boundary": {
      "whole_tile_temporal_classification": "BLOCKED",
      "bounded_verification_method": (
        "Standalone Verilator RTL testbenches (tb_cu_v4_last_use.sv in MULTI and V4_N1 modes, "
        "tb_cu_v4_last_use_endpoint.sv, and tb_cu_v4_supply_arb.sv) with live mutation-kill receipts "
        "(including R26 v4-26-drop-warm-phase-done-clear.patch)."
      ),
      "reason": (
        "Whole-tile stateful warm-slot reuse temporal liveness/safety across multi-generation "
        "cu_tile_issue + cu_endpoint + Core/MFE exceeds LeanHardware combinational/leaf SMT scope; "
        "marked BLOCKED per LeanHardware rules (no PROVED claim substituted)."
      ),
    },
    "r09_supply_arb_mutants_killed_count": r09_cnt,
    "r26_warm_slot_reuse_mutant_killed": bool(r26_multi_ok and r26_n1_ok),
    "w3_targeted_r3_junit_sha256": w3_sha,
    "w3_raw_receipt_sha256": w3_digests,
    "bounded_receipts": bounded,
  }
  return audit, errs


# ---------------------------------------------------------------------------
# 5. Dynamic final_dependency_map builder (fixes 20/23 and works for any batch)
# ---------------------------------------------------------------------------


def build_final_dependency_map(root: Path, *, coi_subdir: str = "coi_r3") -> dict[str, Any]:
  """Dynamically build `formal/final_dependency_map.json` strictly from actual files inside `root`."""
  builds: dict[str, Any] = {}
  mat_sha = ""
  tree_dig = ""
  for tgt in SYNC_BUILD_TARGETS:
    bdir = root / f"v4_25/builds_sync/{tgt}"
    meta_p = bdir / "build_meta.json"
    mat_p = bdir / "work/materialize_manifest.json"
    lib_p = bdir / "libcn_cosim.so"
    lsha_p = bdir / "library.sha256"
    if not (meta_p.is_file() and mat_p.is_file()):
      raise FileNotFoundError(f"missing builds_sync metadata for {tgt}: {bdir}")
    meta = json.loads(meta_p.read_text(encoding="utf-8"))
    mat = json.loads(mat_p.read_text(encoding="utf-8"))
    lib_sha = (
      sha256_file(lib_p)
      if lib_p.is_file()
      else (
        lsha_p.read_text(encoding="utf-8").strip().split()[0]
        if lsha_p.is_file()
        else str(meta["library_sha256"])
      )
    )
    if lib_sha != str(meta.get("library_sha256", "")):
      raise ValueError(f"builds_sync/{tgt}: library sha256 {lib_sha} != build_meta.json")
    if lsha_p.is_file() and lsha_p.read_text(encoding="utf-8").strip().split()[0] != lib_sha:
      raise ValueError(f"builds_sync/{tgt}: library.sha256 disagrees with library sha256")
    m_sha = sha256_file(mat_p)
    w_dig = str(mat["work_tree_digest"])
    mat_sha = mat_sha or m_sha
    tree_dig = tree_dig or w_dig
    builds[tgt] = {
      "build_meta_sha256": sha256_file(meta_p),
      "library_sha256": lib_sha,
      "materialize_manifest_sha256": m_sha,
      "work_tree_digest": w_dig,
    }

  coi_map: dict[str, Any] = {}
  for key, fname in (
    ("v4_n1", "v4_n1_coi_report.json"),
    ("v4_n4", "v4_n4_coi_report.json"),
    ("v4_n1_mut", "v4_n1_mutant_coi_report.json"),
  ):
    cp = root / f"formal/{coi_subdir}/{fname}"
    cobj = json.loads(cp.read_text(encoding="utf-8"))
    coi_map[key] = {
      "classification": cobj["classification"],
      "pass": cobj["pass"],
      "report_sha256": sha256_file(cp),
      "source_binding": cobj["source_binding"],
    }

  r25_p = root / "v4_25/receipt.json"
  r26_p = root / "v4_26/profile/receipt.json"
  r25_doc = json.loads(r25_p.read_text(encoding="utf-8"))
  r26_doc = json.loads(r26_p.read_text(encoding="utf-8"))

  neg_p = root / "gates/negative_mutation_gate.json"
  neg_doc = json.loads(neg_p.read_text(encoding="utf-8"))
  neg_rej = int(neg_doc["rejected_cases"])
  neg_tot = int(neg_doc["total_cases"])
  neg_bb = neg_doc.get("batch_binding") if isinstance(neg_doc.get("batch_binding"), Mapping) else {}
  neg_batch_mode = str(neg_bb.get("batch_mode", ""))
  neg_official = neg_batch_mode == BATCH_MODE_OFFICIAL and neg_bb.get("official_delivery_eligible") is True

  v25_counts = r25_doc.get("counts", {})
  v25_total_rows = (
    int(v25_counts.get("five_examples_15_pairs", 0))
    + int(v25_counts.get("five_examples_slot_swap_controls", 0))
    + int(v25_counts.get("architecture_and_at_rows", 0))
    + int(v25_counts.get("legacy_regression_rows", 0))
  )
  v26_counts = r26_doc.get("counts", {})
  v26_total_pairs = int(v26_counts.get("measurement_pairs_total", 0)) + int(
    v26_counts.get("peak_pairs_total", 0)
  )
  v26_pass_pairs = int(v26_counts.get("measurement_pairs_pass", 0)) + int(
    v26_counts.get("peak_pairs_pass", 0)
  )

  gate_files = {
    "sources_verify_sha256": "gates/sources_verify/sources_report.json",
    "gate_g1_sha256": "gates/gate_g1/g1_gate_report.json",
    "gate_g1_cu_sha256": "gates/gate_g1_cu/g1_gate_report.json",
    "c022_equivalence_sha256": "gates/c022_equivalence/report.json",
    "junit_reconciliation_sha256": "gates/junit_reconciliation.json",
    "junit_live_identity_sha256": "gates/junit/live_rerun/identity_manifest.json",
    "negative_mutation_gate_sha256": "gates/negative_mutation_gate.json",
    "r25_negative_check_sha256": "gates/r25_negative_check.json",
    "v4_24_formal_audit_sha256": "formal/v4_24/audit.json",
    "v4_26_warm_reuse_audit_sha256": "formal/v4_26_warm_reuse/audit.json",
    "w3_targeted_junit_sha256": "gates/junit/baseline/w3_targeted_r3.xml",
  }
  gates_digests = {k: sha256_file(root / rel) for k, rel in gate_files.items()}

  return {
    "schema": "cn_cu_v4_final_dependency_map/v1",
    "pass": True,
    "coi_subdir": coi_subdir,
    "synchronized_batch": {
      "materialize_manifest_sha256": mat_sha,
      "work_tree_digest": tree_dig,
      "builds": builds,
    },
    "coi": coi_map,
    "downstream_receipts": {
      "v4_25": {
        "receipt_sha256": sha256_file(r25_p),
        "verdict": r25_doc.get("verdict"),
        "counts": v25_counts,
      },
      "v4_26": {
        "receipt_sha256": sha256_file(r26_p),
        "verdict": r26_doc.get("verdict"),
        "counts": v26_counts,
      },
    },
    "gates": gates_digests,
    "negative_mutation_gate_batch_mode": neg_batch_mode,
    "official_delivery_eligible": neg_official,
    "negative_mutation_gate_counts": {"rejected": neg_rej, "total": neg_tot},
    "card_dependency_closure": {
      "V4-01..V4-07": (
        "Frozen schema/contract/ABI/compiler/package foundation verified by G1 + G1 --scope cu + contracts"
      ),
      "V4-08..V4-16": (
        f"Synchronized RTL/C-ABI/probes verified by builds_sync + {coi_subdir} + w3_targeted + "
        "cu + cu_v4_rtl_container + 47/47 live rerun IDs"
      ),
      "V4-17..V4-23": (
        f"5 formal examples + pipeline/profile harnesses verified by V4-25 "
        f"({v25_total_rows}/{v25_total_rows} PASS)"
      ),
      "V4-24": (
        "3-layer LeanHardware leaf proof (PROVED, unchanged leaf reused with source provenance) + "
        "elaborated COI (VERIFIED_ELABORATED_COI) + R09/R26 mutant kills + BLOCKED whole-tile temporal"
      ),
      "V4-25": (
        f"V4-25 {v25_total_rows}/{v25_total_rows} PASS + {neg_rej}/{neg_tot} live negative rejections"
        if neg_official
        else f"V4-25 {v25_total_rows}/{v25_total_rows} PASS + {neg_rej}/{neg_tot} "
        "narrow-test negative rejections (NON-OFFICIAL)"
      ),
      "V4-26": (
        f"V4-26 {v26_pass_pairs}/{v26_total_pairs} PASS (facts_only, e3=NOT_EVALUATED, D suspended) + "
        "R25 warm-vs-measured negative rejection"
      ),
      "V4-27": (
        "Self-contained archive + pure-offline recomputation hard gate (no trust of pass:true)"
        if neg_official
        else "NARROW_TEST_NON_OFFICIAL staging check only (not eligible for official V4-27 delivery)"
      ),
      "V4-28": "READY_FOR_USER_TRACE_REVIEW (awaiting human trace review signoff; never self-signed)",
    },
  }


# ---------------------------------------------------------------------------
# 6. Authoritative hard-gate verifiers (all mandatory, non-optional)
# ---------------------------------------------------------------------------


def verify_v4_24_formal(
  root: Path, *, snapshot_root: Path | None = None
) -> tuple[dict[str, Any], list[tuple[str, str]]]:
  """Deep-verify V4-24 LeanHardware leaf cold replay, audit, axioms, 6 RTL & 3 spec mutants & BLOCKED L3."""
  errs: list[tuple[str, str]] = []
  snap = snapshot_root if snapshot_root is not None else (root / "tools/repo_snapshot")

  aud = _load_json(root / "formal/v4_24/audit.json", "formal/v4_24/audit.json", errs)
  cres = _load_json(
    root / "formal/v4_24/leaf_green_cold_result.json", "formal/v4_24/leaf_green_cold_result.json", errs
  )
  caud = _load_json(
    root / "formal/v4_24/leaf_green_cold_audit.json", "formal/v4_24/leaf_green_cold_audit.json", errs
  )
  cbld = _load_json(
    root / "formal/v4_24/leaf_green_cold_build.json", "formal/v4_24/leaf_green_cold_build.json", errs
  )
  cprf = _load_json(
    root / "formal/v4_24/leaf_green_cold_proof.json", "formal/v4_24/leaf_green_cold_proof.json", errs
  )
  if aud is None:
    return {}, errs

  if aud.get("schema") != "cn_v4_formal_audit/v1" or aud.get("card_id") != "V4-24":
    errs.append(
      ("FAIL", f"formal/v4_24/audit.json invalid schema/card_id: {aud.get('schema')}/{aud.get('card_id')}")
    )

  layers = aud.get("layers")
  if not isinstance(layers, Mapping) or set(layers.keys()) != {"layer1", "layer2", "layer3"}:
    errs.append(("FAIL", "formal/v4_24/audit.json layers must be strictly {layer1, layer2, layer3}"))
    return {}, errs
  l1 = layers.get("layer1") or {}
  l2 = layers.get("layer2") or {}
  l3 = layers.get("layer3") or {}
  if not isinstance(l1, Mapping) or not isinstance(l2, Mapping) or not isinstance(l3, Mapping):
    errs.append(("FAIL", "formal/v4_24/audit.json malformed layer1/2/3"))
    return {}, errs

  # Layer 1 & Layer 3 strict classifications (never promote whole-tile BLOCKED!)
  if l1.get("classification") != "PROVED" or l1.get("cold_replay_proved") is not True:
    errs.append(("FAIL", f"formal/v4_24 layer1 not PROVED+cold_replay_proved: {l1.get('classification')}"))
  if l1.get("scope") != "cu_v4_supply_arb_gate" or l1.get("target_id") != "V4-24a_supply_arb_gate":
    errs.append(
      ("FAIL", f"formal/v4_24 layer1 scope/target_id mismatch: {l1.get('scope')}/{l1.get('target_id')}")
    )
  if l2.get("classification") != "PROVED_PROTOCOL_SPEC" or l2.get("sorry_free") is not True:
    errs.append(("FAIL", f"formal/v4_24 layer2 must be PROVED_PROTOCOL_SPEC + sorry_free: {l2}"))
  if l3.get("classification") != "BLOCKED" or not l3.get("reason") or not l3.get("bounded_verification"):
    errs.append(("FAIL", f"formal/v4_24 layer3 must remain BLOCKED with reason/bounded_verification: {l3}"))

  # Historical unchanged leaf reuse: verify EVERY source file hash matches tools/repo_snapshot/
  for lbl, path_val, want_sha in (
    ("layer1.rtl", l1.get("rtl_path"), l1.get("rtl_sha256")),
    ("layer1.spec", l1.get("spec_path"), l1.get("spec_sha256")),
    ("layer1.rewrite", l1.get("rewrite_path"), l1.get("rewrite_sha256")),
    ("layer2.lean", l2.get("lean_path"), l2.get("lean_sha256")),
  ):
    if not isinstance(path_val, str) or not _is_hex64(want_sha):
      errs.append(("FAIL", f"formal/v4_24 {lbl} missing valid path/sha256"))
      continue
    sp = snap / path_val
    if sp.is_symlink():
      errs.append(
        (
          "input_error",
          f"symlink forbidden in snapshot for formal/v4_24 {lbl}: tools/repo_snapshot/{path_val}",
        )
      )
    elif not sp.is_file():
      errs.append(
        ("INCOMPLETE", f"missing snapshot source for formal/v4_24 {lbl}: tools/repo_snapshot/{path_val}")
      )
    elif sha256_file(sp) != want_sha:
      errs.append(
        (
          "FAIL",
          f"formal/v4_24 {lbl} source changed vs snapshot ({sha256_file(sp)} != {want_sha}); "
          "leaf proof invalid",
        )
      )

  # Strict leaf_green_cold_result.json verification (rejects {}, ok:false+status:PASS, custom axioms)
  green_sm: Mapping[str, Any] = {}
  green_axioms: Mapping[str, Any] = {}
  green_thm_sha = ""
  if cres is not None:
    if cres.get("ok") is not True or cres.get("clean_rebuild") is not True:
      errs.append(
        ("FAIL", f"leaf_green_cold_result.json requires ok=True & clean_rebuild=True: {cres.get('ok')}")
      )
    if cres.get("theorem_name") != "frozen_refinement" or not _is_hex64(cres.get("theorem_type_sha256")):
      errs.append(("FAIL", "leaf_green_cold_result.json missing valid theorem_name/theorem_type_sha256"))
    else:
      green_thm_sha = str(cres["theorem_type_sha256"])
    if (
      cres.get("kernel_only") is not True
      or cres.get("module_checks") is not True
      or cres.get("semantic_coverage") != "full"
    ):
      errs.append(
        ("FAIL", "leaf_green_cold_result.json failed kernel_only/module_checks/semantic_coverage")
      )
    for empty_k in ("unexpected_axioms", "native_lrat", "native_override_hijacks"):
      if cres.get(empty_k) != []:
        errs.append(
          ("FAIL", f"leaf_green_cold_result.json {empty_k} must be [], got {cres.get(empty_k)!r}")
        )
    axioms = cres.get("axioms")
    if (
      not isinstance(axioms, Mapping)
      or "frozen_refinement" not in axioms
      or "imported_checks" not in axioms
    ):
      errs.append(("FAIL", "leaf_green_cold_result.json missing required axioms map"))
    else:
      green_axioms = axioms
      for thm, ax_list in axioms.items():
        if not isinstance(ax_list, list) or not all(
          isinstance(a, str) and a in STANDARD_LEAN_AXIOMS for a in ax_list
        ):
          errs.append(("FAIL", f"leaf_green_cold_result.json non-standard axiom on {thm}: {ax_list!r}"))
    sm = cres.get("source_manifest")
    if not isinstance(sm, Mapping) or not sm:
      errs.append(("FAIL", "leaf_green_cold_result.json missing non-empty source_manifest"))
    else:
      green_sm = sm
      for req_k in (
        "candidate.v",
        "FrozenSpec.lean",
        "Rewrite.lean",
        "Imported.lean",
        "FrozenRefinement.lean",
        "FrozenContract.lean",
        "lean-toolchain",
        "lakefile.toml",
        "proof.term",
        "iface.json",
        "contract.json",
        "import-report.json",
      ):
        if not _is_hex64(sm.get(req_k)):
          errs.append(
            ("FAIL", f"leaf_green_cold_result.json source_manifest missing valid sha256 for {req_k}")
          )
      if sm.get("candidate.v") != l1.get("rtl_sha256"):
        errs.append(("FAIL", "leaf_green_cold_result.json candidate.v != audit.json layer1 rtl_sha256"))
      if sm.get("FrozenSpec.lean") != l1.get("spec_sha256"):
        errs.append(
          ("FAIL", "leaf_green_cold_result.json FrozenSpec.lean != audit.json layer1 spec_sha256")
        )
      if sm.get("Rewrite.lean") != l1.get("rewrite_sha256"):
        errs.append(
          ("FAIL", "leaf_green_cold_result.json Rewrite.lean != audit.json layer1 rewrite_sha256")
        )
      if (
        not _is_hex64(cres.get("final_impl_sha256"))
        or cres.get("final_impl_sha256") != cres.get("impl_sha256")
        or cres.get("final_impl_sha256") != sm.get("Imported.lean")
      ):
        errs.append(("FAIL", "leaf_green_cold_result.json final_impl_sha256/impl_sha256 != Imported.lean"))
      if not _is_hex64(cres.get("proof_source_sha256")) or not _is_hex64(cres.get("olean_sha256")):
        errs.append(("FAIL", "leaf_green_cold_result.json missing valid proof_source_sha256/olean_sha256"))

  # Strict leaf_green_cold_audit.json / build.json / proof.json checks (rejects {}!)
  for lbl, obj, req_arg in (
    ("leaf_green_cold_audit.json", caud, "FrozenAudit.lean"),
    ("leaf_green_cold_build.json", cbld, "FrozenRefinement"),
    ("leaf_green_cold_proof.json", cprf, "FrozenProof.lean"),
  ):
    if obj is None:
      continue
    argv = obj.get("argv")
    if (
      obj.get("ok") is not True
      or obj.get("exit_code") != 0
      or not isinstance(argv, list)
      or req_arg not in argv
      or not _is_hex64(obj.get("log_sha256"))
      or not isinstance(obj.get("isolation"), str)
      or "offline" not in obj["isolation"].lower()
    ):
      errs.append(("FAIL", f"formal/v4_24/{lbl} failed strict cold-step contract"))
  if caud is not None:
    tail = caud.get("tail")
    if not isinstance(tail, str) or not tail.strip():
      errs.append(("FAIL", "formal/v4_24/leaf_green_cold_audit.json missing non-empty axiom tail"))
    else:
      parsed_ax = _parse_axiom_lines(tail)
      if "frozen_refinement" not in parsed_ax:
        errs.append(("FAIL", "leaf_green_cold_audit.json tail missing 'frozen_refinement' axioms line"))
      for thm, want_ax in green_axioms.items():
        if parsed_ax.get(thm) != want_ax:
          errs.append(("FAIL", f"leaf_green_cold_audit.json tail axioms mismatch for {thm}"))

  # Mandatory Layer 2 axioms log
  l2_log = root / "formal/v4_24/layer2.log"
  if not l2_log.is_file():
    errs.append(("INCOMPLETE", "missing required archive member: formal/v4_24/layer2.log"))
  else:
    l2_ax = _parse_axiom_lines(l2_log.read_text(encoding="utf-8"))
    if "V4SupplyArb.bounded_starvation_freedom_8" not in l2_ax:
      errs.append(
        ("FAIL", "formal/v4_24/layer2.log missing V4SupplyArb.bounded_starvation_freedom_8 axioms")
      )
    for thm, ax_list in l2_ax.items():
      if not all(a in STANDARD_LEAN_AXIOMS for a in ax_list):
        errs.append(("FAIL", f"formal/v4_24/layer2.log non-standard axiom on {thm}: {ax_list!r}"))

  # Strict 6 RTL mutant kill checks (rejects {}, ok:True, timeout-only, wrong candidate/spec)
  l1_muts = l1.get("mutants")
  l1_mut_by_name: dict[str, Mapping[str, Any]] = {}
  if not isinstance(l1_muts, list) or len(l1_muts) != len(V4_24_LAYER1_MUTANTS):
    errs.append(("FAIL", "formal/v4_24 layer1 mutants list must contain exact 6 RTL mutants"))
  else:
    for m in l1_muts:
      if isinstance(m, Mapping) and isinstance(m.get("name"), str):
        l1_mut_by_name[m["name"]] = m
    if set(l1_mut_by_name.keys()) != set(V4_24_LAYER1_MUTANTS):
      errs.append(("FAIL", f"formal/v4_24 layer1 mutant names mismatch: {sorted(l1_mut_by_name)}"))
  if l1.get("mutants_total") != 6 or l1.get("mutants_killed") != 6:
    errs.append(("FAIL", "formal/v4_24 layer1 mutants_killed/total != 6/6"))

  rtl_killed_ok = 0
  for mname in V4_24_LAYER1_MUTANTS:
    mp = root / f"formal/v4_24/mutants_rtl/{mname}_result.json"
    mobj = _load_json(mp, f"formal/v4_24/mutants_rtl/{mname}_result.json", errs)
    if mobj is None:
      continue
    amut = l1_mut_by_name.get(mname, {})
    msha = amut.get("mutant_sha256")
    if amut.get("import_pass") is not True or amut.get("killed") is not True or not _is_hex64(msha):
      errs.append(("FAIL", f"formal/v4_24 audit.json invalid mutant record for {mname}"))
    m_sm = mobj.get("source_manifest")
    m_cmd = mobj.get("command")
    m_tail = mobj.get("tail")
    ok_mut = True
    if mobj.get("ok") is not False or mobj.get("clean_rebuild") is not True:
      errs.append(("FAIL", f"RTL mutant {mname} must have ok=False and clean_rebuild=True"))
      ok_mut = False
    if mobj.get("theorem_name") != "frozen_refinement" or (
      green_thm_sha and mobj.get("theorem_type_sha256") != green_thm_sha
    ):
      errs.append(("FAIL", f"RTL mutant {mname} theorem_name/theorem_type_sha256 mismatch"))
      ok_mut = False
    if mobj.get("failure_stage") not in ("rewrite", "proof"):
      errs.append(("FAIL", f"RTL mutant {mname} invalid failure_stage={mobj.get('failure_stage')!r}"))
      ok_mut = False
    if (
      not isinstance(m_cmd, Mapping)
      or m_cmd.get("ok") is not False
      or not isinstance(m_cmd.get("exit_code"), int)
      or int(m_cmd["exit_code"]) == 0
      or not _is_hex64(m_cmd.get("log_sha256"))
    ):
      errs.append(("FAIL", f"RTL mutant {mname} missing failed command receipt/log_sha256"))
      ok_mut = False
    if not isinstance(m_sm, Mapping):
      errs.append(("FAIL", f"RTL mutant {mname} missing source_manifest"))
      ok_mut = False
    else:
      if not _is_hex64(m_sm.get("candidate.v")) or m_sm.get("candidate.v") == l1.get("rtl_sha256"):
        errs.append(("FAIL", f"RTL mutant {mname} candidate.v missing or identical to unmutated RTL"))
        ok_mut = False
      if _is_hex64(msha) and m_sm.get("candidate.v") != msha:
        errs.append(("FAIL", f"RTL mutant {mname} candidate.v != audit mutant_sha256"))
        ok_mut = False
      if m_sm.get("FrozenSpec.lean") != l1.get("spec_sha256") or m_sm.get("Rewrite.lean") != l1.get(
        "rewrite_sha256"
      ):
        errs.append(("FAIL", f"RTL mutant {mname} FrozenSpec/Rewrite drifted from green proof"))
        ok_mut = False
      if green_sm and (
        not _is_hex64(m_sm.get("Imported.lean"))
        or m_sm.get("Imported.lean") == green_sm.get("Imported.lean")
      ):
        errs.append(("FAIL", f"RTL mutant {mname} did not produce a distinct imported model"))
        ok_mut = False
    if not isinstance(m_tail, str) or not m_tail.strip():
      errs.append(("FAIL", f"RTL mutant {mname} missing non-empty failure tail"))
      ok_mut = False
    else:
      has_proof_kill = any(tok in m_tail for tok in _LEAN_PROOF_KILL_TOKENS)
      if not has_proof_kill or any(bad in m_tail.lower() for bad in _FORBIDDEN_TIMEOUT_ONLY_TOKENS):
        errs.append(
          ("FAIL", f"RTL mutant {mname} tail lacks genuine Lean proof failure (or has infra timeout)")
        )
        ok_mut = False
    if ok_mut:
      rtl_killed_ok += 1

  # Strict 3 spec mutant kill logs (rejects empty logs, "unexpected timeout", missing Lean error!)
  l2_muts = l2.get("mutants")
  l2_mut_names = (
    {m.get("name") for m in l2_muts if isinstance(m, Mapping)} if isinstance(l2_muts, list) else set()
  )
  if (
    l2_mut_names != set(V4_24_LAYER2_MUTANTS)
    or l2.get("mutants_total") != 3
    or l2.get("mutants_killed") != 3
  ):
    errs.append(("FAIL", f"formal/v4_24 layer2 mutants mismatch: {sorted(str(x) for x in l2_mut_names)}"))
  spec_killed_ok = 0
  for sname in V4_24_LAYER2_MUTANTS:
    sp = root / f"formal/v4_24/mutants_spec/{sname}.log"
    if not sp.is_file():
      errs.append(("INCOMPLETE", f"missing required archive member: formal/v4_24/mutants_spec/{sname}.log"))
      continue
    stext = sp.read_text(encoding="utf-8")
    if not stext.strip():
      errs.append(("FAIL", f"formal/v4_24 empty spec mutant log: {sname}.log"))
      continue
    low = stext.lower()
    if any(bad in low for bad in _FORBIDDEN_TIMEOUT_ONLY_TOKENS):
      errs.append(
        ("FAIL", f"formal/v4_24 spec mutant log {sname}.log indicates timeout/infra failure, not kill")
      )
      continue
    err_hits = [m for m in _RE_SPEC_ERR_LINE.finditer(stext) if m.group(1) == f"{sname}.lean"]
    has_proof_kill = any(tok in stext for tok in _LEAN_PROOF_KILL_TOKENS)
    if not err_hits or not has_proof_kill:
      errs.append(
        ("FAIL", f"formal/v4_24 spec mutant log {sname}.log lacks genuine Lean proof-kill diagnostic")
      )
      continue
    spec_killed_ok += 1

  return {
    "layer1": l1.get("classification"),
    "layer1_cold_replay_proved": l1.get("cold_replay_proved"),
    "layer2": l2.get("classification"),
    "layer3": l3.get("classification"),
    "rtl_mutants_killed": rtl_killed_ok,
    "spec_mutants_killed": spec_killed_ok,
  }, errs


def _detect_coi_subdir(root: Path) -> str:
  dag_p = root / "formal/final_dependency_map.json"
  if dag_p.is_file():
    try:
      doc = json.loads(dag_p.read_text(encoding="utf-8"))
      cs = doc.get("coi_subdir")
      if (
        isinstance(cs, str) and re.fullmatch(r"coi_[A-Za-z0-9_-]+", cs) and (root / "formal" / cs).is_dir()
      ):
        return cs
    except (OSError, ValueError):
      pass
  formal_dir = root / "formal"
  if formal_dir.is_dir():
    cands = sorted(p.name for p in formal_dir.iterdir() if p.is_dir() and p.name.startswith("coi_"))
    if cands:
      return cands[-1]
  return "coi_r3"


def verify_coi_reports(root: Path) -> tuple[str, dict[str, Any], list[tuple[str, str]]]:
  """Verify elaborated COI reports against BOTH tools/repo_snapshot/ AND v4_25/builds_sync/."""
  errs: list[tuple[str, str]] = []
  coi_sub = _detect_coi_subdir(root)
  batch_mat_sha, batch_tree_dig, _ = _read_batch_materialization(root, errs)

  snap_top_p = root / "tools/repo_snapshot/hardware/coral_nexus/rtl/top/coral_tile_scalar_top.sv"
  snap_prb_p = root / "tools/repo_snapshot/hardware/coral_nexus/rtl/top/cu_probe_inc.svh"
  snap_top_sha = sha256_file(snap_top_p) if snap_top_p.is_file() else None
  snap_prb_sha = sha256_file(snap_prb_p) if snap_prb_p.is_file() else None
  if snap_top_sha is None:
    errs.append(
      (
        "INCOMPLETE",
        "missing snapshot source: "
        "tools/repo_snapshot/hardware/coral_nexus/rtl/top/coral_tile_scalar_top.sv",
      )
    )
  if snap_prb_sha is None:
    errs.append(
      (
        "INCOMPLETE",
        "missing snapshot source: tools/repo_snapshot/hardware/coral_nexus/rtl/top/cu_probe_inc.svh",
      )
    )

  coi_sum: dict[str, Any] = {}
  ast_by_name: dict[str, str] = {}
  bindings: list[Mapping[str, Any]] = []
  for stem, want_cls, want_pass, want_inst, want_mut in (
    ("v4_n1_coi_report", "VERIFIED_ELABORATED_COI", True, 1, False),
    ("v4_n4_coi_report", "VERIFIED_ELABORATED_COI", True, 4, False),
    ("v4_n1_mutant_coi_report", "COI_VIOLATION", False, 1, True),
  ):
    rel = f"formal/{coi_sub}/{stem}.json"
    obj = _load_json(root / rel, rel, errs)
    if obj is None:
      continue
    if (
      obj.get("classification") != want_cls
      or obj.get("pass") is not want_pass
      or obj.get("verilator_elaborated") is not True
      or obj.get("mutate_fanout") is not want_mut
      or obj.get("instances") != want_inst
      or obj.get("top_module") != "coral_tile_scalar_top"
      or not _is_hex64(obj.get("ast_sha256"))
    ):
      errs.append(("FAIL", f"{rel}: invalid COI classification/elaboration/instances/ast_sha256"))
    else:
      ast_by_name[stem] = str(obj["ast_sha256"])

    if (
      int(obj.get("probe_seed_count", 0)) <= 0
      or int(obj.get("v4_probe_wire_count", 0)) <= 0
      or int(obj.get("probe_pack_instance_count", 0)) <= 0
    ):
      errs.append(("FAIL", f"{rel}: empty probe seed/wire/pack counts"))

    viols = obj.get("violations")
    if not want_mut:
      if obj.get("violation_count") != 0 or viols != []:
        errs.append(("FAIL", f"{rel}: positive COI report has violations={obj.get('violation_count')}"))
    else:
      if not isinstance(viols, list) or len(viols) < 1 or int(obj.get("violation_count", 0)) != len(viols):
        errs.append(("FAIL", f"{rel}: mutant COI report must contain >=1 structured violation"))
      else:
        v0 = viols[0]
        vpath = v0.get("path") if isinstance(v0, Mapping) else None
        if (
          not isinstance(v0, Mapping)
          or v0.get("kind") not in ("PRIMARY_OUTPUT_LEAK", "SUBMODULE_INPUT_LEAK", "FUNCTIONAL_NET_LEAK")
          or not v0.get("target")
          or not isinstance(vpath, list)
          or not vpath
          or "PROBE_SEED" not in str(vpath[0])
        ):
          errs.append(("FAIL", f"{rel}: mutant COI violation lacks valid leak kind/target/PROBE_SEED path"))

    sbind = obj.get("source_binding")
    if not isinstance(sbind, Mapping):
      errs.append(("FAIL", f"{rel}: missing required source_binding"))
    else:
      bindings.append(sbind)
      for bk in (
        "work_tree_digest",
        "materialize_manifest_sha256",
        "coral_tile_scalar_top_sha256",
        "cu_probe_inc_sha256",
      ):
        if not _is_hex64(sbind.get(bk)):
          errs.append(("FAIL", f"{rel}: source_binding missing valid {bk}"))
      if batch_tree_dig and sbind.get("work_tree_digest") != batch_tree_dig:
        errs.append(("FAIL", f"{rel}: source_binding work_tree_digest != batch {batch_tree_dig}"))
      if batch_mat_sha and sbind.get("materialize_manifest_sha256") != batch_mat_sha:
        errs.append(("FAIL", f"{rel}: source_binding materialize_manifest_sha256 != batch {batch_mat_sha}"))
      if snap_top_sha and sbind.get("coral_tile_scalar_top_sha256") != snap_top_sha:
        errs.append(("FAIL", f"{rel}: coral_tile_scalar_top_sha256 != tools/repo_snapshot"))
      if snap_prb_sha and sbind.get("cu_probe_inc_sha256") != snap_prb_sha:
        errs.append(("FAIL", f"{rel}: cu_probe_inc_sha256 != tools/repo_snapshot"))

    coi_sum[stem] = {
      "classification": obj.get("classification"),
      "pass": obj.get("pass"),
      "ast_sha256": obj.get("ast_sha256"),
      "source_tree_digest": sbind.get("work_tree_digest") if isinstance(sbind, Mapping) else None,
    }

  if "v4_n1_coi_report" in ast_by_name and "v4_n1_mutant_coi_report" in ast_by_name:
    if ast_by_name["v4_n1_coi_report"] == ast_by_name["v4_n1_mutant_coi_report"]:
      errs.append(("FAIL", "COI mutant ast_sha256 identical to clean v4_n1 ast_sha256"))
  if len(bindings) > 1 and any(b != bindings[0] for b in bindings[1:]):
    errs.append(("FAIL", "COI source_binding differs across v4_n1 / v4_n4 / v4_n1_mutant reports"))

  return coi_sub, coi_sum, errs


def verify_warm_reuse_and_w3(root: Path) -> tuple[dict[str, Any], list[tuple[str, str]]]:
  """Verify `formal/v4_26_warm_reuse/audit.json` by recomputing from raw W3 mutant receipts & XML."""
  errs: list[tuple[str, str]] = []
  stored = _load_json(
    root / "formal/v4_26_warm_reuse/audit.json", "formal/v4_26_warm_reuse/audit.json", errs
  )
  w3_dir = root / "formal/v4_26_warm_reuse/w3_raw"
  w3_xml = root / "gates/junit/baseline/w3_targeted_r3.xml"
  recomp, r_errs = recompute_warm_reuse_audit(w3_dir, w3_xml)
  errs.extend(r_errs)

  # Cross-check W3 materialize_manifest lock/sources/overlay/patches against synchronized batch
  _, _, batch_mat = _read_batch_materialization(root, errs)
  w3_mat = _load_json(
    w3_dir / "materialize_manifest.json", "formal/v4_26_warm_reuse/w3_raw/materialize_manifest.json", errs
  )
  if batch_mat is not None and w3_mat is not None:
    for mk in ("lock", "sources", "overlay_applied", "patches_applied"):
      if w3_mat.get(mk) != batch_mat.get(mk):
        errs.append(("FAIL", f"W3 materialize_manifest.{mk} differs from v4_25/builds_sync"))

  if stored is not None:
    if stored.get("schema") != "cn_cu_v4_26_warm_reuse_formal_audit/v1" or stored.get("pass") is not True:
      errs.append(("FAIL", "formal/v4_26_warm_reuse/audit.json invalid schema or pass != True"))
    lhb = stored.get("leanhardware_boundary")
    if not isinstance(lhb, Mapping) or lhb.get("whole_tile_temporal_classification") != "BLOCKED":
      errs.append(
        ("FAIL", "formal/v4_26_warm_reuse/audit.json whole_tile_temporal_classification must be BLOCKED")
      )
    if (
      stored.get("r26_warm_slot_reuse_mutant_killed") is not True
      or stored.get("r09_supply_arb_mutants_killed_count") != 6
    ):
      errs.append(("FAIL", "formal/v4_26_warm_reuse/audit.json R26/R09 mutant kill flags invalid"))
    if not any(v == "INCOMPLETE" for v, _ in r_errs):
      if stored.get("w3_targeted_r3_junit_sha256") != recomp.get("w3_targeted_r3_junit_sha256"):
        errs.append(("FAIL", "formal/v4_26_warm_reuse/audit.json w3_targeted_r3_junit_sha256 mismatch"))
      if stored.get("bounded_receipts") != recomp.get("bounded_receipts"):
        errs.append(
          ("FAIL", "formal/v4_26_warm_reuse/audit.json bounded_receipts differs from raw W3 receipts")
        )

  return {
    "pass": len(errs) == 0,
    "whole_tile_temporal_classification": (
      (stored.get("leanhardware_boundary") or {}).get("whole_tile_temporal_classification")
      if isinstance(stored, Mapping)
      else None
    ),
    "r09_supply_arb_mutants_killed_count": recomp.get("r09_supply_arb_mutants_killed_count"),
    "r26_warm_slot_reuse_mutant_killed": recomp.get("r26_warm_slot_reuse_mutant_killed"),
  }, errs


def verify_junit_gate(root: Path) -> tuple[dict[str, Any], list[tuple[str, str]]]:
  """Recompute 6+3 raw JUnit XMLs and verify live commands, exit codes, logs, sources & library digests."""
  errs: list[tuple[str, str]] = []
  stored = _load_json(root / "gates/junit_reconciliation.json", "gates/junit_reconciliation.json", errs)
  idm = _load_json(
    root / "gates/junit/live_rerun/identity_manifest.json",
    "gates/junit/live_rerun/identity_manifest.json",
    errs,
  )

  base_xmls = {s: root / f"gates/junit/baseline/{s}.xml" for s in BASELINE_JUNIT_SUITES}
  live_xmls = {r: root / f"gates/junit/live_rerun/raw_junit/{r}.xml" for r, _ in LIVE_RERUN_SPECS}
  live_rcs: dict[str, int] = {}

  # Verify per-run raw .cmd, .rc, .stdout.log, and script for all 3 live runs
  live_dir = root / "gates/junit/live_rerun"
  runs_idm = (idm.get("runs") or {}) if isinstance(idm, Mapping) else {}
  for run_name, want_cnt in LIVE_RERUN_SPECS:
    cmd_p = live_dir / f"logs/{run_name}.cmd"
    rc_p = live_dir / f"logs/{run_name}.rc"
    log_p = live_dir / f"logs/{run_name}.stdout.log"
    scr_p = live_dir / f"scripts/run_{run_name}.sh"
    for p, rel in (
      (cmd_p, f"gates/junit/live_rerun/logs/{run_name}.cmd"),
      (rc_p, f"gates/junit/live_rerun/logs/{run_name}.rc"),
      (log_p, f"gates/junit/live_rerun/logs/{run_name}.stdout.log"),
      (scr_p, f"gates/junit/live_rerun/scripts/run_{run_name}.sh"),
    ):
      if not p.is_file():
        errs.append(("INCOMPLETE", f"missing required archive member: {rel}"))
    if cmd_p.is_file():
      ctext = cmd_p.read_text(encoding="utf-8").strip()
      if "pytest" not in ctext or f"{run_name}.xml" not in ctext:
        errs.append(("FAIL", f"live rerun {run_name}.cmd missing pytest/--junitxml invocation"))
    if rc_p.is_file():
      try:
        rc_val = int(rc_p.read_text(encoding="utf-8").strip())
        live_rcs[run_name] = rc_val
        if rc_val != 0:
          errs.append(("FAIL", f"live rerun {run_name}.rc={rc_val} != 0"))
      except ValueError:
        errs.append(("FAIL", f"live rerun {run_name}.rc is not an integer"))
    if log_p.is_file():
      ltext = log_p.read_text(encoding="utf-8")
      if (
        not ltext.strip()
        or "test session starts" not in ltext
        or f"{want_cnt} passed" not in ltext
        or "# Exit code: 0" not in ltext
      ):
        errs.append(
          ("FAIL", f"live rerun {run_name}.stdout.log lacks valid pytest '{want_cnt} passed' + Exit code 0")
        )
    if isinstance(runs_idm, Mapping) and isinstance(runs_idm.get(run_name), Mapping):
      rm = runs_idm[run_name]
      if rm.get("exit_code") != 0:
        errs.append(("FAIL", f"identity_manifest runs.{run_name}.exit_code != 0"))
      if cmd_p.is_file() and rm.get("command") != cmd_p.read_text(encoding="utf-8").strip():
        errs.append(("FAIL", f"identity_manifest {run_name} command != logs/{run_name}.cmd"))
      if live_xmls[run_name].is_file() and rm.get("raw_junit_xml_sha256") != sha256_file(
        live_xmls[run_name]
      ):
        errs.append(("FAIL", f"identity_manifest {run_name} raw_junit_xml_sha256 mismatch"))
      if log_p.is_file() and rm.get("stdout_log_sha256") != sha256_file(log_p):
        errs.append(("FAIL", f"identity_manifest {run_name} stdout_log_sha256 mismatch"))
      if scr_p.is_file() and rm.get("script_sha256") != sha256_file(scr_p):
        errs.append(("FAIL", f"identity_manifest {run_name} script_sha256 mismatch"))
    elif idm is not None:
      errs.append(("FAIL", f"identity_manifest missing runs.{run_name}"))

  recomp, r_errs = recompute_junit_reconciliation(base_xmls, live_xmls, live_exit_codes=live_rcs)
  errs.extend(r_errs)
  if isinstance(runs_idm, Mapping):
    for run_name, _ in LIVE_RERUN_SPECS:
      rm = runs_idm.get(run_name)
      lrec = (recomp.get("live_rerun_xml") or {}).get(run_name)
      if isinstance(rm, Mapping) and isinstance(lrec, Mapping) and rm.get("counts") != lrec.get("counts"):
        errs.append(("FAIL", f"identity_manifest {run_name} counts != raw XML counts"))

  # Cross-check stored gates/junit_reconciliation.json against live raw-XML recomputation!
  if stored is not None and not any(v == "INCOMPLETE" for v, _ in r_errs):
    if stored != recomp:
      errs.append(("FAIL", "gates/junit_reconciliation.json differs from raw 6+3 XML recomputation"))

  # Verify identity_manifest dependency source digests + library/materialization digests
  if idm is not None:
    if idm.get("schema") != "cn_cu_v4_r27_live_identity/v1":
      errs.append(("FAIL", f"identity_manifest schema invalid: {idm.get('schema')!r}"))
    dep_map = idm.get("dependency_file_sha256")
    if not isinstance(dep_map, Mapping) or not REQUIRED_IDENTITY_DEP_FILES.issubset(set(dep_map.keys())):
      errs.append(("FAIL", "identity_manifest missing required dependency_file_sha256 entries"))
    else:
      snap = root / "tools/repo_snapshot"
      tsrc = live_dir / "test_sources"
      for rel, want_sha in sorted(dep_map.items()):
        if not _is_hex64(want_sha):
          errs.append(("FAIL", f"identity_manifest invalid sha256 for {rel}"))
          continue
        cand = snap / rel if (snap / rel).is_file() else (tsrc / rel)
        if not cand.is_file():
          errs.append(("INCOMPLETE", f"missing archived source file for identity_manifest: {rel}"))
        elif sha256_file(cand) != want_sha:
          errs.append(
            (
              "FAIL",
              f"identity_manifest source digest mismatch for {rel}: {sha256_file(cand)} != {want_sha}",
            )
          )

    # Verify library & materialization provenance against archive builds_sync + cu_transport_meta
    batch_mat_sha, batch_tree_dig, _ = _read_batch_materialization(root, errs)
    libs = idm.get("libraries")
    if not isinstance(libs, Mapping):
      errs.append(("FAIL", "identity_manifest missing 'libraries'"))
    else:
      r3_libs = libs.get("r3_existing_8_libs") or libs.get("sync_libs")
      if not isinstance(r3_libs, Mapping) or not {"v4_n1", "v4_n2", "v4_n3", "v4_n4"}.issubset(
        set(r3_libs)
      ):
        errs.append(("FAIL", "identity_manifest missing v4_n1..v4_n4 in libraries.r3_existing_8_libs"))
      else:
        for tgt in ("v4_n1", "v4_n2", "v4_n3", "v4_n4"):
          lrec = r3_libs[tgt]
          bdir = root / f"v4_25/builds_sync/{tgt}"
          bm_p = bdir / "build_meta.json"
          bm_obj = _load_json(bm_p, f"v4_25/builds_sync/{tgt}/build_meta.json", errs)
          if bm_obj is not None:
            if lrec.get("build_meta_sha256") != sha256_file(bm_p):
              errs.append(("FAIL", f"identity_manifest {tgt} build_meta_sha256 != v4_25/builds_sync/{tgt}"))
            if lrec.get("library_sha256") != bm_obj.get("library_sha256"):
              errs.append(("FAIL", f"identity_manifest {tgt} library_sha256 != build_meta.json"))
          if (bdir / "library.sha256").is_file():
            lsha_txt = (bdir / "library.sha256").read_text(encoding="utf-8").strip().split()[0]
            if lrec.get("library_sha256") != lsha_txt:
              errs.append(("FAIL", f"identity_manifest {tgt} library_sha256 != library.sha256"))
          if (bdir / "libcn_cosim.so").is_file() and lrec.get("library_sha256") != sha256_file(
            bdir / "libcn_cosim.so"
          ):
            errs.append(
              ("FAIL", f"identity_manifest {tgt} library_sha256 != v4_25/builds_sync/{tgt}/libcn_cosim.so")
            )
          if batch_mat_sha and lrec.get("materialize_manifest_sha256") != batch_mat_sha:
            errs.append(("FAIL", f"identity_manifest {tgt} materialize_manifest_sha256 != batch"))
          if batch_tree_dig and lrec.get("work_tree_digest") != batch_tree_dig:
            errs.append(("FAIL", f"identity_manifest {tgt} work_tree_digest != batch"))

      cu_tr = libs.get("built_cu_transport_r3") or libs.get("cu_transport")
      ct_dir = live_dir / "cu_transport_meta"
      ct_meta = _load_json(
        ct_dir / "build_meta.json", "gates/junit/live_rerun/cu_transport_meta/build_meta.json", errs
      )
      ct_mat = _load_json(
        ct_dir / "materialize_manifest.json",
        "gates/junit/live_rerun/cu_transport_meta/materialize_manifest.json",
        errs,
      )
      for rel_f in (
        "build_cu_transport_r3.cmd",
        "build_cu_transport_r3.rc",
        "build_cu_transport_r3.stdout.log",
      ):
        if not (live_dir / f"logs/{rel_f}").is_file():
          errs.append(
            ("INCOMPLETE", f"missing required archive member: gates/junit/live_rerun/logs/{rel_f}")
          )
      if (live_dir / "logs/build_cu_transport_r3.cmd").is_file():
        if "CN_BUILD_CU_TRANSPORT=1" not in (live_dir / "logs/build_cu_transport_r3.cmd").read_text(
          encoding="utf-8"
        ):
          errs.append(("FAIL", "build_cu_transport_r3.cmd missing CN_BUILD_CU_TRANSPORT=1"))
      if (live_dir / "logs/build_cu_transport_r3.rc").is_file():
        if (live_dir / "logs/build_cu_transport_r3.rc").read_text(encoding="utf-8").strip() != "0":
          errs.append(("FAIL", "cu_transport_r3 build_exit_code != 0"))
      if (live_dir / "logs/build_cu_transport_r3.stdout.log").is_file():
        blog = (live_dir / "logs/build_cu_transport_r3.stdout.log").read_text(encoding="utf-8")
        if "Build completed successfully" not in blog or "libcn_cosim_cu_c2.so" not in blog:
          errs.append(
            ("FAIL", "build_cu_transport_r3.stdout.log missing successful libcn_cosim_cu_c2.so build")
          )
      if (
        not isinstance(cu_tr, Mapping)
        or cu_tr.get("cu_transport") is not True
        or cu_tr.get("build_exit_code") != 0
      ):
        errs.append(("FAIL", "identity_manifest invalid built_cu_transport_r3 metadata"))
      elif ct_meta is not None and ct_mat is not None:
        if cu_tr.get("build_meta_sha256") != sha256_file(ct_dir / "build_meta.json"):
          errs.append(("FAIL", "identity_manifest built_cu_transport_r3 build_meta_sha256 mismatch"))
        if cu_tr.get("library_sha256") != ct_meta.get("library_sha256"):
          errs.append(("FAIL", "identity_manifest built_cu_transport_r3 library_sha256 != build_meta.json"))
        if batch_mat_sha and (
          cu_tr.get("materialize_manifest_sha256") != batch_mat_sha
          or sha256_file(ct_dir / "materialize_manifest.json") != batch_mat_sha
        ):
          errs.append(("FAIL", "built_cu_transport_r3 materialize_manifest_sha256 != batch"))
        if batch_tree_dig and (
          cu_tr.get("work_tree_digest") != batch_tree_dig
          or ct_mat.get("work_tree_digest") != batch_tree_dig
        ):
          errs.append(("FAIL", "built_cu_transport_r3 work_tree_digest != batch"))

  return {"pass": len(errs) == 0, "summary": recomp.get("summary", {})}, errs


def verify_c022_gate(root: Path) -> tuple[dict[str, Any], list[tuple[str, str]]]:
  """Verify C022 equivalence from raw cur/ref reports, per-Tile PMUs & baseline_python.json."""
  errs: list[tuple[str, str]] = []
  c022_dir = root / "gates/c022_equivalence"
  stored_rep = _load_json(c022_dir / "report.json", "gates/c022_equivalence/report.json", errs)
  stored_pmu = _load_json(
    c022_dir / "tile_pmu_compare.json", "gates/c022_equivalence/tile_pmu_compare.json", errs
  )
  ref_base_p = root / "tools/repo_snapshot/hardware/coral_nexus/protocol/baseline_python.json"
  recomp, r_errs = recompute_c022_equivalence(c022_dir, ref_base_p)
  errs.extend(r_errs)

  if not any(v == "INCOMPLETE" for v, _ in r_errs):
    if stored_pmu is not None and stored_pmu != recomp["tile_pmu_compare"]:
      errs.append(
        ("FAIL", "gates/c022_equivalence/tile_pmu_compare.json differs from raw cur/ref recomputation")
      )
    if stored_rep is not None:
      for k in (
        "schema",
        "pass",
        "baseline_equal",
        "baseline_diffs",
        "scenarios",
        "tile_pmu_equal",
        "tile_pmu_compare",
      ):
        if stored_rep.get(k) != recomp.get(k):
          errs.append(
            ("FAIL", f"gates/c022_equivalence/report.json field '{k}' differs from raw recomputation")
          )

  return {
    "pass": len(errs) == 0,
    "baseline_equal": recomp.get("baseline_equal"),
    "tile_pmu_equal": recomp.get("tile_pmu_equal"),
    "scenarios": len(C022_SCENARIOS),
  }, errs


def verify_negative_gates(
  root: Path, *, allow_narrow_test: bool = False
) -> tuple[dict[str, Any], list[tuple[str, str]]]:
  """Verify v2 batch-bound negative_mutation_gate + 41 raw receipts + live R25 recomputation."""
  errs: list[tuple[str, str]] = []
  batch_mat_sha, batch_tree_dig, _ = _read_batch_materialization(root, errs)
  neg_summary, neg_errs = verify_negative_mutation_gate(
    root, batch_mat_sha=batch_mat_sha, batch_tree_dig=batch_tree_dig, allow_narrow_test=allow_narrow_test
  )
  errs.extend(neg_errs)

  # Mandatory R25 negative check + live recomputation on raw warm ablation pair
  r25_stored = _load_json(root / "gates/r25_negative_check.json", "gates/r25_negative_check.json", errs)
  r25_pair = root / "v4_26/profile/runs/ablation/both_double/warm/rep1"
  r25_recomp, r25_errs = recompute_r25_negative_check(r25_pair, instances=3)
  errs.extend(r25_errs)
  if r25_stored is not None:
    if r25_stored.get("schema") != "cn_cu_v4_r25_negative_check/v1" or r25_stored.get("pass") is not True:
      errs.append(
        (
          "FAIL",
          "gates/r25_negative_check.json field 'schema'/'pass' invalid: "
          f"({r25_stored.get('schema')!r}, {r25_stored.get('pass')!r})",
        )
      )
    if r25_stored.get("zero_prime_D_control_pass") is not True:
      errs.append(("FAIL", "gates/r25_negative_check.json missing passing zero_prime_D_control_pass"))
    if r25_recomp:
      for k in (
        "schema",
        "pass",
        "pair_relpath",
        "instances",
        "measured_owners",
        "measured_window",
        "clean_result",
        "mutated_verdict",
        "mutated_detail",
        "mutated_cleared_measured_D_rows",
      ):
        if r25_stored.get(k) != r25_recomp.get(k):
          errs.append(
            (
              "FAIL",
              f"gates/r25_negative_check.json field '{k}' ({r25_stored.get(k)!r}) != "
              f"live recomputation ({r25_recomp.get(k)!r})",
            )
          )

  return {
    "negative_mutation_gate": neg_summary,
    "r25_negative_check": {
      "pass": len(r25_errs) == 0 and r25_stored is not None,
      "measured_window": r25_recomp.get("measured_window"),
    },
  }, errs


def verify_final_dependency_map(
  root: Path, *, coi_subdir: str, allow_narrow_test: bool = False
) -> tuple[dict[str, Any], list[tuple[str, str]]]:
  """Verify `formal/final_dependency_map.json` matches ACTUAL archive inputs and enforces 41/41 parity."""
  errs: list[tuple[str, str]] = []
  stored = _load_json(root / "formal/final_dependency_map.json", "formal/final_dependency_map.json", errs)
  if stored is None:
    return {}, errs
  if stored.get("schema") != "cn_cu_v4_final_dependency_map/v1" or stored.get("pass") is not True:
    errs.append(("FAIL", "formal/final_dependency_map.json invalid schema or pass != True"))

  try:
    expected = build_final_dependency_map(root, coi_subdir=coi_subdir)
  except FileNotFoundError as exc:
    errs.append(("INCOMPLETE", f"cannot recompute final_dependency_map: {exc}"))
    return {}, errs
  except (OSError, ValueError, KeyError) as exc:
    errs.append(("FAIL", f"cannot recompute final_dependency_map: {exc}"))
    return {}, errs

  for section in (
    "coi_subdir",
    "synchronized_batch",
    "coi",
    "downstream_receipts",
    "gates",
    "negative_mutation_gate_batch_mode",
    "official_delivery_eligible",
    "negative_mutation_gate_counts",
  ):
    if stored.get(section) != expected.get(section):
      errs.append(
        ("FAIL", f"formal/final_dependency_map.json section '{section}' differs from actual archive inputs")
      )
  if not allow_narrow_test and expected.get("official_delivery_eligible") is not True:
    errs.append(
      (
        "FAIL",
        "formal/final_dependency_map.json cannot certify non-official batch_mode="
        f"{expected.get('negative_mutation_gate_batch_mode')!r}",
      )
    )
  for ds_key in ("v4_25", "v4_26"):
    if (expected["downstream_receipts"].get(ds_key) or {}).get("verdict") != "PASS":
      errs.append(("FAIL", f"formal/final_dependency_map.json downstream receipt {ds_key} verdict != PASS"))

  closure = stored.get("card_dependency_closure")
  if not isinstance(closure, Mapping) or not set(REQUIRED_CARD_CLOSURE_KEYS).issubset(set(closure.keys())):
    errs.append(
      ("FAIL", "formal/final_dependency_map.json missing required card_dependency_closure entries")
    )
  else:
    rej = expected["negative_mutation_gate_counts"]["rejected"]
    tot = expected["negative_mutation_gate_counts"]["total"]
    v25_line = str(closure.get("V4-25", ""))
    if (rej, tot) != (len(NEGATIVE_GATE_CATALOG), len(NEGATIVE_GATE_CATALOG)):
      errs.append(
        (
          "FAIL",
          f"formal/final_dependency_map.json negative_mutation_gate_counts {rej}/{tot} "
          f"!= catalog {len(NEGATIVE_GATE_CATALOG)}/{len(NEGATIVE_GATE_CATALOG)}",
        )
      )
    if f"{rej}/{tot}" not in v25_line or ("20/20" in v25_line and (rej, tot) != (20, 20)):
      errs.append(
        (
          "FAIL",
          f"formal/final_dependency_map.json V4-25 closure {v25_line!r} does not match actual {rej}/{tot}",
        )
      )
    v24_line = str(closure.get("V4-24", ""))
    if "BLOCKED" not in v24_line:
      errs.append(
        ("FAIL", "formal/final_dependency_map.json V4-24 closure must explicitly mark BLOCKED whole-tile")
      )
    v28_line = str(closure.get("V4-28", ""))
    if "READY_FOR_USER_TRACE_REVIEW" not in v28_line:
      errs.append(
        (
          "FAIL",
          "formal/final_dependency_map.json V4-28 closure must be capped at READY_FOR_USER_TRACE_REVIEW",
        )
      )

  return {
    "pass": len(errs) == 0,
    "negative_mutation_gate_counts": expected["negative_mutation_gate_counts"],
    "work_tree_digest": expected["synchronized_batch"]["work_tree_digest"],
  }, errs


def verify_r27_formal_and_gates(
  root: Path, *, allow_narrow_test: bool = False
) -> tuple[dict[str, Any], list[tuple[str, str]]]:
  """Complete R27/P1 non-optional formal + gates hard gate called by archive verifier & standalone CLI."""
  errs: list[tuple[str, str]] = []
  summary: dict[str, Any] = {}

  v24_sum, v24_errs = verify_v4_24_formal(root)
  summary["v4_24_formal"] = v24_sum
  errs.extend(v24_errs)

  coi_sub, coi_sum, coi_errs = verify_coi_reports(root)
  summary[coi_sub] = coi_sum
  errs.extend(coi_errs)

  warm_sum, warm_errs = verify_warm_reuse_and_w3(root)
  summary["v4_26_warm_reuse"] = warm_sum
  errs.extend(warm_errs)

  junit_sum, junit_errs = verify_junit_gate(root)
  summary["junit_reconciliation"] = junit_sum
  errs.extend(junit_errs)

  c022_sum, c022_errs = verify_c022_gate(root)
  summary["c022_equivalence"] = c022_sum
  errs.extend(c022_errs)

  neg_sum, neg_errs = verify_negative_gates(root, allow_narrow_test=allow_narrow_test)
  summary.update(neg_sum)
  errs.extend(neg_errs)

  # Fresh sources verify + G1 & G1 --scope cu (R11: pin authoritative V6 cu.seal)
  sv_p = root / "gates/sources_verify/sources_report.json"
  sv_obj = _load_json(sv_p, "gates/sources_verify/sources_report.json", errs)
  if sv_obj is not None:
    schecks = sv_obj.get("checks")
    if (
      sv_obj.get("schema") != "cn_sources_report/v1"
      or sv_obj.get("pass") is not True
      or not isinstance(schecks, list)
      or not schecks
      or not all(isinstance(c, Mapping) and c.get("pass") is True for c in schecks)
    ):
      errs.append(
        (
          "FAIL",
          f"gates/sources_verify: invalid report schema/pass={sv_obj.get('schema')}/{sv_obj.get('pass')}",
        )
      )
    summary["sources_verify"] = {"pass": sv_obj.get("pass"), "checks_count": len(schecks or ())}

  for gname, want_scope in (("gate_g1", None), ("gate_g1_cu", "cu")):
    gp = root / f"gates/{gname}/g1_gate_report.json"
    gobj = _load_json(gp, f"gates/{gname}/g1_gate_report.json", errs)
    if gobj is None:
      continue
    try:
      summary[gname] = validate_g1_gate_report(
        gobj,
        want_scope=want_scope,
        expected_cu_seal=ACTIVE_V6_FREEZE_CANDIDATE_SHA256 if want_scope == "cu" else None,
        label=f"gates/{gname}",
      )
    except VerifierError as exc:
      errs.append((exc.verdict, str(exc)))

  dag_sum, dag_errs = verify_final_dependency_map(
    root, coi_subdir=coi_sub, allow_narrow_test=allow_narrow_test
  )
  summary["final_dependency_map"] = dag_sum
  errs.extend(dag_errs)

  return summary, errs


__all__ = [
  "ALLOWED_SKIP_REASON",
  "ALLOWED_SKIP_SIBLING_ID",
  "BASELINE_JUNIT_SUITES",
  "C022_SCENARIOS",
  "LIVE_RERUN_SPECS",
  "MANDATORY_OTHER_LIVE_IDS",
  "MANDATORY_V4_LIVE_IDS",
  "MIN_NEGATIVE_GATE_CASES",
  "ONLY_ALLOWED_INAPPLICABLE_SKIP_ID",
  "SYNC_BUILD_TARGETS",
  "V4_24_LAYER1_MUTANTS",
  "V4_24_LAYER2_MUTANTS",
  "W3_EXPECTED_TESTS",
  "build_final_dependency_map",
  "parse_junit_xml_raw",
  "recompute_c022_equivalence",
  "recompute_junit_reconciliation",
  "recompute_r25_negative_check",
  "recompute_warm_reuse_audit",
  "verify_c022_gate",
  "verify_coi_reports",
  "verify_final_dependency_map",
  "verify_junit_gate",
  "verify_negative_gates",
  "verify_r27_formal_and_gates",
  "verify_v4_24_formal",
  "verify_warm_reuse_and_w3",
]
