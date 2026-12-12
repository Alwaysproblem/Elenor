"""Host records for the dedicated CU execution providers, never bare bp_begin.

The LP64 carrier is shared. Projection selection is explicit: N1 uses its
original v1 contract, N2 and N3 use v2 at R3, and N4 binds that same layout to R4.

- ``verify_exec_receipt`` re-hashes the ACTUAL library file and checks it
  against the same-source build receipt (``build_meta.json`` +
  ``work/materialize_manifest.json`` of the official ``cn build`` output)
  before anything is queried from the ABI.
  A wrong library or a missing/mismatched receipt is refused; no
  caller-supplied self-reported field exists.
- ``CuExecSession.negotiate`` then queries ``bp_cu_exec_caps_v1`` and compares
  the three sealed digests against the repo artifacts recomputed here
  (raw projection contract, canonical target capabilities and sealed T002
  predecessor) and checks the real model ports against the selected target.
- ``bind`` performs the dedicated exec construction (full 64-bit epoch
  preserved; fixed A/B geometry enforced natively) and ``attach`` publishes
  only the deep-copied shadow tables. The A/B word streams flow on the DUT's
  own cu_table handshake inside bp_tick; attach is never a launch.
"""

from __future__ import annotations

import ctypes
import hashlib
import json
import os
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import yaml

from .abi import CN_ABI_VERSION, CnAbi, CnAbiError, CnBeginCfg, CnProgramSetup
from .cu_abi import CnCuError, CuSetupIdentity, canonical_bytes

EXEC_ABI_VERSION = 1
EXEC_BAZEL_TARGET = "//sim/cabi:libcn_cosim_cu_exec_n1.so"

REPO = Path(__file__).resolve().parents[2]
H = REPO / "hardware/coral_nexus"
CANDIDATE_JSON = H / "protocol/cu_exec_n1_candidate.json"
FREEZE_V2_JSON = H / "protocol/CU_PROTOCOL_FREEZE.v2.json"
CU_TARGET_CFG = H / "configs/cu_c2_n1.yaml"
MULTI_JSON = H / "protocol/cu_exec_multi.json"
FREEZE_V3_JSON = H / "protocol/CU_PROTOCOL_FREEZE.v3.json"
_EXEC_INSTANCES = {f"cu_c2_n{n}": n for n in (1, 2, 3, 4)}

EXEC_LIBRARY_CANDIDATES = (
  REPO / "out/coral_nexus/T004/exec-n1/libcn_cosim.so",
  REPO / "out/coral_nexus/build_cu_exec_n1/libcn_cosim.so",
)

CN_OK = 0
CN_ERR_ARGS = 1
CN_ERR_STATE = 2
CN_ERR_RANGE = 3
CN_ERR_ABI = 4


class CuExecError(CnCuError):
  """Exec provider failure."""


_bytes32 = ctypes.c_uint8 * 32


class CnCuExecCapsV1(ctypes.Structure):
  _fields_ = [
    ("version", ctypes.c_uint32),
    ("tile_count", ctypes.c_uint32),
    ("context_count", ctypes.c_uint32),
    ("physical_instance_count", ctypes.c_uint32),
    ("target_sha256", _bytes32),
    ("contract_sha256", _bytes32),
    ("t002_candidate_sha256", _bytes32),
  ]


class CnCuExecCommitV1(ctypes.Structure):
  _fields_ = [
    ("setup", CnProgramSetup),
    ("target_sha256", _bytes32),
    ("table_sha256", _bytes32),
    ("table_bytes", ctypes.c_uint32),
    ("reserved_zero", ctypes.c_uint32),
  ]


class CnCuExecUploadV1(ctypes.Structure):
  _fields_ = [
    ("setup", CnProgramSetup),
    ("table", ctypes.POINTER(ctypes.c_uint8)),
    ("table_bytes", ctypes.c_uint32),
    ("reserved_zero", ctypes.c_uint32),
  ]


def exec_counted_setup(i: CuSetupIdentity) -> CnProgramSetup:
  """Preserve every validated u64. The dedicated exec bind keeps the FULL
  64-bit program_epoch; the legacy CS1 32-bit pin limit never applies here."""
  digest = ctypes.c_uint8 * 32
  return CnProgramSetup(
    i.program_id,
    i.program_version,
    digest.from_buffer_copy(i.package_hash),
    i.program_epoch,
    i.slot_address,
    i.text_base,
    i.text_bytes,
    digest.from_buffer_copy(i.text_sha256),
    i.entry_pc,
  )


def _instances(target: dict[str, Any] | None) -> int:
  if target is None:
    return 1
  name = target.get("name") if isinstance(target, dict) else None
  if not isinstance(name, str) or name not in _EXEC_INSTANCES:
    raise CuExecError("EXEC_TARGET", str(name))
  return _EXEC_INSTANCES[name]


def _version(instances: int) -> int:
  return EXEC_ABI_VERSION if instances == 1 else 2


def _multi_digests(cfg: dict[str, Any], path: Path) -> dict[str, bytes]:
  raw = MULTI_JSON.read_bytes()
  contract = json.loads(raw)
  seal = json.loads(FREEZE_V3_JSON.read_bytes())
  candidate = seal["candidate"]
  subject = hashlib.sha256((json.dumps(candidate, indent=2, sort_keys=True) + "\n").encode()).digest()
  quad = _instances(cfg) == 4
  if (
    contract.get("schema") != "cn_cu_exec_multi/v2"
    or contract["host"]["setup_version"] != 2
    or contract["host"]["drive_version"] != 1
    or (not quad and cfg["name"] not in contract["targets"])
    or seal.get("schema") != "cn_cu_g1_freeze/v1"
    or candidate.get("review_revision") != 3
    or subject.hex() != seal.get("candidate_sha256")
    or subject.hex() != contract.get("t002_candidate_sha256")
  ):
    raise CuExecError("EXEC_T002_PREDECESSOR", "requires the exact T002 r3 operation contract")
  if quad:
    from ..package.binding_ir import PackageError
    from ..package.cu_frame import quad_execution

    try:
      raw, subject = quad_execution()
    except (PackageError, OSError, ValueError) as exc:
      raise CuExecError("EXEC_T002_PREDECESSOR", str(exc)) from exc
  inherited = (H / "protocol/cu_operation_v2.yaml", H / "protocol/w3_vme_mode_tables_v1.json")
  for member in inherited if quad else (*inherited, path):
    expected = candidate["members"].get(member.relative_to(REPO).as_posix())
    if hashlib.sha256(member.read_bytes()).hexdigest() != expected:
      raise CuExecError("EXEC_T002_MEMBER", str(member))
  caps = cfg["capabilities"]
  digest = hashlib.sha256(canonical_bytes(caps)).digest()
  if (
    digest.hex() != cfg["capabilities_sha256"]
    or caps["target_identity"] != cfg["name"]
    or caps["physical_instance_count"] != _instances(cfg)
    or caps["rvv_service_variant"] != "original"
  ):
    raise CuExecError("EXEC_TARGET_DIGEST", cfg["name"])
  return {"contract": hashlib.sha256(raw).digest(), "target": digest, "t002": subject}


def expected_exec_digests(*, target: dict[str, Any] | None = None) -> dict[str, bytes]:
  """Recompute the three sealed digests from the repo artifacts, with the
  candidate/cross-artifact agreements enforced (never a self-report)."""
  instances = _instances(target)
  path = CU_TARGET_CFG if instances == 1 else H / f"configs/cu_c2_n{instances}.yaml"
  cfg = yaml.safe_load(path.read_bytes())
  if target is not None and canonical_bytes(target) != canonical_bytes(cfg):
    raise CuExecError("EXEC_TARGET", "expected the complete independently generated configuration")
  if instances != 1:
    return _multi_digests(cfg, path)
  candidate = json.loads(CANDIDATE_JSON.read_bytes())
  if candidate.get("schema") != "cn_cu_exec_n1_interface_candidate/v1":
    raise CuExecError("EXEC_CANDIDATE_SCHEMA", candidate.get("schema", ""))
  freeze = json.loads(FREEZE_V2_JSON.read_bytes())
  if cfg.get("name") != "cu_c2_n1":
    raise CuExecError("EXEC_TARGET", str(cfg.get("name")))
  digest = hashlib.sha256(canonical_bytes(cfg["capabilities"])).digest()
  if digest.hex() != cfg.get("capabilities_sha256"):
    raise CuExecError("EXEC_TARGET_DIGEST", "config capabilities_sha256 does not cover capabilities")
  if digest.hex() != candidate.get("target_caps_sha256"):
    raise CuExecError("EXEC_TARGET_DIGEST", "candidate target_caps_sha256 != canonical target digest")
  t002 = bytes.fromhex(candidate["t002_candidate_sha256"])
  if freeze.get("candidate_sha256") != t002.hex():
    raise CuExecError("EXEC_T002_PREDECESSOR", "candidate != sealed T002 r2 freeze candidate")
  return {"contract": hashlib.sha256(CANDIDATE_JSON.read_bytes()).digest(), "target": digest, "t002": t002}


def find_exec_library() -> Path | None:
  env = os.environ.get("CN_CU_EXEC_LIBRARY")
  if env:
    p = Path(env)
    return p if p.is_file() else None
  for c in EXEC_LIBRARY_CANDIDATES:
    if c.is_file():
      return c
  return None


def verify_exec_receipt(library: Path | str, *, target: dict[str, Any] | None = None) -> dict[str, Any]:
  """Fail-closed library authentication against the same-source build receipt.

  The official build copies ``libcn_cosim.so`` into its ``--out`` dir together
  with ``build_meta.json`` and the materialized ``work/`` tree; the receipt
  binds the library digest, the Bazel target, the materialize manifest digest
  and the in-container exec readback. Any disagreement — or a library with no
  receipt — is a wrong library, never a warning.
  """
  instances = _instances(target)
  provider = f"cu_exec_n{instances}"
  expected_bazel = EXEC_BAZEL_TARGET if instances == 1 else f"//sim/cabi:libcn_cosim_{provider}.so"
  expect = expected_exec_digests(target=target)
  lib = Path(library)
  if not lib.is_file():
    raise CuExecError("LIBRARY_MISSING", str(lib))
  build_dir = lib.parent
  meta_path = build_dir / "build_meta.json"
  if not meta_path.is_file():
    raise CuExecError("RECEIPT_MISSING", f"{meta_path} not found next to {lib}")
  meta = json.loads(meta_path.read_text())
  if meta.get("schema") != "cn_cosim_build/v1":
    raise CuExecError("RECEIPT_SCHEMA", str(meta.get("schema")))
  if (
    meta.get("bazel_target") != expected_bazel
    or meta.get(provider) is not True
    or meta.get("target") != f"cu_c2_n{instances}"
    or meta.get("context_count") != 2
    or meta.get("constraints_sha256") != expect["target"].hex()
    or any(meta.get(f"cu_exec_n{n}") for n in _EXEC_INSTANCES.values() if n != instances)
    or "mutation" in meta
  ):
    raise CuExecError("RECEIPT_TARGET", str(meta.get("bazel_target")))
  with lib.open("rb") as stream:
    actual = hashlib.file_digest(stream, "sha256").hexdigest()
  if actual != meta.get("library_sha256"):
    raise CuExecError("LIBRARY_DIGEST", f"{actual} != receipt {meta.get('library_sha256')}")
  manifest = build_dir / "work" / "materialize_manifest.json"
  if not manifest.is_file():
    raise CuExecError("MANIFEST_MISSING", str(manifest))
  manifest_bytes = manifest.read_bytes()
  manifest_sha = hashlib.sha256(manifest_bytes).hexdigest()
  if manifest_sha != meta.get("materialize_manifest_sha256"):
    raise CuExecError("MANIFEST_DIGEST", "materialize manifest != receipt binding")
  if instances != 1:
    # The C025 transport-only backend loads this module without the
    # hardware tree on sys.path. Only a multi build has a source receipt.
    from hardware.coral_nexus.scripts.lib.cu_exec_multi_sources import source_receipt

    try:
      source_sha = source_receipt(REPO, json.loads(manifest_bytes))
    except (ValueError, OSError) as exc:
      raise CuExecError("MANIFEST_SOURCE", str(exc)) from exc
    if meta.get("cu_source_sha256") != source_sha:
      raise CuExecError("MANIFEST_SOURCE", "build did not use the current locked overlay and patches")
  key = f"{provider}_readback"
  readback = meta.get(key)
  if not isinstance(readback, dict) or readback.get("schema") != f"cn_{key}/v{_version(instances)}":
    raise CuExecError("READBACK_MISSING", "receipt lacks the in-container exec readback")
  caps = readback.get("caps")
  if not isinstance(caps, dict):
    raise CuExecError("READBACK_MISSING", "receipt lacks provider capabilities")
  shape = (caps.get("tile_count"), caps.get("context_count"), caps.get("physical_instance_count"))
  if any(type(n) is not int for n in shape) or shape != (1, 2, instances):
    raise CuExecError("READBACK_SHAPE", str(shape))
  if type(caps.get("version")) is not int or caps["version"] != _version(instances):
    raise CuExecError("READBACK_VERSION", "wrong setup projection")
  if caps.get("contract_sha256") != expect["contract"].hex():
    raise CuExecError("READBACK_CONTRACT", "receipt contract digest != repo candidate")
  if caps.get("target_caps_sha256") != expect["target"].hex():
    raise CuExecError("READBACK_TARGET", "receipt target digest != canonical target")
  if caps.get("t002_candidate_sha256") != expect["t002"].hex():
    raise CuExecError("READBACK_T002", "receipt predecessor digest != sealed T002 candidate")
  return meta


class CuExecSession:
  """The four exec entry points over one dedicated-provider ``CnAbi``."""

  def __init__(self, abi: CnAbi, *, target: dict[str, Any] | None = None) -> None:
    self._target = target
    self._instances = _instances(target)
    self._version = _version(self._instances)
    self._s = abi
    lib = abi._lib
    try:
      self._caps_fn = lib.bp_cu_exec_caps_v1
      self._bind_fn = lib.bp_cu_exec_bind_v1
      self._attach_fn = lib.bp_cu_exec_attach_v1
      self._drive_fn = lib.bp_cu_exec_drive_v1
    except AttributeError as exc:
      raise CuExecError("EXEC_EXTENSION_UNAVAILABLE", str(exc)) from exc
    self._caps_fn.restype = ctypes.c_int
    self._caps_fn.argtypes = [ctypes.c_uint32, ctypes.POINTER(CnCuExecCapsV1), ctypes.c_uint32]
    self._bind_fn.restype = ctypes.c_int
    self._bind_fn.argtypes = [
      ctypes.c_uint32,
      ctypes.POINTER(CnCuExecCapsV1),
      ctypes.c_uint32,
      ctypes.POINTER(CnBeginCfg),
      ctypes.c_uint32,
      ctypes.POINTER(CnCuExecCommitV1),
      ctypes.c_uint32,
      ctypes.c_uint32,
      ctypes.POINTER(ctypes.c_void_p),
    ]
    self._attach_fn.restype = ctypes.c_int
    self._attach_fn.argtypes = [
      ctypes.c_void_p,
      ctypes.c_uint32,
      ctypes.POINTER(CnCuExecUploadV1),
      ctypes.c_uint32,
      ctypes.c_uint32,
    ]
    self._drive_fn.restype = ctypes.c_int
    self._drive_fn.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_uint32]
    self.caps: CnCuExecCapsV1 | None = None

  def negotiate(self) -> CnCuExecCapsV1:
    """Query caps and verify the sealed digests against the repo artifacts."""
    caps = CnCuExecCapsV1()
    expect = expected_exec_digests(target=self._target)
    rc = int(self._caps_fn(self._version, ctypes.byref(caps), ctypes.sizeof(caps)))
    if rc != CN_OK:
      raise CuExecError("EXEC_CAPS_FAILED", f"rc={rc}")
    if caps.version != self._version:
      raise CuExecError("EXEC_CAPS_VERSION", "library returned the wrong projection version")
    if bytes(caps.contract_sha256) != expect["contract"]:
      raise CuExecError("EXEC_CONTRACT_DIGEST", "library != repo candidate")
    if bytes(caps.target_sha256) != expect["target"]:
      raise CuExecError("EXEC_TARGET_DIGEST", "library != canonical execution target")
    if bytes(caps.t002_candidate_sha256) != expect["t002"]:
      raise CuExecError("EXEC_T002_DIGEST", "library != sealed T002 predecessor")
    if (caps.tile_count, caps.context_count, caps.physical_instance_count) != (1, 2, self._instances):
      raise CuExecError("EXEC_SHAPE", f"cu_hw readback is not 1/2/{self._instances}")
    self.caps = caps
    return caps

  def _check_projection(self, projection: Any) -> None:
    if type(projection.table_version) is not int or projection.table_version != self._version:
      raise CuExecError("EXEC_TABLE_VERSION", "projection and provider versions differ")
    if self.caps is None or projection.target_sha256 != bytes(self.caps.target_sha256):
      raise CuExecError("EXEC_TARGET_DIGEST", "projection does not match negotiated execution target")
    try:
      pairs = projection.task_pairs  # Checks all row counts and exact extent before ctypes.
    except ValueError as exc:
      raise CuExecError("EXEC_TABLE_EXTENT", str(exc)) from exc
    if self._instances != 1 and not 1 <= pairs <= min(2, self._instances - 1):
      raise CuExecError("EXEC_TASK_QUOTA", f"invalid Task charge for N={self._instances}")

  def bind(self, projections: Sequence[Any], *, cfg: CnBeginCfg) -> None:
    """Dedicated exec construction: negotiate, then bind all projections
    bijectively. The v2 session handle is created here, never by bp_begin."""
    if self._s._sim is not None:
      raise CuExecError("ALREADY_BEGUN")
    if not 1 <= len(projections) <= 2:
      raise CuExecError("EXEC_SLOT_COUNT", "1..2 projections (A/B)")
    caps = self.negotiate() if self.caps is None else self.caps
    setups = (CnProgramSetup * len(projections))()
    commits = (CnCuExecCommitV1 * len(projections))()
    seen_slots: set[int] = set()
    for i, p in enumerate(projections):
      identity = p.identity
      setups[i] = exec_counted_setup(identity)
      if identity.slot_address in seen_slots:
        raise CuExecError("EXEC_SLOT_CONFLICT", f"duplicate placement {identity.slot_address}")
      seen_slots.add(identity.slot_address)
      commits[i].setup = setups[i]
      self._check_projection(p)
      commits[i].target_sha256[:] = p.target_sha256
      commits[i].table_sha256 = (ctypes.c_uint8 * 32).from_buffer_copy(p.table_sha256)
      commits[i].table_bytes = len(p.table_bytes)
    cfg.abi_version = CN_ABI_VERSION
    cfg.setup_count = len(projections)
    cfg.setups = ctypes.cast(setups, ctypes.POINTER(CnProgramSetup))
    sim = ctypes.c_void_p()
    rc = int(
      self._bind_fn(
        self._version,
        ctypes.byref(caps),
        ctypes.sizeof(CnCuExecCapsV1),
        ctypes.byref(cfg),
        ctypes.sizeof(CnBeginCfg),
        commits,
        len(projections),
        ctypes.sizeof(CnCuExecCommitV1),
        ctypes.byref(sim),
      )
    )
    if rc != CN_OK or not sim.value:
      raise CuExecError("EXEC_BIND_REJECTED", f"rc={rc}")
    self._s._sim = sim

  def attach(self, projections: Sequence[Any]) -> None:
    """Publish the deep-copied shadow tables (never a launch)."""
    if self._s._sim is None:
      raise CuExecError("NOT_BEGUN")
    if not 1 <= len(projections) <= 2:
      raise CuExecError("EXEC_SLOT_COUNT", "1..2 projections (A/B)")
    uploads = (CnCuExecUploadV1 * len(projections))()
    keep: list[Any] = []
    for i, p in enumerate(projections):
      self._check_projection(p)
      buf = (ctypes.c_uint8 * len(p.table_bytes)).from_buffer_copy(p.table_bytes)
      keep.append(buf)
      uploads[i].setup = exec_counted_setup(p.identity)
      uploads[i].table = ctypes.cast(buf, ctypes.POINTER(ctypes.c_uint8))
      uploads[i].table_bytes = len(p.table_bytes)
    rc = int(
      self._attach_fn(
        self._s._sim, self._version, uploads, len(projections), ctypes.sizeof(CnCuExecUploadV1)
      )
    )
    if rc != CN_OK:
      raise CuExecError("EXEC_ATTACH_REJECTED", f"rc={rc}")


def bind_exec_session(
  abi: CnAbi, projections: Sequence[Any], *, cfg: CnBeginCfg, target: dict[str, Any] | None = None
) -> CuExecSession:
  """Negotiate + bind + attach in one shot (the backend constructor path).

  The exec-qualified P0 itself is ``CnAbi.exec_drive`` (same preallocated
  staging as the v2 drive, routed through bp_cu_exec_drive_v1).
  """
  session = CuExecSession(abi, target=target)
  session.bind(projections, cfg=cfg)
  try:
    session.attach(projections)
  except CnAbiError:
    abi.destroy()
    raise
  return session
