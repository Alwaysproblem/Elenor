"""Resolve and drive closed W7 workload rows. A replay never opens a simulator."""

from __future__ import annotations

import contextlib
import ctypes
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import yaml

from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError, fail
from hardware.coral_nexus.verification.checkers.cu_n1_pe_stream import n1_pe_bound, open_n1_pe
from hardware.coral_nexus.verification.checkers.cu_peak_cohort import AFTER_PEER_INPUT
from hardware.coral_nexus.verification.checkers.cu_workload_boundary import WorkloadPort
from hardware.coral_nexus.verification.checkers.cu_workload_plan import WorkloadRow
from hardware.coral_nexus.verification.checkers.cu_workload_schedule import (
  _build_multiwave_mlir,
  _build_wave_hbm_bindings,
)
from hardware.coral_nexus.verification.checkers.cu_workloads_check import H, _load_json_strict
from hardware.coral_nexus.verification.checkers.rvv_trial import CODES, LSU_MODES, check_trial
from hardware.coral_nexus.verification.checkers.rvv_widen_check import check_implementation
from hardware.coral_nexus.verification.contracts import cu_perf_observation_v2 as observation
from pipeline_validator.compiler import compile_program
from pipeline_validator.config import HardwareConfig, SimConfig
from pipeline_validator.cosim.admission import AdmissionTicket
from pipeline_validator.cosim.cu_capture import (
  N1_LIMITS,
  admission_record,
  capture_inputs,
  commit_passive,
  file_sha256,
  save_window,
  start_passive,
)
from pipeline_validator.cosim.cu_exec_abi import verify_exec_receipt
from pipeline_validator.cosim.cu_exec_projection import project_exec
from pipeline_validator.cosim.cu_execution import sealed_program
from pipeline_validator.cosim.native_vme_dual import collect_dispatches
from pipeline_validator.cosim.program_prepare import (
  ProgramRelease,
  compose_exec_releases,
  load_program_release,
  prepare_exec_program_release,
  prepare_program_release,
)
from pipeline_validator.cosim.run import (
  _fault_records,
  _residual_pending,
  _write_json,
  drive_group,
  scalar_launch_setup_for,
  trusted_vme_setup_for,
)
from pipeline_validator.cosim.w3_trace_capture import probe_env
from pipeline_validator.execution_ir import (
  ExecTileGroupTask,
  ExecTransfer,
  GlobalBinding,
  launch_descriptors,
)
from pipeline_validator.loader import load_program
from pipeline_validator.memory.byte_store import ByteStore
from pipeline_validator.package import LoadedPackage
from pipeline_validator.package.cu_progress import report_digest
from pipeline_validator.tile_group import TileGroup
from pipeline_validator.workload_ir import parse_workload_ir


@dataclass(frozen=True)
class PreparedRow:
  row: WorkloadRow
  library: Path
  target: dict
  provider_args: dict[str, Any]
  release: ProgramRelease
  images: dict[str, LoadedPackage]
  progress: dict[str, dict]
  hw: HardwareConfig
  program: Any
  entry: ExecTileGroupTask
  bindings: dict[str, GlobalBinding]
  seeds: dict[str, bytes]
  outputs: dict[str, str]
  identity: dict
  budget: int


def _config(target: str) -> Path:
  return H / f"configs/{target}.yaml"


def _legacy_receipt(lib: Path, target: dict) -> dict:
  meta = _load_json_strict(lib.parent / "build_meta.json")
  if (
    meta.get("schema") != "cn_cosim_build/v1"
    or meta.get("vme_native") is not True
    or meta.get("bazel_target") != "//sim/cabi:libcn_cosim_vme_c2.so"
    or type(meta.get("context_count")) is not int
    or meta["context_count"] != 2
    or meta.get("target") != target["name"]
    or meta.get("constraints_sha256") != target["fingerprints"]["constraints_sha256"]
    or meta.get("library_sha256") != file_sha256(lib)
    or meta.get("materialize_manifest_sha256") != file_sha256(lib.parent / "work/materialize_manifest.json")
    or "mutation" in meta
  ):
    raise CaptureError("input_error", "expected the genuine C2 VME-native library and receipt")
  return meta


def inventory(builds: Path, packages: Path, rows: tuple[WorkloadRow, ...]) -> dict[str, Any]:
  """Describe candidate-independent software and library inputs. Not a performance approval."""
  observation.load()
  builds_used = {}
  trees = set()
  releases = {}
  for row in rows:
    if row.provider not in builds_used:
      root = builds / row.provider
      builds_used[row.provider] = file_sha256(root / "build_meta.json")
      trees.add(_load_json_strict(root / "work/materialize_manifest.json")["work_tree_digest"])
    for program in row.programs:
      key = f"{row.config}/{program}"
      if key not in releases:
        folder = packages / key
        releases[key] = {
          name: file_sha256(folder / name)
          for name in ("release.yaml", "slot_freeze.json", "A/image.elf", "B/image.elf")
        }
  if len(trees) != 1:
    raise CaptureError("input_error", "all workload builds must use the same materialization")
  return {
    "schema": "cn_cu_workload_inputs/v2",
    "observation_sha256": observation.CONTRACT_SHA256,
    "tree_sha256": trees.pop(),
    "builds": builds_used,
    "releases": releases,
  }


def _roles(
  entry: ExecTileGroupTask, row: WorkloadRow, templates: dict[str, tuple[str, ExecTileGroupTask, dict]]
) -> None:
  dispatches = collect_dispatches(entry)
  if len(dispatches) != len(row.waves):
    raise CaptureError("input_error", "incomplete compiled workload roster")
  outputs: dict[str, str] = {}
  for (ordinal, _req, role), w in zip(dispatches, row.waves, strict=True):
    original = collect_dispatches(templates[w.slot][1])[0][2]
    if (
      role.context_id != w.ctx
      or len(set(role.actuals)) != len(original.actuals)
      or len(role.actuals) != len(original.actuals)
    ):
      raise CaptureError("input_error", f"{w.wave_id}: role relocation changed slot count or owner")
    relocated = dict(zip(original.actuals, role.actuals, strict=True))
    moves = [d | {"handle": relocated[d["handle"]]} for d in launch_descriptors(original)]
    if (
      ordinal != len(outputs)
      or role.tile_program.name != original.tile_program.name
      or role.tile_program.layout != original.tile_program.layout
      or role.tile_program.l1_buffers != original.tile_program.l1_buffers
      or launch_descriptors(role) != moves
      or (w.input_from is not None and role.actuals[0] != outputs[w.input_from])
    ):
      raise CaptureError("input_error", f"{w.wave_id}: schedule changed Frame, descriptors or C handoff")
    outputs[w.wave_id] = role.actuals[-1]


def prepare_row(row: WorkloadRow, builds: Path, packages: Path, inputs: dict, batch: str) -> PreparedRow:
  """Re-open both slots of every selected release and recompile the exact Group context."""
  library = builds / row.provider / "libcn_cosim.so"
  target = yaml.safe_load(_config(row.target).read_bytes())
  pin = inputs["builds"][row.provider]
  if pin != file_sha256(library.parent / "build_meta.json"):
    raise CaptureError("input_error", "library receipt changed after input pinning")
  if row.variant == "A":
    _legacy_receipt(library, target)
  else:
    if target["capabilities"]["rvv_service_variant"] != "original":
      raise CaptureError("input_error", "enhanced RVV is not authorized")
    verify_exec_receipt(
      library, target=target, table_version=3 if row.provider != row.target else None, receipt_sha256=pin
    )
  return _assemble_row(row, packages, inputs, batch, library, target)


def _assemble_row(
  row: WorkloadRow, packages: Path, inputs: dict, batch: str, library: Path, target: dict
) -> PreparedRow:
  """Share Loader and compiler reconstruction after the caller has verified the provider."""
  pin = inputs["builds"][row.provider]
  roots = {
    s: packages / row.config / p for s, p in zip("AB"[: len(row.programs)], row.programs, strict=True)
  }
  selected = {}
  templates = {}
  images = {}
  progress = {}
  for slot, root in roots.items():
    authorized = inputs["releases"][f"{row.config}/{root.name}"]
    if any(file_sha256(root / name) != digest for name, digest in authorized.items()):
      raise CaptureError("input_error", f"{root.name}: released image or manifest changed")
    rel = load_program_release(root / "release.yaml", root, config_path=_config(row.config))
    selected[slot] = rel
    source = sealed_program(root, slot, rel)
    image = rel.packages[slot]
    images[slot] = image
    (kernel,) = image.to_dict()["binding_manifest"]["kernels"]
    templates[slot] = (source.source_ir, source.entry, kernel)
    if row.cu:
      audit = _load_json_strict(root / slot / "cu_progress.json")
      if report_digest(audit) != kernel["cu_progress"]["sha256"]:
        raise CaptureError("input_error", f"{root.name}: stale CU instruction audit")
      progress[slot] = audit
    elif row.workload == "rvv_steady":
      for loaded in rel.packages.values():
        check_implementation(loaded.text, True)
  waves = list(row.waves)
  source_ir, outputs = _build_multiwave_mlir(
    waves, templates, context_name=f"wl_{row.workload}_{row.name}", prefetch_order=row.prefetch
  )
  bindings, seeds = _build_wave_hbm_bindings(waves, selected, templates)
  release = selected["A"] if len(selected) == 1 else compose_exec_releases(selected, bindings)
  hw = HardwareConfig().with_overrides(num_tiles=1)
  sim = SimConfig(fidelity="full_memory", context_count=2)
  program = compile_program(parse_workload_ir(source_ir), hw, sim, binding_assumptions=bindings)
  entry = load_program(program, hw, sim, actual_bindings=bindings).compiled.entry
  if not isinstance(entry, ExecTileGroupTask):
    raise CaptureError("input_error", "workload must be a single Group context")
  _roles(entry, row, templates)
  args: dict[str, Any]
  if row.cu:
    projections = tuple(project_exec(p, target=target, program_epoch=0) for p in release.packages.values())
    args = {"exec_projections": projections, "exec_target": target, "exec_receipt_sha256": pin}
  elif row.variant == "A":
    args = {"vme_setups": (trusted_vme_setup_for(images["A"]),)}
    if "B" in images:
      args["rvv_companions"] = ((images["B"], (roots["B"] / "B/image.elf").read_bytes()),)
  else:
    args = {"setups": (scalar_launch_setup_for(images["A"]),)}
  budget = 800_000 if row.workload == "dense_steady" else 300_000
  scenario = {
    "schema": "cn_cu_workload_run/v2",
    "workload": row.workload,
    "row": row.name,
    "variant": row.variant,
    "target": row.target,
    "provider": row.provider,
    "temperature": row.temperature,
    "batch": batch,
    "budget_group_cycles": budget,
    "schedule_sha256": program.source_hash,
    "prefetch_order": list(row.prefetch),
    "waves": [
      {
        "id": w.wave_id,
        "ctx": w.ctx,
        "slot": w.slot,
        "case": w.case.name,
        "warmup": w.warmup,
        "depends_on": list(w.dependencies),
        "input_from": w.input_from,
      }
      for w in waves
    ],
    "slots": {
      s: {"package_hash": i.package_hash, "release": inputs["releases"][f"{row.config}/{roots[s].name}"]}
      for s, i in images.items()
    },
    "observation_v2_sha256": observation.CONTRACT_SHA256,
  }
  identity = capture_inputs(
    library,
    _config(row.target),
    roots["A"],
    0,
    seeds,
    scenario,
    Path(__file__).with_name("cu_workloads_check.py"),
  )
  identity["elf_sha256"] = {s: file_sha256(roots[s] / s / "image.elf") for s in images}
  # The enclosing session always starts cold. A warm measurement is an explicitly fenced suffix.
  if identity["work_tree_digest"] != inputs["tree_sha256"]:
    raise CaptureError("input_error", "workload materialization differs from input lock")
  return PreparedRow(
    row,
    library,
    target,
    args,
    release,
    images,
    progress,
    hw,
    program,
    entry,
    bindings,
    seeds,
    {wid: name for wid, (name, _) in outputs.items()},
    identity,
    budget,
  )


class _WorkloadGroup(TileGroup):
  """Record accepted DMA submissions, not a predicted schedule or a conversion to DUT time."""

  def __init__(self, *args: Any, **kwargs: Any) -> None:
    super().__init__(*args, **kwargs)
    self.dma: list[dict] = []

  def submit_group_transfer(
    self, op: str, event_id: str, cycle: int, desc_id: str, transfer: ExecTransfer, sequencer: Any = None
  ) -> bool:
    accepted = super().submit_group_transfer(op, event_id, cycle, desc_id, transfer, sequencer)
    if accepted:
      self.dma.append(
        {
          "group_cycle": cycle,
          "event": event_id,
          "op": op,
          "src": transfer.src.base,
          "dst": transfer.dst.base,
          "bytes": transfer.bytes,
        }
      )
    return accepted


def _arm_rvv_trial(port: WorkloadPort, item: PreparedRow, trial: str) -> None:
  """One explicit pre-drive selection per diagnostic session, never an ambient simulator flag."""
  check_trial(trial, "RVV trial")
  scenario = item.identity["scenario"]
  # The separate pressure experiment uses the original, cold N3 peak program.
  # It must not turn an ordinary calibration run into a hardware trial.
  peak = (
    item.row.workload == "peak" and trial == "J" and item.row.temperature == "cold" and "probe" in scenario
  )
  if (
    trial not in CODES
    or scenario.get("rvv_trial") != trial
    or item.row.target != "cu_c2_n3"
    or item.row.provider != item.row.target
    or (not peak and item.row.workload not in ("rvv_steady", "fused"))
    or item.identity["threshold_registration_sha256"] is not None
    or "measurement" in item.identity
  ):
    raise CaptureError("input_error", "RVV diagnostic stimulus is not a production measurement")
  code = CODES[trial]
  name = "bp_rvv_trial_v2" if trial in LSU_MODES else "bp_rvv_trial_v1"
  select = getattr(port.abi._lib, name, None)
  if select is None:
    raise CaptureError("INCOMPLETE", "missing RVV trial provider")
  select.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.POINTER(ctypes.c_uint32)]
  select.restype = ctypes.c_int
  observed = ctypes.c_uint32()
  # Require all consumed bits, including the absence of unrequested relaxations.
  if select(port.abi._sim, code, ctypes.byref(observed)) or observed.value != code:
    fail(f"RVV trial {trial} rejected or DUT readback differs from the requested interlock")


def _drive(prepared: PreparedRow, dest: Path, normal: Path | None) -> None:
  row = prepared.row
  n1_pe = n1_pe_bound(prepared)
  dest.mkdir(parents=True)
  passive = normal is not None
  sidecars = not row.cu or row.workload in ("short_tail", "fused", "peak")
  probe = probe_env(dest / "probe") if passive and sidecars else contextlib.nullcontext()
  with probe:
    port = WorkloadPort(prepared.library, dest, record_boundary=True, **prepared.provider_args)
    try:
      if "rvv_trial" in prepared.identity["scenario"]:
        _arm_rvv_trial(port, prepared, prepared.identity["scenario"]["rvv_trial"])
      first = int(port.abi.status().posedge_count) + 1
      if normal is not None and row.cu:
        n = prepared.target["capabilities"]["physical_instance_count"]
        limits = N1_LIMITS | {
          "max_edge_records": n * N1_LIMITS["max_edge_records"],
          "max_row_bytes": n * N1_LIMITS["max_row_bytes"],
          "max_total_bytes": n * (1 << 30),
        }
        start_passive(port.abi, dest, normal, prepared.identity, limits)
        if n1_pe:
          open_n1_pe(port.abi, dest)
      elif normal is not None:
        commit_passive(dest, normal, prepared.identity)
      store = ByteStore()
      group = _WorkloadGroup(
        prepared.hw, context_count=2, backend_kind="rtl", byte_store=store, boundary_ports={0: port}
      )
      cycle = 0
      while not group.profile_controller.initialized:
        if cycle >= prepared.budget:
          raise CaptureError("INCOMPLETE", "profile initialization timeout")
        group.profile_controller.step(cycle)
        cycle += 1
      group.begin_launch(prepared.program, prepared.bindings)
      if row.cu:
        upload = prepare_exec_program_release(
          prepared.release, port=port, target=prepared.target, hbm=group.hbm
        )
      else:
        upload = prepare_program_release(prepared.release, hbm=group.hbm)
      identities = upload.attach(group.program_table, 0)
      for (_, _, role), wave in zip(collect_dispatches(prepared.entry), row.waves, strict=True):
        group.admission.register_launch(
          prepared.entry.binding_id,
          role_id=role.role_id,
          identity=identities[wave.slot],
          descriptors=tuple(launch_descriptors(role)),
        )
      if row.workload == "peak" and len(row.waves) > 1:
        # Cold installs serialize. Use the host FINAL policy, not a delay in
        # either program or a forced VME mapping. This callback runs only for
        # real tickets whose own PROGRAM_READY has already crossed the wire.
        ready: dict[int, AdmissionTicket] = {}
        # Only the roster, never observed data, says whether a real two-chain peer precedes.
        after_peer_input = (
          prepared.identity["scenario"]["probe"]["launch_policy"] == AFTER_PEER_INPUT
          and row.waves[0].case.blocks > 1
        )

        def release_cohort(ticket: AdmissionTicket, _cycle: int) -> bool:
          ordinal = ticket.key.dispatch_ordinal
          ready[ordinal] = ticket
          if len(ready) != len(row.waves):
            return False
          if ordinal == 0:
            return True
          peer = ready[ordinal - 1]
          if "TASK_COMMIT_FINAL" not in peer.stage_seq:
            return False
          if not after_peer_input:
            return True
          # The Group's own aggregation of the peer's W1 INPUT_RELEASED. A grid without live
          # state releases nothing; no probe, helper or clock stands in for that receipt.
          state = group._grid_signals.get(peer.task.grid)
          return state is not None and "input_released" in state.completed_phases

        group.admission.final_issue_policy = release_cohort
      for name, data in prepared.seeds.items():
        store.seed_hbm(prepared.bindings[name].base_iova, data)
      store.validate_seed_coverage()
      group.load_task(prepared.entry, input_bindings=prepared.bindings)
      admissions: dict[tuple[int, int], dict] = {}
      reservations = []

      def observe(c: int, machine: TileGroup) -> None:
        port.after_step(c, machine)
        for ticket in machine.admission.tickets.values():
          key = ticket.ctx_slot, ticket.ctx_generation
          if ticket.accepted and key not in admissions and ticket.arena_alloc_gen is not None:
            admissions[key] = admission_record(ticket)
            if row.cu:
              reservations.append(machine.admission.cu_budget_snapshot(ticket.tile_id))

      window = drive_group(
        group,
        {0: port},
        cycle,
        prepared.budget,
        after_step=observe,
        closure_pending=port.closure_pending if row.cu else None,
      )
      if window.incomplete is not None:
        raise CaptureError("INCOMPLETE", f"{row.name}: {window.incomplete}")
      if port.observer_errors:
        raise CaptureError("INCOMPLETE", f"{row.name}: {port.observer_errors[0]}")
      faults = _fault_records(group)
      residual = _residual_pending(group, {0: port})
      if faults or residual or len(admissions) != len(row.waves):
        fail(f"{row.name}: {faults=} {residual=} admitted={len(admissions)}")
      flags = []
      # A native RVV task is not attached as a VME. Its architectural retirement
      # flags are verified separately; there must be no invented VME snapshot.
      if row.cu or row.variant == "A":
        while (result := port.read_vme_result()) is not None:
          info = asdict(result)
          info["package_hash"] = result.package_hash.hex()
          info["vme"] = info.pop("vme_flags")
          info["rvv"] = info.pop("rvv_flags")
          flags.append(info)
      arch = dict.fromkeys(admissions, 0)
      for _, rec in window.retirements:
        if rec.field("flags_valid"):
          key = rec.field("ctx_slot"), rec.field("ctx_generation")
          arch[key] |= rec.field("fflags")
      outputs = {}
      for name, global_name in prepared.outputs.items():
        binding = prepared.bindings[global_name]
        outputs[name] = store.read_hbm(binding.base_iova, binding.size_bytes)
      save_window(
        dest,
        passive=passive,
        inputs=prepared.identity,
        admissions=list(admissions.values()),
        first_edge=first,
        window=window,
        flags=flags,
        outputs=outputs,
      )
      port.save_boundary(dest)
      _write_json(
        dest / "services.json",
        {
          "task_events": port.task_events,
          "reservations": reservations,
          "group_dma": group.dma,
          "faults": faults,
          "residual_pending": residual,
          "unclosed": window.unclosed,
          "cycles": window.end_cycle,
          "retirements": len(window.retirements),
          "arch_retire_rvv_flags": [
            {"ctx_slot": c, "ctx_generation": g, "rvv": f} for (c, g), f in sorted(arch.items())
          ],
        },
      )
    finally:
      port.close()


def capture_pair(prepared: PreparedRow, dest: Path) -> None:
  if dest.exists():
    raise CaptureError("input_error", f"refuse to reuse a capture: {dest}")
  _drive(prepared, dest / "normal", None)
  _drive(prepared, dest / "passive", dest / "normal")
