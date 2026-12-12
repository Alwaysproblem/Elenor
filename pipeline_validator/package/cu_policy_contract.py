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
# The R4 target is operation-only. Never add it to the legacy body or infer v2 from a digest.
V1_TARGETS = frozenset({"cu_c2_n1", "cu_c2_n2", "cu_c2_n3", "cu_c2_n3_rvv"})
U32 = (1 << 32) - 1
_HEADER = ["schema", "target_sha256", "frame_bytes", "bindings", "actions", "task_pairs", "events"]
QUAD_TARGET = "cu_c2_n4"
TARGETS = V1_TARGETS | {QUAD_TARGET}
_QUAD = H / "protocol/cu_quad_v1.json"
_EXTENDS = {
  "geometry": "protocol/cu_target_v1.yaml",
  "operations": "protocol/cu_operation_v2.yaml",
  "scenario": "verification/contracts/cu_onetile_schema_v1.json",
  "observation": "verification/contracts/cu_perf_observation_contract_v1.yaml",
}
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
