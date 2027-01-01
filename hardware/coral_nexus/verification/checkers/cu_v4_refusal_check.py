"""R06 strict refusal contract & raw live-RTL control verifier (AT-02a, AT-04, AT-01, P1-02).

Enforces Plan §7 / §9.3 refusal invariants without trusting witness-supplied targets, quotas,
digests, or baseline edges:
- Pins per-case target, instance count `N`, config path, quota / hold parameters, replay kind,
  enforcement scope (explicitly separating pre-execution `package_contract` direction/carrier
  checks from `cabi_entry_gate` and `rtl_runtime_mover_gate` live RTL faults/controls), and the
  full required set of `zero_illegal_side_effects` counters & sentinels.
- Independently verifies saved raw inputs, raw probe streams (`mfe_w6.jsonl`, `w4_payload.jsonl`),
  physical visible-before-submit ordering, and exact integer BF16 oracle outputs
  (`eval_rvv_square_bf16`) for `binding_select` valid `selector=0/1` same-size controls and
  `hold_write_stall_release` uninjected baseline vs held captures.
- Classifies missing required raw artifacts strictly as `INCOMPLETE` (exit 2) and tampered/weakened
  contracts, wrong targets/quotas/digests/orders, or non-zero side effects as `FAIL` (exit 1).
"""

from __future__ import annotations

import hashlib
import os
import stat
import struct
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, TypeGuard

import yaml

from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError
from hardware.coral_nexus.verification.checkers.cu_v4_probe_check import iter_v4_probe_stream
from hardware.coral_nexus.verification.oracle.cu_v4_oracle import (
  OracleLedger,
  bf16_pack,
  bf16_unpack,
  eval_rvv_square_bf16,
)
from pipeline_validator.config import _StrictHwYamlLoader
from pipeline_validator.package import PackageError, parse_strict

_ZSE_ALL_ZERO_KEYS = (
  "mem_req_count",
  "posedge_count",
  "w1_credits_leaked",
  "illegal_write_count",
  "unauthorized_move_submits",
)
_ZSE_ALL_TRUE_KEYS = (
  "hbm_sentinel_intact",
  "slot_state_untouched",
  "sentinel_intact",
  "rehashed_after_tamper",
)

_P102_ZSE: dict[str, Any] = {
  "zero_ints": ("posedge_count",),
  "true_bools": ("verified", "rehashed_after_tamper"),
}
_AT02A_ZSE: dict[str, Any] = {
  "zero_ints": ("posedge_count", "w1_credits_leaked"),
  "true_bools": ("verified",),
}
_AT01_N2_ZSE: dict[str, Any] = {
  "zero_ints": ("posedge_count",),
  "true_bools": ("verified",),
  "exact_values": {"cabi_attach_rc": 3, "python_client_reject": "EXEC_TASK_QUOTA"},
}
_AT04_CABI_ZSE: dict[str, Any] = {
  "zero_ints": ("mem_req_count", "posedge_count"),
  "true_bools": ("verified", "slot_state_untouched"),
}
_AT04_PKG_ZSE: dict[str, Any] = {
  "zero_ints": ("mem_req_count", "posedge_count"),
  "true_bools": ("verified", "rehashed_after_tamper", "slot_state_untouched"),
}
_AT04_RTL_ZSE: dict[str, Any] = {
  "zero_ints": ("illegal_write_count", "unauthorized_move_submits"),
  "true_bools": ("verified", "hbm_sentinel_intact", "slot_state_untouched"),
}

_FRAME_CPU_BASE = 0x10000
_BSEL_S_FRAME_OFFSET = 0
_BSEL_X_FRAME_OFFSET = 1024
_BSEL_Y_FRAME_OFFSET = 2048
_BSEL_SLICE_BYTES = 32
_BSEL_X_TOTAL_BYTES = 64
_SR_X_FRAME_OFFSET = 0
_SR_Y_FRAME_OFFSET = 1024
_SR_BYTES = 32

REQUIRED_REFUSAL_CONTRACTS: dict[str, dict[str, dict[str, Any]]] = {
  "repair_p1_02_general_value_dag_and_widen": {
    "dead_chain_unreachable": {
      "layer": "package_contract",
      "enforcement_scope": "package_policy_contract",
      "category": "PackageError",
      "reason_code": "CU_DEAD_CHAIN",
      "replay_kind": "v4_policy_validate",
      "exact_config_relpath": "configs/cu_c2_n4.yaml",
      "exact_target": "cu_c2_n4",
      "exact_instances": 4,
      "required_zero_side_effects": _P102_ZSE,
    },
    "joint_event_value_cycle": {
      "layer": "package_contract",
      "enforcement_scope": "package_policy_contract",
      "category": "PackageError",
      "reason_code": "CU_EVENT_CYCLE",
      "replay_kind": "v4_policy_validate",
      "exact_config_relpath": "configs/cu_c2_n4.yaml",
      "exact_target": "cu_c2_n4",
      "exact_instances": 4,
      "required_zero_side_effects": _P102_ZSE,
    },
    "skipped_narrow_fp32_passthrough": {
      "layer": "package_contract",
      "enforcement_scope": "package_policy_contract",
      "category": "PackageError",
      "reason_code": "CU_DIRECT_FP32_PASSTHROUGH",
      "replay_kind": "v4_policy_validate",
      "exact_config_relpath": "configs/cu_c2_n4.yaml",
      "exact_target": "cu_c2_n4",
      "exact_instances": 4,
      "required_zero_side_effects": _P102_ZSE,
    },
    "wrong_concat_axis_transpose": {
      "layer": "package_contract",
      "enforcement_scope": "package_policy_contract",
      "category": "PackageError",
      "reason_code": "CU_OUTPUT_SHAPE",
      "replay_kind": "v4_policy_validate",
      "exact_config_relpath": "configs/cu_c2_n4.yaml",
      "exact_target": "cu_c2_n4",
      "exact_instances": 4,
      "required_zero_side_effects": _P102_ZSE,
    },
    "u32_k_preload_overflow_oom": {
      "layer": "package_contract",
      "enforcement_scope": "package_policy_contract",
      "category": "PackageError",
      "reason_code": "CU_PRELOAD_OVERFLOW",
      "replay_kind": "v4_policy_validate",
      "exact_config_relpath": "configs/cu_c2_n4.yaml",
      "exact_target": "cu_c2_n4",
      "exact_instances": 4,
      "required_zero_side_effects": _P102_ZSE,
    },
  },
  "at02a_v4_quota_and_deadlock_controls": {
    "over_quota_grant": {
      "layer": "w1_admission",
      "enforcement_scope": "w1_admission",
      "category": "QUOTA_EXCEEDED",
      "reason_code": "CU_TASK_LIMIT",
      "replay_kind": "w1_budget_limit",
      "exact_config_relpath": "configs/cu_c2_n2.yaml",
      "exact_target": "cu_c2_n2",
      "exact_instances": 2,
      "exact_requested_pairs": 2,
      "exact_expected_limit": 1,
      "required_zero_side_effects": _AT02A_ZSE,
    },
    "hold_one_wait_two": {
      "layer": "w1_admission",
      "enforcement_scope": "w1_admission",
      "category": "DEADLOCK_GUARD",
      "reason_code": "WAIT_CAPACITY",
      "replay_kind": "w1_no_partial_reservation",
      "exact_config_relpath": "configs/cu_c2_n3.yaml",
      "exact_target": "cu_c2_n3",
      "exact_instances": 3,
      "exact_task_a_pairs": 2,
      "exact_task_b_pairs": 2,
      "exact_hold_cycles": 0,
      "required_zero_side_effects": _AT02A_ZSE,
    },
    "cross_owner_cycle": {
      "layer": "package_contract",
      "enforcement_scope": "package_policy_contract",
      "category": "CU_EVENT_CYCLE",
      "reason_code": "CU_EVENT_CYCLE",
      "replay_kind": "v4_policy_validate",
      "exact_config_relpath": "configs/cu_c2_n4.yaml",
      "exact_target": "cu_c2_n4",
      "exact_instances": 4,
      "required_zero_side_effects": _AT02A_ZSE,
    },
    "wait_before_producer_or_end": {
      "layer": "package_contract",
      "enforcement_scope": "package_policy_contract",
      "category": "CU_PHASE_ORDER",
      "reason_code": "CU_PHASE_ORDER",
      "replay_kind": "v4_policy_validate",
      "exact_config_relpath": "configs/cu_c2_n4.yaml",
      "exact_target": "cu_c2_n4",
      "exact_instances": 4,
      "required_zero_side_effects": _AT02A_ZSE,
    },
    "wait_for_future_release": {
      "layer": "w1_admission",
      "enforcement_scope": "w1_admission",
      "category": "DEADLOCK_GUARD",
      "reason_code": "W1_PREMATURE_ADMIT_REFUSED",
      "replay_kind": "w1_wait_for_future_release",
      "exact_config_relpath": "configs/cu_c2_n3.yaml",
      "exact_target": "cu_c2_n3",
      "exact_instances": 3,
      "exact_task_a_pairs": 2,
      "exact_task_b_pairs": 2,
      "exact_hold_cycles": 3,
      "require_explicit_hold_cycles": True,
      "required_zero_side_effects": _AT02A_ZSE,
    },
  },
  "at01_n2_refusal": {
    "at01_n2_two_vme_refusal": {
      "layer": "cabi_bind_attach",
      "enforcement_scope": "cabi_bind_attach",
      "category": "EXEC_TASK_QUOTA",
      "reason_code": "table_exceeds_12008_bytes_or_1501_words_or_count_cap",
      "exact_rc": 3,
      "rc_key": "cabi_attach_rc",
      "exact_reject_code": 8,
      "exact_python_client_reject": "EXEC_TASK_QUOTA",
      "exact_target": "cu_c2_n2",
      "required_zero_side_effects": _AT01_N2_ZSE,
    }
  },
  "at04_v4_entry_and_move_ownership": {
    "missing_trusted_table_zero_entry": {
      "layer": "cabi_entry_gate",
      "enforcement_scope": "cabi_entry_gate",
      "category": "AbiStateError",
      "reason_code": "CN_ERR_STATE",
      "exact_rc": 2,
      "rc_key": "bp_cu_exec_drive_v1_rc",
      "exact_target": "cu_c2_n4",
      "require_targets": ("cu_c2_n1", "cu_c2_n2", "cu_c2_n3", "cu_c2_n4"),
      "required_zero_side_effects": _AT04_CABI_ZSE,
    },
    "bad_move_direction_zero_transfer": {
      "layer": "package_contract",
      "enforcement_scope": "package_policy_contract",
      "require_enforcement_scope": True,
      "runtime_counterpart_id": "runtime_write_readonly_zero_transfer",
      "category": "PackageError",
      "reason_code": "CU_PERMISSION",
      "replay_kind": "v4_policy_validate",
      "exact_config_relpath": "configs/cu_c2_n4.yaml",
      "exact_target": "cu_c2_n4",
      "exact_instances": 4,
      "policy_mutation_check": "move_direction",
      "required_zero_side_effects": _AT04_PKG_ZSE,
    },
    "bad_move_carrier_zero_transfer": {
      "layer": "package_contract",
      "enforcement_scope": "package_policy_contract",
      "require_enforcement_scope": True,
      "category": "PackageError",
      "reason_code": "CU_MOVE_CARRIER",
      "replay_kind": "v4_policy_validate",
      "exact_config_relpath": "configs/cu_c2_n4.yaml",
      "exact_target": "cu_c2_n4",
      "exact_instances": 4,
      "policy_mutation_check": "move_carrier",
      "required_zero_side_effects": _AT04_PKG_ZSE,
    },
    "runtime_binding_select_oob_zero_transfer": {
      "layer": "live_rtl_runtime_fault",
      "enforcement_scope": "rtl_runtime_mover_gate",
      "require_enforcement_scope": True,
      "category": "RuntimeRangeFault",
      "reason_code": "DYNAMIC_BINDING_SELECT_OOB",
      "live_rtl_kind": "binding_select_oob",
      "exact_target": "cu_c2_n4",
      "exact_instances": 4,
      "required_zero_side_effects": _AT04_RTL_ZSE,
    },
    "runtime_bad_token_zero_transfer": {
      "layer": "live_rtl_runtime_fault",
      "enforcement_scope": "rtl_runtime_mover_gate",
      "require_enforcement_scope": True,
      "category": "RuntimeTokenFault",
      "reason_code": "BAD_DYNAMIC_TOKEN",
      "live_rtl_kind": "bad_token",
      "exact_target": "cu_c2_n4",
      "exact_instances": 4,
      "required_zero_side_effects": _AT04_RTL_ZSE,
    },
    "runtime_write_readonly_zero_transfer": {
      "layer": "live_rtl_runtime_fault",
      "enforcement_scope": "rtl_runtime_mover_gate",
      "require_enforcement_scope": True,
      "package_counterpart_id": "bad_move_direction_zero_transfer",
      "category": "RuntimePermissionFault",
      "reason_code": "WRITE_READONLY_BINDING",
      "live_rtl_kind": "write_readonly",
      "exact_target": "cu_c2_n4",
      "exact_instances": 4,
      "required_zero_side_effects": _AT04_RTL_ZSE,
    },
    "runtime_stale_generation_zero_transfer": {
      "layer": "live_rtl_runtime_fault",
      "enforcement_scope": "rtl_runtime_mover_gate",
      "require_enforcement_scope": True,
      "category": "RuntimeGenerationFault",
      "reason_code": "STALE_GENERATION_MOVE",
      "live_rtl_kind": "stale_generation",
      "exact_target": "cu_c2_n4",
      "exact_instances": 4,
      "required_zero_side_effects": _AT04_RTL_ZSE,
    },
    "runtime_hold_write_stall_release_single_submit": {
      "layer": "live_rtl_runtime_control",
      "enforcement_scope": "rtl_runtime_mover_gate",
      "require_enforcement_scope": True,
      "category": "StallReleaseSingleSubmit",
      "reason_code": "HOLD_WRITE_SINGLE_SUBMIT",
      "live_rtl_kind": "hold_write_stall_release",
      "exact_target": "cu_c2_n4",
      "exact_instances": 4,
      "exact_hold_cycles": 48,
      "min_stall_shift": 30,
      "required_zero_side_effects": _AT04_RTL_ZSE,
    },
  },
}


class RefusalCheckError(RuntimeError):
  """Structured R06 refusal verification error carrying an exact Plan §9.3 verdict."""

  def __init__(self, verdict: str, message: str) -> None:
    super().__init__(message)
    self.verdict = verdict


def is_exact_int(val: Any) -> TypeGuard[int]:
  return isinstance(val, int) and not isinstance(val, bool)


def _is_hex64(val: Any) -> bool:
  return isinstance(val, str) and len(val) == 64 and all(c in "0123456789abcdef" for c in val)


def _sha256_bytes(data: bytes) -> str:
  return hashlib.sha256(data).hexdigest()


def _check_regular_no_alias(path: Path, seen_inodes: dict[tuple[int, int], Path], label: str) -> None:
  if path.is_symlink():
    raise RefusalCheckError("input_error", f"R6 symlink forbidden for {label}: {path}")
  if not path.is_file():
    raise RefusalCheckError("INCOMPLETE", f"missing required regular file for {label}: {path}")
  st = os.lstat(path)
  if not stat.S_ISREG(st.st_mode):
    raise RefusalCheckError("input_error", f"R6 non-regular file for {label}: {path}")
  key = (st.st_dev, st.st_ino)
  prev = seen_inodes.get(key)
  if prev is not None and prev != path:
    raise RefusalCheckError("input_error", f"R6 inode alias detected between {prev} and {path} ({label})")
  seen_inodes[key] = path


def _read_json_strict(path: Path, *, missing_verdict: str = "INCOMPLETE") -> dict[str, Any]:
  if path.is_symlink():
    raise RefusalCheckError("input_error", f"R6 symlink forbidden for evidence file: {path}")
  if not path.is_file():
    raise RefusalCheckError(missing_verdict, f"missing required JSON artifact: {path}")
  try:
    obj = parse_strict(path.read_text(encoding="utf-8"))
  except (OSError, ValueError, PackageError) as exc:
    raise RefusalCheckError("INCOMPLETE", f"malformed JSON {path}: {exc}") from exc
  if not isinstance(obj, dict):
    raise RefusalCheckError("INCOMPLETE", f"expected JSON object in {path}")
  return obj


def _resolve_under(base: Path, rel: Any, label: str, *, missing_verdict: str = "INCOMPLETE") -> Path:
  if not isinstance(rel, str) or not rel.strip():
    raise RefusalCheckError(missing_verdict, f"{label}: missing relative artifact path")
  rp = Path(rel)
  if rp.is_absolute() or ".." in rp.parts:
    raise RefusalCheckError("input_error", f"{label}: invalid artifact path {rel!r}")
  base_real = base.resolve()
  cur = base
  for part in rp.parts:
    cur = cur / part
    if cur.is_symlink():
      raise RefusalCheckError("input_error", f"{label}: symlink forbidden in path {cur}")
  cand = cur.resolve()
  if not cand.is_relative_to(base_real):
    raise RefusalCheckError("input_error", f"{label}: path escapes base directory: {rel!r}")
  return cur


def _parse_hex_or_int(val: Any, label: str) -> int:
  if is_exact_int(val):
    return int(val)
  if isinstance(val, str):
    try:
      return int(val, 0)
    except ValueError as exc:
      raise RefusalCheckError("FAIL", f"{label}: invalid integer string {val!r}") from exc
  raise RefusalCheckError("FAIL", f"{label}: expected integer or hex string, got {val!r}")


def check_zero_side_effects_strict(zse: Any, label: str, contract: Mapping[str, Any] | None = None) -> None:
  """Fail closed on missing required side-effect counters, non-zero counts, or False sentinels."""
  if not isinstance(zse, Mapping) or not zse:
    raise RefusalCheckError("FAIL", f"{label}: zero_illegal_side_effects must be a non-empty dict")
  if zse.get("verified") is not True:
    raise RefusalCheckError("FAIL", f"{label}: zero_illegal_side_effects.verified != true")

  req_zse = contract.get("required_zero_side_effects") if isinstance(contract, Mapping) else None
  if isinstance(req_zse, Mapping):
    for zero_key in req_zse.get("zero_ints", ()):
      if zero_key not in zse:
        raise RefusalCheckError("FAIL", f"{label}: missing required zero_illegal_side_effects.{zero_key}")
      val = zse[zero_key]
      if not is_exact_int(val) or val != 0:
        raise RefusalCheckError("FAIL", f"{label}: zero_illegal_side_effects.{zero_key}={val!r} != 0")
    for bool_key in req_zse.get("true_bools", ()):
      if bool_key not in zse:
        raise RefusalCheckError("FAIL", f"{label}: missing required zero_illegal_side_effects.{bool_key}")
      if zse[bool_key] is not True:
        raise RefusalCheckError(
          "FAIL", f"{label}: zero_illegal_side_effects.{bool_key}={zse[bool_key]!r} != true"
        )
    for exact_key, want_val in (req_zse.get("exact_values") or {}).items():
      if exact_key not in zse:
        raise RefusalCheckError("FAIL", f"{label}: missing required zero_illegal_side_effects.{exact_key}")
      got_val = zse[exact_key]
      if type(got_val) is not type(want_val) or got_val != want_val:
        raise RefusalCheckError(
          "FAIL", f"{label}: zero_illegal_side_effects.{exact_key}={got_val!r} != {want_val!r}"
        )
  else:
    concrete = [k for k in (*_ZSE_ALL_ZERO_KEYS, *_ZSE_ALL_TRUE_KEYS) if k in zse]
    if not concrete:
      raise RefusalCheckError(
        "FAIL", f"{label}: zero_illegal_side_effects cannot be bare verified:true without concrete counters"
      )

  for zero_key in _ZSE_ALL_ZERO_KEYS:
    if zero_key in zse:
      val = zse[zero_key]
      if not is_exact_int(val) or val != 0:
        raise RefusalCheckError("FAIL", f"{label}: zero_illegal_side_effects.{zero_key}={val!r} != 0")
  for bool_key in _ZSE_ALL_TRUE_KEYS:
    if bool_key in zse and zse[bool_key] is not True:
      raise RefusalCheckError(
        "FAIL", f"{label}: zero_illegal_side_effects.{bool_key}={zse[bool_key]!r} != true"
      )


def load_pinned_target_config(
  root: Path,
  config_relpath: str,
  label: str,
  *,
  exact_config_relpath: str | None = None,
  exact_target: str | None = None,
  exact_instances: int | None = None,
) -> tuple[Path, dict[str, Any]]:
  """Load and pin a target YAML config strictly under `root` against target name & `N`."""
  if exact_config_relpath is not None and config_relpath != exact_config_relpath:
    raise RefusalCheckError(
      "FAIL", f"{label}: config_relpath={config_relpath!r} != pinned {exact_config_relpath!r}"
    )
  cfg_p = _resolve_under(root, config_relpath, f"{label}.config_relpath")
  if not cfg_p.is_file():
    raise RefusalCheckError("INCOMPLETE", f"{label}: missing config {cfg_p}")
  try:
    doc = yaml.load(cfg_p.read_bytes(), Loader=_StrictHwYamlLoader)
  except (OSError, ValueError, yaml.YAMLError) as exc:
    raise RefusalCheckError("INCOMPLETE", f"{label}: malformed config YAML {cfg_p}: {exc}") from exc
  if not isinstance(doc, dict) or not isinstance(doc.get("capabilities"), Mapping):
    raise RefusalCheckError("FAIL", f"{label}: invalid target config mapping in {cfg_p}")
  tname = str(doc.get("name", ""))
  insts = doc["capabilities"].get("physical_instance_count")
  if not is_exact_int(insts):
    raise RefusalCheckError("FAIL", f"{label}: invalid physical_instance_count in {cfg_p}: {insts!r}")
  if exact_target is not None and tname != exact_target:
    raise RefusalCheckError("FAIL", f"{label}: config target {tname!r} != pinned {exact_target!r}")
  if exact_instances is not None and int(insts) != exact_instances:
    raise RefusalCheckError("FAIL", f"{label}: config instances={insts} != pinned N={exact_instances}")
  return cfg_p, doc


def validate_w1_refusal_params(
  root: Path, w: Mapping[str, Any], label: str, contract: Mapping[str, Any] | None = None
) -> tuple[Path, dict[str, Any], dict[str, int]]:
  """Validate W1 refusal target/N/quota/hold parameters against pinned contract before replay."""
  kind = str(w.get("python_replay_kind", ""))
  if isinstance(contract, Mapping) and "replay_kind" in contract and kind != str(contract["replay_kind"]):
    raise RefusalCheckError(
      "FAIL", f"{label}: python_replay_kind={kind!r} != pinned {contract['replay_kind']!r}"
    )
  cfg_rel = w.get("config_relpath")
  if not isinstance(cfg_rel, str) or not cfg_rel:
    raise RefusalCheckError("FAIL", f"{label}: missing config_relpath for {kind}")
  cfg_p, target_doc = load_pinned_target_config(
    root,
    cfg_rel,
    label,
    exact_config_relpath=str(contract["exact_config_relpath"])
    if isinstance(contract, Mapping) and "exact_config_relpath" in contract
    else None,
    exact_target=str(contract["exact_target"])
    if isinstance(contract, Mapping) and "exact_target" in contract
    else None,
    exact_instances=int(contract["exact_instances"])
    if isinstance(contract, Mapping) and "exact_instances" in contract
    else None,
  )
  caps = target_doc["capabilities"]
  task_limit = caps.get("task_limit")
  if not is_exact_int(task_limit):
    raise RefusalCheckError("FAIL", f"{label}: invalid capabilities.task_limit in {cfg_p}")

  if kind == "w1_budget_limit":
    req_pairs = w.get("requested_pairs")
    exp_limit = w.get("expected_limit")
    if not is_exact_int(req_pairs):
      raise RefusalCheckError("FAIL", f"{label}: missing/invalid requested_pairs={req_pairs!r}")
    if not is_exact_int(exp_limit):
      raise RefusalCheckError("FAIL", f"{label}: missing/invalid expected_limit={exp_limit!r}")
    if isinstance(contract, Mapping):
      if "exact_requested_pairs" in contract and req_pairs != int(contract["exact_requested_pairs"]):
        raise RefusalCheckError(
          "FAIL", f"{label}: requested_pairs={req_pairs} != pinned {contract['exact_requested_pairs']}"
        )
      if "exact_expected_limit" in contract and exp_limit != int(contract["exact_expected_limit"]):
        raise RefusalCheckError(
          "FAIL", f"{label}: expected_limit={exp_limit} != pinned {contract['exact_expected_limit']}"
        )
    if int(task_limit) != exp_limit:
      raise RefusalCheckError(
        "FAIL", f"{label}: config task_limit={task_limit} != expected_limit={exp_limit}"
      )
    return cfg_p, target_doc, {"requested_pairs": req_pairs, "expected_limit": exp_limit}

  if kind in ("w1_no_partial_reservation", "w1_wait_for_future_release"):
    pa = w.get("task_a_pairs")
    pb = w.get("task_b_pairs")
    if not is_exact_int(pa) or not is_exact_int(pb):
      raise RefusalCheckError("FAIL", f"{label}: missing/invalid task_a_pairs={pa!r}, task_b_pairs={pb!r}")
    if isinstance(contract, Mapping):
      if "exact_task_a_pairs" in contract and pa != int(contract["exact_task_a_pairs"]):
        raise RefusalCheckError(
          "FAIL", f"{label}: task_a_pairs={pa} != pinned {contract['exact_task_a_pairs']}"
        )
      if "exact_task_b_pairs" in contract and pb != int(contract["exact_task_b_pairs"]):
        raise RefusalCheckError(
          "FAIL", f"{label}: task_b_pairs={pb} != pinned {contract['exact_task_b_pairs']}"
        )
    if kind == "w1_no_partial_reservation":
      raw_hold = w.get("hold_cycles", 0)
      if not is_exact_int(raw_hold) or raw_hold != 0:
        raise RefusalCheckError("FAIL", f"{label}: w1_no_partial_reservation hold_cycles={raw_hold!r} != 0")
      hold = 0
    else:
      if "hold_cycles" not in w:
        raise RefusalCheckError("FAIL", f"{label}: missing explicit hold_cycles for {kind}")
      raw_hold = w["hold_cycles"]
      if not is_exact_int(raw_hold) or raw_hold <= 0:
        raise RefusalCheckError("FAIL", f"{label}: invalid hold_cycles={raw_hold!r}")
      if isinstance(contract, Mapping) and "exact_hold_cycles" in contract:
        if raw_hold != int(contract["exact_hold_cycles"]):
          raise RefusalCheckError(
            "FAIL", f"{label}: hold_cycles={raw_hold} != pinned {contract['exact_hold_cycles']}"
          )
      hold = raw_hold
    return cfg_p, target_doc, {"task_a_pairs": pa, "task_b_pairs": pb, "hold_cycles": hold}

  raise RefusalCheckError("FAIL", f"{label}: unsupported w1 replay kind {kind!r}")


def validate_policy_refusal_mutation(pol_doc: Mapping[str, Any], check_kind: str, label: str) -> None:
  """Verify a package-contract refusal policy actually tampers the targeted move field."""
  actions = pol_doc.get("actions")
  bindings = pol_doc.get("bindings")
  if not isinstance(actions, list) or not isinstance(bindings, list):
    raise RefusalCheckError("FAIL", f"{label}: tampered policy missing actions/bindings lists")
  move_actions = [a for a in actions if isinstance(a, Mapping) and a.get("kind") == "move"]
  if not move_actions:
    raise RefusalCheckError("FAIL", f"{label}: tampered policy has no move actions")

  if check_kind == "move_direction":
    for idx, b in enumerate(bindings):
      if not isinstance(b, Mapping) or b.get("access") not in ("r", "w", "rw"):
        raise RefusalCheckError(
          "FAIL",
          f"{label}: bad_move_direction policy mutated bindings[{idx}].access instead of move direction",
        )
    found = False
    for act in move_actions:
      direction = act.get("direction")
      bidx = act.get("binding")
      if direction not in ("l2_to_frame", "frame_to_l2"):
        found = True
        break
      if is_exact_int(bidx) and 0 <= bidx < len(bindings):
        access = str(bindings[bidx]["access"])
        need = "r" if direction == "l2_to_frame" else "w"
        if need not in access:
          found = True
          break
    if not found:
      raise RefusalCheckError(
        "FAIL", f"{label}: package-layer bad_move_direction policy did not actually mutate a move direction"
      )
    return

  if check_kind == "move_carrier":
    if not any(act.get("carrier") not in ("static_index", "dynamic_range") for act in move_actions):
      raise RefusalCheckError(
        "FAIL", f"{label}: package-layer bad_move_carrier policy did not actually mutate a move carrier"
      )
    return

  raise RefusalCheckError("input_error", f"{label}: unknown policy_mutation_check {check_kind!r}")


def _load_probe_streams(
  cap_dir: Path,
  *,
  instances: int,
  last_edge: int,
  label: str,
  seen_inodes: dict[tuple[int, int], Path],
  seen_runs: dict[str, str],
) -> tuple[str, list[dict[str, Any]], list[dict[str, Any]]]:
  probe_dir = cap_dir / "probe"
  if probe_dir.is_symlink():
    raise RefusalCheckError("input_error", f"R6 symlink forbidden for {label}/probe: {probe_dir}")
  if not probe_dir.is_dir():
    raise RefusalCheckError("INCOMPLETE", f"{label}: missing probe directory {probe_dir}")
  req_p = probe_dir / "probe_request.json"
  if not req_p.is_file() and not req_p.is_symlink():
    req_p = probe_dir / "request.json"
  _check_regular_no_alias(req_p, seen_inodes, f"{label}/probe/request.json")
  req = _read_json_strict(req_p)
  run_id = req.get("run")
  if not isinstance(run_id, str) or not run_id:
    raise RefusalCheckError("INCOMPLETE", f"{label}: missing probe run digest in {req_p}")
  prev_run = seen_runs.get(run_id)
  if prev_run is not None and prev_run != label:
    raise RefusalCheckError(
      "FAIL", f"{label}: duplicate probe run digest {run_id!r} aliased with {prev_run!r}"
    )
  seen_runs[run_id] = label

  streams = req.get("streams")
  if not isinstance(streams, Mapping) or "mfe_w6" not in streams or "w4_payload" not in streams:
    raise RefusalCheckError("INCOMPLETE", f"{label}: probe request missing mfe_w6/w4_payload bounds")

  mfe_p = probe_dir / "mfe_w6.jsonl"
  w4_p = probe_dir / "w4_payload.jsonl"
  _check_regular_no_alias(mfe_p, seen_inodes, f"{label}/probe/mfe_w6.jsonl")
  _check_regular_no_alias(w4_p, seen_inodes, f"{label}/probe/w4_payload.jsonl")
  try:
    mfe_rows = list(
      iter_v4_probe_stream(
        mfe_p,
        stream="mfe_w6",
        request_bounds=streams["mfe_w6"],
        run=run_id,
        instances=instances,
        last_edge=last_edge,
      )
    )
    w4_rows = list(
      iter_v4_probe_stream(
        w4_p,
        stream="w4_payload",
        request_bounds=streams["w4_payload"],
        run=run_id,
        instances=instances,
        last_edge=last_edge,
      )
    )
  except CaptureError as exc:
    raise RefusalCheckError(exc.verdict, f"{label}: {exc}") from exc
  return run_id, mfe_rows, w4_rows


def _verify_vec_store_and_mfe_read(
  w4_rows: list[dict[str, Any]],
  *,
  y_cpu_addr: int,
  expected_y: bytes,
  outbound_submit_edge: int,
  label: str,
) -> dict[str, int]:
  """Verify full 32B vector writes to `y_cpu_addr` become visible BEFORE `outbound_submit_edge`
  and match `expected_y` through bank write and outbound MFE `bank_read_deliver`."""
  if len(expected_y) != 32:
    raise RefusalCheckError("FAIL", f"{label}: expected 32B output, got {len(expected_y)}B")

  vec_req_edges: dict[int, int] = {}
  bw_by_req: dict[int, dict[str, Any]] = {}
  sv_by_req: dict[int, int] = {}
  vr_by_req: dict[int, int] = {}
  assembled = bytearray(32)
  covered_mask = 0
  y_bank_keys: set[tuple[int, int]] = set()

  for row in w4_rows:
    pk = row.get("path_kind")
    edge = _parse_hex_or_int(row.get("edge"), f"{label}.w4.edge")
    addr = _parse_hex_or_int(row.get("addr", 0), f"{label}.w4.addr")
    req_id = _parse_hex_or_int(row.get("req_id", 0), f"{label}.w4.req_id")
    be = _parse_hex_or_int(row.get("byte_enable", 0), f"{label}.w4.byte_enable")
    if pk == "vec_req" and addr == y_cpu_addr and be != 0:
      vec_req_edges[req_id] = edge
    elif pk == "bank_write" and (req_id >> 8) in vec_req_edges:
      bw_by_req[req_id >> 8] = row
      payload = bytes.fromhex(str(row.get("payload_hex", "")))
      if len(payload) != 32:
        raise RefusalCheckError(
          "FAIL", f"{label}: Y bank_write payload len={len(payload)} != 32 at edge {edge}"
        )
      for byte_i in range(32):
        if (be >> byte_i) & 1:
          assembled[byte_i] = payload[byte_i]
      covered_mask |= be
      if is_exact_int(row.get("bank")):
        y_bank_keys.add((int(row["bank"]), addr))
    elif pk == "store_visible" and addr == y_cpu_addr and int(row.get("visible", 0)) == 1:
      parent = req_id >> 8
      if parent in vec_req_edges:
        sv_by_req[parent] = edge
    elif pk == "vec_rsp" and addr == y_cpu_addr and int(row.get("visible", 0)) == 1:
      if req_id in vec_req_edges:
        vr_by_req[req_id] = edge

  if not vec_req_edges:
    raise RefusalCheckError("FAIL", f"{label}: missing vector store vec_req to Y addr 0x{y_cpu_addr:x}")
  if covered_mask != 0xFFFFFFFF:
    raise RefusalCheckError(
      "FAIL", f"{label}: Y vector bank_write byte coverage 0x{covered_mask:08x} != 0xffffffff"
    )
  if bytes(assembled) != expected_y:
    raise RefusalCheckError(
      "FAIL", f"{label}: assembled Y bank_write payload mismatches independent oracle"
    )

  for rid, rq_edge in sorted(vec_req_edges.items()):
    if rid not in bw_by_req or rid not in sv_by_req or rid not in vr_by_req:
      raise RefusalCheckError(
        "FAIL",
        f"{label}: incomplete Y store visibility chain for req_id=0x{rid:x} "
        f"(bw={rid in bw_by_req}, sv={rid in sv_by_req}, vr={rid in vr_by_req})",
      )
    bw_edge = _parse_hex_or_int(bw_by_req[rid].get("edge"), f"{label}.bw.edge")
    sv_edge = sv_by_req[rid]
    vr_edge = vr_by_req[rid]
    if not (rq_edge <= bw_edge <= sv_edge <= vr_edge < outbound_submit_edge):
      raise RefusalCheckError(
        "FAIL",
        f"{label}: broken visible-before-submit order for req_id=0x{rid:x}: "
        f"req={rq_edge}, bw={bw_edge}, sv={sv_edge}, vr={vr_edge}, out_submit={outbound_submit_edge}",
      )

  last_bw = max(_parse_hex_or_int(r.get("edge"), f"{label}.bw.edge") for r in bw_by_req.values())
  last_sv = max(sv_by_req.values())
  last_vr = max(vr_by_req.values())

  # Verify outbound MFE read of Y occurs AFTER outbound submit and delivers exact `expected_y`.
  out_read_issue_edge: int | None = None
  out_read_req_id: int | None = None
  out_read_deliver_edge: int | None = None
  for row in w4_rows:
    pk = row.get("path_kind")
    edge = _parse_hex_or_int(row.get("edge"), f"{label}.w4.edge")
    addr = _parse_hex_or_int(row.get("addr", 0), f"{label}.w4.addr")
    req_id = _parse_hex_or_int(row.get("req_id", 0), f"{label}.w4.req_id")
    be = _parse_hex_or_int(row.get("byte_enable", 0), f"{label}.w4.byte_enable")
    if (
      pk == "bank_read_issue"
      and edge > outbound_submit_edge
      and be == 0xFFFFFFFF
      and (not y_bank_keys or (row.get("bank"), addr) in y_bank_keys)
    ):
      out_read_issue_edge = edge
      out_read_req_id = req_id
    elif pk == "bank_read_deliver" and out_read_req_id is not None and req_id == out_read_req_id:
      if edge < (out_read_issue_edge or 0):
        raise RefusalCheckError("FAIL", f"{label}: outbound bank_read_deliver before issue")
      deliver_bytes = bytes.fromhex(str(row.get("payload_hex", "")))
      if deliver_bytes != expected_y:
        raise RefusalCheckError(
          "FAIL", f"{label}: outbound bank_read_deliver payload mismatches independent oracle"
        )
      out_read_deliver_edge = edge
  if out_read_issue_edge is None or out_read_deliver_edge is None:
    raise RefusalCheckError(
      "FAIL",
      f"{label}: missing outbound MFE bank_read_issue/deliver for Y after submit@{outbound_submit_edge}",
    )
  return {
    "last_bank_write_edge": last_bw,
    "last_store_visible_edge": last_sv,
    "last_vec_rsp_edge": last_vr,
    "outbound_read_issue_edge": out_read_issue_edge,
    "outbound_read_deliver_edge": out_read_deliver_edge,
  }


def _verify_outbound_mfe_completion(
  mfe_rows: list[dict[str, Any]], *, outbound_sub: Mapping[str, Any], label: str
) -> dict[str, int]:
  out_edge = _parse_hex_or_int(outbound_sub.get("edge"), f"{label}.out_sub.edge")
  out_txn = str(outbound_sub.get("txn_id"))
  out_term = str(outbound_sub.get("terminal_id"))
  lc_edges = [
    _parse_hex_or_int(r.get("edge"), f"{label}.lc.edge")
    for r in mfe_rows
    if r.get("event_kind") == "local_close"
    and r.get("direction") == "outbound"
    and str(r.get("txn_id")) == out_txn
  ]
  ack_edges = [
    _parse_hex_or_int(r.get("edge"), f"{label}.ack.edge")
    for r in mfe_rows
    if r.get("event_kind") == "remote_write_ack"
    and r.get("direction") == "outbound"
    and str(r.get("txn_id")) == out_txn
    and int(r.get("remote_ack", 0)) == 1
  ]
  wr_edges = [
    _parse_hex_or_int(r.get("edge"), f"{label}.wr.edge")
    for r in mfe_rows
    if r.get("event_kind") == "wait_release" and str(r.get("terminal_id")) == out_term
  ]
  if not lc_edges or not ack_edges or not wr_edges:
    raise RefusalCheckError(
      "FAIL",
      f"{label}: incomplete outbound completion chain "
      f"(local_close={lc_edges}, remote_ack={ack_edges}, wait_release={wr_edges})",
    )
  lc_e, ack_e, wr_e = min(lc_edges), min(ack_edges), min(wr_edges)
  if not (out_edge <= lc_e <= ack_e <= wr_e):
    raise RefusalCheckError(
      "FAIL", f"{label}: non-monotonic outbound completion ({out_edge}, {lc_e}, {ack_e}, {wr_e})"
    )
  return {"local_close_edge": lc_e, "remote_ack_edge": ack_e, "wait_release_edge": wr_e}


def _verify_inbound_bank_write_bytes(
  w4_rows: list[dict[str, Any]], *, expected_bytes: bytes, before_edge: int, label: str, mask: int
) -> None:
  for row in w4_rows:
    if row.get("path_kind") != "bank_write":
      continue
    edge = _parse_hex_or_int(row.get("edge"), f"{label}.in_bw.edge")
    if edge >= before_edge:
      continue
    be = _parse_hex_or_int(row.get("byte_enable", 0), f"{label}.in_bw.be")
    if be != mask:
      continue
    payload = bytes.fromhex(str(row.get("payload_hex", "")))
    if len(payload) >= len(expected_bytes) and payload[: len(expected_bytes)] == expected_bytes:
      return
  raise RefusalCheckError(
    "FAIL",
    f"{label}: missing inbound bank_write matching real input bytes "
    f"(len={len(expected_bytes)}, mask=0x{mask:x})",
  )


def _eval_square_bf16(x_bytes: bytes) -> bytes:
  return bf16_pack(eval_rvv_square_bf16(bf16_unpack(x_bytes), OracleLedger()))


def _verify_sr_copy_capture(
  cap_dir: Path,
  *,
  instances: int,
  last_edge: int,
  declared_output_sha256: str,
  declared_input_x_sha256: str | None,
  label: str,
  seen_inodes: dict[tuple[int, int], Path],
  seen_runs: dict[str, str],
) -> dict[str, Any]:
  """Verify one `sr_copy` capture (baseline or held) from raw inputs, probe streams, and output_Y.bin."""
  in_x_p = cap_dir / "inputs/X.bin"
  out_y_p = cap_dir / "output_Y.bin"
  _check_regular_no_alias(in_x_p, seen_inodes, f"{label}/inputs/X.bin")
  _check_regular_no_alias(out_y_p, seen_inodes, f"{label}/output_Y.bin")
  x_bytes = in_x_p.read_bytes()
  y_bytes = out_y_p.read_bytes()
  if len(x_bytes) != _SR_BYTES:
    raise RefusalCheckError("FAIL", f"{label}: inputs/X.bin len={len(x_bytes)} != {_SR_BYTES}")
  if len(y_bytes) != _SR_BYTES:
    raise RefusalCheckError("FAIL", f"{label}: output_Y.bin len={len(y_bytes)} != {_SR_BYTES}")
  if declared_input_x_sha256 is not None and _sha256_bytes(x_bytes) != declared_input_x_sha256:
    raise RefusalCheckError("FAIL", f"{label}: inputs/X.bin SHA-256 mismatch")

  expected_y = _eval_square_bf16(x_bytes)
  if y_bytes != expected_y:
    raise RefusalCheckError("FAIL", f"{label}: output_Y.bin mismatches independent BF16 square oracle")
  actual_y_sha = _sha256_bytes(y_bytes)
  if actual_y_sha != declared_output_sha256:
    raise RefusalCheckError(
      "FAIL", f"{label}: output_Y.bin SHA-256 {actual_y_sha} != {declared_output_sha256}"
    )

  run_id, mfe_rows, w4_rows = _load_probe_streams(
    cap_dir,
    instances=instances,
    last_edge=last_edge,
    label=label,
    seen_inodes=seen_inodes,
    seen_runs=seen_runs,
  )
  subs = [r for r in mfe_rows if r.get("event_kind") == "submit"]
  if len(subs) != 2:
    raise RefusalCheckError("FAIL", f"{label}: expected exactly 2 mfe_w6 submits, got {len(subs)}")
  in_sub, out_sub = subs[0], subs[1]
  if (
    in_sub.get("direction") != "inbound"
    or int(in_sub.get("l2_offset", -1)) != 0
    or int(in_sub.get("frame_offset", -1)) != _SR_X_FRAME_OFFSET
    or int(in_sub.get("byte_length", -1)) != _SR_BYTES
  ):
    raise RefusalCheckError("FAIL", f"{label}: invalid inbound submit record: {in_sub}")
  if (
    out_sub.get("direction") != "outbound"
    or int(out_sub.get("l2_offset", -1)) != 0
    or int(out_sub.get("frame_offset", -1)) != _SR_Y_FRAME_OFFSET
    or int(out_sub.get("byte_length", -1)) != _SR_BYTES
  ):
    raise RefusalCheckError("FAIL", f"{label}: invalid outbound submit record: {out_sub}")
  in_edge = _parse_hex_or_int(in_sub.get("edge"), f"{label}.in_sub.edge")
  out_edge = _parse_hex_or_int(out_sub.get("edge"), f"{label}.out_sub.edge")
  if in_edge >= out_edge:
    raise RefusalCheckError("FAIL", f"{label}: inbound submit ({in_edge}) >= outbound submit ({out_edge})")

  _verify_inbound_bank_write_bytes(
    w4_rows, expected_bytes=x_bytes, before_edge=out_edge, label=label, mask=0xFFFFFFFF
  )
  vis = _verify_vec_store_and_mfe_read(
    w4_rows,
    y_cpu_addr=_FRAME_CPU_BASE + _SR_Y_FRAME_OFFSET,
    expected_y=expected_y,
    outbound_submit_edge=out_edge,
    label=label,
  )
  comp = _verify_outbound_mfe_completion(mfe_rows, outbound_sub=out_sub, label=label)
  return {
    "run": run_id,
    "x_bytes": x_bytes,
    "y_bytes": y_bytes,
    "inbound_submit_edge": in_edge,
    "outbound_submit_edge": out_edge,
    **vis,
    **comp,
  }


def _verify_bsel_valid_control(
  base: Path,
  ctrl: Any,
  *,
  sel: int,
  instances: int,
  label: str,
  seen_inodes: dict[tuple[int, int], Path],
  seen_runs: dict[str, str],
) -> dict[str, Any]:
  """Independently verify a saved `binding_select` legal control (`sel=0` or `sel=1`) from raw files."""
  if not isinstance(ctrl, Mapping):
    raise RefusalCheckError("INCOMPLETE", f"{label}: missing valid_controls.sel{sel} mapping")
  if (
    ctrl.get("verdict") != "PASS" or ctrl.get("faulted") is not False or ctrl.get("incomplete") is not None
  ):
    raise RefusalCheckError("FAIL", f"{label}: valid_controls.sel{sel} did not pass cleanly: {ctrl}")
  if "selector" in ctrl and (not is_exact_int(ctrl["selector"]) or ctrl["selector"] != sel):
    raise RefusalCheckError("FAIL", f"{label}: valid_controls.sel{sel}.selector != {sel}")
  c_last = ctrl.get("last_edge")
  if not is_exact_int(c_last) or c_last <= 0:
    raise RefusalCheckError("FAIL", f"{label}: invalid valid_controls.sel{sel}.last_edge={c_last!r}")
  cap_dir = _resolve_under(base, ctrl.get("capture_relpath"), f"{label}.valid_controls.sel{sel}")
  if not cap_dir.is_dir():
    raise RefusalCheckError("INCOMPLETE", f"{label}: missing sel{sel} raw control dir: {cap_dir}")

  in_s_p = cap_dir / "inputs/S.bin"
  in_x_p = cap_dir / "inputs/X.bin"
  out_y_p = cap_dir / "output_Y.bin"
  _check_regular_no_alias(in_s_p, seen_inodes, f"{label}/sel{sel}/inputs/S.bin")
  _check_regular_no_alias(in_x_p, seen_inodes, f"{label}/sel{sel}/inputs/X.bin")
  _check_regular_no_alias(out_y_p, seen_inodes, f"{label}/sel{sel}/output_Y.bin")

  s_bytes = in_s_p.read_bytes()
  x_bytes = in_x_p.read_bytes()
  y_bytes = out_y_p.read_bytes()
  if len(s_bytes) != 2 or struct.unpack("<H", s_bytes)[0] != sel:
    raise RefusalCheckError("FAIL", f"{label}: sel{sel} inputs/S.bin != uint16({sel}): {s_bytes.hex()}")
  if len(x_bytes) != _BSEL_X_TOTAL_BYTES:
    raise RefusalCheckError(
      "FAIL", f"{label}: sel{sel} inputs/X.bin len={len(x_bytes)} != {_BSEL_X_TOTAL_BYTES}"
    )
  if len(y_bytes) != _BSEL_SLICE_BYTES:
    raise RefusalCheckError(
      "FAIL", f"{label}: sel{sel} output_Y.bin len={len(y_bytes)} != {_BSEL_SLICE_BYTES}"
    )
  if "input_S_sha256" in ctrl and _sha256_bytes(s_bytes) != str(ctrl["input_S_sha256"]):
    raise RefusalCheckError("FAIL", f"{label}: sel{sel} input_S_sha256 mismatch")
  if "input_X_sha256" in ctrl and _sha256_bytes(x_bytes) != str(ctrl["input_X_sha256"]):
    raise RefusalCheckError("FAIL", f"{label}: sel{sel} input_X_sha256 mismatch")

  x_slice = x_bytes[sel * _BSEL_SLICE_BYTES : (sel + 1) * _BSEL_SLICE_BYTES]
  expected_y = _eval_square_bf16(x_slice)
  if y_bytes != expected_y:
    raise RefusalCheckError(
      "FAIL", f"{label}: sel{sel} output_Y.bin mismatches independent BF16 square oracle for slice {sel}"
    )
  actual_sha = _sha256_bytes(y_bytes)
  if actual_sha != str(ctrl.get("output_sha256", "")):
    raise RefusalCheckError(
      "FAIL",
      f"{label}: sel{sel} declared output_sha256={ctrl.get('output_sha256')!r} != actual {actual_sha!r}",
    )

  run_id, mfe_rows, w4_rows = _load_probe_streams(
    cap_dir,
    instances=instances,
    last_edge=c_last,
    label=f"{label}/sel{sel}",
    seen_inodes=seen_inodes,
    seen_runs=seen_runs,
  )
  subs = [r for r in mfe_rows if r.get("event_kind") == "submit"]
  if len(subs) != 3:
    raise RefusalCheckError(
      "FAIL", f"{label}: sel{sel} expected exactly 3 mfe_w6 submits (S, X[sel], Y), got {len(subs)}"
    )
  s_sub, x_sub, y_sub = subs[0], subs[1], subs[2]
  if (
    s_sub.get("direction") != "inbound"
    or int(s_sub.get("l2_offset", -1)) != 0
    or int(s_sub.get("frame_offset", -1)) != _BSEL_S_FRAME_OFFSET
    or int(s_sub.get("byte_length", -1)) != 2
  ):
    raise RefusalCheckError("FAIL", f"{label}: sel{sel} invalid S inbound submit: {s_sub}")
  want_l2 = sel * _BSEL_SLICE_BYTES
  want_fr = _BSEL_X_FRAME_OFFSET + sel * _BSEL_SLICE_BYTES
  if (
    x_sub.get("direction") != "inbound"
    or int(x_sub.get("l2_offset", -1)) != want_l2
    or int(x_sub.get("frame_offset", -1)) != want_fr
    or int(x_sub.get("byte_length", -1)) != _BSEL_SLICE_BYTES
  ):
    raise RefusalCheckError(
      "FAIL",
      f"{label}: sel{sel} dynamic X submit mismatch (want l2={want_l2}, frame={want_fr}, len=32): {x_sub}",
    )
  if (
    y_sub.get("direction") != "outbound"
    or int(y_sub.get("l2_offset", -1)) != 0
    or int(y_sub.get("frame_offset", -1)) != _BSEL_Y_FRAME_OFFSET
    or int(y_sub.get("byte_length", -1)) != _BSEL_SLICE_BYTES
  ):
    raise RefusalCheckError("FAIL", f"{label}: sel{sel} invalid Y outbound submit: {y_sub}")

  s_e = _parse_hex_or_int(s_sub.get("edge"), f"{label}.sel{sel}.s_sub")
  x_e = _parse_hex_or_int(x_sub.get("edge"), f"{label}.sel{sel}.x_sub")
  y_e = _parse_hex_or_int(y_sub.get("edge"), f"{label}.sel{sel}.y_sub")
  if not (s_e < x_e < y_e):
    raise RefusalCheckError("FAIL", f"{label}: sel{sel} non-monotonic submit order ({s_e}, {x_e}, {y_e})")

  _verify_inbound_bank_write_bytes(
    w4_rows, expected_bytes=s_bytes, before_edge=x_e, label=f"{label}/sel{sel}/S", mask=0x3
  )
  _verify_inbound_bank_write_bytes(
    w4_rows, expected_bytes=x_slice, before_edge=y_e, label=f"{label}/sel{sel}/X", mask=0xFFFFFFFF
  )
  vis = _verify_vec_store_and_mfe_read(
    w4_rows,
    y_cpu_addr=_FRAME_CPU_BASE + _BSEL_Y_FRAME_OFFSET,
    expected_y=expected_y,
    outbound_submit_edge=y_e,
    label=f"{label}/sel{sel}",
  )
  _verify_outbound_mfe_completion(mfe_rows, outbound_sub=y_sub, label=f"{label}/sel{sel}")
  return {
    "run": run_id,
    "x_bytes": x_bytes,
    "y_bytes": y_bytes,
    "output_sha256": actual_sha,
    "submit_edges": (s_e, x_e, y_e),
    **vis,
  }


def verify_live_rtl_refusal_artifact(
  base: Path,
  w: Mapping[str, Any],
  kind: str,
  label: str,
  seen_inodes: dict[tuple[int, int], Path],
  *,
  contract: Mapping[str, Any] | None = None,
  seen_runs: dict[str, str] | None = None,
) -> dict[str, Any]:
  """Independently re-verify raw probe streams, inputs, controls & oracles for live RTL AT-04 cases."""
  runs_seen = seen_runs if seen_runs is not None else {}
  live = w.get("live_observed")
  if not isinstance(live, Mapping):
    raise RefusalCheckError("FAIL", f"{label}: missing live_observed dict for {kind}")
  if w.get("live_rtl_kind") != kind:
    raise RefusalCheckError("FAIL", f"{label}: live_rtl_kind={w.get('live_rtl_kind')!r} != {kind!r}")

  want_target = (
    str(contract["exact_target"])
    if isinstance(contract, Mapping) and "exact_target" in contract
    else "cu_c2_n4"
  )
  want_instances = (
    int(contract["exact_instances"])
    if isinstance(contract, Mapping) and "exact_instances" in contract
    else 4
  )
  obs_target = live.get("target")
  obs_instances = live.get("instances")
  if obs_target != want_target:
    raise RefusalCheckError(
      "FAIL", f"{label}: live_observed.target={obs_target!r} != pinned {want_target!r}"
    )
  if not is_exact_int(obs_instances) or obs_instances != want_instances:
    raise RefusalCheckError(
      "FAIL", f"{label}: live_observed.instances={obs_instances!r} != pinned {want_instances}"
    )

  last_edge = live.get("last_edge")
  if not is_exact_int(last_edge) or last_edge <= 0:
    raise RefusalCheckError("FAIL", f"{label}: invalid live_observed.last_edge={last_edge!r}")

  cap_dir = _resolve_under(base, w.get("capture_relpath"), f"{label}.capture_relpath")
  if not cap_dir.is_dir():
    raise RefusalCheckError("INCOMPLETE", f"{label}: missing capture directory {cap_dir}")

  if kind == "hold_write_stall_release":
    if live.get("faulted") is not False or live.get("incomplete") is not None:
      raise RefusalCheckError("FAIL", f"{label}: stall-release control faulted or incomplete: {live}")
    want_hold = (
      int(contract["exact_hold_cycles"])
      if isinstance(contract, Mapping) and "exact_hold_cycles" in contract
      else 48
    )
    min_shift = (
      int(contract["min_stall_shift"])
      if isinstance(contract, Mapping) and "min_stall_shift" in contract
      else 30
    )
    obs_hold = live.get("hold_cycles")
    if obs_hold is None:
      raise RefusalCheckError("INCOMPLETE", f"{label}: missing live_observed.hold_cycles")
    if not is_exact_int(obs_hold) or obs_hold != want_hold:
      raise RefusalCheckError(
        "FAIL", f"{label}: live_observed.hold_cycles={obs_hold!r} != pinned {want_hold}"
      )

    base_ctrl = live.get("baseline_control")
    if not isinstance(base_ctrl, Mapping):
      raise RefusalCheckError(
        "INCOMPLETE", f"{label}: missing live_observed.baseline_control uninjected raw capture"
      )
    if base_ctrl.get("faulted") is not False or base_ctrl.get("incomplete") is not None:
      raise RefusalCheckError("FAIL", f"{label}: baseline_control faulted or incomplete: {base_ctrl}")
    base_last = base_ctrl.get("last_edge")
    if not is_exact_int(base_last) or base_last <= 0:
      raise RefusalCheckError("FAIL", f"{label}: invalid baseline_control.last_edge={base_last!r}")
    base_cap_dir = _resolve_under(
      base, base_ctrl.get("capture_relpath"), f"{label}.baseline_control.capture_relpath"
    )
    if not base_cap_dir.is_dir():
      raise RefusalCheckError(
        "INCOMPLETE", f"{label}: missing uninjected baseline capture dir: {base_cap_dir}"
      )

    held_res = _verify_sr_copy_capture(
      cap_dir,
      instances=want_instances,
      last_edge=last_edge,
      declared_output_sha256=str(live.get("expected_output_sha256", "")),
      declared_input_x_sha256=str(live["input_X_sha256"]) if "input_X_sha256" in live else None,
      label=f"{label}/held",
      seen_inodes=seen_inodes,
      seen_runs=runs_seen,
    )
    base_res = _verify_sr_copy_capture(
      base_cap_dir,
      instances=want_instances,
      last_edge=base_last,
      declared_output_sha256=str(base_ctrl.get("output_sha256", "")),
      declared_input_x_sha256=str(base_ctrl["input_X_sha256"]) if "input_X_sha256" in base_ctrl else None,
      label=f"{label}/baseline",
      seen_inodes=seen_inodes,
      seen_runs=runs_seen,
    )
    if held_res["x_bytes"] != base_res["x_bytes"] or held_res["y_bytes"] != base_res["y_bytes"]:
      raise RefusalCheckError("FAIL", f"{label}: held vs baseline inputs/outputs diverged")

    raw_base_out = int(base_res["outbound_submit_edge"])
    held_out = int(held_res["outbound_submit_edge"])
    decl_base_out = live.get("base_outbound_submit_edge")
    if not is_exact_int(decl_base_out) or decl_base_out != raw_base_out:
      raise RefusalCheckError(
        "FAIL",
        f"{label}: declared base_outbound_submit_edge={decl_base_out!r} != "
        f"recomputed raw baseline outbound submit edge {raw_base_out}",
      )
    abs_shift = held_out - raw_base_out
    rel_out_shift = (held_out - int(held_res["inbound_submit_edge"])) - (
      raw_base_out - int(base_res["inbound_submit_edge"])
    )
    rel_sv_shift = (int(held_res["last_store_visible_edge"]) - int(held_res["inbound_submit_edge"])) - (
      int(base_res["last_store_visible_edge"]) - int(base_res["inbound_submit_edge"])
    )
    if abs_shift < min_shift or rel_out_shift < min_shift or rel_sv_shift < min_shift:
      raise RefusalCheckError(
        "FAIL",
        f"{label}: raw stall delta below {min_shift} cycles "
        f"(abs_shift={abs_shift}, rel_out_shift={rel_out_shift}, rel_sv_shift={rel_sv_shift}, "
        f"held_out={held_out}, base_out={raw_base_out})",
      )
    return {
      "live_rtl_verified": True,
      "submits": 2,
      "held_out_edge": held_out,
      "base_out_edge": raw_base_out,
      "stall_shift_edges": abs_shift,
      "store_visible_shift_edges": rel_sv_shift,
    }

  # Faulting runtime negative cases: fault cleanly (not timeout), keep sentinel, zero illegal writes.
  if live.get("faulted") is not True or live.get("incomplete") is not None:
    raise RefusalCheckError("FAIL", f"{label}: runtime negative did not fault cleanly: {live}")
  yp = cap_dir / "sentinel_Y.bin"
  _check_regular_no_alias(yp, seen_inodes, f"{label}/sentinel_Y.bin")
  exp_sent_hex = str(live.get("expected_sentinel_hex", ""))
  try:
    exp_sent = bytes.fromhex(exp_sent_hex)
  except ValueError as exc:
    raise RefusalCheckError("FAIL", f"{label}: malformed expected_sentinel_hex: {exp_sent_hex!r}") from exc
  if len(exp_sent) != _BSEL_SLICE_BYTES or set(exp_sent) == {0} or yp.read_bytes() != exp_sent:
    raise RefusalCheckError(
      "FAIL", f"{label}: sentinel_Y.bin corrupted or non-32B/zero expected_sentinel_hex"
    )

  _run_id, mfe_rows, w4_rows = _load_probe_streams(
    cap_dir,
    instances=want_instances,
    last_edge=last_edge,
    label=label,
    seen_inodes=seen_inodes,
    seen_runs=runs_seen,
  )
  subs = [r for r in mfe_rows if r.get("event_kind") == "submit"]

  if kind in ("binding_select_oob", "bad_token"):
    if len(subs) != 1:
      raise RefusalCheckError(
        "FAIL", f"{label}: expected exactly 1 authorized S-load submit on {kind}, got {len(subs)}: {subs}"
      )
    s_sub = subs[0]
    if (
      s_sub.get("direction") != "inbound"
      or int(s_sub.get("l2_offset", -1)) != 0
      or int(s_sub.get("frame_offset", -1)) != 0
      or int(s_sub.get("byte_length", -1)) != 2
    ):
      raise RefusalCheckError("FAIL", f"{label}: unauthorized mfe_w6 submit on {kind}: {s_sub}")
    # Zero vector operations and zero writes to X/Y regions in w4_payload!
    for row in w4_rows:
      pk = str(row.get("path_kind", ""))
      if pk.startswith("vec_"):
        raise RefusalCheckError("FAIL", f"{label}: unexpected vector W4 activity on {kind}: {row}")
      if pk == "bank_write":
        be = _parse_hex_or_int(row.get("byte_enable", 0), f"{label}.w4.be")
        if be != 0x3:
          raise RefusalCheckError("FAIL", f"{label}: unexpected non-S bank_write on {kind}: {row}")

    if kind == "binding_select_oob":
      oob_s_p = cap_dir / "inputs/S.bin"
      oob_x_p = cap_dir / "inputs/X.bin"
      _check_regular_no_alias(oob_s_p, seen_inodes, f"{label}/inputs/S.bin")
      _check_regular_no_alias(oob_x_p, seen_inodes, f"{label}/inputs/X.bin")
      oob_s = oob_s_p.read_bytes()
      oob_x = oob_x_p.read_bytes()
      if len(oob_s) != 2 or struct.unpack("<H", oob_s)[0] != 2:
        raise RefusalCheckError("FAIL", f"{label}: oob inputs/S.bin != uint16(2): {oob_s.hex()}")
      if len(oob_x) != _BSEL_X_TOTAL_BYTES:
        raise RefusalCheckError(
          "FAIL", f"{label}: oob inputs/X.bin len={len(oob_x)} != {_BSEL_X_TOTAL_BYTES}"
        )
      _verify_inbound_bank_write_bytes(
        w4_rows, expected_bytes=oob_s, before_edge=last_edge + 1, label=f"{label}/oob_S", mask=0x3
      )
      ctrls = live.get("valid_controls")
      if not isinstance(ctrls, Mapping) or "sel0" not in ctrls or "sel1" not in ctrls:
        raise RefusalCheckError(
          "INCOMPLETE", f"{label}: missing valid_controls sel0/sel1 for binding_select_oob"
        )
      c0 = _verify_bsel_valid_control(
        base,
        ctrls["sel0"],
        sel=0,
        instances=want_instances,
        label=label,
        seen_inodes=seen_inodes,
        seen_runs=runs_seen,
      )
      c1 = _verify_bsel_valid_control(
        base,
        ctrls["sel1"],
        sel=1,
        instances=want_instances,
        label=label,
        seen_inodes=seen_inodes,
        seen_runs=runs_seen,
      )
      if c0["x_bytes"] != oob_x or c1["x_bytes"] != oob_x:
        raise RefusalCheckError("FAIL", f"{label}: sel0/sel1/oob inputs/X.bin buffers do not match")
      if oob_x[:_BSEL_SLICE_BYTES] == oob_x[_BSEL_SLICE_BYTES:_BSEL_X_TOTAL_BYTES]:
        raise RefusalCheckError("FAIL", f"{label}: degenerate binding_select X halves are identical")
      if c0["y_bytes"] == c1["y_bytes"]:
        raise RefusalCheckError("FAIL", f"{label}: sel0 and sel1 legal control outputs are identical")
      return {
        "live_rtl_verified": True,
        "submits": len(subs),
        "sentinel_intact": True,
        "valid_controls_verified": True,
        "sel0_output_sha256": c0["output_sha256"],
        "sel1_output_sha256": c1["output_sha256"],
      }

    # bad_token: verify S.bin (when present) matches inbound 2B write
    bt_s_p = cap_dir / "inputs/S.bin"
    if bt_s_p.is_file() or bt_s_p.is_symlink():
      _check_regular_no_alias(bt_s_p, seen_inodes, f"{label}/inputs/S.bin")
      _verify_inbound_bank_write_bytes(
        w4_rows, expected_bytes=bt_s_p.read_bytes(), before_edge=last_edge + 1, label=f"{label}/S", mask=0x3
      )
    return {"live_rtl_verified": True, "submits": len(subs), "sentinel_intact": True}

  if kind in ("write_readonly", "stale_generation"):
    if mfe_rows or subs:
      raise RefusalCheckError(
        "FAIL", f"{label}: {kind} emitted unexpected mfe_w6 records/submits (records={len(mfe_rows)})"
      )
    if w4_rows:
      raise RefusalCheckError(
        "FAIL", f"{label}: {kind} emitted unexpected w4_payload records (records={len(w4_rows)})"
      )
    return {"live_rtl_verified": True, "submits": 0, "sentinel_intact": True}

  raise RefusalCheckError("input_error", f"{label}: unsupported live_rtl_kind {kind!r}")


def verify_refusal_directory(
  *,
  root: Path,
  row_spec: Mapping[str, Any],
  arch_spec: Mapping[str, Any],
  seen_inodes: dict[tuple[int, int], Path],
  replay_w1: Callable[[Path, Mapping[str, Any], str, Mapping[str, Any] | None], dict[str, Any]],
  validate_policy_fn: Callable[..., Any],
  canonical_bytes_fn: Callable[[Any], bytes],
  sha256_hex_fn: Callable[[bytes], str],
  combine_verdicts_fn: Callable[[list[str]], tuple[str, int]],
) -> dict[str, Any]:
  """Verify one refusal directory against pinned contracts using Plan §9.3 compound precedence."""
  base = root / str(row_spec["raw_relpath"])
  if not base.is_dir():
    raise RefusalCheckError("INCOMPLETE", f"missing refusal evidence dir: {base}")
  idx_p = base / "refusals_index.json"
  _check_regular_no_alias(idx_p, seen_inodes, f"{row_spec['id']}/refusals_index.json")
  idx = _read_json_strict(idx_p)
  cases = idx.get("refusals")
  if not isinstance(cases, list) or not cases:
    raise RefusalCheckError("INCOMPLETE", f"{row_spec['id']}: refusals_index.json has empty refusals list")

  row_id = str(row_spec["id"])
  # Built-in pinned contracts take strict precedence so external/witness overrides cannot weaken them.
  contract_map = REQUIRED_REFUSAL_CONTRACTS.get(row_id) or (arch_spec.get("refusal_contracts") or {}).get(
    row_id
  )
  seen_ids: set[str] = set()
  for entry in cases:
    if not isinstance(entry, Mapping) or "id" not in entry or "witness_relpath" not in entry:
      raise RefusalCheckError("FAIL", f"{row_id}: malformed refusals_index entry: {entry!r}")
    nid = str(entry["id"])
    if nid in seen_ids:
      raise RefusalCheckError("FAIL", f"{row_id}: duplicate refusal entry id {nid!r}")
    seen_ids.add(nid)
  if isinstance(contract_map, Mapping):
    req_ids = set(contract_map.keys())
    if seen_ids != req_ids:
      raise RefusalCheckError(
        "FAIL",
        f"{row_id}: refusal id set mismatch: missing={sorted(req_ids - seen_ids)}, "
        f"extra={sorted(seen_ids - req_ids)}",
      )

  verified: dict[str, Any] = {}
  seen_runs: dict[str, str] = {}
  issues: list[tuple[str, str]] = []

  for entry in cases:
    nid = str(entry["id"])
    label = f"{row_id}/{nid}"
    spec_c = contract_map.get(nid) if isinstance(contract_map, Mapping) else None
    try:
      w_p = _resolve_under(base, entry["witness_relpath"], f"{label}.witness_relpath")
      _check_regular_no_alias(w_p, seen_inodes, label)
      w = _read_json_strict(w_p)
      for req_k in ("layer", "category", "reason_code", "zero_illegal_side_effects"):
        if req_k not in w or not w[req_k]:
          raise RefusalCheckError("FAIL", f"{label}: refusal witness missing §9.3 field {req_k!r}")
      if isinstance(spec_c, Mapping):
        for ck in ("layer", "category", "reason_code"):
          if str(w[ck]) != str(spec_c[ck]):
            raise RefusalCheckError("FAIL", f"{label}: {ck}={w[ck]!r} != pinned {spec_c[ck]!r}")
      check_zero_side_effects_strict(w["zero_illegal_side_effects"], label, spec_c)

      entry_incomplete: list[str] = []
      if isinstance(spec_c, Mapping):
        if "enforcement_scope" in spec_c:
          obs_scope = w.get("enforcement_scope")
          if obs_scope is None:
            if spec_c.get("require_enforcement_scope") is True:
              entry_incomplete.append(
                f"{label}: missing required R06 field enforcement_scope "
                f"(expected {spec_c['enforcement_scope']!r})"
              )
          elif str(obs_scope) != str(spec_c["enforcement_scope"]):
            raise RefusalCheckError(
              "FAIL", f"{label}: enforcement_scope={obs_scope!r} != pinned {spec_c['enforcement_scope']!r}"
            )
        for link_k in ("runtime_counterpart_id", "package_counterpart_id"):
          if link_k in spec_c:
            obs_link = w.get(link_k)
            if obs_link is None:
              entry_incomplete.append(
                f"{label}: missing required R06 field {link_k} (expected {spec_c[link_k]!r})"
              )
            elif str(obs_link) != str(spec_c[link_k]):
              raise RefusalCheckError(
                "FAIL", f"{label}: {link_k}={obs_link!r} != pinned {spec_c[link_k]!r}"
              )

      replay_kind = w.get("python_replay_kind")
      live_obs = w.get("live_observed")
      live_rtl_kind = spec_c.get("live_rtl_kind") if isinstance(spec_c, Mapping) else w.get("live_rtl_kind")
      pinned_replay = spec_c.get("replay_kind") if isinstance(spec_c, Mapping) else None
      if pinned_replay is not None and replay_kind != pinned_replay:
        raise RefusalCheckError(
          "FAIL", f"{label}: python_replay_kind={replay_kind!r} != pinned {pinned_replay!r}"
        )

      replayed_ok = False
      live_rtl_ok = False
      live_rtl_meta: dict[str, Any] | None = None
      if live_rtl_kind is not None:
        live_rtl_meta = verify_live_rtl_refusal_artifact(
          base, w, str(live_rtl_kind), label, seen_inodes, contract=spec_c, seen_runs=seen_runs
        )
        live_rtl_ok = True
      elif replay_kind == "v4_policy_validate":
        if nid == "bad_dynamic_range_zero_transfer":
          raise RefusalCheckError(
            "FAIL", f"{label}: static byte_length=0 proxy cannot substitute for dynamic range"
          )
        pol_p = _resolve_under(w_p.parent, w.get("artifact_file"), f"{label}.artifact_file")
        _check_regular_no_alias(pol_p, seen_inodes, f"{label}/artifact_file")
        pol_doc = _read_json_strict(pol_p)
        if pol_doc.get("schema") != "cn_cu_setup_policy/v4":
          raise RefusalCheckError("FAIL", f"{label}: policy artifact schema != cn_cu_setup_policy/v4")
        if isinstance(spec_c, Mapping) and "policy_mutation_check" in spec_c:
          validate_policy_refusal_mutation(pol_doc, str(spec_c["policy_mutation_check"]), label)
        cfg_rel = (
          str(spec_c["exact_config_relpath"])
          if isinstance(spec_c, Mapping) and "exact_config_relpath" in spec_c
          else "configs/cu_c2_n4.yaml"
        )
        _cfg_p, cfg_doc = load_pinned_target_config(
          root,
          cfg_rel,
          label,
          exact_config_relpath=cfg_rel,
          exact_target=str(spec_c["exact_target"])
          if isinstance(spec_c, Mapping) and "exact_target" in spec_c
          else "cu_c2_n4",
          exact_instances=int(spec_c["exact_instances"])
          if isinstance(spec_c, Mapping) and "exact_instances" in spec_c
          else 4,
        )
        tb = w.get("text_bytes", 256)
        if not is_exact_int(tb) or tb <= 0:
          raise RefusalCheckError("FAIL", f"{label}: invalid text_bytes={tb!r}")
        pol_sha = sha256_hex_fn(canonical_bytes_fn(pol_doc))
        try:
          validate_policy_fn(pol_doc, target=cfg_doc, expected_sha256=pol_sha, text_bytes=tb)
        except PackageError as exc:
          if exc.code != w["reason_code"]:
            raise RefusalCheckError(
              "FAIL", f"{label}: live policy replay code {exc.code!r} != {w['reason_code']!r}"
            ) from exc
        else:
          raise RefusalCheckError(
            "FAIL", f"{label}: tampered policy unexpectedly passed validate_v4_policy"
          )
        replayed_ok = True
      elif replay_kind in ("w1_budget_limit", "w1_no_partial_reservation", "w1_wait_for_future_release"):
        replay_w1(root, w, label, spec_c)
        replayed_ok = True
      elif replay_kind is not None:
        raise RefusalCheckError("FAIL", f"{label}: unknown python_replay_kind {replay_kind!r}")
      else:
        if not isinstance(live_obs, Mapping):
          raise RefusalCheckError(
            "FAIL", f"{label}: unexecuted static refusal stub (missing replay and live_observed)"
          )
        rc_key = str(spec_c["rc_key"]) if isinstance(spec_c, Mapping) and "rc_key" in spec_c else None
        obs_rc = (
          live_obs.get(rc_key)
          if rc_key is not None
          else live_obs.get("cabi_attach_rc", live_obs.get("bp_cu_exec_drive_v1_rc"))
        )
        if not is_exact_int(obs_rc) or obs_rc == 0:
          raise RefusalCheckError("FAIL", f"{label}: invalid live_observed refusal rc: {live_obs}")
        if isinstance(spec_c, Mapping) and "exact_rc" in spec_c and obs_rc != int(spec_c["exact_rc"]):
          raise RefusalCheckError(
            "FAIL", f"{label}: live_observed rc={obs_rc} != pinned exact_rc={spec_c['exact_rc']}"
          )
        obs_pe = live_obs.get("posedge_count")
        if not is_exact_int(obs_pe) or obs_pe != 0:
          raise RefusalCheckError("FAIL", f"{label}: live_observed posedge_count != 0: {live_obs}")
        if isinstance(spec_c, Mapping) and "exact_reject_code" in spec_c:
          rcd = live_obs.get("reject_code")
          if not is_exact_int(rcd) or rcd != int(spec_c["exact_reject_code"]):
            raise RefusalCheckError(
              "FAIL", f"{label}: reject_code={rcd!r} != pinned {spec_c['exact_reject_code']}"
            )
        if isinstance(spec_c, Mapping) and "exact_python_client_reject" in spec_c:
          if str(live_obs.get("python_client_reject")) != str(spec_c["exact_python_client_reject"]):
            raise RefusalCheckError(
              "FAIL",
              f"{label}: python_client_reject={live_obs.get('python_client_reject')!r} != "
              f"pinned {spec_c['exact_python_client_reject']!r}",
            )
        if isinstance(spec_c, Mapping) and "exact_target" in spec_c:
          if str(live_obs.get("target")) != str(spec_c["exact_target"]):
            raise RefusalCheckError(
              "FAIL", f"{label}: target={live_obs.get('target')!r} != {spec_c['exact_target']!r}"
            )
        if isinstance(spec_c, Mapping) and "require_targets" in spec_c:
          by_t = live_obs.get("by_target")
          if not isinstance(by_t, Mapping):
            raise RefusalCheckError("FAIL", f"{label}: missing live_observed.by_target for N=1..4 checks")
          req_t = tuple(spec_c["require_targets"])
          if set(by_t.keys()) != set(req_t):
            raise RefusalCheckError(
              "FAIL", f"{label}: by_target mismatch: {sorted(by_t.keys())} != {list(req_t)}"
            )
          for tn in req_t:
            tr = by_t[tn]
            tr_rc = tr.get(rc_key or "bp_cu_exec_drive_v1_rc") if isinstance(tr, Mapping) else None
            tr_pe = tr.get("posedge_count") if isinstance(tr, Mapping) else None
            if (
              not isinstance(tr, Mapping)
              or not is_exact_int(tr_rc)
              or tr_rc != int(spec_c["exact_rc"])
              or not is_exact_int(tr_pe)
              or tr_pe != 0
            ):
              raise RefusalCheckError("FAIL", f"{label}: invalid per-target C-ABI refusal on {tn}: {tr}")
            if "library_sha256" in tr:
              lsha = tr["library_sha256"]
              if not _is_hex64(lsha):
                raise RefusalCheckError("FAIL", f"{label}: invalid library_sha256 on {tn}: {lsha!r}")
              n_idx = tn.removeprefix("cu_c2_n")
              lib_cand = root / f"builds_sync/v4_n{n_idx}/libcn_cosim.so"
              if lib_cand.is_file():
                actual_lsha = hashlib.sha256(lib_cand.read_bytes()).hexdigest()
                if lsha != actual_lsha:
                  raise RefusalCheckError(
                    "FAIL", f"{label}: {tn} library_sha256 {lsha} != builds_sync {actual_lsha}"
                  )

      if entry_incomplete:
        raise RefusalCheckError("INCOMPLETE", "; ".join(entry_incomplete))

      rec: dict[str, Any] = {
        "layer": w["layer"],
        "enforcement_scope": str(
          w.get("enforcement_scope")
          or (spec_c.get("enforcement_scope") if isinstance(spec_c, Mapping) else w["layer"])
        ),
        "category": w["category"],
        "reason_code": w["reason_code"],
        "python_replayed": replayed_ok,
        "live_cabi_refused": isinstance(live_obs, Mapping) and not live_rtl_ok,
        "live_rtl_verified": live_rtl_ok,
      }
      if isinstance(spec_c, Mapping) and "exact_target" in spec_c:
        rec["target"] = str(spec_c["exact_target"])
      if live_rtl_meta is not None:
        rec["live_rtl_summary"] = live_rtl_meta
      verified[nid] = rec
    except RefusalCheckError as exc:
      issues.append((exc.verdict, str(exc)))

  if issues:
    best_verdict, _rc = combine_verdicts_fn([v for v, _ in issues])
    primary = [msg for v, msg in issues if v == best_verdict]
    secondary = [f"[{v}] {msg}" for v, msg in issues if v != best_verdict]
    detail = "; ".join(primary + secondary)
    raise RefusalCheckError(best_verdict, detail)

  return {"verdict": "PASS", "refusal_count": len(verified), "refusals": verified}
