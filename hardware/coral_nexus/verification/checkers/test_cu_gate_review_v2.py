"""Detached, synthetic W7 review vectors. No real authority, D target, runner or measurements."""

from __future__ import annotations

import hashlib
import json
import subprocess
from fractions import Fraction
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

import pytest

from hardware.coral_nexus.verification.checkers import cu_gate_review_v2 as review
from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError
from hardware.coral_nexus.verification.contracts import cu_perf_observation_v2 as obs

_OWNER = "measurement_owner"
_REVIEWER = "integration_reviewer"


def _encode(value: object) -> bytes:
  return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def _sha(data: bytes) -> str:
  return hashlib.sha256(data).hexdigest()


def _openssl(*args: str, data: bytes | None = None) -> bytes:
  return subprocess.run(
    ["/usr/bin/openssl", *args],
    env={"OPENSSL_CONF": "/dev/null"},
    input=data,
    stdout=subprocess.PIPE,
    check=True,
  ).stdout


def _stamp(
  authority: dict[str, Any], role: str, *, decided_at: int = 5, test_key: bytes | None = None
) -> dict[str, Any]:
  # Generate a fresh key per person, in memory only. The CLI reads keys from a pipe;
  # the only seekable input is the public statement signed by this test vector.
  key = test_key or _openssl("genpkey", "-algorithm", "ED25519")
  public = _openssl("pkey", "-pubout", "-outform", "DER", data=key)
  assert public[:-32] == bytes.fromhex("302a300506032b6570032100")
  identity = _sha(f"test-only/{role}".encode())[:32]
  claim = {
    "schema": "cn_cu_approval/v2",
    "role": role,
    "identity": identity,
    "subject_sha256": authority["subject_sha256"],
    "registration_sha256": authority["registration_sha256"],
    "decided_at": decided_at,
  }
  with TemporaryDirectory() as tmp:
    message = Path(tmp) / "statement"
    message.write_bytes(_encode(claim))
    signature = _openssl(
      "pkeyutl", "-sign", "-rawin", "-inkey", "/dev/stdin", "-in", str(message), data=key
    )
  return {
    "identity": identity,
    "public_key": public[-32:].hex(),
    "decided_at": decided_at,
    "signature": signature.hex(),
  }


def _constraints() -> dict[str, list[int]]:
  return {
    "minimum_throughput_gain": [1, 13],
    "minimum_effective_mac_utilization": [2, 7],
    "maximum_short_tail_regression": [3, 11],
  }


def signed_index(
  root: Path, monkeypatch: pytest.MonkeyPatch, overrides: dict[str, bytes] | None = None
) -> tuple[dict[str, Any], dict[str, Any]]:
  """Build an ephemeral test-only registration. Never install a key or issue a launch."""
  (root / "review").mkdir(parents=True, exist_ok=True)

  def put(name: str, data: bytes) -> dict[str, str]:
    path = f"review/{name}"
    (root / path).write_bytes(data)
    return {"path": path, "sha256": _sha(data)}

  basis = {
    "schema": "cn_cu_external_basis/v2",
    "kind": "independent_budget",
    "issuer": _sha(b"test-only/external")[:32],
    "issued_at": 1,
    "source": put("source.txt", b"Synthetic independent fixture budget: " + _encode(_constraints())),
    "constraints": _constraints(),
  }
  blobs = {name: _encode({"test_only": name}) for name in obs.load()["registration"]["artifacts"]}
  blobs.update(
    external_basis=_encode(basis),
    threshold_file=_encode(_constraints()),
    requirements=b"# Synthetic test requirements\n",
  )
  if overrides:
    blobs.update(overrides)
  artifacts = {name: put(name, data) for name, data in blobs.items()}
  registration = {
    "schema": "cn_cu_prereg/v2",
    "contract_sha256": obs.CONTRACT_SHA256,
    "artifacts": artifacts,
  }
  subject = {
    "schema": "cn_cu_measurement_subject/v2",
    "contract_sha256": obs.CONTRACT_SHA256,
    "artifacts": {name: ref["sha256"] for name, ref in artifacts.items()},
  }
  index: dict[str, Any] = {
    "schema": "cn_cu_gates_inputs/v2",
    "registration": put("registration.json", _encode(registration)),
    "batch": _sha(b"test-only/batch")[:32],
    "launch_nonce": _sha(b"test-only/nonce")[:32],
    "enrollment": {"path": "enrollment.json", "sha256": _sha(b"no enrollment")},
    "samples": [],
    "functional": {},
  }
  authority: dict[str, Any] = {
    "schema": "cn_cu_authority/v2",
    "subject_sha256": _sha(_encode(subject)),
    "registration_sha256": index["registration"]["sha256"],
    "basis_sha256": artifacts["external_basis"]["sha256"],
    "basis_at": 2,
    "d_authorization_sha256": artifacts["d_authorization"]["sha256"],
    "d_authorized_at": 3,
    "approved_at": 6,
    "batch": index["batch"],
    "launch_nonce": index["launch_nonce"],
    "launch_at": 7,
    "enrollment_sha256": index["enrollment"]["sha256"],
    "evidence_sha256": _sha(_encode(index)),
    "closed_at": 8,
  }
  authority["decisions"] = {role: _stamp(authority, role) for role in (_OWNER, _REVIEWER)}
  monkeypatch.setattr(review, "_authority", lambda root: authority)
  return index, authority


def test_detached_review_authenticates_only_the_registered_plan(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  index, authority = signed_index(tmp_path, monkeypatch)
  result = review.authenticate(tmp_path, index)
  assert result.subject_sha256 == authority["subject_sha256"]
  assert result.registration_sha256 == _sha((tmp_path / index["registration"]["path"]).read_bytes())
  assert result.thresholds == {name: Fraction(*pair) for name, pair in _constraints().items()}
  assert result.artifact_hashes == {
    name: _sha(path.read_bytes()) for name, path in result.artifacts.items()
  }
  assert result.enrollment_sha256 == index["enrollment"]["sha256"]
  assert result.evidence_sha256 == _sha(_encode(index))
  assert (result.approved_at, result.launch_at, result.batch, result.launch_nonce) == (
    6,
    7,
    index["batch"],
    index["launch_nonce"],
  )


def test_replacing_both_bounds_after_subject_check_cannot_change_approval(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  index, _ = signed_index(tmp_path, monkeypatch)
  subject = obs.subject_sha256

  def replace_after_hash(hashes: dict[str, str]) -> str:
    result = subject(hashes)
    path = tmp_path / "review/external_basis"
    basis = json.loads(path.read_bytes())
    basis["constraints"]["minimum_throughput_gain"] = [1, 97]
    path.write_bytes(_encode(basis))
    (tmp_path / "review/threshold_file").write_bytes(_encode(basis["constraints"]))
    return result

  monkeypatch.setattr(obs, "subject_sha256", replace_after_hash)
  with pytest.raises(CaptureError, match="input_error: digest mismatch: external_basis"):
    review.authenticate(tmp_path, index)


@pytest.mark.parametrize(
  ("case", "reason"),
  [
    ("digest_as_signature", "invalid Ed25519 signature"),
    ("role_swap", "invalid Ed25519 signature"),
    ("wrong_subject", "invalid Ed25519 signature"),
    ("wrong_registration", "invalid Ed25519 signature"),
    ("edited_time", "invalid Ed25519 signature"),
    ("missing_role", "review roles"),
    ("same_person", "distinct identities and keys"),
    ("same_key", "distinct identities and keys"),
    ("alternate_encoding", "Ed25519 key"),
    ("noncanonical_key", "Ed25519 key"),
    ("before_basis", "decision chronology"),
    ("before_d", "decision chronology"),
    ("postdated", "decision chronology"),
    ("launch_at_approval", "close chronology"),
    ("close_at_launch", "close chronology"),
    ("future", "close chronology"),
    ("boolean_clock", "invalid trusted time"),
  ],
)
def test_reject_before_opening_any_submitted_member(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str, reason: str
) -> None:
  index, authority = signed_index(tmp_path, monkeypatch)
  decisions = authority["decisions"]
  owner, reviewer = decisions[_OWNER], decisions[_REVIEWER]
  if case == "digest_as_signature":
    reviewer["signature"] = authority["subject_sha256"] * 2
  elif case == "role_swap":
    decisions[_OWNER], decisions[_REVIEWER] = reviewer, owner
  elif case == "wrong_subject":
    authority["subject_sha256"] = _sha(b"different subject")
  elif case == "wrong_registration":
    authority["registration_sha256"] = _sha(b"different registration")
  elif case == "edited_time":
    reviewer["decided_at"] = 4
  elif case == "missing_role":
    del decisions[_OWNER]
  elif case == "same_person":
    reviewer["identity"] = owner["identity"]
  elif case == "same_key":
    key = _openssl("genpkey", "-algorithm", "ED25519")
    authority["decisions"] = {role: _stamp(authority, role, test_key=key) for role in (_OWNER, _REVIEWER)}
  elif case == "alternate_encoding":
    reviewer["public_key"] = owner["public_key"] + "\n"
  elif case == "noncanonical_key":
    reviewer["public_key"] = "ff" * 32
  elif case == "before_basis":
    authority["basis_at"] = owner["decided_at"]
  elif case == "before_d":
    authority["d_authorized_at"] = owner["decided_at"]
  elif case == "postdated":
    decisions[_REVIEWER] = _stamp(authority, _REVIEWER, decided_at=authority["launch_at"])
  elif case == "launch_at_approval":
    authority["launch_at"] = authority["approved_at"]
  elif case == "close_at_launch":
    authority["closed_at"] = authority["launch_at"]
  elif case == "future":
    authority["closed_at"] = 1 << 62
  elif case == "boolean_clock":
    authority["basis_at"] = True

  def forbidden(root: Path, obj: object) -> Path:
    raise AssertionError("read submitted files before verifying both independent decisions")

  monkeypatch.setattr(review.files, "resolve", forbidden)
  with pytest.raises(CaptureError, match=reason) as rejected:
    review.authenticate(tmp_path, index)
  assert rejected.value.verdict == "input_error"


@pytest.mark.parametrize("pin", ["batch", "launch_nonce", "enrollment", "registration"])
def test_reject_new_attempt_or_unwitnessed_enrollment(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pin: str
) -> None:
  index, _ = signed_index(tmp_path, monkeypatch)
  if pin in ("batch", "launch_nonce"):
    index[pin] = _sha(b"another launch")[:32]
  else:
    index[pin]["sha256"] = _sha(b"different commitment")
  with pytest.raises(CaptureError, match="input_error: unwitnessed"):
    review.authenticate(tmp_path, index)


@pytest.mark.parametrize(
  ("case", "reason"),
  [
    ("d_pin", "unwitnessed basis or D"),
    ("basis_pin", "unwitnessed basis or D"),
    ("source_missing", "missing W7 approval material"),
    ("source_is_thresholds", "invalid independent basis source"),
    ("basis_as_d", "unwitnessed basis or D"),
    ("artifact_drift", "digest mismatch"),
    ("extra_artifact", "registration artifact"),
    ("subject", "differs from reviewed subject"),
    ("noncanonical", "noncanonical"),
    ("self_approval", "registration fields"),
    ("self_basis", "independent prior threshold basis"),
    ("late_basis", "independent prior threshold basis"),
    ("observed_basis", "independent prior threshold basis"),
    ("different_bounds", "disagrees"),
    ("boolean_constraints", "disagrees"),
    ("nonreduced", "positive reduced rational"),
    ("impossible", "exceeds theoretical peak"),
  ],
)
def test_two_signatures_still_require_grounded_pinned_registration(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str, reason: str
) -> None:
  index, authority = signed_index(tmp_path, monkeypatch)
  registration_path = tmp_path / index["registration"]["path"]
  registration = json.loads(registration_path.read_bytes())
  artifacts = registration["artifacts"]
  if case == "d_pin":
    authority["d_authorization_sha256"] = _sha(b"unrelated D authorization")
  elif case == "basis_pin":
    authority["basis_sha256"] = _sha(b"unrelated basis")
  elif case == "source_missing":
    (tmp_path / "review/source.txt").unlink()
  elif case == "artifact_drift":
    (tmp_path / artifacts["requirements"]["path"]).write_bytes(b"modified")
  elif case == "extra_artifact":
    index, authority = signed_index(tmp_path, monkeypatch, {"extra": b"unapproved"})
  elif case == "subject":
    authority["subject_sha256"] = _sha(b"different subject")
    authority["decisions"] = {role: _stamp(authority, role) for role in (_OWNER, _REVIEWER)}
  elif case in ("noncanonical", "self_approval"):
    if case == "self_approval":
      registration["approved"] = True
    raw = _encode(registration) + (b"\n" if case == "noncanonical" else b"")
    registration_path.write_bytes(raw)
    authority["registration_sha256"] = index["registration"]["sha256"] = _sha(raw)
    authority["decisions"] = {role: _stamp(authority, role) for role in (_OWNER, _REVIEWER)}
  elif case == "basis_as_d":
    basis_bytes = (tmp_path / artifacts["external_basis"]["path"]).read_bytes()
    index, authority = signed_index(tmp_path, monkeypatch, {"d_authorization": basis_bytes})
  else:
    basis = json.loads((tmp_path / artifacts["external_basis"]["path"]).read_bytes())
    bounds = _constraints()
    if case == "source_is_thresholds":
      basis["source"] = artifacts["threshold_file"]
    elif case == "self_basis":
      basis["issuer"] = authority["decisions"][_OWNER]["identity"]
    elif case == "late_basis":
      basis["issued_at"] = authority["launch_at"]
    elif case == "observed_basis":
      basis["kind"] = "measurements"
    elif case == "different_bounds":
      bounds["minimum_throughput_gain"] = [1, 17]
    elif case == "boolean_constraints":
      basis["constraints"]["minimum_throughput_gain"] = [True, 13]
    else:
      bounds["minimum_effective_mac_utilization"] = [2, 4] if case == "nonreduced" else [8, 7]
      basis["constraints"] = bounds
    index, authority = signed_index(
      tmp_path, monkeypatch, {"external_basis": _encode(basis), "threshold_file": _encode(bounds)}
    )
  with pytest.raises(CaptureError, match=reason) as rejected:
    review.authenticate(tmp_path, index)
  assert rejected.value.verdict == "input_error"


def test_runner_cannot_supply_the_authority(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
  submitted = tmp_path / "submission"
  with monkeypatch.context() as patch:
    index, authority = signed_index(submitted, patch)
  path = submitted / "authority.json"
  path.write_bytes(_encode(authority))
  monkeypatch.setattr(review, "_AUTHORITY", path)
  with pytest.raises(CaptureError, match="input_error: authority inside submitted tree"):
    review.authenticate(submitted, index)
  link = tmp_path / "authority-link"
  link.symlink_to(path)
  monkeypatch.setattr(review, "_AUTHORITY", link)
  with pytest.raises(CaptureError, match="input_error: insecure W7 authority"):
    review.authenticate(submitted, index)
