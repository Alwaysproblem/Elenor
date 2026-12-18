"""CU additive G1 scope. Keep the byte-pinned CS1 joint seal and its consumers intact."""

from __future__ import annotations

import hashlib
import json
import unicodedata
from pathlib import Path
from typing import Any

H = Path(__file__).resolve().parents[1]
ROOT = H.parents[1]
BASE = "9920b459fbf8847a70e59fd21a3fec5f9ed42f38da8d50075914b1ae7c3ba939"
# Each provider retains its own pin: N1 uses R2, N2/3 use R3.
R2_SEAL = "882446385a01e3bc75b4eb8a4eaf9a408108de071e972c6df9963980577b9d81"
R3_SEAL = "0295f46dc61769d10c4251509b797f3441b1b0259d0e7e507013e45b6074bce7"
R4_SEAL = "e784cfbcaf20f369b2d307b82df6fc911f4907ce69c6389ee4b47dca4b26b705"
R4_PATH = H / "protocol/CU_PROTOCOL_FREEZE.v4.json"
R5_SEAL = "03650e0269f8d0528acb338b23627ab53048f90fa9aeeaf1fceac5a1fdbb7262"
R5_PATH = H / "protocol/CU_PROTOCOL_FREEZE.v5.json"
SEAL = H / "protocol/CU_PROTOCOL_FREEZE.v6.json"
DECISION = H / "verification/contracts/cu_t002_signoff.v6.json"
EVIDENCE = H / "verification/contracts/cu_t002_evidence.v6.json"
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
R5_MEMBERS = (
  "protocol/cu_program_policy_v3.yaml",
  "protocol/cu_exec_v3.json",
  "protocol/w5_c048_mode_tables_v1.json",
  "protocol/w3_numeric_profile_v1.yaml",
  "verification/formal/cu/R5Spec.lean",
  "verification/formal/cu/R5Capacity.lean",
)
V4_MEMBERS = (
  "protocol/cu_program_policy_v4.yaml",
  "protocol/cu_exec_v4.json",
  "protocol/cu_v4_control_and_probe.yaml",
  "protocol/cu_exec_v4_known_vectors.json",
  "verification/formal/cu/V4Spec.lean",
  "verification/formal/cu/V4Capacity.lean",
)
REVIEW_SCOPES = {3: "operations", 4: "capacity", 5: "capacity_and_operations", 6: "capacity_and_operations"}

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
  "scripts/lib/cu_exec_multi_sources.py",
  "scripts/lib/sources_tool.py",
  "verification/unit/w2/test_w2_c040e_build.py",
  "verification/unit/cu/test_cu_helper_order.py",
  "sim/cabi/cu_exec_bind_check.h",
  "sim/cabi/cu_exec_bind_check.c",
  "verification/contracts/cu_v4_codec.py",
  "verification/contracts/cu_exec_v4_table.h",
  "verification/contracts/cu_exec_v4_vectors.cc",
  "verification/contracts/test_cu_v4_contract.py",
)


def _hash(data: bytes) -> str:
  return hashlib.sha256(data).hexdigest()


def _bytes(obj: object) -> bytes:
  return (json.dumps(obj, indent=2, sort_keys=True) + "\n").encode()


def verify_predecessors() -> dict[str, str]:
  """Verify all inherited reviews through R5 independently of any pending R6 artifacts."""
  if _hash((H / "protocol/PROTOCOL_FREEZE.json").read_bytes()) != BASE:
    raise ValueError("CU_BASE_CHANGED: reopen the CU scope against the new legacy joint seal")
  hashes: dict[str, str] = {}
  for revision, pin, additions in (
    (2, R2_SEAL, MEMBERS),
    (3, R3_SEAL, OPERATION_MEMBERS),
    (4, R4_SEAL, QUAD_MEMBERS),
    (5, R5_SEAL, R5_MEMBERS),
  ):
    for rel in additions:
      hashes[(H / rel).relative_to(ROOT).as_posix()] = _hash((H / rel).read_bytes())
    raw = (H / f"protocol/CU_PROTOCOL_FREEZE.v{revision}.json").read_bytes()
    if _hash(raw) != pin:
      raise ValueError(f"CU_PREDECESSOR_CHANGED: R{revision} seal")
    prior = _json(raw)
    contracts = H / "verification/contracts"
    if (
      prior["candidate"]["members"] != hashes
      or reviewed(
        prior["candidate"],
        _json((contracts / f"cu_t002_signoff.v{revision}.json").read_bytes()),
        (contracts / f"cu_t002_evidence.v{revision}.json").read_bytes(),
      )
      != prior
    ):
      raise ValueError(f"CU_PREDECESSOR_CHANGED: R{revision} members or approval differ")
  return hashes


def verify_r5() -> dict[str, Any]:
  """Verify CS1 v13 + R2..R5 independently of R6 and return the exact verified R5 seal."""
  verify_predecessors()
  raw = R5_PATH.read_bytes()
  if _hash(raw) != R5_SEAL:
    raise ValueError("CU_PREDECESSOR_CHANGED: R5 seal")
  return _json(raw)


def candidate() -> dict[str, Any]:
  hashes = verify_predecessors()
  for rel in V4_MEMBERS:
    hashes[(H / rel).relative_to(ROOT).as_posix()] = _hash((H / rel).read_bytes())
  return {
    "schema": "cn_cu_g1_candidate/v1",
    "review_revision": 6,
    "extends_seal_sha256": R5_SEAL,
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
    ROOT / "pipeline_validator/cosim/cu_exec_abi.py",
    ROOT / "pipeline_validator/tests/test_cu_setup_abi.py",
    ROOT / "pipeline_validator/tests/test_cu_exec_projection.py",
    ROOT / "pipeline_validator/tests/test_cu_exec_multi_abi.py",
    ROOT / "pipeline_validator/tests/test_cu_package_build.py",
    ROOT / "pipeline_validator/tests/test_cu_operation_policy.py",
  ]
  return {p.relative_to(ROOT).as_posix(): _hash(p.read_bytes()) for p in files}


def _json(data: bytes) -> dict[str, Any]:
  def unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    value = dict(pairs)
    if len(value) != len(pairs):
      raise ValueError("CU_REVIEW_REQUIRED: duplicate field")
    return value

  doc = json.loads(data, object_pairs_hook=unique)
  if not isinstance(doc, dict):
    raise ValueError("CU_REVIEW_REQUIRED: expected a record")
  return doc


def _reviewer(name: str) -> str:
  return " ".join(unicodedata.normalize("NFKC", name).casefold().split())


def reviewed(candidate_record: dict[str, Any], decision: dict[str, Any], evidence: bytes) -> dict[str, Any]:
  """The reviewer, never this tool, issues DECISION after inspecting the hashed inputs and evidence."""
  subject = _hash(_bytes(candidate_record))
  revision = candidate_record.get("review_revision")
  if type(revision) is not int or revision not in (2, *REVIEW_SCOPES):
    raise ValueError("CU_REVISION: unsupported or missing CU review revision")
  receipt = _json(evidence)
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
  if revision in (5, 6):
    expected_ext = R4_SEAL if revision == 5 else R5_SEAL
    for item in (candidate_record, decision, receipt):
      if (
        type(item.get("review_revision")) is not int
        or item["review_revision"] != revision
        or item.get("extends_seal_sha256") != expected_ext
      ):
        raise ValueError(f"CU_REVIEW_REQUIRED: R{revision} must extend the exact R{revision - 1} seal")
  if revision in REVIEW_SCOPES:
    scope = REVIEW_SCOPES[revision]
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
        and (revision < 5 or (isinstance(vote.get("finding"), str) and vote["finding"].strip()))
        for vote in votes
      )
      or _reviewer(votes[0]["reviewer"]) == _reviewer(votes[1]["reviewer"])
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
    "increment.json",
    "legacy-g1/g1_gate_report.json",
    "unapproved/g1_gate_report.json",
    "contracts/summary.json",
    "host.xml",
    "abi/abi.xml",
    "cu/summary.json",
    "cu.xml",
    "replay/native.json",
    "replay/native.xml",
    "legacy/residency.json",
    *(f"legacy/{name}.operations.json" for name in ("cu_c2_n2", "cu_c2_n3", "cu_c2_n3_rvv", "cu_c2_n4")),
    "sources/sources_report.json",
    "build/build_meta.json",
    "build/libcn_cosim.so",
    "build/work/materialize_manifest.json",
    "checks.json",
    "mutations.json",
    "selector.json",
    "proof.log",
    "legacy-compare.json",
    *(f"replay/n{n}.json" for n in range(1, 5)),
    *(f"prior/T{card:03}.tar.gz" for card in (19, 20, 21)),
    *(f"prior/T{card:03}.json" for card in (19, 20, 21)),
    *(f"emit/cu_c2_n{n}/{copy}/candidate.json" for n in range(1, 5) for copy in ("a", "b")),
  }
  if not isinstance(checksums, dict) or not required.issubset(checksums):
    raise ValueError("CU_EVIDENCE_MISSING: incomplete measurement inventory")
  raw_path = receipt.get("raw_evidence_path")
  if not isinstance(raw_path, str):
    raise ValueError("CU_EVIDENCE_PATH: missing attempt")
  folder = (ROOT / raw_path).resolve()
  if folder.parent != ROOT / "out/coral_nexus/T022" or raw_path != folder.relative_to(ROOT).as_posix():
    raise ValueError("CU_EVIDENCE_PATH: expected a T022 attempt")
  for name, expected in checksums.items():
    path = (folder / name).resolve()
    if not path.is_relative_to(folder) or not path.is_file() or path.relative_to(folder).as_posix() != name:
      raise ValueError(f"CU_EVIDENCE_MISSING: {name}")
    with path.open("rb") as stream:
      if hashlib.file_digest(stream, "sha256").hexdigest() != expected:
        raise ValueError(f"CU_EVIDENCE_DRIFT: {name}")
  measured = _json((folder / "candidate.json").read_bytes())
  if measured != {"candidate": record, "candidate_sha256": receipt["candidate_sha256"], "frozen": False}:
    raise ValueError("CU_EVIDENCE_DRIFT: candidate does not match measured subject")
  prior = _json((H / "protocol/CU_PROTOCOL_FREEZE.v4.json").read_bytes())["candidate"]["members"]
  delta = {k: v for k, v in record["members"].items() if k not in prior}
  if _json((folder / "increment.json").read_bytes()) != delta:
    raise ValueError("CU_EVIDENCE_DRIFT: R4 delta differs")
  legacy = _json((folder / "legacy-g1/g1_gate_report.json").read_bytes())
  pending = _json((folder / "unapproved/g1_gate_report.json").read_bytes())
  checks = _json((folder / "checks.json").read_bytes())
  if (
    legacy.get("pass") is not True
    or legacy.get("stage") != "G1"
    or legacy.get("scope") == "cu"
    or pending.get("scope") != "cu"
    or pending.get("pass") is not False
    or pending.get("exit_code") != 17
    or [c["check"] for c in pending["checks"] if not c["ok"]] != ["cu.seal"]
    or checks != receipt.get("registered_contracts")
    or checks.get("unresolved") != 0
    or _json((folder / "sources/sources_report.json").read_bytes()).get("pass") is not True
  ):
    raise ValueError("CU_EVIDENCE_DRIFT: legacy, preseal or contracts verdict")
  for n in range(1, 5):
    row = _json((folder / f"replay/n{n}.json").read_bytes())
    if (
      row.get("schema") != "cn_cu_r5_residency_replay/v1"
      or row.get("verdict") != "PASS"
      or row.get("review_vectors_only") is not True
      or row.get("retirements") != 0
      or row.get("library_sha256") != checksums["build/libcn_cosim.so"]
      or row.get("receipt_sha256") != checksums["build/build_meta.json"]
      or checksums[f"emit/cu_c2_n{n}/a/candidate.json"] != checksums[f"emit/cu_c2_n{n}/b/candidate.json"]
    ):
      raise ValueError(f"CU_EVIDENCE_DRIFT: T021 N={n} staging or preparation")


def _verify_v4_measurements(receipt: dict[str, Any], record: dict[str, Any]) -> None:
  """At first seal of R6 (V4-02) only, replay the byte commitments of reviewed raw evidence."""
  checksums = receipt.get("checksums", {})
  required = {
    "candidate.json",
    "increment.json",
    "legacy-g1/g1_gate_report.json",
    "unapproved/g1_gate_report.json",
    "sources/sources_report.json",
    "unit-contracts/summary.json",
    "unit-cu/summary.json",
    "proof.log",
    "lean_mutants.json",
    "c_vectors.json",
    "contracts.json",
  }
  if not isinstance(checksums, dict) or not required.issubset(checksums):
    raise ValueError("CU_EVIDENCE_MISSING: incomplete V4-02 measurement inventory")
  if (
    receipt.get("execution_authorized") is not False
    or receipt.get("performance_authorized") is not False
    or receipt.get("development_verification_only") is not True
  ):
    raise ValueError("CU_EVIDENCE_DRIFT: V4-02 authority scope flags invalid")
  raw_path = receipt.get("raw_evidence_path")
  if not isinstance(raw_path, str):
    raise ValueError("CU_EVIDENCE_PATH: missing attempt")
  folder = (ROOT / raw_path).resolve()
  if folder.parent != ROOT / "out/coral_nexus/V4-02" or raw_path != folder.relative_to(ROOT).as_posix():
    raise ValueError("CU_EVIDENCE_PATH: expected a V4-02 attempt")
  for name, expected in checksums.items():
    path = (folder / name).resolve()
    if not path.is_relative_to(folder) or not path.is_file() or path.relative_to(folder).as_posix() != name:
      raise ValueError(f"CU_EVIDENCE_MISSING: {name}")
    with path.open("rb") as stream:
      if hashlib.file_digest(stream, "sha256").hexdigest() != expected:
        raise ValueError(f"CU_EVIDENCE_DRIFT: {name}")
  measured = _json((folder / "candidate.json").read_bytes())
  if measured != {"candidate": record, "candidate_sha256": receipt["candidate_sha256"], "frozen": False}:
    raise ValueError("CU_EVIDENCE_DRIFT: candidate does not match measured subject")
  prior = _json(R5_PATH.read_bytes())["candidate"]["members"]
  delta = {k: v for k, v in record["members"].items() if k not in prior}
  if _json((folder / "increment.json").read_bytes()) != delta or receipt.get("r6_delta_members") != delta:
    raise ValueError("CU_EVIDENCE_DRIFT: R5->R6 delta differs")
  legacy = _json((folder / "legacy-g1/g1_gate_report.json").read_bytes())
  pending = _json((folder / "unapproved/g1_gate_report.json").read_bytes())
  muts = _json((folder / "lean_mutants.json").read_bytes())
  cvecs = _json((folder / "c_vectors.json").read_bytes())
  contracts = _json((folder / "contracts.json").read_bytes())
  unit_contracts = _json((folder / "unit-contracts/summary.json").read_bytes())
  unit_cu = _json((folder / "unit-cu/summary.json").read_bytes())
  if (
    legacy.get("pass") is not True
    or legacy.get("stage") != "G1"
    or legacy.get("scope") == "cu"
    or pending.get("scope") != "cu"
    or pending.get("pass") is not False
    or pending.get("exit_code") != 17
    or [c["check"] for c in pending["checks"] if not c["ok"]] != ["cu.seal"]
    or _json((folder / "sources/sources_report.json").read_bytes()).get("pass") is not True
    or unit_contracts.get("schema") != "cn_unit_summary/v1"
    or unit_contracts.get("suite") != "contracts"
    or unit_contracts.get("exit_code") != 0
    or unit_contracts.get("failed") != 0
    or type(unit_contracts.get("passed")) is not int
    or unit_contracts["passed"] <= 0
    or unit_cu.get("schema") != "cn_unit_summary/v1"
    or unit_cu.get("suite") != "cu"
    or unit_cu.get("exit_code") != 0
    or unit_cu.get("failed") != 0
    or type(unit_cu.get("passed")) is not int
    or unit_cu["passed"] <= 0
    or muts.get("all_killed") is not True
    or cvecs.get("pass") is not True
    or contracts.get("pass") is not True
  ):
    raise ValueError("CU_EVIDENCE_DRIFT: V4-02 legacy, preseal, unit, proof, C++, or contracts verdict")


def run(mode: str) -> dict[str, Any]:
  if mode not in ("candidate", "seal", "verify"):
    raise ValueError(f"CU_OPERATION: unsupported operation {mode!r}")
  record = candidate()
  if mode == "candidate":
    return {"candidate_sha256": _hash(_bytes(record)), "frozen": False, "candidate": record}
  if not EVIDENCE.is_file() or not DECISION.is_file():
    raise ValueError("CU_REVIEW_REQUIRED: R6 needs the bound evidence and both independent approvals")
  evidence = EVIDENCE.read_bytes()
  body = reviewed(record, _json(DECISION.read_bytes()), evidence)
  expected = _bytes(body)
  if mode == "seal" and not SEAL.exists():
    receipt = _json(evidence)
    if receipt.get("implementation") != implementation():
      raise ValueError("CU_SOURCE_DRIFT: implementation changed after the reviewed measurements")
    if record["review_revision"] == 5:
      _verify_measurements(receipt, record)
    elif record["review_revision"] == 6:
      _verify_v4_measurements(receipt, record)
    try:
      with SEAL.open("xb") as out:
        out.write(expected)
    except FileExistsError:
      pass  # Idempotence only. A different record requires an explicitly reviewed new revision.
  if SEAL.read_bytes() != expected:
    raise ValueError("CU_SEAL_MISMATCH: refusing stale, incomplete or overwritten CU revision")
  return body
