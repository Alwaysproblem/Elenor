"""T004 oneTile execution witness; no Python Tile, descriptor injection, or pre-seeded outputs."""

from __future__ import annotations

import argparse
import hashlib
import json
import struct
from pathlib import Path

import yaml

from pipeline_validator.compiled_program import parse_compiled_program
from pipeline_validator.compiler import compile_program
from pipeline_validator.config import HardwareConfig, SimConfig
from pipeline_validator.cosim import wire
from pipeline_validator.cosim.abi import CN_ERR_ARGS, CN_ERR_STATE, CN_REC_T2G_BEAT
from pipeline_validator.cosim.cu_capture import (
  N1_LIMITS,
  admission_record,
  capture_inputs,
  save_window,
  start_passive,
)
from pipeline_validator.cosim.cu_exec_projection import project_exec_n1
from pipeline_validator.cosim.program_prepare import load_program_release, prepare_exec_program_release
from pipeline_validator.cosim.rtl_backend import RtlTileBackend, TickObservation
from pipeline_validator.cosim.run import _fault_records, _residual_pending, drive_group
from pipeline_validator.execution_ir import ExecTileGroupTask, launch_descriptors
from pipeline_validator.loader import load_program
from pipeline_validator.memory.byte_store import ByteStore
from pipeline_validator.tile_group import TileGroup
from pipeline_validator.workload_ir import parse_workload_ir


def bf16(values):
  # Directed integers are exactly representable as BF16, including every partial sum.
  return b"".join(struct.pack("<f", x)[2:] for x in values)


def vectors(name):
  if name == "cu_affine_frame":
    xs = range(-8, 8)
    return {"X": bf16(xs)}, bf16(2 * x + 1 for x in xs)
  if name == "cu_fuse_matmul_relu":
    # K-major inputs. One nonzero K row makes every expected dot a signed outer product.
    a = [i - 7 for i in range(16)]
    b = [5 - j for j in range(16)]
    return {"A": bf16(a + [0] * 496), "B": bf16(b + [0] * 496)}, bf16(max(0, i * j) for i in a for j in b)
  raise ValueError(f"no independent byte oracle for {name}")


def rejected_before_clock(port, identity):
  """Exercise the real C entry points before the first edge, then continue on the same handle."""
  ctrl = next(s["slot_id"] for s in port.slot_specs if s["channel"] == "CTRL" and s["dir"] == "G2T")
  bind = {
    "txn_id": 5,
    "ctx_slot": 0,
    "ctx_generation": 6,
    "desc_count": 2,
    "program_id": identity.program_id,
    "version": identity.program_version,
    "package_hash": identity.package_hash,
    "program_epoch": identity.program_epoch,
  }
  final = {
    "txn_id": 5,
    "ctx_slot": 0,
    "ctx_generation": 6,
    "launch_generation": 0,
    "root_launch_generation": 0,
    "dispatch_ordinal": 0,
    "task_id": 0,
    "context_handle": 0,
  }
  before = bytes(port.abi.status())
  refusals = {"bare_drive": port.abi.drive([])}
  if refusals["bare_drive"] != CN_ERR_STATE:
    raise AssertionError("bare v2 P0 accepted an exec handle")
  for field in ("program_id", "version", "program_epoch", "package_hash"):
    bad = (
      bytes([identity.package_hash[0] ^ 1]) + identity.package_hash[1:]
      if field == "package_hash"
      else bind[field] ^ (1 << 32)
    )
    frame = wire.pack("TASK_BIND", bind | {field: bad}, 0)
    refusals[field] = port.abi.exec_drive([(ctrl, frame)])
  refusals["premature_final"] = port.abi.exec_drive([(ctrl, wire.pack("TASK_COMMIT_FINAL", final, 0))])
  if any(rc != CN_ERR_ARGS for key, rc in refusals.items() if key != "bare_drive"):
    raise AssertionError(f"unexpected exec P0 verdicts: {refusals}")
  if port.abi.tick() != CN_ERR_STATE or bytes(port.abi.status()) != before:
    raise AssertionError("a refused P0 staged work or changed session state")
  return refusals


def run(
  root: Path,
  slot: str,
  config: Path,
  library: Path,
  out: Path,
  epoch: int,
  budget: int,
  cancel: bool = False,
  normal: Path | None = None,
  limits: dict[str, int] | None = None,
) -> bool:
  target = yaml.safe_load(config.read_bytes())
  release = load_program_release(root / "release.yaml", root, config_path=config)
  projections = tuple(
    project_exec_n1(p, target=target, program_epoch=epoch) for p in release.packages.values()
  )
  image = release.packages[slot]
  sealed = parse_compiled_program((root / slot / "compiled_program.json").read_text())
  if sealed.artifact_hash != image.view["control_plane"]["artifact_hash"]:
    raise ValueError("control program is not the Loader-verified image's companion")
  hw = HardwareConfig().with_overrides(num_tiles=1)
  sim = SimConfig(fidelity="full_memory", context_count=2)
  program = compile_program(
    parse_workload_ir(sealed.source_ir), hw, sim, binding_assumptions=release.bindings
  )
  entry = load_program(program, hw, sim, actual_bindings=release.bindings).compiled.entry
  if not isinstance(entry, ExecTileGroupTask) or not isinstance(sealed.entry, ExecTileGroupTask):
    raise ValueError("expected a standalone sealed Group program")
  (role,) = entry.role_bindings.values()
  (sealed_role,) = sealed.entry.role_bindings.values()
  descs = tuple(launch_descriptors(role))
  if (
    descs != tuple(launch_descriptors(sealed_role))
    or role.tile_program.layout != sealed_role.tile_program.layout
  ):
    raise ValueError("the oneTile target changed the sealed placement or descriptors")
  inputs, expected = vectors(release.scenario["name"])
  out.mkdir(parents=True, exist_ok=False)
  store = ByteStore()
  port = RtlTileBackend(
    0, library=library, is_unit_stub=False, exec_projections=projections, incomplete_out_dir=out
  )
  try:
    identity_fields = capture_inputs(
      library,
      config,
      root,
      epoch,
      inputs,
      {"slot": slot, "budget": budget, "cancel_on_mem_req": cancel, "name": release.scenario["name"]},
      Path(__file__),
    )
    first_edge = int(port.abi.status().posedge_count) + 1
    if normal is not None:
      start_passive(port.abi, out, normal, identity_fields, N1_LIMITS if limits is None else limits)
    refusals = rejected_before_clock(port, projections[0].identity)
    ports = {0: port}
    group = TileGroup(hw, context_count=2, backend_kind="rtl", byte_store=store, boundary_ports=ports)
    cycle = 0
    while not group.profile_controller.initialized:
      if cycle == budget:
        raise ValueError("oneTile profile initialization did not finish")
      group.profile_controller.step(cycle)
      cycle += 1
    group.begin_launch(program, release.bindings)
    prepared = prepare_exec_program_release(release, port=port, target=target, hbm=group.hbm)
    identity = prepared.attach(group.program_table, 0)[slot]
    group.admission.register_launch(
      entry.binding_id, role_id=role.role_id, identity=identity, descriptors=descs
    )
    for name, data in inputs.items():
      if len(data) != release.bindings[name].size_bytes:
        raise ValueError(f"incorrect input extent for {name}")
      store.seed_hbm(release.bindings[name].base_iova, data)
    store.validate_seed_coverage()
    group.load_task(entry, input_bindings=release.bindings)
    owners = {}
    admissions: dict[tuple[int, int], dict] = {}
    trigger_edge = None
    cancel_cycle = None
    accepted_cancels = 0
    terminal = []
    writes = 0

    def at_edge(tick: TickObservation) -> None:
      nonlocal trigger_edge, accepted_cancels, writes
      accepted_cancels += sum(
        x.message_type == "CANCEL_TASK" and x.beat_index == 0 for x in tick.g2t_accepted
      )
      for i, record in enumerate(tick.records):
        if record.kind != CN_REC_T2G_BEAT or i in tick.t2g_body:
          continue
        channel = next(s for s in port.slot_specs if s["slot_id"] == record.slot_id)
        msg = wire.unpack(record.data, port=(channel["channel_index"], channel["dir_index"]))
        if msg.message == "MEM_REQ":
          if trigger_edge is None:
            trigger_edge = tick.posedge
          writes += int(msg.values["mem_op"] != 0)
        if msg.message == "TASK_COMPLETION":
          terminal.append((msg.values["status"], msg.values["first_fault_ref"]))

    if cancel:
      port.attach_observer(at_edge)

    def observe_owner(_cycle: int, machine: TileGroup) -> None:
      nonlocal cancel_cycle
      for ticket in machine.admission.tickets.values():
        if ticket.state.name == "BIND_ACKED" and "other_ctx_final" not in refusals:
          # W1 now recognizes this exact ticket in ONE Context. Only the slot is changed.
          fields = {
            **ticket.key.to_wire_fields(),
            "txn_id": ticket.txn_id,
            "ctx_slot": 1 - ticket.ctx_slot,
            "ctx_generation": ticket.ctx_generation,
          }
          ctrl = next(s["slot_id"] for s in port.slot_specs if s["channel"] == "CTRL" and s["dir"] == "G2T")
          before = bytes(port.abi.status())
          refusals["other_ctx_final"] = port.abi.exec_drive(
            [(ctrl, wire.pack("TASK_COMMIT_FINAL", fields, 0))]
          )
          if refusals["other_ctx_final"] != CN_ERR_ARGS or bytes(port.abi.status()) != before:
            raise AssertionError("a valid W1 ticket authorized FINAL for a different physical Context")
        if ticket.accepted:
          owners[ticket.ctx_slot, ticket.ctx_generation] = ticket.key
          key = (ticket.ctx_slot, ticket.ctx_generation)
          if key not in admissions and ticket.arena_alloc_gen is not None:
            admissions[key] = admission_record(ticket)
          if cancel and trigger_edge is not None and cancel_cycle is None:
            machine.admission.cancel(ticket.tile_id, ticket.key, _cycle)
            cancel_cycle = _cycle

    window = drive_group(group, ports, cycle, budget, after_step=observe_owner)
    faults = _fault_records(group)
    pending = _residual_pending(group, ports)
    actual = None
    if window.incomplete is None and not faults and not group.sequencer.faulted:
      actual = store.read_hbm(release.bindings["Y"].base_iova, release.bindings["Y"].size_bytes)
    base = image.view["image"]["link_layout"]["text_base"]
    retired = [r for _, r in window.retirements]
    text_matches = bool(retired) and all(
      not r.field("trap")
      and 0 <= (off := r.field("pc") - base) <= len(image.text) - 4
      and off % 4 == 0
      and r.field("instruction") == int.from_bytes(image.text[off : off + 4], "little")
      for r in retired
    )
    result = port.read_vme_result()
    result_matches = (
      result is not None
      and result.package_hash.hex() == image.package_hash
      and result.program_epoch == epoch
      and result.slot_address == base
      and result.task_key is not None
      and owners.get((result.ctx_slot, result.ctx_generation)) == result.task_key
      and result.rvv_flags == result.vme_flags == 0
      and port.read_vme_result() is None
    )
    save_window(
      out,
      passive=normal is not None,
      inputs=identity_fields,
      admissions=list(admissions.values()),
      first_edge=first_edge,
      window=window,
      flags=[]
      if result is None
      else [
        {
          "ctx_slot": result.ctx_slot,
          "ctx_generation": result.ctx_generation,
          "rvv": result.rvv_flags,
          "vme": result.vme_flags,
        }
      ],
      outputs={} if actual is None else {"Y": actual},
    )
    outcome_ok = (
      trigger_edge is not None
      and cancel_cycle is not None
      and accepted_cancels == 1
      and terminal == [("RESET", 0)]
      and writes == 0
      and result is None
      and not port.observer_errors
      if cancel
      else actual == expected and result_matches
    )
    passed = (
      outcome_ok
      and window.incomplete is None
      and text_matches
      and refusals.get("other_ctx_final") == CN_ERR_ARGS
      and not pending
      and not window.unclosed
      and window.credit_closed
      and window.seq_closed
      and window.staged_clear
    )
    with library.open("rb") as stream:
      library_digest = hashlib.file_digest(stream, "sha256").hexdigest()
    receipt = {
      "pass": passed,
      "package": image.package_hash,
      "library_sha256": library_digest,
      "program_epoch": epoch,
      "slot": slot,
      "target": target["name"],
      "pre_clock_refusals": refusals,
      "cancel": {
        "trigger_mem_req_edge": trigger_edge,
        "issued_cycle": cancel_cycle,
        "accepted": accepted_cancels,
        "terminals": terminal,
        "external_writes": writes,
        "observer_errors": port.observer_errors,
      }
      if cancel
      else None,
      "retired": len(retired),
      "retired_exact_text": text_matches,
      "task_flags_and_identity_match": result_matches,
      "expected_y": expected.hex(),
      "actual_y": None if actual is None else actual.hex(),
      "incomplete": window.incomplete,
      "faults": faults,
      "residual": pending,
      "unclosed": window.unclosed,
      "status": window.status,
      "program_service": prepared.service.stats,
    }
    (out / "receipt.json").write_text(json.dumps(receipt, indent=2) + "\n")
    return passed
  finally:
    port.close()


if __name__ == "__main__":
  parser = argparse.ArgumentParser(description=__doc__)
  for arg in ("root", "config", "library", "out"):
    parser.add_argument(f"--{arg}", type=Path, required=True)
  parser.add_argument("--slot", choices=("A", "B"), required=True)
  parser.add_argument("--epoch", type=int, default=0)
  parser.add_argument("--budget", type=int, default=16000)
  parser.add_argument("--cancel-on-mem-req", action="store_true")
  parser.add_argument("--observe-against", type=Path, help="cold reference window for a passive replay")
  parser.add_argument("--capture-limits", type=Path, help="four bounded native capture limits (JSON)")
  args = parser.parse_args()
  raise SystemExit(
    0
    if run(
      args.root,
      args.slot,
      args.config,
      args.library,
      args.out,
      args.epoch,
      args.budget,
      args.cancel_on_mem_req,
      args.observe_against,
      None if args.capture_limits is None else json.loads(args.capture_limits.read_bytes()),
    )
    else 1
  )
