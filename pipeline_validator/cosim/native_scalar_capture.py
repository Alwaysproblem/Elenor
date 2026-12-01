"""Read-only observations for C041. Admission, not the observed instruction PC, binds each owner."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from typing import Any

from ..execution_ir import ExecDispatchRequest, ExecGroupActionOp, ExecTileGroupTask, launch_descriptors
from ..memory.allocator import MemoryInvariantError
from ..memory.byte_store import ByteStore
from ..memory.transfer import ResolvedMemoryView
from ..tile_group import TileGroup
from .native_scalar_plan import NativeCase, Owner
from .program_prepare import PreparedPrograms, ProgramRelease
from .run import CosimInputError


def register_case_launches(
  group: TileGroup,
  entry: ExecTileGroupTask,
  case: NativeCase,
  release: ProgramRelease,
  images: PreparedPrograms,
) -> dict[int, Owner]:
  """Relocate formal descriptor handles to this role's actuals; no other field is patchable here."""
  identities = images.attach(group.program_table, 0)
  dispatches: dict[int, Owner] = {}
  for action in entry.actions:
    if action.op != ExecGroupActionOp.DISPATCH_ROLE:
      continue
    request = action.args[0]
    if not isinstance(request, ExecDispatchRequest):
      raise CosimInputError(f"{case.name}: invalid dispatch request")
    role = entry.role_bindings[request.role_id]
    ctx = role.context_id
    if ctx is None and len(case.owners) == 1 and case.owners[0].ctx_slot == 0:
      ctx = 0
    candidates = [
      o for o in case.owners if o.ctx_slot == ctx and o.dispatch_ordinal in (None, request.dispatch_ordinal)
    ]
    if len(candidates) != 1 or request.dispatch_ordinal in dispatches:
      raise CosimInputError(f"{case.name}: ambiguous native owner for dispatch {request.dispatch_ordinal}")
    owner = candidates[0]
    (kernel,) = release.packages[owner.slot].view["binding_manifest"]["kernels"]
    formal_names = [view["handle"] for side in ("ins", "outs") for view in kernel[side]]
    if len(formal_names) != len(role.actuals) or len(set(formal_names)) != len(formal_names):
      raise CosimInputError(f"{case.name}: package and role disagree on L2 parameters")
    relocations = dict(zip(formal_names, role.actuals, strict=True))
    descriptors = tuple({**d, "handle": relocations[d["handle"]]} for d in kernel["launch_descriptors"])
    if descriptors != tuple(launch_descriptors(role)):
      raise CosimInputError(f"{case.name}: sealed launch descriptors do not match role {role.role_id}")
    group.admission.register_launch(
      entry.binding_id, role_id=role.role_id, identity=identities[owner.slot], descriptors=descriptors
    )
    dispatches[request.dispatch_ordinal] = owner
  if len(dispatches) != len(case.owners) or set(dispatches.values()) != set(case.owners):
    raise CosimInputError(f"{case.name}: not every declared owner has exactly one compiled dispatch")
  return dispatches


@dataclass
class AcceptedOwner:
  owner: Owner
  tile: int
  ctx_generation: int
  arena_alloc_gen: int
  task_key: dict[str, int]
  first_seen_cycle: int
  last_seen_cycle: int
  # Last successfully read bytes of each actual L2 view, before early release or reclamation.
  # L2 is banked. `address` is its manifest alias for the flat reference environment;
  # segments, binding generation and Task identity identify the actual observed storage.
  memory: dict[str, dict[str, Any]] = field(default_factory=dict)


@dataclass
class _PendingAccepted:
  """A FINAL-ACCEPTED owner whose authoritative Arena report is still on EVENT.

  CTRL acceptance and the EVENT ``RESOURCE_UPDATE`` are independent channels; the HOLD
  report is provisional (arena 0/None) and only the post-FINAL report carries a nonzero
  generation. The owner is therefore latched at its true CTRL cycle and joined when its
  own ticket's generation-matching report arrives. A replacement ticket for the same
  key, a disappearing owner, or a report still absent at the window end can never
  satisfy the join.
  """

  owner: Owner
  tile: int
  txn_id: int
  ctx_generation: int
  task_key: dict[str, int]
  bind_descs: tuple[dict[str, int], ...]
  first_seen_cycle: int
  last_seen_cycle: int
  memory: dict[str, dict[str, Any]] = field(default_factory=dict)


class AcceptedOwners:
  def __init__(self, dispatches: dict[int, Owner], store: ByteStore) -> None:
    self.dispatches = dispatches
    self.store = store
    self.records: dict[tuple[int, int, int], AcceptedOwner] = {}
    self.pending: dict[tuple[int, int, int], _PendingAccepted] = {}
    self.max_simultaneous = 0

  def _observe_memory(
    self,
    ticket: Any,
    owner: Owner,
    cycle: int,
    into: dict[str, dict[str, Any]],
    l2_sram: Any,
  ) -> None:
    for desc in ticket.bind_descs:
      handle = ticket.memory_bindings[desc["binding_id"]]
      offset, length = desc["binding_offset"], desc["bytes"]
      mem = owner.input if desc["dir_in"] else owner.output
      try:
        segs = l2_sram.resolve_segments(handle, offset, length)
        payload = self.store.read_view(
          ResolvedMemoryView(
            handle=handle,
            offset_bytes=offset,
            size_bytes=length,
            permissions=l2_sram.permissions(handle),
            address=segs[0].address,
            segments=segs,
          )
        )
      except MemoryInvariantError:
        # The output is uninitialised before its first real write. A view can also be gone
        # after early input release. Neither case is data; missing evidence fails grading.
        continue
      into[mem.binding] = {
        "kind": "l2",
        "address": mem.base_iova,
        "length": length,
        "hex": payload.hex(),
        "sha256": hashlib.sha256(payload).hexdigest(),
        "sampled_cycle": cycle,
        "binding_id": desc["binding_id"],
        "binding_generation": desc["binding_generation"],
        "allocation_id": handle.allocation_id,
        "offset": offset,
        "segments": [{"bank": s.bank_id, "address": s.address, "length": s.size_bytes} for s in segs],
      }

  def sample(self, cycle: int, group: TileGroup) -> None:
    live: dict[tuple[int, int, int], Any] = {}
    active = 0
    for ticket in group.admission.tickets.values():
      if not ticket.accepted:
        continue
      active += 1
      ctx, gen = ticket.ctx_slot, ticket.ctx_generation
      key = (ticket.tile_id, ctx, gen)
      live[key] = ticket
      owner = self.dispatches[ticket.key.dispatch_ordinal]
      if owner.ctx_slot != ctx:
        raise MemoryInvariantError("C041: accepted task on wrong Context slot")
      if ticket.bind_descs is None:
        raise MemoryInvariantError("C041: accepted task missing binding metadata")
      task_key = dict(ticket.key.to_wire_fields())
      bind_descs = tuple(dict(desc) for desc in ticket.bind_descs)
      arena = ticket.arena_alloc_gen
      if arena is None or arena == 0:
        # The HOLD report is provisional; only a nonzero post-FINAL report is authority.
        if key in self.records:
          raise MemoryInvariantError("C041: accepted task lost its Arena generation after observation")
        pending = self.pending.get(key)
        if pending is None:
          pending = self.pending[key] = _PendingAccepted(
            owner, ticket.tile_id, ticket.txn_id, gen, task_key, bind_descs, cycle, cycle
          )
        else:
          if (
            pending.owner,
            pending.tile,
            pending.txn_id,
            pending.ctx_generation,
            pending.task_key,
            pending.bind_descs,
          ) != (owner, ticket.tile_id, ticket.txn_id, gen, task_key, bind_descs):
            raise MemoryInvariantError(
              "C041: conflicting accepted owner while its Arena report is pending"
            )
          pending.last_seen_cycle = cycle
        self._observe_memory(ticket, owner, cycle, pending.memory, group.l2_sram)
        continue
      if type(arena) is not int or arena < 0:
        raise MemoryInvariantError("C041: malformed Arena generation on an accepted task")
      observed = self.records.get(key)
      if observed is None:
        pending = self.pending.pop(key, None)
        first = cycle
        memory: dict[str, dict[str, Any]] = {}
        if pending is not None:
          if (
            pending.owner,
            pending.tile,
            pending.txn_id,
            pending.ctx_generation,
            pending.task_key,
            pending.bind_descs,
          ) != (owner, ticket.tile_id, ticket.txn_id, gen, task_key, bind_descs):
            raise MemoryInvariantError(
              "C041: conflicting accepted owner at the Arena report join"
            )
          first = pending.first_seen_cycle
          memory = pending.memory
        observed = self.records[key] = AcceptedOwner(
          owner, ticket.tile_id, gen, arena, task_key, first, cycle, memory=memory
        )
      elif (
        observed.owner,
        observed.ctx_generation,
        observed.task_key,
        observed.arena_alloc_gen,
      ) != (owner, gen, task_key, arena):
        raise MemoryInvariantError("C041: conflicting accepted owner for a live Context generation")
      observed.last_seen_cycle = cycle
      self._observe_memory(ticket, owner, cycle, observed.memory, group.l2_sram)
    self.max_simultaneous = max(active, self.max_simultaneous)
    for key in self.pending:
      if key not in live:
        raise MemoryInvariantError(
          f"C041: accepted task {key} reclaimed before its EVENT Arena report"
        )

  def finish(self) -> None:
    """The window ended: every accepted owner must have joined its own Arena report."""
    if self.pending:
      labels = ", ".join(
        f"tile{tile}_ctx{ctx}_gen{gen}" for tile, ctx, gen in sorted(self.pending)
      )
      raise MemoryInvariantError(
        f"C041: accepted task missing the EVENT Arena report at window end: {labels}"
      )
