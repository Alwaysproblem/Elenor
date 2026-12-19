"""Compile a CU schedule and launch it through the real PROGRAM and MEMORY services."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError

from ..compiled_program import parse_compiled_program
from ..compiler import compile_program
from ..config import HardwareConfig, SimConfig
from ..execution_ir import ExecTileGroupTask, ExecTileRoleBinding, GlobalBinding, launch_descriptors
from ..loader import load_program
from ..memory.byte_store import ByteStore
from ..package import PackageError
from ..package.cu_policy_contract import QUAD_TARGET
from ..tile_group import TileGroup
from ..workload_ir import parse_workload_ir
from .cu_exec_projection import CuExecProjection, project_exec
from .cu_plan import MODE_PINS, MULTI_MODES
from .cu_schedule import build_schedule, private_bindings
from .cu_tasks import validate_inputs
from .native_vme_dual import collect_dispatches, verify_case_roles
from .program_prepare import ProgramRelease, load_program_release, prepare_exec_program_release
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
