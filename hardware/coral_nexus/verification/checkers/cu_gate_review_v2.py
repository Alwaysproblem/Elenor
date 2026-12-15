"""T042: verify the independently witnessed W7 registration, never issue one.

The verifier's root pins one approval, launch and close. The external authority, not the
runner, assigns people and keys, witnesses the independent basis and D authorization,
provides the trusted UTC times (Unix seconds) and enforces single-use launch identities.
Enrollment and the closed index are checked by the grader before raw replay.
"""

from __future__ import annotations

import hashlib
import stat
import subprocess
import time
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from hardware.coral_nexus.verification.checkers import cu_gate_files_v2 as files
from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError
from hardware.coral_nexus.verification.contracts import cu_perf_observation_v2 as obs
from hardware.coral_nexus.verification.contracts.cu_perf_observation_v1 import ObservationError
from pipeline_validator.package import PackageError, parse_strict
from pipeline_validator.package.binding_ir import canonical

_AUTHORITY = Path("/etc/coral-nexus/w7/authority-v2.json")
_AUTHORITY_FIELDS = {
  "schema",
  "subject_sha256",
  "registration_sha256",
  "basis_sha256",
  "basis_at",
  "d_authorization_sha256",
  "d_authorized_at",
  "decisions",
  "approved_at",
  "batch",
  "launch_nonce",
  "launch_at",
  "enrollment_sha256",
  "evidence_sha256",
  "closed_at",
}


@dataclass(frozen=True, slots=True)
class Approval:
  subject_sha256: str
  registration_sha256: str
  approved_at: int
  batch: str
  launch_nonce: str
  launch_at: int
  enrollment_sha256: str
  evidence_sha256: str
  artifacts: dict[str, Path]
  artifact_hashes: dict[str, str]
  thresholds: dict[str, Fraction]


def _authority(root: Path) -> dict[str, Any]:
  # Check from / downwards. Every name, including the final regular file, must be
  # controlled by root. No link to a submitted tree or runner-selectable trust store.
  try:
    if _AUTHORITY.is_relative_to(root.resolve()):
      raise CaptureError("input_error", "authority inside submitted tree")
    for path in (*reversed(_AUTHORITY.parents), _AUTHORITY):
      info = path.lstat()
      if path == _AUTHORITY:
        correct_type = stat.S_ISREG(info.st_mode) and info.st_nlink == 1
      else:
        correct_type = stat.S_ISDIR(info.st_mode)
      if not correct_type or info.st_uid != 0 or info.st_mode & 0o022:
        raise CaptureError("input_error", "insecure W7 authority provenance")
  except (OSError, RuntimeError) as exc:
    raise CaptureError("input_error", "missing or inaccessible W7 authority") from exc
  return files.json_object(_AUTHORITY)


def _time(record: dict[str, Any], name: str) -> int:
  value = record[name]
  if type(value) is not int or value <= 0:
    raise CaptureError("input_error", f"invalid trusted time: {name}")
  return value


def _verify(key: bytes, signature: bytes, message: bytes, role: str) -> None:
  # RFC 8410 SubjectPublicKeyInfo: id-Ed25519, absent parameters, one 32-byte key.
  # Do not let OpenSSL accept another algorithm or a second textual encoding of a key.
  spki = bytes.fromhex("302a300506032b6570032100") + key
  try:
    # Ed25519 one-shot verification needs a seekable input of known length.
    with TemporaryDirectory(dir="/tmp") as directory:
      tmp = Path(directory)
      (tmp / "key.der").write_bytes(spki)
      (tmp / "signature").write_bytes(signature)
      (tmp / "message").write_bytes(message)
      result = subprocess.run(
        [
          "/usr/bin/openssl",
          "pkeyutl",
          "-verify",
          "-rawin",
          "-pubin",
          "-keyform",
          "DER",
          "-inkey",
          "key.der",
          "-sigfile",
          "signature",
          "-in",
          "message",
        ],
        cwd=tmp,
        env={"OPENSSL_CONF": "/dev/null"},
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
      )
  except OSError as exc:
    raise CaptureError("input_error", "W7 signature verification unavailable") from exc
  if result.returncode != 0:
    raise CaptureError("input_error", f"invalid Ed25519 signature: {role}")


def _decisions(authority: dict[str, Any], roles: list[str]) -> set[str]:
  decisions = files.fields(authority["decisions"], set(roles), "review roles")
  witnessed = max(_time(authority, "basis_at"), _time(authority, "d_authorized_at"))
  approved = _time(authority, "approved_at")
  if not approved < _time(authority, "launch_at") < _time(authority, "closed_at") <= time.time():
    raise CaptureError("input_error", "invalid approval, launch or close chronology")
  people: set[str] = set()
  keys: set[bytes] = set()
  for role in roles:
    stamp = files.fields(decisions[role], {"identity", "public_key", "decided_at", "signature"}, role)
    identity = files.hex_id(stamp["identity"], f"{role} identity", 32)
    key = bytes.fromhex(files.hex_id(stamp["public_key"], f"{role} Ed25519 key"))
    # RFC 8032 compressed y plus one sign bit. Exclude noncanonical field
    # representatives and the degenerate y = 0, +/-1 encodings before verification.
    y = int.from_bytes(key, "little") & ((1 << 255) - 1)
    if not 1 < y < (1 << 255) - 20:
      raise CaptureError("input_error", f"invalid {role} Ed25519 key")
    signature = bytes.fromhex(files.hex_id(stamp["signature"], f"{role} signature", 128))
    decided = _time(stamp, "decided_at")
    if identity in people or key in keys:
      raise CaptureError("input_error", "independent reviewers require distinct identities and keys")
    if not witnessed < decided <= approved:
      raise CaptureError("input_error", f"invalid decision chronology: {role}")
    people.add(identity)
    keys.add(key)
    message = canonical(
      {
        "schema": "cn_cu_approval/v2",
        "role": role,
        "identity": identity,
        "subject_sha256": authority["subject_sha256"],
        "registration_sha256": authority["registration_sha256"],
        "decided_at": decided,
      }
    )
    _verify(key, signature, message, role)
  return people


def _pinned_text(path: Path, pin: str) -> str:
  """Never authenticate one read of a policy file and interpret a later read."""
  try:
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != pin:
      raise CaptureError("input_error", f"digest mismatch: {path.name}")
    return raw.decode("utf-8")
  except (OSError, UnicodeError) as exc:
    raise CaptureError("input_error", f"unreadable review document: {path.name}") from exc


def _document(path: Path, pin: str) -> object:
  text = _pinned_text(path, pin)
  try:
    return parse_strict(text)
  except (PackageError, ValueError, RecursionError) as exc:
    raise CaptureError("input_error", f"invalid JSON: {path.name}") from exc


def _basis(
  root: Path,
  authority: dict[str, Any],
  reviewers: set[str],
  artifacts: dict[str, Path],
  threshold_sha256: str,
  rules: dict[str, Any],
) -> dict[str, Fraction]:
  record = files.fields(
    _document(artifacts["external_basis"], authority["basis_sha256"]),
    {"schema", "kind", "issuer", "issued_at", "source", "constraints"},
    "external basis",
  )
  if (
    record["schema"] != "cn_cu_external_basis/v2"
    or record["kind"] not in ("external_requirement", "independent_budget")
    or files.hex_id(record["issuer"], "basis issuer", 32) in reviewers
    or _time(record, "issued_at") > authority["basis_at"]
  ):
    raise CaptureError("input_error", "missing independent prior threshold basis")
  # The external witness attests the origin and meaning of the cited document.
  # Require its actual bytes, not just a citation or another copy of the bounds.
  source = files.fields(record["source"], {"path", "sha256"}, "basis source")
  text = _pinned_text(files.resolve(root, source["path"]), files.hex_id(source["sha256"], "basis source"))
  thresholds = files.fields(
    _document(artifacts["threshold_file"], threshold_sha256), set(rules["threshold_fields"]), "threshold"
  )
  if not text.strip() or source["sha256"] == threshold_sha256:
    raise CaptureError("input_error", "invalid independent basis source")
  # Python equality alone would accept booleans or floats in place of integer components.
  if files.digest(record["constraints"]) != files.digest(thresholds):
    raise CaptureError("input_error", "external basis disagrees with threshold file")
  return {name: obs.threshold(name, value) for name, value in thresholds.items()}


def _review(root: Path, index: dict[str, Any], authority: dict[str, Any]) -> Approval:
  files.fields(authority, _AUTHORITY_FIELDS, "authority")
  if authority["schema"] != "cn_cu_authority/v2":
    raise CaptureError("input_error", "invalid W7 authority schema")
  for name in sorted(_AUTHORITY_FIELDS):
    if name.endswith("_sha256"):
      files.hex_id(authority[name], name)
  contract = obs.load()
  rules = contract["registration"]
  reviewers = _decisions(authority, rules["roles"])
  files.fields(
    index,
    {"schema", "registration", "batch", "launch_nonce", "enrollment", "samples", "functional"},
    "index",
  )
  if (
    index["schema"] != contract["evidence"]["index_schema"]
    or not isinstance(index["samples"], list)
    or not isinstance(index["functional"], dict)
  ):
    raise CaptureError("input_error", "invalid W7 evidence schema")
  batch = files.hex_id(authority["batch"], "batch", 32)
  nonce = files.hex_id(authority["launch_nonce"], "launch nonce", 32)
  if batch == nonce or index["batch"] != batch or index["launch_nonce"] != nonce:
    raise CaptureError("input_error", "unwitnessed batch or launch nonce")
  for name in ("registration", "enrollment"):
    token = files.fields(index[name], {"path", "sha256"}, name)
    if token["sha256"] != authority[f"{name}_sha256"]:
      raise CaptureError("input_error", f"unwitnessed {name}")
  registration = files.fields(
    _document(files.resolve(root, index["registration"]["path"]), authority["registration_sha256"]),
    {"schema", "contract_sha256", "artifacts"},
    "registration",
  )
  if (
    registration["schema"] != rules["schema"]
    or registration["contract_sha256"] != obs.CONTRACT_SHA256
    or files.digest(registration) != authority["registration_sha256"]
  ):
    raise CaptureError("input_error", "invalid or noncanonical W7 registration")
  refs = files.fields(registration["artifacts"], set(rules["artifacts"]), "registration artifact")
  artifacts: dict[str, Path] = {}
  for name, token in refs.items():
    if name in ("external_basis", "threshold_file"):
      # _basis verifies the very bytes it parses; all other artifacts are opaque here.
      files.fields(token, {"path", "sha256"}, name)
      artifacts[name] = files.resolve(root, token["path"])
    else:
      artifacts[name] = files.ref(root, token)
  hashes = {name: token["sha256"] for name, token in refs.items()}
  subject = obs.subject_sha256(hashes)
  if subject != authority["subject_sha256"]:
    raise CaptureError("input_error", "registration differs from reviewed subject")
  if (
    hashes["external_basis"] != authority["basis_sha256"]
    or hashes["d_authorization"] != authority["d_authorization_sha256"]
    or hashes["external_basis"] == hashes["d_authorization"]
  ):
    raise CaptureError("input_error", "unwitnessed basis or D authorization")
  return Approval(
    subject_sha256=subject,
    registration_sha256=authority["registration_sha256"],
    approved_at=authority["approved_at"],
    batch=batch,
    launch_nonce=nonce,
    launch_at=authority["launch_at"],
    enrollment_sha256=authority["enrollment_sha256"],
    evidence_sha256=authority["evidence_sha256"],
    artifacts=artifacts,
    artifact_hashes=hashes,
    thresholds=_basis(root, authority, reviewers, artifacts, hashes["threshold_file"], rules),
  )


def authenticate(root: Path, index: dict[str, Any]) -> Approval:
  """Authenticate the review before looking at any enrollment member or measurement."""
  try:
    return _review(root, index, _authority(root))
  except CaptureError as exc:
    if exc.verdict != "INCOMPLETE":
      raise
    # Missing approval material is invalid registration, not an absent measurement.
    raise CaptureError("input_error", f"missing W7 approval material: {exc}") from exc
  except ObservationError as exc:
    raise CaptureError("input_error", exc.detail) from exc
