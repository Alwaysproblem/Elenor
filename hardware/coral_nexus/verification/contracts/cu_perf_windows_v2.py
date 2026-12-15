"""CU-08 oneTile windows over independently joined, single-session DUT edge evidence.

The reviewer supplies the registered task/output roster separately from actual TASK_COMMIT
headers, PROGRAM references and successful L2 MEM_REQ/MEM_RSP joins. No Group-cycle conversion,
aggregate residency counters or runner-provided endpoints enter the calculation.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from itertools import pairwise
from types import MappingProxyType

from hardware.coral_nexus.verification.contracts.cu_perf_observation_v1 import ObservationError


@dataclass(frozen=True, slots=True)
class Owner:
  """Tile 0. Session identifies the run and live DUT handle, not merely a process or a library."""

  session: str
  # Wire order: launch_generation, root_launch_generation, dispatch_ordinal, task_id, context_handle.
  task_key: tuple[int, int, int, int, int]
  ctx_slot: int
  ctx_generation: int


@dataclass(frozen=True, slots=True)
class Program:
  program_id: int
  version: int
  package_hash: bytes
  slot: int  # PROGRAM_INSTALL slot address, not the storage bitmap index
  epoch: int


@dataclass(frozen=True, slots=True)
class Install:
  session: str
  program: Program
  start: int
  ready: int  # Accepted PROGRAM_READY after verified install, not merely queued.
  local_handle: int
  invalidated: int | None = None  # INVALIDATE_ACK releases this slot for a different image.


@dataclass(frozen=True, slots=True)
class Admission:
  owner: Owner
  program: Program
  queued: int
  edge: int  # First accepted beat of TASK_COMMIT, before BIND and program acquisition.
  acquire: int
  kind: str  # install (started a miss), shared (pending), hit (resident)
  local_handle: int


@dataclass(frozen=True, slots=True)
class Binding:
  owner: Owner
  binding_id: int  # Local to the Task.
  generation: int
  backing_id: str  # Actual pinned L2 storage, not a symbolic output name.


@dataclass(frozen=True, slots=True)
class Output:
  """One required contiguous block in registration order. Intermediate C is not final Y."""

  block: int
  binding: Binding
  offset: int
  size: int
  final: bool = True


@dataclass(frozen=True, slots=True)
class Ack:
  binding: Binding
  txn_id: int
  slice_id: int
  offset: int
  size: int
  edge: int


@dataclass(frozen=True, slots=True)
class BlockStart:
  block: int
  owner: Owner
  edge: int


@dataclass(frozen=True, slots=True)
class Steady:
  startup: int  # Predeclared numbers of whole final-output blocks to exclude at either end.
  drain: int
  starts: tuple[BlockStart, ...]  # Actual start events, including the excluded blocks.


@dataclass(frozen=True, slots=True)
class Span:
  first: int
  last: int

  @property
  def edges(self) -> int:
    return self.last - self.first + 1


@dataclass(frozen=True, slots=True)
class Windows:
  batch: Span
  tasks: Mapping[Owner, Span]
  queue: Mapping[Owner, int]
  steady: Span | None
  blocks: Mapping[int, Span]
  interior: tuple[int, ...]


def _uint(field: str, *values: int) -> None:
  if any(type(v) is not int or not 0 <= v < 1 << 64 for v in values):
    raise ObservationError("input_error", f"invalid unsigned {field}")


def _edges(*values: int) -> None:
  for v in values:
    if v is None:
      raise ObservationError("INCOMPLETE", "missing DUT edge")
    if type(v) is not int or v < 0:
      raise ObservationError("input_error", "invalid DUT edge")
    if v >= 1 << 32:
      raise ObservationError("INCOMPLETE", "DUT edge overflow")


def _rows(rows: tuple, cls: type) -> None:
  if rows is None:
    raise ObservationError("INCOMPLETE", f"missing {cls.__name__} evidence")
  if type(rows) is not tuple or any(type(row) is not cls for row in rows):
    raise ObservationError("input_error", f"invalid {cls.__name__} rows")


def _owner(owner: Owner) -> None:
  if (
    type(owner) is not Owner
    or type(owner.session) is not str
    or not owner.session
    or type(owner.task_key) is not tuple
    or len(owner.task_key) != 5
  ):
    raise ObservationError("input_error", "invalid session or TaskKey")
  _uint("owner", *owner.task_key, owner.ctx_slot, owner.ctx_generation)
  if owner.ctx_slot >= 2 or owner.ctx_generation >= 1 << 16:
    raise ObservationError("input_error", "invalid C2 context identity")


def _program(program: Program) -> None:
  if (
    type(program) is not Program
    or type(program.package_hash) is not bytes
    or len(program.package_hash) != 32
  ):
    raise ObservationError("input_error", "invalid program or package hash")
  _uint("program identity", program.program_id, program.version, program.slot, program.epoch)
  if not program.program_id or not program.version:
    raise ObservationError("input_error", "invalid program id or version")


def _roster(expected: tuple[tuple[Owner, Program], ...]) -> dict[Owner, Program]:
  _rows(expected, tuple)
  if not expected or any(len(pair) != 2 for pair in expected):
    raise ObservationError("input_error", "missing or malformed registered task roster")
  for owner, program in expected:
    _owner(owner)
    _program(program)
  if (
    len({o.session for o, _ in expected}) != 1
    or len({o.task_key for o, _ in expected}) != len(expected)
    or len({(o.ctx_slot, o.ctx_generation) for o, _ in expected}) != len(expected)
  ):
    raise ObservationError("input_error", "mixed session or duplicate TaskKey/context generation")
  programs = {p for _, p in expected}
  if len({(p.program_id, p.version) for p in programs}) != len(programs):
    raise ObservationError("input_error", "conflicting program identity, slot or epoch")
  return dict(expected)


def _residency(
  mode: str, roster: dict[Owner, Program], admissions: tuple[Admission, ...], installs: tuple[Install, ...]
) -> tuple[dict[Owner, Admission], dict[Program, Install]]:
  if type(mode) is not str or mode not in ("cold", "warm"):
    raise ObservationError("input_error", "unknown residency policy")
  session = next(iter(roster)).session
  programs = set(roster.values())
  resident: dict[Program, Install] = {}
  _rows(installs, Install)
  for row in installs:
    _program(row.program)
    _edges(row.start, row.ready)
    _uint("PROGRAM_READY handle", row.local_handle)
    if type(row.session) is not str or row.session != session or row.program not in programs:
      raise ObservationError("input_error", "foreign session or unregistered program install/slot/epoch")
    if row.program in resident or row.start >= row.ready:
      raise ObservationError("FAIL", "duplicate or misordered program installation")
    if row.invalidated is not None:
      _edges(row.invalidated)
      if row.invalidated <= row.ready:
        raise ObservationError("FAIL", "program invalidated before ready")
    resident[row.program] = row
  if resident.keys() != programs:
    raise ObservationError("INCOMPLETE", "missing PROGRAM_INSTALL/READY evidence")
  slots: dict[int, Install] = {}
  for image in sorted(installs, key=lambda i: i.start):
    prev = slots.get(image.program.slot)
    if prev is not None:
      if mode == "warm":
        raise ObservationError("FAIL", "warm programs cannot share a resident slot")
      if prev.invalidated is None:
        raise ObservationError("INCOMPLETE", "slot reuse without INVALIDATE_ACK evidence")
      if prev.invalidated >= image.start:
        raise ObservationError("FAIL", "slot replaced before invalidation")
    slots[image.program.slot] = image

  admitted: dict[Owner, Admission] = {}
  starters: dict[Program, int] = {}
  _rows(admissions, Admission)
  for task in admissions:
    _owner(task.owner)
    _program(task.program)
    _edges(task.queued, task.edge, task.acquire)
    _uint("referenced handle", task.local_handle)
    if roster.get(task.owner) != task.program or resident[task.program].local_handle != task.local_handle:
      raise ObservationError("input_error", "wrong admitted owner, program, slot, epoch or local handle")
    if type(task.kind) is not str or task.kind not in ("install", "shared", "hit"):
      raise ObservationError("input_error", "unknown program acquisition kind")
    if task.owner in admitted or not task.queued <= task.edge <= task.acquire:
      raise ObservationError("FAIL", "duplicate admission or invalid queue/admission/acquisition order")
    admitted[task.owner] = task
    if task.kind == "install":
      if task.program in starters or task.acquire > resident[task.program].start:
        raise ObservationError("FAIL", "duplicate or late cold acquisition")
      starters[task.program] = task.acquire
  if admitted.keys() != roster.keys():
    raise ObservationError("INCOMPLETE", "missing TASK_COMMIT admission")
  if mode == "warm":
    first = min(t.edge for t in admissions)
    if any(t.kind != "hit" for t in admissions) or any(i.ready >= first for i in installs):
      raise ObservationError("FAIL", "warm run requires every program primed before first admission")
  elif starters.keys() != programs:
    raise ObservationError("FAIL", "cold run requires a measured initial miss for every program")
  for task in admissions:
    ready = resident[task.program].ready
    if task.kind == "hit" and task.acquire <= ready:
      raise ObservationError("FAIL", "hit before completed installation")
    if task.kind == "shared" and not starters[task.program] <= task.acquire < ready:
      raise ObservationError("FAIL", "shared acquisition outside pending install")
  return admitted, resident


def _extent(row: Output | Ack) -> None:
  b = row.binding
  if type(b) is not Binding or type(b.backing_id) is not str or not b.backing_id:
    raise ObservationError("input_error", "invalid L2 binding or backing identity")
  _owner(b.owner)
  _uint("binding or byte extent", b.binding_id, b.generation, row.offset, row.size)
  if not row.size or row.offset + row.size > 1 << 64:
    raise ObservationError("input_error", "empty or overflowing output extent")


def _visibility(
  outputs: tuple[Output, ...], acks: tuple[Ack, ...], admitted: dict[Owner, Admission]
) -> dict[int, Span]:
  """Sweep half-open ranges, not individual bytes. An ACK may straddle adjacent blocks."""
  _rows(outputs, Output)
  required: dict[Binding, list[Output]] = {}
  ids: set[int] = set()
  for out in outputs:
    _extent(out)
    _uint("block id", out.block)
    if type(out.final) is not bool or out.binding.owner not in admitted or out.block in ids:
      raise ObservationError("input_error", "invalid output role, owner or duplicate block id")
    ids.add(out.block)
    required.setdefault(out.binding, []).append(out)
  if {b.owner for b in required} != admitted.keys() or not any(o.final for o in outputs):
    raise ObservationError("input_error", "every task needs output coverage and the batch needs final Y")
  locals_seen = {(b.owner, b.binding_id) for b in required}
  if len({b.backing_id for b in required}) != len(required) or len(locals_seen) != len(required):
    raise ObservationError("FAIL", "aliased output backing or conflicting local binding")

  _rows(acks, Ack)
  seen: set[tuple[int, int]] = set()
  writes: dict[Binding, list[Ack]] = {}
  for ack in acks:
    _extent(ack)
    _uint("write transaction/slice", ack.txn_id, ack.slice_id)
    _edges(ack.edge)
    if ack.binding not in required:
      raise ObservationError("input_error", "write ACK owner, binding, backing or generation mismatch")
    key = ack.txn_id, ack.slice_id  # Link-scoped, not per Context.
    if key in seen or ack.edge <= admitted[ack.binding.owner].acquire:
      raise ObservationError("FAIL", "duplicate write ACK or ACK before program acquisition")
    seen.add(key)
    writes.setdefault(ack.binding, []).append(ack)

  visible: dict[int, Span] = {}
  for binding, blocks in required.items():
    blocks.sort(key=lambda o: o.offset)
    if any(a.offset + a.size > b.offset for a, b in pairwise(blocks)):
      raise ObservationError("FAIL", "aliased required output bytes")
    i = 0
    cursor = blocks[0].offset
    if binding not in writes:
      raise ObservationError("INCOMPLETE", "missing output binding write ACKs")
    writes[binding].sort(key=lambda a: a.offset)
    for ack in writes[binding]:
      pos, stop = ack.offset, ack.offset + ack.size
      while pos < stop:
        if i == len(blocks) or pos < cursor:
          raise ObservationError("FAIL", "overlapping or out-of-range write ACK bytes")
        if pos > cursor:
          raise ObservationError("INCOMPLETE", "gap in required write ACK byte coverage")
        block = blocks[i]
        prev = visible.get(block.block)
        if prev is None:
          visible[block.block] = Span(ack.edge, ack.edge)
        else:
          visible[block.block] = Span(min(prev.first, ack.edge), max(prev.last, ack.edge))
        end = block.offset + block.size
        pos = cursor = min(stop, end)
        if pos == end:
          i += 1
          if i < len(blocks):
            cursor = blocks[i].offset
    if i != len(blocks):
      raise ObservationError("INCOMPLETE", "missing required write ACK bytes")
  return visible


def _steady(
  plan: Steady,
  outputs: tuple[Output, ...],
  admitted: dict[Owner, Admission],
  resident: dict[Program, Install],
  visible: dict[int, Span],
) -> tuple[Span, dict[int, Span], tuple[int, ...]]:
  if type(plan) is not Steady:
    raise ObservationError("input_error", "invalid steady policy")
  _uint("steady exclusions", plan.startup, plan.drain)
  owners = {out.block: out.binding.owner for out in outputs if out.final}
  if not plan.startup or not plan.drain or plan.startup + plan.drain >= len(owners):
    raise ObservationError("input_error", "steady needs startup, complete interior and drain blocks")
  _rows(plan.starts, BlockStart)
  blocks: dict[int, Span] = {}
  for start in plan.starts:
    _owner(start.owner)
    _uint("block id", start.block)
    _edges(start.edge)
    if owners.get(start.block) != start.owner:
      raise ObservationError("input_error", "block start owner differs from registration")
    task = admitted[start.owner]
    authorized_after = max(task.acquire, resident[task.program].ready)
    if start.block in blocks or not authorized_after < start.edge <= visible[start.block].first:
      raise ObservationError("FAIL", "duplicate or misordered block start")
    blocks[start.block] = Span(start.edge, visible[start.block].last)
  if blocks.keys() != owners.keys():
    raise ObservationError("INCOMPLETE", "missing complete-block start evidence")
  interior = tuple(owners)[plan.startup : -plan.drain]
  first = min(blocks[b].first for b in interior)
  last = max(blocks[b].last for b in interior)
  if any(admitted[owners[b]].kind != "hit" for b in interior) or any(
    i.start <= last and i.ready >= first for i in resident.values()
  ):
    raise ObservationError("FAIL", "cold installation or nonresident owner in steady window")
  return Span(first, last), blocks, interior


def derive_windows(
  mode: str,
  expected: tuple[tuple[Owner, Program], ...],
  outputs: tuple[Output, ...],
  admissions: tuple[Admission, ...],
  installs: tuple[Install, ...],
  acks: tuple[Ack, ...],
  steady: Steady | None = None,
) -> Windows:
  """Compute closed spans; queue is the separate half-open interval [queued, admitted)."""
  admitted, resident = _residency(mode, _roster(expected), admissions, installs)
  visible = _visibility(outputs, acks, admitted)
  ends: dict[Owner, int] = {}
  for out in outputs:
    owner = out.binding.owner
    span = visible[out.block]
    if span.first <= resident[admitted[owner].program].ready:
      raise ObservationError("FAIL", "output ACK before PROGRAM_READY")
    ends[owner] = max(ends.get(owner, span.last), span.last)
  tasks = MappingProxyType({o: Span(t.edge, ends[o]) for o, t in admitted.items()})
  queue = MappingProxyType({o: t.edge - t.queued for o, t in admitted.items()})
  last = max(visible[out.block].last for out in outputs if out.final)
  if max(ends.values()) > last:
    raise ObservationError("FAIL", "intermediate output after final Y visibility")
  batch = Span(min(t.edge for t in admissions), last)
  occupied: dict[int, int] = {}
  for task in sorted(admissions, key=lambda t: t.edge):
    ctx = task.owner.ctx_slot
    if ctx in occupied and occupied[ctx] >= task.edge:
      raise ObservationError("FAIL", "overlapping generations in one context slot")
    occupied[ctx] = ends[task.owner]
    invalidated = resident[task.program].invalidated
    if invalidated is not None and invalidated <= (last if mode == "warm" else ends[task.owner]):
      raise ObservationError("FAIL", "program evicted during measured use")
  if steady is None:
    return Windows(batch, tasks, queue, None, MappingProxyType({}), ())
  window, blocks, interior = _steady(steady, outputs, admitted, resident, visible)
  return Windows(batch, tasks, queue, window, MappingProxyType(blocks), interior)
