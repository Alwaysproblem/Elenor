"""T037 cold C2 join. All clocks are DUT posedges; no alignment by nearest timestamp."""

from __future__ import annotations

import hashlib
import struct
from collections import Counter, defaultdict, deque
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from hardware.coral_nexus.verification.checkers.cu_edges_check import (
  CaptureError,
  events,
  fail,
  owner_key,
  uint,
)
from hardware.coral_nexus.verification.checkers.rvv_at06_check import (
  FALU_CVT,
  FALU_FORM_TYPE,
  _load_json_strict,
  _read_falu_uop_stream,
  _sha,
  iter_retirements_raw,
)
from hardware.coral_nexus.verification.checkers.rvv_service_check import (
  _HandshakeLedger,
  _invalid,
  _iter_service,
  _read_line,
)
from hardware.coral_nexus.verification.checkers.rvv_supply_check import SupplyLedger, iter_supply
from pipeline_validator.package.instruction_coverage import _branch_delta, decode_form

_Row = dict[str, Any]
_SCALAR = {"lhu": 2, "sh": 2, "sw": 4}
_VECTOR = {"vle16.v": 2, "vle32.v": 4, "vse16.v": 2, "vse16.v.masked": 2}
_MEMORY_FORMS = _SCALAR.keys() | _VECTOR.keys()
_GLOBAL = {"fetch_stale_rejected": 32, "stale_rf_rejected": 16, "stale_rob_rejected": 16}
_COUNTER_KEYS = _GLOBAL.keys() | {"ctx"}
_STALLS = ("event", "region", "fetch", "csr", "operand", "dest", "engine_queue")
_COUNTERS = {f"stall_{name}": 16 for name in _STALLS} | {
  "n_retired": 4,
  "rob_space": 5,
  "next_op_seq": 32,
  "wait_reason": 3,
  "fetch_epoch": 32,
  "launch_state_step": 8,
}
_LANE = {"valid": 1, "ready": 1, "lane": 2, "pc": 32, "inst": 32, "op_seq": 32}
_STORE = {"ctx_slot": 1, "ctx_generation": 16, "op_seq": 32, "subop_id": 8}
_SPARSE = {
  "first_issue": {"ctx": 1, "pc": 32, "inst": 32},
  "retire_edge": {"ctx": 1, "retire_lanes": 4},
  "store_completion_source": _STORE,
  "store_completion_delivered": _STORE,
  "rvv_frame_store": {**_STORE, "pc": 32, "addr": 32, "enables": 32, "bank": 4},
}


def _fields(row: _Row, widths: dict[str, int]) -> None:
  if row.keys() != widths.keys():
    _invalid(f"wrong C041 fields: {row.keys() ^ widths.keys()}")
  for field, bits in widths.items():
    uint(row, field, bits)


def _issues(path: Path, last: int) -> Iterator[tuple[_Row, dict[str, list[_Row]]]]:
  """Sparse C041 events can occur on either side of the dense record at the same edge."""
  try:
    with path.open("rb") as stream:
      header = _read_line(stream)
      if (
        not header
        or header.keys() != {"schema", "tile", "lanes"}
        or header["schema"] != "cn_probe_issue/v1"
        or uint(header, "tile") != 0
        or uint(header, "lanes") != 4
      ):
        _invalid("wrong C041 issue header")
      count = 1
      row = _read_line(stream)
      for edge in range(1, last + 1):
        dense = None
        sparse: dict[str, list[_Row]] = defaultdict(list)
        while row and row.get("event") != "end" and uint(row, "edge", 32) == edge:
          event = row.get("event")
          if event == "issue_edge":
            if dense is not None or row.keys() != {"event", "edge", "issue_ctx", "lanes", "counters"}:
              _invalid(f"duplicate or malformed C041 issue edge {edge}")
            dense = row
          elif isinstance(event, str) and event in _SPARSE:
            del row["event"], row["edge"]
            _fields(row, _SPARSE[event])
            if len(sparse[event]) == 2:
              _invalid(f"excess C041 {event} at {edge}")
            sparse[event].append(row)
          else:
            _invalid(f"unexpected C041 event {event!r} at {edge}")
          count += 1
          row = _read_line(stream)
        if dense is None:
          _invalid(f"missing C041 issue edge {edge}")
        yield dense, sparse
      # Unlike rvv_service, C041 counts both framing records.
      if (
        not row
        or row.keys() != {"event", "records", "complete"}
        or row["event"] != "end"
        or row["complete"] is not True
        or uint(row, "records") != count + 1
        or _read_line(stream) is not None
      ):
        _invalid("incomplete C041 issue trailer or extra edge")
  except OSError as exc:
    raise CaptureError("INCOMPLETE", f"cannot read C041 issue stream: {exc}") from exc


def _form(word: int) -> str:
  # The pure C049 decoder does not cover CU e16,m2 or Zvt configuration.
  if word & 0xC000707F == 0xC0007057:
    return "vsetivli"
  if word & 0xFFF0707F == 0x88007057:
    return "msettn"
  if word & 0xFFF0707F == 0x43F06057:
    return "vtmv.v.t"
  if word & 127 == 0x73:
    return "control"
  return decode_form(word) or "other"


def _widen_pcs(base: int, text: bytes) -> set[int]:
  """Recognize only a data-dependent lhu -> shift by 16 -> sw inside a backward loop."""
  words = [w for (w,) in struct.iter_unpack("<I", text)]
  result: set[int] = set()
  start = len(words)
  for i in reversed(range(len(words))):
    if _form(words[i]) == "bne":
      start = min(start, i + _branch_delta(words[i]) // 4)
    if start > i or _form(words[i]) != "lhu" or i + 2 >= len(words):
      continue
    load, shift, store = words[i : i + 3]
    rd = load >> 7 & 31
    if (
      rd
      and _form(shift) == "slli"
      and shift >> 20 == 16
      and shift >> 15 & 31 == rd
      and _form(store) == "sw"
      and store >> 20 & 31 == shift >> 7 & 31 != 0
    ):
      result.update(base + 4 * j for j in range(i, i + 3))
  return result


@dataclass(slots=True)
class _Parent:
  pc: int
  word: int
  form: str
  group: str
  retire: int
  active: int
  addr: int | None
  issue: int = 0
  dispatched: int = 0
  complete: bool = False
  served: int = 0
  remaining: int = 0
  mask_word: int | None = None


def _lane_bytes(active: int, width: int) -> int:
  """Expand lane bits, not their popcount, to the corresponding byte strobes."""
  if not active & (active + 1):
    return (1 << (active.bit_length() * width)) - 1
  mask = 0
  while active:
    lane = active & -active
    mask |= ((1 << width) - 1) << ((lane.bit_length() - 1) * width)
    active ^= lane
  return mask


def _vector_bytes(op: _Parent, addr: int, beat: _Row) -> int:
  """Consume each active byte exactly once, including shifted or split stores."""
  offset = beat["addr"] - (addr & ~31)
  if offset < 0 or offset >= op.remaining.bit_length() or offset % 32:
    fail(f"vector DBus address outside active lanes at PC {op.pc:#x}")
  mask = beat["mask"] << offset
  n = mask.bit_count()
  if not n or n % _VECTOR[op.form] or mask & op.remaining != mask:
    fail(f"vector DBus byte mask outside active lanes at PC {op.pc:#x}")
  if op.mask_word is not None:
    # C049 loads one e16 mask into v0. The retirement word and physical reply
    # must agree before its bits can authorize narrow or store credit.
    shift = (addr & 3) * 8
    if beat["reply_data"][(addr & 31) // 4] >> shift & 0xFFFF != op.mask_word:
      fail(f"retired v0 differs from physical mask load at PC {op.pc:#x}")
  op.remaining ^= mask
  return n


def _address(word: int, form: str, regs: dict[int, int]) -> int | None:
  if form not in _VECTOR and form not in _SCALAR:
    return None
  rs1 = word >> 15 & 31
  if rs1 not in regs:
    fail(f"no retired address producer for x{rs1}, {form}")
  imm = 0
  if form in _SCALAR:
    imm = word >> 20 if form == "lhu" else (word >> 25 << 5) | (word >> 7 & 31)
  return (regs[rs1] + ((imm ^ 2048) - 2048)) & 0xFFFFFFFF


class _Owner:
  """One admitted generation. The cold, non-cancelled program retires in op_seq order."""

  def __init__(self, ctx: int, gen: int, base: int, text: bytes) -> None:
    if not text or len(text) % 4 or base % 4:
      raise CaptureError("input_error", f"invalid linked text for ctx{ctx}")
    self.ctx, self.gen, self.base, self.text = ctx, gen, base, text
    self.widen = _widen_pcs(base, text)
    self.regs = {0: 0}
    self.vl = 0
    self.v0: int | None = None
    self.ops: list[_Parent] = []
    self.issued = self.retired = 0
    self.stalls: Counter[str] = Counter(dict.fromkeys(_STALLS, 0))
    self.counts: Counter[str] = Counter()
    self.pcs: dict[str, Counter[int]] = defaultdict(Counter)
    self.edges: Counter[str] = Counter()
    self.prev: dict[str, int] = {}
    self.witness: dict[str, _Row] = {}
    self.latency: dict[str, Counter[str]] = defaultdict(Counter)
    self.elements = 0

  def mark(self, key: str, edge: int) -> None:
    # Streams are monotone within each named metric. Multiple lanes are one physical edge.
    if self.prev.get(key) != edge:
      self.edges[key] += 1
      self.prev[key] = edge

  def retire(self, edge: int, row: dict[str, int]) -> None:
    seq, pc, word = row["op_seq"], row["pc"], row["instruction"]
    off = pc - self.base
    if (
      row["ctx_generation"] != self.gen
      or seq != len(self.ops)
      or row["subop_id"] != 0
      or row["trap"]
      or off < 0
      or off % 4
      or off + 4 > len(self.text)
      or struct.unpack_from("<I", self.text, off)[0] != word
    ):
      fail(f"ctx{self.ctx} seq {seq}: invalid retirement identity, trap or ELF PC {pc:#x}")
    form = _form(word)
    group = f"widen.{form}" if pc in self.widen else form
    if form == "vsetivli":
      self.vl = word >> 15 & 31
    elif form == "msettn":
      self.vl = self.regs.get(word >> 15 & 31, 0)
    active = 0
    if form in _VECTOR or form in FALU_FORM_TYPE:
      if not 0 < self.vl <= 16:
        fail(f"ctx{self.ctx} seq {seq}: missing or unsupported VL")
      active = (1 << self.vl) - 1
      if form.endswith(".masked"):
        if self.v0 is None:
          fail(f"ctx{self.ctx} seq {seq}: missing retired v0 mask load")
        active &= self.v0
    addr = _address(word, form, self.regs)
    rd = row["raw_debug_idx"]
    if 0 < rd < 32:
      self.regs[rd] = row["scalar_data_low32"]
    op = _Parent(pc, word, form, group, edge, active, addr)
    if form in _VECTOR and addr is not None:
      op.remaining = _lane_bytes(active, _VECTOR[form]) << (addr & 31)
    if rd == 64:
      self.v0 = None
      if form == "vle16.v" and self.vl == 1 and word >> 7 & 31 == 0:
        op.mask_word = self.v0 = row["scalar_data_low32"] & 0xFFFF
    self.ops.append(op)
    self.pcs[group][pc] += 1
    self.mark(f"retire.{group}", edge)
    if pc in self.widen:
      self.mark("widen_retire", edge)

  def accept(self, lane: _Row, edge: int) -> _Parent:
    seq = lane["op_seq"]
    if seq != self.issued or seq >= len(self.ops):
      fail(f"ctx{self.ctx} edge {edge}: unexpected issue seq {seq}, expected {self.issued}")
    op = self.ops[seq]
    if op.pc != lane["pc"] or op.word != lane["inst"] or edge >= op.retire:
      fail(f"ctx{self.ctx} seq {seq}: C041 PC, instruction or issue time disagrees with retirement")
    self.issued += 1
    op.issue = edge
    self.mark(f"issue.{op.group}", edge)
    if op.pc in self.widen:
      self.mark("widen_issue", edge)
    return op

  def counters(self, sample: _Row, edge: int) -> int:
    # Scheduler.waitReason is combinational, stallRegs and RetirementBuffer.nRetired
    # are registered. The counters wrap at 16 bits, unlike the accumulated edge counts.
    for name in _STALLS:
      if sample[f"stall_{name}"] != self.stalls[name] & 0xFFFF:
        fail(f"ctx{self.ctx} edge {edge}: wait_reason disagrees with stall_{name}")
    if reason := sample["wait_reason"]:
      self.stalls[_STALLS[reason - 1]] += 1
    before = self.retired
    while self.retired < len(self.ops) and self.ops[self.retired].retire == edge - 1:
      self.retired += 1
    if sample["n_retired"] != self.retired - before:
      fail(f"ctx{self.ctx} edge {edge}: C041 registered retirement count mismatch")
    return self.retired - before

  def report(self, last: int) -> _Row:
    if not self.ops or self.issued != len(self.ops) or self.retired != self.issued:
      fail(f"ctx{self.ctx}: incomplete dispatch/retirement join")
    for seq, op in enumerate(self.ops):
      if (op.form in _VECTOR or op.form in FALU_FORM_TYPE) and not op.complete:
        fail(f"ctx{self.ctx} seq {seq}: missing final DP uop")
      if op.form in _VECTOR:
        expected = op.active.bit_count() * _VECTOR[op.form]
      elif op.form in _SCALAR:
        expected = _SCALAR[op.form]
      elif op.form in FALU_FORM_TYPE:
        expected = op.active.bit_count()
      else:
        continue
      if op.served != expected:
        fail(f"ctx{self.ctx} seq {seq}: {op.form} served {op.served}, expected {expected}")
    if not self.elements:
      fail(f"ctx{self.ctx}: no effective FALU work")
    return {
      "generation": self.gen,
      "text_base": self.base,
      "text_sha256": hashlib.sha256(self.text).hexdigest(),
      "instructions": self.issued,
      "pc_counts": {k: {str(pc): n for pc, n in v.items()} for k, v in self.pcs.items()},
      "scheduler_wait_edges": dict(self.stalls),
      "physical_edges_nonadditive": dict(self.edges),
      "counts": dict(self.counts),
      "latency_sums_by_instruction": {k: dict(v) for k, v in self.latency.items()},
      "witness": self.witness,
      "falu_effective_elements": self.elements,
      "elements_per_accepted_uop": self.elements / self.counts["falu_issues"],
      "elements_per_issue_edge": self.elements / self.edges["falu_issue"],
      "elements_per_observation_edge": self.elements / last,
    }


def _issue_step(owners: dict[int, _Owner], dense: _Row, sparse: dict[str, list[_Row]], row: _Row) -> None:
  edge = row["edge"]
  ctx = uint(dense, "issue_ctx", 1)
  lanes, raw = events(dense, "lanes"), dense["counters"]
  if not isinstance(raw, dict) or len(lanes) != 4 or len(samples := events(raw, "ctx")) != 2:
    _invalid(f"invalid C041 C2 geometry at {edge}")
  if raw.keys() != _COUNTER_KEYS:
    _invalid(f"invalid C041 counter fields at {edge}")
  for key, bits in _GLOBAL.items():
    uint(raw, key, bits)
  retired = []
  for c, sample in enumerate(samples):
    _fields(sample, _COUNTERS)
    if c not in owners:
      if sample["n_retired"]:
        fail(f"unadmitted ctx{c} retired at {edge}")
    elif count := owners[c].counters(sample, edge):
      retired.append({"ctx": c, "retire_lanes": count})
  if retired != sparse.get("retire_edge", []):
    fail(f"C041 sparse retirement mismatch at {edge}")
  first = []
  withheld = False
  for i, lane in enumerate(lanes):
    _fields(lane, _LANE)
    if lane["lane"] != i or lane["ready"] > lane["valid"]:
      _invalid(f"bad issue lane {i} at {edge}")
    lsu = row["lsu_valid"] >> i & 1
    fire = lsu & (row["lsu_ready"] >> i)
    accepted = lane["valid"] and lane["ready"]
    if accepted:
      if withheld or ctx not in owners:
        fail(f"nonprefix or unadmitted C041 acceptance at {edge}")
      op = owners[ctx].accept(lane, edge)
      if not lane["op_seq"]:
        first.append({"ctx": ctx, "pc": op.pc, "inst": op.word})
      if fire != (op.addr is not None):
        fail(f"C041/LSU accepted opcode mismatch ctx{ctx} at {edge}:{i}")
    elif fire:
      fail(f"LSU fire without C041 acceptance at {edge}:{i}")
    elif lsu:
      if ctx not in owners or not lane["valid"] or _form(lane["inst"]) not in _MEMORY_FORMS:
        fail(f"LSU offer without memory lane at {edge}:{i}")
      owners[ctx].mark("lsu_dispatch_blocked", edge)
    withheld |= bool(lane["valid"] and not accepted)
  if first != sparse.get("first_issue", []):
    fail(f"C041 first_issue mismatch at {edge}")
  completed = [
    {"ctx_slot": r["ctx"], "ctx_generation": r["gen"], "op_seq": r["seq"], "subop_id": r["sub"]}
    for r in row["response"]
    if r["write"] and r["ready"]
  ]
  for name in ("store_completion_source", "store_completion_delivered"):
    if completed != sparse.get(name, []):
      fail(f"C041 {name} differs from scalar transfer at {edge}")
  for store in sparse.get("rvv_frame_store", []):
    bus = row["bus"]
    if (
      not bus
      or not bus["write"]
      or tuple(store[k] for k in _STORE) != (bus["ctx"], bus["gen"], bus["seq"], bus["sub"])
      or store["pc"] != bus["pc"]
      or store["addr"] != bus["addr"]
      or not store["enables"]
    ):
      fail(f"orphan C041 Frame write at {edge}")
  for stream in ("scalar", "response"):
    for req in row[stream]:
      if not req["ready"]:
        op = _parent(owners, req["ctx"], req["seq"], req["pc"], edge)
        owners[req["ctx"]].mark(f"{stream}_held.{op.group}", edge)


def _parent(owners: dict[int, _Owner], ctx: int, seq: int, pc: int, edge: int) -> _Parent:
  if ctx not in owners or seq >= owners[ctx].issued:
    fail(f"no accepted parent ctx{ctx} seq {seq} at {edge}")
  op = owners[ctx].ops[seq]
  if op.pc != pc or not op.issue <= edge <= op.retire:
    fail(f"wrong parent PC or lifetime ctx{ctx} seq {seq} at {edge}")
  return op


def _gates(dp: _Row, service: _Row, prev: _Row | None) -> None:
  lane, edge = dp["lane"], service["edge"]
  g = service["g"] >> (3 * lane)
  hazard = dp["raw_rob"] or dp["raw_lane"] or dp["vr_limit"]
  # Non-FALU, non-LSU lanes are not captured. Do not invent their readiness.
  adjacent = prev is not None and lane == prev["lane"] + 1
  if (
    (not lane and dp["raw_lane"])
    or (lane != 2 and dp["vr_limit"])
    or (hazard and dp["offer"])
    or (not lane and dp["offer"] != (not hazard))
    or (prev and (dp["ctx"] != prev["ctx"] or dp["fire"] > prev["fire"]))
    or (prev and (dp["rs_ready"] > prev["rs_ready"] or dp["offer"] > prev["offer"]))
    or (prev and adjacent and dp["offer"] != (prev["offer"] and not hazard))
    or dp["rob_ready"] != g & 1
    or dp["fire"] != (dp["offer"] & dp["rob_ready"] & dp["rs_ready"])
  ):
    fail(f"DP hazard, prefix or fire mismatch at {edge}:{lane}")
  if dp["falu"]:
    local = g >> 1 & 1
    prefix = local and (not prev or prev["rs_ready"])
    if dp["rs_ready"] > local or ((not lane or adjacent) and dp["rs_ready"] != prefix):
      fail(f"FALU RS prefix disagrees with local g gate at {edge}:{lane}")


class _Dispatch:
  def __init__(self, owners: dict[int, _Owner], uops: list[_Row]) -> None:
    self.owners = owners
    self.events: dict[tuple[int, str, int], _Row] = {}
    for uop in uops:
      key = (uop["edge"], uop["event"], uop["unit"])
      if key in self.events:
        fail(f"duplicate FALU unit event {key}")
      self.events[key] = uop
    self.held: dict[tuple[int, int, int], int] = {}
    self.rs: deque[tuple[int, int, int, int, int]] = deque()
    self.live: dict[tuple[int, int], _Row] = {}
    self.returns: list[deque[_Row]] = [deque(), deque()]
    self.result_pending = [False, False]
    self.handshakes = _HandshakeLedger(3, 2)

  def step(self, row: _Row, svc: _Row) -> None:
    edge = row["edge"]
    self.handshakes.observe(svc["o"], svc["g"], svc["v"], svc["p"], svc["q"], svc["u"], svc["a"])
    # Registered FIFO: pop the old head(s) before appending this edge's dispatches.
    self._execute(svc)
    prev = None
    offers = pushes = 0
    seen = set()
    for dp in row["dp"]:
      _gates(dp, svc, prev)
      prev = dp
      tag, ctx, idx = dp["tag"], dp["ctx"], dp["idx"]
      seq = tag >> 13 & 0xFFFFFFFF
      op = _parent(self.owners, ctx, seq, dp["pc"], edge)
      owner = self.owners[ctx]
      # NativeRobIdentity.pack: generation:16, seq:32, slot generation:8, slot:4, ctx:1.
      # Cold no-flush: each completed rotation of the 16 scalar slots increments generation.
      if tag != (owner.gen << 45 | seq << 13 | (seq & 4095) << 1 | ctx):
        fail(f"DP native tag mismatch ctx{ctx} seq {seq} at {edge}")
      falu = dp["falu"]
      if not (op.form in FALU_FORM_TYPE if falu else op.form in _VECTOR):
        fail(f"DP execution class disagrees with {op.form} at {edge}")
      key = ctx, seq, idx
      if key in seen or op.complete or idx < op.dispatched or self.held.get(key, dp["last"]) != dp["last"]:
        fail(f"duplicate or changed DP uop {key} at {edge}")
      seen.add(key)
      group = "falu" if falu else "lsu"
      owner.counts[f"{group}_lane_samples"] += 1
      for name, condition in (
        ("exposed", True),
        ("raw_rob", dp["raw_rob"]),
        ("raw_lane", dp["raw_lane"]),
        ("vr_limit", dp["vr_limit"]),
        ("prefix_only", not (dp["offer"] or dp["raw_rob"] or dp["raw_lane"] or dp["vr_limit"])),
        ("offered", dp["offer"]),
        ("rob_wait", dp["offer"] and not dp["rob_ready"]),
        ("rs_prefix_wait", dp["offer"] and not dp["rs_ready"]),
        ("blocked", not dp["fire"]),
        ("fire", dp["fire"]),
      ):
        if condition:
          metric = f"dp.{group}.{name}"
          owner.mark(metric, edge)
          if metric not in owner.witness:
            owner.witness[metric] = {"edge": edge, "seq": seq, **dp}
      if falu:
        offers |= dp["offer"] << dp["lane"]
        pushes |= dp["fire"] << (3 * dp["lane"] + 2)
      if not dp["fire"]:
        self.held[key] = dp["last"]
        continue
      self.held.pop(key, None)
      if idx != op.dispatched:
        fail(f"missing DP uop before {key} at {edge}")
      op.dispatched += 1
      op.complete = bool(dp["last"])
      owner.counts[f"{group}_dp_fires"] += 1
      if falu:
        self.rs.append((ctx, seq, idx, dp["last"], edge))
    if offers != svc["o"] or pushes != svc["g"] & 0b100_100_100:
      fail(f"DP FALU offer/push differs from v1 o/g at {edge}")

  def _execute(self, svc: _Row) -> None:
    edge = svc["edge"]
    if svc["v"] != (1 << min(2, len(self.rs))) - 1 or svc["e"] != (len(self.rs) <= 1):
      fail(f"FALU RS occupancy disagrees with DP fires at {edge}")
    # rvv_backend_falu gives head priority on unit 0, then tries the opposite routing.
    head_unit = 0 if svc["t"][0] & svc["r"][0] else 1
    for lane in range(2):
      unit = head_unit ^ lane
      pop = svc["p"] >> lane & 1
      if pop != (svc["q"] >> unit & 1) or (lane and pop and not svc["p"] & 1):
        fail(f"FALU RS pop/issue steering mismatch at {edge}")
      if not pop:
        continue
      ctx, seq, idx, last, fire = self.rs.popleft()
      owner = self.owners[ctx]
      op = owner.ops[seq]
      u = self.events.pop((edge, "issue", unit), None)
      kind = FALU_FORM_TYPE[op.form]
      if (
        not u
        or (u["ctx_slot"], u["ctx_generation"], u["op_seq"], u["uop_idx"], u["last_uop"])
        != (ctx, owner.gen, seq, idx, last)
        or u["uop_type"] != kind
        or svc["t"][lane] != kind
        or not svc["r"][unit] & kind
        or (ctx, u["rob_entry"]) in self.live
      ):
        fail(f"FALU issue owner, type or ROB mismatch at {edge}:{unit}")
      # The 128-bit FALU consumes four FP32 inputs. Narrowing writes alternating
      # low/high halves of a physical BF16 register; cardinality alone is insufficient.
      sew = 1 if kind == FALU_CVT else 2
      lanes = op.active >> (4 * idx) & 15
      elems = lanes.bit_count()
      shift = (4 * idx << sew) % 16
      mask = _lane_bytes(lanes, 1 << sew) << shift
      if u["sew"] != sew or u["active_byte_mask"] != mask:
        fail(f"FALU active bytes or SEW mismatch ctx{ctx} seq {seq} idx {idx}")
      self.live[ctx, u["rob_entry"]] = u
      owner.latency[op.form]["dp_to_issue"] += edge - fire
      owner.mark("falu_issue", edge)
      owner.counts["falu_issues"] += 1
      owner.counts[f"elements.{op.form}"] += elems
      op.served += elems
      owner.elements += elems
    for unit, fifo in enumerate(self.returns):
      # A blocked result has no sparse identity until the actual transfer. Validate
      # the unit, but don't infer an owner from another unit or a nearby issue.
      result = svc["u"] >> (2 * unit) & 3
      if self.result_pending[unit] and not result & 1:
        fail(f"FALU result withdrawn at {edge}:{unit}")
      self.result_pending[unit] = result == 1
      if result == 1 and self.handshakes.unit_issues[unit] <= self.handshakes.unit_transfers[unit]:
        fail(f"blocked FALU return without work at {edge}:{unit}")
      if result == 3:
        ret = self.events.pop((edge, "return", unit), None)
        if not ret:
          fail(f"missing FALU return at {edge}:{unit}")
        ctx, seq = ret["ctx_slot"], ret["op_seq"]
        issue = self.live.pop((ctx, ret["rob_entry"]), None)
        if (
          not issue
          or issue["edge"] >= edge
          or any(issue[k] != ret[k] for k in ret if k not in ("edge", "event"))
        ):
          fail(f"unmatched FALU return at {edge}:{unit}")
        owner = self.owners[ctx]
        op = owner.ops[seq]
        owner.mark("falu_return", edge)
        owner.latency[op.form]["issue_to_return"] += edge - issue["edge"]
        fifo.append(ret)
        if op.form not in owner.witness:
          owner.witness[op.form] = {"pc": op.pc, "return_edge": edge, "retire_edge": op.retire, **issue}
      if svc["a"] >> unit & 1:
        if not fifo:
          fail(f"FALU grant without transfer at {edge}:{unit}")
        ret = fifo.popleft()
        owner = self.owners[ret["ctx_slot"]]
        op = owner.ops[ret["op_seq"]]
        if edge > op.retire:
          fail(f"FALU grant after retirement at {edge}:{unit}")
        owner.mark("falu_grant", edge)
        owner.latency[op.form]["return_to_grant"] += edge - ret["edge"]

  def finish(self) -> _Row:
    if self.held or self.rs or self.live or self.events or any(self.returns) or any(self.result_pending):
      fail("undrained DP, FALU issue/return or unmatched sparse uop")
    return self.handshakes.as_dict()


def _memory(owners: dict[int, _Owner], result: _Row, stores: dict[int, _Row]) -> None:
  for vector, rows in ((True, result["vectors"]), (False, result["scalars"])):
    for r in rows:
      ctx, seq = r["ctx"], r["seq"]
      op = _parent(owners, ctx, seq, r["pc"], r["launch_edge"])
      owner = owners[ctx]
      end = r["ready_edge"] if vector else r["reply_edge"]
      # Under G the Core takes its read data one edge after ready. That edge, not only the
      # bridge completion, must still precede the parent's retirement.
      if (
        op.addr is None
        or vector != (op.form in _VECTOR)
        or r["write"] != (op.form in ("sw", "sh", "vse16.v", "vse16.v.masked"))
        or r["gen"] != owner.gen
        or r["sub"] != 0
        or end > op.retire
        or (vector and not r["write"] and r.get("read_data_edge", end) > op.retire)
      ):
        fail(f"memory owner, opcode or retirement mismatch ctx{ctx} seq {seq}")
      r["issue_edge"] = op.issue
      totals = owner.latency[op.group]
      totals["requests"] += 1
      totals["launch_to_reply"] += r["reply_edge"] - r["launch_edge"]
      if vector:
        n = _vector_bytes(op, op.addr, r)
        if r["write"]:
          enabled = 0
          for edge in range(r["launch_edge"], r["reply_edge"] + 1):
            store = stores.pop(edge, None)
            if store:
              if store["bank"] not in r["banks"] or enabled & store["enables"]:
                fail(f"C041 duplicate or wrong bank store at {edge}")
              enabled |= store["enables"]
          if enabled != r["mask"]:
            fail(f"C041 store enables disagree with DBus ctx{ctx} seq {seq}")
        if op.issue > r["offer_edge"]:
          fail(f"vector DBus offered before acceptance ctx{ctx} seq {seq}")
        if not op.served:
          totals["issue_to_first_offer"] += r["offer_edge"] - op.issue
        totals["offer_to_launch"] += r["launch_edge"] - r["offer_edge"]
        totals["bank_accepts"] += len(r["bank_edges"])
        totals["bank_conflict_edges"] += len(r["bank_conflict_edges"])
        totals["injected_edges"] += len(r["hold_edges"])
        totals["reply_to_ready"] += r["ready_edge"] - r["reply_edge"]
        totals["launch_to_first_bank"] += r["bank_edges"][0] - r["launch_edge"]
        totals["last_bank_to_reply_excluding_hold"] += (
          r["reply_edge"] - r["bank_edges"][-1] - len(r["hold_edges"])
        )
        owner.counts["vector_elements"] += n // _VECTOR[op.form]
      else:
        n = r["bytes"]
        if op.served or n != _SCALAR[op.form] or r["addr"] != op.addr:
          fail(f"scalar LSU address, size or duplicate ctx{ctx} seq {seq}")
        totals["issue_to_launch"] += r["launch_edge"] - op.issue
      op.served += n
      totals["bytes"] += n
  if stores:
    fail(f"unmatched C041 physical write at {next(iter(stores))}")


def _cross_owner(vectors: list[_Row]) -> _Row:
  """Intersect accepted-but-not-yet-offered rows with the peer's occupied bridge.

  Each pair is counted once, using eventual accepted bank IDs. No claim is made that
  the waiting instruction could already have launched or that both reached a bank.
  """
  result: _Row = {"same_bank": 0, "different_bank": 0, "witness": {}}
  for ctx in range(2):
    peer = [v for v in vectors if v["ctx"] != ctx]
    start = 0
    for q in vectors:
      if q["ctx"] != ctx:
        continue
      while start < len(peer) and peer[start]["ready_edge"] < q["issue_edge"]:
        start += 1
      i = start
      while i < len(peer) and peer[i]["offer_edge"] < q["offer_edge"]:
        busy = peer[i]
        i += 1
        cause = "different_bank" if set(q["banks"]).isdisjoint(busy["banks"]) else "same_bank"
        result[cause] += 1
        lo = max(q["issue_edge"], busy["offer_edge"])
        hi = min(q["offer_edge"] - 1, busy["ready_edge"])
        if cause not in result["witness"] or busy["hold_edges"]:
          result["witness"][cause] = {
            "queued": [ctx, q["seq"], q["offer_edge"], q["banks"]],
            "occupied": [busy["ctx"], busy["seq"], busy["offer_edge"], busy["banks"]],
            "intersection": [lo, hi],
          }
  return result


def join_supply(
  passive: Path,
  run: str,
  programs: dict[int, tuple[int, bytes]],
  expected: dict[int, int] | None,
  *,
  trial: str = "R",
) -> _Row:
  # The caller's authenticated invocation selects the supply grammar. R and H share the
  # original v1 rows; nothing is inferred from a captured header or from an observed timing.
  if trial not in ("R", "H", "G"):
    raise CaptureError("input_error", "invalid supply trial")
  window = _load_json_strict(passive / "window.json")
  status = window.get("status")
  if (
    window.get("closed") is not True
    or window.get("incomplete", True) is not None
    or uint(window, "first_edge") != 1
    or not isinstance(status, dict)
    or status.keys() != {"0"}
    or not isinstance(status["0"], dict)
  ):
    _invalid("missing closed oneTile supply window")
  tile = status["0"]
  last = uint(tile, "posedge_count", 32)
  if not last or uint(tile, "tick_count") != last:
    _invalid("invalid supply observation span")
  if not uint(tile, "setup_total") or tile["setup_total"] != uint(tile, "setup_committed"):
    _invalid("supply window does not cover all setup commits")
  for name in (
    "accepted_but_unreturned_credit",
    "fatal_code",
    "message_seq_gap_seen",
    "proto_err",
    "staged_pending",
  ):
    if uint(tile, name):
      fail(f"unclean oneTile supply window: {name}")
  gens = {}
  for admission in events(window, "admissions"):
    tile_id, ctx, gen, *_ = owner_key(admission.get("owner"))
    if tile_id or ctx > 1 or gen >= 1 << 16 or ctx in gens:
      fail("duplicate or invalid oneTile supply admission")
    gens[ctx] = gen
  if (
    not gens or gens.keys() != programs.keys() or (expected is not None and expected.keys() != gens.keys())
  ):
    raise CaptureError("input_error", "admission, linked programs or expected FALU owners disagree")
  owners = {c: _Owner(c, gen, *programs[c]) for c, gen in gens.items()}
  for edge, r in iter_retirements_raw(passive / "retirements.jsonl", first_edge=1, last_edge=last):
    if r["ctx_slot"] not in owners:
      fail(f"unadmitted retirement at {edge}")
    owners[r["ctx_slot"]].retire(edge, r)
  if sum(len(o.ops) for o in owners.values()) != uint(tile, "retire_records"):
    _invalid("retirement count differs from window")
  probe = passive / "probe"
  service = _iter_service(probe / "rvv_service.jsonl")
  header = next(service)
  if (header["tile"], header["dp_lanes"], header["rs_lanes"]) != (0, 3, 2):
    raise CaptureError("input_error", "wrong original oneTile service geometry")
  meta, uops = _read_falu_uop_stream(
    probe / "rvv_falu_uop.jsonl", expected_rs_lanes=2, expected_last_edge=last
  )
  if meta["vlenb"] != 16:
    raise CaptureError("input_error", "unsupported FALU VLENB")
  dp = _Dispatch(owners, uops)
  ledger = SupplyLedger(gens, trial=trial)
  issues = _issues(probe / "issue_raw.jsonl", last)
  stores: dict[int, _Row] = {}
  for row in iter_supply(probe / "rvv_supply.jsonl", run=run, last_edge=last, trial=trial):
    edge = row["edge"]
    svc = next(service, None)
    if not svc or svc["edge"] != edge:
      _invalid(f"missing aligned v1 service edge {edge}")
    dense, sparse = next(issues)
    _issue_step(owners, dense, sparse, row)
    if writes := sparse.get("rvv_frame_store"):
      if len(writes) != 1:
        fail(f"more than one physical vector store at {edge}")
      stores[edge] = writes[0]
    dp.step(row, svc)
    ledger.step(row)
  if next(issues, None) is not None or next(service, None) is not None:
    _invalid("service or issue stream exceeds observation window")
  handshakes = dp.finish()
  result = ledger.finish()
  _memory(owners, result, stores)
  by_owner = {str(c): o.report(last) for c, o in owners.items()}
  if expected is not None:
    for ctx, n in expected.items():
      if type(n) is not int or owners[ctx].elements != n:
        fail(f"ctx{ctx}: effective FALU elements {owners[ctx].elements} != {n}")
  paths = (
    "window.json",
    "retirements.jsonl",
    "probe/issue_raw.jsonl",
    "probe/rvv_supply.jsonl",
    "probe/rvv_service.jsonl",
    "probe/rvv_falu_uop.jsonl",
  )
  return {
    "schema": "cn_rvv_supply_facts/v1",
    "run": run,
    "perf_verdict": "facts_only",
    "threshold_evaluated": False,
    "observation_edges": last,
    "sha256": {name: _sha(passive / name) for name in paths},
    "service": handshakes,
    "bridge": result["summary"],
    "vectors": result["vectors"],
    "scalars": result["scalars"],
    "by_owner": by_owner,
    "cross_owner": _cross_owner(result["vectors"]),
  }
