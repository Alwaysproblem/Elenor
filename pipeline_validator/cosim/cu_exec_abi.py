"""Native records for the separate N1 provider. Never call bare bp_begin with an exec identity.

This module is the Python side of the dedicated N=1 execution provider
(``libcn_cosim_cu_exec_n1.so``; hardware/coral_nexus/verification/contracts/
cu_exec_n1_candidate.h). Trust model:

- ``verify_exec_receipt`` re-hashes the ACTUAL library file and checks it
  against the same-source build receipt (``build_meta.json`` +
  ``work/materialize_manifest.json`` of the official ``cn build --config
  configs/cu_c2_n1.yaml`` output) before anything is queried from the ABI.
  A wrong library or a missing/mismatched receipt is refused; no
  caller-supplied self-reported field exists.
- ``CuExecSession.negotiate`` then queries ``bp_cu_exec_caps_v1`` and compares
  the three sealed digests against the repo artifacts recomputed here
  (candidate contract raw bytes, canonical cu_c2_n1 capabilities, sealed T002
  r2 predecessor) and the 1/2/1 shape the real Tile ports reported at build
  time (bound into the receipt readback).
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


def expected_exec_digests() -> dict[str, bytes]:
  """Recompute the three sealed digests from the repo artifacts, with the
  candidate/cross-artifact agreements enforced (never a self-report)."""
  candidate = json.loads(CANDIDATE_JSON.read_bytes())
  if candidate.get("schema") != "cn_cu_exec_n1_interface_candidate/v1":
    raise CuExecError("EXEC_CANDIDATE_SCHEMA", candidate.get("schema", ""))
  freeze = json.loads(FREEZE_V2_JSON.read_bytes())
  cfg = yaml.safe_load(CU_TARGET_CFG.read_bytes())
  if cfg.get("name") != "cu_c2_n1":
    raise CuExecError("EXEC_TARGET", str(cfg.get("name")))
  target = hashlib.sha256(canonical_bytes(cfg["capabilities"])).digest()
  if target.hex() != cfg.get("capabilities_sha256"):
    raise CuExecError("EXEC_TARGET_DIGEST", "config capabilities_sha256 does not cover capabilities")
  if target.hex() != candidate.get("target_caps_sha256"):
    raise CuExecError("EXEC_TARGET_DIGEST", "candidate target_caps_sha256 != canonical target digest")
  t002 = bytes.fromhex(candidate["t002_candidate_sha256"])
  if freeze.get("candidate_sha256") != t002.hex():
    raise CuExecError("EXEC_T002_PREDECESSOR", "candidate != sealed T002 r2 freeze candidate")
  return {"contract": hashlib.sha256(CANDIDATE_JSON.read_bytes()).digest(), "target": target, "t002": t002}


def find_exec_library() -> Path | None:
  env = os.environ.get("CN_CU_EXEC_LIBRARY")
  if env:
    p = Path(env)
    return p if p.is_file() else None
  for c in EXEC_LIBRARY_CANDIDATES:
    if c.is_file():
      return c
  return None


def verify_exec_receipt(library: Path | str) -> dict[str, Any]:
  """Fail-closed library authentication against the same-source build receipt.

  The official build copies ``libcn_cosim.so`` into its ``--out`` dir together
  with ``build_meta.json`` and the materialized ``work/`` tree; the receipt
  binds the library digest, the Bazel target, the materialize manifest digest
  and the in-container exec readback. Any disagreement — or a library with no
  receipt — is a wrong library, never a warning.
  """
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
  if meta.get("bazel_target") != EXEC_BAZEL_TARGET or not meta.get("cu_exec_n1"):
    raise CuExecError("RECEIPT_TARGET", str(meta.get("bazel_target")))
  with lib.open("rb") as stream:
    actual = hashlib.file_digest(stream, "sha256").hexdigest()
  if actual != meta.get("library_sha256"):
    raise CuExecError("LIBRARY_DIGEST", f"{actual} != receipt {meta.get('library_sha256')}")
  manifest = build_dir / "work" / "materialize_manifest.json"
  if not manifest.is_file():
    raise CuExecError("MANIFEST_MISSING", str(manifest))
  manifest_sha = hashlib.sha256(manifest.read_bytes()).hexdigest()
  if manifest_sha != meta.get("materialize_manifest_sha256"):
    raise CuExecError("MANIFEST_DIGEST", "materialize manifest != receipt binding")
  readback = meta.get("cu_exec_n1_readback")
  if not isinstance(readback, dict) or readback.get("schema") != "cn_cu_exec_n1_readback/v1":
    raise CuExecError("READBACK_MISSING", "receipt lacks the in-container exec readback")
  caps = readback.get("caps", {})
  shape = (caps.get("tile_count"), caps.get("context_count"), caps.get("physical_instance_count"))
  if shape != (1, 2, 1):
    raise CuExecError("READBACK_SHAPE", str(shape))
  expect = expected_exec_digests()
  if caps.get("contract_sha256") != expect["contract"].hex():
    raise CuExecError("READBACK_CONTRACT", "receipt contract digest != repo candidate")
  if caps.get("target_caps_sha256") != expect["target"].hex():
    raise CuExecError("READBACK_TARGET", "receipt target digest != canonical cu_c2_n1")
  if caps.get("t002_candidate_sha256") != expect["t002"].hex():
    raise CuExecError("READBACK_T002", "receipt predecessor digest != sealed T002 r2")
  return meta


class CuExecSession:
  """The four exec entry points over one dedicated-provider ``CnAbi``."""

  def __init__(self, abi: CnAbi) -> None:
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
    rc = int(self._caps_fn(EXEC_ABI_VERSION, ctypes.byref(caps), ctypes.sizeof(caps)))
    if rc != CN_OK:
      raise CuExecError("EXEC_CAPS_FAILED", f"rc={rc}")
    expect = expected_exec_digests()
    if bytes(caps.contract_sha256) != expect["contract"]:
      raise CuExecError("EXEC_CONTRACT_DIGEST", "library != repo candidate")
    if bytes(caps.target_sha256) != expect["target"]:
      raise CuExecError("EXEC_TARGET_DIGEST", "library != canonical cu_c2_n1 target")
    if bytes(caps.t002_candidate_sha256) != expect["t002"]:
      raise CuExecError("EXEC_T002_DIGEST", "library != sealed T002 r2 predecessor")
    if (caps.tile_count, caps.context_count, caps.physical_instance_count) != (1, 2, 1):
      raise CuExecError("EXEC_SHAPE", "cu_hw readback is not 1/2/1")
    self.caps = caps
    return caps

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
      if p.target_sha256 != bytes(caps.target_sha256):
        raise CuExecError("EXEC_TARGET_DIGEST", "the trusted projection targets another capability set")
      commits[i].target_sha256[:] = p.target_sha256
      commits[i].table_sha256 = (ctypes.c_uint8 * 32).from_buffer_copy(p.table_sha256)
      commits[i].table_bytes = len(p.table_bytes)
    cfg.abi_version = CN_ABI_VERSION
    cfg.setup_count = len(projections)
    cfg.setups = ctypes.cast(setups, ctypes.POINTER(CnProgramSetup))
    sim = ctypes.c_void_p()
    rc = int(
      self._bind_fn(
        EXEC_ABI_VERSION,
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
    uploads = (CnCuExecUploadV1 * len(projections))()
    keep: list[Any] = []
    for i, p in enumerate(projections):
      buf = (ctypes.c_uint8 * len(p.table_bytes)).from_buffer_copy(p.table_bytes)
      keep.append(buf)
      uploads[i].setup = exec_counted_setup(p.identity)
      uploads[i].table = ctypes.cast(buf, ctypes.POINTER(ctypes.c_uint8))
      uploads[i].table_bytes = len(p.table_bytes)
    rc = int(
      self._attach_fn(
        self._s._sim, EXEC_ABI_VERSION, uploads, len(projections), ctypes.sizeof(CnCuExecUploadV1)
      )
    )
    if rc != CN_OK:
      raise CuExecError("EXEC_ATTACH_REJECTED", f"rc={rc}")


def bind_exec_session(abi: CnAbi, projections: Sequence[Any], *, cfg: CnBeginCfg) -> CuExecSession:
  """Negotiate + bind + attach in one shot (the backend constructor path).

  The exec-qualified P0 itself is ``CnAbi.exec_drive`` (same preallocated
  staging as the v2 drive, routed through bp_cu_exec_drive_v1).
  """
  session = CuExecSession(abi)
  session.bind(projections, cfg=cfg)
  try:
    session.attach(projections)
  except CnAbiError:
    abi.destroy()
    raise
  return session
