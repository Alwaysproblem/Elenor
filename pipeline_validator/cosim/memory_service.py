"""External memory-leg service for boundary-originated MEM_REQ traffic (C023 / W4-02 external leg).

Serves the wire MEMORY channel contract (C017 `wire.py`: `MEM_REQ` T2G, `MEM_RSP` G2T,
`TERMINAL_ACK` T2G) at the Group side:

    MEM_REQ (binding identity, range, permission, slice)
      -> C013-semantics validation against the LIVE HBM binding table
      -> real byte movement through ByteStore (reads return bytes; writes commit bytes via the
         permission-checked view path, never a host seeding shortcut)
      -> MEM_RSP carrying the write visibility scope
      -> TERMINAL_ACK per (txn, slice) releases the terminal reference; the ledger must be empty
         (`assert_closed`) before the run may claim zero leaks.

Scope boundary (C023): this service is the Python-side external leg for boundary-originated
requests. Python Tiles keep their in-process TransferManager legs byte-identical (C022 baseline
equality); excising L1 execution from TransferManager happens with the RTL bank/cache/MSHR in
C029/C030, not here.

Negatives are load-bearing:
- a request naming a released/unknown binding or a stale generation is REJECTED before any ledger
  or byte mutation (`ledger unchanged` is asserted by callers);
- a forged TERMINAL_ACK (unknown txn, duplicate ack, wrong slice accounting) raises and leaves the
  ledger unchanged;
- channel credits ride the `ChannelCreditLedger` conservation invariant; a forged return raises
  `CreditConservationError`.

Group L2 storage bindings (C040e, `register_l2_binding`) address a live Group L2 view: the binding
is an `AllocationHandle` in the Group `ArenaPool`, so reads and writes move the SAME L2 bytes the
Group DMA moves (never HBM standing in for L2, never a shadow copy) and a write is L2-visible
(`VIS_L2`). Liveness is the pool's. Every accepted request holds one in-flight reference on the
view and its physical backing through the owner's reference hooks until its TERMINAL_ACK. A
request answered with a FAULT MEM_RSP (`fault_answer`) moved no byte and holds no reference, but
still owes exactly one FAULTED terminal.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from ..memory.allocator import AllocationHandle, ExternalOwner, MemoryInvariantError
from ..memory.arena import ArenaPool
from ..memory.byte_store import ByteStore
from ..memory.hbm_region import HBMRegion
from ..memory.transfer import ResolvedMemoryView
from .tile_port import ChannelCreditLedger, CreditConservationError

MEM_OP_READ = 0
MEM_OP_WRITE = 1

# MEM_RSP.visibility (write visibility scope, C013): 0 none (read), 1 L2-visible,
# 2 HBM-persisted. Encoding owned here; the wire field stays transport-only until frozen.
VIS_NONE = 0
VIS_L2 = 1
VIS_HBM = 2

STATUS_OK = 0
STATUS_FAULT = 1

# `MemoryServiceError.reason` of a MEM_REQ_REJECTED: a stable identifier, unlike `detail`.
REASON_BINDING_NOT_LIVE = "BINDING_NOT_LIVE"
REASON_PERMISSION = "PERMISSION"
REASON_RANGE = "RANGE"
REASON_DUPLICATE_SLICE = "DUPLICATE_SLICE"
REASON_BYTE_ACCESS = "BYTE_ACCESS"


class MemoryServiceError(RuntimeError):
  def __init__(self, code: str, detail: str = "", reason: str = "") -> None:
    super().__init__(f"{code}: {detail}" if detail else code)
    self.code = code
    self.detail = detail
    self.reason = reason  # sub-identifier of a MEM_REQ_REJECTED; "" for every other code


@dataclass(frozen=True)
class MemRequest:
  """Pure-value MEM_REQ payload (wire fields + the service-level data channel for writes)."""

  tile_id: int
  ctx_slot: int
  ctx_generation: int
  txn_id: int
  slice_id: int
  slice_count: int
  arena_alloc_gen: int
  binding_name: str
  binding_generation: int
  binding_offset: int
  scope_epoch: int
  mem_op: int  # MEM_OP_READ | MEM_OP_WRITE
  length: int
  payload: bytes | None = None  # write data travels on the service channel, not the wire header

  def __post_init__(self) -> None:
    for name in (
      "tile_id",
      "ctx_slot",
      "ctx_generation",
      "txn_id",
      "slice_id",
      "slice_count",
      "arena_alloc_gen",
      "binding_generation",
      "binding_offset",
      "scope_epoch",
      "mem_op",
      "length",
    ):
      val = getattr(self, name)
      if isinstance(val, bool) or not isinstance(val, int) or val < 0:
        raise TypeError(f"MemRequest.{name} must be a non-negative int, got {val!r}")
    if not isinstance(self.binding_name, str) or not self.binding_name:
      raise TypeError("MemRequest.binding_name must be a non-empty str")
    if self.mem_op not in (MEM_OP_READ, MEM_OP_WRITE):
      raise ValueError(f"unknown mem_op {self.mem_op}")
    if self.slice_count < 1 or self.slice_id >= self.slice_count:
      raise ValueError("slice_id must index into slice_count")
    if self.length <= 0:
      raise ValueError("length must be positive")
    if self.mem_op == MEM_OP_WRITE:
      if not isinstance(self.payload, bytes):
        raise TypeError("write MEM_REQ requires payload bytes")
      if len(self.payload) != self.length:
        raise ValueError("write payload length disagrees with length field")


@dataclass(frozen=True)
class MemResponse:
  txn_id: int
  slice_id: int
  binding_generation: int
  visibility: int
  status: int
  data: bytes | None = None  # read data on the service channel


@dataclass
class _ServiceBinding:
  name: str
  base: int
  size: int
  permissions: str
  generation: int
  released: bool = False
  # Group L2 storage (`register_l2_binding`): the live view and its owning pool. Both are None
  # for an HBM external binding, whose liveness is only the `released` flag.
  handle: AllocationHandle | None = None
  pool: ArenaPool | None = None


@dataclass(frozen=True)
class _MemoryTransaction:
  """The service's own L2 endpoint transaction, shaped for the owner's reference hooks."""

  transaction_id: str
  src: ResolvedMemoryView | None
  dst: ResolvedMemoryView | None


@dataclass
class _TerminalRef:
  txn_id: int
  slice_id: int
  slice_count: int
  binding_name: str
  mem_op: int
  length: int
  transaction: _MemoryTransaction | None = None  # set for an L2 storage binding


@dataclass
class MemoryServiceStats:
  requests_accepted: int = 0
  requests_rejected: int = 0
  bytes_read: int = 0
  bytes_written: int = 0
  terminal_acks: int = 0
  fault_answers: int = 0  # rejected requests answered with a FAULT MEM_RSP (no byte moved)
  fault_terminals: int = 0  # FAULTED TERMINAL_ACKs that closed a fault answer


class MemoryService:
  """Group-side external leg: MEM_REQ -> real bytes -> MEM_RSP -> TERMINAL_ACK."""

  def __init__(
    self,
    hbm: HBMRegion,
    byte_store: ByteStore | None,
    *,
    credits: ChannelCreditLedger | None = None,
    reference_acquire: Callable[[Any, int], None] | None = None,
    reference_release: Callable[[Any, int], None] | None = None,
  ) -> None:
    self.hbm = hbm
    self.byte_store = byte_store
    self.credits = credits or ChannelCreditLedger()
    # Owner hooks of an L2 storage binding, the same pair the TransferManager takes: acquire
    # registers one accepted transaction per L2 endpoint view, release ends it at the terminal.
    self.reference_acquire = reference_acquire
    self.reference_release = reference_release
    self._bindings: dict[str, _ServiceBinding] = {}
    self._terminal_refs: dict[tuple[int, int], _TerminalRef] = {}
    # (txn, slice) answered FAULT -> slice_count of the FAULTED TERMINAL_ACK still owed.
    self._fault_answers: dict[tuple[int, int], int] = {}
    self._txn_slices_seen: dict[int, set[int]] = {}
    self.stats = MemoryServiceStats()
    self.visibility_scope_epoch = 0

  # -- binding lifecycle -------------------------------------------------
  def register_binding(
    self, name: str, base: int, size: int, permissions: str, *, generation: int = 1
  ) -> None:
    """Register one live HBM binding; must match the HBM region's own binding table."""
    if name in self._bindings and not self._bindings[name].released:
      raise MemoryServiceError("BINDING_ALREADY_LIVE", name)
    if self.hbm.get_handle(name) is None:
      raise MemoryServiceError("BINDING_NOT_IN_HBM", name)
    if self.hbm.permissions(name) != permissions:
      raise MemoryServiceError("BINDING_PERMISSION_MISMATCH", name)
    handle = self.hbm.get_handle(name)
    assert handle is not None
    if not isinstance(handle.owner, ExternalOwner) or handle.owner.binding_name != name:
      raise MemoryServiceError("BINDING_OWNER_MISMATCH", name)
    self._bindings[name] = _ServiceBinding(name, base, size, permissions, generation)

  def register_l2_binding(self, handle: AllocationHandle, permissions: str, *, pool: ArenaPool) -> str:
    """Register one live Group L2 view as a storage binding; returns its `MemRequest` name.

    `permissions` is the access the caller authorized on this view and must be a subset of the
    pool's live view permission. Liveness stays the pool's: the same view registers idempotently
    and an invalidated view is never live again.
    """
    if self.byte_store is None:
      raise MemoryServiceError("BYTE_STORE_REQUIRED", "an L2 storage binding moves bytes")
    if self.reference_acquire is None or self.reference_release is None:
      raise MemoryServiceError(
        "REFERENCE_HOOKS_REQUIRED", "an L2 storage binding must hold a backing reference"
      )
    if pool.memory_space != "l2" or handle.memory_space != "l2":
      raise MemoryServiceError("BINDING_NOT_L2", f"{pool.memory_space}/{handle.memory_space}")
    if permissions not in ("r", "w", "rw"):
      raise MemoryServiceError("BINDING_PERMISSION_MISMATCH", repr(permissions))
    name = f"l2:{handle.allocation_id}:{permissions}"
    prior = self._bindings.get(name)
    if prior is not None:
      if prior.released:
        raise MemoryServiceError("BINDING_NOT_LIVE", name)  # the pool invalidated this view
      if prior.handle == handle and prior.pool is pool:
        return name
      raise MemoryServiceError("BINDING_CONFLICT", name)
    try:
      pool.assert_live(handle)
      live = pool.permissions(handle)
    except MemoryInvariantError as exc:
      raise MemoryServiceError("BINDING_NOT_LIVE", f"{name}: {exc}") from exc
    if not set(permissions) <= set(live):
      raise MemoryServiceError("BINDING_PERMISSION_MISMATCH", f"{name}: the view permits {live!r}")
    self._bindings[name] = _ServiceBinding(
      name, handle.base_address, handle.size_bytes, permissions, handle.generation, handle=handle, pool=pool
    )
    return name

  def release_binding(self, name: str, generation: int) -> None:
    record = self._bindings.get(name)
    if record is None:
      raise MemoryServiceError("UNKNOWN_BINDING", name)
    if record.released:
      raise MemoryServiceError("BINDING_ALREADY_RELEASED", name)
    if record.generation != generation:
      raise MemoryServiceError("BINDING_GENERATION_MISMATCH", f"{name}:{generation}")
    record.released = True

  def _live_binding(self, req: MemRequest) -> _ServiceBinding:
    record = self._bindings.get(req.binding_name)
    if (
      record is not None
      and record.pool is not None
      and (record.handle is None or record.pool.is_released(record.handle))
    ):
      record.released = True  # an L2 view is live only while its pool keeps it; it never returns
    if record is None or record.released:
      self.stats.requests_rejected += 1
      raise MemoryServiceError(
        "MEM_REQ_REJECTED", f"binding {req.binding_name!r} not live", reason=REASON_BINDING_NOT_LIVE
      )
    if record.generation != req.binding_generation:
      self.stats.requests_rejected += 1
      raise MemoryServiceError(
        "MEM_REQ_REJECTED",
        f"stale binding generation {req.binding_generation}",
        reason=REASON_BINDING_NOT_LIVE,
      )
    return record

  # -- request path ------------------------------------------------------
  def submit_mem_req(self, req: MemRequest, cycle: int = 0) -> MemResponse:
    """Validate, move real bytes, record the terminal reference, and answer MEM_RSP.

    A rejected request changes no ledger and moves no byte. For an L2 storage binding an
    accepted request first takes its in-flight reference on the view and its physical backing
    through `reference_acquire`; `terminal_ack` is the only place that returns it.
    """
    record = self._live_binding(req)
    needed = "r" if req.mem_op == MEM_OP_READ else "w"
    if needed not in record.permissions:
      self.stats.requests_rejected += 1
      raise MemoryServiceError(
        "MEM_REQ_REJECTED", f"binding {record.name} lacks {needed!r} permission", reason=REASON_PERMISSION
      )
    if req.binding_offset + req.length > record.size:
      self.stats.requests_rejected += 1
      raise MemoryServiceError(
        "MEM_REQ_REJECTED",
        f"range [{req.binding_offset}, +{req.length}) exceeds binding size",
        reason=REASON_RANGE,
      )
    seen = self._txn_slices_seen.setdefault(req.txn_id, set())
    key = (req.txn_id, req.slice_id)
    if req.slice_id in seen or key in self._fault_answers:
      self.stats.requests_rejected += 1
      raise MemoryServiceError(
        "MEM_REQ_REJECTED",
        f"duplicate slice txn={req.txn_id} slice={req.slice_id}",
        reason=REASON_DUPLICATE_SLICE,
      )
    if record.pool is not None:
      try:
        record.pool.assert_access(record.handle, needed)  # type: ignore[arg-type]
      except MemoryInvariantError as exc:
        self.stats.requests_rejected += 1
        raise MemoryServiceError("MEM_REQ_REJECTED", str(exc), reason=REASON_PERMISSION) from exc

    pool = self.credits.pool("MEMORY", "T2G")
    pool.reserve_on_send()
    pool.accept_into_receiver()
    pool.consume_and_return()

    transaction: _MemoryTransaction | None = None
    acquired = False
    try:
      if record.pool is not None:
        assert record.handle is not None and self.byte_store is not None
        segments = record.pool.resolve_segments(record.handle, req.binding_offset, req.length)
        view = ResolvedMemoryView(
          handle=record.handle,
          offset_bytes=req.binding_offset,
          size_bytes=req.length,
          permissions=record.permissions,
          address=segments[0].address,
          segments=segments,
        )
        # The reference names one request of ONE Tile link: transaction ids are link-scoped, and
        # two Tiles legitimately read one shared Grid view under the same (txn_id, slice_id).
        transaction = _MemoryTransaction(
          f"native-mem:t{req.tile_id}:{req.txn_id}:{req.slice_id}",
          view if req.mem_op == MEM_OP_READ else None,
          view if req.mem_op == MEM_OP_WRITE else None,
        )
        assert self.reference_acquire is not None and self.reference_release is not None
        self.reference_acquire(transaction, cycle)
        acquired = True
        if req.mem_op == MEM_OP_READ:
          data = self.byte_store.read_view(view)
        else:
          self.byte_store.write_view(view, req.payload)  # type: ignore[arg-type]
          data = None
      else:
        handle = self.hbm.get_handle(req.binding_name)
        assert handle is not None and isinstance(handle.owner, ExternalOwner)
        self.hbm.assert_live(handle)
        if req.mem_op == MEM_OP_READ:
          assert self.byte_store is not None
          data = self.byte_store.read_hbm(record.base + req.binding_offset, req.length)
        else:
          assert self.byte_store is not None
          segments = self.hbm.resolve(handle, req.binding_offset, req.length, "w")
          view = ResolvedMemoryView(
            handle=handle,
            offset_bytes=req.binding_offset,
            size_bytes=req.length,
            permissions=record.permissions,
            address=segments[0].address,
            segments=segments,
          )
          self.byte_store.write_view(view, req.payload)  # type: ignore[arg-type]
          data = None
    except MemoryInvariantError as exc:
      seen.discard(req.slice_id)
      if acquired:
        assert transaction is not None and self.reference_release is not None
        self.reference_release(transaction, cycle)  # nothing was accepted: give the reference back
      self.stats.requests_rejected += 1
      pool.reserve_on_send()
      pool.accept_into_receiver()
      pool.consume_and_return()
      raise MemoryServiceError("MEM_REQ_REJECTED", str(exc), reason=REASON_BYTE_ACCESS) from exc

    seen.add(req.slice_id)
    self.stats.requests_accepted += 1
    if req.mem_op == MEM_OP_READ:
      self.stats.bytes_read += req.length
    else:
      self.stats.bytes_written += req.length
    self._terminal_refs[key] = _TerminalRef(
      txn_id=req.txn_id,
      slice_id=req.slice_id,
      slice_count=req.slice_count,
      binding_name=req.binding_name,
      mem_op=req.mem_op,
      length=req.length,
      transaction=transaction,
    )
    if req.mem_op == MEM_OP_READ:
      visibility = VIS_NONE
    else:
      visibility = VIS_L2 if record.pool is not None else VIS_HBM
    rsp_pool = self.credits.pool("MEMORY", "G2T")
    rsp_pool.reserve_on_send()
    rsp_pool.accept_into_receiver()
    rsp_pool.consume_and_return()
    return MemResponse(
      txn_id=req.txn_id,
      slice_id=req.slice_id,
      binding_generation=record.generation,
      visibility=visibility,
      status=STATUS_OK,
      data=data,
    )

  def fault_answer(self, req: MemRequest, reason: str) -> MemResponse:
    """Answer a rejected request with a FAULT MEM_RSP and owe its FAULTED terminal.

    The request moved no byte and holds no reference. The Tile matches a response on
    (txn_id, slice_id, binding_generation), so the rejected generation is echoed; exactly one
    FAULTED TERMINAL_ACK closes the answer (`terminal_ack`), and its slice is spent for the run.
    """
    del reason  # the caller records why; the wire carries only the status
    key = (req.txn_id, req.slice_id)
    if req.slice_id in self._txn_slices_seen.get(req.txn_id, ()) or key in self._fault_answers:
      raise MemoryServiceError(
        "MEM_REQ_REJECTED",
        f"duplicate slice txn={req.txn_id} slice={req.slice_id}",
        reason=REASON_DUPLICATE_SLICE,
      )
    self._fault_answers[key] = req.slice_count
    self.stats.fault_answers += 1
    return MemResponse(
      txn_id=req.txn_id,
      slice_id=req.slice_id,
      binding_generation=req.binding_generation,
      visibility=VIS_NONE,
      status=STATUS_FAULT,
      data=None,
    )

  # -- terminal path -----------------------------------------------------
  def terminal_ack(
    self, txn_id: int, slice_id: int, slice_count: int, final_state: str, *, cycle: int = 0
  ) -> None:
    """Release one terminal reference; forged/duplicate acks leave the ledger unchanged.

    `cycle` is the Group cycle of the ack: the release cycle of the L2 backing reference.
    """
    if final_state not in ("COMPLETED", "ISOLATED", "FAULTED"):
      raise MemoryServiceError("BAD_FINAL_STATE", final_state)
    key = (txn_id, slice_id)
    ref = self._terminal_refs.get(key)
    if ref is None:
      self._close_fault_answer(key, slice_count, final_state)
      return
    if ref.slice_count != slice_count:
      raise MemoryServiceError(
        "TERMINAL_ACK_SLICE_COUNT", f"txn={txn_id}: {slice_count} != {ref.slice_count}"
      )
    del self._terminal_refs[key]
    self.stats.terminal_acks += 1
    if ref.transaction is not None:
      assert self.reference_release is not None
      self.reference_release(ref.transaction, cycle)

  def _close_fault_answer(self, key: tuple[int, int], slice_count: int, final_state: str) -> None:
    """Consume the FAULTED terminal of a fault answer; anything else releases nothing."""
    owed = self._fault_answers.get(key)
    if owed is None:
      raise MemoryServiceError("TERMINAL_ACK_UNKNOWN", f"txn={key[0]} slice={key[1]}")
    if owed != slice_count:
      raise MemoryServiceError("TERMINAL_ACK_SLICE_COUNT", f"txn={key[0]}: {slice_count} != {owed}")
    if final_state != "FAULTED":
      raise MemoryServiceError(
        "TERMINAL_ACK_STATE", f"txn={key[0]} slice={key[1]}: answered FAULT, terminal {final_state}"
      )
    del self._fault_answers[key]
    self._txn_slices_seen.setdefault(key[0], set()).add(key[1])
    self.stats.fault_terminals += 1

  def forge_credit_return(self, channel: str = "MEMORY", direction: str = "T2G") -> None:
    """Test-only hook: a fabricated credit return must break conservation loudly."""
    self.credits.pool(channel, direction).consume_and_return()

  # -- closure -----------------------------------------------------------
  def outstanding(self) -> bool:
    """True while any accepted reference or owed fault terminal is open."""
    return bool(self._terminal_refs or self._fault_answers)

  def unclosed(self) -> list[str]:
    return sorted(
      [f"txn={ref.txn_id}:slice={ref.slice_id}:{ref.binding_name}" for ref in self._terminal_refs.values()]
      + [f"txn={txn}:slice={slice_id}:fault-answer-owed" for txn, slice_id in self._fault_answers]
    )

  def assert_closed(self) -> None:
    residual = self.unclosed()
    if residual:
      raise MemoryServiceError("TERMINAL_REFS_OUTSTANDING", "; ".join(residual))
    if not self.credits.conserved():
      raise CreditConservationError("memory-service channel credit conservation broken")

  def begin_run(self) -> None:
    """Start a new Group run: closure is required, then the per-run state is forgotten.

    Transaction ids are never reused inside a run (`txn_slices_seen` only grows); a new run is
    the one boundary where a Tile may restart its ids. L2 views belong to one launch, so their
    storage bindings go with the run; HBM binding records stay with their owners.
    """
    self.assert_closed()
    self._txn_slices_seen.clear()
    self._bindings = {name: record for name, record in self._bindings.items() if record.pool is None}

  def ledger_snapshot(self) -> dict[str, Any]:
    """Ledger-only view for before/after rejection assertions (diagnostic counters excluded)."""
    return {
      "bindings": {
        name: {
          "base": b.base,
          "size": b.size,
          "permissions": b.permissions,
          "generation": b.generation,
          "released": b.released,
        }
        for name, b in self._bindings.items()
      },
      "terminal_refs": sorted(self._terminal_refs.keys()),
      "fault_answers": sorted(self._fault_answers.keys()),
      "txn_slices": {txn: sorted(slices) for txn, slices in self._txn_slices_seen.items()},
      "credits": self.credits.snapshot(),
    }

  def snapshot(self) -> dict[str, Any]:
    return {
      "bindings": {
        name: {
          "base": b.base,
          "size": b.size,
          "permissions": b.permissions,
          "generation": b.generation,
          "released": b.released,
          "storage": "l2" if b.pool is not None else "hbm",
        }
        for name, b in self._bindings.items()
      },
      "terminal_refs_outstanding": len(self._terminal_refs),
      "fault_answers_owed": len(self._fault_answers),
      "stats": {
        "requests_accepted": self.stats.requests_accepted,
        "requests_rejected": self.stats.requests_rejected,
        "bytes_read": self.stats.bytes_read,
        "bytes_written": self.stats.bytes_written,
        "terminal_acks": self.stats.terminal_acks,
        "fault_answers": self.stats.fault_answers,
        "fault_terminals": self.stats.fault_terminals,
      },
      "credits": self.credits.snapshot(),
    }
