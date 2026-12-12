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
  subject = {"schema": "cn_cu_g1_candidate/v1", "members": {"artifact": "a" * 64}}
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
  "change", ["missing", "same_person", "same_scope", "old_subject", "old_report", "blocked"]
)
def test_operation_revision_needs_two_distinct_bound_approvals(change: str) -> None:
  subject = {"review_revision": 3, "members": {"operation": "fixture"}}
  digest = hashlib.sha256(encoded(subject)).hexdigest()
  evidence = encoded(
    {"schema": "cn_t002_preseal_evidence/v1", "candidate_sha256": digest, "preseal_verdict": "PASS"}
  )
  vote = {
    "candidate_sha256": digest,
    "evidence_sha256": hashlib.sha256(evidence).hexdigest(),
    "verdict": "APPROVED",
    "blockers": [],
  }
  first = vote | {"reviewer": "test-one", "scope": "operations"}
  second = vote | {"reviewer": "test-two", "scope": "compatibility"}
  votes = [first, second]
  decision = vote | {"schema": "cn_cu_independent_review/v1", "reviewer": "test", "decisions": votes}
  assert cu.reviewed(subject, decision, evidence)["candidate_sha256"] == digest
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


def test_old_approval_cannot_authorize_operation_extension() -> None:
  old = cu.H / "verification/contracts"
  with pytest.raises(ValueError, match="CU_REVIEW_REQUIRED"):
    cu.reviewed(
      cu.candidate(),
      json.loads((old / "cu_t002_signoff.v2.json").read_bytes()),
      (old / "cu_t002_evidence.v2.json").read_bytes(),
    )
