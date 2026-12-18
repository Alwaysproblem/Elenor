"""R5 single-Task value proof. Register coordinates are elements, Frame/L2 coordinates are bytes.

Nodes describe ordered operations independently of the dynamic instruction that produced them.
A contiguous stripe needs one node and one starting lane, not a tree per element. Versions are
instruction ordinals, not PCs (a loop revisits the same PC). Runtime ownership is bound at admission.
"""

from __future__ import annotations

import bisect
import hashlib
import struct
from collections import OrderedDict
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, NoReturn

from .binding_ir import PackageError, _fields, mode_tables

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
        runs.append(
          {
            "l2_offset": dest,
            "byte_length": size,
            "node": lane.node,
            "first_lane": lane.first,
            "version": lane.version,
            "store_seq": value.writer,
            "vector_store": value.vector_store,
          }
        )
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


# ---------------------------------------------------------------------------
# V4 lazy coordinate DAG, strict static validator, and multi-chain OutputProof
# ---------------------------------------------------------------------------

V4_MAX_VALUE_NODES = 128
V4_MAX_OUTPUTS = 32
V4_MAX_EXPR_DEPTH = 16
V4_MAX_NODES_PER_SEGMENT = 32
V4_MAX_COORDINATE_CACHE_ENTRIES = 4096
V4_U32 = (1 << 32) - 1
V4_DTYPES: dict[str, int] = {"bf16": 2, "fp32": 4}
V4_LAYOUTS = frozenset({"contiguous_row_major", "k_major", "vector_1d"})
V4_UNARY_NUM: dict[str, tuple[str, str]] = {
  "widen_bf16_fp32": ("bf16", "fp32"),
  "narrow_rne": ("fp32", "bf16"),
}
V4_MULTI_NUM: dict[str, int] = {"fadd": 2, "fsub": 2, "fmul": 2, "fdiv": 2, "fmax": 2, "fmacc": 3}


def _v4_uint(value: Any, end: int, path: str, start: int = 0) -> int:
  if type(value) is not int or not start <= value <= end:
    raise PackageError("CU_RANGE", path, f"requires integer in [{start}, {end}]")
  return value


def _v4_value_ref(raw: Any, idx: int, total_values: int, path: str) -> int:
  ref = _v4_uint(raw, total_values - 1, path)
  if ref >= idx:
    raise PackageError("CU_EVENT_CYCLE", path, f"value reference {ref} must be < {idx}")
  return ref


def _v4_list(value: Any, path: str) -> list[Any]:
  if not isinstance(value, list):
    raise PackageError("CU_TABLE", path)
  return value


def _v4_layout_rank(layout: str) -> int:
  return 1 if layout == "vector_1d" else 2


def _v4_linear_index(layout: str, shape: tuple[int, ...], coord: tuple[int, ...]) -> int:
  if layout == "vector_1d":
    return coord[0]
  return coord[0] * shape[1] + coord[1]


def _v4_unlinear_index(layout: str, shape: tuple[int, ...], linear: int) -> tuple[int, ...]:
  if layout == "vector_1d":
    return (linear,)
  return (linear // shape[1], linear % shape[1])


def _coord_digest(op: str, dtype: str, params: tuple[int, ...], children: tuple[CoordTerm, ...]) -> bytes:
  hasher = hashlib.blake2b(digest_size=16)
  hasher.update(op.encode("ascii"))
  hasher.update(b"\x00")
  hasher.update(dtype.encode("ascii"))
  hasher.update(b"\x00")
  hasher.update(struct.pack("<I", len(params)))
  for param in params:
    hasher.update(struct.pack("<Q", param))
  hasher.update(struct.pack("<I", len(children)))
  for child in children:
    hasher.update(child.digest)
  return hasher.digest()


@dataclass(frozen=True, slots=True, eq=False)
class CoordTerm:
  """Canonical immutable symbolic value at one logical coordinate.

  Uses a precomputed structural digest for O(1) hashing/rejection and iterative
  DAG-memoized structural verification for O(|DAG|) exact equality even on shared
  depth-16 3-ary fmacc diamonds.
  """

  op: str
  dtype: str
  params: tuple[int, ...]
  children: tuple[CoordTerm, ...]
  raw_acc: bool
  digest: bytes

  def __hash__(self) -> int:
    return hash(self.digest)

  def __eq__(self, other: object) -> bool:
    if self is other:
      return True
    if not isinstance(other, CoordTerm) or self.digest != other.digest:
      return False
    visited: set[tuple[int, int]] = set()
    stack: list[tuple[CoordTerm, CoordTerm]] = [(self, other)]
    while stack:
      a, b = stack.pop()
      if a is b:
        continue
      pair = (id(a), id(b))
      if pair in visited:
        continue
      visited.add(pair)
      if (
        a.digest != b.digest
        or a.op != b.op
        or a.dtype != b.dtype
        or a.params != b.params
        or a.raw_acc != b.raw_acc
        or len(a.children) != len(b.children)
      ):
        return False
      for ca, cb in zip(a.children, b.children, strict=True):
        stack.append((ca, cb))
    return True

  @classmethod
  def binding_in(cls, dtype: str, binding: int, abs_l2_byte_offset: int) -> CoordTerm:
    if dtype not in V4_DTYPES:
      raise PackageError("CU_OUTPUT_DTYPE", "CoordTerm.binding_in", f"invalid dtype {dtype!r}")
    params = (binding, abs_l2_byte_offset)
    return cls(
      op="binding_in",
      dtype=dtype,
      params=params,
      children=(),
      raw_acc=False,
      digest=_coord_digest("binding_in", dtype, params, ()),
    )

  @classmethod
  def binding_select(
    cls, dtype: str, binding: int, selected_l2_byte_offset: int, selector_binding: int, selector_offset: int
  ) -> CoordTerm:
    if dtype not in V4_DTYPES:
      raise PackageError("CU_OUTPUT_DTYPE", "CoordTerm.binding_select", f"invalid dtype {dtype!r}")
    params = (binding, selected_l2_byte_offset, selector_binding, selector_offset)
    return cls(
      op="binding_select",
      dtype=dtype,
      params=params,
      children=(),
      raw_acc=False,
      digest=_coord_digest("binding_select", dtype, params, ()),
    )

  @classmethod
  def const_fp32(cls, bits: int) -> CoordTerm:
    params = (bits & V4_U32,)
    return cls(
      op="const_fp32",
      dtype="fp32",
      params=params,
      children=(),
      raw_acc=False,
      digest=_coord_digest("const_fp32", "fp32", params, ()),
    )

  @classmethod
  def const_bf16(cls, bits: int) -> CoordTerm:
    params = (bits & 0xFFFF,)
    return cls(
      op="const_bf16",
      dtype="bf16",
      params=params,
      children=(),
      raw_acc=False,
      digest=_coord_digest("const_bf16", "bf16", params, ()),
    )

  @classmethod
  def chain_acc(cls, chain: int, occurrence: int, row: int, col: int) -> CoordTerm:
    params = (chain, occurrence, row, col)
    return cls(
      op="chain_acc",
      dtype="fp32",
      params=params,
      children=(),
      raw_acc=True,
      digest=_coord_digest("chain_acc", "fp32", params, ()),
    )

  @classmethod
  def apply(cls, op: str, children: tuple[CoordTerm, ...]) -> CoordTerm:
    if op == "copy":
      if len(children) != 1:
        raise PackageError("CU_OUTPUT_ARITY", "CoordTerm.copy", "copy requires 1 input")
      return children[0]
    if op in V4_UNARY_NUM:
      if len(children) != 1:
        raise PackageError("CU_OUTPUT_ARITY", f"CoordTerm.{op}", f"{op} requires 1 input")
      in_dt, out_dt = V4_UNARY_NUM[op]
      child = children[0]
      if op == "widen_bf16_fp32" and child.raw_acc:
        raise PackageError(
          "CU_DIRECT_FP32_PASSTHROUGH",
          f"CoordTerm.{op}",
          "cannot consume raw chain_acc FP32 without narrow_rne",
        )
      if child.dtype != in_dt:
        raise PackageError(
          "CU_OUTPUT_DTYPE", f"CoordTerm.{op}", f"{op} requires {in_dt}, got {child.dtype}"
        )
      return cls(
        op=op,
        dtype=out_dt,
        params=(),
        children=children,
        raw_acc=False,
        digest=_coord_digest(op, out_dt, (), children),
      )
    if op in V4_MULTI_NUM:
      arity = V4_MULTI_NUM[op]
      if len(children) != arity:
        raise PackageError("CU_OUTPUT_ARITY", f"CoordTerm.{op}", f"{op} requires {arity} inputs")
      for idx, child in enumerate(children):
        if child.raw_acc:
          raise PackageError(
            "CU_DIRECT_FP32_PASSTHROUGH",
            f"CoordTerm.{op}.in[{idx}]",
            "cannot consume raw chain_acc FP32 without narrow_rne",
          )
        if child.dtype != "fp32":
          raise PackageError(
            "CU_OUTPUT_DTYPE", f"CoordTerm.{op}.in[{idx}]", f"{op} requires fp32, got {child.dtype}"
          )
      return cls(
        op=op,
        dtype="fp32",
        params=(),
        children=children,
        raw_acc=False,
        digest=_coord_digest(op, "fp32", (), children),
      )
    raise PackageError("CU_OUTPUT_OP", "CoordTerm.apply", f"unsupported op {op!r}")


@dataclass(frozen=True, slots=True)
class _V4NodeMeta:
  op: str
  dtype: str
  shape: tuple[int, ...]
  layout: str | None
  depth: int
  raw_acc: bool
  inputs: tuple[int, ...]
  axis: int | None
  prefix_extents: tuple[int, ...]
  raw: dict[str, Any]


class V4ValueGraph:
  """Validated cn_cu_setup_policy/v4 lazy coordinate DAG with bounded LRU cache.

  Stores O(len(values)) structural metadata and resolves coordinates lazily without
  ever materializing per-element arrays proportional to unverified U32 dimensions.
  """

  def __init__(
    self,
    *,
    meta: tuple[_V4NodeMeta, ...],
    bindings: tuple[dict[str, Any], ...],
    chains: tuple[dict[str, Any], ...],
    chain_inputs: tuple[dict[str, Any], ...],
    outputs: tuple[dict[str, Any], ...],
    required_chain_occurrences: frozenset[tuple[int, int]],
    max_cache_entries: int = V4_MAX_COORDINATE_CACHE_ENTRIES,
  ) -> None:
    if type(max_cache_entries) is not int or max_cache_entries < 0:
      raise PackageError("CU_RANGE", "max_cache_entries", "requires nonnegative integer")
    self._meta = meta
    self._bindings = bindings
    self._chains = chains
    self._chain_inputs = chain_inputs
    self._outputs = outputs
    self.required_chain_occurrences = required_chain_occurrences
    self.max_cache_entries = max_cache_entries
    self._cache: OrderedDict[tuple[int, tuple[int, ...], int | None], CoordTerm] = OrderedDict()
    self.cache_hits = 0
    self.cache_misses = 0
    self.cache_evictions = 0
    self._upstream_cache: dict[int, frozenset[tuple[int, int]]] = {}
    self._direct_chain_cache: dict[int, frozenset[int]] = {}

  @property
  def cache_size(self) -> int:
    return len(self._cache)

  @property
  def node_count(self) -> int:
    return len(self._meta)

  def node_meta(self, value_id: int) -> _V4NodeMeta:
    idx = _v4_uint(value_id, len(self._meta) - 1, "value_id")
    return self._meta[idx]

  def unwrap_external_leaf(self, value_id: int) -> dict[str, Any]:
    """Unwrap provenance-preserving copy/layout_map to a binding_in or binding_select leaf."""
    cur = _v4_uint(value_id, len(self._meta) - 1, "value_id")
    while True:
      m = self._meta[cur]
      if m.op in ("binding_in", "binding_select"):
        return m.raw
      if m.op in ("copy", "layout_map"):
        cur = m.inputs[0]
        continue
      raise PackageError(
        "CU_OPERAND_SOURCE", f"values[{value_id}]", f"external chain_input cannot originate from {m.op!r}"
      )

  def upstream_chains(self, value_id: int) -> frozenset[tuple[int, int]]:
    """All transitive (chain, occurrence) pairs reachable from value_id via chain_acc/chain_inputs."""
    if not self._meta:
      raise PackageError("CU_RANGE", "value_id", "value graph is empty")
    vid = _v4_uint(value_id, len(self._meta) - 1, "value_id")
    cached = self._upstream_cache.get(vid)
    if cached is not None:
      return cached
    visited_vals: set[int] = set()
    visited_chains: set[int] = set()
    found: set[tuple[int, int]] = set()
    stack: list[tuple[bool, int]] = [(True, vid)]
    while stack:
      is_val, idx = stack.pop()
      if is_val:
        if idx in visited_vals:
          continue
        visited_vals.add(idx)
        m = self._meta[idx]
        if m.op == "chain_acc":
          c_idx = int(m.raw["chain"])
          occ = int(m.raw["occurrence"])
          found.add((c_idx, occ))
          stack.append((False, c_idx))
        else:
          for child in m.inputs:
            stack.append((True, child))
      else:
        if idx in visited_chains:
          continue
        visited_chains.add(idx)
        ci = self._chain_inputs[idx]
        stack.append((True, int(ci["a"])))
        stack.append((True, int(ci["b"])))
    res = frozenset(found)
    self._upstream_cache[vid] = res
    return res

  def direct_upstream_chain_indices(self, value_id: int) -> frozenset[int]:
    """All chain indices transitively feeding value_id."""
    cached = self._direct_chain_cache.get(value_id)
    if cached is not None:
      return cached
    res = frozenset(c for c, _ in self.upstream_chains(value_id))
    self._direct_chain_cache[value_id] = res
    return res

  def resolve(
    self, value_id: int, coord: tuple[int, ...], *, selection_index: int | None = None
  ) -> CoordTerm:
    """Lazily resolve the exact symbolic CoordTerm at (value_id, coord) in O(|DAG|) space."""
    if not self._meta:
      raise PackageError("CU_RANGE", "value_id", "value graph is empty")
    vid = _v4_uint(value_id, len(self._meta) - 1, "value_id")
    if not isinstance(coord, tuple):
      raise PackageError("WRONG_TYPE", "coord", "coord must be a tuple of ints")
    if selection_index is not None and (type(selection_index) is not int or selection_index < 0):
      raise PackageError(
        "CU_SELECTION_DOMAIN",
        "selection_index",
        f"selection_index requires nonnegative int, got {selection_index!r}",
      )
    root_shape = self._meta[vid].shape
    if len(coord) != len(root_shape):
      raise PackageError(
        "CU_RANGE", "coord", f"coord rank {len(coord)} != value[{vid}] shape rank {len(root_shape)}"
      )
    for d, (ci, dim) in enumerate(zip(coord, root_shape, strict=True)):
      _v4_uint(ci, dim - 1, f"coord[{d}]")

    # Per-call local memo guarantees shared diamond subgraphs are never re-expanded even
    # if max_cache_entries is smaller than the segment DAG size.
    local_memo: dict[tuple[int, tuple[int, ...]], CoordTerm] = {}

    def _visit(cur_vid: int, cur_coord: tuple[int, ...]) -> CoordTerm:
      local_key = (cur_vid, cur_coord)
      hit = local_memo.get(local_key)
      if hit is not None:
        return hit

      lru_key = (cur_vid, cur_coord, selection_index)
      if self.max_cache_entries > 0 and lru_key in self._cache:
        self.cache_hits += 1
        self._cache.move_to_end(lru_key)
        term = self._cache[lru_key]
        local_memo[local_key] = term
        return term

      self.cache_misses += 1
      m = self._meta[cur_vid]
      op = m.op
      if op == "binding_in":
        elem = V4_DTYPES[m.dtype]
        assert m.layout is not None
        linear = _v4_linear_index(m.layout, m.shape, cur_coord)
        term = CoordTerm.binding_in(m.dtype, int(m.raw["binding"]), int(m.raw["offset"]) + linear * elem)
      elif op == "binding_select":
        offsets = m.raw["offsets"]
        if selection_index is None:
          raise PackageError("CU_SELECTION_SOURCE", f"values[{cur_vid}]", "missing selection_index")
        if type(selection_index) is not int or not (0 <= selection_index < len(offsets)):
          raise PackageError(
            "CU_SELECTION_DOMAIN",
            f"values[{cur_vid}]",
            f"selection_index {selection_index!r} outside [0, {len(offsets)})",
          )
        elem = V4_DTYPES[m.dtype]
        assert m.layout is not None
        linear = _v4_linear_index(m.layout, m.shape, cur_coord)
        term = CoordTerm.binding_select(
          m.dtype,
          int(m.raw["binding"]),
          int(offsets[selection_index]) + linear * elem,
          int(m.raw["selector_binding"]),
          int(m.raw["selector_offset"]),
        )
      elif op == "const_fp32":
        term = CoordTerm.const_fp32(int(m.raw["bits"]))
      elif op == "const_bf16":
        term = CoordTerm.const_bf16(int(m.raw["bits"]))
      elif op == "chain_acc":
        term = CoordTerm.chain_acc(
          int(m.raw["chain"]), int(m.raw["occurrence"]), cur_coord[0], cur_coord[1]
        )
      elif op in ("copy", "layout_map"):
        term = _visit(m.inputs[0], cur_coord)
      elif op == "transpose":
        term = _visit(m.inputs[0], (cur_coord[1], cur_coord[0]))
      elif op == "concat":
        assert m.axis is not None
        axis = m.axis
        pos = cur_coord[axis]
        child_i = bisect.bisect_right(m.prefix_extents, pos) - 1
        origin = m.prefix_extents[child_i]
        child_coord = (
          (cur_coord[0] - origin, cur_coord[1]) if axis == 0 else (cur_coord[0], cur_coord[1] - origin)
        )
        term = _visit(m.inputs[child_i], child_coord)
      else:
        resolved_children = tuple(
          _visit(cid, () if self._meta[cid].shape == () else cur_coord) for cid in m.inputs
        )
        term = CoordTerm.apply(op, resolved_children)

      local_memo[local_key] = term
      if self.max_cache_entries > 0:
        if len(self._cache) >= self.max_cache_entries:
          self._cache.popitem(last=False)
          self.cache_evictions += 1
        self._cache[lru_key] = term
      return term

    return _visit(vid, coord)

  def resolve_chain_input_row(
    self, chain: int, side: str, k: int, *, selection_index: int | None = None
  ) -> tuple[CoordTerm, ...]:
    """Resolve active elements for K-row k of chain's A ([K, M]) or B ([K, N]) input."""
    c_idx = _v4_uint(chain, len(self._chains) - 1, "chain")
    if side not in ("a", "b"):
      raise PackageError("CU_RANGE", "side", f"expected 'a' or 'b', got {side!r}")
    ch = self._chains[c_idx]
    _v4_uint(k, int(ch["k"]) - 1, "k")
    dim = int(ch["m"] if side == "a" else ch["n"])
    vid = int(self._chain_inputs[c_idx][side])
    return tuple(self.resolve(vid, (k, d), selection_index=selection_index) for d in range(dim))

  def resolve_output_element(
    self, output_idx: int, byte_offset_in_seg: int, *, selection_index: int | None = None
  ) -> CoordTerm:
    """Resolve the declared CoordTerm at byte_offset_in_seg inside outputs[output_idx]."""
    o_idx = _v4_uint(output_idx, len(self._outputs) - 1, "output_idx")
    seg = self._outputs[o_idx]
    elem = V4_DTYPES[seg["dtype"]]
    _v4_uint(byte_offset_in_seg, int(seg["byte_length"]) - elem, "byte_offset_in_seg")
    if byte_offset_in_seg % elem:
      raise PackageError("CU_OUTPUT_ALIGN", f"outputs[{o_idx}]", f"requires {elem}-byte alignment")
    shape = tuple(int(d) for d in seg["shape"])
    coord = _v4_unlinear_index(seg["layout"], shape, byte_offset_in_seg // elem)
    return self.resolve(int(seg["value_id"]), coord, selection_index=selection_index)

  @classmethod
  def from_policy(
    cls,
    policy: dict[str, Any],
    *,
    bindings: list[dict[str, Any]],
    chains: list[dict[str, Any]],
    max_cache_entries: int = V4_MAX_COORDINATE_CACHE_ENTRIES,
  ) -> V4ValueGraph:
    values = _v4_list(policy["values"], "values")
    if len(values) > V4_MAX_VALUE_NODES:
      raise PackageError("CU_POLICY_CAPACITY", "values", f"exceeds {V4_MAX_VALUE_NODES} value nodes")
    chain_inputs = _v4_list(policy["chain_inputs"], "chain_inputs")
    if len(chain_inputs) != len(chains):
      raise PackageError("CU_POLICY_VERSION", "chain_inputs", "chain_inputs must be 1:1 with chains")

    meta_list: list[_V4NodeMeta] = []
    chain_acc_nodes: list[tuple[int, int, int]] = []  # (node_idx, chain, occurrence)

    for idx, node in enumerate(values):
      path = f"values[{idx}]"
      if not isinstance(node, dict):
        raise PackageError("WRONG_TYPE", path, "expected value node object")
      if "op" not in node:
        raise PackageError("MISSING_FIELD", path + ".op")
      op = node["op"]
      if type(op) is not str:
        raise PackageError("CU_OUTPUT_OP", path + ".op")

      if op == "binding_in":
        _fields(node, ["op", "binding", "offset", "byte_length", "dtype", "layout", "shape"], path)
        b_idx = _v4_uint(node["binding"], len(bindings) - 1, path + ".binding")
        binding = bindings[b_idx]
        if "r" not in binding["access"]:
          raise PackageError("CU_PERMISSION", path + ".binding", "binding_in requires read permission")
        dtype = node["dtype"]
        if type(dtype) is not str or dtype not in V4_DTYPES:
          raise PackageError("CU_OUTPUT_DTYPE", path + ".dtype")
        elem = V4_DTYPES[dtype]
        layout = node["layout"]
        if type(layout) is not str or layout not in V4_LAYOUTS:
          raise PackageError("CU_OUTPUT_LAYOUT", path + ".layout")
        offset = _v4_uint(node["offset"], V4_U32, path + ".offset")
        blen = _v4_uint(node["byte_length"], V4_U32, path + ".byte_length", 1)
        if offset % elem or blen % elem:
          raise PackageError("CU_OUTPUT_ALIGN", path, f"requires {elem}-byte alignment")
        limit = binding["byte_length"]
        if offset > limit or blen > limit - offset:
          raise PackageError("CU_OVERFLOW", path, "slice outside binding extent")
        raw_shape = _v4_list(node["shape"], path + ".shape")
        exp_rank = _v4_layout_rank(layout)
        if len(raw_shape) != exp_rank:
          raise PackageError("CU_OUTPUT_SHAPE", path + ".shape", f"{layout} requires rank {exp_rank}")
        max_elems = blen // elem
        prod = 1
        dims: list[int] = []
        for d_i, d_raw in enumerate(raw_shape):
          di = _v4_uint(d_raw, V4_U32, f"{path}.shape[{d_i}]", 1)
          if di > max_elems // prod:
            raise PackageError("CU_OVERFLOW", path + ".shape", "shape product exceeds byte_length")
          prod *= di
          dims.append(di)
        if prod != max_elems:
          raise PackageError("CU_OUTPUT_SHAPE", path + ".shape", "shape * dtype != byte_length")
        meta_list.append(_V4NodeMeta(op, dtype, tuple(dims), layout, 1, False, (), None, (), node))
      elif op == "binding_select":
        _fields(
          node,
          [
            "op",
            "binding",
            "offsets",
            "slice_bytes",
            "dtype",
            "shape",
            "layout",
            "selector_binding",
            "selector_offset",
          ],
          path,
        )
        b_idx = _v4_uint(node["binding"], len(bindings) - 1, path + ".binding")
        sb_idx = _v4_uint(node["selector_binding"], len(bindings) - 1, path + ".selector_binding")
        binding = bindings[b_idx]
        selector = bindings[sb_idx]
        if "r" not in binding["access"]:
          raise PackageError("CU_PERMISSION", path + ".binding", "binding_select requires read permission")
        if "r" not in selector["access"]:
          raise PackageError(
            "CU_PERMISSION", path + ".selector_binding", "selector binding requires read permission"
          )
        dtype = node["dtype"]
        if type(dtype) is not str or dtype not in V4_DTYPES:
          raise PackageError("CU_OUTPUT_DTYPE", path + ".dtype")
        elem = V4_DTYPES[dtype]
        layout = node["layout"]
        if type(layout) is not str or layout not in V4_LAYOUTS:
          raise PackageError("CU_OUTPUT_LAYOUT", path + ".layout")
        sbytes = _v4_uint(node["slice_bytes"], V4_U32, path + ".slice_bytes", 1)
        if sbytes % elem:
          raise PackageError("CU_OUTPUT_ALIGN", path + ".slice_bytes", f"requires {elem}-byte alignment")
        offsets = _v4_list(node["offsets"], path + ".offsets")
        if not 1 <= len(offsets) <= (1 << 16):
          raise PackageError("CU_SELECTION_DOMAIN", path + ".offsets", "requires 1..65536 offsets")
        limit = binding["byte_length"]
        for o_i, o_raw in enumerate(offsets):
          oo = _v4_uint(o_raw, V4_U32, f"{path}.offsets[{o_i}]")
          if oo % elem:
            raise PackageError(
              "CU_OUTPUT_ALIGN", f"{path}.offsets[{o_i}]", f"requires {elem}-byte alignment"
            )
          if oo > limit or sbytes > limit - oo:
            raise PackageError("CU_OVERFLOW", f"{path}.offsets[{o_i}]", "slice outside binding extent")
        sel_off = _v4_uint(node["selector_offset"], V4_U32, path + ".selector_offset")
        if sel_off & 1:
          raise PackageError("CU_OUTPUT_ALIGN", path + ".selector_offset", "requires 2-byte alignment")
        sel_limit = selector["byte_length"]
        if sel_off > sel_limit or 2 > sel_limit - sel_off:
          raise PackageError("CU_OVERFLOW", path + ".selector_offset", "selector outside binding extent")
        raw_shape = _v4_list(node["shape"], path + ".shape")
        exp_rank = _v4_layout_rank(layout)
        if len(raw_shape) != exp_rank:
          raise PackageError("CU_OUTPUT_SHAPE", path + ".shape", f"{layout} requires rank {exp_rank}")
        max_elems = sbytes // elem
        prod = 1
        dims = []
        for d_i, d_raw in enumerate(raw_shape):
          di = _v4_uint(d_raw, V4_U32, f"{path}.shape[{d_i}]", 1)
          if di > max_elems // prod:
            raise PackageError("CU_OVERFLOW", path + ".shape", "shape product exceeds slice_bytes")
          prod *= di
          dims.append(di)
        if prod != max_elems:
          raise PackageError("CU_OUTPUT_SHAPE", path + ".shape", "shape * dtype != slice_bytes")
        meta_list.append(_V4NodeMeta(op, dtype, tuple(dims), layout, 1, False, (), None, (), node))
      elif op == "const_fp32":
        _fields(node, ["op", "bits"], path)
        _v4_uint(node["bits"], V4_U32, path + ".bits")
        meta_list.append(_V4NodeMeta(op, "fp32", (), None, 1, False, (), None, (), node))
      elif op == "const_bf16":
        _fields(node, ["op", "bits"], path)
        _v4_uint(node["bits"], 0xFFFF, path + ".bits")
        meta_list.append(_V4NodeMeta(op, "bf16", (), None, 1, False, (), None, (), node))
      elif op == "chain_acc":
        _fields(node, ["op", "chain", "occurrence"], path)
        if not chains:
          raise PackageError("CU_OUTPUT_CHAIN_ACC", path + ".chain", "no chains declared")
        c_idx = _v4_uint(node["chain"], len(chains) - 1, path + ".chain")
        occ = _v4_uint(node["occurrence"], V4_U32, path + ".occurrence")
        ch = chains[c_idx]
        chain_acc_nodes.append((idx, c_idx, occ))
        meta_list.append(
          _V4NodeMeta(op, "fp32", (int(ch["m"]), int(ch["n"])), None, 1, True, (), None, (), node)
        )
      elif op in ("copy", "layout_map", "transpose"):
        _fields(node, ["op", "in", "layout"] if op == "layout_map" else ["op", "in"], path)
        ins = _v4_list(node["in"], path + ".in")
        if len(ins) != 1:
          raise PackageError("CU_OUTPUT_ARITY", path + ".in", f"{op} requires 1 input")
        src = _v4_value_ref(ins[0], idx, len(values), path + ".in[0]")
        cm = meta_list[src]
        dep = cm.depth + 1
        if dep > V4_MAX_EXPR_DEPTH:
          raise PackageError("CU_OUTPUT_EXPR_DEPTH", path, f"depth exceeds {V4_MAX_EXPR_DEPTH}")
        if op == "layout_map":
          layout = node["layout"]
          if type(layout) is not str or layout not in V4_LAYOUTS:
            raise PackageError("CU_OUTPUT_LAYOUT", path + ".layout")
          exp_rank = _v4_layout_rank(layout)
          if len(cm.shape) != exp_rank:
            raise PackageError(
              "CU_OUTPUT_SHAPE", path + ".layout", f"{layout} requires rank {exp_rank}, got {len(cm.shape)}"
            )
          meta_list.append(
            _V4NodeMeta(op, cm.dtype, cm.shape, layout, dep, cm.raw_acc, (src,), None, (), node)
          )
        elif op == "copy":
          meta_list.append(
            _V4NodeMeta(op, cm.dtype, cm.shape, cm.layout, dep, cm.raw_acc, (src,), None, (), node)
          )
        else:
          if cm.raw_acc:
            raise PackageError(
              "CU_DIRECT_FP32_PASSTHROUGH", path, "transpose cannot consume raw chain_acc FP32"
            )
          if len(cm.shape) != 2:
            raise PackageError("CU_OUTPUT_SHAPE", path, "transpose requires 2D input")
          meta_list.append(
            _V4NodeMeta(op, cm.dtype, (cm.shape[1], cm.shape[0]), None, dep, False, (src,), None, (), node)
          )
      elif op == "concat":
        _fields(node, ["op", "in", "axis"], path)
        ins = _v4_list(node["in"], path + ".in")
        if len(ins) < 2:
          raise PackageError("CU_OUTPUT_ARITY", path + ".in", "concat requires >= 2 inputs")
        axis = _v4_uint(node["axis"], 1, path + ".axis")
        c_dt: str | None = None
        other_dim: int | None = None
        prefix = [0]
        sum_dim = 0
        max_dep = 0
        child_ids: list[int] = []
        for c_i, raw_c in enumerate(ins):
          src = _v4_value_ref(raw_c, idx, len(values), f"{path}.in[{c_i}]")
          cm = meta_list[src]
          if cm.raw_acc:
            raise PackageError(
              "CU_DIRECT_FP32_PASSTHROUGH", f"{path}.in[{c_i}]", "concat cannot consume raw chain_acc FP32"
            )
          if len(cm.shape) != 2:
            raise PackageError("CU_OUTPUT_SHAPE", f"{path}.in[{c_i}]", "concat requires 2D inputs")
          if c_dt is None:
            c_dt = cm.dtype
            other_dim = cm.shape[1 - axis]
          elif cm.dtype != c_dt or cm.shape[1 - axis] != other_dim:
            raise PackageError("CU_OUTPUT_SHAPE", f"{path}.in[{c_i}]", "concat dtype or non-axis mismatch")
          ext = cm.shape[axis]
          if ext > V4_U32 - sum_dim:
            raise PackageError("CU_OVERFLOW", path, "concat axis extent exceeds U32")
          sum_dim += ext
          prefix.append(sum_dim)
          max_dep = max(max_dep, cm.depth)
          child_ids.append(src)
        assert c_dt is not None and other_dim is not None
        elem = V4_DTYPES[c_dt]
        if sum_dim > (1 << 32) // (other_dim * elem):
          raise PackageError("CU_OVERFLOW", path, "concat total byte size exceeds 2^32")
        if max_dep + 1 > V4_MAX_EXPR_DEPTH:
          raise PackageError("CU_OUTPUT_EXPR_DEPTH", path, f"depth exceeds {V4_MAX_EXPR_DEPTH}")
        out_sh = (sum_dim, other_dim) if axis == 0 else (other_dim, sum_dim)
        meta_list.append(
          _V4NodeMeta(
            op, c_dt, out_sh, None, max_dep + 1, False, tuple(child_ids), axis, tuple(prefix), node
          )
        )
      elif op in V4_UNARY_NUM:
        _fields(node, ["op", "in"], path)
        ins = _v4_list(node["in"], path + ".in")
        if len(ins) != 1:
          raise PackageError("CU_OUTPUT_ARITY", path + ".in", f"{op} requires 1 input")
        src = _v4_value_ref(ins[0], idx, len(values), path + ".in[0]")
        cm = meta_list[src]
        if op == "widen_bf16_fp32" and cm.raw_acc:
          raise PackageError("CU_DIRECT_FP32_PASSTHROUGH", path, "widen cannot consume raw chain_acc FP32")
        exp_in, exp_out = V4_UNARY_NUM[op]
        if cm.dtype != exp_in:
          raise PackageError("CU_OUTPUT_DTYPE", path + ".in[0]", f"{op} requires {exp_in}, got {cm.dtype}")
        if cm.depth + 1 > V4_MAX_EXPR_DEPTH:
          raise PackageError("CU_OUTPUT_EXPR_DEPTH", path, f"depth exceeds {V4_MAX_EXPR_DEPTH}")
        meta_list.append(
          _V4NodeMeta(op, exp_out, cm.shape, None, cm.depth + 1, False, (src,), None, (), node)
        )
      elif op in V4_MULTI_NUM:
        _fields(node, ["op", "in"], path)
        arity = V4_MULTI_NUM[op]
        ins = _v4_list(node["in"], path + ".in")
        if len(ins) != arity:
          raise PackageError("CU_OUTPUT_ARITY", path + ".in", f"{op} requires {arity} inputs")
        out_sh_opt: tuple[int, ...] | None = None
        max_dep = 0
        child_ids = []
        for c_i, raw_c in enumerate(ins):
          src = _v4_value_ref(raw_c, idx, len(values), f"{path}.in[{c_i}]")
          cm = meta_list[src]
          if cm.raw_acc:
            raise PackageError(
              "CU_DIRECT_FP32_PASSTHROUGH", f"{path}.in[{c_i}]", f"{op} cannot consume raw chain_acc FP32"
            )
          if cm.dtype != "fp32":
            raise PackageError("CU_OUTPUT_DTYPE", f"{path}.in[{c_i}]", f"{op} requires fp32")
          if cm.shape != ():
            if out_sh_opt is None:
              out_sh_opt = cm.shape
            elif out_sh_opt != cm.shape:
              raise PackageError("CU_OUTPUT_SHAPE", f"{path}.in[{c_i}]", f"{op} shape mismatch")
          max_dep = max(max_dep, cm.depth)
          child_ids.append(src)
        if max_dep + 1 > V4_MAX_EXPR_DEPTH:
          raise PackageError("CU_OUTPUT_EXPR_DEPTH", path, f"depth exceeds {V4_MAX_EXPR_DEPTH}")
        meta_list.append(
          _V4NodeMeta(
            op, "fp32", out_sh_opt or (), None, max_dep + 1, False, tuple(child_ids), None, (), node
          )
        )
      else:
        raise PackageError("CU_OUTPUT_OP", path + ".op", f"unsupported op {op!r}")

    def _check_segment_node_budget(root_vid: int, seg_path: str) -> None:
      seen_seg: set[int] = set()
      stk = [root_vid]
      while stk:
        cur = stk.pop()
        if cur in seen_seg:
          continue
        seen_seg.add(cur)
        if len(seen_seg) > V4_MAX_NODES_PER_SEGMENT:
          raise PackageError(
            "CU_OUTPUT_EXPR_NODES", seg_path, f"segment exceeds {V4_MAX_NODES_PER_SEGMENT} value nodes"
          )
        for child in meta_list[cur].inputs:
          stk.append(child)

    def _check_external_provenance(vid: int, ci_path: str) -> None:
      cur = vid
      while True:
        cm = meta_list[cur]
        if cm.op in ("binding_in", "binding_select"):
          return
        if cm.op in ("copy", "layout_map"):
          cur = cm.inputs[0]
          continue
        raise PackageError(
          "CU_OPERAND_SOURCE", ci_path, f"external chain_input cannot originate from {cm.op!r}"
        )

    for c_idx, ci in enumerate(chain_inputs):
      ci_path = f"chain_inputs[{c_idx}]"
      _fields(ci, ["a", "b", "a_src", "b_src"], ci_path)
      if not meta_list:
        raise PackageError("CU_RANGE", ci_path, "chain_inputs requires non-empty values")
      a_id = _v4_uint(ci["a"], len(meta_list) - 1, ci_path + ".a")
      b_id = _v4_uint(ci["b"], len(meta_list) - 1, ci_path + ".b")
      if ci["a_src"] not in ("external", "local"):
        raise PackageError("CU_CHAIN_SOURCE", ci_path + ".a_src")
      if ci["b_src"] not in ("external", "local"):
        raise PackageError("CU_CHAIN_SOURCE", ci_path + ".b_src")
      ch = chains[c_idx]
      a_meta, b_meta = meta_list[a_id], meta_list[b_id]
      if a_meta.dtype != "bf16" or a_meta.shape != (int(ch["k"]), int(ch["m"])):
        raise PackageError(
          "CU_OUTPUT_SHAPE",
          ci_path + ".a",
          f"expects bf16 {(int(ch['k']), int(ch['m']))}, got {(a_meta.dtype, a_meta.shape)}",
        )
      if b_meta.dtype != "bf16" or b_meta.shape != (int(ch["k"]), int(ch["n"])):
        raise PackageError(
          "CU_OUTPUT_SHAPE",
          ci_path + ".b",
          f"expects bf16 {(int(ch['k']), int(ch['n']))}, got {(b_meta.dtype, b_meta.shape)}",
        )
      if ci["a_src"] == "external":
        _check_external_provenance(a_id, ci_path + ".a")
      if ci["b_src"] == "external":
        _check_external_provenance(b_id, ci_path + ".b")
      _check_segment_node_budget(a_id, ci_path + ".a")
      _check_segment_node_budget(b_id, ci_path + ".b")

    # Joint values + chain_inputs + chain_acc 3-color iterative DFS acyclicity
    n_vals = len(meta_list)
    total_nodes = n_vals + len(chains)
    color = [0] * total_nodes  # 0=unvisited, 1=visiting, 2=done

    def _joint_neighbors(nid: int) -> tuple[int, ...]:
      if nid < n_vals:
        cm = meta_list[nid]
        if cm.op == "chain_acc":
          return (n_vals + int(cm.raw["chain"]),)
        return cm.inputs
      ci = chain_inputs[nid - n_vals]
      return (int(ci["a"]), int(ci["b"]))

    for start in range(total_nodes):
      if color[start] != 0:
        continue
      dfs_stack: list[tuple[int, int]] = [(start, 0)]
      color[start] = 1
      while dfs_stack:
        u, nb_i = dfs_stack[-1]
        nbs = _joint_neighbors(u)
        if nb_i < len(nbs):
          dfs_stack[-1] = (u, nb_i + 1)
          nxt = nbs[nb_i]
          if color[nxt] == 1:
            raise PackageError("CU_EVENT_CYCLE", "values", "joint value/chain_inputs graph contains cycle")
          if color[nxt] == 0:
            color[nxt] = 1
            dfs_stack.append((nxt, 0))
        else:
          color[u] = 2
          dfs_stack.pop()

    # Validate outputs and exact writable-binding partition
    outputs = _v4_list(policy["outputs"], "outputs")
    writable_bindings = {i for i, b in enumerate(bindings) if "w" in b["access"]}
    output_roots: list[int] = []
    if not writable_bindings:
      if outputs:
        raise PackageError("CU_TABLE_EXTENT", "outputs", "outputs must be empty without writable bindings")
    else:
      if not 1 <= len(outputs) <= V4_MAX_OUTPUTS:
        raise PackageError("CU_POLICY_CAPACITY", "outputs", f"requires 1..{V4_MAX_OUTPUTS} outputs")
      partitions: dict[int, list[tuple[int, int]]] = {i: [] for i in writable_bindings}
      for o_idx, seg in enumerate(outputs):
        o_path = f"outputs[{o_idx}]"
        _fields(
          seg, ["binding", "l2_offset", "byte_length", "dtype", "layout", "shape", "value_id"], o_path
        )
        b_idx = _v4_uint(seg["binding"], len(bindings) - 1, o_path + ".binding")
        if b_idx not in writable_bindings:
          raise PackageError("CU_PERMISSION", o_path + ".binding", "output binding must be writable")
        dtype = seg["dtype"]
        if type(dtype) is not str or dtype not in V4_DTYPES:
          raise PackageError("CU_OUTPUT_DTYPE", o_path + ".dtype")
        elem = V4_DTYPES[dtype]
        layout = seg["layout"]
        if type(layout) is not str or layout not in V4_LAYOUTS:
          raise PackageError("CU_OUTPUT_LAYOUT", o_path + ".layout")
        l2_off = _v4_uint(seg["l2_offset"], V4_U32, o_path + ".l2_offset")
        seg_len = _v4_uint(seg["byte_length"], V4_U32, o_path + ".byte_length", 1)
        if l2_off % elem or seg_len % elem:
          raise PackageError("CU_OUTPUT_ALIGN", o_path, f"requires {elem}-byte alignment")
        b_len = bindings[b_idx]["byte_length"]
        if l2_off > b_len or seg_len > b_len - l2_off:
          raise PackageError("CU_OVERFLOW", o_path, "output segment outside binding extent")
        raw_shape = _v4_list(seg["shape"], o_path + ".shape")
        exp_rank = _v4_layout_rank(layout)
        if len(raw_shape) != exp_rank:
          raise PackageError("CU_OUTPUT_SHAPE", o_path + ".shape", f"{layout} requires rank {exp_rank}")
        max_elems = seg_len // elem
        prod = 1
        out_dims: list[int] = []
        for d_i, d_raw in enumerate(raw_shape):
          di = _v4_uint(d_raw, V4_U32, f"{o_path}.shape[{d_i}]", 1)
          if di > max_elems // prod:
            raise PackageError("CU_OVERFLOW", o_path + ".shape", "shape product exceeds byte_length")
          prod *= di
          out_dims.append(di)
        if prod != max_elems:
          raise PackageError("CU_OUTPUT_SHAPE", o_path + ".shape", "shape * dtype != byte_length")
        if not meta_list:
          raise PackageError("CU_RANGE", o_path + ".value_id", "value graph is empty")
        vid = _v4_uint(seg["value_id"], len(meta_list) - 1, o_path + ".value_id")
        vm = meta_list[vid]
        if vm.raw_acc:
          raise PackageError(
            "CU_DIRECT_FP32_PASSTHROUGH",
            o_path + ".value_id",
            "direct FP32 chain_acc output is forbidden without narrow_rne",
          )
        if vm.dtype != dtype or vm.shape != tuple(out_dims):
          raise PackageError(
            "CU_OUTPUT_SHAPE",
            o_path + ".value_id",
            f"value_id yields {(vm.dtype, vm.shape)}, expected {(dtype, tuple(out_dims))}",
          )
        _check_segment_node_budget(vid, o_path + ".value_id")
        partitions[b_idx].append((l2_off, l2_off + seg_len))
        output_roots.append(vid)

      for b_idx, spans in partitions.items():
        spans.sort()
        cursor = 0
        for lo, hi in spans:
          if lo != cursor:
            raise PackageError(
              "CU_OUTPUT_COVERAGE", f"bindings[{b_idx}]", "outputs must partition binding exactly"
            )
          cursor = hi
        if cursor != bindings[b_idx]["byte_length"]:
          raise PackageError(
            "CU_OUTPUT_COVERAGE", f"bindings[{b_idx}]", "outputs do not cover binding extent"
          )

    # Reachability from outputs: every declared chain AND every declared chain_acc node MUST be reachable
    reached: set[int] = set()
    walk = list(output_roots)
    while walk:
      cur = walk.pop()
      if cur in reached:
        continue
      reached.add(cur)
      for nxt in _joint_neighbors(cur):
        if nxt not in reached:
          walk.append(nxt)
    for c_idx in range(len(chains)):
      if (n_vals + c_idx) not in reached:
        raise PackageError(
          "CU_DEAD_CHAIN", f"chains[{c_idx}]", "chain is unclaimed or unreachable from outputs"
        )
    required_occs: set[tuple[int, int]] = set()
    for n_idx, c_idx, occ in chain_acc_nodes:
      if n_idx not in reached:
        raise PackageError(
          "CU_DEAD_CHAIN", f"values[{n_idx}]", f"chain_acc({c_idx}, {occ}) is unreachable from outputs"
        )
      required_occs.add((c_idx, occ))

    return cls(
      meta=tuple(meta_list),
      bindings=tuple(bindings),
      chains=tuple(chains),
      chain_inputs=tuple(chain_inputs),
      outputs=tuple(outputs),
      required_chain_occurrences=frozenset(required_occs),
      max_cache_entries=max_cache_entries,
    )


class V4OutputProof:
  """V4 reaching-definition, chain-input, multi-chain confluence, fanout, and delivery verifier."""

  def __init__(
    self,
    policy: dict[str, Any],
    *,
    selection_index: int | None = None,
    max_cache_entries: int = V4_MAX_COORDINATE_CACHE_ENTRIES,
  ) -> None:
    self.policy = policy
    self.selection_index = selection_index
    self.graph = V4ValueGraph.from_policy(
      policy, bindings=policy["bindings"], chains=policy["chains"], max_cache_entries=max_cache_entries
    )
    tables = mode_tables()
    allowed: list[set[int]] = [set() for _ in policy["chains"]]
    for op_row in policy["operations"]:
      if op_row["step"] == "mac":
        c_idx = int(op_row["chain"])
        fam = policy["chains"][c_idx]["family"]
        mode_map = {m["name"]: m for m in tables[fam]["modes"] if m["enabled"] is True}
        mode_info = mode_map.get(op_row["mode"])
        if mode_info is not None:
          allowed[c_idx].add(int(mode_info["tk"]))
    self._allowed_tks: tuple[frozenset[int], ...] = tuple(frozenset(s) for s in allowed)
    self._next_incarnation: list[int] = [1] * len(policy["chains"])
    self.chains: dict[tuple[int, int], dict[str, Any]] = {}
    self.versions: dict[int, dict[str, Any]] = {}
    self.deliveries: list[dict[str, Any]] = []
    self.pending: dict[tuple[int, int], dict[str, Any]] = {}
    self._submitted_moves: set[tuple[int, int]] = set()
    self._delivered_spans: dict[int, list[tuple[int, int]]] = {
      i: [] for i, b in enumerate(policy["bindings"]) if "w" in b["access"]
    }
    self._outputs_by_binding: dict[int, list[tuple[int, int, int, dict[str, Any]]]] = {}
    for o_idx, seg in enumerate(policy["outputs"]):
      off = int(seg["l2_offset"])
      self._outputs_by_binding.setdefault(int(seg["binding"]), []).append(
        (off, off + int(seg["byte_length"]), o_idx, seg)
      )
    for segs in self._outputs_by_binding.values():
      segs.sort()
    self.unread: list[tuple[int, int]] = []

  def ingress_term(
    self,
    action: int,
    occurrence: int,
    l2_byte_offset: int,
    seq: int,
    pc: int,
    *,
    dtype: str = "bf16",
    selected: bool = False,
    selector_binding: int | None = None,
    selector_offset: int | None = None,
  ) -> CoordTerm:
    binding = int(self.policy["actions"][action]["binding"])
    if selected:
      if selector_binding is None or selector_offset is None:
        raise PackageError("CU_SELECTION_SOURCE", f"ELF.text+{pc:#x}", "missing selector metadata")
      term = CoordTerm.binding_select(dtype, binding, l2_byte_offset, selector_binding, selector_offset)
    else:
      term = CoordTerm.binding_in(dtype, binding, l2_byte_offset)
    self.versions[seq] = {
      "op": term.op,
      "pc": pc,
      "action": action,
      "incarnation": occurrence,
      "binding": binding,
      "l2_offset": l2_byte_offset,
    }
    return term

  def literal_term(self, dtype: str, bits: int) -> CoordTerm:
    if dtype == "bf16":
      return CoordTerm.const_bf16(bits)
    if dtype == "fp32":
      return CoordTerm.const_fp32(bits)
    raise PackageError("CU_OUTPUT_DTYPE", "literal_term", f"invalid dtype {dtype!r}")

  def transform_term(self, op: str, args: tuple[CoordTerm, ...], seq: int, pc: int) -> CoordTerm:
    term = CoordTerm.apply(op, args)
    self.versions[seq] = {"op": op, "pc": pc, "dtype": term.dtype}
    return term

  def seed(self, chain: int, incarnation: int, phase_generation: int, seq: int) -> None:
    c_idx = _v4_uint(chain, len(self.policy["chains"]) - 1, "chain")
    if type(incarnation) is not int or incarnation != self._next_incarnation[c_idx]:
      raise PackageError(
        "CU_OUTPUT_ORDER",
        f"chains[{c_idx}]",
        f"expected sequential incarnation {self._next_incarnation[c_idx]}, got {incarnation!r}",
      )
    self._next_incarnation[c_idx] = incarnation + 1
    spec = self.policy["chains"][c_idx]
    key = (c_idx, incarnation - 1)
    self.chains[key] = {
      "phase_generation": phase_generation,
      "logical_chain": c_idx,
      "incarnation": incarnation,
      "seed_seq": seq,
      "last_seq": seq,
      "cursor": 0,
      "k": int(spec["k"]),
      "shape": [int(spec["m"]), int(spec["n"])],
      "masks": [int(spec["m_mask"]), int(spec["n_mask"])],
      "drained_rows": set(),
      "effective_macs": 0,
    }

  def verify_mac(
    self,
    chain: int,
    incarnation: int,
    k: int,
    tk: int,
    a_rows: tuple[tuple[CoordTerm, ...], ...] | list[tuple[CoordTerm, ...]],
    b_rows: tuple[tuple[CoordTerm, ...], ...] | list[tuple[CoordTerm, ...]],
    pc: int,
    seq: int,
  ) -> None:
    c_idx = _v4_uint(chain, len(self.policy["chains"]) - 1, "chain")
    key = (c_idx, incarnation - 1)
    rec = self.chains.get(key)
    if rec is None:
      _reject(pc, f"MAC on unseeded chain {key}")
    if "wait_seq" in rec or rec["drained_rows"]:
      _reject(pc, f"MAC after drain or settle on chain {key}")
    if seq <= rec["last_seq"]:
      _reject(pc, f"non-monotonic MAC seq {seq} <= {rec['last_seq']}")
    if type(tk) is not int or tk not in self._allowed_tks[c_idx]:
      raise PackageError(
        "CU_OPERATION_MODE",
        f"ELF.text+{pc:#x}",
        f"tk={tk!r} not authorized for chain {c_idx} (allowed {sorted(self._allowed_tks[c_idx])})",
      )
    spec = self.policy["chains"][c_idx]
    k_dim = int(spec["k"])
    if k != rec["cursor"] or k + tk > k_dim:
      _reject(pc, f"MAC k={k}, tk={tk} violates cursor={rec['cursor']} / K={k_dim}")
    if spec["source"] == "preload":
      slice_k = int(spec["slice_k"])
      if k // slice_k != (k + tk - 1) // slice_k:
        raise PackageError(
          "CU_SLICE_CROSSING", f"ELF.text+{pc:#x}", f"MAC [{k}, {k + tk}) crosses slice_k={slice_k}"
        )
    ci = self.policy["chain_inputs"][c_idx]
    upstream = self.graph.upstream_chains(int(ci["a"])) | self.graph.upstream_chains(int(ci["b"]))
    for up_key in upstream:
      up_rec = self.chains.get(up_key)
      if up_rec is None or "wait_seq" not in up_rec or up_rec["wait_seq"] >= seq:
        _reject(pc, f"MAC reads unsettled upstream chain {up_key} before END+WAIT")
    if len(a_rows) != tk or len(b_rows) != tk:
      _reject(pc, f"MAC expected {tk} A/B rows, got ({len(a_rows)}, {len(b_rows)})")
    for j in range(tk):
      want_a = self.graph.resolve_chain_input_row(c_idx, "a", k + j, selection_index=self.selection_index)
      want_b = self.graph.resolve_chain_input_row(c_idx, "b", k + j, selection_index=self.selection_index)
      if tuple(a_rows[j]) != want_a:
        _reject(pc, f"chain {c_idx} A row k={k + j} does not match declared value DAG")
      if tuple(b_rows[j]) != want_b:
        _reject(pc, f"chain {c_idx} B row k={k + j} does not match declared value DAG")
    rec["cursor"] = k + tk
    rec["effective_macs"] += tk * int(spec["m"]) * int(spec["n"])
    rec["last_seq"] = seq

  def drain(self, chain: int, incarnation: int, row: int, seq: int, pc: int) -> tuple[CoordTerm, ...]:
    c_idx = _v4_uint(chain, len(self.policy["chains"]) - 1, "chain")
    key = (c_idx, incarnation - 1)
    rec = self.chains.get(key)
    if rec is None:
      _reject(pc, f"drain on unseeded chain {key}")
    if "wait_seq" in rec:
      _reject(pc, f"drain after settle on chain {key}")
    if rec["cursor"] != rec["k"]:
      _reject(pc, f"drain before full K coverage ({rec['cursor']} != {rec['k']})")
    if seq <= rec["last_seq"]:
      _reject(pc, f"non-monotonic drain seq {seq} <= {rec['last_seq']}")
    m_dim, n_dim = rec["shape"]
    if type(row) is not int or not (0 <= row < m_dim) or row in rec["drained_rows"]:
      _reject(pc, f"invalid or duplicate drain row {row!r} for M={m_dim}")
    rec["drained_rows"].add(row)
    rec["last_seq"] = seq
    self.versions[seq] = {
      "op": "chain_acc",
      "pc": pc,
      "chain": c_idx,
      "row": row,
      "seed_seq": rec["seed_seq"],
    }
    return tuple(CoordTerm.chain_acc(c_idx, incarnation - 1, row, col) for col in range(n_dim))

  def settle_chain(self, chain: int, incarnation: int, seq: int) -> None:
    c_idx = _v4_uint(chain, len(self.policy["chains"]) - 1, "chain")
    key = (c_idx, incarnation - 1)
    rec = self.chains.get(key)
    if rec is None or "wait_seq" in rec:
      raise PackageError("CU_OUTPUT_ORDER", f"chains[{c_idx}]", "unseeded or already settled chain")
    m_dim = rec["shape"][0]
    if rec["cursor"] != rec["k"] or len(rec["drained_rows"]) != m_dim:
      raise PackageError("CU_OUTPUT_ORDER", f"chains[{c_idx}]", "cannot settle before full MAC and drain")
    if seq <= rec["last_seq"]:
      raise PackageError("CU_OUTPUT_ORDER", f"chains[{c_idx}]", "non-monotonic settle seq")
    rec["wait_seq"] = seq
    rec["last_seq"] = seq

  def write_output(self, start: int, end: int, drain: bool, pc: int) -> None:
    if any(start < hi and lo < end for lo, hi in self.unread):
      _reject(pc, "in-place overwrite before reading C16")
    if drain:
      self.unread.append((start, end))

  def read_output(self, start: int, end: int) -> None:
    for i in range(len(self.unread) - 1, -1, -1):
      lo, hi = self.unread[i]
      if start < hi and lo < end:
        del self.unread[i]
        if lo < start:
          self.unread.append((lo, start))
        if end < hi:
          self.unread.append((end, hi))

  def submit(
    self,
    action: int,
    incarnation: int,
    frame: int,
    l2: int,
    length: int,
    elements: Iterable[tuple[int, CoordTerm, int, bool]],
    pc: int,
    seq: int,
  ) -> None:
    action_idx = _v4_uint(action, len(self.policy["actions"]) - 1, "action")
    act = self.policy["actions"][action_idx]
    if act.get("kind") != "move" or act.get("direction") != "frame_to_l2":
      _reject(pc, f"action {action_idx} is not an outbound frame_to_l2 MOVE")
    if type(incarnation) is not int or incarnation < 1:
      _reject(pc, f"invalid outbound incarnation {incarnation!r}")
    if type(length) is not int or length <= 0:
      _reject(pc, f"invalid outbound byte length {length!r}")
    move_key = (action_idx, incarnation)
    if move_key in self._submitted_moves:
      _reject(pc, f"duplicate outbound move incarnation {move_key}")
    binding = int(act["binding"])
    if binding not in self._outputs_by_binding:
      _reject(pc, f"outbound submit targets non-writable binding {binding}")
    for prior in self.deliveries:
      start = prior["l2_offset"]
      if prior["binding"] == binding and l2 < start + prior["byte_length"] and start < l2 + length:
        _reject(pc, "overlapping outbound L2 writes")
    segs = self._outputs_by_binding[binding]
    seg_pos = 0
    contributors: set[tuple[int, int]] = set()
    checked_segs: set[int] = set()
    cursor = frame
    runs = 0
    for f_off, term, writer_seq, _vector_store in elements:
      if f_off != cursor:
        _reject(pc, f"non-contiguous element offset {f_off} != expected {cursor}")
      if term.raw_acc:
        raise PackageError(
          "CU_DIRECT_FP32_PASSTHROUGH", f"ELF.text+{pc:#x}", "cannot emit raw chain_acc FP32 to output"
        )
      dest = l2 + (f_off - frame)
      while seg_pos < len(segs) and dest >= segs[seg_pos][1]:
        seg_pos += 1
      if seg_pos >= len(segs) or dest < segs[seg_pos][0]:
        _reject(pc, f"outbound byte {dest} outside declared output segments")
      seg_lo, seg_hi, seg_idx, seg = segs[seg_pos]
      elem_bytes = V4_DTYPES[seg["dtype"]]
      if term.dtype != seg["dtype"]:
        _reject(pc, f"output dtype mismatch at binding {binding} byte {dest}")
      if not 0 < writer_seq < seq:
        _reject(pc, "outbound read has no preceding visible store")
      if seg_idx not in checked_segs:
        for up_key in self.graph.upstream_chains(int(seg["value_id"])):
          up_rec = self.chains.get(up_key)
          if up_rec is None or "wait_seq" not in up_rec or up_rec["wait_seq"] >= seq:
            _reject(pc, f"outbound read before matching chain {up_key} END and WAIT")
          contributors.add((up_key[0], up_key[1] + 1))
        checked_segs.add(seg_idx)
      want = self.graph.resolve_output_element(seg_idx, dest - seg_lo, selection_index=self.selection_index)
      if term != want:
        _reject(pc, f"wrong value, constant or lane at binding {binding} byte {dest}")
      if dest + elem_bytes > seg_hi:
        _reject(pc, f"element straddles segment boundary at byte {dest}")
      cursor += elem_bytes
      runs += 1
    if cursor != frame + length:
      _reject(pc, f"outbound element coverage {cursor - frame} != declared length {length}")
    move = {
      "action": action_idx,
      "incarnation": incarnation,
      "frame_offset": frame,
      "l2_offset": l2,
      "byte_length": length,
      "binding": binding,
      "submit_pc": pc,
      "submit_seq": seq,
      "element_count": runs,
      "chains": [list(key) for key in sorted(contributors)],
    }
    self.deliveries.append(move)
    self._delivered_spans[binding].append((l2, l2 + length))
    self._submitted_moves.add(move_key)
    self.pending[move_key] = move
    self.read_output(frame, frame + length)

  def delivered(self, action: int, incarnation: int, pc: int, seq: int) -> None:
    move = self.pending.pop((action, incarnation), None)
    if move is None or seq <= move["submit_seq"]:
      _reject(pc, "missing, stale or repeated outbound completion")
    move.update(wait_pc=pc, wait_seq=seq)

  def publish(self, pc: int) -> None:
    if self.pending:
      _reject(pc, "outbound move not settled")
    for b_idx, spans in self._delivered_spans.items():
      ordered = sorted(spans)
      cursor = 0
      for lo, hi in ordered:
        if lo != cursor:
          raise PackageError(
            "CU_OUTPUT_COVERAGE", f"ELF.text+{pc:#x}", f"binding {b_idx} gap/overlap at {cursor}"
          )
        cursor = hi
      if cursor != int(self.policy["bindings"][b_idx]["byte_length"]):
        raise PackageError("CU_OUTPUT_COVERAGE", f"ELF.text+{pc:#x}", f"binding {b_idx} output incomplete")
    if self.graph.required_chain_occurrences != set(self.chains.keys()) or any(
      "wait_seq" not in c or c["cursor"] != c["k"] for c in self.chains.values()
    ):
      raise PackageError("CU_CHAIN_OUTPUT_INCOMPLETE", f"ELF.text+{pc:#x}", "unsettled or unclaimed chain")

  def report(self) -> dict[str, Any]:
    out_chains = []
    for key in sorted(self.chains):
      rec = self.chains[key]
      out_chains.append(
        {
          "phase_generation": rec["phase_generation"],
          "logical_chain": rec["logical_chain"],
          "incarnation": rec["incarnation"],
          "seed_seq": rec["seed_seq"],
          "wait_seq": rec.get("wait_seq"),
          "k": rec["k"],
          "shape": rec["shape"],
          "masks": rec["masks"],
          "effective_macs": rec["effective_macs"],
        }
      )
    return {
      "schema": "cn_cu_v4_value_proof/v1",
      "output_chains": out_chains,
      "total_effective_macs": sum(c["effective_macs"] for c in out_chains),
      "deliveries": self.deliveries,
      "value_versions": {str(seq): node for seq, node in self.versions.items()},
      "graph_summary": {
        "value_nodes": self.graph.node_count,
        "required_chains": [list(k) for k in sorted(self.graph.required_chain_occurrences)],
      },
      "cache_stats": {
        "max_entries": self.graph.max_cache_entries,
        "size": self.graph.cache_size,
        "hits": self.graph.cache_hits,
        "misses": self.graph.cache_misses,
        "evictions": self.graph.cache_evictions,
      },
    }
