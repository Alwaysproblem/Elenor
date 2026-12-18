"""Loader projection for CU execution. Produce trusted bytes; never enable a DUT."""

from __future__ import annotations

import hashlib
import struct
from dataclasses import dataclass
from typing import Any

from ..package import LoadedPackage, PackageError, package_hash
from ..package.binding_ir import mode_tables
from ..package.cu_operand import v4_operand_plan
from ..package.cu_operation import last_use_plan
from ..package.cu_policy_contract import (
  OPERATION_SCHEMA,
  QUAD_TARGET,
  R5_SCHEMA,
  SCHEMA,
  V4_SCHEMA,
  require_v4_interface,
  validate_r5_policy,
  validate_v4_policy,
)
from ..package.cu_progress import inspect_cu_progress, report_digest
from ..package.loader import check_target
from .cu_abi import CnCuError, CuSetupIdentity, R5Commit, V4Commit, v4_target_pins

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
HEADER_V4 = struct.Struct("<13Q")
OPERATION_V4 = OPERATION_V3
VIEW_V4 = VIEW_V3
CHAIN_V4 = struct.Struct("<24Q")
SOURCE_LOCK_V4 = struct.Struct("<8Q")
_V4_ZERO_PRELOAD = (0,) * 16
_MULTI_TARGETS = ("cu_c2_n2", "cu_c2_n3", QUAD_TARGET)


@dataclass(frozen=True, slots=True)
class CuExecProjection:
  identity: CuSetupIdentity
  target_sha256: bytes
  table_bytes: bytes
  table_version: int = 1
  r5_commit: R5Commit | None = None
  v4_commit: V4Commit | None = None

  def __post_init__(self) -> None:
    if self.r5_commit is not None and self.v4_commit is not None:
      raise ValueError("CU_EXEC_TABLE: simultaneous r5_commit and v4_commit forbidden")

  @property
  def table_sha256(self) -> bytes:
    return hashlib.sha256(self.table_bytes).digest()

  @property
  def task_pairs(self) -> int:
    """Read the T002 charge from the same T004 commitment sent to the provider."""
    if type(self.table_version) is not int or self.table_version not in (1, 2, 3, 4):
      raise ValueError("CU_EXEC_TABLE: unsupported version")
    if self.table_version == 4:
      if self.r5_commit is not None:
        raise ValueError("CU_EXEC_TABLE: v4 projection must not carry r5_commit")
      if len(self.table_bytes) < HEADER_V4.size:
        raise ValueError("CU_EXEC_TABLE: truncated v4 header")
      (
        _,
        _,
        _,
        pairs,
        bindings,
        actions,
        operations,
        views,
        chains,
        lu_en,
        _,
        _,
        locks,
      ) = HEADER_V4.unpack_from(self.table_bytes)
      if (
        not 1 <= bindings <= actions <= 32
        or not 1 <= views <= 32
        or not 0 <= chains <= 10
        or not 0 <= locks <= 32
        or not 3 * chains <= operations <= 32
        or not (bool(chains) == bool(operations) == bool(pairs))
        or (pairs == 0 and (locks != 0 or lu_en != 0))
      ):
        raise ValueError("CU_EXEC_TABLE: invalid v4 section counts")
      words = 13 + 3 * bindings + 14 * actions + 8 * operations + 6 * views + 24 * chains + 8 * locks
      if not 36 <= words <= 1501 or len(self.table_bytes) != words * 8:
        raise ValueError("CU_EXEC_TABLE: invalid v4 table extent")
      return pairs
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
  if schema == V4_SCHEMA:
    from .program_prepare import cu_staging_commit

    v4_commit = cu_staging_commit(loaded, target=target, program_epoch=program_epoch)
    if type(v4_commit) is not V4Commit:
      raise PackageError("CU_EXEC_POLICY_VERSION", "$.setup_policy.schema")
    return CuExecProjection(
      v4_commit.identity, v4_commit.target_caps_sha256, v4_commit.table, 4, v4_commit=v4_commit
    )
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


def project_v4_table(
  policy: dict[str, Any],
  *,
  target: dict[str, Any],
  expected_sha256: str,
  text_bytes: int,
  stack_low: int = 0,
  stack_top: int = 0,
) -> bytes:
  """Project a validated R6 V4 (cn_cu_setup_policy/v4) policy into cn_cu_exec/v4 bytes.

  Explicitly enforces the R6 interface seal, canonical target config, strict stack
  normalization, and deterministic v4_operand_plan + last_use_plan projection.
  Never falls back to v3 or legacy layouts.
  """
  require_v4_interface()
  if not isinstance(policy, dict) or policy.get("schema") != V4_SCHEMA:
    raise PackageError("CU_EXEC_POLICY_VERSION", "$.schema", f"expected {V4_SCHEMA}")
  try:
    v4_target_pins(target)
  except CnCuError as exc:
    raise PackageError("CU_EXEC_TARGET", "$.target", str(exc)) from exc
  if (
    type(stack_low) is not int
    or type(stack_top) is not int
    or stack_low < 0
    or stack_low > stack_top
  ):
    raise PackageError("CU_EXEC_STACK_ALIGNMENT", "$.frame_envelope", "invalid stack bounds")
  if stack_low == stack_top:
    if stack_low != 0:
      raise PackageError("CU_EXEC_STACK_ALIGNMENT", "$.frame_envelope", "empty stack must be (0, 0)")
  elif stack_top & 15:
    raise PackageError(
      "CU_EXEC_STACK_ALIGNMENT", "$.frame_envelope", "nonempty stack top must be 16-byte aligned"
    )
  validate_v4_policy(
    policy,
    target=target,
    expected_sha256=expected_sha256,
    text_bytes=text_bytes,
    stack_low=stack_low,
    stack_top=stack_top,
  )
  op_plan = v4_operand_plan(policy)
  lu_plan = last_use_plan(policy)
  bindings = policy["bindings"]
  actions = policy["actions"]
  operations = policy["operations"]
  views = policy["views"]
  chains = policy["chains"]
  chain_plans = op_plan["chains"]
  source_locks = op_plan["source_locks"]
  words = (
    13
    + 3 * len(bindings)
    + 14 * len(actions)
    + 8 * len(operations)
    + 6 * len(views)
    + 24 * len(chains)
    + 8 * len(source_locks)
  )
  if not 36 <= words <= 1501:
    raise PackageError("CU_TABLE_EXTENT", "$", f"v4 table words {words} outside [36, 1501]")
  blob = bytearray(words * 8)
  HEADER_V4.pack_into(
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
    lu_plan["enable"],
    lu_plan["final_phase"],
    lu_plan["wait_mask"],
    len(source_locks),
  )
  pos = HEADER_V4.size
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
      OPERATION_V4.pack_into(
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
      pos += OPERATION_V4.size
  for row in views:
    VIEW_V4.pack_into(
      blob,
      pos,
      row["offset"],
      row["byte_length"],
      row["pc_begin"],
      row["pc_end"],
      row["readable"],
      row["writable"],
    )
    pos += VIEW_V4.size
  for row, plan in zip(chains, chain_plans, strict=True):
    preload = row["source"] == "preload"
    if preload:
      tail: tuple[int, ...] = (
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
        row["first_group"],
        0 if plan["a_src"] == "external" else 1,
        plan["a_lock_id"],
        0 if plan["b_src"] == "external" else 1,
        plan["b_lock_id"],
      )
    else:
      tail = _V4_ZERO_PRELOAD
    CHAIN_V4.pack_into(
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
    pos += CHAIN_V4.size
  for sl in source_locks:
    SOURCE_LOCK_V4.pack_into(
      blob,
      pos,
      sl["producer_kind"],
      sl["producer_ref"],
      sl["view"],
      sl["frame_offset"],
      sl["byte_length"],
      sl["depends_mask"],
      sl["consumer_chain_mask"],
      sl["expected_reads"],
    )
    pos += SOURCE_LOCK_V4.size
  return bytes(blob)
