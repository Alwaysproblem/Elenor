"""CU additive G1 scope. Keep the byte-pinned CS1 joint seal and its consumers intact."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

H = Path(__file__).resolve().parents[1]
ROOT = H.parents[1]
BASE = "9920b459fbf8847a70e59fd21a3fec5f9ed42f38da8d50075914b1ae7c3ba939"
# Acceptance revision, not a new wire ABI. The first revision is historical only.
R1_SEAL = "d05f45b09cc869d04e87ff5c570d7a656092c787e3b9d8b6699062ddd6914065"
SEAL = H / "protocol/CU_PROTOCOL_FREEZE.v2.json"
DECISION = H / "verification/contracts/cu_t002_signoff.v2.json"
EVIDENCE = H / "verification/contracts/cu_t002_evidence.v2.json"
# A fixed inventory: deleting a target or producer fragment cannot silently shrink the gate.
MEMBERS = (
  "protocol/cu_target_v1.yaml",
  "protocol/cu_setup_v1.json",
  "protocol/cu_program_policy_v1.yaml",
  "protocol/cu_carriers.yaml",
  "protocol/cu_carriers_known_vectors_v1.json",
  "verification/contracts/cu_perf_observation_contract_v1.yaml",
  "verification/contracts/cu_onetile_schema_v1.json",
  "sim/cabi/cn_cu.h",
  "verification/formal/cu/CapacityReview.lean",
  *(f"configs/{name}.yaml" for name in ("cu_c2_n1", "cu_c2_n2", "cu_c2_n3", "cu_c2_n3_rvv")),
)

# The tested implementation is pinned at signing time, not forever: T003-T012 may
# extend consumers without silently changing the frozen interface or retagging old evidence.
IMPLEMENTATION = (
  "protocol/cu_freeze.py",
  "scripts/lib/cu_carriers.py",
  "scripts/lib/cu_targets.py",
  "scripts/lib/gen_targets.py",
  "scripts/lib/gen_cu_caps_table.py",
  "scripts/handlers/build_config_stage.sh",
  "scripts/cu_t002_transport.sh",
  "verification/contracts/cu_perf_observation_v1.py",
  "verification/contracts/cu_residency_replay.py",
  "sim/cabi/in_container_cu_setup_verify.py",
  "sim/cabi/cn_abi.cc",
  "sim/cabi/cu_provider_caps_c2.json",
  "sim/cabi/cn_sha256.h",
  "sim/cabi/BUILD.bazel",
  "env/overlay.yaml",
  "env/overlay/coralnpu/nexus/BUILD.bazel",
)


def _hash(data: bytes) -> str:
  return hashlib.sha256(data).hexdigest()


def _bytes(obj: object) -> bytes:
  return (json.dumps(obj, indent=2, sort_keys=True) + "\n").encode()


def candidate() -> dict[str, Any]:
  if _hash((H / "protocol/PROTOCOL_FREEZE.json").read_bytes()) != BASE:
    raise ValueError("CU_BASE_CHANGED: reopen the CU scope against the new legacy joint seal")
  hashes = {(H / rel).relative_to(ROOT).as_posix(): _hash((H / rel).read_bytes()) for rel in MEMBERS}
  return {
    "schema": "cn_cu_g1_candidate/v1",
    "review_revision": 2,
    "supersedes_seal_sha256": R1_SEAL,
    "legacy_seal_sha256": BASE,
    "members": hashes,
  }


def implementation() -> dict[str, str]:
  files = [H / rel for rel in IMPLEMENTATION] + [
    ROOT / "pipeline_validator/cosim/cu_abi.py",
    ROOT / "pipeline_validator/package/cu_policy_contract.py",
  ]
  return {p.relative_to(ROOT).as_posix(): _hash(p.read_bytes()) for p in files}


def reviewed(candidate_record: dict[str, Any], decision: dict[str, Any], evidence: bytes) -> dict[str, Any]:
  """The reviewer, never this tool, issues DECISION after inspecting the hashed inputs and evidence."""
  subject = _hash(_bytes(candidate_record))
  receipt = json.loads(evidence)
  if (
    not isinstance(decision, dict)
    or decision.get("schema") != "cn_cu_independent_review/v1"
    or decision.get("verdict") != "APPROVED"
    or decision.get("candidate_sha256") != subject
    or not isinstance(decision.get("reviewer"), str)
    or not decision["reviewer"].strip()
    or decision.get("blockers") != []
    or decision.get("evidence_sha256") != _hash(evidence)
    or not isinstance(receipt, dict)
    or receipt.get("schema") != "cn_t002_preseal_evidence/v1"
    or receipt.get("candidate_sha256") != subject
    or receipt.get("preseal_verdict") != "PASS"
  ):
    raise ValueError("CU_REVIEW_REQUIRED: no independent approval for these exact inputs")
  return {
    "schema": "cn_cu_g1_freeze/v1",
    "scope": "oneTile CU interface; not execution, physical N or performance",
    "candidate": candidate_record,
    "candidate_sha256": subject,
    "decision_sha256": _hash(_bytes(decision)),
  }


def run(mode: str) -> dict[str, Any]:
  record = candidate()
  if mode == "candidate":
    return {"candidate_sha256": _hash(_bytes(record)), "frozen": False, "candidate": record}
  evidence = EVIDENCE.read_bytes()
  body = reviewed(record, json.loads(DECISION.read_bytes()), evidence)
  expected = _bytes(body)
  if mode == "seal" and not SEAL.exists():
    if json.loads(evidence).get("implementation") != implementation():
      raise ValueError("CU_SOURCE_DRIFT: implementation changed after the reviewed measurements")
    try:
      with SEAL.open("xb") as out:
        out.write(expected)
    except FileExistsError:
      pass  # Idempotence only. A different record requires an explicitly reviewed new revision.
  if SEAL.read_bytes() != expected:
    raise ValueError("CU_SEAL_MISMATCH: refusing stale, incomplete or overwritten CU revision")
  return body
