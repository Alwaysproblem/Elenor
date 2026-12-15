"""R5 single-Task value proof. Register coordinates are elements, Frame/L2 coordinates are bytes.

Nodes describe ordered operations independently of the dynamic instruction that produced them.
A contiguous stripe needs one node and one starting lane, not a tree per element. Versions are
instruction ordinals, not PCs (a loop revisits the same PC). Runtime ownership is bound at admission.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, NoReturn

from .binding_ir import PackageError

if TYPE_CHECKING:
  from .cu_progress import Value
  from .cu_selection import Selection


@dataclass(frozen=True, slots=True)
class Term:
  node: int
  first: int | None  # None is a scalar broadcast; integer lanes advance in row-major order.
  version: int

  def shift(self, lanes: int) -> Term:
    if self.first is None or not lanes:
      return self
    return Term(self.node, self.first + lanes, self.version)


def _reject(pc: int, message: str) -> NoReturn:
  raise PackageError("CU_OUTPUT_ORDER", f"ELF.text+{pc:#x}", message)


class OutputProof:
  """Compare actual reaching definitions with the sealed expression at each outbound submit."""

  def __init__(self, policy: dict[str, Any], selection: Selection | None = None):
    self.selection = selection
    self.policy = policy
    self._intern: dict[tuple, int] = {}
    self.nodes: list[dict] = []
    self.versions: dict[int, dict] = {}
    self.chains: dict[tuple[int, int], dict] = {}
    self.expected: dict[int, list[tuple[int, int, Term, tuple[int, int] | None]]] = {}
    self.required: set[tuple[int, int]] = set()
    self.submissions: list[dict[str, int]] = []
    self.deliveries: list[dict] = []
    self.pending: dict[tuple[int, int], dict] = {}
    # In-place C16 may be replaced stripe by stripe, but not before that stripe is read.
    self.unread: list[tuple[int, int]] = []
    for segment in policy["outputs"]:
      origins: set[tuple[int, int]] = set()
      term = self._declared(segment["value"], origins)
      if len(origins) > 1:
        raise PackageError("CU_DATA_PROVENANCE", "outputs", "mixing independent chain results")
      if self.required & origins:
        raise PackageError("CU_CHAIN_OUTPUT_INCOMPLETE", "outputs", "duplicate chain output")
      self.required.update(origins)
      off = segment["l2_offset"]
      self.expected.setdefault(segment["binding"], []).append(
        (off, off + segment["byte_length"], term, next(iter(origins), None))
      )
    for segments in self.expected.values():
      segments.sort()

  def _node(self, op: str, width: int, params: tuple = (), children: tuple = ()) -> int:
    key = op, width, params, children
    existing = self._intern.get(key)
    if existing is not None:
      return existing
    index = len(self.nodes)
    self._intern[key] = index
    self.nodes.append({"op": op, "width": width, "params": list(params), "in": [list(c) for c in children]})
    return index

  def literal(self, width: int, bits: int) -> Term:
    name = "const_bf16" if width == 2 else "const_fp32"
    return Term(self._node(name, width, (bits & ((1 << (8 * width)) - 1),)), None, 0)

  def _expression(self, op: str, args: tuple[Term, ...], version: int) -> Term:
    if op == "copy":
      return args[0]
    # Preserve relative displacements even when an expression uses two different input slices.
    first = next((a.first for a in args if a.first is not None), None)
    edges = tuple((a.node, None if a.first is None else a.first - (first or 0)) for a in args)
    width = 2 if op == "narrow_rne" else 4
    return Term(self._node(op, width, children=edges), first, version)

  def _declared(self, node: dict, origins: set[tuple[int, int]]) -> Term:
    op = node["op"]
    if op == "chain_acc":
      key = node["chain"], node["occurrence"]
      origins.add(key)
      return Term(self._node(op, 4, key), 0, 0)
    if op == "binding_in":
      width = 2 if node["dtype"] == "bf16" else 4
      return Term(self._node(op, width, (node["binding"],)), node["offset"] // width, 0)
    if op == "binding_select":
      if self.selection is None:
        raise PackageError("CU_SELECTION_SOURCE", "outputs", "missing selection domain")
      width = 2 if node["dtype"] == "bf16" else 4
      offset = node["offsets"][self.selection.index]
      return Term(self._node(op, width, (node["binding"],)), offset // width, 0)
    if op in ("const_bf16", "const_fp32"):
      return self.literal(2 if op == "const_bf16" else 4, node["bits"])
    return self._expression(op, tuple(self._declared(c, origins) for c in node["in"]), 0)

  def selector_input(self, value: Value, seq: int, pc: int) -> bool:
    """Use the settled ingress term's L2 coordinate, not the lhu's Frame address."""
    term = value.term
    if value.tag != "input" or term is None or term.first is None or self.selection is None:
      return False
    node = self.nodes[term.node]
    return node["op"] == "binding_in" and self.selection.load(node["params"][0], 2 * term.first, seq, pc)

  def ingress(self, action: int, occurrence: int, frame: int, l2: int, seq: int, pc: int) -> Term:
    binding = self.policy["actions"][action]["binding"]
    # Only this WAIT's exact incarnation can satisfy a binding_select leaf,
    # even if a static MOVE happens to supply identical bytes for one case.
    selected = self.selection is not None and self.selection.move == (action, occurrence)
    node = self._node("binding_select" if selected else "binding_in", 2, (binding,))
    self.versions[seq] = {"node": node, "pc": pc, "action": action, "incarnation": occurrence}
    return Term(node, (l2 - frame) // 2, seq)

  def seed(self, chain: int, incarnation: int, phase_generation: int, seq: int) -> None:
    spec = self.policy["chains"][chain]
    self.chains[chain, incarnation - 1] = {
      "phase_generation": phase_generation,
      "logical_chain": chain,
      "incarnation": incarnation,
      "seed_seq": seq,
      "shape": [spec["m"], spec["n"]],
      "masks": [spec["m_mask"], spec["n_mask"]],
    }

  def drain(self, chain: int, incarnation: int, row: int, seq: int, pc: int) -> Term:
    key = chain, incarnation - 1
    source = self.chains[key]
    node = self._node("chain_acc", 4, key)
    self.versions[seq] = {"node": node, "pc": pc, "row": row, "seed_seq": source["seed_seq"]}
    return Term(node, row * source["shape"][1], seq)

  def settle_chain(self, chain: int, incarnation: int, seq: int) -> None:
    self.chains[chain, incarnation - 1]["wait_seq"] = seq

  def write_output(self, start: int, end: int, drain: bool, pc: int) -> None:
    if any(start < hi and lo < end for lo, hi in self.unread):
      _reject(pc, "in-place overwrite before reading C16")
    if drain:
      self.unread.append((start, end))

  def read_output(self, start: int, end: int) -> None:
    # One scalar or vector read can settle just part of a row.
    for i in range(len(self.unread) - 1, -1, -1):
      lo, hi = self.unread[i]
      if start < hi and lo < end:
        del self.unread[i]
        if lo < start:
          self.unread.append((lo, start))
        if end < hi:
          self.unread.append((end, hi))

  def check_width(self, term: Term | None, width: int, pc: int) -> Term:
    if term is None or self.nodes[term.node]["width"] != width:
      _reject(pc, "unknown or reinterpreted source precision")
    return term

  def transform(self, op: str, args: tuple[Term, ...], seq: int, pc: int) -> Term:
    if op == "widen_bf16_fp32":
      return self._expression(op, args, args[0].version)
    term = self._expression(op, args, seq)
    self.versions[seq] = {"node": term.node, "pc": pc, "in": [a.version for a in args]}
    return term

  def submit(
    self,
    action: int,
    incarnation: int,
    frame: int,
    l2: int,
    length: int,
    parts: Iterator[tuple[int, int, Value]],
    pc: int,
    seq: int,
  ) -> None:
    binding = self.policy["actions"][action]["binding"]
    for prior in self.deliveries:
      start = prior["l2_offset"]
      if prior["binding"] == binding and l2 < start + prior["byte_length"] and start < l2 + length:
        _reject(pc, "overlapping outbound L2 writes")
    runs = []
    contributors: set[tuple[int, int]] = set()
    segments = iter(self.expected[binding])
    begin, end, expected, chain = next(segments)
    for lo, hi, value in parts:
      actual = self.check_width(value.term, 2, pc)
      while lo < hi:
        dest = l2 + lo - frame
        while dest >= end:
          begin, end, expected, chain = next(segments)
        if chain is not None and "wait_seq" not in self.chains.get(chain, {}):
          _reject(pc, "outbound read before matching chain END and WAIT")
        if chain is not None:
          contributors.add((chain[0], chain[1] + 1))
        size = min(hi - lo, end - dest)
        lane = actual.shift(lo // 2)
        want = expected.shift((dest - begin) // 2)
        if lane.node != want.node or lane.first != want.first:
          _reject(pc, f"wrong value, constant or lane at binding {binding} byte {dest}")
        if not 0 < value.writer < seq:
          _reject(pc, "outbound read has no preceding visible store")
        runs.append({
          "l2_offset": dest,
          "byte_length": size,
          "node": lane.node,
          "first_lane": lane.first,
          "version": lane.version,
          "store_seq": value.writer,
          "vector_store": value.vector_store,
        })
        lo += size
    move = {
      "action": action,
      "incarnation": incarnation,
      "frame_offset": frame,
      "l2_offset": l2,
      "byte_length": length,
      "binding": binding,
      "submit_pc": pc,
      "submit_seq": seq,
      "runs": runs,
      "chains": [list(key) for key in sorted(contributors)],
    }
    self.deliveries.append(move)
    self.pending[action, incarnation] = move
    self.read_output(frame, frame + length)

  def delivered(self, action: int, incarnation: int, pc: int, seq: int) -> None:
    # Static obligation: WAIT must consume this occurrence's success. The raw service checker
    # independently checks actual local-read closure, wire ACK identity and WAIT consumption.
    move = self.pending.pop((action, incarnation), None)
    if move is None or seq <= move["submit_seq"]:
      _reject(pc, "missing, stale or repeated outbound completion")
    move.update(wait_pc=pc, wait_seq=seq)

  def publish(self, pc: int) -> None:
    if self.pending:
      _reject(pc, "outbound move not settled")
    if self.required != self.chains.keys() or any("wait_seq" not in c for c in self.chains.values()):
      raise PackageError("CU_CHAIN_OUTPUT_INCOMPLETE", f"ELF.text+{pc:#x}", "unsettled or unclaimed chain")

  def report(self) -> dict:
    return {
      "output_chains": list(self.chains.values()),
      "submissions": self.submissions,
      "value_nodes": self.nodes,
      "value_versions": {str(seq): node for seq, node in self.versions.items()},
      "deliveries": self.deliveries,
    }
