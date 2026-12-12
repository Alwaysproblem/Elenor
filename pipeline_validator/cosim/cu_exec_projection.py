"""T004 N=1 pre-seal Loader projection. Produces trusted bytes; does not drive or enable a DUT."""

from __future__ import annotations

import hashlib
import struct
from dataclasses import dataclass
from typing import Any

from ..package import LoadedPackage, PackageError, package_hash
from ..package.cu_progress import inspect_cu_progress, report_digest
from ..package.loader import check_target
from .cu_abi import CuSetupIdentity

# Fixed-width little-endian values. No native padding or pointers are hashed or sent to RTL.
# Flags are separate 0/1 words, not new CSR or wire enum values.
HEADER = struct.Struct("<6Q")
BINDING = struct.Struct("<3Q")
ACTION = struct.Struct("<14Q")


@dataclass(frozen=True, slots=True)
class CuExecProjection:
  identity: CuSetupIdentity
  target_sha256: bytes
  table_bytes: bytes

  @property
  def table_sha256(self) -> bytes:
    return hashlib.sha256(self.table_bytes).digest()

  @property
  def task_pairs(self) -> int:
    """Read the T002 charge from the same T004 commitment sent to the provider."""
    if len(self.table_bytes) < HEADER.size:
      raise ValueError("CU_EXEC_TABLE: truncated header")
    _, _, _, pairs, bindings, actions = HEADER.unpack_from(self.table_bytes)
    if len(self.table_bytes) != HEADER.size + bindings * BINDING.size + actions * ACTION.size:
      raise ValueError("CU_EXEC_TABLE: invalid table extent")
    return pairs


def project_exec_n1(
  loaded: LoadedPackage, *, target: dict[str, Any], program_epoch: int
) -> CuExecProjection:
  """Project only a genuinely loaded, single-Tile N1 program, without changing its T003 package hash."""
  pkg = loaded.to_dict()
  if package_hash(pkg) != loaded.package_hash or pkg["package_hash"] != loaded.package_hash:
    raise PackageError("CU_EXEC_SOURCE_CHANGED", "$.package_hash")
  (entry,) = pkg["binding_manifest"]["kernels"]
  if entry.get("entry_class") != "cu_frame" or target.get("name") != "cu_c2_n1":
    raise PackageError("CU_EXEC_TARGET", "$.target")
  check_target(pkg, target)
  policy = entry["setup_policy"]
  link = entry["linked_slot"]
  identity = CuSetupIdentity(
    link["program_id"],
    entry["kernel_version"],
    bytes.fromhex(loaded.package_hash),
    program_epoch,
    link["text_base"],
    link["text_base"],
    len(loaded.text),
    hashlib.sha256(loaded.text).digest(),
    link["entry"],
  )
  audit = inspect_cu_progress(
    loaded.text,
    entry_offset=identity.entry_pc - identity.text_base,
    policy=policy,
    frame_envelope=entry["frame_envelope"],
  )
  if entry["cu_progress"] != {"version": audit.report["version"], "sha256": report_digest(audit.report)}:
    raise PackageError("CU_PROGRESS_MISMATCH", "$.cu_progress")
  low, top = audit.stack_low, audit.stack_top
  if low == top:
    low = top = 0  # no stack reservation, even if the program temporarily set an unused SP
  elif top & 15:
    raise PackageError(
      "CU_EXEC_STACK_ALIGNMENT", "$.frame_envelope", "nonempty stack top must be 16-byte aligned"
    )
  bindings, actions = policy["bindings"], policy["actions"]
  blob = bytearray(HEADER.size + len(bindings) * BINDING.size + len(actions) * ACTION.size)
  HEADER.pack_into(
    blob, 0, policy["frame_bytes"], low, top, policy["task_pairs"], len(bindings), len(actions)
  )
  pos = HEADER.size
  for row in bindings:
    BINDING.pack_into(blob, pos, "r" in row["access"], "w" in row["access"], row["byte_length"])
    pos += BINDING.size
  for row in actions:
    event = row["event"]
    mask = sum(1 << idx for idx in policy["events"][event]["after"])
    ACTION.pack_into(
      blob,
      pos,
      row.get("direction") == "l2_to_frame",
      row.get("direction") == "frame_to_l2",
      row["kind"] == "phase",
      row["kind"] == "chain",
      row.get("carrier") == "dynamic_range",
      row.get("binding", 0),
      row.get("l2_offset", 0),
      row.get("frame_offset", 0),
      row.get("byte_length", 0),
      row.get("instances", 0),
      row.get("logical_slot", 0),
      row.get("bank", 0),
      event,
      mask,
    )
    pos += ACTION.size
  return CuExecProjection(identity, bytes.fromhex(policy["target_sha256"]), bytes(blob))
