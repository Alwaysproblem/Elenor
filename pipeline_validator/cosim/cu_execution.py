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
from ..execution_ir import ExecTileGroupTask, launch_descriptors
from ..loader import load_program
from ..memory.byte_store import ByteStore
from ..tile_group import TileGroup
from ..workload_ir import parse_workload_ir
from .cu_exec_projection import CuExecProjection, project_exec_n1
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

  @property
  def image(self):
    return self.release.packages[self.slot]

  def launch(self, port: RtlTileBackend, store: ByteStore, inputs: dict[str, bytes], budget: int):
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
    group.begin_launch(self.program, self.release.bindings)
    prepared = prepare_exec_program_release(self.release, port=port, target=self.target, hbm=group.hbm)
    identity = prepared.attach(group.program_table, 0)[self.slot]
    (role,) = self.entry.role_bindings.values()
    group.admission.register_launch(
      self.entry.binding_id, role_id=role.role_id, identity=identity, descriptors=self.descriptors
    )
    for name, data in inputs.items():
      binding = self.release.bindings[name]
      if binding.permissions != "r" or len(data) != binding.size_bytes:
        raise CosimInputError(f"incorrect input permissions or extent for {name}")
      store.seed_hbm(binding.base_iova, data)
    store.validate_seed_coverage()
    group.load_task(self.entry, input_bindings=self.release.bindings)
    return group, prepared, cycle


def compile_cu(
  root: Path, slot: str, config: Path, target: dict, epoch: int, ctx: int | None = None
) -> CuProgram:
  release = load_program_release(root / "release.yaml", root, config_path=config)
  projections = tuple(
    project_exec_n1(p, target=target, program_epoch=epoch) for p in release.packages.values()
  )
  image = release.packages[slot]
  sealed = parse_compiled_program((root / slot / "compiled_program.json").read_text())
  if sealed.artifact_hash != image.view["control_plane"]["artifact_hash"] or not isinstance(
    sealed.entry, ExecTileGroupTask
  ):
    raise CosimInputError("control program is not the Loader-verified image's companion")
  caps = target["capabilities"]
  hw = HardwareConfig().with_overrides(num_tiles=caps["tile_count"])
  sim = SimConfig(fidelity="full_memory", context_count=caps["context_count"])
  source = sealed.source_ir
  if ctx is not None:
    # T003 seals a single unpinned dispatch. Only the outer schedule may choose
    # residency; re-check all lowered Tile instructions and moves below.
    source, requests = re.subn(
      r"requested_contexts_per_tile\s*=\s*\d+", f"requested_contexts_per_tile = {ctx + 1}", source
    )
    source, pins = re.subn(
      r"(nest\.dispatch\.tasks\.async\s+@\w+\s+l1_mode\s*=\s*\d+)\s+tasks\(",
      rf"\1 context = {ctx} tasks(",
      source,
    )
    if (requests, pins) != (1, 1):
      raise CosimInputError("expected one unpinned CU dispatch")
  program = compile_program(parse_workload_ir(source), hw, sim, binding_assumptions=release.bindings)
  entry = load_program(program, hw, sim, actual_bindings=release.bindings).compiled.entry
  if not isinstance(entry, ExecTileGroupTask):
    raise CosimInputError("expected a standalone sealed Group program")
  (role,) = entry.role_bindings.values()
  (sealed_role,) = sealed.entry.role_bindings.values()
  descs = tuple(launch_descriptors(role))
  if (
    descs != tuple(launch_descriptors(sealed_role))
    or role.tile_program.layout != sealed_role.tile_program.layout
  ):
    raise CosimInputError("the oneTile target changed the sealed placement or descriptors")
  if ctx is not None:
    errors = verify_case_roles(collect_dispatches(entry), sealed_role, [ctx])
    if errors:
      raise CosimInputError("; ".join(errors))
  return CuProgram(target, release, slot, projections, hw, program, entry, descs)
