"""W5 setup carrier: even a consistently rehashed proposal cannot exceed target or access bounds."""

from __future__ import annotations

import hashlib
from typing import Any

import pytest
import yaml

from pipeline_validator.package.binding_ir import H, PackageError, canonical
from pipeline_validator.package.cu_policy_contract import validate_setup_policy


def case(name: str = "cu_c2_n3") -> tuple[dict[str, Any], dict[str, Any]]:
  target = yaml.safe_load((H / f"configs/{name}.yaml").read_bytes())
  return target, {
    "schema": "cn_cu_setup_policy/v1",
    "target_sha256": target["capabilities_sha256"],
    "frame_bytes": 64,
    "bindings": [{"name": "X", "access": "r", "byte_length": 64}],
    "task_pairs": 2,
    "actions": [
      {
        "kind": "move",
        "carrier": "dynamic_range",
        "binding": 0,
        "direction": "l2_to_frame",
        "l2_offset": 32,
        "frame_offset": 32,
        "byte_length": 32,
        "event": 2,
      },
      {"kind": "phase", "instances": 2, "event": 1},
      {"kind": "chain", "logical_slot": 1, "bank": 1, "event": 0},
    ],
    "events": [{"after": [1]}, {"after": [2]}, {"after": []}],
  }


def admit(t: dict[str, Any], p: dict[str, Any]) -> bytes:
  return validate_setup_policy(p, target=t, expected_sha256=hashlib.sha256(canonical(p)).hexdigest())


def test_setup_keeps_full_sections_and_binds_them_independently() -> None:
  t, p = case()
  encoded = admit(t, p)
  assert encoded == canonical(p)
  p["actions"][0]["carrier"] = "static_index"  # legal metadata under the wrong prior commitment
  with pytest.raises(PackageError, match="CU_POLICY_DIGEST"):
    validate_setup_policy(p, target=t, expected_sha256=hashlib.sha256(encoded).hexdigest())
  assert admit(t, p) != encoded


@pytest.mark.parametrize(
  ("change", "reason"),
  [
    ("negative_index", "CU_RANGE"),
    ("permission", "CU_PERMISSION"),
    ("l2_tail", "CU_RANGE"),
    ("frame_tail", "CU_RANGE"),
    ("logical_slot", "CU_RANGE"),
    ("pairs", "CU_RANGE"),
    ("partial_grant", "CU_RANGE"),
    ("bool_length", "CU_RANGE"),
    ("u32", "CU_RANGE"),
    ("no_writer", "CU_EVENT_PRODUCER"),
    ("two_writers", "CU_EVENT_PRODUCER"),
    ("cycle", "CU_EVENT_CYCLE"),
    ("new_exec_key", "UNKNOWN_FIELD"),
    ("self_reported_capacity", "CU_TARGET"),
    ("unknown_target", "CU_TARGET"),
    ("wrong_target", "CU_POLICY_IDENTITY"),
  ],
)
def test_resealed_illegal_setup_rejected(change: str, reason: str) -> None:
  t, p = case()
  move, phase, chain = p["actions"]
  if change == "negative_index":
    move["binding"] = -1
  elif change == "permission":
    move["direction"] = "frame_to_l2"
  elif change == "l2_tail":
    move["l2_offset"] += 1
  elif change == "frame_tail":
    move["frame_offset"] += 1
  elif change == "logical_slot":
    chain["logical_slot"] = 2
  elif change == "pairs":
    p["task_pairs"] = 3
  elif change == "partial_grant":
    phase["instances"] = 3
  elif change == "bool_length":
    move["byte_length"] = True
  elif change == "u32":
    move["frame_offset"] = 1 << 32
  elif change == "no_writer":
    p["events"].append({"after": []})
  elif change == "two_writers":
    chain["event"] = phase["event"]
  elif change == "cycle":
    p["events"][2]["after"] = [0]
  elif change == "new_exec_key":
    p["allow_launch"] = True
  elif change == "self_reported_capacity":
    t["capabilities"]["task_limit"] = 3
    t["capabilities_sha256"] = p["target_sha256"] = hashlib.sha256(canonical(t["capabilities"])).hexdigest()
  elif change == "unknown_target":
    t["name"] = "cs1_c2"
  elif change == "wrong_target":
    t, _ = case("cu_c2_n3_rvv")
  with pytest.raises(PackageError, match=reason):
    admit(t, p)


def test_uimm5_last_selector_is_usable_no_unaddressable_33rd_action() -> None:
  t, p = case()
  p["actions"] = [{"kind": "phase", "instances": 1, "event": i} for i in range(32)]
  p["events"] = [{"after": []} for _ in range(32)]
  assert admit(t, p) == canonical(p)
  p["actions"].append({"kind": "phase", "instances": 1, "event": 32})
  p["events"].append({"after": []})
  with pytest.raises(PackageError, match="CU_TABLE_EXTENT"):
    admit(t, p)
