"""Host-side native MEMORY/PROGRAM service adapter for external Tiles (C040e).

One ``NativeTileServices`` serves the Tile-originated MEMORY and PROGRAM traffic of every
external Tile link of a ``TileGroup``. It owns no transport: the Group P4 loop hands it each
inbound frame with its exact unpadded follow-on bytes and routes the returned ``ServicePacket``
objects back onto the same Tile's link.

MEMORY (``MEM_REQ`` / ``TERMINAL_ACK``, T2G) addresses the real Group L2 backing. Nothing in a
request is trusted as authority. The live ``AdmissionTicket`` of the Context key names the pinned
``memory_bindings`` view, the launch descriptors the Group sent bound the byte range and the
read/write access, the Tile's ``RESOURCE_UPDATE`` (through the admission coordinator) is the only
source of the Arena generation, and an L2 arena view has no page scope. A request is served only
once all of that exists:

    MEM_REQ -> live owner + authorized range/access -> ``MemoryService`` -> the same Group L2
              bytes the Group DMA moves (``ByteStore`` over the ``ArenaPool`` view) -> MEM_RSP

Control/Event and Memory traffic reorder freely, so a genuine request can precede the FINAL ACK
or the RESOURCE_UPDATE that assigns the Arena generation. Such a request is deferred, bounded by
the MEMORY channel transaction capacity and by ``max_defer_cycles``, and settled by ``advance``.

Every served request holds one in-flight reference on its L2 view and its physical backing until
its own TERMINAL_ACK (the ``MemoryService`` terminal ledger plus the Group's L2 reference hooks).
A request that fails authorization is answered with a FAULT MEM_RSP: no byte moves, no reference
is taken, and the Tile still owes exactly one FAULTED terminal. A forged, duplicate or mismatched
frame raises ``NativeServiceError`` with zero ledger effect.

PROGRAM (T2G) is delegated to ``ProgramResidencyManager`` and the ``ProgramService`` attached for
the Tile, the C039 path: reads return the registered image's real bytes, install completion is
only the Tile's verified ``PROGRAM_INSTALL_ACK`` carrying its own local-handle sideband, and
``PROGRAM_READY`` is the manager's. Trusted installer setup is supplied separately from the
Loader-verified package and ELF through C ABI v2, never derived from Tile traffic.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from ..memory.allocator import AllocationHandle, MemoryInvariantError
from ..runtime.program_table import ResidencyError
from . import wire
from .memory_service import (
  MEM_OP_READ,
  MEM_OP_WRITE,
  REASON_DUPLICATE_SLICE,
  MemoryService,
  MemoryServiceError,
  MemRequest,
  MemResponse,
)
from .tile_port import DEFAULT_CHANNEL_CREDITS, BoundaryMessage

if TYPE_CHECKING:  # tile_group imports cosim at module scope; stay import-cycle free
  from ..tile_group import TileGroup

# MEM_REQ.scope_epoch is the page-scope epoch held at lease acquire (protocol/w4_memory.contract.yaml
# provenance). An L2 arena view is never a page-pool page -- PagePoolRegistry initializes pools over
# HBM bindings only -- so its page epoch stays the never-granted initial value (page_pool.py
# `_grant_page`, epoch 0). Any other value names a scope this binding never had.
L2_SCOPE_EPOCH = 0

_MEM_REQ_WORDS = (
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
_MEM_OP_NAME = {MEM_OP_READ: "read", MEM_OP_WRITE: "write"}
_TERMINAL_STATES = tuple(wire.ENUMS["terminal_state"])


class NativeServiceError(MemoryInvariantError):
  """A frame that breaks the MEMORY/PROGRAM service contract; raised with zero ledger effect."""

  def __init__(self, code: str, detail: str = "") -> None:
    super().__init__(f"{code}: {detail}" if detail else code)
    self.code = code
    self.detail = detail


@dataclass(frozen=True)
class ServicePacket:
  """One Group -> Tile answer on a Tile link: its sealed frame and exact follow-on bytes.

  ``payload`` is the unpadded data that follows the frame on the same channel: the read data of a
  successful MEM_RSP or the chunk of a PROGRAM_READ_RESP. It is never a second header.
  """

  message: BoundaryMessage
  payload: bytes = b""
  tile_id: int = field(kw_only=True)  # routing: read data and terminals carry no Tile id

  def __post_init__(self) -> None:
    if not isinstance(self.message, BoundaryMessage):
      raise TypeError(f"ServicePacket.message must be a BoundaryMessage, got {type(self.message).__name__}")
    if self.message.direction != "G2T":
      raise ValueError(f"a ServicePacket answers toward the Tile, got {self.message.direction}")
    if not isinstance(self.payload, bytes):
      raise TypeError("ServicePacket.payload must be bytes")
    if isinstance(self.tile_id, bool) or not isinstance(self.tile_id, int) or self.tile_id < 0:
      raise TypeError(f"ServicePacket.tile_id must be a non-negative int, got {self.tile_id!r}")


def is_service_message(message: BoundaryMessage) -> bool:
  """True for the Tile -> Group frames this adapter serves: MEMORY MEM_REQ/TERMINAL_ACK and PROGRAM."""
  return message.direction == "T2G" and (
    message.channel == "PROGRAM"
    or (message.channel == "MEMORY" and message.message_type in ("MEM_REQ", "TERMINAL_ACK"))
  )


@dataclass(frozen=True)
class _MemReqFrame:
  """One structurally valid MEM_REQ: decoded wire fields, not yet authorized by anything."""

  tile_id: int
  ctx_slot: int
  ctx_generation: int
  txn_id: int
  slice_id: int
  slice_count: int
  arena_alloc_gen: int
  binding_id: int
  binding_generation: int
  binding_offset: int
  scope_epoch: int
  mem_op: int
  length: int
  payload: bytes | None  # write data; None for a read

  def request(self, binding_name: str) -> MemRequest:
    return MemRequest(
      tile_id=self.tile_id,
      ctx_slot=self.ctx_slot,
      ctx_generation=self.ctx_generation,
      txn_id=self.txn_id,
      slice_id=self.slice_id,
      slice_count=self.slice_count,
      arena_alloc_gen=self.arena_alloc_gen,
      binding_name=binding_name,
      binding_generation=self.binding_generation,
      binding_offset=self.binding_offset,
      scope_epoch=self.scope_epoch,
      mem_op=self.mem_op,
      length=self.length,
      payload=self.payload,
    )

  def trace_args(self) -> dict[str, Any]:
    return {
      "txn_id": self.txn_id,
      "slice_id": self.slice_id,
      "ctx_slot": self.ctx_slot,
      "ctx_generation": self.ctx_generation,
      "binding_id": self.binding_id,
      "binding_offset": self.binding_offset,
      "length": self.length,
      "op": _MEM_OP_NAME[self.mem_op],
    }


@dataclass(frozen=True)
class _DeferredRequest:
  frame: _MemReqFrame
  first_cycle: int


def _decode_mem_req(tile_id: int, message: BoundaryMessage, payload: bytes) -> _MemReqFrame:
  """Decode one MEM_REQ; a malformed frame is a protocol fault, never a request."""
  values: dict[str, int] = {}
  for name in _MEM_REQ_WORDS:
    value = message.fields.get(name)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
      raise NativeServiceError("BAD_MEM_REQ", f"tile {tile_id}: {name}={value!r}")
    values[name] = value
  if values["tile_id"] != tile_id:
    raise NativeServiceError("FOREIGN_LINK", f"tile {tile_id}: MEM_REQ claims tile {values['tile_id']}")
  mem_op = values["mem_op"]
  if mem_op not in _MEM_OP_NAME:
    raise NativeServiceError("BAD_MEM_REQ", f"tile {tile_id}: unknown mem_op {mem_op}")
  if values["length"] <= 0 or values["slice_count"] < 1 or values["slice_id"] >= values["slice_count"]:
    raise NativeServiceError(
      "BAD_MEM_REQ",
      f"tile {tile_id}: length {values['length']}, slice {values['slice_id']} of {values['slice_count']}",
    )
  if mem_op == MEM_OP_WRITE and len(payload) != values["length"]:
    raise NativeServiceError(
      "BAD_PAYLOAD", f"tile {tile_id}: write of {values['length']} bytes carries {len(payload)}"
    )
  if mem_op == MEM_OP_READ and payload:
    raise NativeServiceError("BAD_PAYLOAD", f"tile {tile_id}: a read carries {len(payload)} bytes")
  return _MemReqFrame(**values, payload=payload if mem_op == MEM_OP_WRITE else None)


def _mem_rsp(response: MemResponse, tile_id: int) -> ServicePacket:
  message = BoundaryMessage(
    message_type="MEM_RSP",
    channel="MEMORY",
    direction="G2T",
    fields={
      "txn_id": response.txn_id,
      "slice_id": response.slice_id,
      "binding_generation": response.binding_generation,
      "visibility": response.visibility,
      "status": response.status,
    },
  )
  return ServicePacket(message, response.data or b"", tile_id=tile_id)


class NativeTileServices:
  """Group-side MEMORY/PROGRAM service owner for every external Tile link of one ``TileGroup``."""

  def __init__(self, group: TileGroup, *, max_defer_cycles: int | None = None) -> None:
    if max_defer_cycles is None:
      # The Group's existing strictly-greater watchdog for Tile evidence (reset_domain DRAIN_SAFE).
      max_defer_cycles = group.cfg.max_drain_cycles
    if isinstance(max_defer_cycles, bool) or not isinstance(max_defer_cycles, int) or max_defer_cycles < 1:
      raise ValueError("max_defer_cycles must be a positive int")
    self.group = group
    self.max_defer_cycles = max_defer_cycles
    # One terminal ledger per link: (txn_id, slice_id) is link-scoped (TERMINAL_ACK carries no
    # Context), and independent Tiles allocate transaction ids independently.
    self._memory: dict[int, MemoryService] = {}
    self._deferred: list[_DeferredRequest] = []
    # Requests a link may hold for authority: the MEMORY channel's transaction capacity
    # (channel_budgets.yaml inflight_capacity). More is a Tile with more concurrent memory
    # transactions than the sourced bound, not backpressure.
    self.max_deferred = DEFAULT_CHANNEL_CREDITS["MEMORY"]
    self.stats: dict[str, int] = {
      "mem_req_served": 0,
      "mem_req_faulted": 0,
      "mem_req_deferred": 0,
      "deferred_expired": 0,
      "terminal_acks": 0,
      "program_messages": 0,
      "program_rejected": 0,
      "protocol_faults": 0,
    }
    # Requests answered with a FAULT MEM_RSP, by authorization reason.
    self.faults: dict[str, int] = {}

  # -- links -------------------------------------------------------------
  def memory(self, tile_id: int) -> MemoryService:
    """The memory service of ``tile_id``'s link; its ledger is the link's own."""
    if tile_id not in self.group.boundary_ports:
      raise NativeServiceError("NOT_BOUNDARY_TILE", f"tile {tile_id} has no external link")
    service = self._memory.get(tile_id)
    if service is None:
      group = self.group
      service = MemoryService(
        group.hbm,
        group.byte_store,
        reference_acquire=group._acquire_l2_transaction_references,
        reference_release=group._release_l2_transaction_references,
      )
      self._memory[tile_id] = service
    return service

  def _cycle(self) -> int:
    # `handle` is a P4 call: the Group is stepping this cycle (`TileGroup.step` stamps it first).
    return self.group._last_step_cycle

  # -- inbound -----------------------------------------------------------
  def handle(
    self, tile_id: int, message: BoundaryMessage, payload: bytes = b"", *, local_handle: int | None = None
  ) -> tuple[ServicePacket, ...]:
    """Serve one Tile -> Group MEMORY/PROGRAM frame of ``tile_id``'s link.

    ``payload`` is the frame's exact follow-on bytes. ``PROGRAM_INSTALL_ACK`` carries its
    actual local handle only in typed C ABI metadata (``message.install_handle`` or the
    explicit argument), never in a blob or a guessed slot-derived value.
    """
    if isinstance(tile_id, bool) or not isinstance(tile_id, int) or tile_id < 0:
      raise TypeError(f"tile_id must be a non-negative int, got {tile_id!r}")
    if not isinstance(message, BoundaryMessage):
      raise TypeError(f"handle requires a BoundaryMessage, got {type(message).__name__}")
    if not isinstance(payload, bytes):
      raise TypeError("payload must be bytes")
    if local_handle is not None and (
      isinstance(local_handle, bool)
      or not isinstance(local_handle, int)
      or not 0 <= local_handle <= wire.MASK64
    ):
      raise TypeError(f"local_handle must be a uint64 int or None, got {local_handle!r}")
    if message.install_handle is not None:
      if local_handle is not None and local_handle != message.install_handle:
        raise NativeServiceError("BAD_PAYLOAD", "PROGRAM_INSTALL_ACK handle metadata disagrees")
      local_handle = message.install_handle
    if message.direction != "T2G":
      raise NativeServiceError(
        "BAD_DIRECTION", f"tile {tile_id}: {message.message_type}/{message.direction}"
      )
    is_install_ack = message.channel == "PROGRAM" and message.message_type == "PROGRAM_INSTALL_ACK"
    if local_handle is not None and not is_install_ack:
      raise ValueError(f"local_handle is only read with PROGRAM_INSTALL_ACK, got {message.message_type}")
    attached = message.payload
    if payload and attached and payload != attached:
      raise NativeServiceError(
        "BAD_PAYLOAD", f"tile {tile_id}: the {message.message_type} sideband disagrees with its payload"
      )
    follow_on = payload or attached
    if message.channel == "MEMORY" and message.message_type == "MEM_REQ":
      return self._accept_mem_req(tile_id, message, follow_on)
    if message.channel == "MEMORY" and message.message_type == "TERMINAL_ACK":
      self._terminal(tile_id, message)
      return ()
    if message.channel == "PROGRAM":
      return self._program(tile_id, message, follow_on, local_handle)
    raise NativeServiceError(
      "UNSUPPORTED_MESSAGE", f"tile {tile_id}: {message.channel}/{message.message_type}"
    )

  def advance(self, cycle: int) -> tuple[ServicePacket, ...]:
    """Settle deferred requests whose authority has arrived; call once per Tick, after the coordinators."""
    packets: list[ServicePacket] = []
    index = 0
    while index < len(self._deferred):
      item = self._deferred[index]
      settled = self._settle(item, cycle)
      if settled is None:
        index += 1
        continue
      del self._deferred[index]
      packets.extend(settled)
    return tuple(packets)

  # -- MEMORY ------------------------------------------------------------
  def _accept_mem_req(
    self, tile_id: int, message: BoundaryMessage, payload: bytes
  ) -> tuple[ServicePacket, ...]:
    frame = _decode_mem_req(tile_id, message, payload)
    self.memory(tile_id)  # a request on a link without a service is a configuration fault
    waiting = [item for item in self._deferred if item.frame.tile_id == tile_id]
    if any(item.frame.txn_id == frame.txn_id and item.frame.slice_id == frame.slice_id for item in waiting):
      raise NativeServiceError(
        "MEM_REQ_DUPLICATE",
        f"tile {tile_id}: txn={frame.txn_id} slice={frame.slice_id} is already deferred",
      )
    if len(waiting) >= self.max_deferred:
      raise NativeServiceError(
        "DEFER_CAPACITY", f"tile {tile_id}: {self.max_deferred} requests already wait for authority"
      )
    item = _DeferredRequest(frame, self._cycle())
    settled = self._settle(item, item.first_cycle)
    if settled is None:
      self._deferred.append(item)
      self.stats["mem_req_deferred"] += 1
      self._trace(tile_id, "mem_req_deferred", item.first_cycle, frame, "authority pending")
      return ()
    return settled

  def _settle(self, item: _DeferredRequest, cycle: int) -> tuple[ServicePacket, ...] | None:
    """Serve, fault or keep deferring one request; None = its authority has not arrived yet."""
    frame = item.frame
    ticket = self._owner(frame.tile_id, frame.ctx_slot, frame.ctx_generation)
    if ticket is None:
      return (self._fault(item, "STALE_CONTEXT", cycle),)
    if not ticket.accepted or ticket.arena_alloc_gen is None:
      if cycle - item.first_cycle > self.max_defer_cycles:
        # The FINAL ACK and the Arena report are the Tile's own evidence and neither arrived in
        # bound. The access is refused; it is never authorized from the request's own fields.
        self.stats["deferred_expired"] += 1
        reason = "OWNER_NOT_ACCEPTED" if not ticket.accepted else "ARENA_AUTHORITY_MISSING"
        return (self._fault(item, reason, cycle),)
      return None
    memory = self.memory(frame.tile_id)
    reason, binding = self._authorize(memory, ticket, frame)
    if reason:
      return (self._fault(item, reason, cycle),)
    try:
      response = memory.submit_mem_req(frame.request(binding), cycle)
    except MemoryServiceError as exc:
      if exc.reason == REASON_DUPLICATE_SLICE:
        # A replayed slice never gets a second answer: the Tile would match it to the live one.
        self.stats["protocol_faults"] += 1
        raise NativeServiceError("MEM_REQ_DUPLICATE", f"tile {frame.tile_id}: {exc.detail}") from exc
      return (self._fault(item, exc.reason, cycle),)
    self.stats["mem_req_served"] += 1
    handle: AllocationHandle | None = ticket.memory_bindings.get(frame.binding_id)
    self._trace(
      frame.tile_id,
      "mem_req_served",
      cycle,
      frame,
      binding,
      backing_id=getattr(handle, "backing_id", "") if handle is not None else "",
    )
    return (_mem_rsp(response, frame.tile_id),)

  def _authorize(self, memory: MemoryService, ticket: Any, frame: _MemReqFrame) -> tuple[str, str]:
    """Resolve one request against its live owner; returns (fault reason, authorized binding)."""
    if frame.arena_alloc_gen != ticket.arena_alloc_gen:
      return "STALE_ARENA", ""
    if frame.scope_epoch != L2_SCOPE_EPOCH:
      return "STALE_SCOPE", ""
    handle: AllocationHandle | None = ticket.memory_bindings.get(frame.binding_id)
    if handle is None:
      return "UNKNOWN_BINDING", ""
    if frame.binding_generation != handle.generation:
      return "STALE_BINDING_GENERATION", ""
    # The launch descriptors the Group sent are the Tile's binding table: a legal access lies
    # inside ONE descriptor of this binding under that descriptor's read/write flag.
    descriptors = [d for d in (ticket.bind_descs or ()) if d["binding_id"] == frame.binding_id]
    inside = [
      d["binding_offset"] <= frame.binding_offset
      and frame.length <= d["bytes"] - (frame.binding_offset - d["binding_offset"])
      for d in descriptors
    ]
    if not any(inside):
      return "RANGE", ""
    needed = "readable" if frame.mem_op == MEM_OP_READ else "writable"
    if not any(d[needed] for d, within in zip(descriptors, inside) if within):
      return "PERMISSION", ""
    access = ("r" if any(d["readable"] for d in descriptors) else "") + (
      "w" if any(d["writable"] for d in descriptors) else ""
    )
    try:
      live = self.group.l2_sram.permissions(handle)
    except MemoryInvariantError:
      return "BINDING_NOT_LIVE", ""  # the Group already released this view (nest.release)
    if not set(access) <= set(live):
      return "PERMISSION", ""  # the view narrowed since HOLD (a published backing is read-only)
    try:
      return "", memory.register_l2_binding(handle, access, pool=self.group.l2_sram)
    except MemoryServiceError as exc:
      if exc.code == "BINDING_NOT_LIVE":
        return exc.code, ""
      # The owner is live and accepted and the view is live: what the service still refuses is
      # the Group's own configuration or invariant, never a request to answer.
      raise NativeServiceError(
        exc.code, f"tile {frame.tile_id} binding {frame.binding_id}: {exc.detail}"
      ) from exc

  def _owner(self, tile_id: int, ctx_slot: int, ctx_generation: int) -> Any | None:
    """The live admission ticket that owns this Context on this link, or None."""
    for ticket in self.group.admission.tickets.values():
      if (
        ticket.tile_id == tile_id
        and ticket.ctx_slot == ctx_slot
        and ticket.ctx_generation == ctx_generation
      ):
        return ticket
    return None

  def _fault(self, item: _DeferredRequest, reason: str, cycle: int) -> ServicePacket:
    """Answer one unauthorized request with a FAULT MEM_RSP; no byte moves, no reference is taken."""
    frame = item.frame
    try:
      response = self.memory(frame.tile_id).fault_answer(
        frame.request(f"binding:{frame.binding_id}"), reason
      )
    except MemoryServiceError as exc:
      self.stats["protocol_faults"] += 1
      raise NativeServiceError("MEM_REQ_DUPLICATE", f"tile {frame.tile_id}: {exc.detail}") from exc
    self.stats["mem_req_faulted"] += 1
    self.faults[reason] = self.faults.get(reason, 0) + 1
    self._trace(frame.tile_id, "mem_req_faulted", cycle, frame, reason)
    return _mem_rsp(response, frame.tile_id)

  def _terminal(self, tile_id: int, message: BoundaryMessage) -> None:
    """One TERMINAL_ACK returns exactly the reference of its own (txn, slice); nothing else."""
    values: dict[str, int] = {}
    for name in ("txn_id", "slice_id", "slice_count"):
      value = message.fields.get(name)
      if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise NativeServiceError("BAD_TERMINAL_ACK", f"tile {tile_id}: {name}={value!r}")
      values[name] = value
    final_state = message.fields.get("final_state")
    if final_state not in _TERMINAL_STATES:
      raise NativeServiceError("BAD_TERMINAL_ACK", f"tile {tile_id}: final_state={final_state!r}")
    cycle = self._cycle()
    try:
      self.memory(tile_id).terminal_ack(
        values["txn_id"], values["slice_id"], values["slice_count"], final_state, cycle=cycle
      )
    except MemoryServiceError as exc:
      self.stats["protocol_faults"] += 1
      raise NativeServiceError(exc.code, f"tile {tile_id}: {exc.detail}") from exc
    self.stats["terminal_acks"] += 1
    self._trace(
      tile_id,
      "terminal_ack",
      cycle,
      None,
      str(final_state),
      txn_id=values["txn_id"],
      slice_id=values["slice_id"],
      slice_count=values["slice_count"],
    )

  # -- PROGRAM -----------------------------------------------------------
  def _program(
    self, tile_id: int, message: BoundaryMessage, follow_on: bytes, local_handle: int | None
  ) -> tuple[ServicePacket, ...]:
    if tile_id not in self.group.boundary_ports:
      raise NativeServiceError("NOT_BOUNDARY_TILE", f"tile {tile_id} has no external link")
    if follow_on:
      raise NativeServiceError(
        "BAD_PAYLOAD", f"tile {tile_id}: {message.message_type} carries no follow-on bytes"
      )
    if message.message_type == "PROGRAM_INSTALL_ACK" and local_handle is None:
      raise NativeServiceError("BAD_PAYLOAD", f"tile {tile_id}: PROGRAM_INSTALL_ACK lacks handle metadata")
    try:
      step = self.group.program_table.handle(tile_id, message, local_handle=local_handle)
    except ResidencyError as exc:
      # The manager's own failure semantics stand (a failed install aborts and latches a fault);
      # the Group still faults the run, exactly as for an admission protocol error.
      self.stats["program_rejected"] += 1
      raise NativeServiceError(
        "PROGRAM_REJECTED", f"tile {tile_id}: {message.message_type}: {exc.code}: {exc.detail}"
      ) from exc
    self.stats["program_messages"] += 1
    packets: list[ServicePacket] = []
    for index, out in enumerate(step.outbox):
      data = (step.data or b"") if index == 0 and out.message_type == "PROGRAM_READ_RESP" else b""
      if out.message_type == "PROGRAM_READ_RESP" and int(out.fields["hbm_chunk_len"]) != len(data):
        raise NativeServiceError("READ_RESP_DESYNC", f"tile {tile_id}: header and chunk bytes disagree")
      packets.append(ServicePacket(out, data, tile_id=tile_id))
    self._trace(
      tile_id,
      "program_message",
      self._cycle(),
      None,
      "/".join(out.message_type for out in step.outbox) or "no outbox",
      inbound=message.message_type,
      **{name: message.fields[name] for name in ("program_id", "version", "program_epoch")},
    )
    return tuple(packets)

  # -- lifecycle and closure ---------------------------------------------
  def begin_run(self) -> None:
    """Start a new Group run: closure is required, then the per-run ledgers are forgotten."""
    self.assert_closed()
    for service in self._memory.values():
      service.begin_run()

  def memory_has_outstanding(self, tile_id: int | None = None) -> bool:
    """True while a link holds an accepted memory reference, an owed fault terminal or deferral."""
    for link, service in self._memory.items():
      if (tile_id is None or link == tile_id) and service.outstanding():
        return True
    return any(tile_id is None or item.frame.tile_id == tile_id for item in self._deferred)

  def program_unclosed(self, tile_id: int | None = None) -> list[str]:
    """Program obligations of external links only; warm zero-reference residency is not one."""
    manager = self.group.program_table
    native_unclosed = getattr(manager, "native_unclosed", None)
    if not callable(native_unclosed):
      return []
    residual: list[str] = []
    links = sorted(self.group.boundary_ports) if tile_id is None else [tile_id]
    for link in links:
      if link in self.group.boundary_ports and manager.has_service(link):
        residual.extend(native_unclosed(link))
    return residual

  def execution_outstanding(self, tile_id: int | None = None) -> bool:
    """True while native MEMORY or PROGRAM evidence still owes bytes, terminals or references."""
    return self.memory_has_outstanding(tile_id) or bool(self.program_unclosed(tile_id))

  def has_outstanding(self, tile_id: int | None = None) -> bool:
    """Memory-only closure predicate; PROGRAM residency is deliberately separate from L2 closure."""
    return self.memory_has_outstanding(tile_id)

  def unclosed(self) -> list[str]:
    """Memory obligations of every link; use ``execution_unclosed`` for full native closure."""
    residual = [
      f"tile {item.frame.tile_id} deferred txn={item.frame.txn_id}:slice={item.frame.slice_id}"
      for item in self._deferred
    ]
    for link, service in sorted(self._memory.items()):
      residual.extend(f"tile {link} {entry}" for entry in service.unclosed())
    return sorted(residual)

  def execution_unclosed(self) -> list[str]:
    """Every open native MEMORY/PROGRAM obligation, for full-run and reset closure verdicts."""
    return sorted([*self.unclosed(), *self.program_unclosed()])

  def assert_closed(self) -> None:
    """Require complete native execution closure before a new run ledger may begin."""
    residual = self.execution_unclosed()
    if residual:
      raise NativeServiceError("TERMINAL_REFS_OUTSTANDING", "; ".join(residual))

  def snapshot(self) -> dict:
    return {
      "max_defer_cycles": self.max_defer_cycles,
      "max_deferred": self.max_deferred,
      "deferred": [
        {
          "tile_id": item.frame.tile_id,
          "txn_id": item.frame.txn_id,
          "slice_id": item.frame.slice_id,
          "first_cycle": item.first_cycle,
        }
        for item in self._deferred
      ],
      "links": {tile_id: service.snapshot() for tile_id, service in sorted(self._memory.items())},
      "stats": dict(self.stats),
      "faults": dict(sorted(self.faults.items())),
    }

  def _trace(
    self, tile_id: int, name: str, cycle: int, frame: _MemReqFrame | None, detail: str, **extra: Any
  ) -> None:
    tracer = self.group.tracer
    if tracer is None:
      return
    args: dict[str, Any] = {"tile_id": tile_id, "detail": detail, **extra}
    if frame is not None:
      args.update(frame.trace_args())
    tracer.instant(f"Tile{tile_id}", "Boundary:Services", name, cycle, args)
