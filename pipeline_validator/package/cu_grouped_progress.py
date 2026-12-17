"""Standalone T043 V2 grouped progress rules (`cn_cu_grouped_progress/v0`).

Hermetic, read-only rule module: never imports compiler/xDSL modules, never reads
runtime/historical artifacts from `out/`, and never infers a schedule plan from
filenames, package self-reported versions, environment variables, or legacy
parser failures.

Scope boundary note:
`grouped_round` proves intra-round structural, configuration, full-width
register-group liveness, single-use, backedge-clean, and local pointer/stride
invariants (including partial C/TK2 load swaps and pointer aliasing). Full
Frame/L2 region provenance (e.g., proving `c_load` reads settled `C` while
`pair_load` reads settled `input` via `OperandProof`) is enforced when replayed
in Step 2 against the actual Frame memory state.
"""

from __future__ import annotations

import hashlib
import json
import struct
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from functools import lru_cache
from types import MappingProxyType
from typing import Any, NoReturn

import yaml

from .binding_ir import H, PackageError, _fields, canonical, contract
from .cu_policy_contract import OPERATION_SCHEMA, validate_operation_policy
from .cu_progress import _PARENTS, _SELECT, _WIDEN_STRIPE, _form
from .instruction_coverage import (
  WIDEN_CLASS,
  WIDEN_FORMS,
  InstructionCoverageError,
  _branch_delta,
  require_widen_capability,
)

GROUPED_PROGRESS_VERSION = "cn_cu_grouped_progress/v0"
GROUPED_RULE_SCHEMA = "cn_cu_grouped_rule/v0"
GROUPED_ORDERS = ("V2-L", "V2-X")
GROUPED_TARGET = "cu_c2_n3"
GROUPED_BINDING_REL = "hardware/coral_nexus/kernels/bindings/cu_fused3_full_n3.yaml"
GROUPED_CONTROL_MLIR_REL = "hardware/coral_nexus/kernels/library/cu/cu_pipeline3.mlir"
GROUPED_FRONT_BYTES = 716
GROUPED_FRONT_WORDS = GROUPED_FRONT_BYTES // 4
GROUPED_FRONT_SHA256 = "c44c4dfc6d5c794b81affcff6421d0f9dfec30d4b6861d757c012eaa5c0cf319"
GROUPED_E16_VTYPE = 0xC8
GROUPED_E32_VTYPE = 0xD1
GROUPED_VL = 8
GROUPED_TK2_MTYPE = 16450
GROUPED_TK2_VTYPE = 457
GROUPED_TK2_TN = 16
GROUPED_PAIR_OPS = (4, 7)
GROUPED_MAX_TEXT_BYTES = 4096
GROUPED_STAGE_SEQUENCES: Mapping[str, tuple[str, ...]] = MappingProxyType(
  {
    "V2-L": ("PAIR", "E16", "READ4", "E32", "WIDE4", "MAX4", "E16", "STORE4"),
    "V2-X": ("READ4", "E32", "WIDE4", "PAIR", "E32", "MAX4", "E16", "STORE4"),
  }
)

# Frozen from `hardware/coral_nexus/kernels/library/cu/cu_pipeline3.mlir`.
# Independently cross-checked by compiling the MLIR in unit tests without
# pulling compiler/xDSL imports into the read-only Loader package.
CANONICAL_FUSED3_FRAME_ENVELOPE: dict[str, Any] = {
  "reserved_bytes": 12288,
  "regions": [
    {"name": "l1:0", "kind": "input", "offset": 0, "size_bytes": 3072},
    {"name": "l1:1", "kind": "input", "offset": 3072, "size_bytes": 3072},
    {"name": "l1:2", "kind": "output", "offset": 6144, "size_bytes": 1536},
    {"name": "l1:3", "kind": "scratch", "offset": 8192, "size_bytes": 1536},
    {"name": "l1:4", "kind": "scratch", "offset": 10240, "size_bytes": 32},
    {"name": "l1:5", "kind": "scratch", "offset": 11264, "size_bytes": 32},
  ],
}
CANONICAL_FUSED3_CONTROL_PLANE: dict[str, Any] = {
  "schema_version": 3,
  "compiler_abi": "v3",
  "artifact_hash": "2ed109ca617e8ed4eb5147fc0255671e68be67769189aed05390c3ee4745d54d",
  "source_hash": "6b495cab5ece2852eca15daf30dc77da3b4840ca90082e60ac8bf0a0e4bac575",
}

_U32_MASK = (1 << 32) - 1
_SCALAR_SETUP_OPS = frozenset({"lui", "addi", "add", "xor", "slli"})
_GPR_LOOP_WRITE_OPS = frozenset({"add", "addi", "lui", "xor", "slli", "lhu", "vsetivli", "msettn"})


def _fail(code: str, pc: int, message: str) -> NoReturn:
  raise PackageError(code, f"ELF.text+{pc:#x}", message)


def _rd(word: int) -> int:
  return (word >> 7) & 31


def _rs1(word: int) -> int:
  return (word >> 15) & 31


def _rs2(word: int) -> int:
  return (word >> 20) & 31


def _imm12(word: int) -> int:
  return ((word >> 20) ^ 2048) - 2048


@dataclass(frozen=True, slots=True)
class GroupedPlan:
  """Explicit out-of-package selection of the T043 V2 grouped proof rules."""

  version: str
  order: str

  def __post_init__(self) -> None:
    if type(self.version) is not str or self.version != GROUPED_PROGRESS_VERSION:
      raise PackageError(
        "CU_GROUPED_PLAN",
        "$.grouped_plan.version",
        f"unsupported grouped progress version {self.version!r}",
      )
    if type(self.order) is not str or self.order not in GROUPED_ORDERS:
      raise PackageError(
        "CU_GROUPED_PLAN", "$.grouped_plan.order", f"unsupported grouped schedule order {self.order!r}"
      )

  def to_dict(self) -> dict[str, str]:
    return {"version": self.version, "order": self.order}


def require_grouped_plan(plan: Any) -> GroupedPlan:
  """Accept only an explicitly constructed GroupedPlan instance."""
  if type(plan) is not GroupedPlan:
    raise PackageError("CU_GROUPED_PLAN", "$.grouped_plan", "explicit GroupedPlan instance required")
  return plan


def grouped_plan_from_manifest(manifest: Mapping[str, Any] | None) -> GroupedPlan | None:
  """Parse explicit external manifest selection; default is None (no implicit inference)."""
  if manifest is None:
    return None
  if not isinstance(manifest, Mapping):
    raise PackageError("CU_GROUPED_PLAN", "$", "diagnostic manifest must be an object")
  raw = manifest.get("grouped_progress")
  if raw is None:
    return None
  if not isinstance(raw, Mapping):
    raise PackageError("CU_GROUPED_PLAN", "$.grouped_progress", "expected {version, order}")
  _fields(dict(raw), ["version", "order"], "$.grouped_progress")
  return GroupedPlan(version=raw["version"], order=raw["order"])


@lru_cache(maxsize=1)
def _canonical_target() -> dict[str, Any]:
  doc: dict[str, Any] = yaml.safe_load((H / f"configs/{GROUPED_TARGET}.yaml").read_bytes())
  return doc


@lru_cache(maxsize=1)
def _canonical_binding() -> dict[str, Any]:
  doc: dict[str, Any] = yaml.safe_load((H / "kernels/bindings/cu_fused3_full_n3.yaml").read_bytes())
  return doc


@lru_cache(maxsize=1)
def _canonical_entry_views() -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
  authored = _canonical_binding()["manifest_kernel"]
  ins = [{k: v for k, v in row.items() if k != "external"} for row in authored["ins"]]
  outs = [{k: v for k, v in row.items() if k != "external"} for row in authored["outs"]]
  bindings = [
    {"name": "A", "access": "r", "byte_length": 3072},
    {"name": "B", "access": "r", "byte_length": 3072},
    {"name": "Y", "access": "w", "byte_length": 1536},
  ]
  return ins, outs, bindings


def rule_descriptor(plan: GroupedPlan) -> dict[str, Any]:
  """Canonical, path-portable rule descriptor covering scope, constraints, and schedule order."""
  checked = require_grouped_plan(plan)
  target = _canonical_target()
  binding = _canonical_binding()
  authored = binding["manifest_kernel"]
  ins, outs, bindings_tbl = _canonical_entry_views()
  binding_core = {
    "target": binding["target"],
    "numeric_profile_id": binding["numeric_profile_id"],
    "entry_class": authored["entry_class"],
    "kernel_id": authored["kernel_id"],
    "kernel_version": authored["kernel_version"],
    "source_node": authored["source_node"],
    "ins": ins,
    "outs": outs,
    "setup_policy": {
      "schema": authored["setup_policy"]["schema"],
      "task_pairs": authored["setup_policy"]["task_pairs"],
      "frame_bytes": CANONICAL_FUSED3_FRAME_ENVELOPE["reserved_bytes"],
      "bindings": bindings_tbl,
      "actions": authored["setup_policy"]["actions"],
      "events": authored["setup_policy"]["events"],
      "operations": authored["setup_policy"]["operations"],
    },
  }
  return {
    "schema": GROUPED_RULE_SCHEMA,
    "version": checked.version,
    "order": checked.order,
    "stage_sequence": list(GROUPED_STAGE_SEQUENCES[checked.order]),
    "target": GROUPED_TARGET,
    "target_capabilities_sha256": target["capabilities_sha256"],
    "setup_policy_schema": OPERATION_SCHEMA,
    "task_pairs": 1,
    "binding_path": GROUPED_BINDING_REL,
    "binding_sha256": hashlib.sha256(canonical(binding_core)).hexdigest(),
    "control_mlir_path": GROUPED_CONTROL_MLIR_REL,
    "control_plane": dict(CANONICAL_FUSED3_CONTROL_PLANE),
    "frame_sha256": hashlib.sha256(canonical(CANONICAL_FUSED3_FRAME_ENVELOPE)).hexdigest(),
    "front_bytes": GROUPED_FRONT_BYTES,
    "front_sha256": GROUPED_FRONT_SHA256,
    "vl": GROUPED_VL,
    "e16_vtype": GROUPED_E16_VTYPE,
    "e32_vtype": GROUPED_E32_VTYPE,
    "stripes_per_round": 4,
    "rounds_per_block_pair": 7,
    "prelude_stripes": 4,
    "tail_stripes": 32,
    "relocatable_policy_fields": ["operations[*].pc_begin", "operations[*].pc_end"],
    "widen_capability_class": WIDEN_CLASS,
  }


def rule_digest(plan: GroupedPlan) -> str:
  return hashlib.sha256(canonical(rule_descriptor(plan))).hexdigest()


def check_widen_capability(table: Mapping[str, Any] | None = None) -> None:
  """Enforce T038 `rvv.bf16_integer_widen` BIT_ORACLE capability authority."""
  source = "capability_table"
  if table is None:
    path = H / contract()["binding_manifest"]["rvv"]["instruction_coverage"]["table_path"]
    source = str(path)
    try:
      loaded = json.loads(path.read_bytes())
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
      raise PackageError("COVERAGE_TABLE_MISMATCH", source, str(exc)) from exc
    if not isinstance(loaded, dict):
      raise PackageError("COVERAGE_TABLE_MISMATCH", source, "expected a capability object")
    table = loaded
  elif not isinstance(table, Mapping):
    raise PackageError("COVERAGE_TABLE_MISMATCH", source, "expected a capability object")
  try:
    require_widen_capability(table)
  except InstructionCoverageError as exc:
    raise PackageError(exc.code, source, exc.detail) from exc


def derive_minimal_v2_operations(
  text: bytes, authored_operations: Sequence[Mapping[str, Any]]
) -> list[dict[str, Any]]:
  """Derive exact minimal [min(pcs), max(pcs)+4) windows from real adjacent SELECT->parent pairs."""
  if not isinstance(text, bytes) or not text or len(text) % 4:
    raise PackageError("CU_GROUPED_SCOPE", "$.text", "aligned nonempty RV32 text required")
  words = [w for (w,) in struct.iter_unpack("<I", text)]
  sites: list[list[int]] = [[] for _ in authored_operations]
  i = 0
  while i < len(words):
    w = words[i]
    pc = 4 * i
    op = _form(w, multi=True)
    if op == _SELECT:
      if _rd(w) != 0 or ((w >> 12) & 7) != 5:
        _fail("CU_GROUPED_SCOPE", pc, "selector must use csrrwi x0, select, uimm")
      op_idx = _rs1(w)
      if op_idx >= len(authored_operations):
        _fail("CU_GROUPED_SCOPE", pc, f"selector row {op_idx} outside sealed operations")
      if i + 1 >= len(words):
        _fail("CU_GROUPED_SCOPE", pc, "dangling selector at end of text")
      next_op = _form(words[i + 1], multi=True)
      if next_op not in _PARENTS:
        _fail("CU_GROUPED_SCOPE", pc + 4, "selector must be immediately followed by a matrix parent")
      if _PARENTS[next_op] != authored_operations[op_idx]["step"]:
        _fail("CU_GROUPED_SCOPE", pc + 4, "matrix parent step disagrees with selected operation row")
      sites[op_idx].append(pc + 4)
      i += 2
      continue
    if op in _PARENTS:
      _fail("CU_GROUPED_SCOPE", pc, "matrix parent lacks an immediately preceding selector")
    i += 1
  linked: list[dict[str, Any]] = []
  for idx, (row, pcs) in enumerate(zip(authored_operations, sites, strict=True)):
    if not pcs:
      raise PackageError("CU_GROUPED_SCOPE", f"operations[{idx}]", "sealed operation never appears in text")
    linked.append({**dict(row), "pc_begin": min(pcs), "pc_end": max(pcs) + 4})
  return linked


def validate_grouped_replay_scope(
  plan: Any,
  *,
  target: Mapping[str, Any],
  policy: Mapping[str, Any],
  frame_envelope: Mapping[str, Any],
  text: bytes,
  capability_table: Mapping[str, Any] | None = None,
  reference_front: bytes | None = None,
) -> dict[str, Any]:
  """Validate target, binding, policy, Frame, front [0, 716), minimal op PCs, and T038 capability."""
  checked = require_grouped_plan(plan)
  check_widen_capability(capability_table)

  normative_target = _canonical_target()
  if not isinstance(target, Mapping):
    raise PackageError("CU_GROUPED_SCOPE", "$.target", "target config must be an object")
  try:
    same_target = canonical(dict(target)) == canonical(normative_target)
  except TypeError as exc:
    raise PackageError("CU_GROUPED_SCOPE", "$.target", "target config is not canonical JSON") from exc
  if not same_target or normative_target["capabilities"].get("rvv_service_variant") != "original":
    raise PackageError(
      "CU_GROUPED_SCOPE", "$.target", "grouped progress is restricted to original cu_c2_n3"
    )

  if (
    not isinstance(text, bytes)
    or len(text) < GROUPED_FRONT_BYTES
    or len(text) > GROUPED_MAX_TEXT_BYTES
    or len(text) % 4
  ):
    raise PackageError("CU_GROUPED_SCOPE", "$.text", "text must be aligned and within [716, 4096] bytes")
  if hashlib.sha256(text[:GROUPED_FRONT_BYTES]).hexdigest() != GROUPED_FRONT_SHA256:
    raise PackageError("CU_GROUPED_SCOPE", "$.text", "common [0, 716) front section differs")
  if reference_front is not None and (
    len(reference_front) != GROUPED_FRONT_BYTES or text[:GROUPED_FRONT_BYTES] != reference_front
  ):
    raise PackageError("CU_GROUPED_SCOPE", "$.text", "common [0, 716) front does not match reference bytes")

  if not isinstance(frame_envelope, Mapping):
    raise PackageError("CU_GROUPED_SCOPE", "$.frame_envelope", "frame_envelope must be an object")
  try:
    same_frame = canonical(dict(frame_envelope)) == canonical(CANONICAL_FUSED3_FRAME_ENVELOPE)
  except TypeError as exc:
    raise PackageError("CU_GROUPED_SCOPE", "$.frame_envelope", "invalid frame_envelope") from exc
  if not same_frame:
    raise PackageError("CU_GROUPED_SCOPE", "$.frame_envelope", "Frame differs from cu_pipeline3")

  if not isinstance(policy, Mapping):
    raise PackageError("CU_GROUPED_SCOPE", "$.setup_policy", "setup_policy must be an object")
  policy_dict = dict(policy)
  if policy_dict.get("schema") != OPERATION_SCHEMA:
    raise PackageError(
      "CU_GROUPED_SCOPE",
      "$.setup_policy.schema",
      f"grouped progress requires {OPERATION_SCHEMA}, got {policy_dict.get('schema')!r}",
    )

  authored_setup = _canonical_binding()["manifest_kernel"]["setup_policy"]
  _, _, canonical_bindings = _canonical_entry_views()
  expected_ops = derive_minimal_v2_operations(text, authored_setup["operations"])
  expected_policy = {
    "schema": OPERATION_SCHEMA,
    "target_sha256": normative_target["capabilities_sha256"],
    "frame_bytes": CANONICAL_FUSED3_FRAME_ENVELOPE["reserved_bytes"],
    "task_pairs": authored_setup["task_pairs"],
    "bindings": canonical_bindings,
    "actions": authored_setup["actions"],
    "events": authored_setup["events"],
    "operations": expected_ops,
  }
  try:
    policy_bytes = canonical(policy_dict)
    expected_bytes = canonical(expected_policy)
  except TypeError as exc:
    raise PackageError("CU_GROUPED_SCOPE", "$.setup_policy", "non-canonical policy object") from exc
  if policy_bytes != expected_bytes:
    raise PackageError(
      "CU_GROUPED_SCOPE",
      "$.setup_policy",
      "policy differs from cu_fused3_full_n3.yaml or has non-minimal operation PC ranges",
    )
  validate_operation_policy(
    policy_dict,
    target=normative_target,
    expected_sha256=hashlib.sha256(policy_bytes).hexdigest(),
    text_bytes=len(text),
  )
  return rule_descriptor(checked)


def validate_grouped_package_scope(
  plan: Any,
  *,
  target: Mapping[str, Any],
  policy: Mapping[str, Any],
  frame_envelope: Mapping[str, Any],
  control_plane: Mapping[str, Any],
  entry: Mapping[str, Any],
  text: bytes,
  numeric_profile_id: str | None = None,
  capability_table: Mapping[str, Any] | None = None,
  reference_front: bytes | None = None,
) -> dict[str, Any]:
  """Non-skippable package/seal/Loader scope check: replay scope + control_plane + entry metadata."""
  desc = validate_grouped_replay_scope(
    plan,
    target=target,
    policy=policy,
    frame_envelope=frame_envelope,
    text=text,
    capability_table=capability_table,
    reference_front=reference_front,
  )
  if not isinstance(control_plane, Mapping):
    raise PackageError("CU_GROUPED_SCOPE", "$.control_plane", "control_plane must be an object")
  try:
    same_cp = canonical(dict(control_plane)) == canonical(CANONICAL_FUSED3_CONTROL_PLANE)
  except TypeError as exc:
    raise PackageError("CU_GROUPED_SCOPE", "$.control_plane", "non-canonical control_plane") from exc
  if not same_cp:
    raise PackageError(
      "CU_GROUPED_SCOPE", "$.control_plane", "control_plane differs from cu_pipeline3.mlir"
    )

  if not isinstance(entry, Mapping):
    raise PackageError("CU_GROUPED_SCOPE", "$.entry", "kernel entry must be an object")
  authored = _canonical_binding()["manifest_kernel"]
  ins, outs, _ = _canonical_entry_views()
  expected_meta = {
    "entry_class": authored["entry_class"],
    "kernel_id": authored["kernel_id"],
    "kernel_version": authored["kernel_version"],
    "source_node": authored["source_node"],
    "ins": ins,
    "outs": outs,
  }
  actual_meta = {k: entry.get(k) for k in expected_meta}
  try:
    same_entry = canonical(actual_meta) == canonical(expected_meta)
  except TypeError as exc:
    raise PackageError("CU_GROUPED_SCOPE", "$.entry", "non-canonical entry metadata") from exc
  if not same_entry:
    raise PackageError(
      "CU_GROUPED_SCOPE", "$.entry", "binding metadata differs from cu_fused3_full_n3.yaml"
    )

  if numeric_profile_id is not None and numeric_profile_id != _canonical_binding()["numeric_profile_id"]:
    raise PackageError(
      "CU_GROUPED_SCOPE",
      "$.numeric_profile_id",
      f"expected {_canonical_binding()['numeric_profile_id']!r}, got {numeric_profile_id!r}",
    )
  return desc


@dataclass(frozen=True, slots=True)
class GroupedStripe:
  stripe: int
  c_load: int
  zext: int
  shift: int
  relu: int
  narrow: int
  y_store: int
  c_reg: int
  zext_reg: int
  wide_reg: int
  max_reg: int
  narrow_reg: int


@dataclass(frozen=True, slots=True)
class GroupedInstructionRole:
  index: int
  role: str
  round_id: int | None
  stripe: int | None
  pair_slot: int | None
  width: int | None
  zero_reg: int | None


@dataclass(frozen=True, slots=True)
class ContiguousStripe:
  start: int
  end: int
  vl: int
  c_reg: int
  zext_reg: int
  wide_reg: int
  max_reg: int
  narrow_reg: int
  zero_reg: int


@dataclass(frozen=True, slots=True)
class GroupedRound:
  order: str
  start: int
  end: int
  stage_spans: Mapping[str, tuple[int, int]]
  stripes: tuple[GroupedStripe, ...]
  zero_reg: int
  configs: tuple[tuple[int, str], ...]
  pair_mset: tuple[int, int]
  pair_loads: tuple[int, ...]
  pair_selects: tuple[int, int]
  pair_macs: tuple[int, int]
  pair_operation: int
  c_ptr_reg: int
  y_ptr_reg: int
  pair_a_ptr_reg: int
  pair_b_ptr_reg: int
  scratch_regs: frozenset[int]
  roles: Mapping[int, GroupedInstructionRole]


@dataclass(frozen=True, slots=True)
class GroupedProgramSites:
  plan: GroupedPlan
  rounds: tuple[GroupedRound, ...]
  contiguous_stripes: tuple[ContiguousStripe, ...]
  roles: Mapping[int, GroupedInstructionRole]
  contiguous_sites: frozenset[int]
  grouped_sites: frozenset[int]


def decode_grouped_words(text: bytes) -> tuple[list[int], list[str], dict[int, tuple[int, int]]]:
  """Decode RV32 words via cu_progress._form and prove bounded disjoint backward bne loops."""
  if not isinstance(text, bytes) or not text or len(text) % 4:
    _fail("CU_ENTRY", 0, "expected nonempty 4-byte aligned RV32 text")
  words = [w for (w,) in struct.iter_unpack("<I", text)]
  forms: list[str] = []
  loops: dict[int, tuple[int, int]] = {}
  last_tail = -1
  for i, w in enumerate(words):
    op = _form(w, multi=True)
    pc = 4 * i
    if op is None or op in ("vse16.v.masked", "vfncvtbf16.f.f.w.masked"):
      _fail("CU_UNPROVED_INSTRUCTION", pc, f"unsupported word {w:#010x}")
    forms.append(op)
    if op == "bne":
      delta = _branch_delta(w)
      header = i + delta // 4
      reg = _rs1(w)
      if delta % 4 or not last_tail < header < i or _rs2(w) != 0 or reg in (0, 2):
        _fail("CU_UNPROVED_CONTROL_FLOW", pc, "expected a disjoint backward bne count,x0,header")
      loops[header] = (i, reg)
      last_tail = i
  for header, (tail, reg) in loops.items():
    writes = [
      words[j] for j in range(header, tail) if forms[j] in _GPR_LOOP_WRITE_OPS and _rd(words[j]) == reg
    ]
    if writes != [(0xFFF << 20) | (reg << 15) | (reg << 7) | 0x13]:
      _fail("CU_UNPROVED_CONTROL_FLOW", 4 * tail, "countdown counter must have exactly one addi -1 writer")
  return words, forms, loops


def _group_mask(base: int, width: int, pc: int) -> int:
  if width not in (1, 2) or base < 0 or base % width != 0 or base + width > 32:
    _fail("CU_VECTOR_GROUP", pc, f"misaligned or out-of-range vector group v{base} (width {width})")
  return ((1 << width) - 1) << base


@dataclass(slots=True)
class _LiveEntry:
  base: int
  width: int
  mask: int
  kind: str
  tag: Any


class LiveGroupTracker:
  """Full-width register-group liveness, single-use, zero-group, and six-class tracker."""

  def __init__(self, *, zero_reg: int | None = None) -> None:
    self.live: dict[int, _LiveEntry] = {}
    self.zero_reg: int | None = None
    self.zero_mask: int = 0
    self.ever_written_mask: int = 0
    self.stripe_masks: list[int] = [0, 0, 0, 0]
    if zero_reg is not None:
      self.bind_zero(zero_reg, 0)

  def bind_zero(self, reg: int, pc: int) -> None:
    zmask = _group_mask(reg, 2, pc)
    if self.zero_reg is not None:
      if self.zero_reg != reg:
        _fail("CU_DATA_PROVENANCE", pc, f"inconsistent +0 register group v{reg} vs v{self.zero_reg}")
      return
    if self.ever_written_mask & zmask:
      _fail("CU_VECTOR_GROUP", pc, f"zero group v{reg}:v{reg + 1} was overwritten in this round")
    for entry in self.live.values():
      if entry.mask & zmask:
        _fail("CU_VECTOR_GROUP", pc, f"zero group v{reg}:v{reg + 1} aliases live {entry.kind}")
    for q, smask in enumerate(self.stripe_masks):
      if smask & zmask:
        _fail("CU_VECTOR_GROUP", pc, f"stripe {q} aliases zero group v{reg}:v{reg + 1}")
    self.zero_reg = reg
    self.zero_mask = zmask

  def write(
    self, base: int, width: int, kind: str, tag: Any, pc: int, *, stripe: int | None = None
  ) -> None:
    wmask = _group_mask(base, width, pc)
    if self.zero_mask and (wmask & self.zero_mask):
      _fail("CU_VECTOR_GROUP", pc, f"write to v{base} (width {width}) clobbers +0 group")
    for entry in self.live.values():
      if wmask & entry.mask:
        _fail(
          "CU_VECTOR_GROUP",
          pc,
          f"write to v{base} (width {width}) overlaps live unconsumed {entry.kind} at v{entry.base}",
        )
    if stripe is not None:
      if self.stripe_masks[stripe] & wmask:
        _fail(
          "CU_VECTOR_GROUP", pc, f"stripe {stripe} reuses register v{base} across its six value classes"
        )
      self.stripe_masks[stripe] |= wmask
    self.ever_written_mask |= wmask
    self.live[base] = _LiveEntry(base=base, width=width, mask=wmask, kind=kind, tag=tag)

  def consume(
    self, base: int, width: int, kind: str, tag: Any, pc: int, *, error_code: str = "CU_DATA_PROVENANCE"
  ) -> _LiveEntry:
    _group_mask(base, width, pc)
    entry = self.live.get(base)
    if entry is None or entry.width != width or entry.kind != kind or entry.tag != tag:
      _fail(error_code, pc, f"v{base} does not hold fresh unconsumed {kind}({tag})")
    del self.live[base]
    return entry

  def assert_clean(self, pc: int) -> None:
    if self.live:
      names = ", ".join(f"v{e.base}({e.kind})" for e in self.live.values())
      _fail("CU_VECTOR_GROUP", pc, f"unclosed live register groups at round exit/backedge: {names}")


def _check_no_internal_branch(
  pos: int, start: int, forms: Sequence[str], loops: Mapping[int, tuple[int, int]]
) -> None:
  pc = 4 * pos
  if pos > start and pos in loops:
    _fail("CU_UNPROVED_CONTROL_FLOW", pc, "branch target enters the middle of a grouped round")
  if pos < len(forms) and forms[pos] == "bne":
    _fail("CU_UNPROVED_CONTROL_FLOW", pc, "branch inside a grouped round")
  for header, (tail, _cnt) in loops.items():
    if header <= start < tail and pos == tail - 1 and tail < len(forms) and forms[tail] == "bne":
      _fail("CU_UNPROVED_CONTROL_FLOW", pc, "loop backedge exits the middle of a grouped round")


def _check_vset(word: int, form: str, want_vtype: int, label: str, pc: int) -> None:
  if form != "vsetivli":
    _fail("CU_VECTOR_MODE", pc, f"missing {label} vsetivli restore, got {form}")
  if _rd(word) != 0:
    _fail("CU_VECTOR_MODE", pc, f"{label} vsetivli must write rd=x0")
  vtype = (word >> 20) & 0x3FF
  vl = _rs1(word)
  if vtype != want_vtype or vl != GROUPED_VL:
    _fail(
      "CU_VECTOR_MODE",
      pc,
      f"expected {label} (vtype={want_vtype:#x}, VL={GROUPED_VL}), got vtype={vtype:#x}, VL={vl}",
    )


def _check_forbidden_helper_or_branch(
  pos: int, start: int, forms: Sequence[str], loops: Mapping[int, tuple[int, int]]
) -> None:
  _check_no_internal_branch(pos, start, forms, loops)
  if pos >= len(forms):
    _fail("CU_GROUPED_ORDER", 4 * pos, "truncated grouped round")
  op = forms[pos]
  if op.startswith("nexus.") and op != _SELECT:
    _fail("CU_GROUPED_ORDER", 4 * pos, f"unexpected helper {op} inside grouped round")


def _parse_read4(
  words: Sequence[int],
  forms: Sequence[str],
  pos: int,
  start: int,
  loops: Mapping[int, tuple[int, int]],
  tracker: LiveGroupTracker,
  loop_counter: int | None,
) -> tuple[int, int, tuple[int, ...], tuple[int, ...], set[int]]:
  """Parse READ4: 4 vle16.v C loads at offsets (0, 16, 32, 48) advancing c_ptr by +64."""
  _check_forbidden_helper_or_branch(pos, start, forms, loops)
  if forms[pos] != "vle16.v":
    if forms[pos] in _SCALAR_SETUP_OPS or forms[pos] == "msetmtype":
      _fail("CU_GROUPED_ORDER", 4 * pos, "unexpected PAIR where READ4 was expected")
    _fail("CU_GROUPED_ORDER", 4 * pos, f"expected READ4 vle16.v, got {forms[pos]}")

  c_ptr_reg = _rs1(words[pos])
  if c_ptr_reg in (0, 2) or (loop_counter is not None and c_ptr_reg == loop_counter):
    _fail("CU_DATA_PROVENANCE", 4 * pos, f"invalid C pointer register x{c_ptr_reg}")

  # Symbolic pointer map: gpr -> (base_reg, byte_offset)
  ptr_state: dict[int, tuple[int, int]] = {c_ptr_reg: (c_ptr_reg, 0)}
  load_indices: list[int] = []
  c_regs: list[int] = []
  scratch: set[int] = set()

  while len(load_indices) < 4:
    _check_forbidden_helper_or_branch(pos, start, forms, loops)
    op = forms[pos]
    w = words[pos]
    pc = 4 * pos
    if op == "vle16.v":
      rs = _rs1(w)
      derived = ptr_state.get(rs)
      want_off = 16 * len(load_indices)
      if derived is None or derived != (c_ptr_reg, want_off):
        _fail(
          "CU_DATA_PROVENANCE",
          pc,
          f"READ4 load {len(load_indices)} must read C pointer x{c_ptr_reg}+{want_off}",
        )
      rd = _rd(w)
      q = len(load_indices)
      tracker.write(rd, 1, "cRaw", q, pc, stripe=q)
      load_indices.append(pos)
      c_regs.append(rd)
      pos += 1
      # Consume any immediately following pointer-advance addi instructions.
      while pos < len(forms) and forms[pos] == "addi":
        _check_no_internal_branch(pos, start, forms, loops)
        aw = words[pos]
        ard, ars, aimm = _rd(aw), _rs1(aw), _imm12(aw)
        if ard == 2 or (loop_counter is not None and ard == loop_counter):
          _fail("CU_GROUPED_ORDER", 4 * pos, f"READ4 cannot write reserved register x{ard}")
        if ard == 0 or ars not in ptr_state:
          _fail("CU_DATA_PROVENANCE", 4 * pos, "unexpected addi inside READ4")
        base, off = ptr_state[ars]
        ptr_state[ard] = (base, off + aimm)
        if ard != c_ptr_reg:
          scratch.add(ard)
        pos += 1
        if len(load_indices) == 4 and ptr_state.get(c_ptr_reg) == (c_ptr_reg, 64):
          break
    else:
      _fail("CU_GROUPED_ORDER", pc, f"expected vle16.v in READ4, got {op}")

  if ptr_state.get(c_ptr_reg) != (c_ptr_reg, 64):
    _fail("CU_DATA_PROVENANCE", 4 * (pos - 1), "READ4 must advance C pointer by exactly +64 bytes")
  return pos, c_ptr_reg, tuple(load_indices), tuple(c_regs), scratch


def _parse_wide4(
  words: Sequence[int],
  forms: Sequence[str],
  pos: int,
  start: int,
  loops: Mapping[int, tuple[int, int]],
  tracker: LiveGroupTracker,
  c_regs: Sequence[int],
) -> tuple[int, tuple[int, ...], tuple[int, ...], tuple[int, ...], tuple[int, ...]]:
  """Parse WIDE4: 4 consecutive (vzext.vf2, vsll.vi 16) pairs."""
  zext_indices: list[int] = []
  shift_indices: list[int] = []
  zext_regs: list[int] = []
  wide_regs: list[int] = []
  for q in range(4):
    _check_forbidden_helper_or_branch(pos, start, forms, loops)
    if forms[pos] != "vzext.vf2":
      _fail("CU_GROUPED_ORDER", 4 * pos, f"expected WIDE4[{q}] vzext.vf2, got {forms[pos]}")
    zw = words[pos]
    zpc = 4 * pos
    if not (zw & (1 << 25)):
      _fail("CU_UNPROVED_INSTRUCTION", zpc, "masked vzext.vf2 is forbidden")
    z_src = _rs2(zw)
    z_dst = _rd(zw)
    if z_src != c_regs[q]:
      _fail("CU_DATA_PROVENANCE", zpc, f"WIDE4[{q}] vzext must consume stripe {q} C reg v{c_regs[q]}")
    tracker.consume(z_src, 1, "cRaw", q, zpc)
    tracker.write(z_dst, 2, "zextTmp", q, zpc, stripe=q)
    zext_indices.append(pos)
    zext_regs.append(z_dst)
    pos += 1

    _check_forbidden_helper_or_branch(pos, start, forms, loops)
    if forms[pos] != "vsll.vi":
      _fail("CU_GROUPED_ORDER", 4 * pos, f"expected WIDE4[{q}] vsll.vi, got {forms[pos]}")
    sw = words[pos]
    spc = 4 * pos
    if not (sw & (1 << 25)) or _rs1(sw) != 16:
      _fail("CU_UNPROVED_INSTRUCTION", spc, "vsll.vi must be unmasked with shift amount 16")
    s_src = _rs2(sw)
    s_dst = _rd(sw)
    if s_src != z_dst:
      _fail("CU_DATA_PROVENANCE", spc, f"WIDE4[{q}] vsll.vi must consume fresh vzext v{z_dst}")
    tracker.consume(s_src, 2, "zextTmp", q, spc)
    tracker.write(s_dst, 2, "wideVal", q, spc, stripe=q)
    shift_indices.append(pos)
    wide_regs.append(s_dst)
    pos += 1

  return pos, tuple(zext_indices), tuple(shift_indices), tuple(zext_regs), tuple(wide_regs)


def _eval_scalar_const(op: str, word: int, consts: dict[int, int], pc: int) -> int | None:
  if op == "lui":
    return word & 0xFFFFF000
  rs1 = _rs1(word)
  if op == "addi":
    if rs1 not in consts:
      return None
    val = consts[rs1] + _imm12(word)
    if not 0 <= val <= _U32_MASK:
      _fail("CU_MATRIX_MODE", pc, "wrapped scalar constant in PAIR setup")
    return val
  rs2 = _rs2(word)
  if op == "add":
    if rs1 not in consts or rs2 not in consts:
      return None
    val = consts[rs1] + consts[rs2]
    if not 0 <= val <= _U32_MASK:
      _fail("CU_MATRIX_MODE", pc, "wrapped scalar constant in PAIR setup")
    return val
  if op == "xor":
    if rs1 == rs2:
      return 0
    if rs1 not in consts or rs2 not in consts:
      return None
    return consts[rs1] ^ consts[rs2]
  if op == "slli":
    if rs1 not in consts:
      return None
    val = consts[rs1] << rs2
    if not 0 <= val <= _U32_MASK:
      _fail("CU_MATRIX_MODE", pc, "wrapped scalar constant in PAIR setup")
    return val
  return None


def _parse_pair(
  words: Sequence[int],
  forms: Sequence[str],
  pos: int,
  start: int,
  loops: Mapping[int, tuple[int, int]],
  tracker: LiveGroupTracker,
  allowed_pair_ops: Sequence[int] | None,
  loop_counter: int | None,
  forbidden_clobber: set[int],
) -> tuple[
  int, tuple[int, int], tuple[int, ...], tuple[int, int], tuple[int, int], int, int, int, set[int]
]:
  """Parse PAIR: BF16-MAC-TK2 + TN=16, 8 TK2 m2 loads, and 2 adjacent SELECT->VTFMM_ALT."""
  consts: dict[int, int] = {0: 0}
  scratch: set[int] = set()

  def consume_scalar_setup(stop_op: str) -> None:
    nonlocal pos
    while True:
      _check_forbidden_helper_or_branch(pos, start, forms, loops)
      op = forms[pos]
      w = words[pos]
      pc = 4 * pos
      if op == stop_op:
        return
      if op not in _SCALAR_SETUP_OPS:
        if op == "vle16.v" and stop_op == "msetmtype":
          _fail("CU_GROUPED_ORDER", pc, "unexpected READ4/vle16.v where PAIR msetmtype setup was expected")
        if op == "vfmax.vv" and stop_op == "msetmtype":
          _fail("CU_GROUPED_ORDER", pc, "unexpected MAX4 where PAIR was expected")
        _fail("CU_MATRIX_MODE", pc, f"expected {stop_op} setup in PAIR, got {op}")
      rd = _rd(w)
      if rd == 2 or (loop_counter is not None and rd == loop_counter) or rd in forbidden_clobber:
        _fail("CU_DATA_PROVENANCE", pc, f"PAIR scalar setup clobbers protected register x{rd}")
      val = _eval_scalar_const(op, w, consts, pc)
      if rd:
        scratch.add(rd)
        if val is None:
          consts.pop(rd, None)
        else:
          consts[rd] = val
      pos += 1

  consume_scalar_setup("msetmtype")
  msetmtype_idx = pos
  mw = words[pos]
  mpc = 4 * pos
  mtype_val = consts.get(_rs1(mw))
  vtype_val = consts.get(_rs2(mw))
  if mtype_val != GROUPED_TK2_MTYPE or vtype_val != GROUPED_TK2_VTYPE:
    _fail(
      "CU_MATRIX_MODE",
      mpc,
      f"PAIR msetmtype must set BF16-MAC-TK2 ({GROUPED_TK2_MTYPE}, {GROUPED_TK2_VTYPE}), "
      f"got ({mtype_val}, {vtype_val})",
    )
  pos += 1

  consume_scalar_setup("msettn")
  msettn_idx = pos
  tw = words[pos]
  tpc = 4 * pos
  if _rd(tw) != 0 or consts.get(_rs1(tw)) != GROUPED_TK2_TN:
    _fail(
      "CU_MATRIX_MODE",
      tpc,
      f"PAIR msettn must write rd=x0 with TN={GROUPED_TK2_TN}, "
      f"got rd=x{_rd(tw)}, tn={consts.get(_rs1(tw))}",
    )
  pos += 1

  # 8 TK2 m2 vle16.v loads interleaved only with addi pointer updates.
  ptr_state: dict[int, tuple[int, int]] = {}
  base_ptrs: list[int] = []
  load_indices: list[int] = []
  load_provenance: dict[int, tuple[int, int]] = {}  # vreg -> (ptr_reg, byte_offset)
  seen_offsets: dict[int, set[int]] = {}
  ptr_scratch: set[int] = set()

  while len(load_indices) < 8:
    _check_forbidden_helper_or_branch(pos, start, forms, loops)
    op = forms[pos]
    w = words[pos]
    pc = 4 * pos
    if op == "vle16.v":
      rs = _rs1(w)
      if rs in (0, 2) or (loop_counter is not None and rs == loop_counter):
        _fail("CU_OPERAND_SOURCE", pc, f"invalid PAIR load pointer x{rs}")
      if rs in ptr_state:
        base, off = ptr_state[rs]
      else:
        if rs in scratch or rs in forbidden_clobber:
          _fail("CU_OPERAND_SOURCE", pc, f"PAIR load pointer x{rs} aliases scratch or C/Y pointer")
        base, off = rs, 0
        ptr_state[rs] = (rs, 0)
        if rs not in base_ptrs:
          base_ptrs.append(rs)
          seen_offsets[rs] = set()
      if len(base_ptrs) > 2:
        _fail("CU_OPERAND_SOURCE", pc, "PAIR loads must use exactly two distinct A/B input pointers")
      if off not in (0, 32, 64, 96) or off in seen_offsets[base]:
        _fail("CU_OPERAND_SOURCE", pc, f"PAIR load uses invalid or duplicate offset {off} on x{base}")
      seen_offsets[base].add(off)
      rd = _rd(w)
      tracker.write(rd, 2, "pairInput", (base, off), pc)
      load_provenance[rd] = (base, off)
      load_indices.append(pos)
      pos += 1
      while pos < len(forms) and forms[pos] == "addi":
        _check_no_internal_branch(pos, start, forms, loops)
        aw = words[pos]
        ard, ars, aimm = _rd(aw), _rs1(aw), _imm12(aw)
        if ard in (0, 2) or (loop_counter is not None and ard == loop_counter) or ard in forbidden_clobber:
          _fail("CU_DATA_PROVENANCE", 4 * pos, f"PAIR pointer update clobbers protected register x{ard}")
        if ars not in ptr_state:
          if ars in scratch or ars in forbidden_clobber or ars in (0, 2):
            _fail("CU_OPERAND_SOURCE", 4 * pos, f"unexpected addi source x{ars} inside PAIR")
          ptr_state[ars] = (ars, 0)
          if ars not in base_ptrs:
            base_ptrs.append(ars)
            seen_offsets[ars] = set()
        if len(base_ptrs) > 2:
          _fail("CU_OPERAND_SOURCE", 4 * pos, "PAIR loads must use exactly two distinct A/B input pointers")
        sbase, soff = ptr_state[ars]
        ptr_state[ard] = (sbase, soff + aimm)
        if ard not in base_ptrs:
          ptr_scratch.add(ard)
        pos += 1
    else:
      _fail("CU_GROUPED_ORDER", pc, f"expected PAIR vle16.v ({len(load_indices)}/8), got {op}")

  if len(base_ptrs) != 2:
    _fail(
      "CU_OPERAND_SOURCE", 4 * load_indices[-1], "PAIR must load both A and B sides from distinct pointers"
    )
  for p in base_ptrs:
    if seen_offsets[p] != {0, 32, 64, 96}:
      _fail("CU_OPERAND_SOURCE", 4 * load_indices[-1], f"PAIR side x{p} missing K-row loads")
    if ptr_state.get(p) != (p, 128):
      _fail(
        "CU_OPERAND_SOURCE", 4 * load_indices[-1], f"PAIR pointer x{p} must advance by exactly +128 bytes"
      )
  if any(p in scratch for p in base_ptrs):
    _fail("CU_OPERAND_SOURCE", 4 * load_indices[0], "PAIR mode setup clobbered an A/B pointer register")

  # Two adjacent SELECT -> VTFMM_ALT pairs.
  select_indices: list[int] = []
  mac_indices: list[int] = []
  pair_op: int | None = None
  a_ptr_reg: int | None = None
  b_ptr_reg: int | None = None

  for k_pair in range(2):
    _check_forbidden_helper_or_branch(pos, start, forms, loops)
    if forms[pos] != _SELECT:
      _fail("CU_SELECT_PENDING", 4 * pos, f"expected adjacent SELECT before MAC {k_pair}, got {forms[pos]}")
    sw = words[pos]
    spc = 4 * pos
    if _rd(sw) != 0 or ((sw >> 12) & 7) != 5:
      _fail("CU_SELECT_PENDING", spc, "SELECT must use csrrwi x0, select, uimm")
    op_row = _rs1(sw)
    if allowed_pair_ops is not None and op_row not in allowed_pair_ops:
      _fail(
        "CU_OPERAND_SOURCE", spc, f"PAIR SELECT operation {op_row} not in allowed {tuple(allowed_pair_ops)}"
      )
    if pair_op is None:
      pair_op = op_row
    elif pair_op != op_row:
      _fail("CU_OPERAND_SOURCE", spc, f"PAIR SELECT mismatch: {op_row} != {pair_op}")
    select_indices.append(pos)
    pos += 1

    _check_no_internal_branch(pos, start, forms, loops)
    if pos >= len(forms) or forms[pos] != "vtfmm.alt.tvv":
      _fail("CU_SELECT_PENDING", 4 * pos, "only immediately adjacent vtfmm.alt.tvv may consume SELECT")
    vw = words[pos]
    vpc = 4 * pos
    mt = (vw >> 8) & 15
    if mt != 0:
      _fail("CU_MATRIX_MODE", vpc, f"PAIR MAC must target mt0, got mt{mt}")
    vs2 = _rs2(vw)
    vs1 = _rs1(vw)
    if vs2 % 2 != 0 or vs1 % 2 != 0 or vs2 > 26 or vs1 > 26:
      _fail("CU_VECTOR_GROUP", vpc, f"misaligned or out-of-range MAC operands vs2=v{vs2}, vs1=v{vs1}")
    a_regs = (vs2, vs2 + 4)
    b_regs = (vs1, vs1 + 4)
    if not set(a_regs).isdisjoint(b_regs):
      _fail("CU_OPERAND_SOURCE", vpc, "MAC A and B operand groups must be disjoint")

    a0 = load_provenance.get(a_regs[0])
    b0 = load_provenance.get(b_regs[0])
    if a0 is None or b0 is None or a0[0] == b0[0]:
      _fail("CU_OPERAND_SOURCE", vpc, "MAC must consume distinct loaded A and B operand groups")
    if k_pair == 0:
      a_ptr_reg, b_ptr_reg = a0[0], b0[0]
    assert a_ptr_reg is not None and b_ptr_reg is not None
    base_off = 64 * k_pair
    tracker.consume(a_regs[0], 2, "pairInput", (a_ptr_reg, base_off), vpc, error_code="CU_OPERAND_SOURCE")
    tracker.consume(
      a_regs[1], 2, "pairInput", (a_ptr_reg, base_off + 32), vpc, error_code="CU_OPERAND_SOURCE"
    )
    tracker.consume(b_regs[0], 2, "pairInput", (b_ptr_reg, base_off), vpc, error_code="CU_OPERAND_SOURCE")
    tracker.consume(
      b_regs[1], 2, "pairInput", (b_ptr_reg, base_off + 32), vpc, error_code="CU_OPERAND_SOURCE"
    )
    mac_indices.append(pos)
    pos += 1

  assert pair_op is not None and a_ptr_reg is not None and b_ptr_reg is not None
  return (
    pos,
    (msetmtype_idx, msettn_idx),
    tuple(load_indices),
    (select_indices[0], select_indices[1]),
    (mac_indices[0], mac_indices[1]),
    pair_op,
    a_ptr_reg,
    b_ptr_reg,
    scratch | ptr_scratch,
  )


def _parse_max4(
  words: Sequence[int],
  forms: Sequence[str],
  pos: int,
  start: int,
  loops: Mapping[int, tuple[int, int]],
  tracker: LiveGroupTracker,
  wide_regs: Sequence[int],
) -> tuple[int, tuple[int, ...], tuple[int, ...]]:
  """Parse MAX4: 4 consecutive vfmax.vv instructions consuming wideVal[q] and +0."""
  relu_indices: list[int] = []
  max_regs: list[int] = []
  for q in range(4):
    _check_forbidden_helper_or_branch(pos, start, forms, loops)
    if forms[pos] != "vfmax.vv":
      _fail("CU_GROUPED_ORDER", 4 * pos, f"expected MAX4[{q}] vfmax.vv, got {forms[pos]}")
    mw = words[pos]
    mpc = 4 * pos
    vs2 = _rs2(mw)
    vs1 = _rs1(mw)
    rd = _rd(mw)
    if vs1 % 2 != 0 or vs1 + 2 > 32:
      _fail("CU_VECTOR_GROUP", mpc, f"vfmax.vv +0 operand v{vs1} must be an aligned m2 group")
    tracker.bind_zero(vs1, mpc)
    if vs2 != wide_regs[q]:
      _fail(
        "CU_DATA_PROVENANCE", mpc, f"MAX4[{q}] vfmax.vv vs2 must consume stripe {q} wide v{wide_regs[q]}"
      )
    tracker.consume(vs2, 2, "wideVal", q, mpc)
    tracker.write(rd, 2, "maxVal", q, mpc, stripe=q)
    relu_indices.append(pos)
    max_regs.append(rd)
    pos += 1
  return pos, tuple(relu_indices), tuple(max_regs)


def _parse_store4(
  words: Sequence[int],
  forms: Sequence[str],
  pos: int,
  start: int,
  loops: Mapping[int, tuple[int, int]],
  tracker: LiveGroupTracker,
  max_regs: Sequence[int],
  loop_counter: int | None,
  forbidden_ptrs: set[int],
) -> tuple[int, int, tuple[int, ...], tuple[int, ...], tuple[int, ...], set[int]]:
  """Parse STORE4: 4 paired (vfncvtbf16.f.f.w, vse16.v) + pointer advance (+64 total)."""
  narrow_indices: list[int] = []
  store_indices: list[int] = []
  narrow_regs: list[int] = []
  y_ptr_reg: int | None = None
  ptr_state: dict[int, tuple[int, int]] = {}
  scratch: set[int] = set()

  for q in range(4):
    _check_forbidden_helper_or_branch(pos, start, forms, loops)
    if forms[pos] != "vfncvtbf16.f.f.w":
      _fail("CU_GROUPED_ORDER", 4 * pos, f"expected STORE4[{q}] vfncvtbf16.f.f.w, got {forms[pos]}")
    nw = words[pos]
    npc = 4 * pos
    n_src = _rs2(nw)
    n_dst = _rd(nw)
    if n_src != max_regs[q]:
      _fail("CU_DATA_PROVENANCE", npc, f"STORE4[{q}] narrow must consume stripe {q} max v{max_regs[q]}")
    tracker.consume(n_src, 2, "maxVal", q, npc)
    tracker.write(n_dst, 1, "narrowVal", q, npc, stripe=q)
    narrow_indices.append(pos)
    narrow_regs.append(n_dst)
    pos += 1

    _check_forbidden_helper_or_branch(pos, start, forms, loops)
    if forms[pos] != "vse16.v":
      # Distinguish early reuse of live narrowed register (e.g. v1) from pure schedule error.
      if forms[pos] == "vfncvtbf16.f.f.w":
        next_dst = _rd(words[pos])
        next_mask = _group_mask(next_dst, 1, 4 * pos)
        for entry in tracker.live.values():
          if next_mask & entry.mask:
            _fail(
              "CU_VECTOR_GROUP",
              4 * pos,
              f"early reuse of live register v{next_dst} before STORE4[{q}] vse16.v consumes it",
            )
      _fail("CU_GROUPED_ORDER", 4 * pos, f"expected STORE4[{q}] vse16.v, got {forms[pos]}")
    sw = words[pos]
    spc = 4 * pos
    s_val = _rd(sw)
    s_ptr = _rs1(sw)
    if s_val != n_dst:
      _fail("CU_DATA_PROVENANCE", spc, f"STORE4[{q}] vse16.v must store narrowed reg v{n_dst}")
    tracker.consume(s_val, 1, "narrowVal", q, spc)
    if y_ptr_reg is None:
      if s_ptr in (0, 2) or (loop_counter is not None and s_ptr == loop_counter) or s_ptr in forbidden_ptrs:
        _fail("CU_DATA_PROVENANCE", spc, f"invalid or aliased Y pointer register x{s_ptr}")
      y_ptr_reg = s_ptr
      ptr_state[y_ptr_reg] = (y_ptr_reg, 0)
    derived = ptr_state.get(s_ptr)
    if derived is None or derived != (y_ptr_reg, 16 * q):
      _fail("CU_DATA_PROVENANCE", spc, f"STORE4[{q}] must write Y pointer x{y_ptr_reg}+{16 * q}")
    store_indices.append(pos)
    pos += 1

    while (
      pos < len(forms)
      and forms[pos] == "addi"
      and not (q == 3 and ptr_state.get(y_ptr_reg) == (y_ptr_reg, 64))
    ):
      _check_no_internal_branch(pos, start, forms, loops)
      aw = words[pos]
      ard, ars, aimm = _rd(aw), _rs1(aw), _imm12(aw)
      if ard == 2 or (loop_counter is not None and ard == loop_counter):
        if (
          q == 3 and loop_counter is not None and ard == loop_counter and ars == loop_counter and aimm == -1
        ):
          break  # Loop countdown decrement immediately follows the round.
        _fail("CU_GROUPED_ORDER", 4 * pos, f"STORE4 cannot write reserved register x{ard}")
      if ard == 0 or ars not in ptr_state:
        if q == 3 and ptr_state.get(y_ptr_reg) == (y_ptr_reg, 64):
          break
        _fail("CU_DATA_PROVENANCE", 4 * pos, "unexpected addi inside STORE4")
      base, off = ptr_state[ars]
      ptr_state[ard] = (base, off + aimm)
      if ard != y_ptr_reg:
        scratch.add(ard)
      pos += 1
      if q == 3 and ptr_state.get(y_ptr_reg) == (y_ptr_reg, 64):
        break

  assert y_ptr_reg is not None
  if ptr_state.get(y_ptr_reg) != (y_ptr_reg, 64):
    _fail("CU_DATA_PROVENANCE", 4 * (pos - 1), "STORE4 must advance Y pointer by exactly +64 bytes")
  return pos, y_ptr_reg, tuple(narrow_indices), tuple(store_indices), tuple(narrow_regs), scratch


def grouped_round(
  words: Sequence[int],
  forms: Sequence[str],
  start: int,
  plan: GroupedPlan,
  *,
  loops: Mapping[int, tuple[int, int]] | None = None,
  zero_reg: int | None = None,
  allowed_pair_ops: Sequence[int] | None = GROUPED_PAIR_OPS,
  initial_live: Mapping[int, tuple[int, str]] | None = None,
  loop_counter: int | None = None,
  round_id: int | None = None,
) -> GroupedRound:
  """Pure recognizer & prover for one complete V2-L or V2-X grouped round starting at `start`."""
  checked = require_grouped_plan(plan)
  if len(words) != len(forms) or not 0 <= start < len(words):
    _fail("CU_GROUPED_ORDER", 4 * max(start, 0), "invalid grouped round start offset")
  loop_map = loops or {}
  tracker = LiveGroupTracker(zero_reg=zero_reg)
  if initial_live:
    for reg, (width, kind) in initial_live.items():
      if kind != "zeroConst":
        _fail(
          "CU_VECTOR_GROUP", 4 * start, f"unclosed live {kind} at v{reg} (width {width}) on round entry"
        )

  pos = start
  stage_spans: dict[str, tuple[int, int]] = {}
  configs: list[tuple[int, str]] = []
  all_scratch: set[int] = set()

  if checked.order == "V2-L":
    # PAIR -> E16 -> READ4 -> E32 -> WIDE4 -> MAX4 -> E16 -> STORE4
    pair_start = pos
    (pos, pair_mset, pair_loads, pair_selects, pair_macs, pair_op, pair_a_ptr, pair_b_ptr, pair_scratch) = (
      _parse_pair(words, forms, pos, start, loop_map, tracker, allowed_pair_ops, loop_counter, set())
    )
    stage_spans["PAIR"] = (pair_start, pos)
    all_scratch |= pair_scratch

    _check_forbidden_helper_or_branch(pos, start, forms, loop_map)
    _check_vset(words[pos], forms[pos], GROUPED_E16_VTYPE, "E16", 4 * pos)
    stage_spans["E16_read"] = (pos, pos + 1)
    configs.append((pos, "E16"))
    pos += 1

    read_start = pos
    pos, c_ptr, c_load_idxs, c_regs, read_scratch = _parse_read4(
      words, forms, pos, start, loop_map, tracker, loop_counter
    )
    stage_spans["READ4"] = (read_start, pos)
    if c_ptr in (pair_a_ptr, pair_b_ptr) or c_ptr in pair_scratch:
      _fail("CU_DATA_PROVENANCE", 4 * c_load_idxs[0], f"C pointer x{c_ptr} aliases PAIR pointer or scratch")
    all_scratch |= read_scratch

    _check_forbidden_helper_or_branch(pos, start, forms, loop_map)
    _check_vset(words[pos], forms[pos], GROUPED_E32_VTYPE, "E32", 4 * pos)
    stage_spans["E32"] = (pos, pos + 1)
    configs.append((pos, "E32"))
    pos += 1

    wide_start = pos
    pos, zext_idxs, shift_idxs, zext_regs, wide_regs = _parse_wide4(
      words, forms, pos, start, loop_map, tracker, c_regs
    )
    stage_spans["WIDE4"] = (wide_start, pos)

    _check_forbidden_helper_or_branch(pos, start, forms, loop_map)
    if forms[pos] in _SCALAR_SETUP_OPS or forms[pos] == "msetmtype":
      _fail("CU_GROUPED_ORDER", 4 * pos, "V2-X PAIR found after WIDE4 under V2-L plan")
    max_start = pos
    pos, relu_idxs, max_regs = _parse_max4(words, forms, pos, start, loop_map, tracker, wide_regs)
    stage_spans["MAX4"] = (max_start, pos)
  else:
    # V2-X: READ4 -> E32 -> WIDE4 -> PAIR -> E32 -> MAX4 -> E16 -> STORE4
    read_start = pos
    pos, c_ptr, c_load_idxs, c_regs, read_scratch = _parse_read4(
      words, forms, pos, start, loop_map, tracker, loop_counter
    )
    stage_spans["READ4"] = (read_start, pos)
    all_scratch |= read_scratch

    _check_forbidden_helper_or_branch(pos, start, forms, loop_map)
    _check_vset(words[pos], forms[pos], GROUPED_E32_VTYPE, "E32", 4 * pos)
    stage_spans["E32_wide"] = (pos, pos + 1)
    configs.append((pos, "E32"))
    pos += 1

    wide_start = pos
    pos, zext_idxs, shift_idxs, zext_regs, wide_regs = _parse_wide4(
      words, forms, pos, start, loop_map, tracker, c_regs
    )
    stage_spans["WIDE4"] = (wide_start, pos)

    pair_start = pos
    (pos, pair_mset, pair_loads, pair_selects, pair_macs, pair_op, pair_a_ptr, pair_b_ptr, pair_scratch) = (
      _parse_pair(words, forms, pos, start, loop_map, tracker, allowed_pair_ops, loop_counter, {c_ptr})
    )
    stage_spans["PAIR"] = (pair_start, pos)
    all_scratch |= pair_scratch

    _check_forbidden_helper_or_branch(pos, start, forms, loop_map)
    _check_vset(words[pos], forms[pos], GROUPED_E32_VTYPE, "E32", 4 * pos)
    stage_spans["E32_max"] = (pos, pos + 1)
    configs.append((pos, "E32"))
    pos += 1

    max_start = pos
    pos, relu_idxs, max_regs = _parse_max4(words, forms, pos, start, loop_map, tracker, wide_regs)
    stage_spans["MAX4"] = (max_start, pos)

  _check_forbidden_helper_or_branch(pos, start, forms, loop_map)
  _check_vset(words[pos], forms[pos], GROUPED_E16_VTYPE, "E16", 4 * pos)
  stage_spans["E16_store"] = (pos, pos + 1)
  configs.append((pos, "E16"))
  pos += 1

  store_start = pos
  pos, y_ptr, narrow_idxs, store_idxs, narrow_regs, store_scratch = _parse_store4(
    words,
    forms,
    pos,
    start,
    loop_map,
    tracker,
    max_regs,
    loop_counter,
    {c_ptr, pair_a_ptr, pair_b_ptr} | all_scratch,
  )
  stage_spans["STORE4"] = (store_start, pos)
  all_scratch |= store_scratch

  if y_ptr in (c_ptr, pair_a_ptr, pair_b_ptr):
    _fail("CU_DATA_PROVENANCE", 4 * store_idxs[0], f"Y pointer x{y_ptr} aliases C or PAIR pointer")
  if any(p in all_scratch for p in (c_ptr, y_ptr, pair_a_ptr, pair_b_ptr)):
    _fail("CU_DATA_PROVENANCE", 4 * start, "pointer register clobbered by round scratch")

  tracker.assert_clean(4 * pos)
  assert tracker.zero_reg is not None
  zreg = tracker.zero_reg

  stripes = tuple(
    GroupedStripe(
      stripe=q,
      c_load=c_load_idxs[q],
      zext=zext_idxs[q],
      shift=shift_idxs[q],
      relu=relu_idxs[q],
      narrow=narrow_idxs[q],
      y_store=store_idxs[q],
      c_reg=c_regs[q],
      zext_reg=zext_regs[q],
      wide_reg=wide_regs[q],
      max_reg=max_regs[q],
      narrow_reg=narrow_regs[q],
    )
    for q in range(4)
  )

  roles: dict[int, GroupedInstructionRole] = {}
  for cfg_idx, cfg_name in configs:
    role = "e16_config" if cfg_name == "E16" else "e32_config"
    roles[cfg_idx] = GroupedInstructionRole(cfg_idx, role, round_id, None, None, None, zreg)
  roles[pair_mset[0]] = GroupedInstructionRole(
    pair_mset[0], "pair_msetmtype", round_id, None, None, None, zreg
  )
  roles[pair_mset[1]] = GroupedInstructionRole(
    pair_mset[1], "pair_msettn", round_id, None, None, None, zreg
  )
  for slot_idx, p_idx in enumerate(pair_loads):
    roles[p_idx] = GroupedInstructionRole(p_idx, "pair_load", round_id, None, slot_idx, 2, zreg)
  for k_idx, sel_idx in enumerate(pair_selects):
    roles[sel_idx] = GroupedInstructionRole(sel_idx, "pair_select", round_id, None, k_idx, None, zreg)
  for k_idx, mac_idx in enumerate(pair_macs):
    roles[mac_idx] = GroupedInstructionRole(mac_idx, "pair_mac", round_id, None, k_idx, None, zreg)
  for st in stripes:
    roles[st.c_load] = GroupedInstructionRole(st.c_load, "c_load", round_id, st.stripe, None, 1, zreg)
    roles[st.zext] = GroupedInstructionRole(st.zext, "zext", round_id, st.stripe, None, 2, zreg)
    roles[st.shift] = GroupedInstructionRole(st.shift, "shift", round_id, st.stripe, None, 2, zreg)
    roles[st.relu] = GroupedInstructionRole(st.relu, "relu", round_id, st.stripe, None, 2, zreg)
    roles[st.narrow] = GroupedInstructionRole(st.narrow, "narrow", round_id, st.stripe, None, 1, zreg)
    roles[st.y_store] = GroupedInstructionRole(st.y_store, "y_store", round_id, st.stripe, None, 1, zreg)

  return GroupedRound(
    order=checked.order,
    start=start,
    end=pos,
    stage_spans=MappingProxyType(stage_spans),
    stripes=stripes,
    zero_reg=zreg,
    configs=tuple(configs),
    pair_mset=pair_mset,
    pair_loads=pair_loads,
    pair_selects=pair_selects,
    pair_macs=pair_macs,
    pair_operation=pair_op,
    c_ptr_reg=c_ptr,
    y_ptr_reg=y_ptr,
    pair_a_ptr_reg=pair_a_ptr,
    pair_b_ptr_reg=pair_b_ptr,
    scratch_regs=frozenset(all_scratch),
    roles=MappingProxyType(roles),
  )


def _match_contiguous_stripe(
  words: Sequence[int], forms: Sequence[str], start: int, loops: Mapping[int, tuple[int, int]]
) -> ContiguousStripe | None:
  """Recognize an intact legacy 8-instruction contiguous integer widening stripe."""
  end = start + len(_WIDEN_STRIPE)
  if start < 0 or end > len(forms) or tuple(forms[start:end]) != _WIDEN_STRIPE:
    return None
  if any(idx in loops for idx in range(start + 1, end)):
    _fail("CU_UNPROVED_CONTROL_FLOW", 4 * start, "branch into a contiguous integer widening stripe")
  load, wide, extend, shift, maximum, narrow, convert, store = words[start:end]
  pc = 4 * start
  lanes = _rs1(wide)
  if (
    _rd(wide) != 0
    or _rd(narrow) != 0
    or not 1 <= lanes <= 8
    or (wide >> 20) & 0x3FF != GROUPED_E32_VTYPE
    or (narrow >> 20) & 0x3FF != GROUPED_E16_VTYPE
    or _rs1(narrow) != lanes
  ):
    _fail("CU_VECTOR_MODE", pc, "contiguous stripe requires e32,m2 then e16,m1 with equal nonempty VL")
  if not (extend & (1 << 25)) or not (shift & (1 << 25)) or _rs1(shift) != 16:
    _fail("CU_UNPROVED_INSTRUCTION", pc, "contiguous stripe requires unmasked vzext.vf2 and vsll.vi 16")
  for producer, consumer in ((load, extend), (extend, shift), (shift, maximum), (maximum, convert)):
    if _rd(producer) != _rs2(consumer):
      _fail("CU_DATA_PROVENANCE", pc, "disconnected contiguous integer widening stripe")
  if _rd(convert) != _rd(store):
    _fail("CU_DATA_PROVENANCE", pc, "contiguous stripe store must consume narrowed ReLU result")
  zero_reg = _rs1(maximum)
  used = _group_mask(zero_reg, 2, pc)
  for writer, width in ((load, 1), (extend, 2), (shift, 2), (maximum, 2), (convert, 1)):
    mask = _group_mask(_rd(writer), width, pc)
    if used & mask:
      _fail("CU_VECTOR_GROUP", pc, "overlapping contiguous integer widening groups")
    used |= mask
  return ContiguousStripe(
    start=start,
    end=end,
    vl=lanes,
    c_reg=_rd(load),
    zext_reg=_rd(extend),
    wide_reg=_rd(shift),
    max_reg=_rd(maximum),
    narrow_reg=_rd(convert),
    zero_reg=zero_reg,
  )


_ModeState = tuple[bool, int | None, int | None]  # (matrix_active, vtype, vl)


def _compute_entry_modes(words: Sequence[int], forms: Sequence[str]) -> list[_ModeState]:
  """Linearly track statically active (matrix_active, vtype, vl) before each instruction."""
  modes: list[_ModeState] = []
  state: _ModeState = (False, None, None)
  for w, op in zip(words, forms, strict=True):
    modes.append(state)
    if op == "vsetivli":
      state = (False, (w >> 20) & 0x3FF, _rs1(w))
    elif op == "msetmtype":
      state = (True, None, 0)
    elif op == "msettn":
      state = (True, None, None)
  return modes


def _require_e16_mode(mode: _ModeState, pc: int, what: str) -> None:
  if mode != (False, GROUPED_E16_VTYPE, GROUPED_VL):
    _fail("CU_VECTOR_MODE", pc, f"{what} requires active ordinary e16,m1,ta,ma VL=8 (E16), got {mode}")


def _find_straight_line_start(
  forms: Sequence[str], wide_anchor: int, plan: GroupedPlan, loops: Mapping[int, tuple[int, int]]
) -> int:
  """Locate the start of a straight-line grouped round anchored at its first WIDE4 vzext.vf2."""
  # Walk back past E32.
  e32_idx = wide_anchor - 1
  if e32_idx < 0:
    _fail("CU_GROUPED_ORDER", 4 * wide_anchor, "incomplete grouped round before WIDE4")
  if forms[e32_idx] != "vsetivli":
    _fail("CU_VECTOR_MODE", 4 * e32_idx, f"missing E32 restore before WIDE4, got {forms[e32_idx]}")
  # Walk back past READ4 (4 vle16.v + intervening addi).
  pos = e32_idx - 1
  loads = 0
  while pos >= 0 and loads < 4:
    if forms[pos] == "addi":
      pos -= 1
      continue
    if forms[pos] == "vle16.v":
      loads += 1
      pos -= 1
      continue
    break
  if loads != 4:
    _fail("CU_GROUPED_ORDER", 4 * wide_anchor, f"expected 4 C loads before WIDE4, found {loads}")
  read4_start = pos + 1

  if plan.order == "V2-X":
    # Detect V2-L mistakenly passed under V2-X: if E16 + VTFMM_ALT sits right before READ4,
    # report CU_GROUPED_ORDER rather than a generic mode failure.
    if (
      read4_start >= 2
      and forms[read4_start - 1] == "vsetivli"
      and forms[read4_start - 2] == "vtfmm.alt.tvv"
    ):
      _fail("CU_GROUPED_ORDER", 4 * read4_start, "V2-L round rejected under V2-X plan")
    return read4_start

  # Plan is V2-L: walk back past E16 (optional check if missing -> CU_VECTOR_MODE) and PAIR.
  cursor = read4_start - 1
  if cursor < 0:
    _fail("CU_GROUPED_ORDER", 4 * read4_start, "V2-L requires PAIR and E16 before READ4")
  if forms[cursor] == "vsetivli":
    cursor -= 1
  elif forms[cursor] != "vtfmm.alt.tvv":
    # Could be V2-X (no PAIR before READ4) -> let grouped_round or order check reject cleanly.
    _fail("CU_GROUPED_ORDER", 4 * read4_start, "V2-L requires PAIR -> E16 before READ4")
  # Walk back across PAIR: 2 (SELECT, VTFMM_ALT), 8 vle16.v + addi, msettn + setup, msetmtype + setup.
  if cursor < 3 or forms[cursor] != "vtfmm.alt.tvv":
    _fail("CU_GROUPED_ORDER", 4 * max(cursor, 0), "V2-L requires PAIR ending in VTFMM_ALT before E16")
  # Step back past 2nd and 1st SELECT+MAC (non-adjacent SELECT is diagnosed by grouped_round).
  macs = 0
  while cursor >= 0 and macs < 2:
    if forms[cursor] == "vtfmm.alt.tvv":
      macs += 1
    cursor -= 1
    if cursor >= 0 and forms[cursor] == _SELECT:
      cursor -= 1
  # Step back past 8 PAIR loads + addi.
  pair_loads = 0
  while cursor >= 0 and pair_loads < 8:
    if forms[cursor] == "addi":
      cursor -= 1
      continue
    if forms[cursor] == "vle16.v":
      pair_loads += 1
      cursor -= 1
      continue
    break
  # Step back past msettn + setup + msetmtype + setup (without crossing loop boundaries or other ops).
  seen_msettn = False
  seen_msetmtype = False
  while cursor >= 0:
    if forms[cursor] == "msettn" and not seen_msettn:
      seen_msettn = True
      cursor -= 1
      continue
    if forms[cursor] == "msetmtype" and seen_msettn and not seen_msetmtype:
      seen_msetmtype = True
      cursor -= 1
      continue
    if forms[cursor] in _SCALAR_SETUP_OPS:
      if cursor + 1 in loops:
        break
      cursor -= 1
      continue
    break
  return cursor + 1


def scan_grouped_sites(
  words: Sequence[int],
  forms: Sequence[str],
  loops: Mapping[int, tuple[int, int]],
  plan: GroupedPlan,
  *,
  zero_reg: int | None = None,
  allowed_pair_ops: Sequence[int] | None = GROUPED_PAIR_OPS,
  capability_table: Mapping[str, Any] | None = None,
  check_entry_mode: bool = True,
) -> GroupedProgramSites:
  """Classify every widening/ReLU site into contiguous stripes or grouped rounds of `plan.order`."""
  checked = require_grouped_plan(plan)
  check_widen_capability(capability_table)
  if len(words) != len(forms):
    _fail("CU_GROUPED_ORDER", 0, "words and forms length mismatch")

  entry_modes = _compute_entry_modes(words, forms)
  contiguous: list[ContiguousStripe] = []
  contiguous_sites: set[int] = set()
  roles: dict[int, GroupedInstructionRole] = {}

  # Step 1: Identify intact contiguous legacy stripes outside grouped rounds.
  for i, op in enumerate(forms):
    if op not in WIDEN_FORMS or i in contiguous_sites:
      continue
    stripe = _match_contiguous_stripe(words, forms, i - 2, loops)
    if stripe is None:
      continue
    if check_entry_mode:
      _require_e16_mode(entry_modes[stripe.start], 4 * stripe.start, "contiguous integer stripe")
    contiguous.append(stripe)
    contiguous_sites.update(range(stripe.start, stripe.end))
    c_roles = (
      ("contiguous_c_load", 1),
      ("contiguous_e32", None),
      ("contiguous_zext", 2),
      ("contiguous_shift", 2),
      ("contiguous_relu", 2),
      ("contiguous_e16", None),
      ("contiguous_narrow", 1),
      ("contiguous_y_store", 1),
    )
    for offset, (rname, rwidth) in enumerate(c_roles):
      idx = stripe.start + offset
      roles[idx] = GroupedInstructionRole(idx, rname, None, None, None, rwidth, stripe.zero_reg)

  # Verify loop entry/exit mode invariance for loops containing contiguous stripes.
  for header, (tail, _cnt) in loops.items():
    if check_entry_mode and any(header <= cs.start < tail for cs in contiguous):
      _require_e16_mode(entry_modes[header], 4 * header, "contiguous stripe loop entry")
      _require_e16_mode(entry_modes[tail], 4 * tail, "contiguous stripe loop exit")

  # Step 2: Find all non-contiguous widening/ReLU anchors.
  rounds: list[GroupedRound] = []
  grouped_sites: set[int] = set()
  handled_loops: set[int] = set()

  def enclosing_loop(idx: int) -> tuple[int, int, int] | None:
    for h, (t, cnt) in loops.items():
      if h <= idx <= t:
        return h, t, cnt
    return None

  for i, op in enumerate(forms):
    if op not in ("vzext.vf2", "vsll.vi", "vfmax.vv"):
      continue
    if i in contiguous_sites or i in grouped_sites:
      continue

    loop_info = enclosing_loop(i)
    if loop_info is not None:
      header, tail, cnt = loop_info
      if header in handled_loops:
        _fail("CU_GROUPED_ORDER", 4 * i, f"uncovered {op} inside grouped loop")
      handled_loops.add(header)
      # Detect half-round branch entering mid-round before parsing the loop body:
      # if header starts at WIDE4/PAIR/MAX4/STORE4 rather than the valid round start,
      # and the preceding stage lives just before header, report CU_UNPROVED_CONTROL_FLOW.
      first_op = forms[header]
      if checked.order == "V2-X" and first_op != "vle16.v":
        if first_op in ("vzext.vf2", "vsll.vi", "vfmax.vv", "vfncvtbf16.f.f.w", "vsetivli"):
          _fail("CU_UNPROVED_CONTROL_FLOW", 4 * header, "loop header enters the middle of a V2-X round")
        if first_op in _SCALAR_SETUP_OPS or first_op == "msetmtype":
          # Distinguish V2-L loop under V2-X plan vs half-round branch at PAIR of V2-X.
          if header > 0 and forms[header - 1] == "vsll.vi":
            _fail("CU_UNPROVED_CONTROL_FLOW", 4 * header, "loop header enters at PAIR mid-round")
          _fail("CU_GROUPED_ORDER", 4 * header, "V2-L loop rejected under V2-X plan")
      if checked.order == "V2-L" and first_op in ("vzext.vf2", "vsll.vi", "vfmax.vv", "vfncvtbf16.f.f.w"):
        _fail("CU_UNPROVED_CONTROL_FLOW", 4 * header, "loop header enters the middle of a V2-L round")
      if checked.order == "V2-L" and first_op == "vle16.v":
        # Check if PAIR sits just before header (half-round branch) vs V2-X loop.
        if header >= 2 and forms[header - 1] == "vsetivli" and forms[header - 2] == "vtfmm.alt.tvv":
          _fail("CU_UNPROVED_CONTROL_FLOW", 4 * header, "loop header enters after PAIR in V2-L round")
        _fail("CU_GROUPED_ORDER", 4 * header, "V2-X loop rejected under V2-L plan")

      if check_entry_mode and checked.order == "V2-X":
        _require_e16_mode(entry_modes[header], 4 * header, "V2-X grouped loop entry")

      # Partition [header, tail - 1) with ZERO gaps into complete grouped rounds.
      countdown_word = (0xFFF << 20) | (cnt << 15) | (cnt << 7) | 0x13
      if tail - 1 <= header or words[tail - 1] != countdown_word:
        _fail("CU_UNPROVED_CONTROL_FLOW", 4 * tail, "grouped loop must end with addi cnt, cnt, -1; bne")

      cursor = header
      while cursor < tail - 1:
        if cursor > header and (tail - 1 - cursor) < 40:
          _fail("CU_GROUPED_ORDER", 4 * cursor, "unexpected trailing instruction inside grouped loop")
        rid = len(rounds)
        rnd = grouped_round(
          words,
          forms,
          cursor,
          checked,
          loops=loops,
          zero_reg=zero_reg,
          allowed_pair_ops=allowed_pair_ops,
          loop_counter=cnt,
          round_id=rid,
        )
        if rnd.end > tail - 1:
          _fail("CU_UNPROVED_CONTROL_FLOW", 4 * tail, "grouped round crosses loop backedge")
        if check_entry_mode and checked.order == "V2-X":
          _require_e16_mode(entry_modes[rnd.start], 4 * rnd.start, "V2-X grouped round entry")
        rounds.append(rnd)
        grouped_sites.update(range(rnd.start, rnd.end))
        roles.update(rnd.roles)
        cursor = rnd.end
      if cursor != tail - 1:
        _fail("CU_GROUPED_ORDER", 4 * cursor, "rogue instruction inside grouped loop body")
      if check_entry_mode:
        _require_e16_mode(entry_modes[tail], 4 * tail, "grouped loop exit")
      continue

    # Straight-line (non-looped) grouped round.
    if op != "vzext.vf2":
      # A stray vsll.vi or vfmax.vv with no preceding vzext.vf2 in a grouped round.
      if op == "vfmax.vv" and i > 0 and forms[i - 1] == "vle32.v":
        _fail("CU_GROUPED_ORDER", 4 * i, "scalar-widened vfmax.vv is not a grouped integer round")
      _fail("CU_DATA_PROVENANCE", 4 * i, f"stray {op} outside contiguous stripe or grouped round")
    round_start = _find_straight_line_start(forms, i, checked, loops)
    if check_entry_mode and checked.order == "V2-X":
      _require_e16_mode(entry_modes[round_start], 4 * round_start, "V2-X grouped round entry")
    rid = len(rounds)
    rnd = grouped_round(
      words,
      forms,
      round_start,
      checked,
      loops=loops,
      zero_reg=zero_reg,
      allowed_pair_ops=allowed_pair_ops,
      round_id=rid,
    )
    if i not in range(rnd.start, rnd.end):
      _fail("CU_GROUPED_ORDER", 4 * i, "grouped round did not cover widening anchor")
    for h, (t, _cnt) in loops.items():
      if rnd.start <= h < rnd.end or rnd.start <= t < rnd.end:
        _fail("CU_UNPROVED_CONTROL_FLOW", 4 * h, "loop boundary overlaps straight-line grouped round")
    rounds.append(rnd)
    grouped_sites.update(range(rnd.start, rnd.end))
    roles.update(rnd.roles)

  if not rounds:
    _fail(
      "CU_GROUPED_ORDER",
      0,
      f"program contains zero {checked.order} grouped rounds "
      f"(legacy V0/V1 cannot use {GROUPED_PROGRESS_VERSION})",
    )

  return GroupedProgramSites(
    plan=checked,
    rounds=tuple(rounds),
    contiguous_stripes=tuple(contiguous),
    roles=MappingProxyType(roles),
    contiguous_sites=frozenset(contiguous_sites),
    grouped_sites=frozenset(grouped_sites),
  )
