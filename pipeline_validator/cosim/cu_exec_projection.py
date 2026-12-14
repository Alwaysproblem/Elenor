"""Loader projection for CU execution. Produce trusted bytes; never enable a DUT."""

from __future__ import annotations

import hashlib
import struct
from dataclasses import dataclass
from typing import Any

from ..package import LoadedPackage, PackageError, package_hash
from ..package.binding_ir import mode_tables
from ..package.cu_policy_contract import (
  OPERATION_SCHEMA,
  QUAD_TARGET,
  R5_SCHEMA,
  SCHEMA,
  validate_r5_policy,
)
from ..package.cu_progress import inspect_cu_progress, report_digest
from ..package.loader import check_target
from .cu_abi import CuSetupIdentity, R5Commit

# Fixed-width little-endian values. No native padding or pointers are hashed or sent to RTL.
# Flags are separate 0/1 words, not new CSR or wire enum values.
HEADER = struct.Struct("<6Q")
HEADER_V2 = struct.Struct("<7Q")
BINDING = struct.Struct("<3Q")
ACTION = struct.Struct("<14Q")
OPERATION = struct.Struct("<9Q")
HEADER_V3 = struct.Struct("<9Q")
OPERATION_V3 = struct.Struct("<8Q")
VIEW_V3 = struct.Struct("<6Q")
CHAIN_V3 = struct.Struct("<19Q")
_R5_ZERO_PRELOAD = (0,) * 11
_MULTI_TARGETS = ("cu_c2_n2", "cu_c2_n3", QUAD_TARGET)


@dataclass(frozen=True, slots=True)
class CuExecProjection:
  identity: CuSetupIdentity
  target_sha256: bytes
  table_bytes: bytes
  table_version: int = 1
  r5_commit: R5Commit | None = None

  @property
  def table_sha256(self) -> bytes:
    return hashlib.sha256(self.table_bytes).digest()

  @property
  def task_pairs(self) -> int:
    """Read the T002 charge from the same T004 commitment sent to the provider."""
    if type(self.table_version) is not int or self.table_version not in (1, 2, 3):
      raise ValueError("CU_EXEC_TABLE: unsupported version")
    if self.table_version == 3:
      if len(self.table_bytes) < HEADER_V3.size:
        raise ValueError("CU_EXEC_TABLE: truncated header")
      _, _, _, pairs, bindings, actions, operations, views, chains = HEADER_V3.unpack_from(self.table_bytes)
      if (
        not 1 <= bindings <= actions <= 32
        or not 1 <= views <= 32
        or not 0 <= chains <= 10
        or not 3 * chains <= operations <= 32
        or not (bool(chains) == bool(operations) == bool(pairs))
      ):
        raise ValueError("CU_EXEC_TABLE: invalid v3 section counts")
      words = 9 + 3 * bindings + 14 * actions + 8 * operations + 6 * views + 19 * chains
      if words > 1191 or len(self.table_bytes) != words * 8:
        raise ValueError("CU_EXEC_TABLE: invalid table extent")
      return pairs
    header = HEADER if self.table_version == 1 else HEADER_V2
    if len(self.table_bytes) < header.size:
      raise ValueError("CU_EXEC_TABLE: truncated header")
    _, _, _, pairs, bindings, actions, *tail = header.unpack_from(self.table_bytes)
    if not 1 <= bindings <= actions <= 32:
      raise ValueError("CU_EXEC_TABLE: invalid binding or action count")
    size = header.size + bindings * BINDING.size + actions * ACTION.size
    if tail:
      if not 1 <= tail[0] <= 32:
        raise ValueError("CU_EXEC_TABLE: invalid operation count")
      size += tail[0] * OPERATION.size
    if len(self.table_bytes) != size:
      raise ValueError("CU_EXEC_TABLE: invalid table extent")
    return pairs


def project_exec_n1(
  loaded: LoadedPackage, *, target: dict[str, Any], program_epoch: int
) -> CuExecProjection:
  """Project only a genuinely loaded, single-Tile N1 program, without changing its T003 package hash."""
  if target.get("name") != "cu_c2_n1":
    raise PackageError("CU_EXEC_TARGET", "$.target")
  projected = project_exec(loaded, target=target, program_epoch=program_epoch)
  if projected.table_version != 1:
    raise PackageError("CU_EXEC_POLICY_VERSION", "$.setup_policy.schema")
  return projected


def project_exec(loaded: LoadedPackage, *, target: dict[str, Any], program_epoch: int) -> CuExecProjection:
  """Choose the internal table layout by the independent execution target, never by byte length."""
  name = target.get("name")
  multi = name in _MULTI_TARGETS
  if not multi and name != "cu_c2_n1":
    raise PackageError("CU_EXEC_TARGET", "$.target")
  pkg = loaded.to_dict()
  if package_hash(pkg) != loaded.package_hash or pkg["package_hash"] != loaded.package_hash:
    raise PackageError("CU_EXEC_SOURCE_CHANGED", "$.package_hash")
  (entry,) = pkg["binding_manifest"]["kernels"]
  if entry.get("entry_class") != "cu_frame":
    raise PackageError("CU_EXEC_TARGET", "$.target")
  check_target(pkg, target)
  policy = entry["setup_policy"]
  schema = policy.get("schema")
  if schema == R5_SCHEMA:
    from .program_prepare import cu_staging_commit

    commit = cu_staging_commit(loaded, target=target, program_epoch=program_epoch)
    if type(commit) is not R5Commit:
      raise PackageError("CU_EXEC_POLICY_VERSION", "$.setup_policy.schema")
    return CuExecProjection(commit.identity, commit.target_caps_sha256, commit.table, 3, r5_commit=commit)
  if schema != (OPERATION_SCHEMA if multi else SCHEMA):
    raise PackageError("CU_EXEC_POLICY_VERSION", "$.setup_policy.schema")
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
    target=target,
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
  header = HEADER_V2 if multi else HEADER
  operations = policy["operations"] if multi else ()
  size = header.size + len(bindings) * BINDING.size + len(actions) * ACTION.size
  blob = bytearray(size + len(operations) * OPERATION.size)
  fields = (policy["frame_bytes"], low, top, policy["task_pairs"], len(bindings), len(actions))
  if multi:
    header.pack_into(blob, 0, *fields, len(operations))
  else:
    header.pack_into(blob, 0, *fields)
  pos = header.size
  pos = _pack_bindings(blob, pos, bindings)
  pos = _pack_actions(blob, pos, actions, policy["events"])
  if multi:
    modes = {r["name"]: r for r in mode_tables()["reference"]["modes"] if r["enabled"]}
    for row in operations:
      mode = modes[row["mode"]]
      OPERATION.pack_into(
        blob,
        pos,
        row["chain"],
        row["step"] == "seed",
        row["step"] == "mac",
        row["step"] == "drain",
        row["pc_begin"],
        row["pc_end"],
        mode["mtype"],
        mode["vtype"],
        row["operand_group"],
      )
      pos += OPERATION.size
  return CuExecProjection(identity, bytes.fromhex(policy["target_sha256"]), bytes(blob), 2 if multi else 1)


def _pack_bindings(blob: bytearray, pos: int, bindings: list[dict[str, Any]]) -> int:
  for row in bindings:
    BINDING.pack_into(blob, pos, "r" in row["access"], "w" in row["access"], row["byte_length"])
    pos += BINDING.size
  return pos


def _pack_actions(
  blob: bytearray, pos: int, actions: list[dict[str, Any]], events: list[dict[str, Any]]
) -> int:
  for row in actions:
    event = row["event"]
    mask = sum(1 << idx for idx in events[event]["after"])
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
  return pos


def project_r5_table(
  policy: dict[str, Any],
  *,
  target: dict[str, Any],
  expected_sha256: str,
  text_bytes: int,
  stack_low: int = 0,
  stack_top: int = 0,
) -> bytes:
  """Project a validated T002 R5 (cn_cu_setup_policy/v3) policy into cn_cu_exec/v3 bytes.

  Explicitly selects v3 with no version inference or legacy fallback. Outputs stay
  Loader-only and are never projected into the execution table.
  """
  if not isinstance(policy, dict) or policy.get("schema") != R5_SCHEMA:
    raise PackageError("CU_EXEC_POLICY_VERSION", "$.schema", f"expected {R5_SCHEMA}")
  validate_r5_policy(
    policy,
    target=target,
    expected_sha256=expected_sha256,
    text_bytes=text_bytes,
    stack_low=stack_low,
    stack_top=stack_top,
  )
  bindings = policy["bindings"]
  actions = policy["actions"]
  operations = policy["operations"]
  views = policy["views"]
  chains = policy["chains"]
  size = (
    HEADER_V3.size
    + len(bindings) * BINDING.size
    + len(actions) * ACTION.size
    + len(operations) * OPERATION_V3.size
    + len(views) * VIEW_V3.size
    + len(chains) * CHAIN_V3.size
  )
  blob = bytearray(size)
  HEADER_V3.pack_into(
    blob,
    0,
    policy["frame_bytes"],
    stack_low,
    stack_top,
    policy["task_pairs"],
    len(bindings),
    len(actions),
    len(operations),
    len(views),
    len(chains),
  )
  pos = HEADER_V3.size
  pos = _pack_bindings(blob, pos, bindings)
  pos = _pack_actions(blob, pos, actions, policy["events"])
  if operations:
    tables = mode_tables()
    modes_by_family = {
      fam: {r["name"]: r for r in tables[fam]["modes"] if r["enabled"] is True}
      for fam in {c["family"] for c in chains}
    }
    for row in operations:
      mode = modes_by_family[chains[row["chain"]]["family"]][row["mode"]]
      OPERATION_V3.pack_into(
        blob,
        pos,
        row["chain"],
        row["step"] == "seed",
        row["step"] == "mac",
        row["step"] == "drain",
        row["pc_begin"],
        row["pc_end"],
        mode["mtype"],
        mode["vtype"],
      )
      pos += OPERATION_V3.size
  for row in views:
    VIEW_V3.pack_into(
      blob,
      pos,
      row["offset"],
      row["byte_length"],
      row["pc_begin"],
      row["pc_end"],
      row["readable"],
      row["writable"],
    )
    pos += VIEW_V3.size
  for row in chains:
    preload = row["source"] == "preload"
    tail = (
      (
        row["slice_k"],
        row["a_view"],
        row["b_view"],
        row["a_offset"],
        row["b_offset"],
        row["a_stride"],
        row["b_stride"],
        row["load_a_begin"],
        row["load_a_end"],
        row["load_b_begin"],
        row["load_b_end"],
      )
      if preload
      else _R5_ZERO_PRELOAD
    )
    CHAIN_V3.pack_into(
      blob,
      pos,
      row["phase"],
      preload,
      row["family"] == "c048_tm12",
      row["m"],
      row["n"],
      row["k"],
      row["m_mask"],
      row["n_mask"],
      *tail,
    )
    pos += CHAIN_V3.size
  return bytes(blob)
