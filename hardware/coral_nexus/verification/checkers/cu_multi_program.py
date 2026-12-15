"""Independent T007 parent stream: loaded ELF + native retirement + granted phase.

Reconstruct the dynamic PC stream from the Loader's counted loops. Neither a
reported E2 route nor a PE tag can create a parent, pick its chain or authorize
its mode. The versioned selector consumer checks each actual select/parent pair.
"""

from __future__ import annotations

import hashlib
import struct
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path
from typing import Any

from hardware.coral_nexus.verification.checkers.cu_edges_check import fail, uint
from hardware.coral_nexus.verification.checkers.cu_execution_check import _missing
from pipeline_validator.cosim.abi import CN_RETIRE_WORD_NAMES
from pipeline_validator.cosim.tile_port import ContextKey, TaskKey
from pipeline_validator.package.binding_ir import canonical, mode_tables, parse_strict
from pipeline_validator.package.cu_operation import (
  ChainBinding,
  MatrixParent,
  OperationSelector,
  PhaseGrant,
)
from pipeline_validator.package.cu_policy_contract import OPERATION_SCHEMA, R5_SCHEMA
from pipeline_validator.package.cu_progress import _PARENTS, _form, report_digest


@cache
def _modes() -> dict[tuple[int, int], str]:
  table = mode_tables()
  return {(m["mtype"], m["vtype"]): m["name"] for m in table["reference"]["modes"] if m["enabled"]}


def decode_tss(value: int) -> tuple[int, int]:
  """TSS tile and row are disjoint. This profile permits only row addressing."""
  if value & ~((15 << 27) | 15):
    fail("invalid drain TSS pattern or reserved bits")
  return value >> 27, value & 15


@dataclass
class Parent:
  matrix: MatrixParent
  operation: int
  group: int
  tn: int
  pc: int
  retired: int
  tag: int | None = None
  accepted: int = 0
  checked: int = 0
  pushed: int = 0
  popped: int = 0
  written: int = 0
  vmert: int = 0
  final_leading_strip: int = 0
  delivered: int = 0
  strips: list[int] = field(default_factory=lambda: [0] * 4)
  flags: int = 0
  pairs: int = 0
  narrow_seq: int | None = None
  store_seq: int | None = None
  # Architectural VLE producers, in vs2[K, K+1], vs1[K, K+1] order.
  sources: tuple[int, ...] = ()

  @property
  def children(self) -> int:
    # W3 FP32 VTZERO has no vector result. TK2 and the FP32 moveto-vector
    # drain use all four RS entries, regardless of TN masking.
    return 1 if self.matrix.step == "seed" else 4


@dataclass
class Chain:
  binding: ChainBinding
  entry: dict
  end_seq: int | None = None
  end_retired: int = 0
  dispatch_index: int = 0
  ended: int = 0
  parents: list[Parent] = field(default_factory=list)
  macs: dict[int, int] = field(default_factory=dict)
  # Actual accepted raw words in per-row column order, before RVV narrowing.
  drain_words: list[list[int]] = field(default_factory=lambda: [[] for _ in range(16)])
  drain_edges: dict[int, int] = field(default_factory=dict)


@dataclass
class Phase:
  grant: PhaseGrant
  entry: dict
  base: int
  selector: OperationSelector
  chains: dict[int, Chain]
  actions: dict[int, dict]
  released: int = 0
  stop_retired: int = 0
  next_parent: int = 0
  parents: list[Parent] = field(default_factory=list)
  stream: bool = False
  waits: dict[int, dict] = field(default_factory=dict)
  loads: dict[int, int] = field(default_factory=dict)
  retired_flags: dict[int, int] = field(default_factory=dict)
  retirement_identity_sha256: str | None = None


def bind_phase(
  task: dict,
  actions: list[dict],
  kernel: dict,
  program: Any,
  progress: dict,
  instances: int,
  demand: int,
  *,
  stream: bool = False,
) -> Phase:
  """Resolve physical arbitration winners, not an assumed allocation order."""
  owner = task["owner"]
  context = ContextKey(owner["tile_id"], owner["ctx_slot"], owner["ctx_generation"])
  policy = kernel["setup_policy"]
  entry = next(a for a in actions if a["stage"] == "phase_open")
  mapping = entry["mapping"]
  if (
    type(mapping) is not list
    or len(mapping) != 2
    or any(type(m) is not int or not 0 <= m < 1 << instances for m in mapping)
    or any(m.bit_count() != int(i < demand) for i, m in enumerate(mapping))
    or policy["actions"][entry["action"]]["instances"] != demand
    or uint(entry, "grant_generation") != uint(entry, "move_key", 32) + 1
    or program.target["capabilities"]["physical_instance_count"] != instances
  ):
    fail("invalid physical phase grant or demand")
  grant = PhaseGrant(
    TaskKey(**owner["task_key"]),
    context,
    uint(entry, "program_epoch"),
    entry["grant_generation"],
    tuple(m.bit_length() - 1 for m in mapping[:demand]),
  )
  image = program.image
  identity = program.setup
  if (
    identity.program_epoch != grant.program_epoch
    or identity.text_base != kernel["linked_slot"]["text_base"]
    or identity.text_sha256.hex() != progress["text_sha256"]
    or report_digest(progress) != kernel["cu_progress"]["sha256"]
    or kernel != image.to_dict()["binding_manifest"]["kernels"][0]
  ):
    fail("phase epoch, checked progress or policy differs from loaded program")
  if policy.get("schema") != OPERATION_SCHEMA:
    fail("the v1 observation requires the v2 program's static operand groups")
  selector = OperationSelector(canonical(policy), grant)
  chain_actions = [i for i, a in enumerate(policy["actions"]) if a["kind"] == "chain"]
  chains: dict[int, Chain] = {}
  for a in actions:
    if a["stage"] != "chain_open":
      continue
    rule = policy["actions"][a["action"]]
    ordinal = uint(a, "logical_chain", 6)
    slot = rule["logical_slot"]
    if (
      ordinal in chains
      or chain_actions[ordinal] != a["action"]
      or slot >= demand
      or uint(a, "slot_mask", 4) != 1 << (2 * rule["bank"] + slot)
      or uint(a, "grant_generation") != grant.phase_generation
    ):
      fail("wrong chain ordinal, logical slot or phase generation")
    binding = ChainBinding(grant, ordinal, a["incarnation"], slot, rule["bank"], grant.instances[slot])
    chains[ordinal] = Chain(binding, a)
  by_seq = {a["op_seq"]: a for a in actions}
  if len(by_seq) != len(actions) or set(chains) != set(range(len(chain_actions))):
    fail("missing logical chain or duplicate helper sequence")
  return Phase(grant, entry, identity.text_base, selector, chains, by_seq, stream=stream)


def _pcs(text: bytes, loops: list[dict]) -> Iterator[int]:
  offset = 0
  for loop in loops:
    start, end = loop["header_offset"], loop["branch_offset"] + 4
    yield from range(offset, start, 4)
    for _ in range(loop["trip_count"]):
      yield from range(start, end, 4)
    offset = end
  yield from range(offset, len(text), 4)


class _Replay:
  def __init__(
    self, phase: Phase, program: Any, kernel: dict, progress: dict, *, asymmetric: bool
  ):
    self.phase = phase
    self.direct = asymmetric or program.target["capabilities"]["physical_instance_count"] == 4
    self.r5 = kernel["setup_policy"]["schema"] == R5_SCHEMA
    self.text = program.image.text
    self.pcs = _pcs(self.text, progress["loops"])
    self.operations = kernel["setup_policy"]["operations"]
    self.gpr = [0] * 32
    # The Loader proves register liveness. Follow the actual producer and
    # consumer register operands to bind each row to its dynamic store.
    self.wide_rows: dict[int, Parent] = {}
    self.narrow_rows: dict[int, Parent] = {}
    self.inputs: dict[int, int] = {}
    self.pending: dict[int, dict] = {}
    self.mtype = self.vtype = self.tn = 0
    self.selection: int | None = None
    self.seq = 0
    self.counts: Counter[tuple[int, ...]] = Counter()
    self.expected = {
      (r["operation"], r["pc"], r["mt"], r["tn"]): r["count"] for r in progress["matrix_parents"]
    }

  def accept(self, r: dict, edge: int) -> str | None:
    phase = self.phase
    offset = next(self.pcs, None)
    word, seq = r["instruction"], r["op_seq"]
    if (
      offset is None
      or r["ctx_generation"] != phase.grant.context.ctx_generation
      or seq != self.seq
      or r["trap"]
      or r["subop_id"]
      or r["pc"] != phase.base + offset
      or word != struct.unpack_from("<I", self.text, offset)[0]
    ):
      fail(f"retirement differs from loaded instruction/owner stream at op_seq={seq}")
    self.seq += 1
    if self.direct:
      if uint(r, "replace_fflags", 1):
        fail("unexpected flag replacement in dual-chain program")
      if uint(r, "flags_valid", 1) and (bits := uint(r, "fflags", 5)):
        phase.retired_flags[seq] = bits
    op = _form(word, multi=True)
    rs = (word >> 15) & 31
    value = self.gpr[rs]
    selector = phase.selector
    if op not in _PARENTS:
      selector.other_instruction()
    if op == "nexus.cu.action.submit":
      action = phase.actions.pop(seq, None)
      if action is None or action["action"] != rs or action["accepted"] > edge:
        fail("accepted action does not match retired helper")
      event = action["logical_slot"]
      if event in self.pending:
        fail("event reused without a retired WAIT")
      self.pending[event] = action
      for chain in phase.chains.values():
        if chain.entry["op_seq"] == seq:
          selector.open(chain.binding)
    elif op == "nexus.event.wait":
      action = self.pending.pop(rs, None)
      if action is None or rs in phase.waits:
        fail("missing or repeated WAIT producer")
      # Reuse needs the actual WAIT as well as W6 publication. Physical
      # timing (including delayed wakeups) is joined to these ordinals later.
      phase.waits[rs] = {"action": action, "op_seq": seq, "retired": edge}
      if action["stage"] == "chain_open":
        selector.complete(phase.chains[action["logical_chain"]].binding)
    elif op == "vle16.v" and (phase.stream or self.direct):
      self.inputs[(word >> 7) & 31] = seq
      phase.loads[seq] = edge
    elif op == "nexus.cu.chain.end":
      chain = phase.chains[rs]
      selector.end(chain.binding)
      chain.end_seq = seq
      chain.end_retired = edge
    elif op == "nexus.task.ret":
      phase.stop_retired = edge
    elif op == "msetmtype":
      self.mtype, self.vtype = value, self.gpr[(word >> 20) & 31]
      self.tn = 0
    elif op == "msettn":
      self.tn = value
    elif op == "nexus.cu.chain.select":
      chain = phase.chains[self.operations[rs]["chain"]]
      selector.select(chain.binding, row=rs, pc=offset, op_seq=seq, mode=_modes()[self.mtype, self.vtype])
      self.selection = rs
    elif op in _PARENTS:
      if self.selection is None:
        fail("retired matrix parent without an authentic selector")
      chain = phase.chains[self.operations[self.selection]["chain"]]
      mt, row = decode_tss(value) if op == "vtmv.v.t" else ((word >> 8) & 15, None)
      matrix = MatrixParent(
        chain.binding,
        seq,
        offset,
        _PARENTS[op],
        _modes()[self.mtype, self.vtype],
        mt,
        row,
        self.tn if self.r5 else None,
      )
      accepted = selector.present(matrix, stage="E2", ready=True)
      if accepted is None:
        fail("retired parent lacks an authorized operation")
      # R5 VRF operations have no static operand group. cu_tile_issue
      # zero-extends the operation row at the physical route gate.
      group = 0 if self.r5 else accepted.operand_group
      if group is None:
        fail("retired parent lacks an authorized static operand group")
      parent = Parent(matrix, accepted.operation, group, self.tn, r["pc"], edge)
      self.counts[accepted.operation, offset, mt, self.tn] += 1
      phase.parents.append(parent)
      chain.parents.append(parent)
      self.selection = None
      if matrix.step == "drain":
        self.wide_rows[(word >> 7) & 31] = parent
      if matrix.step == "mac" and (phase.stream or self.direct):
        vs2 = (word >> 20) & 31
        parent.sources = tuple(self.inputs.pop(reg) for reg in (vs2, vs2 + 4, rs, rs + 4))
    elif op == "vfncvtbf16.f.f.w":
      source = self.wide_rows.pop((word >> 20) & 31, None)
      if source is not None:
        source.narrow_seq = seq
        self.narrow_rows[(word >> 7) & 31] = source
    elif op == "vse16.v":
      source = self.narrow_rows.pop((word >> 7) & 31, None)
      if source is not None:
        source.store_seq = seq
    register = r["raw_debug_idx"]
    if 0 < register < len(self.gpr):
      self.gpr[register] = r["scalar_data_low32"]
    return op

  def finish(self) -> None:
    if (
      next(self.pcs, None) is not None
      or self.phase.actions
      or self.pending
      or self.selection is not None
    ):
      _missing("incomplete retired instruction or helper stream")
    if not self.phase.stop_retired:
      _missing("missing native STOP retirement")
    if self.counts != self.expected or any(c.end_seq is None for c in self.phase.chains.values()):
      fail("matrix parents or END differ from Loader audit")


def replay_instructions(
  path: Path,
  phases: dict[int, Phase],
  programs: dict,
  kernels: dict,
  progress: dict,
  first: int,
  last: int,
  *,
  asymmetric: bool = False,
) -> str | None:
  tasks = {
    c: _Replay(p, programs[c], kernels[c], progress[c], asymmetric=asymmetric) for c, p in phases.items()
  }
  identity = hashlib.sha256() if any(task.direct for task in tasks.values()) else None
  # Different schedules interleave the two ELFs differently. Also bind
  # architectural order per owner so control runs can compare like with like.
  owners = {ctx: hashlib.sha256() for ctx in phases} if asymmetric else {}
  previous = (first, -1)
  with path.open("rb") as stream:
    for line in stream:
      record = parse_strict(line.decode())
      edge = uint(record, "edge_ordinal")
      lane = uint(record, "lane", 4)
      words = record["words"]
      if (
        uint(record, "tile") != 0
        or (edge, lane) <= previous
        or edge > last
        or len(words) != len(CN_RETIRE_WORD_NAMES)
        or any(type(w) is not int or not 0 <= w < 1 << 32 for w in words)
      ):
        fail("invalid native retirement or edge/lane order")
      previous = edge, lane
      if identity is not None:
        # Native order, not per-owner order or a hash of the reported summary.
        packed = struct.pack("<7I", 0, *words[:6])
        identity.update(packed)
        if asymmetric:
          owners[words[0]].update(packed)
      retirement = dict(zip(CN_RETIRE_WORD_NAMES, words, strict=True))
      tasks[retirement["ctx_slot"]].accept(retirement, edge)
  for ctx, task in tasks.items():
    task.finish()
    if asymmetric:
      task.phase.retirement_identity_sha256 = owners[ctx].hexdigest()
  return identity.hexdigest() if identity is not None else None
