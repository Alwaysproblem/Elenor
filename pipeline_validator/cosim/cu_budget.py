"""T006 Task capacity, not a physical VME lease or a second execution model."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from functools import cache

import yaml

from ..package.binding_ir import REPO, H, PackageError, canonical
from ..package.cu_frame import quad_execution
from ..package.cu_policy_contract import QUAD_TARGET, TARGETS
from ..runtime.program_table import ProgramIdentity


@dataclass(frozen=True, slots=True)
class CuTaskBudget:
  """Immutable charge for one bound program. Its holder is the live W1 ticket."""

  identity: ProgramIdentity
  program_epoch: int
  pairs: int
  terminal_records: int
  am_payload_bytes: int

  def after_last_use(self, capacity: CuCapacity) -> CuTaskBudget:
    """Return the residual RVV-tail budget after MATRIX_LAST_USE releases matrix pairs & chain credits.

    Keeps the holder's base Context terminals (`capacity.terminals_per_context`, i.e. 4) and
    leaves `ticket.cu_budget` non-None so final retirement (`_drop`) still closes `releases` once.
    """
    return CuTaskBudget(
      identity=self.identity,
      program_epoch=self.program_epoch,
      pairs=0,
      terminal_records=capacity.terminals_per_context,
      am_payload_bytes=0,
    )


@dataclass(frozen=True, slots=True)
class CuCapacity:
  target_sha256: bytes
  context_count: int
  pair_capacity: int
  task_limit: int
  banks_per_pair: int
  am_payload_bytes_per_pair: int
  terminals_per_context: int
  terminal_capacity: int

  @staticmethod
  def for_target(digest: bytes) -> CuCapacity:
    """Resolve the projection's capability digest against the T002-approved targets only."""
    for name in sorted(TARGETS):
      capacity = _approved_capacity(name)
      if capacity.target_sha256 == digest:
        return capacity
    raise ValueError("CU_EXEC_TARGET: unknown capability digest")

  def charges(self, pairs: int) -> tuple[int, int]:
    """Records and AM bytes one holder owes: one chain terminal per bank, plus the Context's own."""
    return (
      self.terminals_per_context + pairs * self.banks_per_pair,
      pairs * self.am_payload_bytes_per_pair,
    )

  def budget(self, identity: ProgramIdentity, epoch: int, pairs: int) -> CuTaskBudget:
    if type(pairs) is not int or not 0 <= pairs <= self.task_limit:
      raise ValueError(f"CU_TASK_LIMIT: task_pairs={pairs}, limit={self.task_limit}")
    terminals, payload = self.charges(pairs)
    return CuTaskBudget(identity, epoch, pairs, terminals, payload)

  def fits(self, budget: CuTaskBudget, used_pairs: int, used_terminals: int) -> bool:
    return (
      used_pairs + budget.pairs <= self.pair_capacity
      and used_terminals + budget.terminal_records <= self.terminal_capacity
    )


@cache
def _approved_capacity(name: str) -> CuCapacity:
  # Never depend on a raw scenario or the target generator's development inputs.
  path = H / f"configs/{name}.yaml"
  raw = path.read_bytes()
  try:
    if name == QUAD_TARGET:
      quad_execution()
    else:
      freeze = json.loads((H / "protocol/CU_PROTOCOL_FREEZE.v3.json").read_bytes())
      members = freeze["candidate"]["members"]
      if hashlib.sha256(raw).hexdigest() != members.get(str(path.relative_to(REPO))):
        raise ValueError(f"CU_EXEC_TARGET: {name} differs from the approved configuration")
  except (PackageError, KeyError, TypeError) as exc:
    # for_target promises ValueError; admission maps only that to a typed refusal.
    raise ValueError(f"CU_EXEC_TARGET: {name}: {exc}") from exc
  target = yaml.safe_load(raw)
  caps = target["capabilities"]
  am = caps["am_banks_and_bytes_per_instance"]
  events = caps["action_and_event_budgets"]
  # Each Context gets its declared move credits, one phase and one Task terminal, even
  # for vector-only work. Neither a move response nor END returns this W1 reservation.
  per_context = sum(events["moves_per_context"].values()) + 1 + 1
  return CuCapacity(
    target_sha256=hashlib.sha256(canonical(caps)).digest(),
    context_count=caps["context_count"],
    pair_capacity=caps["physical_instance_count"],
    task_limit=caps["task_limit"],
    banks_per_pair=am["banks"],
    am_payload_bytes_per_pair=am["banks"] * am["payload_bytes_per_bank"],
    terminals_per_context=per_context,
    terminal_capacity=events["terminal_capacity"],
  )
