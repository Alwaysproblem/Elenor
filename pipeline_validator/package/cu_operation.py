"""Trace consumer for cn_cu_operation/v2, not a launcher or a source of grants.

One selector observes one Context's granted phase. Feed the checked bytes from
validate_operation_policy, actual W3 opens/releases, and W2 instructions in order.
PCs are byte offsets from linked text. The caller owns readiness and settlement;
only an E2 receipt identifies a parent for downstream uops, flags and returns.
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import cache
from typing import Any, Literal

from ..cosim.tile_port import ContextKey, TaskKey
from .binding_ir import PackageError, parse_strict
from .cu_policy_contract import OPERATION_SCHEMA, _policy_target, operation_targets
from .vme_policy import MAX_TILES

_PREDECESSORS = {"seed": ("open",), "mac": ("seed", "mac"), "drain": ("mac", "drain")}


@cache
def _capabilities(digest: str) -> dict[str, Any]:
  for name in operation_targets():
    target = _policy_target(name)
    if digest == target["capabilities_sha256"]:
      caps: dict[str, Any] = target["capabilities"]
      return caps
  raise PackageError("CU_OPERATION_TARGET", "target_sha256")


def _u64(value: int, field: str) -> None:
  if type(value) is not int or not 0 <= value < 1 << 64:
    raise PackageError("CU_OPERATION_RANGE", field)


@dataclass(frozen=True, slots=True)
class PhaseGrant:
  task_key: TaskKey
  context: ContextKey
  program_epoch: int
  phase_generation: int
  instances: tuple[int, ...]  # W3 grant, indexed by logical slot; never from the program

  def __post_init__(self) -> None:
    for fields in (self.task_key.to_wire_fields(), self.context.to_wire_fields()):
      for name, value in fields.items():
        _u64(value, name)
    if self.task_key.launch_generation != self.task_key.root_launch_generation:
      raise PackageError("CU_OPERATION_OWNER", "root_launch_generation")
    _u64(self.program_epoch, "program_epoch")
    _u64(self.phase_generation, "phase_generation")
    if not isinstance(self.instances, tuple):
      raise PackageError("CU_OPERATION_GRANT", "instances")
    for instance in self.instances:
      _u64(instance, "instance")


@dataclass(frozen=True, slots=True)
class ChainBinding:
  grant: PhaseGrant
  chain: int
  incarnation: int
  logical_slot: int
  bank: int
  instance: int  # route observed at chain open, checked against the grant

  def __post_init__(self) -> None:
    for name in ("chain", "incarnation", "logical_slot", "bank", "instance"):
      _u64(getattr(self, name), name)


@dataclass(frozen=True, slots=True)
class MatrixParent:
  binding: ChainBinding
  op_seq: int
  pc: int
  step: str  # decoded seed, mac or drain; any other instruction cannot consume
  mode: str
  mt: int
  drain_row: int | None = None


@dataclass(frozen=True, slots=True)
class AcceptedParent:
  parent: MatrixParent
  operation: int
  operand_group: int


@dataclass(slots=True)
class _Chain:
  binding: ChainBinding
  last: str = "open"
  mt: int | None = None
  drained: int = 0


@dataclass(slots=True)
class _Selection:
  binding: ChainBinding
  operation: int
  parent_pc: int
  held: MatrixParent | None = None


class OperationSelector:
  def __init__(self, checked_policy: bytes, grant: PhaseGrant) -> None:
    policy = parse_strict(checked_policy.decode())
    if policy["schema"] != OPERATION_SCHEMA:
      raise PackageError("CU_OPERATION_VERSION", "schema")
    caps = _capabilities(policy["target_sha256"])
    routes = grant.instances
    if (
      grant.context.tile_id >= caps["tile_count"]
      or grant.context.ctx_slot >= caps["context_count"]
      or not 1 <= len(routes) <= min(policy["task_pairs"], caps["task_limit"])
      or len(set(routes)) != len(routes)
      or any(i >= caps["physical_instance_count"] for i in routes)
      or not any(a["kind"] == "phase" and a["instances"] == len(routes) for a in policy["actions"])
    ):
      raise PackageError("CU_OPERATION_GRANT", "phase")
    self._grant = grant
    self._operations = policy["operations"]
    self._actions = [a for a in policy["actions"] if a["kind"] == "chain"]
    self._rows = caps["drain_buffer_per_instance"]["rows"]
    self._chains: dict[int, _Chain] = {}
    self._pending: _Selection | None = None
    self._last_seq = -1
    self._cancelled = False
    self._accepted = 0

  @property
  def accepted_count(self) -> int:
    return self._accepted

  def other_instruction(self) -> None:
    """Check before dispatching a non-parent, including WAIT or a configuration write."""
    if self._cancelled:
      raise PackageError("CU_OPERATION_CANCELLED", "phase")
    if self._pending is not None:
      raise PackageError("CU_SELECT_PENDING", "instruction")

  def open(self, binding: ChainBinding) -> None:
    """Observe an actual chain open. Selecting a row cannot create this binding."""
    self.other_instruction()
    if binding.grant != self._grant or binding.chain >= len(self._actions):
      raise PackageError("CU_OPERATION_BINDING", "chain")
    action = self._actions[binding.chain]
    slot = binding.logical_slot
    if (
      slot != action["logical_slot"]
      or binding.bank != action["bank"]
      or slot >= len(self._grant.instances)
      or binding.instance != self._grant.instances[slot]
    ):
      raise PackageError("CU_OPERATION_BINDING", "route")
    old = self._chains.get(binding.chain)
    if old and (old.last != "complete" or binding.incarnation <= old.binding.incarnation):
      raise PackageError("CU_OPERATION_REUSE", "incarnation")
    # END closes issue, not the lease. Different chain ordinals can name the same bank.
    for chain in self._chains.values():
      if (
        chain.last != "complete"
        and chain.binding.instance == binding.instance
        and chain.binding.bank == binding.bank
      ):
        raise PackageError("CU_OPERATION_BANK_BUSY", "bank")
    self._chains[binding.chain] = _Chain(binding)

  def _live(self, binding: ChainBinding) -> _Chain:
    chain = self._chains.get(binding.chain)
    if chain is None or chain.binding != binding or chain.last == "complete":
      raise PackageError("CU_OPERATION_BINDING", "live_chain")
    return chain

  def select(self, binding: ChainBinding, *, row: int, pc: int, op_seq: int, mode: str) -> None:
    self.other_instruction()
    chain = self._live(binding)
    _u64(row, "row")
    _u64(pc, "selector_pc")
    _u64(op_seq, "selector_op_seq")
    if row >= len(self._operations) or self._operations[row]["chain"] != binding.chain:
      raise PackageError("CU_SELECT_ROW", "row")
    operation = self._operations[row]
    if pc % 4 or not operation["pc_begin"] <= pc + 4 < operation["pc_end"]:
      raise PackageError("CU_SELECT_PC", "selector_pc")
    if mode != operation["mode"]:
      raise PackageError("CU_SELECT_MODE", "mode")
    if op_seq <= self._last_seq or op_seq == (1 << 64) - 1:
      raise PackageError("CU_SELECT_SEQUENCE", "selector_op_seq")
    if chain.last not in _PREDECESSORS[operation["step"]]:
      raise PackageError("CU_CHAIN_ORDER", "step")
    self._pending = _Selection(binding, row, pc + 4)
    self._last_seq = op_seq

  def present(
    self, parent: MatrixParent, *, stage: Literal["E1", "E2"], ready: bool
  ) -> AcceptedParent | None:
    """Consult at E1 or stalled E2. Only an accepted E2 advances the chain."""
    pending = self._pending
    if pending is None:
      raise PackageError("CU_SELECT_MISSING", "parent")
    if stage not in ("E1", "E2") or type(ready) is not bool:
      raise PackageError("CU_OPERATION_HANDSHAKE", "parent")
    chain = self._live(parent.binding)
    operation = self._operations[pending.operation]
    _u64(parent.op_seq, "op_seq")
    _u64(parent.pc, "parent_pc")
    _u64(parent.mt, "mt")
    if (
      parent.binding != pending.binding
      or parent.op_seq != self._last_seq + 1
      or parent.pc != pending.parent_pc
      or parent.step != operation["step"]
      or parent.mode != operation["mode"]
    ):
      raise PackageError("CU_SELECT_MISMATCH", "parent")
    # vme_decl_front.sv:515-522: both reference SEW32/1 and SEW16/2 require tidx[1:0]==0.
    # Zvt/zvt_pe_block.sv:266-267,391 replaces those two bits on both read and write.
    if parent.mt >= MAX_TILES or parent.mt & 0b11 or (chain.mt is not None and parent.mt != chain.mt):
      raise PackageError("CU_OPERATION_MT", "mt")
    row = parent.drain_row
    if parent.step == "drain":
      if type(row) is not int or not 0 <= row < self._rows or chain.drained & (1 << row):
        raise PackageError("CU_OPERATION_DRAIN", "drain_row")
    elif row is not None:
      raise PackageError("CU_OPERATION_DRAIN", "drain_row")
    if pending.held is not None and parent != pending.held:
      raise PackageError("CU_SELECT_UNSTABLE", "parent")
    if stage == "E1" or not ready:
      pending.held = parent
      return None
    chain.last = parent.step
    chain.mt = parent.mt
    if row is not None:
      chain.drained |= 1 << row
    self._last_seq = parent.op_seq
    self._pending = None
    self._accepted += 1
    return AcceptedParent(parent, pending.operation, operation["operand_group"])

  def end(self, binding: ChainBinding) -> None:
    self.other_instruction()
    chain = self._live(binding)
    if chain.last != "drain" or chain.drained != (1 << self._rows) - 1:
      raise PackageError("CU_CHAIN_ORDER", "end")
    chain.last = "end"

  def complete(self, binding: ChainBinding) -> None:
    """Observe external settlement, never infer it from END or elapsed time."""
    chain = self._live(binding)
    if not self._cancelled and chain.last != "end":
      raise PackageError("CU_CHAIN_ORDER", "complete")
    chain.last = "complete"

  def redirect(self, grant: PhaseGrant) -> None:
    if grant != self._grant:
      raise PackageError("CU_OPERATION_BINDING", "redirect")
    self._pending = None

  def cancel(self, grant: PhaseGrant) -> None:
    self.redirect(grant)
    self._cancelled = True
