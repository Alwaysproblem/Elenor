"""Capture C041 launch evidence on a real oneTile before independent host-side grading.

Each case gets its own model, clock sequence, ByteStore and evidence directory. No completion
of this capture stage is a G2 verdict: ``cn cosim`` also runs the independent oracle and checks.
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
from collections import defaultdict
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path

import yaml

from ..compiler import compile_program
from ..config import HardwareConfig, SimConfig
from ..execution_ir import ExecTileGroupTask
from ..loader import load_program
from ..memory.byte_store import ByteStore
from ..package import PackageError
from ..package.slot_freeze import freeze_digest
from ..tile_group import TileGroup
from ..workload_ir import load_workload_ir
from .abi import CnAbiError
from .admission import AdmissionTicket
from .incomplete import write_incomplete
from .native_retire_head import check_retire_head
from .native_scalar_capture import AcceptedOwners, register_case_launches
from .native_scalar_plan import NativeCase, NativePlan, parse_native_plan
from .native_services import NativeTileServices, ServicePacket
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
  _sha256_file,
  _write_json,
  drive_group,
  load_cs1_target,
  trusted_setup_for,
)
from .tile_port import BoundaryMessage


@contextmanager
def _probe_session(directory: Path, scalar_hold: int = 0):
  directory.mkdir(parents=True, exist_ok=False)
  settings = {
    "CN041_PROBE_DIR": str(directory.resolve()),
    "CN041_HOLD_SCALAR_LOAD_CYCLES": str(scalar_hold) if scalar_hold else "",
  }
  old = {key: os.environ.get(key) for key in settings}
  os.environ.update(settings)
  try:
    yield
  finally:
    for key, value in old.items():
      if value is None:
        del os.environ[key]
      else:
        os.environ[key] = value


class _HeldRead(NativeTileServices):
  """Park one real MEM_RSP before link sequence assignment; peers can still complete.

  The production service already pinned its bytes and owns the transaction until TERMINAL_ACK.
  Delaying the numbered wire header instead would stall every later MEMORY response.
  """

  def __init__(self, group: TileGroup, port: RtlTileBackend, case: NativeCase) -> None:
    super().__init__(group)
    spec = case.inject["hold_descriptor_completion"]
    if (
      not isinstance(spec, dict)
      or set(spec) != {"ctx_slot", "descriptor", "cycles"}
      or any(type(v) is not int or v < 0 for v in spec.values())
      or not 0 < spec["cycles"] < case.max_cycles
    ):
      raise CosimInputError("invalid hold_descriptor_completion")
    self.ctx, self.desc, self.delay = spec["ctx_slot"], spec["descriptor"], spec["cycles"]
    self.port = port
    self.key: tuple[int, int, int] | None = None
    self.held: ServicePacket | None = None
    self.witness: dict[str, int] = {}

  def handle(
    self, tile_id: int, message: BoundaryMessage, payload: bytes = b"", *, local_handle: int | None = None
  ) -> tuple[ServicePacket, ...]:
    packets = super().handle(tile_id, message, payload, local_handle=local_handle)
    f = message.fields
    if self.key is None and message.message_type == "MEM_REQ" and f["ctx_slot"] == self.ctx:
      for ticket in self.group.admission.tickets.values():
        if (
          (ticket.tile_id, ticket.ctx_slot, ticket.ctx_generation)
          != (tile_id, self.ctx, f["ctx_generation"])
          or not ticket.bind_descs
          or self.desc >= len(ticket.bind_descs)
        ):
          continue
        desc = ticket.bind_descs[self.desc]
        if (
          desc["dir_in"]
          and desc["binding_id"] == f["binding_id"]
          and desc["binding_generation"] == f["binding_generation"]
        ):
          self.key = (f["txn_id"], f["slice_id"], f["binding_generation"])
          self.witness.update(
            ctx_slot=self.ctx,
            ctx_generation=f["ctx_generation"],
            txn_id=f["txn_id"],
            slice_id=f["slice_id"],
            request_cycle=self._cycle(),
          )
          break
    return self._select(packets, self._cycle())

  def _select(self, packets: tuple[ServicePacket, ...], cycle: int) -> tuple[ServicePacket, ...]:
    for index, packet in enumerate(packets):
      if packet.message.message_type != "MEM_RSP":
        continue
      f = packet.message.fields
      if (f["txn_id"], f["slice_id"], f["binding_generation"]) == self.key:
        if "response_cycle" in self.witness:
          raise CosimInputError("duplicate response to the held read")
        self.held = packet
        self.witness.update(response_cycle=cycle, response_edge=int(self.port.abi.status().posedge_count))
        return packets[:index] + packets[index + 1 :]
    return packets

  def advance(self, cycle: int) -> tuple[ServicePacket, ...]:
    packets = self._select(super().advance(cycle), cycle)
    if self.held is None or cycle < self.witness["response_cycle"] + self.delay:
      return packets
    self.witness.update(release_cycle=cycle, release_edge=int(self.port.abi.status().posedge_count))
    packet, self.held = self.held, None
    return (*packets, packet)


def _write_seal(directory: Path, verdict: str, cycles: int) -> None:
  _write_json(
    directory / "run_end.json",
    {
      "schema": RUN_END_SCHEMA,
      "verdict": verdict,
      "controlled_completion": True,
      "cycles": cycles,
      "manifest_sha256": _sha256_file(directory / "manifest.json"),
      "report_sha256": _sha256_file(directory / "report.json"),
    },
  )


def _rel_file(relative: str) -> Path:
  path = (REPO_ROOT / relative).resolve()
  if not path.is_relative_to(REPO_ROOT) or not path.is_file():
    raise CosimInputError(f"missing or external C041 input: {relative}")
  return path


def capture_case(
  plan: NativePlan, case: NativeCase, scenario: Path, config: Path, library: Path, directory: Path
) -> int:
  from .c041_trace import Blob, C041TraceObserver, EndBoundary

  directory.mkdir(parents=True, exist_ok=False)
  if case.blocked_reason is not None:
    _write_json(directory / "blocked.json", {"case": case.name, "reason": case.blocked_reason})
    return EXIT_INCOMPLETE
  target = load_cs1_target(config)
  package_dir = REPO_ROOT / case.package_root
  release = load_program_release(_rel_file(case.release_scenario), package_dir, config_path=config)
  freeze_path = package_dir / "slot_freeze.json"
  freeze = json.loads(freeze_path.read_text())
  if release.scenario["release"]["freeze_sha256"] != freeze_digest(freeze):
    raise CosimInputError(f"{case.name}: release scenario does not pin the loaded measurements")
  if plan.release_pins and case.package_root == plan.package_root:
    measured = {
      "freeze_sha256": _sha256_file(freeze_path),
      "package_hash": {s: p.package_hash for s, p in release.packages.items()},
      "image_sha256": {s: p.view["image"]["bytes_sha256"] for s, p in release.packages.items()},
    }
    if plan.release_pins != measured:
      raise CosimInputError(f"{case.name}: release differs from the pinned scenario inputs")
  bindings = case.bindings()
  for name, b in release.bindings.items():
    if name in bindings and bindings[name] != b:
      raise CosimInputError(f"{case.name}: incompatible actual for sealed binding {name}")
  hw = HardwareConfig().with_overrides(num_tiles=1)
  sim = SimConfig(fidelity="full_memory", context_count=target["constraints"]["context_count"])
  mlir = _rel_file(case.kernel_mlir)
  program = compile_program(
    load_workload_ir(str(mlir)), hw, sim, binding_assumptions=bindings, source_name=case.kernel_mlir
  )
  loaded = load_program(program, hw, sim, actual_bindings=bindings)
  entry = loaded.compiled.entry
  if not isinstance(entry, ExecTileGroupTask):
    raise CosimInputError(f"{case.name}: expected standalone group program")
  if {i.name for i in entry.global_inputs} != set(bindings):
    raise CosimInputError(f"{case.name}: control-plane global signature differs from case bindings")
  if set(case.inject) - {"hold_descriptor_completion", "start_cohort", "hold_scalar_load_cycles"}:
    raise CosimInputError(f"{case.name}: unsupported native perturbation {list(case.inject)}")
  scalar_hold = case.inject.get("hold_scalar_load_cycles", 0)
  if "hold_scalar_load_cycles" in case.inject and (
    type(scalar_hold) is not int
    or not 0 < scalar_hold < min(case.max_cycles, 2**32)
    or {o.ctx_slot for o in case.owners} != {0, 1}
    or "hold_descriptor_completion" in case.inject
  ):
    raise CosimInputError("invalid scalar load completion hold")
  start_cohort = case.inject.get("start_cohort", False)
  if type(start_cohort) is not bool or (
    start_cohort and len({o.ctx_slot for o in case.owners}) != len(case.owners)
  ):
    raise CosimInputError("start_cohort requires simultaneously runnable, distinct Context slots")

  store = ByteStore()
  tracer = C041TraceObserver(
    out_dir=directory / "trace",
    hw=hw,
    run_id=case.name,
    window_id=case.name,
    scenario_id=plan.name,
    t_id=case.witness["t_ids"][0],
  )
  with _probe_session(directory / "rtl", scalar_hold):
    slots = sorted({owner.slot for owner in case.owners})
    port = RtlTileBackend(
      0,
      library=library,
      is_unit_stub=False,
      setups=tuple(trusted_setup_for(release.packages[s]) for s in slots),
      incomplete_out_dir=directory,
    )
    try:
      ports = {0: port}
      group = TileGroup(
        hw,
        fidelity=sim.fidelity,
        context_count=sim.context_count,
        byte_store=store,
        backend_kind="rtl",
        boundary_ports=ports,
        tracer=tracer.tracer,
        memory_trace=True,  # the W7 final-free checker reads the identity-bearing l2_extent_release journal
      )
      hold = _HeldRead(group, port, case) if "hold_descriptor_completion" in case.inject else None
      if hold is not None:
        group.native_services = hold
      tracer.bind(ports=ports)
      cycle = 0
      while not group.profile_controller.initialized:
        if cycle >= 10000:
          raise CosimInputError("Group profile controller failed to initialize")
        group.profile_controller.step(cycle)
        cycle += 1
      group.begin_launch(program, bindings)
      # Package Loader checked the sealed program against its own X/Y ABI. Independent cases may
      # bind more HBM ranges for a second dispatch, without altering/resealing either package.
      actual = {**release.bindings, **bindings}
      prepared = prepare_program_release(replace(release, bindings=actual), hbm=group.hbm)
      dispatches = register_case_launches(group, entry, case, release, prepared)
      accepted = AcceptedOwners(dispatches, store)
      ready_cycles: dict[int, int] = {}
      cohort_release: int | None = None
      if start_cohort:

        def release_together(ticket: AdmissionTicket, tick: int) -> bool:
          nonlocal cohort_release
          if cohort_release is None:
            # Called only after this real ticket has a reference and passed its PROGRAM_READY check.
            ready_cycles.setdefault(ticket.key.dispatch_ordinal, tick)
            if ready_cycles.keys() == dispatches.keys():
              cohort_release = tick
          return cohort_release is not None

        group.admission.final_issue_policy = release_together
      blobs = []
      for name in sorted(bindings):
        seeds = [o.input for o in case.owners if o.input.binding == name]
        if seeds:
          image = seeds[0]
          store.seed_hbm(image.base_iova, image.data)
          blobs.append(Blob(kind="initial_memory", name=name, data=image.data))
      for slot in slots:
        blobs.append(
          Blob(kind="image_ref", name=slot, data=(package_dir / slot / "image.elf").read_bytes())
        )
      store.validate_seed_coverage()
      group.load_task(entry, input_bindings=bindings)

      def before(tick: int) -> None:
        # Bounded deterministic receiver backpressure; the P1 observer sees actual handshakes.
        for offset, channel in enumerate(("CTRL", "EVENT", "PROGRAM", "MEMORY")):
          port.set_t2g_ready(channel, (tick + case.seed + offset) % 11 != 0)

      def after(tick: int, machine: TileGroup) -> None:
        tracer.step(tick, machine)
        accepted.sample(tick, machine)

      window = drive_group(group, ports, cycle, case.max_cycles, before_step=before, after_step=after)
    finally:
      # Flush the RTL-side files before reading them. Never clock a model just to read debug state.
      port.close()

  if window.incomplete is not None:
    write_incomplete(directory, window.incomplete)
    return EXIT_INCOMPLETE
  retire = window.retire_bytes()
  (directory / "retirements.jsonl").write_bytes(retire)
  causes: list[str] = []
  if group.sequencer.faulted or group.fault_ring.write_count:
    causes.append("faulted execution")
  if len(accepted.records) != len(case.owners):
    causes.append("accepted owner set differs from declared launches")
  if len({o.ctx_slot for o in case.owners}) > 1 and accepted.max_simultaneous < 2:
    causes.append("no concurrent accepted Tasks")
  if case.witness.get("perf_class") == "PN":
    edges: dict[int, list[int]] = defaultdict(list)
    for _, record in window.retirements:
      edges[record.field("ctx_slot")].append(record.edge_ordinal)
    if len(edges) != 2 or not all(
      any(own[0] < edge < own[-1] for edge in other)
      for ctx, own in edges.items()
      for peer, other in edges.items()
      if peer != ctx
    ):
      causes.append("concurrent admission without interleaved native retirements")
  retire_head = None
  if scalar_hold:
    try:
      retire_head = check_retire_head(directory / "rtl/issue_raw.jsonl", scalar_hold, window.retirements)
      expected_peer = sum(p["retire_records"] for p in case.expect["per_owner"] if p["ctx_slot"] == 1)
      if not expected_peer or retire_head["peer_retire_count"] != expected_peer:
        causes.append("T09: peer did not retire its stream while the same scalar ROB head was held")
    except (OSError, KeyError, TypeError, ValueError) as exc:
      causes.append(f"invalid T09 witness: {exc}")
  if hold is not None:
    if "release_edge" not in hold.witness:
      causes.append("requested memory-response hold did not complete")
    else:
      peer = [r.edge_ordinal for _, r in window.retirements if r.field("ctx_slot") != hold.ctx]
      resumed = [
        r.edge_ordinal
        for _, r in window.retirements
        if r.field("ctx_slot") == hold.ctx and r.field("op_seq") >= 2
      ]
      if not (
        peer
        and resumed
        and hold.witness["response_edge"] < max(peer) <= hold.witness["release_edge"] < min(resumed)
      ):
        causes.append("peer did not retire independently while the selected input response was held")
  owner_rows = []
  final_bytes = bytearray()
  bytes_equal = True
  # The RTL writer has closed. Pin its original bytes, not the later normalized oracle dump.
  terminal_pins = {"rtl/arch_raw.jsonl": _sha256_file(directory / "rtl/arch_raw.jsonl")}
  shared_reads: dict[str, tuple[int, str, list[dict]]] = {}
  for _, rec in sorted(accepted.records.items()):
    owner = rec.owner
    prefix = f"ctx{owner.ctx_slot}-g{rec.ctx_generation}"
    final = store.read_hbm(owner.output.base_iova, len(owner.output.data))
    final_bytes.extend(final)
    (directory / f"{prefix}.input.bin").write_bytes(owner.input.data)
    (directory / f"{prefix}.expected.bin").write_bytes(owner.output.data)
    (directory / f"{prefix}.actual.bin").write_bytes(final)
    terminal_pins[f"{prefix}.actual.bin"] = hashlib.sha256(final).hexdigest()
    if final != owner.output.data:
      bytes_equal = False
      causes.append(f"{prefix}: HBM output differs from golden")
    if set(rec.memory) != {owner.input.binding, owner.output.binding}:
      causes.append(f"{prefix}: missing L2 byte observations")
    elif owner.input.binding in rec.memory:
      sampled = rec.memory[owner.input.binding]
      backing = (sampled["binding_generation"], sampled["allocation_id"], sampled["segments"])
      if shared_reads.setdefault(owner.input.binding, backing) != backing:
        causes.append(f"{prefix}: expected one shared read-only L2 view")
    pkg = release.packages[owner.slot]
    owner_rows.append(
      {
        "tile": rec.tile,
        "ctx_slot": owner.ctx_slot,
        "ctx_generation": rec.ctx_generation,
        "task_key": rec.task_key,
        "arena_alloc_gen": rec.arena_alloc_gen,
        "accepted_first_seen": rec.first_seen_cycle,
        "accepted_last_seen": rec.last_seen_cycle,
        "slot": owner.slot,
        "input": owner.input.receipt(),
        "output": owner.output.receipt(),
        "package_hash": pkg.package_hash,
        "image_sha256": pkg.view["image"]["bytes_sha256"],
        "frame_guest_va": freeze["slot_geometry"]["dtcm_origin"],
        "frame_bytes": freeze["frame"]["reservation_bytes_per_context"],
        "observed_l2": rec.memory,
      }
    )
  streams: dict[tuple[int, int], list[int]] = defaultdict(list)
  for tile, record in window.retirements:
    if tile != 0:
      causes.append("retirement on unexpected Tile")
    streams[record.field("ctx_slot"), record.field("ctx_generation")].append(record.field("op_seq"))
  expected = case.expect["per_owner"]
  actual_owners = {(row["ctx_slot"], row["ctx_generation"]): row for row in owner_rows}
  expected_keys = {(p["ctx_slot"], p["ctx_generation"]) for p in expected}
  if (
    len(expected_keys) != len(expected)
    or set(actual_owners) != expected_keys
    or set(streams) != expected_keys
  ):
    causes.append("accepted or retired owner identity differs from expected")
  for exp in expected:
    key = (exp["ctx_slot"], exp["ctx_generation"])
    observed = actual_owners.get(key)
    if observed is None:
      continue
    if observed["slot"] != exp["slot"] or (
      "role" in exp and observed["task_key"]["dispatch_ordinal"] != exp["role"]
    ):
      causes.append(f"{key}: wrong program slot or dispatch ordinal")
    start = exp["first_op_seq"]
    if streams[key] != list(range(start, start + exp["retire_records"])):
      causes.append(f"{key}: wrong retirement count or op_seq order")
  num_retired = len(window.retirements)
  if case.expect["retire_records"] != num_retired:
    causes.append("unexpected total retirement count")
  terminal = {
    "sequencer_faulted": group.sequencer.faulted,
    "fault_ring_writes": group.fault_ring.write_count,
  }
  if case.expect["outcome"] != "pass" or case.expect["terminal"] != terminal:
    causes.append("unexpected terminal outcome")
  verdict = "FAIL" if causes else "PASS"
  manifest = {
    "schema": MANIFEST_SCHEMA,
    "scenario": {"name": plan.name, "case": case.name, "sha256": _sha256_file(scenario)},
    "config": {"target": plan.target, "sha256": _sha256_file(config)},
    "library": {"sha256": _sha256_file(library)},
    "kernel_mlir": {"sha256": _sha256_file(mlir)},
    "machine": {
      "backend": "rtl",
      "evidence_tier": "one_tile_rtl",
      "rtl_tile_mask": 1,
      "num_tiles": 1,
      "context_count": sim.context_count,
    },
    "packages": {
      s: {
        "package_hash": p.package_hash,
        "image_sha256": p.view["image"]["bytes_sha256"],
        "text_sha256": hashlib.sha256(p.text).hexdigest(),
      }
      for s, p in release.packages.items()
    },
    "release_scenario": {"sha256": _sha256_file(_rel_file(case.release_scenario))},
    "owners": owner_rows,
    "seed": case.seed,
  }
  _write_json(directory / "manifest.json", manifest)
  report = {
    "schema": REPORT_SCHEMA,
    "verdict": verdict,
    "scope": "native_execution_capture",
    "cycles": window.end_cycle,
    "bp_status": window.status,
    "unclosed": window.unclosed,
    "evidence_tier": "one_tile_rtl",
    "credit_ok": window.credit_closed,
    "message_seq_complete": window.seq_closed,
    "staged_clear": window.staged_clear,
    "retire_records": {"count": num_retired, "sha256": hashlib.sha256(retire).hexdigest()},
    "terminal_state_sha256": terminal_pins,
    "golden": {"bytes_equal": bytes_equal and len(owner_rows) == len(case.owners)},
    "max_simultaneous_accepted": accepted.max_simultaneous,
    "hold": hold.witness if hold is not None else {},
    "retire_head": retire_head,
    "cohort": {"per_dispatch_ready_cycle": ready_cycles, "release_cycle": cohort_release}
    if start_cohort
    else None,
    "fault_ring_writes": group.fault_ring.write_count,
    "failures": causes,
  }
  archive = tracer.finish(
    end=EndBoundary("run_terminal", window.end_cycle - 1),
    window_kind="full",
    config_refs={
      "seed_list": [case.seed],
      "backpressure_config_ref": "receiver-mod11",
      "inject_plan_ref": case.name,
      "delay_config_ref": case.name,
    },
    blobs=blobs,
    final_memory=bytes(final_bytes),
    probe_file=directory / "rtl/probes.txt",
    run_checkers=True,
  )
  report["trace_evidence_sha256"] = archive.evidence_sha256
  _write_json(directory / "report.json", report)
  _write_seal(directory, verdict, window.end_cycle)
  return EXIT_PASS if verdict == "PASS" else EXIT_FAIL


def capture_plan(scenario: Path, config: Path, library: Path, out: Path) -> int:
  """Internal transport stage: no oracle/aggregate success is published by this function."""
  if out.is_dir() and any(out.iterdir()):
    raise CosimInputError("native loop output is single-attempt: use a new directory")
  target = load_cs1_target(config)
  plan = parse_native_plan(yaml.safe_load(scenario.read_text()), target)
  canonical = REPO_ROOT / "hardware/coral_nexus/configs" / f"{plan.target}.yaml"
  if config.read_bytes() != canonical.read_bytes():
    raise CosimInputError("native loop target differs from its canonical CS1 profile")
  meta = json.loads((library.parent / "build_meta.json").read_text())
  if "mutation" in meta:
    raise CosimInputError("native positive run requires an unmutated RTL build")
  if (
    meta.get("target") != plan.target
    or meta.get("context_count") != target["constraints"]["context_count"]
    or meta.get("library_sha256") != _sha256_file(library)
  ):
    raise CosimInputError("native loop library does not match the target/build receipt")
  out.mkdir(parents=True, exist_ok=True)
  results = {
    case.name: capture_case(plan, case, scenario, config, library, out / case.name) for case in plan.cases
  }
  _write_json(
    out / "capture.json",
    {
      "schema": "cn_native_capture/v1",
      "target": plan.target,
      "scenario_sha256": _sha256_file(scenario),
      "exit_codes": results,
    },
  )
  return max(results.values())


def main(argv: list[str] | None = None) -> int:
  import argparse

  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument("--cosim-scenario", type=Path, required=True)
  parser.add_argument("--cosim-config", type=Path, required=True)
  parser.add_argument("--cosim-library", type=Path, required=True)
  parser.add_argument("--cosim-out", type=Path, required=True)
  parser.add_argument("--rtl-tile-mask", type=lambda value: int(value, 0), required=True)
  parser.add_argument("--cosim-backend", required=True, choices=["rtl"])
  args = parser.parse_args(argv)
  try:
    if args.rtl_tile_mask != 1:
      raise CosimInputError("C041 requires real oneTile mask 0x1")
    return capture_plan(args.cosim_scenario, args.cosim_config, args.cosim_library, args.cosim_out)
  except (ValueError, OSError, KeyError, PackageError, CnAbiError) as exc:
    print(f"native capture: {exc}", file=sys.stderr)
    return 3


if __name__ == "__main__":
  sys.exit(main())
