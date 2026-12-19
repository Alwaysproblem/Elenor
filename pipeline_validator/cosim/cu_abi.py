"""CN CU capability/setup negotiation transport (T002, cn_cu.h receiver v1).

Python side of the separately negotiated `bp_cu_*` extension over the v2 C ABI
session: builds the versioned PROGRAM capability/setup envelope, derives every
digest from independent repo artifacts, binds the trusted Loader-side
commitments and drives the real receiver in `libcn_cosim_cu_c2.so`.

Trust model (protocol/cu_setup_v1.json): the envelope is an untrusted stream.
Identity comes from the `bp_begin`-counted trusted setup table; the target and
setup-policy digests come from the separately bound commitment table
(`bp_cu_bind_commits`), which the receiver re-hashes and pins to counted
setups. Nothing in this module ever treats an envelope field as its own
authority, and staging grants no execution: the pending "uce" class is built
only to prove the receiver rejects it.
"""

from __future__ import annotations

import ctypes
import hashlib
import json
import os
import struct
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .abi import CnAbi, CnAbiError, CnProgramSetup

REPO = Path(__file__).resolve().parents[2]
H = REPO / "hardware/coral_nexus"
PROTOCOL_YAML = H / "protocol/cn_protocol_v1.yaml"
LAYOUT_JSON = H / "protocol/generated/cn_layout.json"
CONTRACT_JSON = H / "protocol/cu_setup_v1.json"
CAPS_JSON_C2 = H / "sim/cabi/cu_provider_caps_c2.json"

CN_CU_ABI_VERSION = 1
CN_CU_CAPABILITY = 0x31554343  # "CCU1"
CN_CU_MAGIC = b"CNCU"
CN_CU_ENVELOPE_HEADER_BYTES = 304
CN_CU_ENVELOPE_MAX_BYTES = 8192
CN_CU_MAX_ENVELOPES = 8
CN_CU_MAX_COMMITMENTS = 8
CN_CU_TARGET_NAME_BYTES = 48

CN_CU_CLASS_CAPABILITY_SETUP = 1
CN_CU_CLASS_UCE_EXECUTE = 2  # pending: receiver v1 must reject (fail closed)
CN_CU_CLASS_SUPPORTED_MASK = 0x2  # bit b accepts class code b

V4_ABI_VERSION = 4
V4_TABLE_MIN_BYTES = 36 * 8
V4_TABLE_MAX_BYTES = 1501 * 8
V4_POLICY_MAX_BYTES = CN_CU_ENVELOPE_MAX_BYTES - CN_CU_ENVELOPE_HEADER_BYTES
V4_CONTRACT_SHA256 = "d71baecb827447795e8525426827696927496aad922d6cfcea15236a4de61e1e"

V4_REJECT_NAMES = {
  0: "NONE",
  1: "wrong_abi_version_or_struct_size",
  2: "library_caps_or_receipt_mismatch",
  3: "wrong_target_contract_or_predecessor_digest",
  4: "uncounted_or_duplicate_slot_identity",
  5: "placement_or_text_sha256_mismatch",
  6: "partial_out_of_order_or_single_slot_corrupt_upload",
  7: "policy_body_exceeds_7888_bytes",
  8: "table_exceeds_12008_bytes_or_1501_words_or_count_cap",
  9: "text_exceeds_4096_slot_bytes",
  10: "truncated_or_trailing_table_bytes",
  11: "mixed_v1_v2_v3_v4_policy_or_table",
  12: "nonzero_preload_fields_on_vrf_chain",
  13: "matrix_rows_or_last_use_when_task_pairs_zero",
  14: "invalid_first_group_or_source_lock_reference",
  15: "invalid_last_use_phase_or_incomplete_wait_mask",
  16: "invalid_mode_family_step_or_disabled_mode",
  17: "view_outside_frame_or_overlaps_stack",
  18: "misaligned_or_out_of_text_pc_range",
  19: "overlapping_n1_parent_pc_windows",
  20: "unknown_duplicate_or_cyclic_event",
  21: "unwired_capability",
}
V4_REJECT_CODES = {name: code for code, name in V4_REJECT_NAMES.items()}

CLASS_NAMES = {1: "cu_capability_setup", 2: "uce"}
CLASS_CODES = {name: code for code, name in CLASS_NAMES.items()}

CN_OK = 0
CN_ERR_ARGS = 1
CN_ERR_STATE = 2
CN_ERR_RANGE = 3
CN_ERR_ABI = 4

REJECT_NAMES = {
  0: "NONE",
  1: "ARGS",
  2: "STATE",
  3: "TRUNCATED",
  4: "MAGIC",
  5: "VERSION",
  6: "FLAGS",
  7: "CLASS_UNSUPPORTED",
  8: "CLASS_EXECUTE_PENDING",
  9: "IDENTITY",
  10: "SLOT",
  11: "GENERATION",
  12: "PLACEMENT",
  13: "LIBRARY_DIGEST",
  14: "PROVIDER_CAPS_DIGEST",
  15: "BODY_DIGEST",
  16: "DUPLICATE",
  17: "COMMIT_TARGET_DIGEST",
  18: "COMMIT_POLICY_DIGEST",
  19: "COMMIT_UNBOUND",
  20: "TARGET_UNBOUND",
  21: "POLICY_MISMATCH",
  22: "TRANSPORT_ONLY",
}
REJECT_CODES = {name: code for code, name in REJECT_NAMES.items()}


class CnCuError(CnAbiError):
  """Transport/receiver failure; `reason` is the contract's reject name."""


def decode_identity129(hbuf) -> str:
  """Decode the 128-hex CU identity exactly as the C ABI writes it: 128 ASCII
  hex chars followed by a NUL terminator at byte 128. The trailing NUL is
  validated, never decoded (a 129-char identity would never equal the 128-hex
  expectation and every positive query would fail)."""
  if hbuf is None:
    raise CnCuError("CU_HASH_MISSING")
  if hbuf[128] != 0:
    raise CnCuError("CU_HASH_UNTERMINATED")
  identity = bytes(hbuf[:128]).decode("ascii")
  if len(identity) != 128 or any(c not in "0123456789abcdef" for c in identity):
    raise CnCuError("CU_HASH_MALFORMED", identity[:32])
  return identity


def canonical_bytes(obj: Any) -> bytes:
  """The one canonicalization rule (authority: protocol/cu_target_v1.yaml;
  byte-identical to pipeline_validator/package/binding_ir.py canonical)."""
  return json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def sha256_hex(data: bytes) -> str:
  return hashlib.sha256(data).hexdigest()


def load_contract(path: Path = CONTRACT_JSON) -> dict[str, Any]:
  return json.loads(path.read_text())


def expected_library_identity(
  protocol_path: Path = PROTOCOL_YAML, layout_path: Path = LAYOUT_JSON
) -> bytes:
  """64 raw bytes: sha256(cn_protocol_v1.yaml) ++ sha256(cn_layout.json).

  Independently derived from the repo artifacts — never read back from the
  library and then reused as the expectation."""
  return (
    hashlib.sha256(protocol_path.read_bytes()).digest() + hashlib.sha256(layout_path.read_bytes()).digest()
  )


def expected_provider_caps_digest(path: Path = CAPS_JSON_C2) -> bytes:
  """sha256 of the canonical form of the provider caps JSON (repo artifact)."""
  return hashlib.sha256(canonical_bytes(json.loads(path.read_text()))).digest()


def expected_provider_caps(
  instances: int = 1, *, target_caps: dict[str, Any] | None = None, path: Path = CAPS_JSON_C2
) -> tuple[dict[str, Any], bytes]:
  """Validate the repo provider-caps template and update physical_instance_count for N."""
  if type(instances) is not int or not 1 <= instances <= 4:
    raise CnCuError("CU_CAPS_DIGEST_MISMATCH", f"invalid physical_instance_count={instances!r}")
  template = json.loads(path.read_text())
  if (
    not isinstance(template, dict)
    or template.get("cu_execute_grant") != 0
    or template.get("tile_count") != 1
    or template.get("context_count") != 2
    or template.get("physical_instance_count") != 1
    or template.get("supported_entry_classes") != ["cu_capability_setup"]
    or template.get("session_abi_version") != 2
    or template.get("cu_transport_version") != CN_CU_ABI_VERSION
  ):
    raise CnCuError("CU_CAPS_DIGEST_MISMATCH", "invalid provider caps template")
  if target_caps is not None:
    for key in ("tile_count", "context_count", "numeric_profile_id"):
      if template.get(key) != target_caps.get(key):
        raise CnCuError("CU_CAPS_DIGEST_MISMATCH", f"provider caps template differs from target on {key}")
  caps = {**template, "physical_instance_count": instances}
  return caps, hashlib.sha256(canonical_bytes(caps)).digest()


def r5_target_pins(target: dict[str, Any]) -> tuple[bytes, bytes, bytes]:
  """Verify the R5 contract, R4 predecessor seal, and canonical target config.

  Returns ``(target_caps_sha256, contract_sha256, predecessor_sha256)`` as raw 32-byte digests.
  """
  import yaml

  from ..package.binding_ir import canonical, parse_strict

  policy = H / "protocol/cu_program_policy_v3.yaml"
  projection = H / "protocol/cu_exec_v3.json"
  contracts = {p.relative_to(REPO).as_posix(): sha256_hex(p.read_bytes()) for p in (policy, projection)}
  joint = hashlib.sha256(canonical(contracts)).digest()
  if joint.hex() != "dcba5938ff5a0f05cd9a0cda09dc98b4c4844323c1d45a4b669294c0591dce64":
    raise CnCuError("R5_CONTRACT")
  spec = parse_strict(projection.read_text())
  if not isinstance(spec, dict) or spec.get("schema") != "cn_cu_exec/v3":
    raise CnCuError("R5_CONTRACT")
  name = target.get("name") if isinstance(target, dict) else None
  if not isinstance(name, str) or name not in spec["targets"]["supported"]:
    raise CnCuError("R5_TARGET")
  expected = spec["targets"]["supported"][name]
  predecessor = (H / "protocol/CU_PROTOCOL_FREEZE.v4.json").read_bytes()
  if sha256_hex(predecessor) != spec["predecessor"]["t002_r4_seal_sha256"]:
    raise CnCuError("R5_PREDECESSOR")
  config = (REPO / expected["config"]).read_bytes()
  caps = target.get("capabilities")
  if (
    sha256_hex(config) != json.loads(predecessor)["candidate"]["members"][expected["config"]]
    or canonical(target) != canonical(yaml.safe_load(config))
    or not isinstance(caps, dict)
    or sha256_hex(canonical(caps)) != expected["capabilities_sha256"]
    or caps.get("rvv_service_variant") != "original"
    or caps.get("physical_instance_count") != expected["physical_instance_count"]
  ):
    raise CnCuError("R5_TARGET")
  return bytes.fromhex(expected["capabilities_sha256"]), joint, hashlib.sha256(predecessor).digest()


def v4_target_pins(target: dict[str, Any]) -> tuple[bytes, bytes, bytes]:
  """Verify the R6 V4 seal, joint contract, R5 predecessor seal, and canonical target config.

  Returns ``(target_caps_sha256, contract_sha256, predecessor_sha256)`` as raw 32-byte digests.
  """
  import yaml

  from ..package.binding_ir import PackageError, canonical, parse_strict
  from ..package.cu_policy_contract import R5_SEAL_SHA256, require_v4_interface

  try:
    require_v4_interface()
  except (PackageError, OSError, ValueError) as exc:
    raise CnCuError("V4_SEAL", str(exc)) from exc

  policy = H / "protocol/cu_program_policy_v4.yaml"
  projection = H / "protocol/cu_exec_v4.json"
  control = H / "protocol/cu_v4_control_and_probe.yaml"
  contracts = {
    p.relative_to(REPO).as_posix(): sha256_hex(p.read_bytes()) for p in (policy, projection, control)
  }
  joint = hashlib.sha256(canonical(contracts)).digest()
  if joint.hex() != V4_CONTRACT_SHA256:
    raise CnCuError("V4_CONTRACT", f"joint digest {joint.hex()} != {V4_CONTRACT_SHA256}")
  spec = parse_strict(projection.read_text())
  if (
    not isinstance(spec, dict)
    or spec.get("schema") != "cn_cu_exec/v4"
    or spec.get("review_revision") != 6
  ):
    raise CnCuError("V4_CONTRACT", "invalid cu_exec_v4.json schema or revision")
  name = target.get("name") if isinstance(target, dict) else None
  if not isinstance(name, str) or name not in spec["targets"]["supported"]:
    raise CnCuError("V4_TARGET", str(name))
  expected = spec["targets"]["supported"][name]
  predecessor = (H / "protocol/CU_PROTOCOL_FREEZE.v5.json").read_bytes()
  pred_hex = sha256_hex(predecessor)
  if pred_hex != spec["predecessor"]["t002_r5_seal_sha256"] or pred_hex != R5_SEAL_SHA256:
    raise CnCuError("V4_PREDECESSOR", "R5 predecessor seal mismatch")
  v6_seal = json.loads((H / "protocol/CU_PROTOCOL_FREEZE.v6.json").read_bytes())
  config = (REPO / expected["config"]).read_bytes()
  caps = target.get("capabilities")
  if (
    sha256_hex(config) != v6_seal["candidate"]["members"].get(expected["config"])
    or canonical(target) != canonical(yaml.safe_load(config))
    or not isinstance(caps, dict)
    or sha256_hex(canonical(caps)) != expected["capabilities_sha256"]
    or caps.get("rvv_service_variant") != "original"
    or caps.get("physical_instance_count") != expected["physical_instance_count"]
  ):
    raise CnCuError("V4_TARGET", f"target {name} disagrees with canonical R6 config")
  return bytes.fromhex(expected["capabilities_sha256"]), joint, hashlib.sha256(predecessor).digest()


# ---------------------------------------------------------------------------
# ctypes mirrors of cn_cu.h (single source: the header's field order)
# ---------------------------------------------------------------------------

_bytes32 = ctypes.c_uint8 * 32


class CnCuCaps(ctypes.Structure):
  _fields_ = [
    ("abi_version", ctypes.c_uint32),
    ("capability", ctypes.c_uint32),
    ("session_abi_version", ctypes.c_uint32),
    ("vme_ext_version", ctypes.c_uint32),
    ("cu_transport_version", ctypes.c_uint32),
    ("cu_execute_grant", ctypes.c_uint32),
    ("tile_count", ctypes.c_uint32),
    ("context_count", ctypes.c_uint32),
    ("physical_instance_count", ctypes.c_uint32),
    ("supported_entry_class_mask", ctypes.c_uint32),
    ("max_envelopes", ctypes.c_uint32),
    ("envelope_max_bytes", ctypes.c_uint32),
    ("reserved0", ctypes.c_uint32),
    ("numeric_profile_id", ctypes.c_char * 32),
    ("provider_caps_sha256", _bytes32),
    ("contract_sha256", _bytes32),
  ]


class CnCuEnvelopeC(ctypes.Structure):
  _fields_ = [
    ("abi_version", ctypes.c_uint32),
    ("reserved0", ctypes.c_uint32),
    ("bytes", ctypes.POINTER(ctypes.c_uint8)),
    ("byte_len", ctypes.c_uint32),
  ]


class CnCuTrustedCommitC(ctypes.Structure):
  _fields_ = [
    ("abi_version", ctypes.c_uint32),
    ("reserved0", ctypes.c_uint32),
    ("program_id", ctypes.c_uint64),
    ("program_version", ctypes.c_uint64),
    ("package_hash", _bytes32),
    ("program_epoch", ctypes.c_uint64),
    ("slot_address", ctypes.c_uint64),
    ("target_name", ctypes.c_char * CN_CU_TARGET_NAME_BYTES),
    ("target_capabilities_json", ctypes.POINTER(ctypes.c_uint8)),
    ("target_capabilities_bytes", ctypes.c_uint32),
    ("reserved1", ctypes.c_uint32),
    ("target_caps_sha256", _bytes32),
    ("policy_json", ctypes.POINTER(ctypes.c_uint8)),
    ("policy_bytes", ctypes.c_uint32),
    ("reserved2", ctypes.c_uint32),
    ("policy_sha256", _bytes32),
  ]


class CnCuCommittedC(ctypes.Structure):
  _fields_ = [
    ("program_id", ctypes.c_uint64),
    ("program_version", ctypes.c_uint64),
    ("program_epoch", ctypes.c_uint64),
    ("slot_address", ctypes.c_uint64),
    ("v2_setup_index", ctypes.c_uint32),
    ("entry_class", ctypes.c_uint32),
    ("execution_granted", ctypes.c_uint32),
    ("slot_identity_match", ctypes.c_uint32),
    ("slot_resident", ctypes.c_uint32),
    ("slot_ready", ctypes.c_uint32),
    ("envelope_active", ctypes.c_uint32),
    ("reserved0", ctypes.c_uint32),
    ("package_hash", _bytes32),
    ("target_caps_sha256", _bytes32),
    ("policy_sha256", _bytes32),
    ("provider_caps_sha256", _bytes32),
  ]


class CnCuBoundCommitC(ctypes.Structure):
  _fields_ = [
    ("program_id", ctypes.c_uint64),
    ("program_version", ctypes.c_uint64),
    ("program_epoch", ctypes.c_uint64),
    ("slot_address", ctypes.c_uint64),
    ("v2_setup_index", ctypes.c_uint32),
    ("reserved0", ctypes.c_uint32),
    ("target_name", ctypes.c_char * CN_CU_TARGET_NAME_BYTES),
    ("target_caps_sha256", _bytes32),
    ("policy_sha256", _bytes32),
  ]


class CnCuStatusC(ctypes.Structure):
  _fields_ = [
    ("abi_version", ctypes.c_uint32),
    ("capability", ctypes.c_uint32),
    ("envelope_committed", ctypes.c_uint32),
    ("envelope_active", ctypes.c_uint32),
    ("v2_setup_handshaken", ctypes.c_uint32),
    ("v2_setup_total", ctypes.c_uint32),
    ("execute_grant_supported", ctypes.c_uint32),
    ("commitments_bound", ctypes.c_uint32),
    ("transport_only_armed", ctypes.c_uint32),
    ("attach_calls", ctypes.c_uint32),
    ("reject_count", ctypes.c_uint32),
    ("last_reject_reason", ctypes.c_uint32),
    ("committed", CnCuCommittedC * CN_CU_MAX_ENVELOPES),
    ("commitments", CnCuBoundCommitC * CN_CU_MAX_COMMITMENTS),
  ]


# ---------------------------------------------------------------------------
# Envelope construction (sender side)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CuSetupIdentity:
  """The full trusted-setup identity an envelope must match."""

  program_id: int
  program_version: int
  package_hash: bytes
  program_epoch: int  # generation
  slot_address: int
  text_base: int
  text_bytes: int
  text_sha256: bytes
  entry_pc: int

  def __post_init__(self) -> None:
    for name in ("package_hash", "text_sha256"):
      if type(getattr(self, name)) is not bytes or len(getattr(self, name)) != 32:
        raise CnCuError("IDENTITY_FIELD", f"{name} must be 32 bytes")
    for value in (
      self.program_id,
      self.program_version,
      self.program_epoch,
      self.slot_address,
      self.text_base,
      self.text_bytes,
      self.entry_pc,
    ):
      if type(value) is not int or not 0 <= value < 1 << 64:
        raise CnCuError("IDENTITY_FIELD", "value does not fit the unsigned 64-bit carrier")

  @classmethod
  def from_trusted_setup(cls, s: CnProgramSetup) -> CuSetupIdentity:
    return cls(
      program_id=int(s.program_id),
      program_version=int(s.version),
      package_hash=bytes(s.package_hash),
      program_epoch=int(s.program_epoch),
      slot_address=int(s.slot_address),
      text_base=int(s.text_base),
      text_bytes=int(s.text_bytes),
      text_sha256=bytes(s.text_sha256),
      entry_pc=int(s.entry_pc),
    )


@dataclass(frozen=True)
class CuSetupEnvelope:
  """One versioned PROGRAM capability/setup envelope (header + policy body)."""

  identity: CuSetupIdentity
  entry_class: int = CN_CU_CLASS_CAPABILITY_SETUP
  body: bytes = b""
  expected_library_identity: bytes = field(default_factory=expected_library_identity)
  provider_caps_sha256: bytes = field(default_factory=expected_provider_caps_digest)
  target_caps_sha256: bytes = b""
  # required: the trusted cu_target digest the receiver has bound

  def __post_init__(self) -> None:
    if self.entry_class not in CLASS_NAMES:
      raise CnCuError("CLASS_UNKNOWN", str(self.entry_class))
    if len(self.expected_library_identity) != 64:
      raise CnCuError("LIBRARY_IDENTITY_FIELD", "must be 64 bytes")
    if len(self.provider_caps_sha256) != 32:
      raise CnCuError("PROVIDER_CAPS_FIELD", "must be 32 bytes")
    if len(self.target_caps_sha256) != 32:
      raise CnCuError("TARGET_CAPS_FIELD", "must be 32 bytes")
    # The body must already BE canonical: parse-and-recanonicalize equality.
    if canonical_bytes(json.loads(self.body.decode("utf-8"))) != self.body:
      raise CnCuError("BODY_NOT_CANONICAL", "policy body must be canonical JSON")

  def pack(self) -> bytes:
    policy_sha = hashlib.sha256(self.body).digest()
    total = CN_CU_ENVELOPE_HEADER_BYTES + len(self.body)
    i = self.identity
    header = struct.pack("<4sIIHH", CN_CU_MAGIC, CN_CU_ABI_VERSION, total, self.entry_class, 0)
    header += struct.pack("<QQ", i.program_id, i.program_version)
    header += i.package_hash
    header += struct.pack("<QQQQ", i.program_epoch, i.slot_address, i.text_base, i.text_bytes)
    header += i.text_sha256
    header += struct.pack("<Q", i.entry_pc)
    header += self.expected_library_identity
    header += self.provider_caps_sha256
    header += self.target_caps_sha256
    header += policy_sha
    header += struct.pack("<II", len(self.body), 0)
    if total > CN_CU_ENVELOPE_MAX_BYTES:
      raise CnCuError("ENVELOPE_TOO_LARGE", f"{total} > {CN_CU_ENVELOPE_MAX_BYTES}")
    return header + self.body


@dataclass(frozen=True)
class CuTrustedCommit:
  """Immutable trusted commitment checked against the generated target and prior package digest."""

  identity: CuSetupIdentity
  target_name: str
  target_capabilities: bytes  # canonical cu_target capabilities bytes
  policy: bytes  # canonical typed setup-policy bytes
  target: dict[str, Any]  # REQUIRED: full canonical target doc (no untyped path)
  expected_policy_sha256: str  # REQUIRED: independently trusted policy digest

  def __post_init__(self) -> None:
    if not self.target_name or len(self.target_name.encode()) >= CN_CU_TARGET_NAME_BYTES:
      raise CnCuError("TARGET_NAME", "1..47 bytes required")
    for name, blob in (("target_capabilities", self.target_capabilities), ("policy", self.policy)):
      if type(blob) is not bytes or not blob or len(blob) > CN_CU_ENVELOPE_MAX_BYTES:
        raise CnCuError("COMMIT_FIELD", name)
      if canonical_bytes(json.loads(blob.decode("utf-8"))) != blob:
        raise CnCuError("COMMIT_NOT_CANONICAL", name)
    policy_obj = json.loads(self.policy.decode("utf-8"))
    if policy_obj.get("target_sha256") != sha256_hex(self.target_capabilities):
      raise CnCuError(
        "POLICY_TARGET_MISMATCH", "policy.target_sha256 must equal the commitment target digest"
      )
    if self.target.get("name") != self.target_name:
      raise CnCuError("TARGET_NAME_MISMATCH", "target_name must equal target['name']")
    if canonical_bytes(self.target.get("capabilities", {})) != self.target_capabilities:
      raise CnCuError(
        "TARGET_CAPS_MISMATCH", "target_capabilities must be the canonical form of target['capabilities']"
      )
    from ..package.binding_ir import PackageError

    try:
      self._validate_policy(policy_obj)
    except PackageError as exc:
      raise CnCuError("POLICY_TYPED_INVALID", str(exc)) from exc

  def _validate_policy(self, policy: dict[str, Any]) -> None:
    from ..package.cu_policy_contract import validate_setup_policy

    validate_setup_policy(policy, target=self.target, expected_sha256=self.expected_policy_sha256)

  @property
  def target_caps_sha256(self) -> bytes:
    return hashlib.sha256(self.target_capabilities).digest()

  @property
  def policy_sha256(self) -> bytes:
    return hashlib.sha256(self.policy).digest()


class CuOperationCommit(CuTrustedCommit):
  """Explicit opt-in to the r3 policy body. Still transport-only; not an execution permit."""

  def _validate_policy(self, policy: dict[str, Any]) -> None:
    from ..package.cu_policy_contract import validate_operation_policy

    validate_operation_policy(
      policy,
      target=self.target,
      expected_sha256=self.expected_policy_sha256,
      text_bytes=self.identity.text_bytes,
    )


def provider_caps_from_struct(caps: CnCuCaps) -> dict[str, Any]:
  """Recompute the canonical provider caps dict from the STRUCT readback.

  The contract's struct->JSON mapping; hashing this must equal
  caps.provider_caps_sha256 (the build-sealed digest) — the check that the
  reported shape matches the sealed shape, derived independently of the file."""
  mask = int(caps.supported_entry_class_mask)
  classes = [CLASS_NAMES[b] for b in sorted(CLASS_NAMES) if mask & (1 << b)]
  return {
    "context_count": int(caps.context_count),
    "cu_execute_grant": int(caps.cu_execute_grant),
    "cu_transport_version": int(caps.cu_transport_version),
    "envelope_max_bytes": int(caps.envelope_max_bytes),
    "max_envelopes": int(caps.max_envelopes),
    "numeric_profile_id": caps.numeric_profile_id.decode("utf-8"),
    "physical_instance_count": int(caps.physical_instance_count),
    "session_abi_version": int(caps.session_abi_version),
    "supported_entry_classes": classes,
    "tile_count": int(caps.tile_count),
    "vme_ext_version": int(caps.vme_ext_version),
  }


# ---------------------------------------------------------------------------
# Receiver driver (the real C ABI; never a fake provider)
# ---------------------------------------------------------------------------


def find_cu_library() -> Path | None:
  """Locate a built CU transport library; None when not built."""
  env = os.environ.get("CN_CU_LIBRARY") or os.environ.get("CN_CU_SO")
  if env:
    p = Path(env)
    return p if p.is_file() else None
  candidates = [
    REPO / "out/coral_nexus/T002/cu-transport/libcn_cosim.so",
    REPO / "out/coral_nexus/build/libcn_cosim_cu_c2.so",
  ]
  for c in candidates:
    if c.is_file():
      return c
  return None


class CuTransport:
  """Negotiated CU extension over one begun v2 `CnAbi` session."""

  def __init__(self, session: CnAbi) -> None:
    self._s = session
    lib = session._lib
    try:
      self._caps = lib.bp_cu_caps
      self._set_transport_only = lib.bp_cu_set_transport_only
      self._bind = lib.bp_cu_bind_commits
      self._attach = lib.bp_cu_attach
      self._status = lib.bp_cu_status
    except AttributeError as exc:  # old library: symbols not exported
      raise CnCuError("CU_EXTENSION_UNAVAILABLE", str(exc)) from exc
    self._caps.restype = ctypes.c_int
    self._caps.argtypes = [
      ctypes.c_uint32,
      ctypes.POINTER(CnCuCaps),
      ctypes.c_uint32,
      ctypes.POINTER(ctypes.c_uint8),
      ctypes.c_uint32,
      ctypes.POINTER(ctypes.c_uint32),
    ]
    self._set_transport_only.restype = ctypes.c_int
    self._set_transport_only.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    self._bind.restype = ctypes.c_int
    self._bind.argtypes = [
      ctypes.c_void_p,
      ctypes.c_uint32,
      ctypes.c_uint32,
      ctypes.POINTER(CnCuTrustedCommitC),
      ctypes.c_uint32,
    ]
    self._attach.restype = ctypes.c_int
    self._attach.argtypes = [
      ctypes.c_void_p,
      ctypes.c_uint32,
      ctypes.c_uint32,
      ctypes.POINTER(CnCuEnvelopeC),
      ctypes.c_uint32,
    ]
    self._status.restype = ctypes.c_int
    self._status.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.POINTER(CnCuStatusC), ctypes.c_uint32]

  # -- (E0) capability query ------------------------------------------------
  def caps(
    self,
    *,
    expected_abi_version: int = CN_CU_ABI_VERSION,
    out_caps: bool = True,
    out_hash: bool = True,
    out_caps_bytes: int | None = None,
    out_hash_bytes: int | None = None,
    expected_version: int | None = None,
  ) -> tuple[int, CnCuCaps | None, str | None]:
    """Version+size-checked query. Overridable sizes prove zero side effect."""
    ver = ctypes.c_uint32(0xC0FFEE)  # sentinel: failures must leave it untouched
    caps = CnCuCaps() if out_caps else None
    hbuf = (ctypes.c_uint8 * 129)() if out_hash else None
    rc = int(
      self._caps(
        expected_abi_version,
        ctypes.byref(caps) if caps is not None else None,
        ctypes.sizeof(CnCuCaps) if out_caps_bytes is None else out_caps_bytes,
        ctypes.cast(hbuf, ctypes.POINTER(ctypes.c_uint8)) if hbuf is not None else None,
        129 if out_hash_bytes is None else out_hash_bytes,
        ctypes.byref(ver),
      )
    )
    if expected_version is not None and ver.value != expected_version:
      raise CnCuError("CU_EXTENSION_UNAVAILABLE", f"version {ver.value}")
    if rc == CN_ERR_ABI:
      raise CnCuError("CU_VERSION_MISMATCH", f"expected_abi_version={expected_abi_version}")
    if rc == CN_ERR_RANGE:
      raise CnCuError("CU_OUTPUT_TOO_SMALL", "caller capacity insufficient (nothing written)")
    if rc == CN_ERR_ARGS:
      raise CnCuError("CU_QUERY_ARGS", "out_version must be non-NULL")
    if rc != CN_OK:
      raise CnCuError("CU_QUERY_FAILED", f"rc={rc}")
    if ver.value == 0:
      raise CnCuError("CU_EXTENSION_UNAVAILABLE", "library built without CN_CU_NATIVE")
    identity = decode_identity129(hbuf) if hbuf is not None else None
    return ver.value, caps, identity

  def negotiate(self) -> tuple[CnCuCaps, str]:
    """Full positive negotiation: version, identity, caps-shape cross-check."""
    ver, caps, identity = self.caps()
    if ver != CN_CU_ABI_VERSION or caps is None or identity is None:
      raise CnCuError("CU_NEGOTIATE_FAILED", f"ver={ver}")
    exp_identity = sha256_hex(PROTOCOL_YAML.read_bytes()) + sha256_hex(CONTRACT_JSON.read_bytes())
    if identity != exp_identity:
      raise CnCuError("CU_IDENTITY_MISMATCH", f"{identity} != {exp_identity}")
    if bytes(caps.contract_sha256) != hashlib.sha256(CONTRACT_JSON.read_bytes()).digest():
      raise CnCuError("CU_CONTRACT_DIGEST_MISMATCH", "sealed contract digest differs from repo file")
    derived = hashlib.sha256(canonical_bytes(provider_caps_from_struct(caps))).digest()
    if derived != bytes(caps.provider_caps_sha256):
      raise CnCuError(
        "CU_CAPS_SHAPE_MISMATCH", "canonical digest of the reported struct != sealed provider digest"
      )
    # Independence: the reported digest must ALSO equal the independently
    # published repo artifact — two self-reported values that are wrong
    # together cannot pass this one.
    if bytes(caps.provider_caps_sha256) != expected_provider_caps_digest():
      raise CnCuError(
        "CU_CAPS_DIGEST_MISMATCH",
        "library provider digest != independently published cu_provider_caps_c2.json",
      )
    if int(caps.cu_execute_grant) != 0:
      raise CnCuError("CU_EXECUTE_GRANT_CLAIMED", "receiver v1 must not grant execution")
    return caps, identity

  # -- (E1b) transport-only guard (MANDATORY before any bind) ----------------
  def set_transport_only(self) -> None:
    if self._s._sim is None:
      raise CnCuError("NOT_BEGUN")
    try:
      rc = int(self._set_transport_only(self._s._sim, CN_CU_ABI_VERSION))
    except AttributeError as exc:
      raise CnCuError("CU_EXTENSION_UNAVAILABLE", str(exc)) from exc
    if rc != CN_OK:
      raise CnCuError("CU_ARM_REFUSED", f"rc={rc}")

  # -- (E1) trusted commitment bind ------------------------------------------
  @staticmethod
  def _commit_rows(
    commits: Sequence[CuTrustedCommit], *, r5: bool = False, v4: bool = False
  ) -> tuple[Any, list[Any]]:
    if r5 and v4:
      raise CnCuError("CU_BIND_POLICY_VERSION", "cannot mix v3 and v4 commit rows")
    if not commits or len(commits) > CN_CU_MAX_COMMITMENTS:
      raise CnCuError("COMMIT_TABLE_SIZE", f"1..{CN_CU_MAX_COMMITMENTS}")
    if v4:
      allowed: tuple[type[CuTrustedCommit], ...] = (V4Commit,)
    elif r5:
      allowed = (R5Commit,)
    else:
      allowed = (CuTrustedCommit, CuOperationCommit)
    if any(type(commit) not in allowed for commit in commits):
      raise CnCuError("CU_BIND_POLICY_VERSION", "policy commit type does not match staging version")
    array = (CnCuTrustedCommitC * len(commits))()
    keep: list[Any] = []
    for i, c in enumerate(commits):
      tgt = (ctypes.c_uint8 * len(c.target_capabilities)).from_buffer_copy(c.target_capabilities)
      pol = (ctypes.c_uint8 * len(c.policy)).from_buffer_copy(c.policy)
      keep += [tgt, pol]
      e = array[i]
      e.abi_version = CN_CU_ABI_VERSION
      e.reserved0 = 0
      e.program_id = c.identity.program_id
      e.program_version = c.identity.program_version
      e.package_hash = (ctypes.c_uint8 * 32).from_buffer_copy(c.identity.package_hash)
      e.program_epoch = c.identity.program_epoch
      e.slot_address = c.identity.slot_address
      e.target_name = c.target_name.encode("ascii")
      e.target_capabilities_json = ctypes.cast(tgt, ctypes.POINTER(ctypes.c_uint8))
      e.target_capabilities_bytes = len(c.target_capabilities)
      e.reserved1 = 0
      e.target_caps_sha256 = (ctypes.c_uint8 * 32).from_buffer_copy(c.target_caps_sha256)
      e.policy_json = ctypes.cast(pol, ctypes.POINTER(ctypes.c_uint8))
      e.policy_bytes = len(c.policy)
      e.reserved2 = 0
      e.policy_sha256 = (ctypes.c_uint8 * 32).from_buffer_copy(c.policy_sha256)
    return array, keep

  def bind_commits(self, commits: list[CuTrustedCommit]) -> None:
    if self._s._sim is None:
      raise CnCuError("NOT_BEGUN", "bind requires a begun session")
    array, _keep = self._commit_rows(commits)
    rc = int(
      self._bind(self._s._sim, CN_CU_ABI_VERSION, ctypes.sizeof(CnCuTrustedCommitC), array, len(commits))
    )
    if rc == CN_OK:
      return
    reason = self._last_reason()
    if rc == CN_ERR_STATE:
      raise CnCuError("CU_BIND_STATE", reason)
    if rc == CN_ERR_ARGS:
      raise CnCuError("CU_BIND_ARGS", reason)
    raise CnCuError("CU_BIND_REJECTED", reason or f"rc={rc}")

  # -- (E2) envelope attach ---------------------------------------------------
  @staticmethod
  def _envelope_rows(envelopes: Sequence[CuSetupEnvelope]) -> tuple[Any, list[Any]]:
    if not envelopes or len(envelopes) > CN_CU_MAX_ENVELOPES:
      raise CnCuError("ENVELOPE_TABLE_SIZE", f"1..{CN_CU_MAX_ENVELOPES}")
    packed = [e.pack() for e in envelopes]
    buffers = [(ctypes.c_uint8 * len(p)).from_buffer_copy(p) for p in packed]
    array = (CnCuEnvelopeC * len(envelopes))()
    for i, buf in enumerate(buffers):
      array[i].abi_version = CN_CU_ABI_VERSION
      array[i].reserved0 = 0
      array[i].bytes = ctypes.cast(buf, ctypes.POINTER(ctypes.c_uint8))
      array[i].byte_len = len(packed[i])
    return array, buffers

  def attach(self, envelopes: list[CuSetupEnvelope]) -> None:
    if self._s._sim is None:
      raise CnCuError("NOT_BEGUN")
    array, _buffers = self._envelope_rows(envelopes)
    rc = int(
      self._attach(self._s._sim, CN_CU_ABI_VERSION, ctypes.sizeof(CnCuEnvelopeC), array, len(envelopes))
    )
    if rc == CN_OK:
      return
    reason = self._last_reason()
    if rc == CN_ERR_STATE:
      raise CnCuError("CU_ATTACH_STATE", reason)
    if rc == CN_ERR_ARGS:
      raise CnCuError("CU_ATTACH_REJECTED", reason or "ARGS")
    raise CnCuError("CU_ATTACH_REJECTED", reason or f"rc={rc}")

  # -- (E3) status -------------------------------------------------------------
  def status(
    self, *, expected_abi_version: int = CN_CU_ABI_VERSION, out_bytes: int | None = None
  ) -> CnCuStatusC:
    if self._s._sim is None:
      raise CnCuError("NOT_BEGUN")
    st = CnCuStatusC()
    rc = int(
      self._status(
        self._s._sim,
        expected_abi_version,
        ctypes.byref(st),
        ctypes.sizeof(CnCuStatusC) if out_bytes is None else out_bytes,
      )
    )
    if rc == CN_ERR_ABI:
      raise CnCuError("CU_VERSION_MISMATCH", "expected_abi_version")
    if rc == CN_ERR_RANGE:
      raise CnCuError("CU_OUTPUT_TOO_SMALL", "status capacity insufficient (nothing written)")
    if rc != CN_OK:
      raise CnCuError("CU_STATUS_FAILED", f"rc={rc}")
    return st

  def _last_reason(self) -> str:
    try:
      st = self.status()
    except CnCuError:
      return ""
    return REJECT_NAMES.get(int(st.last_reject_reason), str(st.last_reject_reason))

  # -- helpers for evidence ------------------------------------------------------
  @staticmethod
  def status_facts(st: CnCuStatusC) -> dict[str, Any]:
    def dg(b) -> str:
      return bytes(b).hex()

    return {
      "abi_version": int(st.abi_version),
      "capability": int(st.capability),
      "envelope_committed": int(st.envelope_committed),
      "envelope_active": int(st.envelope_active),
      "v2_setup_handshaken": int(st.v2_setup_handshaken),
      "v2_setup_total": int(st.v2_setup_total),
      "execute_grant_supported": int(st.execute_grant_supported),
      "commitments_bound": int(st.commitments_bound),
      "transport_only_armed": int(st.transport_only_armed),
      "attach_calls": int(st.attach_calls),
      "reject_count": int(st.reject_count),
      "last_reject_reason": REJECT_NAMES.get(int(st.last_reject_reason), str(st.last_reject_reason)),
      "committed": [
        {
          "program_id": int(c.program_id),
          "program_epoch": int(c.program_epoch),
          "slot_address": int(c.slot_address),
          "v2_setup_index": int(c.v2_setup_index),
          "entry_class": int(c.entry_class),
          "execution_granted": int(c.execution_granted),
          "slot_identity_match": int(c.slot_identity_match),
          "slot_resident": int(c.slot_resident),
          "slot_ready": int(c.slot_ready),
          "envelope_active": int(c.envelope_active),
          "package_hash": dg(c.package_hash),
          "target_caps_sha256": dg(c.target_caps_sha256),
          "policy_sha256": dg(c.policy_sha256),
          "provider_caps_sha256": dg(c.provider_caps_sha256),
        }
        for c in st.committed[: int(st.envelope_committed)]
      ],
      "commitments": [
        {
          "target_name": c.target_name.decode("ascii"),
          "v2_setup_index": int(c.v2_setup_index),
          "target_caps_sha256": dg(c.target_caps_sha256),
          "policy_sha256": dg(c.policy_sha256),
        }
        for c in st.commitments[: int(st.commitments_bound)]
      ],
    }


@dataclass(frozen=True)
class R5Commit(CuTrustedCommit):
  """Trusted metadata for preseal review. The ELF progress digest is a prior pin, not a proof."""

  progress_sha256: bytes
  expected_table_sha256: bytes
  stack_low: int = 0
  stack_top: int = 0
  table: bytes = field(init=False)

  def _validate_policy(self, policy: dict[str, Any]) -> None:
    from .cu_exec_projection import project_r5_table

    for digest in (self.progress_sha256, self.expected_table_sha256):
      if type(digest) is not bytes or len(digest) != 32:
        raise CnCuError("R5_DIGEST")
    table = project_r5_table(
      policy,
      target=self.target,
      text_bytes=self.identity.text_bytes,
      expected_sha256=self.expected_policy_sha256,
      stack_low=self.stack_low,
      stack_top=self.stack_top,
    )
    if hashlib.sha256(table).digest() != self.expected_table_sha256:
      raise CnCuError("R5_TABLE_DIGEST")
    object.__setattr__(self, "table", table)


@dataclass(frozen=True)
class R5Upload:
  envelope: CuSetupEnvelope
  table: bytes
  progress_sha256: bytes
  table_version: int = 3


class _R5Pin(ctypes.Structure):
  _fields_ = [
    ("setup", CnProgramSetup),
    ("table_sha256", ctypes.c_uint8 * 32),
    ("progress_sha256", ctypes.c_uint8 * 32),
    ("table_bytes", ctypes.c_uint32),
    ("table_version", ctypes.c_uint32),
  ]


class _R5Upload(ctypes.Structure):
  _fields_ = [
    ("envelope", CnCuEnvelopeC),
    ("table", ctypes.POINTER(ctypes.c_uint8)),
    ("progress_sha256", ctypes.c_uint8 * 32),
    ("table_bytes", ctypes.c_uint32),
    ("table_version", ctypes.c_uint32),
  ]


def verify_r5_receipt(library: Path, target: dict[str, Any], *, receipt_sha256: str) -> bytes:
  """Authenticate the transport provider and the requested *metadata* target separately."""
  from hardware.coral_nexus.scripts.lib.cu_exec_multi_sources import source_receipt

  from ..package.binding_ir import PackageError, parse_strict

  root = library.parent
  try:
    raw = (root / "build_meta.json").read_bytes()
    if sha256_hex(raw) != receipt_sha256:
      raise CnCuError("R5_RECEIPT_DIGEST")
    meta = parse_strict(raw.decode())
    if (
      not isinstance(meta, dict)
      or meta.get("schema") != "cn_cosim_build/v1"
      or meta.get("target") != "cs1_c2"
      or meta.get("cu_transport") is not True
      or meta.get("cu_exec_n1") is not False
      or meta.get("vme_native") is not False
      or meta.get("bazel_target") != "//sim/cabi:libcn_cosim_cu_c2.so"
      or meta.get("context_count") != 2
      or "mutation" in meta
    ):
      raise CnCuError("R5_PROVIDER")
    with library.open("rb") as stream:
      if hashlib.file_digest(stream, "sha256").hexdigest() != meta.get("library_sha256"):
        raise CnCuError("R5_LIBRARY_DIGEST")
    manifest = (root / "work/materialize_manifest.json").read_bytes()
    if sha256_hex(manifest) != meta.get("materialize_manifest_sha256") or source_receipt(
      REPO, parse_strict(manifest.decode())
    ) != meta.get("cu_source_sha256"):
      raise CnCuError("R5_MATERIALIZATION")
    pins = b"".join(r5_target_pins(target))
    name = target["name"]
    facts = meta["provider_readback"]
    if (
      facts["schema"] != "cn_provider_readback/v1"
      or facts["dlopen"] != "ok"
      or facts["symbols"]["bp_abi_info"]["session_abi"] != 2
      or facts["symbols"]["bp_cu_caps"]["cu_transport_abi"] != 1
      or facts["r5_staging"][name] != pins.hex()
    ):
      raise CnCuError("R5_RECEIPT_CAPS")
    return pins
  except (OSError, KeyError, TypeError, ValueError, PackageError) as exc:
    raise CnCuError("R5_RECEIPT_INVALID", str(exc)) from exc


class R5Staging:
  """One ordered A/B metadata transaction on the real, launch-disabled C2 provider."""

  def __init__(self, session: CnAbi, target: dict[str, Any], *, receipt_sha256: str) -> None:
    pins = verify_r5_receipt(session.path, target, receipt_sha256=receipt_sha256)
    self.transport = CuTransport(session)
    self.transport.negotiate()
    self._session = session
    self._target = pins[:32]
    self._instances = target["capabilities"]["physical_instance_count"]
    u32, handle = ctypes.c_uint32, ctypes.c_void_p
    try:
      query = session._lib.bp_cu_r5_caps
      self._bind = session._lib.bp_cu_r5_bind
      self._attach = session._lib.bp_cu_r5_attach
      self._read = session._lib.bp_cu_r5_read
    except AttributeError as exc:
      raise CnCuError("R5_UNAVAILABLE") from exc
    query.argtypes = [u32, u32, handle, u32]
    self._bind.argtypes = [
      handle,
      u32,
      u32,
      ctypes.POINTER(CnCuTrustedCommitC),
      u32,
      ctypes.POINTER(_R5Pin),
      u32,
      u32,
    ]
    self._attach.argtypes = [handle, u32, ctypes.POINTER(_R5Upload), u32, u32]
    self._read.argtypes = [handle, u32, u32, handle, u32]
    actual = (ctypes.c_uint8 * len(pins))()
    if query(3, self._instances, actual, len(pins)) or bytes(actual) != pins:
      raise CnCuError("R5_LIVE_CAPS")
    self.transport.set_transport_only()
    self._sizes: tuple[int, ...] = ()

  def bind(self, commits: list[R5Commit]) -> None:
    from .cu_exec_abi import exec_counted_setup

    if len(commits) != 2:
      raise CnCuError("R5_SLOT_COUNT")
    pins = (_R5Pin * 2)()
    for pin, commit in zip(pins, commits, strict=True):
      if type(commit) is not R5Commit or commit.target_caps_sha256 != self._target:
        raise CnCuError("R5_TARGET")
      pin.setup = exec_counted_setup(commit.identity)
      pin.table_sha256[:] = commit.expected_table_sha256
      pin.progress_sha256[:] = commit.progress_sha256
      pin.table_bytes = len(commit.table)
      pin.table_version = 3
    rows, _keep = self.transport._commit_rows(list(commits), r5=True)
    rc = self._bind(
      self._session._sim,
      3,
      self._instances,
      rows,
      ctypes.sizeof(CnCuTrustedCommitC),
      pins,
      ctypes.sizeof(_R5Pin),
      2,
    )
    if rc:
      raise CnCuError("R5_BIND_REJECTED", f"rc={rc}")
    self._sizes = tuple(len(c.table) for c in commits)

  def attach(self, uploads: list[R5Upload]) -> None:
    if len(uploads) != 2:
      raise CnCuError("R5_SLOT_COUNT")
    envelopes, _keep = self.transport._envelope_rows([u.envelope for u in uploads])
    rows = (_R5Upload * 2)()
    for row, envelope, upload in zip(rows, envelopes, uploads, strict=True):
      if (
        type(upload.table_version) is not int
        or not 0 <= upload.table_version < 1 << 32
        or type(upload.progress_sha256) is not bytes
        or len(upload.progress_sha256) != 32
        or type(upload.table) is not bytes
        or len(upload.table) > 9528
      ):
        raise CnCuError("R5_UPLOAD")
      row.envelope = envelope
      row.table = (ctypes.c_uint8 * len(upload.table)).from_buffer_copy(upload.table)
      row.progress_sha256[:] = upload.progress_sha256
      row.table_bytes = len(upload.table)
      row.table_version = upload.table_version
    rc = self._attach(self._session._sim, 3, rows, ctypes.sizeof(_R5Upload), 2)
    if rc:
      raise CnCuError("R5_ATTACH_REJECTED", f"rc={rc}")

  def read_table(self, slot: int) -> bytes:
    if type(slot) is not int or not 0 <= slot < len(self._sizes):
      raise CnCuError("R5_SLOT")
    buf = (ctypes.c_uint8 * self._sizes[slot])()
    if self._read(self._session._sim, 3, slot, buf, len(buf)):
      raise CnCuError("R5_NOT_STAGED")
    return bytes(buf)


@dataclass(frozen=True)
class V4Commit(CuTrustedCommit):
  """Trusted metadata for V4 (cn_cu_setup_policy/v4 + cn_cu_exec/v4). Never borrows R5Commit."""

  progress_sha256: bytes
  expected_table_sha256: bytes
  stack_low: int = 0
  stack_top: int = 0
  table: bytes = field(init=False)

  def _validate_policy(self, policy: dict[str, Any]) -> None:
    from ..package.cu_policy_contract import require_v4_interface
    from .cu_exec_projection import project_v4_table

    require_v4_interface()
    for digest in (self.progress_sha256, self.expected_table_sha256):
      if type(digest) is not bytes or len(digest) != 32:
        raise CnCuError("V4_DIGEST")
    if (
      type(self.stack_low) is not int
      or type(self.stack_top) is not int
      or self.stack_low < 0
      or self.stack_low > self.stack_top
    ):
      raise CnCuError("V4_STACK", "invalid stack bounds")
    if self.stack_low == self.stack_top:
      if self.stack_low != 0:
        raise CnCuError("V4_STACK", "empty stack must normalize to (0, 0)")
    elif self.stack_top & 15:
      raise CnCuError("V4_STACK", "nonempty stack_top must be 16-byte aligned")
    table = project_v4_table(
      policy,
      target=self.target,
      text_bytes=self.identity.text_bytes,
      expected_sha256=self.expected_policy_sha256,
      stack_low=self.stack_low,
      stack_top=self.stack_top,
    )
    if hashlib.sha256(table).digest() != self.expected_table_sha256:
      raise CnCuError("V4_TABLE_DIGEST")
    object.__setattr__(self, "table", table)

  def commit_metadata(self) -> dict[str, Any]:
    """Return the exact 14 trusted_commit_fields pinned by cu_exec_v4.json."""
    i = self.identity
    return {
      "program_id": i.program_id,
      "program_version": i.program_version,
      "package_hash": i.package_hash.hex(),
      "program_epoch": i.program_epoch,
      "slot_address": i.slot_address,
      "text_base": i.text_base,
      "text_bytes": i.text_bytes,
      "text_sha256": i.text_sha256.hex(),
      "entry_pc": i.entry_pc,
      "target_sha256": self.target_caps_sha256.hex(),
      "policy_sha256": self.policy_sha256.hex(),
      "table_sha256": self.expected_table_sha256.hex(),
      "table_bytes": len(self.table),
      "cu_progress_v7_sha256": self.progress_sha256.hex(),
    }


@dataclass(frozen=True)
class V4Upload:
  envelope: CuSetupEnvelope
  table: bytes
  progress_sha256: bytes
  table_version: int = V4_ABI_VERSION


class _V4Pin(ctypes.Structure):
  _fields_ = [
    ("setup", CnProgramSetup),
    ("table_sha256", ctypes.c_uint8 * 32),
    ("progress_sha256", ctypes.c_uint8 * 32),
    ("table_bytes", ctypes.c_uint32),
    ("table_version", ctypes.c_uint32),
    ("reserved0", ctypes.c_uint32),
    ("reserved1", ctypes.c_uint32),
  ]


class _V4Upload(ctypes.Structure):
  _fields_ = [
    ("envelope", CnCuEnvelopeC),
    ("table", ctypes.POINTER(ctypes.c_uint8)),
    ("progress_sha256", ctypes.c_uint8 * 32),
    ("table_bytes", ctypes.c_uint32),
    ("table_version", ctypes.c_uint32),
    ("reserved0", ctypes.c_uint32),
    ("reserved1", ctypes.c_uint32),
  ]


assert ctypes.sizeof(_V4Pin) == 200
assert ctypes.sizeof(_V4Upload) == 80


def expected_v4_session_pins() -> dict[str, Any]:
  """Load the canonical R6 v4 session version/observation pins and seal digest."""
  from ..package.binding_ir import parse_strict
  from ..package.cu_policy_contract import require_v4_interface

  seal_sha = require_v4_interface()
  spec = parse_strict((H / "protocol/cu_exec_v4.json").read_text())
  versions = spec["versions"]
  return {
    "review_revision": int(spec["review_revision"]),
    "policy_schema": versions["policy_schema"],
    "progress_schema": versions["progress_schema"],
    "table_schema": versions["table_schema"],
    "observation_native_base": versions["observation_native_base"],
    "observation_side_streams": versions["observation_side_streams"],
    "interface_seal_sha256": seal_sha,
  }


def verify_v4_receipt(library: Path, target: dict[str, Any], *, receipt_sha256: str) -> bytes:
  """Authenticate the transport provider, all 10 v4 session_pins, and the requested target."""
  from hardware.coral_nexus.scripts.lib.cu_exec_multi_sources import source_receipt

  from ..package.binding_ir import PackageError, parse_strict

  root = library.parent
  try:
    expected_pins = expected_v4_session_pins()
    raw = (root / "build_meta.json").read_bytes()
    if sha256_hex(raw) != receipt_sha256:
      raise CnCuError("V4_RECEIPT_DIGEST")
    meta = parse_strict(raw.decode())
    if (
      not isinstance(meta, dict)
      or meta.get("schema") != "cn_cosim_build/v1"
      or meta.get("target") != "cs1_c2"
      or meta.get("cu_transport") is not True
      or meta.get("cu_exec_n1") is not False
      or meta.get("vme_native") is not False
      or meta.get("bazel_target") != "//sim/cabi:libcn_cosim_cu_c2.so"
      or meta.get("context_count") != 2
      or "mutation" in meta
    ):
      raise CnCuError("V4_PROVIDER")
    with library.open("rb") as stream:
      if hashlib.file_digest(stream, "sha256").hexdigest() != meta.get("library_sha256"):
        raise CnCuError("V4_LIBRARY_DIGEST")
    manifest = (root / "work/materialize_manifest.json").read_bytes()
    if sha256_hex(manifest) != meta.get("materialize_manifest_sha256") or source_receipt(
      REPO, parse_strict(manifest.decode())
    ) != meta.get("cu_source_sha256"):
      raise CnCuError("V4_MATERIALIZATION")
    pins = b"".join(v4_target_pins(target))
    name = target["name"]
    facts = meta["provider_readback"]
    if (
      facts["schema"] != "cn_provider_readback/v1"
      or facts["dlopen"] != "ok"
      or facts["symbols"]["bp_abi_info"]["session_abi"] != 2
      or facts["symbols"]["bp_cu_caps"]["cu_transport_abi"] != 1
      or facts["v4_staging"][name] != pins.hex()
      or facts.get("v4_session_pins") != expected_pins
    ):
      raise CnCuError("V4_RECEIPT_CAPS")
    return pins
  except (OSError, KeyError, TypeError, ValueError, PackageError) as exc:
    raise CnCuError("V4_RECEIPT_INVALID", str(exc)) from exc


class V4Staging:
  """One ordered A/B v4 metadata transaction on the real, launch-disabled C2 provider."""

  def __init__(self, session: CnAbi, target: dict[str, Any], *, receipt_sha256: str) -> None:
    pins = verify_v4_receipt(session.path, target, receipt_sha256=receipt_sha256)
    self.transport = CuTransport(session)
    self.transport.negotiate()
    self._session = session
    self._target = pins[:32]
    self._instances = target["capabilities"]["physical_instance_count"]
    u32, handle = ctypes.c_uint32, ctypes.c_void_p
    try:
      query = session._lib.bp_cu_v4_caps
      self._bind = session._lib.bp_cu_v4_bind
      self._attach = session._lib.bp_cu_v4_attach
      self._read = session._lib.bp_cu_v4_read
      self._last_reject_fn = session._lib.bp_cu_v4_last_reject
    except AttributeError as exc:
      raise CnCuError("V4_UNAVAILABLE") from exc
    query.restype = ctypes.c_int
    query.argtypes = [u32, u32, handle, u32]
    self._bind.restype = ctypes.c_int
    self._bind.argtypes = [
      handle,
      u32,
      u32,
      ctypes.POINTER(CnCuTrustedCommitC),
      u32,
      ctypes.POINTER(_V4Pin),
      u32,
      u32,
    ]
    self._attach.restype = ctypes.c_int
    self._attach.argtypes = [handle, u32, ctypes.POINTER(_V4Upload), u32, u32]
    self._read.restype = ctypes.c_int
    self._read.argtypes = [handle, u32, u32, handle, u32]
    self._last_reject_fn.restype = ctypes.c_int
    self._last_reject_fn.argtypes = [handle, u32, ctypes.POINTER(u32)]
    actual = (ctypes.c_uint8 * len(pins))()
    if query(V4_ABI_VERSION, self._instances, actual, len(pins)) or bytes(actual) != pins:
      raise CnCuError("V4_LIVE_CAPS")
    self.transport.set_transport_only()
    self._sizes: tuple[int, ...] = ()

  def last_reject(self) -> str:
    if self._session._sim is None:
      return ""
    code = ctypes.c_uint32(0)
    if self._last_reject_fn(self._session._sim, V4_ABI_VERSION, ctypes.byref(code)):
      return ""
    return V4_REJECT_NAMES.get(int(code.value), str(int(code.value)))

  def bind(self, commits: list[V4Commit]) -> None:
    from .cu_exec_abi import exec_counted_setup

    if len(commits) != 2:
      raise CnCuError("V4_SLOT_COUNT")
    if any(type(c) is not V4Commit for c in commits):
      raise CnCuError("V4_COMMIT_TYPE", "V4Staging requires V4Commit, never R5Commit or legacy commits")
    if commits[0].identity.program_epoch != commits[1].identity.program_epoch:
      raise CnCuError("V4_EPOCH_MISMATCH", "slot A and slot B must share program_epoch")
    pins = (_V4Pin * 2)()
    for i, (pin, commit) in enumerate(zip(pins, commits, strict=True)):
      if commit.target_caps_sha256 != self._target:
        raise CnCuError("V4_TARGET")
      if commit.identity.program_id != i + 1 or commit.identity.slot_address != 4096 * i:
        raise CnCuError("V4_SLOT_ORDER", f"slot {i} requires program_id={i + 1} at slot_address={4096 * i}")
      pin.setup = exec_counted_setup(commit.identity)
      pin.table_sha256[:] = commit.expected_table_sha256
      pin.progress_sha256[:] = commit.progress_sha256
      pin.table_bytes = len(commit.table)
      pin.table_version = V4_ABI_VERSION
      pin.reserved0 = 0
      pin.reserved1 = 0
    rows, _keep = self.transport._commit_rows(list(commits), v4=True)
    rc = self._bind(
      self._session._sim,
      V4_ABI_VERSION,
      self._instances,
      rows,
      ctypes.sizeof(CnCuTrustedCommitC),
      pins,
      ctypes.sizeof(_V4Pin),
      2,
    )
    if rc:
      raise CnCuError("V4_BIND_REJECTED", f"rc={rc} reason={self.last_reject()}")
    self._sizes = tuple(len(c.table) for c in commits)

  def attach(self, uploads: list[V4Upload]) -> None:
    if len(uploads) != 2:
      raise CnCuError("V4_SLOT_COUNT")
    envelopes, _keep = self.transport._envelope_rows([u.envelope for u in uploads])
    rows = (_V4Upload * 2)()
    table_keep: list[Any] = []
    for row, envelope, upload in zip(rows, envelopes, uploads, strict=True):
      if (
        type(upload.table_version) is not int
        or not 0 <= upload.table_version < 1 << 32
        or type(upload.progress_sha256) is not bytes
        or len(upload.progress_sha256) != 32
        or type(upload.table) is not bytes
        or len(upload.table) > V4_TABLE_MAX_BYTES
      ):
        raise CnCuError("V4_UPLOAD")
      buf = (ctypes.c_uint8 * len(upload.table)).from_buffer_copy(upload.table)
      table_keep.append(buf)
      row.envelope = envelope
      row.table = ctypes.cast(buf, ctypes.POINTER(ctypes.c_uint8))
      row.progress_sha256[:] = upload.progress_sha256
      row.table_bytes = len(upload.table)
      row.table_version = upload.table_version
      row.reserved0 = 0
      row.reserved1 = 0
    rc = self._attach(self._session._sim, V4_ABI_VERSION, rows, ctypes.sizeof(_V4Upload), 2)
    del table_keep
    if rc:
      raise CnCuError("V4_ATTACH_REJECTED", f"rc={rc} reason={self.last_reject()}")

  def read_table(self, slot: int) -> bytes:
    if type(slot) is not int or not 0 <= slot < len(self._sizes):
      raise CnCuError("V4_SLOT")
    buf = (ctypes.c_uint8 * self._sizes[slot])()
    if self._read(self._session._sim, V4_ABI_VERSION, slot, buf, len(buf)):
      raise CnCuError("V4_NOT_STAGED")
    return bytes(buf)
