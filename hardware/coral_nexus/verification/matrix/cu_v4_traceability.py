"""Independent validator for the V4-01 requirement -> row -> counterexample traceability matrix."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path
from typing import Any

import yaml

SCHEMA = "cn_cu_v4_traceability/v1"
REPO = Path(__file__).resolve().parents[4]
DEFAULT_MATRIX = Path(__file__).resolve().with_name("cu_v4_traceability.yaml")

EXPECTED_CU_REQS = tuple(f"CU-0{i}" for i in range(1, 9))
EXPECTED_AT_REQS = (
  "AT-01",
  "AT-02",
  "AT-02a",
  "AT-02b",
  "AT-03",
  "AT-04",
  "AT-05",
  "AT-05a",
  "AT-06",
  "AT-07",
  "AT-08",
)
EXPECTED_MAT_REQS = tuple(f"MAT-{i:02d}" for i in range(1, 25))
EXPECTED_REVIEW_REQS = ("P1-01", "P1-02", "P1-03", "P1-04", "P1-05", "P2-01")
EXPECTED_ALL_REQS = (*EXPECTED_CU_REQS, *EXPECTED_AT_REQS, *EXPECTED_MAT_REQS, *EXPECTED_REVIEW_REQS)

EXPECTED_EXAMPLES: dict[str, tuple[int, int, int]] = {
  # example_name: (task_pairs, useful_macs_per_ctx, output_bytes_per_ctx)
  "cu_n4_pow": (0, 0, 16),
  "cu_n4_matmul": (2, 16384, 1024),
  "cu_n4_matmul_kloop": (2, 131072, 1024),
  "cu_n4_matmul_relu": (2, 16384, 1024),
  "cu_n4_matmul_add_matmul": (2, 32768, 1024),
}
EXPECTED_MODES = ("ctx0", "ctx1", "dual")
EXPECTED_DEFAULT_SLOTS: dict[str, dict[str, str]] = {
  "ctx0": {"ctx0": "A"},
  "ctx1": {"ctx1": "B"},
  "dual": {"ctx0": "A", "ctx1": "B"},
}
EXPECTED_CARDS = tuple(f"V4-{i:02d}" for i in range(1, 29))
ALLOWED_V4_01_CARD_STATUSES = frozenset({"IN_PROGRESS", "VERIFIED"})
ALLOWED_LEGACY_COREF_REQS = frozenset({"CU-05", "CU-08", "AT-08"})
FORBIDDEN_PADDING_TOKENS = frozenset({"PASS", "ALL_PASS", "TOTAL_PASS", "SUMMARY_PASS"})
EXPECTED_REJECT_KINDS = frozenset({"out_of_range", "stale_generation", "write_readonly"})
EXPECTED_PROFILE_PROVIDERS = frozenset({"A", "B", "pool_control", "C", "N4"})
EXPECTED_PROFILE_WORKLOADS = frozenset(
  {
    "prof_dense_steady",
    "prof_short_tail",
    "prof_fused_3block",
    "prof_rvv_steady_original",
    "prof_dual_contention",
  }
)
EXPECTED_PROFILE_ABLATIONS = frozenset(
  {"prof_ablation_n3_4cell", "prof_control_mfe_prefetch", "prof_control_w1_last_use"}
)
EXPECTED_GEN_ROWS = frozenset(
  {
    "gen_matmul_rvv_left_and_right_vrf_preload",
    "gen_chained_matmul_ab_c",
    "gen_confluence_ab_plus_cd",
    "gen_ex5_stage2_local_preload_control",
    "gen_matmul_rvv_matmul_alt_layout",
    "gen_non_builtin_affine_and_ex3_ex4_controls",
    "gen_non_square_two_axis_and_tail_12x11x5",
  }
)
EXPECTED_NON_GOALS = frozenset(
  {
    "do_not_modify_tasks_md_or_its_six_suspended_cards",
    "do_not_resume_d_variant_rvv_hardware_expansion",
    "do_not_evaluate_or_approve_e3_performance_thresholds",
    "do_not_claim_silicon_ppa_or_frequency",
    "do_not_modify_upstream_submodules_or_LeanHardware",
    "do_not_modify_legacy_seals_v1_through_v5_or_protocol_freeze_v13",
    "no_multi_tile_g4_g5_or_gather_in_this_program",
  }
)
EXPECTED_VERDICT_ORDER = (("input_error", 3, 1), ("FAIL", 1, 2), ("INCOMPLETE", 2, 3), ("PASS", 0, 4))

_CU_CODE_PATTERN = re.compile(r"['\"](CU_[A-Z0-9_]+)['\"]")


class TraceabilityError(ValueError):
  """Raised when the V4-01 traceability matrix violates any contract invariant."""


def _sha256(path: Path) -> str:
  return hashlib.sha256(path.read_bytes()).hexdigest()


def _require(cond: bool, msg: str) -> None:
  if not cond:
    raise TraceabilityError(msg)


def _as_dict(value: Any, label: str) -> dict[str, Any]:
  if not isinstance(value, dict):
    raise TraceabilityError(f"{label}: expected mapping")
  return value


def _as_list(value: Any, label: str) -> list[Any]:
  if not isinstance(value, list):
    raise TraceabilityError(f"{label}: expected list")
  return value


def _as_str(value: Any, label: str) -> str:
  if not isinstance(value, str) or not value:
    raise TraceabilityError(f"{label}: expected non-empty string")
  return value


def _check_pinned_file(repo: Path, label: str, entry: Any) -> str:
  obj = _as_dict(entry, label)
  rel = _as_str(obj.get("path"), f"{label}.path")
  expected = _as_str(obj.get("sha256"), f"{label}.sha256")
  _require(bool(re.fullmatch(r"[0-9a-f]{64}", expected)), f"{label}: bad sha256")
  target = repo / rel
  _require(target.is_file(), f"{label}: pinned file missing: {rel}")
  actual = _sha256(target)
  _require(actual == expected, f"{label}: sha256 mismatch for {rel} ({actual} != {expected})")
  return actual


def extract_live_package_codes(repo: Path) -> dict[str, list[str]]:
  """Extract all CU_* rejection codes across all pipeline_validator/package/*.py modules."""
  pkg_dir = repo / "pipeline_validator/package"
  _require(pkg_dir.is_dir(), f"missing package directory: {pkg_dir}")
  out: dict[str, list[str]] = {}
  for path in sorted(pkg_dir.glob("*.py")):
    codes = sorted(set(_CU_CODE_PATTERN.findall(path.read_text(encoding="utf-8"))))
    if codes:
      out[path.name] = codes
  _require(bool(out), "no CU_* rejection codes discovered in pipeline_validator/package/")
  return out


def _check_authority_and_seals(doc: dict[str, Any], repo: Path) -> None:
  auth = _as_dict(doc.get("authority_pins"), "authority_pins")
  head = _as_str(auth.get("baseline_git_head"), "authority_pins.baseline_git_head")
  _require(bool(re.fullmatch(r"[0-9a-f]{40}", head)), "bad baseline_git_head")

  mat = _as_dict(auth.get("materialized_tree"), "authority_pins.materialized_tree")
  lock_rel = _as_str(mat.get("lock_path"), "materialized_tree.lock_path")
  _require(lock_rel == "hardware/coral_nexus/env/sources.lock", "unexpected sources.lock path")
  lock_file = repo / lock_rel
  _require(lock_file.is_file(), "missing sources.lock")
  _require(_sha256(lock_file) == mat.get("lock_sha256"), "sources.lock sha256 mismatch")
  _require(
    bool(re.fullmatch(r"[0-9a-f]{64}", _as_str(mat.get("work_tree_digest"), "work_tree_digest"))),
    "bad work_tree_digest",
  )
  lock_doc = _as_dict(yaml.safe_load(lock_file.read_bytes()), "sources.lock")
  lock_sources = _as_list(lock_doc.get("sources"), "sources.lock.sources")
  coralnpu_entry = next(
    (s for s in lock_sources if isinstance(s, dict) and s.get("name") == "coralnpu"), None
  )
  _require(coralnpu_entry is not None, "sources.lock missing coralnpu entry")
  assert coralnpu_entry is not None
  archive_pin = _as_str(mat.get("coralnpu_archive_sha256"), "coralnpu_archive_sha256")
  _require(
    archive_pin == coralnpu_entry.get("archive_sha256"),
    f"coralnpu_archive_sha256 mismatch ({archive_pin} != {coralnpu_entry.get('archive_sha256')})",
  )

  docs = _as_dict(auth.get("documents"), "authority_pins.documents")
  for key in (
    "cu_requirements",
    "tile_requirements",
    "r5_requirements_review",
    "v4_plan",
    "observation_contract_v2",
    "legacy_perf_contract_v1",
    "numeric_profile_v1",
    "route_a_acceptance_review",
  ):
    _require(key in docs, f"missing authority document pin: {key}")
    _check_pinned_file(repo, f"authority_pins.documents.{key}", docs[key])

  legacy = _as_dict(doc.get("legacy_versions_and_seals"), "legacy_versions_and_seals")
  seals = _as_dict(legacy.get("seals"), "legacy_versions_and_seals.seals")
  for key in (
    "protocol_freeze_v13",
    "cu_freeze_v1",
    "cu_freeze_v2",
    "cu_freeze_v3",
    "cu_freeze_v4",
    "cu_freeze_v5",
  ):
    _require(key in seals, f"missing seal pin: {key}")
    _check_pinned_file(repo, f"legacy_versions_and_seals.seals.{key}", seals[key])

  mats = _as_dict(legacy.get("legacy_matrices_and_contracts"), "legacy_matrices_and_contracts")
  for key in (
    "cu_functional_v1",
    "cu_prereg_v1",
    "cu_prereg_abc_facts_v1",
    "cu_program_policy_v3",
    "cu_exec_v3",
  ):
    _require(key in mats, f"missing legacy matrix/contract pin: {key}")
    _check_pinned_file(repo, f"legacy_matrices_and_contracts.{key}", mats[key])

  families = _as_dict(legacy.get("version_families"), "version_families")
  v1_fam = _as_dict(families.get("legacy_cu_v1"), "version_families.legacy_cu_v1")
  _require(
    v1_fam.get("exec_table") == "cn_cu_exec_n1_interface_candidate/v1", "bad legacy_cu_v1 exec_table schema"
  )
  v2_fam = _as_dict(families.get("legacy_cu_v2"), "version_families.legacy_cu_v2")
  _require(
    v2_fam.get("exec_tables") == ["cn_cu_exec_multi/v2", "cn_cu_exec_quad/v1"],
    "bad legacy_cu_v2 exec_tables schemas",
  )
  v3_fam = _as_dict(families.get("legacy_r5_v3"), "version_families.legacy_r5_v3")
  _require(
    v3_fam.get("observation_declared_in_exec_v3") == "cn_cu_edges/v2"
    and v3_fam.get("observation_native_file_header") == "cn_cu_edges/v1",
    "legacy_r5_v3 must distinguish exec_v3 logical vs native observation header",
  )
  v4_fam = _as_dict(families.get("new_cu_v4"), "version_families.new_cu_v4")
  _require(v4_fam.get("policy_schema") == "cn_cu_setup_policy/v4", "bad v4 policy_schema")
  _require(v4_fam.get("progress_schema") == "cn_cu_progress_audit/v7", "bad v4 progress_schema")
  _require(v4_fam.get("exec_table") == "cn_cu_exec/v4", "bad v4 exec_table")
  _require(v4_fam.get("observation_native_base") == "cn_cu_edges/v1", "bad native observation base")
  excluded = _as_list(families.get("excluded_targets"), "excluded_targets")
  excl_map = {e["name"]: e for e in excluded if isinstance(e, dict) and "name" in e}
  _require(
    "cu_c2_n3_rvv" in excl_map and excl_map["cu_c2_n3_rvv"].get("executable") is False,
    "cu_c2_n3_rvv must remain excluded/non-executable",
  )

  rej = _as_dict(legacy.get("legacy_rejection_sets"), "legacy_rejection_sets")
  recorded_codes = _as_dict(rej.get("package_loader_codes"), "package_loader_codes")
  v4_additive = _as_dict(
    v4_fam.get("additive_package_rejection_codes", {}),
    "version_families.new_cu_v4.additive_package_rejection_codes",
  )
  live_codes = extract_live_package_codes(repo)
  all_recorded_mods = set(recorded_codes) | set(v4_additive)
  _require(
    set(recorded_codes) <= set(live_codes) and all_recorded_mods == set(live_codes),
    f"package_loader_codes module mismatch: "
    f"missing={sorted(set(live_codes) - all_recorded_mods)}, "
    f"extra={sorted(all_recorded_mods - set(live_codes))}",
  )
  for mod, live in live_codes.items():
    rec_legacy = _as_list(recorded_codes.get(mod, []), f"package_loader_codes.{mod}")
    rec_v4 = _as_list(v4_additive.get(mod, []), f"additive_package_rejection_codes.{mod}")
    _require(len(rec_legacy) == len(set(rec_legacy)), f"duplicate rejection codes recorded for {mod}")
    _require(len(rec_v4) == len(set(rec_v4)), f"duplicate v4 additive rejection codes recorded for {mod}")
    overlap = sorted(set(rec_legacy) & set(rec_v4))
    _require(not overlap, f"v4 additive rejection codes duplicate legacy set for {mod}: {overlap}")
    expected = set(rec_legacy) | set(rec_v4)
    missing = sorted(set(live) - expected)
    extra = sorted(expected - set(live))
    _require(not missing, f"legacy rejection codes missing for {mod}: {missing}")
    _require(not extra, f"fabricated/unknown rejection codes recorded for {mod}: {extra}")

  regs = _as_dict(rej.get("preserved_version_regressions"), "preserved_version_regressions")
  _require(regs.get("mixed_version_v3_as_v4") == "CU_POLICY_VERSION", "bad mixed_version pin")
  _require(regs.get("v3_selection_downgrade_v6_to_v5") == "CU_PROGRESS_MISMATCH", "bad downgrade pin")
  cosim_rej = _as_list(rej.get("cosim_reject_kinds"), "cosim_reject_kinds")
  _require(set(cosim_rej) == EXPECTED_REJECT_KINDS, "cosim_reject_kinds mismatch")
  r_controls = _as_list(rej.get("route_a_audit_controls_r1_to_r9"), "route_a_audit_controls_r1_to_r9")
  _require(len(r_controls) == 9, "expected R1..R9 audit controls")
  for idx, raw_ctrl in enumerate(r_controls, start=1):
    ctrl = _as_str(raw_ctrl, f"route_a_audit_controls_r1_to_r9[{idx - 1}]")
    _require(ctrl.startswith(f"R{idx}_"), f"expected R{idx}_* control at index {idx - 1}, got {ctrl}")


def _check_resources(doc: dict[str, Any], repo: Path) -> None:
  res = _as_dict(doc.get("target_resources_n1_to_n4"), "target_resources_n1_to_n4")
  leg_a = _as_dict(res.get("legacy_a"), "target_resources_n1_to_n4.legacy_a")
  _require(leg_a.get("name") == "cs1_c2", "missing cs1_c2 resource")
  cs1_path = repo / _as_str(leg_a.get("config_path"), "legacy_a.config_path")
  _require(cs1_path.is_file() and _sha256(cs1_path) == leg_a.get("config_sha256"), "cs1_c2 sha256 mismatch")
  cs1_live = yaml.safe_load(cs1_path.read_bytes())["constraints"]
  for field in (
    "tile_count",
    "context_count",
    "vme_instances",
    "user_spm_per_bank",
    "system_reserved_spm_per_bank",
    "itcm_bytes",
    "dtcm_bytes",
  ):
    _require(leg_a.get(field) == cs1_live[field], f"cs1_c2: {field} mismatch")

  excl_rvv = _as_dict(res.get("excluded_enhanced_rvv"), "excluded_enhanced_rvv")
  _require(
    excl_rvv.get("name") == "cu_c2_n3_rvv" and excl_rvv.get("status") == "suspended_d_variant",
    "cu_c2_n3_rvv must be explicitly marked suspended_d_variant",
  )
  excl_path = repo / _as_str(excl_rvv.get("config_path"), "excluded_enhanced_rvv.config_path")
  _require(
    excl_path.is_file() and _sha256(excl_path) == excl_rvv.get("config_sha256"),
    "cu_c2_n3_rvv sha256 mismatch",
  )
  excl_live = yaml.safe_load(excl_path.read_bytes())
  excl_caps = excl_live["capabilities"]
  excl_mem = excl_live["memory"]
  _require(
    excl_rvv.get("capabilities_sha256") == excl_live["capabilities_sha256"],
    "cu_c2_n3_rvv: capabilities_sha256 mismatch",
  )
  _require(
    excl_rvv.get("rvv_service_variant") == "enhanced" == excl_caps["rvv_service_variant"],
    "cu_c2_n3_rvv: rvv_service_variant mismatch",
  )
  for field in ("physical_instance_count", "tile_count", "context_count"):
    _require(excl_rvv.get(field) == excl_caps[field], f"cu_c2_n3_rvv: {field} mismatch")
  for field in ("user_spm_per_bank", "system_reserved_spm_per_bank", "itcm_bytes", "dtcm_bytes"):
    _require(excl_rvv.get(field) == excl_mem[field], f"cu_c2_n3_rvv: {field} mismatch")

  cu_targets = _as_dict(res.get("cu_targets"), "cu_targets")
  _require(set(cu_targets) == {f"cu_c2_n{n}" for n in (1, 2, 3, 4)}, "cu_targets must be exact N=1..4")
  for n in (1, 2, 3, 4):
    name = f"cu_c2_n{n}"
    row = _as_dict(cu_targets[name], f"cu_targets.{name}")
    cfg_path = repo / _as_str(row.get("config_path"), f"{name}.config_path")
    _require(cfg_path.is_file(), f"missing target config: {cfg_path}")
    _require(_sha256(cfg_path) == row.get("config_sha256"), f"{name}: config_sha256 mismatch")
    live = yaml.safe_load(cfg_path.read_bytes())
    caps = live["capabilities"]
    mem = live["memory"]
    am = caps["am_banks_and_bytes_per_instance"]
    op = caps["operand_groups_and_bytes_per_instance"]
    dr = caps["drain_buffer_per_instance"]
    budgets = caps["action_and_event_budgets"]
    _require(
      row.get("capabilities_sha256") == live["capabilities_sha256"], f"{name}: capabilities_sha256 mismatch"
    )
    _require(
      row.get("physical_instance_count") == n == caps["physical_instance_count"], f"{name}: N mismatch"
    )
    _require(row.get("tile_count") == 1 == caps["tile_count"], f"{name}: tile_count mismatch")
    _require(row.get("context_count") == 2 == caps["context_count"], f"{name}: context_count mismatch")
    expected_limit = 1 if n <= 2 else 2
    _require(row.get("task_limit") == expected_limit == caps["task_limit"], f"{name}: task_limit mismatch")
    _require(row.get("am_banks_per_instance") == am["banks"], f"{name}: am_banks_per_instance mismatch")
    _require(
      row.get("am_bytes_per_bank") == am["payload_bytes_per_bank"], f"{name}: am_bytes_per_bank mismatch"
    )
    _require(
      row.get("operand_groups_per_instance") == op["groups"],
      f"{name}: operand_groups_per_instance mismatch",
    )
    _require(
      row.get("operand_bytes_per_group") == op["payload_bytes_per_group"],
      f"{name}: operand_bytes_per_group mismatch",
    )
    _require(row.get("drain_rows_per_instance") == dr["rows"], f"{name}: drain_rows_per_instance mismatch")
    _require(row.get("drain_row_bytes") == dr["row_bytes"], f"{name}: drain_row_bytes mismatch")
    _require(
      row.get("moves_per_context") == budgets["moves_per_context"], f"{name}: moves_per_context mismatch"
    )
    _require(
      row.get("action_table_entries") == budgets["action_table_entries"],
      f"{name}: action_table_entries mismatch",
    )
    _require(
      row.get("event_table_entries") == budgets["event_table_entries"],
      f"{name}: event_table_entries mismatch",
    )
    _require(
      row.get("terminal_capacity") == 2 * n + 8 == budgets["terminal_capacity"],
      f"{name}: terminal_capacity mismatch",
    )
    _require(
      row.get("rvv_service_variant") == "original" == caps["rvv_service_variant"], f"{name}: rvv mismatch"
    )
    _require(
      row.get("numeric_profile_id") == caps["numeric_profile_id"], f"{name}: numeric profile mismatch"
    )
    _require(row.get("user_spm_per_bank") == mem["user_spm_per_bank"], f"{name}: user_spm mismatch")
    _require(
      row.get("system_reserved_spm_per_bank") == mem["system_reserved_spm_per_bank"],
      f"{name}: system_reserved_spm_per_bank mismatch",
    )
    _require(
      row.get("frame_bytes_per_context_max") == mem["user_spm_per_bank"] // caps["context_count"] == 31744,
      f"{name}: frame_bytes_per_context_max mismatch",
    )
    _require(row.get("itcm_bytes") == mem["itcm_bytes"], f"{name}: itcm_bytes mismatch")
    _require(
      row.get("slot_text_max_bytes") == mem["itcm_bytes"] // 2 == 4096, f"{name}: slot_text_max mismatch"
    )
    _require(row.get("dtcm_bytes") == mem["dtcm_bytes"], f"{name}: dtcm_bytes mismatch")

  inv = _as_dict(res.get("budget_invariants"), "budget_invariants")
  _require(inv.get("w1_base_credits_per_task") == 4, "bad w1_base_credits_per_task")
  _require(inv.get("w1_credits_per_pair") == 2, "bad w1_credits_per_pair")
  _require(inv.get("w1_pair_sum_bound") == "sum(p_active) <= N", "bad w1_pair_sum_bound")
  _require(
    inv.get("w1_terminal_sum_bound") == "sum(4 + 2*p_active) <= 2*N + 8", "bad w1_terminal_sum_bound"
  )
  _require(inv.get("envelope_max_bytes") == 8192, "bad envelope_max_bytes")
  _require(inv.get("envelope_header_bytes") == 304, "bad envelope_header_bytes")
  _require(inv.get("max_policy_bytes") == 7888, "bad max_policy_bytes")
  _require(inv.get("v3_table_max_bytes") == 9528, "bad v3_table_max_bytes")
  _require(
    inv.get("v4_table_max_bytes") == "TBD_IN_V4_02",
    "v4_table_max_bytes must remain TBD_IN_V4_02 in V4-01 (cannot inherit v3's 9528 B)",
  )


def _collect_all_rows(doc: dict[str, Any]) -> tuple[dict[str, dict[str, Any]], set[str]]:
  rows: dict[str, dict[str, Any]] = {}
  legacy_row_ids: set[str] = set()
  valid_cards = set(EXPECTED_CARDS)

  def register(item: Any, *, is_legacy: bool = False) -> dict[str, Any]:
    obj = _as_dict(item, "row")
    rid = _as_str(obj.get("id"), "row.id")
    _require(rid.upper() not in FORBIDDEN_PADDING_TOKENS, f"forbidden aggregate PASS row id: {rid}")
    _require(rid not in rows, f"duplicate row id: {rid}")
    status = obj.get("status")
    _require(
      status == "NOT_STARTED",
      f"row {rid}: invalid pre-execution status {status!r} (must be NOT_STARTED in V4-01)",
    )
    cards = _as_list(obj.get("cards"), f"{rid}.cards")
    _require(bool(cards) and set(cards) <= valid_cards, f"{rid}: invalid cards {cards}")
    rows[rid] = obj
    if is_legacy:
      legacy_row_ids.add(rid)
    return obj

  mand = _as_dict(doc.get("mandatory_independent_groups"), "mandatory_independent_groups")

  # 1) 15 formal example pairs
  pairs = _as_list(mand.get("five_examples_15_pairs"), "five_examples_15_pairs")
  _require(len(pairs) == 15, f"expected exact 15 example pairs, got {len(pairs)}")
  seen_ex_mode: set[tuple[str, str]] = set()
  required_arts = {
    "disasm",
    "trace_txt",
    "perfetto_json",
    "bookmarks_json",
    "sql_audit_json",
    "oracle_report",
  }
  for raw in pairs:
    row = register(raw)
    ex = _as_str(row.get("example"), f"{row['id']}.example")
    mode = _as_str(row.get("mode"), f"{row['id']}.mode")
    _require(ex in EXPECTED_EXAMPLES and mode in EXPECTED_MODES, f"bad example/mode: {(ex, mode)}")
    exp_pairs, exp_macs, exp_out = EXPECTED_EXAMPLES[ex]
    _require(row.get("target") == "cu_c2_n4", f"{row['id']}: must target cu_c2_n4")
    _require(row.get("provider") == "cu_exec_v4_n4", f"{row['id']}: must use cu_exec_v4_n4")
    _require(row.get("policy_schema") == "cn_cu_setup_policy/v4", f"{row['id']}: must use policy v4")
    _require(
      row.get("default_slots") == EXPECTED_DEFAULT_SLOTS[mode],
      f"{row['id']}: bad default_slots {row.get('default_slots')}",
    )
    _require(row.get("pair") == ["normal", "passive"], f"{row['id']}: requires normal+passive pair")
    _require(row.get("task_pairs") == exp_pairs, f"{row['id']}: task_pairs mismatch")
    _require(row.get("useful_macs_per_ctx") == exp_macs, f"{row['id']}: useful_macs_per_ctx mismatch")
    _require(row.get("output_bytes_per_ctx") == exp_out, f"{row['id']}: output_bytes_per_ctx mismatch")
    req_arts = set(_as_list(row.get("required_artifacts"), f"{row['id']}.required_artifacts"))
    _require(required_arts <= req_arts, f"{row['id']}: incomplete required_artifacts")
    _require(bool(row.get("counterexamples")), f"{row['id']}: missing counterexamples")
    seen_ex_mode.add((ex, mode))
  expected_pairs = {(e, m) for e in EXPECTED_EXAMPLES for m in EXPECTED_MODES}
  _require(
    seen_ex_mode == expected_pairs, f"missing example/mode pairs: {sorted(expected_pairs - seen_ex_mode)}"
  )

  swaps = _as_list(mand.get("five_examples_slot_swap_controls"), "five_examples_slot_swap_controls")
  _require(len(swaps) == 5, "expected 5 slot_swap control rows")
  seen_swaps: set[str] = set()
  for raw in swaps:
    row = register(raw)
    ex = _as_str(row.get("example"), f"{row['id']}.example")
    _require(ex in EXPECTED_EXAMPLES and ex not in seen_swaps, f"{row['id']}: bad/dup swap example {ex}")
    _require(row.get("target") == "cu_c2_n4", f"{row['id']}: swap must target cu_c2_n4")
    _require(row.get("provider") == "cu_exec_v4_n4", f"{row['id']}: swap must use cu_exec_v4_n4")
    _require(row.get("policy_schema") == "cn_cu_setup_policy/v4", f"{row['id']}: swap must use v4")
    _require(
      row.get("swapped_slots") == {"ctx0": "B", "ctx1": "A"},
      f"{row['id']}: swapped_slots must be {{ctx0: B, ctx1: A}}",
    )
    seen_swaps.add(ex)
  _require(seen_swaps == set(EXPECTED_EXAMPLES), "slot_swap controls must cover all 5 examples")

  # 2) Independent FOUR_MAC hard gate
  fmac = _as_list(mand.get("four_mac_gate"), "four_mac_gate")
  _require(len(fmac) == 1, "expected independent four_mac_gate")
  fm = register(fmac[0])
  _require(fm.get("target") == "cu_c2_n4", "four_mac_gate must target cu_c2_n4")
  _require(fm.get("provider") == "cu_exec_v4_n4", "four_mac_gate must use cu_exec_v4_n4")
  _require(fm.get("policy_schema") == "cn_cu_setup_policy/v4", "four_mac_gate must use policy v4")
  _require(fm.get("mode") == "dual_2plus2_uninjected", "four_mac_gate must be dual_2plus2_uninjected")
  _require(fm.get("bookmark") == "FOUR_MAC", "four_mac_gate must declare FOUR_MAC bookmark")
  _require(
    fm.get("required_distinct_instances") == [0, 1, 2, 3], "four_mac_gate requires instances [0,1,2,3]"
  )
  _require(fm.get("required_distinct_tasks") == 2, "four_mac_gate requires 2 distinct Tasks")
  _require(fm.get("required_instances_per_task") == 2, "four_mac_gate requires 2 instances per Task")
  _require(bool(fm.get("counterexamples")), "four_mac_gate missing counterexamples")

  # 3) Per-instance triple L/M/D across N=1..4 (10 explicit physical instance witnesses)
  lmds = _as_list(mand.get("per_instance_triple_lmd"), "per_instance_triple_lmd")
  _require(len(lmds) == 4, "expected 4 per_instance_triple_lmd configs (N=1..4)")
  lmd_targets: dict[str, set[int]] = {}
  for raw in lmds:
    row = register(raw)
    tgt = _as_str(row.get("target"), f"{row['id']}.target")
    _require(tgt not in lmd_targets, f"duplicate per_instance_triple_lmd target: {tgt}")
    _require(tgt in {f"cu_c2_n{n}" for n in (1, 2, 3, 4)}, f"{row['id']}: bad target {tgt}")
    n_val = int(tgt[-1])
    _require(row.get("provider") == f"cu_exec_v4_n{n_val}", f"{row['id']}: bad provider")
    _require(row.get("policy_schema") == "cn_cu_setup_policy/v4", f"{row['id']}: must use policy v4")
    insts = _as_list(row.get("required_instances"), f"{row['id']}.required_instances")
    _require(len(insts) == n_val, f"{row['id']}: expected {n_val} unique required_instances")
    seen_i: set[int] = set()
    for inst in insts:
      inst_obj = _as_dict(inst, f"{row['id']}.required_instances[]")
      idx = inst_obj.get("instance")
      if type(idx) is not int:
        raise TraceabilityError(f"{row['id']}: bad instance index")
      _require(idx not in seen_i, f"{row['id']}: duplicate instance index {idx}")
      _require(
        inst_obj.get("status") == "NOT_STARTED",
        f"{row['id']}: bad instance status {inst_obj.get('status')!r}",
      )
      seen_i.add(idx)
    lmd_targets[tgt] = seen_i
    _require(bool(row.get("counterexamples")), f"{row['id']}: missing counterexamples")
  for n in (1, 2, 3, 4):
    tgt = f"cu_c2_n{n}"
    _require(
      lmd_targets.get(tgt) == set(range(n)),
      f"per_instance_triple_lmd[{tgt}] must list exact instances "
      f"{list(range(n))}, got {lmd_targets.get(tgt)}",
    )

  # 4) Continuous same-DUT cancel + 7-phase RESET + reuse across N=1..4
  cancels = _as_list(mand.get("continuous_cancel_reset_reuse"), "continuous_cancel_reset_reuse")
  _require(len(cancels) == 4, "expected 4 continuous_cancel_reset_reuse rows (N=1..4)")
  cancel_targets: set[str] = set()
  for raw in cancels:
    row = register(raw)
    tgt = _as_str(row.get("target"), f"{row['id']}.target")
    _require(tgt in {f"cu_c2_n{n}" for n in (1, 2, 3, 4)}, f"{row['id']}: bad cancel target {tgt}")
    _require(tgt not in cancel_targets, f"duplicate cancel_reset target: {tgt}")
    n_val = int(tgt[-1])
    _require(row.get("provider") == f"cu_exec_v4_n{n_val}", f"{row['id']}: bad cancel provider")
    _require(row.get("policy_schema") == "cn_cu_setup_policy/v4", f"{row['id']}: must use policy v4")
    _require(row.get("same_dut_continuous") is True, f"{row['id']}: same_dut_continuous must be true")
    _require(row.get("seven_phase_reset") is True, f"{row['id']}: seven_phase_reset must be true")
    _require(
      row.get("forbid_bench_only_or_two_cold_starts") is True,
      f"{row['id']}: must forbid bench-only / two-cold-starts",
    )
    _require(bool(row.get("counterexamples")), f"{row['id']}: missing counterexamples")
    cancel_targets.add(tgt)
  _require(
    cancel_targets == {f"cu_c2_n{n}" for n in (1, 2, 3, 4)},
    f"continuous_cancel_reset_reuse must cover N=1..4, got {sorted(cancel_targets)}",
  )

  # Additional verification rows
  add = _as_dict(doc.get("additional_verification_rows"), "additional_verification_rows")
  for group_name in ("r5_repair_rows", "generalization_rows"):
    items = _as_list(add.get(group_name), group_name)
    _require(bool(items), f"missing {group_name}")
    seen_group_ids: set[str] = set()
    for raw in items:
      row = register(raw)
      _require(row.get("policy_schema") == "cn_cu_setup_policy/v4", f"{row['id']}: must use policy v4")
      _require(bool(row.get("counterexamples")), f"{row['id']}: missing counterexamples")
      seen_group_ids.add(row["id"])
    if group_name == "generalization_rows":
      missing_gen = sorted(EXPECTED_GEN_ROWS - seen_group_ids)
      _require(not missing_gen, f"missing required §5.4 generalization rows: {missing_gen}")

  at_rows = _as_list(add.get("same_version_at_rows"), "same_version_at_rows")
  _require(len(at_rows) == len(EXPECTED_AT_REQS), "expected 11 same_version_at_rows")
  seen_ats: set[str] = set()
  for raw in at_rows:
    row = register(raw)
    _require(row.get("policy_schema") == "cn_cu_setup_policy/v4", f"{row['id']}: AT row must use v4")
    _require(bool(row.get("counterexamples")), f"{row['id']}: AT row missing counterexamples")
    _as_str(row.get("description"), f"{row['id']}.description")
    tgts = _as_list(row.get("targets"), f"{row['id']}.targets")
    provs = _as_list(row.get("providers"), f"{row['id']}.providers")
    _require(bool(tgts) and len(provs) == len(tgts), f"{row['id']}: providers must match targets")
    at_id = _as_str(row.get("at"), f"{row['id']}.at")
    _require(at_id in EXPECTED_AT_REQS, f"bad AT id: {at_id}")
    if at_id != "AT-08":
      _require("cs1_c2" not in tgts, f"{row['id']}: legacy cs1_c2 cannot fill non-AT-08 v4 AT row")
    seen_ats.add(at_id)
  missing_ats = sorted(set(EXPECTED_AT_REQS) - seen_ats)
  _require(seen_ats == set(EXPECTED_AT_REQS), f"missing AT rows: {missing_ats}")

  leg_rows = _as_list(add.get("legacy_regression_rows"), "legacy_regression_rows")
  _require(bool(leg_rows), "missing legacy_regression_rows")
  for raw in leg_rows:
    register(raw, is_legacy=True)

  prof = _as_dict(add.get("facts_only_profile_experiments"), "facts_only_profile_experiments")
  p_auth = _as_dict(prof.get("authority"), "facts_only_profile_experiments.authority")
  _require(p_auth.get("perf_verdict") == "facts_only", "perf_verdict must be facts_only")
  _require(p_auth.get("threshold_evaluated") is False, "threshold_evaluated must be false")
  _require(p_auth.get("thresholds") is None, "thresholds must be null")
  _require(p_auth.get("e3") == "NOT_EVALUATED", "e3 must be NOT_EVALUATED")
  _require(p_auth.get("d_variant") == "suspended", "d_variant must be suspended")
  _require(
    p_auth.get("forbid_theoretical_peak_as_measured") is True,
    "forbid_theoretical_peak_as_measured must be true",
  )
  _require(p_auth.get("retain_all_regressions") is True, "retain_all_regressions must be true")
  _require(p_auth.get("never_sum_overlapping_waits") is True, "never_sum_overlapping_waits must be true")
  _require(p_auth.get("temperatures") == ["cold", "warm"], "must include cold and warm")
  _require(p_auth.get("repetitions_per_temperature") == 3, "must run 3 repetitions per temperature")

  p_provs = _as_dict(prof.get("providers"), "facts_only_profile_experiments.providers")
  _require(
    set(p_provs) == EXPECTED_PROFILE_PROVIDERS,
    f"profile providers must be {sorted(EXPECTED_PROFILE_PROVIDERS)}, got {sorted(p_provs)}",
  )
  for pname, pval in p_provs.items():
    pobj = _as_dict(pval, f"profile.providers.{pname}")
    _require(pobj.get("target") != "cu_c2_n3_rvv", f"profile provider {pname} cannot enable D-variant")
    _require(pobj.get("rvv") == "original", f"profile provider {pname} must use original RVV only")

  workloads = _as_list(prof.get("workloads"), "profile.workloads")
  seen_wl: set[str] = set()
  for raw in workloads:
    row = register(raw)
    variants = _as_list(row.get("variants"), f"{row['id']}.variants")
    _require(
      bool(variants) and set(variants) <= EXPECTED_PROFILE_PROVIDERS,
      f"{row['id']}: invalid/D-variant profile variants {variants}",
    )
    seen_wl.add(row["id"])
  _require(
    seen_wl == EXPECTED_PROFILE_WORKLOADS,
    f"profile workloads mismatch: missing={sorted(EXPECTED_PROFILE_WORKLOADS - seen_wl)}",
  )

  ablations = _as_list(prof.get("ablations_and_controls"), "profile.ablations_and_controls")
  seen_ab: set[str] = set()
  for raw in ablations:
    seen_ab.add(register(raw)["id"])
  _require(
    seen_ab == EXPECTED_PROFILE_ABLATIONS,
    f"profile ablations/controls mismatch: missing={sorted(EXPECTED_PROFILE_ABLATIONS - seen_ab)}",
  )

  peaks = _as_list(prof.get("peak_diagnosis"), "profile.peak_diagnosis")
  _require(bool(peaks), "missing profile.peak_diagnosis")
  seen_peaks: set[str] = set()
  for raw in peaks:
    seen_peaks.add(register(raw)["id"])
  _require("prof_peak_per_instance_n1_to_n4" in seen_peaks, "missing prof_peak_per_instance_n1_to_n4")

  return rows, legacy_row_ids


def _check_traceability_and_cards(
  doc: dict[str, Any], rows: dict[str, dict[str, Any]], legacy_row_ids: set[str]
) -> None:
  trace = _as_list(doc.get("requirement_traceability"), "requirement_traceability")
  _require(bool(trace), "missing requirement_traceability")
  seen_reqs: set[str] = set()
  referenced_rows: set[str] = set()
  valid_cards = set(EXPECTED_CARDS)

  for raw in trace:
    entry = _as_dict(raw, "requirement_traceability[]")
    req_id = _as_str(entry.get("requirement_id"), "requirement_id")
    _require(req_id not in seen_reqs, f"duplicate requirement_id: {req_id}")
    seen_reqs.add(req_id)
    _require(
      entry.get("status") == "NOT_STARTED",
      f"{req_id}: invalid status {entry.get('status')!r} (must be NOT_STARTED in V4-01)",
    )
    ref_rows = _as_list(entry.get("rows"), f"{req_id}.rows")
    _require(bool(ref_rows), f"{req_id}: must reference >= 1 row")
    ref_ids: list[str] = []
    for rid in ref_rows:
      rid_s = _as_str(rid, f"{req_id}.rows[]")
      _require(rid_s.upper() not in FORBIDDEN_PADDING_TOKENS, f"{req_id}: forbidden PASS padding {rid_s}")
      _require(rid_s in rows, f"{req_id}: unknown row id {rid_s}")
      ref_ids.append(rid_s)
      referenced_rows.add(rid_s)
    _require(
      any(rid not in legacy_row_ids for rid in ref_ids),
      f"{req_id}: must reference at least one non-legacy v4 row",
    )
    if req_id not in ALLOWED_LEGACY_COREF_REQS:
      _require(
        all(rid not in legacy_row_ids for rid in ref_ids),
        f"{req_id}: legacy regression row cannot satisfy v4 requirement",
      )
    cexs = _as_list(entry.get("counterexamples"), f"{req_id}.counterexamples")
    _require(bool(cexs), f"{req_id}: must list >= 1 counterexample")
    cards = _as_list(entry.get("cards"), f"{req_id}.cards")
    _require(bool(cards) and set(cards) <= valid_cards, f"{req_id}: invalid cards {cards}")

  missing_reqs = sorted(set(EXPECTED_ALL_REQS) - seen_reqs)
  _require(not missing_reqs, f"missing required traceability entries: {missing_reqs}")

  orphaned = sorted((set(rows) - legacy_row_ids) - referenced_rows)
  _require(not orphaned, f"orphaned non-legacy rows not traced to any requirement: {orphaned}")

  # Check 28-card dependency DAG and strict serial ordering (Plan §8)
  graph = _as_list(doc.get("card_dependency_graph"), "card_dependency_graph")
  _require(len(graph) == len(EXPECTED_CARDS), "expected exact 28 cards V4-01..V4-28")
  deps: dict[str, list[str]] = {}
  for raw in graph:
    node = _as_dict(raw, "card_dependency_graph[]")
    cid = _as_str(node.get("card"), "card")
    _require(cid in valid_cards and cid not in deps, f"bad or duplicate card: {cid}")
    status = node.get("status")
    if cid == "V4-01":
      _require(status in ALLOWED_V4_01_CARD_STATUSES, f"V4-01: invalid status {status!r}")
    else:
      _require(status == "NOT_STARTED", f"{cid}: downstream card must be NOT_STARTED, got {status!r}")
    dep_list = _as_list(node.get("depends_on"), f"{cid}.depends_on")
    _require(set(dep_list) <= valid_cards, f"{cid}: invalid depends_on {dep_list}")
    deps[cid] = [str(d) for d in dep_list]
  _require(set(deps) == valid_cards, f"missing cards: {sorted(valid_cards - set(deps))}")
  _require(deps["V4-01"] == [], "V4-01 must have empty depends_on")
  for idx in range(2, 29):
    cur = f"V4-{idx:02d}"
    prev = f"V4-{idx - 1:02d}"
    _require(
      prev in deps[cur],
      f"{cur}: violates Plan §8 serial execution (missing predecessor {prev} in depends_on)",
    )

  state: dict[str, int] = {}

  def visit(c: str) -> None:
    st = state.get(c, 0)
    if st == 1:
      raise TraceabilityError(f"cycle detected in card_dependency_graph at {c}")
    if st == 2:
      return
    state[c] = 1
    for parent in deps[c]:
      visit(parent)
    state[c] = 2

  for c in EXPECTED_CARDS:
    visit(c)

  # Check signoff boundaries
  bounds = _as_dict(doc.get("signoff_boundaries"), "signoff_boundaries")
  for flag in (
    "serial_card_execution",
    "forbid_aggregate_pass_padding",
    "forbid_early_five_example_signoff",
    "interface_seal_does_not_grant_execution",
    "execution_does_not_grant_perf_threshold",
    "v4_22_v4_23_sign_diagnostic_completeness_only",
    "v4_24_is_hard_capability_gate",
    "final_signoff_requires_explicit_user_trace_review",
  ):
    _require(bounds.get(flag) is True, f"signoff_boundaries.{flag} must be true")
  _require(
    bounds.get("max_machine_and_reviewer_state") == "READY_FOR_USER_TRACE_REVIEW",
    "max_machine_and_reviewer_state must be READY_FOR_USER_TRACE_REVIEW",
  )
  _require(bounds.get("final_signoff_card") == "V4-28", "final_signoff_card must be V4-28")
  vp = _as_list(bounds.get("verdict_precedence"), "verdict_precedence")
  actual_vp = tuple((v["verdict"], v["exit_code"], v["priority"]) for v in vp if isinstance(v, dict))
  _require(actual_vp == EXPECTED_VERDICT_ORDER, f"verdict_precedence mismatch: {actual_vp}")
  non_goals = _as_list(bounds.get("non_goals"), "signoff_boundaries.non_goals")
  missing_ng = sorted(EXPECTED_NON_GOALS - set(non_goals))
  _require(not missing_ng, f"missing signoff_boundaries.non_goals: {missing_ng}")


def validate_traceability(doc: dict[str, Any], *, repo: Path = REPO) -> dict[str, Any]:
  """Validate a parsed V4-01 traceability document against all repository and contract invariants."""
  _require(isinstance(doc, dict), "traceability matrix must be a mapping")
  _require(doc.get("schema") == SCHEMA, f"expected schema {SCHEMA!r}, got {doc.get('schema')!r}")
  _require(doc.get("card") == "V4-01", "card must be V4-01")
  _check_authority_and_seals(doc, repo)
  _check_resources(doc, repo)
  rows, legacy_row_ids = _collect_all_rows(doc)
  _check_traceability_and_cards(doc, rows, legacy_row_ids)
  return {
    "schema": "cn_cu_v4_traceability_check/v1",
    "pass": True,
    "card": "V4-01",
    "counts": {
      "requirements_traced": len(doc["requirement_traceability"]),
      "total_rows": len(rows),
      "legacy_regression_rows": len(legacy_row_ids),
      "five_example_pairs": len(doc["mandatory_independent_groups"]["five_examples_15_pairs"]),
      "per_instance_lmd_witnesses": sum(
        len(r["required_instances"]) for r in doc["mandatory_independent_groups"]["per_instance_triple_lmd"]
      ),
      "continuous_cancel_reset_rows": len(
        doc["mandatory_independent_groups"]["continuous_cancel_reset_reuse"]
      ),
      "cards": len(doc["card_dependency_graph"]),
    },
  }


def main(argv: list[str] | None = None) -> int:
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument("--matrix", type=Path, default=DEFAULT_MATRIX)
  parser.add_argument("--check", action="store_true", required=True)
  parser.add_argument("--out", type=Path, default=None)
  args = parser.parse_args(argv)
  raw = args.matrix.read_bytes()
  doc = yaml.safe_load(raw)
  summary = validate_traceability(doc, repo=REPO)
  summary["matrix_path"] = args.matrix.resolve().relative_to(REPO).as_posix()
  summary["matrix_sha256"] = hashlib.sha256(raw).hexdigest()
  text = json.dumps(summary, indent=2, sort_keys=True) + "\n"
  if args.out is not None:
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(text, encoding="utf-8")
  sys.stdout.write(text)
  return 0


if __name__ == "__main__":
  raise SystemExit(main())
