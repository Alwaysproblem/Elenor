"""T003 static proof over linked RV32 words. No DUT, compiler annotations or source-name oracle.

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
from dataclasses import dataclass
from functools import lru_cache
from typing import Any, NoReturn

from .binding_ir import H, PackageError, canonical
from .instruction_coverage import _MAX_STATIC_TRIP, _branch_delta, decode_form

VERSION = "cn_cu_progress_audit/v2"
U32 = (1 << 32) - 1


def _fail(code: str, pc: int, message: str) -> NoReturn:
  raise PackageError(code, f"ELF.text+{pc:#x}", message)


@lru_cache(maxsize=1)
def _csrs() -> dict[int, str]:
  # The T002 allocator audit cross-checks the checked-in vectors' entire address map.
  p = H / "protocol"
  legacy = json.loads((p / "generated/cn_layout.json").read_bytes())["csr"]
  extra = json.loads((p / "cu_carriers_known_vectors_v1.json").read_bytes())["expected_addresses"]
  return {**{r["address"]: r["name"] for r in legacy}, **{int(v, 16): k for k, v in extra.items()}}


@lru_cache(maxsize=1)
def _reference_modes() -> tuple[tuple[int, int], tuple[int, int]]:
  path = H / "protocol/w3_vme_mode_tables_v1.json"
  modes = {
    r["name"]: (r["mtype"], r["vtype"])
    for r in json.loads(path.read_bytes())["reference"]["modes"]
    if r["enabled"]
  }
  return modes["FP32-MAC"], modes["BF16-MAC-TK2"]


def report_digest(report: dict[str, Any]) -> str:
  return hashlib.sha256(canonical(report)).hexdigest()


@dataclass(frozen=True)
class Value:
  tag: str
  n: int | None = None
  writer: int = -1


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

  def get(self, a: int, b: int, pc: int) -> Value:
    cursor = a
    result: Value | None = None
    for lo, hi, v in self.runs:
      if hi <= cursor:
        continue
      if lo > cursor:
        break
      if result is None:
        result = v
      elif (result.tag, result.n) != (v.tag, v.n):
        _fail("CU_DATA_PROVENANCE", pc, "one load spans distinct logical values")
      cursor = min(hi, b)
      if cursor == b:
        return result
    _fail("CU_UNINITIALIZED_READ", pc, f"unwritten Frame bytes at {cursor}")


def _form(w: int) -> str | None:
  if w & 127 == 0x73:
    return _csrs().get(w >> 20)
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


def audit_cu_progress(
  text: bytes, *, entry_offset: int, policy: dict[str, Any], frame_envelope: dict[str, Any]
) -> dict[str, Any]:
  return inspect_cu_progress(
    text, entry_offset=entry_offset, policy=policy, frame_envelope=frame_envelope
  ).report


@dataclass(frozen=True, slots=True)
class CuProgressInspection:
  report: dict[str, Any]
  stack_low: int
  stack_top: int


def inspect_cu_progress(
  text: bytes, *, entry_offset: int, policy: dict[str, Any], frame_envelope: dict[str, Any]
) -> CuProgressInspection:
  """Replay the ELF proof, retaining its SP interval without changing the T003 report."""
  if not text or len(text) % 4 or entry_offset != 0:
    _fail("CU_ENTRY", entry_offset, "CU accepts an aligned, text-only image starting at its verified entry")
  words = [w for (w,) in struct.iter_unpack("<I", text)]
  forms = []
  loops: dict[int, tuple[int, int]] = {}
  last_tail = -1
  for i, w in enumerate(words):
    op = _form(w)
    pc = 4 * i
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
  chains = [idx for idx, row in enumerate(a) if row["kind"] == "chain"]
  chain = None
  ended: set[int] = set()
  phase_grant = 0
  unclosed_slots: set[int] = set()
  seeded = False
  macs = 0
  draining = False
  drain_rows: set[int] = set()
  drain_base = None
  modes: tuple[int, int] | None = None
  vl = 0
  sew = 0
  lmul = 0
  saw_matrix = False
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
  scalar_sources: dict[int, set[int]] = {}
  stack_region: str | None = None
  touched_nonstack: set[str] = set()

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
    for e, move in pending.items():
      if (
        a[event_action[e]]["kind"] == "move"
        and start < move.frame_offset + move.length
        and move.frame_offset < start + length
      ):
        _fail("CU_MOVE_IN_FLIGHT", pc, "Frame access before matching move settled")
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
    v = memory.get(start, start + length, pc)
    if v.tag == "C":
      if chain is not None or not saw_matrix:
        _fail("CU_CHAIN_NOT_CLOSED", pc, "postprocessing before chain completion")
      return Value("Cread")
    return v

  def store(reg: int, delta: int, length: int, align: int, v: Value) -> None:
    nonlocal drain_base, c_stores, post_stores
    start, r = address(reg, delta, length, align)
    if r["kind"] == "input" or v.tag in ("unknown", "frame"):
      _fail("CU_FRAME_STORE", pc, "unproved value or immutable input region")
    if v.tag == "drain":
      if chain is None or chain in ended or v.n is None or length != 32 or v.n in drain_rows:
        _fail("CU_DRAIN", pc, "duplicate or invalid drain row")
      base = start - 32 * v.n
      if drain_base is not None and drain_base != base:
        _fail("CU_DRAIN", pc, "rows do not form one ordered output")
      drain_base = base
      drain_rows.add(v.n)
      v = Value("C")
      c_stores += 1
    elif r["kind"] == "output":
      if 1 in phases or (chains and (v.tag != "post" or chain is not None)):
        _fail("CU_OUTPUT_ORDER", pc, "final Y must be computed from C after END and before publication")
      if v.tag in ("Cread", "C", "row"):
        _fail("CU_OUTPUT_ORDER", pc, "intermediate matrix value is not Y")
      post_stores += 1
    if r["kind"] == "output":
      if 1 in phases:
        _fail("CU_OUTPUT_ORDER", pc, "write after publication")
      egress.put(start, start + length, Value("dirty"))
    memory.put(start, start + length, v)

  def autonomous(event: int) -> set[int]:
    todo = [event]
    seen: set[int] = set()
    while todo:
      dep = todo.pop()
      if dep in seen:
        continue
      seen.add(dep)
      producer = event_action[dep]
      if issued[dep] < issued[event] or (
        a[producer]["kind"] == "chain" and dep in pending and producer not in ended
      ):
        _fail("CU_WAIT_BEFORE_PRODUCER", pc, "completion depends on future issue")
      todo.extend(events[dep]["after"])
    return seen

  while i < len(words):
    pc = i * 4
    w = words[i]
    op = forms[i]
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
      elif op == "nexus.cu.action.submit":
        if rs >= len(a):
          _fail("CU_INDEX_OUT_OF_DOMAIN", pc, "no sealed action")
        row = a[rs]
        e = row["event"]
        kind = row["kind"]
        off = ext = size = 0
        if e in pending:
          _fail("CU_DUPLICATE_SUBMIT", pc, "previous incarnation has not been consumed")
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
          if not incoming:
            v = memory.get(off, off + size, pc)
            # A disjoint, already postprocessed block may leave while the next
            # chain computes. Only stores after END can establish "post" in an
            # output region; a later drain overwrites that provenance with "C".
            if chains and v.tag != "post":
              _fail("CU_OUTPUT_ORDER", pc, "C is not final Y")
          for e2, move in pending.items():
            if (
              a[event_action[e2]]["kind"] == "move"
              and off < move.frame_offset + move.length
              and move.frame_offset < off + size
            ):
              _fail("CU_MOVE_IN_FLIGHT", pc, "overlapping pending move")
        elif kind == "phase":
          if unclosed_slots or chain is not None or buffered_phase is not None:
            _fail("CU_PHASE_ORDER", pc, "overlapping group lifetime")
          buffered_phase = rs
          phase_grant = 0
        elif kind == "chain":
          if chain is not None or row["logical_slot"] not in unclosed_slots:
            _fail("CU_CHAIN_ORDER", pc, "chain outside granted phase")
          chain = rs
          # Stale register contents cannot serve as a fresh row from the next AM incarnation.
          for reg, (_, _, _, value) in list(vector.items()):
            if value.tag in ("row", "drain"):
              del vector[reg]
          ended.discard(rs)
          seeded = False
          macs = 0
          draining = False
          drain_rows = set()
          drain_base = None
          saw_matrix = True
        pending[e] = Pending(pc, iteration, off, ext, size)
        issued[e] += 1
        if kind == "phase":
          # WAIT may occur much later. A group cannot be granted while an
          # input producer for this generation is still a future instruction.
          autonomous(e)
        stages.clear()
      elif op == "nexus.cu.chain.end":
        if rs >= len(chains) or chain != chains[rs] or chain in ended or len(drain_rows) != 16:
          _fail("CU_CHAIN_ORDER", pc, "END before complete matrix drain or wrong chain")
        ended.add(chain)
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
          memory.put(off, off + size, Value("input"))
        if row["kind"] == "move" and row["direction"] == "frame_to_l2":
          egress.put(off, off + size, Value("settled"))
          _settle(settled_l2[row["binding"]], completed.l2_offset, completed.l2_offset + size)
        if row["kind"] == "phase":
          phase_grant = row["instances"]
          unclosed_slots = set(range(phase_grant))
          buffered_phase = None
        if row["kind"] == "chain":
          unclosed_slots.remove(row["logical_slot"])
          chain = None
      elif op == "nexus.phase.signal":
        if rs not in (0, 1) or rs in phases:
          _fail("CU_PHASE_ORDER", pc, "invalid or duplicate publication")
        direction = "l2_to_frame" if rs == 0 else "frame_to_l2"
        targets = [r["event"] for r in a if r.get("direction") == direction]
        if (
          not targets
          or any(not waited[e] or e in pending for e in targets)
          or (rs == 1 and (0 not in phases or chain is not None))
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
        phases.add(rs)
      elif op == "nexus.task.ret":
        if (
          rs
          or i != len(words) - 1
          or phases != {0, 1}
          or pending
          or stages
          or chain is not None
          or unclosed_slots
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
      elif op == "slli" and x.tag in ("input", "Cread", "computed", "post") and rt == 16:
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
        gpr[rd] = Value(v.tag, None, pc)  # never infer a concrete GPR from memory data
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
      modes = None
      if rd:
        gpr[rd] = Value("const", vl, pc)
    elif op == "msetmtype":
      modes = (number(gpr[rs], "CU_MATRIX_MODE"), number(gpr[rt], "CU_MATRIX_MODE"))
      if modes not in (acc_mode, mac_mode):
        _fail("CU_MATRIX_MODE", pc, "not a full-block reference mode")
      sew, lmul = (32, 4) if modes == acc_mode else (16, 2)
      vl = 0
    elif op == "msettn":
      vl = number(gpr[rs], "CU_MATRIX_MODE")
      if modes is None or vl != 16:
        _fail("CU_MATRIX_MODE", pc, "full-block N must be configured")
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
    elif op == "vtzero":
      if chain is None or chain in ended or seeded or (w >> 8) & 15 or modes != acc_mode or vl != 16:
        _fail("CU_CHAIN_ORDER", pc, "invalid seed, mode or tile")
      seeded = True
    elif op == "vtfmm.alt.tvv":
      if (
        chain is None
        or chain in ended
        or not seeded
        or draining
        or (w >> 8) & 15
        or modes != mac_mode
        or vl != 16
      ):
        _fail("CU_CHAIN_ORDER", pc, "MAC outside seeded chain/mode")
      for reg in (rs, rs + 4, rt, rt + 4):
        if vread(reg, 16, 16).tag != "input":
          _fail("CU_MATRIX_INPUT", pc, "matrix operand must be a loaded input")
      macs += 1
    elif op == "vtmv.v.t":
      rowid = number(gpr[rs], "CU_DRAIN")
      if chain is None or chain in ended or not macs or rowid >= 16 or modes != acc_mode or vl != 16:
        _fail("CU_DRAIN", pc, "unproved matrix row/configuration")
      draining = True
      vwrite(rd, 4, 32, 16, Value("row", rowid))
    elif op == "vfncvtbf16.f.f.w":
      if not vl or sew != 16:
        _fail("CU_VECTOR_MODE", pc, "BF16 narrowing requires known 16-bit configuration")
      v = vread(rt, 32, vl)
      vwrite(rd, lmul, 16, vl, Value("drain", v.n) if v.tag == "row" else v)
    elif op in ("vfmax.vv", "vfmul.vv", "vfadd.vv", "vfsub.vv", "vfdiv.vv", "vfmacc.vv"):
      if sew != 32 or not vl:
        _fail("CU_VECTOR_MODE", pc, "expected nonempty FP32 vector")
      tags = {vread(k, 32, vl).tag for k in ((rs, rt, rd) if op == "vfmacc.vv" else (rs, rt))}
      if not tags <= {"const", "input", "Cread", "post", "computed"}:
        _fail("CU_DATA_PROVENANCE", pc, "not an initialized arithmetic operand")
      vwrite(
        rd,
        lmul,
        32,
        vl,
        Value(
          "post" if tags & {"Cread", "post"} else "computed" if tags & {"input", "computed"} else "const"
        ),
      )
    else:
      _fail("CU_UNPROVED_INSTRUCTION", pc, op)
    i += 1
  report = {
    "version": VERSION,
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
  return CuProgressInspection(report, stack_min or 0, stack_top or 0)
