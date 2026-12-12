#!/usr/bin/env python3
"""Generate one CU multi execution identity and the matching v1 staging-only caps.

All inputs are materialized Bazel sources. The target file, operation contract
and enabled modes must be members of the exact reviewed T002 r3 candidate.
"""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path
from typing import Any

import yaml


def _canonical(obj: Any) -> bytes:
  return json.dumps(obj, sort_keys=True, separators=(",", ":")).encode()


def _digest(data: bytes) -> str:
  return hashlib.sha256(data).hexdigest()


def _array(name: str, digest: str) -> str:
  return f"constexpr uint8_t {name}[32] = {{" + ", ".join(map(str, bytes.fromhex(digest))) + "};"


# The C++ reader and SV decoder use positional words. Detect even a same-size
# column reorder instead of silently giving a new meaning to the old offsets.
_FIELDS = {
  "header": "frame_bytes stack_low stack_top task_pairs binding_count action_count operation_count",
  "bindings": "readable writable byte_length",
  "actions": (
    "inbound outbound phase chain dynamic_range binding l2_offset frame_offset byte_length "
    "instances logical_slot bank event depends_mask"
  ),
  "operations": "chain is_seed is_mac is_drain pc_begin pc_end mtype vtype operand_group",
}


def generate(
  instances: int, contract: Path, freeze: Path, target: Path, operation: Path, modes: Path, staging: Path
) -> tuple[str, bytes]:
  name = f"cu_c2_n{instances}"
  raw = contract.read_bytes()
  doc = json.loads(raw)
  seal = json.loads(freeze.read_bytes())
  candidate = seal["candidate"]
  subject = _digest((json.dumps(candidate, sort_keys=True, indent=2) + "\n").encode())
  if (
    doc["schema"] != "cn_cu_exec_multi/v2"
    or doc["host"]["setup_version"] != 2
    or doc["host"]["drive_version"] != 1
    or instances not in (2, 3)
    or name not in doc["targets"]
    or seal["schema"] != "cn_cu_g1_freeze/v1"
    or candidate["review_revision"] != 3
    or subject != seal["candidate_sha256"]
    or subject != doc["t002_candidate_sha256"]
  ):
    raise ValueError("CU multi provider requires the reviewed T002 revision 3 and projection v2")
  for section, fields in _FIELDS.items():
    if doc["table"][section] != fields.split():
      raise ValueError(f"unexpected v2 projection order: {section}")
  for path, rel in (
    (target, f"configs/{name}.yaml"),
    (operation, "protocol/cu_operation_v2.yaml"),
    (modes, "protocol/w3_vme_mode_tables_v1.json"),
  ):
    if candidate["members"][f"hardware/coral_nexus/{rel}"] != _digest(path.read_bytes()):
      raise ValueError(f"T002 r3 member mismatch: {rel}")
  cfg = yaml.safe_load(target.read_bytes())
  caps = cfg["capabilities"]
  memory = cfg["memory"]
  digest = _digest(_canonical(caps))
  op = yaml.safe_load(operation.read_bytes())
  if (
    cfg["kind"] != "cu_target"
    or cfg["name"] != name
    or caps["target_identity"] != name
    or digest != cfg["capabilities_sha256"]
    or name not in op["compatibility"]["targets"]
    or doc["policy"] != op["policy"]["schema"]
    or (caps["tile_count"], caps["context_count"], caps["physical_instance_count"]) != (1, 2, instances)
    or caps["rvv_service_variant"] != "original"
    or caps["task_limit"] != min(2, instances - 1)
    or memory["itcm_bytes"] % 2
  ):
    raise ValueError(f"inconsistent CU execution target: {name}")
  budgets = caps["action_and_event_budgets"]
  if budgets["action_table_entries"] != budgets["event_table_entries"]:
    raise ValueError("action and event selector domains must agree")
  transport = json.loads(staging.read_bytes())
  for key in ("tile_count", "context_count", "numeric_profile_id"):
    if transport[key] != caps[key]:
      raise ValueError(f"v1 receiver differs from execution target: {key}")
  transport["physical_instance_count"] = instances
  reference = json.loads(modes.read_bytes())["reference"]
  enabled = {row["name"]: row for row in reference["modes"] if row["enabled"] is True}
  dimensions = {
    "Instances": instances,
    "Contexts": caps["context_count"],
    "Tiles": caps["tile_count"],
    "Pairs": caps["task_limit"],
    "Groups": caps["operand_groups_and_bytes_per_instance"]["groups"],
    "Banks": caps["am_banks_and_bytes_per_instance"]["banks"],
    "Slots": budgets["action_table_entries"],
    "FrameLimit": memory["user_spm_per_bank"] // caps["context_count"],
    "SlotBytes": memory["itcm_bytes"] // 2,
    "Version": doc["host"]["setup_version"],
    **{key.title(): len(doc["table"][key]) for key in ("header", "bindings", "actions", "operations")},
  }
  lines = [
    "// Generated from cu_exec_multi.json and the sealed T002 r3 members.",
    "#pragma once",
    "#include <stdint.h>",
    "namespace cu_exec_multi {",
    *[f"constexpr unsigned k{key} = {value}u;" for key, value in dimensions.items()],
    _array("kTarget", digest),
    _array("kContract", _digest(raw)),
    _array("kPredecessor", subject),
    "struct Mode { uint64_t mtype, vtype; bool mac; };",
    "constexpr Mode kModes[] = {",
  ]
  for key in ("FP32-MAC", "BF16-MAC-TK1", "BF16-MAC-TK2"):
    row = enabled[key]
    lines.append(f"  {{{row['mtype']}u, {row['vtype']}u, {str(key != 'FP32-MAC').lower()}}},")
  lines.extend(["};", "}  // namespace cu_exec_multi", ""])
  return "\n".join(lines), _canonical(transport)


if __name__ == "__main__":
  header, provider = generate(int(sys.argv[1]), *(Path(arg) for arg in sys.argv[2:8]))
  Path(sys.argv[8]).write_text(header)
  Path(sys.argv[9]).write_bytes(provider)
