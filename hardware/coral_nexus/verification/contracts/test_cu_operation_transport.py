"""Operation tables are bound to the actual setup identity, never inferred from v1."""

from __future__ import annotations

import hashlib
import json
from dataclasses import replace

import pytest
import yaml

from hardware.coral_nexus.verification.contracts.cu_residency_replay import operation_policy
from pipeline_validator.cosim.cu_abi import (
  CONTRACT_JSON,
  CnCuError,
  CuOperationCommit,
  CuSetupEnvelope,
  CuSetupIdentity,
  CuTrustedCommit,
)
from pipeline_validator.package.binding_ir import H, canonical


def _setup(name: str, operations: bool) -> dict:
  target = yaml.safe_load((H / f"configs/{name}.yaml").read_bytes())
  vector = json.loads(CONTRACT_JSON.read_bytes())["known_vector"]
  config = vector["trusted_setup"]
  identity = CuSetupIdentity(
    config["program_id"],
    config["program_version"],
    bytes([0x11]) * 32,
    config["program_epoch"],
    config["slot_address"],
    config["text_base"],
    config["text_bytes"],
    bytes([0x22]) * 32,
    config["entry_pc"],
  )
  policy = json.loads(vector["policy_body_canonical"])
  policy["target_sha256"] = target["capabilities_sha256"]
  if operations:
    policy = operation_policy(policy, target, identity.text_bytes)
  body = canonical(policy)
  return {
    "identity": identity,
    "target": target,
    "target_name": name,
    "target_capabilities": canonical(target["capabilities"]),
    "policy": body,
    "expected_policy_sha256": hashlib.sha256(body).hexdigest(),
  }


@pytest.mark.parametrize("target", ["cu_c2_n2", "cu_c2_n3", "cu_c2_n3_rvv", "cu_c2_n4"])
def test_body_version_is_not_a_transparent_upgrade(target):
  v2 = _setup(target, True)
  commit = CuOperationCommit(**v2)
  packed = CuSetupEnvelope(
    commit.identity, body=commit.policy, target_caps_sha256=commit.target_caps_sha256
  ).pack()
  header = json.loads(CONTRACT_JSON.read_bytes())["envelope"]["header_bytes"]
  assert packed[header:] == v2["policy"] and packed[header - 40 : header - 8] == commit.policy_sha256
  with pytest.raises(CnCuError, match="POLICY_TYPED_INVALID"):
    CuTrustedCommit(**v2)
  with pytest.raises(CnCuError, match="POLICY_TYPED_INVALID"):
    CuOperationCommit(**_setup(target, False))


def test_quad_commit_stages_a_full_pair_only_with_v2():
  quad = _setup("cu_c2_n4", True)
  policy = json.loads(CuOperationCommit(**quad).policy)
  assert policy["task_pairs"] == 2
  assert [a["instances"] for a in policy["actions"] if a["kind"] == "phase"] == [2]
  assert [a["logical_slot"] for a in policy["actions"] if a["kind"] == "chain"] == [0, 1]
  assert {(r["chain"], r["step"]) for r in policy["operations"]} == {
    (chain, step) for chain in (0, 1) for step in ("seed", "mac", "drain")
  }
  with pytest.raises(CnCuError, match="CU_TARGET"):
    CuTrustedCommit(**_setup("cu_c2_n4", False))


@pytest.mark.parametrize(("source", "dest"), [("cu_c2_n3", "cu_c2_n4"), ("cu_c2_n4", "cu_c2_n3")])
def test_resealed_peer_policy_cannot_change_the_trusted_target(source, dest):
  peer = _setup(source, True)
  args = _setup(dest, True)
  args["policy"] = peer["policy"]
  args["expected_policy_sha256"] = peer["expected_policy_sha256"]
  with pytest.raises(CnCuError, match="POLICY_TARGET_MISMATCH"):
    CuOperationCommit(**args)
  args["target_capabilities"] = peer["target_capabilities"]
  with pytest.raises(CnCuError, match="TARGET_CAPS_MISMATCH"):
    CuOperationCommit(**args)
  args["target"]["capabilities"] = peer["target"]["capabilities"]
  args["target"]["capabilities_sha256"] = peer["target"]["capabilities_sha256"]
  with pytest.raises(CnCuError, match="CU_TARGET"):
    CuOperationCommit(**args)


def test_checked_pc_uses_own_counted_text_and_commitment():
  args = _setup("cu_c2_n3", True)
  original = CuOperationCommit(**args)
  with pytest.raises(CnCuError, match="POLICY_TYPED_INVALID"):
    replace(original, identity=replace(original.identity, text_bytes=original.identity.text_bytes - 4))
  policy = json.loads(original.policy)
  policy["operations"][0], policy["operations"][1] = policy["operations"][1], policy["operations"][0]
  with pytest.raises(CnCuError, match="CU_POLICY_DIGEST"):
    replace(original, policy=canonical(policy))


def test_new_body_never_grants_n1_an_extra_selector():
  with pytest.raises(CnCuError, match="CU_TARGET"):
    CuOperationCommit(**_setup("cu_c2_n1", True))
