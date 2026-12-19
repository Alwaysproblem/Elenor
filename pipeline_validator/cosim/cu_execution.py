"""Compile a CU schedule and launch it through the real PROGRAM and MEMORY services."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError

from ..compiled_program import parse_compiled_program
from ..compiler import compile_program
from ..config import HardwareConfig, SimConfig
from ..execution_ir import ExecTileGroupTask, ExecTileRoleBinding, GlobalBinding, launch_descriptors
from ..loader import load_program
from ..memory.byte_store import ByteStore
from ..package import PackageError, parse_strict
from ..package.cu_policy_contract import QUAD_TARGET, V4_SCHEMA
from ..package.cu_progress import V4_VERSION, report_digest
from ..tile_group import TileGroup
from ..workload_ir import parse_workload_ir
from .cu_exec_projection import CuExecProjection, project_exec
from .cu_plan import MODE_PINS, MULTI_MODES
from .cu_schedule import (
  build_composed_schedule,
  build_schedule,
  private_bindings,
  private_bindings_by_context,
)
from .cu_tasks import validate_inputs
from .native_vme_dual import collect_dispatches, sealed_context_name, verify_case_roles
from .program_prepare import (
  ProgramRelease,
  compose_exec_releases,
  load_program_release,
  prepare_exec_program_release,
)
from .rtl_backend import RtlTileBackend
from .run import CosimInputError


@dataclass(frozen=True)
class CuProgram:
  target: dict
  release: ProgramRelease
  slot: str
  projections: tuple[CuExecProjection, ...]
  hw: HardwareConfig
  program: Any
  entry: ExecTileGroupTask
  descriptors: tuple
  scheduled_bindings: dict[str, GlobalBinding] | None = None
  slots_by_context: dict[int, str] | None = None

  @property
  def bindings(self) -> dict[str, GlobalBinding]:
    return self.release.bindings if self.scheduled_bindings is None else self.scheduled_bindings

  @property
  def setup(self):
    digest = bytes.fromhex(self.image.package_hash)
    return next(p.identity for p in self.projections if p.identity.package_hash == digest)

  @property
  def image(self):
    return self.release.packages[self.slot]

  def slot_for(self, role: ExecTileRoleBinding) -> str:
    if self.slots_by_context is None:
      return self.slot
    if role.context_id is None or role.context_id not in self.slots_by_context:
      raise CosimInputError("missing pinned program identity for CU dispatch")
    return self.slots_by_context[role.context_id]

  def launch(self, port: RtlTileBackend, store: ByteStore, inputs: dict[str, bytes], budget: int):
    validate_inputs(self, inputs)
    group = TileGroup(
      self.hw,
      context_count=self.target["capabilities"]["context_count"],
      backend_kind="rtl",
      byte_store=store,
      boundary_ports={0: port},
    )
    cycle = 0
    while not group.profile_controller.initialized:
      if cycle == budget:
        raise CaptureError("INCOMPLETE", "INCOMPLETE_TIMEOUT: profile initialization")
      group.profile_controller.step(cycle)
      cycle += 1
    group.begin_launch(self.program, self.bindings)
    prepared = prepare_exec_program_release(self.release, port=port, target=self.target, hbm=group.hbm)
    identities = prepared.attach(group.program_table, 0)
    for role in self.entry.role_bindings.values():
      # Relocation changes the schedule's L2 names, never the sealed program identity.
      descriptors = self.descriptors if self.scheduled_bindings is None else tuple(launch_descriptors(role))
      slot = self.slot_for(role)
      group.admission.register_launch(
        self.entry.binding_id, role_id=role.role_id, identity=identities[slot], descriptors=descriptors
      )
    for name, data in inputs.items():
      store.seed_hbm(self.bindings[name].base_iova, data)
    store.validate_seed_coverage()
    group.load_task(self.entry, input_bindings=self.bindings)
    return group, prepared, cycle


def sealed_program(root: Path, slot: str, release: ProgramRelease):
  image = release.packages[slot]
  sealed = parse_compiled_program((root / slot / "compiled_program.json").read_text())
  if sealed.artifact_hash != image.view["control_plane"]["artifact_hash"] or not isinstance(
    sealed.entry, ExecTileGroupTask
  ):
    raise CosimInputError("control program is not the Loader-verified image's companion")
  return sealed


def compile_schedule(source: str, target: dict, bindings: dict[str, GlobalBinding]):
  caps = target["capabilities"]
  hw = HardwareConfig().with_overrides(num_tiles=caps["tile_count"])
  sim = SimConfig(fidelity="full_memory", context_count=caps["context_count"])
  program = compile_program(parse_workload_ir(source), hw, sim, binding_assumptions=bindings)
  entry = load_program(program, hw, sim, actual_bindings=bindings).compiled.entry
  if not isinstance(entry, ExecTileGroupTask):
    raise CosimInputError("expected a standalone sealed Group program")
  return hw, program, entry


def compile_cu(
  root: Path,
  slot: str,
  config: Path,
  target: dict,
  epoch: int,
  ctx: int | None = None,
  *,
  pins: tuple[int, ...] | None = None,
) -> CuProgram:
  if type(slot) is not str or slot not in ("A", "B"):
    raise CosimInputError(f"unsupported CU program slot: {slot!r}")
  if type(epoch) is not int or not 0 <= epoch < (1 << 64):
    raise CosimInputError("invalid CU program epoch")
  target_name = target["name"]
  context_count = target["capabilities"]["context_count"]
  if target_name == "cu_c2_n1":
    if pins is not None:
      raise CosimInputError("unsupported CU target or pin combination")
    if ctx is not None and (type(ctx) is not int or not 0 <= ctx < context_count):
      raise CosimInputError("unsupported CU context")
  else:
    if pins is None:
      raise CosimInputError("multi-instance CU execution requires explicit pins")
    if (
      ctx is not None
      or not isinstance(pins, tuple)
      or not pins
      or any(type(c) is not int or not 0 <= c < context_count for c in pins)
      or len(set(pins)) != len(pins)
    ):
      raise CosimInputError("unsupported CU target or pin combination")
  try:
    release = load_program_release(root / "release.yaml", root, config_path=config)
    projections = tuple(
      project_exec(p, target=target, program_epoch=epoch) for p in release.packages.values()
    )
  except (PackageError, ValueError) as exc:
    raise CosimInputError(str(exc)) from exc
  image = release.packages[slot]
  (kernel,) = image.view["binding_manifest"]["kernels"]
  if pins is not None and projections[0].table_version not in (3, 4):
    # Keep the directed v2 schedule set frozen. v3/v4 accept any legal ordered pins.
    plans = {MODE_PINS[mode] for mode in MULTI_MODES.get(target_name, ())}
    if target_name == QUAD_TARGET:
      plans.add(MODE_PINS["dual"][::-1])
    if pins not in plans:
      raise CosimInputError("unsupported CU target or pin combination")
  sealed = sealed_program(root, slot, release)
  source = sealed.source_ir
  scheduled = None
  if pins is not None:
    source = build_schedule(source, sealed.entry, kernel, pins)
    text_end = max(
      release.scenario["slots"][s]["hbm_iova"] + len(p.text) for s, p in release.packages.items()
    )
    scheduled = private_bindings(release.bindings, text_end, pins)
  elif ctx is not None:
    # T003 seals a single unpinned dispatch. Only the outer schedule may choose
    # residency; re-check all lowered Tile instructions and moves below.
    source, requests = re.subn(
      r"requested_contexts_per_tile\s*=\s*\d+", f"requested_contexts_per_tile = {ctx + 1}", source
    )
    source, pinned = re.subn(
      r"(nest\.dispatch\.tasks\.async\s+@\w+\s+l1_mode\s*=\s*\d+)\s+tasks\(",
      rf"\1 context = {ctx} tasks(",
      source,
    )
    if (requests, pinned) != (1, 1):
      raise CosimInputError("expected one unpinned CU dispatch")
  bindings = release.bindings if scheduled is None else scheduled
  hw, program, entry = compile_schedule(source, target, bindings)
  dispatches = collect_dispatches(entry)
  (sealed_role,) = sealed.entry.role_bindings.values()
  descs = tuple(launch_descriptors(sealed_role))
  if pins is None:
    (role,) = entry.role_bindings.values()
    if (
      descs != tuple(launch_descriptors(role))
      or role.tile_program.layout != sealed_role.tile_program.layout
    ):
      raise CosimInputError("the oneTile target changed the sealed placement or descriptors")
  contexts = pins if pins is not None else (() if ctx is None else (ctx,))
  if contexts:
    errors = verify_case_roles(dispatches, sealed_role, contexts)
    if errors:
      raise CosimInputError("; ".join(errors))
  return CuProgram(target, release, slot, projections, hw, program, entry, descs, scheduled)


def _verify_v4_progress(root: Path, slot: str, release: ProgramRelease) -> dict[str, Any]:
  image = release.packages[slot]
  (kernel,) = image.view["binding_manifest"]["kernels"]
  policy = kernel["setup_policy"]
  if policy.get("schema") != V4_SCHEMA:
    raise CosimInputError(f"slot {slot}: expected {V4_SCHEMA}, got {policy.get('schema')!r}")
  pin = kernel.get("cu_progress")
  if not isinstance(pin, Mapping) or pin.get("version") != V4_VERSION:
    raise CosimInputError(f"slot {slot}: expected {V4_VERSION} progress pin")
  try:
    audit = parse_strict((root / slot / "cu_progress.json").read_text())
  except (PackageError, ValueError, OSError) as exc:
    raise CosimInputError(f"slot {slot}: invalid cu_progress.json: {exc}") from exc
  if (
    not isinstance(audit, dict)
    or audit.get("version") != V4_VERSION
    or report_digest(audit) != pin.get("sha256")
  ):
    raise CosimInputError(f"slot {slot}: cu_progress.json differs from Loader-verified v7 audit")
  return audit


def _verify_composed_role(
  dispatch: tuple[int, Any, ExecTileRoleBinding],
  sealed_role: ExecTileRoleBinding,
  ctx: int,
  *,
  sealed_ctx_name: str,
  composed_ctx_name: str,
) -> list[str]:
  if sealed_ctx_name == composed_ctx_name:
    return verify_case_roles([dispatch], sealed_role, [ctx])
  ordinal, _request, role = dispatch
  tag = f"dispatch {ordinal} (ctx {role.context_id})"
  errors: list[str] = []
  if role.context_id != ctx:
    errors.append(f"{tag}: expected context {ctx}")
  if len(role.actuals) != len(sealed_role.actuals):
    errors.append(
      f"{tag}: role binds {len(role.actuals)} L2 actuals, sealed role binds {len(sealed_role.actuals)}"
    )
    return errors
  sealed_moves = tuple(launch_descriptors(sealed_role))
  observed = tuple(launch_descriptors(role))
  relocation = dict(zip(sealed_role.actuals, role.actuals, strict=True))
  expected_handles = [relocation[row["handle"]] for row in sealed_moves]
  if [row["handle"] for row in observed] != expected_handles or [
    {k: v for k, v in row.items() if k != "handle"} for row in observed
  ] != [{k: v for k, v in row.items() if k != "handle"} for row in sealed_moves]:
    errors.append(f"{tag}: direct-MFE moves differ from the sealed role's relocated moves")
  tile = role.tile_program
  sealed_tile = sealed_role.tile_program
  if tile.layout != sealed_tile.layout:
    errors.append(f"{tag}: Frame placement differs from the sealed role")
  if dict(tile.descriptors) != dict(sealed_tile.descriptors):
    errors.append(f"{tag}: tile-program descriptors differ from the sealed role")
  if tile.formals != sealed_tile.formals:
    errors.append(f"{tag}: tile-program formals differ from the sealed role")
  if len(tile.insts) != len(sealed_tile.insts):
    errors.append(f"{tag}: tile-program instruction count differs from the sealed role")
  else:
    old_prefix = f"standalone:{sealed_ctx_name}:"
    new_prefix = f"standalone:{composed_ctx_name}:"
    for got, want in zip(tile.insts, sealed_tile.insts, strict=True):
      expected_id = (
        new_prefix + want.instruction_id.removeprefix(old_prefix)
        if want.instruction_id.startswith(old_prefix)
        else want.instruction_id
      )
      if (got.op, got.dst, got.args, got.instruction_id) != (want.op, want.dst, want.args, expected_id):
        errors.append(f"{tag}: tile-program text differs from the sealed role")
        break
  return errors


def compile_cu_v4(
  release_paths: dict[str, Path],
  slots_by_context: dict[int, str],
  pins: tuple[int, ...],
  config: Path,
  target: dict[str, Any],
  epoch: int,
) -> tuple[CuProgram, dict[int, CuProgram], dict[str, dict[str, Any]]]:
  """Load/verify both v4 slots and compile a multi-Context schedule reusing private relocation."""
  if set(release_paths) != {"A", "B"}:
    raise CosimInputError("v4 compilation requires both A and B release paths")
  if type(epoch) is not int or not 0 <= epoch < (1 << 64):
    raise CosimInputError("invalid CU program epoch")
  context_count = target["capabilities"]["context_count"]
  if (
    not pins
    or any(type(c) is not int or not 0 <= c < context_count for c in pins)
    or len(set(pins)) != len(pins)
    or set(slots_by_context) != set(pins)
    or any(s not in ("A", "B") for s in slots_by_context.values())
  ):
    raise CosimInputError("invalid v4 pins or slots_by_context")
  if target["name"] == "cu_c2_n1" and len(pins) != 1:
    raise CosimInputError("cu_c2_n1 requires a single pinned Task")

  try:
    rel_a = load_program_release(
      release_paths["A"] / "release.yaml", release_paths["A"], config_path=config
    )
    rel_b = (
      rel_a
      if release_paths["B"] == release_paths["A"]
      else load_program_release(release_paths["B"] / "release.yaml", release_paths["B"], config_path=config)
    )
    # Verify both slots of every loaded release (proves dual-slot build integrity even if composed).
    progress_a = _verify_v4_progress(release_paths["A"], "A", rel_a)
    _verify_v4_progress(release_paths["A"], "B", rel_a)
    if rel_b is rel_a:
      progress_b = _verify_v4_progress(release_paths["A"], "B", rel_a)
    else:
      _verify_v4_progress(release_paths["B"], "A", rel_b)
      progress_b = _verify_v4_progress(release_paths["B"], "B", rel_b)
    # Always project in explicit ("A", "B") order (required by CuExecSession._check_v4_order).
    proj_a = project_exec(rel_a.packages["A"], target=target, program_epoch=epoch)
    proj_b = project_exec(rel_b.packages["B"], target=target, program_epoch=epoch)
  except CosimInputError:
    raise
  except (PackageError, ValueError, OSError) as exc:
    raise CosimInputError(str(exc)) from exc

  if proj_a.table_version != 4 or proj_b.table_version != 4:
    raise CosimInputError("cn_cu_v4_onetile/v1 requires authenticated v4 (table_version=4) packages")

  releases_by_slot = {"A": rel_a, "B": rel_b}
  projs_by_slot = {"A": proj_a, "B": proj_b}
  sealed_by_slot = {
    "A": sealed_program(release_paths["A"], "A", rel_a),
    "B": sealed_program(release_paths["B"], "B", rel_b),
  }
  kernels_by_slot = {
    slot: releases_by_slot[slot].packages[slot].view["binding_manifest"]["kernels"][0]
    for slot in ("A", "B")
  }

  layout = (0, 1)
  layout_slots = {c: slots_by_context.get(c, ("A", "B")[c]) for c in layout}
  originals_by_ctx = {c: releases_by_slot[layout_slots[c]].bindings for c in layout}
  text_end = max(
    rel_a.scenario["slots"]["A"]["hbm_iova"] + len(rel_a.packages["A"].text),
    rel_b.scenario["slots"]["B"]["hbm_iova"] + len(rel_b.packages["B"].text),
  )
  all_originals = [rel_a.bindings] if rel_b is rel_a else [rel_a.bindings, rel_b.bindings]
  scheduled_bindings = private_bindings_by_context(
    originals_by_ctx, text_end, pins, all_originals=all_originals
  )
  bindings_by_ctx = {
    c: private_bindings_by_context(originals_by_ctx, text_end, (c,), all_originals=all_originals)
    for c in pins
  }

  if rel_b is rel_a:
    effective_release = rel_a
  else:
    try:
      effective_release = compose_exec_releases({"A": rel_a, "B": rel_b}, scheduled_bindings)
    except PackageError as exc:
      raise CosimInputError(str(exc)) from exc

  sealed_layout = {c: sealed_by_slot[layout_slots[c]] for c in layout}
  if sealed_layout[0].artifact_hash == sealed_layout[1].artifact_hash:
    source = build_schedule(
      sealed_layout[0].source_ir,
      sealed_layout[0].entry,
      kernels_by_slot[layout_slots[0]],
      pins,
      layout=layout,
    )
  else:
    roles_by_layout = {
      c: (sealed_layout[c].source_ir, sealed_layout[c].entry, kernels_by_slot[layout_slots[c]])
      for c in layout
    }
    source = build_composed_schedule(roles_by_layout, pins, layout=layout)

  composed_ctx_name = sealed_context_name(source)
  hw, compiled, entry = compile_schedule(source, target, scheduled_bindings)
  dispatches = collect_dispatches(entry)
  if tuple(role.context_id for _, _, role in dispatches) != pins:
    raise CosimInputError("compiled v4 dispatches differ from scheduled pins")

  programs_by_ctx: dict[int, CuProgram] = {}
  for ctx, dispatch in zip(pins, dispatches, strict=True):
    slot = slots_by_context[ctx]
    sealed_ctx = sealed_by_slot[slot]
    (sealed_role,) = sealed_ctx.entry.role_bindings.values()
    errors = _verify_composed_role(
      dispatch,
      sealed_role,
      ctx,
      sealed_ctx_name=sealed_context_name(sealed_ctx.source_ir),
      composed_ctx_name=composed_ctx_name,
    )
    if errors:
      raise CosimInputError(f"ctx{ctx}: " + "; ".join(errors))
    programs_by_ctx[ctx] = CuProgram(
      target,
      releases_by_slot[slot],
      slot,
      (projs_by_slot[slot],),
      hw,
      sealed_ctx,
      sealed_ctx.entry,
      tuple(launch_descriptors(sealed_role)),
      bindings_by_ctx[ctx],
    )

  program = CuProgram(
    target,
    replace(effective_release, bindings=scheduled_bindings),
    slots_by_context[pins[0]],
    (proj_a, proj_b),
    hw,
    compiled,
    entry,
    tuple(desc for _, _, role in dispatches for desc in launch_descriptors(role)),
    scheduled_bindings,
    dict(slots_by_context),
  )
  return program, programs_by_ctx, {"A": progress_a, "B": progress_b}
