"""CU additive G1 scope. Keep the byte-pinned CS1 joint seal and its consumers intact."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

H = Path(__file__).resolve().parents[1]
ROOT = H.parents[1]
BASE = "9920b459fbf8847a70e59fd21a3fec5f9ed42f38da8d50075914b1ae7c3ba939"
# Each provider retains its own pin: N1 uses R2, N2/3 use R3.
R2_SEAL = "882446385a01e3bc75b4eb8a4eaf9a408108de071e972c6df9963980577b9d81"
R3_SEAL = "0295f46dc61769d10c4251509b797f3441b1b0259d0e7e507013e45b6074bce7"
SEAL = H / "protocol/CU_PROTOCOL_FREEZE.v4.json"
DECISION = H / "verification/contracts/cu_t002_signoff.v4.json"
EVIDENCE = H / "verification/contracts/cu_t002_evidence.v4.json"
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
OPERATION_MEMBERS = (
  "protocol/cu_operation_v2.yaml",
  "protocol/cu_operation_known_vectors_v2.json",
  "protocol/w3_vme_mode_tables_v1.json",
  "verification/formal/cu/OperationSelection.lean",
)
QUAD_MEMBERS = (
  "protocol/cu_quad_v1.json",
  "configs/cu_c2_n4.yaml",
  "verification/formal/cu/QuadReview.lean",
)

# The tested implementation is pinned at signing time, not forever: T003-T012 may
# extend consumers without silently changing the frozen interface or retagging old evidence.
IMPLEMENTATION = (
  "protocol/cu_freeze.py",
  "scripts/lib/cu_carriers.py",
  "scripts/lib/cu_targets.py",
  "protocol/csr_allocator.py",
  "scripts/lib/cu_operation_consumers.py",
  "scripts/lib/cu_kernel_build.py",
  "scripts/lib/package_contract.py",
  "verification/contracts/test_cu_operation_carrier.py",
  "verification/contracts/test_cu_operation_transport.py",
  "verification/contracts/test_cu_freeze.py",
  "verification/contracts/test_cu_targets.py",
  "verification/checkers/cu_edges_check.py",
  "verification/checkers/test_cu_edges_check.py",
  "scripts/commands.yaml",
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
  hashes: dict[str, str] = {}
  for revision, pin, additions in ((2, R2_SEAL, MEMBERS), (3, R3_SEAL, OPERATION_MEMBERS)):
    for rel in additions:
      hashes[(H / rel).relative_to(ROOT).as_posix()] = _hash((H / rel).read_bytes())
    raw = (H / f"protocol/CU_PROTOCOL_FREEZE.v{revision}.json").read_bytes()
    if _hash(raw) != pin:
      raise ValueError(f"CU_PREDECESSOR_CHANGED: R{revision} seal")
    prior = json.loads(raw)
    contracts = H / "verification/contracts"
    if (
      prior["candidate"]["members"] != hashes
      or reviewed(
        prior["candidate"],
        json.loads((contracts / f"cu_t002_signoff.v{revision}.json").read_bytes()),
        (contracts / f"cu_t002_evidence.v{revision}.json").read_bytes(),
      )
      != prior
    ):
      raise ValueError(f"CU_PREDECESSOR_CHANGED: R{revision} members or approval differ")
  for rel in QUAD_MEMBERS:
    hashes[(H / rel).relative_to(ROOT).as_posix()] = _hash((H / rel).read_bytes())
  return {
    "schema": "cn_cu_g1_candidate/v1",
    "review_revision": 4,
    "extends_seal_sha256": R3_SEAL,
    "legacy_seal_sha256": BASE,
    "members": hashes,
  }


def implementation() -> dict[str, str]:
  files = [H / rel for rel in IMPLEMENTATION] + [
    ROOT / "pipeline_validator/cosim/cu_abi.py",
    ROOT / "pipeline_validator/cosim/cu_plan.py",
    ROOT / "pipeline_validator/cosim/cu_exec_projection.py",
    ROOT / "pipeline_validator/cosim/program_prepare.py",
    ROOT / "pipeline_validator/package/binding_ir.py",
    ROOT / "pipeline_validator/package/cu_progress.py",
    ROOT / "pipeline_validator/tests/test_cu_multi_run.py",
    ROOT / "pipeline_validator/package/cu_policy_contract.py",
    ROOT / "pipeline_validator/package/cu_frame.py",
    ROOT / "pipeline_validator/package/cu_operation.py",
    ROOT / "pipeline_validator/tests/test_cu_operation.py",
    ROOT / "pipeline_validator/tests/test_cu_operation_policy.py",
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
  revision = candidate_record.get("review_revision")
  if revision in (3, 4):
    scope = "capacity" if revision == 4 else "operations"
    votes = decision.get("decisions")
    if (
      not isinstance(votes, list)
      or len(votes) != 2
      or not all(
        isinstance(vote, dict)
        and isinstance(vote.get("reviewer"), str)
        and vote["reviewer"].strip()
        and vote.get("verdict") == "APPROVED"
        and vote.get("blockers") == []
        and vote.get("candidate_sha256") == subject
        and vote.get("evidence_sha256") == decision["evidence_sha256"]
        and vote.get("scope") in (scope, "compatibility")
        for vote in votes
      )
      or votes[0]["reviewer"].strip().casefold() == votes[1]["reviewer"].strip().casefold()
      or votes[0]["scope"] == votes[1]["scope"]
    ):
      raise ValueError(f"CU_REVIEW_REQUIRED: separate {scope} and compatibility approvals required")
  return {
    "schema": "cn_cu_g1_freeze/v1",
    "scope": "oneTile CU interface; not execution, physical N or performance",
    "candidate": candidate_record,
    "candidate_sha256": subject,
    "decision_sha256": _hash(_bytes(decision)),
  }


def _verify_measurements(receipt: dict[str, Any], record: dict[str, Any]) -> None:
  """At first seal only, replay the byte commitments of the reviewed raw evidence."""
  checksums = receipt.get("checksums", {})
  required = {
    "candidate.json",
    "legacy-g1/g1_gate_report.json",
    "unapproved/g1_gate_report.json",
    "contracts/summary.json",
    "transport/build_meta.json",
    "replay/cu_setup_evidence.json",
    "replay/residency.json",
    "selector.json",
    "selection.lean.log",
    "residual.xml",
    "legacy-compare.json",
    "mutations.json",
    *(f"replay/{name}.operations.json" for name in ("cu_c2_n2", "cu_c2_n3", "cu_c2_n3_rvv")),
  }
  if record["review_revision"] == 4:
    required.update(
      {
        "quad.lean.log",
        "quad.json",
        "replay/cu_c2_n4.operations.json",
        "prepare-a/cu_c2_n4/prepare_only_verdict.json",
        "prepare-b/cu_c2_n4/prepare_only_verdict.json",
        "unimplemented.log",
      }
    )
  if not isinstance(checksums, dict) or not required.issubset(checksums):
    raise ValueError("CU_EVIDENCE_MISSING: incomplete measurement inventory")
  folder = (ROOT / receipt["raw_evidence_path"]).resolve()
  if folder.parent != ROOT / "out/coral_nexus/T002":
    raise ValueError("CU_EVIDENCE_PATH: expected a T002 attempt")
  for name, expected in checksums.items():
    path = (folder / name).resolve()
    if not path.is_relative_to(folder) or not path.is_file():
      raise ValueError(f"CU_EVIDENCE_MISSING: {name}")
    with path.open("rb") as stream:
      if hashlib.file_digest(stream, "sha256").hexdigest() != expected:
        raise ValueError(f"CU_EVIDENCE_DRIFT: {name}")
  measured = json.loads((folder / "candidate.json").read_bytes())
  if measured["candidate"] != record or measured["candidate_sha256"] != receipt["candidate_sha256"]:
    raise ValueError("CU_EVIDENCE_DRIFT: candidate does not match measured subject")


def run(mode: str) -> dict[str, Any]:
  record = candidate()
  if mode == "candidate":
    return {"candidate_sha256": _hash(_bytes(record)), "frozen": False, "candidate": record}
  evidence = EVIDENCE.read_bytes()
  body = reviewed(record, json.loads(DECISION.read_bytes()), evidence)
  expected = _bytes(body)
  if mode == "seal" and not SEAL.exists():
    receipt = json.loads(evidence)
    if receipt.get("implementation") != implementation():
      raise ValueError("CU_SOURCE_DRIFT: implementation changed after the reviewed measurements")
    if record.get("review_revision") in (3, 4):
      _verify_measurements(receipt, record)
    try:
      with SEAL.open("xb") as out:
        out.write(expected)
    except FileExistsError:
      pass  # Idempotence only. A different record requires an explicitly reviewed new revision.
  if SEAL.read_bytes() != expected:
    raise ValueError("CU_SEAL_MISMATCH: refusing stale, incomplete or overwritten CU revision")
  return body
