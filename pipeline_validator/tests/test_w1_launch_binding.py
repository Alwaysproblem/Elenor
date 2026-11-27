"""C040a / W1-04: the v6 launch binding that precedes every external FINAL.

A Group authorizes an external Task (``TASK_COMMIT_FINAL``) only after the Tile accepted its
launch: the immutable ``TASK_BIND_DESC`` records derived from the compiled role, then
``TASK_BIND`` naming the registered program identity, then ``ACK(TASK_BIND, ACCEPTED)``. A launch
without descriptors still owes that ACK. A refused or missing launch is still pre-FINAL and is
compensated through the exact ``TICKET_ROLLBACK`` proof.

The Verilated stub endpoint executes no text. Identities here are explicit unit images (see
``w1_lifecycle.register_launches``); nothing in this module claims kernel execution or residency.

Host side (pure Python): the shared ``launch_descriptors`` derivation on contiguous
multidimensional bf16 slices, its refusal of views that cannot be one direct move, and the
registration contract. Native cases cross the real C ABI in the container; the pytest bridge
asserts their recorded evidence.
"""

from __future__ import annotations

import json
import sys
from dataclasses import replace
from pathlib import Path

import pytest
from xdsl.dialects.builtin import ModuleOp

from pipeline_validator.config import HardwareConfig, SimConfig
from pipeline_validator.cosim import abi
from pipeline_validator.cosim.admission import AdmissionState
from pipeline_validator.cosim.tile_port import BoundaryMessage
from pipeline_validator.dialects.elenor import (
  NestAllocOp,
  NestAwaitOp,
  NestBuffer,
  NestContextOp,
  NestDispatchOp,
  NestL2View,
  NestReleaseOp,
  NestReturnOp,
  NestTask,
  NestTaskRangeOp,
  TileAllocOp,
  TileAwaitOp,
  TileLoadOp,
  TileProgramDefOp,
  TileReturnOp,
  TileSignalOp,
  TileSubviewOp,
)
from pipeline_validator.execution_ir import ExecTileGroupTask, ExecTileRoleBinding, launch_descriptors
from pipeline_validator.runtime.program_table import ProgramIdentity, ResidencyError
from pipeline_validator.tests.test_runtime import (
  compile_source,
  context_resources,
  prepare_group_source,
  tile_resources,
)
from pipeline_validator.tests.w1_lifecycle import (
  ObservedNative,
  assert_bound_before_final,
  launch_frames,
  native_cases,
  register_launches,
  start,
)
from pipeline_validator.tile_group import TileGroup

SLICE_DIMS = [4, 8, 64]  # bf16: one row (8 * 64 elements) is 1024 B
ROW_BYTES = 8 * 64 * 2
READER_BYTES = 256 * 256 * 2  # the default reader Grid moves one 128 KiB bf16 tile
LIFECYCLE = abi.CN_STUB_FLAG_LIFECYCLE | abi.CN_STUB_FLAG_INPUT_RELEASED


def _reader(name: str, dims: list[int], moves: list[dict], *, l1_bytes: int) -> TileProgramDefOp:
  """A role that only performs the given direct L2 -> L1 moves of its single L2 formal."""
  program = TileProgramDefOp(
    name,
    tile_resources(l1_bytes),
    arg_types=[NestTask(), NestBuffer.of(dims, "bf16")],
    arg_names=["task", "l2_buf"],
  )
  task_arg, buffer = program.body.block.args
  loads = []
  for index, move in enumerate(moves):
    sizes = move["sizes"]
    view = TileSubviewOp(
      buffer,
      task_arg if move["task_dim"] is not None else None,
      move["task_dim"],
      move["offsets"],
      sizes,
      [1] * len(sizes),
      NestL2View.of(sizes, "bf16"),
    )
    local = TileAllocOp(sizes, "bf16")
    load = TileLoadOp(view.result, local.result, f"e_load{index}")
    program.body.block.add_ops([view, local, load])
    loads.append(load)
  program.body.block.add_ops(
    [TileAwaitOp([load.result for load in loads]), TileSignalOp("input_released", task_arg), TileReturnOp()]
  )
  return program


def _dispatch(program: TileProgramDefOp, tasks: NestTaskRangeOp, buffer: NestAllocOp, tag: str):
  return NestDispatchOp(
    program.sym_name.data,
    tasks.result,
    [],
    [buffer.result],
    [],
    f"grid_{tag}",
    f"released_{tag}",
    "",
    l1_mode=0,
    bindings=[buffer.result],
    signal_policy={"input_released": "all_tasks"},
  )


def slice_module() -> ModuleOp:
  """``slicer`` loads three disjoint contiguous regions of one [4, 8, 64] bf16 buffer."""
  program = _reader(
    "slicer",
    SLICE_DIMS,
    [
      {"offsets": [0, 0, 0], "sizes": [2, 8, 64], "task_dim": None},  # rows 0-1
      {"offsets": [3, 5, 0], "sizes": [1, 3, 64], "task_dim": None},  # row 3, columns 5-7
      {"offsets": [2, 0, 0], "sizes": [1, 8, 64], "task_dim": 0},  # row 2 + the Task's id
    ],
    l1_bytes=8192,
  )
  tasks = NestTaskRangeOp(0, 1)
  buffer = NestAllocOp("slice", "in", SLICE_DIMS, "bf16")
  dispatch = _dispatch(program, tasks, buffer, "slice")
  context = NestContextOp(
    "c040a_slices",
    context_resources(1, 16384),
    [
      buffer,
      tasks,
      dispatch,
      NestReleaseOp(buffer.result, depends_on=[dispatch.input_released]),
      NestAwaitOp([dispatch.grid_done]),
      NestReturnOp(),
    ],
    placement=1,
  )
  return ModuleOp([program, context])


def task_rows_module(participants: int) -> ModuleOp:
  """``task_slicer`` loads the Task's own row of a [participants, 8, 64] bf16 buffer.

  The verifier requires the task range to match the placement popcount, so each Task owns one
  Tile: two Tasks run on two Tiles and two physical links carry the two records.
  """
  dims = [participants, 8, 64]
  program = _reader(
    "task_slicer", dims, [{"offsets": [0, 0, 0], "sizes": [1, 8, 64], "task_dim": 0}], l1_bytes=2048
  )
  tasks = NestTaskRangeOp(0, participants)
  buffer = NestAllocOp("rows", "in", dims, "bf16")
  dispatch = _dispatch(program, tasks, buffer, "rows")
  context = NestContextOp(
    "c040a_task_rows",
    context_resources(participants, 16384),
    [
      buffer,
      tasks,
      dispatch,
      NestReleaseOp(buffer.result, depends_on=[dispatch.input_released]),
      NestAwaitOp([dispatch.grid_done]),
      NestReturnOp(),
    ],
    placement=(1 << participants) - 1,
  )
  return ModuleOp([program, context])


def two_roles_module() -> ModuleOp:
  """One Task, two roles with different launch tables: ``one_row`` loads one record, ``two_rows`` two."""
  one = _reader(
    "one_row", [8, 64], [{"offsets": [0, 0], "sizes": [8, 64], "task_dim": None}], l1_bytes=2048
  )
  two = _reader(
    "two_rows",
    [4, 64],
    [
      {"offsets": [0, 0], "sizes": [2, 64], "task_dim": None},
      {"offsets": [2, 0], "sizes": [2, 64], "task_dim": None},
    ],
    l1_bytes=2048,
  )
  tasks = NestTaskRangeOp(0, 1)
  x = NestAllocOp("x", "in", [8, 64], "bf16")
  y = NestAllocOp("y", "in", [4, 64], "bf16")
  first = _dispatch(one, tasks, x, "one")
  second = _dispatch(two, tasks, y, "two")
  context = NestContextOp(
    "c040a_two_roles",
    context_resources(2, 16384, requested_contexts_per_tile=2),
    [
      x,
      y,
      tasks,
      first,
      second,
      NestReleaseOp(x.result, depends_on=[first.input_released]),
      NestReleaseOp(y.result, depends_on=[second.input_released]),
      NestAwaitOp([first.grid_done, second.grid_done]),
      NestReturnOp(),
    ],
    placement=1,
  )
  return ModuleOp([one, two, context])


def _compiled(module: ModuleOp) -> ExecTileGroupTask:
  sim = SimConfig(fidelity="runtime", context_count=2)
  artifact = compile_source(module, HardwareConfig().with_overrides(hbm_fixed_latency_cycles=10), sim)
  task = artifact.entry
  assert isinstance(task, ExecTileGroupTask)
  return task


def _role(task: ExecTileGroupTask, name: str) -> ExecTileRoleBinding:
  (role,) = [role for role in task.role_bindings.values() if role.tile_program.name == name]
  return role


# ---------------------------------------------------------------------------
# Host side: the shared derivation and the registration contract
# ---------------------------------------------------------------------------


def test_launch_descriptors_follow_row_major_offsets_of_contiguous_bf16_slices() -> None:
  role = _role(_compiled(slice_module()), "slicer")
  layout = role.tile_program.layout
  assert layout is not None
  frames = {row.buffer_id: row.arena_offset for row in layout.buffer_layouts}
  template = launch_descriptors(role)
  assert [(r["index"], r["direction"], r["handle"], r["bytes"], r["slot_offset"]) for r in template] == [
    (0, "l2_to_frame", "slice", 2048, 0),  # rows 0-1 start at element 0
    (1, "l2_to_frame", "slice", 384, 3712),  # row 3, columns 5-7: (3 * 512 + 5 * 64) * 2 B
    (2, "l2_to_frame", "slice", 1024, 2048),  # Task 0 owns row 2
  ]
  assert [r["frame_offset"] for r in template] == [frames["l1:0"], frames["l1:1"], frames["l1:2"]]
  # Only the task-indexed record moves with the logical Task; the registered template is Task 0's.
  moved = launch_descriptors(role, logical_task_id=1)
  assert [r["slot_offset"] for r in moved] == [0, 3712, 3072]
  assert moved[:2] == template[:2]
  with pytest.raises(ValueError, match="exceeds its backing"):
    launch_descriptors(role, logical_task_id=2)  # row 2 + 2 leaves the 4-row backing


def test_launch_descriptors_reject_views_that_cannot_be_one_direct_move() -> None:
  role = _role(_compiled(slice_module()), "slicer")
  program = role.tile_program
  first = program.descriptors["d0"]
  base_transfer = first.transfer
  assert base_transfer is not None
  source = base_transfer.src

  def with_source(view, *, length: int | None = None) -> ExecTileRoleBinding:
    transfer = replace(base_transfer, src=view, bytes=base_transfer.bytes if length is None else length)
    descriptors = {**program.descriptors, "d0": replace(first, transfer=transfer)}
    return replace(role, tile_program=replace(program, descriptors=descriptors))

  gapped = replace(source, dims=(2, 3, 64))  # 384 elements spread over a 704-element span
  with pytest.raises(ValueError, match="contiguous"):
    launch_descriptors(with_source(gapped, length=384))
  with pytest.raises(ValueError, match="exceeds view bytes"):
    launch_descriptors(with_source(gapped))
  with pytest.raises(ValueError, match="stride"):
    launch_descriptors(with_source(replace(source, strides=(1, 2, 1))))


def test_launch_registration_keeps_the_task_zero_template_and_refuses_any_rebind() -> None:
  sim = SimConfig(fidelity="runtime", context_count=2)
  hw = HardwareConfig().with_overrides(hbm_fixed_latency_cycles=10)
  group = TileGroup(hw, fidelity=sim.fidelity, context_count=sim.context_count)
  artifact = prepare_group_source(group, slice_module(), sim=sim)
  task = artifact.entry
  assert isinstance(task, ExecTileGroupTask)
  role = _role(task, "slicer")
  (identity,) = register_launches(group, task).values()
  register = group.admission.register_launch

  # The identity is registered in the Group's program table and is NOT the compiled digest.
  assert group.program_table.image_info(identity).identity == identity
  assert group.program_table.program_epoch(identity, 0) == 0
  assert identity.package_hash != role.tile_program.program_hash.to_bytes(32, "big")

  # Identical registration is inert and the table is an owned snapshot of the caller's records.
  owned = launch_descriptors(role)
  register(task.binding_id, role_id=role.role_id, identity=identity, descriptors=tuple(owned))
  owned[2]["slot_offset"] = ROW_BYTES * 7  # a later caller edit never reaches the table
  with pytest.raises(ValueError, match="cannot be rebound"):
    register(task.binding_id, role_id=role.role_id, identity=identity, descriptors=tuple(owned))
  register_launches(group, task)  # still the Task-0 table: inert

  # A per-Task table, another table or an absent table is a different launch, never an update.
  with pytest.raises(ValueError, match="cannot be rebound"):
    register(
      task.binding_id,
      role_id=role.role_id,
      identity=identity,
      descriptors=tuple(launch_descriptors(role, logical_task_id=1)),
    )
  with pytest.raises(ValueError, match="cannot be rebound"):
    register(task.binding_id, role_id=role.role_id, identity=identity, descriptors=())
  with pytest.raises(ValueError, match="consecutive"):
    register(task.binding_id, role_id=role.role_id, identity=identity, descriptors=(dict(owned[1]),))
  with pytest.raises(ValueError, match="invalid launch descriptor"):
    register(
      task.binding_id, role_id=role.role_id, identity=identity, descriptors=({**owned[0], "bytes": -1},)
    )
  with pytest.raises(ResidencyError, match="IDENTITY_UNKNOWN"):
    register(
      task.binding_id,
      descriptors=(),
      role_id=role.role_id,
      identity=ProgramIdentity(4040, 1, identity.package_hash),
    )


# ---------------------------------------------------------------------------
# Native cases: the Verilated stub endpoint through the real C ABI
# ---------------------------------------------------------------------------


def _stages(port: ObservedNative) -> list[tuple[str, str]]:
  """Every (stage, outcome) the endpoint answered, in arrival order."""
  return [(m.fields["ack_for_message_type"], m.fields["outcome"]) for m in port.messages("ACK")]


def _held_ticket(run, port: ObservedNative):
  """Advance to the tick the Group consumed ACK(TASK_COMMIT, HOLD_READY); return ticket and event."""
  run.until(lambda: ("TASK_COMMIT", "HOLD_READY") in _stages(port))
  (ticket,) = run.group.admission.tickets.values()
  event = run.group.event_table.get(ticket.route.event_id)
  assert event is not None
  return ticket, event


class LaunchRefused(ObservedNative):
  """Corrupt one outbound descriptor range; the RTL must emit the actual BIND refusal."""

  def __init__(self, tile_id: int, **kwargs) -> None:
    super().__init__(tile_id, **kwargs)
    self.bad_descriptors_sent = 0
    self.refusals: list[BoundaryMessage] = []

  def send(self, msg: BoundaryMessage) -> bytes:
    if msg.message_type == "TASK_BIND_DESC" and not self.bad_descriptors_sent:
      assert msg.fields["bytes"] > 0
      msg = replace(msg, fields={**msg.fields, "binding_offset": msg.fields["binding_bytes"]})
      self.bad_descriptors_sent += 1
    return super().send(msg)

  def pop_inbound(self) -> BoundaryMessage | None:
    msg = super().pop_inbound()
    if (
      msg is not None
      and msg.message_type == "ACK"
      and msg.fields["ack_for_message_type"] == "TASK_BIND"
      and msg.fields["outcome"] == "FAULT"
    ):
      self.refusals.append(msg)
    return msg

  def summary(self) -> dict:
    return {
      **super().summary(),
      "bad_descriptors_sent": self.bad_descriptors_sent,
      "bind_refusals": [[m.message_type, m.fields] for m in self.refusals],
    }


def missing_launch_case() -> dict:
  """No registered launch: the held Task compensates; no BIND, no FINAL, no authorization."""
  p = ObservedNative(0, stub_flags=LIFECYCLE, ready_seed=5)
  try:
    run = start(ports={0: p}, launch=False)
    ticket, event = _held_ticket(run, p)
    assert ticket.state is AdmissionState.COMPENSATE, "the refusal belongs between HOLD and BIND"
    run.finish(fault=True)
    assert not p.messages("TASK_BIND_DESC", sent=True) and not p.messages("TASK_BIND", sent=True)
    assert not p.messages("TASK_COMMIT_FINAL", sent=True) and not p.messages("TASK_COMPLETION")
    assert not p.messages("CANCEL_TASK", sent=True)
    assert _stages(p) == [
      ("TASK_PLAN", "ACCEPTED"),
      ("TASK_COMMIT", "HOLD_READY"),
      ("TICKET_ROLLBACK", "COMPENSATED"),
    ]
    assert ticket.state is AdmissionState.COMPENSATED and not ticket.accepted
    assert event.participant_refs == 0 and run.leases == run.pins == 0
    assert run.group.admission.stats["binds_issued"] == run.group.admission.stats["bind_descs_sent"] == 0
    return p.summary()
  finally:
    p.close()


def zero_descriptor_gate_case() -> dict:
  """A launch without descriptors still owes ACK(TASK_BIND, ACCEPTED) before FINAL."""
  p = ObservedNative(0, stub_flags=LIFECYCLE, ready_seed=5)
  try:
    run = start(reads=False, ports={0: p})
    g = run.group
    ticket, _event = _held_ticket(run, p)
    p.set_t2g_ready("CTRL", False)  # the Tile's answer to TASK_BIND cannot reach the Group
    run.until(lambda: bool(p.messages("TASK_BIND", sent=True)))
    (bind,) = p.messages("TASK_BIND", sent=True)
    run.until(lambda: p.g2t_accepted_seq("CTRL") >= bind.message_seq)
    for _ in range(8):
      run.tick()
    assert ticket.state is AdmissionState.BINDING and not ticket.accepted
    assert "TASK_BIND" in ticket.stage_seq and "TASK_COMMIT_FINAL" not in ticket.stage_seq
    assert not p.messages("TASK_BIND_DESC", sent=True) and bind.fields["desc_count"] == 0
    assert not p.messages("TASK_COMMIT_FINAL", sent=True) and not p.messages("TASK_COMPLETION")
    assert not any(stage == "TASK_BIND" for stage, _outcome in _stages(p))
    assert run.leases == 1 and run.pins == 0
    (identity,) = run.launch.values()
    assert bind.fields == {
      **identity.wire_fields(),
      "program_epoch": g.program_table.program_epoch(identity, ticket.tile_id),
      "txn_id": ticket.txn_id,
      "ctx_slot": ticket.ctx_slot,
      "ctx_generation": ticket.ctx_generation,
      "desc_count": 0,
    }
    p.set_t2g_ready("CTRL", True)
    run.finish()
    assert_bound_before_final(p, ticket.txn_id, descs=0)
    assert _stages(p) == [
      ("TASK_PLAN", "ACCEPTED"),
      ("TASK_COMMIT", "HOLD_READY"),
      ("TASK_BIND", "ACCEPTED"),
      ("TASK_COMMIT_FINAL", "ACCEPTED"),
    ]
    assert [m.fields["status"] for m in p.messages("TASK_COMPLETION")] == ["DONE"]
    return p.summary()
  finally:
    p.close()


def bind_fault_case() -> dict:
  """ACK(TASK_BIND, FAULT) is pre-FINAL: compensate exactly; never authorize, never DONE."""
  p = LaunchRefused(0, stub_flags=LIFECYCLE, ready_seed=5)
  try:
    run = start(ports={0: p})
    ticket, event = _held_ticket(run, p)
    run.finish(fault=True)
    assert len(p.refusals) == 1 and p.refusals[0].fields["outcome"] == "FAULT"
    assert p.bad_descriptors_sent == 1
    assert ticket.state is AdmissionState.COMPENSATED and not ticket.accepted
    assert not p.messages("TASK_COMMIT_FINAL", sent=True) and not p.messages("TASK_COMPLETION")
    assert not p.messages("CANCEL_TASK", sent=True)
    assert event.participant_refs == 0 and run.leases == run.pins == 0
    assert [stage for stage, _outcome in _stages(p)] == [
      "TASK_PLAN",
      "TASK_COMMIT",
      "TASK_BIND",
      "TICKET_ROLLBACK",
    ]
    assert run.group.pmu.events["admission_protocol_fault"] == 0  # one answer, never a conflict
    return p.summary()
  finally:
    p.close()


def descriptor_values_case() -> dict:
  """TASK_BIND_DESC names the live L2 allocation's generation and full size, never zeros."""
  p = ObservedNative(0, stub_flags=LIFECYCLE, ready_seed=5)
  try:
    run = start(ports={0: p})
    ticket, _event = _held_ticket(run, p)
    (route,) = run.group._grid_routes.values()
    role = route.binding
    (slot,) = role.actuals
    allocation = run.group._l2_handles[(route.sequencer.context_launch_generation, slot)]
    layout = role.tile_program.layout
    assert layout is not None
    (frame,) = [row for row in layout.buffer_layouts if row.buffer_id == "l1:0"]
    (desc,) = launch_frames(p, ticket.txn_id)["descs"]
    assert allocation.generation > 0 and allocation.size_bytes == READER_BYTES
    assert desc.fields == {
      "txn_id": ticket.txn_id,
      "ctx_slot": ticket.ctx_slot,
      "ctx_generation": ticket.ctx_generation,
      "desc_index": 0,
      "dir_in": 1,
      "binding_id": 1,
      "binding_generation": allocation.generation,
      "binding_offset": 0,
      "binding_bytes": allocation.size_bytes,
      "readable": 1,
      "writable": 0,
      "frame_offset": frame.arena_offset,
      "bytes": READER_BYTES,
    }
    assert ticket.memory_bindings == {1: allocation}
    run.finish()
    assert_bound_before_final(p, ticket.txn_id, descs=1)
    return {
      "generation": allocation.generation,
      "binding_bytes": allocation.size_bytes,
      "wire": p.summary(),
    }
  finally:
    p.close()


def task_rows_case() -> dict:
  """One frozen Task-0 template; each Task's record carries its own row offset and the one live
  allocation's size and generation. Two Tiles run the two Tasks, so two links carry them."""
  ports = {
    tile_id: ObservedNative(tile_id, stub_flags=LIFECYCLE, ready_seed=7 + tile_id) for tile_id in (0, 1)
  }
  try:
    run = start(module=task_rows_module(2), ports=ports)

    def finals_of(port: ObservedNative) -> dict[int, int]:
      """task_id -> txn_id of the FINAL frames this link carried."""
      finals = port.messages("TASK_COMMIT_FINAL", sent=True)
      return {m.fields["task_id"]: m.fields["txn_id"] for m in finals}

    run.until(lambda: all(len(finals_of(port)) == 1 for port in ports.values()))
    (route,) = run.group._grid_routes.values()
    allocation = run.group._l2_handles[(route.sequencer.context_launch_generation, "rows")]
    run.finish()
    seen: set[int] = set()
    for port in ports.values():
      ((task_id, txn_id),) = finals_of(port).items()
      frames = assert_bound_before_final(port, txn_id, descs=1)
      (desc,) = frames["descs"]
      assert desc.fields["bytes"] == ROW_BYTES and desc.fields["binding_offset"] == ROW_BYTES * task_id
      assert desc.fields["binding_bytes"] == allocation.size_bytes == 2 * ROW_BYTES
      assert desc.fields["binding_generation"] == allocation.generation > 0
      seen.add(task_id)
    assert seen == {0, 1}
    return {
      "generation": allocation.generation,
      "binding_bytes": allocation.size_bytes,
      "wire": [port.summary() for port in ports.values()],
    }
  finally:
    for port in ports.values():
      port.close()


def two_roles_case() -> dict:
  """Each role's BIND selects its own registration: identity and descriptor table both differ."""
  p = ObservedNative(0, stub_flags=LIFECYCLE, ready_seed=11)
  try:
    run = start(module=two_roles_module(), ports={0: p})
    assert run.group.loaded_program is not None
    task = run.group.loaded_program.entry
    assert isinstance(task, ExecTileGroupTask)
    run.until(lambda: len(p.messages("TASK_COMMIT_FINAL", sent=True)) == 2)
    run.finish()
    binds = p.messages("TASK_BIND", sent=True)
    assert len(binds) == 2
    tables: dict[int, tuple[tuple[int, int], ...]] = {}
    for bind in binds:
      (role_id,) = [
        role_id
        for role_id, identity in run.launch.items()
        if identity.wire_fields() == {name: bind.fields[name] for name in identity.wire_fields()}
      ]
      table = launch_descriptors(task.role_bindings[role_id])
      records = [
        m for m in p.messages("TASK_BIND_DESC", sent=True) if m.fields["txn_id"] == bind.fields["txn_id"]
      ]
      assert bind.fields["desc_count"] == len(table)
      tables[role_id] = tuple((d["bytes"], d["slot_offset"]) for d in table)
      assert tuple((m.fields["bytes"], m.fields["binding_offset"]) for m in records) == tables[role_id]
    assert sorted(len(table) for table in tables.values()) == [1, 2]
    return {"tables": sorted(tables.values()), "wire": p.summary()}
  finally:
    p.close()


def _sent(results: dict, case: str) -> list[list]:
  """Every [message_type, fields] pair the Group sent in one recorded native case.

  A case returns its transcript at the root or, when it spans several links, under ``wire``.
  """
  result = results[case]
  wires = result["wire"] if "wire" in result else [result]
  if isinstance(wires, dict):
    wires = [wires]
  return [m for wire in wires for m in wire["submitted"]]


def _sent_kinds(results: dict, case: str) -> list[str]:
  """The message types the Group sent in one recorded native case."""
  return [m[0] for m in _sent(results, case)]


def _sent_fields(results: dict, case: str, kind: str) -> list[dict]:
  """The field dicts of every ``kind`` frame the Group sent in one recorded native case."""
  return [m[1] for m in _sent(results, case) if m[0] == kind]


def test_native_launch_binding_precedes_every_external_final(tmp_path: Path) -> None:
  results = native_cases("test_w1_launch_binding", tmp_path)
  # A missing launch and a refused bind both compensate before FINAL: nothing is authorized.
  missing = _sent_kinds(results, "missing_launch")
  assert "TASK_BIND" not in missing and "TASK_COMMIT_FINAL" not in missing
  assert "TASK_COMMIT" in missing and "TICKET_ROLLBACK" in missing
  refused = _sent_kinds(results, "bind_fault")
  assert "TASK_BIND" in refused and "TASK_COMMIT_FINAL" not in refused
  assert "TICKET_ROLLBACK" in refused and len(results["bind_fault"]["bind_refusals"]) == 1
  for case, descs in (("missing_launch", 0), ("zero_descriptor_gate", 0), ("bind_fault", 1)):
    assert results[case]["evidence_tier"] == "stub"  # unit endpoint: no execution claim
    assert _sent_kinds(results, case).count("TASK_BIND_DESC") == descs
  # A launch without descriptors: TASK_BIND(desc_count=0) with a real digest precedes the FINAL.
  gate_kinds = _sent_kinds(results, "zero_descriptor_gate")
  (bind,) = _sent_fields(results, "zero_descriptor_gate", "TASK_BIND")
  assert bind["desc_count"] == 0 and bind["program_id"] > 0 and len(bind["package_hash"]) == 64
  assert "TASK_BIND_DESC" not in gate_kinds
  assert "TASK_COMMIT_FINAL" in gate_kinds[gate_kinds.index("TASK_BIND") + 1 :]
  gate_received = results["zero_descriptor_gate"]["received"]
  assert [m[1]["status"] for m in gate_received if m[0] == "TASK_COMPLETION"] == ["DONE"]
  # Descriptor records carry the live allocation's generation and full size, never zeros.
  values = results["descriptor_values"]
  assert values["generation"] > 0 and values["binding_bytes"] == READER_BYTES
  (desc,) = _sent_fields(results, "descriptor_values", "TASK_BIND_DESC")
  assert (desc["binding_generation"], desc["binding_bytes"], desc["bytes"]) == (
    values["generation"],
    READER_BYTES,
    READER_BYTES,
  )
  # Per-Task row offsets under one frozen template, one record on each of the two links.
  assert len(results["task_rows"]["wire"]) == 2
  rows = _sent_fields(results, "task_rows", "TASK_BIND_DESC")
  assert sorted(d["binding_offset"] for d in rows) == [0, ROW_BYTES]
  assert {d["binding_generation"] for d in rows} == {results["task_rows"]["generation"]}
  # Per-role registration selection: one 1024 B record against two 256 B records.
  assert results["two_roles"]["tables"] == [[[256, 0], [256, 256]], [[1024, 0]]]


if __name__ == "__main__":
  out = Path(sys.argv[1])
  results = {
    "missing_launch": missing_launch_case(),
    "zero_descriptor_gate": zero_descriptor_gate_case(),
    "bind_fault": bind_fault_case(),
    "descriptor_values": descriptor_values_case(),
    "task_rows": task_rows_case(),
    "two_roles": two_roles_case(),
  }
  (out / "c035.json").write_text(json.dumps(results, indent=2) + "\n")
