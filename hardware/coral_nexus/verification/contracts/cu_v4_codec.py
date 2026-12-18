"""Independent reference encoder, decoder, and dual-slot validator for CU policy/exec v4."""

from __future__ import annotations

import hashlib
import json
import struct
from dataclasses import dataclass
from typing import Any

POLICY_V4_SCHEMA = "cn_cu_setup_policy/v4"
EXEC_V4_SCHEMA = "cn_cu_exec/v4"
PROGRESS_V7_SCHEMA = "cn_cu_progress_audit/v7"

ENVELOPE_MAX_BYTES = 8192
ENVELOPE_HEADER_BYTES = 304
POLICY_MAX_BYTES = ENVELOPE_MAX_BYTES - ENVELOPE_HEADER_BYTES  # 7888
SLOT_TEXT_MAX_BYTES = 4096
FRAME_MAX_BYTES = 31744

HEADER_WORDS = 13
BINDING_WORDS = 3
ACTION_WORDS = 14
OPERATION_WORDS = 8
VIEW_WORDS = 6
CHAIN_WORDS = 24
SOURCE_LOCK_WORDS = 8

MAX_BINDINGS = 32
MAX_ACTIONS = 32
MAX_OPERATIONS = 32
MAX_VIEWS = 32
MAX_CHAINS = 10
MAX_SOURCE_LOCKS = 32
MAX_VALUES = 128
MAX_OUTPUTS = 32
MAX_EXPR_DEPTH = 16
MAX_NODES_PER_SEGMENT = 32

MIN_TABLE_WORDS = 36
MAX_TABLE_WORDS = 1501
MAX_TABLE_BYTES = MAX_TABLE_WORDS * 8  # 12008

U32_MAX = (1 << 32) - 1
U64_MAX = (1 << 64) - 1

HEADER_STRUCT = struct.Struct("<13Q")
BINDING_STRUCT = struct.Struct("<3Q")
ACTION_STRUCT = struct.Struct("<14Q")
OPERATION_STRUCT = struct.Struct("<8Q")
VIEW_STRUCT = struct.Struct("<6Q")
CHAIN_STRUCT = struct.Struct("<24Q")
SOURCE_LOCK_STRUCT = struct.Struct("<8Q")

REQUIRED_POLICY_FIELDS = frozenset(
  {
    "schema",
    "target_sha256",
    "entry_class",
    "frame_bytes",
    "bindings",
    "actions",
    "events",
    "task_pairs",
    "operations",
    "views",
    "chains",
    "values",
    "chain_inputs",
    "outputs",
    "last_use",
  }
)

SUPPORTED_TARGETS: dict[str, tuple[int, int, str]] = {
  # target_name: (N, task_limit, capabilities_sha256)
  "cu_c2_n1": (1, 1, "2c24d3c6b5a5d65320acad20b944607f28aa4e7ab383a15314cf3b823c73689c"),
  "cu_c2_n2": (2, 1, "e05c18e205def63a7f6d5bbc5cfd838a51aa95e185e886c754a81d23474a841b"),
  "cu_c2_n3": (3, 2, "de4a9e855d01f4dd674d6dae1048ea4f5c089b81f74f78a44a02985e5a65d80e"),
  "cu_c2_n4": (4, 2, "0044fb9c7bdbc9db2c9e69e1112816cdbc5ea0bdcb22a0e43864eef39c257d7d"),
}

MODE_TABLE: dict[str, dict[str, dict[str, tuple[int, int]]]] = {
  "reference": {
    "seed": {"FP32-MAC": (16417, 210)},
    "drain": {"FP32-MAC": (16417, 210)},
    "mac": {"BF16-MAC-TK1": (16418, 457), "BF16-MAC-TK2": (16450, 457)},
  },
  "c048_tm12": {
    "seed": {"FP32-TAIL": (12321, 210)},
    "drain": {"FP32-TAIL": (12321, 210)},
    "mac": {"BF16-TAIL": (12322, 457)},
  },
}

FAMILY_BOUNDS: dict[str, tuple[int, int, int]] = {"reference": (0, 16, 16), "c048_tm12": (1, 12, 16)}

DTYPES: dict[str, int] = {"bf16": 2, "fp32": 4}
LAYOUTS = frozenset({"contiguous_row_major", "k_major", "vector_1d"})
VALUE_OPS_UNARY_NUM = frozenset({"widen_bf16_fp32", "narrow_rne"})
VALUE_OPS_BINARY_NUM = frozenset({"fadd", "fsub", "fmul", "fdiv", "fmax"})


class V4ContractError(ValueError):
  """Typed refusal raised when a v4 policy, table, or staging batch violates contract."""

  def __init__(self, code: str, detail: str) -> None:
    self.code = code
    self.detail = detail
    super().__init__(f"{code}: {detail}")


def canonical_policy_bytes(policy: dict[str, Any]) -> bytes:
  return json.dumps(policy, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def table_words(b: int, a: int, o: int, v: int, c: int, s: int) -> int:
  return (
    HEADER_WORDS
    + BINDING_WORDS * b
    + ACTION_WORDS * a
    + OPERATION_WORDS * o
    + VIEW_WORDS * v
    + CHAIN_WORDS * c
    + SOURCE_LOCK_WORDS * s
  )


def _int_in(val: Any, lo: int, hi: int, code: str, label: str) -> int:
  if type(val) is not int or not (lo <= val <= hi):
    raise V4ContractError(code, f"{label} requires int in [{lo}, {hi}], got {val!r}")
  return val


def _bool_val(val: Any, code: str, label: str) -> bool:
  if type(val) is not bool:
    raise V4ContractError(code, f"{label} requires bool, got {val!r}")
  return val


def _fits_interval(off: int, length: int, limit: int, code: str, label: str) -> None:
  if off < 0 or length <= 0 or off > limit or length > limit - off:
    raise V4ContractError(code, f"{label} [{off}, +{length}) overflows limit {limit}")


def _validate_values_and_outputs(
  policy: dict[str, Any], bindings: list[dict[str, Any]], chains: list[dict[str, Any]]
) -> None:
  values = policy["values"]
  if not isinstance(values, list) or len(values) > MAX_VALUES:
    raise V4ContractError("CU_POLICY_CAPACITY", f"values must be list of len <= {MAX_VALUES}")
  chain_inputs = policy["chain_inputs"]
  if not isinstance(chain_inputs, list) or len(chain_inputs) != len(chains):
    raise V4ContractError("CU_POLICY_VERSION", "chain_inputs must be 1:1 with chains")

  # Lazy metadata per value node: (dtype, shape_tuple, depth, raw_acc) — O(len(values)), never O(M*N*K)
  meta: list[tuple[str, tuple[int, ...], int, bool]] = []
  for idx, node in enumerate(values):
    if not isinstance(node, dict) or not isinstance(node.get("op"), str):
      raise V4ContractError("CU_OUTPUT_OP", f"values[{idx}] missing op")
    op = node["op"]
    if op == "binding_in":
      if set(node) != {"op", "binding", "offset", "byte_length", "dtype", "layout", "shape"}:
        raise V4ContractError("CU_TABLE", f"values[{idx}] bad binding_in fields")
      b_idx = _int_in(node.get("binding"), 0, len(bindings) - 1, "CU_RANGE", f"values[{idx}].binding")
      if "r" not in bindings[b_idx]["access"]:
        raise V4ContractError("CU_PERMISSION", f"values[{idx}] binding not readable")
      off = _int_in(node.get("offset"), 0, U32_MAX, "CU_RANGE", f"values[{idx}].offset")
      blen = _int_in(node.get("byte_length"), 1, U32_MAX, "CU_RANGE", f"values[{idx}].byte_length")
      _fits_interval(off, blen, bindings[b_idx]["byte_length"], "CU_OVERFLOW", f"values[{idx}]")
      dtype = node.get("dtype")
      if dtype not in DTYPES:
        raise V4ContractError("CU_OUTPUT_DTYPE", f"values[{idx}].dtype invalid")
      layout = node.get("layout")
      if layout not in LAYOUTS:
        raise V4ContractError("CU_OUTPUT_LAYOUT", f"values[{idx}].layout invalid")
      shape_raw = node.get("shape")
      if not isinstance(shape_raw, list) or not shape_raw:
        raise V4ContractError("CU_OUTPUT_SHAPE", f"values[{idx}].shape invalid")
      prod = 1
      dims: list[int] = []
      for d in shape_raw:
        di = _int_in(d, 1, U32_MAX, "CU_OUTPUT_SHAPE", f"values[{idx}].shape[]")
        prod *= di
        if prod * DTYPES[dtype] > blen:
          raise V4ContractError("CU_OVERFLOW", f"values[{idx}] shape*dtype exceeds byte_length")
        dims.append(di)
      if prod * DTYPES[dtype] != blen:
        raise V4ContractError("CU_OUTPUT_SHAPE", f"values[{idx}] shape*dtype != byte_length")
      meta.append((dtype, tuple(dims), 1, False))
    elif op == "binding_select":
      if set(node) != {
        "op",
        "binding",
        "offsets",
        "slice_bytes",
        "dtype",
        "shape",
        "layout",
        "selector_binding",
        "selector_offset",
      }:
        raise V4ContractError("CU_TABLE", f"values[{idx}] bad binding_select fields")
      b_idx = _int_in(node.get("binding"), 0, len(bindings) - 1, "CU_RANGE", f"values[{idx}].binding")
      sb_idx = _int_in(
        node.get("selector_binding"), 0, len(bindings) - 1, "CU_RANGE", f"values[{idx}].selector_binding"
      )
      if "r" not in bindings[b_idx]["access"] or "r" not in bindings[sb_idx]["access"]:
        raise V4ContractError("CU_PERMISSION", f"values[{idx}] binding_select requires readable bindings")
      soff = _int_in(node.get("selector_offset"), 0, U32_MAX, "CU_RANGE", f"values[{idx}].selector_offset")
      _fits_interval(soff, 2, bindings[sb_idx]["byte_length"], "CU_OVERFLOW", f"values[{idx}].selector")
      sbytes = _int_in(node.get("slice_bytes"), 1, U32_MAX, "CU_RANGE", f"values[{idx}].slice_bytes")
      offsets = node.get("offsets")
      if not isinstance(offsets, list) or not offsets:
        raise V4ContractError("CU_SELECTION_DOMAIN", f"values[{idx}].offsets empty")
      for o_raw in offsets:
        oo = _int_in(o_raw, 0, U32_MAX, "CU_RANGE", f"values[{idx}].offsets[]")
        _fits_interval(oo, sbytes, bindings[b_idx]["byte_length"], "CU_OVERFLOW", f"values[{idx}].slice")
      dtype = node.get("dtype")
      if dtype not in DTYPES:
        raise V4ContractError("CU_OUTPUT_DTYPE", f"values[{idx}].dtype invalid")
      if node.get("layout") not in LAYOUTS:
        raise V4ContractError("CU_OUTPUT_LAYOUT", f"values[{idx}].layout invalid")
      shape_raw = node.get("shape")
      if not isinstance(shape_raw, list) or not shape_raw:
        raise V4ContractError("CU_OUTPUT_SHAPE", f"values[{idx}].shape invalid")
      prod = 1
      dims = []
      for d in shape_raw:
        di = _int_in(d, 1, U32_MAX, "CU_OUTPUT_SHAPE", f"values[{idx}].shape[]")
        prod *= di
        if prod * DTYPES[dtype] > sbytes:
          raise V4ContractError("CU_OVERFLOW", f"values[{idx}] shape*dtype exceeds slice_bytes")
        dims.append(di)
      if prod * DTYPES[dtype] != sbytes:
        raise V4ContractError("CU_OUTPUT_SHAPE", f"values[{idx}] shape*dtype != slice_bytes")
      meta.append((dtype, tuple(dims), 1, False))
    elif op == "const_fp32":
      if set(node) != {"op", "bits"}:
        raise V4ContractError("CU_TABLE", f"values[{idx}] bad const_fp32 fields")
      _int_in(node.get("bits"), 0, U32_MAX, "CU_RANGE", f"values[{idx}].bits")
      meta.append(("fp32", (), 1, False))
    elif op == "const_bf16":
      if set(node) != {"op", "bits"}:
        raise V4ContractError("CU_TABLE", f"values[{idx}] bad const_bf16 fields")
      _int_in(node.get("bits"), 0, 0xFFFF, "CU_RANGE", f"values[{idx}].bits")
      meta.append(("bf16", (), 1, False))
    elif op == "chain_acc":
      if set(node) != {"op", "chain", "occurrence"}:
        raise V4ContractError("CU_TABLE", f"values[{idx}] bad chain_acc fields")
      c_idx = _int_in(node.get("chain"), 0, len(chains) - 1, "CU_OUTPUT_CHAIN_ACC", f"values[{idx}].chain")
      _int_in(node.get("occurrence"), 0, U32_MAX, "CU_OUTPUT_CHAIN_ACC", f"values[{idx}].occurrence")
      meta.append(("fp32", (chains[c_idx]["m"], chains[c_idx]["n"]), 1, True))
    elif op in ("copy", "layout_map", "transpose"):
      expected_keys = {"op", "in", "layout"} if op == "layout_map" else {"op", "in"}
      if set(node) != expected_keys:
        raise V4ContractError("CU_TABLE", f"values[{idx}] bad {op} fields")
      ins = node.get("in")
      if not isinstance(ins, list) or len(ins) != 1:
        raise V4ContractError("CU_OUTPUT_ARITY", f"values[{idx}] {op} expects 1 input")
      src = _int_in(ins[0], 0, idx - 1, "CU_EVENT_CYCLE", f"values[{idx}].in[0] must be < {idx}")
      dt, sh, dep, is_raw_acc = meta[src]
      if dep + 1 > MAX_EXPR_DEPTH:
        raise V4ContractError("CU_OUTPUT_EXPR_DEPTH", f"values[{idx}] exceeds max depth {MAX_EXPR_DEPTH}")
      if op == "layout_map" and node.get("layout") not in LAYOUTS:
        raise V4ContractError("CU_OUTPUT_LAYOUT", f"values[{idx}].layout invalid")
      if op == "transpose":
        if is_raw_acc:
          raise V4ContractError(
            "CU_DIRECT_FP32_PASSTHROUGH", f"values[{idx}] transpose cannot consume raw chain_acc FP32"
          )
        if len(sh) != 2:
          raise V4ContractError("CU_OUTPUT_SHAPE", f"values[{idx}] transpose requires 2D shape")
        sh = (sh[1], sh[0])
      meta.append((dt, sh, dep + 1, is_raw_acc if op in ("copy", "layout_map") else False))
    elif op == "concat":
      if set(node) != {"op", "in", "axis"}:
        raise V4ContractError("CU_TABLE", f"values[{idx}] bad concat fields")
      ins = node.get("in")
      if not isinstance(ins, list) or len(ins) < 2:
        raise V4ContractError("CU_OUTPUT_ARITY", f"values[{idx}] concat expects >= 2 inputs")
      axis = _int_in(node.get("axis"), 0, 1, "CU_OUTPUT_SHAPE", f"values[{idx}].axis")
      c_dt: str | None = None
      other_dim: int | None = None
      sum_dim = 0
      max_dep = 0
      for raw_i in ins:
        src = _int_in(raw_i, 0, idx - 1, "CU_EVENT_CYCLE", f"values[{idx}].in[] must be < {idx}")
        dt, sh, dep, is_raw_acc = meta[src]
        if is_raw_acc:
          raise V4ContractError(
            "CU_DIRECT_FP32_PASSTHROUGH", f"values[{idx}] concat cannot consume raw chain_acc FP32"
          )
        if len(sh) != 2:
          raise V4ContractError("CU_OUTPUT_SHAPE", f"values[{idx}] concat requires 2D inputs")
        if c_dt is None:
          c_dt = dt
          other_dim = sh[1 - axis]
        elif dt != c_dt or sh[1 - axis] != other_dim:
          raise V4ContractError("CU_OUTPUT_SHAPE", f"values[{idx}] concat dtype/non-axis mismatch")
        sum_dim += sh[axis]
        if sum_dim > U32_MAX:
          raise V4ContractError("CU_OVERFLOW", f"values[{idx}] concat extent overflow")
        max_dep = max(max_dep, dep)
      assert c_dt is not None and other_dim is not None
      if max_dep + 1 > MAX_EXPR_DEPTH:
        raise V4ContractError("CU_OUTPUT_EXPR_DEPTH", f"values[{idx}] exceeds max depth")
      out_sh = (sum_dim, other_dim) if axis == 0 else (other_dim, sum_dim)
      meta.append((c_dt, out_sh, max_dep + 1, False))
    elif op in VALUE_OPS_UNARY_NUM:
      if set(node) != {"op", "in"}:
        raise V4ContractError("CU_TABLE", f"values[{idx}] bad {op} fields")
      ins = node.get("in")
      if not isinstance(ins, list) or len(ins) != 1:
        raise V4ContractError("CU_OUTPUT_ARITY", f"values[{idx}] {op} expects 1 input")
      src = _int_in(ins[0], 0, idx - 1, "CU_EVENT_CYCLE", f"values[{idx}].in[0] must be < {idx}")
      dt, sh, dep, is_raw_acc = meta[src]
      if op == "widen_bf16_fp32" and is_raw_acc:
        raise V4ContractError(
          "CU_DIRECT_FP32_PASSTHROUGH", f"values[{idx}] widen cannot consume raw chain_acc FP32"
        )
      exp_in, exp_out = ("bf16", "fp32") if op == "widen_bf16_fp32" else ("fp32", "bf16")
      if dt != exp_in:
        raise V4ContractError("CU_OUTPUT_DTYPE", f"values[{idx}] {op} expects {exp_in}, got {dt}")
      if dep + 1 > MAX_EXPR_DEPTH:
        raise V4ContractError("CU_OUTPUT_EXPR_DEPTH", f"values[{idx}] exceeds max depth")
      meta.append((exp_out, sh, dep + 1, False))
    elif op in VALUE_OPS_BINARY_NUM or op == "fmacc":
      if set(node) != {"op", "in"}:
        raise V4ContractError("CU_TABLE", f"values[{idx}] bad {op} fields")
      arity = 3 if op == "fmacc" else 2
      ins = node.get("in")
      if not isinstance(ins, list) or len(ins) != arity:
        raise V4ContractError("CU_OUTPUT_ARITY", f"values[{idx}] {op} expects {arity} inputs")
      out_sh_opt: tuple[int, ...] | None = None
      max_dep = 0
      for raw_i in ins:
        src = _int_in(raw_i, 0, idx - 1, "CU_EVENT_CYCLE", f"values[{idx}].in[] must be < {idx}")
        dt, sh, dep, is_raw_acc = meta[src]
        if is_raw_acc:
          raise V4ContractError(
            "CU_DIRECT_FP32_PASSTHROUGH", f"values[{idx}] {op} cannot consume raw chain_acc FP32"
          )
        if dt != "fp32":
          raise V4ContractError("CU_OUTPUT_DTYPE", f"values[{idx}] {op} expects fp32")
        if sh != ():
          if out_sh_opt is None:
            out_sh_opt = sh
          elif out_sh_opt != sh:
            raise V4ContractError("CU_OUTPUT_SHAPE", f"values[{idx}] {op} shape mismatch")
        max_dep = max(max_dep, dep)
      if max_dep + 1 > MAX_EXPR_DEPTH:
        raise V4ContractError("CU_OUTPUT_EXPR_DEPTH", f"values[{idx}] exceeds max depth")
      meta.append(("fp32", out_sh_opt or (), max_dep + 1, False))
    else:
      raise V4ContractError("CU_OUTPUT_OP", f"unsupported value op {op!r}")

  def _count_segment_nodes(root_vid: int, label: str) -> None:
    visited_seg: set[int] = set()
    stack = [root_vid]
    while stack:
      cur = stack.pop()
      if cur in visited_seg:
        continue
      visited_seg.add(cur)
      if len(visited_seg) > MAX_NODES_PER_SEGMENT:
        raise V4ContractError(
          "CU_POLICY_CAPACITY", f"{label} exceeds MAX_NODES_PER_SEGMENT ({MAX_NODES_PER_SEGMENT})"
        )
      node_c = values[cur]
      if "in" in node_c:
        for child in node_c["in"]:
          stack.append(int(child))

  # Check chain_inputs 1:1 with chains and shape/dtype
  for c_idx, ci in enumerate(chain_inputs):
    if not isinstance(ci, dict) or set(ci) != {"a", "b", "a_src", "b_src"}:
      raise V4ContractError("CU_POLICY_VERSION", f"chain_inputs[{c_idx}] bad fields")
    a_id = _int_in(ci["a"], 0, len(values) - 1, "CU_RANGE", f"chain_inputs[{c_idx}].a")
    b_id = _int_in(ci["b"], 0, len(values) - 1, "CU_RANGE", f"chain_inputs[{c_idx}].b")
    if ci["a_src"] not in ("external", "local") or ci["b_src"] not in ("external", "local"):
      raise V4ContractError("CU_CHAIN_SOURCE", f"chain_inputs[{c_idx}] bad producer kind")
    ch = chains[c_idx]
    if meta[a_id][0] != "bf16" or meta[a_id][1] != (ch["k"], ch["m"]):
      raise V4ContractError(
        "CU_OUTPUT_SHAPE",
        f"chain_inputs[{c_idx}].a expects bf16 {(ch['k'], ch['m'])}, got {meta[a_id][:2]}",
      )
    if meta[b_id][0] != "bf16" or meta[b_id][1] != (ch["k"], ch["n"]):
      raise V4ContractError(
        "CU_OUTPUT_SHAPE",
        f"chain_inputs[{c_idx}].b expects bf16 {(ch['k'], ch['n'])}, got {meta[b_id][:2]}",
      )
    _count_segment_nodes(a_id, f"chain_inputs[{c_idx}].a")
    _count_segment_nodes(b_id, f"chain_inputs[{c_idx}].b")

  # Joint values + chain_inputs + chain_acc acyclicity DFS
  n_vals = len(values)
  total_nodes = n_vals + len(chains)
  color = [0] * total_nodes  # 0=unvisited, 1=visiting, 2=done

  def _neighbors(nid: int) -> list[int]:
    if nid < n_vals:
      node_n = values[nid]
      if node_n["op"] == "chain_acc":
        return [n_vals + int(node_n["chain"])]
      if "in" in node_n:
        return [int(x) for x in node_n["in"]]
      return []
    c_i = nid - n_vals
    return [int(chain_inputs[c_i]["a"]), int(chain_inputs[c_i]["b"])]

  for start in range(total_nodes):
    if color[start] != 0:
      continue
    dfs_stack: list[tuple[int, int]] = [(start, 0)]
    color[start] = 1
    while dfs_stack:
      u, nb_i = dfs_stack[-1]
      nbs = _neighbors(u)
      if nb_i < len(nbs):
        dfs_stack[-1] = (u, nb_i + 1)
        nxt = nbs[nb_i]
        if color[nxt] == 1:
          raise V4ContractError("CU_EVENT_CYCLE", "joint value/chain_inputs graph contains cycle")
        if color[nxt] == 0:
          color[nxt] = 1
          dfs_stack.append((nxt, 0))
      else:
        color[u] = 2
        dfs_stack.pop()

  # Check outputs exact zero-gap, zero-overlap partition per writable binding
  outputs = policy["outputs"]
  if not isinstance(outputs, list) or len(outputs) > MAX_OUTPUTS:
    raise V4ContractError("CU_POLICY_CAPACITY", "outputs exceeds capacity")
  per_binding: dict[int, list[tuple[int, int]]] = {}
  output_roots: list[int] = []
  for o_idx, seg in enumerate(outputs):
    if not isinstance(seg, dict) or set(seg) != {
      "binding",
      "l2_offset",
      "byte_length",
      "dtype",
      "layout",
      "shape",
      "value_id",
    }:
      raise V4ContractError("CU_OUTPUT_COVERAGE", f"outputs[{o_idx}] bad fields")
    b_idx = _int_in(seg["binding"], 0, len(bindings) - 1, "CU_RANGE", f"outputs[{o_idx}].binding")
    if "w" not in bindings[b_idx]["access"]:
      raise V4ContractError("CU_PERMISSION", f"outputs[{o_idx}] targets non-writable binding")
    off = _int_in(seg["l2_offset"], 0, U32_MAX, "CU_RANGE", f"outputs[{o_idx}].l2_offset")
    blen = _int_in(seg["byte_length"], 1, U32_MAX, "CU_RANGE", f"outputs[{o_idx}].byte_length")
    _fits_interval(off, blen, bindings[b_idx]["byte_length"], "CU_OVERFLOW", f"outputs[{o_idx}]")
    dtype = seg["dtype"]
    if dtype not in DTYPES or seg["layout"] not in LAYOUTS:
      raise V4ContractError("CU_OUTPUT_DTYPE", f"outputs[{o_idx}] bad dtype/layout")
    vid = _int_in(seg["value_id"], 0, len(values) - 1, "CU_RANGE", f"outputs[{o_idx}].value_id")
    if meta[vid][3]:
      raise V4ContractError(
        "CU_DIRECT_FP32_PASSTHROUGH", f"outputs[{o_idx}] cannot emit raw chain_acc FP32 without narrow_rne"
      )
    _count_segment_nodes(vid, f"outputs[{o_idx}]")
    sh = tuple(_int_in(d, 1, U32_MAX, "CU_OUTPUT_SHAPE", "outputs.shape[]") for d in seg["shape"])
    if meta[vid][0] != dtype or meta[vid][1] != sh:
      raise V4ContractError("CU_OUTPUT_SHAPE", f"outputs[{o_idx}] value_id mismatch")
    prod = 1
    for d in sh:
      prod *= d
    if prod * DTYPES[dtype] != blen:
      raise V4ContractError("CU_OUTPUT_SHAPE", f"outputs[{o_idx}] byte_length mismatch")
    per_binding.setdefault(b_idx, []).append((off, off + blen))
    output_roots.append(vid)

  # Every declared chain MUST be reachable from outputs through real consumption paths
  if chains:
    reached_nodes: set[int] = set()
    walk = list(output_roots)
    while walk:
      cur = walk.pop()
      if cur in reached_nodes:
        continue
      reached_nodes.add(cur)
      for nxt in _neighbors(cur):
        if nxt not in reached_nodes:
          walk.append(nxt)
    for c_idx in range(len(chains)):
      if (n_vals + c_idx) not in reached_nodes:
        raise V4ContractError("CU_DEAD_CHAIN", f"chains[{c_idx}] is unclaimed or unreachable from outputs")

  for b_idx, b in enumerate(bindings):
    if "w" in b["access"]:
      spans = sorted(per_binding.get(b_idx, []))
      cursor = 0
      for lo, hi in spans:
        if lo != cursor:
          raise V4ContractError("CU_OUTPUT_COVERAGE", f"binding {b_idx} output gap/overlap at {cursor}")
        cursor = hi
      if cursor != b["byte_length"]:
        raise V4ContractError("CU_OUTPUT_COVERAGE", f"binding {b_idx} output incomplete")


def validate_v4_policy(
  policy: dict[str, Any], *, target_name: str, text_bytes: int, stack_low: int = 0, stack_top: int = 0
) -> bytes:
  """Validate a cn_cu_setup_policy/v4 dict and return its canonical UTF-8 bytes (<= 7888 B)."""
  if target_name not in SUPPORTED_TARGETS:
    raise V4ContractError("CU_TARGET", f"unsupported v4 target {target_name!r}")
  n_inst, task_limit, cap_sha = SUPPORTED_TARGETS[target_name]
  if not isinstance(policy, dict):
    raise V4ContractError("CU_TABLE", "policy must be a dict")
  if policy.get("schema") != POLICY_V4_SCHEMA:
    raise V4ContractError("CU_POLICY_VERSION", f"expected {POLICY_V4_SCHEMA}, got {policy.get('schema')!r}")
  if set(policy) != REQUIRED_POLICY_FIELDS:
    raise V4ContractError("CU_POLICY_VERSION", f"policy fields mismatch: {sorted(set(policy))}")
  raw = canonical_policy_bytes(policy)
  if not (1 <= len(raw) <= POLICY_MAX_BYTES):
    raise V4ContractError(
      "CU_POLICY_CAPACITY", f"canonical policy bytes {len(raw)} exceeds limit {POLICY_MAX_BYTES}"
    )
  if policy["target_sha256"] != cap_sha:
    raise V4ContractError("CU_TARGET", "target_sha256 mismatch")
  if policy["entry_class"] != "cu_frame":
    raise V4ContractError("CU_ENTRY_CLASS", "entry_class must be cu_frame")
  _int_in(text_bytes, 4, SLOT_TEXT_MAX_BYTES, "CU_SLOT_LAYOUT", "text_bytes")
  if text_bytes % 4 != 0:
    raise V4ContractError("CU_SLOT_LAYOUT", "text_bytes must be 4-byte aligned")
  frame_bytes = _int_in(policy["frame_bytes"], 1, FRAME_MAX_BYTES, "CU_FRAME_RESOURCE", "frame_bytes")
  if stack_low < 0 or stack_top < stack_low or stack_top > frame_bytes or (stack_top & 15):
    raise V4ContractError("CU_STACK", "invalid stack bounds")
  if stack_low == stack_top and stack_top != 0:
    raise V4ContractError("CU_STACK", "empty stack must encode 0..0")

  bindings = policy["bindings"]
  actions = policy["actions"]
  events = policy["events"]
  operations = policy["operations"]
  views = policy["views"]
  chains = policy["chains"]
  task_pairs = _int_in(policy["task_pairs"], 0, task_limit, "CU_RANGE", "task_pairs")

  if not isinstance(bindings, list) or not (1 <= len(bindings) <= MAX_BINDINGS):
    raise V4ContractError("CU_POLICY_CAPACITY", "invalid bindings count")
  if not isinstance(actions, list) or not (len(bindings) <= len(actions) <= MAX_ACTIONS):
    raise V4ContractError("CU_POLICY_CAPACITY", "invalid actions count")
  if not isinstance(events, list) or len(events) != len(actions):
    raise V4ContractError("CU_EVENT_PRODUCER", "events must be 1:1 with actions")
  if not isinstance(views, list) or not (1 <= len(views) <= MAX_VIEWS):
    raise V4ContractError("CU_POLICY_CAPACITY", "invalid views count")
  if not isinstance(chains, list) or len(chains) > MAX_CHAINS:
    raise V4ContractError("CU_POLICY_CAPACITY", "invalid chains count")
  if not isinstance(operations, list) or len(operations) > MAX_OPERATIONS:
    raise V4ContractError("CU_POLICY_CAPACITY", "invalid operations count")

  seen_names: set[str] = set()
  for i, b in enumerate(bindings):
    if not isinstance(b, dict) or set(b) != {"name", "access", "byte_length"}:
      raise V4ContractError("CU_TABLE", f"bindings[{i}] bad fields")
    if not isinstance(b["name"], str) or not b["name"] or b["name"] in seen_names:
      raise V4ContractError("CU_BINDING_NAME", f"bindings[{i}] bad/dup name")
    seen_names.add(b["name"])
    if b["access"] not in ("r", "w", "rw"):
      raise V4ContractError("CU_PERMISSION", f"bindings[{i}] bad access")
    _int_in(b["byte_length"], 1, 1 << 32, "CU_RANGE", f"bindings[{i}].byte_length")

  # Validate views
  for i, v in enumerate(views):
    if not isinstance(v, dict) or set(v) != {
      "offset",
      "byte_length",
      "pc_begin",
      "pc_end",
      "readable",
      "writable",
    }:
      raise V4ContractError("CU_TABLE", f"views[{i}] bad fields")
    off = _int_in(v["offset"], 0, U32_MAX, "CU_RANGE", f"views[{i}].offset")
    blen = _int_in(v["byte_length"], 1, U32_MAX, "CU_RANGE", f"views[{i}].byte_length")
    _fits_interval(off, blen, frame_bytes, "CU_VIEW_RANGE", f"views[{i}]")
    if stack_low < stack_top and off < stack_top and stack_low < off + blen:
      raise V4ContractError("CU_STACK_OVERLAP", f"views[{i}] overlaps stack")
    pcb = _int_in(v["pc_begin"], 0, text_bytes - 4, "CU_VIEW_PC", f"views[{i}].pc_begin")
    pce = _int_in(v["pc_end"], pcb + 4, text_bytes, "CU_VIEW_PC", f"views[{i}].pc_end")
    if (pcb | pce) & 3:
      raise V4ContractError("CU_VIEW_PC", f"views[{i}] pc misaligned")
    r_flag = _bool_val(v["readable"], "CU_VIEW", f"views[{i}].readable")
    w_flag = _bool_val(v["writable"], "CU_VIEW", f"views[{i}].writable")
    if not (r_flag or w_flag):
      raise V4ContractError("CU_VIEW", f"views[{i}] must be readable or writable")

  # Validate actions and events DAG
  produced: set[int] = set()
  used_bindings: set[int] = set()
  phase_actions: list[dict[str, Any]] = []
  chain_actions: list[dict[str, Any]] = []
  for i, act in enumerate(actions):
    if not isinstance(act, dict) or not isinstance(act.get("kind"), str):
      raise V4ContractError("CU_ACTION_KIND", f"actions[{i}] missing kind")
    kind = act["kind"]
    ev = _int_in(act.get("event"), 0, len(actions) - 1, "CU_EVENT_PRODUCER", f"actions[{i}].event")
    if ev in produced:
      raise V4ContractError("CU_EVENT_PRODUCER", f"duplicate event producer {ev}")
    produced.add(ev)
    if kind == "move":
      if set(act) != {
        "kind",
        "carrier",
        "binding",
        "direction",
        "l2_offset",
        "frame_offset",
        "byte_length",
        "event",
      }:
        raise V4ContractError("CU_TABLE", f"actions[{i}] bad move fields")
      if act["carrier"] not in ("static_index", "dynamic_range"):
        raise V4ContractError("CU_MOVE_CARRIER", f"actions[{i}] bad carrier")
      b_idx = _int_in(act["binding"], 0, len(bindings) - 1, "CU_RANGE", f"actions[{i}].binding")
      direction = act["direction"]
      if direction not in ("l2_to_frame", "frame_to_l2"):
        raise V4ContractError("CU_ACTION_KIND", f"actions[{i}] bad direction")
      need = "r" if direction == "l2_to_frame" else "w"
      if need not in bindings[b_idx]["access"]:
        raise V4ContractError("CU_PERMISSION", f"actions[{i}] direction/access mismatch")
      l2_off = _int_in(act["l2_offset"], 0, U32_MAX, "CU_RANGE", f"actions[{i}].l2_offset")
      fr_off = _int_in(act["frame_offset"], 0, U32_MAX, "CU_RANGE", f"actions[{i}].frame_offset")
      blen = _int_in(act["byte_length"], 1, U32_MAX, "CU_RANGE", f"actions[{i}].byte_length")
      if (l2_off | fr_off | blen) & 1:
        raise V4ContractError("CU_MOVE_ALIGN", f"actions[{i}] must be BF16 aligned")
      _fits_interval(l2_off, blen, bindings[b_idx]["byte_length"], "CU_MOVE_RANGE", f"actions[{i}].l2")
      _fits_interval(fr_off, blen, frame_bytes, "CU_MOVE_RANGE", f"actions[{i}].frame")
      if stack_low < stack_top and fr_off < stack_top and stack_low < fr_off + blen:
        raise V4ContractError("CU_STACK_OVERLAP", f"actions[{i}] overlaps stack")
      used_bindings.add(b_idx)
    elif kind == "phase":
      if task_pairs == 0:
        raise V4ContractError("CU_OPERATION_MODE", "phase forbidden when task_pairs==0")
      if set(act) != {"kind", "instances", "event"}:
        raise V4ContractError("CU_TABLE", f"actions[{i}] bad phase fields")
      _int_in(act["instances"], 1, task_pairs, "CU_RANGE", f"actions[{i}].instances")
      phase_actions.append(act)
    elif kind == "chain":
      if task_pairs == 0:
        raise V4ContractError("CU_OPERATION_MODE", "chain forbidden when task_pairs==0")
      if set(act) != {"kind", "logical_slot", "bank", "event"}:
        raise V4ContractError("CU_TABLE", f"actions[{i}] bad chain fields")
      _int_in(act["logical_slot"], 0, task_pairs - 1, "CU_RANGE", f"actions[{i}].logical_slot")
      _int_in(act["bank"], 0, 1, "CU_RANGE", f"actions[{i}].bank")
      chain_actions.append(act)
    else:
      raise V4ContractError("CU_ACTION_KIND", f"unknown action kind {kind!r}")

  if len(used_bindings) != len(bindings):
    raise V4ContractError("CU_UNUSED_BINDING", "every binding must have a move")

  # Acyclic event graph
  deps: list[int] = []
  for i, ev_row in enumerate(events):
    if not isinstance(ev_row, dict) or set(ev_row) != {"after"} or not isinstance(ev_row["after"], list):
      raise V4ContractError("CU_TABLE", f"events[{i}] bad fields")
    mask = 0
    for dep in ev_row["after"]:
      d = _int_in(dep, 0, len(events) - 1, "CU_RANGE", f"events[{i}].after[]")
      if mask & (1 << d):
        raise V4ContractError("CU_DUPLICATE_DEPENDENCY", f"events[{i}] dup dep {d}")
      mask |= 1 << d
    deps.append(mask)
  done = 0
  full = (1 << len(events)) - 1
  while done != full:
    before = done
    for i, m in enumerate(deps):
      if not (m & ~done):
        done |= 1 << i
    if done == before:
      raise V4ContractError("CU_EVENT_CYCLE", "events.after contains cycle")

  trans_deps = list(deps)
  changed = True
  while changed:
    changed = False
    for i in range(len(events)):
      nxt = trans_deps[i]
      for j in range(len(events)):
        if trans_deps[i] & (1 << j):
          nxt |= trans_deps[j]
      if nxt != trans_deps[i]:
        trans_deps[i] = nxt
        changed = True

  # Validate chains, operations, and last_use
  if task_pairs == 0:
    if chains or operations or policy["chain_inputs"]:
      raise V4ContractError("CU_OPERATION_MODE", "matrix sections must be empty when task_pairs==0")
    if policy["last_use"] != {"mode": "none"}:
      raise V4ContractError("CU_OPERATION_MODE", "last_use must be {mode: none} when task_pairs==0")
  else:
    if not phase_actions or len(chains) != len(chain_actions) or not chains:
      raise V4ContractError("CU_OPERATION_INCOMPLETE", "matrix task requires phases and chains")
    if not (3 * len(chains) <= len(operations) <= MAX_OPERATIONS):
      raise V4ContractError("CU_OPERATION_INCOMPLETE", "invalid operation count for chains")

  common_chain_fields = {"phase", "source", "family", "m", "n", "k", "m_mask", "n_mask"}
  preload_fields = {
    "slice_k",
    "first_group",
    "a_view",
    "b_view",
    "a_offset",
    "b_offset",
    "a_stride",
    "b_stride",
    "load_a_begin",
    "load_a_end",
    "load_b_begin",
    "load_b_end",
    "a_ref",
    "b_ref",
  }
  phase_chain_events: dict[int, set[int]] = {}
  for c_idx, ch in enumerate(chains):
    if not isinstance(ch, dict):
      raise V4ContractError("CU_TABLE", f"chains[{c_idx}] must be dict")
    src = ch.get("source")
    if src == "vrf":
      if set(ch) != common_chain_fields:
        raise V4ContractError("CU_CHAIN_SOURCE", f"chains[{c_idx}] vrf must omit preload fields")
    elif src == "preload":
      if set(ch) != (common_chain_fields | preload_fields):
        raise V4ContractError("CU_CHAIN_SOURCE", f"chains[{c_idx}] preload missing/extra fields")
    else:
      raise V4ContractError("CU_CHAIN_SOURCE", f"chains[{c_idx}] bad source {src!r}")
    p_idx = _int_in(ch["phase"], 0, len(phase_actions) - 1, "CU_RANGE", f"chains[{c_idx}].phase")
    if chain_actions[c_idx]["logical_slot"] >= phase_actions[p_idx]["instances"]:
      raise V4ContractError("CU_RANGE", f"chains[{c_idx}] logical_slot >= phase.instances")
    ch_ev = chain_actions[c_idx]["event"]
    ph_ev = phase_actions[p_idx]["event"]
    if not (trans_deps[ch_ev] & (1 << ph_ev)):
      raise V4ContractError(
        "CU_EVENT_PRODUCER",
        f"chains[{c_idx}] event {ch_ev} must causally depend on owning phase {p_idx} event {ph_ev}",
      )
    phase_chain_events.setdefault(p_idx, set()).add(ch_ev)
    fam = ch["family"]
    if fam not in FAMILY_BOUNDS:
      raise V4ContractError("CU_CHAIN_FAMILY", f"chains[{c_idx}] bad family {fam!r}")
    _, tm_max, tn_max = FAMILY_BOUNDS[fam]
    m_v = _int_in(ch["m"], 1, tm_max, "CU_RANGE", f"chains[{c_idx}].m")
    n_v = _int_in(ch["n"], 1, tn_max, "CU_RANGE", f"chains[{c_idx}].n")
    k_v = _int_in(ch["k"], 1, U32_MAX, "CU_RANGE", f"chains[{c_idx}].k")
    if ch["m_mask"] != (1 << m_v) - 1 or ch["n_mask"] != (1 << n_v) - 1:
      raise V4ContractError("CU_CHAIN_MASK", f"chains[{c_idx}] mask must be low prefix")
    if src == "preload":
      sk = _int_in(ch["slice_k"], 1, min(k_v, 32), "CU_PRELOAD_OVERFLOW", f"chains[{c_idx}].slice_k")
      if sk * (2 * m_v) > 1024 or sk * (2 * n_v) > 1024 or sk * 2 * (m_v + n_v) > 2048:
        raise V4ContractError("CU_PRELOAD_OVERFLOW", f"chains[{c_idx}] slice exceeds operand group")
      _int_in(ch["first_group"], 0, 1, "CU_OPERAND_GROUP", f"chains[{c_idx}].first_group")
      ci = policy["chain_inputs"][c_idx]
      for side, dim, s_key in (("a", m_v, "a_src"), ("b", n_v, "b_src")):
        v_idx = _int_in(ch[f"{side}_view"], 0, len(views) - 1, "CU_RANGE", f"chains[{c_idx}].{side}_view")
        view = views[v_idx]
        if not view["readable"]:
          raise V4ContractError("CU_PERMISSION", f"chains[{c_idx}].{side}_view not readable")
        off = _int_in(ch[f"{side}_offset"], 0, U32_MAX, "CU_RANGE", f"chains[{c_idx}].{side}_offset")
        stride = _int_in(
          ch[f"{side}_stride"], 2 * dim, U32_MAX, "CU_RANGE", f"chains[{c_idx}].{side}_stride"
        )
        if (off | stride) & 1:
          raise V4ContractError("CU_PRELOAD_ALIGN", f"chains[{c_idx}].{side} offset/stride misaligned")
        # Overflow-free k-row coverage inside view without allocating anything
        if off > view["byte_length"]:
          raise V4ContractError("CU_PRELOAD_OVERFLOW", f"chains[{c_idx}].{side}_offset > view")
        rem = view["byte_length"] - off
        row_bytes = 2 * dim
        if row_bytes > rem or (k_v - 1) > (rem - row_bytes) // stride:
          raise V4ContractError("CU_PRELOAD_OVERFLOW", f"chains[{c_idx}].{side} k-rows overflow view")
        lb = _int_in(ch[f"load_{side}_begin"], view["pc_begin"], view["pc_end"] - 4, "CU_PRELOAD_PC", "lb")
        le = _int_in(ch[f"load_{side}_end"], lb + 4, view["pc_end"], "CU_PRELOAD_PC", "le")
        if (lb | le) & 3:
          raise V4ContractError("CU_PRELOAD_PC", "preload PC misaligned")
        ref = ch[f"{side}_ref"]
        f_off = view["offset"] + off
        span_len = (k_v - 1) * stride + row_bytes
        if ci[s_key] == "external":
          a_ref = _int_in(ref, 0, len(actions) - 1, "CU_OPERAND_SOURCE", f"chains[{c_idx}].{side}_ref")
          if actions[a_ref]["kind"] != "move" or actions[a_ref]["direction"] != "l2_to_frame":
            raise V4ContractError("CU_OPERAND_SOURCE", f"external {side}_ref must be inbound MOVE action")
          a_fro = actions[a_ref]["frame_offset"]
          a_blen = actions[a_ref]["byte_length"]
          if f_off < a_fro or f_off - a_fro > a_blen or span_len > a_blen - (f_off - a_fro):
            raise V4ContractError(
              "CU_OPERAND_SOURCE", f"chains[{c_idx}].{side} span outside external MOVE frame span"
            )
        else:
          w_ref = _int_in(ref, 0, len(views) - 1, "CU_OPERAND_SOURCE", f"chains[{c_idx}].{side}_ref")
          if not views[w_ref]["writable"]:
            raise V4ContractError("CU_OPERAND_SOURCE", f"local {side}_ref must be writable view")
          w_off = views[w_ref]["offset"]
          w_len = views[w_ref]["byte_length"]
          if f_off < w_off or f_off - w_off > w_len or span_len > w_len - (f_off - w_off):
            raise V4ContractError(
              "CU_OPERAND_SOURCE", f"chains[{c_idx}].{side} span outside local writable view"
            )
      if ch["load_a_begin"] < ch["load_b_end"] and ch["load_b_begin"] < ch["load_a_end"]:
        raise V4ContractError("CU_AMBIGUOUS_PRELOAD", f"chains[{c_idx}] load_a and load_b overlap")

  for p_idx in range(len(phase_actions)):
    if not phase_chain_events.get(p_idx):
      raise V4ContractError("CU_OPERATION_INCOMPLETE", f"phase {p_idx} must own >= 1 chain")

  # Validate operations & N=1 disjoint (phase, step, pc) windows
  seen_steps: list[int] = [0] * len(chains)
  n1_windows: dict[tuple[int, str], list[tuple[int, int]]] = {}
  seen_ops: set[tuple[Any, ...]] = set()
  min_pc = 0 if n_inst == 1 else 4
  for i, op in enumerate(operations):
    if not isinstance(op, dict) or set(op) != {"chain", "step", "pc_begin", "pc_end", "mode"}:
      raise V4ContractError("CU_TABLE", f"operations[{i}] bad fields")
    c_idx = _int_in(op["chain"], 0, len(chains) - 1, "CU_RANGE", f"operations[{i}].chain")
    step = op["step"]
    fam = chains[c_idx]["family"]
    if step not in MODE_TABLE[fam] or op["mode"] not in MODE_TABLE[fam][step]:
      raise V4ContractError("CU_OPERATION_MODE", f"operations[{i}] bad step/mode")
    pcb = _int_in(op["pc_begin"], min_pc, text_bytes - 4, "CU_OPERATION_PC", f"operations[{i}].pc_begin")
    pce = _int_in(op["pc_end"], pcb + 4, text_bytes, "CU_OPERATION_PC", f"operations[{i}].pc_end")
    if (pcb | pce) & 3:
      raise V4ContractError("CU_OPERATION_PC", f"operations[{i}] misaligned PC")
    key = (c_idx, step, pcb, pce, op["mode"])
    if key in seen_ops:
      raise V4ContractError("CU_DUPLICATE_OPERATION", f"duplicate operation {key}")
    seen_ops.add(key)
    seen_steps[c_idx] |= {"seed": 1, "mac": 2, "drain": 4}[step]
    if n_inst == 1:
      bucket = n1_windows.setdefault((chains[c_idx]["phase"], step), [])
      for ob, oe in bucket:
        if pcb < oe and ob < pce:
          raise V4ContractError(
            "CU_N1_AMBIGUOUS_PARENT", f"N=1 overlapping ({chains[c_idx]['phase']},{step})"
          )
      bucket.append((pcb, pce))
  if any(mask != 7 for mask in seen_steps):
    raise V4ContractError("CU_OPERATION_INCOMPLETE", "every chain requires seed, mac, and drain")

  # Validate last_use
  if task_pairs > 0:
    lu = policy["last_use"]
    if not isinstance(lu, dict) or "mode" not in lu:
      raise V4ContractError("CU_OPERATION_MODE", "missing last_use.mode")
    if lu["mode"] == "whole_task":
      if set(lu) != {"mode"}:
        raise V4ContractError("CU_TABLE", "last_use whole_task takes no extra fields")
    elif lu["mode"] == "final_matrix_wait":
      if set(lu) != {"mode", "final_phase", "wait_events"}:
        raise V4ContractError("CU_TABLE", "last_use final_matrix_wait bad fields")
      fp = _int_in(lu["final_phase"], 0, len(phase_actions) - 1, "CU_RANGE", "last_use.final_phase")
      if fp != len(phase_actions) - 1:
        raise V4ContractError(
          "CU_PHASE_ORDER", f"last_use.final_phase {fp} must be final phase {len(phase_actions) - 1}"
        )
      we = lu["wait_events"]
      if not isinstance(we, list) or not we or len(we) != len(set(we)) or we != sorted(we):
        raise V4ContractError("CU_EVENT_PRODUCER", "last_use.wait_events must be sorted unique list")
      expected_ev = phase_chain_events.get(fp, set())
      if set(we) != expected_ev:
        raise V4ContractError(
          "CU_OPERATION_INCOMPLETE",
          f"last_use.wait_events {we} must match final phase chain events {sorted(expected_ev)}",
        )
    else:
      raise V4ContractError("CU_OPERATION_MODE", f"invalid last_use.mode {lu['mode']!r}")

  _validate_values_and_outputs(policy, bindings, chains)
  return raw


def encode_v4_table(
  policy: dict[str, Any], *, target_name: str, text_bytes: int, stack_low: int = 0, stack_top: int = 0
) -> bytes:
  """Validate a v4 policy and encode its canonical cn_cu_exec/v4 binary table."""
  validate_v4_policy(
    policy, target_name=target_name, text_bytes=text_bytes, stack_low=stack_low, stack_top=stack_top
  )
  bindings = policy["bindings"]
  actions = policy["actions"]
  events = policy["events"]
  operations = policy["operations"]
  views = policy["views"]
  chains = policy["chains"]
  chain_inputs = policy["chain_inputs"]

  # Build deduplicated unified source_locks[] for all PRELOAD chains.
  # Deduplicate by (kind, ref, view, frame_offset, span_len, value_id) so same-version fanout
  # merges while temporal Frame-address reuse across distinct value_ids emits distinct locks.
  values = policy["values"]
  chain_events_list = [int(a["event"]) for a in actions if a["kind"] == "chain"]
  event_masks = [sum(1 << d for d in ev["after"]) for ev in events]

  def _upstream_chain_event_mask(root_vid: int) -> int:
    seen_v: set[int] = set()
    stk = [root_vid]
    m_acc = 0
    while stk:
      cur = stk.pop()
      if cur in seen_v:
        continue
      seen_v.add(cur)
      node_u = values[cur]
      if node_u["op"] == "chain_acc":
        m_acc |= 1 << chain_events_list[int(node_u["chain"])]
      elif "in" in node_u:
        for child in node_u["in"]:
          stk.append(int(child))
    return m_acc

  lock_index: dict[tuple[int, int, int, int, int, int], int] = {}
  source_locks: list[list[int]] = []
  lock_is_fallback_dep: list[bool] = []
  chain_lock_refs: list[tuple[int, int, int, int]] = []

  for c_idx, ch in enumerate(chains):
    if ch["source"] == "vrf":
      chain_lock_refs.append((0, 0, 0, 0))
      continue
    ci = chain_inputs[c_idx]
    pair_refs: list[int] = []
    for side, dim, s_key in (("a", ch["m"], "a_src"), ("b", ch["n"], "b_src")):
      kind = 0 if ci[s_key] == "external" else 1
      ref = int(ch[f"{side}_ref"])
      v_idx = int(ch[f"{side}_view"])
      f_off = int(views[v_idx]["offset"]) + int(ch[f"{side}_offset"])
      span_len = (int(ch["k"]) - 1) * int(ch[f"{side}_stride"]) + 2 * int(dim)
      value_id = int(ci[side])
      key = (kind, ref, v_idx, f_off, span_len, value_id)
      if key not in lock_index:
        if len(source_locks) >= MAX_SOURCE_LOCKS:
          raise V4ContractError("CU_POLICY_CAPACITY", "source_locks exceeds 32")
        fallback_dep = False
        if kind == 0:
          dep_mask = 1 << int(actions[ref]["event"])
        else:
          dep_mask = _upstream_chain_event_mask(value_id)
          if dep_mask == 0:
            dep_mask = event_masks[chain_events_list[c_idx]]
            fallback_dep = True
        lock_index[key] = len(source_locks)
        source_locks.append([kind, ref, v_idx, f_off, span_len, dep_mask, 0, 0])
        lock_is_fallback_dep.append(fallback_dep)
      l_id = lock_index[key]
      if lock_is_fallback_dep[l_id]:
        source_locks[l_id][5] &= event_masks[chain_events_list[c_idx]]
      source_locks[l_id][6] |= 1 << c_idx
      source_locks[l_id][7] += int(ch["k"])
      pair_refs.extend((kind, l_id))
    chain_lock_refs.append((pair_refs[0], pair_refs[1], pair_refs[2], pair_refs[3]))

  lu = policy["last_use"]
  lu_enable = 1 if lu["mode"] == "final_matrix_wait" else 0
  lu_phase = int(lu["final_phase"]) if lu_enable else 0
  lu_mask = sum(1 << int(e) for e in lu["wait_events"]) if lu_enable else 0

  total_w = table_words(
    len(bindings), len(actions), len(operations), len(views), len(chains), len(source_locks)
  )
  if not (MIN_TABLE_WORDS <= total_w <= MAX_TABLE_WORDS):
    raise V4ContractError(
      "CU_TABLE_EXTENT", f"table words {total_w} outside [{MIN_TABLE_WORDS}, {MAX_TABLE_WORDS}]"
    )

  buf = bytearray(total_w * 8)
  pos = 0
  HEADER_STRUCT.pack_into(
    buf,
    pos,
    policy["frame_bytes"],
    stack_low,
    stack_top,
    policy["task_pairs"],
    len(bindings),
    len(actions),
    len(operations),
    len(views),
    len(chains),
    lu_enable,
    lu_phase,
    lu_mask,
    len(source_locks),
  )
  pos += HEADER_STRUCT.size

  for b in bindings:
    BINDING_STRUCT.pack_into(buf, pos, int("r" in b["access"]), int("w" in b["access"]), b["byte_length"])
    pos += BINDING_STRUCT.size

  for a in actions:
    kind = a["kind"]
    ev = a["event"]
    dm = event_masks[ev]
    if kind == "move":
      ACTION_STRUCT.pack_into(
        buf,
        pos,
        int(a["direction"] == "l2_to_frame"),
        int(a["direction"] == "frame_to_l2"),
        0,
        0,
        int(a["carrier"] == "dynamic_range"),
        a["binding"],
        a["l2_offset"],
        a["frame_offset"],
        a["byte_length"],
        0,
        0,
        0,
        ev,
        dm,
      )
    elif kind == "phase":
      ACTION_STRUCT.pack_into(buf, pos, 0, 0, 1, 0, 0, 0, 0, 0, 0, a["instances"], 0, 0, ev, dm)
    else:
      ACTION_STRUCT.pack_into(buf, pos, 0, 0, 0, 1, 0, 0, 0, 0, 0, 0, a["logical_slot"], a["bank"], ev, dm)
    pos += ACTION_STRUCT.size

  for op in operations:
    fam = chains[op["chain"]]["family"]
    mtype, vtype = MODE_TABLE[fam][op["step"]][op["mode"]]
    OPERATION_STRUCT.pack_into(
      buf,
      pos,
      op["chain"],
      int(op["step"] == "seed"),
      int(op["step"] == "mac"),
      int(op["step"] == "drain"),
      op["pc_begin"],
      op["pc_end"],
      mtype,
      vtype,
    )
    pos += OPERATION_STRUCT.size

  for v in views:
    VIEW_STRUCT.pack_into(
      buf,
      pos,
      v["offset"],
      v["byte_length"],
      v["pc_begin"],
      v["pc_end"],
      int(v["readable"]),
      int(v["writable"]),
    )
    pos += VIEW_STRUCT.size

  for c_idx, ch in enumerate(chains):
    is_pre = int(ch["source"] == "preload")
    is_tm12 = FAMILY_BOUNDS[ch["family"]][0]
    a_sk, a_sl, b_sk, b_sl = chain_lock_refs[c_idx]
    if is_pre:
      CHAIN_STRUCT.pack_into(
        buf,
        pos,
        ch["phase"],
        1,
        is_tm12,
        ch["m"],
        ch["n"],
        ch["k"],
        ch["m_mask"],
        ch["n_mask"],
        ch["slice_k"],
        ch["a_view"],
        ch["b_view"],
        ch["a_offset"],
        ch["b_offset"],
        ch["a_stride"],
        ch["b_stride"],
        ch["load_a_begin"],
        ch["load_a_end"],
        ch["load_b_begin"],
        ch["load_b_end"],
        ch["first_group"],
        a_sk,
        a_sl,
        b_sk,
        b_sl,
      )
    else:
      CHAIN_STRUCT.pack_into(
        buf,
        pos,
        ch["phase"],
        0,
        is_tm12,
        ch["m"],
        ch["n"],
        ch["k"],
        ch["m_mask"],
        ch["n_mask"],
        *([0] * 16),
      )
    pos += CHAIN_STRUCT.size

  for sl in source_locks:
    SOURCE_LOCK_STRUCT.pack_into(buf, pos, *sl)
    pos += SOURCE_LOCK_STRUCT.size

  assert pos == len(buf)
  return bytes(buf)


def decode_v4_table(raw: bytes, *, target_name: str, text_bytes: int) -> dict[str, Any]:
  """Independently decode and validate raw cn_cu_exec/v4 binary table bytes."""
  if target_name not in SUPPORTED_TARGETS:
    raise V4ContractError("CU_TARGET", f"unsupported target {target_name!r}")
  n_inst, task_limit, _ = SUPPORTED_TARGETS[target_name]
  if len(raw) < HEADER_STRUCT.size or len(raw) % 8 != 0 or len(raw) > MAX_TABLE_BYTES:
    raise V4ContractError("CU_TABLE_EXTENT", f"bad table byte length {len(raw)}")
  if not (4 <= text_bytes <= SLOT_TEXT_MAX_BYTES) or (text_bytes & 3):
    raise V4ContractError("CU_SLOT_LAYOUT", f"bad text_bytes {text_bytes}")
  (frame_bytes, stack_low, stack_top, task_pairs, nb, na, no, nv, nc, lu_en, lu_ph, lu_mask, ns) = (
    HEADER_STRUCT.unpack_from(raw, 0)
  )
  if not (1 <= frame_bytes <= FRAME_MAX_BYTES):
    raise V4ContractError("CU_FRAME_RESOURCE", "bad frame_bytes")
  if (
    stack_low > stack_top
    or stack_top > frame_bytes
    or (stack_top & 15)
    or (stack_low == stack_top and stack_top)
  ):
    raise V4ContractError("CU_STACK", "bad stack bounds")
  if task_pairs > task_limit:
    raise V4ContractError("CU_RANGE", "task_pairs exceeds task_limit")
  if not (
    1 <= nb <= na <= MAX_ACTIONS and 1 <= nv <= MAX_VIEWS and nc <= MAX_CHAINS and no <= MAX_OPERATIONS
  ):
    raise V4ContractError("CU_POLICY_CAPACITY", "section counts out of bounds")
  if ns > MAX_SOURCE_LOCKS:
    raise V4ContractError("CU_POLICY_CAPACITY", "source_lock_count > 32")
  if task_pairs == 0:
    if no != 0 or nc != 0 or lu_en != 0 or lu_ph != 0 or lu_mask != 0 or ns != 0:
      raise V4ContractError("CU_OPERATION_MODE", "matrix/last_use/locks must be 0 when task_pairs==0")
  else:
    if nc == 0 or not (3 * nc <= no <= MAX_OPERATIONS):
      raise V4ContractError("CU_OPERATION_INCOMPLETE", "bad matrix chain/op counts")
  if lu_en not in (0, 1) or (lu_en == 0 and (lu_ph != 0 or lu_mask != 0)):
    raise V4ContractError("CU_OPERATION_MODE", "invalid last_use header")

  exp_w = table_words(nb, na, no, nv, nc, ns)
  if exp_w > MAX_TABLE_WORDS or len(raw) != exp_w * 8:
    raise V4ContractError("CU_TABLE_EXTENT", f"length {len(raw)} != expected {exp_w * 8}")

  pos = HEADER_STRUCT.size
  bindings = [BINDING_STRUCT.unpack_from(raw, pos + i * BINDING_STRUCT.size) for i in range(nb)]
  pos += nb * BINDING_STRUCT.size
  actions = [ACTION_STRUCT.unpack_from(raw, pos + i * ACTION_STRUCT.size) for i in range(na)]
  pos += na * ACTION_STRUCT.size
  operations = [OPERATION_STRUCT.unpack_from(raw, pos + i * OPERATION_STRUCT.size) for i in range(no)]
  pos += no * OPERATION_STRUCT.size
  views = [VIEW_STRUCT.unpack_from(raw, pos + i * VIEW_STRUCT.size) for i in range(nv)]
  pos += nv * VIEW_STRUCT.size
  chains = [CHAIN_STRUCT.unpack_from(raw, pos + i * CHAIN_STRUCT.size) for i in range(nc)]
  pos += nc * CHAIN_STRUCT.size
  source_locks = [SOURCE_LOCK_STRUCT.unpack_from(raw, pos + i * SOURCE_LOCK_STRUCT.size) for i in range(ns)]

  # Verify bindings, actions, views, chains, operations, source_locks, and last_use
  for r, w, blen in bindings:
    if r not in (0, 1) or w not in (0, 1) or (r + w) == 0 or not (1 <= blen <= (1 << 32)):
      raise V4ContractError("CU_TABLE", "invalid binding row")
  for off, blen, pcb, pce, r, w in views:
    _fits_interval(off, blen, frame_bytes, "CU_VIEW_RANGE", "view")
    if stack_low < stack_top and off < stack_top and stack_low < off + blen:
      raise V4ContractError("CU_STACK_OVERLAP", "view overlaps stack")
    if (
      r not in (0, 1)
      or w not in (0, 1)
      or (r + w) == 0
      or pcb >= pce
      or pce > text_bytes
      or ((pcb | pce) & 3)
    ):
      raise V4ContractError("CU_VIEW", "invalid view row")

  produced = 0
  deps: list[int] = [0] * na
  phase_instances: list[int] = []
  phase_events: list[int] = []
  chain_slots: list[int] = []
  chain_events: list[int] = []
  used_b = 0
  for row in actions:
    inb, outb, ph, ch, dyn, b, l2o, fro, blen, inst, slot, bank, ev, dm = row
    if any(x not in (0, 1) for x in (inb, outb, ph, ch, dyn)) or (inb + outb + ph + ch) != 1:
      raise V4ContractError("CU_ACTION_KIND", "invalid action kind")
    if ev >= na or (dm >> na) != 0 or (produced & (1 << ev)):
      raise V4ContractError("CU_EVENT_PRODUCER", "bad action event")
    produced |= 1 << ev
    deps[ev] = dm
    if inb or outb:
      if (
        b >= nb
        or inst
        or slot
        or bank
        or l2o > U32_MAX
        or fro > U32_MAX
        or blen > U32_MAX
        or ((l2o | fro | blen) & 1)
      ):
        raise V4ContractError("CU_MOVE_ALIGN", "bad move action")
      _fits_interval(l2o, blen, bindings[b][2], "CU_MOVE_RANGE", "move l2")
      _fits_interval(fro, blen, frame_bytes, "CU_MOVE_RANGE", "move frame")
      if stack_low < stack_top and fro < stack_top and stack_low < fro + blen:
        raise V4ContractError("CU_STACK_OVERLAP", "move overlaps stack")
      if (inb and not bindings[b][0]) or (outb and not bindings[b][1]):
        raise V4ContractError("CU_PERMISSION", "move direction violates binding access")
      used_b |= 1 << b
    elif ph:
      if task_pairs == 0 or not (1 <= inst <= task_pairs) or dyn or b or l2o or fro or blen or slot or bank:
        raise V4ContractError("CU_RANGE", "bad phase action")
      phase_instances.append(inst)
      phase_events.append(ev)
    else:
      if task_pairs == 0 or slot >= task_pairs or bank > 1 or dyn or b or l2o or fro or blen or inst:
        raise V4ContractError("CU_RANGE", "bad chain action")
      chain_slots.append(slot)
      chain_events.append(ev)
  phase_count = len(phase_instances)
  if used_b != (1 << nb) - 1 or len(chain_events) != nc:
    raise V4ContractError("CU_OPERATION_INCOMPLETE", "unused binding or chain count mismatch")
  done = 0
  while done != produced:
    before = done
    for i in range(na):
      if not (deps[i] & ~done):
        done |= 1 << i
    if done == before:
      raise V4ContractError("CU_EVENT_CYCLE", "cyclic events")

  trans_deps = list(deps)
  changed = True
  while changed:
    changed = False
    for i in range(na):
      nxt = trans_deps[i]
      for j in range(na):
        if trans_deps[i] & (1 << j):
          nxt |= trans_deps[j]
      if nxt != trans_deps[i]:
        trans_deps[i] = nxt
        changed = True

  # Validate source locks (symmetric with cu_exec_v4_table.h)
  for pk, pref, v_idx, foff, flen, dm, cmask, ereads in source_locks:
    if pk not in (0, 1) or v_idx >= nv or not views[v_idx][4]:
      raise V4ContractError("CU_OPERAND_SOURCE", "bad source lock kind/view")
    if (dm >> na) != 0 or (cmask >> nc) != 0 or cmask == 0 or ereads == 0:
      raise V4ContractError("CU_OPERAND_SOURCE", "bad source lock masks or zero consumers/reads")
    _fits_interval(foff, flen, frame_bytes, "CU_VIEW_RANGE", "source_lock")
    if stack_low < stack_top and foff < stack_top and stack_low < foff + flen:
      raise V4ContractError("CU_STACK_OVERLAP", "source_lock overlaps stack")
    v_off, v_len = views[v_idx][0], views[v_idx][1]
    if foff < v_off or foff - v_off > v_len or flen > v_len - (foff - v_off):
      raise V4ContractError("CU_OPERAND_SOURCE", "source_lock span outside view")
    if pk == 0:
      if pref >= na or actions[pref][0] != 1:
        raise V4ContractError("CU_OPERAND_SOURCE", "external source_lock must reference inbound MOVE")
      a_fro, a_blen = actions[pref][7], actions[pref][8]
      if foff < a_fro or foff - a_fro > a_blen or flen > a_blen - (foff - a_fro):
        raise V4ContractError("CU_OPERAND_SOURCE", "external source_lock span outside MOVE frame span")
    else:
      if pref >= nv or not views[pref][5]:
        raise V4ContractError("CU_OPERAND_SOURCE", "local source_lock must reference writable view")
      w_off, w_len = views[pref][0], views[pref][1]
      if foff < w_off or foff - w_off > w_len or flen > w_len - (foff - w_off):
        raise V4ContractError("CU_OPERAND_SOURCE", "local source_lock span outside writable view")

  # Validate chains & last_use
  phase_ev_masks: dict[int, int] = {}
  for c_idx, ch in enumerate(chains):
    (
      ph,
      pre,
      tm12,
      m_v,
      n_v,
      k_v,
      mm,
      nm,
      sk,
      av,
      bv,
      ao,
      bo,
      ast,
      bst,
      lab,
      lae,
      lbb,
      lbe,
      fg,
      ask,
      asl,
      bsk,
      bsl,
    ) = ch
    if ph >= phase_count or pre not in (0, 1) or tm12 not in (0, 1):
      raise V4ContractError("CU_CHAIN_FAMILY", "bad chain header")
    if chain_slots[c_idx] >= phase_instances[ph]:
      raise V4ContractError("CU_RANGE", "chain logical_slot >= owning phase instances")
    if not (trans_deps[chain_events[c_idx]] & (1 << phase_events[ph])):
      raise V4ContractError("CU_EVENT_PRODUCER", "chain event must causally depend on owning phase event")
    tm_max = 12 if tm12 else 16
    if not (1 <= m_v <= tm_max and 1 <= n_v <= 16 and 1 <= k_v <= U32_MAX):
      raise V4ContractError("CU_RANGE", "bad chain m/n/k")
    if mm != (1 << m_v) - 1 or nm != (1 << n_v) - 1:
      raise V4ContractError("CU_CHAIN_MASK", "bad chain mask")
    phase_ev_masks[ph] = phase_ev_masks.get(ph, 0) | (1 << chain_events[c_idx])
    if pre == 0:
      if any(x != 0 for x in ch[8:]):
        raise V4ContractError("CU_CHAIN_SOURCE", "vrf chain must have zero preload fields")
    else:
      if fg not in (0, 1) or ask not in (0, 1) or bsk not in (0, 1) or asl >= ns or bsl >= ns:
        raise V4ContractError("CU_OPERAND_GROUP", "bad preload group/source lock")
      if not (1 <= sk <= min(k_v, 32)) or sk * 2 * m_v > 1024 or sk * 2 * n_v > 1024:
        raise V4ContractError("CU_PRELOAD_OVERFLOW", "slice_k exceeds operand group")
      if av >= nv or bv >= nv or not views[av][4] or not views[bv][4]:
        raise V4ContractError("CU_PERMISSION", "preload view not readable")
      for v_i, off, stride, dim, lb, le, s_kind, s_lock in (
        (av, ao, ast, m_v, lab, lae, ask, asl),
        (bv, bo, bst, n_v, lbb, lbe, bsk, bsl),
      ):
        v_off, vlen, vpcb, vpce, _, _ = views[v_i]
        row_b = 2 * dim
        if stride < row_b or ((off | stride) & 1) or off > vlen or row_b > vlen - off:
          raise V4ContractError("CU_PRELOAD_OVERFLOW", "preload offset/stride overflows view")
        if (k_v - 1) > (vlen - off - row_b) // stride:
          raise V4ContractError("CU_PRELOAD_OVERFLOW", "preload k-rows overflow view")
        if lb < vpcb or lb >= le or le > vpce or ((lb | le) & 3):
          raise V4ContractError("CU_PRELOAD_PC", "preload load PC outside view window")
        lk = source_locks[s_lock]
        side_foff = v_off + off
        side_span = (k_v - 1) * stride + row_b
        l_foff, l_flen = lk[3], lk[4]
        if (
          lk[0] != s_kind
          or lk[2] != v_i
          or not (lk[6] & (1 << c_idx))
          or side_foff < l_foff
          or side_foff - l_foff > l_flen
          or side_span > l_flen - (side_foff - l_foff)
        ):
          raise V4ContractError("CU_OPERAND_SOURCE", "source_lock view/kind/mask/span mismatch")
      if lab < lbe and lbb < lae:
        raise V4ContractError("CU_AMBIGUOUS_PRELOAD", "load_a/load_b overlap")

  for p_idx in range(phase_count):
    if phase_ev_masks.get(p_idx, 0) == 0:
      raise V4ContractError("CU_OPERATION_INCOMPLETE", f"phase {p_idx} owns zero chains")

  if lu_en:
    if (
      phase_count == 0
      or lu_ph != phase_count - 1
      or lu_mask == 0
      or lu_mask != phase_ev_masks.get(lu_ph, 0)
    ):
      raise V4ContractError("CU_PHASE_ORDER", "last_use header does not match final phase chain events")

  # Validate operations
  min_pc = 0 if n_inst == 1 else 4
  steps_mask = [0] * nc
  n1_win: dict[tuple[int, int], list[tuple[int, int]]] = {}
  seen_op_rows: set[tuple[int, ...]] = set()
  for op_row in operations:
    c_idx, is_s, is_m, is_d, pcb, pce, mt, vt = op_row
    if c_idx >= nc or any(x not in (0, 1) for x in (is_s, is_m, is_d)) or (is_s + is_m + is_d) != 1:
      raise V4ContractError("CU_OPERATION_STEP", "bad operation step")
    if pcb < min_pc or pcb >= pce or pce > text_bytes or ((pcb | pce) & 3):
      raise V4ContractError("CU_OPERATION_PC", "bad operation pc")
    fam = "c048_tm12" if chains[c_idx][2] else "reference"
    step_name = "seed" if is_s else ("mac" if is_m else "drain")
    if (mt, vt) not in MODE_TABLE[fam][step_name].values():
      raise V4ContractError("CU_OPERATION_MODE", "disabled or mismatched mtype/vtype")
    if op_row in seen_op_rows:
      raise V4ContractError("CU_DUPLICATE_OPERATION", "duplicate operation row")
    seen_op_rows.add(op_row)
    step_bit = 1 if is_s else (2 if is_m else 4)
    steps_mask[c_idx] |= step_bit
    if n_inst == 1:
      bkt = n1_win.setdefault((chains[c_idx][0], step_bit), [])
      for ob, oe in bkt:
        if pcb < oe and ob < pce:
          raise V4ContractError("CU_N1_AMBIGUOUS_PARENT", "N=1 overlapping parent PC")
      bkt.append((pcb, pce))
  if any(m != 7 for m in steps_mask):
    raise V4ContractError("CU_OPERATION_INCOMPLETE", "chain missing seed/mac/drain")

  return {
    "schema": EXEC_V4_SCHEMA,
    "words": exp_w,
    "bytes": len(raw),
    "sha256": hashlib.sha256(raw).hexdigest(),
    "header": {
      "frame_bytes": frame_bytes,
      "stack_low": stack_low,
      "stack_top": stack_top,
      "task_pairs": task_pairs,
      "binding_count": nb,
      "action_count": na,
      "operation_count": no,
      "view_count": nv,
      "chain_count": nc,
      "last_use_enable": lu_en,
      "last_use_phase": lu_ph,
      "last_use_wait_mask": lu_mask,
      "source_lock_count": ns,
    },
  }


@dataclass(frozen=True, slots=True)
class DualSlotEntry:
  slot_index: int  # 0 for A, 1 for B
  program_epoch: int
  target_name: str
  text_bytes: int
  table_bytes: bytes
  table_sha256: str


class DualSlotShadowStore:
  """Atomic two-slot staging model: validates A then B before publishing either shadow slot."""

  def __init__(self) -> None:
    self._live: tuple[DualSlotEntry, DualSlotEntry] | None = None

  @property
  def live(self) -> tuple[DualSlotEntry, DualSlotEntry] | None:
    return self._live

  def stage_atomic(
    self, slot_a: DualSlotEntry, slot_b: DualSlotEntry
  ) -> tuple[dict[str, Any], dict[str, Any]]:
    if slot_a.slot_index != 0 or slot_b.slot_index != 1:
      raise V4ContractError("CU_SLOT_LAYOUT", "slots must be ordered A(0) then B(1)")
    if slot_a.program_epoch != slot_b.program_epoch or slot_a.target_name != slot_b.target_name:
      raise V4ContractError("CU_PROGRAM_IDENTITY", "dual slots must match epoch and target")
    if hashlib.sha256(slot_a.table_bytes).hexdigest() != slot_a.table_sha256:
      raise V4ContractError("CU_POLICY_DIGEST", "slot A table_sha256 mismatch")
    if hashlib.sha256(slot_b.table_bytes).hexdigest() != slot_b.table_sha256:
      raise V4ContractError("CU_POLICY_DIGEST", "slot B table_sha256 mismatch")
    dec_a = decode_v4_table(
      slot_a.table_bytes, target_name=slot_a.target_name, text_bytes=slot_a.text_bytes
    )
    dec_b = decode_v4_table(
      slot_b.table_bytes, target_name=slot_b.target_name, text_bytes=slot_b.text_bytes
    )
    self._live = (slot_a, slot_b)
    return dec_a, dec_b
