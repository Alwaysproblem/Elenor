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
from .cu_abi import (
  CN_CU_ABI_VERSION,
  CONTRACT_JSON,
  PROTOCOL_YAML,
  V4_ABI_VERSION,
  V4_REJECT_NAMES,
  V4_TABLE_MAX_BYTES,
  CnCuError,
  CnCuTrustedCommitC,
  CuSetupEnvelope,
  CuSetupIdentity,
  CuTransport,
  R5Commit,
  V4Commit,
  _R5Pin,
  _R5Upload,
  _V4Pin,
  _V4Upload,
  canonical_bytes,
  expected_library_identity,
  expected_provider_caps,
  expected_v4_session_pins,
  provider_caps_from_struct,
  r5_target_pins,
  sha256_hex,
  v4_target_pins,
)

EXEC_ABI_VERSION = 1
EXEC_R5_ABI_VERSION = 3
EXEC_V4_ABI_VERSION = V4_ABI_VERSION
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


def _select_version(instances: int, table_version: int | None = None) -> int:
  """Explicit projection version selection; never infer v3 or v4 from target config."""
  if table_version is None:
    return _version(instances)
  if type(table_version) is not int or table_version not in (
    _version(instances),
    EXEC_R5_ABI_VERSION,
    EXEC_V4_ABI_VERSION,
  ):
    raise CuExecError("EXEC_TABLE_VERSION", f"table_version {table_version!r} invalid for N={instances}")
  return table_version


def _check_receipt_pin(receipt_sha256: str | None) -> str:
  if (
    not isinstance(receipt_sha256, str)
    or len(receipt_sha256) != 64
    or any(c not in "0123456789abcdef" for c in receipt_sha256)
  ):
    raise CuExecError("EXEC_RECEIPT_PIN", "v3/v4 requires a 64-char hex receipt_sha256")
  return receipt_sha256


def _r5_digests(cfg: dict[str, Any]) -> dict[str, bytes]:
  from ..package.binding_ir import PackageError
  from ..package.cu_policy_contract import require_r5_interface

  try:
    require_r5_interface()
  except (PackageError, OSError, ValueError) as exc:
    raise CuExecError("EXEC_R5_SEAL", str(exc)) from exc
  try:
    target_digest, contract_digest, predecessor_digest = r5_target_pins(cfg)
  except (CnCuError, PackageError, OSError, KeyError, TypeError, ValueError) as exc:
    raise CuExecError("EXEC_R5_CONTRACT", str(exc)) from exc
  return {"contract": contract_digest, "target": target_digest, "t002": predecessor_digest}


def _v4_digests(cfg: dict[str, Any]) -> dict[str, bytes]:
  from ..package.binding_ir import PackageError
  from ..package.cu_policy_contract import require_v4_interface

  try:
    require_v4_interface()
  except (PackageError, OSError, ValueError) as exc:
    raise CuExecError("EXEC_V4_SEAL", str(exc)) from exc
  try:
    target_digest, contract_digest, predecessor_digest = v4_target_pins(cfg)
  except (CnCuError, PackageError, OSError, KeyError, TypeError, ValueError) as exc:
    raise CuExecError("EXEC_V4_CONTRACT", str(exc)) from exc
  return {"contract": contract_digest, "target": target_digest, "t002": predecessor_digest}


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


def expected_exec_digests(
  *, target: dict[str, Any] | None = None, table_version: int | None = None
) -> dict[str, bytes]:
  """Recompute the three sealed digests from the repo artifacts, with the
  candidate/cross-artifact agreements enforced (never a self-report)."""
  instances = _instances(target)
  version = _select_version(instances, table_version)
  path = CU_TARGET_CFG if instances == 1 else H / f"configs/cu_c2_n{instances}.yaml"
  cfg = yaml.safe_load(path.read_bytes())
  if target is not None and canonical_bytes(target) != canonical_bytes(cfg):
    raise CuExecError("EXEC_TARGET", "expected the complete independently generated configuration")
  if version == EXEC_R5_ABI_VERSION:
    return _r5_digests(cfg)
  if version == EXEC_V4_ABI_VERSION:
    return _v4_digests(cfg)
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


def _check_r5_provider(meta: dict[str, Any]) -> None:
  facts = meta.get("provider_readback")
  symbols = facts.get("symbols") if isinstance(facts, dict) else None
  abi_info = symbols.get("bp_abi_info") if isinstance(symbols, dict) else None
  cu_caps_info = symbols.get("bp_cu_caps") if isinstance(symbols, dict) else None
  if (
    not isinstance(facts, dict)
    or facts.get("schema") != "cn_provider_readback/v1"
    or facts.get("dlopen") != "ok"
    or not isinstance(abi_info, dict)
    or abi_info.get("exported") is not True
    or type(abi_info.get("session_abi")) is not int
    or abi_info.get("session_abi") != 2
    or abi_info.get("layout_identity") != expected_library_identity().hex()
    or not isinstance(cu_caps_info, dict)
    or cu_caps_info.get("exported") is not True
    or type(cu_caps_info.get("rc")) is not int
    or cu_caps_info.get("rc") != 0
    or type(cu_caps_info.get("cu_transport_abi")) is not int
    or cu_caps_info.get("cu_transport_abi") != CN_CU_ABI_VERSION
  ):
    raise CuExecError("READBACK_PROVIDER", "receipt lacks valid provider_readback facts")


def verify_exec_receipt(
  library: Path | str,
  *,
  target: dict[str, Any] | None = None,
  table_version: int | None = None,
  receipt_sha256: str | None = None,
) -> dict[str, Any]:
  """Fail-closed library authentication against the same-source build receipt.

  The official build copies ``libcn_cosim.so`` into its ``--out`` dir together
  with ``build_meta.json`` and the materialized ``work/`` tree; the receipt
  binds the library digest, the Bazel target, the materialize manifest digest
  and the in-container exec readback. Any disagreement — or a library with no
  receipt — is a wrong library, never a warning.
  """
  instances = _instances(target)
  version = _select_version(instances, table_version)
  lib = Path(library)
  from ..package.binding_ir import PackageError, parse_strict

  r5 = version == EXEC_R5_ABI_VERSION
  v4 = version == EXEC_V4_ABI_VERSION
  if r5 or v4:
    receipt_sha256 = _check_receipt_pin(receipt_sha256)
  if v4:
    provider = f"cu_exec_v4_n{instances}"
  elif r5:
    provider = f"cu_exec_r5_n{instances}"
  else:
    provider = f"cu_exec_n{instances}"
  expected_bazel = f"//sim/cabi:libcn_cosim_{provider}.so"
  expect = expected_exec_digests(target=target, table_version=version)
  if not lib.is_file():
    raise CuExecError("LIBRARY_MISSING", str(lib))
  build_dir = lib.parent
  meta_path = build_dir / "build_meta.json"
  if not meta_path.is_file():
    raise CuExecError("RECEIPT_MISSING", f"{meta_path} not found next to {lib}")
  meta_bytes = meta_path.read_bytes()
  if receipt_sha256 is not None and sha256_hex(meta_bytes) != _check_receipt_pin(receipt_sha256):
    raise CuExecError("RECEIPT_DIGEST", "build_meta.json digest != pinned receipt_sha256")
  try:
    meta = parse_strict(meta_bytes.decode())
  except (UnicodeDecodeError, ValueError, PackageError) as exc:
    raise CuExecError("RECEIPT_INVALID", str(exc)) from exc
  if not isinstance(meta, dict) or meta.get("schema") != "cn_cosim_build/v1":
    raise CuExecError("RECEIPT_SCHEMA", str(meta_path))
  modes = {key for key, value in meta.items() if key.startswith("cu_exec_") and value is not False}
  if (
    meta.get("bazel_target") != expected_bazel
    or meta.get(provider) is not True
    or meta.get("target") != f"cu_c2_n{instances}"
    or type(meta.get("context_count")) is not int
    or meta.get("context_count") != 2
    or meta.get("constraints_sha256") != expect["target"].hex()
    or modes != {provider, f"{provider}_readback"}
    or (
      (r5 or v4)
      and any(meta.get(key) is not False for key in ("vme_native", "cu_transport", "cu_exec_n1"))
    )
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
  if r5 or v4 or instances != 1:
    # Legacy N1 predates the same-source receipt. All v3/v4 targets require it.
    from hardware.coral_nexus.scripts.lib.cu_exec_multi_sources import source_receipt

    try:
      source_sha = source_receipt(REPO, parse_strict(manifest_bytes.decode()))
    except (ValueError, OSError, PackageError) as exc:
      raise CuExecError("MANIFEST_SOURCE", str(exc)) from exc
    if meta.get("cu_source_sha256") != source_sha:
      raise CuExecError("MANIFEST_SOURCE", "build did not use the current locked overlay and patches")
  key = f"{provider}_readback"
  readback = meta.get(key)
  if not isinstance(readback, dict) or readback.get("schema") != f"cn_{key}/v{version}":
    raise CuExecError("READBACK_MISSING", "receipt lacks the in-container exec readback")
  if r5:
    from ..package.cu_policy_contract import R5_SEAL_SHA256

    _check_r5_provider(meta)
    if readback.get("interface_seal_sha256") != R5_SEAL_SHA256:
      raise CuExecError("READBACK_SEAL", "receipt differs from the approved R5 interface")
  if v4:
    _check_r5_provider(meta)
    expected_pins = expected_v4_session_pins()
    if readback.get("interface_seal_sha256") != expected_pins["interface_seal_sha256"]:
      raise CuExecError("READBACK_SEAL", "receipt differs from the approved R6 V4 interface")
    if readback.get("session_pins") != expected_pins:
      raise CuExecError("READBACK_SESSION_PINS", "receipt session_pins != canonical R6 V4 pins")
  caps = readback.get("caps")
  if not isinstance(caps, dict):
    raise CuExecError("READBACK_MISSING", "receipt lacks provider capabilities")
  shape = (caps.get("tile_count"), caps.get("context_count"), caps.get("physical_instance_count"))
  if any(type(n) is not int for n in shape) or shape != (1, 2, instances):
    raise CuExecError("READBACK_SHAPE", str(shape))
  if type(caps.get("version")) is not int or caps["version"] != version:
    raise CuExecError("READBACK_VERSION", "wrong setup projection")
  if caps.get("contract_sha256") != expect["contract"].hex():
    raise CuExecError("READBACK_CONTRACT", "receipt contract digest != repo candidate")
  if caps.get("target_caps_sha256") != expect["target"].hex():
    raise CuExecError("READBACK_TARGET", "receipt target digest != canonical target")
  if caps.get("t002_candidate_sha256") != expect["t002"].hex():
    raise CuExecError("READBACK_T002", "receipt predecessor digest != sealed T002 candidate")
  return meta


class CuExecSession:
  """The exec entry points over one dedicated-provider ``CnAbi``."""

  def __init__(
    self,
    abi: CnAbi,
    *,
    target: dict[str, Any] | None = None,
    table_version: int | None = None,
    receipt_sha256: str | None = None,
  ) -> None:
    self._target = target
    self._instances = _instances(target)
    self._version = _select_version(self._instances, table_version)
    self._s = abi
    if self._version in (EXEC_R5_ABI_VERSION, EXEC_V4_ABI_VERSION):
      verify_exec_receipt(
        abi.path, target=target, table_version=self._version, receipt_sha256=receipt_sha256
      )
    elif receipt_sha256 is not None:
      verify_exec_receipt(
        abi.path, target=target, table_version=self._version, receipt_sha256=receipt_sha256
      )
    lib = abi._lib
    try:
      self._caps_fn = lib.bp_cu_exec_caps_v1
      self._drive_fn = lib.bp_cu_exec_drive_v1
      self._read_fn: Any = None
      self._last_reject_fn: Any = None
      if self._version == EXEC_R5_ABI_VERSION:
        self._bind_fn = lib.bp_cu_exec_bind_v3
        self._attach_fn = lib.bp_cu_exec_attach_v3
        self._read_fn = lib.bp_cu_r5_read
      elif self._version == EXEC_V4_ABI_VERSION:
        self._bind_fn = lib.bp_cu_exec_bind_v4
        self._attach_fn = lib.bp_cu_exec_attach_v4
        self._read_fn = lib.bp_cu_v4_read
        self._last_reject_fn = lib.bp_cu_v4_last_reject
      else:
        self._bind_fn = lib.bp_cu_exec_bind_v1
        self._attach_fn = lib.bp_cu_exec_attach_v1
    except AttributeError as exc:
      raise CuExecError("EXEC_EXTENSION_UNAVAILABLE", str(exc)) from exc
    self._caps_fn.restype = ctypes.c_int
    self._caps_fn.argtypes = [ctypes.c_uint32, ctypes.POINTER(CnCuExecCapsV1), ctypes.c_uint32]
    if self._version in (EXEC_R5_ABI_VERSION, EXEC_V4_ABI_VERSION):
      pin_t: Any = _V4Pin if self._version == EXEC_V4_ABI_VERSION else _R5Pin
      upload_t: Any = _V4Upload if self._version == EXEC_V4_ABI_VERSION else _R5Upload
      self._bind_fn.restype = ctypes.c_int
      self._bind_fn.argtypes = [
        ctypes.c_uint32,
        ctypes.POINTER(CnCuExecCapsV1),
        ctypes.c_uint32,
        ctypes.POINTER(CnBeginCfg),
        ctypes.c_uint32,
        ctypes.POINTER(CnCuTrustedCommitC),
        ctypes.c_uint32,
        ctypes.POINTER(pin_t),
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.POINTER(ctypes.c_void_p),
      ]
      self._attach_fn.restype = ctypes.c_int
      self._attach_fn.argtypes = [
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.POINTER(upload_t),
        ctypes.c_uint32,
        ctypes.c_uint32,
      ]
      assert self._read_fn is not None
      self._read_fn.restype = ctypes.c_int
      self._read_fn.argtypes = [
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_void_p,
        ctypes.c_uint32,
      ]
      if self._last_reject_fn is not None:
        self._last_reject_fn.restype = ctypes.c_int
        self._last_reject_fn.argtypes = [
          ctypes.c_void_p,
          ctypes.c_uint32,
          ctypes.POINTER(ctypes.c_uint32),
        ]
    else:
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
    self._provider_caps_sha256: bytes | None = None
    self._r5_tables: tuple[bytes, ...] = ()

  def _negotiate_r5_provider_caps(self) -> bytes:
    """Authenticate bp_cu_caps for this N via CuTransport.caps() and validated template."""
    path = CU_TARGET_CFG if self._instances == 1 else H / f"configs/cu_c2_n{self._instances}.yaml"
    target_caps = yaml.safe_load(path.read_bytes())["capabilities"]
    try:
      ver, cu_caps, identity = CuTransport(self._s).caps()
    except CnCuError as exc:
      raise CuExecError("EXEC_CU_CAPS", str(exc)) from exc
    if ver != CN_CU_ABI_VERSION or cu_caps is None or identity is None:
      raise CuExecError("EXEC_CU_CAPS", f"ver={ver}")
    exp_identity = sha256_hex(PROTOCOL_YAML.read_bytes()) + sha256_hex(CONTRACT_JSON.read_bytes())
    if identity != exp_identity:
      raise CuExecError("EXEC_CU_IDENTITY", f"{identity} != {exp_identity}")
    if bytes(cu_caps.contract_sha256) != hashlib.sha256(CONTRACT_JSON.read_bytes()).digest():
      raise CuExecError("EXEC_CU_CONTRACT", "sealed CU contract digest differs from repo file")
    reported = provider_caps_from_struct(cu_caps)
    derived = hashlib.sha256(canonical_bytes(reported)).digest()
    if derived != bytes(cu_caps.provider_caps_sha256):
      raise CuExecError("EXEC_CU_CAPS_SHAPE", "reported CU caps struct != sealed provider digest")
    try:
      expected_caps, expected_digest = expected_provider_caps(self._instances, target_caps=target_caps)
    except CnCuError as exc:
      raise CuExecError("EXEC_CU_CAPS_TEMPLATE", str(exc)) from exc
    if (
      reported != expected_caps
      or bytes(cu_caps.provider_caps_sha256) != expected_digest
      or int(cu_caps.cu_execute_grant) != 0
      or int(cu_caps.physical_instance_count) != self._instances
    ):
      raise CuExecError("EXEC_CU_CAPS_DIGEST", f"provider caps mismatch for N={self._instances}")
    return expected_digest

  def negotiate(self) -> CnCuExecCapsV1:
    """Query caps and verify the sealed digests against the repo artifacts."""
    caps = CnCuExecCapsV1()
    expect = expected_exec_digests(target=self._target, table_version=self._version)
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
    if self._version in (EXEC_R5_ABI_VERSION, EXEC_V4_ABI_VERSION):
      self._provider_caps_sha256 = self._negotiate_r5_provider_caps()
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
    if self._version == EXEC_R5_ABI_VERSION:
      task_limit = 1 if self._instances <= 2 else 2
      if not 0 <= pairs <= task_limit:
        raise CuExecError("EXEC_TASK_QUOTA", f"invalid Task charge for N={self._instances}")
      if getattr(projection, "v4_commit", None) is not None:
        raise CuExecError("EXEC_R5_COMMIT", "v3 projection must not carry V4Commit")
      commit = getattr(projection, "r5_commit", None)
      if type(commit) is not R5Commit:
        raise CuExecError("EXEC_R5_COMMIT", "v3 projection requires a validated R5Commit")
      if (
        commit.identity != projection.identity
        or commit.target_caps_sha256 != projection.target_sha256
        or commit.table != projection.table_bytes
        or commit.expected_table_sha256 != projection.table_sha256
      ):
        raise CuExecError("EXEC_R5_COMMIT", "v3 projection disagrees with its R5Commit")
    elif self._version == EXEC_V4_ABI_VERSION:
      task_limit = 1 if self._instances <= 2 else 2
      if not 0 <= pairs <= task_limit:
        raise CuExecError("EXEC_TASK_QUOTA", f"invalid Task charge for N={self._instances}")
      if getattr(projection, "r5_commit", None) is not None:
        raise CuExecError("EXEC_V4_COMMIT", "v4 projection must not carry R5Commit")
      v4_commit = getattr(projection, "v4_commit", None)
      if type(v4_commit) is not V4Commit:
        raise CuExecError("EXEC_V4_COMMIT", "v4 projection requires a validated V4Commit")
      if (
        v4_commit.identity != projection.identity
        or v4_commit.target_caps_sha256 != projection.target_sha256
        or v4_commit.table != projection.table_bytes
        or v4_commit.expected_table_sha256 != projection.table_sha256
        or len(v4_commit.table) > V4_TABLE_MAX_BYTES
      ):
        raise CuExecError("EXEC_V4_COMMIT", "v4 projection disagrees with its V4Commit")
    elif self._instances != 1 and not 1 <= pairs <= min(2, self._instances - 1):
      raise CuExecError("EXEC_TASK_QUOTA", f"invalid Task charge for N={self._instances}")

  def _check_r5_order(self, projections: Sequence[Any]) -> list[R5Commit]:
    if len(projections) != 2:
      raise CuExecError("EXEC_SLOT_COUNT", "v3 requires exactly 2 projections in A then B order")
    commits: list[R5Commit] = []
    for i, p in enumerate(projections):
      self._check_projection(p)
      identity = p.identity
      expected_slot = 4096 * i
      if (
        identity.program_id != i + 1
        or identity.slot_address != expected_slot
        or identity.text_base != expected_slot
      ):
        raise CuExecError(
          "EXEC_SLOT_ORDER", f"slot {i} requires program_id={i + 1} at slot_address={expected_slot}"
        )
      commit = p.r5_commit
      assert isinstance(commit, R5Commit)
      commits.append(commit)
    return commits

  def _check_v4_order(self, projections: Sequence[Any]) -> list[V4Commit]:
    if len(projections) != 2:
      raise CuExecError("EXEC_SLOT_COUNT", "v4 requires exactly 2 projections in A then B order")
    commits: list[V4Commit] = []
    for i, p in enumerate(projections):
      self._check_projection(p)
      identity = p.identity
      expected_slot = 4096 * i
      if (
        identity.program_id != i + 1
        or identity.slot_address != expected_slot
        or identity.text_base != expected_slot
      ):
        raise CuExecError(
          "EXEC_SLOT_ORDER", f"slot {i} requires program_id={i + 1} at slot_address={expected_slot}"
        )
      commit = p.v4_commit
      assert isinstance(commit, V4Commit)
      commits.append(commit)
    if commits[0].identity.program_epoch != commits[1].identity.program_epoch:
      raise CuExecError("EXEC_EPOCH_MISMATCH", "v4 slot A and slot B must share program_epoch")
    return commits

  def bind(self, projections: Sequence[Any], *, cfg: CnBeginCfg) -> None:
    """Dedicated exec construction: negotiate, then bind all projections
    bijectively. The v2 session handle is created here, never by bp_begin."""
    if self._s._sim is not None:
      raise CuExecError("ALREADY_BEGUN")
    if self._version == EXEC_R5_ABI_VERSION:
      caps = self.negotiate() if self.caps is None or self._provider_caps_sha256 is None else self.caps
      commits = self._check_r5_order(projections)
      setups = (CnProgramSetup * 2)()
      pins = (_R5Pin * 2)()
      for i, commit in enumerate(commits):
        setups[i] = exec_counted_setup(commit.identity)
        pins[i].setup = setups[i]
        pins[i].table_sha256 = (ctypes.c_uint8 * 32).from_buffer_copy(commit.expected_table_sha256)
        pins[i].progress_sha256 = (ctypes.c_uint8 * 32).from_buffer_copy(commit.progress_sha256)
        pins[i].table_bytes = len(commit.table)
        pins[i].table_version = EXEC_R5_ABI_VERSION
      commit_rows, commit_keep = CuTransport._commit_rows(commits, r5=True)
      cfg.abi_version = CN_ABI_VERSION
      cfg.setup_count = 2
      cfg.setups = ctypes.cast(setups, ctypes.POINTER(CnProgramSetup))
      sim = ctypes.c_void_p()
      rc = int(
        self._bind_fn(
          EXEC_R5_ABI_VERSION,
          ctypes.byref(caps),
          ctypes.sizeof(CnCuExecCapsV1),
          ctypes.byref(cfg),
          ctypes.sizeof(CnBeginCfg),
          commit_rows,
          ctypes.sizeof(CnCuTrustedCommitC),
          pins,
          ctypes.sizeof(_R5Pin),
          2,
          ctypes.byref(sim),
        )
      )
      del commit_keep
      if rc != CN_OK or not sim.value:
        if sim.value:
          self._s._sim = sim
          self._s.destroy()
        raise CuExecError("EXEC_BIND_REJECTED", f"rc={rc}")
      self._s._sim = sim
      self._r5_tables = tuple(c.table for c in commits)
      return
    if self._version == EXEC_V4_ABI_VERSION:
      caps = self.negotiate() if self.caps is None or self._provider_caps_sha256 is None else self.caps
      v4_commits = self._check_v4_order(projections)
      setups = (CnProgramSetup * 2)()
      v4_pins = (_V4Pin * 2)()
      for i, v4_commit in enumerate(v4_commits):
        setups[i] = exec_counted_setup(v4_commit.identity)
        v4_pins[i].setup = setups[i]
        v4_pins[i].table_sha256 = (ctypes.c_uint8 * 32).from_buffer_copy(v4_commit.expected_table_sha256)
        v4_pins[i].progress_sha256 = (ctypes.c_uint8 * 32).from_buffer_copy(v4_commit.progress_sha256)
        v4_pins[i].table_bytes = len(v4_commit.table)
        v4_pins[i].table_version = EXEC_V4_ABI_VERSION
        v4_pins[i].reserved0 = 0
        v4_pins[i].reserved1 = 0
      commit_rows, commit_keep = CuTransport._commit_rows(v4_commits, v4=True)
      cfg.abi_version = CN_ABI_VERSION
      cfg.setup_count = 2
      cfg.setups = ctypes.cast(setups, ctypes.POINTER(CnProgramSetup))
      sim = ctypes.c_void_p()
      rc = int(
        self._bind_fn(
          EXEC_V4_ABI_VERSION,
          ctypes.byref(caps),
          ctypes.sizeof(CnCuExecCapsV1),
          ctypes.byref(cfg),
          ctypes.sizeof(CnBeginCfg),
          commit_rows,
          ctypes.sizeof(CnCuTrustedCommitC),
          v4_pins,
          ctypes.sizeof(_V4Pin),
          2,
          ctypes.byref(sim),
        )
      )
      del commit_keep
      if rc != CN_OK or not sim.value:
        if sim.value:
          self._s._sim = sim
          self._s.destroy()
        raise CuExecError("EXEC_BIND_REJECTED", f"rc={rc}")
      self._s._sim = sim
      self._r5_tables = tuple(c.table for c in v4_commits)
      return
    if not 1 <= len(projections) <= 2:
      raise CuExecError("EXEC_SLOT_COUNT", "1..2 projections (A/B)")
    caps = self.negotiate() if self.caps is None else self.caps
    setups = (CnProgramSetup * len(projections))()
    commits_v1 = (CnCuExecCommitV1 * len(projections))()
    seen_slots: set[int] = set()
    for i, p in enumerate(projections):
      identity = p.identity
      setups[i] = exec_counted_setup(identity)
      if identity.slot_address in seen_slots:
        raise CuExecError("EXEC_SLOT_CONFLICT", f"duplicate placement {identity.slot_address}")
      seen_slots.add(identity.slot_address)
      commits_v1[i].setup = setups[i]
      self._check_projection(p)
      commits_v1[i].target_sha256[:] = p.target_sha256
      commits_v1[i].table_sha256 = (ctypes.c_uint8 * 32).from_buffer_copy(p.table_sha256)
      commits_v1[i].table_bytes = len(p.table_bytes)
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
        commits_v1,
        len(projections),
        ctypes.sizeof(CnCuExecCommitV1),
        ctypes.byref(sim),
      )
    )
    if rc != CN_OK or not sim.value:
      raise CuExecError("EXEC_BIND_REJECTED", f"rc={rc}")
    self._s._sim = sim

  def read_table(self, slot: int) -> bytes:
    """Read back one deep-copied authenticated v3 or v4 execution table from the live provider."""
    if self._version not in (EXEC_R5_ABI_VERSION, EXEC_V4_ABI_VERSION) or self._read_fn is None:
      raise CuExecError("EXEC_TABLE_VERSION", "table readback is only supported on v3/v4")
    if self._s._sim is None:
      raise CuExecError("NOT_BEGUN")
    if type(slot) is not int or not 0 <= slot < len(self._r5_tables):
      raise CuExecError("EXEC_SLOT", str(slot))
    buf = (ctypes.c_uint8 * len(self._r5_tables[slot]))()
    rc = int(self._read_fn(self._s._sim, self._version, slot, buf, len(buf)))
    if rc != CN_OK:
      raise CuExecError("EXEC_READBACK_FAILED", f"slot={slot} rc={rc}")
    return bytes(buf)

  def last_reject(self) -> tuple[int, str]:
    """Read the last V4 reject class (code, name) from the live exec session."""
    if self._version != EXEC_V4_ABI_VERSION or self._last_reject_fn is None:
      raise CuExecError("EXEC_TABLE_VERSION", "last_reject is only supported on v4")
    if self._s._sim is None:
      raise CuExecError("NOT_BEGUN")
    code = ctypes.c_uint32(0)
    rc = int(self._last_reject_fn(self._s._sim, EXEC_V4_ABI_VERSION, ctypes.byref(code)))
    if rc != CN_OK:
      raise CuExecError("EXEC_LAST_REJECT_FAILED", f"rc={rc}")
    value = int(code.value)
    return value, V4_REJECT_NAMES.get(value, f"UNKNOWN_{value}")

  def attach(self, projections: Sequence[Any]) -> None:
    """Publish the deep-copied shadow tables (never a launch)."""
    if self._s._sim is None:
      raise CuExecError("NOT_BEGUN")
    if self._version == EXEC_V4_ABI_VERSION:
      if self._provider_caps_sha256 is None or len(self._r5_tables) != 2:
        raise CuExecError("NOT_BEGUN", "v4 session not bound")
      v4_commits = self._check_v4_order(projections)
      envelopes = [
        CuSetupEnvelope(
          commit.identity,
          body=commit.policy,
          provider_caps_sha256=self._provider_caps_sha256,
          target_caps_sha256=commit.target_caps_sha256,
        )
        for commit in v4_commits
      ]
      env_rows, env_keep = CuTransport._envelope_rows(envelopes)
      v4_uploads = (_V4Upload * 2)()
      v4_table_keep: list[Any] = []
      for i, (env_row, v4_c) in enumerate(zip(env_rows, v4_commits, strict=True)):
        if len(v4_c.table) > V4_TABLE_MAX_BYTES:
          raise CuExecError(
            "EXEC_TABLE_EXTENT", f"v4 table exceeds {V4_TABLE_MAX_BYTES} B: {len(v4_c.table)}"
          )
        buf = (ctypes.c_uint8 * len(v4_c.table)).from_buffer_copy(v4_c.table)
        v4_table_keep.append(buf)
        v4_uploads[i].envelope = env_row
        v4_uploads[i].table = ctypes.cast(buf, ctypes.POINTER(ctypes.c_uint8))
        v4_uploads[i].progress_sha256 = (ctypes.c_uint8 * 32).from_buffer_copy(v4_c.progress_sha256)
        v4_uploads[i].table_bytes = len(v4_c.table)
        v4_uploads[i].table_version = EXEC_V4_ABI_VERSION
        v4_uploads[i].reserved0 = 0
        v4_uploads[i].reserved1 = 0
      rc = int(self._attach_fn(self._s._sim, EXEC_V4_ABI_VERSION, v4_uploads, ctypes.sizeof(_V4Upload), 2))
      del env_keep, v4_table_keep
      if rc != CN_OK:
        detail = f"rc={rc}"
        if self._last_reject_fn is not None:
          try:
            rej_code, rej_name = self.last_reject()
            detail = f"rc={rc} reject={rej_code}:{rej_name}"
          except CuExecError:
            pass
        raise CuExecError("EXEC_ATTACH_REJECTED", detail)
      for slot, v4_c in enumerate(v4_commits):
        actual = self.read_table(slot)
        if (
          actual != self._r5_tables[slot]
          or actual != v4_c.table
          or hashlib.sha256(actual).digest() != v4_c.expected_table_sha256
        ):
          raise CuExecError("EXEC_READBACK_MISMATCH", f"slot {slot} readback != committed table")
      return
    if self._version == EXEC_R5_ABI_VERSION:
      if self._provider_caps_sha256 is None or len(self._r5_tables) != 2:
        raise CuExecError("NOT_BEGUN", "v3 session not bound")
      commits = self._check_r5_order(projections)
      envelopes = [
        CuSetupEnvelope(
          commit.identity,
          body=commit.policy,
          provider_caps_sha256=self._provider_caps_sha256,
          target_caps_sha256=commit.target_caps_sha256,
        )
        for commit in commits
      ]
      env_rows, env_keep = CuTransport._envelope_rows(envelopes)
      uploads = (_R5Upload * 2)()
      table_keep: list[Any] = []
      for i, (env_row, commit) in enumerate(zip(env_rows, commits, strict=True)):
        if len(commit.table) > 9528:
          raise CuExecError("EXEC_TABLE_EXTENT", f"v3 table exceeds 9528 B: {len(commit.table)}")
        buf = (ctypes.c_uint8 * len(commit.table)).from_buffer_copy(commit.table)
        table_keep.append(buf)
        uploads[i].envelope = env_row
        uploads[i].table = ctypes.cast(buf, ctypes.POINTER(ctypes.c_uint8))
        uploads[i].progress_sha256 = (ctypes.c_uint8 * 32).from_buffer_copy(commit.progress_sha256)
        uploads[i].table_bytes = len(commit.table)
        uploads[i].table_version = EXEC_R5_ABI_VERSION
      rc = int(self._attach_fn(self._s._sim, EXEC_R5_ABI_VERSION, uploads, ctypes.sizeof(_R5Upload), 2))
      del env_keep, table_keep
      if rc != CN_OK:
        raise CuExecError("EXEC_ATTACH_REJECTED", f"rc={rc}")
      for slot, commit in enumerate(commits):
        actual = self.read_table(slot)
        if (
          actual != self._r5_tables[slot]
          or actual != commit.table
          or hashlib.sha256(actual).digest() != commit.expected_table_sha256
        ):
          raise CuExecError("EXEC_READBACK_MISMATCH", f"slot {slot} readback != committed table")
      return
    if not 1 <= len(projections) <= 2:
      raise CuExecError("EXEC_SLOT_COUNT", "1..2 projections (A/B)")
    uploads_v1 = (CnCuExecUploadV1 * len(projections))()
    keep: list[Any] = []
    for i, p in enumerate(projections):
      self._check_projection(p)
      buf = (ctypes.c_uint8 * len(p.table_bytes)).from_buffer_copy(p.table_bytes)
      keep.append(buf)
      uploads_v1[i].setup = exec_counted_setup(p.identity)
      uploads_v1[i].table = ctypes.cast(buf, ctypes.POINTER(ctypes.c_uint8))
      uploads_v1[i].table_bytes = len(p.table_bytes)
    rc = int(
      self._attach_fn(
        self._s._sim, self._version, uploads_v1, len(projections), ctypes.sizeof(CnCuExecUploadV1)
      )
    )
    if rc != CN_OK:
      raise CuExecError("EXEC_ATTACH_REJECTED", f"rc={rc}")


def bind_exec_session(
  abi: CnAbi,
  projections: Sequence[Any],
  *,
  cfg: CnBeginCfg,
  target: dict[str, Any] | None = None,
  receipt_sha256: str | None = None,
) -> CuExecSession:
  """Negotiate + bind + attach in one shot (the backend constructor path).

  The exec-qualified P0 itself is ``CnAbi.exec_drive`` (same preallocated
  staging as the v2 drive, routed through bp_cu_exec_drive_v1).
  """
  if not projections:
    raise CuExecError("EXEC_SLOT_COUNT", "1..2 projections (A/B)")
  if any(type(p.table_version) is not int for p in projections):
    raise CuExecError("EXEC_TABLE_VERSION", "projection table_version must be an int")
  versions = {p.table_version for p in projections}
  if len(versions) != 1:
    raise CuExecError("EXEC_TABLE_VERSION", f"mixed projection table versions: {sorted(versions)}")
  (table_version,) = versions
  session = CuExecSession(abi, target=target, table_version=table_version, receipt_sha256=receipt_sha256)
  session.bind(projections, cfg=cfg)
  try:
    session.attach(projections)
  except (CnAbiError, ValueError):
    abi.destroy()
    raise
  return session
