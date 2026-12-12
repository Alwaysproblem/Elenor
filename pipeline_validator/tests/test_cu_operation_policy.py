"""T002 v2: static permissions and prior commitment, not a CU execution test."""

from __future__ import annotations

import hashlib
import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
import yaml

from pipeline_validator.cosim.cu_budget import CuCapacity
from pipeline_validator.package import cu_policy_contract
from pipeline_validator.package.binding_ir import H, PackageError, canonical, mode_tables
from pipeline_validator.package.cu_frame import target_fingerprint
from pipeline_validator.package.cu_policy_contract import validate_operation_policy, validate_setup_policy


def _case(name: str = "cu_c2_n3") -> tuple[dict[str, Any], dict[str, Any]]:
  target = yaml.safe_load((H / f"configs/{name}.yaml").read_bytes())
  pairs = target["capabilities"]["task_limit"]
  actions = [
    {
      "kind": "move",
      "carrier": "static_index",
      "binding": 0,
      "direction": "l2_to_frame",
      "l2_offset": 0,
      "frame_offset": 0,
      "byte_length": 32,
      "event": 0,
    },
    {"kind": "phase", "instances": pairs, "event": 1},
  ]
  operations = []
  for chain in range(pairs):
    # Chain ordinals need not be action indices, logical slots or banks.
    actions.append({"kind": "chain", "logical_slot": pairs - 1 - chain, "bank": 0, "event": 2 + chain})
    for step, mode, group in (
      ("seed", "FP32-MAC", 0),
      ("mac", "BF16-MAC-TK2", 1),
      ("drain", "FP32-MAC", 0),
    ):
      operations.append(
        {"chain": chain, "step": step, "pc_begin": 4, "pc_end": 64, "mode": mode, "operand_group": group}
      )
  return target, {
    "schema": "cn_cu_setup_policy/v2",
    "target_sha256": target["capabilities_sha256"],
    "frame_bytes": 32,
    "bindings": [{"name": "X", "access": "r", "byte_length": 32}],
    "task_pairs": pairs,
    "actions": actions,
    "events": [{"after": [] if i == 0 else [i - 1]} for i in range(len(actions))],
    "operations": operations,
  }


def _digest(obj: dict[str, Any]) -> str:
  return hashlib.sha256(canonical(obj)).hexdigest()


def _reseal(target: dict[str, Any], policy: dict[str, Any], text_bytes: int = 64) -> bytes:
  return validate_operation_policy(
    policy, target=target, expected_sha256=_digest(policy), text_bytes=text_bytes
  )


@pytest.mark.parametrize("name", ["cu_c2_n2", "cu_c2_n3", "cu_c2_n3_rvv", "cu_c2_n4"])
def test_overlapping_permissions_are_ordered_independent_selectors(name: str) -> None:
  t, p = _case(name)
  rows = p["operations"]
  rows.extend([{**rows[1], "mode": "BF16-MAC-TK1"}, {**rows[1], "operand_group": 0}])
  prior = _digest(p)
  encoded = _reseal(t, p)
  assert json.loads(encoded)["operations"] == rows
  assert hashlib.sha256(encoded).hexdigest() == prior
  rows.reverse()  # Still valid, but every selector has changed its meaning.
  with pytest.raises(PackageError, match="CU_POLICY_DIGEST"):
    validate_operation_policy(p, target=t, expected_sha256=prior, text_bytes=64)
  assert _reseal(t, p) != encoded


def test_v1_cannot_receive_or_infer_operation_authority() -> None:
  t, p = _case()
  with pytest.raises(PackageError, match="UNKNOWN_FIELD"):
    validate_setup_policy(p, target=t, expected_sha256=_digest(p))
  p["schema"] = "cn_cu_setup_policy/v1"
  with pytest.raises(PackageError, match="CU_POLICY_IDENTITY"):
    _reseal(t, p)
  with pytest.raises(PackageError, match="UNKNOWN_FIELD"):
    validate_setup_policy(p, target=t, expected_sha256=_digest(p))
  del p["operations"]
  assert validate_setup_policy(p, target=t, expected_sha256=_digest(p)) == canonical(p)
  with pytest.raises(PackageError, match="MISSING_FIELD"):
    _reseal(t, p)
  p["schema"] = "cn_cu_setup_policy/v2"
  with pytest.raises(PackageError, match="CU_POLICY_IDENTITY"):
    validate_setup_policy(p, target=t, expected_sha256=_digest(p))


def test_quad_execution_capacity_does_not_authorize_v1() -> None:
  target, policy = _case("cu_c2_n4")
  digest = target_fingerprint(target)["capabilities_sha256"]
  pool = CuCapacity.for_target(bytes.fromhex(digest))
  assert (pool.pair_capacity, pool.task_limit, pool.terminal_capacity) == (4, 2, 16)
  policy["schema"] = "cn_cu_setup_policy/v1"
  with pytest.raises(PackageError, match="CU_POLICY_IDENTITY"):
    _reseal(target, policy)
  del policy["operations"]
  with pytest.raises(PackageError, match="CU_TARGET"):
    validate_setup_policy(policy, target=target, expected_sha256=_digest(policy))
  with pytest.raises(PackageError, match="MISSING_FIELD"):
    _reseal(target, policy)


def test_a_broken_quad_seal_is_a_typed_refusal_for_every_target(monkeypatch) -> None:
  from pipeline_validator.cosim import cu_budget

  def tampered() -> None:
    raise PackageError("CU_TARGET", "cu_c2_n4", "seal changed")

  monkeypatch.setattr(cu_budget, "quad_execution", tampered)
  cu_budget._approved_capacity.cache_clear()
  try:
    with pytest.raises(ValueError, match="CU_EXEC_TARGET: cu_c2_n4"):
      CuCapacity.for_target(bytes(32))
  finally:
    cu_budget._approved_capacity.cache_clear()


def test_quad_execution_rejects_a_seal_with_duplicate_keys(tmp_path, monkeypatch) -> None:
  import shutil

  from pipeline_validator.package import cu_frame
  from pipeline_validator.package.cu_policy_contract import quad_profile

  root = tmp_path / "coral_nexus"
  names = [
    "protocol/cu_exec_quad.json",
    "protocol/CU_PROTOCOL_FREEZE.v4.json",
    "protocol/cu_exec_multi.json",
    "protocol/cu_quad_v1.json",
    "protocol/w3_vme_mode_tables_v1.json",
    "configs/cu_c2_n4.yaml",
    *quad_profile()["extends"].values(),
  ]
  for name in names:
    (root / name).parent.mkdir(parents=True, exist_ok=True)
    shutil.copy(H / name, root / name)
  seal = root / "protocol/CU_PROTOCOL_FREEZE.v4.json"
  seal.write_text(seal.read_text().rstrip()[:-1] + ',"schema":"cn_cu_g1_freeze/v1"}\n')
  monkeypatch.setattr(cu_frame, "H", root)
  with pytest.raises(PackageError):
    cu_frame.quad_execution()


@pytest.mark.parametrize(
  ("field", "bad"),
  [
    ("target", "n4_unit_only"),
    ("entry_class", "cu_capability_setup"),
    ("policy", "cn_cu_setup_policy/v1"),
    ("rvv_service_variant", "enhanced"),
    ("physical_instance_count", 4.0),
    ("pairs_per_context", [3, 1]),
    ("extends_seal_sha256", "0" * 64),
  ],
)
def test_quad_transport_requires_the_additive_profile(
  field: str, bad: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  target, policy = _case("cu_c2_n4")
  fragment = json.loads((H / "protocol/cu_quad_v1.json").read_bytes())
  fragment[field] = bad
  path = tmp_path / "cu_quad_v1.json"
  path.write_bytes(canonical(fragment))
  monkeypatch.setattr(cu_policy_contract, "_QUAD", path)
  with pytest.raises(PackageError, match=f"CU_QUAD_PROFILE at {field}"):
    _reseal(target, policy)


@pytest.mark.parametrize("slot", [2, 3])
def test_quad_task_still_has_only_two_logical_slots(slot: int) -> None:
  target, policy = _case("cu_c2_n4")
  policy["actions"][2]["logical_slot"] = slot
  with pytest.raises(PackageError, match=r"CU_RANGE at actions\[2\].logical_slot"):
    _reseal(target, policy)
  policy["task_pairs"] = slot + 1
  with pytest.raises(PackageError, match="CU_RANGE at task_pairs"):
    _reseal(target, policy)
  target["capabilities"]["task_limit"] = slot + 1
  policy["target_sha256"] = target["capabilities_sha256"] = _digest(target["capabilities"])
  with pytest.raises(PackageError, match="CU_TARGET"):
    _reseal(target, policy)


@pytest.mark.parametrize("name", ["n4_unit_only", "cu_c2_n4_rvv", "cu_c2_n3"])
def test_relabelled_quad_is_not_an_operation_target(name: str) -> None:
  target, policy = _case("cu_c2_n4")
  target["name"] = target["capabilities"]["target_identity"] = name
  policy["target_sha256"] = target["capabilities_sha256"] = _digest(target["capabilities"])
  with pytest.raises(PackageError, match="CU_TARGET"):
    _reseal(target, policy)


@pytest.mark.parametrize(
  ("index", "change", "reason"),
  [
    (0, {"physical_instance": 0}, "UNKNOWN_FIELD"),
    (0, {"chain": -1}, "CU_RANGE"),
    (0, {"chain": 2}, "CU_RANGE"),  # Valid action index, not a chain ordinal.
    (0, {"chain": False}, "CU_RANGE"),
    (0, {"step": "vtzero"}, "CU_OPERATION_STEP"),
    (1, {"step": []}, "CU_OPERATION_STEP"),
    (0, {"mode": "BF16-MAC-TK1"}, "CU_OPERATION_MODE"),
    (1, {"mode": "FP32-MAC"}, "CU_OPERATION_MODE"),
    (1, {"mode": "INT8"}, "CU_OPERATION_MODE"),
    (2, {"mode": "BF16-MAC-TK2"}, "CU_OPERATION_MODE"),
    (0, {"operand_group": 1}, "CU_RANGE"),
    (1, {"operand_group": True}, "CU_RANGE"),
    (1, {"operand_group": 2}, "CU_RANGE"),
    (2, {"operand_group": 1}, "CU_RANGE"),
    (0, {"pc_begin": 0}, "CU_RANGE"),
    (0, {"pc_begin": 5}, "CU_OPERATION_PC"),
    (0, {"pc_end": 63}, "CU_OPERATION_PC"),
    (0, {"pc_end": 4}, "CU_RANGE"),
    (0, {"pc_begin": 32, "pc_end": 28}, "CU_RANGE"),
    (0, {"pc_end": 68}, "CU_RANGE"),
    (0, {"pc_begin": 4.0}, "CU_RANGE"),
    (0, {"pc_end": (1 << 64) + 64}, "CU_RANGE"),
  ],
)
def test_rehashed_invalid_operation(index: int, change: dict[str, Any], reason: str) -> None:
  t, p = _case()
  p["operations"][index].update(change)
  with pytest.raises(PackageError, match=reason):
    _reseal(t, p)


def test_reference_mode_must_still_be_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
  t, p = _case()
  mac = next(m for m in mode_tables()["reference"]["modes"] if m["name"] == "BF16-MAC-TK2")
  monkeypatch.setitem(mac, "enabled", False)
  with pytest.raises(PackageError, match="CU_OPERATION_MODE"):
    _reseal(t, p)


@pytest.mark.parametrize("step", ["seed", "mac", "drain", "all"])
def test_permissions_cannot_be_borrowed_from_a_peer_chain(step: str) -> None:
  t, p = _case()
  p["operations"] = [r for r in p["operations"] if r["chain"] == 0 or (step != "all" and r["step"] != step)]
  with pytest.raises(PackageError, match="CU_OPERATION_INCOMPLETE"):
    _reseal(t, p)


@pytest.mark.parametrize(
  ("change", "reason"),
  [
    ("extra_header", "UNKNOWN_FIELD"),
    ("missing_operand", "MISSING_FIELD"),
    ("no_operations", "CU_TABLE_EXTENT"),
    ("duplicate", "CU_DUPLICATE_OPERATION"),
    ("unreadable", "CU_PERMISSION"),
    ("move_overflow", "CU_RANGE"),
    ("phase_overgrant", "CU_RANGE"),
    ("bank", "CU_RANGE"),
    ("cycle", "CU_EVENT_CYCLE"),
    ("wrong_target", "CU_POLICY_IDENTITY"),
    ("old_target", "CU_TARGET"),
    ("bool_capacity", "CU_TARGET"),
    ("forged_groups", "CU_TARGET"),
    ("forged_memory", "CU_TARGET"),
  ],
)
def test_rehash_does_not_authorize_illegal_policy(change: str, reason: str) -> None:
  t, p = _case("cu_c2_n2")
  if change == "extra_header":
    p["text_bytes"] = 64
  elif change == "missing_operand":
    del p["operations"][1]["operand_group"]
  elif change == "no_operations":
    p["operations"] = []
  elif change == "duplicate":
    p["operations"].append(dict(reversed(p["operations"][1].items())))
  elif change == "unreadable":
    p["bindings"][0]["access"] = "w"
  elif change == "move_overflow":
    p["actions"][0]["frame_offset"] = 1 << 32
  elif change == "phase_overgrant":
    p["actions"][1]["instances"] = 2
  elif change == "bank":
    p["actions"][2]["bank"] = 2
  elif change == "cycle":
    p["events"][0]["after"] = [2]
  elif change == "wrong_target":
    t, _ = _case("cu_c2_n3")
  elif change == "old_target":
    t, p = _case("cu_c2_n1")
  elif change == "bool_capacity":
    t["capabilities"]["task_limit"] = True
  elif change == "forged_groups":
    t["capabilities"]["operand_groups_and_bytes_per_instance"]["groups"] = 3
    p["target_sha256"] = t["capabilities_sha256"] = _digest(t["capabilities"])
    p["operations"][1]["operand_group"] = 2
  elif change == "forged_memory":
    t["memory"]["itcm_bytes"] *= 2
  with pytest.raises(PackageError, match=reason):
    _reseal(t, p)


def test_linked_text_bound_is_one_itcm_slot_not_the_whole_tile() -> None:
  t, p = _case()
  slot = t["memory"]["itcm_bytes"] // 2
  p["operations"][-1].update(pc_begin=slot - 4, pc_end=slot)
  assert json.loads(_reseal(t, p, slot))["operations"][-1]["pc_end"] == slot
  for size in (False, 0, slot - 4, slot + 4, 1 << 64):
    with pytest.raises(PackageError, match="CU_RANGE"):
      _reseal(t, p, size)


def test_last_uimm5_index_is_usable_but_33rd_row_is_not() -> None:
  t, p = _case("cu_c2_n2")
  rows = p["operations"]
  rows.extend({**rows[1], "pc_begin": offset, "pc_end": offset + 4} for offset in range(4, 120, 4))
  assert json.loads(_reseal(t, p, 128))["operations"][31]["pc_begin"] == 116
  rows.append({**rows[1], "pc_begin": 120, "pc_end": 124})
  with pytest.raises(PackageError, match="CU_TABLE_EXTENT"):
    _reseal(t, p, 128)


def test_serialized_policy_and_header_must_share_the_setup_budget() -> None:
  t, p = _case()
  envelope = json.loads((H / "protocol/cu_setup_v1.json").read_bytes())["envelope"]
  capacity = envelope["max_bytes"] - envelope["header_bytes"]
  p["bindings"][0]["name"] += "x" * (capacity - len(canonical(p)))
  assert len(_reseal(t, p)) == capacity
  p["bindings"][0]["name"] += "x"
  with pytest.raises(PackageError, match="CU_POLICY_CAPACITY"):
    _reseal(t, p)


def test_equal_but_non_json_target_is_a_coded_rejection() -> None:
  t, p = _case()
  t["capabilities"]["tile_count"] = Decimal(1)
  with pytest.raises(PackageError, match="CU_TARGET at target"):
    _reseal(t, p)
