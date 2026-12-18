"""Static proof over linked RV32 words. No DUT, compiler annotations or source-name oracle.

Only straight-line code and disjoint proved countdown loops have an execution path here.
The interpreter unrolls their bounded iterations, not an inferred timing schedule. Unknown data
may reach arithmetic, but may not select a pointer, CSR parameter, loop bound or matrix mode.
"""

from __future__ import annotations

import hashlib
import json
import struct
from bisect import bisect_left
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass
from functools import lru_cache
from typing import Any, NoReturn

from ..cosim.tile_port import ContextKey, TaskKey
from .binding_ir import H, PackageError, canonical, contract, mode_tables
from .cu_lifetime import FrameReuse, V4Cell, V4FrameLifetime, V4Memory
from .cu_operand import OperandProof, SliceProof, operand_stream
from .cu_operation import ChainBinding, MatrixParent, OperationSelector, PhaseGrant
from .cu_policy_contract import (
  OPERATION_SCHEMA,
  R5_SCHEMA,
  SCHEMA,
  V4_SCHEMA,
  project_v4_source_locks,
  require_v4_interface,
  validate_operation_policy,
  validate_r5_policy,
  validate_v4_policy,
)
from .cu_selection import (
  U16_MAX,
  Selection,
  V4PathBudget,
  V4Selection,
  audit_selection,
  audit_v4_paths,
  selection_node,
  v4_selection_nodes,
)
from .cu_values import CoordTerm, OutputProof, Term, V4OutputProof
from .instruction_coverage import (
  _MAX_STATIC_TRIP,
  V4_MAX_LOOP_ITERATIONS,
  V4_MAX_TOTAL_STEPS,
  WIDEN_FORMS,
  InstructionCoverageError,
  _branch_delta,
  audit_v4_cfg,
  decode_form,
  require_v4_widen_capability,
  require_widen_capability,
)

VERSION = "cn_cu_progress_audit/v2"
R5_VERSION = "cn_cu_progress_audit/v5"
R5_SELECTION_VERSION = "cn_cu_progress_audit/v6"
V4_VERSION = "cn_cu_progress_audit/v7"
_PARENTS = {"vtzero": "seed", "vtfmm.alt.tvv": "mac", "vtmv.v.t": "drain"}
_SELECT = "nexus.cu.chain.select"
_V3_ONLY_KEYS = (
  "entry_class",
  "operations",
  "views",
  "chains",
  "outputs",
  "values",
  "chain_inputs",
  "last_use",
)
_FP_TRANSFORMS = {
  "vfmax.vv": "fmax",
  "vfadd.vv": "fadd",
  "vfsub.vv": "fsub",
  "vfmul.vv": "fmul",
  "vfdiv.vv": "fdiv",
  "vfmacc.vv": "fmacc",
}
_WIDEN_STRIPE = (
  "vle16.v",
  "vsetivli",
  "vzext.vf2",
  "vsll.vi",
  "vfmax.vv",
  "vsetivli",
  "vfncvtbf16.f.f.w",
  "vse16.v",
)
_Owner = tuple[int, int]  # action index and event incarnation within this Context
# The full-block FP32→BF16 drain geometry of the supported reference modes.
_DRAIN_ROWS = 16
_ROW_BYTES = 32
_BLOCK_BYTES = _DRAIN_ROWS * _ROW_BYTES
U32 = (1 << 32) - 1


def _fail(code: str, pc: int, message: str) -> NoReturn:
  raise PackageError(code, f"ELF.text+{pc:#x}", message)


@lru_cache(maxsize=2)
def _csrs(multi: bool = False) -> dict[int, str]:
  # The T002 allocator audit cross-checks the checked-in vectors' entire address map.
  p = H / "protocol"
  legacy = json.loads((p / "generated/cn_layout.json").read_bytes())["csr"]
  extra = json.loads((p / "cu_carriers_known_vectors_v1.json").read_bytes())["expected_addresses"]
  addresses = {**{r["address"]: r["name"] for r in legacy}, **{int(v, 16): k for k, v in extra.items()}}
  if multi:
    vector = json.loads((p / "cu_operation_known_vectors_v2.json").read_bytes())
    addresses[vector["address"]] = vector["csr"]
  return addresses


@lru_cache(maxsize=1)
def _reference_modes() -> tuple[tuple[int, int], tuple[int, int]]:
  # Legacy v1/v2 only support full-M reference modes with TK2 input pairs.
  modes = {r["name"]: (r["mtype"], r["vtype"]) for r in mode_tables()["reference"]["modes"] if r["enabled"]}
  return modes["FP32-MAC"], modes["BF16-MAC-TK2"]


@lru_cache(maxsize=4)
def _family_modes(family: str) -> dict[tuple[int, int], dict[str, Any]]:
  return {
    (int(r["mtype"]), int(r["vtype"])): r
    for r in mode_tables()[family]["modes"]
    if r["enabled"] is True
  }


@lru_cache(maxsize=4)
def _family_transitions(family: str) -> frozenset[tuple[str, str]]:
  return frozenset(
    (row["from"], row["to"])
    for row in mode_tables()[family]["transitions"]
    if row["from"] != "CLEARED" or row.get("restore") is True
  )


def report_digest(report: dict[str, Any]) -> str:
  return hashlib.sha256(canonical(report)).hexdigest()


def check_operation_policy(policy: dict, target: dict, text_bytes: int) -> bytes:
  """Revalidate the package-bound policy against an independent target and linked extent."""
  return validate_operation_policy(
    policy,
    target=target,
    text_bytes=text_bytes,
    expected_sha256=hashlib.sha256(canonical(policy)).hexdigest(),
  )


def check_r5_policy(
  policy: dict[str, Any], target: dict[str, Any], text_bytes: int, *, stack_low: int = 0, stack_top: int = 0
) -> bytes:
  """Revalidate an R5 setup policy against an independent target, text extent and proven stack."""
  return validate_r5_policy(
    policy,
    target=target,
    expected_sha256=hashlib.sha256(canonical(policy)).hexdigest(),
    text_bytes=text_bytes,
    stack_low=stack_low,
    stack_top=stack_top,
  )


def _check_r5_supported_subset(policy: dict[str, Any], target: dict[str, Any]) -> None:
  """Only shapes with an implemented matrix mode and drain transport are provable."""
  phys_tn = int(target["capabilities"]["block_geometry"]["logical_output_mn"][1])
  for idx, chain in enumerate(policy["chains"]):
    family = chain["family"]
    tms = {int(r["tm"]) for r in _family_modes(family).values()}
    if len(tms) != 1:
      raise PackageError("CU_CHAIN_FAMILY", f"chains[{idx}].family", "inconsistent mode-table TM")
    tm = next(iter(tms))
    if chain["m"] != tm:
      raise PackageError(
        "CU_UNSUPPORTED_FEATURE",
        f"chains[{idx}].m",
        f"{family} requires effective m == physical tm ({tm})",
      )
    if family == "reference" and chain["n"] != phys_tn:
      raise PackageError(
        "CU_UNSUPPORTED_FEATURE",
        f"chains[{idx}].n",
        f"reference requires full physical n ({phys_tn})",
      )


@dataclass(frozen=True)
class Value:
  tag: str
  n: int | None = None
  writer: int = -1
  owner: _Owner | None = None
  term: Term | None = None
  vector_store: bool = False
  # Only choice and Frame values can have a slope. n stays the intercept, never
  # the current case's scalar (which must not be usable as a static loop bound).
  stride: int = 0

  def at(self, index: int) -> int:
    assert self.n is not None
    return self.n + self.stride * index


ZERO = Value("const", 0)
UNKNOWN = Value("unknown")


class Memory:
  """Sparse initialized intervals. Nothing outside a named Frame interval is addressable."""

  def __init__(self, envelope: dict[str, Any]):
    self.regions = envelope["regions"]
    self.runs: list[tuple[int, int, Value]] = []

  def region(self, start: int, length: int, pc: int) -> dict[str, Any]:
    for r in self.regions:
      off = r["offset"]
      if length > 0 and start >= off and start + length <= off + r["size_bytes"]:
        return r
    _fail("CU_FRAME_RANGE", pc, f"[{start},{start + length}) is not inside one Frame region")

  def put(self, a: int, b: int, v: Value | None) -> None:
    parts = []
    for lo, hi, old in self.runs:
      if hi <= a or lo >= b:
        parts.append((lo, hi, old))
      else:
        if lo < a:
          parts.append((lo, a, old))
        if b < hi:
          parts.append((b, hi, old))
    if v is not None:
      parts.append((a, b, v))
    parts.sort(key=lambda x: x[0])
    self.runs = []
    for lo, hi, old in parts:
      if self.runs and self.runs[-1][1] == lo and self.runs[-1][2] == old:
        self.runs[-1] = (self.runs[-1][0], hi, old)
      else:
        self.runs.append((lo, hi, old))

  def parts(self, a: int, b: int, pc: int) -> Iterator[tuple[int, int, Value]]:
    cursor = a
    # A move can span distinct postprocessed outputs; a register load cannot.
    for lo, hi, v in self.runs:
      if hi <= cursor:
        continue
      if lo > cursor:
        break
      yield cursor, min(hi, b), v
      cursor = min(hi, b)
      if cursor == b:
        return
    _fail("CU_UNINITIALIZED_READ", pc, f"unwritten Frame bytes at {cursor}")

  def get(self, a: int, b: int, pc: int) -> Value:
    result: Value | None = None
    for _, _, v in self.parts(a, b, pc):
      if result is None:
        result = v
      elif (result.tag, result.n, result.owner, result.term) != (v.tag, v.n, v.owner, v.term):
        _fail("CU_DATA_PROVENANCE", pc, "one load spans distinct logical values")
    assert result is not None
    return result


def _form(w: int, multi: bool = False) -> str | None:
  if w & 127 == 0x73:
    return _csrs(multi).get(w >> 20)
  if w & 0xFFFFF0FF == 0x43E06057:
    return "vtzero"
  if w & 0xFFF0707F == 0x43F06057:
    return "vtmv.v.t"
  if w & 0xFE0070FF == 0xF20010F7:
    return "vtfmm.alt.tvv"
  if w & 0xFE007FFF == (0x42 << 25 | 7 << 12 | 0x57):
    return "msetmtype"
  if w & 0xFFF0707F == (0x44 << 25 | 7 << 12 | 0x57):
    return "msettn"
  if w & 0xC000707F == 0xC0007057 and (w >> 20) & 1023 in (0xC8, 0xC9, 0xD0, 0xD1):
    return "vsetivli"
  return decode_form(w)


def _widen_sites(words: list[int], forms: list[str], loops: dict[int, tuple[int, int]]) -> set[int]:
  """Prove closed, single-entry stripes. Replay still proves the actual C and +0 definitions."""
  sites: set[int] = set()
  if WIDEN_FORMS.isdisjoint(forms):
    return sites
  path = H / contract()["binding_manifest"]["rvv"]["instruction_coverage"]["table_path"]
  try:
    table = json.loads(path.read_bytes())
  except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
    raise PackageError("COVERAGE_TABLE_MISMATCH", str(path), str(exc)) from exc
  if not isinstance(table, dict):
    raise PackageError("COVERAGE_TABLE_MISMATCH", str(path), "expected a capability object")
  try:
    require_widen_capability(table)
  except InstructionCoverageError as exc:
    raise PackageError(exc.code, str(path), exc.detail) from exc

  for i, op in enumerate(forms):
    if op not in WIDEN_FORMS or i in sites:
      continue
    pc = 4 * i
    start = i - 2
    end = start + len(_WIDEN_STRIPE)
    if start < 0 or tuple(forms[start:end]) != _WIDEN_STRIPE:
      _fail("CU_DATA_PROVENANCE", pc, "integer widening requires a complete C to ReLU stripe")
    if any(index in loops for index in range(start + 1, end)):
      _fail("CU_UNPROVED_CONTROL_FLOW", pc, "branch into an integer widening stripe")
    load, wide, extend, shift, maximum, narrow, convert, store = words[start:end]
    lanes = (wide >> 15) & 31
    if (
      not 1 <= lanes <= 8
      or (wide >> 20) & 1023 != 0xD1
      or (narrow >> 20) & 1023 != 0xC8
      or (narrow >> 15) & 31 != lanes
    ):
      _fail("CU_VECTOR_MODE", pc, "expected e32,m2 then e16,m1 with equal nonempty VL")
    # vs2 carries the previous result, vs1 of VFMAX is a separate positive-zero group.
    for producer, consumer in ((load, extend), (extend, shift), (shift, maximum), (maximum, convert)):
      if (producer >> 7) & 31 != (consumer >> 20) & 31:
        _fail("CU_DATA_PROVENANCE", pc, "disconnected integer widening stripe")
    if (convert >> 7) & 31 != (store >> 7) & 31:
      _fail("CU_DATA_PROVENANCE", pc, "store must consume the narrowed ReLU result")
    used = 3 << ((maximum >> 15) & 31)
    for writer, group in ((load, 1), (extend, 2), (shift, 2), (maximum, 2), (convert, 1)):
      mask = ((1 << group) - 1) << ((writer >> 7) & 31)
      if used & mask:
        _fail("CU_VECTOR_GROUP", pc, "overlapping integer widening groups")
      used |= mask
    sites.update(range(start, end))
  return sites


@dataclass(frozen=True, slots=True)
class Pending:
  pc: int
  iteration: int
  frame_offset: int
  l2_offset: int
  length: int


def _settle(ranges: list[tuple[int, int]], start: int, end: int) -> None:
  """Union one actual byte interval into this binding's sorted, disjoint, non-adjacent runs."""
  first = bisect_left(ranges, start, key=lambda r: r[1])
  last = first
  while last < len(ranges) and ranges[last][0] <= end:
    lo, hi = ranges[last]
    start, end = min(start, lo), max(end, hi)
    last += 1
  ranges[first:last] = [(start, end)]


@dataclass(slots=True)
class _Chain:
  owner: _Owner
  binding: ChainBinding | None
  family: str = "reference"
  rows: int = _DRAIN_ROWS
  cols: int = _DRAIN_ROWS
  k_total: int | None = None
  k_done: int = 0
  last: str = "open"
  read_rows: int = 0
  stored: int = 0
  base: int | None = None
  a_source: tuple[int, int] | None = None
  b_source: tuple[int, int] | None = None


class _MatrixProof:
  """Replay actual program order. Phase slots and chain ordinals are different namespaces."""

  def __init__(
    self, policy: dict, checked: bytes | None, *, v3: bool = False, single_instance: bool = False
  ):
    self.actions = policy["actions"]
    self.phase_actions = [i for i, row in enumerate(self.actions) if row["kind"] == "phase"]
    self.chains = [i for i, row in enumerate(self.actions) if row["kind"] == "chain"]
    self.v3 = v3
    self.single_instance = single_instance
    self.operations = policy["operations"] if checked is not None else ()
    self.chain_specs = policy["chains"] if v3 else ()
    self.checked = checked if self.operations else None
    self.active_phase: int | None = None
    self.unopened: set[int] = set()
    self.live: dict[int, _Chain] = {}
    self.complete: set[_Owner] = set()
    self.grant: PhaseGrant | None = None
    self.selector: OperationSelector | None = None
    self.selected: _Chain | None = None
    self.parents: Counter[tuple[int, int, int, int]] = Counter()

  def begin(self, demand: int, seq: int, phase_ordinal: int | None = None) -> None:
    self.unopened = set(range(demand))
    self.active_phase = phase_ordinal
    if self.checked is not None:
      # Static alpha-renaming: the ELF cannot name a physical instance, Task, Context or
      # epoch. Any injective grant is equivalent up to permutation for this proof. Never
      # serialize these representative names or use them to authorize a runtime route.
      self.grant = PhaseGrant(TaskKey(0, 0, 0, 0), ContextKey(0, 0, 0), 0, seq, tuple(range(demand)))
      self.selector = OperationSelector(self.checked, self.grant, phase=phase_ordinal)

  def open(self, action: int, incarnation: int, pc: int) -> None:
    row = self.actions[action]
    slot = row["logical_slot"]
    if self.v3:
      chain_ord = self.chains.index(action)
      if self.active_phase is None or self.chain_specs[chain_ord]["phase"] != self.active_phase:
        _fail("CU_PHASE_ORDER", pc, "chain opened outside its declared owning phase")
    # Only a still-issuing sibling can keep a started slot open. END may release
    # the last lease before the next instruction, even if WAIT has not run yet.
    if slot not in self.unopened and not any(
      c.binding is not None and c.binding.logical_slot == slot and c.last != "end"
      for c in self.live.values()
    ):
      _fail("CU_CHAIN_ORDER", pc, "slot not granted or already closed")
    if self.selector is None and self.live:
      _fail("CU_CHAIN_ORDER", pc, "legacy execution requires a single live chain")
    binding = None
    if self.selector is not None:
      assert self.grant is not None
      binding = ChainBinding(
        self.grant, self.chains.index(action), incarnation, slot, row["bank"], self.grant.instances[slot]
      )
      try:
        # A bank remains bound through END until the matching WAIT calls complete.
        self.selector.open(binding)
      except PackageError as exc:
        _fail(exc.code, pc, exc.field)
    self.unopened.discard(slot)
    if self.v3:
      spec = self.chain_specs[self.chains.index(action)]
      self.live[action] = _Chain(
        (action, incarnation),
        binding,
        family=spec["family"],
        rows=spec["m"],
        cols=spec["n"],
        k_total=spec["k"],
      )
    else:
      self.live[action] = _Chain((action, incarnation), binding)

  def select(self, index: int, pc: int, seq: int, mode: str) -> None:
    if self.v3 and self.single_instance:
      _fail("CU_N1_SELECTOR_FORBIDDEN", pc, "N=1 forbids nexus.cu.chain.select")
    if index >= len(self.operations):
      _fail("CU_SELECT_ROW", pc, "operation index outside the sealed table")
    action = self.chains[self.operations[index]["chain"]]
    chain = self.live.get(action)
    if self.selector is None or chain is None or chain.binding is None:
      _fail("CU_OPERATION_BINDING", pc, "selected chain is not live in this phase")
    try:
      self.selector.select(chain.binding, row=index, pc=pc, op_seq=seq, mode=mode)
    except PackageError as exc:
      _fail(exc.code, pc, exc.field)
    self.selected = chain

  def parent(self, step: str, pc: int, seq: int, mode: str, vl: int, mt: int, row: int | None) -> _Owner:
    direct_row = None
    if self.v3 and self.single_instance:
      if self.selector is None or self.active_phase is None:
        _fail("CU_OPERATION_BINDING", pc, "matrix parent requires a granted phase")
      matches = [
        (idx, op_row)
        for idx, op_row in enumerate(self.operations)
        if op_row["step"] == step
        and self.chain_specs[op_row["chain"]]["phase"] == self.active_phase
        and op_row["pc_begin"] <= pc < op_row["pc_end"]
      ]
      if not matches:
        _fail("CU_SELECT_PC", pc, "matrix parent outside authorized operation window")
      if len(matches) > 1:
        _fail("CU_N1_AMBIGUOUS_PARENT", pc, "ambiguous N=1 matrix parent window")
      direct_row, op_row = matches[0]
      chain = self.live.get(self.chains[op_row["chain"]])
      if chain is None or chain.binding is None:
        _fail("CU_OPERATION_BINDING", pc, "authorized chain is not live in this phase")
    else:
      chain = self.selected
    if self.checked is not None:
      if chain is None or chain.binding is None or self.selector is None:
        _fail("CU_SELECT_MISSING", pc, "matrix parent requires an adjacent selector")
      parent = MatrixParent(chain.binding, seq, pc, step, mode, mt, row, vl if self.v3 else None)
      try:
        receipt = self.selector.present(parent, stage="E2", ready=True, direct_row=direct_row)
      except PackageError as exc:
        _fail(exc.code, pc, exc.field)
      assert receipt is not None
      if step == "drain":
        slot = chain.binding.logical_slot
        if not chain.read_rows and any(
          c.binding is not None and c.binding.logical_slot == slot and 0 < c.read_rows < c.rows
          for c in self.live.values()
        ):
          _fail("CU_DRAIN_BUSY", pc, "another bank still needs this slot's drain buffer")
        chain.read_rows += 1
      self.parents[receipt.operation, pc, mt, vl] += 1
      self.selected = None
    else:
      # Legacy N1 has no selector; exactly one chain and mt0 are legal.
      chain = next(iter(self.live.values()), None)
      prior = {"seed": ("open",), "mac": ("seed", "mac"), "drain": ("mac", "drain")}
      if chain is None or mt or chain.last not in prior[step]:
        _fail("CU_DRAIN" if step == "drain" else "CU_CHAIN_ORDER", pc, "invalid chain step or tile")
    chain.last = step
    return chain.owner

  def store_row(self, value: Value, start: int, length: int, pc: int) -> Value:
    owner, row = value.owner, value.n
    chain = self.live.get(owner[0]) if owner is not None else None
    if (
      chain is None
      or chain.owner != owner
      or chain.last != "drain"
      or row is None
      or not 0 <= row < chain.rows
      or length != 2 * chain.cols
      or chain.stored & (1 << row)
    ):
      _fail("CU_DRAIN", pc, "duplicate, stale or invalid drain row")
    base = start - (2 * chain.cols) * row
    if chain.base is not None and chain.base != base:
      _fail("CU_DRAIN", pc, "one chain's rows do not form one ordered output")
    chain.base = base
    chain.stored |= 1 << row
    return Value("C", base, owner=owner) if self.checked is not None else Value("C")

  def end(self, ordinal: int, pc: int) -> None:
    chain = self.live.get(self.chains[ordinal]) if ordinal < len(self.chains) else None
    if (
      chain is None
      or chain.last != "drain"
      or chain.stored != (1 << chain.rows) - 1
      or (chain.k_total is not None and chain.k_done != chain.k_total)
    ):
      _fail("CU_CHAIN_ORDER", pc, "END before complete matrix drain or wrong chain")
    if self.selector is not None:
      assert chain.binding is not None
      try:
        self.selector.end(chain.binding)
      except PackageError as exc:
        _fail(exc.code, pc, exc.field)
    chain.last = "end"

  def wait(self, action: int, pc: int) -> None:
    chain = self.live.pop(action)
    if self.selector is not None:
      assert chain.binding is not None
      try:
        self.selector.complete(chain.binding)
      except PackageError as exc:
        _fail(exc.code, pc, exc.field)
      self.complete.add(chain.owner)

  def check_y(
    self, parts: Iterator[tuple[int, int, Value]], pc: int, space: str, *, ordered: bool
  ) -> None:
    # Independently prove final Frame and L2 coverage in each incarnation's C coordinates.
    # Neither postprocessing a peer twice nor copying the same stripe twice fills a hole.
    covered: dict[_Owner, list[tuple[int, int]]] = {}
    # v2 has no output expression. Integer stripes require the contiguous layout,
    # in chain declaration order within each incarnation, in both address spaces.
    positions = {}
    if ordered:
      for index, owner in enumerate(sorted(self.complete, key=lambda key: (key[1], key[0]))):
        positions[owner] = index * _BLOCK_BYTES
    size = 0
    for lo, hi, value in parts:
      if value.tag != "post" or value.owner not in self.complete or value.n is None:
        _fail("CU_OUTPUT_ORDER", pc, f"{space} contains an unprocessed or unsettled block")
      assert value.owner is not None
      if ordered and positions[value.owner] + lo - value.n != size:
        _fail("CU_CHAIN_OUTPUT_INCOMPLETE", pc, f"{space} permutes C owners or lanes")
      size += hi - lo
      _settle(covered.setdefault(value.owner, []), lo - value.n, hi - value.n)
    if (
      covered.keys() != self.complete
      or size != len(self.complete) * _BLOCK_BYTES
      or any(ranges != [(0, _BLOCK_BYTES)] for ranges in covered.values())
    ):
      _fail("CU_CHAIN_OUTPUT_INCOMPLETE", pc, f"{space} does not cover each completed C block")


def audit_cu_progress(
  text: bytes,
  *,
  entry_offset: int,
  policy: dict[str, Any],
  frame_envelope: dict[str, Any],
  target: dict[str, Any] | None = None,
) -> dict[str, Any]:
  return inspect_cu_progress(
    text, entry_offset=entry_offset, policy=policy, frame_envelope=frame_envelope, target=target
  ).report


@dataclass(frozen=True, slots=True)
class CuProgressInspection:
  report: dict[str, Any]
  stack_low: int
  stack_top: int


def inspect_cu_progress(
  text: bytes,
  *,
  entry_offset: int,
  policy: dict[str, Any],
  frame_envelope: dict[str, Any],
  target: dict[str, Any] | None = None,
) -> CuProgressInspection:
  """Replay the ELF proof, retaining its SP interval without changing the T003 report."""
  if not isinstance(text, bytes) or not text or len(text) % 4 or entry_offset != 0:
    _fail("CU_ENTRY", entry_offset, "CU accepts an aligned, text-only image starting at its verified entry")
  if not isinstance(policy, dict):
    raise PackageError("CU_POLICY_VERSION", "$", "setup policy must be an object")
  schema = policy.get("schema")
  if schema == V4_SCHEMA:
    return _inspect_v4_progress(
      text,
      entry_offset=entry_offset,
      policy=policy,
      frame_envelope=frame_envelope,
      target=target,
    )
  v3 = schema == R5_SCHEMA
  multi = schema == OPERATION_SCHEMA
  if not multi and not v3:
    if schema is not None and schema != SCHEMA:
      raise PackageError("CU_POLICY_VERSION", "$.schema", f"unsupported setup policy schema {schema!r}")
    if any(key in policy for key in _V3_ONLY_KEYS):
      raise PackageError("CU_POLICY_VERSION", "$", "v2/v3 policy fields require matching schema")
  checked: bytes | None = None
  policy_sha256: str | None = None
  terminal_limit = None
  single_instance = False
  node = None
  epochs: list[dict] = []
  if multi or v3:
    from ..cosim.cu_budget import CuCapacity

    if target is None:
      raise PackageError("CU_TARGET", "$.target", "operation replay needs an independent target")
    if v3:
      checked = check_r5_policy(policy, target, len(text))
      policy_sha256 = hashlib.sha256(checked).hexdigest()
      from .cu_frame import frame_epochs, validate_frame_envelope

      validate_frame_envelope(frame_envelope, "$")
      if frame_envelope["reserved_bytes"] != policy["frame_bytes"]:
        raise PackageError("CU_FRAME_ENVELOPE_MISMATCH", "$.frame_envelope.reserved_bytes")
      epochs = frame_epochs(frame_envelope, policy["views"])
      _check_r5_supported_subset(policy, target)
      node = selection_node(policy)
      single_instance = target["capabilities"]["physical_instance_count"] == 1
    else:
      checked = check_operation_policy(policy, target, len(text))
    try:
      capacity = CuCapacity.for_target(bytes.fromhex(policy["target_sha256"]))
    except ValueError as exc:
      raise PackageError("CU_TARGET", "$.target", str(exc)) from exc
    # Use only this Task's W1 charge, not spare credits from another Context.
    # The Task terminal itself cannot be lent to a move, phase or chain.
    terminal_limit = capacity.terminals_per_context + policy["task_pairs"] * capacity.banks_per_pair - 1
  fixed_proof = OutputProof(policy) if v3 and node is None else None
  words = [w for (w,) in struct.iter_unpack("<I", text)]
  forms = []
  loops: dict[int, tuple[int, int]] = {}
  last_tail = -1
  for i, w in enumerate(words):
    op = _form(w, multi or v3)
    pc = 4 * i
    if op == _SELECT and v3 and single_instance:
      _fail("CU_N1_SELECTOR_FORBIDDEN", pc, "N=1 forbids nexus.cu.chain.select")
    if op is None or op in ("vse16.v.masked", "vfncvtbf16.f.f.w.masked"):
      _fail("CU_UNPROVED_INSTRUCTION", pc, f"unsupported word {w:#010x}")
    forms.append(op)
    if op == "bne":
      header = i + _branch_delta(w) // 4
      reg = (w >> 15) & 31
      if _branch_delta(w) % 4 or not last_tail < header < i or (w >> 20) & 31 or reg in (0, 2):
        _fail("CU_UNPROVED_CONTROL_FLOW", pc, "expected a disjoint backward bne count,x0,header")
      loops[header] = (i, reg)
      last_tail = i
  widen_sites = _widen_sites(words, forms, loops)
  if forms[-1] != "nexus.task.ret" or forms.count("nexus.task.ret") != 1:
    _fail("CU_TERMINATOR", len(text) - 4, "exactly one terminal instruction, at the end")
  # One unmodified counter with exactly one decrement per iteration (T-56 shape).
  for header, (tail, reg) in loops.items():
    writes = [
      words[i]
      for i in range(header, tail)
      if forms[i] in ("add", "addi", "lui", "xor", "slli", "lhu", "vsetivli", "msettn")
      and (words[i] >> 7) & 31 == reg
    ]
    if writes != [(0xFFF << 20) | (reg << 15) | (reg << 7) | 0x13]:
      _fail("CU_UNPROVED_CONTROL_FLOW", 4 * tail, "countdown counter must have exactly one addi -1 writer")
  digest = hashlib.sha256(text).hexdigest() if multi or v3 else None

  def replay(selection: Selection | None = None) -> CuProgressInspection:
    return _replay(
      words,
      forms,
      loops,
      widen_sites,
      policy,
      frame_envelope,
      target,
      checked,
      policy_sha256,
      digest,
      terminal_limit,
      single_instance,
      OutputProof(policy, selection) if selection else fixed_proof,
      FrameReuse(epochs) if epochs else None,
    )

  return replay() if node is None else audit_selection(node, replay)


def _replay(
  words: list[int],
  forms: list[str],
  loops: dict[int, tuple[int, int]],
  widen_sites: set[int],
  policy: dict[str, Any],
  frame_envelope: dict[str, Any],
  target: dict[str, Any] | None,
  checked: bytes | None,
  policy_sha256: str | None,
  text_sha256: str | None,
  terminal_limit: int | None,
  single_instance: bool,
  proof: OutputProof | None,
  reuse: FrameReuse | None,
) -> CuProgressInspection:
  multi = policy.get("schema") == OPERATION_SCHEMA
  v3 = proof is not None
  selection = proof.selection if proof is not None else None
  tracked_matrix = multi or (v3 and bool(policy["chains"]))
  acc_mode, mac_mode = _reference_modes()
  a = policy["actions"]
  events = policy["events"]
  memory = Memory(frame_envelope)
  gpr = [UNKNOWN] * 32
  gpr[0] = ZERO
  gpr[10] = Value("frame", 0)
  vector: dict[int, tuple[int, int, int, Value]] = {}
  widened_outputs: list[tuple[int, int]] = []
  pending: dict[int, Pending] = {}
  stages: dict[str, Value] = {}
  sites: dict[int, dict[str, Any]] = {}
  spans: dict[int, dict[str, Any]] = {}
  sources: dict[tuple[int, str], dict[str, Any]] = {}
  writers: dict[int, set[int]] = {}
  counts: Counter[str] = Counter()
  issued: Counter[int] = Counter()
  waited: Counter[int] = Counter()
  event_action = {row["event"]: n for n, row in enumerate(a)}
  matrix = _MatrixProof(policy, checked, v3=v3, single_instance=single_instance)
  stream = OperandProof(policy, matrix.chains) if multi and operand_stream(policy) else None
  slices = SliceProof(policy, matrix.chains) if v3 and operand_stream(policy) else None
  seq = 0
  modes: tuple[int, int] | None = None
  mode_row: dict[str, Any] | None = None
  mode_family: str | None = None
  mode_name = "NONE"
  phys_tn = (
    int(target["capabilities"]["block_geometry"]["logical_output_mn"][1])
    if v3 and target is not None
    else _DRAIN_ROWS
  )
  vector_stores: list[dict[str, int]] = []
  mac_steps: list[dict[str, int]] = []
  vl = 0
  sew = 0
  lmul = 0
  post_stores = 0
  c_stores = 0
  phases: set[int] = set()
  buffered_phase = None
  stack_min = None
  stack_top = None
  trip: dict[int, int] = {}
  iteration = 0
  active_loop = -1
  i = 0
  egress = Memory(frame_envelope)
  # Frame dirtiness and remote visibility are separate obligations. Two Frame intervals
  # may both be clean even though both moves overwrote the same destination interval.
  settled_l2: dict[int, list[tuple[int, int]]] = {
    i: [] for i, binding in enumerate(policy["bindings"]) if "w" in binding["access"]
  }
  destinations = {idx: Memory(frame_envelope) for idx in settled_l2} if multi else {}
  scalar_sources: dict[int, set[int]] = {}
  stack_region: str | None = None
  touched_nonstack: set[str] = set()
  views = policy["views"] if v3 else ()

  def transition(new: str, target_family: str | None = None) -> str:
    if v3:
      if new == "CLEARED":
        assert mode_family is not None
        if (mode_name, "CLEARED") not in _family_transitions(mode_family):
          _fail("CU_MATRIX_MODE", pc, f"unapproved transition {mode_name} -> CLEARED")
        return "CLEARED"
      assert target_family is not None
      if mode_name not in ("NONE", "CLEARED") and mode_family != target_family:
        _fail("CU_MATRIX_MODE", pc, f"cross-family transition {mode_name} -> {new}")
      if (mode_name, new) not in _family_transitions(target_family):
        _fail("CU_MATRIX_MODE", pc, f"unapproved transition {mode_name} -> {new}")
      return new
    if multi and (mode_name, new) not in _family_transitions("reference"):
      _fail("CU_MATRIX_MODE", pc, f"unapproved transition {mode_name} -> {new}")
    return new

  def check_view(start: int, length: int, *, write: bool) -> None:
    if not v3:
      return
    if not any(
      (v["writable"] if write else v["readable"])
      and v["pc_begin"] <= pc < v["pc_end"]
      and v["offset"] <= start
      and start + length <= v["offset"] + v["byte_length"]
      for v in views
    ):
      kind = "write" if write else "read"
      _fail("CU_VIEW_ACCESS", pc, f"{kind} [{start},{start + length}) lacks an active authorizing view")

  def number(v: Value, error: str) -> int:
    if v.tag != "const" or v.n is None or not 0 <= v.n <= U32:
      _fail(error, pc, "unsigned known scalar required")
    return v.n

  def parameter(v: Value, field: str) -> int:
    if selection is not None and v.tag == "choice":
      if field not in ("l2_offset", "frame_offset"):
        _fail("CU_SELECTION_SOURCE", pc, "only the two relative offsets may depend on the selector")
      return v.at(selection.index)
    return number(v, "CU_PARAM_SOURCE_UNKNOWN")

  def vread(reg: int, width: int, lanes: int) -> Value:
    group = lmul * width // sew
    old = vector.get(reg)
    if (
      group not in (1, 2, 4, 8)
      or reg % group
      or reg + group > 32
      or not old
      or old[0] < group
      or old[1] != width
      or old[2] < lanes
    ):
      _fail("CU_VECTOR_SOURCE", pc, f"unproven v{reg} operands")
    # A stripe is single-use, including its final narrowed register. Only the
    # independently loaded +0 may survive the store or a loop backedge.
    if i in widen_sites and (op != "vfmax.vv" or reg == rt):
      del vector[reg]
    return old[3]

  def read_mac_operand(reg: int, expected_lanes: int) -> Value:
    if reg % 2 or reg + 2 > 32:
      _fail("CU_VECTOR_SOURCE", pc, f"unaligned or out-of-range matrix operand v{reg}")
    old = vector.get(reg)
    if (
      not old
      or old[1] != 16
      or old[0] not in (1, 2)
      or old[0] * 8 < expected_lanes
      or old[2] != expected_lanes
    ):
      _fail("CU_MATRIX_INPUT", pc, f"v{reg} does not hold {expected_lanes} BF16 operand lanes")
    if old[3].tag != "input":
      _fail("CU_MATRIX_INPUT", pc, "matrix operand must be a loaded input")
    return old[3]

  def vwrite(reg: int, group: int, width: int, lanes: int, val: Value) -> None:
    if group not in (1, 2, 4, 8) or reg % group or reg + group > 32:
      _fail("CU_VECTOR_GROUP", pc, "misaligned vector group")
    for k, (oldgroup, _, _, _) in list(vector.items()):
      if k < reg + group and reg < k + oldgroup:
        del vector[k]
    vector[reg] = (group, width, lanes, val)

  def check_frame(start: int, length: int, source: Value | None = None) -> None:
    if tracked_matrix:
      # The first drain store fixes the whole C destination, including rows
      # still to come. Only that incarnation may write it until its WAIT.
      owner = None
      if source is not None and source.tag == "drain":
        assert source.n is not None
        owner = source.owner
        src_chain = matrix.live.get(owner[0]) if owner is not None else None
        if src_chain is None or src_chain.owner != owner:
          _fail("CU_DRAIN", pc, "duplicate, stale or invalid drain row")
        row_bytes = 2 * src_chain.cols
        block_bytes = src_chain.rows * row_bytes
        start -= row_bytes * source.n
        length = block_bytes
        memory.region(start, length, pc)
      for chain in matrix.live.values():
        base = chain.base
        chain_bytes = chain.rows * 2 * chain.cols
        if (
          base is not None
          and owner != chain.owner
          and start < base + chain_bytes
          and base < start + length
        ):
          _fail("CU_CHAIN_NOT_CLOSED", pc, "Frame access overlaps an unsettled matrix output")
    for e, move in pending.items():
      if (
        a[event_action[e]]["kind"] == "move"
        and start < move.frame_offset + move.length
        and move.frame_offset < start + length
      ):
        _fail("CU_MOVE_IN_FLIGHT", pc, "Frame access before matching move settled")

  def address(reg: int, delta: int, length: int, align: int) -> tuple[int, dict[str, Any]]:
    v = gpr[reg]
    if v.tag != "frame" or v.n is None:
      _fail("CU_FRAME_ADDRESS", pc, "address is not proven Frame-relative")
    if v.stride:
      if selection is None or selection.submit_seq is None:
        _fail("CU_SELECTION_DOMAIN", pc, "selected Frame address used before guarded MOVE")
      start = v.at(selection.index) + delta
    else:
      start = v.n + delta
    r = memory.region(start, length, pc)
    if reg == 2:
      if r["name"] != stack_region or stack_top is None or not v.n <= start or start + length > stack_top:
        _fail("CU_STACK_UNKNOWN", pc, "stack access outside its allocated extent")
    else:
      if r["name"] == stack_region:
        _fail("CU_STACK_UNKNOWN", pc, "non-stack writer/reader aliases stack storage")
      touched_nonstack.add(r["name"])
    if start % align:
      _fail("CU_ALIGNMENT", pc, "unaligned access")
    if widened_outputs and any(start < hi and lo < start + length for lo, hi in widened_outputs):
      _fail("CU_OUTPUT_ORDER", pc, "integer ReLU output cannot be reused or overwritten")
    s = spans.setdefault(
      pc, {"pc": pc, "op": op, "region": r["name"], "min": start, "end": start + length, "count": 0}
    )
    if s["region"] != r["name"]:
      _fail("CU_FRAME_RANGE", pc, "site crosses logical regions")
    s["min"] = min(s["min"], start)
    s["end"] = max(s["end"], start + length)
    s["count"] += 1
    return start, r

  def load(reg: int, delta: int, length: int, align: int) -> Value:
    start, region = address(reg, delta, length, align)
    if reg != 2:
      check_view(start, length, write=False)
    check_frame(start, length)
    if reuse is not None and region["kind"] == "input":
      reuse.load(start, start + length, op, pc, seq)
    v = memory.get(start, start + length, pc)
    if i in widen_sites and (v.tag != "C" or v.owner not in matrix.complete):
      _fail("CU_DATA_PROVENANCE", pc, "integer widening requires BF16 C after matching END and WAIT")
    if proof is not None:
      term = proof.check_width(v.term, align, pc).shift(start // align)
      if slices is not None and op == "vle32.v":
        slices.ordinary_load(start, length, pc)
      if slices is not None and op == "vle16.v" and slices.load(start, length, rd, pc, seq, v.owner):
        if v.tag != "input" or lmul not in (1, 2) or rd % 2:
          _fail("CU_OPERAND_LOAD", pc, "expected a settled BF16 input and aligned register group")
        return Value("operand", term=term)
      if v.tag == "C":
        if v.owner not in matrix.complete:
          _fail("CU_CHAIN_NOT_CLOSED", pc, "unsettled drain value")
        proof.read_output(start, start + length)
      return Value("input" if v.tag == "input" else "data", term=term)
    if stream is not None and v.tag == "input":
      if op != "vle16.v" or lmul != 2 or vl != 16:
        _fail("CU_OPERAND_LOAD", pc, "a full e16,m2 row is required even for a masked MAC")
      assert v.owner is not None
      row = stream.load(v.owner[0], start, waited, pc)
      return Value("operand", row, owner=v.owner)
    if v.tag == "C":
      if v.owner is not None:
        if v.owner not in matrix.complete or align != 2 or v.n is None:
          _fail("CU_CHAIN_NOT_CLOSED", pc, "expected BF16 C from a settled chain")
        return Value("Cbf16", (start - v.n) // 2, owner=v.owner)
      if matrix.live or not matrix.chains:
        _fail("CU_CHAIN_NOT_CLOSED", pc, "postprocessing before chain completion")
      return Value("Cread")
    if v.owner is not None and v.tag in ("Cread", "post"):
      if v.n is None or align != (4 if v.tag == "Cread" else 2):
        _fail("CU_DATA_PROVENANCE", pc, "invalid width for postprocessing load")
      return Value(v.tag, (start - v.n) // align, owner=v.owner)
    return v

  def store(reg: int, delta: int, length: int, align: int, v: Value) -> None:
    nonlocal c_stores, post_stores
    start, r = address(reg, delta, length, align)
    if reg != 2:
      check_view(start, length, write=True)
    check_frame(start, length, v)
    if selection is not None and selection.submit_seq is None:
      _fail("CU_SELECTION_DOMAIN", pc, "Frame store before guarded MOVE")
    if v.tag in ("unknown", "frame", "operand", "choice") or (
      r["kind"] == "input" and (reuse is None or not reuse.store(start, start + length, op, pc, seq))
    ):
      _fail("CU_FRAME_STORE", pc, "unproved value or immutable input region")
    if i in widen_sites:
      if r["kind"] != "output":
        _fail("CU_OUTPUT_ORDER", pc, "integer ReLU must write final Y")
      _settle(widened_outputs, start, start + length)
    if proof is not None:
      term = proof.literal(align, v.n) if v.tag == "const" and v.n is not None else v.term
      stored = proof.check_width(term, align, pc).shift(-(start // align))
      if v.tag == "drain":
        row_value = matrix.store_row(v, start, length, pc)
        v = Value("C", row_value.n, seq, row_value.owner, stored, vector_store=True)
        c_stores += 1
      else:
        v = Value(
          "data",
          writer=seq if r["kind"] == "output" else -1,
          term=stored,
          vector_store=op == "vse16.v",
        )
      if r["kind"] == "output":
        if 1 in phases:
          _fail("CU_OUTPUT_ORDER", pc, "write after publication")
        # A direct drain may be final, but is not eligible for a move until END and WAIT.
        proof.write_output(start, start + length, v.tag == "C", pc)
        egress.put(start, start + length, Value("dirty"))
        if v.tag != "C":
          post_stores += 1
      if op == "vse16.v":
        vector_stores.append({"seq": seq, "pc": pc, "frame_offset": start, "byte_length": length})
      memory.put(start, start + length, v)
      return
    if v.tag == "Cbf16":
      _fail("CU_DATA_PROVENANCE", pc, "unwidened C cannot initialize a postprocessing stripe")
    if v.owner is not None and v.tag in ("Cread", "post"):
      # In registers n is an element ordinal; in memory it is the address bias
      # of element zero. Adjacent widened elements therefore merge into one run.
      if v.n is None or align != (4 if v.tag == "Cread" else 2):
        _fail("CU_DATA_PROVENANCE", pc, "invalid width for postprocessing store")
      v = Value(v.tag, start - align * v.n, owner=v.owner)
    if v.tag == "drain":
      v = matrix.store_row(v, start, length, pc)
      c_stores += 1
    elif r["kind"] == "output":
      if 1 in phases or (matrix.chains and (v.tag != "post" or (matrix.live and not tracked_matrix))):
        _fail("CU_OUTPUT_ORDER", pc, "final Y must be computed from C after END and before publication")
      if v.tag in ("Cread", "C", "row"):
        _fail("CU_OUTPUT_ORDER", pc, "intermediate matrix value is not Y")
      post_stores += 1
    if r["kind"] == "output":
      if 1 in phases:
        _fail("CU_OUTPUT_ORDER", pc, "write after publication")
      egress.put(start, start + length, Value("dirty"))
    memory.put(start, start + length, v)

  def autonomous(event: int, *, opening: bool = False) -> set[int]:
    todo = [event]
    seen: set[int] = set()
    while todo:
      dep = todo.pop()
      if dep in seen:
        continue
      seen.add(dep)
      producer = event_action[dep]
      # A newer open incarnation cannot invalidate a dependency whose
      # required ordinal already passed WAIT, or satisfy a later one early.
      if issued[dep] < issued[event] or (
        waited[dep] < issued[event]
        and producer in matrix.live
        and matrix.live[producer].last != "end"
        and not (opening and dep == event)
      ):
        _fail("CU_WAIT_BEFORE_PRODUCER", pc, "completion depends on future issue")
      todo.extend(events[dep]["after"])
    return seen

  while i < len(words):
    pc = i * 4
    w = words[i]
    op = forms[i]
    seq += 1
    if reuse is not None and pc in reuse.starts:
      # Enter once, even when a loop's branch lies past the last permitted
      # access. The backedge cannot restore the preceding input lifetime.
      for epoch in reuse.starts.pop(pc):
        check_frame(epoch.start, epoch.end - epoch.start)
        if slices is not None:
          slices.unlocked(epoch.start, epoch.end, pc)
        epoch.enter(memory)
    if matrix.selected is not None and op not in _PARENTS:
      _fail("CU_SELECT_PENDING", pc, "only the adjacent matrix parent can consume a selector")
    if (
      (multi or v3)
      and op in ("msetmtype", "msettn")
      and not any(c.last != "end" for c in matrix.live.values())
    ):
      _fail("CU_OPERATION_BINDING", pc, "matrix configuration without an open chain")
    rd = (w >> 7) & 31
    rs = (w >> 15) & 31
    rt = (w >> 20) & 31
    imm = ((w >> 20) ^ 2048) - 2048
    if i in loops and active_loop != i:
      active_loop = i
      iteration = 1
      bound = number(gpr[loops[i][1]], "CU_UNPROVED_CONTROL_FLOW")
      if not 1 <= bound <= _MAX_STATIC_TRIP:
        _fail("CU_UNPROVED_CONTROL_FLOW", pc, "trip count outside proven bounds")
      trip[i] = bound
    if rd == 2 and op in ("vsetivli", "msettn", "lhu"):
      _fail("CU_STACK_UNKNOWN", pc, "non-Frame value written to sp")
    counts[op] += 1
    if op == "bne":
      if stages:
        _fail("CU_PARAM_INCOMPLETE", pc, "staged parameters cannot straddle loop iterations")
      if active_loop < 0 or loops[active_loop] != (i, rs):
        _fail("CU_UNPROVED_CONTROL_FLOW", pc, "invalid loop edge")
      n = number(gpr[rs], "CU_UNPROVED_CONTROL_FLOW")
      if n != trip[active_loop] - iteration:
        _fail("CU_UNPROVED_CONTROL_FLOW", pc, "inconsistent induction")
      if n:
        if reuse is not None:
          reuse.backedge(active_loop * 4, pc)
        iteration += 1
        i = active_loop
        continue
      active_loop = -1
      iteration = 0
    elif op.startswith("nexus."):
      f3 = (w >> 12) & 7
      attr = op.removeprefix("nexus.cu.param.")
      param = op.startswith("nexus.cu.param.")
      if rd or f3 != (1 if param else 5):
        _fail("CU_CARRIER_FORM", pc, op)
      site = sites.setdefault(
        pc,
        {
          "pc": pc,
          "csr": op,
          "operand": rs,
          "loop": None if active_loop < 0 else 4 * active_loop,
          "count": 0,
        },
      )
      site["count"] += 1
      if param:
        if selection is not None and attr in stages:
          _fail("CU_PARAM_INCOMPLETE", pc, "overwritten parameter before submit")
        val = parameter(gpr[rs], attr)
        writers.setdefault(pc, set()).add(gpr[rs].writer)
        stages[attr] = gpr[rs]
        src = sources.setdefault(
          (pc, attr), {"pc": pc, "field": attr, "register": rs, "min": val, "max": val}
        )
        src["min"] = min(src["min"], val)
        src["max"] = max(src["max"], val)
      elif op == _SELECT:
        matrix.select(rs, pc, seq, mode_name)
      elif op == "nexus.cu.action.submit":
        if rs >= len(a):
          _fail("CU_INDEX_OUT_OF_DOMAIN", pc, "no sealed action")
        row = a[rs]
        e = row["event"]
        kind = row["kind"]
        if selection is not None and stages and row.get("carrier") != "dynamic_range":
          _fail("CU_PARAM_INCOMPLETE", pc, "staged parameters require a dynamic MOVE")
        off = ext = size = 0
        if e in pending:
          _fail("CU_DUPLICATE_SUBMIT", pc, "previous incarnation has not been consumed")
        if stream is not None and issued[e] and row.get("direction") != "frame_to_l2":
          _fail("CU_OPERAND_REUSE", pc, "stream inputs, phase and chain ordinals are single-use")
        # A response may return a mover credit, but STORED still claims a terminal
        # until WAIT. A blocked submit cannot depend on a later WAIT freeing one.
        if terminal_limit is not None and len(pending) >= terminal_limit:
          _fail("CU_TERMINAL_CAPACITY", pc, f"{terminal_limit} unconsumed action terminals")
        if kind == "move":
          incoming = row["direction"] == "l2_to_frame"
          if (0 if incoming else 1) in phases:
            _fail("CU_PHASE_ORDER", pc, "move after publication of the corresponding phase")
          # One move credit per direction: an older move must be able to release it without
          # this new submit (or any later instruction) executing.
          for prior in pending:
            if a[event_action[prior]].get("direction") == row["direction"]:
              autonomous(prior)
          begin = row["frame_offset"]
          ext = l2 = row["l2_offset"]
          size = row["byte_length"]
          off = begin
          if row["carrier"] == "dynamic_range":
            if set(stages) != {"l2_offset", "frame_offset", "length", "token"}:
              _fail("CU_PARAM_INCOMPLETE", pc, "four fresh parameters required")
            off = parameter(stages["frame_offset"], "frame_offset")
            ext = parameter(stages["l2_offset"], "l2_offset")
            length = number(stages["length"], "CU_RANGE")
            if (
              not length
              or off < begin
              or ext < l2
              or off + length > begin + size
              or ext + length > l2 + size
              or stages["token"].n != e
            ):
              _fail("CU_DYNAMIC_RANGE", pc, "dynamic interval or token exceeds selected action")
            if (ext | off | length) & 1:
              _fail("CU_ALIGNMENT", pc, "BF16 move alignment")
            size = length
          if selection is not None:
            selection.submit(row, (rs, issued[e] + 1), stages, ext, size, seq, pc)
          r = memory.region(off, size, pc)
          if r["kind"] != ("input" if incoming else "output"):
            _fail("CU_MOVE_REGION_KIND", pc, "move outside authorized operand")
          check_view(off, size, write=incoming)
          check_frame(off, size)
          if incoming and reuse is not None:
            reuse.inbound(off, off + size, pc)
          if incoming and slices is not None:
            slices.submit((rs, issued[e] + 1), off, off + size, pc)
          if incoming and stream is not None:
            stream.submit(rs, pc)
          if not incoming:
            if proof is not None:
              proof.submit(rs, issued[e] + 1, off, ext, size, memory.parts(off, off + size, pc), pc, seq)
            elif tracked_matrix:
              for _, _, output in memory.parts(off, off + size, pc):
                if output.tag != "post" or output.owner not in matrix.complete:
                  _fail("CU_OUTPUT_ORDER", pc, "C is not final Y")
            else:
              v = memory.get(off, off + size, pc)
              if matrix.chains and v.tag != "post":
                _fail("CU_OUTPUT_ORDER", pc, "C is not final Y")
        elif kind == "phase":
          if (
            matrix.unopened or matrix.live or buffered_phase is not None or ((multi or v3) and 1 in phases)
          ):
            _fail("CU_PHASE_ORDER", pc, "overlapping group lifetime")
          buffered_phase = rs
        elif kind == "chain":
          matrix.open(rs, issued[e] + 1, pc)
        pending[e] = Pending(pc, iteration, off, ext, size)
        issued[e] += 1
        if proof is not None:
          submit = {"seq": seq, "action": rs, "incarnation": issued[e]}
          if kind == "move":
            submit.update(frame_offset=off, l2_offset=ext, length=size)
          elif kind == "chain":
            submit["chain"] = matrix.chains.index(rs)
          proof.submissions.append(submit)
        if kind == "phase":
          # WAIT may occur much later. A group cannot be granted while an
          # input producer for this generation is still a future instruction.
          autonomous(e)
        elif (multi or v3) and kind == "chain":
          autonomous(e, opening=True)
        stages.clear()
      elif op == "nexus.cu.chain.end":
        matrix.end(rs, pc)
        if slices is not None and not matrix.unopened and all(
          c.last == "end" for c in matrix.live.values()
        ):
          slices.release(pc)
      elif op == "nexus.event.wait":
        if rs not in pending:
          _fail("CU_WAIT_BEFORE_PRODUCER", pc, "no accepted producer of this event incarnation")
        seen = autonomous(rs)
        producer = event_action[rs]
        row = a[producer]
        completed = pending.pop(rs)
        submit_pc = completed.pc
        off, size = completed.frame_offset, completed.length
        if completed.iteration != iteration or sites[submit_pc]["loop"] != site["loop"]:
          _fail("CU_EVENT_ITERATION", pc, "producer is from another iteration")
        if site.setdefault("producer_pc", submit_pc) != submit_pc:
          _fail("CU_EVENT_ITERATION", pc, "wait is not dominated by one static producer")
        site["depends_on"] = sorted(seen - {rs})
        waited[rs] += 1
        if row["kind"] == "move" and row["direction"] == "l2_to_frame":
          source = (producer, waited[rs]) if stream is not None or slices is not None else None
          incoming_term = (
            proof.ingress(producer, waited[rs], off, completed.l2_offset, seq, pc) if proof else None
          )
          memory.put(off, off + size, Value("input", owner=source, term=incoming_term))
        if row["kind"] == "move" and row["direction"] == "frame_to_l2":
          egress.put(off, off + size, Value("settled"))
          _settle(settled_l2[row["binding"]], completed.l2_offset, completed.l2_offset + size)
          if proof is not None:
            proof.delivered(producer, waited[rs], pc, seq)
          elif tracked_matrix:
            delta = completed.l2_offset - off
            for lo, hi, output in memory.parts(off, off + size, pc):
              assert output.n is not None
              # The outstanding move excluded every Frame access to this source.
              destinations[row["binding"]].put(
                lo + delta, hi + delta, Value("post", output.n + delta, owner=output.owner)
              )
        if row["kind"] == "phase":
          matrix.begin(
            row["instances"], seq, phase_ordinal=matrix.phase_actions.index(producer) if v3 else None
          )
          buffered_phase = None
          if slices is not None:
            slices.begin(matrix.phase_actions.index(producer), seq)
        if row["kind"] == "chain":
          matrix.wait(producer, pc)
          if slices is not None:
            slices.waited(matrix.chains.index(producer))
          if proof is not None:
            proof.settle_chain(matrix.chains.index(producer), waited[rs], seq)
      elif op == "nexus.phase.signal":
        if rs not in (0, 1) or rs in phases:
          _fail("CU_PHASE_ORDER", pc, "invalid or duplicate publication")
        direction = "l2_to_frame" if rs == 0 else "frame_to_l2"
        targets = [r["event"] for r in a if r.get("direction") == direction]
        if (
          not targets
          or any(not waited[e] or e in pending for e in targets)
          or (rs == 1 and (0 not in phases or matrix.live or matrix.unopened or buffered_phase is not None))
        ):
          _fail("CU_PHASE_ORDER", pc, "phase precedes a required terminal")
        if rs == 1:
          for region in memory.regions:
            if region["kind"] == "output" and any(
              state.tag != "settled"
              for _, _, state in egress.parts(region["offset"], region["offset"] + region["size_bytes"], pc)
            ):
              _fail("CU_OUTPUT_ORDER", pc, "all output bytes must have moved after their last store")
          for index, ranges in settled_l2.items():
            binding = policy["bindings"][index]
            if ranges != [(0, binding["byte_length"])]:
              _fail(
                "CU_L2_OUTPUT_INCOMPLETE",
                pc,
                f"{binding['name']}: settled {ranges}, expected [0,{binding['byte_length']})",
              )
          if proof is not None:
            proof.publish(pc)
          elif tracked_matrix:
            frame_outputs = (
              part
              for region in memory.regions
              if region["kind"] == "output"
              for part in memory.parts(region["offset"], region["offset"] + region["size_bytes"], pc)
            )
            matrix.check_y(frame_outputs, pc, "Frame", ordered=bool(widen_sites))
            matrix.check_y(
              (run for dest in destinations.values() for run in dest.runs),
              pc,
              "L2",
              ordered=bool(widen_sites),
            )
        phases.add(rs)
      elif op == "nexus.task.ret":
        if (
          rs
          or i != len(words) - 1
          or phases != {0, 1}
          or pending
          or stages
          or matrix.live
          or matrix.unopened
          or (stack_top is not None and gpr[2].n != stack_top)
          or any(not waited[e] for e in event_action)
        ):
          _fail("CU_TERMINATOR", pc, "STOP must be last, zero and have no open obligations")
        if slices is not None:
          slices.finish(pc)
      else:
        _fail("CU_CARRIER_FORM", pc, "legacy helper is not a CU action")
    elif op in ("lui", "addi", "add", "xor", "slli"):
      x = gpr[rs]
      y = gpr[rt]
      v = UNKNOWN
      if rd:
        parents = scalar_sources.setdefault(pc, set())
        if op != "lui":
          parents.add(x.writer)
        if op in ("add", "xor"):
          parents.add(y.writer)
      if op == "lui":
        v = Value("const", w & 0xFFFFF000, pc)
      elif op == "addi" and x.n is not None and x.tag in ("frame", "const", "choice"):
        v = Value(x.tag, x.n + imm, pc, stride=x.stride)
      elif (
        op == "add"
        and x.n is not None
        and y.n is not None
        and {x.tag, y.tag} <= {"const", "frame", "choice"}
        and (x.tag != "frame" or y.tag != "frame")
      ):
        stride = x.stride + y.stride
        tag = "frame" if "frame" in (x.tag, y.tag) else "choice" if stride else "const"
        v = Value(tag, x.n + y.n, pc, stride=stride)
      elif op == "slli" and x.tag in ("const", "choice") and x.n is not None:
        v = Value(x.tag, x.n << rt, pc, stride=x.stride << rt)
      elif op == "xor" and rs == rt:
        v = Value("const", 0, pc)
      elif proof is not None and x.term is not None and op == "slli" and rt == 16:
        bf16 = proof.check_width(x.term, 2, pc)
        v = Value("data", writer=pc, term=proof.transform("widen_bf16_fp32", (bf16,), seq, pc))
      elif x.term is not None and op == "addi" and imm == 0:
        v = Value("data", writer=pc, term=x.term)
      elif op == "slli" and x.tag == "Cbf16" and rt == 16:
        v = Value("Cread", x.n, pc, x.owner)
      elif (
        op == "slli" and rt == 16 and x.owner is None and x.tag in ("input", "Cread", "computed", "post")
      ):
        v = Value(x.tag, None, pc)
      if (
        v.tag in ("frame", "const", "choice")
        and v.n is not None
        and (not 0 <= v.n <= U32 or (v.stride and v.at(U16_MAX) > U32))
      ):
        _fail("CU_OVERFLOW", pc, "no wrapped scalar/pointer derivations")
      if rd == 2:
        if v.tag != "frame" or v.n is None or v.stride:
          _fail("CU_STACK_UNKNOWN", pc, "SP not established in Frame")
        if stack_top is None:
          region = next(
            (r for r in memory.regions if r["kind"] == "scratch" and r["offset"] + r["size_bytes"] == v.n),
            None,
          )
          if region is None or region["name"] in touched_nonstack:
            _fail("CU_STACK_UNKNOWN", pc, "expected top of dedicated scratch")
          stack_region = region["name"]
          stack_top = v.n
          stack_min = v.n
        assert stack_min is not None and stack_top is not None
        stack_min = min(stack_min, v.n)
        if v.n > stack_top or (
          v.n < stack_top and memory.region(v.n, stack_top - v.n, pc)["kind"] != "scratch"
        ):
          _fail("CU_STACK_UNKNOWN", pc, "stack overlaps live data")
        if (
          stack_region is not None
          and v.n < stack_top
          and memory.region(v.n, stack_top - v.n, pc)["name"] != stack_region
        ):
          _fail("CU_STACK_UNKNOWN", pc, "stack crosses its allocation")
      if rd:
        gpr[rd] = v
    elif op == "lhu":
      v = load(rs, imm, 2, 2)
      if rd:
        if selection is not None and proof is not None and proof.selector_input(v, seq, pc):
          gpr[rd] = Value("choice", 0, pc, stride=1)
        else:
          # An ordinal is provenance, never a concrete GPR value.
          gpr[rd] = Value(v.tag, v.n if v.owner is not None else None, pc, v.owner, v.term)
    elif op in ("sw", "sh"):
      simm = ((w >> 25) << 5) | rd
      length = 4 if op == "sw" else 2
      store(rs, (simm ^ 2048) - 2048, length, length, gpr[rt])
    elif op == "vsetivli":
      vt = (w >> 20) & 1023
      sew = 8 << ((vt >> 3) & 7)
      lmul = 1 << (vt & 7)
      if rs > 128 * lmul // sew:
        _fail("CU_VECTOR_MODE", pc, "AVL exceeds target VLMAX; exact VL is not statically assumed")
      vl = rs
      if modes is not None:
        mode_name = transition("CLEARED")
        modes = None
        mode_row = None
        mode_family = None
      if rd:
        gpr[rd] = Value("const", vl, pc)
    elif op == "msetmtype":
      pair = (number(gpr[rs], "CU_MATRIX_MODE"), number(gpr[rt], "CU_MATRIX_MODE"))
      if v3:
        open_families = {c.family for c in matrix.live.values() if c.last != "end"}
        found = [
          (fam, row)
          for fam in open_families
          if (row := _family_modes(fam).get(pair)) is not None
        ]
        if len(found) != 1:
          _fail("CU_MATRIX_MODE", pc, "not an enabled mode for any open chain family")
        target_family, row = found[0]
        mode_name = transition(row["name"], target_family)
        modes = pair
        mode_row = row
        mode_family = target_family
        vt = int(row["vtype"])
        sew = 8 << ((vt >> 3) & 7)
        lmul = 1 << (vt & 7)
      else:
        modes = pair
        if modes not in (acc_mode, mac_mode):
          _fail("CU_MATRIX_MODE", pc, "not a full-block reference mode")
        mode_name = transition("FP32-MAC" if modes == acc_mode else "BF16-MAC-TK2")
        sew, lmul = (32, 4) if modes == acc_mode else (16, 2)
      vl = 0
    elif op == "msettn":
      if modes is not None and vl:
        transition(mode_name, mode_family)
      vl = number(gpr[rs], "CU_MATRIX_MODE")
      if v3:
        if modes is None or mode_row is None or mode_family is None:
          _fail("CU_MATRIX_MODE", pc, "msettn requires an active matrix mode")
        if int(mode_row["mtwiden"]) == 1:
          if vl != phys_tn:
            _fail("CU_MATRIX_MODE", pc, f"accumulator transport requires physical TN={phys_tn}")
        else:
          allowed_ns = {
            c.cols for c in matrix.live.values() if c.last != "end" and c.family == mode_family
          }
          if vl not in allowed_ns:
            _fail("CU_MATRIX_MODE", pc, f"matrix N={vl} does not match any open {mode_family} chain")
      elif modes is None or (vl != 16 and not (multi and modes == mac_mode and vl in (8, 12))):
        _fail("CU_MATRIX_MODE", pc, "unproved matrix N extent")
      if rd:
        gpr[rd] = UNKNOWN
    elif op in ("vle16.v", "vle32.v", "vse16.v"):
      width = 32 if op == "vle32.v" else 16
      if not vl or sew != width:
        _fail("CU_VECTOR_MODE", pc, "unit-stride access requires known matching SEW/VL")
      if i in widen_sites and op == "vle16.v" and (
        modes is not None or lmul != 1 or vl != (words[i + 1] >> 15) & 31
      ):
        _fail("CU_VECTOR_MODE", pc, "C load must use e16,m1 at the exact widening VL")
      length = vl * (width // 8)
      if op == "vse16.v":
        store(rs, 0, length, 2, vread(rd, width, vl))
      else:
        vwrite(rd, lmul, width, vl, load(rs, 0, length, width // 8))
    elif op == "vzext.vf2":
      v = vread(rt, 16, vl)
      # These bits are NOT FP32 and cannot enter the value calculus until shifted.
      vwrite(rd, lmul, 32, vl, Value("zext", v.n, owner=v.owner, term=v.term))
    elif op == "vsll.vi":
      v = vread(rt, 32, vl)
      if v.tag != "zext":
        _fail("CU_DATA_PROVENANCE", pc, "expected fresh zero extension")
      if proof is not None:
        bf16 = proof.check_width(v.term, 2, pc)
        v = Value("data", term=proof.transform("widen_bf16_fp32", (bf16,), seq, pc))
      else:
        v = Value("Cread", v.n, owner=v.owner)
      vwrite(rd, lmul, 32, vl, v)
    elif op in _PARENTS:
      step = _PARENTS[op]
      mt = (w >> 8) & 15
      rowid = None
      if step == "drain":
        tss = number(gpr[rs], "CU_DRAIN")
        if tss & ~((15 << 27) | 15):
          _fail("CU_DRAIN", pc, "invalid tile-row selector")
        mt, rowid = tss >> 27, tss & 15
      if v3:
        want_widen = 2 if step == "mac" else 1
        if not vl or modes is None or mode_row is None or int(mode_row["mtwiden"]) != want_widen:
          _fail("CU_DRAIN" if step == "drain" else "CU_CHAIN_ORDER", pc, "matrix mode not configured")
      elif not vl or modes != (mac_mode if step == "mac" else acc_mode):
        _fail("CU_DRAIN" if step == "drain" else "CU_CHAIN_ORDER", pc, "matrix mode not configured")
      owner = matrix.parent(step, pc, seq, mode_name, vl, mt, rowid)
      if proof is not None and step == "seed":
        assert matrix.grant is not None
        proof.seed(matrix.chains.index(owner[0]), owner[1], matrix.grant.phase_generation, seq)
      if step == "mac" and stream is not None:
        # VTFMM_ALT: A is vs2 (bits 24:20), B is vs1 (19:15).
        stream.mac(owner[0], rt, rs, vread, pc)
      elif step == "mac" and v3:
        assert mode_row is not None
        tk = int(mode_row["tk"])
        chain = matrix.live[owner[0]]
        chain_id = matrix.chains.index(owner[0])
        if rt == rs or (tk == 2 and abs(rt - rs) == 4):
          _fail("CU_MATRIX_INPUT", pc, "A and B matrix operand registers must be disjoint")
        if matrix.chain_specs[chain_id]["source"] == "preload":
          assert slices is not None
          slices.mac(chain_id, owner[1], chain.k_done, tk, rt, rs, pc, seq)
        else:
          for j in range(tk):
            a_term = read_mac_operand(rt + 4 * j, chain.rows).term
            b_term = read_mac_operand(rs + 4 * j, chain.cols).term
            if a_term is None or a_term.first is None or b_term is None or b_term.first is None:
              _fail("CU_MATRIX_INPUT", pc, "matrix operand lacks proven L2 input provenance")
            k_idx = chain.k_done + j
            if chain.a_source is None:
              chain.a_source = (a_term.node, a_term.first)
              chain.b_source = (b_term.node, b_term.first)
            else:
              assert chain.b_source is not None
              a_node, a_base = chain.a_source
              b_node, b_base = chain.b_source
              if a_term.node != a_node or a_term.first != a_base + k_idx * chain.rows:
                _fail("CU_MATRIX_INPUT", pc, f"A operand at k={k_idx} does not match ascending K layout")
              if b_term.node != b_node or b_term.first != b_base + k_idx * chain.cols:
                _fail("CU_MATRIX_INPUT", pc, f"B operand at k={k_idx} does not match ascending K layout")
        mac_steps.append(
          {
            "seq": seq,
            "chain": chain_id,
            "tk": tk,
            "incarnation": owner[1],
            "consumed_k": chain.k_done,
          }
        )
        chain.k_done += tk
      elif step == "mac":
        # TK2 consumes both preloaded groups on each side, even for a final masked N.
        for reg in (rs, rs + 4, rt, rt + 4):
          if vread(reg, 16, 16).tag != "input":
            _fail("CU_MATRIX_INPUT", pc, "matrix operand must be a loaded input")
      elif step == "drain":
        if stream is not None:
          stream.drain(owner[0], pc)
        assert rowid is not None
        acc = proof.drain(matrix.chains.index(owner[0]), owner[1], rowid, seq, pc) if proof else None
        vwrite(rd, 4, 32, 16, Value("row", rowid, owner=owner, term=acc))
    elif op == "vfncvtbf16.f.f.w":
      if not vl or sew != 16:
        _fail("CU_VECTOR_MODE", pc, "BF16 narrowing requires known 16-bit configuration")
      v = vread(rt, 32, vl)
      if v3 and v.tag == "row":
        src_chain = matrix.live.get(v.owner[0]) if v.owner is not None else None
        if src_chain is None or src_chain.owner != v.owner:
          _fail("CU_DRAIN", pc, "stale matrix drain row")
        if vl != src_chain.cols:
          _fail("CU_DRAIN", pc, f"drain narrow requires exact {src_chain.cols} active columns, got {vl}")
      if proof is not None:
        narrowed = proof.transform("narrow_rne", (proof.check_width(v.term, 4, pc),), seq, pc)
        v = Value("drain", v.n, owner=v.owner, term=narrowed) if v.tag == "row" else Value(
          "data", term=narrowed
        )
      elif v.tag == "row":
        v = Value("drain", v.n, owner=v.owner)
      vwrite(rd, lmul, 16, vl, v)
    elif op in _FP_TRANSFORMS:
      if sew != 32 or not vl:
        _fail("CU_VECTOR_MODE", pc, "expected nonempty FP32 vector")
      # Ordinary RVV syntax is vd, vs2, vs1. Fused multiply-add is vd(acc), vs1, vs2.
      regs = (rd, rs, rt) if op == "vfmacc.vv" else (rt, rs)
      operands = [vread(k, 32, vl) for k in regs]
      if i in widen_sites:
        zero = operands[1]
        if proof is not None:
          positive_zero = zero.term == proof.literal(4, 0)
        else:
          positive_zero = zero.tag == "const" and zero.n == 0
        if not positive_zero:
          _fail("CU_DATA_PROVENANCE", pc, "integer ReLU requires literal FP32 +0")
      tags = {value.tag for value in operands}
      if proof is not None:
        if not tags <= {"input", "data"}:
          _fail("CU_DATA_PROVENANCE", pc, "direct matrix FP32 arithmetic is not authorized")
        args = tuple(proof.check_width(value.term, 4, pc) for value in operands)
        result = proof.transform(_FP_TRANSFORMS[op], args, seq, pc)
        vwrite(rd, lmul, 32, vl, Value("data", term=result))
        i += 1
        continue
      if not tags <= {"const", "input", "Cread", "post", "computed"}:
        _fail("CU_DATA_PROVENANCE", pc, "not an initialized arithmetic operand")
      origins = {(value.owner, value.n) for value in operands if value.owner is not None}
      if len(origins) > 1:
        _fail("CU_DATA_PROVENANCE", pc, "mixing independent chain results")
      tag = "post" if tags & {"Cread", "post"} else "computed" if tags & {"input", "computed"} else "const"
      origin, ordinal = next(iter(origins), (None, None))
      vwrite(rd, lmul, 32, vl, Value(tag, ordinal, owner=origin))
    else:
      _fail("CU_UNPROVED_INSTRUCTION", pc, op)
    i += 1
  proven_stack_low = proven_stack_top = 0
  if stack_min is not None and stack_top is not None and stack_min < stack_top:
    proven_stack_low, proven_stack_top = stack_min, stack_top
  if v3:
    assert target is not None and policy_sha256 is not None
    # All other cases must have exactly this stack interval (audit_selection).
    if selection is None or selection.index == 0:
      validate_r5_policy(
        policy,
        target=target,
        expected_sha256=policy_sha256,
        text_bytes=4 * len(words),
        stack_low=proven_stack_low,
        stack_top=proven_stack_top,
      )
    if matrix.operations:
      by_op: dict[int, list[int]] = {}
      for op_idx, parent_pc, _, _ in matrix.parents:
        by_op.setdefault(op_idx, []).append(parent_pc)
      for op_idx, op_row in enumerate(matrix.operations):
        pcs = by_op.get(op_idx)
        if not pcs:
          _fail("CU_OPERATION_UNUSED", pc, f"operations[{op_idx}] was never consumed by the ELF")
        span_begin, span_end = min(pcs), max(pcs) + 4
        if op_row["pc_begin"] != span_begin or op_row["pc_end"] != span_end:
          _fail(
            "CU_OPERATION_PC",
            op_row["pc_begin"],
            f"operations[{op_idx}] does not match linked span [{span_begin},{span_end})",
          )
  report = {
    "version": R5_VERSION if v3 else ("cn_cu_progress_audit/v3" if multi else VERSION),
    "instruction_count": len(words),
    "effective_forms": dict(sorted(counts.items())),
    "loops": [
      {"header_offset": 4 * h, "branch_offset": 4 * loops[h][0], "trip_count": n} for h, n in trip.items()
    ],
    "helper_sites": list(sites.values()),
    "dynamic_sources": [{**src, "writer_pcs": sorted(writers[src["pc"]])} for src in sources.values()],
    "memory_spans": list(spans.values()),
    "settled_l2_outputs": {
      policy["bindings"][idx]["name"]: [[lo, hi] for lo, hi in ranges] for idx, ranges in settled_l2.items()
    },
    "stack_bytes": 0 if stack_min is None or stack_top is None else stack_top - stack_min,
    "scalar_sources": {str(k): sorted(v) for k, v in scalar_sources.items()},
    "c_y_witness": {"matrix_drain_stores": c_stores, "final_output_stores": post_stores},
    "event_incarnations": {str(k): v for k, v in sorted(waited.items())},
  }
  if selection is not None:
    report["version"] = R5_SELECTION_VERSION
  if multi or v3:
    if multi and len({index for index, *_ in matrix.parents}) != len(matrix.operations):
      _fail("CU_OPERATION_UNUSED", pc, "the ELF did not consume every sealed operation")
    report["text_sha256"] = text_sha256
    if v3:
      assert policy_sha256 is not None
      report["policy_sha256"] = policy_sha256
      report["stack_low"] = proven_stack_low
      report["stack_top"] = proven_stack_top
      report["vector_stores"] = vector_stores
      report["mac_steps"] = mac_steps
      if reuse is not None:
        recycled = [epoch.report() for epoch in reuse.epochs if epoch.stores]
        if recycled:
          report["frame_reuse"] = {"schema": "cn_cu_frame_reuse/v1", "ranges": recycled}
      if slices is not None:
        report["operand_slices"] = slices.slices
    report["matrix_parents"] = [
      {"operation": index, "pc": parent_pc, "mt": mt, "tn": tn, "count": count}
      for (index, parent_pc, mt, tn), count in sorted(matrix.parents.items())
    ]
  if proof is not None:
    report.update(proof.report())
    return CuProgressInspection(report, proven_stack_low, proven_stack_top)
  return CuProgressInspection(report, stack_min or 0, stack_top or 0)


_I32_MIN = -(1 << 31)
_I32_MAX = (1 << 31) - 1
_V4_PREDECESSORS = {"seed": ("open",), "mac": ("seed", "mac"), "drain": ("mac", "drain")}
_V4_MAX_TILES = 16


@dataclass(frozen=True, slots=True)
class _V4Scalar:
  tag: str
  n: int | None = None
  writer: int = -1
  stride: int = 0
  cell: V4Cell | None = None
  branch_origin: tuple[int, int] | None = None

  def at(self, index: int) -> int:
    assert self.n is not None
    return self.n + self.stride * index


_V4_ZERO = _V4Scalar("const", 0)
_V4_UNKNOWN = _V4Scalar("unknown")


@dataclass(frozen=True, slots=True)
class _V4VecReg:
  group: int
  width: int
  lanes: int
  tag: str  # "data" | "zext" | "row" | "drain" | "operand"
  cells: tuple[V4Cell | None, ...]
  owner: _Owner | None = None
  row_id: int | None = None


@dataclass(frozen=True, slots=True)
class _V4Pending:
  pc: int
  loop_stack: tuple[tuple[int, int, int], ...]
  frame_offset: int
  l2_offset: int
  length: int
  selected_vid: int | None = None


@dataclass(slots=True)
class _V4Chain:
  owner: _Owner
  chain_ord: int
  slot: int
  bank: int
  family: str
  rows: int
  cols: int
  k_total: int
  k_done: int = 0
  last: str = "open"
  mt: int | None = None
  drained: int = 0
  read_rows: int = 0
  stored: int = 0
  base: int | None = None
  seen_local_a: bool = False
  seen_local_b: bool = False

  def clone(self) -> _V4Chain:
    return _V4Chain(
      self.owner,
      self.chain_ord,
      self.slot,
      self.bank,
      self.family,
      self.rows,
      self.cols,
      self.k_total,
      self.k_done,
      self.last,
      self.mt,
      self.drained,
      self.read_rows,
      self.stored,
      self.base,
      self.seen_local_a,
      self.seen_local_b,
    )


class _V4MatrixProof:
  """Per-path v4 matrix chain, bank, parent, N=1 disambiguation, and last_use state machine."""

  def __init__(
    self,
    policy: dict[str, Any],
    *,
    single_instance: bool,
    phys_tn: int,
  ) -> None:
    self.actions: list[dict[str, Any]] = policy["actions"]
    self.phase_actions: list[int] = [i for i, row in enumerate(self.actions) if row["kind"] == "phase"]
    self.chains: list[int] = [i for i, row in enumerate(self.actions) if row["kind"] == "chain"]
    self.operations: list[dict[str, Any]] = policy["operations"]
    self.chain_specs: list[dict[str, Any]] = policy["chains"]
    self.last_use: dict[str, Any] = policy["last_use"]
    self.single_instance = single_instance
    self.phys_tn = phys_tn
    self.active_phase: int | None = None
    self.phase_generation = 0
    self.unopened: set[int] = set()
    self.live: dict[int, _V4Chain] = {}
    self.complete: set[_Owner] = set()
    self.selected: tuple[int, int, int, int] | None = None  # (action, op_idx, parent_pc, select_seq)
    self.parents: Counter[tuple[int, int, int, int]] = Counter()
    self.prev_incarnation: dict[int, int] = {}
    self.phase_open_counts: Counter[int] = Counter()
    self.final_waited: set[int] = set()
    self.last_use_triggered = False
    self.last_use_cutpoint_seq: int | None = None

  def clone(self) -> _V4MatrixProof:
    copy = object.__new__(_V4MatrixProof)
    copy.actions = self.actions
    copy.phase_actions = self.phase_actions
    copy.chains = self.chains
    copy.operations = self.operations
    copy.chain_specs = self.chain_specs
    copy.last_use = self.last_use
    copy.single_instance = self.single_instance
    copy.phys_tn = self.phys_tn
    copy.active_phase = self.active_phase
    copy.phase_generation = self.phase_generation
    copy.unopened = set(self.unopened)
    copy.live = {k: v.clone() for k, v in self.live.items()}
    copy.complete = set(self.complete)
    copy.selected = self.selected
    copy.parents = Counter(self.parents)
    copy.prev_incarnation = dict(self.prev_incarnation)
    copy.phase_open_counts = Counter(self.phase_open_counts)
    copy.final_waited = set(self.final_waited)
    copy.last_use_triggered = self.last_use_triggered
    copy.last_use_cutpoint_seq = self.last_use_cutpoint_seq
    return copy

  def check_not_locked_out(self, pc: int) -> None:
    if self.last_use_triggered:
      _fail("CU_PHASE_ORDER", pc, "matrix operation after MATRIX_LAST_USE lockout")

  def check_phase_submit(self, phase_action: int, pc: int) -> None:
    self.check_not_locked_out(pc)
    if self.last_use["mode"] == "none":
      _fail("CU_PHASE_ORDER", pc, "phase action forbidden when last_use.mode == none")
    phase_ord = self.phase_actions.index(phase_action)
    if (
      self.last_use["mode"] == "final_matrix_wait"
      and phase_ord == int(self.last_use["final_phase"])
      and self.phase_open_counts[phase_ord] >= 1
    ):
      _fail("CU_PHASE_ORDER", pc, "final_matrix_wait phase cannot be opened more than once")

  def begin(self, demand: int, seq: int, phase_ordinal: int, pc: int) -> None:
    self.check_not_locked_out(pc)
    if (
      self.last_use["mode"] == "final_matrix_wait"
      and phase_ordinal == int(self.last_use["final_phase"])
      and self.phase_open_counts[phase_ordinal] >= 1
    ):
      _fail("CU_PHASE_ORDER", pc, "final_matrix_wait phase opened twice")
    self.phase_open_counts[phase_ordinal] += 1
    self.active_phase = phase_ordinal
    self.phase_generation = seq
    self.unopened = set(range(demand))

  def open(self, action: int, incarnation: int, pc: int) -> None:
    self.check_not_locked_out(pc)
    row = self.actions[action]
    slot = int(row["logical_slot"])
    bank = int(row["bank"])
    chain_ord = self.chains.index(action)
    spec = self.chain_specs[chain_ord]
    if self.active_phase is None or int(spec["phase"]) != self.active_phase:
      _fail("CU_PHASE_ORDER", pc, "chain opened outside its declared owning phase")
    if (
      self.last_use["mode"] == "final_matrix_wait"
      and self.active_phase == int(self.last_use["final_phase"])
      and int(row["event"]) in self.final_waited
    ):
      _fail("CU_PHASE_ORDER", pc, "cannot reopen final_phase chain whose wait event already completed")
    if slot not in self.unopened and not any(
      c.slot == slot and c.last != "end" for c in self.live.values()
    ):
      _fail("CU_CHAIN_ORDER", pc, "slot not granted or already closed")
    if any(c.slot == slot and c.bank == bank for c in self.live.values()):
      _fail("CU_OPERATION_BANK_BUSY", pc, f"bank {bank} on slot {slot} still live until WAIT")
    if incarnation <= self.prev_incarnation.get(chain_ord, 0):
      _fail("CU_CHAIN_ORDER", pc, "non-monotonic chain incarnation")
    self.prev_incarnation[chain_ord] = incarnation
    self.unopened.discard(slot)
    self.live[action] = _V4Chain(
      (action, incarnation),
      chain_ord=chain_ord,
      slot=slot,
      bank=bank,
      family=spec["family"],
      rows=int(spec["m"]),
      cols=int(spec["n"]),
      k_total=int(spec["k"]),
    )

  def select(self, index: int, pc: int, seq: int, mode: str) -> None:
    self.check_not_locked_out(pc)
    if self.single_instance:
      _fail("CU_N1_SELECTOR_FORBIDDEN", pc, "N=1 forbids nexus.cu.chain.select")
    if self.selected is not None:
      _fail("CU_SELECT_PENDING", pc, "previous selector was not consumed")
    if index >= len(self.operations):
      _fail("CU_SELECT_ROW", pc, "operation index outside the sealed table")
    op_row = self.operations[index]
    action = self.chains[int(op_row["chain"])]
    chain = self.live.get(action)
    if self.active_phase is None or chain is None:
      _fail("CU_OPERATION_BINDING", pc, "selected chain is not live in this phase")
    if not int(op_row["pc_begin"]) <= pc + 4 < int(op_row["pc_end"]):
      _fail("CU_SELECT_PC", pc, "selected parent PC outside operation window")
    if mode != op_row["mode"]:
      _fail("CU_SELECT_MODE", pc, f"active mode {mode!r} != operation mode {op_row['mode']!r}")
    if chain.last not in _V4_PREDECESSORS[op_row["step"]]:
      _fail("CU_CHAIN_ORDER", pc, f"invalid step {op_row['step']!r} after {chain.last!r}")
    self.selected = (action, index, pc + 4, seq)

  def parent(
    self, step: str, pc: int, seq: int, mode: str, vl: int, mt: int, row: int | None, tk: int
  ) -> _Owner:
    self.check_not_locked_out(pc)
    if self.single_instance:
      if self.active_phase is None:
        _fail("CU_OPERATION_BINDING", pc, "matrix parent requires a granted phase")
      matches = [
        (idx, op_row)
        for idx, op_row in enumerate(self.operations)
        if op_row["step"] == step
        and int(self.chain_specs[int(op_row["chain"])]["phase"]) == self.active_phase
        and int(op_row["pc_begin"]) <= pc < int(op_row["pc_end"])
      ]
      if not matches:
        _fail("CU_SELECT_PC", pc, "matrix parent outside authorized operation window")
      if len(matches) > 1:
        _fail("CU_N1_AMBIGUOUS_PARENT", pc, "ambiguous N=1 matrix parent window")
      op_idx, op_row = matches[0]
      action = self.chains[int(op_row["chain"])]
      chain = self.live.get(action)
      if chain is None:
        _fail("CU_OPERATION_BINDING", pc, "authorized chain is not live in this phase")
      if mode != op_row["mode"]:
        _fail("CU_SELECT_MODE", pc, f"active mode {mode!r} != operation mode {op_row['mode']!r}")
    else:
      if self.selected is None:
        _fail("CU_SELECT_MISSING", pc, "matrix parent requires an adjacent selector")
      action, op_idx, parent_pc, sel_seq = self.selected
      self.selected = None
      op_row = self.operations[op_idx]
      chain = self.live.get(action)
      if chain is None:
        _fail("CU_OPERATION_BINDING", pc, "selected chain is not live in this phase")
      if pc != parent_pc or seq != sel_seq + 1 or step != op_row["step"] or mode != op_row["mode"]:
        _fail("CU_SELECT_MISMATCH", pc, "matrix parent disagrees with adjacent selector")

    if chain.last not in _V4_PREDECESSORS[step]:
      _fail("CU_CHAIN_ORDER", pc, f"invalid matrix step {step!r} after {chain.last!r}")
    if mt >= _V4_MAX_TILES or (mt & 0b11) or (chain.mt is not None and mt != chain.mt):
      _fail("CU_OPERATION_MT", pc, f"invalid or inconsistent matrix tile mt={mt}")
    expected_vl = chain.cols if step == "mac" else self.phys_tn
    if vl != expected_vl:
      _fail("CU_MATRIX_MODE", pc, f"{step} requires vl={expected_vl}, got {vl}")
    if step == "mac":
      if chain.k_done + tk > chain.k_total:
        _fail("CU_CHAIN_ORDER", pc, f"MAC step exceeds K={chain.k_total}")
    elif step == "drain":
      if chain.k_done != chain.k_total:
        _fail("CU_CHAIN_ORDER", pc, f"drain before K={chain.k_total} complete ({chain.k_done})")
      if row is None or not 0 <= row < chain.rows or (chain.drained & (1 << row)):
        _fail("CU_DRAIN", pc, f"invalid or duplicate drain row {row!r}")
      if not chain.read_rows and any(
        c.slot == chain.slot and 0 < c.read_rows < c.rows for c in self.live.values()
      ):
        _fail("CU_DRAIN_BUSY", pc, "another bank still needs this slot's drain buffer")
      chain.drained |= 1 << row
      chain.read_rows += 1
    chain.mt = mt
    chain.last = step
    self.parents[op_idx, pc, mt, vl] += 1
    return chain.owner

  def store_row(self, owner: _Owner | None, row: int | None, start: int, length: int, pc: int) -> int:
    chain = self.live.get(owner[0]) if owner is not None else None
    if (
      chain is None
      or chain.owner != owner
      or chain.last != "drain"
      or row is None
      or not 0 <= row < chain.rows
      or length != 2 * chain.cols
      or (chain.stored & (1 << row))
    ):
      _fail("CU_DRAIN", pc, "duplicate, stale or invalid drain row store")
    base = start - (2 * chain.cols) * row
    if chain.base is not None and chain.base != base:
      _fail("CU_DRAIN", pc, "one chain's rows do not form one ordered output")
    chain.base = base
    chain.stored |= 1 << row
    return base

  def end(self, ordinal: int, pc: int) -> None:
    if self.selected is not None:
      _fail("CU_SELECT_PENDING", pc, "unconsumed selector before chain END")
    chain = self.live.get(self.chains[ordinal]) if ordinal < len(self.chains) else None
    if (
      chain is None
      or chain.last != "drain"
      or chain.stored != (1 << chain.rows) - 1
      or chain.k_done != chain.k_total
    ):
      _fail("CU_CHAIN_ORDER", pc, "END before complete matrix drain or wrong chain")
    chain.last = "end"

  def wait(self, action: int, seq: int, pc: int) -> None:
    chain = self.live.pop(action, None)
    if chain is None or chain.last != "end":
      _fail("CU_CHAIN_ORDER", pc, "chain WAIT before END or unknown chain")
    self.complete.add(chain.owner)
    chain_phase = int(self.chain_specs[chain.chain_ord]["phase"])
    if not self.live and not self.unopened:
      self.active_phase = None
    if (
      self.last_use["mode"] == "final_matrix_wait"
      and chain_phase == int(self.last_use["final_phase"])
    ):
      ev = int(self.actions[action]["event"])
      if ev in self.last_use["wait_events"]:
        self.final_waited.add(ev)
      if self.final_waited == set(self.last_use["wait_events"]):
        if self.live or self.unopened:
          _fail("CU_PHASE_ORDER", pc, "last_use wait_events completed with live or unopened chains")
        self.last_use_triggered = True
        self.last_use_cutpoint_seq = seq

  def finish(self, pc: int) -> None:
    if self.last_use["mode"] == "final_matrix_wait" and not self.last_use_triggered:
      _fail("CU_PHASE_ORDER", pc, "path exited without completing last_use final_matrix_wait")


@dataclass(frozen=True, slots=True)
class _V4PreloadSource:
  chain: int
  side: int
  lock_id: int
  load_begin: int
  load_end: int
  base: int
  stride: int
  width: int
  dim: int
  k_total: int
  producer_kind: int
  producer_ref: int

  def boundary(self, address: int) -> tuple[int, bool]:
    if address <= self.base:
      return 0, False
    row, delta = divmod(address - self.base, self.stride)
    if row >= self.k_total:
      return self.k_total, False
    return row + (delta >= self.width), 0 < delta < self.width


@dataclass(slots=True)
class _V4ActiveLock:
  lock_id: int
  start: int
  end: int
  producer_kind: int
  move_owner: tuple[int, int] | None
  remaining: int
  consumed_rows: set[tuple[int, int, int]]

  def clone(self) -> _V4ActiveLock:
    return _V4ActiveLock(
      self.lock_id,
      self.start,
      self.end,
      self.producer_kind,
      self.move_owner,
      self.remaining,
      set(self.consumed_rows),
    )


@dataclass(slots=True)
class _V4Slice:
  record: dict[str, int]
  registers: dict[tuple[int, int], int]
  lane_terms: dict[tuple[int, int], tuple[CoordTerm, ...]]

  def matches(self, chain: int, incarnation: int, index: int) -> bool:
    return (
      self.record["chain"] == chain
      and self.record["incarnation"] == incarnation
      and self.record["slice_index"] == index
    )

  def clone(self) -> _V4Slice:
    return _V4Slice(dict(self.record), dict(self.registers), dict(self.lane_terms))


class _V4SourceLockAndPreloadProof:
  """Unified external+local source lock and independent-first_group PRELOAD verifier."""

  def __init__(
    self,
    policy: dict[str, Any],
    chain_actions: list[int],
    proof: V4OutputProof,
    selection_index: int | None,
  ) -> None:
    self._specs: list[dict[str, Any]] = policy["chains"]
    self._actions: list[dict[str, Any]] = [policy["actions"][i] for i in chain_actions]
    self._locks: tuple[dict[str, int], ...] = tuple(project_v4_source_locks(policy))
    views = policy["views"]
    chain_inputs = policy["chain_inputs"]

    # Reconstruct exact key -> lock_id mapping matching project_v4_source_locks().
    key_to_lid: dict[tuple[int, int, int, int, int, int], int] = {}
    lock_vids: list[int] = []
    lock_consumers: list[list[tuple[int, int]]] = []
    sources_by_phase: dict[int, list[_V4PreloadSource]] = {}
    all_sources: list[_V4PreloadSource] = []

    for c_idx, ch in enumerate(self._specs):
      if ch["source"] != "preload":
        continue
      ci = chain_inputs[c_idx]
      for side, (prefix, dim, src_key) in enumerate(
        (("a", int(ch["m"]), "a_src"), ("b", int(ch["n"]), "b_src"))
      ):
        kind = 0 if ci[src_key] == "external" else 1
        ref = int(ch[f"{prefix}_ref"])
        v_idx = int(ch[f"{prefix}_view"])
        f_off = int(views[v_idx]["offset"]) + int(ch[f"{prefix}_offset"])
        stride = int(ch[f"{prefix}_stride"])
        k_tot = int(ch["k"])
        span_len = (k_tot - 1) * stride + 2 * dim
        vid = int(ci[prefix])
        key = (kind, ref, v_idx, f_off, span_len, vid)
        if key not in key_to_lid:
          lid = len(key_to_lid)
          key_to_lid[key] = lid
          lock_vids.append(vid)
          lock_consumers.append([])
        lid = key_to_lid[key]
        lock_consumers[lid].append((c_idx, side))
        src = _V4PreloadSource(
          chain=c_idx,
          side=side,
          lock_id=lid,
          load_begin=int(ch[f"load_{prefix}_begin"]),
          load_end=int(ch[f"load_{prefix}_end"]),
          base=f_off,
          stride=stride,
          width=2 * dim,
          dim=dim,
          k_total=k_tot,
          producer_kind=kind,
          producer_ref=ref,
        )
        sources_by_phase.setdefault(int(ch["phase"]), []).append(src)
        all_sources.append(src)

    ext_l2: list[tuple[int, int, int] | None] = []
    for lid, lock in enumerate(self._locks):
      if lock["producer_kind"] == 0:
        leaf = proof.graph.unwrap_external_leaf(lock_vids[lid])
        if leaf["op"] == "binding_in":
          ext_l2.append((int(leaf["binding"]), int(leaf["offset"]), int(leaf["byte_length"])))
        else:
          assert selection_index is not None
          ext_l2.append(
            (int(leaf["binding"]), int(leaf["offsets"][selection_index]), int(leaf["slice_bytes"]))
          )
      else:
        ext_l2.append(None)

    self._lock_vids: tuple[int, ...] = tuple(lock_vids)
    self._lock_consumers: tuple[tuple[tuple[int, int], ...], ...] = tuple(
      tuple(cs) for cs in lock_consumers
    )
    self._lock_ext_l2: tuple[tuple[int, int, int] | None, ...] = tuple(ext_l2)
    self._sources_by_phase: dict[int, tuple[_V4PreloadSource, ...]] = {
      p: tuple(srcs) for p, srcs in sources_by_phase.items()
    }
    self._all_sources: tuple[_V4PreloadSource, ...] = tuple(all_sources)
    self._source_by_chain_side: dict[tuple[int, int], _V4PreloadSource] = {
      (s.chain, s.side): s for s in all_sources
    }

    # Mutable per-path state:
    self._active_locks: dict[int, _V4ActiveLock] = {}
    self._completed_local_locks: set[int] = set()
    self._phase: int | None = None
    self._generation = 0
    self._next: list[int] = [1] * len(chain_actions)
    self._cursor: list[int] = [0] * len(chain_actions)
    self._groups: dict[tuple[int, int], _V4Slice] = {}
    self._versions: dict[tuple[int, int], int] = {}
    self.slices: list[dict[str, int]] = []

  def clone(self) -> _V4SourceLockAndPreloadProof:
    copy = object.__new__(_V4SourceLockAndPreloadProof)
    copy._specs = self._specs
    copy._actions = self._actions
    copy._locks = self._locks
    copy._lock_vids = self._lock_vids
    copy._lock_consumers = self._lock_consumers
    copy._lock_ext_l2 = self._lock_ext_l2
    copy._sources_by_phase = self._sources_by_phase
    copy._all_sources = self._all_sources
    copy._source_by_chain_side = self._source_by_chain_side
    copy._active_locks = {k: v.clone() for k, v in self._active_locks.items()}
    copy._completed_local_locks = set(self._completed_local_locks)
    copy._phase = self._phase
    copy._generation = self._generation
    copy._next = list(self._next)
    copy._cursor = list(self._cursor)
    copy._groups = {k: v.clone() for k, v in self._groups.items()}
    copy._versions = dict(self._versions)
    copy.slices = [dict(s) for s in self.slices]
    return copy

  @property
  def has_preload(self) -> bool:
    return bool(self._all_sources)

  def begin(self, phase: int, generation: int) -> None:
    self._phase = phase
    self._generation = generation
    self._versions.clear()

  def release(self, pc: int) -> None:
    if self._groups:
      _fail("CU_OPERAND_COUNT", pc, "grant closed with unconsumed preload operand group")
    self._phase = None

  def waited(self, chain: int) -> None:
    self._next[chain] += 1
    self._cursor[chain] = 0

  def unlocked(self, start: int, end: int, pc: int, code: str = "CU_OPERAND_REFILL") -> None:
    if any(start < lk.end and lk.start < end for lk in self._active_locks.values()):
      _fail(code, pc, "preload source lock still has unconsumed readers")

  def check_inbound_submit(
    self, action: int, binding: int, frame_off: int, l2_off: int, length: int, pc: int
  ) -> None:
    self.unlocked(frame_off, frame_off + length, pc, "CU_OPERAND_REFILL")
    frame_end = frame_off + length
    for src in self._all_sources:
      if src.producer_kind != 0 or src.producer_ref != action:
        continue
      ext = self._lock_ext_l2[src.lock_id]
      assert ext is not None
      leaf_b, leaf_l2, _ = ext
      if leaf_b != binding:
        continue
      if (src.base - frame_off) != (leaf_l2 - l2_off):
        continue
      span_end = src.base + (src.k_total - 1) * src.stride + src.width
      if not (frame_off < span_end and src.base < frame_end):
        continue
      first, cut_start = src.boundary(frame_off)
      last, cut_end = src.boundary(frame_end)
      if cut_start or cut_end or first != 0 or last != src.k_total:
        _fail("CU_OPERAND_SOURCE", pc, "inbound MOVE cuts or partially covers preload rows")

  def on_inbound_wait(
    self, action: int, incarnation: int, binding: int, frame_off: int, l2_off: int, length: int, pc: int
  ) -> None:
    frame_end = frame_off + length
    l2_end = l2_off + length
    for lid, lock in enumerate(self._locks):
      if lock["producer_kind"] != 0 or lock["producer_ref"] != action:
        continue
      ext = self._lock_ext_l2[lid]
      assert ext is not None
      leaf_b, leaf_l2, leaf_len = ext
      if leaf_b != binding:
        continue
      l_start = lock["frame_offset"]
      l_end = l_start + lock["byte_length"]
      if (
        frame_off <= l_start
        and l_end <= frame_end
        and l2_off <= leaf_l2
        and leaf_l2 + leaf_len <= l2_end
        and (l_start - frame_off) == (leaf_l2 - l2_off)
      ):
        if lid in self._active_locks:
          _fail("CU_OPERAND_REFILL", pc, f"external source lock {lid} still active")
        self._active_locks[lid] = _V4ActiveLock(
          lock_id=lid,
          start=l_start,
          end=l_end,
          producer_kind=0,
          move_owner=(action, incarnation),
          remaining=lock["expected_reads"],
          consumed_rows=set(),
        )

  def _activate_local_lock(
    self,
    lid: int,
    pc: int,
    seq: int,
    memory: V4Memory,
    proof: V4OutputProof,
    waited: Counter[int],
    pending: dict[int, _V4Pending],
  ) -> _V4ActiveLock:
    lock = self._locks[lid]
    l_start = lock["frame_offset"]
    l_end = l_start + lock["byte_length"]
    self.unlocked(l_start, l_end, pc, "CU_OPERAND_REFILL")
    dep_mask = lock["depends_mask"]
    bit = 0
    rem = dep_mask
    while rem:
      if rem & 1:
        if waited[bit] < 1 or bit in pending:
          _fail("CU_OPERAND_SOURCE", pc, f"local source lock {lid} depends on unsettled event {bit}")
      rem >>= 1
      bit += 1
    for up_key in proof.graph.upstream_chains(self._lock_vids[lid]):
      up_rec = proof.chains.get(up_key)
      if up_rec is None or "wait_seq" not in up_rec or up_rec["wait_seq"] >= seq:
        _fail("CU_CHAIN_NOT_CLOSED", pc, f"local PRELOAD reads unsettled upstream chain {up_key}")
    # Verify full active K-row byte coverage across all consumers of this local lock (Blocker 3).
    ref_view = lock["producer_ref"]
    for c_idx, side in self._lock_consumers[lid]:
      src = self._source_by_chain_side[(c_idx, side)]
      for k_row in range(src.k_total):
        row_start = src.base + k_row * src.stride
        cells = memory.get_lanes(row_start, 2, src.dim, pc)
        for cell in cells:
          if cell.producer_kind not in ("local_scalar", "local_vector", "drain"):
            _fail("CU_OPERAND_SOURCE", pc, "local PRELOAD cannot consume external MOVE bytes")
          if ref_view not in cell.view_indices:
            _fail(
              "CU_OPERAND_SOURCE",
              pc,
              f"local PRELOAD bytes not written under authorized view {ref_view}",
            )
    active = _V4ActiveLock(
      lock_id=lid,
      start=l_start,
      end=l_end,
      producer_kind=1,
      move_owner=None,
      remaining=lock["expected_reads"],
      consumed_rows=set(),
    )
    self._active_locks[lid] = active
    return active

  def check_non_preload_load(self, pc: int) -> None:
    if any(src.load_begin <= pc < src.load_end for src in self._all_sources):
      _fail("CU_OPERAND_LOAD", pc, "non-preload load at a preload PC window")

  def load(
    self,
    start: int,
    length: int,
    reg: int,
    lmul: int,
    pc: int,
    seq: int,
    memory: V4Memory,
    proof: V4OutputProof,
    waited: Counter[int],
    pending: dict[int, _V4Pending],
  ) -> bool:
    if not self._all_sources:
      return False
    if self._phase is None:
      if any(src.load_begin <= pc < src.load_end for src in self._all_sources):
        _fail("CU_OPERAND_WAIT", pc, "no live phase grant for preload site")
      return False

    windows = self._sources_by_phase.get(self._phase, ())
    site = False
    matches: list[tuple[_V4PreloadSource, int]] = []
    row_matched_without_lock = False
    for src in windows:
      if not src.load_begin <= pc < src.load_end:
        continue
      site = True
      k, delta = divmod(start - src.base, src.stride)
      if delta or length != src.width or not 0 <= k < src.k_total:
        continue
      if k < self._cursor[src.chain]:
        continue
      if src.producer_kind == 0:
        if src.lock_id not in self._active_locks:
          row_matched_without_lock = True
          continue
      else:
        if src.lock_id not in self._active_locks and src.lock_id in self._completed_local_locks:
          row_matched_without_lock = True
          continue
      matches.append((src, k))

    if not matches:
      if site:
        if row_matched_without_lock:
          _fail("CU_OPERAND_SOURCE", pc, "no matching live source lock for preload load")
        _fail("CU_OPERAND_ROW", pc, "wrong side, row, width or stale K at preload site")
      if any(src.load_begin <= pc < src.load_end for src in self._all_sources):
        _fail("CU_OPERAND_WAIT", pc, "preload site executed during wrong phase")
      return False
    if len(matches) > 1:
      _fail("CU_AMBIGUOUS_PRELOAD", pc, "multiple active preload destinations match load")

    if lmul not in (1, 2) or reg % 2:
      _fail("CU_OPERAND_LOAD", pc, "preload VLE requires aligned register group (lmul in 1..2, even rd)")

    src, k = matches[0]
    chain = src.chain
    lid = src.lock_id
    lock = self._active_locks.get(lid)
    if lock is None:
      if src.producer_kind == 0:
        _fail("CU_OPERAND_SOURCE", pc, "no active external MOVE lock for preload load")
      lock = self._activate_local_lock(lid, pc, seq, memory, proof, waited, pending)

    cells = memory.get_lanes(start, 2, src.dim, pc)
    if src.producer_kind == 0:
      for cell in cells:
        if cell.producer_kind != "external_move" or cell.producer_owner != lock.move_owner:
          _fail("CU_OPERAND_SOURCE", pc, "external PRELOAD bytes do not match active MOVE owner")
    else:
      for cell in cells:
        if cell.producer_kind not in ("local_scalar", "local_vector", "drain"):
          _fail("CU_OPERAND_SOURCE", pc, "local PRELOAD cannot read external MOVE bytes")
        if src.producer_ref not in cell.view_indices:
          _fail("CU_OPERAND_SOURCE", pc, "local PRELOAD bytes lack authorized producer view")

    row_key = (chain, src.side, k)
    if row_key in lock.consumed_rows:
      _fail("CU_OPERAND_ROW", pc, f"repeated preload row (chain={chain}, side={src.side}, k={k})")

    spec = self._specs[chain]
    action = self._actions[chain]
    width = int(spec["slice_k"])
    index = k // width
    if index > self._cursor[chain] // width + 1:
      _fail("CU_OPERAND_GROUP_BUSY", pc, "preload fill exceeds one slice ahead of MAC cursor")
    op_group = (int(spec["first_group"]) + index) % 2
    g_key = (int(action["logical_slot"]), op_group)
    group = self._groups.get(g_key)
    if group is None:
      gen = self._versions.get(g_key, 0) + 1
      self._versions[g_key] = gen
      group = _V4Slice(
        record={
          "phase_generation": self._generation,
          "chain": chain,
          "incarnation": self._next[chain],
          "logical_slot": g_key[0],
          "block": chain,
          "bank": int(action["bank"]),
          "slice_index": index,
          "first_group": int(spec["first_group"]),
          "operand_group": op_group,
          "group_generation": gen,
          "k_begin": index * width,
          "k_end": min((index + 1) * width, int(spec["k"])),
          "first_load_seq": seq,
        },
        registers={},
        lane_terms={},
      )
      self._groups[g_key] = group
      self.slices.append(group.record)
    if not group.matches(chain, self._next[chain], index):
      _fail("CU_OPERAND_GROUP_BUSY", pc, f"operand group {op_group} still needs a future MAC")
    s_row = (src.side, k)
    if s_row in group.registers:
      _fail("CU_OPERAND_ROW", pc, f"duplicate preload row ({src.side}, {k}) in group {op_group}")
    group.registers[s_row] = reg
    group.lane_terms[s_row] = tuple(c.term for c in cells)
    group.record["last_load_seq"] = seq

    lock.consumed_rows.add(row_key)
    lock.remaining -= 1
    if lock.remaining == 0:
      del self._active_locks[lid]
      if src.producer_kind == 1:
        self._completed_local_locks.add(lid)
    return True

  def mac(
    self,
    chain: int,
    incarnation: int,
    k: int,
    tk: int,
    vs2: int,
    vs1: int,
    pc: int,
    seq: int,
    proof: V4OutputProof,
  ) -> None:
    spec = self._specs[chain]
    width = int(spec["slice_k"])
    index = k // width
    op_group = (int(spec["first_group"]) + index) % 2
    g_key = (int(self._actions[chain]["logical_slot"]), op_group)
    group = self._groups.get(g_key)
    if group is None or not group.matches(chain, incarnation, index):
      _fail("CU_OPERAND_SOURCE", pc, "unloaded or foreign preload operand group")
    record = group.record
    if k != self._cursor[chain] or k + tk > record["k_end"]:
      _fail("CU_OPERAND_COUNT", pc, "MAC skips or crosses a preload slice boundary")
    a_rows: list[tuple[CoordTerm, ...]] = []
    b_rows: list[tuple[CoordTerm, ...]] = []
    for offset in range(tk):
      if group.registers.get((0, k + offset)) != vs2 + 4 * offset:
        _fail("CU_OPERAND_SOURCE", pc, "wrong chain, A register or K row in preload MAC")
      if group.registers.get((1, k + offset)) != vs1 + 4 * offset:
        _fail("CU_OPERAND_SOURCE", pc, "wrong chain, B register or K row in preload MAC")
      a_rows.append(group.lane_terms[(0, k + offset)])
      b_rows.append(group.lane_terms[(1, k + offset)])
    proof.verify_mac(chain, incarnation, k, tk, a_rows, b_rows, pc, seq)
    record.setdefault("first_mac_seq", seq)
    record["last_mac_seq"] = seq
    self._cursor[chain] = k + tk
    if k + tk == record["k_end"]:
      del self._groups[g_key]

  def finish(self, pc: int) -> None:
    if self._groups:
      _fail("CU_OPERAND_COUNT", pc, "unconsumed preload operand group at exit")
    if self._active_locks:
      _fail("CU_OPERAND_SOURCE", pc, "unconsumed preload source lock at exit")


def _clone_v4_output_proof(proof: V4OutputProof) -> V4OutputProof:
  """Clone per-path V4OutputProof while sharing immutable graph (global 4096 LRU cache)."""
  copy = object.__new__(V4OutputProof)
  copy.policy = proof.policy
  copy.selection_index = proof.selection_index
  copy.graph = proof.graph
  copy._allowed_tks = proof._allowed_tks
  copy._outputs_by_binding = proof._outputs_by_binding
  copy._next_incarnation = list(proof._next_incarnation)
  copy.chains = {
    k: {**v, "drained_rows": set(v["drained_rows"])} for k, v in proof.chains.items()
  }
  copy.versions = dict(proof.versions)
  pending_id_to_key = {id(mv): key for key, mv in proof.pending.items()}
  new_deliveries: list[dict[str, Any]] = []
  new_pending: dict[tuple[int, int], dict[str, Any]] = {}
  for mv in proof.deliveries:
    cloned_mv = {**mv, "chains": [list(c) for c in mv["chains"]]}
    new_deliveries.append(cloned_mv)
    pkey = pending_id_to_key.get(id(mv))
    if pkey is not None:
      new_pending[pkey] = cloned_mv
  copy.deliveries = new_deliveries
  copy.pending = new_pending
  copy._submitted_moves = set(proof._submitted_moves)
  copy._delivered_spans = {b: list(spans) for b, spans in proof._delivered_spans.items()}
  copy.unread = list(proof.unread)
  return copy


@dataclass(slots=True)
class _V4PathState:
  path_id: int
  selection_index: int | None
  i: int
  seq: int
  memory: V4Memory
  lifetime: V4FrameLifetime
  proof: V4OutputProof
  selection: V4Selection | None
  matrix: _V4MatrixProof
  preload: _V4SourceLockAndPreloadProof
  gpr: list[_V4Scalar]
  vector: dict[int, _V4VecReg]
  pending: dict[int, _V4Pending]
  stages: dict[str, _V4Scalar]
  sites: dict[int, dict[str, Any]]
  spans: dict[int, dict[str, Any]]
  memory_accesses: list[dict[str, Any]]
  sources: dict[tuple[int, str], dict[str, Any]]
  writers: dict[int, set[int]]
  counts: Counter[str]
  issued: Counter[int]
  waited: Counter[int]
  modes: tuple[int, int] | None
  mode_row: dict[str, Any] | None
  mode_family: str | None
  mode_name: str
  vl: int
  sew: int
  lmul: int
  vector_stores: list[dict[str, int]]
  mac_steps: list[dict[str, int]]
  c_stores: int
  post_stores: int
  phases: set[int]
  buffered_phase: int | None
  stack_min: int | None
  stack_top: int | None
  stack_region: str | None
  touched_nonstack: set[str]
  loop_stack: list[tuple[int, int, int]]
  trips: dict[int, int]
  dirty_output_offsets: set[int]
  settled_l2: dict[int, list[tuple[int, int]]]
  scalar_sources: dict[int, set[int]]
  path_assumptions: dict[tuple[int, int], bool]
  branch_decisions: list[dict[str, Any]]
  submissions: list[dict[str, Any]]

  def clone(self, new_path_id: int, next_i: int) -> _V4PathState:
    return _V4PathState(
      path_id=new_path_id,
      selection_index=self.selection_index,
      i=next_i,
      seq=self.seq,
      memory=self.memory.clone(),
      lifetime=self.lifetime.clone(),
      proof=_clone_v4_output_proof(self.proof),
      selection=self.selection.clone() if self.selection is not None else None,
      matrix=self.matrix.clone(),
      preload=self.preload.clone(),
      gpr=list(self.gpr),
      vector=dict(self.vector),
      pending=dict(self.pending),
      stages=dict(self.stages),
      sites={k: dict(v) for k, v in self.sites.items()},
      spans={k: {**v, "regions": set(v["regions"])} for k, v in self.spans.items()},
      memory_accesses=list(self.memory_accesses),
      sources={k: dict(v) for k, v in self.sources.items()},
      writers={k: set(v) for k, v in self.writers.items()},
      counts=Counter(self.counts),
      issued=Counter(self.issued),
      waited=Counter(self.waited),
      modes=self.modes,
      mode_row=self.mode_row,
      mode_family=self.mode_family,
      mode_name=self.mode_name,
      vl=self.vl,
      sew=self.sew,
      lmul=self.lmul,
      vector_stores=list(self.vector_stores),
      mac_steps=list(self.mac_steps),
      c_stores=self.c_stores,
      post_stores=self.post_stores,
      phases=set(self.phases),
      buffered_phase=self.buffered_phase,
      stack_min=self.stack_min,
      stack_top=self.stack_top,
      stack_region=self.stack_region,
      touched_nonstack=set(self.touched_nonstack),
      loop_stack=list(self.loop_stack),
      trips=dict(self.trips),
      dirty_output_offsets=set(self.dirty_output_offsets),
      settled_l2={b: list(rs) for b, rs in self.settled_l2.items()},
      scalar_sources={k: set(v) for k, v in self.scalar_sources.items()},
      path_assumptions=dict(self.path_assumptions),
      branch_decisions=list(self.branch_decisions),
      submissions=list(self.submissions),
    )


def _check_v4_supported_subset(policy: dict[str, Any], target: dict[str, Any]) -> int:
  phys_tn = int(target["capabilities"]["block_geometry"]["logical_output_mn"][1])
  for idx, chain in enumerate(policy["chains"]):
    family = chain["family"]
    tms = {int(r["tm"]) for r in _family_modes(family).values()}
    if len(tms) != 1:
      raise PackageError("CU_CHAIN_FAMILY", f"chains[{idx}].family", "inconsistent mode-table TM")
    tm = next(iter(tms))
    if not 1 <= int(chain["m"]) <= tm:
      raise PackageError(
        "CU_UNSUPPORTED_FEATURE", f"chains[{idx}].m", f"{family} requires 1 <= m <= {tm}"
      )
    if not 1 <= int(chain["n"]) <= phys_tn:
      raise PackageError(
        "CU_UNSUPPORTED_FEATURE", f"chains[{idx}].n", f"{family} requires 1 <= n <= {phys_tn}"
      )
    if int(chain["k"]) > 2 * V4_MAX_TOTAL_STEPS:
      raise PackageError(
        "CU_RANGE",
        f"chains[{idx}].k",
        f"matrix K={chain['k']} exceeds maximum provable dynamic steps ({2 * V4_MAX_TOTAL_STEPS})",
      )
  return phys_tn


def _inspect_v4_progress(
  text: bytes,
  *,
  entry_offset: int,
  policy: dict[str, Any],
  frame_envelope: dict[str, Any],
  target: dict[str, Any] | None,
) -> CuProgressInspection:
  from ..cosim.cu_budget import CuCapacity
  from .cu_frame import validate_frame_envelope

  if target is None:
    raise PackageError("CU_TARGET", "$.target", "v4 progress replay needs an independent target")
  interface_seal = require_v4_interface()
  checked = validate_v4_policy(
    policy,
    target=target,
    expected_sha256=hashlib.sha256(canonical(policy)).hexdigest(),
    text_bytes=len(text),
    stack_low=0,
    stack_top=0,
  )
  policy_sha256 = hashlib.sha256(checked).hexdigest()
  validate_frame_envelope(frame_envelope, "$")
  if frame_envelope["reserved_bytes"] != policy["frame_bytes"]:
    raise PackageError("CU_FRAME_ENVELOPE_MISMATCH", "$.frame_envelope.reserved_bytes")
  phys_tn = _check_v4_supported_subset(policy, target)
  single_instance = int(target["capabilities"]["physical_instance_count"]) == 1
  try:
    capacity = CuCapacity.for_target(bytes.fromhex(policy["target_sha256"]))
  except ValueError as exc:
    raise PackageError("CU_TARGET", "$.target", str(exc)) from exc
  terminal_limit = capacity.terminals_per_context + int(policy["task_pairs"]) * capacity.banks_per_pair - 1

  words = [w for (w,) in struct.iter_unpack("<I", text)]
  forms: list[str] = []
  for idx, w in enumerate(words):
    op = _form(w, multi=True)
    pc = 4 * idx
    if op == _SELECT and single_instance:
      _fail("CU_N1_SELECTOR_FORBIDDEN", pc, "N=1 forbids nexus.cu.chain.select")
    if op is None or op in ("vse16.v.masked", "vfncvtbf16.f.f.w.masked"):
      _fail("CU_UNPROVED_INSTRUCTION", pc, f"unsupported word {w:#010x}")
    forms.append(op)

  cfg = audit_v4_cfg(words, forms, single_instance=single_instance)
  loops: dict[int, tuple[int, int]] = cfg["loops"]
  forward_branches: dict[int, int] = cfg["forward_branches"]
  if not WIDEN_FORMS.isdisjoint(forms):
    require_v4_widen_capability()

  sel_nodes = v4_selection_nodes(policy)
  base_lifetime = V4FrameLifetime(frame_envelope, policy["views"], int(policy["frame_bytes"]))
  text_sha256 = hashlib.sha256(text).hexdigest()
  actions = policy["actions"]
  events = policy["events"]
  event_action = {int(row["event"]): n for n, row in enumerate(actions)}
  source_locks_table = project_v4_source_locks(policy)
  writable_bindings = [idx for idx, b in enumerate(policy["bindings"]) if "w" in b["access"]]

  # Share one V4ValueGraph across all paths so its LRU cache stays globally bounded at 4096.
  shared_graph_proof = V4OutputProof(policy, selection_index=0 if sel_nodes else None)

  def _make_initial_state(sel_idx: int | None, path_id: int) -> _V4PathState:
    proof = _clone_v4_output_proof(shared_graph_proof)
    proof.selection_index = sel_idx
    matrix = _V4MatrixProof(policy, single_instance=single_instance, phys_tn=phys_tn)
    preload = _V4SourceLockAndPreloadProof(policy, matrix.chains, proof, sel_idx)
    gpr = [_V4_UNKNOWN] * 32
    gpr[0] = _V4_ZERO
    gpr[10] = _V4Scalar("frame", 0)
    return _V4PathState(
      path_id=path_id,
      selection_index=sel_idx,
      i=0,
      seq=0,
      memory=V4Memory(),
      lifetime=base_lifetime.clone(),
      proof=proof,
      selection=V4Selection.create(sel_nodes, sel_idx) if sel_nodes and sel_idx is not None else None,
      matrix=matrix,
      preload=preload,
      gpr=gpr,
      vector={},
      pending={},
      stages={},
      sites={},
      spans={},
      memory_accesses=[],
      sources={},
      writers={},
      counts=Counter(),
      issued=Counter(),
      waited=Counter(),
      modes=None,
      mode_row=None,
      mode_family=None,
      mode_name="NONE",
      vl=0,
      sew=0,
      lmul=0,
      vector_stores=[],
      mac_steps=[],
      c_stores=0,
      post_stores=0,
      phases=set(),
      buffered_phase=None,
      stack_min=None,
      stack_top=None,
      stack_region=None,
      touched_nonstack=set(),
      loop_stack=[],
      trips={},
      dirty_output_offsets=set(),
      settled_l2={b: [] for b in writable_bindings},
      scalar_sources={},
      path_assumptions={},
      branch_decisions=[],
      submissions=[],
    )

  def _run_path(
    st: _V4PathState, budget: V4PathBudget
  ) -> tuple[bool, list[_V4PathState] | dict[str, Any]]:
    pc = 0
    op = ""
    seq = 0

    def transition(new: str, target_family: str | None = None) -> str:
      if new == "CLEARED":
        assert st.mode_family is not None
        if (st.mode_name, "CLEARED") not in _family_transitions(st.mode_family):
          _fail("CU_MATRIX_MODE", pc, f"unapproved transition {st.mode_name} -> CLEARED")
        return "CLEARED"
      assert target_family is not None
      if st.mode_name not in ("NONE", "CLEARED") and st.mode_family != target_family:
        _fail("CU_MATRIX_MODE", pc, f"cross-family transition {st.mode_name} -> {new}")
      if (st.mode_name, new) not in _family_transitions(target_family):
        _fail("CU_MATRIX_MODE", pc, f"unapproved transition {st.mode_name} -> {new}")
      return new

    def number(v: _V4Scalar, error: str) -> int:
      if v.tag != "const" or v.n is None or not 0 <= v.n <= U32:
        _fail(error, pc, "unsigned known scalar required")
      return v.n

    def parameter(v: _V4Scalar, field_name: str) -> int:
      if st.selection is not None and v.tag == "choice":
        if field_name not in ("l2_offset", "frame_offset"):
          _fail("CU_SELECTION_SOURCE", pc, "only the two relative offsets may depend on the selector")
        return v.at(st.selection.index)
      return number(v, "CU_PARAM_SOURCE_UNKNOWN")

    def check_frame(
      start: int,
      length: int,
      *,
      drain_owner: _Owner | None = None,
      drain_row: int | None = None,
    ) -> None:
      chk_start, chk_len = start, length
      if drain_owner is not None:
        assert drain_row is not None
        src_chain = st.matrix.live.get(drain_owner[0])
        if src_chain is None or src_chain.owner != drain_owner:
          _fail("CU_DRAIN", pc, "duplicate, stale or invalid drain row")
        row_bytes = 2 * src_chain.cols
        chk_start = start - row_bytes * drain_row
        chk_len = src_chain.rows * row_bytes
        st.lifetime.overlapping_regions(chk_start, chk_len, pc)
      for chain in st.matrix.live.values():
        base = chain.base
        chain_bytes = chain.rows * 2 * chain.cols
        if (
          base is not None
          and drain_owner != chain.owner
          and chk_start < base + chain_bytes
          and base < chk_start + chk_len
        ):
          _fail("CU_CHAIN_NOT_CLOSED", pc, "Frame access overlaps an unsettled matrix output")
      for ev, mv in st.pending.items():
        if (
          actions[event_action[ev]]["kind"] == "move"
          and chk_start < mv.frame_offset + mv.length
          and mv.frame_offset < chk_start + chk_len
        ):
          _fail("CU_MOVE_IN_FLIGHT", pc, "Frame access before matching move settled")

    def before_epoch_enter(ep_start: int, ep_end: int, ep_pc: int) -> None:
      check_frame(ep_start, ep_end - ep_start)
      st.preload.unlocked(ep_start, ep_end, ep_pc, "CU_OPERAND_REFILL")

    def vread(reg: int, width: int, lanes: int) -> _V4VecReg:
      group = st.lmul * width // st.sew
      old = st.vector.get(reg)
      if (
        group not in (1, 2, 4, 8)
        or reg % group
        or reg + group > 32
        or old is None
        or old.group < group
        or old.width != width
        or old.lanes < lanes
      ):
        _fail("CU_VECTOR_SOURCE", pc, f"unproven v{reg} operands")
      return old

    def vwrite(reg: int, reg_val: _V4VecReg) -> None:
      group = reg_val.group
      if group not in (1, 2, 4, 8) or reg % group or reg + group > 32:
        _fail("CU_VECTOR_GROUP", pc, "misaligned vector group")
      for k, old in list(st.vector.items()):
        if k < reg + group and reg < k + old.group:
          del st.vector[k]
      st.vector[reg] = reg_val

    def address(reg: int, delta: int, length: int, align: int) -> tuple[int, list[dict[str, Any]]]:
      v = st.gpr[reg]
      if v.tag != "frame" or v.n is None:
        _fail("CU_FRAME_ADDRESS", pc, "address is not proven Frame-relative")
      if v.stride:
        if st.selection is None or not st.selection.has_guarded_move():
          _fail("CU_SELECTION_DOMAIN", pc, "selected Frame address used before guarded MOVE")
        start = v.at(st.selection.index) + delta
      else:
        start = v.n + delta
      regions = st.lifetime.overlapping_regions(start, length, pc)
      region_names = [str(r["name"]) for r in regions]
      if reg == 2:
        if (
          len(regions) != 1
          or regions[0]["name"] != st.stack_region
          or st.stack_top is None
          or not v.n <= start
          or start + length > st.stack_top
        ):
          _fail("CU_STACK_UNKNOWN", pc, "stack access outside its allocated extent")
      else:
        if any(r["name"] == st.stack_region for r in regions):
          _fail("CU_STACK_UNKNOWN", pc, "non-stack writer/reader aliases stack storage")
        st.touched_nonstack.update(region_names)
      if start % align:
        _fail("CU_ALIGNMENT", pc, "unaligned access")
      s = st.spans.get(pc)
      if s is None:
        st.spans[pc] = {
          "pc": pc,
          "op": op,
          "regions": set(region_names),
          "min": start,
          "end": start + length,
          "count": 1,
        }
      else:
        s["regions"].update(region_names)
        s["min"] = min(s["min"], start)
        s["end"] = max(s["end"], start + length)
        s["count"] += 1
      st.memory_accesses.append(
        {
          "seq": seq,
          "pc": pc,
          "op": op,
          "offset": start,
          "byte_length": length,
          "regions": region_names,
        }
      )
      return start, regions

    def do_load(
      reg: int, delta: int, length: int, align: int, vec_rd: int | None = None
    ) -> tuple[tuple[V4Cell, ...], bool]:
      start, regions = address(reg, delta, length, align)
      if reg != 2:
        st.lifetime.active_views(start, length, pc, write=False)
      check_frame(start, length)
      if any(r["kind"] == "input" for r in regions):
        st.lifetime.load(start, start + length, op, pc, seq)
      if op == "vle32.v":
        st.preload.check_non_preload_load(pc)
      if op == "vle16.v" and vec_rd is not None and st.preload.load(
        start, length, vec_rd, st.lmul, pc, seq, st.memory, st.proof, st.waited, st.pending
      ):
        cells = st.memory.get_lanes(start, 2, length // 2, pc)
        vwrite(vec_rd, _V4VecReg(st.lmul, 16, length // 2, "operand", cells))
        return cells, True
      cells = st.memory.get_lanes(start, align, length // align, pc)
      for cell in cells:
        if cell.producer_kind == "drain":
          if cell.producer_owner not in st.matrix.complete:
            _fail("CU_CHAIN_NOT_CLOSED", pc, "read of unsettled matrix drain value")
      if any(r["kind"] == "output" for r in regions):
        st.proof.read_output(start, start + length)
      return cells, False

    def do_store(
      reg: int,
      delta: int,
      length: int,
      align: int,
      cells: tuple[V4Cell, ...],
      *,
      is_drain: bool = False,
      drain_owner: _Owner | None = None,
      drain_row: int | None = None,
    ) -> None:
      start, regions = address(reg, delta, length, align)
      active_v: frozenset[int] = frozenset()
      if reg != 2:
        active_v = st.lifetime.active_views(start, length, pc, write=True)
      check_frame(start, length, drain_owner=drain_owner, drain_row=drain_row)
      # Blocker 3: WAR lock enforcement against ALL active external and local PRELOAD locks!
      st.preload.unlocked(start, start + length, pc, "CU_OPERAND_REFILL")
      if st.selection is not None and not st.selection.has_guarded_move():
        _fail("CU_SELECTION_DOMAIN", pc, "Frame store before guarded MOVE")
      if any(r["kind"] == "input" for r in regions):
        if not st.lifetime.store_input_region(start, start + length, op, pc, seq):
          _fail("CU_FRAME_STORE", pc, "store into immutable input region outside repurpose epoch")
      if is_drain:
        st.matrix.store_row(drain_owner, drain_row, start, length, pc)
        st.c_stores += 1
      stamped = tuple(
        V4Cell(
          term=c.term,
          byte_width=align,
          writer_seq=seq,
          producer_kind="drain" if is_drain else ("local_vector" if op == "vse16.v" else "local_scalar"),
          producer_owner=drain_owner if is_drain else None,
          view_indices=active_v,
          generation=seq,
        )
        for c in cells
      )
      # Warning 4: check EVERY overlapping output region.
      has_output = False
      for r in regions:
        if r["kind"] != "output":
          continue
        has_output = True
        if 1 in st.phases:
          _fail("CU_OUTPUT_ORDER", pc, "write after publication")
        ov_lo = max(start, int(r["offset"]))
        ov_hi = min(start + length, int(r["offset"]) + int(r["size_bytes"]))
        st.proof.write_output(ov_lo, ov_hi, is_drain, pc)
        st.dirty_output_offsets.update(range(ov_lo, ov_hi, 2))
      if has_output and not is_drain:
        st.post_stores += 1
      if op == "vse16.v":
        st.vector_stores.append({"seq": seq, "pc": pc, "frame_offset": start, "byte_length": length})
      st.memory.put_lanes(start, align, stamped)

    def autonomous(event: int, *, opening: bool = False) -> set[int]:
      todo = [event]
      seen: set[int] = set()
      while todo:
        dep = todo.pop()
        if dep in seen:
          continue
        seen.add(dep)
        producer = event_action[dep]
        if st.issued[dep] < st.issued[event] or (
          st.waited[dep] < st.issued[event]
          and producer in st.matrix.live
          and st.matrix.live[producer].last != "end"
          and not (opening and dep == event)
        ):
          _fail("CU_WAIT_BEFORE_PRODUCER", pc, "completion depends on future issue")
        todo.extend(events[dep]["after"])
      return seen

    while st.i < len(words):
      budget.step(4 * st.i)
      pc = 4 * st.i
      w = words[st.i]
      op = forms[st.i]
      st.seq += 1
      seq = st.seq

      # Blocker 2: trigger epoch entry on pc >= epoch.begin (not exact equality).
      st.lifetime.check_epoch_entries(pc, st.memory, before_epoch_enter)

      if st.matrix.selected is not None and op not in _PARENTS:
        _fail("CU_SELECT_PENDING", pc, "only the adjacent matrix parent can consume a selector")
      if op in ("msetmtype", "msettn"):
        st.matrix.check_not_locked_out(pc)
        if not any(c.last != "end" for c in st.matrix.live.values()):
          _fail("CU_OPERATION_BINDING", pc, "matrix configuration without an open chain")

      rd = (w >> 7) & 31
      rs = (w >> 15) & 31
      rt = (w >> 20) & 31
      imm = ((w >> 20) ^ 2048) - 2048

      # Blocker 6: nested loop stack push on entering a loop header not on top of stack.
      if st.i in loops and (not st.loop_stack or st.loop_stack[-1][0] != st.i):
        bound = number(st.gpr[loops[st.i][1]], "CU_UNPROVED_CONTROL_FLOW")
        if not 1 <= bound <= V4_MAX_LOOP_ITERATIONS:
          _fail("CU_UNPROVED_CONTROL_FLOW", pc, "trip count outside proven bounds")
        st.loop_stack.append((st.i, bound, 1))
        st.trips[st.i] = bound

      if rd == 2 and op in ("vsetivli", "msettn", "lhu"):
        _fail("CU_STACK_UNKNOWN", pc, "non-Frame value written to sp")
      st.counts[op] += 1

      if op == "bne":
        if st.stages:
          _fail("CU_PARAM_INCOMPLETE", pc, "staged parameters cannot straddle branch or loop edge")
        if st.i in forward_branches:
          dst = forward_branches[st.i]
          a_val, b_val = st.gpr[rs], st.gpr[rt]
          if a_val.tag == "const" and b_val.tag == "const" and a_val.n is not None and b_val.n is not None:
            taken = (a_val.n & U32) != (b_val.n & U32)
            st.i = dst if taken else st.i + 1
            continue
          # Check one operand is x0 (zero) and the other is choice or proven settled-input uint16.
          cond_val: _V4Scalar | None = None
          if rt == 0 and rs != 0:
            cond_val = a_val
          elif rs == 0 and rt != 0:
            cond_val = b_val
          if cond_val is None:
            _fail("CU_UNPROVED_CONTROL_FLOW", pc, "forward bne requires known constants or selector vs x0")
          if cond_val.tag == "choice":
            assert st.selection is not None
            # Blocker 1: evaluate exact affine value v.at(selection_index) != 0!
            taken = cond_val.at(st.selection.index) != 0
            st.branch_decisions.append(
              {"pc": pc, "seq": seq, "kind": "choice", "taken": taken, "target": 4 * dst}
            )
            st.i = dst if taken else st.i + 1
            continue
          if cond_val.tag == "data" and cond_val.branch_origin is not None:
            origin = cond_val.branch_origin
            if origin in st.path_assumptions:
              taken = st.path_assumptions[origin]
              st.branch_decisions.append(
                {
                  "pc": pc,
                  "seq": seq,
                  "kind": "selector_assumed",
                  "origin": list(origin),
                  "taken": taken,
                  "target": 4 * dst,
                }
              )
              st.i = dst if taken else st.i + 1
              continue
            # Fork two bounded paths: fall-through (== 0) and taken (!= 0).
            taken_pid = budget.reserve_path(pc)
            taken_state = st.clone(taken_pid, dst)
            taken_state.path_assumptions[origin] = True
            taken_state.branch_decisions.append(
              {
                "pc": pc,
                "seq": seq,
                "kind": "selector_fork",
                "origin": list(origin),
                "taken": True,
                "target": 4 * dst,
              }
            )
            st.path_assumptions[origin] = False
            st.branch_decisions.append(
              {
                "pc": pc,
                "seq": seq,
                "kind": "selector_fork",
                "origin": list(origin),
                "taken": False,
                "target": 4 * dst,
              }
            )
            st.i += 1
            return False, [st, taken_state]
          _fail("CU_UNPROVED_CONTROL_FLOW", pc, "forward bne condition lacks settled input provenance")

        # Backward countdown loop edge (Blocker 6).
        if not st.loop_stack or loops[st.loop_stack[-1][0]] != (st.i, rs):
          _fail("CU_UNPROVED_CONTROL_FLOW", pc, "invalid loop edge")
        hdr, trip_cnt, cur_iter = st.loop_stack[-1]
        n = number(st.gpr[rs], "CU_UNPROVED_CONTROL_FLOW")
        if n != trip_cnt - cur_iter:
          _fail("CU_UNPROVED_CONTROL_FLOW", pc, "inconsistent loop countdown induction")
        if n > 0:
          st.lifetime.backedge(4 * hdr, pc)
          st.loop_stack[-1] = (hdr, trip_cnt, cur_iter + 1)
          st.i = hdr
          continue
        st.loop_stack.pop()
      elif op.startswith("nexus."):
        f3 = (w >> 12) & 7
        attr = op.removeprefix("nexus.cu.param.")
        param = op.startswith("nexus.cu.param.")
        if rd or f3 != (1 if param else 5):
          _fail("CU_CARRIER_FORM", pc, op)
        cur_loop_hdr = None if not st.loop_stack else 4 * st.loop_stack[-1][0]
        site = st.sites.setdefault(
          pc,
          {"pc": pc, "csr": op, "operand": rs, "loop": cur_loop_hdr, "count": 0},
        )
        site["count"] += 1
        if param:
          if st.selection is not None and attr in st.stages:
            _fail("CU_PARAM_INCOMPLETE", pc, "overwritten parameter before submit")
          val = parameter(st.gpr[rs], attr)
          st.writers.setdefault(pc, set()).add(st.gpr[rs].writer)
          st.stages[attr] = st.gpr[rs]
          src = st.sources.setdefault(
            (pc, attr), {"pc": pc, "field": attr, "register": rs, "min": val, "max": val}
          )
          src["min"] = min(src["min"], val)
          src["max"] = max(src["max"], val)
        elif op == _SELECT:
          st.matrix.select(rs, pc, seq, st.mode_name)
        elif op == "nexus.cu.action.submit":
          if rs >= len(actions):
            _fail("CU_INDEX_OUT_OF_DOMAIN", pc, "no sealed action")
          row = actions[rs]
          e = int(row["event"])
          kind = row["kind"]
          if st.selection is not None and st.stages and row.get("carrier") != "dynamic_range":
            _fail("CU_PARAM_INCOMPLETE", pc, "staged parameters require a dynamic MOVE")
          off = ext = size = 0
          selected_vid: int | None = None
          if e in st.pending:
            _fail("CU_DUPLICATE_SUBMIT", pc, "previous incarnation has not been consumed")
          if len(st.pending) >= terminal_limit:
            _fail("CU_TERMINAL_CAPACITY", pc, f"{terminal_limit} unconsumed action terminals")
          if kind == "move":
            incoming = row["direction"] == "l2_to_frame"
            if (0 if incoming else 1) in st.phases:
              _fail("CU_PHASE_ORDER", pc, "move after publication of the corresponding phase")
            for prior in st.pending:
              if actions[event_action[prior]].get("direction") == row["direction"]:
                autonomous(prior)
            begin = int(row["frame_offset"])
            ext = l2 = int(row["l2_offset"])
            size = int(row["byte_length"])
            off = begin
            if row["carrier"] == "dynamic_range":
              if set(st.stages) != {"l2_offset", "frame_offset", "length", "token"}:
                _fail("CU_PARAM_INCOMPLETE", pc, "four fresh parameters required")
              off = parameter(st.stages["frame_offset"], "frame_offset")
              ext = parameter(st.stages["l2_offset"], "l2_offset")
              length = number(st.stages["length"], "CU_RANGE")
              if (
                not length
                or off < begin
                or ext < l2
                or off + length > begin + size
                or ext + length > l2 + size
                or st.stages["token"].n != e
              ):
                _fail("CU_DYNAMIC_RANGE", pc, "dynamic interval or token exceeds selected action")
              if (ext | off | length) & 1:
                _fail("CU_ALIGNMENT", pc, "BF16 move alignment")
              size = length
            if st.selection is not None:
              selected_vid = st.selection.submit(row, (rs, st.issued[e] + 1), st.stages, ext, size, seq, pc)
            regions = st.lifetime.overlapping_regions(off, size, pc)
            want_kind = "input" if incoming else "output"
            if any(r["kind"] != want_kind for r in regions):
              _fail("CU_MOVE_REGION_KIND", pc, "move outside authorized operand region")
            st.lifetime.active_views(off, size, pc, write=incoming)
            check_frame(off, size)
            if incoming:
              st.lifetime.inbound(off, off + size, pc)
              st.preload.check_inbound_submit(rs, int(row["binding"]), off, ext, size, pc)
            else:
              out_cells = st.memory.get_lanes(off, 2, size // 2, pc)
              elems: list[tuple[int, CoordTerm, int, bool]] = []
              for idx_c, cell in enumerate(out_cells):
                if cell.producer_kind == "drain" and cell.producer_owner not in st.matrix.complete:
                  _fail("CU_CHAIN_NOT_CLOSED", pc, "outbound MOVE reads unsettled matrix drain")
                elems.append(
                  (
                    off + 2 * idx_c,
                    cell.term,
                    cell.writer_seq,
                    cell.producer_kind in ("local_vector", "drain"),
                  )
                )
              st.proof.submit(rs, st.issued[e] + 1, off, ext, size, elems, pc, seq)
          elif kind == "phase":
            st.matrix.check_phase_submit(rs, pc)
            if st.matrix.unopened or st.matrix.live or st.buffered_phase is not None or 1 in st.phases:
              _fail("CU_PHASE_ORDER", pc, "overlapping group lifetime or phase after publication")
            st.buffered_phase = rs
          elif kind == "chain":
            st.matrix.open(rs, st.issued[e] + 1, pc)
          st.pending[e] = _V4Pending(pc, tuple(st.loop_stack), off, ext, size, selected_vid)
          st.issued[e] += 1
          sub: dict[str, Any] = {"seq": seq, "action": rs, "incarnation": st.issued[e]}
          if kind == "move":
            sub.update(frame_offset=off, l2_offset=ext, length=size)
          elif kind == "chain":
            sub["chain"] = st.matrix.chains.index(rs)
          st.submissions.append(sub)
          if kind == "phase":
            autonomous(e)
          elif kind == "chain":
            autonomous(e, opening=True)
          st.stages.clear()
        elif op == "nexus.cu.chain.end":
          if rs < len(st.matrix.chains):
            end_chain = st.matrix.live.get(st.matrix.chains[rs])
            if end_chain is not None and policy["chains"][rs]["source"] == "vrf":
              ci_end = policy["chain_inputs"][rs]
              if ci_end["a_src"] == "local" and not end_chain.seen_local_a:
                _fail("CU_MATRIX_INPUT", pc, "local-declared VRF A input never consumed any local lane")
              if ci_end["b_src"] == "local" and not end_chain.seen_local_b:
                _fail("CU_MATRIX_INPUT", pc, "local-declared VRF B input never consumed any local lane")
          st.matrix.end(rs, pc)
          if not st.matrix.unopened and all(c.last == "end" for c in st.matrix.live.values()):
            st.preload.release(pc)
        elif op == "nexus.event.wait":
          if rs not in st.pending:
            _fail("CU_WAIT_BEFORE_PRODUCER", pc, "no accepted producer of this event incarnation")
          seen = autonomous(rs)
          producer = event_action[rs]
          row = actions[producer]
          completed = st.pending.pop(rs)
          submit_pc = completed.pc
          off, size = completed.frame_offset, completed.length
          if completed.loop_stack != tuple(st.loop_stack):
            _fail("CU_EVENT_ITERATION", pc, "producer is from another loop iteration")
          if site.setdefault("producer_pc", submit_pc) != submit_pc:
            _fail("CU_EVENT_ITERATION", pc, "wait is not dominated by one static producer")
          site["depends_on"] = sorted(seen - {rs})
          st.waited[rs] += 1
          if row["kind"] == "move" and row["direction"] == "l2_to_frame":
            inc = st.waited[rs]
            in_cells: list[V4Cell] = []
            is_sel = completed.selected_vid is not None
            sel_b = st.selection.selector_binding if is_sel and st.selection is not None else None
            sel_off = st.selection.selector_offset if is_sel and st.selection is not None else None
            for idx_e in range(size // 2):
              term = st.proof.ingress_term(
                producer,
                inc,
                completed.l2_offset + 2 * idx_e,
                seq,
                pc,
                dtype="bf16",
                selected=is_sel,
                selector_binding=sel_b,
                selector_offset=sel_off,
              )
              in_cells.append(
                V4Cell(
                  term=term,
                  byte_width=2,
                  writer_seq=seq,
                  producer_kind="external_move",
                  producer_owner=(producer, inc),
                  generation=seq,
                )
              )
            st.memory.put_lanes(off, 2, in_cells)
            st.preload.on_inbound_wait(
              producer, inc, int(row["binding"]), off, completed.l2_offset, size, pc
            )
          elif row["kind"] == "move" and row["direction"] == "frame_to_l2":
            for b_off in range(off, off + size, 2):
              st.dirty_output_offsets.discard(b_off)
            out_b = int(row["binding"])
            out_l2_lo = completed.l2_offset
            out_l2_hi = completed.l2_offset + size
            for origin_k in [
              k for k in st.path_assumptions if k[0] == out_b and out_l2_lo <= k[1] < out_l2_hi
            ]:
              del st.path_assumptions[origin_k]
            _settle(st.settled_l2[out_b], out_l2_lo, out_l2_hi)
            st.proof.delivered(producer, st.waited[rs], pc, seq)
          elif row["kind"] == "phase":
            phase_ord = st.matrix.phase_actions.index(producer)
            st.matrix.begin(int(row["instances"]), seq, phase_ord, pc)
            st.buffered_phase = None
            st.preload.begin(phase_ord, seq)
          elif row["kind"] == "chain":
            st.matrix.wait(producer, seq, pc)
            c_idx = st.matrix.chains.index(producer)
            st.preload.waited(c_idx)
            st.proof.settle_chain(c_idx, st.waited[rs], seq)
        elif op == "nexus.phase.signal":
          if rs not in (0, 1) or rs in st.phases:
            _fail("CU_PHASE_ORDER", pc, "invalid or duplicate publication")
          direction = "l2_to_frame" if rs == 0 else "frame_to_l2"
          targets = [int(r["event"]) for r in actions if r.get("direction") == direction]
          if (
            any(not st.waited[e] or e in st.pending for e in targets)
            or (
              rs == 1
              and (
                0 not in st.phases
                or st.matrix.live
                or st.matrix.unopened
                or st.buffered_phase is not None
              )
            )
          ):
            _fail("CU_PHASE_ORDER", pc, "phase precedes a required terminal")
          if rs == 1:
            if st.dirty_output_offsets:
              _fail("CU_OUTPUT_ORDER", pc, "all output bytes must have moved after their last store")
            for b_idx, ranges in st.settled_l2.items():
              binding = policy["bindings"][b_idx]
              if ranges != [(0, int(binding["byte_length"]))]:
                _fail(
                  "CU_L2_OUTPUT_INCOMPLETE",
                  pc,
                  f"{binding['name']}: settled {ranges}, expected [0,{binding['byte_length']})",
                )
            st.proof.publish(pc)
          st.phases.add(rs)
        elif op == "nexus.task.ret":
          if (
            rs
            or st.i != len(words) - 1
            or st.phases != {0, 1}
            or st.pending
            or st.stages
            or st.matrix.live
            or st.matrix.unopened
            or st.buffered_phase is not None
            or (st.stack_top is not None and st.gpr[2].n != st.stack_top)
            or any(not st.waited[e] for e in event_action)
          ):
            _fail("CU_TERMINATOR", pc, "STOP must be last, zero and have no open obligations")
          st.matrix.finish(pc)
          st.preload.finish(pc)
          if st.selection is not None:
            st.selection.finish(pc)
          has_stack = st.stack_min is not None and st.stack_top is not None and st.stack_min < st.stack_top
          s_low = st.stack_min if has_stack and st.stack_min is not None else 0
          s_top = st.stack_top if has_stack and st.stack_top is not None else 0
          return True, {
            "path_id": st.path_id,
            "selection_index": st.selection_index,
            "branch_decisions": st.branch_decisions,
            "last_use_cutpoint_seq": st.matrix.last_use_cutpoint_seq,
            "stack_region": st.stack_region,
            "stack_low": s_low,
            "stack_top": s_top,
            "matrix_parents": dict(st.matrix.parents),
            "report": {
              "path_id": st.path_id,
              "selection_index": st.selection_index,
              "branch_decisions": st.branch_decisions,
              "effective_forms": dict(sorted(st.counts.items())),
              "loops": [
                {"header_offset": 4 * h, "branch_offset": 4 * loops[h][0], "trip_count": n}
                for h, n in sorted(st.trips.items())
              ],
              "helper_sites": list(st.sites.values()),
              "dynamic_sources": [
                {**src, "writer_pcs": sorted(st.writers[src["pc"]])} for src in st.sources.values()
              ],
              "memory_spans": [
                {
                  "pc": sp["pc"],
                  "op": sp["op"],
                  "regions": sorted(sp["regions"]),
                  "min": sp["min"],
                  "end": sp["end"],
                  "count": sp["count"],
                }
                for sp in sorted(st.spans.values(), key=lambda x: x["pc"])
              ],
              "memory_accesses": st.memory_accesses,
              "settled_l2_outputs": {
                policy["bindings"][idx]["name"]: [[lo, hi] for lo, hi in ranges]
                for idx, ranges in st.settled_l2.items()
              },
              "stack_bytes": s_top - s_low,
              "scalar_sources": {str(k): sorted(v) for k, v in st.scalar_sources.items()},
              "c_y_witness": {"matrix_drain_stores": st.c_stores, "final_output_stores": st.post_stores},
              "event_incarnations": {str(k): v for k, v in sorted(st.waited.items())},
              "submissions": st.submissions,
              "vector_stores": st.vector_stores,
              "mac_steps": st.mac_steps,
              "v4_value_proof": st.proof.report(),
              "last_use_cutpoint_seq": st.matrix.last_use_cutpoint_seq,
              **(
                {"operand_slices": st.preload.slices}
                if st.preload.has_preload
                else {}
              ),
              **(
                {
                  "frame_reuse": {
                    "schema": "cn_cu_frame_reuse/v2",
                    "ranges": [ep.report() for ep in st.lifetime.epochs if ep.stores],
                  }
                }
                if any(ep.stores for ep in st.lifetime.epochs)
                else {}
              ),
            },
          }
        else:
          _fail("CU_CARRIER_FORM", pc, "legacy helper is not a CU action")
      elif op in ("lui", "addi", "add", "xor", "slli"):
        x = st.gpr[rs]
        y = st.gpr[rt]
        v = _V4_UNKNOWN
        if rd:
          parents = st.scalar_sources.setdefault(pc, set())
          if op != "lui":
            parents.add(x.writer)
          if op in ("add", "xor"):
            parents.add(y.writer)
        if op == "lui":
          v = _V4Scalar("const", w & 0xFFFFF000, pc)
        elif op == "addi" and x.n is not None and x.tag in ("frame", "const", "choice"):
          v = _V4Scalar(x.tag, x.n + imm, pc, stride=x.stride)
        elif op == "addi" and x.tag == "data" and imm == 0:
          v = _V4Scalar("data", None, pc, cell=x.cell, branch_origin=x.branch_origin)
        elif (
          op == "add"
          and x.n is not None
          and y.n is not None
          and {x.tag, y.tag} <= {"const", "frame", "choice"}
          and (x.tag != "frame" or y.tag != "frame")
        ):
          if "frame" in (x.tag, y.tag) and "choice" not in (x.tag, y.tag):
            f_op, c_op = (x, y) if x.tag == "frame" else (y, x)
            assert f_op.n is not None and c_op.n is not None
            # Blocker 1: interpret RV32 unsigned-encoded negative const (e.g. lui 0xFFFFF -> -4096).
            disp = c_op.n - (1 << 32) if c_op.n >= (1 << 31) else c_op.n
            v = _V4Scalar("frame", f_op.n + disp, pc, stride=f_op.stride)
          else:
            stride = x.stride + y.stride
            tag = "frame" if "frame" in (x.tag, y.tag) else "choice" if stride else "const"
            v = _V4Scalar(tag, x.n + y.n, pc, stride=stride)
        elif op == "slli" and x.tag in ("const", "choice") and x.n is not None:
          if x.n < 0:
            _fail("CU_OVERFLOW", pc, "cannot shift negative signed scalar")
          v = _V4Scalar(x.tag, x.n << rt, pc, stride=x.stride << rt)
        elif op == "xor" and rs == rt:
          v = _V4Scalar("const", 0, pc)
        elif op == "slli" and rt == 16 and x.tag == "data" and x.cell is not None:
          if x.cell.byte_width != 2 or x.cell.term.dtype != "bf16":
            _fail("CU_DATA_PROVENANCE", pc, "scalar slli 16 widen requires 2-byte BF16 cell")
          widened = st.proof.transform_term("widen_bf16_fp32", (x.cell.term,), seq, pc)
          v = _V4Scalar(
            "data",
            None,
            pc,
            cell=V4Cell(widened, 4, seq, "local_scalar"),
            branch_origin=None,
          )
        # Blocker 1 overflow checks per tag.
        if v.tag == "const" and v.n is not None:
          if not _I32_MIN <= v.n <= U32:
            _fail("CU_OVERFLOW", pc, "scalar constant outside 32-bit range")
        elif v.tag == "choice" and v.n is not None:
          if not 0 <= v.n <= U32 or v.stride < 0 or v.at(U16_MAX) > U32:
            _fail("CU_OVERFLOW", pc, "wrapped or negative selection derivation")
        elif v.tag == "frame" and v.n is not None:
          if v.stride:
            if not 0 <= v.n <= U32 or v.stride < 0 or v.at(U16_MAX) > U32:
              _fail("CU_OVERFLOW", pc, "wrapped selected Frame pointer")
          elif not _I32_MIN <= v.n <= _I32_MAX:
            _fail("CU_OVERFLOW", pc, "Frame pointer displacement outside signed 32-bit range")
        if rd == 2:
          if v.tag != "frame" or v.n is None or v.stride:
            _fail("CU_STACK_UNKNOWN", pc, "SP not established in Frame")
          if st.stack_top is None:
            region = next(
              (
                r
                for r in st.lifetime.regions
                if r["kind"] == "scratch" and int(r["offset"]) + int(r["size_bytes"]) == v.n
              ),
              None,
            )
            if region is None or region["name"] in st.touched_nonstack:
              _fail("CU_STACK_UNKNOWN", pc, "expected top of dedicated scratch")
            st.stack_region = str(region["name"])
            st.stack_top = v.n
            st.stack_min = v.n
          assert st.stack_min is not None and st.stack_top is not None
          st.stack_min = min(st.stack_min, v.n)
          if v.n > st.stack_top:
            _fail("CU_STACK_UNKNOWN", pc, "SP above stack top")
          if v.n < st.stack_top:
            sp_regs = st.lifetime.overlapping_regions(v.n, st.stack_top - v.n, pc)
            if (
              len(sp_regs) != 1
              or sp_regs[0]["kind"] != "scratch"
              or sp_regs[0]["name"] != st.stack_region
            ):
              _fail("CU_STACK_UNKNOWN", pc, "stack overlaps live data or crosses allocation")
        if rd:
          st.gpr[rd] = v
      elif op == "lhu":
        (cell,), _ = do_load(rs, imm, 2, 2)
        if rd:
          ext_origin: tuple[int, int] | None = None
          if cell.producer_kind == "external_move" and cell.term.op == "binding_in":
            ext_origin = (cell.term.params[0], cell.term.params[1])
          if (
            st.selection is not None
            and ext_origin is not None
            and st.selection.load(ext_origin[0], ext_origin[1], seq, pc)
          ):
            st.gpr[rd] = _V4Scalar("choice", 0, pc, stride=1, cell=cell, branch_origin=ext_origin)
          else:
            st.gpr[rd] = _V4Scalar("data", None, pc, cell=cell, branch_origin=ext_origin)
      elif op in ("sw", "sh"):
        simm = ((w >> 25) << 5) | rd
        delta = (simm ^ 2048) - 2048
        length = 4 if op == "sw" else 2
        val_s = st.gpr[rt]
        if val_s.tag == "const" and val_s.n is not None:
          if op == "sw":
            if not 0 <= val_s.n <= U32:
              _fail("CU_FRAME_STORE", pc, "sw constant must be unsigned 32-bit")
            s_cell = V4Cell(st.proof.literal_term("fp32", val_s.n), 4, seq, "local_scalar")
          else:
            if not 0 <= val_s.n <= 0xFFFF:
              _fail("CU_FRAME_STORE", pc, "sh constant must be unsigned 16-bit")
            s_cell = V4Cell(st.proof.literal_term("bf16", val_s.n), 2, seq, "local_scalar")
        elif val_s.tag == "data" and val_s.cell is not None:
          if val_s.cell.byte_width != length:
            _fail("CU_DATA_PROVENANCE", pc, f"{op} width {length} != cell width {val_s.cell.byte_width}")
          s_cell = val_s.cell
        else:
          _fail("CU_FRAME_STORE", pc, f"{op} requires proved data or literal constant")
        do_store(rs, delta, length, length, (s_cell,))
      elif op == "vsetivli":
        vt = (w >> 20) & 1023
        st.sew = 8 << ((vt >> 3) & 7)
        st.lmul = 1 << (vt & 7)
        if rs > 128 * st.lmul // st.sew:
          _fail("CU_VECTOR_MODE", pc, "AVL exceeds target VLMAX; exact VL is not statically assumed")
        st.vl = rs
        if st.modes is not None:
          st.mode_name = transition("CLEARED")
          st.modes = None
          st.mode_row = None
          st.mode_family = None
        if rd:
          st.gpr[rd] = _V4Scalar("const", st.vl, pc)
      elif op == "msetmtype":
        pair = (number(st.gpr[rs], "CU_MATRIX_MODE"), number(st.gpr[rt], "CU_MATRIX_MODE"))
        open_families = {c.family for c in st.matrix.live.values() if c.last != "end"}
        found = [
          (fam, row) for fam in open_families if (row := _family_modes(fam).get(pair)) is not None
        ]
        if len(found) != 1:
          _fail("CU_MATRIX_MODE", pc, "not an enabled mode for any open chain family")
        target_family, row = found[0]
        st.mode_name = transition(row["name"], target_family)
        st.modes = pair
        st.mode_row = row
        st.mode_family = target_family
        vt = int(row["vtype"])
        st.sew = 8 << ((vt >> 3) & 7)
        st.lmul = 1 << (vt & 7)
        st.vl = 0
      elif op == "msettn":
        if st.modes is not None and st.vl:
          transition(st.mode_name, st.mode_family)
        st.vl = number(st.gpr[rs], "CU_MATRIX_MODE")
        if st.modes is None or st.mode_row is None or st.mode_family is None:
          _fail("CU_MATRIX_MODE", pc, "msettn requires an active matrix mode")
        if int(st.mode_row["mtwiden"]) == 1:
          if st.vl != phys_tn:
            _fail("CU_MATRIX_MODE", pc, f"accumulator transport requires physical TN={phys_tn}")
        else:
          allowed_ns = {
            c.cols for c in st.matrix.live.values() if c.last != "end" and c.family == st.mode_family
          }
          if st.vl not in allowed_ns:
            _fail("CU_MATRIX_MODE", pc, f"matrix N={st.vl} does not match any open {st.mode_family} chain")
        if rd:
          st.gpr[rd] = _V4_UNKNOWN
      elif op in ("vle16.v", "vle32.v", "vse16.v"):
        width = 32 if op == "vle32.v" else 16
        if not st.vl or st.sew != width:
          _fail("CU_VECTOR_MODE", pc, "unit-stride access requires known matching SEW/VL")
        length = st.vl * (width // 8)
        if op == "vse16.v":
          vreg = vread(rd, 16, st.vl)
          if vreg.tag not in ("data", "drain"):
            _fail("CU_FRAME_STORE", pc, f"cannot store {vreg.tag} vector to Frame")
          out_cells_v: list[V4Cell] = []
          for idx_l in range(st.vl):
            c_l = vreg.cells[idx_l]
            if c_l is None:
              _fail("CU_VECTOR_SOURCE", pc, f"inactive lane {idx_l} in vse16.v")
            out_cells_v.append(c_l)
          do_store(
            rs,
            0,
            length,
            2,
            tuple(out_cells_v),
            is_drain=vreg.tag == "drain",
            drain_owner=vreg.owner,
            drain_row=vreg.row_id,
          )
        else:
          loaded, is_preload = do_load(rs, 0, length, width // 8, vec_rd=rd if op == "vle16.v" else None)
          if not is_preload:
            vwrite(rd, _V4VecReg(st.lmul, width, st.vl, "data", loaded))
      elif op == "vzext.vf2":
        # Blocker 7: general integer widening without ReLU hardcoding.
        if st.modes is not None or not st.vl or st.sew != 32 or st.lmul < 2:
          _fail("CU_VECTOR_MODE", pc, "vzext.vf2 requires RVV e32, lmul>=2 with active VL")
        emul = st.lmul // 2
        if rd % st.lmul or rt % emul or rd + st.lmul > 32 or rt + emul > 32:
          _fail("CU_VECTOR_GROUP", pc, "misaligned vzext.vf2 register group")
        if not (rd + st.lmul <= rt or rt + emul <= rd):
          _fail("CU_VECTOR_GROUP", pc, "vzext.vf2 destination overlaps source register group")
        src_v = st.vector.get(rt)
        if src_v is None or src_v.group < emul or src_v.width != 16 or src_v.lanes < st.vl:
          _fail("CU_VECTOR_SOURCE", pc, f"unproven vzext.vf2 source v{rt}")
        if src_v.tag != "data":
          _fail("CU_DATA_PROVENANCE", pc, f"vzext.vf2 cannot widen {src_v.tag} register directly")
        z_cells: list[V4Cell] = []
        for idx_l in range(st.vl):
          c_l = src_v.cells[idx_l]
          if c_l is None or c_l.term.dtype != "bf16":
            _fail("CU_DATA_PROVENANCE", pc, "vzext.vf2 requires initialized BF16 lanes")
          z_cells.append(c_l)
        vwrite(rd, _V4VecReg(st.lmul, 32, st.vl, "zext", tuple(z_cells)))
      elif op == "vsll.vi":
        # Blocker 7: requires modes is None, vl > 0, sew == 32, fresh zext source; rd == rt allowed.
        if st.modes is not None or not st.vl or st.sew != 32:
          _fail("CU_VECTOR_MODE", pc, "vsll.vi 16 widen requires RVV e32 with active VL")
        src_v = vread(rt, 32, st.vl)
        if src_v.tag != "zext":
          _fail("CU_DATA_PROVENANCE", pc, "vsll.vi 16 requires fresh vzext.vf2 source")
        w_cells: list[V4Cell] = []
        for idx_l in range(st.vl):
          c_l = src_v.cells[idx_l]
          assert c_l is not None
          widened = st.proof.transform_term("widen_bf16_fp32", (c_l.term,), seq, pc)
          w_cells.append(V4Cell(widened, 4, seq, "local_vector"))
        vwrite(rd, _V4VecReg(st.lmul, 32, st.vl, "data", tuple(w_cells)))
      elif op in _PARENTS:
        step = _PARENTS[op]
        mt = (w >> 8) & 15
        rowid: int | None = None
        if step == "drain":
          tss = number(st.gpr[rs], "CU_DRAIN")
          if tss & ~((15 << 27) | 15):
            _fail("CU_DRAIN", pc, "invalid tile-row selector")
          mt, rowid = tss >> 27, tss & 15
        want_widen = 2 if step == "mac" else 1
        if (
          not st.vl
          or st.modes is None
          or st.mode_row is None
          or int(st.mode_row["mtwiden"]) != want_widen
        ):
          _fail("CU_DRAIN" if step == "drain" else "CU_CHAIN_ORDER", pc, "matrix mode not configured")
        tk = int(st.mode_row["tk"]) if step == "mac" else 0
        owner = st.matrix.parent(step, pc, seq, st.mode_name, st.vl, mt, rowid, tk)
        chain_id = st.matrix.chains.index(owner[0])
        if step == "seed":
          st.proof.seed(chain_id, owner[1], st.matrix.phase_generation, seq)
        elif step == "mac":
          chain = st.matrix.live[owner[0]]
          if rt == rs or (tk == 2 and abs(rt - rs) == 4):
            _fail("CU_MATRIX_INPUT", pc, "A and B matrix operand registers must be disjoint")
          if policy["chains"][chain_id]["source"] == "preload":
            st.preload.mac(chain_id, owner[1], chain.k_done, tk, rt, rs, pc, seq, st.proof)
          else:
            # Blocker 3: enforce a_src/b_src on VRF MAC operands and verify via V4OutputProof.verify_mac.
            ci = policy["chain_inputs"][chain_id]
            a_rows: list[tuple[CoordTerm, ...]] = []
            b_rows: list[tuple[CoordTerm, ...]] = []
            for j in range(tk):
              for side_idx, (side_reg, dim, src_decl, dst_rows) in enumerate(
                (
                  (rt + 4 * j, chain.rows, ci["a_src"], a_rows),
                  (rs + 4 * j, chain.cols, ci["b_src"], b_rows),
                )
              ):
                if side_reg % 2 or side_reg + 2 > 32:
                  _fail("CU_VECTOR_SOURCE", pc, f"unaligned matrix operand v{side_reg}")
                old_v = st.vector.get(side_reg)
                if (
                  old_v is None
                  or old_v.width != 16
                  or old_v.group not in (1, 2)
                  or old_v.group * 8 < dim
                  or old_v.lanes != dim
                ):
                  _fail("CU_MATRIX_INPUT", pc, f"v{side_reg} does not hold {dim} BF16 operand lanes")
                if old_v.tag != "data":
                  _fail("CU_MATRIX_INPUT", pc, f"v{side_reg} holds {old_v.tag}, not settled BF16 data")
                row_terms: list[CoordTerm] = []
                for idx_l in range(dim):
                  c_l = old_v.cells[idx_l]
                  if c_l is None or c_l.term.dtype != "bf16":
                    _fail("CU_MATRIX_INPUT", pc, f"missing BF16 lane {idx_l} in v{side_reg}")
                  if src_decl == "external":
                    if c_l.producer_kind != "external_move":
                      _fail(
                        "CU_MATRIX_INPUT", pc, "external-declared VRF operand contains non-external lane"
                      )
                  else:
                    if c_l.producer_kind == "drain" and c_l.producer_owner not in st.matrix.complete:
                      _fail("CU_CHAIN_NOT_CLOSED", pc, "local VRF operand reads unsettled chain drain")
                    if c_l.producer_kind not in ("local_scalar", "local_vector", "drain", "external_move"):
                      _fail("CU_MATRIX_INPUT", pc, "unproven local VRF operand lane")
                    if c_l.producer_kind != "external_move":
                      if side_idx == 0:
                        chain.seen_local_a = True
                      else:
                        chain.seen_local_b = True
                  row_terms.append(c_l.term)
                dst_rows.append(tuple(row_terms))
            st.proof.verify_mac(chain_id, owner[1], chain.k_done, tk, a_rows, b_rows, pc, seq)
          st.mac_steps.append(
            {
              "seq": seq,
              "chain": chain_id,
              "tk": tk,
              "incarnation": owner[1],
              "consumed_k": chain.k_done,
            }
          )
          chain.k_done += tk
        elif step == "drain":
          assert rowid is not None
          acc_terms = st.proof.drain(chain_id, owner[1], rowid, seq, pc)
          # Active lanes 0..cols-1 hold chain_acc; tail cols..15 are None (never touched!).
          row_cells: list[V4Cell | None] = [
            V4Cell(t, 4, seq, "drain", producer_owner=owner) for t in acc_terms
          ]
          row_cells.extend([None] * (phys_tn - len(acc_terms)))
          vwrite(rd, _V4VecReg(4, 32, phys_tn, "row", tuple(row_cells), owner=owner, row_id=rowid))
      elif op == "vfncvtbf16.f.f.w":
        # Blocker 7: modes is None, RVV 1.0 upper-half overlap check rt < rd < rt + 2*lmul.
        if st.modes is not None or not st.vl or st.sew != 16:
          _fail("CU_VECTOR_MODE", pc, "BF16 narrowing requires RVV e16 with known VL")
        src_group = 2 * st.lmul
        if rd % st.lmul or rt % src_group or rd + st.lmul > 32 or rt + src_group > 32:
          _fail("CU_VECTOR_GROUP", pc, "misaligned vfncvtbf16.f.f.w register group")
        if rt < rd < rt + src_group:
          _fail("CU_VECTOR_GROUP", pc, "vfncvtbf16 destination overlaps upper half of source group")
        src_v = vread(rt, 32, st.vl)
        if src_v.tag == "row":
          src_chain = st.matrix.live.get(src_v.owner[0]) if src_v.owner is not None else None
          if src_chain is None or src_chain.owner != src_v.owner:
            _fail("CU_DRAIN", pc, "stale matrix drain row")
          if st.vl != src_chain.cols:
            _fail(
              "CU_DRAIN", pc, f"drain narrow requires exact {src_chain.cols} active columns, got {st.vl}"
            )
          n_cells: list[V4Cell] = []
          for idx_l in range(st.vl):
            c_l = src_v.cells[idx_l]
            assert c_l is not None
            narrowed = st.proof.transform_term("narrow_rne", (c_l.term,), seq, pc)
            n_cells.append(V4Cell(narrowed, 2, seq, "drain", producer_owner=src_v.owner))
          vwrite(
            rd,
            _V4VecReg(st.lmul, 16, st.vl, "drain", tuple(n_cells), owner=src_v.owner, row_id=src_v.row_id),
          )
        elif src_v.tag == "data":
          n_cells = []
          for idx_l in range(st.vl):
            c_l = src_v.cells[idx_l]
            if c_l is None or c_l.term.dtype != "fp32":
              _fail("CU_DATA_PROVENANCE", pc, "vfncvtbf16 requires initialized FP32 lanes")
            narrowed = st.proof.transform_term("narrow_rne", (c_l.term,), seq, pc)
            n_cells.append(V4Cell(narrowed, 2, seq, "local_vector"))
          vwrite(rd, _V4VecReg(st.lmul, 16, st.vl, "data", tuple(n_cells)))
        else:
          _fail("CU_DATA_PROVENANCE", pc, f"cannot narrow {src_v.tag} vector")
      elif op in _FP_TRANSFORMS:
        if st.modes is not None or st.sew != 32 or not st.vl:
          _fail("CU_VECTOR_MODE", pc, "expected RVV FP32 vector mode with nonempty VL")
        regs = (rd, rs, rt) if op == "vfmacc.vv" else (rt, rs)
        operands = [vread(k, 32, st.vl) for k in regs]
        for op_v in operands:
          if op_v.tag == "row":
            _fail("CU_DIRECT_FP32_PASSTHROUGH", pc, "direct FP32 arithmetic on chain_acc is forbidden")
          if op_v.tag != "data":
            _fail("CU_DATA_PROVENANCE", pc, f"unproved FP32 operand tag {op_v.tag!r}")
        fp_op = _FP_TRANSFORMS[op]
        out_fp: list[V4Cell] = []
        for idx_l in range(st.vl):
          lane_args: list[CoordTerm] = []
          for op_v in operands:
            c_l = op_v.cells[idx_l]
            if c_l is None or c_l.term.dtype != "fp32":
              _fail("CU_DATA_PROVENANCE", pc, "FP32 vector op requires initialized FP32 lanes")
            if c_l.term.raw_acc:
              _fail("CU_DIRECT_FP32_PASSTHROUGH", pc, "direct FP32 arithmetic on chain_acc is forbidden")
            lane_args.append(c_l.term)
          res_term = st.proof.transform_term(fp_op, tuple(lane_args), seq, pc)
          out_fp.append(V4Cell(res_term, 4, seq, "local_vector"))
        vwrite(rd, _V4VecReg(st.lmul, 32, st.vl, "data", tuple(out_fp)))
      else:
        _fail("CU_UNPROVED_INSTRUCTION", pc, op)

      st.i += 1
    _fail("CU_TERMINATOR", 4 * (len(words) - 1), "path fell off end of text without nexus.task.ret")

  seeds: list[int | None] = list(range(len(sel_nodes[0][1]["offsets"]))) if sel_nodes else [None]
  completed_paths, budget = audit_v4_paths(seeds, _make_initial_state, _run_path)

  # Warning 3: union [stack_low, stack_top) ONLY across stack-using paths.
  stack_paths = [p for p in completed_paths if p["stack_top"] > 0]
  if stack_paths:
    s_regions = {p["stack_region"] for p in stack_paths}
    s_tops = {p["stack_top"] for p in stack_paths}
    if len(s_regions) != 1 or len(s_tops) != 1:
      raise PackageError("CU_STACK_UNKNOWN", "$.stack", "divergent stack region/top across paths")
    proven_stack_low = min(p["stack_low"] for p in stack_paths)
    proven_stack_top = next(iter(s_tops))
  else:
    proven_stack_low = proven_stack_top = 0

  # Revalidate v4 policy with exact proven stack extent across all feasible paths.
  validate_v4_policy(
    policy,
    target=target,
    expected_sha256=policy_sha256,
    text_bytes=4 * len(words),
    stack_low=proven_stack_low,
    stack_top=proven_stack_top,
  )

  # Verify union of executed matrix_parents covers every declared operation row with exact span.
  union_parents: Counter[tuple[int, int, int, int]] = Counter()
  for p in completed_paths:
    union_parents.update(p["matrix_parents"])
  if policy["operations"]:
    by_op: dict[int, list[int]] = {}
    for op_idx, parent_pc, _, _ in union_parents:
      by_op.setdefault(op_idx, []).append(parent_pc)
    for op_idx, op_row in enumerate(policy["operations"]):
      pcs = by_op.get(op_idx)
      if not pcs:
        _fail("CU_OPERATION_UNUSED", 0, f"operations[{op_idx}] was never consumed by the ELF")
      span_begin, span_end = min(pcs), max(pcs) + 4
      if int(op_row["pc_begin"]) != span_begin or int(op_row["pc_end"]) != span_end:
        _fail(
          "CU_OPERATION_PC",
          int(op_row["pc_begin"]),
          f"operations[{op_idx}] does not match linked span [{span_begin},{span_end})",
        )

  last_use = policy["last_use"]
  last_use_proof: dict[str, Any] = {
    "mode": last_use["mode"],
    "post_cutpoint_phase_reachable": False,
  }
  if last_use["mode"] == "final_matrix_wait":
    last_use_proof["final_phase"] = int(last_use["final_phase"])
    last_use_proof["wait_events"] = list(last_use["wait_events"])
    last_use_proof["cutpoint_seq_by_path"] = [p["last_use_cutpoint_seq"] for p in completed_paths]

  path_reports = [p["report"] for p in completed_paths]
  report: dict[str, Any] = {
    "version": V4_VERSION,
    "interface_seal_sha256": interface_seal,
    "policy_sha256": policy_sha256,
    "text_sha256": text_sha256,
    "instruction_count": len(words),
    "stack_low": proven_stack_low,
    "stack_top": proven_stack_top,
    "stack_bytes": proven_stack_top - proven_stack_low,
    "path_count": len(path_reports),
    "total_steps": budget.total_steps,
    "last_use_proof": last_use_proof,
    "source_locks": source_locks_table,
    "matrix_parents": [
      {"operation": index, "pc": parent_pc, "mt": mt, "tn": tn, "count": count}
      for (index, parent_pc, mt, tn), count in sorted(union_parents.items())
    ],
    "paths": path_reports,
  }
  if len(path_reports) == 1:
    sole = path_reports[0]
    for key in (
      "effective_forms",
      "loops",
      "helper_sites",
      "dynamic_sources",
      "memory_spans",
      "memory_accesses",
      "settled_l2_outputs",
      "scalar_sources",
      "c_y_witness",
      "event_incarnations",
      "submissions",
      "vector_stores",
      "mac_steps",
      "v4_value_proof",
      "operand_slices",
      "frame_reuse",
    ):
      if key in sole:
        report[key] = sole[key]
  return CuProgressInspection(report, proven_stack_low, proven_stack_top)
