"""C040e host-side native MEMORY/PROGRAM service tests.

Every test drives a real compiled and loaded ``TileGroup`` (full_memory, a real ``ByteStore``)
whose Tile 0 is an external link, through the production admission coordinator to a ticket that
holds real pinned L2 views, with a real ``ProgramService`` and the production
``NativeTileServices``. The link is a ``TileProtocolStub`` plus exactly the P4 routing the Group
owner adds: MEMORY/PROGRAM frames reach ``NativeTileServices.handle`` with their follow-on bytes
inside the inbound drain, and ``advance`` runs when that drain ends. The Tile side of every
exchange is explicit test stimulus; no endpoint model, no arithmetic and no completion is
emulated, and the bytes the Group DMA moves are compared with what the MEM_REQs moved.
"""

from __future__ import annotations

import hashlib
from dataclasses import FrozenInstanceError, dataclass, replace
from typing import Any, cast

import pytest
from xdsl.dialects.builtin import ModuleOp
from xdsl.ir import Operation, SSAValue

from pipeline_validator.config import HardwareConfig, SimConfig
from pipeline_validator.cosim.admission import AdmissionState
from pipeline_validator.cosim.memory_service import (
  MEM_OP_READ,
  MEM_OP_WRITE,
  STATUS_FAULT,
  STATUS_OK,
  VIS_L2,
  VIS_NONE,
  MemoryService,
  MemoryServiceError,
)
from pipeline_validator.cosim.native_services import (
  L2_SCOPE_EPOCH,
  NativeServiceError,
  NativeTileServices,
  ServicePacket,
  is_service_message,
)
from pipeline_validator.cosim.program_service import ProgramImage, ProgramService
from pipeline_validator.cosim.tile_port import BoundaryMessage, TileProtocolStub
from pipeline_validator.dialects.elenor import (
  NestAllocOp,
  NestAwaitOp,
  NestBuffer,
  NestContextOp,
  NestDispatchOp,
  NestDMAStoreOp,
  NestGlobalMemref,
  NestGlobalView,
  NestL2View,
  NestPrefetchOp,
  NestReleaseOp,
  NestReturnOp,
  NestSubviewOp,
  NestTask,
  NestTaskRangeOp,
  TileAllocOp,
  TileAwaitOp,
  TileLoadOp,
  TileProgramDefOp,
  TileReturnOp,
  TileSignalOp,
  TileStoreOp,
  TileSubviewOp,
)
from pipeline_validator.execution_ir import GlobalBinding, launch_descriptors
from pipeline_validator.memory.allocator import MemoryInvariantError
from pipeline_validator.memory.byte_store import ByteStore
from pipeline_validator.memory.transfer import ResolvedMemoryView
from pipeline_validator.runtime.program_table import ProgramIdentity, ResidencyState, ResidencyStorage
from pipeline_validator.tests.test_runtime import context_resources, prepare_group_source, tile_resources
from pipeline_validator.tests.w1_lifecycle import Run
from pipeline_validator.tile_group import TileGroup

CONTEXTS = 2
DIMS = [32]  # 32 x i32 = 128 B per buffer
BYTES = 128
ARENA_ELEMS = 4096
HBM_BASE = 0x1000000
BINDINGS = {"arena": GlobalBinding("arena", HBM_BASE, ARENA_ELEMS * 4, "rw")}
INPUT = bytes(range(BYTES))  # host-seeded HBM bytes the Group DMA prefetches into L2
OUTPUT = bytes(range(BYTES, 2 * BYTES))  # what the Tile's MFE store writes into L2
ARENA = 7  # the Arena generation the Tile reports after FINAL
SOURCE, OUTPUT_SLOT = 0, 1  # launch descriptor indexes
LAUNCH_STORAGE = ResidencyStorage(capacity_bytes=8192, slot_bytes=2048, slot_count=4)
# Explicit unit image of the compiled role: deterministic text bytes, never a sealed package.
TEXT = bytes((7 * index + 3) % 251 for index in range(144))  # 64/64/16-byte read chunks
PACKAGE_HASH = hashlib.sha256(b"c040e-unit-package").digest()
LOCAL_HANDLE = 0x5A5A5A5A5A5A5A5A
MEM_REQ_NAMES = (
  "tile_id",
  "ctx_slot",
  "ctx_generation",
  "txn_id",
  "slice_id",
  "slice_count",
  "arena_alloc_gen",
  "binding_id",
  "binding_generation",
  "binding_offset",
  "scope_epoch",
  "mem_op",
  "length",
)


def copy_module(*, prefetch_input: bool = True) -> ModuleOp:
  """A real copy Grid: MFE load L2 -> L1, then MFE store L1 -> L2 (two direct-move launches)."""
  program = TileProgramDefOp(
    "copy",
    tile_resources(2048),
    arg_types=[NestTask(), NestBuffer.of(DIMS, "i32"), NestBuffer.of(DIMS, "i32")],
    arg_names=["task", "source", "output"],
  )
  task, source, output = program.body.block.args
  source_view = TileSubviewOp(source, None, None, [0], DIMS, [1], NestL2View.of(DIMS, "i32"))
  output_view = TileSubviewOp(output, None, None, [0], DIMS, [1], NestL2View.of(DIMS, "i32"))
  work = TileAllocOp(DIMS, "i32")
  load = TileLoadOp(source_view.result, work.result, "copy_load")
  store = TileStoreOp(work.result, output_view.result, "copy_store")
  program.body.block.add_ops(
    [
      source_view,
      output_view,
      work,
      load,
      TileAwaitOp([load.result]),
      TileSignalOp("input_released", task),
      store,
      TileAwaitOp([store.result]),
      TileSignalOp("output_ready", task),
      TileReturnOp(),
    ]
  )
  context = NestContextOp(
    "ctx_copy",
    context_resources(1, 8192),
    placement=1,  # Tile 0 is the external link
    arg_types=[NestGlobalMemref.of([ARENA_ELEMS], "i32")],
    arg_names=["arena"],
  )
  arena = context.body.block.args[0]
  source_buffer = NestAllocOp("source", "in", DIMS, "i32")
  output_buffer = NestAllocOp("output", "out", DIMS, "i32")
  # Optional input half: without the prefetch the Grid reads bytes the Group never placed.
  input_ops: list[Operation] = []
  prefetch_done: list[SSAValue] = []
  if prefetch_input:
    source_global = NestSubviewOp(arena, [0], DIMS, [1], NestGlobalView.of(DIMS, "i32"))
    prefetch = NestPrefetchOp(source_global.result, source_buffer.result, "input_prefetch")
    input_ops = [source_global, prefetch]
    prefetch_done = [prefetch.result]
  output_global = NestSubviewOp(arena, [DIMS[0]], DIMS, [1], NestGlobalView.of(DIMS, "i32"))
  tasks = NestTaskRangeOp(0, 1)
  dispatch = NestDispatchOp(
    "copy",
    tasks.result,
    [],
    [source_buffer.result],
    [output_buffer.result],
    "copy_grid",
    "copy_read",
    "copy_ready",
    l1_mode=0,
    bindings=[source_buffer.result, output_buffer.result],
    signal_policy={"input_released": "all_tasks", "output_ready": "all_tasks"},
    depends_on=prefetch_done,
  )
  store_dma = NestDMAStoreOp(
    output_buffer.result, output_global.result, "output_store", depends_on=[dispatch.output_ready]
  )
  input_events = [dispatch.input_released, *prefetch_done]
  context.body.block.add_ops(
    [
      source_buffer,
      output_buffer,
      *input_ops,
      output_global,
      tasks,
      dispatch,
      store_dma,
      NestReleaseOp(source_buffer.result, depends_on=input_events),
      NestReleaseOp(output_buffer.result, depends_on=[store_dma.result]),
      NestAwaitOp([dispatch.grid_done, store_dma.result]),
      NestReturnOp(),
    ]
  )
  return ModuleOp([program, context])


def reader_module(participants: int) -> ModuleOp:
  """A read-only Grid whose tasks all load the same L2 input: one Grid view, several Tiles."""
  program = TileProgramDefOp(
    "reader",
    tile_resources(2048),
    arg_types=[NestTask(), NestBuffer.of(DIMS, "i32")],
    arg_names=["task", "source"],
  )
  task, source = program.body.block.args
  view = TileSubviewOp(source, None, None, [0], DIMS, [1], NestL2View.of(DIMS, "i32"))
  local = TileAllocOp(DIMS, "i32")
  load = TileLoadOp(view.result, local.result, "read_load")
  program.body.block.add_ops(
    [view, local, load, TileAwaitOp([load.result]), TileSignalOp("input_released", task), TileReturnOp()]
  )
  context = NestContextOp(
    "ctx_read",
    context_resources(participants, 8192),
    placement=(1 << participants) - 1,  # Tiles 0..participants-1 are the external links
    arg_types=[NestGlobalMemref.of([ARENA_ELEMS], "i32")],
    arg_names=["arena"],
  )
  arena = context.body.block.args[0]
  source_buffer = NestAllocOp("source", "in", DIMS, "i32")
  source_global = NestSubviewOp(arena, [0], DIMS, [1], NestGlobalView.of(DIMS, "i32"))
  prefetch = NestPrefetchOp(source_global.result, source_buffer.result, "input_prefetch")
  tasks = NestTaskRangeOp(0, participants)
  dispatch = NestDispatchOp(
    "reader",
    tasks.result,
    [],
    [source_buffer.result],
    [],
    "read_grid",
    "read_done",
    "",
    l1_mode=0,
    bindings=[source_buffer.result],
    signal_policy={"input_released": "all_tasks"},
    depends_on=[prefetch.result],
  )
  context.body.block.add_ops(
    [
      source_buffer,
      source_global,
      prefetch,
      tasks,
      dispatch,
      NestReleaseOp(source_buffer.result, depends_on=[dispatch.input_released, prefetch.result]),
      NestAwaitOp([dispatch.grid_done]),
      NestReturnOp(),
    ]
  )
  return ModuleOp([program, context])


class ServicePort(TileProtocolStub):
  """External-link stimulus and observation; production TileGroup owns service routing."""

  def __init__(self, tile_id: int = 0) -> None:
    super().__init__(tile_id, context_count=CONTEXTS)
    self.sent: list[BoundaryMessage] = []
    self.answers: list[tuple[BoundaryMessage, bytes]] = []  # ServicePackets the link carried

  # Tile -> Group stimulus, as the transport delivers it.
  def emit(
    self, message_type: str, fields: dict, payload: bytes = b"", *, local_handle: int | None = None
  ) -> None:
    self._emit_t2g(message_type, fields)
    message = self._inbound[-1]
    self._inbound[-1] = replace(message, payload=payload, install_handle=local_handle)

  def send(self, msg: BoundaryMessage) -> bytes:
    blob = super().send(msg)
    self.sent.append(self._outbox[-1][0])
    if msg.channel in ("MEMORY", "PROGRAM"):
      self.answers.append((self._outbox[-1][0], msg.payload))
    return blob

  def accepted(self, message_type: str) -> bool:
    return any(
      self.g2t_accepted_seq(message.channel) >= message.message_seq
      for message in self.sent
      if message.message_type == message_type
    )

  def of(self, message_type: str) -> list[tuple[BoundaryMessage, bytes]]:
    return [(message, payload) for message, payload in self.answers if message.message_type == message_type]


@dataclass
class Bench:
  run: Run
  ports: dict[int, ServicePort]  # one external link per participating Tile
  native: NativeTileServices
  store: ByteStore
  identity: ProgramIdentity

  @property
  def port(self) -> ServicePort:
    return self.ports[0]

  def ticket(self, tile: int):
    """The live admission ticket of one external Tile."""
    return next(t for t in self.run.group.admission.tickets.values() if t.tile_id == tile)


def build(
  *, participants: int = 1, prefetch_input: bool = True, attach_program: bool = False, **native_options
) -> Bench:
  """A real Group on the compiler/loader path with Tiles 0..participants-1 as external links.

  ``attach_program=False`` is the deliberate control/memory module-unit seam: admission
  supplies no program text and must not claim managed residency.  Program lifecycle tests
  opt in explicitly and then drive the real cold-install traffic themselves.
  """
  hw = HardwareConfig().with_overrides(hbm_fixed_latency_cycles=10)
  sim = SimConfig(fidelity="full_memory", context_count=CONTEXTS)
  store = ByteStore()
  ports = {tile: ServicePort(tile) for tile in range(participants)}
  group = TileGroup(
    hw, fidelity="full_memory", context_count=CONTEXTS, byte_store=store, boundary_ports=ports
  )
  module = copy_module(prefetch_input=prefetch_input) if participants == 1 else reader_module(participants)
  artifact = prepare_group_source(group, module, BINDINGS, sim=sim)
  store.seed_hbm(HBM_BASE, INPUT)
  ((role_id, role),) = sorted(artifact.entry.role_bindings.items())
  image = ProgramImage(
    program_id=role.tile_program.program_id,
    version=role.tile_program.version,
    package_hash=PACKAGE_HASH,
    program_epoch=0,
    text=TEXT,
  )
  manager = group.program_table
  manager.configure_storage(LAUNCH_STORAGE)
  identity = manager.register_image(image, slot=1)  # the wire slot is the address 2048, not index 1
  group.admission.register_launch(
    artifact.entry.binding_id,
    role_id=role_id,
    identity=identity,
    descriptors=tuple(launch_descriptors(role)),
  )
  if attach_program:
    manager.attach(0, ProgramService(hbm=group.hbm))
  native = NativeTileServices(group, **native_options)
  group.native_services = native
  group.load_task(artifact.entry, input_bindings=BINDINGS)
  return Bench(Run(group), ports, native, store, identity)


# ---- admission stimulus: the production coordinator over the real link -------------------


def ack(run: Run, ticket, stage: str, outcome: str) -> None:
  run.group.admission.handle(
    ticket.tile_id,
    BoundaryMessage(
      "ACK",
      "CTRL",
      "T2G",
      {
        "txn_id": ticket.txn_id,
        "ack_for_message_type": stage,
        "op_seq": 0,
        "outcome": outcome,
        "wait_reason": None,
      },
    ),
    run.cycle,
  )


def report(run: Run, ticket, version: int, arena: int) -> None:
  run.group.admission.handle(
    ticket.tile_id,
    BoundaryMessage(
      "RESOURCE_UPDATE",
      "EVENT",
      "T2G",
      {
        "tile_id": ticket.tile_id,
        "ctx_slot": ticket.ctx_slot,
        "ctx_generation": ticket.ctx_generation,
        "version": version,
        "arena_alloc_gen": arena,
      },
    ),
    run.cycle,
  )


def link_accepted(run: Run, port: ServicePort, ticket, stage: str) -> None:
  run.until(lambda: port.g2t_accepted_seq("CTRL") >= ticket.stage_seq[stage])


def bound(bench: Bench, tile: int = 0):
  """The real coordinator up to ACK(TASK_BIND, ACCEPTED) for ``tile``; no FINAL was issued yet."""
  run, port = bench.run, bench.ports[tile]
  run.until(
    lambda: any(
      t.tile_id == tile and t.state is AdmissionState.HOLD_REQ for t in run.group.admission.tickets.values()
    )
  )
  ticket = bench.ticket(tile)
  link_accepted(run, port, ticket, "TASK_COMMIT")
  ack(run, ticket, "TASK_COMMIT", "HOLD_READY")
  report(run, ticket, 1, 0)  # the provisional HOLD report: Arena 0 is never authority
  run.until(lambda: "TASK_BIND" in ticket.stage_seq)
  link_accepted(run, port, ticket, "TASK_BIND")
  ack(run, ticket, "TASK_BIND", "ACCEPTED")
  assert ticket.state is AdmissionState.BIND_ACKED and ticket.memory_bindings
  return ticket


def held(bench: Bench, tile: int = 0):
  """A ticket whose FINAL the link accepted; the Tile has not answered it."""
  ticket = bound(bench, tile)
  run, port = bench.run, bench.ports[tile]
  run.until(lambda: "TASK_COMMIT_FINAL" in ticket.stage_seq)
  link_accepted(run, port, ticket, "TASK_COMMIT_FINAL")
  assert not ticket.accepted and ticket.arena_alloc_gen is None
  return ticket


def accepted(bench: Bench, arena: int | None = ARENA, tile: int = 0):
  """A FINAL-ACCEPTED ticket; ``arena`` is the generation the Tile reported (None: not yet)."""
  ticket = held(bench, tile)
  ack(bench.run, ticket, "TASK_COMMIT_FINAL", "ACCEPTED")
  if arena is not None:
    report(bench.run, ticket, 2, arena)
  assert ticket.accepted and ticket.arena_alloc_gen == arena
  return ticket


# ---- memory stimulus and observation ------------------------------------------------------


def source_of(ticket):
  """The pinned L2 view the first launch descriptor reads."""
  return ticket.memory_bindings[ticket.bind_descs[SOURCE]["binding_id"]]


def handles(ticket) -> tuple:
  """The pinned L2 views of the copy Grid's two launch descriptors: (source, output)."""
  return tuple(
    ticket.memory_bindings[ticket.bind_descs[index]["binding_id"]] for index in (SOURCE, OUTPUT_SLOT)
  )


def view(group: TileGroup, handle, offset: int, length: int) -> ResolvedMemoryView:
  segments = group.l2_sram.resolve_segments(handle, offset, length)
  return ResolvedMemoryView(
    handle=handle,
    offset_bytes=offset,
    size_bytes=length,
    permissions=group.l2_sram.permissions(handle),
    address=segments[0].address,
    segments=segments,
  )


def l2_bytes(bench: Bench, handle, offset: int = 0, length: int = BYTES) -> bytes | None:
  """The real L2 bytes of a view, or None while any of them is still uninitialised."""
  try:
    return bench.store.read_view(view(bench.run.group, handle, offset, length))
  except MemoryInvariantError:
    return None


def prefetched(bench: Bench, ticket) -> None:
  bench.run.until(lambda: l2_bytes(bench, source_of(ticket)) == INPUT)


def mem_req(
  bench: Bench,
  ticket,
  *,
  txn: int,
  descriptor: int,
  op: int,
  offset: int = 0,
  length: int = BYTES,
  payload: bytes = b"",
  arena: int = ARENA,
  scope: int = L2_SCOPE_EPOCH,
  generation: int | None = None,
  binding_id: int | None = None,
  ctx_generation: int | None = None,
  claims: int | None = None,  # the tile_id the frame names; the live one unless forging one
  slice_id: int = 0,
  slice_count: int = 1,
) -> None:
  """One Tile MEM_REQ for a launch descriptor; every provenance field defaults to the live one."""
  desc = ticket.bind_descs[descriptor]
  bench.ports[ticket.tile_id].emit(
    "MEM_REQ",
    {
      "tile_id": ticket.tile_id if claims is None else claims,
      "ctx_slot": ticket.ctx_slot,
      "ctx_generation": ticket.ctx_generation if ctx_generation is None else ctx_generation,
      "txn_id": txn,
      "slice_id": slice_id,
      "slice_count": slice_count,
      "arena_alloc_gen": arena,
      "binding_id": desc["binding_id"] if binding_id is None else binding_id,
      "binding_generation": desc["binding_generation"] if generation is None else generation,
      "binding_offset": offset,
      "scope_epoch": scope,
      "mem_op": op,
      "length": length,
    },
    payload,
  )


def terminal(
  bench: Bench,
  txn: int,
  state: str = "COMPLETED",
  *,
  tile: int = 0,
  slice_id: int = 0,
  slice_count: int = 1,
) -> None:
  bench.ports[tile].emit(
    "TERMINAL_ACK", {"txn_id": txn, "slice_id": slice_id, "slice_count": slice_count, "final_state": state}
  )


def reject_service_frame(bench: Bench, match: str) -> NativeServiceError:
  """Inspect a service-level rejection without running the Group's fail-stop policy.

  These negative API cases keep their ledger for subsequent idempotency assertions.
  The actual Group fault/drain behavior has its own fresh-run integration test.
  """
  pending = [(tile, port) for tile, port in bench.ports.items() if port.poll_inbound()]
  assert len(pending) == 1
  tile, port = pending[0]
  message = port.pop_inbound()
  assert message is not None and is_service_message(message)
  with pytest.raises(NativeServiceError, match=match) as fault:
    bench.native.handle(tile, message, message.payload, local_handle=message.install_handle)
  return fault.value


def close_faults(bench: Bench, *txns: int, tile: int = 0) -> None:
  """The Tile settles every request it got a FAULT for with FAULTED terminals."""
  for txn in txns:
    terminal(bench, txn, "FAULTED", tile=tile)
  bench.run.tick()
  bench.native.assert_closed()


def retire(bench: Bench, ticket, phases: tuple[str, ...] = ("input_released", "output_ready")) -> None:
  """The Tile's phase signals and retire chain, through the real retirement coordinator."""
  run, port = bench.run, bench.ports[ticket.tile_id]
  key = ticket.key.to_wire_fields()
  for phase in phases:
    port.emit("PHASE_SIGNAL", {**key, "direction": phase})
  port.emit(
    "RETIRE_READY",
    {**key, "ctx_slot": ticket.ctx_slot, "ctx_generation": ticket.ctx_generation, "drain_evidence_seq": 1},
  )
  run.until(lambda: port.accepted("RETIRE"))
  port.emit("TASK_COMPLETION", {**key, "status": "DONE", "first_fault_ref": 0})


# ---------------------------------------------------------------------------
# MEMORY: real L2 bytes, the backing reference, terminals
# ---------------------------------------------------------------------------


def test_read_returns_the_prefetched_l2_bytes_and_the_terminal_returns_the_backing_reference() -> None:
  bench = build()
  ticket = accepted(bench)
  prefetched(bench, ticket)
  source, output = handles(ticket)
  assert bench.native.has_outstanding() is False
  mem_req(bench, ticket, txn=1, descriptor=SOURCE, op=MEM_OP_READ)
  bench.run.tick()

  ((response, payload),) = bench.port.of("MEM_RSP")
  assert (response.channel, response.direction) == ("MEMORY", "G2T")
  assert response.fields == {
    "txn_id": 1,
    "slice_id": 0,
    "binding_generation": source.generation,  # the actual AllocationHandle generation
    "visibility": VIS_NONE,
    "status": STATUS_OK,
  }
  assert payload == INPUT  # exactly the bytes the Group DMA prefetched, read from the L2 view
  assert bench.store.read_hbm(HBM_BASE, BYTES) == INPUT  # HBM was not read for the Tile
  memory = bench.native.memory(0)
  assert memory.stats.bytes_read == BYTES and memory.stats.bytes_written == 0
  group = bench.run.group
  assert group.l2_sram.has_inflight_references(source) is True
  assert group.l2_sram.has_inflight_references(output) is False
  assert memory.unclosed() == [f"txn=1:slice=0:l2:{source.allocation_id}:r"]
  assert bench.native.has_outstanding(0) and bench.native.has_outstanding()
  with pytest.raises(NativeServiceError, match="TERMINAL_REFS_OUTSTANDING") as owed:
    bench.native.assert_closed()
  assert f"tile 0 txn=1:slice=0:l2:{source.allocation_id}:r" in str(owed.value)

  terminal(bench, 1, "COMPLETED")
  bench.run.tick()
  assert group.l2_sram.has_inflight_references(source) is False
  assert bench.run.pins == 2  # the Task's own L2 pins are a different ledger: untouched
  assert memory.stats.terminal_acks == 1
  assert bench.native.has_outstanding() is False
  bench.native.assert_closed()
  assert l2_bytes(bench, source) == INPUT


def test_two_links_may_read_one_shared_grid_view_and_each_terminal_releases_only_its_own() -> None:
  bench = build(participants=2)
  tickets = [accepted(bench, tile=tile) for tile in (0, 1)]
  source = source_of(tickets[0])
  assert source_of(tickets[1]) is source  # one pinned Grid view serves both Tiles
  prefetched(bench, tickets[0])
  group, native = bench.run.group, bench.native
  # Transaction ids are link-scoped: both Tiles legitimately start at (txn 1, slice 0).
  for tile in (0, 1):
    mem_req(bench, tickets[tile], txn=1, descriptor=SOURCE, op=MEM_OP_READ)
  bench.run.tick()
  for tile in (0, 1):
    ((response, payload),) = bench.ports[tile].of("MEM_RSP")
    assert response.fields == {
      "txn_id": 1,
      "slice_id": 0,
      "binding_generation": source.generation,
      "visibility": VIS_NONE,
      "status": STATUS_OK,
    }
    assert payload == INPUT
    assert native.memory(tile).unclosed() == [f"txn=1:slice=0:l2:{source.allocation_id}:r"]
  assert group.l2_sram.snapshot()["inflight_count"] == 2  # one reference per link on the one view
  assert group.l2_sram.has_inflight_references(source) is True

  terminal(bench, 1, "COMPLETED", tile=0)
  bench.run.tick()
  assert group.l2_sram.snapshot()["inflight_count"] == 1  # Tile 1's reference stands
  assert group.l2_sram.has_inflight_references(source) is True
  assert native.memory(0).unclosed() == [] and native.has_outstanding(0) is False
  assert native.has_outstanding(1) and native.has_outstanding()
  terminal(bench, 1, "COMPLETED", tile=0)  # a replay on link 0 releases nothing on link 1
  reject_service_frame(bench, "TERMINAL_ACK_UNKNOWN")
  assert group.l2_sram.snapshot()["inflight_count"] == 1
  terminal(bench, 1, "ISOLATED", tile=1)
  bench.run.tick()
  assert group.l2_sram.has_inflight_references(source) is False
  assert group.l2_sram.snapshot()["inflight_count"] == 0
  native.assert_closed()
  assert l2_bytes(bench, source) == INPUT


def test_write_lands_in_l2_exactly_once_and_the_group_dma_stores_those_bytes() -> None:
  bench = build()
  ticket = accepted(bench)
  prefetched(bench, ticket)
  source, output = handles(ticket)
  assert l2_bytes(bench, output) is None  # never written: no zero-filled shadow exists
  memory = bench.native.memory(0)
  mem_req(bench, ticket, txn=1, descriptor=OUTPUT_SLOT, op=MEM_OP_WRITE, payload=OUTPUT, arena=ARENA + 1)
  bench.run.tick()
  ((stale, stale_payload),) = bench.port.of("MEM_RSP")
  assert stale.fields["status"] == STATUS_FAULT and stale.fields["visibility"] == VIS_NONE
  assert stale_payload == b"" and l2_bytes(bench, output) is None

  mem_req(bench, ticket, txn=2, descriptor=OUTPUT_SLOT, op=MEM_OP_WRITE, payload=OUTPUT)
  bench.run.tick()
  ((response, payload),) = bench.port.of("MEM_RSP")[1:]
  assert response.fields == {
    "txn_id": 2,
    "slice_id": 0,
    "binding_generation": output.generation,
    "visibility": VIS_L2,  # L2-visible, not HBM-persisted
    "status": STATUS_OK,
  }
  assert payload == b""
  assert l2_bytes(bench, output) == OUTPUT
  assert memory.stats.bytes_written == BYTES
  assert bench.run.group.l2_sram.has_inflight_references(output) is True
  assert bench.run.group.l2_sram.has_inflight_references(source) is False
  mem_req(bench, ticket, txn=2, descriptor=OUTPUT_SLOT, op=MEM_OP_WRITE, payload=OUTPUT)
  reject_service_frame(bench, "MEM_REQ_DUPLICATE")  # a replayed slice: no second answer, no second write
  assert memory.stats.bytes_written == BYTES
  assert l2_bytes(bench, output) == OUTPUT
  assert len(bench.port.of("MEM_RSP")) == 2

  terminal(bench, 2, "COMPLETED")
  terminal(bench, 1, "FAULTED")
  bench.run.tick()
  bench.native.assert_closed()
  retire(bench, ticket)
  bench.run.finish()
  # The Group's own GLOBAL_STORE moved the L2 bytes the MEM_REQ wrote to HBM.
  assert bench.store.read_hbm(HBM_BASE + BYTES, BYTES) == OUTPUT
  assert bench.store.read_hbm(HBM_BASE, BYTES) == INPUT


def test_stale_context_arena_binding_and_scope_are_faulted_without_moving_a_byte() -> None:
  bench = build()
  ticket = accepted(bench)
  prefetched(bench, ticket)
  source, output = handles(ticket)
  mem_req(bench, ticket, txn=1, descriptor=SOURCE, op=MEM_OP_READ, ctx_generation=ticket.ctx_generation + 1)
  mem_req(bench, ticket, txn=2, descriptor=SOURCE, op=MEM_OP_READ, arena=ARENA + 1)
  mem_req(bench, ticket, txn=3, descriptor=SOURCE, op=MEM_OP_READ, scope=L2_SCOPE_EPOCH + 1)
  mem_req(bench, ticket, txn=4, descriptor=SOURCE, op=MEM_OP_READ, binding_id=9)
  mem_req(bench, ticket, txn=5, descriptor=SOURCE, op=MEM_OP_READ, generation=source.generation + 1)
  mem_req(
    bench,
    ticket,
    txn=6,
    descriptor=OUTPUT_SLOT,
    op=MEM_OP_WRITE,
    payload=OUTPUT,
    generation=output.generation + 1,
  )
  bench.run.tick()

  answers = bench.port.of("MEM_RSP")
  assert [message.fields["txn_id"] for message, _ in answers] == [1, 2, 3, 4, 5, 6]
  assert all(
    message.fields["status"] == STATUS_FAULT and message.fields["visibility"] == VIS_NONE
    for message, _ in answers
  )
  assert all(payload == b"" for _, payload in answers)  # a FAULT carries no data
  # The rejected generation is echoed: it is what the Tile matches a response on.
  assert answers[4][0].fields["binding_generation"] == source.generation + 1
  assert bench.native.faults == {
    "STALE_CONTEXT": 1,
    "STALE_ARENA": 1,
    "STALE_SCOPE": 1,
    "UNKNOWN_BINDING": 1,
    "STALE_BINDING_GENERATION": 2,
  }
  memory = bench.native.memory(0)
  assert memory.stats.requests_accepted == 0
  assert memory.stats.bytes_read == memory.stats.bytes_written == 0
  group = bench.run.group
  assert not group.l2_sram.has_inflight_references(source)
  assert not group.l2_sram.has_inflight_references(output)
  assert l2_bytes(bench, source) == INPUT and l2_bytes(bench, output) is None
  assert bench.native.has_outstanding(0)  # six FAULTED terminals are owed

  terminal(bench, 1, "COMPLETED")  # a request answered FAULT cannot complete
  reject_service_frame(bench, "TERMINAL_ACK_STATE")
  assert len(memory.unclosed()) == 6
  close_faults(bench, 1, 2, 3, 4, 5, 6)
  assert memory.stats.fault_answers == memory.stats.fault_terminals == 6
  mem_req(bench, ticket, txn=2, descriptor=SOURCE, op=MEM_OP_READ, arena=ARENA + 1)
  reject_service_frame(bench, "MEM_REQ_DUPLICATE")  # a closed slice is spent for the run


def test_range_and_permission_faults_and_a_legal_sub_range_read() -> None:
  bench = build()
  ticket = accepted(bench)
  prefetched(bench, ticket)
  mem_req(bench, ticket, txn=1, descriptor=SOURCE, op=MEM_OP_READ, offset=BYTES - 8, length=16)
  mem_req(bench, ticket, txn=2, descriptor=SOURCE, op=MEM_OP_WRITE, length=16, payload=bytes(16))
  mem_req(bench, ticket, txn=3, descriptor=OUTPUT_SLOT, op=MEM_OP_READ)
  mem_req(
    bench,
    ticket,
    txn=4,
    descriptor=OUTPUT_SLOT,
    op=MEM_OP_WRITE,
    offset=BYTES + 1,
    length=8,
    payload=bytes(8),
  )
  mem_req(bench, ticket, txn=5, descriptor=SOURCE, op=MEM_OP_READ, offset=32, length=64)
  bench.run.tick()

  answers = bench.port.of("MEM_RSP")
  assert [message.fields["status"] for message, _ in answers] == [STATUS_FAULT] * 4 + [STATUS_OK]
  assert bench.native.faults == {"RANGE": 2, "PERMISSION": 2}
  assert answers[4][1] == INPUT[32:96]
  source, output = handles(ticket)
  assert not bench.run.group.l2_sram.has_inflight_references(output)
  assert l2_bytes(bench, source) == INPUT
  for txn in (1, 2, 3, 4):
    terminal(bench, txn, "FAULTED")
  terminal(bench, 5, "COMPLETED")
  bench.run.tick()
  bench.native.assert_closed()


def test_a_read_of_bytes_the_group_never_placed_is_a_fault_not_zero_bytes() -> None:
  bench = build(prefetch_input=False)  # a reader Grid whose input the Group never prefetches
  ticket = accepted(bench)
  source, _ = handles(ticket)
  assert l2_bytes(bench, source) is None
  mem_req(bench, ticket, txn=1, descriptor=SOURCE, op=MEM_OP_READ)
  bench.run.tick()
  ((response, payload),) = bench.port.of("MEM_RSP")
  assert response.fields["status"] == STATUS_FAULT and payload == b""
  assert bench.native.faults == {"BYTE_ACCESS": 1}
  # The reference taken before the read was returned with the failure; nothing is held.
  assert bench.run.group.l2_sram.has_inflight_references(source) is False
  memory = bench.native.memory(0)
  assert memory.stats.bytes_read == 0 and memory.stats.requests_accepted == 0
  assert memory.stats.requests_rejected == 1 and memory.stats.fault_answers == 1
  close_faults(bench, 1)


# ---------------------------------------------------------------------------
# MEMORY: cross-channel reorder -- a request is never its own authority
# ---------------------------------------------------------------------------


def test_a_request_before_the_arena_report_is_deferred_until_the_report() -> None:
  bench = build()
  ticket = accepted(bench, arena=None)  # FINAL ACCEPTED; the EVENT report is still in flight
  prefetched(bench, ticket)
  source, _ = handles(ticket)
  first_cycle = bench.run.cycle
  mem_req(bench, ticket, txn=1, descriptor=SOURCE, op=MEM_OP_READ)
  for _ in range(5):
    bench.run.tick()
  assert bench.port.of("MEM_RSP") == []
  assert bench.native.stats["mem_req_deferred"] == 1
  assert bench.native.snapshot()["deferred"] == [
    {"tile_id": 0, "txn_id": 1, "slice_id": 0, "first_cycle": first_cycle}
  ]
  assert bench.native.unclosed() == ["tile 0 deferred txn=1:slice=0"]
  assert bench.native.has_outstanding(0) and bench.native.has_outstanding(1) is False
  assert bench.run.group.l2_sram.has_inflight_references(source) is False
  assert bench.native.memory(0).stats.bytes_read == 0

  report(bench.run, ticket, 2, ARENA)  # the authoritative Arena generation arrives on EVENT
  bench.run.tick()
  ((response, payload),) = bench.port.of("MEM_RSP")
  assert response.fields["status"] == STATUS_OK and payload == INPUT
  assert bench.native.stats["mem_req_served"] == 1
  assert bench.native.unclosed() == [f"tile 0 txn=1:slice=0:l2:{source.allocation_id}:r"]
  assert bench.run.group.l2_sram.has_inflight_references(source) is True
  terminal(bench, 1, "COMPLETED")
  bench.run.tick()
  bench.native.assert_closed()


def test_a_request_before_the_final_ack_is_deferred_and_served_once_accepted() -> None:
  bench = build()
  ticket = held(bench)
  prefetched(bench, ticket)
  mem_req(bench, ticket, txn=1, descriptor=SOURCE, op=MEM_OP_READ)
  bench.run.tick()
  assert bench.port.of("MEM_RSP") == [] and bench.native.stats["mem_req_deferred"] == 1
  assert bench.native.memory(0).ledger_snapshot()["terminal_refs"] == []
  mem_req(bench, ticket, txn=1, descriptor=SOURCE, op=MEM_OP_READ)
  reject_service_frame(bench, "MEM_REQ_DUPLICATE")  # the same slice cannot wait twice
  ack(bench.run, ticket, "TASK_COMMIT_FINAL", "ACCEPTED")
  report(bench.run, ticket, 2, ARENA)
  bench.run.tick()
  ((response, payload),) = bench.port.of("MEM_RSP")
  assert response.fields["status"] == STATUS_OK and payload == INPUT
  assert bench.native.stats["mem_req_served"] == 1 and bench.native.stats["mem_req_faulted"] == 0
  terminal(bench, 1, "COMPLETED")
  bench.run.tick()
  bench.native.assert_closed()


def test_a_deferred_request_expires_into_a_fault_and_never_adopts_its_own_fields() -> None:
  bench = build(max_defer_cycles=3)
  ticket = accepted(bench, arena=None)
  prefetched(bench, ticket)
  mem_req(bench, ticket, txn=1, descriptor=SOURCE, op=MEM_OP_READ)
  for _ in range(4):  # exactly max_defer_cycles after arrival: still waiting
    bench.run.tick()
  assert bench.port.of("MEM_RSP") == []
  bench.run.tick()  # strictly greater: the Tile's own evidence did not arrive in bound
  ((response, payload),) = bench.port.of("MEM_RSP")
  assert response.fields["status"] == STATUS_FAULT and payload == b""
  assert bench.native.faults == {"ARENA_AUTHORITY_MISSING": 1}
  assert bench.native.stats["deferred_expired"] == 1 and bench.native.memory(0).stats.bytes_read == 0
  close_faults(bench, 1)

  mem_req(bench, ticket, txn=2, descriptor=SOURCE, op=MEM_OP_READ, arena=99)
  bench.run.tick()
  report(bench.run, ticket, 2, ARENA)  # the live Arena differs from what the request claims
  bench.run.tick()
  ((mismatch, payload),) = bench.port.of("MEM_RSP")[1:]
  assert mismatch.fields["txn_id"] == 2 and mismatch.fields["status"] == STATUS_FAULT and payload == b""
  assert bench.native.faults == {"ARENA_AUTHORITY_MISSING": 1, "STALE_ARENA": 1}
  close_faults(bench, 2)


def test_deferral_is_bounded_by_the_memory_channel_transaction_capacity() -> None:
  bench = build()
  ticket = accepted(bench, arena=None)
  assert bench.native.max_deferred == 32
  for txn in range(1, 33):
    mem_req(bench, ticket, txn=txn, descriptor=SOURCE, op=MEM_OP_READ)
  bench.run.tick()
  assert bench.native.stats["mem_req_deferred"] == 32 and bench.port.of("MEM_RSP") == []
  mem_req(bench, ticket, txn=33, descriptor=SOURCE, op=MEM_OP_READ)
  reject_service_frame(bench, "DEFER_CAPACITY")
  assert len(bench.native.snapshot()["deferred"]) == 32


def test_a_request_whose_owner_compensates_is_faulted_when_the_owner_closes() -> None:
  bench = build()
  ticket = bound(bench)
  bench.run.group.admission.cancel(0, ticket.key, bench.run.cycle)  # pre-FINAL: compensate
  assert ticket.state is AdmissionState.COMPENSATE
  mem_req(bench, ticket, txn=1, descriptor=SOURCE, op=MEM_OP_READ)
  bench.run.tick()
  assert bench.port.of("MEM_RSP") == [] and bench.native.stats["mem_req_deferred"] == 1
  assert "TASK_COMMIT_FINAL" not in ticket.stage_seq
  link_accepted(bench.run, bench.port, ticket, "TICKET_ROLLBACK")
  ack(bench.run, ticket, "TICKET_ROLLBACK", "COMPENSATED")
  bench.run.tick()
  assert not bench.run.group.admission.tickets
  ((response, payload),) = bench.port.of("MEM_RSP")
  assert response.fields["status"] == STATUS_FAULT and payload == b""
  assert bench.native.faults == {"STALE_CONTEXT": 1}
  assert bench.run.leases == bench.run.pins == 0
  close_faults(bench, 1)


# ---------------------------------------------------------------------------
# MEMORY: the backing reference outlives phases and cancellation
# ---------------------------------------------------------------------------


def test_early_input_release_fails_closed_while_a_read_still_names_the_backing() -> None:
  bench = build()
  ticket = accepted(bench)
  prefetched(bench, ticket)
  source, output = handles(ticket)
  mem_req(bench, ticket, txn=1, descriptor=OUTPUT_SLOT, op=MEM_OP_WRITE, payload=OUTPUT)
  mem_req(bench, ticket, txn=2, descriptor=SOURCE, op=MEM_OP_READ)
  bench.run.tick()
  assert [message.fields["status"] for message, _ in bench.port.of("MEM_RSP")] == [STATUS_OK, STATUS_OK]
  terminal(bench, 1, "COMPLETED")
  bench.run.tick()
  group, port = bench.run.group, bench.port
  assert bench.run.pins == 2 and group.l2_sram.has_inflight_references(source) is True

  # The Tile reports input_released while its read is still outstanding. The Group drops the
  # pure-read pin, then its own nest.release preflight refuses to free the backing the read
  # names: by the Group's existing rule that release is a Context fault, and nothing is freed.
  port.emit("PHASE_SIGNAL", {**ticket.key.to_wire_fields(), "direction": "input_released"})
  bench.run.tick()
  sequencer = group.sequencer
  assert sequencer.faulted and sequencer.fault_reason == (
    "release of slot 'source' is blocked by an unacknowledged transfer reference"
  )
  assert group.reset_domain.is_active  # the Group's fail-stop drain owns the run from here
  assert bench.run.pins == 1 and group.l2_sram.is_released(source) is False
  assert l2_bytes(bench, source) == INPUT  # nothing was freed under the outstanding read
  ledger = bench.native.memory(0).ledger_snapshot()
  terminal(bench, 2, "COMPLETED", slice_count=2)
  reject_service_frame(bench, "TERMINAL_ACK_SLICE_COUNT")
  terminal(bench, 99, "COMPLETED")  # a terminal for another transaction releases nothing
  reject_service_frame(bench, "TERMINAL_ACK_UNKNOWN")
  assert bench.native.memory(0).ledger_snapshot() == ledger

  terminal(bench, 2, "ISOLATED")  # absorbed by a cancel: it returns exactly its own reference
  bench.run.tick()
  assert group.l2_sram.has_inflight_references(source) is False
  assert group.l2_sram.is_released(source) is False  # the refused release stays refused
  assert group.l2_sram.is_released(output) is False
  bench.native.assert_closed()


def test_a_read_of_a_view_the_group_already_released_is_faulted() -> None:
  bench = build()
  ticket = accepted(bench)
  prefetched(bench, ticket)
  source, _ = handles(ticket)
  # A legitimate early input release: no read is outstanding, so the Group frees the view.
  bench.port.emit("PHASE_SIGNAL", {**ticket.key.to_wire_fields(), "direction": "input_released"})
  bench.run.tick()
  group = bench.run.group
  assert not group.sequencer.faulted and group.l2_sram.is_released(source) is True and bench.run.pins == 1
  mem_req(bench, ticket, txn=1, descriptor=SOURCE, op=MEM_OP_READ)
  bench.run.tick()
  ((response, payload),) = bench.port.of("MEM_RSP")
  assert response.fields["status"] == STATUS_FAULT and payload == b""
  assert bench.native.faults == {"BINDING_NOT_LIVE": 1}
  close_faults(bench, 1)
  mem_req(bench, ticket, txn=2, descriptor=OUTPUT_SLOT, op=MEM_OP_WRITE, payload=OUTPUT)
  bench.run.tick()
  ((response, payload),) = bench.port.of("MEM_RSP")[1:]
  assert response.fields["status"] == STATUS_OK and payload == b""
  terminal(bench, 2, "COMPLETED")
  bench.run.tick()
  bench.native.assert_closed()
  retire(bench, ticket, phases=("output_ready",))
  bench.run.finish()
  assert bench.store.read_hbm(HBM_BASE + BYTES, BYTES) == OUTPUT


def test_a_cancelled_task_keeps_its_accepted_write_and_an_isolated_terminal_releases_once() -> None:
  bench = build()
  ticket = accepted(bench)
  prefetched(bench, ticket)
  _source, output = handles(ticket)
  mem_req(bench, ticket, txn=1, descriptor=OUTPUT_SLOT, op=MEM_OP_WRITE, payload=OUTPUT)
  bench.run.tick()
  bench.run.group.admission.cancel(0, ticket.key, bench.run.cycle)
  bench.run.until(lambda: bench.port.accepted("CANCEL_TASK"))
  # Cancellation is a drain, not a rollback: the write stands and its reference stands.
  assert l2_bytes(bench, output) == OUTPUT
  assert bench.run.group.l2_sram.has_inflight_references(output) is True
  assert bench.native.has_outstanding(0)
  terminal(bench, 1, "ISOLATED", slice_count=3)
  reject_service_frame(bench, "TERMINAL_ACK_SLICE_COUNT")
  assert bench.run.group.l2_sram.has_inflight_references(output) is True
  terminal(bench, 1, "ISOLATED")
  bench.run.tick()
  assert bench.run.group.l2_sram.has_inflight_references(output) is False
  assert l2_bytes(bench, output) == OUTPUT  # ISOLATED promises nothing about the point before
  assert bench.native.memory(0).stats.terminal_acks == 1
  ledger = bench.native.memory(0).ledger_snapshot()
  terminal(bench, 1, "ISOLATED")
  reject_service_frame(bench, "TERMINAL_ACK_UNKNOWN")
  assert bench.native.memory(0).ledger_snapshot() == ledger
  bench.native.assert_closed()


def test_malformed_frames_are_protocol_faults_with_zero_ledger_effect() -> None:
  bench = build()
  ticket = accepted(bench)
  prefetched(bench, ticket)
  native, ledger = bench.native, bench.native.memory(0).ledger_snapshot()
  mem_req(bench, ticket, txn=1, descriptor=SOURCE, op=MEM_OP_READ, claims=1)
  reject_service_frame(bench, "FOREIGN_LINK")
  mem_req(bench, ticket, txn=2, descriptor=OUTPUT_SLOT, op=MEM_OP_WRITE, payload=OUTPUT[:64])
  reject_service_frame(bench, "BAD_PAYLOAD")
  mem_req(bench, ticket, txn=3, descriptor=SOURCE, op=MEM_OP_READ, payload=b"x")
  reject_service_frame(bench, "BAD_PAYLOAD")
  mem_req(bench, ticket, txn=4, descriptor=SOURCE, op=MEM_OP_READ, length=0)
  reject_service_frame(bench, "BAD_MEM_REQ")
  mem_req(bench, ticket, txn=5, descriptor=SOURCE, op=7, length=8)
  reject_service_frame(bench, "BAD_MEM_REQ")
  with pytest.raises(NativeServiceError, match="BAD_TERMINAL_ACK"):
    native.handle(
      0,
      BoundaryMessage(
        "TERMINAL_ACK",
        "MEMORY",
        "T2G",
        {"txn_id": 6, "slice_id": 0, "slice_count": 1, "final_state": "LATER"},
      ),
    )
  with pytest.raises(NativeServiceError, match="UNSUPPORTED_MESSAGE"):
    native.handle(
      0, BoundaryMessage("STREAM_PUSH", "MEMORY", "T2G", {})
    )  # the stream subqueue is not this service
  with pytest.raises(NativeServiceError, match="BAD_DIRECTION"):
    native.handle(0, BoundaryMessage("MEM_RSP", "MEMORY", "G2T", _mem_rsp_fields()))
  foreign = BoundaryMessage(
    "MEM_REQ",
    "MEMORY",
    "T2G",
    {**dict.fromkeys(MEM_REQ_NAMES, 0), "tile_id": 1, "slice_count": 1, "length": 8},
  )
  with pytest.raises(NativeServiceError, match="NOT_BOUNDARY_TILE"):
    native.handle(1, foreign)
  with pytest.raises(TypeError):
    native.handle(
      0,
      BoundaryMessage("MEM_REQ", "MEMORY", "T2G", dict.fromkeys(MEM_REQ_NAMES, 0)),
      cast(bytes, memoryview(b"")),
    )
  with pytest.raises(TypeError):
    native.handle(0, cast(BoundaryMessage, "MEM_REQ"))
  with pytest.raises(TypeError):
    native.handle(True, BoundaryMessage("MEM_REQ", "MEMORY", "T2G", dict.fromkeys(MEM_REQ_NAMES, 0)))
  assert native.memory(0).ledger_snapshot() == ledger
  assert native.memory(0).stats.requests_rejected == 0 and bench.port.of("MEM_RSP") == []


def _mem_rsp_fields() -> dict:
  return {"txn_id": 1, "slice_id": 0, "binding_generation": 1, "visibility": 0, "status": 0}


# ---------------------------------------------------------------------------
# the storage binding itself, and run boundaries
# ---------------------------------------------------------------------------


def test_l2_storage_bindings_follow_the_pool_and_need_the_real_byte_and_reference_paths() -> None:
  bench = build()
  ticket = accepted(bench)
  source, output = handles(ticket)
  group, memory = bench.run.group, bench.native.memory(0)
  name = f"l2:{source.allocation_id}:r"
  assert memory.register_l2_binding(source, "r", pool=group.l2_sram) == name
  assert memory.register_l2_binding(source, "r", pool=group.l2_sram) == name  # the same live view
  assert memory.snapshot()["bindings"][name]["storage"] == "l2"
  assert memory.register_l2_binding(output, "rw", pool=group.l2_sram) == f"l2:{output.allocation_id}:rw"
  with pytest.raises(MemoryServiceError, match="BINDING_PERMISSION_MISMATCH"):
    memory.register_l2_binding(source, "x", pool=group.l2_sram)
  hbm_arena = group.hbm.get_handle("arena")
  assert hbm_arena is not None  # the fixture's one HBM binding
  with pytest.raises(MemoryServiceError, match="BINDING_NOT_L2"):
    memory.register_l2_binding(hbm_arena, "r", pool=group.l2_sram)
  with pytest.raises(MemoryServiceError, match="BYTE_STORE_REQUIRED"):
    MemoryService(
      group.hbm, None, reference_acquire=group._acquire_l2_transaction_references
    ).register_l2_binding(source, "r", pool=group.l2_sram)
  with pytest.raises(MemoryServiceError, match="REFERENCE_HOOKS_REQUIRED"):
    MemoryService(group.hbm, bench.store).register_l2_binding(source, "r", pool=group.l2_sram)


def test_begin_run_requires_closure_and_forgets_the_per_run_ledgers() -> None:
  bench = build()
  ticket = accepted(bench)
  prefetched(bench, ticket)
  source, _ = handles(ticket)
  mem_req(bench, ticket, txn=1, descriptor=SOURCE, op=MEM_OP_READ)
  bench.run.tick()
  with pytest.raises(NativeServiceError, match="TERMINAL_REFS_OUTSTANDING"):
    bench.native.begin_run()
  terminal(bench, 1, "COMPLETED")
  mem_req(bench, ticket, txn=2, descriptor=OUTPUT_SLOT, op=MEM_OP_WRITE, payload=OUTPUT)
  bench.run.tick()
  terminal(bench, 2, "COMPLETED")
  bench.run.tick()
  memory = bench.native.memory(0)
  ledger = memory.ledger_snapshot()
  assert ledger["txn_slices"] == {1: [0], 2: [0]} and len(ledger["bindings"]) == 2
  assert {entry["storage"] for entry in memory.snapshot()["bindings"].values()} == {"l2"}
  retire(bench, ticket)
  bench.run.finish()
  bench.native.begin_run()
  ledger = memory.ledger_snapshot()
  assert ledger["bindings"] == {} and ledger["txn_slices"] == {} and ledger["fault_answers"] == []
  bench.native.assert_closed()

  # A new run: a fresh launch generation and fresh L2 views; the Tile may restart its ids.
  sim = SimConfig(fidelity="full_memory", context_count=CONTEXTS)
  group = bench.run.group
  artifact = prepare_group_source(group, copy_module(), BINDINGS, sim=sim)
  bench.store.seed_hbm(HBM_BASE, INPUT)
  ((role_id, role),) = sorted(artifact.entry.role_bindings.items())
  group.admission.register_launch(
    artifact.entry.binding_id,
    role_id=role_id,
    identity=bench.identity,
    descriptors=tuple(launch_descriptors(role)),
  )
  group.load_task(artifact.entry, input_bindings=BINDINGS)
  ticket = accepted(bench)
  prefetched(bench, ticket)
  assert handles(ticket)[0].allocation_id != source.allocation_id
  mem_req(bench, ticket, txn=1, descriptor=SOURCE, op=MEM_OP_READ)
  bench.run.tick()
  ((response, payload),) = bench.port.of("MEM_RSP")[2:]
  assert response.fields["status"] == STATUS_OK and payload == INPUT
  terminal(bench, 1, "COMPLETED")
  bench.run.tick()
  bench.native.assert_closed()


# ---------------------------------------------------------------------------
# PROGRAM: the C039 path through the adapter
# ---------------------------------------------------------------------------


def arm(bench: Bench, holder) -> BoundaryMessage:
  """Acquire the residency reference and carry the manager's PROGRAM_INSTALL onto the link."""
  decision = bench.run.group.program_table.acquire(bench.identity, 0, holder=holder)
  assert decision.kind == "pending" and decision.outbox
  (install,) = decision.outbox
  bench.port.send(install)
  return install


def read_program(bench: Bench, epoch: int) -> tuple[BoundaryMessage, bytes]:
  """One Tile PROGRAM_READ_REQ through the link; returns the answer it got."""
  bench.port.emit("PROGRAM_READ_REQ", {**bench.identity.wire_fields(), "program_epoch": epoch})
  bench.run.tick()
  answers = bench.port.of("PROGRAM_READ_RESP")
  assert answers, "PROGRAM_READ_REQ got no PROGRAM_READ_RESP"
  return answers[-1]


def pull(bench: Bench, epoch: int, *, requests: int | None = None) -> bytes:
  """The Tile's ordered text pull: real PROGRAM_READ_REQs, the bytes each answer carried."""
  pulled = bytearray()
  while len(pulled) < len(TEXT) and (requests is None or requests > 0):
    _, chunk = read_program(bench, epoch)
    pulled += chunk
    if requests is not None:
      requests -= 1
  return bytes(pulled)


def install_ack(bench: Bench, epoch: int, pulled: bytes, handle: int = LOCAL_HANDLE, **changes) -> None:
  """The Tile's install ACK carries its actual handle in typed transport metadata."""
  bench.port.emit(
    "PROGRAM_INSTALL_ACK",
    {
      **bench.identity.wire_fields(),
      "program_epoch": epoch,
      "installed_len": len(pulled),
      "measured_hash": hashlib.sha256(pulled).digest(),
      **changes,
    },
    local_handle=handle,
  )


def accept_final(bench: Bench, ticket) -> None:
  """Answer the FINAL the production admission path actually emitted for ``ticket``."""
  bench.run.until(lambda: "TASK_COMMIT_FINAL" in ticket.stage_seq)
  link_accepted(bench.run, bench.port, ticket, "TASK_COMMIT_FINAL")
  ack(bench.run, ticket, "TASK_COMMIT_FINAL", "ACCEPTED")
  assert ticket.accepted


def finish_ticket(bench: Bench, ticket) -> None:
  """Drive the accepted external ticket through the real phase/retire/completion chain."""
  report(bench.run, ticket, 2, ARENA)
  retire(bench, ticket)
  bench.run.until(
    lambda: ticket.txn_id not in {t.txn_id for t in bench.run.group.admission.tickets.values()}
  )


def program_bound(bench: Bench, tile: int = 0):
  """A BIND_ACKED ticket after one production advance processed its program acquisition."""
  ticket = bound(bench, tile)
  bench.run.tick()
  return ticket


def compensate_ticket(bench: Bench, ticket) -> None:
  """Close a pre-FINAL ticket through the exact rollback proof the coordinator requires."""
  bench.run.group.admission.cancel(ticket.tile_id, ticket.key, bench.run.cycle)
  bench.run.until(lambda: "TICKET_ROLLBACK" in ticket.stage_seq)
  link_accepted(bench.run, bench.port, ticket, "TICKET_ROLLBACK")
  ack(bench.run, ticket, "TICKET_ROLLBACK", "COMPENSATED")
  bench.run.until(
    lambda: ticket.txn_id not in {t.txn_id for t in bench.run.group.admission.tickets.values()}
  )


def pull_and_ack_install(bench: Bench, epoch: int, *, handle: int = LOCAL_HANDLE) -> bytes:
  """Finish a real pending install as the Tile would: ordered reads plus the verified ACK."""
  pulled = pull(bench, epoch)
  install_ack(bench, epoch, pulled, handle=handle)
  bench.run.tick()
  return pulled


def test_distinct_cold_install_waits_behind_owed_ready_without_losing_the_ticket() -> None:
  bench = build(attach_program=True)
  manager = bench.run.group.program_table
  first = manager.register_image(
    ProgramImage(bench.identity.program_id + 1, 1, hashlib.sha256(b"first").digest(), 0, TEXT), slot=0
  )
  prior = replace(bench, identity=first)
  arm(prior, "first-task")
  ticket = program_bound(bench)
  assert ticket.state is AdmissionState.BIND_ACKED and not ticket.program_ref_owned
  assert [m.fields["program_id"] for m, _ in bench.port.of("PROGRAM_INSTALL")] == [first.program_id]
  assert pull_and_ack_install(prior, 0) == TEXT
  bench.run.until(lambda: len(bench.port.of("PROGRAM_INSTALL")) == 2)
  (ready,) = (m for m, _ in bench.port.of("PROGRAM_READY"))
  install, _ = bench.port.of("PROGRAM_INSTALL")[1]
  assert ready.fields["program_id"] == first.program_id
  assert (
    install.fields["program_id"] == bench.identity.program_id and install.message_seq > ready.message_seq
  )
  assert pull_and_ack_install(bench, 0, handle=LOCAL_HANDLE + 1) == TEXT
  accept_final(bench, ticket)
  finish_ticket(bench, ticket)
  manager.release(first, 0, holder="first-task")
  assert not bench.native.execution_outstanding()


def test_managed_cold_install_gates_final_until_wire_ready() -> None:
  bench = build(attach_program=True)
  ticket = program_bound(bench)
  manager = bench.run.group.program_table
  assert ticket.program_ref_owned and ticket.program_wire_ready_required
  assert bench.run.group.admission.stats["program_cold_installs"] == 1
  pending = manager.view(bench.identity, 0)
  assert pending is not None
  assert pending.state is ResidencyState.PENDING_INSTALL and pending.refs == 1
  install = next(message for message, _payload in bench.port.of("PROGRAM_INSTALL"))
  assert install.fields == {**bench.identity.wire_fields(), "program_epoch": 0, "slot": 2048}
  assert "TASK_COMMIT_FINAL" not in ticket.stage_seq
  bench.run.tick()
  assert "TASK_COMMIT_FINAL" not in ticket.stage_seq  # RESIDENT bookkeeping alone cannot authorize

  pulled = pull(bench, 0)
  pending = manager.view(bench.identity, 0)
  assert pending is not None
  assert pulled == TEXT and pending.bytes_served == len(TEXT)
  install_ack(bench, 0, pulled)
  bench.run.tick()
  ((ready, payload),) = bench.port.of("PROGRAM_READY")
  assert payload == b"" and ready.fields["local_handle"] == LOCAL_HANDLE
  resident = manager.view(bench.identity, 0)
  assert resident is not None and resident.state is ResidencyState.RESIDENT
  assert "TASK_COMMIT_FINAL" not in ticket.stage_seq  # the frame was emitted, not yet wire-accepted
  bench.run.until(lambda: bench.port.g2t_accepted_seq("PROGRAM") >= ready.message_seq)
  bench.run.until(lambda: "TASK_COMMIT_FINAL" in ticket.stage_seq)
  assert ready.message_seq < ticket.stage_seq["TASK_COMMIT_FINAL"]
  link_accepted(bench.run, bench.port, ticket, "TASK_COMMIT_FINAL")
  ack(bench.run, ticket, "TASK_COMMIT_FINAL", "ACCEPTED")
  assert ticket.accepted

  finish_ticket(bench, ticket)
  resident = manager.view(bench.identity, 0)
  assert resident is not None and resident.refs == 0
  assert bench.run.group.admission.stats["program_references_released"] == 1
  assert not bench.native.execution_outstanding()


def test_program_reads_return_the_registered_bytes_and_ready_is_earned_by_the_verified_ack() -> None:
  bench = build(attach_program=True)
  ticket = program_bound(bench)
  manager = bench.run.group.program_table
  install = next(message for message, _payload in bench.port.of("PROGRAM_INSTALL"))
  assert install.message_type == "PROGRAM_INSTALL" and install.direction == "G2T"
  assert install.fields == {**bench.identity.wire_fields(), "program_epoch": 0, "slot": 2048}
  # Independently registered image metadata, not fields inferred from Tile traffic.
  setup = manager.image_info(bench.identity)
  assert setup.identity == bench.identity
  assert (setup.slot, setup.text_base, setup.text_bytes) == (1, 2048, len(TEXT))
  assert setup.text_sha256 == hashlib.sha256(TEXT).digest() and install.fields["slot"] == setup.text_base
  pending = manager.view(bench.identity, 0)
  assert pending is not None
  assert pending.state is ResidencyState.PENDING_INSTALL and pending.refs == 1
  source = bench.run.group.hbm.get_handle(f"program:{bench.identity.program_id}:{bench.identity.version}")
  assert source is not None  # the fixture uploaded the program text into HBM
  assert bench.store.read_hbm(source.base_address, len(TEXT)) == TEXT  # the uploaded source bytes

  pulled = b""
  for chunk_length in (64, 64, 16):
    response, chunk = read_program(bench, 0)
    assert response.fields == {
      **bench.identity.wire_fields(),  # identity, version and package hash ride every answer
      "program_epoch": 0,
      "hbm_chunk_len": chunk_length,
    }
    assert len(chunk) == chunk_length  # the follow-on bytes are exact, never padded
    pulled += chunk
  assert pulled == TEXT == bench.store.read_hbm(source.base_address, len(TEXT))
  pending = manager.view(bench.identity, 0)
  assert pending is not None and pending.bytes_served == len(TEXT)

  install_ack(bench, 0, pulled)
  bench.run.tick()
  ((ready, payload),) = bench.port.of("PROGRAM_READY")
  assert payload == b""
  assert ready.fields == {
    **bench.identity.wire_fields(),
    "program_epoch": 0,
    "local_handle": LOCAL_HANDLE,  # the Tile's own sideband, passed through verified
  }
  resident = manager.view(bench.identity, 0)
  assert resident is not None
  assert resident.state is ResidencyState.RESIDENT and resident.local_handle == LOCAL_HANDLE
  assert resident.epoch == 0 and resident.slot_address == 2048 and resident.refs == 1
  manager.assert_lockstep(0)

  # A RESIDENT identity never fetches again.
  bench.port.emit("PROGRAM_READ_REQ", {**bench.identity.wire_fields(), "program_epoch": 0})
  assert "READ_AFTER_INSTALL" in str(reject_service_frame(bench, "PROGRAM_REJECTED"))
  assert manager.view(bench.identity, 0) == resident
  # Warm: a second launcher joins with zero Tile-external program bytes (RES-10).
  hit = manager.acquire(bench.identity, 0, holder="second-launcher")
  assert hit.kind == "hit" and hit.outbox == ()
  assert hit.handle is not None and hit.handle.local_handle == LOCAL_HANDLE
  assert manager.tile_counters(0)["external_text_bytes"] == len(TEXT)
  assert manager.release(bench.identity, 0, holder="second-launcher").outbox == ()
  resident = manager.view(bench.identity, 0)
  assert resident is not None and resident.state is ResidencyState.RESIDENT  # no reference is not eviction

  accept_final(bench, ticket)

  # The ticket's exact auto-owned reference retires through the real completion path; the warm
  # text remains resident with zero references and can then be explicitly invalidated.
  finish_ticket(bench, ticket)
  resident = manager.view(bench.identity, 0)
  assert resident is not None and resident.refs == 0
  (invalidate,) = manager.begin_invalidate(bench.identity, 0).outbox
  assert invalidate.message_type == "PROGRAM_INVALIDATE" and invalidate.fields["program_epoch"] == 0
  bench.port.send(invalidate)
  bench.port.emit("INVALIDATE_ACK", {**bench.identity.wire_fields(), "program_epoch": 0})
  bench.run.tick()
  assert manager.view(bench.identity, 0) is None and manager.resident_bitmap(0) == 0
  assert manager.program_epoch(bench.identity, 0) == 1
  assert bench.native.stats["program_messages"] == 5  # 3 reads, the ACK, the INVALIDATE_ACK
  bench.port.emit("INVALIDATE_ACK", {**bench.identity.wire_fields(), "program_epoch": 0})
  assert "UNEXPECTED_INVALIDATE_ACK" in str(reject_service_frame(bench, "PROGRAM_REJECTED"))

  # Cold again: an explicit API install transaction carries the advanced epoch; the old one is stale.
  again = arm(bench, "manual-owner")
  assert again.fields["program_epoch"] == 1 and again.fields["slot"] == 2048
  bench.port.emit("PROGRAM_READ_REQ", {**bench.identity.wire_fields(), "program_epoch": 0})
  assert "STALE_READ_REQUEST" in str(reject_service_frame(bench, "PROGRAM_REJECTED"))
  pending = manager.view(bench.identity, 0)
  assert pending is not None and pending.state is ResidencyState.PENDING_INSTALL
  install_ack(bench, 1, pull(bench, 1), handle=LOCAL_HANDLE + 1)
  bench.run.tick()
  ((ready, _),) = bench.port.of("PROGRAM_READY")[1:]
  assert ready.fields["program_epoch"] == 1 and ready.fields["local_handle"] == LOCAL_HANDLE + 1
  resident = manager.view(bench.identity, 0)
  assert resident is not None and resident.state is ResidencyState.RESIDENT
  manager.assert_lockstep(0)


def test_the_local_handle_is_read_only_from_the_tiles_sideband_and_never_inferred() -> None:
  bench = build(attach_program=True)
  ticket = program_bound(bench)
  manager = bench.run.group.program_table
  pulled = pull(bench, 0)
  fields = {
    **bench.identity.wire_fields(),
    "program_epoch": 0,
    "installed_len": len(pulled),
    "measured_hash": hashlib.sha256(pulled).digest(),
  }
  sideband = LOCAL_HANDLE.to_bytes(8, "little")
  pending = manager.view(bench.identity, 0)
  ack = BoundaryMessage("PROGRAM_INSTALL_ACK", "PROGRAM", "T2G", dict(fields))
  with pytest.raises(NativeServiceError, match="BAD_PAYLOAD"):  # no sideband: nothing is guessed
    bench.native.handle(0, ack)
  with pytest.raises(NativeServiceError, match="BAD_PAYLOAD"):  # handles are never payload bytes
    bench.native.handle(0, ack, sideband, local_handle=LOCAL_HANDLE)
  with pytest.raises(TypeError):
    bench.native.handle(0, ack, local_handle=True)
  with pytest.raises(TypeError):
    bench.native.handle(0, ack, local_handle=-1)
  with pytest.raises(ValueError):  # only the install ACK carries a local handle
    bench.native.handle(
      0, BoundaryMessage("PROGRAM_READ_REQ", "PROGRAM", "T2G", dict(fields)), local_handle=LOCAL_HANDLE
    )
  assert manager.view(bench.identity, 0) == pending and bench.port.of("PROGRAM_READY") == []

  # The only attached form is typed metadata from the actual C039 handle sideband.  This direct
  # service-level answer is routed through the same bounded Group queue production uses.
  attached = replace(ack, install_handle=LOCAL_HANDLE)
  (packet,) = bench.native.handle(0, attached)
  ready, payload = packet.message, packet.payload
  assert ready.message_type == "PROGRAM_READY" and payload == b""
  assert ready.fields["local_handle"] == LOCAL_HANDLE
  resident = manager.view(bench.identity, 0)
  assert resident is not None
  assert resident.state is ResidencyState.RESIDENT and resident.local_handle == LOCAL_HANDLE
  bench.run.group._queue_service_packets((packet,))
  bench.run.tick()
  accept_final(bench, ticket)
  finish_ticket(bench, ticket)
  resident = manager.view(bench.identity, 0)
  assert resident is not None and resident.refs == 0
  # A later install must retain its own newly observed handle.
  (invalidate,) = manager.begin_invalidate(bench.identity, 0).outbox
  bench.port.send(invalidate)
  bench.port.emit("INVALIDATE_ACK", {**bench.identity.wire_fields(), "program_epoch": 0})
  bench.run.tick()
  assert manager.view(bench.identity, 0) is None
  arm(bench, "manual-owner")
  again = pull(bench, 1)
  bench.port.emit(
    "PROGRAM_INSTALL_ACK",
    {
      **bench.identity.wire_fields(),
      "program_epoch": 1,
      "installed_len": len(again),
      "measured_hash": hashlib.sha256(again).digest(),
    },
    local_handle=LOCAL_HANDLE + 1,
  )
  bench.run.tick()
  ((ready, _),) = bench.port.of("PROGRAM_READY")[-1:]  # the first READY went straight to its caller
  assert ready.fields["local_handle"] == LOCAL_HANDLE + 1 and ready.fields["program_epoch"] == 1
  assert manager.release(bench.identity, 0, holder="manual-owner").outbox == ()
  manager.assert_lockstep(0)


def test_a_failed_install_never_publishes_ready() -> None:
  bench = build(attach_program=True)
  ticket = program_bound(bench)
  manager = bench.run.group.program_table
  pull(bench, 0)  # every byte was pulled: only the Tile's measured digest is wrong
  # The Tile's own measurement disagrees with the bytes the Group served: the digest is wrong.
  bench.port.emit(
    "PROGRAM_INSTALL_ACK",
    {
      **bench.identity.wire_fields(),
      "program_epoch": 0,
      "installed_len": len(TEXT),
      "measured_hash": hashlib.sha256(b"not what the Group served").digest(),
    },
    local_handle=LOCAL_HANDLE,
  )
  assert "INSTALL_HASH_MISMATCH" in str(reject_service_frame(bench, "PROGRAM_REJECTED"))
  assert bench.port.of("PROGRAM_READY") == []
  assert manager.view(bench.identity, 0) is None and manager.resident_bitmap(0) == 0
  assert manager.fault is not None and manager.fault.code == "INSTALL_HASH_MISMATCH"
  assert manager.fault.tile_id == 0 and manager.fault.identity == bench.identity
  assert manager.fault.affected == (repr(ticket.key),)
  # The manager latched its fail-stop: nothing on this Tile's channel proceeds any further.
  bench.port.emit("PROGRAM_READ_REQ", {**bench.identity.wire_fields(), "program_epoch": 0})
  assert "RESIDENCY_FAULTED" in str(reject_service_frame(bench, "PROGRAM_REJECTED"))
  assert bench.port.of("PROGRAM_READY") == []
  # The aborted install already destroyed the ticket's exact reference; compensation closes the
  # transaction without double-releasing it or inventing another residency obligation.
  released_before = bench.run.group.admission.stats["program_references_released"]
  compensate_ticket(bench, ticket)
  assert bench.run.group.admission.stats["program_references_released"] == released_before
  assert not ticket.program_ref_owned
  assert manager.native_unclosed(0) == []


def test_a_faulted_tiles_pending_install_never_deadlocks_the_group_reset() -> None:
  """Advisory regression (C040e): a digest-mismatch fault kills the install on the Tile without
  any INSTALL_ACK, so the Group-side PENDING_INSTALL record is wire-uncompletable. The GROUP
  reset must still drain memory, release context memory, void residency and reach DONE — zero
  residual, never a RESET_DOMAIN deadlock."""
  bench = build(attach_program=True)
  ticket = program_bound(bench)
  group = bench.run.group
  manager = group.program_table
  pending = manager.view(bench.identity, 0)
  assert pending is not None and pending.state is ResidencyState.PENDING_INSTALL
  assert manager.native_unclosed(0)  # the uncompletable install is a live obligation

  # Tile 0's endpoint is attached by RUN_BEGIN with the Group's own run generation.
  report = BoundaryMessage(
    "FAULT_REPORT",
    "CTRL",
    "T2G",
    {
      "tile_id": 0,
      "ctx_slot": ticket.ctx_slot,
      "ctx_generation": ticket.ctx_generation,
      "code": "INVALID_DESCRIPTOR",  # the RTL's FC_INVALID_DESCRIPTOR of the digest mismatch
      "severity": 2,
      "source_id": 8,
      "engine_id": 3,
      "op_seq": 0,
    },
  )
  index = group.accept_tile_fault(report, cycle=bench.run.cycle)
  assert index >= 0 and group.reset_domain.is_active

  # Drive the real staged reset through the wire: the Group routes each RESET_PHASE_REQ onto
  # the link itself, and the test answers over the same link exactly what the Tile endpoint
  # would. It also answers the ticket rollback the endpoint answers during cancellation — the
  # passive stub never does either on its own.
  epoch = group.run_generation
  seen_phases: list[str] = []
  answered: set[int] = set()
  for _ in range(400):
    bench.run.tick()
    if "TICKET_ROLLBACK" in ticket.stage_seq and ticket.state is not AdmissionState.COMPENSATED:
      link_accepted(bench.run, bench.port, ticket, "TICKET_ROLLBACK")
      ack(bench.run, ticket, "TICKET_ROLLBACK", "COMPENSATED")
    for message in bench.port.sent:
      if message.message_type != "RESET_PHASE_REQ" or message.message_seq in answered:
        continue
      if not bench.port.accepted("RESET_PHASE_REQ"):
        continue
      answered.add(message.message_seq)
      phase = message.fields["phase"]
      mask = 0x3F if phase == "DRAIN" else 0
      bench.port.emit(
        "RESET_PHASE_ACK",
        {"phase": phase, "run_generation": epoch, "pending_to_reset": 0, "evidence_mask": mask},
      )
      if str(phase) not in seen_phases:
        seen_phases.append(str(phase))
    if group.reset_domain.is_done:
      break
  assert group.reset_domain.is_done, f"reset never completed (phases seen: {seen_phases})"
  assert seen_phases == [
    "FREEZE_ISSUE",
    "CANCEL_UNISSUED",
    "DRAIN",
    "MARK_EVENTS",
    "INVALIDATE_RESIDENCY",
    "REBUILD_CREDIT",
    "RESUME_DONE",
  ]
  # The pending install was voided by residency invalidation, not by an impossible wire ACK.
  assert manager.view(bench.identity, 0) is None
  assert manager.native_unclosed(0) == []
  assert manager.slot_bitmap(0) == 0
  assert manager.fault is None  # invalidate_group clears the latched fail-stop with the epoch


def test_a_malformed_or_stale_ack_changes_nothing_and_an_incomplete_install_fails() -> None:
  bench = build(attach_program=True)
  ticket = program_bound(bench)
  manager = bench.run.group.program_table
  before = manager.view(bench.identity, 0)
  with pytest.raises(NativeServiceError, match="BAD_PAYLOAD"):
    bench.native.handle(
      0,
      BoundaryMessage(
        "PROGRAM_INSTALL_ACK",
        "PROGRAM",
        "T2G",
        {
          **bench.identity.wire_fields(),
          "program_epoch": 0,
          "installed_len": len(TEXT),
          "measured_hash": hashlib.sha256(TEXT).digest(),
        },
      ),
      (LOCAL_HANDLE & 0xFFFFFFFF).to_bytes(4, "little"),  # a 4-byte sideband never reaches the manager
    )
  assert manager.view(bench.identity, 0) == before and manager.fault is None
  bench.port.emit(
    "PROGRAM_INSTALL_ACK",
    {
      **bench.identity.wire_fields(),
      "program_epoch": 1,
      "installed_len": len(TEXT),
      "measured_hash": hashlib.sha256(TEXT).digest(),
    },
    local_handle=LOCAL_HANDLE,
  )
  assert "STALE_INSTALL_ACK" in str(reject_service_frame(bench, "PROGRAM_REJECTED"))
  assert manager.view(bench.identity, 0) == before and manager.fault is None
  install_ack(bench, 0, TEXT)  # nothing was pulled: 0 of 144 bytes were served
  assert "INCOMPLETE_INSTALL" in str(reject_service_frame(bench, "PROGRAM_REJECTED"))
  assert manager.view(bench.identity, 0) is None and manager.fault is not None
  assert manager.fault.code == "INCOMPLETE_INSTALL" and manager.fault.affected == (repr(ticket.key),)
  assert bench.port.of("PROGRAM_READY") == [] and manager.resident_bitmap(0) == 0
  compensate_ticket(bench, ticket)
  assert manager.native_unclosed(0) == []


def test_service_packet_is_an_exact_g2t_answer_and_only_service_frames_route() -> None:
  message = BoundaryMessage("MEM_RSP", "MEMORY", "G2T", _mem_rsp_fields())
  packet = ServicePacket(message, b"\x01\x02", tile_id=3)
  assert packet.message is message and packet.payload == b"\x01\x02" and packet.tile_id == 3
  assert ServicePacket(message, tile_id=0).payload == b""
  with pytest.raises(FrozenInstanceError):
    cast(Any, packet).payload = b""  # the static type forbids the write; the record must refuse it
  with pytest.raises(TypeError):
    ServicePacket(cast(BoundaryMessage, "MEM_RSP"), tile_id=0)
  with pytest.raises(TypeError):
    ServicePacket(message, cast(bytes, memoryview(b"x")), tile_id=0)
  with pytest.raises(TypeError):
    ServicePacket(message, b"", tile_id=-1)
  with pytest.raises(TypeError):
    ServicePacket(message, b"", tile_id=True)
  with pytest.raises(TypeError):
    cast(Any, ServicePacket)(message, b"", 0)  # tile_id is keyword-only: it is routing, never a payload
  with pytest.raises(ValueError):
    ServicePacket(BoundaryMessage("MEM_REQ", "MEMORY", "T2G", dict.fromkeys(MEM_REQ_NAMES, 0)), tile_id=0)
  identity_fields = {"program_id": 1, "version": 1, "package_hash": PACKAGE_HASH, "program_epoch": 0}
  assert is_service_message(BoundaryMessage("MEM_REQ", "MEMORY", "T2G", dict.fromkeys(MEM_REQ_NAMES, 0)))
  assert is_service_message(
    BoundaryMessage(
      "TERMINAL_ACK", "MEMORY", "T2G", {"txn_id": 0, "slice_id": 0, "slice_count": 1, "final_state": 0}
    )
  )
  assert is_service_message(BoundaryMessage("PROGRAM_READ_REQ", "PROGRAM", "T2G", identity_fields))
  assert not is_service_message(message)
  assert not is_service_message(BoundaryMessage("ACK", "CTRL", "T2G", {}))
  assert not is_service_message(BoundaryMessage("RESOURCE_UPDATE", "EVENT", "T2G", {}))
  assert not is_service_message(BoundaryMessage("STREAM_PUSH", "MEMORY", "T2G", {}))


def test_group_protocol_fault_freezes_new_work_but_drains_the_owned_memory_terminal() -> None:
  bench = build()
  ticket = accepted(bench)
  prefetched(bench, ticket)
  group = bench.run.group
  mem_req(bench, ticket, txn=1, descriptor=SOURCE, op=MEM_OP_READ)
  bench.run.tick()
  assert bench.native.has_outstanding() and group.l2_sram.snapshot()["inflight_count"] > 0
  terminal(bench, 999, "COMPLETED")
  bench.run.tick()
  assert group.reset_domain.is_active
  assert bench.native.has_outstanding() and group.l2_sram.snapshot()["inflight_count"] > 0
  assert not group.all_tiles_done()
  # FREEZE does not eat the valid terminal needed to release the real backing reference.
  terminal(bench, 1, "COMPLETED")
  bench.run.tick()
  assert not bench.native.has_outstanding()
  assert group.l2_sram.snapshot()["inflight_count"] == 0
