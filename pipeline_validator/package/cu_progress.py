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
from .binding_ir import H, PackageError, canonical, mode_tables
from .cu_operand import OperandProof, operand_stream
from .cu_operation import ChainBinding, MatrixParent, OperationSelector, PhaseGrant
from .cu_policy_contract import (
  OPERATION_SCHEMA,
  R5_SCHEMA,
  SCHEMA,
  validate_operation_policy,
  validate_r5_policy,
)
from .instruction_coverage import _MAX_STATIC_TRIP, _branch_delta, decode_form

VERSION = "cn_cu_progress_audit/v2"
R5_VERSION = "cn_cu_progress_audit/v4"
_PARENTS = {"vtzero": "seed", "vtfmm.alt.tvv": "mac", "vtmv.v.t": "drain"}
_SELECT = "nexus.cu.chain.select"
_V3_ONLY_KEYS = ("entry_class", "operations", "views", "chains", "outputs")
_TRANSFORM_FORMS = {
  "fmax": "vfmax.vv",
  "fadd": "vfadd.vv",
  "fsub": "vfsub.vv",
  "fmul": "vfmul.vv",
  "fdiv": "vfdiv.vv",
  "fmacc": "vfmacc.vv",
  "narrow_rne": "vfncvtbf16.f.f.w",
}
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
  # Only the full-M reference modes with TK2 input pairs are executable here.
  modes = {r["name"]: (r["mtype"], r["vtype"]) for r in mode_tables()["reference"]["modes"] if r["enabled"]}
  return modes["FP32-MAC"], modes["BF16-MAC-TK2"]


@lru_cache(maxsize=1)
def _reference_transitions() -> frozenset[tuple[str, str]]:
  return frozenset(
    (row["from"], row["to"])
    for row in mode_tables()["reference"]["transitions"]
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


def _inspect_r5_expr(node: dict[str, Any], path: str) -> tuple[set[tuple[int, int]], set[str], bool]:
  """Collect (chain, occurrence) leaves, value-creating ops, and whether FP32 arithmetic ran."""
  op = node["op"]
  if op == "binding_select":
    raise PackageError("CU_UNSUPPORTED_FEATURE", path, "input-derived binding_select requires T032 audit")
  if op == "chain_acc":
    return {(node["chain"], node["occurrence"])}, set(), False
  if op in ("binding_in", "const_fp32", "const_bf16"):
    return set(), set(), False
  chains: set[tuple[int, int]] = set()
  transforms: set[str] = set()
  has_arith = False
  for idx, child in enumerate(node["in"]):
    c_chains, c_transforms, c_arith = _inspect_r5_expr(child, f"{path}.in[{idx}]")
    chains |= c_chains
    transforms |= c_transforms
    has_arith = has_arith or c_arith
  if op in _TRANSFORM_FORMS:
    transforms.add(op)
  if op in ("fmax", "fadd", "fsub", "fmul", "fdiv", "fmacc"):
    has_arith = True
  return chains, transforms, has_arith


def _check_r5_supported_subset(policy: dict[str, Any]) -> list[dict[str, Any]]:
  """Explicitly refuse features deferred to T026, T027, T029 and T032."""
  for idx, chain in enumerate(policy["chains"]):
    if chain["source"] != "vrf":
      raise PackageError(
        "CU_UNSUPPORTED_FEATURE", f"chains[{idx}].source", "operand preload requires T029 audit"
      )
    if chain["family"] != "reference":
      raise PackageError(
        "CU_UNSUPPORTED_FEATURE", f"chains[{idx}].family", "c048_tm12 tail family requires T027 audit"
      )
    if chain["m"] != _DRAIN_ROWS or chain["n"] != _DRAIN_ROWS:
      raise PackageError(
        "CU_UNSUPPORTED_FEATURE", f"chains[{idx}]", "partial-block M/N requires T027 audit"
      )
  for idx, row in enumerate(policy["operations"]):
    expected_mode = "BF16-MAC-TK2" if row["step"] == "mac" else "FP32-MAC"
    if row["mode"] != expected_mode:
      raise PackageError(
        "CU_UNSUPPORTED_FEATURE",
        f"operations[{idx}].mode",
        f"mode {row['mode']!r} requires T027 audit (only full-block reference TK2 is supported)",
      )
  has_matrix = bool(policy["chains"])
  output_specs: list[dict[str, Any]] = []
  for idx, seg in enumerate(policy["outputs"]):
    path = f"outputs[{idx}]"
    chains, transforms, has_arith = _inspect_r5_expr(seg["value"], path + ".value")
    if has_matrix:
      if not chains:
        raise PackageError(
          "CU_UNSUPPORTED_FEATURE", path + ".value", "matrix output must reference a settled chain"
        )
      if len(chains) > 1:
        raise PackageError("CU_DATA_PROVENANCE", path + ".value", "mixing independent chain results")
      if not has_arith:
        raise PackageError(
          "CU_UNSUPPORTED_FEATURE",
          path + ".value",
          "direct matrix output publication without postprocessing requires T026 audit",
        )
      if (
        seg["dtype"] != "bf16"
        or seg["layout"] != "contiguous_row_major"
        or seg["shape"] != [_DRAIN_ROWS, _DRAIN_ROWS]
      ):
        raise PackageError(
          "CU_UNSUPPORTED_FEATURE", path, "T023 matrix outputs require full 16x16 contiguous BF16 blocks"
        )
      chain_ord, occurrence = next(iter(chains))
    else:
      chain_ord, occurrence = None, None
    output_specs.append(
      {
        "binding": seg["binding"],
        "l2_offset": seg["l2_offset"],
        "byte_length": seg["byte_length"],
        "chain": chain_ord,
        "occurrence": occurrence,
        "transforms": transforms,
        "has_arith": has_arith,
      }
    )
  return output_specs


@dataclass(frozen=True)
class Value:
  tag: str
  n: int | None = None
  writer: int = -1
  owner: _Owner | None = None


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

  def put(self, a: int, b: int, v: Value) -> None:
    parts = []
    for lo, hi, old in self.runs:
      if hi <= a or lo >= b:
        parts.append((lo, hi, old))
      else:
        if lo < a:
          parts.append((lo, a, old))
        if b < hi:
          parts.append((b, hi, old))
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
      elif (result.tag, result.n, result.owner) != (v.tag, v.n, v.owner):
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
  last: str = "open"
  read_rows: int = 0
  stored: int = 0
  base: int | None = None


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
      parent = MatrixParent(chain.binding, seq, pc, step, mode, mt, row)
      try:
        receipt = self.selector.present(parent, stage="E2", ready=True, direct_row=direct_row)
      except PackageError as exc:
        _fail(exc.code, pc, exc.field)
      assert receipt is not None
      if step == "drain":
        slot = chain.binding.logical_slot
        if not chain.read_rows and any(
          c.binding is not None and c.binding.logical_slot == slot and 0 < c.read_rows < _DRAIN_ROWS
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
      or length != _ROW_BYTES
      or chain.stored & (1 << row)
    ):
      _fail("CU_DRAIN", pc, "duplicate, stale or invalid drain row")
    base = start - _ROW_BYTES * row
    if chain.base is not None and chain.base != base:
      _fail("CU_DRAIN", pc, "one chain's rows do not form one ordered output")
    chain.base = base
    chain.stored |= 1 << row
    return Value("C", base, owner=owner) if self.checked is not None else Value("C")

  def end(self, ordinal: int, pc: int) -> None:
    chain = self.live.get(self.chains[ordinal]) if ordinal < len(self.chains) else None
    if chain is None or chain.last != "drain" or chain.stored != (1 << _DRAIN_ROWS) - 1:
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

  def check_y(self, parts: Iterator[tuple[int, int, Value]], pc: int, space: str) -> None:
    # Independently prove final Frame and L2 coverage in each incarnation's C coordinates.
    # Neither postprocessing a peer twice nor copying the same stripe twice fills a hole.
    covered: dict[_Owner, list[tuple[int, int]]] = {}
    size = 0
    for lo, hi, value in parts:
      if value.tag != "post" or value.owner not in self.complete or value.n is None:
        _fail("CU_OUTPUT_ORDER", pc, f"{space} contains an unprocessed or unsettled block")
      assert value.owner is not None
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
  r5_outputs: list[dict[str, Any]] = []
  if multi or v3:
    from ..cosim.cu_budget import CuCapacity

    if target is None:
      raise PackageError("CU_TARGET", "$.target", "operation replay needs an independent target")
    if v3:
      checked = check_r5_policy(policy, target, len(text))
      policy_sha256 = hashlib.sha256(checked).hexdigest()
      from .cu_frame import validate_frame_envelope

      validate_frame_envelope(frame_envelope, "$")
      if frame_envelope["reserved_bytes"] != policy["frame_bytes"]:
        raise PackageError("CU_FRAME_ENVELOPE_MISMATCH", "$.frame_envelope.reserved_bytes")
      r5_outputs = _check_r5_supported_subset(policy)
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
  tracked_matrix = multi or (v3 and bool(policy["chains"]))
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
  acc_mode, mac_mode = _reference_modes()
  a = policy["actions"]
  events = policy["events"]
  memory = Memory(frame_envelope)
  gpr = [UNKNOWN] * 32
  gpr[0] = ZERO
  gpr[10] = Value("frame", 0)
  vector: dict[int, tuple[int, int, int, Value]] = {}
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
  seq = 0
  modes: tuple[int, int] | None = None
  mode_name = "NONE"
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
  destinations = {idx: Memory(frame_envelope) for idx in settled_l2} if (multi or v3) else {}
  scalar_sources: dict[int, set[int]] = {}
  stack_region: str | None = None
  touched_nonstack: set[str] = set()
  views = policy["views"] if v3 else ()

  def transition(new: str) -> str:
    if (multi or v3) and (mode_name, new) not in _reference_transitions():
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
        start -= _ROW_BYTES * source.n
        length = _BLOCK_BYTES
        memory.region(start, length, pc)
      for chain in matrix.live.values():
        base = chain.base
        if (
          base is not None
          and owner != chain.owner
          and start < base + _BLOCK_BYTES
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
    start, _ = address(reg, delta, length, align)
    if reg != 2:
      check_view(start, length, write=False)
    check_frame(start, length)
    v = memory.get(start, start + length, pc)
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
    if r["kind"] == "input" or v.tag in ("unknown", "frame", "operand"):
      _fail("CU_FRAME_STORE", pc, "unproved value or immutable input region")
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
        val = number(gpr[rs], "CU_PARAM_SOURCE_UNKNOWN")
        writers.setdefault(pc, set()).add(gpr[rs].writer)
        stages[attr] = Value("const", val, pc)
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
            off = number(stages["frame_offset"], "CU_RANGE")
            ext = number(stages["l2_offset"], "CU_RANGE")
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
          r = memory.region(off, size, pc)
          if r["kind"] != ("input" if incoming else "output"):
            _fail("CU_MOVE_REGION_KIND", pc, "move outside authorized operand")
          check_view(off, size, write=incoming)
          check_frame(off, size)
          if incoming and stream is not None:
            stream.submit(rs, pc)
          if not incoming:
            if tracked_matrix:
              for _, _, output in memory.parts(off, off + size, pc):
                if output.tag != "post" or output.owner not in matrix.complete:
                  _fail("CU_OUTPUT_ORDER", pc, "C is not final Y")
            elif v3:
              for _, _, output in memory.parts(off, off + size, pc):
                if output.tag not in ("const", "input", "computed"):
                  _fail("CU_OUTPUT_ORDER", pc, "unproved vector output value")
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
        if kind == "phase":
          # WAIT may occur much later. A group cannot be granted while an
          # input producer for this generation is still a future instruction.
          autonomous(e)
        elif (multi or v3) and kind == "chain":
          autonomous(e, opening=True)
        stages.clear()
      elif op == "nexus.cu.chain.end":
        matrix.end(rs, pc)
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
          source = (producer, waited[rs]) if stream is not None else None
          memory.put(off, off + size, Value("input", owner=source))
        if row["kind"] == "move" and row["direction"] == "frame_to_l2":
          egress.put(off, off + size, Value("settled"))
          _settle(settled_l2[row["binding"]], completed.l2_offset, completed.l2_offset + size)
          if tracked_matrix:
            delta = completed.l2_offset - off
            for lo, hi, output in memory.parts(off, off + size, pc):
              assert output.n is not None
              # The outstanding move excluded every Frame access to this source.
              destinations[row["binding"]].put(
                lo + delta, hi + delta, Value("post", output.n + delta, owner=output.owner)
              )
          elif v3:
            delta = completed.l2_offset - off
            for lo, hi, output in memory.parts(off, off + size, pc):
              destinations[row["binding"]].put(lo + delta, hi + delta, Value(output.tag))
        if row["kind"] == "phase":
          matrix.begin(
            row["instances"], seq, phase_ordinal=matrix.phase_actions.index(producer) if v3 else None
          )
          buffered_phase = None
        if row["kind"] == "chain":
          matrix.wait(producer, pc)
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
            if (
              region["kind"] == "output"
              and egress.get(region["offset"], region["offset"] + region["size_bytes"], pc).tag != "settled"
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
          if tracked_matrix:
            frame_outputs = (
              part
              for region in memory.regions
              if region["kind"] == "output"
              for part in memory.parts(region["offset"], region["offset"] + region["size_bytes"], pc)
            )
            matrix.check_y(frame_outputs, pc, "Frame")
            matrix.check_y((run for dest in destinations.values() for run in dest.runs), pc, "L2")
          if v3:
            claimed_owners: set[_Owner] = set()
            for seg in r5_outputs:
              for t_op in seg["transforms"]:
                if not counts[_TRANSFORM_FORMS[t_op]]:
                  _fail("CU_OUTPUT_ORDER", pc, f"declared output transform {t_op!r} never executed")
              b_idx = seg["binding"]
              l2_lo = seg["l2_offset"]
              l2_hi = l2_lo + seg["byte_length"]
              parts = destinations[b_idx].parts(l2_lo, l2_hi, pc)
              if tracked_matrix:
                assert seg["chain"] is not None and seg["occurrence"] is not None
                expected_owner = (matrix.chains[seg["chain"]], seg["occurrence"] + 1)
                if expected_owner not in matrix.complete or expected_owner in claimed_owners:
                  _fail("CU_OUTPUT_ORDER", pc, "output segment references unsettled or duplicate chain")
                covered: list[tuple[int, int]] = []
                for lo, hi, delivered in parts:
                  if delivered.tag != "post" or delivered.owner != expected_owner or delivered.n is None:
                    _fail("CU_OUTPUT_ORDER", pc, "delivered L2 segment does not match declared chain")
                  _settle(covered, lo - delivered.n, hi - delivered.n)
                if covered != [(0, _BLOCK_BYTES)]:
                  _fail("CU_CHAIN_OUTPUT_INCOMPLETE", pc, "L2 segment does not cover full C block")
                claimed_owners.add(expected_owner)
              elif seg["has_arith"]:
                if any(delivered.tag != "computed" for _, _, delivered in parts):
                  _fail("CU_OUTPUT_ORDER", pc, "declared vector arithmetic output lacks computed values")
            if tracked_matrix and claimed_owners != matrix.complete:
              _fail("CU_CHAIN_OUTPUT_INCOMPLETE", pc, "outputs do not cover every completed matrix chain")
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
      elif op == "addi" and x.n is not None and x.tag in ("frame", "const"):
        v = Value(x.tag, x.n + imm, pc)
      elif (
        op == "add"
        and x.n is not None
        and y.n is not None
        and {x.tag, y.tag} <= {"const", "frame"}
        and (x.tag == "const" or y.tag == "const")
      ):
        v = Value("frame" if "frame" in (x.tag, y.tag) else "const", x.n + y.n, pc)
      elif op == "slli" and x.tag == "const" and x.n is not None:
        v = Value("const", x.n << rt, pc)
      elif op == "xor" and rs == rt:
        v = Value("const", 0, pc)
      elif op == "slli" and x.tag == "Cbf16" and rt == 16:
        v = Value("Cread", x.n, pc, x.owner)
      elif (
        op == "slli" and rt == 16 and x.owner is None and x.tag in ("input", "Cread", "computed", "post")
      ):
        v = Value(x.tag, None, pc)
      if v.tag in ("frame", "const") and v.n is not None and not 0 <= v.n <= U32:
        _fail("CU_OVERFLOW", pc, "no wrapped scalar/pointer derivations")
      if rd == 2:
        if v.tag != "frame" or v.n is None:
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
        # An ordinal is provenance, never a concrete GPR value.
        gpr[rd] = Value(v.tag, v.n if v.owner is not None else None, pc, v.owner)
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
      if rd:
        gpr[rd] = Value("const", vl, pc)
    elif op == "msetmtype":
      modes = (number(gpr[rs], "CU_MATRIX_MODE"), number(gpr[rt], "CU_MATRIX_MODE"))
      if modes not in (acc_mode, mac_mode):
        _fail("CU_MATRIX_MODE", pc, "not a full-block reference mode")
      mode_name = transition("FP32-MAC" if modes == acc_mode else "BF16-MAC-TK2")
      sew, lmul = (32, 4) if modes == acc_mode else (16, 2)
      vl = 0
    elif op == "msettn":
      if modes is not None and vl:
        transition(mode_name)
      vl = number(gpr[rs], "CU_MATRIX_MODE")
      if modes is None or (vl != 16 and not (multi and modes == mac_mode and vl in (8, 12))):
        _fail("CU_MATRIX_MODE", pc, "unproved matrix N extent")
      if rd:
        gpr[rd] = UNKNOWN
    elif op in ("vle16.v", "vle32.v", "vse16.v"):
      width = 32 if op == "vle32.v" else 16
      if not vl or sew != width:
        _fail("CU_VECTOR_MODE", pc, "unit-stride access requires known matching SEW/VL")
      length = vl * (width // 8)
      if op == "vse16.v":
        store(rs, 0, length, 2, vread(rd, width, vl))
      else:
        vwrite(rd, lmul, width, vl, load(rs, 0, length, width // 8))
    elif op in _PARENTS:
      step = _PARENTS[op]
      mt = (w >> 8) & 15
      rowid = None
      if step == "drain":
        tss = number(gpr[rs], "CU_DRAIN")
        if tss & ~((15 << 27) | 15):
          _fail("CU_DRAIN", pc, "invalid tile-row selector")
        mt, rowid = tss >> 27, tss & 15
      if not vl or modes != (mac_mode if step == "mac" else acc_mode):
        _fail("CU_DRAIN" if step == "drain" else "CU_CHAIN_ORDER", pc, "matrix mode not configured")
      owner = matrix.parent(step, pc, seq, mode_name, vl, mt, rowid)
      if step == "mac" and stream is not None:
        # VTFMM_ALT: A is vs2 (bits 24:20), B is vs1 (19:15).
        stream.mac(owner[0], rt, rs, vread, pc)
      elif step == "mac":
        # TK2 consumes both preloaded groups on each side, even for a final masked N.
        for reg in (rs, rs + 4, rt, rt + 4):
          if vread(reg, 16, 16).tag != "input":
            _fail("CU_MATRIX_INPUT", pc, "matrix operand must be a loaded input")
      elif step == "drain":
        if stream is not None:
          stream.drain(owner[0], pc)
        vwrite(rd, 4, 32, 16, Value("row", rowid, owner=owner))
    elif op == "vfncvtbf16.f.f.w":
      if not vl or sew != 16:
        _fail("CU_VECTOR_MODE", pc, "BF16 narrowing requires known 16-bit configuration")
      v = vread(rt, 32, vl)
      vwrite(rd, lmul, 16, vl, Value("drain", v.n, owner=v.owner) if v.tag == "row" else v)
    elif op in ("vfmax.vv", "vfmul.vv", "vfadd.vv", "vfsub.vv", "vfdiv.vv", "vfmacc.vv"):
      if sew != 32 or not vl:
        _fail("CU_VECTOR_MODE", pc, "expected nonempty FP32 vector")
      regs = (rs, rt, rd) if op == "vfmacc.vv" else (rs, rt)
      operands = [vread(k, 32, vl) for k in regs]
      tags = {value.tag for value in operands}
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
    validate_r5_policy(
      policy,
      target=target,
      expected_sha256=policy_sha256,
      text_bytes=len(text),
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
  if multi or v3:
    if multi and len({index for index, *_ in matrix.parents}) != len(matrix.operations):
      _fail("CU_OPERATION_UNUSED", pc, "the ELF did not consume every sealed operation")
    report["text_sha256"] = hashlib.sha256(text).hexdigest()
    if v3:
      assert policy_sha256 is not None
      report["policy_sha256"] = policy_sha256
      report["stack_low"] = proven_stack_low
      report["stack_top"] = proven_stack_top
    report["matrix_parents"] = [
      {"operation": index, "pc": parent_pc, "mt": mt, "tn": tn, "count": count}
      for (index, parent_pc, mt, tn), count in sorted(matrix.parents.items())
    ]
  if v3:
    return CuProgressInspection(report, proven_stack_low, proven_stack_top)
  return CuProgressInspection(report, stack_min or 0, stack_top or 0)
