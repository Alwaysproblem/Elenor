"""R01 independent cancel/reset/reuse derivation, boundary reconciliation, and oracle verifier.

Derives exact Gen-2 output filenames, byte lengths, read inputs, and oracle evaluation strictly from:
1. External cancel-point registration (never from capture `services.json`/`window.json`/`manifest.json`),
2. Real compiled v4 program bindings (`compile_cu_v4` + `output_bindings`), and
3. Real Gen-1/Gen-2 full owners reconstructed from `boundary.json` and reconciled across `manifest.json`,
   `window.json`, `services.json`, and `report.json`.

Strictly separates Plan §9.3 verdicts:
- `FAIL` (1): wrong value/length/digest/oracle, cross-side divergence, empty boundary, wrong flags/owner.
- `INCOMPLETE` (2): missing required capture, package, input, boundary, or output artifact.
- `input_error` (3): wrong identity, build/ELF/package mismatch, identity downgrade, empty pins, extra file,
  symlink, inode alias, duplicate/colliding nonce, or unregistered cancel point.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import stat
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TypeGuard

import yaml

from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError
from hardware.coral_nexus.verification.checkers.cu_regrade import CuExpected
from hardware.coral_nexus.verification.checkers.cu_v4_probe_check import iter_v4_probe_stream
from hardware.coral_nexus.verification.checkers.cu_v4_r07_r08_check import (
  HISTORICAL_PUBLISHED_R3_WITNESS_SHA256,
  is_historical_regrade_arch_spec,
)
from hardware.coral_nexus.verification.checkers.cu_v4_return_check import (
  UceReturnStreamVerifier,
  _extract_elf32_text_bytes,
  authenticate_uce_row_owner,
  build_owner_lookup,
  load_cancel_probe_request,
  verify_cancel_cross_streams,
)
from hardware.coral_nexus.verification.checkers.cu_v4_row_contracts import (
  RowContractError,
  validate_dual_slot_v4_program_pin,
  validate_external_cancel_contracts,
  verify_v4_release_ab_seals,
)
from pipeline_validator.cosim.cu_capture import V4_PRESERVED_RVV_FILES, file_sha256
from pipeline_validator.cosim.cu_exec_abi import CuExecError, verify_exec_receipt
from pipeline_validator.cosim.cu_execution import CuProgram, compile_cu_v4
from pipeline_validator.cosim.cu_schedule import global_name
from pipeline_validator.cosim.cu_tasks import output_bindings, validate_inputs
from pipeline_validator.cosim.run import CosimInputError
from pipeline_validator.package import PackageError, parse_strict

BOUNDARY_SCHEMA = "cn_cu_workload_boundary/v1"
_WIRE_RESET_PHASES: tuple[str, ...] = (
  "FREEZE_ISSUE",
  "CANCEL_UNISSUED",
  "DRAIN",
  "MARK_EVENTS",
  "INVALIDATE_RESIDENCY",
  "REBUILD_CREDIT",
  "RESUME_DONE",
)
_TASK_KEY_FIELDS: tuple[str, ...] = (
  "launch_generation",
  "root_launch_generation",
  "dispatch_ordinal",
  "task_id",
  "context_handle",
)
_BIND_DESC_FIELDS: tuple[str, ...] = (
  "desc_index",
  "binding_id",
  "binding_generation",
  "binding_bytes",
  "binding_offset",
  "bytes",
  "dir_in",
  "frame_offset",
  "readable",
  "writable",
)
_RELEASE_MEMBERS: tuple[str, ...] = (
  "release.yaml",
  "slot_freeze.json",
  "A/package.json",
  "A/image.elf",
  "A/compiled_program.json",
  "A/cu_progress.json",
  "B/package.json",
  "B/image.elf",
  "B/compiled_program.json",
  "B/cu_progress.json",
)
_NORMAL_BASE_FILES = frozenset(
  {"manifest.json", "window.json", "services.json", "boundary.json", "retirements.jsonl"}
)
_PASSIVE_EXTRA_FILES = frozenset({"request.json", "edges.jsonl"})
_PASSIVE_PROBE_FILES = frozenset(
  {
    "probe_request.json",
    "request.json",
    "probes.txt",
    "arch_raw.jsonl",
    "issue_raw.jsonl",
    "vme_region_raw.jsonl",
    "v4_entry.jsonl",
    "uce_issue.jsonl",
    "w4_payload.jsonl",
    "stall_and_am.jsonl",
    "mfe_w6.jsonl",
    "w1_budget.jsonl",
    *V4_PRESERVED_RVV_FILES,
  }
)
_SHARED_REPORT_SERVICE_KEYS: tuple[str, ...] = (
  "cancel_point",
  "instances",
  "provider",
  "same_dut_continuous",
  "port_reset_called",
  "timeout_seen",
  "full_tile_rtl",
  "verdict",
  "window_edges",
  "reset_phases",
  "slot_reuse",
  "late_echoes",
  "gen2_result",
  "immutability",
  "cancel_reuse_anchors",
  "seq_continuity",
  "w1_conservation",
)
_CU_ACTION_PRODUCER = 0x100000007
_ACTION_STAGE_KIND: dict[str, int] = {"submit": 1, "phase_open": 3, "chain_open": 3}
_DRAIN_FULL_MASK = 0x3F
_MEM_RSP_HDR_FIELDS: tuple[str, ...] = ("txn_id", "slice_id", "binding_generation", "visibility", "status")
_CN_WAIT_CSR = 0x7D1


class CancelCheckError(RuntimeError):
  """Structured cancel-verification error carrying an exact Plan §9.3 verdict."""

  def __init__(self, verdict: str, message: str) -> None:
    if verdict not in ("FAIL", "INCOMPLETE", "input_error"):
      raise ValueError(f"unsupported cancel verdict {verdict!r}")
    super().__init__(message)
    self.verdict = verdict


@dataclass(frozen=True)
class CancelPointContract:
  """External authoritative specification for one registered cancel/reset/reuse point."""

  row_id: str
  cancel_point: str
  instances: int
  target: str
  provider: str
  build_key: str
  g1_pins: tuple[int, ...]
  g1_slots: Mapping[int, str]
  g2_pins: tuple[int, ...]
  g2_slots: Mapping[int, str]
  oracle_kind: str
  pkg_relpath: str
  oracle_params: Mapping[str, Any] = field(default_factory=dict)
  program_pin: Mapping[str, Any] | None = None
  gen1_input_sha256: Mapping[str, str] | None = None
  gen2_input_sha256: Mapping[str, str] | None = None


@dataclass(frozen=True)
class ExpectedCancelOutput:
  """One authoritative Gen-2 output derived from actual compiled writable bindings."""

  out_label: str
  ctx_slot: int
  local_name: str
  byte_length: int
  desc_index: int


@dataclass(frozen=True)
class DerivedCancelProgram:
  """Compiled Gen-1/Gen-2 programs and exact authoritative I/O bindings."""

  g1_program: CuProgram
  g2_program: CuProgram
  expected_outputs: dict[str, ExpectedCancelOutput]
  g1_inputs: dict[str, int]
  g2_inputs: dict[str, int]
  elf_sha256_by_slot: dict[str, str]


@dataclass(frozen=True)
class ReconstructedCancelOwners:
  """Real Gen-1 and Gen-2 owners independently reconstructed from `boundary.json`."""

  reset_end_edge: int
  g1_tickets: dict[int, Mapping[str, Any]]
  g2_tickets: dict[int, Mapping[str, Any]]
  g1_ctx_gen: dict[int, int]
  g2_ctx_gen: dict[int, int]
  passive_manifest_sha256: str = ""
  total_posedges: int = 0


@dataclass(frozen=True)
class _AuthenticatedCancelScope:
  """R01-authenticated real release, slot ELFs, and passive capture objects handed to R02/R05."""

  cdir: Path
  contract: CancelPointContract
  slot_elf: Mapping[str, tuple[bytes, int]]
  owners: ReconstructedCancelOwners
  p_man: Mapping[str, Any]
  p_win: Mapping[str, Any]
  p_bnd: Mapping[str, Any]
  p_man_sha256: str
  total_posedges: int


class _AuthenticatedCancelServices(dict[str, Any]):
  """`p_svc` dict carrying R01-authenticated scope into `verify_cancel_point_r02`."""

  __slots__ = ("_r01_scope",)

  def __init__(self, mapping: Mapping[str, Any], *, scope: _AuthenticatedCancelScope) -> None:
    super().__init__(mapping)
    self._r01_scope = scope

  def __deepcopy__(self, memo: dict[int, Any]) -> dict[str, Any]:
    return {copy.deepcopy(k, memo): copy.deepcopy(v, memo) for k, v in self.items()}


@dataclass(frozen=True)
class _CancelReturnStreamContext:
  """Single-pass R05 return-verifier context passed into `reconcile_cancel_w6_streams`."""

  verifier: UceReturnStreamVerifier
  passive_run: str
  uce_bounds: Mapping[str, Any]
  last_edge: int
  owners: Mapping[tuple[int, int], Mapping[str, Any]]
  owners_lo32: Mapping[tuple[int, int], tuple[int, int]]
  owners_lo16: Mapping[tuple[int, int], tuple[int, int]]
  expected_tk: Mapping[tuple[int, int], tuple[int, tuple[int, ...]]]


def _make_contract(
  row_id: str,
  cp: str,
  n: int,
  *,
  g1_slots: dict[int, str],
  g2_slots: dict[int, str],
  oracle_kind: str,
  pkg_dir_name: str,
) -> CancelPointContract:
  return CancelPointContract(
    row_id=row_id,
    cancel_point=cp,
    instances=n,
    target=f"cu_c2_n{n}",
    provider=f"cu_exec_v4_n{n}",
    build_key=f"v4_n{n}",
    g1_pins=tuple(sorted(g1_slots)),
    g1_slots=dict(sorted(g1_slots.items())),
    g2_pins=tuple(sorted(g2_slots)),
    g2_slots=dict(sorted(g2_slots.items())),
    oracle_kind=oracle_kind,
    pkg_relpath=f"architecture/_cancel_pkgs/{pkg_dir_name}/rel_{pkg_dir_name}_n{n}",
  )


# Authoritative external registry for all 11 V4-16/V4-25 cancel/reset/reuse points (N=1..4).
CANCEL_ROW_CONTRACTS: dict[str, dict[str, CancelPointContract]] = {
  "cancel_reset_reuse_n1": {
    "mid_dma_load": _make_contract(
      "cancel_reset_reuse_n1",
      "mid_dma_load",
      1,
      g1_slots={0: "A"},
      g2_slots={0: "A"},
      oracle_kind="end_scope_2chain",
      pkg_dir_name="v4_25_n1_mid_dma_load",
    ),
    "active_mac": _make_contract(
      "cancel_reset_reuse_n1",
      "active_mac",
      1,
      g1_slots={0: "A"},
      g2_slots={0: "A"},
      oracle_kind="end_scope_2chain",
      pkg_dir_name="v4_25_n1_active_mac",
    ),
  },
  "cancel_reset_reuse_n2": {
    "drain_or_mid_rvv_tail": _make_contract(
      "cancel_reset_reuse_n2",
      "drain_or_mid_rvv_tail",
      2,
      g1_slots={0: "A"},
      g2_slots={0: "A"},
      oracle_kind="end_scope_2chain",
      pkg_dir_name="v4_25_n2_drain_or_mid_rvv_tail",
    ),
    "during_memory_backpressure": _make_contract(
      "cancel_reset_reuse_n2",
      "during_memory_backpressure",
      2,
      g1_slots={0: "A"},
      g2_slots={0: "A"},
      oracle_kind="end_scope_2chain",
      pkg_dir_name="v4_25_n2_during_memory_backpressure",
    ),
  },
  "cancel_reset_reuse_n3": {
    "during_matrix_last_use_hold": _make_contract(
      "cancel_reset_reuse_n3",
      "during_matrix_last_use_hold",
      3,
      g1_slots={0: "A"},
      g2_slots={0: "A", 1: "B"},
      oracle_kind="end_scope_2chain",
      pkg_dir_name="v4_25_n3_lu_hold",
    ),
    "cross_line_split_preload": _make_contract(
      "cancel_reset_reuse_n3",
      "cross_line_split_preload",
      3,
      g1_slots={0: "A"},
      g2_slots={0: "A"},
      oracle_kind="cancel_tail_12x11x32",
      pkg_dir_name="v4_25_n3_cross_line_split_preload",
    ),
    "preload_partial_write": _make_contract(
      "cancel_reset_reuse_n3",
      "preload_partial_write",
      3,
      g1_slots={0: "A"},
      g2_slots={0: "A"},
      oracle_kind="cancel_tail_12x11x32",
      pkg_dir_name="v4_25_n3_preload_partial_write",
    ),
    "w6_backpressure": _make_contract(
      "cancel_reset_reuse_n3",
      "w6_backpressure",
      3,
      g1_slots={0: "A"},
      g2_slots={0: "A"},
      oracle_kind="end_scope_2chain",
      pkg_dir_name="v4_25_n3_w6_bp",
    ),
  },
  "cancel_reset_reuse_n4_bilateral": {
    "ctx0_first_cancel": _make_contract(
      "cancel_reset_reuse_n4_bilateral",
      "ctx0_first_cancel",
      4,
      g1_slots={0: "A", 1: "B"},
      g2_slots={0: "A", 1: "B"},
      oracle_kind="end_scope_2chain",
      pkg_dir_name="v4_25_n4_ctx0_first_cancel",
    ),
    "ctx1_first_cancel": _make_contract(
      "cancel_reset_reuse_n4_bilateral",
      "ctx1_first_cancel",
      4,
      g1_slots={0: "A", 1: "B"},
      g2_slots={0: "A", 1: "B"},
      oracle_kind="end_scope_2chain",
      pkg_dir_name="v4_25_n4_ctx1_first_cancel",
    ),
    "bilateral_simultaneous_cancel_and_poison": _make_contract(
      "cancel_reset_reuse_n4_bilateral",
      "bilateral_simultaneous_cancel_and_poison",
      4,
      g1_slots={0: "A", 1: "B"},
      g2_slots={0: "A", 1: "B"},
      oracle_kind="end_scope_2chain",
      pkg_dir_name="v4_25_n4_bilateral_simultaneous_cancel_and_poison",
    ),
  },
}


def _is_int(val: Any) -> TypeGuard[int]:
  return type(val) is int


def _is_hex64(val: Any) -> bool:
  return isinstance(val, str) and len(val) == 64 and all(c in "0123456789abcdef" for c in val)


def _sha256_bytes(data: bytes) -> str:
  return hashlib.sha256(data).hexdigest()


def _check_regular_no_alias(path: Path, seen_inodes: dict[tuple[int, int], Path], label: str) -> None:
  if path.is_symlink():
    raise CancelCheckError("input_error", f"R6 symlink forbidden for {label}: {path}")
  if not path.is_file():
    raise CancelCheckError("INCOMPLETE", f"missing required regular file for {label}: {path}")
  st = os.lstat(path)
  if not stat.S_ISREG(st.st_mode):
    raise CancelCheckError("input_error", f"R6 non-regular file for {label}: {path}")
  key = (st.st_dev, st.st_ino)
  prev = seen_inodes.get(key)
  if prev is not None and prev != path:
    raise CancelCheckError("input_error", f"R6 inode alias detected between {prev} and {path} ({label})")
  seen_inodes[key] = path


def _read_json_strict(path: Path, *, missing_verdict: str = "INCOMPLETE") -> dict[str, Any]:
  if path.is_symlink():
    raise CancelCheckError("input_error", f"R6 symlink forbidden for evidence file: {path}")
  if not path.is_file():
    raise CancelCheckError(missing_verdict, f"missing required JSON artifact: {path}")
  try:
    obj = parse_strict(path.read_text(encoding="utf-8"))
  except (OSError, ValueError, PackageError) as exc:
    raise CancelCheckError("INCOMPLETE", f"malformed JSON {path}: {exc}") from exc
  if not isinstance(obj, dict):
    raise CancelCheckError("INCOMPLETE", f"expected JSON object in {path}")
  return obj


def _parse_pins(raw: Any, label: str) -> tuple[int, ...]:
  if not isinstance(raw, (list, tuple)) or not raw:
    raise CancelCheckError("input_error", f"{label}: pins must be a non-empty list of context slots")
  pins: list[int] = []
  for item in raw:
    if not _is_int(item) or item < 0:
      raise CancelCheckError("input_error", f"{label}: invalid context pin {item!r}")
    pins.append(item)
  if len(set(pins)) != len(pins):
    raise CancelCheckError("input_error", f"{label}: duplicate context pins {pins!r}")
  return tuple(pins)


def _parse_slots_map(raw: Any, expected_pins: tuple[int, ...], label: str) -> dict[int, str]:
  if not isinstance(raw, Mapping) or not raw:
    raise CancelCheckError("input_error", f"{label}: missing or empty slots mapping")
  parsed: dict[int, str] = {}
  for k, v in raw.items():
    try:
      ctx = int(k)
    except (TypeError, ValueError) as exc:
      raise CancelCheckError("input_error", f"{label}: invalid slot key {k!r}") from exc
    if isinstance(k, bool) or str(ctx) != str(k) or v not in ("A", "B"):
      raise CancelCheckError("input_error", f"{label}: invalid slot entry {k!r}: {v!r}")
    parsed[ctx] = str(v)
  if set(parsed) != set(expected_pins):
    raise CancelCheckError(
      "input_error", f"{label}: slots keys {sorted(parsed)} != expected pins {list(expected_pins)}"
    )
  return parsed


def _parse_custom_contract(row_id: str, cp: str, raw: Mapping[str, Any]) -> CancelPointContract:
  label = f"{row_id}/{cp}"
  n = raw.get("instances")
  if not _is_int(n) or not 1 <= n <= 4:
    raise CancelCheckError("input_error", f"{label}: invalid instances {n!r} in cancel contract")
  g1_pins = _parse_pins(raw.get("g1_pins"), f"{label} g1_pins")
  g2_pins = _parse_pins(raw.get("g2_pins"), f"{label} g2_pins")
  g1_slots = _parse_slots_map(raw.get("g1_slots"), g1_pins, f"{label} g1_slots")
  g2_slots = _parse_slots_map(raw.get("g2_slots"), g2_pins, f"{label} g2_slots")
  oracle_kind = raw.get("oracle_kind")
  if not isinstance(oracle_kind, str) or not oracle_kind.strip():
    raise CancelCheckError("input_error", f"{label}: missing oracle_kind in cancel contract")
  pkg_relpath = raw.get("pkg_relpath")
  if not isinstance(pkg_relpath, str) or not pkg_relpath.strip() or Path(pkg_relpath).is_absolute():
    raise CancelCheckError("input_error", f"{label}: invalid relative pkg_relpath {pkg_relpath!r}")
  oracle_params = raw.get("oracle_params") or {}
  if not isinstance(oracle_params, Mapping):
    raise CancelCheckError("input_error", f"{label}: oracle_params must be a mapping")
  return CancelPointContract(
    row_id=row_id,
    cancel_point=cp,
    instances=n,
    target=str(raw.get("target") or f"cu_c2_n{n}"),
    provider=str(raw.get("provider") or f"cu_exec_v4_n{n}"),
    build_key=str(raw.get("build_key") or f"v4_n{n}"),
    g1_pins=g1_pins,
    g1_slots=g1_slots,
    g2_pins=g2_pins,
    g2_slots=g2_slots,
    oracle_kind=oracle_kind,
    pkg_relpath=pkg_relpath,
    oracle_params=dict(oracle_params),
  )


def resolve_cancel_row_contracts(
  row_spec: Mapping[str, Any], arch_spec: Mapping[str, Any]
) -> tuple[list[str], dict[str, CancelPointContract] | None]:
  """Resolve external cancel-point contracts for `row_spec`.

  Official rows (`cancel_reset_reuse_n1..4`) are strictly bound to `CANCEL_ROW_CONTRACTS` and cannot
  be weakened by `row_spec` or `arch_spec`. Unseen/custom rows may supply contracts via
  `arch_spec["cancel_contracts"][row_id]`; completely unregistered rows return `None` so basic
  file/nonce checks still run before failing closed with `input_error`.
  """
  row_id = str(row_spec.get("id", ""))
  raw_cps = row_spec.get("cancel_points")
  if not isinstance(raw_cps, Sequence) or isinstance(raw_cps, (str, bytes)) or not raw_cps:
    raise CancelCheckError("input_error", f"{row_id}: empty or invalid cancel_points")
  required_cps = [str(cp) for cp in raw_cps]
  if any(not cp for cp in required_cps) or len(set(required_cps)) != len(required_cps):
    raise CancelCheckError("input_error", f"{row_id}: blank or duplicate cancel_points: {required_cps!r}")

  contracts: dict[str, CancelPointContract] | None = None
  if row_id in CANCEL_ROW_CONTRACTS:
    ext_map = arch_spec.get("cancel_contracts")
    if ext_map is not None:
      try:
        validate_external_cancel_contracts(ext_map, builds={}, require_pins=True)
      except RowContractError as exc:
        raise CancelCheckError(exc.verdict, str(exc)) from exc
      ext_row = ext_map[row_id]
      contracts = {}
      for cp_k, base_c in CANCEL_ROW_CONTRACTS[row_id].items():
        ext_cp = ext_row[cp_k]
        contracts[cp_k] = CancelPointContract(
          row_id=base_c.row_id,
          cancel_point=base_c.cancel_point,
          instances=base_c.instances,
          target=base_c.target,
          provider=base_c.provider,
          build_key=base_c.build_key,
          g1_pins=base_c.g1_pins,
          g1_slots=base_c.g1_slots,
          g2_pins=base_c.g2_pins,
          g2_slots=base_c.g2_slots,
          oracle_kind=base_c.oracle_kind,
          pkg_relpath=base_c.pkg_relpath,
          oracle_params=base_c.oracle_params,
          program_pin=copy.deepcopy(dict(ext_cp["program"])),
          gen1_input_sha256=dict(ext_cp["gen1_input_sha256"]),
          gen2_input_sha256=dict(ext_cp["gen2_input_sha256"]),
        )
    elif is_historical_regrade_arch_spec(arch_spec):
      contracts = CANCEL_ROW_CONTRACTS[row_id]
    else:
      raise CancelCheckError(
        "input_error",
        f"strict registration required for {row_id!r}: missing architecture_scope.cancel_contracts "
        f"(empty arch_spec / unregistered fallback forbidden outside published r3 digest "
        f"{HISTORICAL_PUBLISHED_R3_WITNESS_SHA256[:12]}...)",
      )
  else:
    ext_map = arch_spec.get("cancel_contracts")
    if isinstance(ext_map, Mapping) and row_id in ext_map:
      raw_row = ext_map[row_id]
      if not isinstance(raw_row, Mapping) or not raw_row:
        raise CancelCheckError("input_error", f"{row_id}: invalid cancel_contracts entry")
      contracts = {}
      for cp_k, cp_spec in raw_row.items():
        if isinstance(cp_spec, CancelPointContract):
          contracts[str(cp_k)] = cp_spec
        elif isinstance(cp_spec, Mapping):
          contracts[str(cp_k)] = _parse_custom_contract(row_id, str(cp_k), cp_spec)
        else:
          raise CancelCheckError("input_error", f"{row_id}/{cp_k}: invalid cancel contract spec")

  if contracts is not None:
    if set(required_cps) != set(contracts):
      raise CancelCheckError(
        "input_error", f"{row_id}: cancel_points {sorted(required_cps)} != registered {sorted(contracts)}"
      )
    first_c = next(iter(contracts.values()))
    for field_name, expected_val in (
      ("targets", [first_c.target]),
      ("providers", [first_c.provider]),
      ("build_keys", [first_c.build_key]),
    ):
      if field_name in row_spec and list(row_spec[field_name]) != expected_val:
        raise CancelCheckError(
          "input_error", f"{row_id}: {field_name}={row_spec[field_name]!r} != registered {expected_val!r}"
        )
  return required_cps, contracts


def _load_and_verify_build(
  root: Path, contract: CancelPointContract, extra_seen: dict[tuple[int, int], Path], label: str
) -> tuple[Path, dict[str, Any], str, str]:
  cfg_p = root / "configs" / f"{contract.target}.yaml"
  lib_p = root / "builds_sync" / contract.build_key / "libcn_cosim.so"
  meta_p = root / "builds_sync" / contract.build_key / "build_meta.json"
  for p, nm in (
    (cfg_p, f"{label}/config/{contract.target}.yaml"),
    (lib_p, f"{label}/builds_sync/{contract.build_key}/libcn_cosim.so"),
    (meta_p, f"{label}/builds_sync/{contract.build_key}/build_meta.json"),
  ):
    _check_regular_no_alias(p, extra_seen, nm)
  try:
    cfg = yaml.safe_load(cfg_p.read_bytes())
  except (OSError, yaml.YAMLError) as exc:
    raise CancelCheckError("INCOMPLETE", f"{label}: malformed target config {cfg_p}: {exc}") from exc
  if (
    not isinstance(cfg, dict)
    or cfg.get("name") != contract.target
    or int(cfg.get("capabilities", {}).get("physical_instance_count", -1)) != contract.instances
  ):
    raise CancelCheckError("input_error", f"{label}: config {cfg_p} disagrees with {contract.target}")
  lib_sha = file_sha256(lib_p)
  rcpt_sha = file_sha256(meta_p)
  try:
    verify_exec_receipt(lib_p, target=cfg, table_version=4, receipt_sha256=rcpt_sha)
  except CuExecError as exc:
    raise CancelCheckError("input_error", f"{label}: build receipt verification failed: {exc}") from exc
  return cfg_p, cfg, lib_sha, rcpt_sha


def _verify_manifests_identity(
  man_objs: Mapping[str, Mapping[str, Any]],
  contract: CancelPointContract,
  *,
  lib_sha: str,
  rcpt_sha: str,
  label: str,
) -> int:
  want_g1_slots = {str(k): v for k, v in contract.g1_slots.items()}
  want_g2_slots = {str(k): v for k, v in contract.g2_slots.items()}
  want_oracle = {"kind": contract.oracle_kind, "pins": list(contract.g2_pins), **contract.oracle_params}
  epochs: dict[str, int] = {}
  for side in ("normal", "passive"):
    man = man_objs[side]
    if man.get("debug") or man.get("inject") or man.get("injection"):
      raise CancelCheckError("input_error", f"{label}: {side}/manifest.json carries debug/injection marker")
    if man.get("mode") != side:
      raise CancelCheckError(
        "input_error", f"{label}: {side}/manifest.json mode={man.get('mode')!r} != {side!r}"
      )
    if man.get("card") != "V4-16":
      raise CancelCheckError(
        "input_error", f"{label}: {side}/manifest.json card={man.get('card')!r} != 'V4-16'"
      )
    if man.get("cancel_point") != contract.cancel_point:
      raise CancelCheckError(
        "input_error",
        f"{label}: {side}/manifest.json cancel_point={man.get('cancel_point')!r} != "
        f"{contract.cancel_point!r}",
      )
    if not _is_int(man.get("instances")) or man["instances"] != contract.instances:
      raise CancelCheckError(
        "input_error",
        f"{label}: {side}/manifest.json instances={man.get('instances')!r} != {contract.instances}",
      )
    if man.get("library_sha256") != lib_sha:
      raise CancelCheckError(
        "input_error",
        f"{label}: {side}/manifest.json library_sha256={man.get('library_sha256')!r} != {lib_sha}",
      )
    if man.get("build_receipt_sha256") != rcpt_sha:
      raise CancelCheckError(
        "input_error",
        f"{label}: {side}/manifest.json build_receipt_sha256={man.get('build_receipt_sha256')!r} "
        f"!= {rcpt_sha}",
      )
    ep = man.get("epoch")
    if not _is_int(ep) or not 0 < ep < (1 << 64):
      raise CancelCheckError("input_error", f"{label}: {side}/manifest.json invalid epoch={ep!r}")
    epochs[side] = ep
    if man.get("g1_slots") != want_g1_slots or man.get("g2_slots") != want_g2_slots:
      raise CancelCheckError(
        "input_error",
        f"{label}: {side}/manifest.json slots mismatch "
        f"(g1={man.get('g1_slots')!r}, g2={man.get('g2_slots')!r})",
      )
    ora = man.get("oracle_spec")
    if not isinstance(ora, Mapping):
      raise CancelCheckError("input_error", f"{label}: {side}/manifest.json missing oracle_spec")
    _parse_pins(ora.get("pins"), f"{label}/{side}/manifest.json oracle_spec")
    if dict(ora) != want_oracle:
      raise CancelCheckError(
        "input_error", f"{label}: {side}/manifest.json oracle_spec={ora!r} != registered {want_oracle!r}"
      )

  n_ident = {k: v for k, v in man_objs["normal"].items() if k not in ("mode", "nonce", "admissions")}
  p_ident = {k: v for k, v in man_objs["passive"].items() if k not in ("mode", "nonce", "admissions")}
  if n_ident != p_ident:
    raise CancelCheckError("input_error", f"{label}: normal vs passive manifest identity diverged")
  return epochs["passive"]


def _derive_program_bindings(
  root: Path,
  contract: CancelPointContract,
  *,
  cfg_p: Path,
  cfg: dict[str, Any],
  epoch: int,
  man_objs: Mapping[str, Mapping[str, Any]],
  extra_seen: dict[tuple[int, int], Path],
  label: str,
) -> DerivedCancelProgram:
  root_res = root.resolve()
  pkg_raw = root / contract.pkg_relpath
  if pkg_raw.is_symlink():
    raise CancelCheckError("input_error", f"{label}: symlink forbidden for cancel package dir: {pkg_raw}")
  pkg_dir = pkg_raw.resolve()
  if not pkg_dir.is_relative_to(root_res):
    raise CancelCheckError(
      "input_error", f"{label}: cancel package path escapes root: {contract.pkg_relpath}"
    )
  if not pkg_dir.is_dir():
    raise CancelCheckError("INCOMPLETE", f"{label}: missing cancel release package directory: {pkg_dir}")
  for rel in _RELEASE_MEMBERS:
    mp = pkg_dir / rel
    _check_regular_no_alias(mp, extra_seen, f"{label}/pkg/{rel}")
    if not mp.resolve().is_relative_to(pkg_dir):
      raise CancelCheckError("input_error", f"{label}: release member escapes package dir: {rel}")

  try:
    g2_prog, _, _ = compile_cu_v4(
      {"A": pkg_dir, "B": pkg_dir}, dict(contract.g2_slots), contract.g2_pins, cfg_p, cfg, epoch
    )
    if contract.g1_pins == contract.g2_pins and dict(contract.g1_slots) == dict(contract.g2_slots):
      g1_prog = g2_prog
    else:
      g1_prog, _, _ = compile_cu_v4(
        {"A": pkg_dir, "B": pkg_dir}, dict(contract.g1_slots), contract.g1_pins, cfg_p, cfg, epoch
      )
  except (CosimInputError, PackageError, ValueError, OSError) as exc:
    raise CancelCheckError("input_error", f"{label}: failed to compile real cancel program: {exc}") from exc

  # BLOCKER-3: verify BOTH real slots A and B pass seals/ELF/v4-policy checks & external program pin!
  try:
    ab_seals = verify_v4_release_ab_seals(pkg_dir, root_resolved=root_res, label=label)
    if contract.program_pin is not None:
      validate_dual_slot_v4_program_pin(contract.program_pin, label=label, require_distinct_ab=True)
      for s in ("A", "B"):
        sp = contract.program_pin["slots"][s]
        am = ab_seals[s]
        want_rel = sp.get("release_yaml_sha256", contract.program_pin.get("release_yaml_sha256"))
        want_frz = sp.get("slot_freeze_sha256", contract.program_pin.get("slot_freeze_sha256"))
        for fld, want_v in (
          ("release_yaml_sha256", want_rel),
          ("slot_freeze_sha256", want_frz),
          ("elf_sha256", sp["elf_sha256"]),
          ("package_hash", sp["package_hash"]),
          ("policy_sha256", sp["policy_sha256"]),
        ):
          if am[fld] != want_v:
            raise CancelCheckError(
              "input_error", f"{label} slot {s}: {fld} {am[fld]} != witness pin {want_v}"
            )
  except RowContractError as exc:
    raise CancelCheckError(exc.verdict, str(exc)) from exc

  used_slots = sorted(set(contract.g1_slots.values()) | set(contract.g2_slots.values()))
  elf_shas = {sl: file_sha256(pkg_dir / sl / "image.elf") for sl in used_slots}
  for side in ("normal", "passive"):
    got_elf = man_objs[side].get("elf_sha256")
    if got_elf != elf_shas:
      raise CancelCheckError(
        "input_error", f"{label}: {side}/manifest.json elf_sha256={got_elf!r} != real package {elf_shas!r}"
      )

  # Derive exact writable outputs from production `output_bindings(g2_prog)` + sealed `setup_policy`.
  try:
    w_by_ctx = output_bindings(g2_prog)
  except CosimInputError as exc:
    raise CancelCheckError("input_error", f"{label}: output_bindings failed: {exc}") from exc
  if set(w_by_ctx) != set(contract.g2_pins):
    raise CancelCheckError(
      "input_error", f"{label}: compiled writable contexts {sorted(w_by_ctx)} != {list(contract.g2_pins)}"
    )

  expected_outputs: dict[str, ExpectedCancelOutput] = {}
  g2_inputs: dict[str, int] = {}
  for ctx in contract.g2_pins:
    slot = contract.g2_slots[ctx]
    pkg = g2_prog.release.packages[slot]
    (kernel,) = pkg.view["binding_manifest"]["kernels"]
    pol_bindings = kernel["setup_policy"]["bindings"]
    ctx_writes = w_by_ctx[ctx]
    seen_labels: set[str] = set()
    for desc_idx, spec in enumerate(pol_bindings):
      local = str(spec["name"])
      size = int(spec["byte_length"])
      access = str(spec["access"])
      if access == "w":
        out_label = f"ctx{ctx}_{local}"
        b_obj = ctx_writes.get(out_label)
        if b_obj is None or b_obj.permissions != "w" or b_obj.size_bytes != size:
          raise CancelCheckError(
            "input_error", f"{label}: compiled writable binding mismatch for {out_label}"
          )
        expected_outputs[out_label] = ExpectedCancelOutput(
          out_label=out_label, ctx_slot=ctx, local_name=local, byte_length=size, desc_index=desc_idx
        )
        seen_labels.add(out_label)
      elif access == "r":
        in_name = global_name(ctx, local)
        b_obj = g2_prog.bindings.get(in_name)
        if b_obj is None or b_obj.permissions != "r" or b_obj.size_bytes != size:
          raise CancelCheckError("input_error", f"{label}: compiled read binding mismatch for {in_name}")
        g2_inputs[in_name] = size
      else:
        raise CancelCheckError("input_error", f"{label}: unsupported binding access {access!r}")
    if seen_labels != set(ctx_writes):
      raise CancelCheckError(
        "input_error", f"{label}: ctx{ctx} writable bindings {sorted(seen_labels)} != {sorted(ctx_writes)}"
      )
  if not expected_outputs:
    raise CancelCheckError("input_error", f"{label}: compiled Gen-2 program has zero writable outputs")

  g1_inputs: dict[str, int] = {
    name: b.size_bytes for name, b in g1_prog.bindings.items() if b.permissions == "r"
  }

  for side in ("normal", "passive"):
    man = man_objs[side]
    in_shas = man.get("inputs_sha256")
    g2_shas = man.get("gen2_inputs_sha256")
    g1_shas = man.get("gen1_inputs_sha256")
    if (
      not isinstance(in_shas, Mapping)
      or set(in_shas) != set(g2_inputs)
      or any(not _is_hex64(v) for v in in_shas.values())
    ):
      raise CancelCheckError(
        "input_error",
        f"{label}: {side}/manifest.json inputs_sha256 keys {sorted(in_shas or ())} != "
        f"derived {sorted(g2_inputs)}",
      )
    if not isinstance(g2_shas, Mapping) or dict(g2_shas) != dict(in_shas):
      raise CancelCheckError(
        "input_error", f"{label}: {side}/manifest.json gen2_inputs_sha256 != inputs_sha256"
      )
    if (
      not isinstance(g1_shas, Mapping)
      or set(g1_shas) != set(g1_inputs)
      or any(not _is_hex64(v) for v in g1_shas.values())
    ):
      raise CancelCheckError(
        "input_error",
        f"{label}: {side}/manifest.json gen1_inputs_sha256 keys {sorted(g1_shas or ())} != "
        f"derived {sorted(g1_inputs)}",
      )
    if contract.gen1_input_sha256 is not None and dict(g1_shas) != dict(contract.gen1_input_sha256):
      raise CancelCheckError(
        "input_error",
        f"{label}: {side}/manifest.json gen1_inputs_sha256 {dict(g1_shas)} != witness pin "
        f"{dict(contract.gen1_input_sha256)}",
      )
    if contract.gen2_input_sha256 is not None and dict(g2_shas) != dict(contract.gen2_input_sha256):
      raise CancelCheckError(
        "input_error",
        f"{label}: {side}/manifest.json gen2_inputs_sha256 {dict(g2_shas)} != witness pin "
        f"{dict(contract.gen2_input_sha256)}",
      )

  return DerivedCancelProgram(
    g1_program=g1_prog,
    g2_program=g2_prog,
    expected_outputs=expected_outputs,
    g1_inputs=g1_inputs,
    g2_inputs=g2_inputs,
    elf_sha256_by_slot=elf_shas,
  )


def _check_cancel_dir_hygiene(
  cdir: Path,
  *,
  expected_output_names: Sequence[str],
  expected_g2_input_names: Sequence[str],
  extra_seen: dict[tuple[int, int], Path],
  label: str,
) -> None:
  """Reject symlinks and ANY unwitnessed extra file (e.g. `Y.bin` alias) in cancel capture dirs."""
  allowed_root = {"normal", "passive", "gen2_inputs", "report.json"}
  for child in sorted(cdir.iterdir()):
    if child.is_symlink():
      raise CancelCheckError("input_error", f"R6 symlink inside cancel capture dir: {child}")
    if child.name not in allowed_root:
      raise CancelCheckError("input_error", f"R1 unwitnessed extra entry in {label}/: {child.name}")

  allowed_bins = {f"{name}.bin" for name in expected_output_names}
  for side in ("normal", "passive"):
    sdir = cdir / side
    if sdir.is_symlink():
      raise CancelCheckError("input_error", f"R6 symlink forbidden for {label}/{side}: {sdir}")
    if not sdir.is_dir():
      raise CancelCheckError("INCOMPLETE", f"{label}: missing capture directory {sdir}")
    allowed_top = _NORMAL_BASE_FILES | allowed_bins | (_PASSIVE_EXTRA_FILES if side == "passive" else set())
    for child in sorted(sdir.iterdir()):
      if child.is_symlink():
        raise CancelCheckError("input_error", f"R6 symlink inside {label}/{side}/: {child}")
      if side == "passive" and child.name == "probe":
        if not child.is_dir():
          raise CancelCheckError("INCOMPLETE", f"{label}: passive/probe is not a directory")
        for pfile in sorted(child.iterdir()):
          if pfile.is_symlink():
            raise CancelCheckError("input_error", f"R6 symlink inside {label}/passive/probe/: {pfile}")
          if pfile.name not in _PASSIVE_PROBE_FILES:
            raise CancelCheckError(
              "input_error", f"R1 unwitnessed extra file in {label}/passive/probe/: {pfile.name}"
            )
          _check_regular_no_alias(pfile, extra_seen, f"{label}/passive/probe/{pfile.name}")
        continue
      if child.name not in allowed_top:
        raise CancelCheckError("input_error", f"R1 unwitnessed extra file in {label}/{side}/: {child.name}")

  g2_dir = cdir / "gen2_inputs"
  if g2_dir.is_symlink():
    raise CancelCheckError("input_error", f"R6 symlink forbidden for {label}/gen2_inputs: {g2_dir}")
  if not g2_dir.is_dir():
    raise CancelCheckError("INCOMPLETE", f"{label}: missing gen2_inputs/ directory")
  allowed_g2_in = {f"{name}.bin" for name in expected_g2_input_names}
  for child in sorted(g2_dir.iterdir()):
    if child.is_symlink():
      raise CancelCheckError("input_error", f"R6 symlink inside {label}/gen2_inputs/: {child}")
    if child.name not in allowed_g2_in:
      raise CancelCheckError(
        "input_error", f"R1 unwitnessed extra file in {label}/gen2_inputs/: {child.name}"
      )


def _task_key_tuple(raw: Any, label: str) -> tuple[int, int, int, int, int]:
  if not isinstance(raw, Mapping):
    raise CancelCheckError("FAIL", f"{label}: missing task_key mapping")
  vals: list[int] = []
  for f in _TASK_KEY_FIELDS:
    v = raw.get(f)
    if not _is_int(v) or v < 0:
      raise CancelCheckError("FAIL", f"{label}: invalid task_key.{f}={v!r}")
    vals.append(v)
  return (vals[0], vals[1], vals[2], vals[3], vals[4])


def _verify_boundary_and_owners(
  cdir: Path,
  *,
  contract: CancelPointContract,
  derived: DerivedCancelProgram,
  epoch: int,
  man_objs: Mapping[str, Mapping[str, Any]],
  win_objs: Mapping[str, Mapping[str, Any]],
  b_objs: Mapping[str, Mapping[str, Any]],
  p_svc: Mapping[str, Any],
  raw_rep: Mapping[str, Any],
  label: str,
) -> ReconstructedCancelOwners:
  passive_man_sha = ""
  for side in ("normal", "passive"):
    b_obj = b_objs[side]
    if b_obj.get("schema") != BOUNDARY_SCHEMA:
      raise CancelCheckError(
        "input_error",
        f"{label}: {side}/boundary.json schema={b_obj.get('schema')!r} != {BOUNDARY_SCHEMA!r}",
      )
    man_sha = file_sha256(cdir / side / "manifest.json")
    if b_obj.get("session") != man_sha:
      raise CancelCheckError("input_error", f"{label}: {side}/boundary.json session digest mismatch")
    if side == "passive":
      passive_man_sha = man_sha

  nb_cmp = {k: v for k, v in b_objs["normal"].items() if k != "session"}
  pb_cmp = {k: v for k, v in b_objs["passive"].items() if k != "session"}
  if nb_cmp != pb_cmp:
    raise CancelCheckError("FAIL", f"{label}: normal vs passive boundary.json diverged")

  pb = b_objs["passive"]
  beat_count = pb.get("beat_count")
  last_edge = pb.get("last_edge")
  msgs = pb.get("messages")
  tickets = pb.get("tickets")
  routes = pb.get("routes")
  if (
    not _is_int(beat_count)
    or beat_count <= 0
    or not _is_int(last_edge)
    or last_edge <= 0
    or not isinstance(msgs, list)
    or not msgs
    or not isinstance(tickets, list)
    or not tickets
    or not isinstance(routes, list)
    or not routes
  ):
    raise CancelCheckError(
      "FAIL", f"{label}: boundary.json is empty or missing required beats/messages/tickets/routes"
    )

  svc_edges = p_svc.get("window_edges")
  if not isinstance(svc_edges, Mapping) or not _is_int(svc_edges.get("total_posedges")):
    raise CancelCheckError("FAIL", f"{label}: services.json missing valid window_edges.total_posedges")
  total_posedges = int(svc_edges["total_posedges"])
  for side in ("normal", "passive"):
    st0 = (win_objs[side].get("status") or {}).get("0")
    if not isinstance(st0, Mapping) or not _is_int(st0.get("posedge_count")):
      raise CancelCheckError("FAIL", f"{label}: {side}/window.json missing status.0.posedge_count")
    if int(st0["posedge_count"]) != total_posedges:
      raise CancelCheckError(
        "FAIL",
        f"{label}: {side}/window.json posedge_count={st0['posedge_count']} != services {total_posedges}",
      )
  if last_edge != total_posedges:
    raise CancelCheckError(
      "FAIL", f"{label}: boundary.json last_edge={last_edge} != total_posedges={total_posedges}"
    )

  # Validate 7-phase RESET_PHASE_ACK wire sequence directly in boundary.json.
  racks = [m for m in msgs if isinstance(m, Mapping) and m.get("type") == "RESET_PHASE_ACK"]
  svc_rp = p_svc.get("reset_phases")
  if (
    len(racks) != len(_WIRE_RESET_PHASES)
    or not isinstance(svc_rp, list)
    or len(svc_rp) != len(_WIRE_RESET_PHASES)
  ):
    raise CancelCheckError("FAIL", f"{label}: boundary.json missing 7 RESET_PHASE_ACK wire records")
  prev_ack = 0
  for exp_phase, m, rp_row in zip(_WIRE_RESET_PHASES, racks, svc_rp, strict=True):
    flds = m.get("fields")
    edge = m.get("edge")
    if (
      not isinstance(flds, Mapping)
      or not _is_int(edge)
      or edge <= prev_ack
      or edge > last_edge
      or flds.get("phase") != exp_phase
      or not isinstance(rp_row, Mapping)
      or rp_row.get("phase") != exp_phase
      or rp_row.get("ack_edge") != edge
      or flds.get("run_generation") != rp_row.get("run_generation")
    ):
      raise CancelCheckError(
        "FAIL", f"{label}: boundary.json RESET_PHASE_ACK mismatch for {exp_phase}: {m!r} vs {rp_row!r}"
      )
    prev_ack = edge
  reset_end_edge = prev_ack
  if svc_edges.get("reset_end") != reset_end_edge:
    raise CancelCheckError(
      "FAIL",
      f"{label}: boundary RESUME_DONE edge {reset_end_edge} != "
      f"services reset_end {svc_edges.get('reset_end')}",
    )

  # Reconstruct real Gen-1 and Gen-2 accepted tickets from boundary.json.
  g1_projs = {"A": derived.g1_program.projections[0], "B": derived.g1_program.projections[1]}
  g2_projs = {"A": derived.g2_program.projections[0], "B": derived.g2_program.projections[1]}
  g1_tickets: dict[int, Mapping[str, Any]] = {}
  g2_tickets: dict[int, Mapping[str, Any]] = {}
  for t in tickets:
    if not isinstance(t, Mapping) or "accepted_edge" not in t:
      continue
    acc_e = t.get("accepted_edge")
    ctx = t.get("ctx_slot")
    cgen = t.get("ctx_generation")
    if (
      not _is_int(acc_e) or not 0 < acc_e <= last_edge or not _is_int(ctx) or not _is_int(cgen) or cgen < 0
    ):
      raise CancelCheckError("FAIL", f"{label}: malformed accepted ticket in boundary.json: {t!r}")
    if acc_e == reset_end_edge:
      raise CancelCheckError("FAIL", f"{label}: ticket accepted exactly on reset_end edge {reset_end_edge}")
    target_bucket = g1_tickets if acc_e < reset_end_edge else g2_tickets
    if ctx in target_bucket:
      raise CancelCheckError("FAIL", f"{label}: duplicate accepted ticket for ctx{ctx} in boundary.json")
    target_bucket[ctx] = t

  if set(g1_tickets) != set(contract.g1_pins):
    raise CancelCheckError(
      "FAIL", f"{label}: boundary Gen-1 owners {sorted(g1_tickets)} != registered {list(contract.g1_pins)}"
    )
  if set(g2_tickets) != set(contract.g2_pins):
    raise CancelCheckError(
      "FAIL", f"{label}: boundary Gen-2 owners {sorted(g2_tickets)} != registered {list(contract.g2_pins)}"
    )

  # Index boundary TASK_BIND, TASK_BIND_DESC, and TASK_COMPLETION messages.
  tbinds_by_txn: dict[int, list[Mapping[str, Any]]] = {}
  descs_by_txn: dict[int, list[Mapping[str, Any]]] = {}
  tcomps_by_tk: dict[tuple[int, int, int, int, int], list[Mapping[str, Any]]] = {}
  for m in msgs:
    if not isinstance(m, Mapping):
      continue
    mtype = m.get("type")
    flds = m.get("fields")
    if not isinstance(flds, Mapping):
      continue
    if mtype == "TASK_BIND" and _is_int(flds.get("txn_id")):
      tbinds_by_txn.setdefault(int(flds["txn_id"]), []).append(flds)
    elif mtype == "TASK_BIND_DESC" and _is_int(flds.get("txn_id")):
      descs_by_txn.setdefault(int(flds["txn_id"]), []).append(flds)
    elif mtype == "TASK_COMPLETION":
      tk_t = _task_key_tuple(flds, f"{label} TASK_COMPLETION")
      tcomps_by_tk.setdefault(tk_t, []).append(m)

  # Authenticate every Gen-1 and Gen-2 ticket against compiled program identity & completions.
  seen_tks: set[tuple[int, int, int, int, int]] = set()
  g1_ctx_gen: dict[int, int] = {}
  g2_ctx_gen: dict[int, int] = {}
  g1_used_slots = set(contract.g1_slots.values())
  for gen_idx, bucket, slots_map, projs, prog in (
    (1, g1_tickets, contract.g1_slots, g1_projs, derived.g1_program),
    (2, g2_tickets, contract.g2_slots, g2_projs, derived.g2_program),
  ):
    for ctx, t in sorted(bucket.items()):
      slot = slots_map[ctx]
      ident = projs[slot].identity
      exp_pkg_hash = ident.package_hash.hex()
      if (
        t.get("slot") != ident.slot_address
        or t.get("package_hash") != exp_pkg_hash
        or t.get("program_id") != ident.program_id
        or t.get("version") != ident.program_version
      ):
        raise CancelCheckError(
          "input_error",
          f"{label}: Gen-{gen_idx} ctx{ctx} boundary ticket identity disagrees with compiled slot {slot}",
        )
      exp_epoch = epoch + 1 if (gen_idx == 2 and slot in g1_used_slots) else epoch
      if t.get("epoch") != exp_epoch:
        raise CancelCheckError(
          "FAIL", f"{label}: Gen-{gen_idx} ctx{ctx} ticket epoch={t.get('epoch')!r} != {exp_epoch}"
        )
      cgen = int(t["ctx_generation"])
      if gen_idx == 1:
        g1_ctx_gen[ctx] = cgen
      else:
        g2_ctx_gen[ctx] = cgen
        if ctx in g1_ctx_gen and cgen <= g1_ctx_gen[ctx]:
          raise CancelCheckError(
            "FAIL", f"{label}: reused ctx{ctx} Gen-2 ctx_generation={cgen} <= Gen-1 {g1_ctx_gen[ctx]}"
          )
      tk_t = _task_key_tuple(t.get("task_key"), f"{label} Gen-{gen_idx} ctx{ctx}")
      if tk_t in seen_tks:
        raise CancelCheckError("FAIL", f"{label}: reused TaskKey across Gen-1/Gen-2 tickets: {tk_t}")
      seen_tks.add(tk_t)

      # Verify TASK_COMPLETION for this exact TaskKey.
      comps = tcomps_by_tk.get(tk_t, [])
      if len(comps) != 1:
        raise CancelCheckError(
          "FAIL", f"{label}: Gen-{gen_idx} ctx{ctx} expected 1 TASK_COMPLETION, got {len(comps)}"
        )
      comp = comps[0]
      comp_edge = comp.get("edge")
      comp_flds = comp["fields"]
      acc_edge = int(t["accepted_edge"])
      if not _is_int(comp_edge):
        raise CancelCheckError("FAIL", f"{label}: Gen-{gen_idx} ctx{ctx} malformed TASK_COMPLETION edge")
      if gen_idx == 1:
        if comp_flds.get("status") != "RESET" or not acc_edge <= comp_edge <= reset_end_edge:
          raise CancelCheckError(
            "FAIL", f"{label}: Gen-1 ctx{ctx} TASK_COMPLETION not RESET within Gen-1: {comp!r}"
          )
      else:
        if (
          comp_flds.get("status") != "DONE"
          or comp_flds.get("first_fault_ref") != 0
          or not acc_edge < comp_edge <= last_edge
        ):
          raise CancelCheckError(
            "FAIL", f"{label}: Gen-2 ctx{ctx} TASK_COMPLETION not clean DONE within Gen-2: {comp!r}"
          )

      # Verify TASK_BIND and TASK_BIND_DESC match compiled setup_policy bindings.
      txn_id = t.get("txn_id")
      if not _is_int(txn_id):
        raise CancelCheckError("FAIL", f"{label}: Gen-{gen_idx} ctx{ctx} missing integer txn_id")
      binds = tbinds_by_txn.get(txn_id, [])
      if len(binds) != 1:
        raise CancelCheckError(
          "FAIL", f"{label}: Gen-{gen_idx} ctx{ctx} txn {txn_id} expected 1 TASK_BIND, got {len(binds)}"
        )
      tb = binds[0]
      (kernel,) = prog.release.packages[slot].view["binding_manifest"]["kernels"]
      pol_bindings = kernel["setup_policy"]["bindings"]
      if (
        tb.get("package_hash") != exp_pkg_hash
        or tb.get("program_id") != ident.program_id
        or tb.get("version") != ident.program_version
      ):
        raise CancelCheckError(
          "input_error", f"{label}: Gen-{gen_idx} ctx{ctx} TASK_BIND program identity mismatch"
        )
      if (
        tb.get("ctx_slot") != ctx
        or tb.get("ctx_generation") != cgen
        or tb.get("program_epoch") != exp_epoch
        or tb.get("desc_count") != len(pol_bindings)
      ):
        raise CancelCheckError(
          "FAIL", f"{label}: Gen-{gen_idx} ctx{ctx} TASK_BIND owner/epoch/desc_count mismatch: {tb!r}"
        )
      descs = descs_by_txn.get(txn_id, [])
      t_binds = t.get("bindings")
      if (
        len(descs) != len(pol_bindings)
        or not isinstance(t_binds, list)
        or len(t_binds) != len(pol_bindings)
      ):
        raise CancelCheckError(
          "FAIL", f"{label}: Gen-{gen_idx} ctx{ctx} binding descriptor count != {len(pol_bindings)}"
        )
      for desc_idx, (dm, bt, spec) in enumerate(zip(descs, t_binds, pol_bindings, strict=True)):
        size = int(spec["byte_length"])
        is_w = 1 if spec["access"] == "w" else 0
        is_r = 1 if spec["access"] == "r" else 0
        if (
          dm.get("ctx_slot") != ctx
          or dm.get("ctx_generation") != cgen
          or dm.get("desc_index") != desc_idx
          or dm.get("bytes") != size
          or dm.get("binding_bytes") != size
          or dm.get("writable") != is_w
          or dm.get("readable") != is_r
          or dm.get("dir_in") != is_r
          or not isinstance(bt, Mapping)
          or bt.get("binding_id") != dm.get("binding_id")
          or bt.get("generation") != dm.get("binding_generation")
          or bt.get("bytes") != size
        ):
          raise CancelCheckError(
            "FAIL",
            f"{label}: Gen-{gen_idx} ctx{ctx} desc {desc_idx} disagrees with compiled binding {spec!r}",
          )

  # Reconcile admissions across normal/passive manifest.json and window.json against boundary tickets!
  n_man_adm = man_objs["normal"].get("admissions")
  p_man_adm = man_objs["passive"].get("admissions")
  n_win_adm = win_objs["normal"].get("admissions")
  p_win_adm = win_objs["passive"].get("admissions")
  if not isinstance(p_win_adm, list) or not (n_man_adm == p_man_adm == n_win_adm == p_win_adm):
    raise CancelCheckError(
      "FAIL", f"{label}: manifest.json vs window.json admissions diverged across normal/passive"
    )
  adm_by_ow: dict[tuple[int, int], Mapping[str, Any]] = {}
  for adm in p_win_adm:
    if not isinstance(adm, Mapping) or not isinstance(adm.get("owner"), Mapping):
      raise CancelCheckError("FAIL", f"{label}: malformed admission entry: {adm!r}")
    ow = adm["owner"]
    if ow.get("tile_id") != 0 or not _is_int(ow.get("ctx_slot")) or not _is_int(ow.get("ctx_generation")):
      raise CancelCheckError("FAIL", f"{label}: malformed admission owner: {ow!r}")
    okey = (int(ow["ctx_slot"]), int(ow["ctx_generation"]))
    if okey in adm_by_ow:
      raise CancelCheckError("FAIL", f"{label}: duplicate admission owner {okey}")
    adm_by_ow[okey] = adm

  expected_ow_tickets: dict[tuple[int, int], Mapping[str, Any]] = {
    **{(ctx, g1_ctx_gen[ctx]): t for ctx, t in g1_tickets.items()},
    **{(ctx, g2_ctx_gen[ctx]): t for ctx, t in g2_tickets.items()},
  }
  if set(adm_by_ow) != set(expected_ow_tickets):
    raise CancelCheckError(
      "FAIL",
      f"{label}: admissions owners {sorted(adm_by_ow)} != boundary owners {sorted(expected_ow_tickets)}",
    )
  g1_frame_gen: dict[int, int] = {}
  for okey, t in expected_ow_tickets.items():
    adm = adm_by_ow[okey]
    fg = adm.get("frame_generation")
    if not _is_int(fg) or fg < 1:
      raise CancelCheckError("FAIL", f"{label}: invalid frame_generation={fg!r} for owner {okey}")
    if adm["owner"].get("task_key") != t["task_key"]:
      raise CancelCheckError("FAIL", f"{label}: admission task_key mismatch for owner {okey}")
    descs = descs_by_txn[int(t["txn_id"])]
    abinds = adm.get("bindings")
    if not isinstance(abinds, list) or len(abinds) != len(descs):
      raise CancelCheckError("FAIL", f"{label}: admission bindings count mismatch for owner {okey}")
    for dm, am in zip(descs, abinds, strict=True):
      if not isinstance(am, Mapping) or any(am.get(f) != dm.get(f) for f in _BIND_DESC_FIELDS):
        raise CancelCheckError(
          "FAIL", f"{label}: admission binding disagrees with boundary TASK_BIND_DESC for {okey}"
        )
    if okey[0] in g1_tickets and okey[1] == g1_ctx_gen[okey[0]]:
      g1_frame_gen[okey[0]] = fg
  for ctx in g2_tickets:
    if ctx in g1_frame_gen:
      g2_fg = int(adm_by_ow[(ctx, g2_ctx_gen[ctx])]["frame_generation"])
      if g2_fg <= g1_frame_gen[ctx]:
        raise CancelCheckError(
          "FAIL", f"{label}: reused ctx{ctx} Gen-2 frame_generation={g2_fg} <= Gen-1 {g1_frame_gen[ctx]}"
        )

  # Reconcile services.json & report.json gen1_owners / gen2_owners against boundary owners.
  for doc_lbl, doc in (("services.json", p_svc), ("report.json", raw_rep)):
    for key_name, bucket, end_key in (
      ("gen1_owners", g1_tickets, "gen1_end"),
      ("gen2_owners", g2_tickets, "gen2_end"),
    ):
      rows = doc.get(key_name)
      if not isinstance(rows, list) or len(rows) != len(bucket):
        raise CancelCheckError("FAIL", f"{label}: {doc_lbl} {key_name} count mismatch")
      exp_end = svc_edges.get(end_key)
      seen_ow: set[tuple[int, int]] = set()
      for row in rows:
        if not isinstance(row, Mapping):
          raise CancelCheckError("FAIL", f"{label}: {doc_lbl} malformed {key_name} row")
        c = row.get("ctx_slot")
        g = row.get("ctx_generation")
        if not _is_int(c) or not _is_int(g) or c not in bucket:
          raise CancelCheckError("FAIL", f"{label}: {doc_lbl} unexpected {key_name} owner ({c!r}, {g!r})")
        t = bucket[c]
        if (
          g != int(t["ctx_generation"])
          or row.get("first_edge") != int(t["accepted_edge"])
          or row.get("last_edge") != exp_end
        ):
          raise CancelCheckError(
            "FAIL", f"{label}: {doc_lbl} {key_name} row {row!r} disagrees with boundary ticket"
          )
        seen_ow.add((c, g))
      if len(seen_ow) != len(bucket):
        raise CancelCheckError("FAIL", f"{label}: {doc_lbl} duplicate owners in {key_name}")

  return ReconstructedCancelOwners(
    reset_end_edge=reset_end_edge,
    g1_tickets=g1_tickets,
    g2_tickets=g2_tickets,
    g1_ctx_gen=g1_ctx_gen,
    g2_ctx_gen=g2_ctx_gen,
    passive_manifest_sha256=passive_man_sha,
    total_posedges=total_posedges,
  )


def _check_flags_list(
  raw_flags: Any, *, expected_by_owner: Mapping[tuple[int, int], tuple[int, int]], src_label: str
) -> None:
  if not isinstance(raw_flags, list) or len(raw_flags) != len(expected_by_owner):
    raise CancelCheckError(
      "FAIL", f"{src_label}: expected {len(expected_by_owner)} Gen-2 flag rows, got {raw_flags!r}"
    )
  seen_owners: dict[tuple[int, int], tuple[int, int]] = {}
  seen_ctxs: set[int] = set()
  for row in raw_flags:
    if not isinstance(row, Mapping):
      raise CancelCheckError("FAIL", f"{src_label}: malformed flag row {row!r}")
    c = row.get("ctx_slot")
    g = row.get("ctx_generation")
    vme = row.get("vme")
    rvv = row.get("rvv")
    if not (_is_int(c) and _is_int(g) and _is_int(vme) and _is_int(rvv)):
      raise CancelCheckError("FAIL", f"{src_label}: non-integer or missing owner/flags fields in {row!r}")
    if c in seen_ctxs or (c, g) in seen_owners:
      raise CancelCheckError("FAIL", f"{src_label}: duplicate flag owner ctx{c} gen{g}")
    seen_ctxs.add(c)
    seen_owners[(c, g)] = (vme, rvv)
  if seen_owners != dict(expected_by_owner):
    raise CancelCheckError(
      "FAIL",
      f"{src_label}: Gen-2 flags mismatch: got {seen_owners!r}, expected {dict(expected_by_owner)!r}",
    )


def verify_cancel_point_r01(
  root: Path,
  cdir: Path,
  *,
  row_id: str,
  cp: str,
  row_contracts: Mapping[str, CancelPointContract] | None,
  seen_inodes: dict[tuple[int, int], Path],
  seen_nonces: dict[str, Path],
  forbidden_nonces: set[str],
  eval_oracle_fn: Callable[[Mapping[str, Any], Mapping[str, bytes], Path], dict[int, CuExpected]],
) -> tuple[dict[str, Any], dict[str, Any]]:
  """Full R01 verification for one cancel point; returns `(p_svc, raw_rep)` for downstream W6 checks."""
  label = f"{row_id}/{cp}"
  if cdir.is_symlink():
    raise CancelCheckError("input_error", f"R6 symlink forbidden for {label}: {cdir}")
  if not cdir.is_dir():
    raise CancelCheckError("INCOMPLETE", f"{row_id}: missing cancel_point raw dir {cp}")

  # Step 1: Validate manifests and R6 nonces on BOTH normal and passive sides first.
  man_objs: dict[str, dict[str, Any]] = {}
  for side in ("normal", "passive"):
    sdir = cdir / side
    if sdir.is_symlink():
      raise CancelCheckError("input_error", f"R6 symlink forbidden for {label}/{side}: {sdir}")
    if not sdir.is_dir():
      raise CancelCheckError("INCOMPLETE", f"{label}: missing capture directory {sdir}")
    man_p = sdir / "manifest.json"
    if man_p.is_symlink():
      raise CancelCheckError("input_error", f"R6 symlink forbidden for {label}/{side}/manifest.json")
    if not man_p.is_file():
      raise CancelCheckError("INCOMPLETE", f"{label}: missing required {side}/manifest.json: {man_p}")
    _check_regular_no_alias(man_p, seen_inodes, f"{label}/{side}/manifest.json")
    m_obj = _read_json_strict(man_p)
    man_objs[side] = m_obj
    nonce = m_obj.get("nonce")
    if not isinstance(nonce, str) or not nonce:
      raise CancelCheckError("INCOMPLETE", f"{label}/{side}/manifest.json missing non-empty R6 nonce")
    if nonce in forbidden_nonces:
      raise CancelCheckError("input_error", f"R6 cancel nonce {nonce!r} collides with batch/launch nonce")
    man_res = man_p.resolve()
    prev = seen_nonces.get(nonce)
    if prev is not None and prev != man_res:
      raise CancelCheckError("input_error", f"R6 duplicate cancel nonce {nonce!r} ({prev} vs {man_res})")
    seen_nonces[nonce] = man_res

  # Step 2: Require external registered contract (never infer contract from capture files).
  if row_contracts is None or cp not in row_contracts:
    raise CancelCheckError("input_error", f"{label}: unregistered cancel point contract")
  contract = row_contracts[cp]

  # Step 3: Authenticate build/config, manifest identities, and compile real program bindings.
  extra_seen = dict(seen_inodes)
  cfg_p, cfg, lib_sha, rcpt_sha = _load_and_verify_build(root, contract, extra_seen, label)
  epoch = _verify_manifests_identity(man_objs, contract, lib_sha=lib_sha, rcpt_sha=rcpt_sha, label=label)
  derived = _derive_program_bindings(
    root, contract, cfg_p=cfg_p, cfg=cfg, epoch=epoch, man_objs=man_objs, extra_seen=extra_seen, label=label
  )

  # Step 4: Enforce strict directory hygiene (forbids extra alias files like `Y.bin` and symlinks).
  _check_cancel_dir_hygiene(
    cdir,
    expected_output_names=sorted(derived.expected_outputs),
    expected_g2_input_names=sorted(derived.g2_inputs),
    extra_seen=extra_seen,
    label=label,
  )

  # Step 5: Verify required capture files & register canonical files in `seen_inodes`.
  def _reg_canonical(p: Path, tag: str) -> None:
    _check_regular_no_alias(p, seen_inodes, tag)
    _check_regular_no_alias(p, extra_seen, tag)

  _reg_canonical(cdir / "normal/services.json", f"{label}/normal/services")
  _reg_canonical(cdir / "passive/services.json", f"{label}/passive/services")
  _reg_canonical(cdir / "passive/edges.jsonl", f"{label}/passive/edges")
  _reg_canonical(cdir / "report.json", f"{label}/report.json")
  _check_regular_no_alias(cdir / "passive/request.json", extra_seen, f"{label}/passive/request.json")
  n_svc = _read_json_strict(cdir / "normal/services.json")
  p_svc = _read_json_strict(cdir / "passive/services.json")
  raw_rep = _read_json_strict(cdir / "report.json")

  win_objs: dict[str, dict[str, Any]] = {}
  b_objs: dict[str, dict[str, Any]] = {}
  for side in ("normal", "passive"):
    win_p = cdir / side / "window.json"
    _reg_canonical(win_p, f"{label}/{side}/window.json")
    win_objs[side] = _read_json_strict(win_p)
    ret_p = cdir / side / "retirements.jsonl"
    _reg_canonical(ret_p, f"{label}/{side}/retirements.jsonl")
    bp = cdir / side / "boundary.json"
    _reg_canonical(bp, f"{label}/{side}/boundary.json")
    b_objs[side] = _read_json_strict(bp)

  # Step 6: Cross-side closure, services/report parity, and boundary/owner/binding reconciliation.
  if (cdir / "normal/retirements.jsonl").read_bytes() != (cdir / "passive/retirements.jsonl").read_bytes():
    raise CancelCheckError("FAIL", f"{label}: normal vs passive retirements.jsonl diverged")
  if win_objs["normal"].get("closed") is not True or win_objs["passive"].get("closed") is not True:
    raise CancelCheckError("FAIL", f"{label}: normal/passive window not closed")
  if win_objs["normal"].get("incomplete") is not None or win_objs["passive"].get("incomplete") is not None:
    raise CancelCheckError("INCOMPLETE", f"{label}: normal/passive window marked incomplete")
  if win_objs["normal"] != win_objs["passive"]:
    raise CancelCheckError("FAIL", f"{label}: normal vs passive window.json diverged")
  if {k: v for k, v in n_svc.items() if k != "sim_session_ids"} != {
    k: v for k, v in p_svc.items() if k != "sim_session_ids"
  }:
    raise CancelCheckError("FAIL", f"{label}: normal vs passive services diverged")
  if (
    p_svc.get("same_dut_continuous") is not True
    or p_svc.get("port_reset_called") is not False
    or p_svc.get("timeout_seen") is not False
    or p_svc.get("full_tile_rtl") is not True
    or p_svc.get("verdict") != "PASS"
  ):
    raise CancelCheckError("FAIL", f"{label}: not continuous same-DUT PASS without port.reset")
  if p_svc.get("cancel_point") != contract.cancel_point or p_svc.get("instances") != contract.instances:
    raise CancelCheckError("FAIL", f"{label}: services.json cancel_point/instances mismatch")
  if p_svc.get("provider") != contract.provider:
    raise CancelCheckError("FAIL", f"{label}: services.json provider={p_svc.get('provider')!r} mismatch")
  for k in _SHARED_REPORT_SERVICE_KEYS:
    if raw_rep.get(k) != p_svc.get(k):
      raise CancelCheckError("FAIL", f"{label}: report.json.{k} diverged from services.json.{k}")

  owners = _verify_boundary_and_owners(
    cdir,
    contract=contract,
    derived=derived,
    epoch=epoch,
    man_objs=man_objs,
    win_objs=win_objs,
    b_objs=b_objs,
    p_svc=p_svc,
    raw_rep=raw_rep,
    label=label,
  )

  # Step 7: Unconditionally load `gen2_inputs/` and evaluate independent oracle from external contract.
  flat_g2_in: dict[str, bytes] = {}
  in_shas = man_objs["passive"]["inputs_sha256"]
  for in_k, exp_len in sorted(derived.g2_inputs.items()):
    ip = cdir / "gen2_inputs" / f"{in_k}.bin"
    _reg_canonical(ip, f"{label}/gen2_inputs/{in_k}.bin")
    ib = ip.read_bytes()
    if len(ib) != exp_len:
      raise CancelCheckError(
        "FAIL", f"{label}: gen2_inputs/{in_k}.bin length {len(ib)} != expected {exp_len}"
      )
    if _sha256_bytes(ib) != str(in_shas[in_k]):
      raise CancelCheckError("FAIL", f"{label}: gen2_inputs/{in_k}.bin SHA-256 mismatch")
    flat_g2_in[in_k] = ib
  try:
    validate_inputs(derived.g2_program, flat_g2_in)
  except CosimInputError as exc:
    raise CancelCheckError("FAIL", f"{label}: gen2_inputs failed validate_inputs: {exc}") from exc

  authoritative_oracle_spec = {
    "kind": contract.oracle_kind,
    "pins": list(contract.g2_pins),
    **contract.oracle_params,
  }
  exp_by_ctx = eval_oracle_fn(authoritative_oracle_spec, flat_g2_in, cdir)
  if set(exp_by_ctx) != set(contract.g2_pins):
    raise CancelCheckError(
      "FAIL", f"{label}: oracle contexts {sorted(exp_by_ctx)} != registered {list(contract.g2_pins)}"
    )

  # Step 8: Verify exact derived Gen-2 output `.bin` files on BOTH sides, metadata maps, & oracle!
  # Check symlinks/aliases first (input_error=3), then metadata & present file values (FAIL=1),
  # then missing files (INCOMPLETE=2) to preserve Plan §9.3 verdict precedence (3 > 1 > 2 > 0).
  actual_y_by_side: dict[str, dict[str, bytes]] = {"normal": {}, "passive": {}}
  missing_outputs: list[str] = []
  for out_label in sorted(derived.expected_outputs):
    for side in ("normal", "passive"):
      yp = cdir / side / f"{out_label}.bin"
      if yp.is_symlink():
        raise CancelCheckError("input_error", f"R6 symlink forbidden for {label}/{side}/{out_label}.bin")
      if not yp.is_file():
        missing_outputs.append(f"{side}/{out_label}.bin")
        continue
      _reg_canonical(yp, f"{label}/{side}/{out_label}.bin")
      actual_y_by_side[side][out_label] = yp.read_bytes()

  expected_out_keys = set(derived.expected_outputs)
  meta_maps: list[tuple[str, Any]] = [
    ("normal/window.json outputs", win_objs["normal"].get("outputs")),
    ("passive/window.json outputs", win_objs["passive"].get("outputs")),
    (
      "normal/services.json gen2_result.output_sha256",
      (n_svc.get("gen2_result") or {}).get("output_sha256"),
    ),
    (
      "passive/services.json gen2_result.output_sha256",
      (p_svc.get("gen2_result") or {}).get("output_sha256"),
    ),
    ("report.json gen2_result.output_sha256", (raw_rep.get("gen2_result") or {}).get("output_sha256")),
  ]
  ref_sha_map: dict[str, str] | None = None
  for m_lbl, m_val in meta_maps:
    if not isinstance(m_val, Mapping) or set(m_val) != expected_out_keys:
      raise CancelCheckError(
        "FAIL",
        f"{label}: {m_lbl} keys {sorted(m_val) if isinstance(m_val, Mapping) else m_val!r} "
        f"!= derived {sorted(expected_out_keys)}",
      )
    norm_map = {str(k): str(v) for k, v in m_val.items()}
    if ref_sha_map is None:
      ref_sha_map = norm_map
    elif norm_map != ref_sha_map:
      raise CancelCheckError("FAIL", f"{label}: {m_lbl} diverged from normal/window.json outputs")
  assert ref_sha_map is not None

  for out_label, out_spec in sorted(derived.expected_outputs.items()):
    exp_y = exp_by_ctx[out_spec.ctx_slot].outputs.get(out_spec.local_name)
    if not isinstance(exp_y, bytes) or len(exp_y) != out_spec.byte_length:
      raise CancelCheckError(
        "FAIL",
        f"{label}: oracle missing or wrong-length output {out_spec.local_name!r} "
        f"for ctx{out_spec.ctx_slot}",
      )
    exp_sha = ref_sha_map[out_label]
    nb = actual_y_by_side["normal"].get(out_label)
    pb = actual_y_by_side["passive"].get(out_label)
    for side, raw_b, peer_b in (("normal", nb, pb), ("passive", pb, nb)):
      if raw_b is None:
        continue
      if len(raw_b) != out_spec.byte_length:
        raise CancelCheckError(
          "FAIL",
          f"{label}: Gen-2 output {side}/{out_label}.bin length {len(raw_b)} != "
          f"compiled binding {out_spec.byte_length}",
        )
      got_sha = _sha256_bytes(raw_b)
      if got_sha != exp_sha:
        diff_detail = f"sha256 {got_sha[:12]} != expected {exp_sha[:12]}"
        if peer_b is not None:
          fdiff = next(
            (i for i in range(min(len(raw_b), len(peer_b))) if raw_b[i] != peer_b[i]),
            min(len(raw_b), len(peer_b)) if len(raw_b) != len(peer_b) else None,
          )
          if fdiff is not None and fdiff < min(len(raw_b), len(peer_b)):
            diff_detail += (
              f", first_diff_byte={fdiff} (got 0x{raw_b[fdiff]:02x}, expected 0x{peer_b[fdiff]:02x})"
            )
        raise CancelCheckError(
          "FAIL", f"{label}: Gen-2 output {side}/{out_label}.bin mismatch ({diff_detail})"
        )
      if raw_b != exp_y:
        fdiff = next(
          (i for i in range(min(len(raw_b), len(exp_y))) if raw_b[i] != exp_y[i]),
          min(len(raw_b), len(exp_y)),
        )
        raise CancelCheckError(
          "FAIL",
          f"{label}: independent oracle mismatch for owner ctx{out_spec.ctx_slot} ({out_label}) at "
          f"byte {fdiff} (got 0x{raw_b[fdiff]:02x}, expected 0x{exp_y[fdiff]:02x})",
        )
    if nb is not None and pb is not None and nb != pb:
      fdiff = next((i for i in range(min(len(nb), len(pb))) if nb[i] != pb[i]), min(len(nb), len(pb)))
      raise CancelCheckError("FAIL", f"{label}: normal vs passive {out_label}.bin diverged at byte {fdiff}")

  if missing_outputs:
    raise CancelCheckError("INCOMPLETE", f"{label}: missing required Gen-2 output {missing_outputs[0]}")

  # Step 9: Verify Gen-2 result status and per-owner flags across ALL 5 places (with real ctx_generation!).
  for g2_lbl, g2_doc in (
    ("normal/services.json gen2_result", n_svc.get("gen2_result")),
    ("passive/services.json gen2_result", p_svc.get("gen2_result")),
    ("report.json gen2_result", raw_rep.get("gen2_result")),
  ):
    if (
      not isinstance(g2_doc, Mapping)
      or g2_doc.get("bitwise_exact") is not True
      or g2_doc.get("faults") != []
      or g2_doc.get("proto_err") != 0
      or g2_doc.get("fatal_code") != 0
    ):
      raise CancelCheckError("FAIL", f"{label}: {g2_lbl} status check failed: {g2_doc!r}")

  expected_flags = {
    (ctx, owners.g2_ctx_gen[ctx]): (int(exp_by_ctx[ctx].vme_flags), int(exp_by_ctx[ctx].rvv_flags))
    for ctx in contract.g2_pins
  }
  for f_lbl, f_val in (
    (f"{label} normal/window.json flags", win_objs["normal"].get("flags")),
    (f"{label} passive/window.json flags", win_objs["passive"].get("flags")),
    (f"{label} normal/services.json flags", (n_svc.get("gen2_result") or {}).get("flags")),
    (f"{label} passive/services.json flags", (p_svc.get("gen2_result") or {}).get("flags")),
    (f"{label} report.json flags", (raw_rep.get("gen2_result") or {}).get("flags")),
  ):
    _check_flags_list(f_val, expected_by_owner=expected_flags, src_label=f_lbl)

  slot_projs = {"A": derived.g2_program.projections[0], "B": derived.g2_program.projections[1]}
  used_slots = sorted(set(contract.g1_slots.values()) | set(contract.g2_slots.values()))
  slot_elf = {
    sl: (derived.g2_program.release.packages[sl].text, slot_projs[sl].identity.text_base)
    for sl in used_slots
  }
  auth_scope = _AuthenticatedCancelScope(
    cdir=cdir.resolve(),
    contract=contract,
    slot_elf=slot_elf,
    owners=owners,
    p_man=man_objs["passive"],
    p_win=win_objs["passive"],
    p_bnd=b_objs["passive"],
    p_man_sha256=owners.passive_manifest_sha256,
    total_posedges=owners.total_posedges,
  )
  return _AuthenticatedCancelServices(p_svc, scope=auth_scope), raw_rep


# ---------------------------------------------------------------------------
# R02 (P1): Boundary-reconstructed CANCEL freeze, settled old echoes, W1 budget,
# cross-stream N1/N>=2 per-transaction W6/WAIT/MARK accounting.
# ---------------------------------------------------------------------------

FullOwnerKey = tuple[int, int, int, int, int, int, int, int]
CompactTxnKey = tuple[int, int, int, int]


@dataclass(frozen=True)
class ReconstructedCancelBoundary:
  """Authoritative cancel/reset/echo/W1 facts reconstructed directly from `boundary.json`."""

  reset_start_edge: int
  drain_ack_edge: int
  mark_req_edge: int
  mark_ack_edge: int
  reset_end_edge: int
  reset_run_generation: int
  mark_wire_pending: int
  cancel_wire_by_owner: dict[tuple[int, int], int]
  admitted_full_owner: dict[tuple[int, int], FullOwnerKey]
  admitted_frame_gen: dict[tuple[int, int], int]
  g1_accept_edge: dict[tuple[int, int], int]
  g2_accept_edge: dict[tuple[int, int], int]
  g1_binding_gens: frozenset[int]
  g2_binding_gens: frozenset[int]
  g1_settled_mem_rsp_count: int
  replayed_mem_rsp_edge: int
  bnd_w1_reserves: int
  bnd_w1_releases: int
  bnd_w1_rollbacks: int
  bnd_legit_retires: int


@dataclass(frozen=True)
class ReconciledCancelStats:
  """Per-owner W6/WAIT/MARK/W1 accounting reconciled across edges, mfe_w6, uce_issue, and boundary."""

  gen1_owners: list[dict[str, Any]]
  gen2_owners: list[dict[str, Any]]
  move_keys: dict[str, int | None]
  ev_done_overwritten: int
  reconstructed_mark_pending: int
  wait_summary: dict[str, int]
  w1_summary: dict[str, int]
  return_evidence: dict[str, Any] | None = None


def _int0(val: Any, label: str = "integer") -> int:
  if isinstance(val, bool):
    raise CancelCheckError("FAIL", f"{label}: boolean not allowed where integer required: {val!r}")
  if isinstance(val, int):
    return val
  if isinstance(val, str):
    try:
      return int(val, 0)
    except ValueError as exc:
      raise CancelCheckError("FAIL", f"{label}: invalid integer string {val!r}") from exc
  raise CancelCheckError("FAIL", f"{label}: invalid integer value {val!r}")


def _uint0(mapping: Mapping[str, Any], key: str, label: str) -> int:
  if key not in mapping:
    raise CancelCheckError("FAIL", f"{label}: missing required field {key!r}")
  v = _int0(mapping[key], f"{label}.{key}")
  if v < 0:
    raise CancelCheckError("FAIL", f"{label}.{key}: negative integer {v}")
  return v


def _full_owner_key(owner: Any) -> FullOwnerKey | None:
  if not isinstance(owner, Mapping):
    return None
  tk = owner.get("task_key")
  if not isinstance(tk, Mapping):
    return None
  try:
    return (
      _int0(owner.get("tile_id", 0)),
      _int0(owner["ctx_slot"]),
      _int0(owner["ctx_generation"]),
      _int0(tk["launch_generation"]),
      _int0(tk["root_launch_generation"]),
      _int0(tk["dispatch_ordinal"]),
      _int0(tk["task_id"]),
      _int0(tk["context_handle"]),
    )
  except (KeyError, CancelCheckError):
    return None


def _fields_full_owner_key(fields: Mapping[str, Any], *, tile_id: int = 0) -> FullOwnerKey | None:
  try:
    return (
      _int0(fields.get("tile_id", tile_id)),
      _int0(fields["ctx_slot"]),
      _int0(fields["ctx_generation"]),
      _int0(fields["launch_generation"]),
      _int0(fields["root_launch_generation"]),
      _int0(fields["dispatch_ordinal"]),
      _int0(fields["task_id"]),
      _int0(fields["context_handle"]),
    )
  except (KeyError, CancelCheckError):
    return None


def _decode_terminal_id(raw: Any, label: str) -> tuple[int, int]:
  tid = _int0(raw, f"{label}.terminal_id")
  if tid < 0:
    raise CancelCheckError("FAIL", f"{label}: negative terminal_id {tid}")
  return (tid >> 32) & 0xFFFFFFFF, tid & 0xFFFFFFFF


def _admitted_maps_from_list(
  admissions: Sequence[Any], label: str
) -> tuple[dict[tuple[int, int], FullOwnerKey], dict[tuple[int, int], int]]:
  admitted_full: dict[tuple[int, int], FullOwnerKey] = {}
  admitted_fgen: dict[tuple[int, int], int] = {}
  for adm in admissions:
    if not isinstance(adm, Mapping):
      continue
    fk = _full_owner_key(adm.get("owner"))
    if fk is None:
      raise CancelCheckError("FAIL", f"{label}: malformed admission owner {adm!r}")
    ok = (fk[1], fk[2])
    if ok in admitted_full:
      raise CancelCheckError("FAIL", f"{label}: duplicate admission owner {ok}")
    admitted_full[ok] = fk
    if "frame_generation" in adm:
      fg = _uint0(adm, "frame_generation", f"{label} admission {ok}")
      if fg < 1:
        raise CancelCheckError("FAIL", f"{label}: non-positive frame_generation {fg} for {ok}")
      admitted_fgen[ok] = fg
  return admitted_full, admitted_fgen


def _extract_boundary_cancel_facts(
  bnd_obj: Mapping[str, Any],
  *,
  admitted_full: Mapping[tuple[int, int], FullOwnerKey],
  g1_keys: set[tuple[int, int]],
  label: str,
) -> tuple[dict[tuple[int, int], int], int, int, int, int, int, int]:
  """Reconstruct core RESET edges, MARK wire count, and Gen-1 CANCEL freeze edges from `boundary.json`."""
  msgs = bnd_obj.get("messages")
  if not isinstance(msgs, list) or not msgs:
    raise CancelCheckError("FAIL", f"{label}: boundary.json missing messages")

  racks = [m for m in msgs if isinstance(m, Mapping) and m.get("type") == "RESET_PHASE_ACK"]
  if len(racks) != len(_WIRE_RESET_PHASES):
    raise CancelCheckError(
      "FAIL", f"{label}: boundary.json expected 7 RESET_PHASE_ACK records, got {len(racks)}"
    )
  prev_ack = 0
  run_gen: int | None = None
  ack_edges: dict[str, int] = {}
  mark_wire_pending = 0
  for exp_phase, ack in zip(_WIRE_RESET_PHASES, racks, strict=True):
    flds = ack.get("fields")
    if not isinstance(flds, Mapping):
      raise CancelCheckError("FAIL", f"{label}: malformed RESET_PHASE_ACK {ack!r}")
    edge = _uint0(ack, "edge", f"{label} RESET_PHASE_ACK[{exp_phase}]")
    if edge <= prev_ack or flds.get("phase") != exp_phase:
      raise CancelCheckError("FAIL", f"{label}: out-of-order or wrong RESET_PHASE_ACK {ack!r}")
    rg = _uint0(flds, "run_generation", f"{label} RESET_PHASE_ACK[{exp_phase}]")
    if rg < 1:
      raise CancelCheckError("FAIL", f"{label}: invalid run_generation={rg} on {exp_phase}")
    if run_gen is None:
      run_gen = rg
    elif rg != run_gen:
      raise CancelCheckError("FAIL", f"{label}: run_generation changed {rg} != {run_gen} on {exp_phase}")
    ev_mask = _uint0(flds, "evidence_mask", f"{label} RESET_PHASE_ACK[{exp_phase}]")
    p2r = _uint0(flds, "pending_to_reset", f"{label} RESET_PHASE_ACK[{exp_phase}]")
    if exp_phase == "DRAIN":
      if ev_mask != _DRAIN_FULL_MASK or p2r != 0:
        raise CancelCheckError(
          "FAIL", f"{label}: boundary DRAIN ACK invalid mask={ev_mask:#x} pending={p2r}"
        )
    elif exp_phase == "MARK_EVENTS":
      if ev_mask != 0:
        raise CancelCheckError("FAIL", f"{label}: boundary MARK_EVENTS ACK non-zero mask={ev_mask:#x}")
      mark_wire_pending = p2r
    else:
      if ev_mask != 0 or p2r != 0:
        raise CancelCheckError(
          "FAIL", f"{label}: boundary {exp_phase} ACK non-zero mask={ev_mask:#x}/pending={p2r}"
        )
    ack_edges[exp_phase] = edge
    prev_ack = edge
  assert run_gen is not None
  reset_end_edge = ack_edges["RESUME_DONE"]
  drain_ack_edge = ack_edges["DRAIN"]
  mark_ack_edge = ack_edges["MARK_EVENTS"]

  rreqs = [
    m
    for m in msgs
    if isinstance(m, Mapping)
    and m.get("type") == "RESET_PHASE_REQ"
    and _is_int(m.get("edge"))
    and int(m["edge"]) <= reset_end_edge
  ]
  if len(rreqs) != len(_WIRE_RESET_PHASES):
    raise CancelCheckError(
      "FAIL", f"{label}: boundary.json expected 7 RESET_PHASE_REQ before RESUME_DONE, got {len(rreqs)}"
    )
  req_edges: dict[str, int] = {}
  prev_ack_for_req = 0
  for exp_phase, req in zip(_WIRE_RESET_PHASES, rreqs, strict=True):
    flds = req.get("fields")
    if not isinstance(flds, Mapping):
      raise CancelCheckError("FAIL", f"{label}: malformed RESET_PHASE_REQ {req!r}")
    re_edge = _uint0(req, "edge", f"{label} RESET_PHASE_REQ[{exp_phase}]")
    ae_edge = ack_edges[exp_phase]
    if (
      flds.get("phase") != exp_phase
      or _uint0(flds, "run_generation", f"{label} RESET_PHASE_REQ[{exp_phase}]") != run_gen
      or not (prev_ack_for_req < re_edge < ae_edge)
    ):
      raise CancelCheckError(
        "FAIL",
        f"{label}: boundary RESET_PHASE_REQ[{exp_phase}] edge={re_edge} invalid for "
        f"({prev_ack_for_req}, {ae_edge}): {req!r}",
      )
    req_edges[exp_phase] = re_edge
    prev_ack_for_req = ae_edge
  reset_start_edge = min(req_edges["FREEZE_ISSUE"], ack_edges["FREEZE_ISSUE"])
  mark_req_edge = req_edges["MARK_EVENTS"]

  cancel_wire_by_owner: dict[tuple[int, int], int] = {}
  for m in msgs:
    if not isinstance(m, Mapping) or m.get("type") != "CANCEL_TASK":
      continue
    edge = _uint0(m, "edge", f"{label} CANCEL_TASK")
    if edge >= reset_end_edge:
      continue
    flds = m.get("fields")
    if not isinstance(flds, Mapping):
      raise CancelCheckError("FAIL", f"{label}: malformed CANCEL_TASK {m!r}")
    fk = _fields_full_owner_key(flds, tile_id=0)
    if fk is None:
      raise CancelCheckError("FAIL", f"{label}: incomplete CANCEL_TASK owner {flds!r}")
    ok = (fk[1], fk[2])
    if ok not in g1_keys:
      raise CancelCheckError("FAIL", f"{label}: Gen-1 CANCEL_TASK targets non-Gen-1 owner {ok}")
    exp_fk = admitted_full.get(ok)
    if exp_fk is not None and fk != exp_fk:
      raise CancelCheckError("FAIL", f"{label}: CANCEL_TASK TaskKey {fk} != admitted {exp_fk}")
    prev_c = cancel_wire_by_owner.get(ok)
    if prev_c is None or edge < prev_c:
      cancel_wire_by_owner[ok] = edge

  if set(cancel_wire_by_owner) != set(g1_keys):
    raise CancelCheckError(
      "FAIL",
      f"{label}: boundary Gen-1 CANCEL_TASK owners {sorted(cancel_wire_by_owner)} != "
      f"expected Gen-1 owners {sorted(g1_keys)}",
    )
  return (
    cancel_wire_by_owner,
    reset_start_edge,
    drain_ack_edge,
    mark_req_edge,
    mark_ack_edge,
    reset_end_edge,
    mark_wire_pending,
  )


def reconstruct_cancel_boundary_from_dict(
  bnd_obj: Mapping[str, Any],
  *,
  admissions: Sequence[Any],
  window_edges: Mapping[str, Any],
  reset_phases: Sequence[Any],
  late_echoes: Mapping[str, Any],
  cancel_reuse_anchors: Mapping[str, Any],
  w1_conservation: Mapping[str, Any],
  label: str,
) -> ReconstructedCancelBoundary:
  """Reconstruct CANCEL freeze edges, settled old responses, RESET phases, and W1 credits from boundary."""
  admitted_full, admitted_fgen = _admitted_maps_from_list(admissions, label)
  msgs = bnd_obj.get("messages")
  tickets = bnd_obj.get("tickets")
  if not isinstance(msgs, list) or not msgs or not isinstance(tickets, list) or not tickets:
    raise CancelCheckError("FAIL", f"{label}: boundary.json missing messages or tickets")

  g1_s = _uint0(window_edges, "gen1_start", f"{label} window_edges")
  g1_e = _uint0(window_edges, "gen1_end", f"{label} window_edges")
  rs_s_rep = _uint0(window_edges, "reset_start", f"{label} window_edges")
  rs_e_rep = _uint0(window_edges, "reset_end", f"{label} window_edges")
  g2_s = _uint0(window_edges, "gen2_start", f"{label} window_edges")
  g2_e = _uint0(window_edges, "gen2_end", f"{label} window_edges")

  # Reconstruct accepted Gen-1 vs Gen-2 owners & accept edges from boundary tickets.
  racks = [m for m in msgs if isinstance(m, Mapping) and m.get("type") == "RESET_PHASE_ACK"]
  if len(racks) != len(_WIRE_RESET_PHASES):
    raise CancelCheckError("FAIL", f"{label}: boundary.json expected 7 RESET_PHASE_ACK records")
  reset_end_raw = _uint0(racks[-1], "edge", f"{label} RESUME_DONE")

  g1_accept: dict[tuple[int, int], int] = {}
  g2_accept: dict[tuple[int, int], int] = {}
  accepted_txns: set[int] = set()
  for t in tickets:
    if not isinstance(t, Mapping) or "accepted_edge" not in t:
      continue
    acc_e = _uint0(t, "accepted_edge", f"{label} ticket")
    ctx = _uint0(t, "ctx_slot", f"{label} ticket")
    cgen = _uint0(t, "ctx_generation", f"{label} ticket")
    txn_id = _uint0(t, "txn_id", f"{label} ticket")
    ok = (ctx, cgen)
    if ok not in admitted_full:
      raise CancelCheckError("FAIL", f"{label}: boundary ticket owner {ok} missing from admissions")
    accepted_txns.add(txn_id)
    if acc_e < reset_end_raw:
      g1_accept[ok] = acc_e
    elif acc_e > reset_end_raw:
      g2_accept[ok] = acc_e
    else:
      raise CancelCheckError("FAIL", f"{label}: ticket accepted exactly on reset_end {reset_end_raw}")

  if not g1_accept or not g2_accept:
    raise CancelCheckError("FAIL", f"{label}: boundary.json missing Gen-1 or Gen-2 accepted tickets")
  if set(g1_accept) | set(g2_accept) != set(admitted_full):
    raise CancelCheckError(
      "FAIL",
      f"{label}: boundary ticket owners {sorted(set(g1_accept) | set(g2_accept))} != "
      f"admissions {sorted(admitted_full)}",
    )

  (
    cancel_wire_by_owner,
    reset_start_edge,
    drain_ack_edge,
    mark_req_edge,
    mark_ack_edge,
    reset_end_edge,
    mark_wire_pending,
  ) = _extract_boundary_cancel_facts(
    bnd_obj, admitted_full=admitted_full, g1_keys=set(g1_accept), label=label
  )

  for ok, ce in cancel_wire_by_owner.items():
    if not (g1_accept[ok] <= ce < reset_end_edge):
      raise CancelCheckError(
        "FAIL", f"{label}: Gen-1 CANCEL_TASK edge={ce} for {ok} outside [{g1_accept[ok]}, {reset_end_edge})"
      )

  if reset_start_edge != rs_s_rep or reset_end_edge != rs_e_rep:
    raise CancelCheckError(
      "FAIL",
      f"{label}: boundary RESET window [{reset_start_edge}, {reset_end_edge}] != "
      f"services [{rs_s_rep}, {rs_e_rep}]",
    )

  # Reconcile every reset_phases row against boundary RESET_PHASE_ACK wire fields & forbid self-attestation.
  if not isinstance(reset_phases, Sequence) or len(reset_phases) != len(_WIRE_RESET_PHASES):
    raise CancelCheckError("FAIL", f"{label}: reset_phases must contain 7 phases")
  reset_run_gen = _uint0(racks[0]["fields"], "run_generation", f"{label} RESET_PHASE_ACK[0]")
  for exp_phase, ack, rp_row in zip(_WIRE_RESET_PHASES, racks, reset_phases, strict=True):
    if not isinstance(rp_row, Mapping):
      raise CancelCheckError("FAIL", f"{label}: malformed reset_phases row for {exp_phase}")
    if "expected_pending_to_reset" in rp_row:
      raise CancelCheckError(
        "FAIL", f"{label}: self-attested expected_pending_to_reset in {exp_phase} is forbidden"
      )
    flds = ack["fields"]
    if (
      rp_row.get("phase") != exp_phase
      or _uint0(rp_row, "ack_edge", f"{label} rp[{exp_phase}]") != _uint0(ack, "edge", f"{label} ack")
      or _uint0(rp_row, "run_generation", f"{label} rp[{exp_phase}]") != reset_run_gen
      or _uint0(rp_row, "evidence_mask", f"{label} rp[{exp_phase}]")
      != _uint0(flds, "evidence_mask", f"{label} ack[{exp_phase}]")
      or _uint0(rp_row, "pending_to_reset", f"{label} rp[{exp_phase}]")
      != _uint0(flds, "pending_to_reset", f"{label} ack[{exp_phase}]")
    ):
      raise CancelCheckError(
        "FAIL", f"{label}: reset_phases[{exp_phase}] diverged from boundary RESET_PHASE_ACK: {rp_row!r}"
      )

  # Reconcile cancel_reuse_anchors against real boundary edges.
  exp_rp_anchors = {ack["fields"]["phase"]: int(ack["edge"]) for ack in racks}
  if (
    cancel_reuse_anchors.get("reset_phases") != exp_rp_anchors
    or _uint0(cancel_reuse_anchors, "gen1_accept", f"{label} anchors") != min(g1_accept.values())
    or _uint0(cancel_reuse_anchors, "gen2_admit", f"{label} anchors") != min(g2_accept.values())
    or _uint0(cancel_reuse_anchors, "cancel_wire", f"{label} anchors") != min(cancel_wire_by_owner.values())
    or _uint0(cancel_reuse_anchors, "gen1_settle", f"{label} anchors") != g1_e
    or _uint0(cancel_reuse_anchors, "gen2_complete", f"{label} anchors") != g2_e
  ):
    raise CancelCheckError("FAIL", f"{label}: cancel_reuse_anchors diverged from boundary wire timeline")

  # Reconstruct Gen-1 vs Gen-2 binding generations and authenticate settled Gen-1 MEM_RSP replay.
  g1_bgens: set[int] = set()
  g2_bgens: set[int] = set()
  for m in msgs:
    if not isinstance(m, Mapping) or m.get("type") != "TASK_BIND_DESC":
      continue
    me = _uint0(m, "edge", f"{label} TASK_BIND_DESC")
    flds = m.get("fields")
    if not isinstance(flds, Mapping):
      continue
    bg = _uint0(flds, "binding_generation", f"{label} TASK_BIND_DESC")
    if me < reset_end_edge:
      g1_bgens.add(bg)
    elif me > reset_end_edge:
      g2_bgens.add(bg)

  inj_edge = _uint0(late_echoes, "inject_edge", f"{label} late_echoes")
  if _uint0(cancel_reuse_anchors, "late_echo_inject", f"{label} anchors") != inj_edge:
    raise CancelCheckError("FAIL", f"{label}: anchors.late_echo_inject != late_echoes.inject_edge")
  if not (reset_end_edge < inj_edge and g2_s <= inj_edge < g2_e):
    raise CancelCheckError(
      "FAIL", f"{label}: late_echoes.inject_edge={inj_edge} outside live Gen-2 [{g2_s}, {g2_e})"
    )

  g1_mem_rsps = [
    m
    for m in msgs
    if isinstance(m, Mapping)
    and m.get("type") == "MEM_RSP"
    and _is_int(m.get("edge"))
    and g1_s <= int(m["edge"]) < reset_start_edge
  ]
  if not g1_mem_rsps:
    raise CancelCheckError("FAIL", f"{label}: boundary.json has zero settled Gen-1 MEM_RSP headers")
  if "gen1_settled_mem_rsp_count" in late_echoes:
    got_cnt = _uint0(late_echoes, "gen1_settled_mem_rsp_count", f"{label} late_echoes")
    if got_cnt != len(g1_mem_rsps):
      raise CancelCheckError(
        "FAIL",
        f"{label}: late_echoes.gen1_settled_mem_rsp_count={got_cnt} != "
        f"boundary Gen-1 MEM_RSP count {len(g1_mem_rsps)}",
      )

  rmr = late_echoes.get("replayed_mem_rsp_header")
  if not isinstance(rmr, Mapping):
    raise CancelCheckError("FAIL", f"{label}: missing late_echoes.replayed_mem_rsp_header")
  rmr_edge = _uint0(rmr, "edge", f"{label} replayed_mem_rsp_header")
  rmr_hdr = {k: _uint0(rmr, k, f"{label} replayed_mem_rsp_header") for k in _MEM_RSP_HDR_FIELDS}
  if rmr_hdr["txn_id"] == 0x7FFFEE01:
    raise CancelCheckError("FAIL", f"{label}: forged sentinel txn_id 0x7fffee01 in replayed_mem_rsp_header")
  if rmr_hdr["binding_generation"] not in g1_bgens or rmr_hdr["binding_generation"] in g2_bgens:
    raise CancelCheckError(
      "FAIL",
      f"{label}: replayed_mem_rsp_header binding_generation={rmr_hdr['binding_generation']} "
      f"is not an exclusive Gen-1 binding generation (g1={sorted(g1_bgens)}, g2={sorted(g2_bgens)})",
    )

  def _mrsp_matches(msg: Mapping[str, Any]) -> bool:
    flds = msg.get("fields")
    if not isinstance(flds, Mapping):
      return False
    return all(flds.get(k) == rmr_hdr[k] for k in _MEM_RSP_HDR_FIELDS)

  orig_hits = [m for m in g1_mem_rsps if int(m["edge"]) == rmr_edge and _mrsp_matches(m)]
  if not orig_hits:
    raise CancelCheckError(
      "FAIL",
      f"{label}: replayed_mem_rsp_header {rmr!r} does not match any real Gen-1 MEM_RSP in boundary.json",
    )
  replay_hits = [
    m
    for m in msgs
    if isinstance(m, Mapping)
    and m.get("type") == "MEM_RSP"
    and _is_int(m.get("edge"))
    and inj_edge <= int(m["edge"]) < g2_e
    and _mrsp_matches(m)
  ]
  if not replay_hits:
    raise CancelCheckError(
      "FAIL",
      f"{label}: boundary.json missing live-Gen-2 replayed MEM_RSP matching {rmr_hdr!r} "
      f"after edge {inj_edge}",
    )
  replayed_mem_rsp_edge = int(replay_hits[0]["edge"])

  # Verify the remaining 4 wire late echoes (stale CANCEL_TASK, RETIRE, RESET_PHASE_REQ, EVENT_NOTIFY).
  echo_cancels = 0
  echo_retires = 0
  echo_rreqs = 0
  echo_evts = 0
  for m in msgs:
    if not isinstance(m, Mapping) or not _is_int(m.get("edge")):
      continue
    me = int(m["edge"])
    mtype = m.get("type")
    flds = m.get("fields")
    if not isinstance(flds, Mapping):
      continue
    if not (inj_edge <= me < g2_e):
      continue
    if mtype == "CANCEL_TASK":
      fk = _fields_full_owner_key(flds, tile_id=0)
      if fk is not None and (fk[1], fk[2]) in g1_accept and admitted_full[(fk[1], fk[2])] == fk:
        echo_cancels += 1
    elif mtype == "RETIRE":
      fk = _fields_full_owner_key(flds, tile_id=0)
      if fk is not None and (fk[1], fk[2]) in g1_accept and admitted_full[(fk[1], fk[2])] == fk:
        ag = flds.get("arena_alloc_gen")
        if _is_int(ag) and int(ag) == admitted_fgen.get((fk[1], fk[2])):
          echo_retires += 1
    elif mtype == "RESET_PHASE_REQ":
      if flds.get("run_generation") == reset_run_gen:
        echo_rreqs += 1
    elif mtype == "EVENT_NOTIFY":
      ev_ctx = flds.get("ctx_slot")
      ev_cgen = flds.get("ctx_generation")
      evg = flds.get("event_generation")
      if (
        _is_int(ev_ctx)
        and _is_int(ev_cgen)
        and (ev_ctx, ev_cgen) in g1_accept
        and _is_int(evg)
        and int(evg) == admitted_fgen.get((ev_ctx, ev_cgen))
      ):
        echo_evts += 1

  if echo_cancels < 1 or echo_retires < 1 or echo_rreqs < 1 or echo_evts < 1:
    raise CancelCheckError(
      "FAIL",
      f"{label}: boundary.json missing live-Gen-2 wire late echoes after edge {inj_edge} "
      f"(cancel={echo_cancels}, retire={echo_retires}, reset_req={echo_rreqs}, event_notify={echo_evts})",
    )

  # Reconstruct W1 credit reserves/releases from boundary TASK_COMMIT / TICKET_ROLLBACK / RETIRE.
  commit_txns: list[int] = []
  commit_txn_set: set[int] = set()
  rollback_txns: list[int] = []
  legit_retires: dict[tuple[int, int], int] = {}
  for m in msgs:
    if not isinstance(m, Mapping) or not _is_int(m.get("edge")):
      continue
    me = int(m["edge"])
    mtype = m.get("type")
    flds = m.get("fields")
    if not isinstance(flds, Mapping):
      continue
    if mtype == "TASK_COMMIT":
      tid = _uint0(flds, "txn_id", f"{label} TASK_COMMIT")
      if tid in commit_txn_set:
        raise CancelCheckError("FAIL", f"{label}: duplicate TASK_COMMIT txn_id={tid}")
      commit_txn_set.add(tid)
      commit_txns.append(tid)
    elif mtype == "TICKET_ROLLBACK":
      tid = _uint0(flds, "txn_id", f"{label} TICKET_ROLLBACK")
      if tid not in commit_txn_set or tid in accepted_txns:
        raise CancelCheckError("FAIL", f"{label}: invalid TICKET_ROLLBACK txn_id={tid}")
      rollback_txns.append(tid)
    elif mtype == "RETIRE":
      fk = _fields_full_owner_key(flds, tile_id=0)
      if fk is None:
        raise CancelCheckError("FAIL", f"{label}: malformed RETIRE message {m!r}")
      ok = (fk[1], fk[2])
      if ok not in admitted_full or admitted_full[ok] != fk:
        raise CancelCheckError("FAIL", f"{label}: foreign RETIRE owner {fk}")
      ag = _uint0(flds, "arena_alloc_gen", f"{label} RETIRE")
      if ok in admitted_fgen and ag != admitted_fgen[ok]:
        raise CancelCheckError(
          "FAIL", f"{label}: RETIRE arena_alloc_gen={ag} != admitted {admitted_fgen[ok]} for {ok}"
        )
      if ok in g1_accept and me >= inj_edge:
        continue  # Stale Gen-1 RETIRE late echo (does not release W1 credits).
      if ok in legit_retires:
        raise CancelCheckError("FAIL", f"{label}: duplicate legitimate RETIRE for owner {ok}")
      if ok in g1_accept:
        if not (g1_accept[ok] < me < reset_end_edge):
          raise CancelCheckError("FAIL", f"{label}: Gen-1 RETIRE edge={me} out of bounds for {ok}")
      else:
        if not (g2_accept[ok] < me <= g2_e):
          raise CancelCheckError("FAIL", f"{label}: Gen-2 RETIRE edge={me} out of bounds for {ok}")
      legit_retires[ok] = me

  if set(legit_retires) != set(admitted_full):
    raise CancelCheckError(
      "FAIL",
      f"{label}: boundary legitimate RETIRE owners {sorted(legit_retires)} != "
      f"admitted {sorted(admitted_full)}",
    )
  bnd_reserves = len(commit_txns)
  bnd_releases = len(rollback_txns) + len(legit_retires)
  if bnd_reserves != bnd_releases:
    raise CancelCheckError(
      "FAIL", f"{label}: boundary W1 reserves={bnd_reserves} != releases={bnd_releases}"
    )
  if (
    _uint0(w1_conservation, "reserves", f"{label} w1_conservation") != bnd_reserves
    or _uint0(w1_conservation, "releases", f"{label} w1_conservation") != bnd_releases
  ):
    raise CancelCheckError(
      "FAIL",
      f"{label}: w1_conservation ({w1_conservation.get('reserves')}/{w1_conservation.get('releases')}) "
      f"!= boundary ({bnd_reserves}/{bnd_releases})",
    )

  return ReconstructedCancelBoundary(
    reset_start_edge=reset_start_edge,
    drain_ack_edge=drain_ack_edge,
    mark_req_edge=mark_req_edge,
    mark_ack_edge=mark_ack_edge,
    reset_end_edge=reset_end_edge,
    reset_run_generation=reset_run_gen,
    mark_wire_pending=mark_wire_pending,
    cancel_wire_by_owner=cancel_wire_by_owner,
    admitted_full_owner=admitted_full,
    admitted_frame_gen=admitted_fgen,
    g1_accept_edge=g1_accept,
    g2_accept_edge=g2_accept,
    g1_binding_gens=frozenset(g1_bgens),
    g2_binding_gens=frozenset(g2_bgens),
    g1_settled_mem_rsp_count=len(g1_mem_rsps),
    replayed_mem_rsp_edge=replayed_mem_rsp_edge,
    bnd_w1_reserves=bnd_reserves,
    bnd_w1_releases=bnd_releases,
    bnd_w1_rollbacks=len(rollback_txns),
    bnd_legit_retires=len(legit_retires),
  )


def verify_w1_budget_stream(
  w1_path: Path,
  *,
  instances: int,
  window_edges: Mapping[str, Any],
  w1_conservation: Mapping[str, Any],
  cancel_point: str,
  label: str,
) -> dict[str, int]:
  """Re-verify W1 pair/terminal credit conservation, peaks, and reset quiescence from `w1_budget.jsonl`."""
  if w1_path.is_symlink():
    raise CancelCheckError("input_error", f"R6 symlink forbidden for {label}/w1_budget.jsonl")
  if not w1_path.is_file():
    raise CancelCheckError("INCOMPLETE", f"{label}: missing required probe/w1_budget.jsonl: {w1_path}")

  rs_s = _uint0(window_edges, "reset_start", f"{label} window_edges")
  rs_e = _uint0(window_edges, "reset_end", f"{label} window_edges")
  term_cap = 2 * instances + 8

  saw_header = False
  saw_trailer = False
  event_count = 0
  peak_pairs = 0
  peak_terms = 0
  last_pairs = -1
  last_terms = -1
  g1_lu_commits = 0

  try:
    with w1_path.open("r", encoding="utf-8") as fh:
      for raw_line in fh:
        line = raw_line.strip()
        if not line:
          continue
        row = json.loads(line)
        if not isinstance(row, dict):
          raise CancelCheckError("FAIL", f"{label}: malformed w1_budget.jsonl row")
        if "schema" in row:
          if row.get("schema") != "cn_cu_v4_w1_budget/v1" or row.get("instances") != instances:
            raise CancelCheckError("FAIL", f"{label}: w1_budget.jsonl header mismatch: {row!r}")
          saw_header = True
          continue
        if row.get("event") == "end" or row.get("complete") is True:
          if row.get("overflow") is True:
            raise CancelCheckError("INCOMPLETE", f"{label}: w1_budget.jsonl overflowed")
          saw_trailer = True
          continue
        if "event_kind" not in row or "edge" not in row:
          raise CancelCheckError("FAIL", f"{label}: malformed w1_budget.jsonl event row: {row!r}")
        edge = _uint0(row, "edge", f"{label} w1_budget")
        rp = _uint0(row, "reserved_pairs", f"{label} w1_budget")
        fp = _uint0(row, "free_pairs", f"{label} w1_budget")
        rt = _uint0(row, "reserved_terminals", f"{label} w1_budget")
        ft = _uint0(row, "free_terminals", f"{label} w1_budget")
        if rp + fp != instances or rt + ft != term_cap:
          raise CancelCheckError(
            "FAIL",
            f"{label}: w1_budget conservation broken at edge {edge}: "
            f"pairs {rp}+{fp}!={instances} or terms {rt}+{ft}!={term_cap}",
          )
        if rs_s <= edge <= rs_e and (rp != 0 or rt != 0):
          raise CancelCheckError(
            "FAIL", f"{label}: w1_budget non-zero during RESET edge {edge}: pairs={rp}, terminals={rt}"
          )
        if row.get("event_kind") == "tile_matrix_last_use_commit" and edge <= rs_e:
          g1_lu_commits += 1
        peak_pairs = max(peak_pairs, rp)
        peak_terms = max(peak_terms, rt)
        last_pairs = rp
        last_terms = rt
        event_count += 1
  except (OSError, ValueError) as exc:
    raise CancelCheckError("INCOMPLETE", f"{label}: unreadable w1_budget.jsonl: {exc}") from exc

  if not saw_header or not saw_trailer or event_count == 0:
    raise CancelCheckError("INCOMPLETE", f"{label}: w1_budget.jsonl missing header/trailer/events")
  if last_pairs != 0 or last_terms != 0:
    raise CancelCheckError(
      "FAIL", f"{label}: w1_budget unsettled at EOF: pairs={last_pairs}, terminals={last_terms}"
    )
  if cancel_point == "during_matrix_last_use_hold" and g1_lu_commits != 0:
    raise CancelCheckError(
      "FAIL",
      f"{label}: last_use_receipt_double_return_on_cancel: "
      f"{g1_lu_commits} Gen-1 tile_matrix_last_use_commit events observed",
    )
  if (
    _uint0(w1_conservation, "peak_pairs", f"{label} w1_conservation") != peak_pairs
    or _uint0(w1_conservation, "peak_terminals", f"{label} w1_conservation") != peak_terms
    or _uint0(w1_conservation, "used_pairs_end", f"{label} w1_conservation") != 0
    or _uint0(w1_conservation, "used_terminals_end", f"{label} w1_conservation") != 0
    or w1_conservation.get("double_return_detected") is not False
    or w1_conservation.get("last_use_double_return") is not False
  ):
    raise CancelCheckError(
      "FAIL",
      f"{label}: w1_conservation {w1_conservation!r} disagrees with w1_budget.jsonl "
      f"(peak_pairs={peak_pairs}, peak_terminals={peak_terms}, end=(0,0))",
    )
  return {
    "peak_pairs": peak_pairs,
    "peak_terminals": peak_terms,
    "used_pairs_end": last_pairs,
    "used_terminals_end": last_terms,
    "events": event_count,
  }


def reconcile_cancel_w6_streams(
  edges_path: Path,
  gen1_owners: Sequence[Mapping[str, Any]],
  gen2_owners: Sequence[Mapping[str, Any]],
  window_edges: Mapping[str, Any],
  *,
  drain_ack_edge: int | None = None,
  mark_ack_edge: int | None = None,
  mark_wire_pending: int | None = None,
  cancel_wire_by_owner: Mapping[tuple[int, int], int] | None = None,
  manifest_path: Path | None = None,
  boundary_path: Path | None = None,
  manifest_obj: Mapping[str, Any] | None = None,
  boundary_obj: Mapping[str, Any] | None = None,
  mfe_w6_path: Path | None = None,
  uce_issue_path: Path | None = None,
  return_ctx: _CancelReturnStreamContext | None = None,
  instances: int | None = None,
  inject_edge: int | None = None,
  require_trailer: bool = True,
  require_mfe_w6: bool = False,
  require_uce_issue: bool = False,
  require_freeze: bool = True,
  label: str = "cancel_w6",
) -> ReconciledCancelStats:
  """Reconcile N1 & N>=2 `edges.jsonl` (`transport`/`terminal`/`closure`), `mfe_w6`, and `uce_issue`.

  Enforces R02 per-transaction invariants:
  - Reconstructs Gen-1 CANCEL freeze edges and MARK wire pending count from `boundary.json`.
  - Never skips `transport`/`terminal` when `closure` exists; on N>=2 requires `closure` AND exact 1-to-1
    bidirectional agreement across `transport`/`closure.alloc`/`mfe_w6.terminal_alloc`,
    `terminal`/`closure.w6(apply=1)`/`mfe_w6.terminal_store(selector=1)`,
    `closure.wait(park=1)`/`mfe_w6.wait_park`, and `closure.wait_release`/`mfe_w6.wait_release`.
  - On N>=2 requires exact per-owner `closure.task_abort` bound to boundary `CANCEL_TASK` + lifecycle.
  - Enforces `alloc_edge < freeze`, `(status == done) == (store_edge < freeze)` for Gen-1, `status == done`
    for Gen-2, `EV_DONE` immutability, incarnation progression `1, 2, ...`, and `move_key` monotonicity.
  - Reads real `mfe_w6.jsonl` `wait_release.w6_state` (never `wait_ok`), enforces parked-WAIT release and
    Gen-2 WAIT completeness, and cross-checks `uce_issue.jsonl` `CN_WAIT` (CSR `0x7d1`) issues when present.
  - Reconstructs `reconstructed_mark_pending` directly from unstored Gen-1 allocs and reconciles against
    boundary `MARK_EVENTS` `pending_to_reset`.
  """
  g1_by_key: dict[tuple[int, int], dict[str, Any]] = {
    (_uint0(o, "ctx_slot", label), _uint0(o, "ctx_generation", label)): dict(o) for o in gen1_owners
  }
  g2_by_key: dict[tuple[int, int], dict[str, Any]] = {
    (_uint0(o, "ctx_slot", label), _uint0(o, "ctx_generation", label)): dict(o) for o in gen2_owners
  }
  if not g1_by_key or not g2_by_key or (set(g1_by_key) & set(g2_by_key)):
    raise CancelCheckError("FAIL", f"{label}: invalid or overlapping Gen-1/Gen-2 owner sets")
  all_owners: dict[tuple[int, int], dict[str, Any]] = {**g1_by_key, **g2_by_key}
  for ow in all_owners.values():
    ow["accepted"] = 0
    ow["completed"] = 0
    ow["confirmed_cancelled"] = 0
    ow["marked_reset"] = 0
    ow["outstanding"] = 0
    ow["accept_after_freeze"] = False
    ow["false_wake_count"] = 0
    ow["bad_wait_state_count"] = 0
    ow["missing_wait_count"] = 0
    ow["missing_abort_count"] = 0
    ow["bad_terminal_state_count"] = 0
    ow["terminal_mismatch_count"] = 0
    ow["cross_owner_or_gen_obligation"] = False

  # 1. Load admitted full owners & frame_generation from manifest.json (or reuse preloaded object).
  man_p = manifest_path if manifest_path is not None else edges_path.parent / "manifest.json"
  admitted_full: dict[tuple[int, int], FullOwnerKey] = {}
  admitted_fgen: dict[tuple[int, int], int] = {}
  if manifest_obj is not None:
    admitted_full, admitted_fgen = _admitted_maps_from_list(manifest_obj.get("admissions") or (), label)
    if instances is None and _is_int(manifest_obj.get("instances")):
      instances = int(manifest_obj["instances"])
  elif man_p.is_file():
    man_obj = _read_json_strict(man_p)
    admitted_full, admitted_fgen = _admitted_maps_from_list(man_obj.get("admissions") or (), label)
    if instances is None and _is_int(man_obj.get("instances")):
      instances = int(man_obj["instances"])

  # 2. Reconstruct CANCEL freeze edges & MARK_EVENTS wire count from boundary.json when available.
  bnd_p = boundary_path if boundary_path is not None else edges_path.parent / "boundary.json"
  bnd_cancel_wire: dict[tuple[int, int], int] | None = None
  bnd_drain_ack: int | None = None
  bnd_mark_ack: int | None = None
  bnd_mark_pending: int | None = None
  if boundary_obj is not None:
    (bnd_cancel_wire, _, bnd_drain_ack, _, bnd_mark_ack, _, bnd_mark_pending) = (
      _extract_boundary_cancel_facts(
        boundary_obj, admitted_full=admitted_full, g1_keys=set(g1_by_key), label=label
      )
    )
  elif bnd_p.is_file():
    bnd_obj = _read_json_strict(bnd_p)
    (bnd_cancel_wire, _, bnd_drain_ack, _, bnd_mark_ack, _, bnd_mark_pending) = (
      _extract_boundary_cancel_facts(
        bnd_obj, admitted_full=admitted_full, g1_keys=set(g1_by_key), label=label
      )
    )

  if drain_ack_edge is None:
    drain_ack_edge = (
      bnd_drain_ack if bnd_drain_ack is not None else _uint0(window_edges, "reset_start", label)
    )
  elif bnd_drain_ack is not None and drain_ack_edge != bnd_drain_ack:
    raise CancelCheckError(
      "FAIL", f"{label}: drain_ack_edge={drain_ack_edge} != boundary DRAIN ACK {bnd_drain_ack}"
    )

  if mark_ack_edge is None:
    mark_ack_edge = bnd_mark_ack if bnd_mark_ack is not None else _uint0(window_edges, "reset_end", label)
  elif bnd_mark_ack is not None and mark_ack_edge != bnd_mark_ack:
    raise CancelCheckError(
      "FAIL", f"{label}: mark_ack_edge={mark_ack_edge} != boundary MARK_EVENTS ACK {bnd_mark_ack}"
    )

  if mark_wire_pending is None:
    mark_wire_pending = bnd_mark_pending
  elif bnd_mark_pending is not None and mark_wire_pending != bnd_mark_pending:
    raise CancelCheckError(
      "FAIL",
      f"{label}: mark_wire_pending={mark_wire_pending} != boundary MARK_EVENTS pending {bnd_mark_pending}",
    )

  eff_cancel_wire: dict[tuple[int, int], int] = {}
  if bnd_cancel_wire is not None:
    eff_cancel_wire = dict(bnd_cancel_wire)
    if cancel_wire_by_owner is not None:
      for ok, ce in cancel_wire_by_owner.items():
        if ok in eff_cancel_wire and eff_cancel_wire[ok] != ce:
          raise CancelCheckError(
            "FAIL", f"{label}: caller cancel_wire[{ok}]={ce} != boundary CANCEL_TASK {eff_cancel_wire[ok]}"
          )
  elif cancel_wire_by_owner is not None:
    eff_cancel_wire = dict(cancel_wire_by_owner)

  if require_freeze and set(eff_cancel_wire) != set(g1_by_key):
    raise CancelCheckError(
      "FAIL",
      f"{label}: missing Gen-1 CANCEL freeze edges: got {sorted(eff_cancel_wire)}, "
      f"need {sorted(g1_by_key)}",
    )

  g1_lo = _uint0(window_edges, "gen1_start", label)
  g1_hi = drain_ack_edge
  g2_lo = _uint0(window_edges, "gen2_start", label)
  g2_hi = _uint0(window_edges, "gen2_end", label)

  def _flag_all_cross() -> None:
    for item in all_owners.values():
      item["cross_owner_or_gen_obligation"] = True

  def _check_full_owner(ok: tuple[int, int], owner_obj: Any, ow: dict[str, Any]) -> None:
    if not isinstance(owner_obj, Mapping) or "task_key" not in owner_obj:
      ow["cross_owner_or_gen_obligation"] = True
      return
    exp_fk = admitted_full.get(ok)
    got_fk = _full_owner_key(owner_obj)
    if got_fk is None or (exp_fk is not None and got_fk != exp_fk):
      ow["cross_owner_or_gen_obligation"] = True

  w6_p = mfe_w6_path if mfe_w6_path is not None else edges_path.parent / "probe/mfe_w6.jsonl"
  uce_p = uce_issue_path if uce_issue_path is not None else edges_path.parent / "probe/uce_issue.jsonl"
  if edges_path.is_symlink():
    raise CancelCheckError("input_error", f"R6 symlink forbidden for {label}/edges.jsonl")
  if w6_p.is_symlink():
    raise CancelCheckError("input_error", f"R6 symlink forbidden for {label}/mfe_w6.jsonl")
  if uce_p.is_symlink():
    raise CancelCheckError("input_error", f"R6 symlink forbidden for {label}/uce_issue.jsonl")

  uce_wait_counts_by_owner: dict[tuple[int, int], int] = dict.fromkeys(all_owners, 0)
  uce_wait_imm_by_slot: dict[tuple[int, int, int], list[int]] = {}
  uce_has_reg_wait: set[tuple[int, int]] = set()
  has_uce_issue = False

  def _record_uce_cn_wait(urow: Mapping[str, Any]) -> None:
    if urow.get("stage") != "issue":
      return
    insn_raw = urow.get("insn_word")
    if insn_raw is None:
      return
    insn = _int0(insn_raw, f"{label} uce_issue.insn_word")
    if (insn & 0x7F) != 0x73 or ((insn >> 20) & 0xFFF) != _CN_WAIT_CSR:
      return
    funct3 = (insn >> 12) & 0x7
    if funct3 not in (1, 5):
      return
    uowner = urow.get("owner") or {}
    ok = (_int0(uowner.get("ctx_slot", -1)), _int0(uowner.get("ctx_generation", -1)))
    ow_opt = all_owners.get(ok)
    if ow_opt is None:
      _flag_all_cross()
      return
    _check_full_owner(ok, uowner, ow_opt)
    uedge = _uint0(urow, "edge", f"{label} uce_issue")
    uce_wait_counts_by_owner[ok] = uce_wait_counts_by_owner.get(ok, 0) + 1
    if funct3 == 5:
      wslot = (insn >> 15) & 0x1F
      uce_wait_imm_by_slot.setdefault((ok[0], ok[1], wslot), []).append(uedge)
    else:
      uce_has_reg_wait.add(ok)

  # When `return_ctx` is active, stream `uce_issue.jsonl` ONCE up front via strict `iter_v4_probe_stream`
  # so BOTH R02 CN_WAIT checks and R05 instruction-return checks run in a single pass, and so
  # `_drain_counts_by_tag` is populated before MULTI `edges.jsonl` `frontend.mode` is observed.
  if return_ctx is not None:
    if instances is None:
      raise CancelCheckError("input_error", f"{label}: return verification requires explicit instances")
    if not uce_p.is_file():
      raise CancelCheckError("INCOMPLETE", f"{label}: missing required probe/uce_issue.jsonl: {uce_p}")
    has_uce_issue = True
    try:
      for urow in iter_v4_probe_stream(
        uce_p,
        stream="uce_issue",
        request_bounds=dict(return_ctx.uce_bounds),
        run=return_ctx.passive_run,
        instances=instances,
        last_edge=return_ctx.last_edge,
      ):
        u_owner, u_err = authenticate_uce_row_owner(
          urow,
          owners=return_ctx.owners,
          owners_lo32=return_ctx.owners_lo32,
          owners_lo16=return_ctx.owners_lo16,
          expected_tk=return_ctx.expected_tk,
        )
        if u_err is not None:
          return_ctx.verifier._err(u_err)
        if u_owner is not None:
          return_ctx.verifier.observe_uce_row(urow, u_owner)
        _record_uce_cn_wait(urow)
    except CaptureError as exc:
      raise CancelCheckError(exc.verdict, f"{label}: {exc}") from exc
    return_ctx.verifier.finalize_uce()

  # 3. Parse `edges.jsonl` (instance 0 for W6/closure, plus all instances for MULTI R05 when active).
  if not edges_path.is_file():
    raise CancelCheckError("INCOMPLETE", f"{label}: missing required edges.jsonl: {edges_path}")

  t_allocs: dict[CompactTxnKey, tuple[int, str, int, int]] = {}  # k -> (edge, stage, fgen, move_key)
  t_stores: dict[CompactTxnKey, tuple[int, int]] = {}  # k -> (edge, status: 1=done, 2=error)
  c_allocs: dict[CompactTxnKey, tuple[int, int, int, int]] = {}  # k -> (edge, kind, fgen, move_key)
  c_stores: dict[CompactTxnKey, tuple[int, int, int, int | None, int]] = {}  # k -> (edge, st, err, mk, fg)
  c_refused_w6: list[tuple[int, tuple[int, int], int]] = []
  c_waits: dict[CompactTxnKey, tuple[int, int, int, int, int]] = {}  # k -> (edge, park, ok, fail, fg)
  c_wrels: dict[CompactTxnKey, tuple[int, int, int]] = {}  # k -> (edge, ok, fg)
  c_task_starts: dict[tuple[int, int], int] = {}
  c_task_aborts: dict[tuple[int, int], int] = {}
  c_task_finishes: dict[tuple[int, int], tuple[int, int, int, int]] = {}
  c_task_clears: dict[tuple[int, int], int] = {}
  c_retired: dict[tuple[int, int], tuple[int, int]] = {}
  ev_done_overwritten = 0
  saw_edges_header = False
  saw_edges_trailer = False
  has_closure = False
  edges_max_inst = 0

  try:
    with edges_path.open("r", encoding="utf-8") as fh:
      for raw_line in fh:
        line = raw_line.strip()
        if not line:
          continue
        row = json.loads(line)
        if not isinstance(row, dict):
          raise CancelCheckError("FAIL", f"{label}: malformed edges.jsonl row")
        if "schema" in row and "edge" not in row:
          if return_ctx is not None:
            if row.get("schema") != "cn_cu_edges/v1":
              raise CancelCheckError(
                "input_error", f"{label}: edges.jsonl unexpected schema {row.get('schema')!r}"
              )
            if row.get("run_identity_digest") != return_ctx.passive_run:
              raise CancelCheckError("input_error", f"{label}: edges.jsonl run_identity_digest mismatch")
          saw_edges_header = True
          continue
        if row.get("event") == "end" or row.get("complete") is True:
          if row.get("overflow") is True:
            raise CancelCheckError("INCOMPLETE", f"{label}: edges.jsonl overflowed")
          saw_edges_trailer = True
          continue
        if "edge" not in row:
          continue
        inst_id = _int0(row.get("instance", 0), f"{label} edges.instance")
        edges_max_inst = max(edges_max_inst, inst_id)
        edge = _uint0(row, "edge", f"{label} edges.edge")
        if return_ctx is not None and instances is not None and instances > 1:
          try:
            return_ctx.verifier.observe_edges_row(
              row, edge=edge, inst=inst_id, owners_lo16=return_ctx.owners_lo16
            )
          except CaptureError as exc:
            raise CancelCheckError(exc.verdict, f"{label}: {exc}") from exc
        if inst_id != 0:
          continue

        # 3a. ALWAYS parse `transport` & `terminal` (both N=1 AND N>=2!).
        for ev in row.get("transport") or ():
          if not isinstance(ev, Mapping):
            continue
          stage = ev.get("stage")
          if stage not in _ACTION_STAGE_KIND:
            continue
          owner_obj = ev.get("owner") or {}
          ok = (_int0(owner_obj.get("ctx_slot", -1)), _int0(owner_obj.get("ctx_generation", -1)))
          ow_opt = all_owners.get(ok)
          if ow_opt is None:
            _flag_all_cross()
            continue
          _check_full_owner(ok, owner_obj, ow_opt)
          fgen = (
            _uint0(ev, "frame_generation", f"{label} transport")
            if "frame_generation" in ev
            else admitted_fgen.get(ok, 0)
          )
          if ok in admitted_fgen and fgen != admitted_fgen[ok]:
            ow_opt["cross_owner_or_gen_obligation"] = True
          slot = _uint0(ev, "logical_slot", f"{label} transport")
          inc = _uint0(ev, "incarnation", f"{label} transport")
          mk = _uint0(ev, "move_key", f"{label} transport") if ev.get("move_key") is not None else -1
          ckey: CompactTxnKey = (ok[0], ok[1], slot, inc)
          if inc < 1 or ckey in t_allocs:
            ow_opt["cross_owner_or_gen_obligation"] = True
          else:
            t_allocs[ckey] = (edge, str(stage), fgen, mk)

        for ev in row.get("terminal") or ():
          if not isinstance(ev, Mapping) or ev.get("token_kind") != "w6_store":
            continue
          owner_obj = ev.get("owner") or {}
          ok = (_int0(owner_obj.get("ctx_slot", -1)), _int0(owner_obj.get("ctx_generation", -1)))
          ow_opt = all_owners.get(ok)
          if ow_opt is None:
            _flag_all_cross()
            continue
          _check_full_owner(ok, owner_obj, ow_opt)
          if "frame_generation" in ev and ok in admitted_fgen:
            if _int0(ev["frame_generation"]) != admitted_fgen[ok]:
              ow_opt["cross_owner_or_gen_obligation"] = True
          slot = _uint0(ev, "logical_slot", f"{label} terminal")
          inc = _uint0(ev, "incarnation", f"{label} terminal")
          tstate = ev.get("terminal_state")
          if tstate == "done":
            st_i = 1
          elif tstate == "error":
            st_i = 2
          else:
            ow_opt["bad_terminal_state_count"] = int(ow_opt["bad_terminal_state_count"]) + 1
            continue
          ckey = (ok[0], ok[1], slot, inc)
          if ckey in t_stores:
            if t_stores[ckey][1] == 1:
              ev_done_overwritten += 1
            ow_opt["cross_owner_or_gen_obligation"] = True
          else:
            t_stores[ckey] = (edge, st_i)

        # 3b. ALSO parse `closure` whenever present (REQUIRED when instances >= 2!).
        closure_list = row.get("closure")
        if isinstance(closure_list, list):
          has_closure = True
          for ev in closure_list:
            if not isinstance(ev, Mapping):
              continue
            stage = ev.get("stage")
            if stage == "task_start":
              owner_obj = ev.get("owner") or {}
              ok = (_int0(owner_obj.get("ctx_slot", -1)), _int0(owner_obj.get("ctx_generation", -1)))
              ow_opt = all_owners.get(ok)
              if ow_opt is None:
                _flag_all_cross()
                continue
              _check_full_owner(ok, owner_obj, ow_opt)
              if ok in c_task_starts:
                ow_opt["cross_owner_or_gen_obligation"] = True
              else:
                c_task_starts[ok] = edge
            elif stage == "task_abort":
              owner_obj = ev.get("owner") or {}
              ok = (_int0(owner_obj.get("ctx_slot", -1)), _int0(owner_obj.get("ctx_generation", -1)))
              ow_opt = all_owners.get(ok)
              if ow_opt is None:
                _flag_all_cross()
                continue
              _check_full_owner(ok, owner_obj, ow_opt)
              if ok not in g1_by_key or ok in c_task_aborts:
                ow_opt["cross_owner_or_gen_obligation"] = True
              elif _int0(ev.get("status", -1)) != 3 or _int0(ev.get("first_fault_ref", -1)) != 0:
                ow_opt["cross_owner_or_gen_obligation"] = True
              else:
                c_task_aborts[ok] = edge
            elif stage == "task_finish":
              owner_obj = ev.get("owner") or {}
              ok = (_int0(owner_obj.get("ctx_slot", -1)), _int0(owner_obj.get("ctx_generation", -1)))
              ow_opt = all_owners.get(ok)
              if ow_opt is None:
                _flag_all_cross()
                continue
              _check_full_owner(ok, owner_obj, ow_opt)
              if ok in c_task_finishes:
                ow_opt["cross_owner_or_gen_obligation"] = True
              else:
                c_task_finishes[ok] = (
                  edge,
                  _int0(ev.get("status", -1)),
                  _int0(ev.get("local_reclaimed", 0)),
                  _int0(ev.get("w4_closed", 0)),
                )
            elif stage == "task_clear":
              owner_obj = ev.get("owner") or {}
              ok = (_int0(owner_obj.get("ctx_slot", -1)), _int0(owner_obj.get("ctx_generation", -1)))
              ow_opt = all_owners.get(ok)
              if ow_opt is None:
                _flag_all_cross()
                continue
              _check_full_owner(ok, owner_obj, ow_opt)
              if ok in c_task_clears:
                ow_opt["cross_owner_or_gen_obligation"] = True
              else:
                c_task_clears[ok] = edge
            elif stage == "retired":
              ok = (_int0(ev.get("ctx_slot", -1)), _int0(ev.get("ctx_generation", -1)))
              ow_opt = all_owners.get(ok)
              if ow_opt is None:
                _flag_all_cross()
                continue
              fg = _uint0(ev, "frame_generation", f"{label} closure.retired")
              if ok in admitted_fgen and fg != admitted_fgen[ok]:
                ow_opt["cross_owner_or_gen_obligation"] = True
              if ok in c_retired:
                ow_opt["cross_owner_or_gen_obligation"] = True
              else:
                c_retired[ok] = (edge, fg)
            elif stage == "alloc":
              ok = (_int0(ev.get("ctx_slot", -1)), _int0(ev.get("ctx_generation", -1)))
              ow_opt = all_owners.get(ok)
              if ow_opt is None:
                _flag_all_cross()
                continue
              fg = _uint0(ev, "frame_generation", f"{label} closure.alloc")
              slot = _uint0(ev, "logical_slot", f"{label} closure.alloc")
              inc = _uint0(ev, "incarnation", f"{label} closure.alloc")
              kind = _uint0(ev, "kind", f"{label} closure.alloc")
              mk = (
                _uint0(ev, "move_key", f"{label} closure.alloc") if ev.get("move_key") is not None else -1
              )
              if (
                _int0(ev.get("tile_id", 0)) != 0
                or _int0(ev.get("scope", -1)) != 0
                or _int0(ev.get("producer", -1)) != _CU_ACTION_PRODUCER
                or (ok in admitted_fgen and fg != admitted_fgen[ok])
              ):
                ow_opt["cross_owner_or_gen_obligation"] = True
              ckey = (ok[0], ok[1], slot, inc)
              if inc < 1 or ckey in c_allocs:
                ow_opt["cross_owner_or_gen_obligation"] = True
              else:
                c_allocs[ckey] = (edge, kind, fg, mk)
            elif stage == "w6":
              ok = (_int0(ev.get("ctx_slot", -1)), _int0(ev.get("ctx_generation", -1)))
              if not _int0(ev.get("apply", 0)):
                c_refused_w6.append((edge, ok, _int0(ev.get("source_mask", 0))))
                continue
              ow_opt = all_owners.get(ok)
              if ow_opt is None:
                _flag_all_cross()
                continue
              fg = _uint0(ev, "frame_generation", f"{label} closure.w6")
              slot = _uint0(ev, "logical_slot", f"{label} closure.w6")
              inc = _uint0(ev, "incarnation", f"{label} closure.w6")
              st_i = _uint0(ev, "status", f"{label} closure.w6")
              err_c = _uint0(ev, "error_code", f"{label} closure.w6")
              mk_opt = _int0(ev["move_key"]) if ev.get("move_key") is not None else None
              if (
                _int0(ev.get("tile_id", 0)) != 0
                or _int0(ev.get("scope", -1)) != 0
                or _int0(ev.get("producer", -1)) != _CU_ACTION_PRODUCER
                or _int0(ev.get("source_mask", 0)) != 1
                or (ok in admitted_fgen and fg != admitted_fgen[ok])
              ):
                ow_opt["cross_owner_or_gen_obligation"] = True
              if st_i not in (1, 2) or err_c != (0 if st_i == 1 else 11):
                ow_opt["bad_terminal_state_count"] = int(ow_opt["bad_terminal_state_count"]) + 1
              ckey = (ok[0], ok[1], slot, inc)
              if ckey in c_stores:
                if c_stores[ckey][1] == 1:
                  ev_done_overwritten += 1
                ow_opt["cross_owner_or_gen_obligation"] = True
              else:
                c_stores[ckey] = (edge, st_i, err_c, mk_opt, fg)
            elif stage == "wait":
              ok = (_int0(ev.get("ctx_slot", -1)), _int0(ev.get("ctx_generation", -1)))
              ow_opt = all_owners.get(ok)
              if ow_opt is None:
                _flag_all_cross()
                continue
              fg = _uint0(ev, "frame_generation", f"{label} closure.wait")
              slot = _uint0(ev, "logical_slot", f"{label} closure.wait")
              inc = _uint0(ev, "incarnation", f"{label} closure.wait")
              park = _uint0(ev, "park", f"{label} closure.wait")
              wok = _uint0(ev, "ok", f"{label} closure.wait")
              wfail = _uint0(ev, "fail", f"{label} closure.wait")
              if (
                _int0(ev.get("tile_id", 0)) != 0
                or _int0(ev.get("scope", -1)) != 0
                or (ok in admitted_fgen and fg != admitted_fgen[ok])
                or park not in (0, 1)
                or wok not in (0, 1)
                or wfail != 0
              ):
                ow_opt["bad_wait_state_count"] = int(ow_opt["bad_wait_state_count"]) + 1
              ckey = (ok[0], ok[1], slot, inc)
              if ckey in c_waits:
                ow_opt["cross_owner_or_gen_obligation"] = True
              else:
                c_waits[ckey] = (edge, park, wok, wfail, fg)
            elif stage == "wait_release":
              ok = (_int0(ev.get("ctx_slot", -1)), _int0(ev.get("ctx_generation", -1)))
              ow_opt = all_owners.get(ok)
              if ow_opt is None:
                _flag_all_cross()
                continue
              fg = _uint0(ev, "frame_generation", f"{label} closure.wait_release")
              slot = _uint0(ev, "logical_slot", f"{label} closure.wait_release")
              inc = _uint0(ev, "incarnation", f"{label} closure.wait_release")
              wok = _uint0(ev, "ok", f"{label} closure.wait_release")
              if (
                _int0(ev.get("tile_id", 0)) != 0
                or _int0(ev.get("scope", -1)) != 0
                or (ok in admitted_fgen and fg != admitted_fgen[ok])
                or wok not in (0, 1)
              ):
                ow_opt["bad_wait_state_count"] = int(ow_opt["bad_wait_state_count"]) + 1
              ckey = (ok[0], ok[1], slot, inc)
              if ckey in c_wrels:
                ow_opt["cross_owner_or_gen_obligation"] = True
              else:
                c_wrels[ckey] = (edge, wok, fg)
  except (OSError, ValueError) as exc:
    raise CancelCheckError("INCOMPLETE", f"{label}: unreadable edges.jsonl: {exc}") from exc

  if return_ctx is not None and not saw_edges_header:
    raise CancelCheckError("input_error", f"{label}: edges.jsonl missing cn_cu_edges/v1 header")
  if require_trailer and not saw_edges_trailer:
    raise CancelCheckError("INCOMPLETE", f"{label}: edges.jsonl missing end trailer: {edges_path.name}")

  eff_instances = instances if instances is not None else (edges_max_inst + 1 if edges_max_inst > 0 else 1)
  expect_closure = eff_instances >= 2 or has_closure
  if expect_closure and not has_closure:
    raise CancelCheckError("FAIL", f"{label}: N={eff_instances} edges.jsonl missing closure stream")

  # 4. Parse `probe/mfe_w6.jsonl` (REQUIRED on N1..4 when require_mfe_w6 or file present).
  m_allocs: dict[CompactTxnKey, tuple[int, int]] = {}  # k -> (edge, txn_id)
  m_stores: dict[CompactTxnKey, tuple[int, int, int]] = {}  # k -> (edge, w6_state, txn_id)
  m_refused_stores: list[tuple[int, tuple[int, int], int]] = []
  m_parks: dict[CompactTxnKey, int] = {}  # k -> edge
  m_wrels: dict[CompactTxnKey, tuple[int, int]] = {}  # k -> (edge, w6_state)
  has_mfe_w6 = False
  if w6_p.is_file():
    has_mfe_w6 = True
    w6_trailer = False
    w6_header_inst: int | None = None
    try:
      with w6_p.open("r", encoding="utf-8") as wfh:
        for raw_line in wfh:
          line = raw_line.strip()
          if not line:
            continue
          wrow = json.loads(line)
          if not isinstance(wrow, dict):
            raise CancelCheckError("FAIL", f"{label}: malformed mfe_w6.jsonl row")
          if "schema" in wrow:
            if wrow.get("schema") != "cn_cu_v4_mfe_w6/v1":
              raise CancelCheckError("FAIL", f"{label}: unexpected mfe_w6 schema {wrow.get('schema')!r}")
            if _is_int(wrow.get("instances")):
              w6_header_inst = int(wrow["instances"])
            continue
          if wrow.get("event") == "end" or wrow.get("complete") is True:
            if wrow.get("overflow") is True:
              raise CancelCheckError("INCOMPLETE", f"{label}: mfe_w6.jsonl overflowed")
            w6_trailer = True
            continue
          ek = wrow.get("event_kind")
          if ek not in ("terminal_alloc", "terminal_store", "wait_park", "wait_release"):
            continue
          edge = _uint0(wrow, "edge", f"{label} mfe_w6.{ek}")
          wowner = wrow.get("owner") or {}
          ok = (_int0(wowner.get("ctx_slot", -1)), _int0(wowner.get("ctx_generation", -1)))
          if ek == "terminal_store" and _int0(wrow.get("selector", -1)) == 2:
            m_refused_stores.append((edge, ok, _int0(wrow.get("w6_state", -1))))
            continue
          ow_opt = all_owners.get(ok)
          if ow_opt is None:
            _flag_all_cross()
            continue
          _check_full_owner(ok, wowner, ow_opt)
          slot, inc = _decode_terminal_id(wrow.get("terminal_id"), f"{label} mfe_w6.{ek}")
          ckey = (ok[0], ok[1], slot, inc)
          if ek == "terminal_alloc":
            w6_st = _int0(wrow.get("w6_state", -1))
            txn_i = _uint0(wrow, "txn_id", f"{label} mfe_w6.terminal_alloc")
            if w6_st != 0 or inc < 1 or ckey in m_allocs:
              ow_opt["cross_owner_or_gen_obligation"] = True
            else:
              m_allocs[ckey] = (edge, txn_i)
          elif ek == "terminal_store":
            sel = _int0(wrow.get("selector", -1))
            w6_st = _int0(wrow.get("w6_state", -1))
            txn_i = _uint0(wrow, "txn_id", f"{label} mfe_w6.terminal_store")
            if sel != 1 or w6_st not in (1, 2):
              ow_opt["bad_terminal_state_count"] = int(ow_opt["bad_terminal_state_count"]) + 1
              continue
            if ckey in m_stores:
              if m_stores[ckey][1] == 1:
                ev_done_overwritten += 1
              ow_opt["cross_owner_or_gen_obligation"] = True
            else:
              m_stores[ckey] = (edge, w6_st, txn_i)
          elif ek == "wait_park":
            wev = wrow.get("wait_event")
            if wev is not None and _decode_terminal_id(wev, f"{label} mfe_w6.wait_park") != (slot, inc):
              ow_opt["bad_wait_state_count"] = int(ow_opt["bad_wait_state_count"]) + 1
            if ckey in m_parks:
              ow_opt["cross_owner_or_gen_obligation"] = True
            else:
              m_parks[ckey] = edge
          elif ek == "wait_release":
            wev = wrow.get("wait_event")
            if wev is None or _decode_terminal_id(wev, f"{label} mfe_w6.wait_release") != (slot, inc):
              ow_opt["bad_wait_state_count"] = int(ow_opt["bad_wait_state_count"]) + 1
            # R02 critical fix: read ACTUAL `w6_state` (never nonexistent `wait_ok`).
            if "w6_state" not in wrow:
              ow_opt["bad_wait_state_count"] = int(ow_opt["bad_wait_state_count"]) + 1
              continue
            w6_st = _int0(wrow["w6_state"], f"{label} mfe_w6.wait_release.w6_state")
            if w6_st not in (0, 1):
              ow_opt["bad_wait_state_count"] = int(ow_opt["bad_wait_state_count"]) + 1
              continue
            if ckey in m_wrels:
              ow_opt["cross_owner_or_gen_obligation"] = True
            else:
              m_wrels[ckey] = (edge, w6_st)
    except (OSError, ValueError) as exc:
      raise CancelCheckError("INCOMPLETE", f"{label}: unreadable mfe_w6.jsonl: {exc}") from exc

    if require_trailer and not w6_trailer:
      raise CancelCheckError("INCOMPLETE", f"{label}: mfe_w6.jsonl missing end trailer: {w6_p.name}")
    if instances is not None and w6_header_inst is not None and w6_header_inst != instances:
      raise CancelCheckError(
        "FAIL", f"{label}: mfe_w6.jsonl instances={w6_header_inst} != expected {instances}"
      )
    if instances is None and w6_header_inst is not None and w6_header_inst >= 2 and not has_closure:
      raise CancelCheckError("FAIL", f"{label}: N={w6_header_inst} edges.jsonl missing closure stream")
  elif require_mfe_w6:
    if return_ctx is not None and return_ctx.verifier.first_error is not None:
      raise CancelCheckError("FAIL", f"{label}: {return_ctx.verifier.first_error}")
    raise CancelCheckError("INCOMPLETE", f"{label}: missing required probe/mfe_w6.jsonl: {w6_p}")

  # 5. Parse `probe/uce_issue.jsonl` `CN_WAIT` (CSR 0x7d1) issues when not already streamed above.
  if return_ctx is None:
    if uce_p.is_file():
      has_uce_issue = True
      uce_trailer = False
      try:
        with uce_p.open("r", encoding="utf-8") as ufh:
          for raw_line in ufh:
            line = raw_line.strip()
            if not line:
              continue
            urow = json.loads(line)
            if not isinstance(urow, dict):
              raise CancelCheckError("FAIL", f"{label}: malformed uce_issue.jsonl row")
            if urow.get("event") == "end" or urow.get("complete") is True:
              if urow.get("overflow") is True:
                raise CancelCheckError("INCOMPLETE", f"{label}: uce_issue.jsonl overflowed")
              uce_trailer = True
              continue
            _record_uce_cn_wait(urow)
      except (OSError, ValueError) as exc:
        raise CancelCheckError("INCOMPLETE", f"{label}: unreadable uce_issue.jsonl: {exc}") from exc
      if require_trailer and not uce_trailer:
        raise CancelCheckError("INCOMPLETE", f"{label}: uce_issue.jsonl missing end trailer: {uce_p.name}")
    elif require_uce_issue:
      raise CancelCheckError("INCOMPLETE", f"{label}: missing required probe/uce_issue.jsonl: {uce_p}")

  # 6. Reconcile N>=2 `closure` task lifecycle (`task_abort`/`start`/`retired`/`finish`/`clear`)
  #    and determine authoritative per-owner Gen-1 freeze edge.
  freeze_by_owner: dict[tuple[int, int], int] = {}
  for ok in g1_by_key:
    cw = eff_cancel_wire.get(ok)
    if expect_closure:
      ab = c_task_aborts.get(ok)
      if ab is None:
        g1_by_key[ok]["missing_abort_count"] = int(g1_by_key[ok]["missing_abort_count"]) + 1
        if cw is not None:
          freeze_by_owner[ok] = cw + 1
      else:
        if cw is not None and not (cw <= ab <= cw + 1):
          g1_by_key[ok]["cross_owner_or_gen_obligation"] = True
        freeze_by_owner[ok] = ab
    elif cw is not None:
      freeze_by_owner[ok] = cw + 1

  if expect_closure:
    for ok, ow in all_owners.items():
      if (
        ok not in c_task_starts
        or ok not in c_retired
        or ok not in c_task_finishes
        or ok not in c_task_clears
      ):
        ow["cross_owner_or_gen_obligation"] = True
        continue
      _, f_st, f_rec, f_w4 = c_task_finishes[ok]
      exp_f_st = 3 if ok in g1_by_key else 0
      if f_st != exp_f_st or f_rec != 1 or f_w4 != 1:
        ow["cross_owner_or_gen_obligation"] = True

  # 7. Bidirectional cross-stream equality for allocations & terminal stores!
  # 7a. `edges.transport` <-> `closure.alloc` (on N>=2)
  if expect_closure:
    for ckey in set(t_allocs) | set(c_allocs):
      ow_opt = all_owners.get((ckey[0], ckey[1]))
      if ckey not in t_allocs or ckey not in c_allocs:
        if ow_opt is not None:
          ow_opt["terminal_mismatch_count"] = int(ow_opt["terminal_mismatch_count"]) + 1
        else:
          _flag_all_cross()
        continue
      te, tstage, tfg, tmk = t_allocs[ckey]
      ce, ckind, cfg, cmk = c_allocs[ckey]
      if te != ce or tfg != cfg or tmk != cmk or ckind != _ACTION_STAGE_KIND[tstage]:
        if ow_opt is not None:
          ow_opt["terminal_mismatch_count"] = int(ow_opt["terminal_mismatch_count"]) + 1

    # 7b. `edges.terminal` <-> `closure.w6(apply=1)` (on N>=2) — kills `bad_terminal_copy`!
    for ckey in set(t_stores) | set(c_stores):
      ow_opt = all_owners.get((ckey[0], ckey[1]))
      if ckey not in t_stores or ckey not in c_stores:
        if ow_opt is not None:
          ow_opt["terminal_mismatch_count"] = int(ow_opt["terminal_mismatch_count"]) + 1
        else:
          _flag_all_cross()
        continue
      te, tst = t_stores[ckey]
      ce, cst, _, cmk_opt, _ = c_stores[ckey]
      exp_mk_c: int | None = t_allocs[ckey][3] if ckey in t_allocs else None
      if te != ce or tst != cst or (exp_mk_c is not None and cmk_opt is not None and cmk_opt != exp_mk_c):
        if ow_opt is not None:
          ow_opt["terminal_mismatch_count"] = int(ow_opt["terminal_mismatch_count"]) + 1

  # 7c. `edges.transport` <-> `mfe_w6.terminal_alloc` & `edges.terminal` <-> `mfe_w6.terminal_store(sel=1)`.
  if has_mfe_w6:
    for ckey in set(t_allocs) | set(m_allocs):
      ow_opt = all_owners.get((ckey[0], ckey[1]))
      if ckey not in t_allocs or ckey not in m_allocs:
        if ow_opt is not None:
          ow_opt["terminal_mismatch_count"] = int(ow_opt["terminal_mismatch_count"]) + 1
        else:
          _flag_all_cross()
        continue
      te, _, _, tmk = t_allocs[ckey]
      me, mmk = m_allocs[ckey]
      if te != me or (tmk >= 0 and mmk != tmk):
        if ow_opt is not None:
          ow_opt["terminal_mismatch_count"] = int(ow_opt["terminal_mismatch_count"]) + 1

    for ckey in set(t_stores) | set(m_stores):
      ow_opt = all_owners.get((ckey[0], ckey[1]))
      if ckey not in t_stores or ckey not in m_stores:
        if ow_opt is not None:
          ow_opt["terminal_mismatch_count"] = int(ow_opt["terminal_mismatch_count"]) + 1
        else:
          _flag_all_cross()
        continue
      te, tst = t_stores[ckey]
      me, mst, mmk = m_stores[ckey]
      exp_mk_m: int | None = t_allocs[ckey][3] if ckey in t_allocs else None
      if te != me or tst != mst or (exp_mk_m is not None and exp_mk_m >= 0 and mmk != exp_mk_m):
        if ow_opt is not None:
          ow_opt["terminal_mismatch_count"] = int(ow_opt["terminal_mismatch_count"]) + 1

  # 8. Per-transaction accounting, freeze boundary, terminal state, incarnation/move_key, and MARK.
  g1_moves: list[int] = []
  g2_moves: list[int] = []
  # Check store without matching alloc (wrong owner/slot/frame/incarnation — kills `bad_inc`!).
  for ckey in t_stores:
    if ckey not in t_allocs:
      ow_opt = all_owners.get((ckey[0], ckey[1]))
      if ow_opt is not None:
        ow_opt["cross_owner_or_gen_obligation"] = True
      else:
        _flag_all_cross()

  # Check incarnation progression 1, 2, ... per (ctx_slot, logical_slot) & monotonic move_key!
  last_slot_state: dict[tuple[int, int], tuple[int, int]] = {}  # (ctx, slot) -> (inc, settle_edge)
  prev_edge_mk: tuple[int, int] | None = None
  for ckey, (ae, _, _, mk) in sorted(t_allocs.items(), key=lambda item: (item[1][0], item[1][3], item[0])):
    ok = (ckey[0], ckey[1])
    ow = all_owners[ok]
    ow["accepted"] = int(ow["accepted"]) + 1
    ow["outstanding"] = int(ow["outstanding"]) + 1
    ow["first_edge"] = min(int(ow["first_edge"]), ae)
    ow["last_edge"] = max(int(ow["last_edge"]), ae)

    if ok in g1_by_key:
      fz = freeze_by_owner.get(ok)
      if fz is not None and ae >= fz:
        ow["accept_after_freeze"] = True
      if not (g1_lo <= ae <= g1_hi):
        ow["cross_owner_or_gen_obligation"] = True
      if mk >= 0:
        g1_moves.append(mk)
    else:
      if not (g2_lo <= ae <= g2_hi):
        ow["cross_owner_or_gen_obligation"] = True
      if mk >= 0:
        g2_moves.append(mk)

    if mk >= 0:
      if prev_edge_mk is not None and (ae < prev_edge_mk[0] or mk <= prev_edge_mk[1]):
        ow["cross_owner_or_gen_obligation"] = True
      prev_edge_mk = (ae, mk)

    # Check incarnation monotonicity & non-overlap per (ctx_slot, logical_slot).
    sk = (ckey[0], ckey[2])
    prior = last_slot_state.get(sk)
    exp_inc = (prior[0] + 1) if prior is not None else 1
    if ckey[3] != exp_inc or (prior is not None and ae < prior[1]):
      ow["cross_owner_or_gen_obligation"] = True
    settle_e = t_stores[ckey][0] if ckey in t_stores else mark_ack_edge
    last_slot_state[sk] = (ckey[3], settle_e)

  # Account every stored transaction against freeze boundary.
  any_stored_keys: set[CompactTxnKey] = set(t_stores) | set(c_stores) | set(m_stores)
  g1_unclosed: list[CompactTxnKey] = []
  txn_final_kind: dict[CompactTxnKey, str] = {}  # "done" | "error" | "mark_reset"
  for ckey, (ae, _, _, _) in t_allocs.items():
    ok = (ckey[0], ckey[1])
    ow = all_owners[ok]
    st_rec = t_stores.get(ckey)
    if st_rec is None:
      if ok in g1_by_key and ckey not in any_stored_keys:
        g1_unclosed.append(ckey)
      # Missing only from `edges.terminal` (present in closure/mfe_w6) stays in `outstanding > 0`
      # alongside `terminal_mismatch_count > 0`, never misattributed to MARK_EVENTS.
      continue
    se, st_i = st_rec
    ow["last_edge"] = max(int(ow["last_edge"]), se)
    if se <= ae:
      ow["cross_owner_or_gen_obligation"] = True
    if ok in g1_by_key:
      if not (g1_lo <= se <= g1_hi):
        ow["cross_owner_or_gen_obligation"] = True
      fz = freeze_by_owner.get(ok)
      if fz is not None:
        exp_st = 1 if se < fz else 2
        if st_i != exp_st:
          # Kills `error_to_done` (store >= freeze claiming done) and `done_to_error`!
          ow["bad_terminal_state_count"] = int(ow["bad_terminal_state_count"]) + 1
    else:
      if not (g2_lo <= se <= g2_hi):
        ow["cross_owner_or_gen_obligation"] = True
      if st_i != 1:
        ow["bad_terminal_state_count"] = int(ow["bad_terminal_state_count"]) + 1

    if st_i == 1:
      ow["completed"] = int(ow["completed"]) + 1
      txn_final_kind[ckey] = "done"
    else:
      ow["confirmed_cancelled"] = int(ow["confirmed_cancelled"]) + 1
      txn_final_kind[ckey] = "error"
    ow["outstanding"] = int(ow["outstanding"]) - 1

  # Reconcile Gen-1 unstored allocs against MARK_EVENTS (`EV_PENDING -> EV_RESET`)!
  reconstructed_mark_pending = len(g1_unclosed)
  has_stream_fault = any(
    ow["terminal_mismatch_count"] or ow["cross_owner_or_gen_obligation"] for ow in all_owners.values()
  )
  if mark_wire_pending is not None and reconstructed_mark_pending == mark_wire_pending:
    for ckey in g1_unclosed:
      ok = (ckey[0], ckey[1])
      ow = all_owners[ok]
      ow["marked_reset"] = int(ow["marked_reset"]) + 1
      ow["confirmed_cancelled"] = int(ow["confirmed_cancelled"]) + 1
      ow["outstanding"] = int(ow["outstanding"]) - 1
      txn_final_kind[ckey] = "mark_reset"
  elif (
    mark_wire_pending is not None
    and reconstructed_mark_pending != mark_wire_pending
    and not has_stream_fault
  ):
    raise CancelCheckError(
      "FAIL",
      f"{label}: MARK_EVENTS pending_to_reset={mark_wire_pending} != "
      f"reconstructed pending allocs={reconstructed_mark_pending}",
    )

  # 9. Cross-stream WAIT verification (`mfe_w6`, `closure`, and `uce_issue`).
  if expect_closure and has_mfe_w6:
    # 9a. `closure.wait(park=1)` <-> `mfe_w6.wait_park`
    c_parked = {k: v[0] for k, v in c_waits.items() if v[1] == 1}
    for ckey in set(c_parked) | set(m_parks):
      ow_opt = all_owners.get((ckey[0], ckey[1]))
      if ckey not in c_parked or ckey not in m_parks or c_parked[ckey] != m_parks[ckey]:
        if ow_opt is not None:
          ow_opt["bad_wait_state_count"] = int(ow_opt["bad_wait_state_count"]) + 1
        else:
          _flag_all_cross()

    # 9b. `closure.wait_release` (`ok`) <-> `mfe_w6.wait_release` (`w6_state`)
    for ckey in set(c_wrels) | set(m_wrels):
      ow_opt = all_owners.get((ckey[0], ckey[1]))
      if ckey not in c_wrels or ckey not in m_wrels:
        if ow_opt is not None:
          ow_opt["missing_wait_count"] = int(ow_opt["missing_wait_count"]) + 1
        else:
          _flag_all_cross()
        continue
      ce, cok, _ = c_wrels[ckey]
      me, mw6 = m_wrels[ckey]
      if ce != me or cok != mw6:
        if ow_opt is not None:
          ow_opt["bad_wait_state_count"] = int(ow_opt["bad_wait_state_count"]) + 1

    # Every `closure.wait` must have a matching `closure.wait_release`.
    for ckey in c_waits:
      if ckey not in c_wrels:
        ow_opt = all_owners.get((ckey[0], ckey[1]))
        if ow_opt is not None:
          ow_opt["missing_wait_count"] = int(ow_opt["missing_wait_count"]) + 1

  # Effective unified park / release maps (prefer mfe_w6 when present, fallback to closure).
  eff_parks: dict[CompactTxnKey, int] = (
    dict(m_parks) if has_mfe_w6 else {k: v[0] for k, v in c_waits.items() if v[1] == 1}
  )
  eff_wrels: dict[CompactTxnKey, tuple[int, int]] = (
    dict(m_wrels) if has_mfe_w6 else {k: (v[0], v[1]) for k, v in c_wrels.items()}
  )

  # Check every park & release belongs to a known alloc and obeys exact WAIT timing & result semantics.
  done_waits = 0
  cancel_parked_waits = 0
  for ckey, pe in eff_parks.items():
    ow_opt = all_owners.get((ckey[0], ckey[1]))
    if ckey not in t_allocs:
      if ow_opt is not None:
        ow_opt["cross_owner_or_gen_obligation"] = True
      continue
    ae = t_allocs[ckey][0]
    ok = (ckey[0], ckey[1])
    ow = all_owners[ok]
    if pe <= ae:
      ow["bad_wait_state_count"] = int(ow["bad_wait_state_count"]) + 1
    if ok in g1_by_key:
      fz = freeze_by_owner.get(ok)
      if fz is not None and pe >= fz:
        ow["bad_wait_state_count"] = int(ow["bad_wait_state_count"]) + 1
    if ckey not in eff_wrels:
      # Parked WAIT missing its release (both done AND cancelled parked WAIT MUST release!).
      ow["missing_wait_count"] = int(ow["missing_wait_count"]) + 1

  for ckey, (re, w6_st) in eff_wrels.items():
    ow_opt = all_owners.get((ckey[0], ckey[1]))
    if ckey not in t_allocs:
      if ow_opt is not None:
        ow_opt["cross_owner_or_gen_obligation"] = True
      continue
    ok = (ckey[0], ckey[1])
    ow = all_owners[ok]
    final_k = txn_final_kind.get(ckey)
    pe_opt = eff_parks.get(ckey)
    if final_k == "done":
      se = t_stores[ckey][0]
      if w6_st != 1:
        ow["bad_wait_state_count"] = int(ow["bad_wait_state_count"]) + 1
      if pe_opt is not None:
        if not (pe_opt < se and re == se):
          ow["bad_wait_state_count"] = int(ow["bad_wait_state_count"]) + 1
      else:
        if re < se:
          ow["bad_wait_state_count"] = int(ow["bad_wait_state_count"]) + 1
        if ok in g1_by_key:
          fz = freeze_by_owner.get(ok)
          if fz is not None and re >= fz:
            ow["bad_wait_state_count"] = int(ow["bad_wait_state_count"]) + 1
        elif re > g2_hi:
          ow["bad_wait_state_count"] = int(ow["bad_wait_state_count"]) + 1
      done_waits += 1
    elif final_k in ("error", "mark_reset"):
      if w6_st == 1:
        ow["false_wake_count"] = int(ow["false_wake_count"]) + 1
      elif w6_st != 0:
        ow["bad_wait_state_count"] = int(ow["bad_wait_state_count"]) + 1
      # A cancelled/MARK-reset event may only emit wait_release if a WAIT was parked before freeze,
      # and its void release MUST happen at/after freeze and before/at DRAIN (or MARK for mark_reset).
      if pe_opt is None:
        ow["bad_wait_state_count"] = int(ow["bad_wait_state_count"]) + 1
      fz = freeze_by_owner.get(ok)
      rel_hi = g1_hi if final_k == "error" else mark_ack_edge
      if fz is not None and not (fz <= re <= rel_hi):
        ow["bad_wait_state_count"] = int(ow["bad_wait_state_count"]) + 1
      cancel_parked_waits += 1
    else:
      # Release for an unclosed transaction that wasn't MARK-reset.
      if w6_st == 1:
        ow["false_wake_count"] = int(ow["false_wake_count"]) + 1
      else:
        ow["bad_wait_state_count"] = int(ow["bad_wait_state_count"]) + 1

  # Every Gen-2 transaction (un-cancelled!) MUST be consumed by a `wait_release` (kills `drop_wait`!).
  if has_mfe_w6 or expect_closure:
    for ckey in t_allocs:
      ok = (ckey[0], ckey[1])
      if ok in g2_by_key and ckey not in eff_wrels:
        all_owners[ok]["missing_wait_count"] = int(all_owners[ok]["missing_wait_count"]) + 1

  # 9c. Cross-check `uce_issue.jsonl` `CN_WAIT` issues against `eff_wrels` & `eff_parks`!
  if has_uce_issue and (has_mfe_w6 or expect_closure):
    rel_count_by_owner: dict[tuple[int, int], int] = dict.fromkeys(all_owners, 0)
    rel_edges_by_slot: dict[tuple[int, int, int], list[int]] = {}
    park_edges_by_slot: dict[tuple[int, int, int], set[int]] = {}
    for ckey, (re, _) in eff_wrels.items():
      ok = (ckey[0], ckey[1])
      if ok in rel_count_by_owner:
        rel_count_by_owner[ok] += 1
        rel_edges_by_slot.setdefault((ckey[0], ckey[1], ckey[2]), []).append(re)
    for ckey, pe in eff_parks.items():
      park_edges_by_slot.setdefault((ckey[0], ckey[1], ckey[2]), set()).add(pe)

    for ok, u_cnt in uce_wait_counts_by_owner.items():
      if rel_count_by_owner.get(ok, 0) != u_cnt:
        all_owners[ok]["missing_wait_count"] = int(all_owners[ok]["missing_wait_count"]) + abs(
          u_cnt - rel_count_by_owner.get(ok, 0)
        )
    # Exact per-slot edge binding for `csrrwi` owners (covers ALL N1..4 real captures!).
    all_slot_keys = set(uce_wait_imm_by_slot) | set(rel_edges_by_slot)
    for sk3 in all_slot_keys:
      ok = (sk3[0], sk3[1])
      if ok in uce_has_reg_wait or ok not in all_owners:
        continue
      ies = sorted(uce_wait_imm_by_slot.get(sk3, ()))
      res = sorted(rel_edges_by_slot.get(sk3, ()))
      pes = park_edges_by_slot.get(sk3, set())
      if len(ies) != len(res):
        all_owners[ok]["missing_wait_count"] = int(all_owners[ok]["missing_wait_count"]) + abs(
          len(ies) - len(res)
        )
        continue
      for ie, re in zip(ies, res, strict=True):
        if ie > re or (ie < re and ie not in pes):
          all_owners[ok]["bad_wait_state_count"] = int(all_owners[ok]["bad_wait_state_count"]) + 1

  # 10. Cross-check refused late-echo wire `EVENT_NOTIFY` observations when `inject_edge` is known.
  if inject_edge is not None:
    if has_mfe_w6:
      ref_m_ok = [r for r in m_refused_stores if r[0] >= inject_edge and r[1] in g1_by_key]
      if not ref_m_ok:
        raise CancelCheckError(
          "FAIL",
          f"{label}: mfe_w6.jsonl missing refused wire EVENT_NOTIFY (selector=2) "
          f"for Gen-1 after {inject_edge}",
        )
    if expect_closure:
      ref_c_ok = [r for r in c_refused_w6 if r[0] >= inject_edge and r[1] in g1_by_key and r[2] == 2]
      if not ref_c_ok:
        raise CancelCheckError(
          "FAIL",
          f"{label}: edges.jsonl closure missing refused wire w6 (apply=0, source_mask=2) "
          f"after {inject_edge}",
        )

  move_keys: dict[str, int | None] = {
    "gen1_max": max(g1_moves) if g1_moves else None,
    "gen2_min": min(g2_moves) if g2_moves else None,
  }
  return ReconciledCancelStats(
    gen1_owners=list(g1_by_key.values()),
    gen2_owners=list(g2_by_key.values()),
    move_keys=move_keys,
    ev_done_overwritten=ev_done_overwritten,
    reconstructed_mark_pending=reconstructed_mark_pending,
    wait_summary={
      "total_releases": len(eff_wrels),
      "done_waits": done_waits,
      "cancel_parked_waits": cancel_parked_waits,
      "parks": len(eff_parks),
      "uce_waits": sum(uce_wait_counts_by_owner.values()),
    },
    w1_summary={},
  )


def verify_report_owner_counts(
  raw_rep: Mapping[str, Any], stats: ReconciledCancelStats, *, label: str
) -> None:
  """Reconcile cached `report.json` per-owner counts after semantic checks pass."""
  for key_name, rec_list in (("gen1_owners", stats.gen1_owners), ("gen2_owners", stats.gen2_owners)):
    rep_rows = raw_rep.get(key_name)
    if not isinstance(rep_rows, list):
      raise CancelCheckError("FAIL", f"{label}: report.json missing {key_name}")
    rec_by_ok = {(int(r["ctx_slot"]), int(r["ctx_generation"])): r for r in rec_list}
    for rr in rep_rows:
      if not isinstance(rr, Mapping):
        raise CancelCheckError("FAIL", f"{label}: malformed report.json {key_name} row")
      ok = (
        _uint0(rr, "ctx_slot", f"{label} report.{key_name}"),
        _uint0(rr, "ctx_generation", f"{label} report.{key_name}"),
      )
      exp = rec_by_ok.get(ok)
      if exp is None:
        raise CancelCheckError("FAIL", f"{label}: report.json {key_name} unexpected owner {ok}")
      for fld in ("accepted", "completed", "confirmed_cancelled", "outstanding"):
        if fld in rr and _int0(rr[fld], f"{label} report.{key_name}.{fld}") != int(exp[fld]):
          raise CancelCheckError(
            "FAIL", f"{label}: report.json {key_name}[{ok}].{fld}={rr[fld]} != reconstructed {exp[fld]}"
          )


def _has_r02_semantic_failure(stats: ReconciledCancelStats) -> bool:
  if stats.ev_done_overwritten != 0:
    return True
  for ow in (*stats.gen1_owners, *stats.gen2_owners):
    if (
      ow.get("accept_after_freeze")
      or ow.get("cross_owner_or_gen_obligation")
      or int(ow.get("outstanding", 0)) != 0
      or int(ow.get("false_wake_count", 0)) != 0
      or int(ow.get("bad_wait_state_count", 0)) != 0
      or int(ow.get("missing_wait_count", 0)) != 0
      or int(ow.get("missing_abort_count", 0)) != 0
      or int(ow.get("bad_terminal_state_count", 0)) != 0
      or int(ow.get("terminal_mismatch_count", 0)) != 0
    ):
      return True
  return False


def verify_cancel_point_r02(
  cdir: Path,
  *,
  p_svc: Mapping[str, Any],
  label: str,
  pkg_dir: Path | None = None,
  slot_elf: Mapping[str, tuple[bytes, int]] | None = None,
  require_returns: bool | None = None,
) -> ReconciledCancelStats:
  """Full R02 + R05 offline verification for one cancel point (runs right after `verify_cancel_point_r01`).

  When `p_svc` carries the R01-authenticated scope returned by `verify_cancel_point_r01`, reuses its
  pre-loaded passive JSON objects and real compiled slot ELFs with zero duplicate disk reads and
  unconditionally enforces full R05 instruction-return lockstep across `uce_issue`, `edges`,
  `w4_payload`, `stall_and_am`, `retirements`, and optional `rvv_falu_uop`. Direct callers supplying
  a plain `dict` without `pkg_dir`/`slot_elf` keep bounded R02-only synthetic tests independently
  testable unless `require_returns=True`.
  """
  scope: _AuthenticatedCancelScope | None = None
  if isinstance(p_svc, _AuthenticatedCancelServices):
    scope = p_svc._r01_scope
    if scope.cdir != cdir.resolve():
      raise CancelCheckError(
        "input_error", f"{label}: R01 authenticated scope dir {scope.cdir} != {cdir.resolve()}"
      )

  instances = _uint0(p_svc, "instances", f"{label} services.json")
  if scope is not None and instances != scope.contract.instances:
    raise CancelCheckError(
      "FAIL", f"{label}: services.json instances={instances} != R01 contract {scope.contract.instances}"
    )
  cancel_point = str(p_svc.get("cancel_point") or "")
  pb_obj: Mapping[str, Any] = (
    scope.p_bnd if scope is not None else _read_json_strict(cdir / "passive/boundary.json")
  )
  p_man: Mapping[str, Any] = (
    scope.p_man if scope is not None else _read_json_strict(cdir / "passive/manifest.json")
  )

  bnd = reconstruct_cancel_boundary_from_dict(
    pb_obj,
    admissions=p_man.get("admissions") or (),
    window_edges=p_svc["window_edges"],
    reset_phases=p_svc["reset_phases"],
    late_echoes=p_svc["late_echoes"],
    cancel_reuse_anchors=p_svc["cancel_reuse_anchors"],
    w1_conservation=p_svc["w1_conservation"],
    label=label,
  )

  w1_summary = verify_w1_budget_stream(
    cdir / "passive/probe/w1_budget.jsonl",
    instances=instances,
    window_edges=p_svc["window_edges"],
    w1_conservation=p_svc["w1_conservation"],
    cancel_point=cancel_point,
    label=label,
  )

  run_returns = (
    (scope is not None) or (slot_elf is not None) or (pkg_dir is not None) or bool(require_returns)
  )
  return_ctx: _CancelReturnStreamContext | None = None
  streams_req: dict[str, Any] | None = None
  probe_req_incomplete: CaptureError | None = None
  ret_owners: dict[tuple[int, int], Mapping[str, Any]] = {}
  ret_owners_lo32: dict[tuple[int, int], tuple[int, int]] = {}
  ret_owners_lo16: dict[tuple[int, int], tuple[int, int]] = {}
  ret_last_edge = 0
  ret_passive_run = ""

  if run_returns:
    if scope is None and slot_elf is None and pkg_dir is None:
      raise CancelCheckError(
        "input_error",
        f"{label}: R05 return verification requires R01-authenticated scope, slot_elf, or pkg_dir",
      )
    admissions = p_man.get("admissions")
    if not isinstance(admissions, list) or not admissions:
      raise CancelCheckError("INCOMPLETE", f"{label}: passive/manifest.json missing admissions")
    for adm in admissions:
      if not isinstance(adm, Mapping) or not isinstance(adm.get("owner"), Mapping):
        raise CancelCheckError("FAIL", f"{label}: malformed admission entry for R05 return check")
      ow = adm["owner"]
      pair = (_uint0(ow, "ctx_slot", label), _uint0(ow, "ctx_generation", label))
      ret_owners[pair] = adm

    g1_set = set(bnd.g1_accept_edge)
    g2_set = set(bnd.g2_accept_edge)
    slot_by_owner: dict[tuple[int, int], str] = {}
    if scope is not None:
      for pair in ret_owners:
        if pair in g1_set and pair[0] in scope.contract.g1_slots:
          slot_by_owner[pair] = scope.contract.g1_slots[pair[0]]
        elif pair in g2_set and pair[0] in scope.contract.g2_slots:
          slot_by_owner[pair] = scope.contract.g2_slots[pair[0]]
        else:
          raise CancelCheckError(
            "FAIL", f"{label}: cannot bind owner {pair} to R01 authenticated slot contract"
          )
    else:
      g1_slots_raw = p_man.get("g1_slots") or {}
      g2_slots_raw = p_man.get("g2_slots") or {}
      for pair in ret_owners:
        c_str = str(pair[0])
        if pair in g1_set and c_str in g1_slots_raw:
          slot_by_owner[pair] = str(g1_slots_raw[c_str])
        elif pair in g2_set and c_str in g2_slots_raw:
          slot_by_owner[pair] = str(g2_slots_raw[c_str])
        else:
          raise CancelCheckError("INCOMPLETE", f"{label}: cannot resolve executed slot for owner {pair}")

    eff_slot_elf: Mapping[str, tuple[bytes, int]]
    if slot_elf is not None:
      eff_slot_elf = slot_elf
    elif scope is not None:
      eff_slot_elf = scope.slot_elf
    else:
      assert pkg_dir is not None
      try:
        eff_slot_elf = {
          s: _extract_elf32_text_bytes(pkg_dir / s / "image.elf")
          for s in sorted(set(slot_by_owner.values()))
        }
      except CaptureError as exc:
        raise CancelCheckError(exc.verdict, f"{label}: {exc}") from exc

    if scope is not None:
      expected_run = scope.p_man_sha256
      ret_last_edge = scope.total_posedges
    else:
      expected_run = file_sha256(cdir / "passive/manifest.json")
      ret_last_edge = _uint0(p_svc["window_edges"], "total_posedges", f"{label} window_edges")

    try:
      ret_passive_run, streams_req = load_cancel_probe_request(
        cdir / "passive/probe", expected_run=expected_run
      )
    except CaptureError as exc:
      if exc.verdict == "INCOMPLETE":
        probe_req_incomplete = exc
      else:
        raise CancelCheckError(exc.verdict, f"{label}: {exc}") from exc

    if probe_req_incomplete is None and streams_req is not None:
      gen1_end = _uint0(p_svc["window_edges"], "gen1_end", f"{label} window_edges")
      g1_last_by_ok = {
        (_uint0(o, "ctx_slot", label), _uint0(o, "ctx_generation", label)): (
          _uint0(o, "last_edge", label) if "last_edge" in o else gen1_end
        )
        for o in p_svc["gen1_owners"]
      }
      cancelled_owners = {
        ok: (ce, max(gen1_end, g1_last_by_ok.get(ok, gen1_end)))
        for ok, ce in bnd.cancel_wire_by_owner.items()
      }
      try:
        ret_owners_lo32, ret_owners_lo16, expected_tk = build_owner_lookup(ret_owners)
      except CaptureError as exc:
        raise CancelCheckError(exc.verdict, f"{label}: {exc}") from exc
      verifier = UceReturnStreamVerifier(
        instances=instances,
        owners=ret_owners,
        slot_by_owner=slot_by_owner,
        slot_elf=eff_slot_elf,
        cancelled_owners=cancelled_owners,
      )
      return_ctx = _CancelReturnStreamContext(
        verifier=verifier,
        passive_run=ret_passive_run,
        uce_bounds=streams_req["uce_issue"],
        last_edge=ret_last_edge,
        owners=ret_owners,
        owners_lo32=ret_owners_lo32,
        owners_lo16=ret_owners_lo16,
        expected_tk=expected_tk,
      )

  stats = reconcile_cancel_w6_streams(
    cdir / "passive/edges.jsonl",
    p_svc["gen1_owners"],
    p_svc["gen2_owners"],
    p_svc["window_edges"],
    drain_ack_edge=bnd.drain_ack_edge,
    mark_ack_edge=bnd.mark_ack_edge,
    mark_wire_pending=bnd.mark_wire_pending,
    cancel_wire_by_owner=bnd.cancel_wire_by_owner,
    manifest_path=cdir / "passive/manifest.json",
    boundary_path=cdir / "passive/boundary.json",
    manifest_obj=p_man,
    boundary_obj=pb_obj,
    mfe_w6_path=cdir / "passive/probe/mfe_w6.jsonl",
    uce_issue_path=cdir / "passive/probe/uce_issue.jsonl",
    return_ctx=return_ctx,
    instances=instances,
    inject_edge=_uint0(p_svc["late_echoes"], "inject_edge", f"{label} late_echoes"),
    require_trailer=True,
    require_mfe_w6=True,
    require_uce_issue=True,
    require_freeze=True,
    label=label,
  )

  return_evidence: dict[str, Any] | None = None
  if probe_req_incomplete is not None:
    if _has_r02_semantic_failure(stats):
      raise CancelCheckError(
        "FAIL", f"{label}: R02 semantic failure precedes incomplete probe request ({probe_req_incomplete})"
      ) from probe_req_incomplete
    raise CancelCheckError("INCOMPLETE", f"{label}: {probe_req_incomplete}") from probe_req_incomplete

  if return_ctx is not None and streams_req is not None:
    try:
      return_evidence = verify_cancel_cross_streams(
        cdir / "passive",
        verifier=return_ctx.verifier,
        streams_req=streams_req,
        passive_run=ret_passive_run,
        instances=instances,
        last_edge=ret_last_edge,
        owners=ret_owners,
        owners_lo32=ret_owners_lo32,
        owners_lo16=ret_owners_lo16,
        check_cross_streams=True,
        read_edges=False,
      )
    except CaptureError as exc:
      if exc.verdict == "INCOMPLETE" and _has_r02_semantic_failure(stats):
        raise CancelCheckError(
          "FAIL", f"{label}: R02 semantic failure precedes incomplete return cross-stream ({exc})"
        ) from exc
      raise CancelCheckError(exc.verdict, f"{label}: {exc}") from exc

  return ReconciledCancelStats(
    gen1_owners=stats.gen1_owners,
    gen2_owners=stats.gen2_owners,
    move_keys=stats.move_keys,
    ev_done_overwritten=stats.ev_done_overwritten,
    reconstructed_mark_pending=stats.reconstructed_mark_pending,
    wait_summary=stats.wait_summary,
    w1_summary=w1_summary | {"reserves": bnd.bnd_w1_reserves, "releases": bnd.bnd_w1_releases},
    return_evidence=return_evidence,
  )
