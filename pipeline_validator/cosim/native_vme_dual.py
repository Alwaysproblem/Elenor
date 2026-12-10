"""Dual-Context native VME acceptance on the C2 oneTile (C043).

One sealed matmul_kblock image, one Loader-verified release, one RTL Tile: the CASE owns a
group schedule that dispatches the same verified kernel once per tile-local Context (ctx0,
ctx1, or both) with disjoint operand windows and outputs. The package's own sealed control
plane is parsed, hashed and role-checked unchanged (``check_vme_launch``); only the group
schedule -- which Context runs which role against which globals -- lives in this driver, and
every compiled role must still match the sealed role's Frame placement, tile-program text
and relocated launch descriptors before anything is admitted to the DUT.

Expectations come from the independent C047 oracle scenario (``cn_w5_vme_dual_smoke/v1``):
role ctx0 is the canonical LCG matmul case (RVV NX=1), role ctx1 an exact-dyadic matrix
(both flag ledgers zero), so swapped ledgers or swapped output buffers fail byte-exactly.
Inputs enter HBM; only the RTL writes result Frames. Exit codes follow ``cosim.run``:
0 PASS, 1 FAIL, 2 INCOMPLETE (timeout/fatal, diagnosis written), 3 refused input.
"""

from __future__ import annotations

import hashlib
import json
import re
import struct
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from ..compiled_program import parse_compiled_program
from ..compiler import compile_program
from ..config import HardwareConfig, SimConfig
from ..execution_ir import (
  ExecDispatchRequest,
  ExecGroupActionOp,
  ExecTileGroupTask,
  ExecTileRoleBinding,
  GlobalBinding,
  launch_descriptors,
)
from ..loader import load_program
from ..memory.allocator import MemoryInvariantError
from ..memory.byte_store import ByteStore
from ..package.seal import check_vme_launch
from ..tile_group import TileGroup
from ..trace import Tracer
from ..workload_ir import parse_workload_ir
from .incomplete import write_incomplete
from .native_vme import grade_output
from .program_prepare import load_program_release, prepare_program_release
from .rtl_backend import RtlTileBackend
from .run import (
  EXIT_FAIL,
  EXIT_INCOMPLETE,
  EXIT_PASS,
  MANIFEST_SCHEMA,
  REPO_ROOT,
  REPORT_SCHEMA,
  RUN_END_SCHEMA,
  CosimInputError,
  _fault_records,
  _residual_pending,
  _sha256_file,
  _write_json,
  drive_group,
  trusted_vme_setup_for,
)
from .w3_trace_capture import CosimTraceSession, probe_env, trace_summary

SCHEMA = "cn_vme_dual_onetile/v1"
MODES = ("ctx0", "ctx1", "dual")
RUN_KEYS = {"schema", "oracle_scenario", "package_root", "case", "modes", "max_cycles"}

# OP-VE, funct6=111100, vm=1, funct3=001, alt=1 (one BF16 MAC tile step; registers vary).
VTFMM_MASK, VTFMM_MATCH = 0xFE0070FF, 0xF20010F7


class DualInputError(CosimInputError):
  """A refused dual-Context cosim input: scenario, library or schedule. Exit code 3."""


# ---------------------------------------------------------------------------
# case-owned group schedule: the sealed tile program verbatim + one dispatch per role
# ---------------------------------------------------------------------------
def split_sealed_module(sealed_source: str) -> str:
  """The sealed module head: ``builtin.module { tile.program ... }`` before the context."""
  head, sep, _tail = sealed_source.partition("\n  nest.context @")
  if not sep or "nest.context" in head or "nest.dispatch" in head:
    raise DualInputError("sealed control plane does not have the expected single-context shape")
  return head


def dispatch_symbol(sealed_source: str) -> str:
  """The kernel symbol the sealed context dispatches (the schedule re-dispatches it)."""
  match = re.search(r"nest\.dispatch\.tasks\.async\s+@([A-Za-z_][A-Za-z0-9_]*)", sealed_source)
  if match is None:
    raise DualInputError("sealed control plane has no kernel dispatch to re-schedule")
  return match.group(1)


_ROLE_GLOBALS = ("MAT_A", "MAT_B", "MAT_C")
_ROLE_VIEWS = ((32, 16), (32, 16), (16, 16))


def sealed_context_name(sealed_source: str) -> str:
  """The sealed control plane's own nest.context symbol; the schedule reuses it verbatim."""
  match = re.search(r"\bnest\.context\s+@([A-Za-z_][A-Za-z0-9_]*)", sealed_source)
  if match is None:
    raise DualInputError("sealed control plane has no nest.context to name")
  return match.group(1)


def build_schedule_source(
  sealed_source: str, symbol: str, context_name: str, roles: Sequence[tuple[int, str]]
) -> str:
  """Compile-ready source: sealed tile program verbatim + one pinned dispatch per role.

  ``roles`` are ``(context_id, global suffix)`` pairs; suffix "" addresses the sealed
  MAT_A/MAT_B/MAT_C globals, suffix "1" the second role's MAT_A1/MAT_B1/MAT_C1 windows.
  Nothing inside the sealed ``tile.program`` is edited; the case schedule replaces the
  sealed single-role ``nest.context`` body under the SAME context symbol -- an
  independent compile domain, not a re-seal: the package, its hashes and its sealed
  control plane stay untouched, and every scheduled role is re-checked against the
  sealed role after compilation (``verify_case_roles``).
  """
  head = split_sealed_module(sealed_source)
  globals_list = ", ".join(
    f"%{name}{suffix}: !nest.global_memref<{rows}x{cols}xbf16>"
    for context, suffix in sorted(roles)
    for name, (rows, cols) in zip(_ROLE_GLOBALS, _ROLE_VIEWS)
  )
  requested = max(context for context, _ in roles) + 1
  lines = [
    f"  nest.context @{context_name} ({globals_list}) placement = 1 resource_contract = "
    f"#nest.context_resources<l2_mode = 0, allowed_profiles = [0], logical_tasks = {len(roles)}, "
    f"l2_spm_bytes = {8192 * len(roles)}, requested_contexts_per_tile = {requested}> {{"
  ]
  for _context, suffix in sorted(roles):
    # The sealed context's own statement order (all subviews, then all allocs, then the
    # prefetches): the parser accepts exactly this dominance shape.
    for name, (rows, cols) in zip(_ROLE_GLOBALS, _ROLE_VIEWS):
      tag = name[-1].lower()
      lines.append(
        f"    %q{tag}{suffix} = nest.subview %{name}{suffix} offsets = [0, 0] sizes = [{rows}, {cols}]"
        f" strides = [1, 1] : !nest.global_view<{rows}x{cols}xbf16>"
      )
    for name, (rows, cols) in zip(_ROLE_GLOBALS, _ROLE_VIEWS):
      role = "in" if name != "MAT_C" else "out"
      tag = name[-1].lower()
      lines.append(
        f'    %s{tag}{suffix} = nest.alloc slot = "{tag}{suffix}" role = "{role}" shape = [{rows}, {cols}]'
        f' dtype = "bf16" alignment = 256 : !nest.l2_buffer<{rows}x{cols}xbf16>'
      )
    for tag in ("a", "b"):
      lines.append(
        f"    %p{tag}{suffix} = nest.dma.prefetch.async %q{tag}{suffix} into %s{tag}{suffix}"
        f' : !nest.event<"prefetch_{tag}{suffix}">'
      )
  lines.append("    %tasks = nest.task.range from = 0 to = 1 : !nest.task_range")
  for context, suffix in sorted(roles):
    lines.append(
      f"    %done{suffix}, %released{suffix}, %ready{suffix} = nest.dispatch.tasks.async @{symbol}"
      f" l1_mode = 0 context = {context} tasks(%tasks) globals()"
      f" bindings(%sa{suffix}, %sb{suffix}, %sc{suffix}) ins(%sa{suffix}, %sb{suffix})"
      f" outs(%sc{suffix}) signal_policy {{ input_released = #nest.aggregate<all_tasks>,"
      f" output_ready = #nest.aggregate<all_tasks> }} depends_on(%pa{suffix}, %pb{suffix})"
      f' : (!nest.event<"done{suffix}">, !nest.event<"released{suffix}">,'
      f' !nest.event<"ready{suffix}">)'
    )
  for _context, suffix in sorted(roles):
    for tag in ("a", "b"):
      lines.append(f"    nest.release %s{tag}{suffix} depends_on(%p{tag}{suffix}, %released{suffix})")
    lines.append(
      f"    %stored{suffix} = nest.dma.store.async %sc{suffix} into %qc{suffix}"
      f' depends_on(%ready{suffix}) : !nest.event<"stored{suffix}">'
    )
    lines.append(f"    nest.release %sc{suffix} depends_on(%stored{suffix})")
  await_list = ", ".join(f"%{name}{suffix}" for _, suffix in sorted(roles) for name in ("stored", "done"))
  lines.append(f"    nest.await {await_list}")
  lines.append("    nest.return")
  lines.append("  }")
  return head + "\n" + "\n".join(lines) + "\n}\n"


def collect_dispatches(
  entry: ExecTileGroupTask,
) -> list[tuple[int, ExecDispatchRequest, ExecTileRoleBinding]]:
  """(dispatch_ordinal, request, role) for every DISPATCH_ROLE, ordinal-ordered."""
  dispatches = []
  for action in entry.actions:
    if action.op is not ExecGroupActionOp.DISPATCH_ROLE:
      continue
    request = action.args[0]
    if not isinstance(request, ExecDispatchRequest):
      raise DualInputError("invalid dispatch request in the compiled group schedule")
    dispatches.append((request.dispatch_ordinal, request, entry.role_bindings[request.role_id]))
  dispatches.sort(key=lambda item: item[0])
  if len({ordinal for ordinal, _, _ in dispatches}) != len(dispatches):
    raise DualInputError("duplicate dispatch ordinals in the compiled group schedule")
  return dispatches


def verify_case_roles(
  dispatches: Sequence[tuple[int, ExecDispatchRequest, ExecTileRoleBinding]],
  sealed_role: ExecTileRoleBinding,
  expected_contexts: Sequence[int],
) -> list[str]:
  """Every scheduled role must be the sealed role: text, Frame placement and moves.

  A VME kernel manifest carries no scalar-style launch-descriptor table; the sealed role
  itself is the reference. Each scheduled role's direct-MFE moves must equal the sealed
  role's moves field-by-field, with handles relocated through the formal->actual
  bijection ``zip(sealed_role.actuals, role.actuals)`` (both bind the same formals). The
  tile program compiles under the SAME context symbol, so its instruction-for-instruction
  text (``insts``, including ``instruction_id``) must be identical.
  """
  errors: list[str] = []
  sealed_tile = sealed_role.tile_program
  try:
    sealed_moves = tuple(launch_descriptors(sealed_role))
  except ValueError as exc:
    raise DualInputError(f"the sealed role's launch descriptors do not derive ({exc})") from exc
  views = len(sealed_role.actuals)
  if [role.context_id for _, _, role in dispatches] != list(expected_contexts):
    errors.append(
      f"scheduled contexts {[role.context_id for _, _, role in dispatches]}"
      f" are not exactly {list(expected_contexts)}"
    )
  for ordinal, _request, role in dispatches:
    tag = f"dispatch {ordinal} (ctx {role.context_id})"
    if len(role.actuals) != views:
      errors.append(f"{tag}: role binds {len(role.actuals)} L2 actuals, the sealed role binds {views}")
      continue
    try:
      observed = tuple(launch_descriptors(role))
    except ValueError as exc:
      errors.append(f"{tag}: launch descriptors do not derive ({exc})")
      continue
    relocation = dict(zip(sealed_role.actuals, role.actuals, strict=True))
    expected_handles = [relocation[row["handle"]] for row in sealed_moves]
    if [row["handle"] for row in observed] != expected_handles or [
      {key: value for key, value in row.items() if key != "handle"} for row in observed
    ] != [{key: value for key, value in row.items() if key != "handle"} for row in sealed_moves]:
      errors.append(f"{tag}: direct-MFE moves differ from the sealed role's relocated moves")
    tile = role.tile_program
    if tile.layout != sealed_tile.layout:
      errors.append(f"{tag}: Frame placement differs from the sealed role")
    if tile.insts != sealed_tile.insts:
      errors.append(f"{tag}: tile-program text differs from the sealed role")
    if dict(tile.descriptors) != dict(sealed_tile.descriptors):
      errors.append(f"{tag}: tile-program descriptors differ from the sealed role")
    if tile.formals != sealed_tile.formals:
      errors.append(f"{tag}: tile-program formals differ from the sealed role")
  return errors


# ---------------------------------------------------------------------------
# pure observation graders (unit-tested at the function boundary)
# ---------------------------------------------------------------------------
def attribute_results(
  results: Sequence[Any],
  owners: Mapping[tuple[int, int], Mapping[str, Any]],
  setup: Any,
  expected_contexts: Sequence[int],
) -> tuple[dict[int, tuple[int, int] | None], list[str]]:
  """Map each terminal flags snapshot to its Context; reject strays and forgeries."""
  errors: list[str] = []
  flags: dict[int, tuple[int, int] | None] = {}
  if len(results) != len(expected_contexts):
    errors.append(f"expected {len(expected_contexts)} terminal flags snapshots, observed {len(results)}")
  seen: set[int] = set()
  for result in results:
    tag = f"ctx {result.ctx_slot}"
    if result.ctx_slot in seen:
      errors.append(f"more than one terminal flags snapshot for {tag}")
    seen.add(result.ctx_slot)
    key = owners.get((result.ctx_slot, result.ctx_generation))
    if key is None or result.task_key is None or result.task_key.to_wire_fields() != key["task_key"]:
      errors.append(f"{tag}: flags snapshot does not belong to an admitted owner")
    if (
      result.program_id,
      result.program_version,
      result.program_epoch,
      result.slot_address,
      result.package_hash,
    ) != (setup.program_id, setup.version, setup.program_epoch, setup.slot_address, setup.package_hash):
      errors.append(f"{tag}: flags snapshot does not belong to the installed image")
    if not (result.flags_valid and result.vme_valid):
      errors.append(f"{tag}: flags snapshot is not a valid DUT observation")
      flags[result.ctx_slot] = None
    else:
      flags[result.ctx_slot] = (result.vme_flags, result.rvv_flags)
  for context in expected_contexts:
    if context not in flags:
      errors.append(f"ctx {context}: no terminal flags snapshot observed")
      flags[context] = None
  return flags, errors


def check_retirements(
  retirements: Sequence[tuple[int, Any]], owners: Mapping[tuple[int, int], Any], text: bytes, text_base: int
) -> tuple[dict[int, dict[str, int]], list[str]]:
  """Per-Context retirement stats; every record must match an owner and the sealed text."""
  errors: list[str] = []
  stats: dict[int, dict[str, int]] = {}
  for tile, record in retirements:
    pc, word = record.field("pc"), record.field("instruction")
    offset = pc - text_base
    if (
      tile
      or (record.field("ctx_slot"), record.field("ctx_generation")) not in owners
      or record.field("trap")
      or offset < 0
      or offset + 4 > len(text)
      or offset % 4
      or struct.unpack_from("<I", text, offset)[0] != word
    ):
      errors.append("retirement does not match the admitted owner and sealed text")
      break
    context = record.field("ctx_slot")
    entry = stats.setdefault(
      context, {"retirements": 0, "vtfmm": 0, "first_edge": record.edge_ordinal, "last_edge": 0}
    )
    entry["retirements"] += 1
    entry["first_edge"] = min(entry["first_edge"], record.edge_ordinal)
    entry["last_edge"] = max(entry["last_edge"], record.edge_ordinal)
    entry["vtfmm"] += (word & VTFMM_MASK) == VTFMM_MATCH
  return stats, errors


def check_overlap(
  stats: Mapping[int, Mapping[str, int]], contexts: Sequence[int]
) -> tuple[dict[str, Any], list[str]]:
  """Dual acceptance requires the two Contexts' retirement windows to overlap on the DUT."""
  windows = {
    f"ctx{context}": {"first_edge": stats[context]["first_edge"], "last_edge": stats[context]["last_edge"]}
    for context in contexts
    if context in stats
  }
  errors: list[str] = []
  overlapped = None
  if len(contexts) == 2:
    present = [context for context in contexts if context in stats]
    if len(present) != 2:
      errors.append("a scheduled Context produced no retirements")
    else:
      overlapped = max(stats[c]["first_edge"] for c in present) <= min(
        stats[c]["last_edge"] for c in present
      )
      if not overlapped:
        errors.append("the two Contexts' retirements never overlap: the lifetimes were serialized")
  return {"ctx_windows": windows, "overlapped": overlapped}, errors


class _LifecycleRecorder(Tracer):
  """Journals the boundary instants a dual acceptance grades lifetimes on.

  A thin production-``Tracer`` subclass (the ``_TapTracer`` pattern from ``c041_trace``):
  every call delegates to the base unchanged, and ``instant`` additionally journals the
  raw Group cycle of the FINAL ACCEPT (``Cosim:Admission/admission_accepted``) and
  retirement-chain events (``Boundary:Retirement/*``, TASK_COMPLETION included) with
  their ctx_slot/ctx_generation, keyed exactly as the admission tickets are.
  """

  CATEGORIES = ("Cosim:Admission", "Boundary:Retirement")

  def __init__(self, hw: HardwareConfig) -> None:
    super().__init__(hw)
    self.events: list[dict[str, Any]] = []

  def instant(
    self, track: str, thread: str, name: str, cycle: int, args: dict[str, Any] | None = None
  ) -> None:
    if thread in self.CATEGORIES:
      self.events.append(
        {"track": track, "category": thread, "name": name, "cycle": cycle, "args": dict(args or {})}
      )
    super().instant(track, thread, name, cycle, args)


def collect_lifetimes(
  events: Sequence[Mapping[str, Any]], owners: Mapping[tuple[int, int], Any]
) -> dict[tuple[int, int], dict[str, Any]]:
  """Fold the journaled boundary instants into one lifecycle row per admitted owner."""
  rows: dict[tuple[int, int], dict[str, Any]] = {}
  for event in events:
    args = event["args"]
    identity = (args.get("ctx_slot"), args.get("ctx_generation"))
    if identity not in owners:
      continue
    row = rows.setdefault(identity, {"accepted": 0, "completions": 0})
    if event["category"] == "Cosim:Admission" and event["name"] == "admission_accepted":
      row["accepted"] += 1
      row["accepted_cycle"] = min(row.get("accepted_cycle", event["cycle"]), event["cycle"])
    elif event["category"] == "Boundary:Retirement":
      name = event["name"]
      if name == "task_completion":
        row["completions"] += 1
        row.setdefault("completed_cycle", event["cycle"])
        row["completion_status"] = args.get("status")
      elif name in ("retire_ready", "retire_authorized"):
        row.setdefault(f"{name}_cycle", event["cycle"])
  return rows


def check_lifecycle_overlap(
  rows: Mapping[tuple[int, int], Mapping[str, Any]], contexts: Sequence[int]
) -> tuple[dict[str, Any], list[str]]:
  """Grade the archived boundary lifecycle: per role exactly one FINAL ACCEPT and one
  DONE TASK_COMPLETION at their real Group cycles; in dual mode the two effective
  lifetimes [accepted_cycle, completed_cycle] must intersect (not be serialized)."""
  errors: list[str] = []
  lifetimes: dict[str, Any] = {}

  def row_of(context: int) -> Mapping[str, Any] | None:
    return next((row for (slot, _gen), row in rows.items() if slot == context), None)

  for context in contexts:
    row = row_of(context)
    if row is None:
      errors.append(f"ctx {context}: no FINAL ACCEPT or TASK_COMPLETION observation archived")
      lifetimes[f"ctx{context}"] = None
      continue
    lifetimes[f"ctx{context}"] = {
      key: row.get(key)
      for key in ("accepted_cycle", "retire_ready_cycle", "retire_authorized_cycle", "completed_cycle")
    } | {"completion_status": row.get("completion_status")}
    if row.get("accepted") != 1:
      errors.append(f"ctx {context}: {row.get('accepted', 0)} FINAL ACCEPT observations, expected 1")
    if row.get("completions") != 1:
      errors.append(f"ctx {context}: {row.get('completions', 0)} TASK_COMPLETION observations, expected 1")
    if row.get("completion_status") != "DONE":
      errors.append(f"ctx {context}: terminal status {row.get('completion_status')!r}, expected 'DONE'")
  overlapped = None
  if len(contexts) == 2:
    bounds = [row_of(context) for context in contexts]
    if all(
      row is not None and row.get("accepted_cycle") is not None and row.get("completed_cycle") is not None
      for row in bounds
    ):
      overlapped = max(row["accepted_cycle"] for row in bounds if row is not None) <= min(
        row["completed_cycle"] for row in bounds if row is not None
      )
      if not overlapped:
        errors.append("the two Contexts' effective lifetimes never overlap: they were serialized")
  return {"effective_lifetimes": lifetimes, "lifetimes_overlapped": overlapped}, errors


# ---------------------------------------------------------------------------
# the runner
# ---------------------------------------------------------------------------
def _repo_path(value: Any) -> Path:
  if not isinstance(value, str) or not value or Path(value).is_absolute():
    raise DualInputError("dual VME plan requires repo-relative input paths")
  path = (REPO_ROOT / value).resolve()
  if not path.is_relative_to(REPO_ROOT):
    raise DualInputError(f"dual VME input path outside repository: {value}")
  return path


def parse_run_document(doc: Mapping[str, Any]) -> tuple[Path, Path, str, tuple[str, ...], int]:
  """Strict ``cn_vme_dual_onetile/v1`` field validation; returns the resolved plan inputs."""
  if set(doc) != RUN_KEYS:
    raise DualInputError("invalid dual VME scenario fields")
  modes = doc["modes"]
  budget = doc["max_cycles"]
  if (
    not isinstance(modes, list)
    or not modes
    or not all(mode in MODES for mode in modes)
    or len(modes) != len(set(modes))
    or type(budget) is not int
    or budget < 1
    or not isinstance(doc["case"], str)
  ):
    raise DualInputError("invalid or duplicate dual VME modes, case or run budget")
  return (
    _repo_path(doc["oracle_scenario"]),
    _repo_path(doc["package_root"]),
    doc["case"],
    tuple(modes),
    budget,
  )


def _mode_roles(case: Any, mode: str) -> tuple[Any, ...]:
  role = {"ctx0": case.roles[0], "ctx1": case.roles[1], "dual": None}[mode]
  return case.roles if mode == "dual" else (role,)


def _run_mode(
  case: Any,
  mode: str,
  package_root: Path,
  config: Path,
  library: Path,
  out: Path,
  budget: int,
  manifest: dict[str, Any],
) -> int:
  roles = _mode_roles(case, mode)
  contexts = tuple(role.context for role in roles)
  root = package_root / case.package_dir
  slot = case.launch_slot
  release = load_program_release(root / "release.yaml", root, config_path=config)
  image = release.packages[slot]
  (kernel,) = image.view["binding_manifest"]["kernels"]
  if (
    kernel["kernel_id"] != case.kernel
    or kernel["mode_table"] != case.mode_table
    or "native_entry" not in kernel
  ):
    raise DualInputError(f"{case.name}: not the case's verified native VME entry")
  setup = trusted_vme_setup_for(image)
  bindings: dict[str, GlobalBinding] = {}
  for role in roles:
    expected_names = {f"{name}{'1' if role.context else ''}" for name in _ROLE_GLOBALS}
    if {b.name for b in role.bindings} != expected_names:
      raise DualInputError(f"ctx {role.context}: role globals must be exactly {sorted(expected_names)}")
    for spec in role.bindings:
      if spec.name in bindings:
        raise DualInputError(f"duplicate global binding {spec.name} across roles")
      bindings[spec.name] = GlobalBinding(spec.name, spec.base_iova, spec.size_bytes, spec.permissions)
  if 0 in contexts and {n: bindings[n] for n in _ROLE_GLOBALS} != dict(release.bindings):
    raise DualInputError(f"{case.name}: ctx0 globals differ from the release launch binding table")
  sealed = parse_compiled_program((root / slot / "compiled_program.json").read_text())
  if image.view["control_plane"]["artifact_hash"] != sealed.artifact_hash:
    raise DualInputError(f"{case.name}: control plane changed after package validation")
  # The codec-verified sealed control plane must still match the manifest (production check)...
  check_vme_launch(kernel, sealed.entry)
  symbol = dispatch_symbol(sealed.source_ir)
  schedule_roles = tuple((role.context, "1" if role.context else "") for role in roles)
  source = build_schedule_source(
    sealed.source_ir, symbol, sealed_context_name(sealed.source_ir), schedule_roles
  )
  hw, sim = HardwareConfig().with_overrides(num_tiles=1), SimConfig(fidelity="full_memory", context_count=2)
  # ... and the sealed source, recompiled under THIS target, is the per-role reference: a
  # fresh compile of the identical tile-program block must reproduce the sealed role's
  # text, Frame and moves, so any schedule-induced divergence is observable.
  sealed_bindings = {
    name: GlobalBinding(b.name, b.base_iova, b.size_bytes, b.permissions)
    for name, b in release.bindings.items()
  }
  sealed_program = compile_program(
    parse_workload_ir(sealed.source_ir), hw, sim, binding_assumptions=sealed_bindings
  )
  sealed_entry = load_program(sealed_program, hw, sim, actual_bindings=sealed_bindings).compiled.entry
  if not isinstance(sealed_entry, ExecTileGroupTask):
    raise DualInputError(f"{case.name}: the sealed control plane is not a tile-group task")
  sealed_role = check_vme_launch(kernel, sealed_entry)
  program = compile_program(parse_workload_ir(source), hw, sim, binding_assumptions=bindings)
  entry = load_program(program, hw, sim, actual_bindings=bindings).compiled.entry
  if not isinstance(entry, ExecTileGroupTask):
    raise DualInputError(f"{case.name}: the schedule did not compile to a tile-group task")
  dispatches = collect_dispatches(entry)
  errors = verify_case_roles(dispatches, sealed_role, contexts)
  if errors:
    raise DualInputError(f"{case.name} [{mode}]: " + "; ".join(errors))

  out.mkdir(parents=True, exist_ok=True)
  _write_json(
    out / "manifest.json",
    {
      **manifest,
      "schema": MANIFEST_SCHEMA,
      "case": case.name,
      "mode": mode,
      "contexts": list(contexts),
      "slot": slot,
      "package_hash": image.package_hash,
      "image_sha256": image.view["image"]["bytes_sha256"],
      "policy_sha256": setup.policy_sha256,
      "asm_ranges": setup.asm_ranges,
      "release_sha256": _sha256_file(root / "release.yaml"),
      "source_hash": sealed.source_hash,
      "schedule_sha256": hashlib.sha256(source.encode()).hexdigest(),
      "roles": [
        {
          "context": role.context,
          "bindings": {b.name: b.base_iova for b in role.bindings},
          "inputs": {k: hashlib.sha256(v).hexdigest() for k, v in role.input_bytes.items()},
          "expected_output_sha256": hashlib.sha256(role.expected_output_bytes).hexdigest(),
          "expected_vme_flags": role.vme_flags_delta,
          "expected_rvv_flags": role.rvv_flags_delta,
          "expected_vtfmm_steps": role.vtfmm_steps,
        }
        for role in roles
      ],
    },
  )
  store = ByteStore()
  probe_dir = out / "probe"
  recorder = _LifecycleRecorder(hw)
  trace = CosimTraceSession(
    out_dir=out / "trace",
    probe_dir=probe_dir,
    hw=hw,
    run_id=f"dual_{case.name}_{mode}",
    window_id="w0",
    scenario_id=f"{case.name}_{mode}",
    t_id="T-68",
    extra_tracer=recorder,
    notes=f"native_vme_dual {case.name} mode={mode}",
  )
  owners: dict[tuple[int, int], dict[str, Any]] = {}
  results: list[Any] = []
  installed: dict[str, Any] = {}
  pending: list[dict[str, Any]] = []

  with probe_env(probe_dir):
    port = RtlTileBackend(
      0, library=library, is_unit_stub=False, vme_setups=(setup,), incomplete_out_dir=out
    )

    def drain_results() -> list[Any]:
      drained = []
      while True:
        result = port.read_vme_result()
        if result is None:
          break
        drained.append(result)
      return drained

    try:
      ports = {0: port}
      group = TileGroup(
        hw,
        tracer=trace.tracer,
        fidelity=sim.fidelity,
        context_count=2,
        memory_trace=True,
        byte_store=store,
        backend_kind="rtl",
        boundary_ports=ports,
      )
      trace.bind(ports)
      cycle = 0
      while not group.profile_controller.initialized:
        if cycle >= budget:
          raise DualInputError("profile initialization exceeded run budget")
        group.profile_controller.step(cycle)
        cycle += 1
      group.begin_launch(program, bindings)
      prepared = prepare_program_release(release, hbm=group.hbm)
      identity = prepared.attach(group.program_table, 0)[slot]
      for _ordinal, _request, role in dispatches:
        group.admission.register_launch(
          entry.binding_id,
          role_id=role.role_id,
          identity=identity,
          descriptors=tuple(launch_descriptors(role)),
        )
      for role in roles:
        for name, data in role.input_bytes.items():
          store.seed_hbm(bindings[name].base_iova, data)
      store.validate_seed_coverage()
      group.load_task(entry, input_bindings=bindings)

      def sample_owner(cur_cycle: int, machine: TileGroup) -> None:
        trace.step(cur_cycle, machine)
        for ticket in machine.admission.tickets.values():
          if ticket.accepted and (ticket.ctx_slot, ticket.ctx_generation) not in owners:
            owners[ticket.ctx_slot, ticket.ctx_generation] = {
              "ctx_slot": ticket.ctx_slot,
              "ctx_generation": ticket.ctx_generation,
              "task_key": dict(ticket.key.to_wire_fields()),
            }

      window = drive_group(group, ports, cycle, min(budget, case.max_cycles), after_step=sample_owner)
      results = drain_results()
      if window.incomplete is None:
        installed = port.snapshot()["vme"]
        pending = _residual_pending(group, ports)
    finally:
      port.close()

  if window.incomplete is not None:
    # Preserve the actual pre-timeout history. No run_end/PASS seal exists on this path.
    trace_res = trace.finish(end_cycle=window.end_cycle, fault_segment=True, run_checkers=True)
    stats, _ = check_retirements(window.retirements, owners, image.text, setup.text_base)
    (out / "retirements.jsonl").write_bytes(window.retire_bytes())
    _write_json(
      out / "native_diagnosis.json",
      {
        "mode": mode,
        "accepted_tasks": list(owners.values()),
        "lifecycle_events": recorder.events,
        "vme_results": [_vme_result_row(result) for result in results],
        "retirements_per_ctx": {f"ctx{c}": row for c, row in stats.items()},
        "program": prepared.service.stats,
        "fault_records": _fault_records(group),
        "reset_stage": group.reset_domain.state.name,
        "tile_reset": group.reset_domain.tile_reset_observation(0),
        "backend": window.status,
        "trace": trace_summary(trace_res),
        "manifest_sha256": _sha256_file(out / "manifest.json"),
        "retirements_sha256": _sha256_file(out / "retirements.jsonl"),
      },
    )
    write_incomplete(out, window.incomplete)
    return EXIT_INCOMPLETE

  trace_res = trace.finish(
    end_cycle=window.end_cycle, fault_segment=bool(group.sequencer.faulted), run_checkers=True
  )

  flags, attribution = attribute_results(results, owners, setup, contexts)
  errors.extend(attribution)
  stats, retirement_errors = check_retirements(window.retirements, owners, image.text, setup.text_base)
  errors.extend(retirement_errors)
  overlap, overlap_errors = check_overlap(stats, contexts)
  errors.extend(overlap_errors)
  lifetimes = collect_lifetimes(recorder.events, owners)
  lifecycle, lifecycle_errors = check_lifecycle_overlap(lifetimes, contexts)
  errors.extend(lifecycle_errors)
  outputs: dict[str, Any] = {}
  for role in roles:
    try:
      actual = store.read_hbm(bindings[role.output_binding].base_iova, len(role.expected_output_bytes))
    except MemoryInvariantError:
      actual = None
    if actual is not None:
      (out / f"output_ctx{role.context}.bin").write_bytes(actual)
    outputs[f"ctx{role.context}"] = {
      "expected_output_sha256": hashlib.sha256(role.expected_output_bytes).hexdigest(),
      "actual_output_sha256": hashlib.sha256(actual).hexdigest() if actual is not None else None,
    }
    errors.extend(
      grade_output(
        role.expected_output_bytes,
        actual,
        (role.vme_flags_delta, role.rvv_flags_delta),
        flags.get(role.context),
      )
    )
    observed_steps = stats.get(role.context, {}).get("vtfmm", 0)
    if observed_steps != role.vtfmm_steps:
      errors.append(
        f"ctx {role.context}: retired {observed_steps} BF16 MAC instructions, expected {role.vtfmm_steps}"
      )
  if pending:
    errors.append("native launch completed with residual pending work")
  if len(owners) != len(roles) or {slot_id for slot_id, _generation in owners} != set(contexts):
    errors.append(f"expected one accepted task per Context {list(contexts)}, saw {sorted(owners)}")
  if not group.sequencer.done or group.sequencer.faulted or group.fault_ring.write_count:
    errors.append("expected clean natural completion of every scheduled role")
  mask = 1 << ("A", "B").index(slot)
  if (
    installed["policy_active"] != mask
    or installed["ranges_active"] != mask
    or installed["policy_words_handshaken"] != len(setup.vme_policy_words)
    or installed["range_beats_handshaken"] != len(setup.asm_ranges)
    or installed["policy_streams_complete"] != 1
    or installed["range_streams_complete"] != 1
  ):
    errors.append("DUT did not activate the complete policy and ASM ranges for the installed slot")
  install = prepared.service.stats
  if (
    install["ready"] != 1 or install["install_acks"] != 1 or install["text_bytes_served"] != len(image.text)
  ):
    errors.append("cold install not observed for the complete image")

  verdict = "FAIL" if errors else "PASS"
  (out / "retirements.jsonl").write_bytes(window.retire_bytes())
  _write_json(
    out / "report.json",
    {
      "schema": REPORT_SCHEMA,
      "verdict": verdict,
      "failures": errors,
      "cycles": window.end_cycle,
      "mode": mode,
      "contexts": list(contexts),
      "accepted_tasks": list(owners.values()),
      "vme_results": [_vme_result_row(result) for result in results],
      "install": install,
      "vme_install": installed,
      "credit_ok": window.credit_closed,
      "seq_closed": window.seq_closed,
      "unclosed": window.unclosed,
      "residual_pending": pending,
      "fault_records": _fault_records(group),
      "sequencer_faulted": group.sequencer.faulted,
      "reset_stage": group.reset_domain.state.name,
      "tile_reset": group.reset_domain.tile_reset_observation(0),
      "trace": trace_summary(trace_res),
      "retirements_sha256": _sha256_file(out / "retirements.jsonl"),
      "schedule_sha256": hashlib.sha256(source.encode()).hexdigest(),
      "outputs": outputs,
      "roles": {
        f"ctx{role.context}": {
          **outputs[f"ctx{role.context}"],
          "retirements": stats.get(role.context, {}).get("retirements", 0),
          "first_edge": stats.get(role.context, {}).get("first_edge"),
          "last_edge": stats.get(role.context, {}).get("last_edge"),
          "vtfmm": stats.get(role.context, {}).get("vtfmm", 0),
          "expected_vtfmm_steps": role.vtfmm_steps,
          "expected_vme_flags": role.vme_flags_delta,
          "expected_rvv_flags": role.rvv_flags_delta,
          "observed_flags": _flag_row(flags.get(role.context)),
        }
        for role in roles
      },
      "overlap": {"retirements": overlap, **lifecycle},
    },
  )
  _write_json(
    out / "run_end.json",
    {
      "schema": RUN_END_SCHEMA,
      "verdict": verdict,
      "controlled_completion": True,
      "manifest_sha256": _sha256_file(out / "manifest.json"),
      "report_sha256": _sha256_file(out / "report.json"),
    },
  )
  return EXIT_FAIL if errors else EXIT_PASS


def _flag_row(observed: tuple[int, int] | None) -> dict[str, int] | None:
  return None if observed is None else {"vme": observed[0], "rvv": observed[1]}


def _vme_result_row(result: Any) -> dict[str, Any]:
  return {
    "ctx_slot": result.ctx_slot,
    "ctx_generation": result.ctx_generation,
    "program_id": result.program_id,
    "version": result.program_version,
    "program_epoch": result.program_epoch,
    "slot_address": result.slot_address,
    "package_hash": result.package_hash.hex(),
    "task_key": result.task_key.to_wire_fields() if result.task_key is not None else None,
    "edge": result.edge_ordinal,
    "flags_valid": result.flags_valid,
    "vme_valid": result.vme_valid,
    "vme": result.vme_flags,
    "rvv": result.rvv_flags,
  }


def run_plan(
  doc: dict[str, Any],
  scenario: Path,
  config: Path,
  target: dict[str, Any],
  library: Path | None,
  mask: int,
  out: Path,
) -> int:
  oracle_path, package_root, case_name, modes, budget = parse_run_document(doc)
  if target["name"] != "cs1_c2" or mask != 1 or target["constraints"]["tile_count"] != 1:
    raise DualInputError("dual VME acceptance requires the C2 oneTile target and mask 0x1")
  canonical_config = REPO_ROOT / "hardware/coral_nexus/configs/cs1_c2.yaml"
  if config.read_bytes() != canonical_config.read_bytes():
    raise DualInputError("dual VME evidence requires the canonical C2 target")
  if library is None:
    raise DualInputError(
      "dual VME acceptance requires an explicit --library (the native C2 VME oneTile build)"
    )
  if not library.is_file():
    raise DualInputError(f"library {library} does not exist; pass the native C2 VME oneTile build")
  meta = json.loads((library.parent / "build_meta.json").read_text())
  digest = _sha256_file(library)
  if (
    meta.get("schema") != "cn_cosim_build/v1"
    or meta.get("vme_native") is not True
    or meta.get("bazel_target") != "//sim/cabi:libcn_cosim_vme_c2.so"
    or (
      meta.get("target"),
      meta.get("context_count"),
      meta.get("constraints_sha256"),
      meta.get("library_sha256"),
    )
    != (target["name"], 2, target["fingerprints"]["constraints_sha256"], digest)
    or "mutation" in meta
  ):
    raise DualInputError("library build receipt does not match the native C2 target")
  oracle_dir = str(REPO_ROOT / "hardware/coral_nexus/verification/oracle")
  if oracle_dir not in sys.path:
    sys.path.insert(0, oracle_dir)
  from vme_dual_context_scenarios import ScenarioError, load_dual_case

  try:
    case = load_dual_case(oracle_path, package_root=str(package_root.relative_to(REPO_ROOT)))
  except (OSError, ScenarioError) as exc:
    raise DualInputError(f"invalid dual VME oracle scenario: {exc}") from exc
  if case_name != case.name:
    raise DualInputError(f"unknown dual VME case {case_name!r}")
  manifest = {
    "target": target["name"],
    "rtl_tile_mask": mask,
    "backend": "rtl",
    "scenario_sha256": _sha256_file(scenario),
    "oracle_sha256": _sha256_file(oracle_path),
    "library_sha256": digest,
    "config_sha256": _sha256_file(config),
  }
  receipts = {}
  rc = EXIT_PASS
  for mode in modes:
    directory = out / mode
    code = _run_mode(case, mode, package_root, config, library, directory, budget, manifest)
    rc = max(rc, code)
    receipts[mode] = {
      "exit_code": code,
      "sha256": _sha256_file(
        directory / ("incomplete.json" if code == EXIT_INCOMPLETE else "run_end.json")
      ),
    }
  _write_json(
    out / "cs1_manifest.json",
    {"schema": "cn_vme_dual_case_results/v1", "modes": receipts, "pass": rc == EXIT_PASS},
  )
  return rc
