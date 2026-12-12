"""R3 operand streams: prove producer and consumer order, not DUT completion times.

The last linked VLE and TK2 are separate progress anchors. A younger MOVE or
fill can stall on the actual old read or consumer only if that instruction is
already in the prefix. The ingress and operand store enforce the physical waits.
"""

from __future__ import annotations

from dataclasses import dataclass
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
  """Only R3 gives direct MOVE edges operand semantics; v1 allows redundant edges."""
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
