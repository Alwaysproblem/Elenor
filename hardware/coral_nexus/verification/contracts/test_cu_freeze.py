"""A frozen CU decision cannot be reused for different requirements or evidence."""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "protocol"))
import cu_freeze as cu


def encoded(record: object) -> bytes:
  return (json.dumps(record, indent=2, sort_keys=True) + "\n").encode()


@pytest.mark.parametrize("change", ["source", "report", "other_run", "failed_gate", "review", "half_seal"])
def test_review_is_bound_to_exact_evidence_and_complete_subject(
  change: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  # Isolated gate test, not an approval of production inputs. No DUT or provider is simulated.
  subject = {"schema": "cn_cu_g1_candidate/v1", "review_revision": 2, "members": {"artifact": "a" * 64}}
  digest = hashlib.sha256(encoded(subject)).hexdigest()
  receipt: dict[str, Any] = {
    "schema": "cn_t002_preseal_evidence/v1",
    "candidate_sha256": digest,
    "preseal_verdict": "PASS",
    "implementation": {"provider.cc": "b" * 64},
  }
  review: dict[str, Any] = {
    "schema": "cn_cu_independent_review/v1",
    "candidate_sha256": digest,
    "blockers": [],
    "reviewer": "unit-test fixture",
    "verdict": "APPROVED",
    "evidence_sha256": hashlib.sha256(encoded(receipt)).hexdigest(),
  }
  monkeypatch.setattr(cu, "candidate", lambda: subject)
  for name in ("DECISION", "EVIDENCE", "SEAL"):
    monkeypatch.setattr(cu, name, tmp_path / f"{name}.json")
  cu.DECISION.write_bytes(encoded(review))
  cu.EVIDENCE.write_bytes(encoded(receipt))
  assert cu.run("candidate")["frozen"] is False and not cu.SEAL.exists()
  monkeypatch.setattr(cu, "implementation", lambda: {"provider.cc": "c" * 64})
  with pytest.raises(ValueError, match="CU_SOURCE_DRIFT"):
    cu.run("seal")
  assert not cu.SEAL.exists()
  monkeypatch.setattr(cu, "implementation", lambda: receipt["implementation"])
  first = cu.run("seal")
  assert cu.run("verify") == first
  if change == "source":
    subject["members"] = {}
  elif change == "review":
    review["blockers"] = ["wrong generation accepted"]
    cu.DECISION.write_bytes(encoded(review))
  elif change == "half_seal":
    cu.SEAL.write_bytes(encoded({"candidate_sha256": digest}))
  else:
    if change == "report":
      receipt["extra_result"] = "different raw result"
    elif change == "other_run":
      receipt["candidate_sha256"] = "0" * 64
    else:
      receipt["preseal_verdict"] = "FAIL"
    cu.EVIDENCE.write_bytes(encoded(receipt))
    if change != "report":
      review["evidence_sha256"] = hashlib.sha256(encoded(receipt)).hexdigest()
      cu.DECISION.write_bytes(encoded(review))
  before = cu.SEAL.read_bytes()
  for mode in ("verify", "seal"):
    with pytest.raises(ValueError, match=r"CU_REVIEW_REQUIRED|CU_SEAL_MISMATCH"):
      cu.run(mode)
    assert cu.SEAL.read_bytes() == before


@pytest.mark.parametrize(
  ("revision", "scope"),
  [(3, "operations"), (4, "capacity"), (5, "capacity_and_operations"), (6, "capacity_and_operations")],
)
@pytest.mark.parametrize(
  "change", ["missing", "same_person", "same_scope", "old_subject", "old_report", "blocked"]
)
def test_revision_needs_two_distinct_bound_approvals(change: str, revision: int, scope: str) -> None:
  ext = cu.R5_SEAL if revision == 6 else cu.R4_SEAL
  identity = {"review_revision": revision, "extends_seal_sha256": ext}
  subject = {**identity, "members": {scope: "fixture"}}
  digest = hashlib.sha256(encoded(subject)).hexdigest()
  evidence = encoded(
    {
      **identity,
      "schema": "cn_t002_preseal_evidence/v1",
      "candidate_sha256": digest,
      "preseal_verdict": "PASS",
    }
  )
  vote = {
    "candidate_sha256": digest,
    "evidence_sha256": hashlib.sha256(evidence).hexdigest(),
    "verdict": "APPROVED",
    "blockers": [],
    "finding": "checked the scoped fixture",
  }
  first = vote | {"reviewer": "test-one", "scope": scope}
  second = vote | {"reviewer": "test-two", "scope": "compatibility"}
  votes = [first, second]
  decision = (
    vote | identity | {"schema": "cn_cu_independent_review/v1", "reviewer": "test", "decisions": votes}
  )
  assert cu.reviewed(subject, decision, evidence)["candidate_sha256"] == digest
  first["scope"] = "operations" if revision == 4 else "capacity"
  with pytest.raises(ValueError, match="CU_REVIEW_REQUIRED"):
    cu.reviewed(subject, decision, evidence)
  first["scope"] = scope
  if change == "missing":
    votes.pop()
  elif change == "same_person":
    second["reviewer"] = " TEST-One "
  elif change == "same_scope":
    second["scope"] = first["scope"]
  elif change == "old_subject":
    first["candidate_sha256"] = "0" * 64
  elif change == "old_report":
    second["evidence_sha256"] = "0" * 64
  else:
    first["blockers"] = ["missing slot check"]
  with pytest.raises(ValueError, match="CU_REVIEW_REQUIRED"):
    cu.reviewed(subject, decision, evidence)


@pytest.mark.parametrize("revision", [2, 3, 4, 5])
def test_old_approval_cannot_authorize_quad_extension(revision: int) -> None:
  old = cu.H / "verification/contracts"
  with pytest.raises(ValueError, match="CU_REVIEW_REQUIRED"):
    cu.reviewed(
      cu.candidate(),
      json.loads((old / f"cu_t002_signoff.v{revision}.json").read_bytes()),
      (old / f"cu_t002_evidence.v{revision}.json").read_bytes(),
    )


@pytest.mark.parametrize("revision", [None, True, 1, 4.0, 5.0, "5", "6", 7, -1])
def test_unknown_revision_cannot_fall_through_to_single_approval(revision) -> None:
  record = {"review_revision": revision, "members": {}}
  digest = hashlib.sha256(encoded(record)).hexdigest()
  evidence = encoded(
    {"schema": "cn_t002_preseal_evidence/v1", "candidate_sha256": digest, "preseal_verdict": "PASS"}
  )
  approval = {
    "schema": "cn_cu_independent_review/v1",
    "verdict": "APPROVED",
    "reviewer": "unscoped fixture",
    "candidate_sha256": digest,
    "evidence_sha256": hashlib.sha256(evidence).hexdigest(),
    "blockers": [],
  }
  with pytest.raises(ValueError, match="CU_REVISION"):
    cu.reviewed(record, approval, evidence)


def test_preseal_missing_files_never_publish(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
  for name in ("DECISION", "EVIDENCE", "SEAL"):
    monkeypatch.setattr(cu, name, tmp_path / name)
  for mode in ("seal", "verify"):
    with pytest.raises(ValueError, match="CU_REVIEW_REQUIRED"):
      cu.run(mode)
    assert not cu.SEAL.exists()
  with pytest.raises(ValueError, match="CU_REVIEW_REQUIRED"):
    cu._json(b'{"verdict":"BLOCKED","verdict":"APPROVED"}')


def test_r5_isolation_survives_missing_or_corrupt_r6_and_rejects_bad_r5(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  from hardware.coral_nexus.protocol import cu_freeze as cu_pkg
  from pipeline_validator.package import cu_policy_contract

  # R5 verification and require_r5_interface() must succeed when R6 files are absent or corrupt
  for mod in (cu, cu_pkg):
    for name in ("DECISION", "EVIDENCE", "SEAL"):
      monkeypatch.setattr(mod, name, tmp_path / f"missing_{name}.json")
  r5_a = cu.verify_r5()
  assert r5_a["candidate"]["review_revision"] == 5
  assert cu_policy_contract.require_r5_interface() == cu.R5_SEAL

  (tmp_path / "missing_SEAL.json").write_bytes(b"{corrupt r6")
  (tmp_path / "missing_DECISION.json").write_bytes(b"{corrupt r6")
  (tmp_path / "missing_EVIDENCE.json").write_bytes(b"{corrupt r6")
  assert cu.verify_r5() == r5_a
  assert cu_policy_contract.require_r5_interface() == cu.R5_SEAL

  # Replacing R5_PATH with a non-R5 seal must fail closed
  fake_r5 = tmp_path / "fake_r5.json"
  fake_r5.write_bytes(encoded({"schema": "cn_cu_g1_freeze/v1", "candidate": {"review_revision": 4}}))
  monkeypatch.setattr(cu, "R5_PATH", fake_r5)
  with pytest.raises(ValueError, match="CU_PREDECESSOR_CHANGED"):
    cu.verify_r5()


@pytest.mark.parametrize(
  ("fault", "match"),
  [
    ("clean", None),
    ("missing_unit_cu", "CU_EVIDENCE_MISSING"),
    ("perf_auth_true", "CU_EVIDENCE_DRIFT"),
    ("bad_path", "CU_EVIDENCE_PATH"),
    ("delta_drift", "CU_EVIDENCE_DRIFT"),
    ("unit_cu_fail", "CU_EVIDENCE_DRIFT"),
    ("unit_contracts_zero", "CU_EVIDENCE_DRIFT"),
  ],
)
def test_v4_measurements_branches(
  fault: str, match: str | None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  record = cu.candidate()
  cand_sha = hashlib.sha256(encoded(record)).hexdigest()
  prior = json.loads(cu.R5_PATH.read_bytes())["candidate"]["members"]
  delta = {k: v for k, v in record["members"].items() if k not in prior}

  fake_root = tmp_path / "repo"
  attempt = fake_root / "out/coral_nexus/V4-02/attempt-999"
  attempt.mkdir(parents=True)
  monkeypatch.setattr(cu, "ROOT", fake_root)

  files: dict[str, bytes] = {
    "candidate.json": encoded({"candidate": record, "candidate_sha256": cand_sha, "frozen": False}),
    "increment.json": encoded(delta),
    "legacy-g1/g1_gate_report.json": encoded({"stage": "G1", "scope": "legacy", "pass": True}),
    "unapproved/g1_gate_report.json": encoded(
      {
        "stage": "G1",
        "scope": "cu",
        "pass": False,
        "exit_code": 17,
        "checks": [{"check": "cu.seal", "ok": False}],
      }
    ),
    "sources/sources_report.json": encoded({"pass": True}),
    "unit-contracts/summary.json": encoded(
      {
        "schema": "cn_unit_summary/v1",
        "suite": "contracts",
        "exit_code": 0,
        "passed": 0 if fault == "unit_contracts_zero" else 42,
        "failed": 0,
      }
    ),
    "unit-cu/summary.json": encoded(
      {
        "schema": "cn_unit_summary/v1",
        "suite": "cu",
        "exit_code": 1 if fault == "unit_cu_fail" else 0,
        "passed": 10,
        "failed": 1 if fault == "unit_cu_fail" else 0,
      }
    ),
    "proof.log": b"ok\n",
    "lean_mutants.json": encoded({"all_killed": True}),
    "c_vectors.json": encoded({"pass": True}),
    "contracts.json": encoded({"pass": True}),
  }
  checksums: dict[str, str] = {}
  for rel, data in files.items():
    p = attempt / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)
    checksums[rel] = hashlib.sha256(data).hexdigest()

  receipt: dict[str, Any] = {
    "schema": "cn_t002_preseal_evidence/v1",
    "review_revision": 6,
    "extends_seal_sha256": cu.R5_SEAL,
    "candidate_sha256": cand_sha,
    "preseal_verdict": "PASS",
    "execution_authorized": False,
    "performance_authorized": True if fault == "perf_auth_true" else False,
    "development_verification_only": True,
    "raw_evidence_path": "out/coral_nexus/T022/attempt-999"
    if fault == "bad_path"
    else "out/coral_nexus/V4-02/attempt-999",
    "checksums": checksums,
    "r6_delta_members": {} if fault == "delta_drift" else delta,
  }
  if fault == "missing_unit_cu":
    del checksums["unit-cu/summary.json"]
  if match is None:
    cu._verify_v4_measurements(receipt, record)
  else:
    with pytest.raises(ValueError, match=match):
      cu._verify_v4_measurements(receipt, record)
