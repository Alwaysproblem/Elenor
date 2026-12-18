"""T002 PROGRAM metadata: a transportable policy, not an executable cu_frame package.

The independent target and previously trusted policy digest are caller inputs, never
recovered from the transport body. ELF/CFG proof, binding of live Task generations,
and actual data movement belong to T003/T004. No launch permission is returned here.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections import deque
from functools import lru_cache
from typing import Any

import yaml

from .binding_ir import (
  REPO,
  H,
  PackageError,
  _fields,
  canonical,
  mode_tables,
  parse_strict,
  slot_program_id_map,
)

SCHEMA = "cn_cu_setup_policy/v1"
OPERATION_SCHEMA = "cn_cu_setup_policy/v2"
R5_SCHEMA = "cn_cu_setup_policy/v3"
# The R4 target is operation-only. Never add it to the legacy body or infer v2 from a digest.
V1_TARGETS = frozenset({"cu_c2_n1", "cu_c2_n2", "cu_c2_n3", "cu_c2_n3_rvv"})
U32 = (1 << 32) - 1
_HEADER = ["schema", "target_sha256", "frame_bytes", "bindings", "actions", "task_pairs", "events"]
QUAD_TARGET = "cu_c2_n4"
TARGETS = V1_TARGETS | {QUAD_TARGET}
R5_TARGETS = frozenset({"cu_c2_n1", "cu_c2_n2", "cu_c2_n3", QUAD_TARGET})
R5_SEAL_SHA256 = "03650e0269f8d0528acb338b23627ab53048f90fa9aeeaf1fceac5a1fdbb7262"
_QUAD = H / "protocol/cu_quad_v1.json"
_EXTENDS = {
  "geometry": "protocol/cu_target_v1.yaml",
  "operations": "protocol/cu_operation_v2.yaml",
  "scenario": "verification/contracts/cu_onetile_schema_v1.json",
  "observation": "verification/contracts/cu_perf_observation_contract_v1.yaml",
}
_OPERATION_FIELDS = ["chain", "step", "pc_begin", "pc_end", "mode", "operand_group"]
_STEP_MODES = {"seed": ("FP32-MAC",), "mac": ("BF16-MAC-TK2", "BF16-MAC-TK1"), "drain": ("FP32-MAC",)}
_R5_HEADER = [*_HEADER, "entry_class", "operations", "views", "chains", "outputs"]
_R5_OPERATION_FIELDS = ["chain", "step", "pc_begin", "pc_end", "mode"]
_R5_VIEW_FIELDS = ["offset", "byte_length", "pc_begin", "pc_end", "readable", "writable"]
_R5_CHAIN_COMMON = ["phase", "source", "family", "m", "n", "k", "m_mask", "n_mask"]
_R5_CHAIN_PRELOAD = [
  "slice_k",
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
]
_R5_OUTPUT_FIELDS = ["binding", "l2_offset", "byte_length", "dtype", "layout", "shape", "value"]
_R5_FAMILY_STEPS: dict[str, dict[str, tuple[str, ...]]] = {
  "reference": _STEP_MODES,
  "c048_tm12": {"seed": ("FP32-TAIL",), "mac": ("BF16-TAIL",), "drain": ("FP32-TAIL",)},
}
_R5_DTYPES = {"bf16": 2, "fp32": 4}
_R5_TRANSFORMS: dict[str, tuple[int, tuple[str, str] | None]] = {
  "copy": (1, None),
  "widen_bf16_fp32": (1, ("bf16", "fp32")),
  "narrow_rne": (1, ("fp32", "bf16")),
  "fmax": (2, ("fp32", "fp32")),
  "fadd": (2, ("fp32", "fp32")),
  "fsub": (2, ("fp32", "fp32")),
  "fmul": (2, ("fp32", "fp32")),
  "fdiv": (2, ("fp32", "fp32")),
  "fmacc": (3, ("fp32", "fp32")),
}
_R5_MAX_VIEWS = 32
_R5_MAX_CHAINS = 10
_R5_MAX_OUTPUTS = 32
_R5_EXPR_MAX_DEPTH = 16
_R5_EXPR_MAX_NODES = 32


def require_r5_interface() -> str:
  """Package admission requires the exact reviewed interface, unlike preseal transport."""
  from hardware.coral_nexus.protocol import cu_freeze

  try:
    seal = cu_freeze.verify_r5()
  except (OSError, ValueError) as exc:
    raise PackageError("CU_R5_SEAL", "cu_frame", "unverified R5 interface") from exc
  if hashlib.sha256(cu_freeze._bytes(seal)).hexdigest() != R5_SEAL_SHA256:
    raise PackageError("CU_R5_SEAL", "cu_frame", "not the accepted R5 seal")
  return R5_SEAL_SHA256


def _uint(value: Any, end: int, path: str, start: int = 0) -> int:
  if type(value) is not int or not start <= value <= end:
    raise PackageError("CU_RANGE", path, f"requires integer in [{start}, {end}]")
  return value


def _rows(value: Any, path: str) -> list[Any]:
  if not isinstance(value, list):
    raise PackageError("CU_TABLE", path)
  return value


def _event_graph(events: list[Any]) -> None:
  # At this boundary a dependency is a static producer slot, not evidence its ELF path executes.
  users: list[list[int]] = [[] for _ in events]
  degree = []
  for i, row in enumerate(events):
    _fields(row, ["after"], f"events[{i}]")
    parents = _rows(row["after"], "events.after")
    seen = set()
    for parent in parents:
      index = _uint(parent, len(events) - 1, "events.after")
      if index in seen:
        raise PackageError("CU_DUPLICATE_DEPENDENCY", f"events[{i}].after")
      seen.add(index)
      users[index].append(i)
    degree.append(len(seen))
  ready = deque(i for i, d in enumerate(degree) if d == 0)
  completed = 0
  while ready:
    completed += 1
    for user in users[ready.popleft()]:
      degree[user] -= 1
      if degree[user] == 0:
        ready.append(user)
  if completed != len(events):
    raise PackageError("CU_EVENT_CYCLE", "events")


@lru_cache(maxsize=1)
def operation_targets() -> tuple[str, ...]:
  """Names to resolve for v2 only. The additional target still requires its own profile."""
  spec = yaml.safe_load((H / _EXTENDS["operations"]).read_bytes())
  names = spec["compatibility"]["targets"]
  if (
    spec["schema"] != "cn_cu_operation/v2"
    or spec["policy"]["schema"] != OPERATION_SCHEMA
    or set(names) != V1_TARGETS - {"cu_c2_n1"}
  ):
    raise PackageError("CU_OPERATION_VERSION", _EXTENDS["operations"])
  return (*names, QUAD_TARGET)


@lru_cache(maxsize=1)
def _quad_baseline() -> tuple[str, dict[str, Any], dict[str, Any]]:
  """Use only the prior sealed interface, not generator inputs or an as-yet-unapproved seal."""
  raw = (H / "protocol/CU_PROTOCOL_FREEZE.v3.json").read_bytes()
  members = json.loads(raw)["candidate"]["members"]

  def member(name: str) -> bytes:
    path = H / name
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != members.get(path.relative_to(REPO).as_posix()):
      raise PackageError("CU_QUAD_PREDECESSOR", name)
    return data

  caps = yaml.safe_load(member("configs/cu_c2_n3.yaml"))["capabilities"]
  scenario = json.loads(member(_EXTENDS["scenario"]))["properties"]
  operations = yaml.safe_load(member(_EXTENDS["operations"]))
  if operations["schema"] != "cn_cu_operation/v2" or operations["policy"]["schema"] != OPERATION_SCHEMA:
    raise PackageError("CU_OPERATION_VERSION", _EXTENDS["operations"])
  return hashlib.sha256(raw).hexdigest(), caps, scenario


def quad_profile() -> dict[str, Any]:
  """Resolve the additive C2 pair-per-Context profile, never an execution or measurement grant."""
  profile: dict[str, Any] = parse_strict(_QUAD.read_text())
  predecessor, base, scenario = _quad_baseline()
  pairs = [base["task_limit"]] * base["context_count"]
  count = sum(pairs)
  banks = base["am_banks_and_bytes_per_instance"]["banks"]
  extra = count - base["physical_instance_count"]
  expected = {
    "schema": "cn_cu_quad/v1",
    "extends_seal_sha256": predecessor,
    "scope": "oneTile_functional",
    "target": QUAD_TARGET,
    "physical_instance_count": count,
    "rvv_service_variant": base["rvv_service_variant"],
    "entry_class": base["supported_entry_classes"][0],
    "pairs_per_context": pairs,
    "capacity": {
      "am_banks": count * banks,
      "operand_groups": count * base["operand_groups_and_bytes_per_instance"]["groups"],
      "drain_rows": count * base["drain_buffer_per_instance"]["rows"],
      "terminal_records": base["action_and_event_budgets"]["terminal_capacity"] + extra * banks,
    },
    "extends": _EXTENDS,
    "policy": OPERATION_SCHEMA,
    "scenario_schema": scenario["schema"]["const"],
    "modes": scenario["modes"]["items"]["enum"],
    "observation_version": base["observation_version"],
    "rows_per_edge": count,
  }
  _fields(profile, [*expected, "extension_rule"], str(_QUAD))
  if not isinstance(profile["extension_rule"], str) or not profile["extension_rule"].strip():
    raise PackageError("CU_QUAD_PROFILE", "extension_rule")
  for key, value in expected.items():
    if canonical(profile[key]) != canonical(value):
      raise PackageError("CU_QUAD_PROFILE", key)
  return profile


def _policy_target(name: str) -> dict[str, Any]:
  """Read an allowlisted config independently of the incoming body or grant."""
  doc: dict[str, Any] = yaml.safe_load((H / f"configs/{name}.yaml").read_bytes())
  if name == QUAD_TARGET:
    profile = quad_profile()
    _, base, _ = _quad_baseline()
    # Only these three capability fields differ from the original-RVV C2 predecessor.
    expected = base | {
      "target_identity": name,
      "physical_instance_count": profile["physical_instance_count"],
      "action_and_event_budgets": base["action_and_event_budgets"]
      | {"terminal_capacity": profile["capacity"]["terminal_records"]},
    }
    encoded = canonical(expected)
    if (
      doc["name"] != name
      or doc["authority"] != _QUAD.relative_to(REPO).as_posix()
      or doc["support"]["unit_only"] is not False
      or doc["support"]["executable"] is not False
      or canonical(doc["capabilities"]) != encoded
      or doc["capabilities_sha256"] != hashlib.sha256(encoded).hexdigest()
    ):
      raise PackageError("CU_TARGET", name, "not the additive operation profile")
  return doc


def _verified_target(target: dict[str, Any], allowed: frozenset[str] | tuple[str, ...]) -> dict[str, Any]:
  name = target.get("name") if isinstance(target, dict) else None
  if not isinstance(name, str) or name not in allowed:
    raise PackageError("CU_TARGET", "target.name")
  normative = _policy_target(name)
  # Structural equality alone would let True replace 1. Check the canonical types too.
  try:
    matches = target == normative and canonical(target) == canonical(normative)
  except TypeError as exc:
    raise PackageError("CU_TARGET", "target", "not a JSON configuration") from exc
  if not matches:
    raise PackageError("CU_TARGET", "target", "not the independently generated target")
  return normative


def _validate_sections(policy: dict[str, Any], normative: dict[str, Any], schema: str) -> int:
  """Validate the common sections and count chain actions, not slots or all actions."""
  if policy["schema"] != schema or policy["target_sha256"] != normative["capabilities_sha256"]:
    raise PackageError("CU_POLICY_IDENTITY", "$.target_sha256")
  frame = _uint(policy["frame_bytes"], U32, "frame_bytes", 1)
  pairs = _uint(policy["task_pairs"], normative["capabilities"]["task_limit"], "task_pairs")
  bindings = _rows(policy["bindings"], "bindings")
  names = set()
  for i, binding in enumerate(bindings):
    _fields(binding, ["name", "access", "byte_length"], f"bindings[{i}]")
    binding_name = binding["name"]
    if not isinstance(binding_name, str) or not binding_name or binding_name in names:
      raise PackageError("CU_BINDING_NAME", f"bindings[{i}].name")
    names.add(binding_name)
    if binding["access"] not in ("r", "w", "rw"):
      raise PackageError("CU_PERMISSION", f"bindings[{i}].access")
    _uint(binding["byte_length"], 1 << 32, f"bindings[{i}].byte_length", 1)
  events = _rows(policy["events"], "events")
  actions = _rows(policy["actions"], "actions")
  budgets = normative["capabilities"]["action_and_event_budgets"]
  if len(actions) > budgets["action_table_entries"] or len(events) > budgets["event_table_entries"]:
    raise PackageError("CU_TABLE_EXTENT", "$", "a table exceeds the target selector domain")
  _event_graph(events)
  producers = set()
  chains = 0
  for i, action in enumerate(actions):
    path = f"actions[{i}]"
    if not isinstance(action, dict):
      raise PackageError("CU_TABLE", path)
    kind = action.get("kind")
    if kind == "move":
      _fields(
        action,
        ["kind", "carrier", "binding", "direction", "l2_offset", "frame_offset", "byte_length", "event"],
        path,
      )
      if action["carrier"] not in ("static_index", "dynamic_range"):
        raise PackageError("CU_MOVE_CARRIER", path)
      binding = bindings[_uint(action["binding"], len(bindings) - 1, path + ".binding")]
      direction = action["direction"]
      if (
        direction not in ("l2_to_frame", "frame_to_l2")
        or ("r" if direction == "l2_to_frame" else "w") not in binding["access"]
      ):
        raise PackageError("CU_PERMISSION", path)
      length = _uint(action["byte_length"], U32, path + ".byte_length", 1)
      for field, limit in (("frame_offset", frame), ("l2_offset", binding["byte_length"])):
        start = _uint(action[field], U32, path + "." + field)
        if start > limit or length > limit - start:
          raise PackageError("CU_RANGE", path + "." + field, "interval outside declared extent")
    elif kind == "phase":
      _fields(action, ["kind", "instances", "event"], path)
      _uint(action["instances"], pairs, path + ".instances", 1)
    elif kind == "chain":
      chains += 1
      _fields(action, ["kind", "logical_slot", "bank", "event"], path)
      _uint(action["logical_slot"], pairs - 1, path + ".logical_slot")
      _uint(
        action["bank"],
        normative["capabilities"]["am_banks_and_bytes_per_instance"]["banks"] - 1,
        path + ".bank",
      )
    else:
      raise PackageError("CU_ACTION_KIND", path)
    token = _uint(action["event"], len(events) - 1, path + ".event")
    if token in producers:
      raise PackageError("CU_EVENT_PRODUCER", path + ".event", "duplicate static producer")
    producers.add(token)
  if len(producers) != len(events):
    raise PackageError("CU_EVENT_PRODUCER", "events", "unproduced event")
  return chains


def _committed_bytes(policy: dict[str, Any], expected_sha256: str) -> bytes:
  data = canonical(policy)
  if hashlib.sha256(data).hexdigest() != expected_sha256:
    raise PackageError("CU_POLICY_DIGEST", "$", "not the trusted policy commitment")
  return data


def validate_setup_policy(policy: dict[str, Any], *, target: dict[str, Any], expected_sha256: str) -> bytes:
  """Return the checked v1 bytes to stage; never infer an upgrade from the body."""
  normative = _verified_target(target, V1_TARGETS)
  _fields(policy, _HEADER, "$")
  _validate_sections(policy, normative, SCHEMA)
  return _committed_bytes(policy, expected_sha256)


@lru_cache(maxsize=1)
def policy_capacity() -> int:
  envelope = json.loads((H / "protocol/cu_setup_v1.json").read_bytes())["envelope"]
  return envelope["max_bytes"] - envelope["header_bytes"]


def validate_operation_policy(
  policy: dict[str, Any], *, target: dict[str, Any], expected_sha256: str, text_bytes: int
) -> bytes:
  """Check v2 permissions, not a program's execution or its dynamic chain ordering.

  The caller supplies the actual linked length and a prior commitment for that
  program, epoch and placement. Neither is recovered from the incoming policy.
  """
  normative = _verified_target(target, operation_targets())
  _fields(policy, [*_HEADER, "operations"], "$")
  chains = _validate_sections(policy, normative, OPERATION_SCHEMA)
  slot_bytes = normative["memory"]["itcm_bytes"] // len(slot_program_id_map())
  _uint(text_bytes, slot_bytes, "text_bytes", 8)  # at least a selector and its parent
  caps = normative["capabilities"]
  operations = _rows(policy["operations"], "operations")
  if not 1 <= len(operations) <= min(1 << 5, caps["action_and_event_budgets"]["action_table_entries"]):
    raise PackageError("CU_TABLE_EXTENT", "operations")

  groups = caps["operand_groups_and_bytes_per_instance"]["groups"]
  enabled = {m["name"] for m in mode_tables()["reference"]["modes"] if m["enabled"] is True}
  permissions: list[set[str]] = [set() for _ in range(chains)]
  seen = set()
  for i, row in enumerate(operations):
    path = f"operations[{i}]"
    _fields(row, _OPERATION_FIELDS, path)
    chain = _uint(row["chain"], chains - 1, path + ".chain")
    step = row["step"]
    if not isinstance(step, str) or step not in _STEP_MODES:
      raise PackageError("CU_OPERATION_STEP", path + ".step")
    mode = row["mode"]
    if mode not in _STEP_MODES[step] or mode not in enabled:
      raise PackageError("CU_OPERATION_MODE", path + ".mode")
    group = _uint(row["operand_group"], groups - 1 if step == "mac" else 0, path + ".operand_group")
    begin = _uint(row["pc_begin"], text_bytes - 4, path + ".pc_begin", 4)
    end = _uint(row["pc_end"], text_bytes, path + ".pc_end", begin + 4)
    if (begin | end) & 3:
      raise PackageError("CU_OPERATION_PC", path, "parent PC interval must be word aligned")
    # Overlapping windows are legal: it is the row ordinal, not the PC, that selects.
    key = (chain, step, begin, end, mode, group)
    if key in seen:
      raise PackageError("CU_DUPLICATE_OPERATION", path)
    seen.add(key)
    permissions[chain].add(step)
  for chain, steps in enumerate(permissions):
    if steps != _STEP_MODES.keys():
      raise PackageError("CU_OPERATION_INCOMPLETE", "operations", f"chain {chain} needs seed/mac/drain")

  data = _committed_bytes(policy, expected_sha256)
  if len(data) > policy_capacity():
    raise PackageError("CU_POLICY_CAPACITY", "$", "cannot fit the T002 envelope")
  return data


def _bool(value: Any, path: str) -> bool:
  if type(value) is not bool:
    raise PackageError("WRONG_TYPE", path, "requires boolean")
  return value


def _overlaps(a0: int, a1: int, b0: int, b1: int) -> bool:
  return a0 < b1 and b0 < a1


def _strided_overlap(a: range, a_width: int, b: range, b_width: int) -> bool:
  """Exact active byte intersection, excluding stride padding in both inputs."""
  if not _overlaps(a.start, a[-1] + a_width, b.start, b[-1] + b_width):
    return False
  i = j = 0
  while i < len(a) and j < len(b):
    if a[i] + a_width <= b[j]:
      i += 1
    elif b[j] + b_width <= a[i]:
      j += 1
    else:
      return True
  return False


def _event_ancestors(events: list[dict[str, Any]]) -> list[int]:
  """Compute transitive dependency masks over an already-verified acyclic event DAG."""
  memo: list[int | None] = [None] * len(events)

  def visit(idx: int) -> int:
    cached = memo[idx]
    if cached is not None:
      return cached
    mask = 0
    for parent in events[idx]["after"]:
      mask |= (1 << parent) | visit(parent)
    memo[idx] = mask
    return mask

  return [visit(i) for i in range(len(events))]


def _r5_enabled_modes(family: str) -> dict[str, dict[str, Any]]:
  tables = mode_tables()
  if family not in tables:
    raise PackageError("CU_CHAIN_FAMILY", f"mode_tables.{family}")
  return {m["name"]: m for m in tables[family]["modes"] if m["enabled"] is True}


def _validate_r5_expr(
  node: Any,
  path: str,
  *,
  bindings: list[dict[str, Any]],
  chain_shapes: list[tuple[int, int]],
  depth: int,
  counter: list[int],
) -> tuple[str, tuple[int, ...] | None, int | None, bool, bool]:
  """Validate an output value expression node.

  Returns (dtype, shape_or_none, count_or_none, is_scalar_const, is_raw_chain_acc).
  """
  if depth > _R5_EXPR_MAX_DEPTH:
    raise PackageError("CU_OUTPUT_EXPR_DEPTH", path, f"depth exceeds {_R5_EXPR_MAX_DEPTH}")
  counter[0] += 1
  if counter[0] > _R5_EXPR_MAX_NODES:
    raise PackageError("CU_OUTPUT_EXPR_NODES", path, f"nodes exceed {_R5_EXPR_MAX_NODES}")
  if not isinstance(node, dict):
    raise PackageError("WRONG_TYPE", path, "expected an expression object")
  if "op" not in node:
    raise PackageError("MISSING_FIELD", path + ".op")
  op = node["op"]
  if type(op) is not str:
    raise PackageError("CU_OUTPUT_OP", path + ".op")

  if op == "chain_acc":
    _fields(node, ["op", "chain", "occurrence"], path)
    chain = _uint(node["chain"], len(chain_shapes) - 1, path + ".chain")
    _uint(node["occurrence"], U32, path + ".occurrence")
    m, n = chain_shapes[chain]
    return ("fp32", (m, n), m * n, False, True)

  if op == "binding_in":
    _fields(node, ["op", "binding", "offset", "byte_length", "dtype"], path)
    binding = bindings[_uint(node["binding"], len(bindings) - 1, path + ".binding")]
    if "r" not in binding["access"]:
      raise PackageError("CU_PERMISSION", path + ".binding", "input requires read permission")
    dtype = node["dtype"]
    if type(dtype) is not str or dtype not in _R5_DTYPES:
      raise PackageError("CU_OUTPUT_DTYPE", path + ".dtype")
    elem = _R5_DTYPES[dtype]
    offset = _uint(node["offset"], U32, path + ".offset")
    length = _uint(node["byte_length"], U32, path + ".byte_length", 1)
    if offset % elem or length % elem:
      raise PackageError("CU_OUTPUT_ALIGN", path, f"requires {elem}-byte alignment")
    limit = binding["byte_length"]
    if offset > limit or length > limit - offset:
      raise PackageError("CU_RANGE", path, "slice outside binding extent")
    return (dtype, None, length // elem, False, False)

  if op == "binding_select":
    _fields(
      node,
      ["op", "binding", "offsets", "slice_bytes", "dtype", "selector_binding", "selector_offset"],
      path,
    )
    binding = bindings[_uint(node["binding"], len(bindings) - 1, path + ".binding")]
    selector = bindings[_uint(node["selector_binding"], len(bindings) - 1, path + ".selector_binding")]
    if "r" not in binding["access"]:
      raise PackageError("CU_PERMISSION", path + ".binding", "binding_select requires read permission")
    if "r" not in selector["access"]:
      raise PackageError("CU_PERMISSION", path + ".selector_binding", "selector requires read permission")
    dtype = node["dtype"]
    if type(dtype) is not str or dtype not in _R5_DTYPES:
      raise PackageError("CU_OUTPUT_DTYPE", path + ".dtype")
    elem = _R5_DTYPES[dtype]
    slice_bytes = _uint(node["slice_bytes"], U32, path + ".slice_bytes", 1)
    if slice_bytes % elem:
      raise PackageError("CU_OUTPUT_ALIGN", path + ".slice_bytes", f"requires {elem}-byte alignment")
    offsets = _rows(node["offsets"], path + ".offsets")
    if not 1 <= len(offsets) <= (1 << 16):
      raise PackageError("CU_RANGE", path + ".offsets", "requires 1..65536 offsets")
    limit = binding["byte_length"]
    for idx, off_val in enumerate(offsets):
      off = _uint(off_val, U32, f"{path}.offsets[{idx}]")
      if off % elem:
        raise PackageError("CU_OUTPUT_ALIGN", f"{path}.offsets[{idx}]", f"requires {elem}-byte alignment")
      if off > limit or slice_bytes > limit - off:
        raise PackageError("CU_RANGE", f"{path}.offsets[{idx}]", "candidate slice outside binding extent")
    sel_off = _uint(node["selector_offset"], U32, path + ".selector_offset")
    if sel_off & 1:
      raise PackageError("CU_OUTPUT_ALIGN", path + ".selector_offset", "requires 2-byte alignment")
    sel_limit = selector["byte_length"]
    if sel_off > sel_limit or 2 > sel_limit - sel_off:
      raise PackageError("CU_RANGE", path + ".selector_offset", "selector outside binding extent")
    return (dtype, None, slice_bytes // elem, False, False)

  if op == "const_fp32":
    _fields(node, ["op", "bits"], path)
    _uint(node["bits"], U32, path + ".bits")
    return ("fp32", None, 1, True, False)

  if op == "const_bf16":
    _fields(node, ["op", "bits"], path)
    _uint(node["bits"], (1 << 16) - 1, path + ".bits")
    return ("bf16", None, 1, True, False)

  if op not in _R5_TRANSFORMS:
    raise PackageError("CU_OUTPUT_OP", path + ".op")

  _fields(node, ["op", "in"], path)
  arity, sig = _R5_TRANSFORMS[op]
  args = _rows(node["in"], path + ".in")
  if len(args) != arity:
    raise PackageError("CU_OUTPUT_ARITY", path + ".in", f"{op} requires {arity} input(s)")
  children = [
    _validate_r5_expr(
      arg,
      f"{path}.in[{idx}]",
      bindings=bindings,
      chain_shapes=chain_shapes,
      depth=depth + 1,
      counter=counter,
    )
    for idx, arg in enumerate(args)
  ]
  if op == "copy":
    return children[0]
  assert sig is not None
  in_dtype, out_dtype = sig
  for idx, (c_dtype, _, _, _, c_raw_acc) in enumerate(children):
    if c_dtype != in_dtype:
      raise PackageError("CU_OUTPUT_DTYPE", f"{path}.in[{idx}]", f"{op} requires {in_dtype}")
    if op != "narrow_rne" and c_raw_acc:
      raise PackageError(
        "CU_OUTPUT_CHAIN_ACC", f"{path}.in[{idx}]", "chain_acc requires narrow_rne before FP32 arithmetic"
      )
  if arity == 1:
    _, c_shape, c_count, c_scalar, _ = children[0]
    return (out_dtype, c_shape, c_count, c_scalar, False)
  merged_shape: tuple[int, ...] | None = None
  merged_count: int | None = None
  all_scalar = True
  for idx, (_, c_shape, c_count, c_scalar, _) in enumerate(children):
    if c_scalar:
      continue
    all_scalar = False
    if merged_count is None:
      merged_count = c_count
    elif c_count != merged_count:
      raise PackageError("CU_OUTPUT_SHAPE", f"{path}.in[{idx}]", "mismatched element count")
    if c_shape is not None:
      if merged_shape is None:
        merged_shape = c_shape
      elif c_shape != merged_shape:
        raise PackageError("CU_OUTPUT_SHAPE", f"{path}.in[{idx}]", "mismatched tensor shape")
  if all_scalar:
    return (out_dtype, None, 1, True, False)
  return (out_dtype, merged_shape, merged_count, False, False)


def validate_r5_policy(
  policy: dict[str, Any],
  *,
  target: dict[str, Any],
  expected_sha256: str,
  text_bytes: int,
  stack_low: int = 0,
  stack_top: int = 0,
) -> bytes:
  """Validate a T002 R5 (cn_cu_setup_policy/v3) staging policy; never grants execution.

  Selects v3 explicitly against an independently verified allowlisted original-RVV target
  and a prior trusted commitment digest. ELF/CFG proof and runtime execution authorization
  belong to separate later stages.
  """
  normative = _verified_target(target, R5_TARGETS)
  caps = normative["capabilities"]
  if caps.get("rvv_service_variant") != "original":
    raise PackageError("CU_TARGET", "target", "R5 requires original RVV target")
  _fields(policy, _R5_HEADER, "$")
  entry_class = policy["entry_class"]
  if (
    type(entry_class) is not str
    or entry_class != "cu_frame"
    or "uce" not in caps["supported_entry_classes"]
  ):
    raise PackageError("CU_ENTRY_CLASS", "$.entry_class")

  chain_action_count = _validate_sections(policy, normative, R5_SCHEMA)
  frame = policy["frame_bytes"]
  if caps["context_count"] * frame > normative["memory"]["user_spm_per_bank"]:
    raise PackageError("CU_RANGE", "frame_bytes", "exceeds per-bank user SPM budget")

  slot_bytes = normative["memory"]["itcm_bytes"] // len(slot_program_id_map())
  _uint(text_bytes, slot_bytes, "text_bytes", 4)
  if text_bytes & 3:
    raise PackageError("CU_RANGE", "text_bytes", "text_bytes must be 4-byte aligned")

  _uint(stack_low, frame, "stack_low")
  _uint(stack_top, frame, "stack_top")
  if stack_low != 0 or stack_top != 0:
    if stack_low >= stack_top:
      raise PackageError("CU_STACK", "stack_low", "nonempty stack requires stack_low < stack_top")
    if stack_top & 15:
      raise PackageError(
        "CU_EXEC_STACK_ALIGNMENT", "stack_top", "nonempty stack_top must be 16-byte aligned"
      )

  bindings = policy["bindings"]
  actions = policy["actions"]
  events = policy["events"]
  budgets = caps["action_and_event_budgets"]
  action_cap = min(1 << 5, budgets["action_table_entries"])
  if not 1 <= len(bindings) <= len(actions) <= action_cap:
    raise PackageError("CU_TABLE_EXTENT", "bindings", "requires 1 <= len(bindings) <= len(actions) <= 32")

  used_bindings: set[int] = set()
  move_actions: list[tuple[int, dict[str, Any]]] = []
  phase_actions: list[dict[str, Any]] = []
  chain_actions: list[dict[str, Any]] = []
  for i, action in enumerate(actions):
    kind = action["kind"]
    if kind == "move":
      used_bindings.add(action["binding"])
      move_actions.append((i, action))
      if (action["l2_offset"] | action["frame_offset"] | action["byte_length"]) & 1:
        raise PackageError("CU_MOVE_ALIGN", f"actions[{i}]", "move offsets and length must be BF16 aligned")
      if stack_top and _overlaps(
        action["frame_offset"], action["frame_offset"] + action["byte_length"], stack_low, stack_top
      ):
        raise PackageError("CU_STACK_OVERLAP", f"actions[{i}]", "move overlaps verified stack")
    elif kind == "phase":
      phase_actions.append(action)
    elif kind == "chain":
      chain_actions.append(action)
  if len(used_bindings) != len(bindings):
    raise PackageError("CU_UNUSED_BINDING", "bindings", "each binding must be used by at least one move")

  views = _rows(policy["views"], "views")
  if not 1 <= len(views) <= _R5_MAX_VIEWS:
    raise PackageError("CU_TABLE_EXTENT", "views")
  seen_views: set[tuple[int, int, int, int, bool, bool]] = set()
  for i, view in enumerate(views):
    path = f"views[{i}]"
    _fields(view, _R5_VIEW_FIELDS, path)
    offset = _uint(view["offset"], U32, path + ".offset")
    length = _uint(view["byte_length"], U32, path + ".byte_length", 1)
    if offset > frame or length > frame - offset:
      raise PackageError("CU_RANGE", path, "view outside frame_bytes")
    if stack_top and _overlaps(offset, offset + length, stack_low, stack_top):
      raise PackageError("CU_STACK_OVERLAP", path, "view overlaps verified stack")
    pc_begin = _uint(view["pc_begin"], text_bytes - 4, path + ".pc_begin", 0)
    pc_end = _uint(view["pc_end"], text_bytes, path + ".pc_end", pc_begin + 4)
    if (pc_begin | pc_end) & 3:
      raise PackageError("CU_VIEW_PC", path, "view PC interval must be word aligned")
    readable = _bool(view["readable"], path + ".readable")
    writable = _bool(view["writable"], path + ".writable")
    if not (readable or writable):
      raise PackageError("CU_PERMISSION", path, "view must be readable or writable")
    key = (offset, length, pc_begin, pc_end, readable, writable)
    if key in seen_views:
      raise PackageError("CU_DUPLICATE_VIEW", path)
    seen_views.add(key)

  for i, action in move_actions:
    f0 = action["frame_offset"]
    f1 = f0 + action["byte_length"]
    need_write = action["direction"] == "l2_to_frame"
    if action["carrier"] == "static_index":
      ok = any(
        (v["writable"] if need_write else v["readable"])
        and v["offset"] <= f0
        and f1 <= v["offset"] + v["byte_length"]
        for v in views
      )
    else:
      ok = any(
        (v["writable"] if need_write else v["readable"])
        and min(f1, v["offset"] + v["byte_length"]) >= (max(f0, v["offset"]) + 1) // 2 * 2 + 2
        for v in views
      )
    if not ok:
      raise PackageError("CU_PERMISSION", f"actions[{i}]", "no authorizing view matches move access")

  pairs = policy["task_pairs"]
  chains = _rows(policy["chains"], "chains")
  operations = _rows(policy["operations"], "operations")
  chain_shapes: list[tuple[int, int]] = []
  if pairs == 0:
    if phase_actions or chain_actions or chains or operations:
      raise PackageError("CU_TABLE_EXTENT", "task_pairs", "matrix rows forbidden when task_pairs == 0")
  else:
    if not phase_actions:
      raise PackageError("CU_TABLE_EXTENT", "actions", "task_pairs >= 1 requires at least one phase action")
    if not 1 <= len(chains) <= _R5_MAX_CHAINS or len(chains) != chain_action_count:
      raise PackageError("CU_TABLE_EXTENT", "chains")
    if not 3 * len(chains) <= len(operations) <= action_cap:
      raise PackageError("CU_TABLE_EXTENT", "operations")

    ancestors = _event_ancestors(events)
    family_modes = {fam: _r5_enabled_modes(fam) for fam in _R5_FAMILY_STEPS}
    geom = caps["block_geometry"]
    tn_max = geom["logical_output_mn"][1]
    k_block = geom["k_block"]
    elem_bytes = geom["operand_element_bytes"]
    group_bytes = caps["operand_groups_and_bytes_per_instance"]["payload_bytes_per_group"]
    side_limit = group_bytes // 2

    owned_phases: set[int] = set()
    chain_meta: list[tuple[int, str, int, int | None]] = []
    # A shared address alone cannot select a destination. Unordered consumers
    # in the same phase must differ by load PC or by their source interval.
    loads: list[tuple[int, int, int, int, range, int]] = []
    for i, row in enumerate(chains):
      path = f"chains[{i}]"
      if not isinstance(row, dict):
        raise PackageError("WRONG_TYPE", path, "expected an object")
      if "source" not in row:
        raise PackageError("MISSING_FIELD", path + ".source")
      source = row["source"]
      if type(source) is not str or source not in ("vrf", "preload"):
        raise PackageError("CU_CHAIN_SOURCE", path + ".source")
      _fields(row, _R5_CHAIN_COMMON if source == "vrf" else [*_R5_CHAIN_COMMON, *_R5_CHAIN_PRELOAD], path)
      phase = _uint(row["phase"], len(phase_actions) - 1, path + ".phase")
      phase_action = phase_actions[phase]
      chain_action = chain_actions[i]
      if chain_action["logical_slot"] >= phase_action["instances"]:
        raise PackageError("CU_RANGE", path + ".phase", "chain logical_slot exceeds owning phase instances")
      if not (ancestors[chain_action["event"]] & (1 << phase_action["event"])):
        raise PackageError("CU_CHAIN_ORDER", path + ".phase", "chain event must causally depend on phase")
      owned_phases.add(phase)

      family = row["family"]
      if type(family) is not str or family not in _R5_FAMILY_STEPS:
        raise PackageError("CU_CHAIN_FAMILY", path + ".family")
      enabled = family_modes[family]
      tm_max = max(m["tm"] for m in enabled.values())
      m_dim = _uint(row["m"], tm_max, path + ".m", 1)
      n_dim = _uint(row["n"], tn_max, path + ".n", 1)
      k_dim = _uint(row["k"], U32, path + ".k", 1)
      m_mask = _uint(row["m_mask"], (1 << tm_max) - 1, path + ".m_mask", 1)
      n_mask = _uint(row["n_mask"], (1 << tn_max) - 1, path + ".n_mask", 1)
      if m_mask != (1 << m_dim) - 1:
        raise PackageError("CU_CHAIN_MASK", path + ".m_mask", "m_mask must be low prefix (1 << m) - 1")
      if n_mask != (1 << n_dim) - 1:
        raise PackageError("CU_CHAIN_MASK", path + ".n_mask", "n_mask must be low prefix (1 << n) - 1")

      slice_k: int | None = None
      if source == "preload":
        slice_k = _uint(row["slice_k"], min(k_dim, k_block), path + ".slice_k", 1)
        a_row = elem_bytes * m_dim
        b_row = elem_bytes * n_dim
        if (
          slice_k * a_row > side_limit
          or slice_k * b_row > side_limit
          or slice_k * (a_row + b_row) > group_bytes
        ):
          raise PackageError(
            "CU_PRELOAD_OVERFLOW", path + ".slice_k", "slice exceeds operand group capacity"
          )
        a_view = views[_uint(row["a_view"], len(views) - 1, path + ".a_view")]
        b_view = views[_uint(row["b_view"], len(views) - 1, path + ".b_view")]
        if not a_view["readable"]:
          raise PackageError("CU_PERMISSION", path + ".a_view", "preload A view must be readable")
        if not b_view["readable"]:
          raise PackageError("CU_PERMISSION", path + ".b_view", "preload B view must be readable")
        a_off = _uint(row["a_offset"], U32, path + ".a_offset")
        b_off = _uint(row["b_offset"], U32, path + ".b_offset")
        a_stride = _uint(row["a_stride"], U32, path + ".a_stride", a_row)
        b_stride = _uint(row["b_stride"], U32, path + ".b_stride", b_row)
        if (a_off | b_off | a_stride | b_stride) & 1:
          raise PackageError("CU_PRELOAD_ALIGN", path, "preload offsets and strides must be BF16 aligned")
        if a_off > a_view["byte_length"] or (k_dim - 1) * a_stride + a_row > a_view["byte_length"] - a_off:
          raise PackageError("CU_RANGE", path + ".a_offset", "preload A span exceeds view extent")
        if b_off > b_view["byte_length"] or (k_dim - 1) * b_stride + b_row > b_view["byte_length"] - b_off:
          raise PackageError("CU_RANGE", path + ".b_offset", "preload B span exceeds view extent")
        la_begin = _uint(
          row["load_a_begin"], a_view["pc_end"] - 4, path + ".load_a_begin", a_view["pc_begin"]
        )
        la_end = _uint(row["load_a_end"], a_view["pc_end"], path + ".load_a_end", la_begin + 4)
        lb_begin = _uint(
          row["load_b_begin"], b_view["pc_end"] - 4, path + ".load_b_begin", b_view["pc_begin"]
        )
        lb_end = _uint(row["load_b_end"], b_view["pc_end"], path + ".load_b_end", lb_begin + 4)
        if (la_begin | la_end | lb_begin | lb_end) & 3:
          raise PackageError("CU_PRELOAD_PC", path, "preload PC intervals must be word aligned")
        if _overlaps(la_begin, la_end, lb_begin, lb_end):
          raise PackageError("CU_PRELOAD_PC", path, "preload A and B PC intervals must be disjoint")
        event = chain_action["event"]
        for view, delta, stride, width, begin, end in (
          (a_view, a_off, a_stride, a_row, la_begin, la_end),
          (b_view, b_off, b_stride, b_row, lb_begin, lb_end),
        ):
          lo = view["offset"] + delta
          if lo & 1:
            raise PackageError("CU_PRELOAD_ALIGN", path, "unaligned Frame source")
          starts = range(lo, lo + k_dim * stride, stride)
          for old_phase, old_event, pc0, pc1, old_starts, old_width in loads:
            if old_phase != phase or old_event == event:
              continue
            if ancestors[event] & (1 << old_event) or ancestors[old_event] & (1 << event):
              continue
            if _overlaps(begin, end, pc0, pc1) and _strided_overlap(starts, width, old_starts, old_width):
              raise PackageError("CU_AMBIGUOUS_PRELOAD", path)
          loads.append((phase, event, begin, end, starts, width))
      chain_shapes.append((m_dim, n_dim))
      chain_meta.append((phase, family, k_dim, slice_k))

    if len(owned_phases) != len(phase_actions):
      raise PackageError("CU_UNUSED_PHASE", "chains", "every phase action must own at least one chain")

    single_instance = caps["physical_instance_count"] == 1
    min_pc = 0 if single_instance else 4
    permissions: list[set[str]] = [set() for _ in chains]
    mac_tks: list[set[int]] = [set() for _ in chains]
    seen_ops: set[tuple[int, str, int, int, str]] = set()
    n1_windows: dict[tuple[str, int], list[tuple[int, int]]] = {}
    for i, row in enumerate(operations):
      path = f"operations[{i}]"
      _fields(row, _R5_OPERATION_FIELDS, path)
      chain = _uint(row["chain"], len(chains) - 1, path + ".chain")
      phase, family, _, _ = chain_meta[chain]
      step = row["step"]
      if type(step) is not str or step not in _R5_FAMILY_STEPS[family]:
        raise PackageError("CU_OPERATION_STEP", path + ".step")
      mode = row["mode"]
      enabled = family_modes[family]
      if type(mode) is not str or mode not in _R5_FAMILY_STEPS[family][step] or mode not in enabled:
        raise PackageError("CU_OPERATION_MODE", path + ".mode")
      begin = _uint(row["pc_begin"], text_bytes - 4, path + ".pc_begin", min_pc)
      end = _uint(row["pc_end"], text_bytes, path + ".pc_end", begin + 4)
      if (begin | end) & 3:
        raise PackageError("CU_OPERATION_PC", path, "parent PC interval must be word aligned")
      op_key = (chain, step, begin, end, mode)
      if op_key in seen_ops:
        raise PackageError("CU_DUPLICATE_OPERATION", path)
      seen_ops.add(op_key)
      if single_instance:
        bucket = n1_windows.setdefault((step, phase), [])
        if any(_overlaps(begin, end, b0, b1) for b0, b1 in bucket):
          raise PackageError("CU_N1_AMBIGUOUS_PARENT", path, "overlapping (step, phase) PC window on N=1")
        bucket.append((begin, end))
      permissions[chain].add(step)
      if step == "mac":
        mac_tks[chain].add(enabled[mode]["tk"])

    for c, steps in enumerate(permissions):
      if steps != _STEP_MODES.keys():
        raise PackageError("CU_OPERATION_INCOMPLETE", "operations", f"chain {c} needs seed/mac/drain")
      _, _, k_dim, slice_k = chain_meta[c]
      if 1 not in mac_tks[c]:
        if k_dim & 1:
          raise PackageError("CU_CHAIN_TAIL_MODE", f"chains[{c}].k", "odd k requires a TK1 MAC mode")
        if slice_k is not None and (slice_k & 1):
          raise PackageError(
            "CU_CHAIN_TAIL_MODE", f"chains[{c}].slice_k", "odd slice_k requires a TK1 MAC mode"
          )

  outputs = _rows(policy["outputs"], "outputs")
  writable_bindings = {i for i, b in enumerate(bindings) if "w" in b["access"]}
  if not writable_bindings:
    if outputs:
      raise PackageError("CU_TABLE_EXTENT", "outputs", "outputs must be empty without writable bindings")
  else:
    if not 1 <= len(outputs) <= _R5_MAX_OUTPUTS:
      raise PackageError("CU_TABLE_EXTENT", "outputs")
    partitions: dict[int, list[tuple[int, int]]] = {i: [] for i in writable_bindings}
    for i, seg in enumerate(outputs):
      path = f"outputs[{i}]"
      _fields(seg, _R5_OUTPUT_FIELDS, path)
      b_idx = _uint(seg["binding"], len(bindings) - 1, path + ".binding")
      if b_idx not in writable_bindings:
        raise PackageError("CU_PERMISSION", path + ".binding", "output binding must be writable")
      dtype = seg["dtype"]
      if type(dtype) is not str or dtype not in _R5_DTYPES:
        raise PackageError("CU_OUTPUT_DTYPE", path + ".dtype")
      elem = _R5_DTYPES[dtype]
      layout = seg["layout"]
      if type(layout) is not str or layout not in ("contiguous_row_major", "vector_1d"):
        raise PackageError("CU_OUTPUT_LAYOUT", path + ".layout")
      l2_off = _uint(seg["l2_offset"], U32, path + ".l2_offset")
      seg_len = _uint(seg["byte_length"], U32, path + ".byte_length", 1)
      if l2_off % elem or seg_len % elem:
        raise PackageError("CU_OUTPUT_ALIGN", path, f"requires {elem}-byte alignment")
      b_len = bindings[b_idx]["byte_length"]
      if l2_off > b_len or seg_len > b_len - l2_off:
        raise PackageError("CU_RANGE", path, "output segment outside binding extent")
      raw_shape = _rows(seg["shape"], path + ".shape")
      expected_rank = 1 if layout == "vector_1d" else 2
      if len(raw_shape) != expected_rank:
        raise PackageError("CU_OUTPUT_SHAPE", path + ".shape", f"{layout} requires rank {expected_rank}")
      shape = tuple(_uint(dim, U32, f"{path}.shape[{d}]", 1) for d, dim in enumerate(raw_shape))
      seg_count = math.prod(shape)
      if seg_count * elem != seg_len:
        raise PackageError("CU_OUTPUT_SHAPE", path + ".shape", "shape product * dtype size != byte_length")
      expr_dtype, expr_shape, expr_count, expr_scalar, expr_raw_acc = _validate_r5_expr(
        seg["value"], path + ".value", bindings=bindings, chain_shapes=chain_shapes, depth=1, counter=[0]
      )
      if expr_raw_acc:
        raise PackageError(
          "CU_OUTPUT_CHAIN_ACC", path + ".value", "direct FP32 chain_acc output is forbidden"
        )
      if expr_dtype != dtype:
        raise PackageError(
          "CU_OUTPUT_DTYPE", path + ".value", f"expression yields {expr_dtype}, expected {dtype}"
        )
      if not expr_scalar:
        if expr_count != seg_count:
          raise PackageError(
            "CU_OUTPUT_SHAPE", path + ".value", "expression element count != segment shape"
          )
        if expr_shape is not None and expr_shape != shape:
          raise PackageError(
            "CU_OUTPUT_SHAPE", path + ".value", "expression shape != declared output shape"
          )
      partitions[b_idx].append((l2_off, l2_off + seg_len))

    for b_idx, spans in partitions.items():
      spans.sort()
      cursor = 0
      for start, end in spans:
        if start != cursor:
          raise PackageError(
            "CU_OUTPUT_COVERAGE", f"bindings[{b_idx}]", "outputs must partition binding exactly"
          )
        cursor = end
      if cursor != bindings[b_idx]["byte_length"]:
        raise PackageError(
          "CU_OUTPUT_COVERAGE", f"bindings[{b_idx}]", "outputs do not cover binding extent"
        )

  data = _committed_bytes(policy, expected_sha256)
  if not 1 <= len(data) <= policy_capacity():
    raise PackageError("CU_POLICY_CAPACITY", "$", "cannot fit the T002 envelope")
  return data


# ---------------------------------------------------------------------------
# V4 (review_revision 6) policy contract, R6 seal gate, and projection helpers
# ---------------------------------------------------------------------------

V4_SCHEMA = "cn_cu_setup_policy/v4"
V4_TARGETS = frozenset({"cu_c2_n1", "cu_c2_n2", "cu_c2_n3", QUAD_TARGET})
V4_SEAL_SHA256 = "5cd09b5368a2f4f86c89a763b3956f23156d1abf2608c7e4f8943b4d8f740c16"
_V4_HEADER = [
  *_HEADER,
  "entry_class",
  "operations",
  "views",
  "chains",
  "values",
  "chain_inputs",
  "outputs",
  "last_use",
]
_V4_CHAIN_PRELOAD = [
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
]
_V4_MAX_SOURCE_LOCKS = 32
_V4_MIN_TABLE_WORDS = 36
_V4_MAX_TABLE_WORDS = 1501


def require_v4_interface() -> str:
  """Require the exact verified V4-02 R6 seal; keeps R5 isolated."""
  from hardware.coral_nexus.protocol import cu_freeze

  try:
    seal = cu_freeze.run("verify")
  except (OSError, ValueError) as exc:
    raise PackageError("CU_V4_SEAL", "cu_frame", "unverified V4 R6 interface") from exc
  if hashlib.sha256(cu_freeze._bytes(seal)).hexdigest() != V4_SEAL_SHA256:
    raise PackageError("CU_V4_SEAL", "cu_frame", "not the accepted V4 R6 seal")
  return V4_SEAL_SHA256


def v4_table_words(
  bindings: int, actions: int, operations: int, views: int, chains: int, source_locks: int
) -> int:
  """Compute exact cn_cu_exec/v4 64-bit word count for one slot."""
  return 13 + 3 * bindings + 14 * actions + 8 * operations + 6 * views + 24 * chains + 8 * source_locks


def check_v4_table_capacity(
  bindings: int, actions: int, operations: int, views: int, chains: int, source_locks: int
) -> int:
  """Enforce cn_cu_exec/v4 source-lock count (<= 32) and per-slot word cap (<= 1501 < 2^11)."""
  if type(source_locks) is not int or not 0 <= source_locks <= _V4_MAX_SOURCE_LOCKS:
    raise PackageError(
      "CU_TABLE_EXTENT",
      "source_locks",
      f"source_lock_count {source_locks!r} exceeds {_V4_MAX_SOURCE_LOCKS}",
    )
  words = v4_table_words(bindings, actions, operations, views, chains, source_locks)
  if not _V4_MIN_TABLE_WORDS <= words <= _V4_MAX_TABLE_WORDS:
    raise PackageError(
      "CU_TABLE_EXTENT",
      "exec_table",
      f"table words {words} outside [{_V4_MIN_TABLE_WORDS}, {_V4_MAX_TABLE_WORDS}]",
    )
  return words


def project_v4_source_locks(policy: dict[str, Any]) -> list[dict[str, int]]:
  """Project canonical deduplicated W4 source_locks[] matching cu_v4_codec.py bit-for-bit.

  Deduplicates by (producer_kind, producer_ref, view, frame_offset, byte_length, value_id)
  so same-version fanout merges while temporal Frame reuse across distinct value_ids emits
  distinct source locks.
  """
  actions = policy["actions"]
  events = policy["events"]
  views = policy["views"]
  chains = policy["chains"]
  values = policy["values"]
  chain_inputs = policy["chain_inputs"]
  chain_events = [int(a["event"]) for a in actions if a["kind"] == "chain"]
  event_masks = [sum(1 << int(d) for d in ev["after"]) for ev in events]

  def _upstream_chain_event_mask(root_vid: int) -> int:
    seen_v: set[int] = set()
    stk = [root_vid]
    mask = 0
    while stk:
      cur = stk.pop()
      if cur in seen_v:
        continue
      seen_v.add(cur)
      node = values[cur]
      if node["op"] == "chain_acc":
        mask |= 1 << chain_events[int(node["chain"])]
      elif "in" in node:
        for child in node["in"]:
          stk.append(int(child))
    return mask

  lock_index: dict[tuple[int, int, int, int, int, int], int] = {}
  locks: list[dict[str, int]] = []
  fallback_flags: list[bool] = []
  for c_idx, ch in enumerate(chains):
    if ch["source"] == "vrf":
      continue
    ci = chain_inputs[c_idx]
    for side, dim, src_key in (("a", int(ch["m"]), "a_src"), ("b", int(ch["n"]), "b_src")):
      kind = 0 if ci[src_key] == "external" else 1
      ref = int(ch[f"{side}_ref"])
      v_idx = int(ch[f"{side}_view"])
      f_off = int(views[v_idx]["offset"]) + int(ch[f"{side}_offset"])
      span_len = (int(ch["k"]) - 1) * int(ch[f"{side}_stride"]) + 2 * dim
      value_id = int(ci[side])
      key = (kind, ref, v_idx, f_off, span_len, value_id)
      if key not in lock_index:
        if len(locks) >= _V4_MAX_SOURCE_LOCKS:
          raise PackageError("CU_TABLE_EXTENT", "source_locks", "source_locks exceeds 32")
        fallback = False
        if kind == 0:
          dep_mask = 1 << int(actions[ref]["event"])
        else:
          dep_mask = _upstream_chain_event_mask(value_id)
          if dep_mask == 0:
            dep_mask = event_masks[chain_events[c_idx]]
            fallback = True
        lock_index[key] = len(locks)
        locks.append(
          {
            "producer_kind": kind,
            "producer_ref": ref,
            "view": v_idx,
            "frame_offset": f_off,
            "byte_length": span_len,
            "depends_mask": dep_mask,
            "consumer_chain_mask": 0,
            "expected_reads": 0,
          }
        )
        fallback_flags.append(fallback)
      lid = lock_index[key]
      if fallback_flags[lid]:
        locks[lid]["depends_mask"] &= event_masks[chain_events[c_idx]]
      locks[lid]["consumer_chain_mask"] |= 1 << c_idx
      locks[lid]["expected_reads"] += int(ch["k"])
  return locks


def _span_within(sub_off: int, sub_len: int, sup_off: int, sup_len: int) -> bool:
  return (
    sub_len > 0
    and sub_off >= sup_off
    and (sub_off - sup_off) <= sup_len
    and sub_len <= sup_len - (sub_off - sup_off)
  )


def validate_v4_policy(
  policy: dict[str, Any],
  *,
  target: dict[str, Any],
  expected_sha256: str,
  text_bytes: int,
  stack_low: int = 0,
  stack_top: int = 0,
) -> bytes:
  """Validate a V4-02/V4-03 (cn_cu_setup_policy/v4) staging policy; never grants execution.

  Explicitly requires cn_cu_setup_policy/v4 without version inference or R5 fallback,
  validates all three independent size domains, delegates values/chain_inputs/outputs
  to V4ValueGraph, checks joint event+value acyclicity and external preload binding/L2
  containment, and verifies the caller's prior commitment digest.
  """
  from .cu_values import V4ValueGraph

  if not isinstance(policy, dict):
    raise PackageError("WRONG_TYPE", "$", "policy must be an object")
  if policy.get("schema") != V4_SCHEMA:
    raise PackageError(
      "CU_POLICY_VERSION", "$.schema", f"expected {V4_SCHEMA}, got {policy.get('schema')!r}"
    )
  for req_v4 in ("values", "chain_inputs", "last_use"):
    if req_v4 not in policy:
      raise PackageError("CU_POLICY_VERSION", f"$.{req_v4}", f"v4 policy missing {req_v4}")
  _fields(policy, _V4_HEADER, "$")

  # Check 7888 B policy envelope early in O(len(policy)) before deeper graph work.
  try:
    data = canonical(policy)
  except (TypeError, ValueError) as exc:
    raise PackageError("WRONG_TYPE", "$", f"non-canonical JSON value: {exc}") from exc
  if not 1 <= len(data) <= policy_capacity():
    raise PackageError(
      "CU_POLICY_CAPACITY", "$", f"canonical policy bytes {len(data)} exceeds {policy_capacity()}"
    )

  normative = _verified_target(target, V4_TARGETS)
  caps = normative["capabilities"]
  if caps.get("rvv_service_variant") != "original":
    raise PackageError("CU_TARGET", "target", "V4 requires original RVV target")
  entry_class = policy["entry_class"]
  if (
    type(entry_class) is not str
    or entry_class != "cu_frame"
    or "uce" not in caps["supported_entry_classes"]
  ):
    raise PackageError("CU_ENTRY_CLASS", "$.entry_class")

  chain_action_count = _validate_sections(policy, normative, V4_SCHEMA)
  frame = policy["frame_bytes"]
  if caps["context_count"] * frame > normative["memory"]["user_spm_per_bank"]:
    raise PackageError("CU_RANGE", "frame_bytes", "exceeds per-bank user SPM budget")

  slot_bytes = normative["memory"]["itcm_bytes"] // len(slot_program_id_map())
  _uint(text_bytes, slot_bytes, "text_bytes", 4)
  if text_bytes & 3:
    raise PackageError("CU_RANGE", "text_bytes", "text_bytes must be 4-byte aligned")

  _uint(stack_low, frame, "stack_low")
  _uint(stack_top, frame, "stack_top")
  if stack_low != 0 or stack_top != 0:
    if stack_low >= stack_top:
      raise PackageError("CU_STACK", "stack_low", "nonempty stack requires stack_low < stack_top")
    if stack_top & 15:
      raise PackageError(
        "CU_EXEC_STACK_ALIGNMENT", "stack_top", "nonempty stack_top must be 16-byte aligned"
      )

  bindings = policy["bindings"]
  actions = policy["actions"]
  events = policy["events"]
  budgets = caps["action_and_event_budgets"]
  action_cap = min(1 << 5, budgets["action_table_entries"])
  if not 1 <= len(bindings) <= len(actions) <= action_cap:
    raise PackageError("CU_TABLE_EXTENT", "bindings", "requires 1 <= len(bindings) <= len(actions) <= 32")

  used_bindings: set[int] = set()
  move_actions: list[tuple[int, dict[str, Any]]] = []
  phase_actions: list[dict[str, Any]] = []
  chain_actions: list[dict[str, Any]] = []
  for i, action in enumerate(actions):
    kind = action["kind"]
    if kind == "move":
      used_bindings.add(action["binding"])
      move_actions.append((i, action))
      if (action["l2_offset"] | action["frame_offset"] | action["byte_length"]) & 1:
        raise PackageError("CU_MOVE_ALIGN", f"actions[{i}]", "move offsets and length must be BF16 aligned")
      if stack_top and _overlaps(
        action["frame_offset"], action["frame_offset"] + action["byte_length"], stack_low, stack_top
      ):
        raise PackageError("CU_STACK_OVERLAP", f"actions[{i}]", "move overlaps verified stack")
    elif kind == "phase":
      phase_actions.append(action)
    elif kind == "chain":
      chain_actions.append(action)
  if len(used_bindings) != len(bindings):
    raise PackageError("CU_UNUSED_BINDING", "bindings", "each binding must be used by at least one move")

  views = _rows(policy["views"], "views")
  if not 1 <= len(views) <= _R5_MAX_VIEWS:
    raise PackageError("CU_TABLE_EXTENT", "views")
  seen_views: set[tuple[int, int, int, int, bool, bool]] = set()
  for i, view in enumerate(views):
    path = f"views[{i}]"
    _fields(view, _R5_VIEW_FIELDS, path)
    offset = _uint(view["offset"], U32, path + ".offset")
    length = _uint(view["byte_length"], U32, path + ".byte_length", 1)
    if offset > frame or length > frame - offset:
      raise PackageError("CU_RANGE", path, "view outside frame_bytes")
    if stack_top and _overlaps(offset, offset + length, stack_low, stack_top):
      raise PackageError("CU_STACK_OVERLAP", path, "view overlaps verified stack")
    pc_begin = _uint(view["pc_begin"], text_bytes - 4, path + ".pc_begin", 0)
    pc_end = _uint(view["pc_end"], text_bytes, path + ".pc_end", pc_begin + 4)
    if (pc_begin | pc_end) & 3:
      raise PackageError("CU_VIEW_PC", path, "view PC interval must be word aligned")
    readable = _bool(view["readable"], path + ".readable")
    writable = _bool(view["writable"], path + ".writable")
    if not (readable or writable):
      raise PackageError("CU_PERMISSION", path, "view must be readable or writable")
    key = (offset, length, pc_begin, pc_end, readable, writable)
    if key in seen_views:
      raise PackageError("CU_DUPLICATE_VIEW", path)
    seen_views.add(key)

  for i, action in move_actions:
    f0 = action["frame_offset"]
    f1 = f0 + action["byte_length"]
    need_write = action["direction"] == "l2_to_frame"
    if action["carrier"] == "static_index":
      ok = any(
        (v["writable"] if need_write else v["readable"])
        and v["offset"] <= f0
        and f1 <= v["offset"] + v["byte_length"]
        for v in views
      )
    else:
      ok = any(
        (v["writable"] if need_write else v["readable"])
        and min(f1, v["offset"] + v["byte_length"]) >= (max(f0, v["offset"]) + 1) // 2 * 2 + 2
        for v in views
      )
    if not ok:
      raise PackageError("CU_PERMISSION", f"actions[{i}]", "no authorizing view matches move access")

  pairs = policy["task_pairs"]
  chains = _rows(policy["chains"], "chains")
  operations = _rows(policy["operations"], "operations")
  chain_inputs = _rows(policy["chain_inputs"], "chain_inputs")
  last_use = policy["last_use"]
  phase_chain_events: dict[int, set[int]] = {}

  if pairs == 0:
    if phase_actions or chain_actions or chains or operations or chain_inputs:
      raise PackageError("CU_OPERATION_MODE", "task_pairs", "matrix rows forbidden when task_pairs == 0")
    if not isinstance(last_use, dict) or last_use != {"mode": "none"}:
      raise PackageError(
        "CU_OPERATION_MODE", "last_use", "last_use must be {mode: none} when task_pairs == 0"
      )
  else:
    if not phase_actions:
      raise PackageError("CU_TABLE_EXTENT", "actions", "task_pairs >= 1 requires at least one phase action")
    if not 1 <= len(chains) <= _R5_MAX_CHAINS or len(chains) != chain_action_count:
      raise PackageError("CU_TABLE_EXTENT", "chains")
    if len(chain_inputs) != len(chains):
      raise PackageError("CU_POLICY_VERSION", "chain_inputs", "chain_inputs must be 1:1 with chains")
    if not 3 * len(chains) <= len(operations) <= action_cap:
      raise PackageError("CU_TABLE_EXTENT", "operations")

    ancestors = _event_ancestors(events)
    family_modes = {fam: _r5_enabled_modes(fam) for fam in _R5_FAMILY_STEPS}
    geom = caps["block_geometry"]
    tn_max = geom["logical_output_mn"][1]
    k_block = geom["k_block"]
    elem_bytes = geom["operand_element_bytes"]
    group_bytes = caps["operand_groups_and_bytes_per_instance"]["payload_bytes_per_group"]
    side_limit = group_bytes // 2

    owned_phases: set[int] = set()
    chain_meta: list[tuple[int, str, int, int | None]] = []
    loads: list[tuple[int, int, int, int, range, int]] = []
    for i, row in enumerate(chains):
      path = f"chains[{i}]"
      if not isinstance(row, dict):
        raise PackageError("WRONG_TYPE", path, "expected an object")
      if "source" not in row:
        raise PackageError("MISSING_FIELD", path + ".source")
      source = row["source"]
      if type(source) is not str or source not in ("vrf", "preload"):
        raise PackageError("CU_CHAIN_SOURCE", path + ".source")
      _fields(row, _R5_CHAIN_COMMON if source == "vrf" else [*_R5_CHAIN_COMMON, *_V4_CHAIN_PRELOAD], path)
      phase = _uint(row["phase"], len(phase_actions) - 1, path + ".phase")
      phase_action = phase_actions[phase]
      chain_action = chain_actions[i]
      if chain_action["logical_slot"] >= phase_action["instances"]:
        raise PackageError("CU_RANGE", path + ".phase", "chain logical_slot exceeds owning phase instances")
      if not (ancestors[chain_action["event"]] & (1 << phase_action["event"])):
        raise PackageError("CU_CHAIN_ORDER", path + ".phase", "chain event must causally depend on phase")
      owned_phases.add(phase)
      phase_chain_events.setdefault(phase, set()).add(chain_action["event"])

      family = row["family"]
      if type(family) is not str or family not in _R5_FAMILY_STEPS:
        raise PackageError("CU_CHAIN_FAMILY", path + ".family")
      enabled = family_modes[family]
      tm_max = max(m["tm"] for m in enabled.values())
      m_dim = _uint(row["m"], tm_max, path + ".m", 1)
      n_dim = _uint(row["n"], tn_max, path + ".n", 1)
      k_dim = _uint(row["k"], U32, path + ".k", 1)
      m_mask = _uint(row["m_mask"], (1 << tm_max) - 1, path + ".m_mask", 1)
      n_mask = _uint(row["n_mask"], (1 << tn_max) - 1, path + ".n_mask", 1)
      if m_mask != (1 << m_dim) - 1:
        raise PackageError("CU_CHAIN_MASK", path + ".m_mask", "m_mask must be low prefix (1 << m) - 1")
      if n_mask != (1 << n_dim) - 1:
        raise PackageError("CU_CHAIN_MASK", path + ".n_mask", "n_mask must be low prefix (1 << n) - 1")

      slice_k: int | None = None
      if source == "preload":
        fg = row["first_group"]
        if type(fg) is not int or fg not in (0, 1):
          raise PackageError("CU_OPERAND_GROUP", path + ".first_group", "first_group must be 0 or 1")
        sk_raw = row["slice_k"]
        if type(sk_raw) is not int or not 1 <= sk_raw <= min(k_dim, k_block):
          raise PackageError("CU_PRELOAD_OVERFLOW", path + ".slice_k", "slice_k out of bounds")
        slice_k = sk_raw
        a_row = elem_bytes * m_dim
        b_row = elem_bytes * n_dim
        if (
          slice_k * a_row > side_limit
          or slice_k * b_row > side_limit
          or slice_k * (a_row + b_row) > group_bytes
        ):
          raise PackageError(
            "CU_PRELOAD_OVERFLOW", path + ".slice_k", "slice exceeds operand group capacity"
          )
        a_view = views[_uint(row["a_view"], len(views) - 1, path + ".a_view")]
        b_view = views[_uint(row["b_view"], len(views) - 1, path + ".b_view")]
        if not a_view["readable"]:
          raise PackageError("CU_PERMISSION", path + ".a_view", "preload A view must be readable")
        if not b_view["readable"]:
          raise PackageError("CU_PERMISSION", path + ".b_view", "preload B view must be readable")
        a_off = _uint(row["a_offset"], U32, path + ".a_offset")
        b_off = _uint(row["b_offset"], U32, path + ".b_offset")
        a_stride = _uint(row["a_stride"], U32, path + ".a_stride", a_row)
        b_stride = _uint(row["b_stride"], U32, path + ".b_stride", b_row)
        if (a_off | b_off | a_stride | b_stride) & 1:
          raise PackageError("CU_PRELOAD_ALIGN", path, "preload offsets and strides must be BF16 aligned")
        # Overflow-free k-row check strictly BEFORE constructing range() or calling _strided_overlap
        if (
          a_off > a_view["byte_length"]
          or a_row > a_view["byte_length"] - a_off
          or (k_dim - 1) > (a_view["byte_length"] - a_off - a_row) // a_stride
        ):
          raise PackageError(
            "CU_PRELOAD_OVERFLOW", path + ".a_offset", "preload A span exceeds view extent"
          )
        if (
          b_off > b_view["byte_length"]
          or b_row > b_view["byte_length"] - b_off
          or (k_dim - 1) > (b_view["byte_length"] - b_off - b_row) // b_stride
        ):
          raise PackageError(
            "CU_PRELOAD_OVERFLOW", path + ".b_offset", "preload B span exceeds view extent"
          )
        la_begin = _uint(
          row["load_a_begin"], a_view["pc_end"] - 4, path + ".load_a_begin", a_view["pc_begin"]
        )
        la_end = _uint(row["load_a_end"], a_view["pc_end"], path + ".load_a_end", la_begin + 4)
        lb_begin = _uint(
          row["load_b_begin"], b_view["pc_end"] - 4, path + ".load_b_begin", b_view["pc_begin"]
        )
        lb_end = _uint(row["load_b_end"], b_view["pc_end"], path + ".load_b_end", lb_begin + 4)
        if (la_begin | la_end | lb_begin | lb_end) & 3:
          raise PackageError("CU_PRELOAD_PC", path, "preload PC intervals must be word aligned")
        if _overlaps(la_begin, la_end, lb_begin, lb_end):
          raise PackageError("CU_AMBIGUOUS_PRELOAD", path, "preload A and B PC intervals must be disjoint")

        ci_row = chain_inputs[i]
        if (
          not isinstance(ci_row, dict)
          or ci_row.get("a_src") not in ("external", "local")
          or ci_row.get("b_src") not in ("external", "local")
        ):
          raise PackageError("CU_CHAIN_SOURCE", f"chain_inputs[{i}]", "invalid producer kind")
        for side, view, delta, stride, width in (
          ("a", a_view, a_off, a_stride, a_row),
          ("b", b_view, b_off, b_stride, b_row),
        ):
          f_off = view["offset"] + delta
          span_len = (k_dim - 1) * stride + width
          ref_val = row[f"{side}_ref"]
          if ci_row[f"{side}_src"] == "external":
            a_ref = _uint(ref_val, len(actions) - 1, f"{path}.{side}_ref")
            act = actions[a_ref]
            if act["kind"] != "move" or act["direction"] != "l2_to_frame":
              raise PackageError(
                "CU_OPERAND_SOURCE", f"{path}.{side}_ref", "external ref must be inbound MOVE action"
              )
            if not _span_within(f_off, span_len, act["frame_offset"], act["byte_length"]):
              raise PackageError(
                "CU_OPERAND_SOURCE", f"{path}.{side}_ref", "preload span outside external MOVE frame span"
              )
          else:
            w_ref = _uint(ref_val, len(views) - 1, f"{path}.{side}_ref")
            wview = views[w_ref]
            if not wview["writable"]:
              raise PackageError(
                "CU_OPERAND_SOURCE", f"{path}.{side}_ref", "local ref must be writable view"
              )
            if not _span_within(f_off, span_len, wview["offset"], wview["byte_length"]):
              raise PackageError(
                "CU_OPERAND_SOURCE", f"{path}.{side}_ref", "preload span outside local writable view"
              )

        event = chain_action["event"]
        for view, delta, stride, width, begin, end in (
          (a_view, a_off, a_stride, a_row, la_begin, la_end),
          (b_view, b_off, b_stride, b_row, lb_begin, lb_end),
        ):
          lo = view["offset"] + delta
          if lo & 1:
            raise PackageError("CU_PRELOAD_ALIGN", path, "unaligned Frame source")
          starts = range(lo, lo + k_dim * stride, stride)
          for old_phase, old_event, pc0, pc1, old_starts, old_width in loads:
            if old_phase != phase or old_event == event:
              continue
            if ancestors[event] & (1 << old_event) or ancestors[old_event] & (1 << event):
              continue
            if _overlaps(begin, end, pc0, pc1) and _strided_overlap(starts, width, old_starts, old_width):
              raise PackageError("CU_AMBIGUOUS_PRELOAD", path)
          loads.append((phase, event, begin, end, starts, width))
      chain_meta.append((phase, family, k_dim, slice_k))

    if len(owned_phases) != len(phase_actions):
      raise PackageError("CU_UNUSED_PHASE", "chains", "every phase action must own at least one chain")

    single_instance = caps["physical_instance_count"] == 1
    min_pc = 0 if single_instance else 4
    permissions: list[set[str]] = [set() for _ in chains]
    mac_tks: list[set[int]] = [set() for _ in chains]
    seen_ops: set[tuple[int, str, int, int, str]] = set()
    n1_windows: dict[tuple[str, int], list[tuple[int, int]]] = {}
    for i, row in enumerate(operations):
      path = f"operations[{i}]"
      _fields(row, _R5_OPERATION_FIELDS, path)
      chain = _uint(row["chain"], len(chains) - 1, path + ".chain")
      phase, family, _, _ = chain_meta[chain]
      step = row["step"]
      if type(step) is not str or step not in _R5_FAMILY_STEPS[family]:
        raise PackageError("CU_OPERATION_STEP", path + ".step")
      mode = row["mode"]
      enabled = family_modes[family]
      if type(mode) is not str or mode not in _R5_FAMILY_STEPS[family][step] or mode not in enabled:
        raise PackageError("CU_OPERATION_MODE", path + ".mode")
      begin = _uint(row["pc_begin"], text_bytes - 4, path + ".pc_begin", min_pc)
      end = _uint(row["pc_end"], text_bytes, path + ".pc_end", begin + 4)
      if (begin | end) & 3:
        raise PackageError("CU_OPERATION_PC", path, "parent PC interval must be word aligned")
      op_key = (chain, step, begin, end, mode)
      if op_key in seen_ops:
        raise PackageError("CU_DUPLICATE_OPERATION", path)
      seen_ops.add(op_key)
      if single_instance:
        bucket = n1_windows.setdefault((step, phase), [])
        if any(_overlaps(begin, end, b0, b1) for b0, b1 in bucket):
          raise PackageError("CU_N1_AMBIGUOUS_PARENT", path, "overlapping (step, phase) PC window on N=1")
        bucket.append((begin, end))
      permissions[chain].add(step)
      if step == "mac":
        mac_tks[chain].add(enabled[mode]["tk"])

    for c, steps in enumerate(permissions):
      if steps != _STEP_MODES.keys():
        raise PackageError("CU_OPERATION_INCOMPLETE", "operations", f"chain {c} needs seed/mac/drain")
      _, _, k_dim, slice_k = chain_meta[c]
      if 1 not in mac_tks[c]:
        if k_dim & 1:
          raise PackageError("CU_CHAIN_TAIL_MODE", f"chains[{c}].k", "odd k requires a TK1 MAC mode")
        if slice_k is not None and (slice_k & 1):
          raise PackageError(
            "CU_CHAIN_TAIL_MODE", f"chains[{c}].slice_k", "odd slice_k requires a TK1 MAC mode"
          )

    if not isinstance(last_use, dict) or "mode" not in last_use:
      raise PackageError("CU_OPERATION_MODE", "last_use", "missing last_use.mode")
    lu_mode = last_use["mode"]
    if lu_mode == "whole_task":
      _fields(last_use, ["mode"], "last_use")
    elif lu_mode == "final_matrix_wait":
      _fields(last_use, ["mode", "final_phase", "wait_events"], "last_use")
      fp = _uint(last_use["final_phase"], len(phase_actions) - 1, "last_use.final_phase")
      if fp != len(phase_actions) - 1:
        raise PackageError(
          "CU_PHASE_ORDER",
          "last_use.final_phase",
          f"final_phase {fp} must equal canonical terminal phase {len(phase_actions) - 1}",
        )
      raw_we = _rows(last_use["wait_events"], "last_use.wait_events")
      if not raw_we:
        raise PackageError("CU_OPERATION_INCOMPLETE", "last_use.wait_events", "wait_events cannot be empty")
      parsed_we = [_uint(ev, len(events) - 1, f"last_use.wait_events[{j}]") for j, ev in enumerate(raw_we)]
      if len(parsed_we) != len(set(parsed_we)) or parsed_we != sorted(parsed_we):
        raise PackageError(
          "CU_EVENT_PRODUCER", "last_use.wait_events", "wait_events must be sorted unique event IDs"
        )
      expected_ev = phase_chain_events.get(fp, set())
      if set(parsed_we) != expected_ev:
        raise PackageError(
          "CU_OPERATION_INCOMPLETE",
          "last_use.wait_events",
          f"wait_events {parsed_we} must match final phase chain events {sorted(expected_ev)}",
        )
    else:
      raise PackageError("CU_OPERATION_MODE", "last_use.mode", f"invalid last_use.mode {lu_mode!r}")

  # Delegate values, chain_inputs, outputs, joint value acyclicity, and reachability to V4ValueGraph
  graph = V4ValueGraph.from_policy(policy, bindings=bindings, chains=chains)

  # Check external preload a_ref/b_ref binding & L2 span containment against unwrapped leaf
  for c_idx, ch in enumerate(chains):
    if ch["source"] != "preload":
      continue
    ci = chain_inputs[c_idx]
    for side, s_key in (("a", "a_src"), ("b", "b_src")):
      if ci[s_key] != "external":
        continue
      act = actions[int(ch[f"{side}_ref"])]
      leaf = graph.unwrap_external_leaf(int(ci[side]))
      if int(act["binding"]) != int(leaf["binding"]):
        raise PackageError(
          "CU_OPERAND_SOURCE",
          f"chains[{c_idx}].{side}_ref",
          f"external MOVE binding {act['binding']} != value leaf binding {leaf['binding']}",
        )
      act_l2 = int(act["l2_offset"])
      act_len = int(act["byte_length"])
      if leaf["op"] == "binding_in":
        if not _span_within(int(leaf["offset"]), int(leaf["byte_length"]), act_l2, act_len):
          raise PackageError(
            "CU_OPERAND_SOURCE",
            f"chains[{c_idx}].{side}_ref",
            "binding_in L2 span outside external MOVE L2 extent",
          )
      else:
        sbytes = int(leaf["slice_bytes"])
        for off_val in leaf["offsets"]:
          if not _span_within(int(off_val), sbytes, act_l2, act_len):
            raise PackageError(
              "CU_OPERAND_SOURCE",
              f"chains[{c_idx}].{side}_ref",
              "binding_select L2 span outside external MOVE L2 extent",
            )

  # Check joint (events.after U chain_value_deps) acyclicity
  if chains:
    combined_deps: list[set[int]] = [{int(d) for d in ev["after"]} for ev in events]
    for c_idx, ci in enumerate(chain_inputs):
      c_ev = int(chain_actions[c_idx]["event"])
      up_chains = graph.direct_upstream_chain_indices(int(ci["a"])) | graph.direct_upstream_chain_indices(
        int(ci["b"])
      )
      for up_c in up_chains:
        combined_deps[c_ev].add(int(chain_actions[up_c]["event"]))
    users: list[list[int]] = [[] for _ in events]
    indeg = [0] * len(events)
    for ev_i, parents in enumerate(combined_deps):
      indeg[ev_i] = len(parents)
      for p_ev in parents:
        users[p_ev].append(ev_i)
    ready = deque(i for i, d in enumerate(indeg) if d == 0)
    done_cnt = 0
    while ready:
      done_cnt += 1
      for usr in users[ready.popleft()]:
        indeg[usr] -= 1
        if indeg[usr] == 0:
          ready.append(usr)
    if done_cnt != len(events):
      raise PackageError("CU_EVENT_CYCLE", "events", "joint event and chain value dependency cycle")

  locks = project_v4_source_locks(policy)
  check_v4_table_capacity(len(bindings), len(actions), len(operations), len(views), len(chains), len(locks))

  if hashlib.sha256(data).hexdigest() != expected_sha256:
    raise PackageError("CU_POLICY_DIGEST", "$", "not the trusted policy commitment")
  return data
