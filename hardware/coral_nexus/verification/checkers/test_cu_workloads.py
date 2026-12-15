"""T013 & T011 Phase A RTL runner, offline replay CLI, and host tests for all 5 pre-registered workloads.

CLI usage:
  # Paired normal/passive RTL execution (inside locked --network none --read-only container):
  python -B -m hardware.coral_nexus.verification.checkers.test_cu_workloads \
    --suite all --builds <builds_dir> --packages <packages_dir> --out <out_dir>

  # Offline replay (host, zero RTL execution):
  python -B -m hardware.coral_nexus.verification.checkers.test_cu_workloads \
    --suite all --builds <builds_dir> --packages <packages_dir> --out <out_dir> --replay
"""

from __future__ import annotations

import argparse
import contextlib
import ctypes
import hashlib
import json
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any
from uuid import uuid4

import yaml

from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError, fail
from hardware.coral_nexus.verification.checkers.cu_regrade import retirement_identity
from hardware.coral_nexus.verification.checkers.cu_workloads_check import (
  SHORT_TAIL_SUITE_SCHEMA,
  W5_MATMUL_DUAL,
  WorkloadCase,
  _inflight_spans,
  dense_steady_pair_cases,
  dual_contention_cases,
  enforce_facts_only,
  fused3_full_case,
  grade_cu_workload_run,
  grade_dual_contention_comparison,
  grade_fused_comparison,
  grade_rvv_steady_4k,
  rvv_relu_256_oracle,
  rvv_steady_4k_case,
  short_k_ctrl_case,
  short_tail_legacy_case,
  verify_wave_flags,
)
from hardware.coral_nexus.verification.checkers.rvv_at06_check import PURE_IDENTITY_SCHEMA
from hardware.coral_nexus.verification.checkers.rvv_widen_check import widened_add
from pipeline_validator.compiled_program import parse_compiled_program
from pipeline_validator.compiler import compile_program
from pipeline_validator.config import HardwareConfig, SimConfig
from pipeline_validator.cosim import abi, wire
from pipeline_validator.cosim.cu_capture import (
  N1_LIMITS,
  admission_record,
  capture_inputs,
  save_window,
  start_passive,
)
from pipeline_validator.cosim.cu_exec_abi import verify_exec_receipt
from pipeline_validator.cosim.cu_exec_projection import project_exec
from pipeline_validator.cosim.cu_execution import compile_schedule
from pipeline_validator.cosim.native_vme_dual import (
  collect_dispatches,
  dispatch_symbol,
  split_sealed_module,
)
from pipeline_validator.cosim.program_prepare import (
  ProgramRelease,
  compose_exec_releases,
  load_program_release,
  prepare_exec_program_release,
  prepare_program_release,
)
from pipeline_validator.cosim.rtl_backend import RtlTileBackend, TickObservation
from pipeline_validator.cosim.run import (
  REPO_ROOT,
  _fault_records,
  _residual_pending,
  _write_json,
  drive_group,
  trusted_setup_for,
  trusted_vme_setup_for,
)
from pipeline_validator.cosim.w3_trace_capture import probe_env
from pipeline_validator.execution_ir import ExecTileGroupTask, GlobalBinding, launch_descriptors
from pipeline_validator.loader import load_program
from pipeline_validator.memory.byte_store import ByteStore
from pipeline_validator.package import parse_strict
from pipeline_validator.package.cu_progress import report_digest
from pipeline_validator.tile_group import TileGroup
from pipeline_validator.workload_ir import parse_workload_ir

H = REPO_ROOT / "hardware/coral_nexus"
CONFIGS: dict[str, Path] = {
  "cs1_c2": H / "configs/cs1_c2.yaml",
  "cu_c2_n1": H / "configs/cu_c2_n1.yaml",
  "cu_c2_n2": H / "configs/cu_c2_n2.yaml",
  "cu_c2_n3": H / "configs/cu_c2_n3.yaml",
}


@dataclass(frozen=True)
class WaveSpec:
  wave_id: str
  ctx: int
  slot: str
  case: WorkloadCase
  prev_wave_id: str | None = None


def _expected_flags(waves: list[WaveSpec]) -> dict[str, dict[str, int]]:
  expected = {
    w.wave_id: {
      "dispatch_ordinal": ordinal,
      "ctx_slot": w.ctx,
      "vme": w.case.vme_flags,
      "rvv": w.case.rvv_flags,
    }
    for ordinal, w in enumerate(waves)
  }
  if len(expected) != len(waves):
    raise CaptureError("input_error", "duplicate scheduled wave ID")
  return expected


class _WindowPort(RtlTileBackend):
  """Read-only boundary observer tracking per-wave admission and remote L2 write ACK DUT edges."""

  def __init__(self, library: Path, out: Path, **kwargs: Any) -> None:
    self.requests: list[dict[str, Any]] = []
    self.task_events: list[dict[str, Any]] = []
    self.admission_edges: list[dict[str, Any]] = []
    self.write_ack_by_owner: dict[tuple[int, int], int] = {}
    self.first_admission_edge: int | None = None
    self.final_l2_ack_edge: int | None = None
    self._write_txn_owner: dict[int, tuple[int, int]] = {}
    self._cycle = 0
    super().__init__(0, library=library, is_unit_stub=False, incomplete_out_dir=out, **kwargs)
    self.attach_observer(self._observe)

  def task_window(self) -> dict[str, int]:
    start, end = self.first_admission_edge, self.final_l2_ack_edge
    if start is None or end is None:
      raise CaptureError("INCOMPLETE", "missing admission or L2 write ACK edge")
    return {"admission_edge": start, "final_l2_ack_edge": end, "task_window_edges": end - start + 1}

  def _observe(self, tick: TickObservation) -> None:
    self._cycle = tick.cycle
    for beat in tick.g2t_accepted:
      if beat.message_type == "TASK_COMMIT" and beat.beat_index == 0:
        if self.first_admission_edge is None:
          self.first_admission_edge = tick.posedge
        fields = wire.unpack(beat.beat).values
        self.admission_edges.append(
          {
            "edge": tick.posedge,
            "ctx_slot": int(fields["ctx_slot"]),
            "ctx_generation": int(fields["ctx_generation"]),
          }
        )
      elif beat.message_type == "MEM_RSP" and beat.beat_index == 0:
        fields = wire.unpack(beat.beat).values
        txn = fields.get("txn_id")
        if txn in self._write_txn_owner:
          owner_key = self._write_txn_owner[txn]
          self.write_ack_by_owner[owner_key] = tick.posedge
          self.final_l2_ack_edge = tick.posedge

  def pop_inbound(self):
    msg = super().pop_inbound()
    if msg is not None and msg.message_type == "MEM_REQ":
      self.requests.append({**msg.fields, "payload_hex": msg.payload.hex()})
      if bool(msg.fields.get("mem_op")):
        owner_key = (int(msg.fields["ctx_slot"]), int(msg.fields["ctx_generation"]))
        self._write_txn_owner[int(msg.fields["txn_id"])] = owner_key
    elif msg is not None and msg.message_type in ("PHASE_SIGNAL", "RETIRE_READY", "TASK_COMPLETION"):
      self.task_events.append({"type": msg.message_type, "cycle": self._cycle, "fields": msg.fields})
    return msg

  def closure_pending(self) -> bool:
    fn = getattr(self.abi._lib, "bp_cu_closure_pending_v1", None)
    if fn is None:
      return False
    fn.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
    fn.restype = ctypes.c_int
    pending = ctypes.c_uint32()
    if fn(self.abi._sim, ctypes.byref(pending)) != abi.CN_OK:
      raise CaptureError("INCOMPLETE", "CU endpoint observation rejected")
    return bool(pending.value)


def _extract_tile_program_body(sealed_source: str) -> str:
  head = split_sealed_module(sealed_source)
  prefix = "builtin.module {\n"
  assert head.startswith(prefix), "unexpected sealed module prefix"
  return head[len(prefix) :]


def _build_multiwave_mlir(
  waves: list[WaveSpec],
  sealed_by_slot: dict[str, tuple[str, ExecTileGroupTask, dict[str, Any]]],
  *,
  context_name: str,
) -> tuple[str, dict[str, tuple[str, str]]]:
  """Build one nest.context executing arbitrary sequential/parallel waves with private L2 buffers.

  Returns `(mlir_source, wave_output_globals)` mapping `wave_id -> (global_name, output_label)`.
  """
  tile_progs: list[str] = []
  seen_syms: set[str] = set()
  for slot in sorted(sealed_by_slot):
    src, _, _ = sealed_by_slot[slot]
    sym = dispatch_symbol(src)
    if sym not in seen_syms:
      seen_syms.add(sym)
      tile_progs.append(_extract_tile_program_body(src))

  args_list: list[str] = []
  wave_meta: list[dict[str, Any]] = []
  wave_out_globals: dict[str, tuple[str, str]] = {}
  max_ctx = max(w.ctx for w in waves)
  total_l2 = 0
  for idx, w in enumerate(waves):
    src, task, kernel = sealed_by_slot[w.slot]
    sym = dispatch_symbol(src)
    (_, req, role) = collect_dispatches(task)[0]
    buffers = {b.slot: b for b in task.l2_buffers}
    views = [buffers[slot_name] for slot_name in role.actuals]
    if kernel.get("entry_class") == "cu_frame":
      ext_names = [b["name"] for b in kernel["setup_policy"]["bindings"]]
    else:
      ext_names = [v["handle"].upper() for v in (*kernel["ins"], *kernel["outs"])]
      # Legacy vme_frame uses MAT_A/MAT_B/MAT_C in bindings; map from task.global_inputs order
      g_names = [g.name for g in task.global_inputs]
      if len(g_names) == len(views):
        ext_names = g_names
    types = ["x".join((*map(str, b.dims), b.dtype)) for b in views]
    ins = [i for i, b in enumerate(views) if b.role == "in"]
    outs = [i for i, b in enumerate(views) if b.role == "out"]
    gnames = [f"w{idx}_{name}" for name in ext_names]
    for gname, ty in zip(gnames, types, strict=True):
      args_list.append(f"%{gname} : !nest.global_memref<{ty}>")
    assert len(outs) == 1
    wave_out_globals[w.wave_id] = (gnames[outs[0]], ext_names[outs[0]])
    assert task.resource_contract is not None
    total_l2 += task.resource_contract.l2_spm_bytes
    wave_meta.append(
      {
        "idx": idx,
        "wave": w,
        "sym": sym,
        "req": req,
        "views": views,
        "types": types,
        "ins": ins,
        "outs": outs,
        "gnames": gnames,
        "ext_names": ext_names,
      }
    )

  first_task = sealed_by_slot[waves[0].slot][1]
  first_contract = first_task.resource_contract
  assert first_contract is not None
  done_by_wave_id = {m["wave"].wave_id: f"%done_w{m['idx']}" for m in wave_meta}
  # Cap l2_spm_bytes to a safe multiple while keeping all waves within the 8 MiB L2 Arena.
  l2_budget = max(total_l2, 65536)
  lines = [
    "builtin.module {",
    *tile_progs,
    f"  nest.context @{context_name}({', '.join(args_list)}) placement = 1 "
    f"resource_contract = #nest.context_resources<l2_mode = {first_contract.l2_mode}, "
    f"allowed_profiles = {list(first_contract.allowed_profiles)}, "
    f"logical_tasks = {len(waves)}, l2_spm_bytes = {l2_budget}, "
    f"requested_contexts_per_tile = {max_ctx + 1}> {{",
  ]
  for m in wave_meta:
    idx = m["idx"]
    for i, (view, ty, gname) in enumerate(zip(m["views"], m["types"], m["gnames"], strict=True)):
      rank = len(view.dims)
      lines.append(
        f"    %gw{idx}v{i} = nest.subview %{gname} offsets = {[0] * rank} "
        f"sizes = {list(view.dims)} strides = {[1] * rank} : !nest.global_view<{ty}>"
      )
    for i, (view, ty) in enumerate(zip(m["views"], m["types"], strict=True)):
      lines.append(
        f'    %sw{idx}v{i} = nest.alloc slot = "sw{idx}v{i}" role = "{view.role}" '
        f'shape = {list(view.dims)} dtype = "{view.dtype}" alignment = {view.alignment} '
        f": !nest.l2_buffer<{ty}>"
      )
    for i in m["ins"]:
      lines.append(
        f"    %pw{idx}v{i} = nest.dma.prefetch.async %gw{idx}v{i} into %sw{idx}v{i}"
        f' : !nest.event<"pw{idx}v{i}">'
      )

  lines.append("    %tasks = nest.task.range from = 0 to = 1 : !nest.task_range")
  waits: list[str] = []
  for m in wave_meta:
    idx = m["idx"]
    w = m["wave"]
    slots = [f"%sw{idx}v{i}" for i in range(len(m["views"]))]
    deps = [f"%pw{idx}v{i}" for i in m["ins"]]
    if w.prev_wave_id is not None:
      deps.append(done_by_wave_id[w.prev_wave_id])
    lines.append(
      f"    %done_w{idx}, %rel_w{idx}, %rdy_w{idx} = nest.dispatch.tasks.async @{m['sym']} "
      f"l1_mode = {m['req'].requested_l1_mode} context = {w.ctx} tasks(%tasks) globals() "
      f"bindings({', '.join(slots)}) ins({', '.join(slots[i] for i in m['ins'])}) "
      f"outs({', '.join(slots[i] for i in m['outs'])}) "
      "signal_policy { input_released = #nest.aggregate<all_tasks>, "
      f"output_ready = #nest.aggregate<all_tasks> }} depends_on({', '.join(deps)}) "
      f': (!nest.event<"done_w{idx}">, !nest.event<"rel_w{idx}">, !nest.event<"rdy_w{idx}">)'
    )
    for i in m["ins"]:
      lines.append(f"    nest.release %sw{idx}v{i} depends_on(%pw{idx}v{i}, %rel_w{idx})")
    for i in m["outs"]:
      lines.append(
        f"    %st_w{idx}v{i} = nest.dma.store.async %sw{idx}v{i} into %gw{idx}v{i} "
        f'depends_on(%rdy_w{idx}) : !nest.event<"st_w{idx}v{i}">'
      )
      lines.append(f"    nest.release %sw{idx}v{i} depends_on(%st_w{idx}v{i})")
      waits.append(f"%st_w{idx}v{i}")
    waits.append(f"%done_w{idx}")

  lines.extend((f"    nest.await {', '.join(waits)}", "    nest.return", "  }", "}", ""))
  return "\n".join(lines), wave_out_globals


def _build_wave_hbm_bindings(
  waves: list[WaveSpec],
  releases_by_slot: dict[str, ProgramRelease],
  sealed_by_slot: dict[str, tuple[str, ExecTileGroupTask, dict[str, Any]]],
  *,
  base_iova: int = 0x400000,
) -> tuple[dict[str, GlobalBinding], dict[str, bytes]]:
  """Allocate strictly disjoint HBM regions above PROGRAM text (0x300000) for every wave."""
  cursor = base_iova
  bindings: dict[str, GlobalBinding] = {}
  inputs: dict[str, bytes] = {}
  for idx, w in enumerate(waves):
    rel = releases_by_slot[w.slot]
    _, task, _ = sealed_by_slot[w.slot]
    for g in task.global_inputs:
      orig = rel.bindings[g.name]
      gname = f"w{idx}_{g.name}"
      bindings[gname] = replace(orig, name=gname, base_iova=cursor)
      cursor += ((orig.size_bytes + 0xFFF) // 0x1000) * 0x1000
      if orig.permissions == "r":
        # Match WorkloadCase inputs by exact binding name or canonical A/B/X/MAT_A/MAT_B
        if g.name in w.case.inputs:
          blob = w.case.inputs[g.name]
        elif g.name == "MAT_A" and "A" in w.case.inputs:
          blob = w.case.inputs["A"]
        elif g.name == "MAT_B" and "B" in w.case.inputs:
          blob = w.case.inputs["B"]
        else:
          raise KeyError(f"missing input {g.name} for wave {w.wave_id}")
        if len(blob) != orig.size_bytes:
          raise ValueError(f"{w.wave_id}/{g.name}: {len(blob)} != {orig.size_bytes}")
        inputs[gname] = blob
  return bindings, inputs


def _cu_run_waves(
  *,
  workload: str,
  variant: str,
  target_name: str,
  library: Path,
  slot_packages: dict[str, Path],
  waves: list[WaveSpec],
  out: Path,
  replay: bool,
  budget: int = 800000,
  expected_cold_misses: int | None = None,
  expected_warm_or_shared: int | None = None,
  diagnostic_only: bool = False,
  output_label_map: dict[str, str] | None = None,
) -> dict[str, Any]:
  """Execute (paired normal/passive) or offline-replay one CU workload variant."""
  cfg_path = CONFIGS[target_name]
  target = yaml.safe_load(cfg_path.read_bytes())
  instances = int(target["capabilities"]["physical_instance_count"])
  verify_exec_receipt(library, target=target)

  releases_by_slot: dict[str, ProgramRelease] = {}
  sealed_by_slot: dict[str, tuple[str, ExecTileGroupTask, dict[str, Any]]] = {}
  progress_by_slot: dict[str, dict[str, Any]] = {}
  for slot, pkg_dir in sorted(slot_packages.items()):
    rel = load_program_release(pkg_dir / "release.yaml", pkg_dir, config_path=cfg_path)
    releases_by_slot[slot] = rel
    img = rel.packages[slot]
    (kernel,) = img.to_dict()["binding_manifest"]["kernels"]
    sealed = parse_compiled_program((pkg_dir / slot / "compiled_program.json").read_text(encoding="utf-8"))
    assert isinstance(sealed.entry, ExecTileGroupTask)
    sealed_by_slot[slot] = (sealed.source_ir, sealed.entry, kernel)
    prog_rep = parse_strict((pkg_dir / slot / "cu_progress.json").read_text(encoding="utf-8"))
    if report_digest(prog_rep) != kernel["cu_progress"]["sha256"]:
      raise CaptureError("input_error", f"{workload}/{variant}: cu_progress digest mismatch")
    progress_by_slot[slot] = prog_rep

  source, wave_out_globals = _build_multiwave_mlir(
    waves, sealed_by_slot, context_name=f"wl_{workload}_{variant}"
  )
  hbm_bindings, seed_inputs = _build_wave_hbm_bindings(waves, releases_by_slot, sealed_by_slot)
  if len(slot_packages) == 1:
    sole_slot = next(iter(slot_packages))
    sole_rel = releases_by_slot[sole_slot]
    composed_rel = sole_rel
    projections = tuple(project_exec(p, target=target, program_epoch=0) for p in sole_rel.packages.values())
  else:
    composed_rel = compose_exec_releases(
      {slot: releases_by_slot[slot] for slot in ("A", "B")}, hbm_bindings
    )
    projections = tuple(
      project_exec(p, target=target, program_epoch=0) for p in composed_rel.packages.values()
    )
  hw, program, entry = compile_schedule(source, target, hbm_bindings)

  # Map each wave to its expected output label & bytes
  expected_outputs: dict[str, bytes] = {}
  wave_output_info: list[tuple[WaveSpec, str, str]] = []
  for w in waves:
    gname, ext_name = wave_out_globals[w.wave_id]
    label = output_label_map[w.wave_id] if output_label_map else f"{w.wave_id}_{ext_name}"
    expected_outputs[label] = w.case.outputs["Y"]
    wave_output_info.append((w, gname, label))

  expected_retires = sum(sum(progress_by_slot[w.slot]["effective_forms"].values()) for w in waves)
  useful_macs = sum(w.case.useful_macs for w in waves)

  first_pkg_dir = slot_packages[min(slot_packages)]
  scenario_id = {
    "schema": "cn_cu_workload_run/v1",
    "workload": workload,
    "variant": variant,
    "target": target_name,
    "instances": instances,
    "slots": {slot: releases_by_slot[slot].packages[slot].package_hash for slot in sorted(slot_packages)},
    "waves": [
      {"id": w.wave_id, "ctx": w.ctx, "slot": w.slot, "case": w.case.name, "prev": w.prev_wave_id}
      for w in waves
    ],
    "schedule_sha256": program.source_hash,
  }
  identity = capture_inputs(library, cfg_path, first_pkg_dir, 0, seed_inputs, scenario_id, W5_MATMUL_DUAL)

  def _run_one(dest: Path, normal_dir: Path | None) -> dict[str, Any]:
    dest.mkdir(parents=True)
    port = _WindowPort(library, dest, exec_projections=projections, exec_target=target)
    store = ByteStore()
    try:
      first = int(port.abi.status().posedge_count) + 1
      if normal_dir is not None:
        limits = N1_LIMITS | {
          "max_edge_records": instances * N1_LIMITS["max_edge_records"],
          "max_total_bytes": instances * (512 << 20),
          "max_row_bytes": instances * N1_LIMITS["max_row_bytes"],
        }
        start_passive(port.abi, dest, normal_dir, identity, limits)
      group = TileGroup(
        hw,
        context_count=target["capabilities"]["context_count"],
        backend_kind="rtl",
        byte_store=store,
        boundary_ports={0: port},
      )
      cycle = 0
      while not group.profile_controller.initialized:
        group.profile_controller.step(cycle)
        cycle += 1
      group.begin_launch(program, hbm_bindings)
      prepared = prepare_exec_program_release(composed_rel, port=port, target=target, hbm=group.hbm)
      identities = prepared.attach(group.program_table, 0)
      dispatches = collect_dispatches(entry)
      assert len(dispatches) == len(waves)
      for (_ord, _req, role), w in zip(dispatches, waves, strict=True):
        group.admission.register_launch(
          entry.binding_id,
          role_id=role.role_id,
          identity=identities[w.slot],
          descriptors=tuple(launch_descriptors(role)),
        )
      for name, blob in seed_inputs.items():
        store.seed_hbm(hbm_bindings[name].base_iova, blob)
      store.validate_seed_coverage()
      group.load_task(entry, input_bindings=hbm_bindings)

      admissions: dict[tuple[int, int], dict[str, Any]] = {}
      role_to_wave = {role.role_id: w for (_o, _r, role), w in zip(dispatches, waves, strict=True)}
      owner_to_wave: dict[tuple[int, int], WaveSpec] = {}

      def observe(_c: int, machine: Any) -> None:
        for ticket in machine.admission.tickets.values():
          key = (ticket.ctx_slot, ticket.ctx_generation)
          if ticket.accepted and key not in admissions and ticket.arena_alloc_gen is not None:
            admissions[key] = admission_record(ticket)
            owner_to_wave[key] = role_to_wave[ticket.route.binding.role_id]

      window = drive_group(
        group,
        {0: port},
        cycle,
        budget,
        after_step=observe,
        closure_pending=port.closure_pending if instances >= 2 else None,
      )
      if window.incomplete is not None:
        raise CaptureError("INCOMPLETE", f"{workload}/{variant}: {window.incomplete}")
      faults = _fault_records(group)
      residual = _residual_pending(group, {0: port})
      if faults or residual or port.observer_errors or len(admissions) != len(waves):
        raise CaptureError(
          "FAIL", f"{workload}/{variant}: faults={faults} residual={residual} adm={len(admissions)}"
        )
      results = []
      while (res := port.read_vme_result()) is not None:
        results.append(res)
      setups_by_owner = {
        (adm["owner"]["ctx_slot"], adm["owner"]["ctx_generation"]): next(
          p.identity
          for p in projections
          if p.identity.package_hash
          == bytes.fromhex(
            releases_by_slot[owner_to_wave[(adm["owner"]["ctx_slot"], adm["owner"]["ctx_generation"])].slot]
            .packages[owner_to_wave[(adm["owner"]["ctx_slot"], adm["owner"]["ctx_generation"])].slot]
            .package_hash
          )
        )
        for adm in admissions.values()
      }
      # Record per-ticket flags directly from hardware VME result snapshots
      flags_out: list[dict[str, int]] = []
      for r in results:
        key = (int(r.ctx_slot), int(r.ctx_generation))
        if key not in admissions:
          fail(f"{workload}/{variant}: flag snapshot for unknown owner {key}")
        _ = setups_by_owner[key]
        flags_out.append(
          {
            "ctx_slot": int(r.ctx_slot),
            "ctx_generation": int(r.ctx_generation),
            "vme": int(r.vme_flags),
            "rvv": int(r.rvv_flags),
          }
        )
      outputs_raw: dict[str, bytes] = {}
      for _w, gname, label in wave_output_info:
        b = hbm_bindings[gname]
        outputs_raw[label] = store.read_hbm(b.base_iova, b.size_bytes)

      task_window = port.task_window()
      pt_counters = group.program_table.counters()
      adm_by_owner = {(rec["ctx_slot"], rec["ctx_generation"]): rec["edge"] for rec in port.admission_edges}
      wave_windows: list[dict[str, Any]] = []
      for owner_key, w in sorted(owner_to_wave.items(), key=lambda kv: adm_by_owner[kv[0]]):
        a_edge = adm_by_owner[owner_key]
        k_edge = port.write_ack_by_owner[owner_key]
        wave_windows.append(
          {
            "wave_id": w.wave_id,
            "ctx_slot": owner_key[0],
            "ctx_generation": owner_key[1],
            "blocks": w.case.blocks,
            "useful_macs": w.case.useful_macs,
            "admission_edge": a_edge,
            "final_l2_ack_edge": k_edge,
            "edges": k_edge - a_edge + 1,
          }
        )
      save_window(
        dest,
        passive=normal_dir is not None,
        inputs=identity,
        admissions=list(admissions.values()),
        first_edge=first,
        window=window,
        flags=flags_out,
        outputs=outputs_raw,
      )
      arch_rvv_by_owner: dict[tuple[int, int], int] = dict.fromkeys(admissions, 0)
      for _e, rec in window.retirements:
        key = (rec.field("ctx_slot"), rec.field("ctx_generation"))
        if rec.field("flags_valid"):
          arch_rvv_by_owner[key] |= rec.field("fflags") & 0x1F
      arch_retire_rvv_flags = [
        {"ctx_slot": c, "ctx_generation": g, "rvv": rvv_f}
        for (c, g), rvv_f in sorted(arch_rvv_by_owner.items())
      ]
      services = {
        "requests": port.requests,
        "task_events": port.task_events,
        "faults": faults,
        "retirements": len(window.retirements),
        "retirement_identity_sha256": retirement_identity(window.retirements),
        "arch_retire_rvv_flags": arch_retire_rvv_flags,
        "residual_pending": residual,
        "unclosed": window.unclosed,
        "cycles": window.end_cycle,
        "program_residency": {
          "cold_misses": int(pt_counters.get("cold_misses", 0)),
          "warm_hits": int(pt_counters.get("warm_hits", 0)),
          "shared_installs": int(pt_counters.get("shared_installs", 0)),
        },
        "task_window": task_window,
        "wave_windows": wave_windows,
      }
      _write_json(dest / "services.json", services)
      return services
    finally:
      port.close()

  if not replay:
    s_norm = _run_one(out / "normal", None)
    s_pass = _run_one(out / "passive", out / "normal")
    if s_norm != s_pass:
      fail(f"{workload}/{variant}: passive observation perturbed services.json")
  rep = grade_cu_workload_run(
    out / "normal",
    out / "passive",
    workload=workload,
    variant=variant,
    target_name=target_name,
    instances=instances,
    expected_outputs=expected_outputs,
    expected_flags_by_wave=_expected_flags(waves),
    useful_macs=useful_macs,
    expected_retirements=expected_retires,
    expected_identity=identity,
    expected_cold_misses=expected_cold_misses,
    expected_warm_or_shared=expected_warm_or_shared,
    diagnostic_only=diagnostic_only,
  )
  if not replay:
    _write_json(out / "report.json", rep)
  else:
    published = parse_strict((out / "report.json").read_text(encoding="utf-8"))
    if published != rep:
      fail(f"{workload}/{variant}: offline replay report differs from published report.json")
  return rep


def _legacy_cs1_run_waves(
  *,
  workload: str,
  stage: str,
  library: Path,
  package_dir: Path,
  waves: list[WaveSpec],
  out: Path,
  replay: bool,
  is_vme: bool,
  budget: int = 200000,
  expected_cold_misses: int = 1,
  expected_warm_or_shared: int = 0,
  output_label_map: dict[str, str] | None = None,
) -> dict[str, Any]:
  """Run or offline-replay legacy `cs1_c2` (`vme_frame` or `rvv_frame`) waves with L2-ACK edge tracking."""
  cfg_path = CONFIGS["cs1_c2"]
  rel = load_program_release(package_dir / "release.yaml", package_dir, config_path=cfg_path)
  img = rel.packages["A"]
  (kernel,) = img.to_dict()["binding_manifest"]["kernels"]
  sealed = parse_compiled_program((package_dir / "A/compiled_program.json").read_text(encoding="utf-8"))
  assert isinstance(sealed.entry, ExecTileGroupTask)
  releases_by_slot = {"A": rel}
  sealed_by_slot = {"A": (sealed.source_ir, sealed.entry, kernel)}
  source, wave_out_globals = _build_multiwave_mlir(
    waves, sealed_by_slot, context_name=f"cs1_{workload}_{stage}"
  )
  hbm_bindings, seed_inputs = _build_wave_hbm_bindings(waves, releases_by_slot, sealed_by_slot)
  hw = HardwareConfig().with_overrides(num_tiles=1)
  sim = SimConfig(fidelity="full_memory", context_count=2)
  program = compile_program(parse_workload_ir(source), hw, sim, binding_assumptions=hbm_bindings)
  entry = load_program(program, hw, sim, actual_bindings=hbm_bindings).compiled.entry
  assert isinstance(entry, ExecTileGroupTask)

  expected_outputs: dict[str, bytes] = {}
  wave_output_info: list[tuple[WaveSpec, str, str]] = []
  for w in waves:
    gname, ext_name = wave_out_globals[w.wave_id]
    label = output_label_map[w.wave_id] if output_label_map else f"{w.wave_id}_{ext_name}"
    expected_outputs[label] = w.case.outputs["Y"]
    wave_output_info.append((w, gname, label))

  build_meta = parse_strict((library.parent / "build_meta.json").read_text(encoding="utf-8"))
  identity = {
    "schema": "cn_cs1_workload_identity/v1",
    "workload": workload,
    "stage": stage,
    "target": "cs1_c2",
    "library_sha256": build_meta["library_sha256"],
    "package_hash": img.package_hash,
    "schedule_sha256": program.source_hash,
    "inputs_sha256": {k: hashlib.sha256(v).hexdigest() for k, v in sorted(seed_inputs.items())},
  }

  if not replay:
    out.mkdir(parents=True, exist_ok=True)
    port_kwargs: dict[str, Any] = (
      {"vme_setups": (trusted_vme_setup_for(img),)} if is_vme else {"setups": (trusted_setup_for(img),)}
    )
    port = _WindowPort(library, out, **port_kwargs)
    store = ByteStore()
    try:
      first = int(port.abi.status().posedge_count) + 1
      group = TileGroup(hw, context_count=2, backend_kind="rtl", byte_store=store, boundary_ports={0: port})
      cycle = 0
      while not group.profile_controller.initialized:
        group.profile_controller.step(cycle)
        cycle += 1
      group.begin_launch(program, hbm_bindings)
      prepared = prepare_program_release(rel, hbm=group.hbm)
      identities = prepared.attach(group.program_table, 0)
      dispatches = collect_dispatches(entry)
      for (_ord, _req, role), _w in zip(dispatches, waves, strict=True):
        group.admission.register_launch(
          entry.binding_id,
          role_id=role.role_id,
          identity=identities["A"],
          descriptors=tuple(launch_descriptors(role)),
        )
      for name, blob in seed_inputs.items():
        store.seed_hbm(hbm_bindings[name].base_iova, blob)
      store.validate_seed_coverage()
      group.load_task(entry, input_bindings=hbm_bindings)

      admissions: dict[tuple[int, int], dict[str, Any]] = {}
      role_to_wave = {role.role_id: w for (_o, _r, role), w in zip(dispatches, waves, strict=True)}
      owner_to_wave: dict[tuple[int, int], WaveSpec] = {}

      def observe(_c: int, machine: Any) -> None:
        for ticket in machine.admission.tickets.values():
          key = (ticket.ctx_slot, ticket.ctx_generation)
          if ticket.accepted and key not in admissions and ticket.arena_alloc_gen is not None:
            admissions[key] = admission_record(ticket)
            owner_to_wave[key] = role_to_wave[ticket.route.binding.role_id]

      window = drive_group(group, {0: port}, cycle, budget, after_step=observe)
      if window.incomplete is not None:
        raise CaptureError("INCOMPLETE", f"cs1/{workload}/{stage}: {window.incomplete}")
      faults = _fault_records(group)
      residual = _residual_pending(group, {0: port})
      if faults or residual or port.observer_errors or len(admissions) != len(waves):
        raise CaptureError("FAIL", f"cs1/{workload}/{stage}: faults={faults} residual={residual}")
      by_owner_flags: dict[tuple[int, int], int] = dict.fromkeys(admissions, 0)
      for _e, rec in window.retirements:
        key = (rec.field("ctx_slot"), rec.field("ctx_generation"))
        if rec.field("flags_valid"):
          by_owner_flags[key] |= rec.field("fflags") & 0x1F
      arch_retire_rvv_flags = [
        {"ctx_slot": c, "ctx_generation": g, "rvv": rvv_f}
        for (c, g), rvv_f in sorted(by_owner_flags.items())
      ]
      flags_out: list[dict[str, int]] = []
      if is_vme:
        while (r := port.read_vme_result()) is not None:
          flags_out.append(
            {
              "ctx_slot": int(r.ctx_slot),
              "ctx_generation": int(r.ctx_generation),
              "vme": int(r.vme_flags),
              "rvv": int(r.rvv_flags),
            }
          )
      else:
        for (c, g), rvv_f in sorted(by_owner_flags.items()):
          flags_out.append({"ctx_slot": c, "ctx_generation": g, "vme": 0, "rvv": rvv_f})

      outputs_raw = {
        label: store.read_hbm(hbm_bindings[gname].base_iova, hbm_bindings[gname].size_bytes)
        for _w, gname, label in wave_output_info
      }
      task_window = port.task_window()
      pt_counters = group.program_table.counters()
      adm_by_owner = {(rec["ctx_slot"], rec["ctx_generation"]): rec["edge"] for rec in port.admission_edges}
      wave_windows = []
      for owner_key, w in sorted(owner_to_wave.items(), key=lambda kv: adm_by_owner[kv[0]]):
        a_edge = adm_by_owner[owner_key]
        k_edge = port.write_ack_by_owner[owner_key]
        wave_windows.append(
          {
            "wave_id": w.wave_id,
            "ctx_slot": owner_key[0],
            "ctx_generation": owner_key[1],
            "blocks": w.case.blocks,
            "useful_macs": w.case.useful_macs,
            "admission_edge": a_edge,
            "final_l2_ack_edge": k_edge,
            "edges": k_edge - a_edge + 1,
          }
        )
      save_window(
        out,
        passive=False,
        inputs=identity,
        admissions=list(admissions.values()),
        first_edge=first,
        window=window,
        flags=flags_out,
        outputs=outputs_raw,
      )
      _write_json(
        out / "services.json",
        {
          "retirements": len(window.retirements),
          "arch_retire_rvv_flags": arch_retire_rvv_flags,
          "cycles": window.end_cycle,
          "faults": faults,
          "residual_pending": residual,
          "unclosed": window.unclosed,
          "program_residency": {
            "cold_misses": int(pt_counters.get("cold_misses", 0)),
            "warm_hits": int(pt_counters.get("warm_hits", 0)),
            "shared_installs": int(pt_counters.get("shared_installs", 0)),
          },
          "task_window": task_window,
          "wave_windows": wave_windows,
        },
      )
    finally:
      port.close()

  # Offline grading of legacy cs1_c2 run
  window_doc = parse_strict((out / "window.json").read_text(encoding="utf-8"))
  services_doc = parse_strict((out / "services.json").read_text(encoding="utf-8"))
  manifest_doc = parse_strict((out / "manifest.json").read_text(encoding="utf-8"))
  if manifest_doc != (
    identity | {"mode": "normal", "nonce": manifest_doc["nonce"], "admissions": window_doc["admissions"]}
  ):
    raise CaptureError("input_error", f"cs1/{workload}/{stage}: manifest mismatch")
  if services_doc["faults"] or services_doc["residual_pending"] or services_doc["unclosed"]:
    fail(f"cs1/{workload}/{stage}: unclosed or faulted")
  for label, expected_bytes in expected_outputs.items():
    actual_bytes = (out / f"{label}.bin").read_bytes()
    if actual_bytes != expected_bytes:
      fail(f"cs1/{workload}/{stage}: {label}.bin differs from independent C047/C049 oracle")
  verify_wave_flags(
    label=f"cs1/{workload}/{stage}",
    run_dir=out,
    window=window_doc,
    services=services_doc,
    expected_by_wave=_expected_flags(waves),
  )
  residency = services_doc["program_residency"]
  warm_or_shared = residency["warm_hits"] + residency["shared_installs"]
  if residency["cold_misses"] != expected_cold_misses or warm_or_shared != expected_warm_or_shared:
    fail(
      f"cs1/{workload}/{stage}: residency {residency} != "
      f"(cold={expected_cold_misses}, warm+shared={expected_warm_or_shared})"
    )

  first = int(window_doc["first_edge"])
  last = int(window_doc["status"]["0"]["posedge_count"])
  tw = services_doc["task_window"]
  rep = {
    "schema": "cn_cs1_workload_report/v1",
    "verdict": "PASS",
    "workload": workload,
    "stage": stage,
    "target": "cs1_c2",
    "threshold_evaluated": False,
    "perf_verdict": "facts_only",
    "perf_reason": "CU_NO_REGISTERED_THRESHOLD",
    "first_edge": first,
    "last_edge": last,
    "observation_window_edges": last - first + 1,
    "admission_edge": int(tw["admission_edge"]),
    "final_l2_ack_edge": int(tw["final_l2_ack_edge"]),
    "task_window_edges": int(tw["task_window_edges"]),
    "group_cycles": int(services_doc["cycles"]),
    "retirements": int(services_doc["retirements"]),
    "useful_macs": sum(w.case.useful_macs for w in waves),
    "program_residency": residency,
    "wave_windows": services_doc["wave_windows"],
    "outputs_sha256": {k: hashlib.sha256(v).hexdigest() for k, v in expected_outputs.items()},
    "frozen_rtl_bug_witness": [],
  }
  if not replay:
    _write_json(out / "report.json", rep)
  else:
    if parse_strict((out / "report.json").read_text(encoding="utf-8")) != rep:
      fail(f"cs1/{workload}/{stage}: replay differs from published report.json")
  return rep


def _run_rvv_steady_4k(
  *,
  case_label: str,
  contexts: tuple[int, ...],
  pkg_dir: Path,
  library: Path,
  out: Path,
  replay: bool,
  budget: int = 300000,
  passive_nonce: str | None = None,
  integer_widen: bool = False,
) -> dict[str, Any]:
  """Run paired normal/passive `rvv_fadd_4096` on `cu_c2_n3` + T011 Phase A attribution."""
  n3_target = yaml.safe_load(CONFIGS["cu_c2_n3"].read_bytes())
  verify_exec_receipt(library, target=n3_target)
  build_meta = parse_strict((library.parent / "build_meta.json").read_text(encoding="utf-8"))
  rel = load_program_release(pkg_dir / "release.yaml", pkg_dir, config_path=CONFIGS["cs1_c2"])
  slot_freeze = parse_strict((pkg_dir / "slot_freeze.json").read_text(encoding="utf-8"))
  img = rel.packages["A"]
  (kernel,) = img.to_dict()["binding_manifest"]["kernels"]
  sealed = parse_compiled_program((pkg_dir / "A/compiled_program.json").read_text(encoding="utf-8"))
  assert isinstance(sealed.entry, ExecTileGroupTask)

  cases = {ctx: rvv_steady_4k_case(ctx) for ctx in contexts}
  if integer_widen:
    cases = {ctx: widened_add(case) for ctx, case in cases.items()}
  waves = [
    WaveSpec(
      wave_id=f"ctx{ctx}",
      ctx=ctx,
      slot="A",
      case=WorkloadCase(
        name=cases[ctx].name,
        inputs=cases[ctx].input_bytes,
        outputs={"Y": cases[ctx].expected_output_bytes},
        vme_flags=0,
        rvv_flags=cases[ctx].rvv_flags_delta,
        useful_macs=0,
        blocks=1,
      ),
    )
    for ctx in contexts
  ]
  source, wave_out_globals = _build_multiwave_mlir(
    waves, {"A": (sealed.source_ir, sealed.entry, kernel)}, context_name=f"rvv4k_{case_label}"
  )
  hbm_bindings, seed_inputs = _build_wave_hbm_bindings(
    waves, {"A": rel}, {"A": (sealed.source_ir, sealed.entry, kernel)}
  )
  hw = HardwareConfig().with_overrides(num_tiles=1)
  sim = SimConfig(fidelity="full_memory", context_count=2)
  program = compile_program(parse_workload_ir(source), hw, sim, binding_assumptions=hbm_bindings)
  entry = load_program(program, hw, sim, actual_bindings=hbm_bindings).compiled.entry
  assert isinstance(entry, ExecTileGroupTask)

  identity = {
    "schema": PURE_IDENTITY_SCHEMA,
    "case": case_label,
    "target": "cu_c2_n3",
    "library_sha256": build_meta["library_sha256"],
    "package_hash": img.package_hash,
    "schedule_sha256": program.source_hash,
    "contexts": list(contexts),
    "inputs_sha256": {k: hashlib.sha256(v).hexdigest() for k, v in sorted(seed_inputs.items())},
  }

  def _one_pass(dest: Path, *, passive: bool) -> None:
    dest.mkdir(parents=True)
    cm = probe_env(dest / "probe") if passive else contextlib.nullcontext()
    with cm:
      port = _WindowPort(library, dest, setups=(trusted_setup_for(img),))
      store = ByteStore()
      try:
        first = int(port.abi.status().posedge_count) + 1
        group = TileGroup(
          hw, context_count=2, backend_kind="rtl", byte_store=store, boundary_ports={0: port}
        )
        cycle = 0
        while not group.profile_controller.initialized:
          group.profile_controller.step(cycle)
          cycle += 1
        group.begin_launch(program, hbm_bindings)
        prepared = prepare_program_release(rel, hbm=group.hbm)
        identities = prepared.attach(group.program_table, 0)
        dispatches = collect_dispatches(entry)
        for (_ord, _req, role), _w in zip(dispatches, waves, strict=True):
          group.admission.register_launch(
            entry.binding_id,
            role_id=role.role_id,
            identity=identities["A"],
            descriptors=tuple(launch_descriptors(role)),
          )
        for name, blob in seed_inputs.items():
          store.seed_hbm(hbm_bindings[name].base_iova, blob)
        store.validate_seed_coverage()
        group.load_task(entry, input_bindings=hbm_bindings)

        admissions: dict[tuple[int, int], dict[str, Any]] = {}

        def observe(_c: int, machine: Any) -> None:
          for ticket in machine.admission.tickets.values():
            key = (ticket.ctx_slot, ticket.ctx_generation)
            if ticket.accepted and key not in admissions and ticket.arena_alloc_gen is not None:
              admissions[key] = admission_record(ticket)

        window = drive_group(group, {0: port}, cycle, budget, after_step=observe)
        if window.incomplete is not None:
          raise CaptureError("INCOMPLETE", f"rvv_steady/{case_label}: {window.incomplete}")
        by_owner_flags: dict[tuple[int, int], int] = dict.fromkeys(admissions, 0)
        for _e, rec in window.retirements:
          key = (rec.field("ctx_slot"), rec.field("ctx_generation"))
          if rec.field("flags_valid"):
            by_owner_flags[key] |= rec.field("fflags") & 0x1F
        flags_out = [
          {"ctx_slot": c, "ctx_generation": g, "vme": 0, "rvv": rvv_f}
          for (c, g), rvv_f in sorted(by_owner_flags.items())
        ]
        outputs_raw = {}
        for ctx in contexts:
          gname, _ = wave_out_globals[f"ctx{ctx}"]
          b = hbm_bindings[gname]
          outputs_raw[f"ctx{ctx}_Y"] = store.read_hbm(b.base_iova, b.size_bytes)

        manifest = identity | {
          "mode": "passive" if passive else "normal",
          "nonce": passive_nonce if passive and passive_nonce is not None else uuid4().hex,
          "admissions": list(admissions.values()),
        }
        _write_json(dest / "manifest.json", manifest)
        for label, blob in outputs_raw.items():
          (dest / f"{label}.bin").write_bytes(blob)
        (dest / "retirements.jsonl").write_bytes(window.retire_bytes())
        _write_json(
          dest / "window.json",
          {
            "admissions": list(admissions.values()),
            "first_edge": first,
            "status": window.status,
            "group_end_cycle": window.end_cycle,
            "flags": flags_out,
            "outputs": {k: hashlib.sha256(v).hexdigest() for k, v in outputs_raw.items()},
            "closed": window.credit_closed
            and window.seq_closed
            and window.staged_clear
            and not window.unclosed,
            "incomplete": window.incomplete,
          },
        )
        _write_json(
          dest / "services.json",
          {
            "retirements": len(window.retirements),
            "cycles": window.end_cycle,
            "task_window": port.task_window(),
          },
        )
      finally:
        port.close()

  if not replay:
    _one_pass(out / "normal", passive=False)
    _one_pass(out / "passive", passive=True)
  if passive_nonce is not None:
    manifest = parse_strict((out / "passive/manifest.json").read_text(encoding="utf-8"))
    if manifest.get("nonce") != passive_nonce:
      raise CaptureError("input_error", f"{case_label}: passive nonce differs from invocation")

  text_base = int(img.view["image"]["link_layout"]["text_base"])
  rep = grade_rvv_steady_4k(
    out / "normal",
    out / "passive",
    expected_cases=cases,
    programs=dict.fromkeys(contexts, (text_base, img.text)),
    expected_identity=identity,
    slot_freezes=dict.fromkeys(contexts, slot_freeze),
    target_name="cu_c2_n3",
    require_distinct_dual=(len(contexts) == 2),
  )
  if not replay:
    _write_json(out / "report.json", rep)
  else:
    if parse_strict((out / "report.json").read_text(encoding="utf-8")) != rep:
      fail(f"rvv_steady/{case_label}: replay differs from published report.json")
  return rep


# ---------------------------------------------------------------------------
# Suite Entrypoints
# ---------------------------------------------------------------------------
def run_dense_steady(builds: Path, packages: Path, out: Path, *, replay: bool) -> dict[str, Any]:
  pair_cases = dense_steady_pair_cases()
  # B (cu_c2_n1): 8 sequential two-block waves on ctx0 (1 cold + 7 warm = 16 blocks, 1,048,576 MACs)
  waves_seq = [
    WaveSpec(f"p{i}", 0, "A", pair_cases[i], prev_wave_id=(f"p{i - 1}" if i > 0 else None))
    for i in range(8)
  ]
  rep_b = _cu_run_waves(
    workload="dense_steady",
    variant="B_n1_1vme",
    target_name="cu_c2_n1",
    library=builds / "cu_c2_n1/libcn_cosim.so",
    slot_packages={"A": packages / "cu_c2_n1/cu_dense_k256_n1"},
    waves=waves_seq,
    out=out / "B_n1_1vme",
    replay=replay,
    expected_cold_misses=1,
    expected_warm_or_shared=7,
  )
  # pool_control (cu_c2_n2): 4 waves on ctx0 + 4 waves on ctx1 concurrently (2 VME instances, 16 blocks)
  waves_n2 = [
    *[
      WaveSpec(f"p{i}", 0, "A", pair_cases[i], prev_wave_id=(f"p{i - 1}" if i > 0 else None))
      for i in range(4)
    ],
    *[
      WaveSpec(f"p{i}", 1, "A", pair_cases[i], prev_wave_id=(f"p{i - 1}" if i > 4 else None))
      for i in range(4, 8)
    ],
  ]
  rep_n2 = _cu_run_waves(
    workload="dense_steady",
    variant="pool_control_n2_2vme",
    target_name="cu_c2_n2",
    library=builds / "cu_c2_n2/libcn_cosim.so",
    slot_packages={"A": packages / "cu_c2_n2/cu_dense_k256_n2"},
    waves=waves_n2,
    out=out / "pool_control_n2_2vme",
    replay=replay,
    expected_cold_misses=1,
    expected_warm_or_shared=7,
  )
  # C_pair (cu_c2_n3, task_pairs=2): 8 sequential waves on ctx0 (2 VME instances per Task, 16 blocks)
  rep_c_pair = _cu_run_waves(
    workload="dense_steady",
    variant="C_n3_pair_2vme",
    target_name="cu_c2_n3",
    library=builds / "cu_c2_n3/libcn_cosim.so",
    slot_packages={"A": packages / "cu_c2_n3/cu_dense_k256_pair_n3"},
    waves=waves_seq,
    out=out / "C_n3_pair_2vme",
    replay=replay,
    expected_cold_misses=1,
    expected_warm_or_shared=7,
  )
  # C_3vme (cu_c2_n3, asymmetric 3-VME): ctx0 5 waves (Slot A) + ctx1 3 waves (Slot B)
  waves_c3 = [
    *[
      WaveSpec(f"p{i}", 0, "A", pair_cases[i], prev_wave_id=(f"p{i - 1}" if i > 0 else None))
      for i in range(5)
    ],
    *[
      WaveSpec(f"p{i}", 1, "B", pair_cases[i], prev_wave_id=(f"p{i - 1}" if i > 5 else None))
      for i in range(5, 8)
    ],
  ]
  rep_c_3vme = _cu_run_waves(
    workload="dense_steady",
    variant="C_n3_3vme",
    target_name="cu_c2_n3",
    library=builds / "cu_c2_n3/libcn_cosim.so",
    slot_packages={
      "A": packages / "cu_c2_n3/cu_dense_k256_pair_n3",
      "B": packages / "cu_c2_n3/cu_dense_k256_n3",
    },
    waves=waves_c3,
    out=out / "C_n3_3vme",
    replay=replay,
    expected_cold_misses=2,
    expected_warm_or_shared=6,
  )
  # Cross-check identical outputs across all 4 variants
  all_reps = {
    "B_n1_1vme": rep_b,
    "pool_control_n2_2vme": rep_n2,
    "C_n3_pair_2vme": rep_c_pair,
    "C_n3_3vme": rep_c_3vme,
  }
  ref_out = rep_b["outputs_sha256"]
  for name, r in all_reps.items():
    if r["outputs_sha256"] != ref_out:
      fail(f"dense_steady/{name}: 16-block output digests differ from B baseline")
  b_edges = rep_b["task_window_edges"]
  summary = {
    "schema": "cn_cu_dense_steady_suite/v1",
    "verdict": "PASS",
    "workload": "dense_steady",
    "shape": {"m": 16, "n": 16, "k": 256, "output_blocks": 16, "useful_macs": 1048576},
    "threshold_evaluated": False,
    "perf_verdict": "facts_only",
    "perf_reason": "CU_NO_REGISTERED_THRESHOLD",
    "A_legacy_note": (
      "Variant A (cs1_c2) has no K=256 vme_frame kernel in frozen cs1_reference.yaml "
      "(only K=32 matmul_kblock)."
    ),
    "comparison": {
      name: {
        "task_window_edges": r["task_window_edges"],
        "effective_macs_per_task_edge": r["effective_macs_per_task_edge"],
        "speedup_vs_B": round(b_edges / r["task_window_edges"], 6),
        "steady_window": r["steady_window"],
        "program_residency": r["program_residency"],
        "multi_vme_concurrent_edges": r["vme_edges"]["multi_vme_concurrent_edges"],
        "triple_vme_concurrent_edges": r["vme_edges"]["triple_vme_concurrent_edges"],
      }
      for name, r in all_reps.items()
    },
    "variants": all_reps,
  }
  if not replay:
    _write_json(out / "summary.json", summary)
  return summary


def run_short_tail(builds: Path, packages: Path, out: Path, *, replay: bool) -> dict[str, Any]:
  # Variant A (cs1_c2): real sealed matmul_kblock_tail (12x11x5, 660 MACs), cold + warm
  tail_ref = short_tail_legacy_case()
  tail_case = WorkloadCase(
    name="matmul_kblock_tail",
    inputs={"MAT_A": tail_ref.input_bytes["MAT_A"], "MAT_B": tail_ref.input_bytes["MAT_B"]},
    outputs={"Y": tail_ref.expected_output_bytes},
    vme_flags=tail_ref.vme_flags_delta,
    rvv_flags=tail_ref.rvv_flags_delta,
    useful_macs=660,
    blocks=1,
  )
  waves_a = [WaveSpec("cold", 0, "A", tail_case), WaveSpec("warm", 0, "A", tail_case, prev_wave_id="cold")]
  rep_a = _legacy_cs1_run_waves(
    workload="short_tail",
    stage="A_matmul_kblock_tail",
    library=builds / "cs1_c2/libcn_cosim.so",
    package_dir=packages / "cs1_c2/matmul_kblock_tail",
    waves=waves_a,
    out=out / "A_matmul_kblock_tail",
    replay=replay,
    is_vme=True,
    expected_cold_misses=1,
    expected_warm_or_shared=1,
  )
  # Diagnostic-only CU short-K controls (NOT short_tail 12x11x5!)
  ctrl = short_k_ctrl_case()
  waves_ctrl = [WaveSpec("cold", 0, "A", ctrl), WaveSpec("warm", 0, "A", ctrl, prev_wave_id="cold")]
  rep_b_ctrl = _cu_run_waves(
    workload="cu_short_k_ctrl",
    variant="B_diagnostic_only",
    target_name="cu_c2_n1",
    library=builds / "cu_c2_n1/libcn_cosim.so",
    slot_packages={"A": packages / "cu_c2_n1/cu_short_k_ctrl_n1"},
    waves=waves_ctrl,
    out=out / "B_short_k_ctrl_diagnostic",
    replay=replay,
    expected_cold_misses=1,
    expected_warm_or_shared=1,
    diagnostic_only=True,
  )
  rep_c_ctrl = _cu_run_waves(
    workload="cu_short_k_ctrl",
    variant="C_diagnostic_only",
    target_name="cu_c2_n3",
    library=builds / "cu_c2_n3/libcn_cosim.so",
    slot_packages={"A": packages / "cu_c2_n3/cu_short_k_ctrl_n3"},
    waves=waves_ctrl,
    out=out / "C_short_k_ctrl_diagnostic",
    replay=replay,
    expected_cold_misses=1,
    expected_warm_or_shared=1,
    diagnostic_only=True,
  )
  if rep_b_ctrl["outputs_sha256"] != rep_c_ctrl["outputs_sha256"]:
    fail("cu_short_k_ctrl: B and C outputs differ")
  summary = {
    "schema": SHORT_TAIL_SUITE_SCHEMA,
    "verdict": "PASS",
    "workload": "short_tail",
    "threshold_evaluated": False,
    "perf_verdict": "facts_only",
    "perf_reason": "CU_NO_REGISTERED_THRESHOLD",
    "A_short_tail_12x11x5": rep_a,
    "B_and_C_short_tail_12x11x5_status": "BLOCKED_BY_FROZEN_CU_MODE_TABLE",
    "B_and_C_gap_details": {
      "reason": (
        "Pre-registered short_tail (M=12, N=11, K=5, logical_extent_only, matmul_kblock_tail) "
        "requires c048_tm12 (tm=12, tk=1, tn=11) and 264 B output. Current frozen cu_frame RTL and "
        "static audit only admit FP32-MAC and BF16-MAC-TK2 (tm=16, tk=2, tn in {8,12,16}, 512 B block)."
      ),
      "frozen_blockers": [
        "hardware/coral_nexus/rtl/top/vme_native_engine.sv:282 (CU_BF16_TK2_MTYPE only)",
        "pipeline_validator/package/cu_progress.py:56-63,353,963",
        "hardware/coral_nexus/protocol/cu_operation_v2.yaml (reference mode table only)",
      ],
      "resolution": "Proposed in W7_Perf_v2_and_T002_R5_Proposal.md for T002 R5 sign-off.",
    },
    "diagnostic_cu_short_k_ctrl_16x16x6": {
      "diagnostic_only": True,
      "not_short_tail_substitute": True,
      "B_n1": rep_b_ctrl,
      "C_n3": rep_c_ctrl,
    },
  }
  if not replay:
    _write_json(out / "summary.json", summary)
  return summary


def run_rvv_steady(builds: Path, packages: Path, out: Path, *, replay: bool) -> dict[str, Any]:
  lib_n3 = builds / "cu_c2_n3/libcn_cosim.so"
  pkg_4k = packages / "cs1_c2/rvv_fadd_4096"
  rep_single = _run_rvv_steady_4k(
    case_label="rvv_steady_4096_single",
    contexts=(0,),
    pkg_dir=pkg_4k,
    library=lib_n3,
    out=out / "C_n3_single",
    replay=replay,
  )
  rep_dual = _run_rvv_steady_4k(
    case_label="rvv_steady_4096_dual",
    contexts=(0, 1),
    pkg_dir=pkg_4k,
    library=lib_n3,
    out=out / "C_n3_dual",
    replay=replay,
  )
  summary = {
    "schema": "cn_cu_rvv_steady_suite/v2",
    "verdict": "PASS",
    "workload": "rvv_steady",
    "target": "cu_c2_n3",
    "elements_per_context": 4096,
    "threshold_evaluated": False,
    "perf_verdict": "facts_only",
    "perf_reason": "CU_NO_REGISTERED_THRESHOLD",
    "D_variant_status": "PENDING_T002_R5_AND_T011_SIGNOFF",
    "single": rep_single,
    "dual": rep_dual,
  }
  if not replay:
    _write_json(out / "summary.json", summary)
  elif parse_strict((out / "summary.json").read_text(encoding="utf-8")) != summary:
    fail("rvv_steady: replay differs from published summary.json")
  return summary


def run_fused(builds: Path, packages: Path, out: Path, *, replay: bool) -> dict[str, Any]:
  case = fused3_full_case()
  # Variant A (non-fused): 3 x matmul_kblock -> C0,C1,C2 (L2) -> 3 x rvv_relu_256 -> Y0,Y1,Y2 (L2)
  matmul_waves: list[WaveSpec] = []
  relu_waves: list[WaveSpec] = []
  for b in range(3):
    a_blk = case.inputs["A"][b * 1024 : (b + 1) * 1024]
    b_blk = case.inputs["B"][b * 1024 : (b + 1) * 1024]
    c_blk = case.per_block_c[b]
    y_blk, relu_rf = rvv_relu_256_oracle(c_blk)
    assert y_blk == case.per_block_y[b]
    m_case = WorkloadCase(
      name=f"fused_a_mm{b}",
      inputs={"MAT_A": a_blk, "MAT_B": b_blk},
      outputs={"Y": c_blk},
      vme_flags=case.per_block_vme_flags[b],
      rvv_flags=case.per_block_drain_rvv_flags[b],
      useful_macs=8192,
      blocks=1,
    )
    r_case = WorkloadCase(
      name=f"fused_a_relu{b}",
      inputs={"X": c_blk},
      outputs={"Y": y_blk},
      vme_flags=0,
      rvv_flags=relu_rf,
      useful_macs=0,
      blocks=1,
    )
    matmul_waves.append(WaveSpec(f"mm{b}", 0, "A", m_case, prev_wave_id=(f"mm{b - 1}" if b > 0 else None)))
    relu_waves.append(
      WaveSpec(f"relu{b}", 0, "A", r_case, prev_wave_id=(f"relu{b - 1}" if b > 0 else None))
    )

  rep_a_mm = _legacy_cs1_run_waves(
    workload="fused",
    stage="A_stage1_3x_matmul_kblock",
    library=builds / "cs1_c2/libcn_cosim.so",
    package_dir=packages / "cs1_c2/matmul_kblock",
    waves=matmul_waves,
    out=out / "A_stage1_matmul",
    replay=replay,
    is_vme=True,
    expected_cold_misses=1,
    expected_warm_or_shared=2,
  )
  rep_a_relu = _legacy_cs1_run_waves(
    workload="fused",
    stage="A_stage2_3x_rvv_relu_256",
    library=builds / "cs1_c2/libcn_cosim.so",
    package_dir=packages / "cs1_c2/rvv_relu_256",
    waves=relu_waves,
    out=out / "A_stage2_relu",
    replay=replay,
    is_vme=False,
    expected_cold_misses=1,
    expected_warm_or_shared=2,
  )
  combined_a_y = b"".join((out / "A_stage2_relu" / f"relu{b}_Y.bin").read_bytes() for b in range(3))
  nonfused_a = {
    "target": "cs1_c2",
    "stage1_matmul": rep_a_mm,
    "stage2_relu": rep_a_relu,
    "total_tasks": 6,
    "total_l2_bytes": 3 * (1024 + 1024 + 512) + 3 * (512 + 512),  # 10,752 B
    "combined_task_window_edges": rep_a_mm["task_window_edges"] + rep_a_relu["task_window_edges"],
    "combined_observation_window_edges": rep_a_mm["observation_window_edges"]
    + rep_a_relu["observation_window_edges"],
    "y_sha256": hashlib.sha256(combined_a_y).hexdigest(),
  }

  # Variant B (cu_c2_n1) & Variant C (cu_c2_n3) fused 1-Task runs
  rep_b = _cu_run_waves(
    workload="fused",
    variant="B_n1_fused",
    target_name="cu_c2_n1",
    library=builds / "cu_c2_n1/libcn_cosim.so",
    slot_packages={"A": packages / "cu_c2_n1/cu_fused3_full_n1"},
    waves=[WaveSpec("b0", 0, "A", case)],
    out=out / "B_n1_fused",
    replay=replay,
    expected_cold_misses=1,
    expected_warm_or_shared=0,
    output_label_map={"b0": "Y"},
  )
  rep_c = _cu_run_waves(
    workload="fused",
    variant="C_n3_fused",
    target_name="cu_c2_n3",
    library=builds / "cu_c2_n3/libcn_cosim.so",
    slot_packages={"A": packages / "cu_c2_n3/cu_fused3_full_n3"},
    waves=[WaveSpec("b0", 0, "A", case)],
    out=out / "C_n3_fused",
    replay=replay,
    expected_cold_misses=1,
    expected_warm_or_shared=0,
    output_label_map={"b0": "ctx0_Y"},
  )
  summary = grade_fused_comparison(
    nonfused_a=nonfused_a,
    fused_b=rep_b,
    fused_c=rep_c,
    expected_y_sha256=hashlib.sha256(case.outputs["Y"]).hexdigest(),
  )
  if not replay:
    _write_json(out / "summary.json", summary)
  return summary


def run_dual_contention(builds: Path, packages: Path, out: Path, *, replay: bool) -> dict[str, Any]:
  cases = dual_contention_cases()
  exp_c0_sha = hashlib.sha256(cases[0].outputs["Y"]).hexdigest()
  exp_c1_sha = hashlib.sha256(cases[1].outputs["Y"]).hexdigest()
  variants_out: dict[str, dict[str, Any]] = {}

  # Variant A (cs1_c2): ctx0, ctx1, dual on sealed matmul_kblock
  a_modes: dict[str, dict[str, Any]] = {}
  for mode, ctxs in (("ctx0", (0,)), ("ctx1", (1,)), ("dual", (0, 1))):
    waves = [WaveSpec(f"ctx{c}", c, "A", cases[c]) for c in ctxs]
    a_modes[mode] = _legacy_cs1_run_waves(
      workload="dual_contention",
      stage=f"A_{mode}",
      library=builds / "cs1_c2/libcn_cosim.so",
      package_dir=packages / "cs1_c2/matmul_kblock",
      waves=waves,
      out=out / f"A_{mode}",
      replay=replay,
      is_vme=True,
      expected_cold_misses=1,
      expected_warm_or_shared=len(ctxs) - 1,
      output_label_map={f"ctx{c}": f"ctx{c}_Y" for c in ctxs},
    )
  variants_out["A"] = {
    "target": "cs1_c2",
    "ctx0_task_window_edges": a_modes["ctx0"]["task_window_edges"],
    "ctx1_task_window_edges": a_modes["ctx1"]["task_window_edges"],
    "dual_task_window_edges": a_modes["dual"]["task_window_edges"],
    "ctx0_y_sha256": a_modes["dual"]["outputs_sha256"]["ctx0_Y"],
    "ctx1_y_sha256": a_modes["dual"]["outputs_sha256"]["ctx1_Y"],
    "multi_vme_concurrent_edges": 0,
    "modes": a_modes,
  }

  # Variants B (cu_c2_n1), pool_control (cu_c2_n2), C (cu_c2_n3)
  cu_specs = (
    ("B", "cu_c2_n1", "cu_matmul_pure_n1"),
    ("pool_control", "cu_c2_n2", "cu_matmul_pure_n2"),
    ("C", "cu_c2_n3", "cu_matmul_pure_n3"),
  )
  for vname, target_name, pkg_name in cu_specs:
    v_modes: dict[str, dict[str, Any]] = {}
    for mode, ctxs in (("ctx0", (0,)), ("ctx1", (1,)), ("dual", (0, 1))):
      waves = [WaveSpec(f"ctx{c}", c, "A", cases[c]) for c in ctxs]
      v_modes[mode] = _cu_run_waves(
        workload="dual_contention",
        variant=f"{vname}_{mode}",
        target_name=target_name,
        library=builds / f"{target_name}/libcn_cosim.so",
        slot_packages={"A": packages / f"{target_name}/{pkg_name}"},
        waves=waves,
        out=out / f"{vname}_{mode}",
        replay=replay,
        expected_cold_misses=1,
        expected_warm_or_shared=len(ctxs) - 1,
        output_label_map={f"ctx{c}": f"ctx{c}_Y" for c in ctxs},
      )
    variants_out[vname] = {
      "target": target_name,
      "ctx0_task_window_edges": v_modes["ctx0"]["task_window_edges"],
      "ctx1_task_window_edges": v_modes["ctx1"]["task_window_edges"],
      "dual_task_window_edges": v_modes["dual"]["task_window_edges"],
      "ctx0_y_sha256": v_modes["dual"]["outputs_sha256"]["ctx0_Y"],
      "ctx1_y_sha256": v_modes["dual"]["outputs_sha256"]["ctx1_Y"],
      "multi_vme_concurrent_edges": v_modes["dual"]["vme_edges"]["multi_vme_concurrent_edges"],
      "modes": v_modes,
    }

  summary = grade_dual_contention_comparison(
    variants=variants_out, expected_ctx0_sha=exp_c0_sha, expected_ctx1_sha=exp_c1_sha
  )
  if not replay:
    _write_json(out / "summary.json", summary)
  return summary


def main(argv: list[str] | None = None) -> int:
  parser = argparse.ArgumentParser(description="T013 & T011 Phase A pre-registered workload runner/replay")
  parser.add_argument(
    "--suite",
    choices=("dense_steady", "short_tail", "rvv_steady", "fused", "dual_contention", "all"),
    default="all",
  )
  parser.add_argument("--builds", type=Path, required=True)
  parser.add_argument("--packages", type=Path, required=True)
  parser.add_argument("--out", type=Path, required=True)
  parser.add_argument("--replay", action="store_true")
  args = parser.parse_args(argv)

  suites = (
    ("dense_steady", "short_tail", "rvv_steady", "fused", "dual_contention")
    if args.suite == "all"
    else (args.suite,)
  )
  runners = {
    "dense_steady": run_dense_steady,
    "short_tail": run_short_tail,
    "rvv_steady": run_rvv_steady,
    "fused": run_fused,
    "dual_contention": run_dual_contention,
  }
  results: dict[str, Any] = {}
  for s in suites:
    results[s] = runners[s](args.builds, args.packages, args.out / s, replay=args.replay)
  if args.suite == "all" and not args.replay:
    _write_json(args.out / "workloads_summary.json", {"verdict": "PASS", "suites": results})
  print(json.dumps({k: v["verdict"] for k, v in results.items()}, indent=2))
  return 0


# ---- Host unit tests (independent C047/C049 oracles + governance refusals) ----
def test_inflight_windows_only_include_observed_uop_lifetimes() -> None:
  # Out of order, overlapping owners, adjacent spans, and a one-edge hole.
  # The gap is neither a FALU interval nor evidence of scalar work.
  pairs = [
    {"issue_edge": start, "return_edge": end, "ctx_slot": ctx}
    for start, end, ctx in ((15, 16, 1), (2, 9, 0), (3, 6, 1), (10, 13, 0), (2, 4, 0))
  ]
  assert _inflight_spans(pairs) == [(2, 13), (15, 16)]


def test_workloads_governance_refuses_threshold_design_and_enhanced() -> None:
  import pytest

  with pytest.raises(CaptureError, match="CU_THRESHOLD_INVENTED"):
    enforce_facts_only(threshold_evaluated=True)
  with pytest.raises(CaptureError, match="CU_DESIGN_AS_MEASURED"):
    enforce_facts_only(design_only=True)
  with pytest.raises(CaptureError, match="unauthorized rvv_service_variant"):
    enforce_facts_only(rvv_service_variant="enhanced")


def test_workloads_independent_oracles_distinct_and_consistent() -> None:
  dense = dense_steady_pair_cases()
  assert len(dense) == 8
  assert sum(c.useful_macs for c in dense) == 1_048_576
  assert len({blk for c in dense for blk in c.per_block_y}) == 16

  fused = fused3_full_case()
  assert fused.useful_macs == 24_576
  assert len(fused.outputs["Y"]) == 1536
  for b in range(3):
    y_b, _rf = rvv_relu_256_oracle(fused.per_block_c[b])
    assert y_b == fused.per_block_y[b]

  dual = dual_contention_cases()
  assert dual[0].vme_flags == 0 and dual[0].rvv_flags == 1
  assert dual[1].vme_flags == 0 and dual[1].rvv_flags == 0
  assert dual[0].outputs["Y"] != dual[1].outputs["Y"]

  r0, r1 = rvv_steady_4k_case(0), rvv_steady_4k_case(1)
  assert r0.n == 4096 and r1.n == 4096
  assert r0.rvv_flags_delta == 0x01 and r1.rvv_flags_delta == 0x05
  assert r0.expected_output_bytes != r1.expected_output_bytes


def test_wave_flags_require_each_engine_and_raw_architectural_result(tmp_path: Path) -> None:
  import pytest

  # Two generations of ctx0 and a concurrent ctx1. Dispatch order differs
  # from the admission order, and zero is legal only if expected.
  owners = [{"ctx_slot": c, "ctx_generation": g} for c, g in ((0, 0), (0, 1), (1, 0), (1, 1))]
  names = ("cold", "warm", "peer", "mixed")
  deltas = [(0, 0), (0, 1), (4, 0), (16, 1)]
  expected = {
    name: {"ctx_slot": owner["ctx_slot"], "dispatch_ordinal": i, "vme": vme, "rvv": rvv}
    for i, (name, owner, (vme, rvv)) in enumerate(zip(names, owners, deltas, strict=True))
  }
  admissions = []
  snapshots = []
  arch = []
  waves = []
  rows: list[dict[str, Any]] = []
  for idx, (owner, name, (vme, rvv)) in enumerate(zip(owners, names, deltas, strict=True)):
    task = dict.fromkeys(("context_handle", "task_id", "launch_generation", "root_launch_generation"), 0)
    task["dispatch_ordinal"] = idx
    admissions.append({"owner": {**owner, "tile_id": 0, "task_key": task}})
    waves.append({**owner, "wave_id": name})
    snapshots.append({**owner, "vme": vme, "rvv": rvv})
    arch.append({**owner, "rvv": vme | rvv})
    for seq, flags in enumerate((vme, rvv)):
      fields = {**owner, "op_seq": seq, "flags_valid": int(bool(flags)), "fflags": flags}
      words = [fields.get(key, 0) for key in abi.CN_RETIRE_WORD_NAMES]
      rows.append({"words": words, "edge_ordinal": len(rows) + 1, "lane": 0, "tile": 0})
  window: dict[str, Any] = {
    "admissions": admissions,
    "flags": snapshots,
    "first_edge": 1,
    "status": {"0": {"posedge_count": len(rows), "retire_records": len(rows)}},
  }
  services: dict[str, Any] = {
    "wave_windows": [waves[i] for i in (0, 2, 1, 3)],
    "arch_retire_rvv_flags": arch,
    "retirements": len(rows),
  }
  raw = tmp_path / "retirements.jsonl"
  original = "".join(json.dumps(row) + "\n" for row in rows)
  raw.write_text(original)

  def grade() -> None:
    verify_wave_flags(
      label="run", expected_by_wave=expected, run_dir=tmp_path, window=window, services=services
    )

  grade()
  # OR alone cannot distinguish a crossed VME/RVV pair. There must also
  # be no zero-value exception for either side on a reused Context.
  for idx, bad in ((0, (0, 1)), (1, (0, 0)), (2, (0, 0)), (3, (0, 1)), (3, (16, 0)), (3, (1, 16))):
    window["flags"] = [*snapshots]
    window["flags"][idx] = {**owners[idx], "vme": bad[0], "rvv": bad[1]}
    with pytest.raises(CaptureError, match=rf"FAIL: .*{names[idx]}.*snapshot"):
      grade()
  window["flags"] = snapshots
  services["arch_retire_rvv_flags"] = [*arch, arch[-1]]
  with pytest.raises(CaptureError, match="FAIL"):
    grade()
  services["arch_retire_rvv_flags"] = arch
  window["flags"] = [*snapshots, snapshots[1]]
  with pytest.raises(CaptureError, match="FAIL"):
    grade()
  window["flags"] = snapshots
  services["wave_windows"] = [waves[0], {**waves[1], "wave_id": "cold"}, *waves[2:]]
  with pytest.raises(CaptureError, match="FAIL"):
    grade()
  services["wave_windows"] = waves
  services["arch_retire_rvv_flags"] = [*arch[:-1], {**arch[-1], "rvv": 0}]
  with pytest.raises(CaptureError, match="architectural"):
    grade()
  services["arch_retire_rvv_flags"] = arch
  for changed in ({"ctx_generation": 7}, {"ctx_slot": 0}, {"rvv": True}):
    window["flags"] = [*snapshots[:-1], {**snapshots[-1], **changed}]
    with pytest.raises(CaptureError, match="INCOMPLETE" if "rvv" in changed else "FAIL"):
      grade()
  window["flags"] = snapshots
  # The producer's summary is intact; only the real retirement differs.
  prefix, last_row = original.rstrip().rsplit("\n", 1)
  forged = json.loads(last_row)
  forged["words"][abi.CN_RETIRE_WORD_NAMES.index("fflags")] = 0
  raw.write_text(f"{prefix}\n{json.dumps(forged)}\n")
  with pytest.raises(CaptureError, match="FAIL"):
    grade()
  raw.write_text(original[:-2])
  with pytest.raises(CaptureError, match="INCOMPLETE"):
    grade()
  raw.unlink()
  with pytest.raises(CaptureError, match="INCOMPLETE"):
    grade()


if __name__ == "__main__":
  raise SystemExit(main())
