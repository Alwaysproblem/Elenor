"""Linked operand progress, not DUT completion times.

Legacy streams are defined by direct MOVE edges. R5 uses explicit load windows
and slice cursors; a younger fill may wait on a prior VMERT only if its final
consumer is already in the issued prefix. Hardware enforces the actual handoff.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from .binding_ir import PackageError

if TYPE_CHECKING:
  from collections import Counter
  from collections.abc import Callable

  from .cu_progress import Value

# Full BF16-MAC-TK2 geometry: each side of a group holds 32 K-major rows.
_ROWS = 32
_ROW_BYTES = 16 * 2
_HALF_BYTES = _ROWS * _ROW_BYTES


def operand_stream(policy: dict) -> bool:
  """R5 names its sources. Only R3 gives direct MOVE edges operand semantics."""
  if policy.get("schema") == "cn_cu_setup_policy/v3":
    return any(row["source"] == "preload" for row in policy["chains"])
  if policy.get("schema") != "cn_cu_setup_policy/v2":
    return False
  inputs = {a["event"] for a in policy["actions"] if a.get("direction") == "l2_to_frame"}
  return any(
    not inputs.isdisjoint(policy["events"][a["event"]]["after"])
    for a in policy["actions"]
    if a["kind"] == "chain"
  )


def operand_moves(policy: dict) -> tuple[tuple[int, int], ...]:
  """Resolve a checked R3 stream's chain ordinal to (vs2, vs1) MOVE action indices."""
  if policy.get("schema") == "cn_cu_setup_policy/v3":
    raise PackageError("CU_OPERAND_PROFILE", "chains", "explicit sources do not imply private MOVE pairs")
  actions = policy["actions"]
  phases = {a["event"] for a in actions if a["kind"] == "phase"}
  if len(phases) != 1:
    raise PackageError("CU_OPERAND_PROFILE", "actions", "one phase per operand stream")
  inbound = {a["event"]: i for i, a in enumerate(actions) if a.get("direction") == "l2_to_frame"}
  pairs = []
  for chain in actions:
    if chain["kind"] != "chain":
      continue
    event = chain["event"]
    deps = policy["events"][event]["after"]
    moves = [inbound.pop(e) for e in deps if e in inbound]
    if len(deps) != 3 or phases.isdisjoint(deps) or len(moves) != 2:
      raise PackageError(
        "CU_OPERAND_PROFILE", f"events[{event}].after", "expected phase and two private inputs"
      )
    a, b = sorted(moves, key=lambda i: actions[i]["binding"])
    if actions[a]["binding"] == actions[b]["binding"]:
      raise PackageError("CU_OPERAND_PROFILE", f"events[{event}].after", "A and B need distinct bindings")
    for i in moves:
      move = actions[i]
      if (
        move["carrier"] != "static_index"
        or move["byte_length"] != _HALF_BYTES
        or move["frame_offset"] % _ROW_BYTES
      ):
        raise PackageError("CU_OPERAND_MOVE", f"actions[{i}]", "expected one aligned static BF16 block")
    pairs.append((a, b))
  if inbound:
    raise PackageError("CU_OPERAND_PROFILE", "actions", "unassigned stream input")
  return tuple(pairs)


@dataclass(slots=True, eq=False)
class _Block:
  key: tuple[int, int]  # logical slot, operand group (independent of AM bank)
  moves: tuple[int, int]
  dependencies: list[int]
  k: int = 0


@dataclass(slots=True)
class _Half:
  block: _Block
  side: int
  base: int
  read: int = 0


class OperandProof:
  """Per-Context replay of a single grant; actions and their events need not be co-numbered."""

  def __init__(self, policy: dict, chains: list[int]):
    pairs = operand_moves(policy)
    groups: dict[int, int] = {}
    for i, op in enumerate(policy["operations"]):
      if op["step"] == "mac":
        group = op["operand_group"]
        if groups.setdefault(op["chain"], group) != group:
          raise PackageError("CU_OPERAND_GROUP", f"operations[{i}]", "one group per chain")
    self._blocks: dict[int, _Block] = {}
    self._halves: dict[int, _Half] = {}
    self._unread: set[int] = set()
    self._active: dict[tuple[int, int], _Block] = {}
    for ordinal, action in enumerate(chains):
      chain = policy["actions"][action]
      key = chain["logical_slot"], groups[ordinal]
      deps = policy["events"][chain["event"]]["after"]
      block = self._blocks[action] = _Block(key, pairs[ordinal], deps)
      for side, move in enumerate(block.moves):
        self._halves[move] = _Half(block, side, policy["actions"][move]["frame_offset"])

  def submit(self, action: int, pc: int) -> None:
    half = self._halves[action]
    same_side = 0
    for move in self._unread:
      old = self._halves[move]
      if abs(old.base - half.base) < _HALF_BYTES:
        raise PackageError("CU_OPERAND_REFILL", f"ELF.text+{pc:#x}", "old half still needs a read")
      same_side += old.side == half.side
    # Two ingress records per side, shared across all logical slots of this Context.
    if same_side == 2:
      raise PackageError("CU_OPERAND_CAPACITY", f"ELF.text+{pc:#x}", "third unread half on one side")
    self._unread.add(action)

  def load(self, action: int, start: int, waited: Counter[int], pc: int) -> int:
    half = self._halves[action]
    block = half.block
    if any(not waited[event] for event in block.dependencies):
      raise PackageError("CU_OPERAND_WAIT", f"ELF.text+{pc:#x}", "phase and both inputs must have settled")
    if self._active.setdefault(block.key, block) is not block:
      raise PackageError("CU_OPERAND_GROUP_BUSY", f"ELF.text+{pc:#x}", "previous block still needs a MAC")
    # Memory.get proved the whole load belongs to this MOVE, including after half reuse.
    row, offset = divmod(start - half.base, _ROW_BYTES)
    if offset or half.read & (1 << row):
      raise PackageError("CU_OPERAND_ROW", f"ELF.text+{pc:#x}", "unaligned or repeated K row")
    half.read |= 1 << row
    if half.read == (1 << _ROWS) - 1:
      self._unread.remove(action)
    return row

  def mac(
    self, action: int, vs2: int, vs1: int, vread: Callable[[int, int, int], Value], pc: int
  ) -> None:
    block = self._blocks[action]
    if block.k == _ROWS:
      raise PackageError("CU_OPERAND_COUNT", f"ELF.text+{pc:#x}", "extra TK2 pair")
    for move, base in zip(block.moves, (vs2, vs1), strict=True):
      for offset in (0, 1):
        # Both LMUL2 groups are full even for a masked final N. A matching byte
        # count alone would allow swapped sides, stale rows or a peer's operand.
        source = vread(base + 4 * offset, 16, 16)
        if source.tag != "operand" or source.owner != (move, 1) or source.n != block.k + offset:
          raise PackageError("CU_OPERAND_SOURCE", f"ELF.text+{pc:#x}", "wrong input block, side or K row")
    block.k += 2
    if block.k == _ROWS:
      del self._active[block.key]

  def drain(self, action: int, pc: int) -> None:
    if self._blocks[action].k != _ROWS:
      raise PackageError("CU_OPERAND_COUNT", f"ELF.text+{pc:#x}", "drain before the last TK2 pair")


@dataclass(slots=True)
class _Slice:
  # One live assignment per logical execution slot and group. The physical
  # route is a permutation of the grant, never a program operand.
  record: dict[str, int]
  registers: dict[tuple[int, int], int] = field(default_factory=dict)

  def matches(self, chain: int, incarnation: int, index: int) -> bool:
    return (
      self.record["chain"] == chain
      and self.record["incarnation"] == incarnation
      and self.record["slice_index"] == index
    )


@dataclass(frozen=True, slots=True)
class _Source:
  chain: int
  side: int
  begin: int
  end: int
  base: int
  stride: int
  width: int


class SliceProof:
  """One interpreter instance per Task. A slice is not an output or an AM allocation."""

  def __init__(self, policy: dict, chains: list[int]):
    self._specs = policy["chains"]
    self._actions = [policy["actions"][i] for i in chains]
    self._sources: dict[int, list[_Source]] = {}
    for i, spec in enumerate(self._specs):
      if spec["source"] != "preload":
        continue
      for side, prefix in enumerate(("a", "b")):
        view = policy["views"][spec[f"{prefix}_view"]]
        self._sources.setdefault(spec["phase"], []).append(
          _Source(
            i,
            side,
            spec[f"load_{prefix}_begin"],
            spec[f"load_{prefix}_end"],
            view["offset"] + spec[f"{prefix}_offset"],
            spec[f"{prefix}_stride"],
            2 * spec["n" if side else "m"],
          )
        )
    self._generation = 0
    self._windows: list[_Source] = []
    self._next = [1] * len(chains)
    self._cursor = [0] * len(chains)
    self._groups: dict[tuple[int, int], _Slice] = {}
    self._versions: dict[tuple[int, int], int] = {}
    self.slices: list[dict[str, int]] = []

  def begin(self, phase: int, generation: int) -> None:
    self._generation = generation
    self._windows = self._sources.get(phase, [])
    self._versions.clear()

  def release(self, pc: int) -> None:
    if self._groups:
      raise PackageError("CU_OPERAND_COUNT", f"ELF.text+{pc:#x}", "grant closed with unconsumed input")
    self._windows = []

  def waited(self, chain: int) -> None:
    self._next[chain] += 1
    self._cursor[chain] = 0

  def load(self, start: int, length: int, reg: int, pc: int, seq: int) -> bool:
    """Classify a settled input VLE. The matching PC alone cannot choose a reader."""
    if not self._windows and any(
      src.begin <= pc < src.end for windows in self._sources.values() for src in windows
    ):
      raise PackageError("CU_OPERAND_WAIT", f"ELF.text+{pc:#x}", "no live grant for preload site")
    site = False
    match = None
    for source in self._windows:
      if not source.begin <= pc < source.end:
        continue
      site = True
      k, delta = divmod(start - source.base, source.stride)
      if delta or length != source.width or not 0 <= k < self._specs[source.chain]["k"]:
        continue
      if k < self._cursor[source.chain]:
        continue
      if match is not None:
        raise PackageError("CU_AMBIGUOUS_PRELOAD", f"ELF.text+{pc:#x}", "multiple active destinations")
      match = source, k
    if match is None:
      if site:
        raise PackageError("CU_OPERAND_ROW", f"ELF.text+{pc:#x}", "wrong side, row, width or stale K")
      return False
    source, k = match
    chain = source.chain
    spec, action = self._specs[chain], self._actions[chain]
    width = spec["slice_k"]
    index = k // width
    if index > self._cursor[chain] // width + 1:
      raise PackageError("CU_OPERAND_GROUP_BUSY", f"ELF.text+{pc:#x}", "fill needs a future MAC")
    key = action["logical_slot"], index % 2
    group = self._groups.get(key)
    if group is None:
      generation = self._versions.get(key, 0) + 1
      self._versions[key] = generation
      group = _Slice({
        "phase_generation": self._generation,
        "chain": chain,
        "incarnation": self._next[chain],
        "logical_slot": key[0],
        # The operand block is the static chain ordinal, not the rotating group.
        "block": chain,
        "bank": action["bank"],
        "slice_index": index,
        "operand_group": key[1],
        "group_generation": generation,
        "k_begin": index * width,
        "k_end": min((index + 1) * width, spec["k"]),
        "first_load_seq": seq,
      })
      self._groups[key] = group
      self.slices.append(group.record)
    record = group.record
    if not group.matches(chain, self._next[chain], index):
      raise PackageError("CU_OPERAND_GROUP_BUSY", f"ELF.text+{pc:#x}", "previous group needs a future MAC")
    row = source.side, k
    if row in group.registers:
      raise PackageError("CU_OPERAND_ROW", f"ELF.text+{pc:#x}", "repeated operand row")
    group.registers[row] = reg
    record["last_load_seq"] = seq
    return True

  def mac(
    self, chain: int, incarnation: int, k: int, tk: int, vs2: int, vs1: int, pc: int, seq: int
  ) -> None:
    """Both sides of this step, not the whole slice, must be in the prefix."""
    index = k // self._specs[chain]["slice_k"]
    key = self._actions[chain]["logical_slot"], index % 2
    group = self._groups.get(key)
    if group is None or not group.matches(chain, incarnation, index):
      raise PackageError("CU_OPERAND_SOURCE", f"ELF.text+{pc:#x}", "unloaded or foreign operand group")
    record = group.record
    if k != self._cursor[chain] or k + tk > record["k_end"]:
      raise PackageError("CU_OPERAND_COUNT", f"ELF.text+{pc:#x}", "MAC skips or crosses a slice boundary")
    for side, base in enumerate((vs2, vs1)):
      for offset in range(tk):
        if group.registers.get((side, k + offset)) != base + 4 * offset:
          raise PackageError("CU_OPERAND_SOURCE", f"ELF.text+{pc:#x}", "wrong chain, side, register or K")
    record.setdefault("first_mac_seq", seq)
    record["last_mac_seq"] = seq
    self._cursor[chain] = k + tk
    if k + tk == record["k_end"]:
      # A subsequent load may now stall for this step's own VMERT. The proof
      # does not grant physical reuse at issue, nor require WAIT on the AM.
      del self._groups[key]
