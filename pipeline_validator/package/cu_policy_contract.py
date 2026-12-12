"""T002 PROGRAM metadata: a transportable policy, not an executable cu_frame package.

The independent target and previously trusted policy digest are caller inputs, never
recovered from the transport body. ELF/CFG proof, binding of live Task generations,
and actual data movement belong to T003/T004. No launch permission is returned here.
"""

from __future__ import annotations

import hashlib
import json
from collections import deque
from functools import lru_cache
from typing import Any

import yaml

from .binding_ir import H, PackageError, _fields, canonical, mode_tables, slot_program_id_map

SCHEMA = "cn_cu_setup_policy/v1"
TARGETS = frozenset({"cu_c2_n1", "cu_c2_n2", "cu_c2_n3", "cu_c2_n3_rvv"})
U32 = (1 << 32) - 1
_HEADER = ["schema", "target_sha256", "frame_bytes", "bindings", "actions", "task_pairs", "events"]
_OPERATION_TARGETS = frozenset({"cu_c2_n2", "cu_c2_n3", "cu_c2_n3_rvv"})
_OPERATION_FIELDS = ["chain", "step", "pc_begin", "pc_end", "mode", "operand_group"]
_STEP_MODES = {"seed": ("FP32-MAC",), "mac": ("BF16-MAC-TK2", "BF16-MAC-TK1"), "drain": ("FP32-MAC",)}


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


def _verified_target(target: dict[str, Any], allowed: frozenset[str]) -> dict[str, Any]:
  name = target.get("name") if isinstance(target, dict) else None
  if not isinstance(name, str) or name not in allowed:
    raise PackageError("CU_TARGET", "target.name")
  normative = yaml.safe_load((H / f"configs/{name}.yaml").read_bytes())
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
  normative = _verified_target(target, TARGETS)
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
  normative = _verified_target(target, _OPERATION_TARGETS)
  _fields(policy, [*_HEADER, "operations"], "$")
  chains = _validate_sections(policy, normative, "cn_cu_setup_policy/v2")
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
