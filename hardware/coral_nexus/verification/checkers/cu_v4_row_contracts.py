"""Normalized external pre-capture row contracts, validators, and pin verifiers (BLOCKER-3).

Covers the 19 V4-25 architecture/AT/legacy rows not already held in `subcase_contracts` (11),
`triple_lmd_contracts` (4), `arch_oracle_contracts` (3 + `pipe_controls`), or `at04_control_pins`
(1), achieving exact 38/38 external pre-capture registration with zero duplication:

- `cancel_contracts` (4 rows, 11 cancel points): dual-slot A/B program pins + Gen-1/Gen-2 real
  input digests + pure-integer zero-oracle pre-capture input builders.
- `arch_row_contracts` (5 rows): `at06` (5 dual-slot captures), `repair_p1_05` (dual-slot program +
  baseline/peer_dual inputs), `repair_p2_01` (wake vs whole-task dual-slot programs + inputs),
  `repair_p1_02` (5 refusal policies + config/text_bytes), and `at02a` (2 policies + 3 W1 configs).
- `legacy_contracts` (4 segregated legacy rows): `cs1_c2` `matmul_dual` & `w5_rvv_smoke` (13
  dual-slot legacy packages + config + scenario + source input digests, zero oracle outputs),
  `r5_v3_and_v1_v2_packages`, and `g1_and_g1_cu_seals`.
- `composite_row_refs` (6 umbrella/summary rows): explicit verified `child_rows` and
  `control_groups` pointers (`at02`, `at02b`, `at05`, `at05a`, `at07`, `at08`).
"""

from __future__ import annotations

import copy
import hashlib
import importlib
import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, TypeGuard

from hardware.coral_nexus.verification.checkers.cu_v4_refusal_check import REQUIRED_REFUSAL_CONTRACTS
from hardware.coral_nexus.verification.oracle.cu_v4_oracle import bf16_from_int_quarter, bf16_pack
from pipeline_validator.cosim.cu_abi import canonical_bytes, sha256_hex
from pipeline_validator.cosim.cu_capture import file_sha256
from pipeline_validator.package import (
  PackageError,
  package_hash as compute_package_hash,
  parse_strict,
  verify as verify_package_seal,
  verify_image,
)

REQUIRED_G1_CHECKS: dict[str, int] = dict(
  importlib.import_module("hardware.coral_nexus.verification.gates").REQUIRED_G1_CHECKS
)

_ALLOWED_V4_PROGRAM_TOP_KEYS = frozenset({"slots", "release_yaml_sha256", "slot_freeze_sha256"})
_ALLOWED_V4_PROGRAM_SLOT_KEYS = frozenset(
  {
    "release_yaml_sha256",
    "slot_freeze_sha256",
    "elf_sha256",
    "package_hash",
    "policy_sha256",
    "text_sha256",
    "progress_sha256",
  }
)
_ALLOWED_LEGACY_PKG_TOP_KEYS = frozenset({"release_yaml_sha256", "slot_freeze_sha256", "slots"})
_ALLOWED_LEGACY_PKG_SLOT_KEYS = frozenset({"elf_sha256", "package_hash"})

LEGACY_CS1_CONFIG_RELPATH = "hardware/coral_nexus/configs/cs1_c2.yaml"
LEGACY_CS1_MATMUL_SCENARIO_RELPATH = "hardware/coral_nexus/verification/scenarios/matmul_dual_onetile.yaml"
LEGACY_CS1_RVV_SCENARIO_RELPATH = "hardware/coral_nexus/verification/scenarios/w5_rvv_smoke.yaml"
LEGACY_R5_REFUSED_SYMBOLS: tuple[str, ...] = (
  "bp_cu_exec_bind_v1",
  "bp_cu_exec_attach_v1",
  "bp_cu_exec_bind_v3",
  "bp_cu_exec_attach_v3",
)
LEGACY_CS1_RVV_CASE_SPECS: tuple[tuple[str, str, tuple[str, ...]], ...] = (
  ("add", "rvv_add", ("X", "B")),
  ("add_tail", "rvv_add_tail", ("X", "B")),
  ("relu", "rvv_relu", ("X",)),
  ("relu_tail", "rvv_relu_tail", ("X",)),
  ("pow", "rvv_pow", ("X",)),
  ("pow_tail", "rvv_pow_tail", ("X",)),
  ("reduce_sum", "reduce_sum", ("X",)),
  ("reduce_sum_tail", "reduce_sum_tail", ("X",)),
  ("rope", "rope", ("X", "B")),
  ("rope_tail", "rope_tail", ("X", "B")),
  ("packing", "packing", ("X",)),
  ("packing_tail", "packing_tail", ("X",)),
)


class RowContractError(RuntimeError):
  """Structured contract validation error with Plan §9.3 verdict."""

  def __init__(self, verdict: str, message: str) -> None:
    if verdict not in ("FAIL", "INCOMPLETE", "input_error"):
      raise ValueError(f"unsupported row contract verdict {verdict!r}")
    super().__init__(message)
    self.verdict = verdict


def is_hex64(val: Any) -> TypeGuard[str]:
  return isinstance(val, str) and len(val) == 64 and all(c in "0123456789abcdef" for c in val)


def is_nonzero_hex64(val: Any) -> TypeGuard[str]:
  return is_hex64(val) and val != "0" * 64


def _sha256_bytes(data: bytes) -> str:
  return hashlib.sha256(data).hexdigest()


def _to_plain_json(obj: Any) -> Any:
  return json.loads(json.dumps(obj))


def _is_exact_int(val: Any) -> TypeGuard[int]:
  return type(val) is int


# ---------------------------------------------------------------------------
# 1. Shared Pin Validators (V4 Dual-Slot A/B, Legacy Dual-Slot A/B, SHA Maps)
# ---------------------------------------------------------------------------


def validate_exact_sha_map(pin: Any, expected_keys: Sequence[str], *, label: str) -> None:
  if not expected_keys:
    raise RowContractError("input_error", f"{label}: empty expected key set")
  if not isinstance(pin, Mapping) or not pin:
    raise RowContractError("input_error", f"{label} must be a non-empty mapping")
  if set(pin.keys()) != set(expected_keys):
    raise RowContractError(
      "input_error", f"{label} keys {sorted(pin.keys())} != required {sorted(expected_keys)}"
    )
  for k, v in pin.items():
    if not is_hex64(v):
      raise RowContractError("input_error", f"{label}.{k} invalid 64-hex sha256: {v!r}")


def validate_dual_slot_v4_program_pin(pin: Any, *, label: str, require_distinct_ab: bool = True) -> None:
  """Strictly validate a complete dual-slot A/B V4 `program` pin (even for single-slot runs)."""
  if not isinstance(pin, Mapping) or not pin:
    raise RowContractError("input_error", f"{label}.program must be a non-empty mapping")
  unknown_top = set(pin.keys()) - _ALLOWED_V4_PROGRAM_TOP_KEYS
  if unknown_top:
    raise RowContractError("input_error", f"{label}.program unknown keys: {sorted(unknown_top)}")
  for k in ("release_yaml_sha256", "slot_freeze_sha256"):
    if k in pin and not is_hex64(pin[k]):
      raise RowContractError("input_error", f"{label}.program.{k} must be 64-hex sha256")
  slots = pin.get("slots")
  if not isinstance(slots, Mapping) or set(slots.keys()) != {"A", "B"}:
    raise RowContractError(
      "input_error",
      f"{label}.program.slots must pin exact dual slots ['A', 'B'], got "
      f"{sorted(slots.keys()) if isinstance(slots, Mapping) else slots!r}",
    )
  for s in ("A", "B"):
    sp = slots[s]
    if not isinstance(sp, Mapping) or not sp:
      raise RowContractError("input_error", f"{label}.program.slots.{s} must be a non-empty mapping")
    unknown_slot = set(sp.keys()) - _ALLOWED_V4_PROGRAM_SLOT_KEYS
    if unknown_slot:
      raise RowContractError(
        "input_error", f"{label}.program.slots.{s} unknown keys: {sorted(unknown_slot)}"
      )
    for req_fld in ("elf_sha256", "package_hash", "policy_sha256"):
      if req_fld not in sp or not is_hex64(sp[req_fld]):
        raise RowContractError("input_error", f"{label}.program.slots.{s}.{req_fld} must be 64-hex sha256")
    for rel_fld in ("release_yaml_sha256", "slot_freeze_sha256"):
      slot_val = sp.get(rel_fld)
      top_val = pin.get(rel_fld)
      if slot_val is not None and not is_hex64(slot_val):
        raise RowContractError("input_error", f"{label}.program.slots.{s}.{rel_fld} must be 64-hex sha256")
      if slot_val is not None and top_val is not None and slot_val != top_val:
        raise RowContractError(
          "input_error",
          f"{label}.program.slots.{s}.{rel_fld} ({slot_val}) conflicts with top-level ({top_val})",
        )
      if slot_val is None and top_val is None:
        raise RowContractError("input_error", f"{label}.program.slots.{s} missing required {rel_fld}")
    for opt_fld in ("text_sha256", "progress_sha256"):
      if opt_fld in sp and not is_hex64(sp[opt_fld]):
        raise RowContractError("input_error", f"{label}.program.slots.{s}.{opt_fld} must be 64-hex sha256")
  if require_distinct_ab:
    if slots["A"]["elf_sha256"] == slots["B"]["elf_sha256"]:
      raise RowContractError(
        "input_error", f"{label}.program: dual slots A and B must have distinct elf_sha256"
      )
    if slots["A"]["package_hash"] == slots["B"]["package_hash"]:
      raise RowContractError(
        "input_error", f"{label}.program: dual slots A and B must have distinct package_hash"
      )


def validate_legacy_dual_slot_package_pin(pin: Any, *, label: str) -> None:
  """Strictly validate a legacy `cs1_c2` dual-slot A/B package pin (no v4 setup_policy)."""
  if not isinstance(pin, Mapping) or set(pin.keys()) != _ALLOWED_LEGACY_PKG_TOP_KEYS:
    raise RowContractError(
      "input_error",
      f"{label} legacy package pin must have exact keys {sorted(_ALLOWED_LEGACY_PKG_TOP_KEYS)}",
    )
  for k in ("release_yaml_sha256", "slot_freeze_sha256"):
    if not is_hex64(pin[k]):
      raise RowContractError("input_error", f"{label}.{k} must be 64-hex sha256")
  slots = pin["slots"]
  if not isinstance(slots, Mapping) or set(slots.keys()) != {"A", "B"}:
    raise RowContractError("input_error", f"{label}.slots must pin exact dual slots ['A', 'B']")
  for s in ("A", "B"):
    sp = slots[s]
    if not isinstance(sp, Mapping) or set(sp.keys()) != _ALLOWED_LEGACY_PKG_SLOT_KEYS:
      raise RowContractError(
        "input_error", f"{label}.slots.{s} must have exact keys {sorted(_ALLOWED_LEGACY_PKG_SLOT_KEYS)}"
      )
    for fld in ("elf_sha256", "package_hash"):
      if not is_hex64(sp[fld]):
        raise RowContractError("input_error", f"{label}.slots.{s}.{fld} must be 64-hex sha256")
  if slots["A"]["elf_sha256"] == slots["B"]["elf_sha256"]:
    raise RowContractError(
      "input_error", f"{label}: legacy dual slots A and B must have distinct elf_sha256"
    )
  if slots["A"]["package_hash"] == slots["B"]["package_hash"]:
    raise RowContractError(
      "input_error", f"{label}: legacy dual slots A and B must have distinct package_hash"
    )


# ---------------------------------------------------------------------------
# 2. Normalized Cancel Specs (4 rows, 11 points) & Pure-Integer Input Builder
# ---------------------------------------------------------------------------


def _cancel_spec(
  row_id: str,
  cp: str,
  n: int,
  *,
  g1_slots: dict[int, str],
  g2_slots: dict[int, str],
  oracle_kind: str,
  pkg_dir_name: str,
  builder_kind: str,
  g1_seeds: tuple[int, ...],
  g2_seeds: tuple[int, ...],
  epoch: int,
  rvv_tail_iters: int = 0,
  task_pairs: int = 1,
) -> dict[str, Any]:
  g1_pins = sorted(g1_slots)
  g2_pins = sorted(g2_slots)

  def _in_names(pins: list[int]) -> list[str]:
    names: list[str] = []
    for c in pins:
      pref = "" if c == 0 else f"ctx{c}_"
      names.extend([f"{pref}A", f"{pref}B"])
    return names

  return {
    "row_id": row_id,
    "cancel_point": cp,
    "instances": n,
    "target": f"cu_c2_n{n}",
    "provider": f"cu_exec_v4_n{n}",
    "build_key": f"v4_n{n}",
    "g1_pins": g1_pins,
    "g1_slots": {str(k): g1_slots[k] for k in g1_pins},
    "g2_pins": g2_pins,
    "g2_slots": {str(k): g2_slots[k] for k in g2_pins},
    "oracle_kind": oracle_kind,
    "pkg_dir_name": pkg_dir_name,
    "pkg_relpath": f"architecture/_cancel_pkgs/{pkg_dir_name}/rel_{pkg_dir_name}_n{n}",
    "gen1_input_names": _in_names(g1_pins),
    "gen2_input_names": _in_names(g2_pins),
    # Internal source-builder parameters (not exported into external witness contract fields):
    "builder_kind": builder_kind,
    "rvv_tail_iters": rvv_tail_iters,
    "task_pairs": task_pairs,
    "g1_seeds": g1_seeds,
    "g2_seeds": g2_seeds,
    "epoch": epoch,
  }


CANCEL_PRECAPTURE_SPECS: dict[str, dict[str, dict[str, Any]]] = {
  "cancel_reset_reuse_n1": {
    "mid_dma_load": _cancel_spec(
      "cancel_reset_reuse_n1",
      "mid_dma_load",
      1,
      g1_slots={0: "A"},
      g2_slots={0: "A"},
      oracle_kind="end_scope_2chain",
      pkg_dir_name="v4_25_n1_mid_dma_load",
      builder_kind="last_use",
      rvv_tail_iters=60,
      task_pairs=1,
      g1_seeds=(2103,),
      g2_seeds=(2151,),
      epoch=(1 << 44) + 600,
    ),
    "active_mac": _cancel_spec(
      "cancel_reset_reuse_n1",
      "active_mac",
      1,
      g1_slots={0: "A"},
      g2_slots={0: "A"},
      oracle_kind="end_scope_2chain",
      pkg_dir_name="v4_25_n1_active_mac",
      builder_kind="last_use",
      rvv_tail_iters=60,
      task_pairs=1,
      g1_seeds=(2113,),
      g2_seeds=(2161,),
      epoch=(1 << 44) + 601,
    ),
  },
  "cancel_reset_reuse_n2": {
    "drain_or_mid_rvv_tail": _cancel_spec(
      "cancel_reset_reuse_n2",
      "drain_or_mid_rvv_tail",
      2,
      g1_slots={0: "A"},
      g2_slots={0: "A"},
      oracle_kind="end_scope_2chain",
      pkg_dir_name="v4_25_n2_drain_or_mid_rvv_tail",
      builder_kind="last_use",
      rvv_tail_iters=80,
      task_pairs=1,
      g1_seeds=(2201,),
      g2_seeds=(2249,),
      epoch=(1 << 44) + 620,
    ),
    "during_memory_backpressure": _cancel_spec(
      "cancel_reset_reuse_n2",
      "during_memory_backpressure",
      2,
      g1_slots={0: "A"},
      g2_slots={0: "A"},
      oracle_kind="end_scope_2chain",
      pkg_dir_name="v4_25_n2_during_memory_backpressure",
      builder_kind="last_use",
      rvv_tail_iters=80,
      task_pairs=1,
      g1_seeds=(2211,),
      g2_seeds=(2259,),
      epoch=(1 << 44) + 621,
    ),
  },
  "cancel_reset_reuse_n3": {
    "during_matrix_last_use_hold": _cancel_spec(
      "cancel_reset_reuse_n3",
      "during_matrix_last_use_hold",
      3,
      g1_slots={0: "A"},
      g2_slots={0: "A", 1: "B"},
      oracle_kind="end_scope_2chain",
      pkg_dir_name="v4_25_n3_lu_hold",
      builder_kind="last_use",
      rvv_tail_iters=250,
      task_pairs=2,
      g1_seeds=(2301,),
      g2_seeds=(2361, 2409),
      epoch=(1 << 44) + 640,
    ),
    "cross_line_split_preload": _cancel_spec(
      "cancel_reset_reuse_n3",
      "cross_line_split_preload",
      3,
      g1_slots={0: "A"},
      g2_slots={0: "A"},
      oracle_kind="cancel_tail_12x11x32",
      pkg_dir_name="v4_25_n3_cross_line_split_preload",
      builder_kind="tail_split",
      g1_seeds=(21, 29),
      g2_seeds=(37, 43),
      epoch=(1 << 44) + 645,
    ),
    "preload_partial_write": _cancel_spec(
      "cancel_reset_reuse_n3",
      "preload_partial_write",
      3,
      g1_slots={0: "A"},
      g2_slots={0: "A"},
      oracle_kind="cancel_tail_12x11x32",
      pkg_dir_name="v4_25_n3_preload_partial_write",
      builder_kind="tail_split",
      g1_seeds=(31, 39),
      g2_seeds=(47, 53),
      epoch=(1 << 44) + 646,
    ),
    "w6_backpressure": _cancel_spec(
      "cancel_reset_reuse_n3",
      "w6_backpressure",
      3,
      g1_slots={0: "A"},
      g2_slots={0: "A"},
      oracle_kind="end_scope_2chain",
      pkg_dir_name="v4_25_n3_w6_bp",
      builder_kind="last_use",
      rvv_tail_iters=80,
      task_pairs=1,
      g1_seeds=(2423,),
      g2_seeds=(2451,),
      epoch=(1 << 44) + 648,
    ),
  },
  "cancel_reset_reuse_n4_bilateral": {
    "ctx0_first_cancel": _cancel_spec(
      "cancel_reset_reuse_n4_bilateral",
      "ctx0_first_cancel",
      4,
      g1_slots={0: "A", 1: "B"},
      g2_slots={0: "A", 1: "B"},
      oracle_kind="end_scope_2chain",
      pkg_dir_name="v4_25_n4_ctx0_first_cancel",
      builder_kind="last_use",
      rvv_tail_iters=80,
      task_pairs=2,
      g1_seeds=(2501, 2511),
      g2_seeds=(2601, 2611),
      epoch=(1 << 44) + 660,
    ),
    "ctx1_first_cancel": _cancel_spec(
      "cancel_reset_reuse_n4_bilateral",
      "ctx1_first_cancel",
      4,
      g1_slots={0: "A", 1: "B"},
      g2_slots={0: "A", 1: "B"},
      oracle_kind="end_scope_2chain",
      pkg_dir_name="v4_25_n4_ctx1_first_cancel",
      builder_kind="last_use",
      rvv_tail_iters=80,
      task_pairs=2,
      g1_seeds=(2521, 2531),
      g2_seeds=(2621, 2631),
      epoch=(1 << 44) + 661,
    ),
    "bilateral_simultaneous_cancel_and_poison": _cancel_spec(
      "cancel_reset_reuse_n4_bilateral",
      "bilateral_simultaneous_cancel_and_poison",
      4,
      g1_slots={0: "A", 1: "B"},
      g2_slots={0: "A", 1: "B"},
      oracle_kind="end_scope_2chain",
      pkg_dir_name="v4_25_n4_bilateral_simultaneous_cancel_and_poison",
      builder_kind="last_use",
      rvv_tail_iters=80,
      task_pairs=2,
      g1_seeds=(2541, 2551),
      g2_seeds=(2641, 2651),
      epoch=(1 << 44) + 662,
    ),
  },
}

_CANCEL_CONTRACT_KEYS: tuple[str, ...] = (
  "instances",
  "target",
  "provider",
  "build_key",
  "g1_pins",
  "g1_slots",
  "g2_pins",
  "g2_slots",
  "oracle_kind",
  "pkg_relpath",
  "gen1_input_names",
  "gen2_input_names",
)
_CANCEL_EXTRA_PIN_KEYS = frozenset({"program", "gen1_input_sha256", "gen2_input_sha256"})


def make_bf16_quarter_matrix(rows: int, cols: int, seed: int) -> bytes:
  """Pure-integer K-major BF16 matrix matching `test_cu_v4_source_lock_rtl._make_bf16_matrix`."""
  vals = [
    bf16_from_int_quarter(((r * 7 + c * 3 + seed) % 11) - 5) for r in range(rows) for c in range(cols)
  ]
  return bf16_pack(vals)


def build_cancel_precapture_inputs(row_id: str, cp: str) -> tuple[dict[str, bytes], dict[str, bytes]]:
  """Build pure-integer Gen-1 and Gen-2 flat inputs for one registered cancel point (zero oracle)."""
  spec = CANCEL_PRECAPTURE_SPECS[row_id][cp]
  if spec["builder_kind"] == "tail_split":
    g1_sa, g1_sb = spec["g1_seeds"]
    g2_sa, g2_sb = spec["g2_seeds"]
    return (
      {"A": make_bf16_quarter_matrix(32, 12, g1_sa), "B": make_bf16_quarter_matrix(32, 11, g1_sb)},
      {"A": make_bf16_quarter_matrix(32, 12, g2_sa), "B": make_bf16_quarter_matrix(32, 11, g2_sb)},
    )

  def _lu_gen(pins: Sequence[int], seeds: Sequence[int]) -> dict[str, bytes]:
    flat: dict[str, bytes] = {}
    for c, sb in zip(pins, seeds, strict=True):
      pref = "" if int(c) == 0 else f"ctx{int(c)}_"
      flat[f"{pref}A"] = make_bf16_quarter_matrix(64, 16, int(sb))
      flat[f"{pref}B"] = make_bf16_quarter_matrix(64, 16, int(sb) + 17)
    return flat

  return _lu_gen(spec["g1_pins"], spec["g1_seeds"]), _lu_gen(spec["g2_pins"], spec["g2_seeds"])


def export_authoritative_cancel_contracts() -> dict[str, dict[str, dict[str, Any]]]:
  out: dict[str, dict[str, dict[str, Any]]] = {}
  for rid, cps in CANCEL_PRECAPTURE_SPECS.items():
    out[rid] = {cp: copy.deepcopy({k: spec[k] for k in _CANCEL_CONTRACT_KEYS}) for cp, spec in cps.items()}
  return out


def validate_external_cancel_contracts(
  raw: Any, *, builds: Mapping[str, Any], require_pins: bool = True
) -> None:
  """Strictly validate `architecture_scope.cancel_contracts` across all 4 rows / 11 cancel points."""
  if not isinstance(raw, Mapping) or not raw:
    raise RowContractError("input_error", "architecture_scope.cancel_contracts must be non-empty mapping")
  auth_all = export_authoritative_cancel_contracts()
  if set(raw.keys()) != set(auth_all.keys()):
    raise RowContractError(
      "input_error",
      f"cancel_contracts row set mismatch: missing={sorted(set(auth_all) - set(raw))}, "
      f"extra={sorted(set(raw) - set(auth_all))}",
    )
  for rid, auth_cps in auth_all.items():
    ext_cps = raw[rid]
    if not isinstance(ext_cps, Mapping) or set(ext_cps.keys()) != set(auth_cps.keys()):
      raise RowContractError(
        "input_error",
        f"cancel_contracts.{rid} cancel_point set mismatch: "
        f"want={sorted(auth_cps)} got={sorted(ext_cps) if isinstance(ext_cps, Mapping) else ext_cps!r}",
      )
    for cp, auth_sc in auth_cps.items():
      label = f"cancel_contracts.{rid}.{cp}"
      ext_sc = ext_cps[cp]
      if not isinstance(ext_sc, Mapping):
        raise RowContractError("input_error", f"{label} must be a mapping")
      unknown = set(ext_sc.keys()) - set(auth_sc.keys()) - _CANCEL_EXTRA_PIN_KEYS
      if unknown:
        raise RowContractError("input_error", f"{label} unknown keys: {sorted(unknown)}")
      for k, want_val in auth_sc.items():
        if k not in ext_sc or ext_sc[k] != want_val:
          raise RowContractError("input_error", f"{label}.{k}={ext_sc.get(k)!r} != {want_val!r}")
      if builds and str(auth_sc["build_key"]) not in builds:
        raise RowContractError("input_error", f"{label} references missing build {auth_sc['build_key']!r}")
      if require_pins or "program" in ext_sc:
        if "program" not in ext_sc:
          raise RowContractError("input_error", f"{label} missing required dual-slot program pin")
        validate_dual_slot_v4_program_pin(ext_sc["program"], label=label, require_distinct_ab=True)
      if require_pins or "gen1_input_sha256" in ext_sc:
        validate_exact_sha_map(
          ext_sc.get("gen1_input_sha256"), auth_sc["gen1_input_names"], label=f"{label}.gen1_input_sha256"
        )
      if require_pins or "gen2_input_sha256" in ext_sc:
        validate_exact_sha_map(
          ext_sc.get("gen2_input_sha256"), auth_sc["gen2_input_names"], label=f"{label}.gen2_input_sha256"
        )
      if require_pins and ext_sc["gen1_input_sha256"] == ext_sc["gen2_input_sha256"]:
        raise RowContractError(
          "input_error", f"{label}: gen1_input_sha256 and gen2_input_sha256 must differ for real reuse"
        )


# ---------------------------------------------------------------------------
# 3. Standalone Architecture & Refusal Row Contracts (5 rows)
# ---------------------------------------------------------------------------


def _build_refusal_row_template(row_id: str) -> dict[str, dict[str, Any]]:
  out: dict[str, dict[str, Any]] = {}
  for rid, spec in REQUIRED_REFUSAL_CONTRACTS[row_id].items():
    entry: dict[str, Any] = {
      "layer": str(spec["layer"]),
      "enforcement_scope": str(spec["enforcement_scope"]),
      "category": str(spec["category"]),
      "reason_code": str(spec["reason_code"]),
      "replay_kind": str(spec["replay_kind"]),
      "target": str(spec["exact_target"]),
      "instances": int(spec["exact_instances"]),
      "config_relpath": str(spec["exact_config_relpath"]),
    }
    if spec["replay_kind"] == "v4_policy_validate":
      entry["artifact_file"] = f"{rid}_policy.json"
    else:
      for param_k, src_k in (
        ("requested_pairs", "exact_requested_pairs"),
        ("expected_limit", "exact_expected_limit"),
        ("task_a_pairs", "exact_task_a_pairs"),
        ("task_b_pairs", "exact_task_b_pairs"),
        ("hold_cycles", "exact_hold_cycles"),
      ):
        if src_k in spec:
          entry[param_k] = int(spec[src_k])
    out[rid] = entry
  return out


REQUIRED_ARCH_ROW_CONTRACTS: dict[str, dict[str, Any]] = {
  "at06_v4_original_rvv_functional_and_overlap": {
    "d_variant_scope": "suspended_original_rvv_only",
    "captures": {
      "n2_at06a_tail_diffcfg": {
        "instances": 2,
        "target": "cu_c2_n2",
        "build_key": "v4_n2",
        "composed_release": True,
        "mode": "dual",
        "pins": [0, 1],
        "slots_by_context": {"0": "A", "1": "B"},
        "input_names": ["X", "ctx1_X", "ctx1_B"],
        "output_names": ["ctx0_Y", "ctx1_Y"],
      },
      "n2_at06b_same_owner_overlap": {
        "instances": 2,
        "target": "cu_c2_n2",
        "build_key": "v4_n2",
        "composed_release": False,
        "mode": "dual",
        "pins": [0, 1],
        "slots_by_context": {"0": "A", "1": "B"},
        "input_names": ["A", "B", "ctx1_A", "ctx1_B"],
        "output_names": ["ctx0_Y", "ctx1_Y"],
      },
      "n4_at06a_tail_diffcfg": {
        "instances": 4,
        "target": "cu_c2_n4",
        "build_key": "v4_n4",
        "composed_release": True,
        "mode": "dual",
        "pins": [0, 1],
        "slots_by_context": {"0": "A", "1": "B"},
        "input_names": ["X", "ctx1_X", "ctx1_B"],
        "output_names": ["ctx0_Y", "ctx1_Y"],
      },
      "n4_at06b_same_owner_overlap": {
        "instances": 4,
        "target": "cu_c2_n4",
        "build_key": "v4_n4",
        "composed_release": False,
        "mode": "dual",
        "pins": [0, 1],
        "slots_by_context": {"0": "A", "1": "B"},
        "input_names": ["A", "B", "ctx1_A", "ctx1_B"],
        "output_names": ["ctx0_Y", "ctx1_Y"],
      },
      "n4_at06c_cross_ctx_fake_overlap": {
        "instances": 4,
        "target": "cu_c2_n4",
        "build_key": "v4_n4",
        "composed_release": True,
        "mode": "dual",
        "pins": [0, 1],
        "slots_by_context": {"0": "A", "1": "B"},
        "input_names": ["X", "ctx1_A", "ctx1_B"],
        "output_names": ["ctx0_Y", "ctx1_Y"],
        "slot_b_example_ref": "cu_n4_matmul",
      },
    },
  },
  "repair_p1_05_narrowed_end_scope": {
    "instances": 4,
    "target": "cu_c2_n4",
    "build_key": "v4_n4",
    "legs": ["related_store_held", "disjoint_p_delayed", "peer_ctx1_move_delayed"],
    "baseline_input_names": ["A", "B", "P"],
    "peer_dual_input_names": ["A", "B", "P", "ctx1_A", "ctx1_B", "ctx1_P"],
    "output_names_single": ["ctx0_Y"],
    "output_names_peer": ["ctx0_Y", "ctx1_Y"],
  },
  "repair_p2_01_last_use_w1_reclaim": {
    "instances": 3,
    "target": "cu_c2_n3",
    "build_key": "v4_n3",
    "oracle_kind": "ex4_matmul_relu",
    "require_real_rvv_tail": True,
    "input_names": ["A", "B", "ctx1_A", "ctx1_B"],
    "output_names": ["ctx0_Y", "ctx1_Y"],
    "controls": {
      "n3_peer_wake": {
        "reclaim": True,
        "mode": "dual",
        "pins": [0, 1],
        "slots_by_context": {"0": "A", "1": "B"},
      },
      "n3_whole_task": {
        "reclaim": False,
        "mode": "dual",
        "pins": [0, 1],
        "slots_by_context": {"0": "A", "1": "B"},
      },
    },
  },
  "repair_p1_02_general_value_dag_and_widen": {
    "refusals": _build_refusal_row_template("repair_p1_02_general_value_dag_and_widen")
  },
  "at02a_v4_quota_and_deadlock_controls": {
    "positive_ref_rows": ["repair_p2_01_last_use_w1_reclaim"],
    "refusals": _build_refusal_row_template("at02a_v4_quota_and_deadlock_controls"),
  },
}


def export_authoritative_arch_row_contracts() -> dict[str, dict[str, Any]]:
  return copy.deepcopy(REQUIRED_ARCH_ROW_CONTRACTS)


def _validate_refusal_row_contract(
  ext_refs: Any, auth_refs: Mapping[str, Mapping[str, Any]], *, label: str
) -> None:
  if not isinstance(ext_refs, Mapping) or set(ext_refs.keys()) != set(auth_refs.keys()):
    raise RowContractError(
      "input_error",
      f"{label}.refusals mismatch: want={sorted(auth_refs)} "
      f"got={sorted(ext_refs) if isinstance(ext_refs, Mapping) else ext_refs!r}",
    )
  seen_pol_shas: dict[str, str] = {}
  for rid, auth_c in sorted(auth_refs.items()):
    ext_c = ext_refs[rid]
    rlabel = f"{label}.refusals.{rid}"
    if not isinstance(ext_c, Mapping):
      raise RowContractError("input_error", f"{rlabel} must be a mapping")
    is_pol = auth_c["replay_kind"] == "v4_policy_validate"
    extra_keys = {"config_sha256", "text_bytes", "policy_artifact_sha256"} if is_pol else {"config_sha256"}
    unknown = set(ext_c.keys()) - set(auth_c.keys()) - extra_keys
    if unknown:
      raise RowContractError("input_error", f"{rlabel} unknown keys: {sorted(unknown)}")
    for k, want_val in auth_c.items():
      if k not in ext_c or ext_c[k] != want_val:
        raise RowContractError("input_error", f"{rlabel}.{k}={ext_c.get(k)!r} != {want_val!r}")
    if not is_hex64(ext_c.get("config_sha256")):
      raise RowContractError("input_error", f"{rlabel}.config_sha256 must be 64-hex sha256")
    if is_pol:
      tb = ext_c.get("text_bytes")
      if not _is_exact_int(tb) or tb <= 0:
        raise RowContractError("input_error", f"{rlabel}.text_bytes must be positive int, got {tb!r}")
      psha = ext_c.get("policy_artifact_sha256")
      if not is_hex64(psha):
        raise RowContractError("input_error", f"{rlabel}.policy_artifact_sha256 must be 64-hex sha256")
      if psha in seen_pol_shas:
        raise RowContractError(
          "input_error",
          f"{label}: refusal {rid!r} and {seen_pol_shas[psha]!r} share identical policy_artifact_sha256",
        )
      seen_pol_shas[psha] = rid


def validate_external_arch_row_contracts(
  raw: Any, *, builds: Mapping[str, Any], packages: Mapping[str, Any] | None = None
) -> None:
  """Strictly validate `architecture_scope.arch_row_contracts` (AT-06, P1-05, P2-01, P1-02, AT-02a)."""
  if not isinstance(raw, Mapping) or not raw:
    raise RowContractError("input_error", "architecture_scope.arch_row_contracts must be non-empty mapping")
  if set(raw.keys()) != set(REQUIRED_ARCH_ROW_CONTRACTS.keys()):
    raise RowContractError(
      "input_error",
      f"arch_row_contracts row set mismatch: "
      f"missing={sorted(set(REQUIRED_ARCH_ROW_CONTRACTS) - set(raw))}, "
      f"extra={sorted(set(raw) - set(REQUIRED_ARCH_ROW_CONTRACTS))}",
    )

  # 1. AT-06
  auth_at06 = REQUIRED_ARCH_ROW_CONTRACTS["at06_v4_original_rvv_functional_and_overlap"]
  ext_at06 = raw["at06_v4_original_rvv_functional_and_overlap"]
  if (
    not isinstance(ext_at06, Mapping)
    or set(ext_at06.keys()) != set(auth_at06.keys())
    or ext_at06.get("d_variant_scope") != auth_at06["d_variant_scope"]
  ):
    raise RowContractError("input_error", "arch_row_contracts.at06 schema or d_variant_scope mismatch")
  ext_caps = ext_at06.get("captures")
  auth_caps = auth_at06["captures"]
  if not isinstance(ext_caps, Mapping) or set(ext_caps.keys()) != set(auth_caps.keys()):
    raise RowContractError("input_error", f"arch_row_contracts.at06.captures != {sorted(auth_caps)}")
  for cname, auth_c in sorted(auth_caps.items()):
    clabel = f"arch_row_contracts.at06.captures.{cname}"
    ext_c = ext_caps[cname]
    if not isinstance(ext_c, Mapping):
      raise RowContractError("input_error", f"{clabel} must be mapping")
    unknown = set(ext_c.keys()) - set(auth_c.keys()) - {"program", "input_sha256"}
    if unknown:
      raise RowContractError("input_error", f"{clabel} unknown keys: {sorted(unknown)}")
    for k, want_val in auth_c.items():
      if k not in ext_c or ext_c[k] != want_val:
        raise RowContractError("input_error", f"{clabel}.{k}={ext_c.get(k)!r} != {want_val!r}")
    if builds and str(auth_c["build_key"]) not in builds:
      raise RowContractError("input_error", f"{clabel} references missing build {auth_c['build_key']!r}")
    validate_dual_slot_v4_program_pin(ext_c.get("program"), label=clabel, require_distinct_ab=True)
    validate_exact_sha_map(ext_c.get("input_sha256"), auth_c["input_names"], label=f"{clabel}.input_sha256")
  if ext_caps["n2_at06a_tail_diffcfg"]["input_sha256"] != ext_caps["n4_at06a_tail_diffcfg"]["input_sha256"]:
    raise RowContractError("input_error", "arch_row_contracts.at06: n2/n4 at06a inputs must match")
  if (
    ext_caps["n2_at06b_same_owner_overlap"]["input_sha256"]
    != ext_caps["n4_at06b_same_owner_overlap"]["input_sha256"]
  ):
    raise RowContractError("input_error", "arch_row_contracts.at06: n2/n4 at06b inputs must match")
  if packages and isinstance(packages.get("cu_n4_matmul"), Mapping):
    mm_b = (packages["cu_n4_matmul"].get("slots") or {}).get("B")
    c_b = ext_caps["n4_at06c_cross_ctx_fake_overlap"]["program"]["slots"]["B"]
    if isinstance(mm_b, Mapping) and (
      c_b["elf_sha256"] != mm_b.get("elf_sha256") or c_b["package_hash"] != mm_b.get("package_hash")
    ):
      raise RowContractError(
        "input_error", "arch_row_contracts.at06.n4_at06c slot B diverges from packages.cu_n4_matmul.slots.B"
      )

  # 2. P1-05
  auth_p105 = REQUIRED_ARCH_ROW_CONTRACTS["repair_p1_05_narrowed_end_scope"]
  ext_p105 = raw["repair_p1_05_narrowed_end_scope"]
  p105_lbl = "arch_row_contracts.repair_p1_05_narrowed_end_scope"
  if not isinstance(ext_p105, Mapping):
    raise RowContractError("input_error", f"{p105_lbl} must be mapping")
  unknown_p105 = (
    set(ext_p105.keys())
    - set(auth_p105.keys())
    - {"program", "baseline_input_sha256", "peer_dual_input_sha256"}
  )
  if unknown_p105:
    raise RowContractError("input_error", f"{p105_lbl} unknown keys: {sorted(unknown_p105)}")
  for k, want_val in auth_p105.items():
    if k not in ext_p105 or ext_p105[k] != want_val:
      raise RowContractError("input_error", f"{p105_lbl}.{k}={ext_p105.get(k)!r} != {want_val!r}")
  if builds and str(auth_p105["build_key"]) not in builds:
    raise RowContractError("input_error", f"{p105_lbl} missing build {auth_p105['build_key']!r}")
  validate_dual_slot_v4_program_pin(ext_p105.get("program"), label=p105_lbl, require_distinct_ab=True)
  validate_exact_sha_map(
    ext_p105.get("baseline_input_sha256"),
    auth_p105["baseline_input_names"],
    label=f"{p105_lbl}.baseline_input_sha256",
  )
  validate_exact_sha_map(
    ext_p105.get("peer_dual_input_sha256"),
    auth_p105["peer_dual_input_names"],
    label=f"{p105_lbl}.peer_dual_input_sha256",
  )
  for k in ("A", "B", "P"):
    if ext_p105["peer_dual_input_sha256"][k] != ext_p105["baseline_input_sha256"][k]:
      raise RowContractError(
        "input_error", f"{p105_lbl}: peer_dual input {k} must match baseline_input_sha256[{k}]"
      )
  for k in ("A", "B"):
    if ext_p105["peer_dual_input_sha256"][f"ctx1_{k}"] == ext_p105["peer_dual_input_sha256"][k]:
      raise RowContractError("input_error", f"{p105_lbl}: peer_dual ctx1_{k} must differ from ctx0 {k}")

  # 3. P2-01
  auth_p201 = REQUIRED_ARCH_ROW_CONTRACTS["repair_p2_01_last_use_w1_reclaim"]
  ext_p201 = raw["repair_p2_01_last_use_w1_reclaim"]
  p201_lbl = "arch_row_contracts.repair_p2_01_last_use_w1_reclaim"
  if not isinstance(ext_p201, Mapping) or set(ext_p201.keys()) != set(auth_p201.keys()):
    raise RowContractError("input_error", f"{p201_lbl} key mismatch")
  for k in (
    "instances",
    "target",
    "build_key",
    "oracle_kind",
    "require_real_rvv_tail",
    "input_names",
    "output_names",
  ):
    if ext_p201.get(k) != auth_p201[k]:
      raise RowContractError("input_error", f"{p201_lbl}.{k}={ext_p201.get(k)!r} != {auth_p201[k]!r}")
  if builds and str(auth_p201["build_key"]) not in builds:
    raise RowContractError("input_error", f"{p201_lbl} missing build {auth_p201['build_key']!r}")
  ext_ctrls = ext_p201.get("controls")
  auth_ctrls = auth_p201["controls"]
  if not isinstance(ext_ctrls, Mapping) or set(ext_ctrls.keys()) != set(auth_ctrls.keys()):
    raise RowContractError("input_error", f"{p201_lbl}.controls != {sorted(auth_ctrls)}")
  for cname, auth_c in sorted(auth_ctrls.items()):
    clabel = f"{p201_lbl}.controls.{cname}"
    ext_c = ext_ctrls[cname]
    if not isinstance(ext_c, Mapping):
      raise RowContractError("input_error", f"{clabel} must be mapping")
    unknown = set(ext_c.keys()) - set(auth_c.keys()) - {"program", "input_sha256"}
    if unknown:
      raise RowContractError("input_error", f"{clabel} unknown keys: {sorted(unknown)}")
    for k, want_val in auth_c.items():
      if k not in ext_c or ext_c[k] != want_val:
        raise RowContractError("input_error", f"{clabel}.{k}={ext_c.get(k)!r} != {want_val!r}")
    validate_dual_slot_v4_program_pin(ext_c.get("program"), label=clabel, require_distinct_ab=True)
    validate_exact_sha_map(
      ext_c.get("input_sha256"), auth_p201["input_names"], label=f"{clabel}.input_sha256"
    )
  if ext_ctrls["n3_peer_wake"]["program"] == ext_ctrls["n3_whole_task"]["program"]:
    raise RowContractError(
      "input_error", f"{p201_lbl}: n3_peer_wake and n3_whole_task must have distinct program pins"
    )
  if ext_ctrls["n3_peer_wake"]["input_sha256"] != ext_ctrls["n3_whole_task"]["input_sha256"]:
    raise RowContractError(
      "input_error", f"{p201_lbl}: n3_peer_wake and n3_whole_task must share identical input_sha256"
    )

  # 4. P1-02
  auth_p102 = REQUIRED_ARCH_ROW_CONTRACTS["repair_p1_02_general_value_dag_and_widen"]
  ext_p102 = raw["repair_p1_02_general_value_dag_and_widen"]
  if not isinstance(ext_p102, Mapping) or set(ext_p102.keys()) != {"refusals"}:
    raise RowContractError(
      "input_error", "arch_row_contracts.repair_p1_02 must have exact key ['refusals']"
    )
  _validate_refusal_row_contract(
    ext_p102["refusals"], auth_p102["refusals"], label="arch_row_contracts.repair_p1_02"
  )

  # 5. AT-02a
  auth_at02a = REQUIRED_ARCH_ROW_CONTRACTS["at02a_v4_quota_and_deadlock_controls"]
  ext_at02a = raw["at02a_v4_quota_and_deadlock_controls"]
  if (
    not isinstance(ext_at02a, Mapping)
    or set(ext_at02a.keys()) != set(auth_at02a.keys())
    or ext_at02a.get("positive_ref_rows") != auth_at02a["positive_ref_rows"]
  ):
    raise RowContractError("input_error", "arch_row_contracts.at02a schema or positive_ref_rows mismatch")
  _validate_refusal_row_contract(
    ext_at02a["refusals"], auth_at02a["refusals"], label="arch_row_contracts.at02a"
  )


# ---------------------------------------------------------------------------
# 4. Segregated Legacy Regression Row Contracts (4 rows)
# ---------------------------------------------------------------------------

REQUIRED_LEGACY_CONTRACTS: dict[str, dict[str, Any]] = {
  "legacy_reg_cs1_matmul_dual": {
    "target": "cs1_c2",
    "build_key": "cs1_c2_vme",
    "config_relpath": LEGACY_CS1_CONFIG_RELPATH,
    "scenario_relpath": LEGACY_CS1_MATMUL_SCENARIO_RELPATH,
    "package_name": "matmul_kblock",
    "executed_slot": "A",
    "modes": ["ctx0", "ctx1", "dual"],
    "input_names_by_ctx": {"ctx0": ["MAT_A", "MAT_B"], "ctx1": ["MAT_A1", "MAT_B1"]},
  },
  "legacy_reg_cs1_rvv_smoke": {
    "target": "cs1_c2",
    "build_key": "cs1_c2_vme",
    "config_relpath": LEGACY_CS1_CONFIG_RELPATH,
    "scenario_relpath": LEGACY_CS1_RVV_SCENARIO_RELPATH,
    "cases": {
      cname: {"package_dir": pkg_dir, "executed_slot": "A", "input_names": list(inames)}
      for cname, pkg_dir, inames in LEGACY_CS1_RVV_CASE_SPECS
    },
  },
  "legacy_reg_r5_v3_and_v1_v2_packages": {
    "v4_builds": ["v4_n1", "v4_n2", "v4_n3", "v4_n4"],
    "r5_builds": ["r5_n1", "r5_n2"],
    "targets_covered": ["cu_c2_n1", "cu_c2_n2", "cu_c2_n3", "cu_c2_n4"],
    "downgrade_probe_package": "cu_n4_pow",
    "refused_legacy_symbols": list(LEGACY_R5_REFUSED_SYMBOLS),
  },
  "legacy_reg_g1_and_g1_cu_seals": {
    "required_g1_checks": sorted({"gate.spec", *REQUIRED_G1_CHECKS}),
    "required_g1_cu_checks": sorted({"gate.spec", *REQUIRED_G1_CHECKS, "cu.seal"}),
  },
}


def export_authoritative_legacy_contracts() -> dict[str, dict[str, Any]]:
  return copy.deepcopy(REQUIRED_LEGACY_CONTRACTS)


def validate_external_legacy_contracts(
  raw: Any, *, builds: Mapping[str, Any], expected_cu_seal_sha256: str | None = None
) -> None:
  """Strictly validate `architecture_scope.legacy_contracts` across all 4 segregated legacy rows."""
  if not isinstance(raw, Mapping) or not raw:
    raise RowContractError("input_error", "architecture_scope.legacy_contracts must be non-empty mapping")
  if set(raw.keys()) != set(REQUIRED_LEGACY_CONTRACTS.keys()):
    raise RowContractError(
      "input_error",
      f"legacy_contracts row set mismatch: "
      f"missing={sorted(set(REQUIRED_LEGACY_CONTRACTS) - set(raw))}, "
      f"extra={sorted(set(raw) - set(REQUIRED_LEGACY_CONTRACTS))}",
    )

  # 1. legacy_reg_cs1_matmul_dual
  auth_mm = REQUIRED_LEGACY_CONTRACTS["legacy_reg_cs1_matmul_dual"]
  ext_mm = raw["legacy_reg_cs1_matmul_dual"]
  mm_lbl = "legacy_contracts.legacy_reg_cs1_matmul_dual"
  if not isinstance(ext_mm, Mapping):
    raise RowContractError("input_error", f"{mm_lbl} must be mapping")
  unknown_mm = (
    set(ext_mm.keys())
    - set(auth_mm.keys())
    - {"config_sha256", "scenario_sha256", "package", "input_sha256"}
  )
  if unknown_mm:
    raise RowContractError("input_error", f"{mm_lbl} unknown keys: {sorted(unknown_mm)}")
  for k, want_val in auth_mm.items():
    if k not in ext_mm or ext_mm[k] != want_val:
      raise RowContractError("input_error", f"{mm_lbl}.{k}={ext_mm.get(k)!r} != {want_val!r}")
  if builds and str(auth_mm["build_key"]) not in builds:
    raise RowContractError("input_error", f"{mm_lbl} missing build {auth_mm['build_key']!r}")
  for fld in ("config_sha256", "scenario_sha256"):
    if not is_hex64(ext_mm.get(fld)):
      raise RowContractError("input_error", f"{mm_lbl}.{fld} must be 64-hex sha256")
  validate_legacy_dual_slot_package_pin(ext_mm.get("package"), label=f"{mm_lbl}.package")
  mm_in = ext_mm.get("input_sha256")
  if not isinstance(mm_in, Mapping) or set(mm_in.keys()) != {"ctx0", "ctx1"}:
    raise RowContractError("input_error", f"{mm_lbl}.input_sha256 must have exact keys ['ctx0', 'ctx1']")
  for ctx_k, req_names in auth_mm["input_names_by_ctx"].items():
    validate_exact_sha_map(mm_in[ctx_k], req_names, label=f"{mm_lbl}.input_sha256.{ctx_k}")

  # 2. legacy_reg_cs1_rvv_smoke
  auth_rvv = REQUIRED_LEGACY_CONTRACTS["legacy_reg_cs1_rvv_smoke"]
  ext_rvv = raw["legacy_reg_cs1_rvv_smoke"]
  rvv_lbl = "legacy_contracts.legacy_reg_cs1_rvv_smoke"
  if not isinstance(ext_rvv, Mapping):
    raise RowContractError("input_error", f"{rvv_lbl} must be mapping")
  unknown_rvv = set(ext_rvv.keys()) - set(auth_rvv.keys()) - {"config_sha256", "scenario_sha256"}
  if unknown_rvv:
    raise RowContractError("input_error", f"{rvv_lbl} unknown keys: {sorted(unknown_rvv)}")
  for k in ("target", "build_key", "config_relpath", "scenario_relpath"):
    if ext_rvv.get(k) != auth_rvv[k]:
      raise RowContractError("input_error", f"{rvv_lbl}.{k}={ext_rvv.get(k)!r} != {auth_rvv[k]!r}")
  if builds and str(auth_rvv["build_key"]) not in builds:
    raise RowContractError("input_error", f"{rvv_lbl} missing build {auth_rvv['build_key']!r}")
  for fld in ("config_sha256", "scenario_sha256"):
    if not is_hex64(ext_rvv.get(fld)):
      raise RowContractError("input_error", f"{rvv_lbl}.{fld} must be 64-hex sha256")
  if ext_rvv["config_sha256"] != ext_mm["config_sha256"]:
    raise RowContractError("input_error", f"{rvv_lbl}.config_sha256 diverges from cs1_matmul config_sha256")
  ext_cases = ext_rvv.get("cases")
  auth_cases = auth_rvv["cases"]
  if not isinstance(ext_cases, Mapping) or set(ext_cases.keys()) != set(auth_cases.keys()):
    raise RowContractError("input_error", f"{rvv_lbl}.cases mismatch: want {sorted(auth_cases)}")
  seen_rvv_a_elfs: dict[str, str] = {}
  for cname, auth_c in sorted(auth_cases.items()):
    clabel = f"{rvv_lbl}.cases.{cname}"
    ext_c = ext_cases[cname]
    if not isinstance(ext_c, Mapping):
      raise RowContractError("input_error", f"{clabel} must be mapping")
    unknown = set(ext_c.keys()) - set(auth_c.keys()) - {"package", "input_sha256"}
    if unknown:
      raise RowContractError("input_error", f"{clabel} unknown keys: {sorted(unknown)}")
    for k, want_val in auth_c.items():
      if k not in ext_c or ext_c[k] != want_val:
        raise RowContractError("input_error", f"{clabel}.{k}={ext_c.get(k)!r} != {want_val!r}")
    validate_legacy_dual_slot_package_pin(ext_c.get("package"), label=f"{clabel}.package")
    validate_exact_sha_map(ext_c.get("input_sha256"), auth_c["input_names"], label=f"{clabel}.input_sha256")
    ea = ext_c["package"]["slots"]["A"]["elf_sha256"]
    if ea in seen_rvv_a_elfs:
      raise RowContractError(
        "input_error",
        f"{rvv_lbl}: cases {cname!r} and {seen_rvv_a_elfs[ea]!r} share identical slot A ELF {ea}",
      )
    seen_rvv_a_elfs[ea] = cname

  # 3. legacy_reg_r5_v3_and_v1_v2_packages
  auth_r5 = REQUIRED_LEGACY_CONTRACTS["legacy_reg_r5_v3_and_v1_v2_packages"]
  ext_r5 = raw["legacy_reg_r5_v3_and_v1_v2_packages"]
  r5_lbl = "legacy_contracts.legacy_reg_r5_v3_and_v1_v2_packages"
  if not isinstance(ext_r5, Mapping):
    raise RowContractError("input_error", f"{r5_lbl} must be mapping")
  unknown_r5 = set(ext_r5.keys()) - set(auth_r5.keys()) - {"config_sha256"}
  if unknown_r5:
    raise RowContractError("input_error", f"{r5_lbl} unknown keys: {sorted(unknown_r5)}")
  for k, want_val in auth_r5.items():
    if k not in ext_r5 or ext_r5[k] != want_val:
      raise RowContractError("input_error", f"{r5_lbl}.{k}={ext_r5.get(k)!r} != {want_val!r}")
  if builds:
    for bkey in (*auth_r5["v4_builds"], *auth_r5["r5_builds"]):
      if bkey not in builds:
        raise RowContractError("input_error", f"{r5_lbl} references missing build {bkey!r}")
  validate_exact_sha_map(
    ext_r5.get("config_sha256"), ("cu_c2_n1", "cu_c2_n4"), label=f"{r5_lbl}.config_sha256"
  )

  # 4. legacy_reg_g1_and_g1_cu_seals
  auth_g1 = REQUIRED_LEGACY_CONTRACTS["legacy_reg_g1_and_g1_cu_seals"]
  ext_g1 = raw["legacy_reg_g1_and_g1_cu_seals"]
  g1_lbl = "legacy_contracts.legacy_reg_g1_and_g1_cu_seals"
  if not isinstance(ext_g1, Mapping):
    raise RowContractError("input_error", f"{g1_lbl} must be mapping")
  unknown_g1 = set(ext_g1.keys()) - set(auth_g1.keys()) - {"expected_cu_seal_sha256"}
  if unknown_g1:
    raise RowContractError("input_error", f"{g1_lbl} unknown keys: {sorted(unknown_g1)}")
  for k, want_val in auth_g1.items():
    if k not in ext_g1 or ext_g1[k] != want_val:
      raise RowContractError("input_error", f"{g1_lbl}.{k}={ext_g1.get(k)!r} != {want_val!r}")
  g1_seal = ext_g1.get("expected_cu_seal_sha256")
  if not is_nonzero_hex64(g1_seal):
    raise RowContractError("input_error", f"{g1_lbl}.expected_cu_seal_sha256 invalid/zero: {g1_seal!r}")
  if expected_cu_seal_sha256 is not None and g1_seal != expected_cu_seal_sha256:
    raise RowContractError(
      "input_error",
      f"{g1_lbl}.expected_cu_seal_sha256 ({g1_seal}) != architecture_scope ({expected_cu_seal_sha256})",
    )


# ---------------------------------------------------------------------------
# 5. Composite / Summary Row References (6 rows) & 38/38 Coverage Closure
# ---------------------------------------------------------------------------

REQUIRED_COMPOSITE_ROW_REFS: dict[str, dict[str, Any]] = {
  "at02_v4_pool_contention_and_four_mac": {
    "child_rows": ["four_mac_n4_2plus2", "triple_lmd_n2_1plus1", "triple_lmd_n3_2plus1"]
  },
  "at02b_v4_per_vme_compute_drain_n1_to_n4": {
    "child_rows": ["triple_lmd_n1", "triple_lmd_n2_1plus1", "triple_lmd_n3_2plus1", "triple_lmd_n4_2plus2"],
    "control_groups": {"pipe_controls": ["ctrl_c_hold_c0_drain_n1", "ctrl_c_hold_c0_drain_n4"]},
  },
  "at05_v4_subregion_pipeline_and_visibility": {
    "child_rows": ["repair_p1_05_narrowed_end_scope"],
    "control_groups": {
      "pipe_controls": [
        "ctrl_e_delay_write_y0_n1",
        "ctrl_f_delay_write_final_y_n1",
        "ctrl_e_delay_write_y0_n4",
        "ctrl_f_delay_write_final_y_n4",
      ]
    },
  },
  "at05a_v4_two_level_double_buffer_and_triple_lmd": {
    "child_rows": ["triple_lmd_n1", "triple_lmd_n2_1plus1", "triple_lmd_n3_2plus1", "triple_lmd_n4_2plus2"],
    "control_groups": {"pipe_controls": ["ctrl_b_hold_c0_mac_n1", "ctrl_b_hold_c0_mac_n4"]},
  },
  "at07_v4_cancel_reset_and_same_slot_reuse": {
    "child_rows": [
      "cancel_reset_reuse_n1",
      "cancel_reset_reuse_n2",
      "cancel_reset_reuse_n3",
      "cancel_reset_reuse_n4_bilateral",
    ]
  },
  "at08_v4_facts_only_profile_and_regression": {
    "child_rows": [
      "legacy_reg_cs1_matmul_dual",
      "legacy_reg_cs1_rvv_smoke",
      "legacy_reg_r5_v3_and_v1_v2_packages",
      "legacy_reg_g1_and_g1_cu_seals",
    ],
    "deferred_scope": "facts_only_profile_deferred_to_v4_26",
  },
}


def export_authoritative_composite_row_refs() -> dict[str, dict[str, Any]]:
  return copy.deepcopy(REQUIRED_COMPOSITE_ROW_REFS)


def validate_external_composite_row_refs(
  raw: Any, *, primary_pinned_rows: set[str], pipe_control_names: set[str]
) -> None:
  """Validate all 6 composite/umbrella rows explicitly reference real externally pinned children."""
  if not isinstance(raw, Mapping) or not raw:
    raise RowContractError("input_error", "architecture_scope.composite_row_refs must be non-empty mapping")
  if set(raw.keys()) != set(REQUIRED_COMPOSITE_ROW_REFS.keys()):
    raise RowContractError(
      "input_error",
      f"composite_row_refs row set mismatch: "
      f"missing={sorted(set(REQUIRED_COMPOSITE_ROW_REFS) - set(raw))}, "
      f"extra={sorted(set(raw) - set(REQUIRED_COMPOSITE_ROW_REFS))}",
    )
  for rid, auth_spec in REQUIRED_COMPOSITE_ROW_REFS.items():
    ext_spec = raw[rid]
    if not isinstance(ext_spec, Mapping) or dict(ext_spec) != auth_spec:
      raise RowContractError(
        "input_error", f"composite_row_refs.{rid}={ext_spec!r} != authoritative {auth_spec!r}"
      )
    for child in auth_spec["child_rows"]:
      if child not in primary_pinned_rows:
        raise RowContractError(
          "input_error", f"composite_row_refs.{rid} references unpinned child row {child!r}"
        )
    for grp, ctrls in (auth_spec.get("control_groups") or {}).items():
      if grp != "pipe_controls":
        raise RowContractError("input_error", f"composite_row_refs.{rid} unknown control group {grp!r}")
      for cname in ctrls:
        if cname not in pipe_control_names:
          raise RowContractError(
            "input_error", f"composite_row_refs.{rid} references unpinned pipe_control {cname!r}"
          )


def validate_full_38_row_coverage(arch_scope: Mapping[str, Any]) -> None:
  """Prove exact 38/38 architecture row external registration with zero overlap and zero gaps."""
  sub_rows = set((arch_scope.get("subcase_contracts") or {}).keys())
  tri_rows = set((arch_scope.get("triple_lmd_contracts") or {}).keys())
  ao_all = arch_scope.get("arch_oracle_contracts") or {}
  ao_rows = set(ao_all.keys()) - {"pipe_controls"}
  at04_rows = {"at04_v4_entry_and_move_ownership"} if "at04_control_pins" in arch_scope else set()
  cancel_rows = set((arch_scope.get("cancel_contracts") or {}).keys())
  arch_rows_sec = set((arch_scope.get("arch_row_contracts") or {}).keys())
  legacy_rows = set((arch_scope.get("legacy_contracts") or {}).keys())
  comp_rows = set((arch_scope.get("composite_row_refs") or {}).keys())

  buckets = (
    ("subcase_contracts", sub_rows),
    ("triple_lmd_contracts", tri_rows),
    ("arch_oracle_contracts", ao_rows),
    ("at04_control_pins", at04_rows),
    ("cancel_contracts", cancel_rows),
    ("arch_row_contracts", arch_rows_sec),
    ("legacy_contracts", legacy_rows),
    ("composite_row_refs", comp_rows),
  )
  union_rows: set[str] = set()
  for bname, bset in buckets:
    dup = union_rows & bset
    if dup:
      raise RowContractError(
        "input_error", f"duplicate architecture row registration in {bname}: {sorted(dup)}"
      )
    union_rows |= bset

  primary_rows = union_rows - comp_rows
  pc_names: set[str] = set()
  pc_groups = (ao_all.get("pipe_controls") or {}).get("groups") or {}
  for gval in pc_groups.values():
    if isinstance(gval, Mapping):
      pc_names.update(str(c) for c in (gval.get("controls") or ()))

  validate_external_composite_row_refs(
    arch_scope.get("composite_row_refs"), primary_pinned_rows=primary_rows, pipe_control_names=pc_names
  )

  declared_raw = arch_scope.get("rows")
  if not isinstance(declared_raw, list) or not declared_raw:
    raise RowContractError("input_error", "architecture_scope.rows must be a non-empty list")
  declared = [str(r) for r in declared_raw]
  if len(set(declared)) != len(declared):
    raise RowContractError("input_error", "architecture_scope.rows contains duplicate row IDs")
  declared_set = set(declared)
  if declared_set != union_rows or len(union_rows) != 38:
    raise RowContractError(
      "input_error",
      f"architecture_scope external registration gap/drift (covered={len(union_rows)}/38): "
      f"unpinned={sorted(declared_set - union_rows)}, extra={sorted(union_rows - declared_set)}",
    )


# ---------------------------------------------------------------------------
# 6. Runtime Verifier Helpers (Dual-Slot A/B Packages, V4 Launches, Refusals, Legacy)
# ---------------------------------------------------------------------------


def verify_v4_release_ab_seals(rdir: Path, *, root_resolved: Path, label: str) -> dict[str, dict[str, str]]:
  """Verify BOTH A and B slots of a V4 release dir pass seals/ELF/v4-policy checks and A != B."""
  if rdir.is_symlink() or not rdir.resolve().is_relative_to(root_resolved):
    raise RowContractError("input_error", f"{label}: release dir escapes root or is symlink: {rdir}")
  rel_p = rdir / "release.yaml"
  frz_p = rdir / "slot_freeze.json"
  for fp in (rel_p, frz_p):
    if fp.is_symlink():
      raise RowContractError("input_error", f"{label}: symlink forbidden for {fp}")
    if not fp.is_file():
      raise RowContractError("INCOMPLETE", f"{label}: missing release metadata {fp}")
  rel_sha = file_sha256(rel_p)
  frz_sha = file_sha256(frz_p)
  out: dict[str, dict[str, str]] = {}
  for s in ("A", "B"):
    elf_p = rdir / s / "image.elf"
    pkg_p = rdir / s / "package.json"
    for fp in (elf_p, pkg_p):
      if fp.is_symlink():
        raise RowContractError("input_error", f"{label} slot {s}: symlink forbidden for {fp}")
      if not fp.is_file():
        raise RowContractError("INCOMPLETE", f"{label} slot {s}: missing release member {fp}")
    elf_bytes = elf_p.read_bytes()
    pkg_obj = parse_strict(pkg_p.read_text(encoding="utf-8"))
    if not isinstance(pkg_obj, dict):
      raise RowContractError("FAIL", f"{label} slot {s}: malformed package.json")
    try:
      verify_package_seal(pkg_obj)
      calc_hash = compute_package_hash(pkg_obj)
      verify_image(pkg_obj, elf_bytes)
    except PackageError as exc:
      raise RowContractError("FAIL", f"{label} slot {s}: sealed package/ELF failed: {exc}") from exc
    if str(pkg_obj.get("package_hash", "")) != calc_hash:
      raise RowContractError("FAIL", f"{label} slot {s}: package_hash != recomputed seal")
    (kernel,) = pkg_obj["binding_manifest"]["kernels"]
    pol = kernel["setup_policy"]
    if pol.get("schema") != "cn_cu_setup_policy/v4":
      raise RowContractError("input_error", f"{label} slot {s}: non-v4 setup_policy")
    out[s] = {
      "release_yaml_sha256": rel_sha,
      "slot_freeze_sha256": frz_sha,
      "elf_sha256": _sha256_bytes(elf_bytes),
      "package_hash": calc_hash,
      "policy_sha256": sha256_hex(canonical_bytes(_to_plain_json(pol))),
    }
  if out["A"]["elf_sha256"] == out["B"]["elf_sha256"]:
    raise RowContractError("FAIL", f"{label}: dual slots A and B must have distinct image.elf")
  if out["A"]["package_hash"] == out["B"]["package_hash"]:
    raise RowContractError("FAIL", f"{label}: dual slots A and B must have distinct package_hash")
  return out


def verify_v4_launch_against_pins(
  launch: Any, *, root: Path, prog_pin: Mapping[str, Any], input_pin: Mapping[str, str], label: str
) -> None:
  """Verify a compiled `V4Launch` against external dual-slot A/B program pin and input_sha256 pin."""
  validate_dual_slot_v4_program_pin(prog_pin, label=label, require_distinct_ab=True)
  root_res = root.resolve()
  rel_paths = launch.plan.release_paths
  if rel_paths["A"] != rel_paths["B"]:
    # Composed release: verify BOTH slots A and B of EACH component release directory!
    comp_a = verify_v4_release_ab_seals(rel_paths["A"], root_resolved=root_res, label=f"{label}[rel_A]")
    comp_b = verify_v4_release_ab_seals(rel_paths["B"], root_resolved=root_res, label=f"{label}[rel_B]")
    actual_slots = {"A": comp_a["A"], "B": comp_b["B"]}
  else:
    actual_slots = verify_v4_release_ab_seals(rel_paths["A"], root_resolved=root_res, label=label)

  for s in ("A", "B"):
    sp = prog_pin["slots"][s]
    am = actual_slots[s]
    want_rel = sp.get("release_yaml_sha256", prog_pin.get("release_yaml_sha256"))
    want_frz = sp.get("slot_freeze_sha256", prog_pin.get("slot_freeze_sha256"))
    for fld, want_v in (
      ("release_yaml_sha256", want_rel),
      ("slot_freeze_sha256", want_frz),
      ("elf_sha256", sp["elf_sha256"]),
      ("package_hash", sp["package_hash"]),
      ("policy_sha256", sp["policy_sha256"]),
    ):
      if am[fld] != want_v:
        raise RowContractError("input_error", f"{label} slot {s}: {fld} {am[fld]} != witness pin {want_v}")

  actual_in = {k: _sha256_bytes(v) for k, v in launch.inputs.items()}
  if actual_in != dict(input_pin):
    raise RowContractError(
      "input_error", f"{label}: launch inputs sha256 {actual_in} != witness pin {dict(input_pin)}"
    )


def verify_refusal_row_pins(root: Path, row_id: str, row_contract: Mapping[str, Any]) -> dict[str, Any]:
  """Verify P1-02 / AT-02a refusal policy artifacts & config digests against external pins."""
  base = root / "architecture" / row_id
  if base.is_symlink() or not base.is_dir():
    raise RowContractError("INCOMPLETE", f"{row_id}: missing refusal raw dir {base}")
  refs_pin = row_contract["refusals"]
  checked: dict[str, Any] = {}
  for rid, rspec in sorted(refs_pin.items()):
    label = f"{row_id}/{rid}"
    cfg_p = root / str(rspec["config_relpath"])
    if cfg_p.is_symlink():
      raise RowContractError("input_error", f"{label}: symlink forbidden for config {cfg_p}")
    if not cfg_p.is_file():
      raise RowContractError("INCOMPLETE", f"{label}: missing config {cfg_p}")
    got_cfg = file_sha256(cfg_p)
    if got_cfg != rspec["config_sha256"]:
      raise RowContractError(
        "input_error",
        f"{label}: config {rspec['config_relpath']} sha256 {got_cfg} != pin {rspec['config_sha256']}",
      )
    w_p = base / f"{rid}.json"
    if w_p.is_symlink():
      raise RowContractError("input_error", f"{label}: symlink forbidden for {w_p}")
    if not w_p.is_file():
      raise RowContractError("INCOMPLETE", f"{label}: missing witness file {w_p}")
    w_doc = parse_strict(w_p.read_text(encoding="utf-8"))
    if not isinstance(w_doc, dict):
      raise RowContractError("FAIL", f"{label}: malformed refusal witness JSON")
    if rspec["replay_kind"] == "v4_policy_validate":
      art_name = str(rspec["artifact_file"])
      if str(w_doc.get("artifact_file", "")) != art_name:
        raise RowContractError(
          "input_error", f"{label}: artifact_file {w_doc.get('artifact_file')!r} != pin {art_name!r}"
        )
      if w_doc.get("text_bytes") != rspec["text_bytes"]:
        raise RowContractError(
          "input_error", f"{label}: text_bytes {w_doc.get('text_bytes')!r} != pin {rspec['text_bytes']!r}"
        )
      pol_p = base / art_name
      if pol_p.is_symlink():
        raise RowContractError("input_error", f"{label}: symlink forbidden for {pol_p}")
      if not pol_p.is_file():
        raise RowContractError("INCOMPLETE", f"{label}: missing policy artifact {pol_p}")
      got_pol = file_sha256(pol_p)
      if got_pol != rspec["policy_artifact_sha256"]:
        raise RowContractError(
          "input_error",
          f"{label}: policy artifact {art_name} sha256 {got_pol} != pin {rspec['policy_artifact_sha256']}",
        )
      checked[rid] = {"policy_artifact_sha256": got_pol, "config_sha256": got_cfg}
    else:
      checked[rid] = {"config_sha256": got_cfg}
  return checked


def verify_legacy_cs1_package_ab(
  pkg_dir: Path, *, root_resolved: Path, pin: Mapping[str, Any], label: str
) -> dict[str, dict[str, str]]:
  """Verify legacy `cs1_c2` dual-slot A/B package seals, ELFs, and external pins."""
  validate_legacy_dual_slot_package_pin(pin, label=label)
  if pkg_dir.is_symlink() or not pkg_dir.resolve().is_relative_to(root_resolved):
    raise RowContractError(
      "input_error", f"{label}: legacy package dir escapes root or is symlink: {pkg_dir}"
    )
  if not pkg_dir.is_dir():
    raise RowContractError("INCOMPLETE", f"{label}: missing legacy package dir {pkg_dir}")
  rel_p = pkg_dir / "release.yaml"
  frz_p = pkg_dir / "slot_freeze.json"
  for fp, key in ((rel_p, "release_yaml_sha256"), (frz_p, "slot_freeze_sha256")):
    if fp.is_symlink():
      raise RowContractError("input_error", f"{label}: symlink forbidden for {fp}")
    if not fp.is_file():
      raise RowContractError("INCOMPLETE", f"{label}: missing {fp}")
    got = file_sha256(fp)
    if got != pin[key]:
      raise RowContractError("input_error", f"{label}: {fp.name} sha256 {got} != witness pin {pin[key]}")
  slots_out: dict[str, dict[str, str]] = {}
  for s in ("A", "B"):
    elf_p = pkg_dir / s / "image.elf"
    pkg_p = pkg_dir / s / "package.json"
    for fp in (elf_p, pkg_p):
      if fp.is_symlink():
        raise RowContractError("input_error", f"{label} slot {s}: symlink forbidden for {fp}")
      if not fp.is_file():
        raise RowContractError("INCOMPLETE", f"{label} slot {s}: missing {fp}")
    elf_bytes = elf_p.read_bytes()
    pkg_obj = parse_strict(pkg_p.read_text(encoding="utf-8"))
    if not isinstance(pkg_obj, dict):
      raise RowContractError("FAIL", f"{label} slot {s}: malformed package.json")
    try:
      verify_package_seal(pkg_obj)
      calc_hash = compute_package_hash(pkg_obj)
      verify_image(pkg_obj, elf_bytes)
    except PackageError as exc:
      raise RowContractError("FAIL", f"{label} slot {s}: legacy package/ELF seal failed: {exc}") from exc
    if str(pkg_obj.get("package_hash", "")) != calc_hash:
      raise RowContractError("FAIL", f"{label} slot {s}: package_hash != recomputed seal")
    elf_sha = _sha256_bytes(elf_bytes)
    spin = pin["slots"][s]
    if elf_sha != spin["elf_sha256"]:
      raise RowContractError(
        "input_error", f"{label} slot {s}: image.elf sha256 {elf_sha} != witness pin {spin['elf_sha256']}"
      )
    if calc_hash != spin["package_hash"]:
      raise RowContractError(
        "input_error", f"{label} slot {s}: package_hash {calc_hash} != witness pin {spin['package_hash']}"
      )
    slots_out[s] = {"elf_sha256": elf_sha, "package_hash": calc_hash}
  return slots_out
