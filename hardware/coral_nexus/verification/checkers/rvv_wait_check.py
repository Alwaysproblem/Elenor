"""T043-F/H/I: reconcile both pre-arbitration heads with C041 on the same DUT edges.

Only the sampled Scheduler mask attributes an engine wait. An offered suffix
may be withheld, and a pre-arbitration head can disappear on a redirect. Only
accepted lanes acquire an architectural identity and a retirement obligation.
"""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from collections.abc import Iterator
from dataclasses import dataclass, field
from functools import lru_cache
from itertools import combinations, pairwise
from pathlib import Path
from typing import Any, BinaryIO

from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError, events, fail, uint
from hardware.coral_nexus.verification.checkers.rvv_at06_check import iter_retirements_raw
from hardware.coral_nexus.verification.checkers.rvv_service_check import _invalid, _read_line
from hardware.coral_nexus.verification.checkers.rvv_supply_join import (
  _COUNTER_KEYS,
  _COUNTERS,
  _GLOBAL,
  _LANE,
  _MEMORY_FORMS,
  _STALLS,
  _fields,
  _issues,
)
from hardware.coral_nexus.verification.checkers.rvv_trial import LSU_MODES, WAIT_V2, check_trial
from pipeline_validator.package.cu_progress import _form

_Row = dict[str, Any]
_RUN = re.compile(r"[0-9a-f]{32}")
_REASONS = ("none", *_STALLS)
_STALL_KEYS = tuple(f"stall_{name}" for name in _STALLS)
_HEAD = {
  **dict.fromkeys("valid advance rvv cfg parked pending lsu_ready trap flags".split(), 1),
  "pc": 32,
  "inst": 32,
  "gen": 16,
  "seq": 32,
  "gate": 8,
  "wait": 3,
  "lsu_space": 3,
  "rvv_space": 4,
}
# H and HG rows add the ordered issue exception granted to this Context's head.
_H_HEAD = _HEAD | {"release": 1, "bypass": 1}
# J and JG rows add the lanes this Context's packet accepted on LSU relief.
_J_HEAD = _HEAD | {"lsu_bypass": 4}
_HEADER = {"schema", "run", "tile", "contexts", "instances"}
_GATES = ("lsu", "mlu", "dvu", "flt", "rvv", "fence", "ordered", "helper")
_CONFIG = {"vsetivli", "msettn", "msetmtype"}
# Positive list of sealed OP-V vector destinations. In particular, a "v"
# prefix also includes memory, configuration and tile operations.
_ARITHMETIC = {
  "vfadd.vv",
  "vfsub.vv",
  "vfmul.vv",
  "vfmacc.vv",
  "vfdiv.vv",
  "vfmax.vv",
  "vzext.vf2",
  "vsll.vi",
  "vfncvtbf16.f.f.w",
  "vfncvtbf16.f.f.w.masked",
}
_OWNER = dict.fromkeys(
  (
    "tile_id ctx_slot ctx_generation launch_generation root_launch_generation "
    "dispatch_ordinal task_id context_handle"
  ).split(),
  64,
)
_LAUNCH = {
  "edge",
  "event",
  "ctx",
  "ctx_generation",
  "owner",
  "pc",
  "a0_valid",
  "a0",
  "window_base",
  "window_bytes",
  "stripe",
  "reserved",
  "arena_generation",
  "place_valid",
  "first_owner_op_seq",
  "window_cpu_base",
  "window_valid",
}


def _trailer(stream: BinaryIO, row: _Row | None, records: int, name: str) -> None:
  if (
    not row
    or row.keys() != {"event", "records", "complete"}
    or row["event"] != "end"
    or row["complete"] is not True
    or uint(row, "records") != records
    or stream.read(1)
  ):
    _invalid(f"incomplete {name} trailer or trailing bytes")


def _waits(path: Path, run: str, last: int, trial: str) -> Iterator[list[dict]]:
  # R and G carry the original v1 heads. H and HG add release and bypass, J and JG
  # the per-lane LSU relief, each only under its own labelled header.
  v2, lsu = trial in WAIT_V2, trial in LSU_MODES
  schema, keys, widths = (
    ("cn_probe_rvv_wait/v3", _HEADER | {"trial"}, _J_HEAD)
    if lsu
    else ("cn_probe_rvv_wait/v2", _HEADER | {"trial"}, _H_HEAD)
    if v2
    else ("cn_probe_rvv_wait/v1", _HEADER, _HEAD)
  )
  try:
    with path.open("rb") as stream:
      header = _read_line(stream)
      if (
        not header
        or header.keys() != keys
        or header["schema"] != schema
        or ((v2 or lsu) and header["trial"] != trial)
        or not isinstance(header["run"], str)
        or not _RUN.fullmatch(header["run"])
        or uint(header, "tile") != 0
        or uint(header, "contexts") != 2
        or uint(header, "instances") != 3
      ):
        _invalid("wrong wait header or C2 N3 geometry")
      if header["run"] != run:
        raise CaptureError("input_error", "wait run ID mismatch")
      for edge in range(1, last + 1):
        row = _read_line(stream)
        if not row or row.keys() != {"edge", "ctx"} or uint(row, "edge") != edge:
          _invalid(f"missing or non-dense wait edge {edge}")
        heads = events(row, "ctx")
        if len(heads) != 2:
          _invalid(f"expected both wait heads at edge {edge}")
        for head in heads:
          _fields(head, widths)
        yield heads
      _trailer(stream, _read_line(stream), last, "wait")
  except OSError as exc:
    raise CaptureError("INCOMPLETE", f"cannot read wait stream: {exc}") from exc


@lru_cache(maxsize=1024)
def _label(word: int) -> str:
  return _form(word, multi=True) or "unknown"


@lru_cache(maxsize=1024)
def _causes(gate: int, cfg: int, parked: int) -> tuple[str, ...]:
  names = []
  for bit, name in enumerate(_GATES):
    if not gate & (1 << bit):
      continue
    if name == "ordered":
      if cfg:
        names.append("ordered.cfg")
      if parked:
        names.append("ordered.parked")
    else:
      names.append(name)
  return tuple(names)


class _Stats:
  def __init__(self) -> None:
    self.reasons = dict.fromkeys(_REASONS, 0)
    self.by_reason: dict[str, Counter[str]] = defaultdict(Counter)
    self.by_form: dict[str, Counter[str]] = defaultdict(Counter)
    self.engine_forms: dict[str, Counter[str]] = defaultdict(Counter)
    self.causes: Counter[str] = Counter()
    self.pairs: Counter[str] = Counter()
    self.raw: Counter[str] = Counter()
    self.peak: Counter[str] = Counter()
    self.streak: dict[str, tuple[int, int]] = {}
    self.issued = self.offered = self.instructions = 0
    self.release_edges = self.bypass_edges = 0
    self.bypass_by_form: Counter[str] = Counter()
    self.bypass_witness: _Row | None = None
    self.relief_edges = 0
    self.relief_by_form: Counter[str] = Counter()

  def _mark(self, key: str, edge: int) -> None:
    last, length = self.streak.get(key, (0, 0))
    length = length + 1 if last == edge - 1 else 1
    self.streak[key] = edge, length
    if length > self.peak[key]:
      self.peak[key] = length

  def add(self, edge: int, h: dict, offered: bool, accepted: int, config_seq: int | None = None) -> None:
    reason = _REASONS[h["wait"]]
    causes = _causes(h["gate"], h["cfg"], h["parked"])
    combo = "+".join(causes) or "none"
    form = _label(h["inst"]) if h["valid"] else "no_head"
    self.reasons[reason] += 1
    self.by_reason[reason][combo] += 1
    self.by_form[form][reason] += 1
    self._mark(reason, edge)
    self.offered += offered
    self.issued += bool(accepted)
    self.instructions += accepted
    if config_seq is not None:
      self.release_edges += 1
      self.bypass_edges += h["bypass"]
      if h["bypass"] and accepted:
        self.bypass_by_form[form] += 1
        if self.bypass_witness is None:
          self.bypass_witness = {
            "config_seq": config_seq,
            "issue_edge": edge,
            "ctx_generation": h["gen"],
            "head_seq": h["seq"],
            "head_pc": h["pc"],
          }
    if h.get("lsu_bypass"):
      self.relief_edges += 1
    for name in ("valid", "rvv", "cfg", "parked", "pending", "flags", "trap"):
      self.raw[name] += h[name]
    if h["pending"] and not h["gate"] & 64:
      self.raw["pending_without_ordered_gate"] += 1
    if reason != "engine_queue":
      return
    self.engine_forms[form][combo] += 1
    self._mark(f"combination:{combo}", edge)
    for cause in causes:
      self.causes[cause] += 1
      self._mark(f"cause:{cause}", edge)
    for a, b in combinations(causes, 2):
      self.pairs[f"{a}+{b}"] += 1

  def report(self, edges: int, trial: str) -> _Row:
    engine = self.by_reason["engine_queue"]
    if sum(self.reasons.values()) != edges or sum(engine.values()) != self.reasons["engine_queue"]:
      fail("wait partitions did not close over the owner window")
    result: _Row = {
      "edges": edges,
      "offered_edges": self.offered,
      "issue_edges": self.issued,
      "accepted_instructions": self.instructions,
      "reasons": self.reasons,
      "engine_combinations": dict(engine),
      "engine_causes_nonadditive": dict(self.causes),
      "engine_pairs_nonadditive": dict(self.pairs),
      "raw_edges_nonadditive": dict(self.raw),
      "combinations_by_reason": {k: dict(v) for k, v in self.by_reason.items()},
      "reasons_by_form": {k: dict(v) for k, v in self.by_form.items()},
      "engine_combinations_by_form": {k: dict(v) for k, v in self.engine_forms.items()},
      "longest_runs": dict(self.peak),
    }
    if trial in WAIT_V2:
      result.update(
        release_edges=self.release_edges,
        bypass_edges=self.bypass_edges,
        bypass_issue_edges=sum(self.bypass_by_form.values()),
        bypass_by_form=dict(self.bypass_by_form),
        bypass_witness=self.bypass_witness,
      )
    if trial in LSU_MODES:
      result.update(
        lsu_bypass_edges=self.relief_edges,
        lsu_bypass_instructions=sum(self.relief_by_form.values()),
        lsu_bypass_by_form=dict(self.relief_by_form),
      )
    return result


@dataclass(slots=True)
class _Op:
  pc: int
  word: int
  retire: int
  delta: int
  form: str
  stored: bool = False


@dataclass(slots=True)
class _Wave:
  ctx: int
  gen: int
  ordinal: int
  prime: bool
  start: int
  end: int
  launch: int = 0
  entry: int = 0
  drain: int = 0
  flags: int = -1
  retired_flags: int = 0
  ops: list[_Op] = field(default_factory=list)
  text: dict[int, int] = field(default_factory=dict)
  advances: list[int] = field(default_factory=list)
  stats: _Stats = field(default_factory=_Stats)

  def report(self, trial: str) -> _Row:
    return {
      "ctx_generation": self.gen,
      "admission_edge": self.start,
      "final_l2_ack_edge": self.end,
      "advance_edges": self.advances,
      "launch_edge": self.launch,
      "drain_edge": self.drain,
      "fflags": self.flags,
      **self.stats.report(self.end - self.start + 1, trial),
    }


def _roster(workload: dict, last: int) -> dict[tuple[int, int], _Wave]:
  waves: dict[tuple[int, int], _Wave] = {}
  priming: set[int] = set()
  measured: set[int] = set()
  for ordinal, row in enumerate(events(workload, "wave_windows")):
    ctx, gen = uint(row, "ctx_slot", 1), uint(row, "ctx_generation", 16)
    start, end = uint(row, "admission_edge"), uint(row, "final_l2_ack_edge")
    prime = row.get("warmup")
    group = priming if prime else measured
    if (
      type(prime) is not bool
      or (ctx, gen) in waves
      or ctx in group
      or not 1 <= start <= end <= last
      or uint(row, "edges") != end - start + 1
    ):
      raise CaptureError("input_error", "invalid or duplicate wait window")
    group.add(ctx)
    waves[ctx, gen] = _Wave(ctx, gen, ordinal, prime, start, end)
  # Priming is per program slot. The 4K dual case shares one installation:
  # ctx0 advances after the prime while ctx1 starts at generation zero.
  if (
    not measured
    or not priming <= measured
    or workload.get("temperature") != ("warm" if priming else "cold")
  ):
    raise CaptureError("input_error", "wrong priming/measured owner roster")
  for row in events(workload, "architectural_flags"):
    wave = waves.get((uint(row, "ctx_slot", 1), uint(row, "ctx_generation", 16)))
    if wave is None or wave.flags != -1:
      raise CaptureError("input_error", "foreign or duplicate architectural flags")
    wave.flags = uint(row, "rvv", 5)
  if any(w.flags < 0 for w in waves.values()):
    _invalid("missing architectural flags")
  return waves


def _array(row: _Row, key: str, size: int) -> list[int]:
  items = row[key]
  if (
    not isinstance(items, list)
    or len(items) != size
    or any(type(i) is not int or not 0 <= i < 1 << 32 for i in items)
  ):
    _invalid(f"malformed C041 {key}")
  return items


def _launch(row: _Row, wave: _Wave) -> None:
  if row.keys() != _LAUNCH or not isinstance(row["owner"], dict):
    _invalid("malformed C041 launch")
  owner = row["owner"]
  _fields(owner, _OWNER)
  bases, sizes = _array(row, "window_base", 16), _array(row, "window_bytes", 16)
  if (
    wave.launch
    or not wave.start <= row["edge"] <= wave.end
    or owner
    != dict.fromkeys(_OWNER, 0)
    | {"ctx_slot": wave.ctx, "ctx_generation": wave.gen, "dispatch_ordinal": wave.ordinal}
    or uint(row, "first_owner_op_seq")
    or not uint(row, "a0_valid", 1)
    or not uint(row, "window_valid", 1)
    or not uint(row, "place_valid", 1)
    or uint(row, "a0", 32) != uint(row, "window_cpu_base", 32)
    or not uint(row, "stripe")
    or not uint(row, "arena_generation")
    or uint(row, "reserved") != sum(sizes)
    or any(base + size > 65536 for base, size in zip(bases, sizes, strict=True))
  ):
    fail(f"C041 launch identity or placement mismatch at {row['edge']}")
  wave.launch = row["edge"]
  wave.entry = uint(row, "pc", 32)


def _drain(stream: BinaryIO, wave: _Wave, launch: _Row) -> int:
  def companion(event: str) -> _Row:
    row = _read_line(stream)
    if not row or row.get("event") != event:
      _invalid(f"missing C041 {event} at drain {wave.drain}")
    if uint(row, "ctx", 1) != wave.ctx or uint(row, "edge") != wave.drain:
      fail(f"orphan C041 {event} at drain {wave.drain}")
    return row

  for event in ("rf", "fpr"):
    row = companion(event)
    if row.keys() != {"event", "ctx", "edge", "regs"}:
      _invalid(f"malformed C041 {event}")
    _array(row, "regs", 32)
  csr = companion("csr")
  if csr.keys() != {"edge", "event", "ctx", "fflags", "frm", "fcsr"}:
    _invalid("malformed C041 CSR")
  if uint(csr, "fflags", 5) != wave.flags or uint(csr, "frm", 3) or uint(csr, "fcsr", 8) != wave.flags:
    fail(f"C041 drain flags mismatch at {wave.drain}")
  for bank, size in enumerate(launch["window_bytes"]):
    base = launch["window_base"][bank]
    for offset in range(size):
      row = companion("frame_byte")
      if (
        row.keys() != {"event", "ctx", "edge", "bank", "byte", "data", "valid"}
        or uint(row, "bank", 4) != bank
        or uint(row, "byte", 16) != base + offset
      ):
        _invalid("malformed or missing C041 Frame byte")
      uint(row, "data", 8)
      uint(row, "valid", 1)
  return 3 + uint(launch, "reserved")


def _arch(path: Path, waves: dict[tuple[int, int], _Wave], last: int) -> None:
  # Stream only the lifecycle and CSR projection; do not materialize whole Frame dumps.
  try:
    with path.open("rb") as stream:
      header = _read_line(stream)
      if (
        not header
        or header.keys() != {"schema", "tile", "gpr0_const_zero", "frame_byte_origin"}
        or header["schema"] != "cn_probe_arch/v1"
        or uint(header, "tile")
        or header["gpr0_const_zero"] is not True
        or header["frame_byte_origin"] != "bank_addr"
      ):
        _invalid("wrong C041 arch header")
      count, prev = 1, 0
      pending: dict[tuple[int, int], _Row] = {}
      while (row := _read_line(stream)) is not None and row.get("event") != "end":
        count += 1
        edge, ctx, kind = uint(row, "edge"), uint(row, "ctx", 1), row.get("event")
        if not max(prev, 1) <= edge <= last:
          _invalid("out-of-order C041 architecture edge")
        prev = edge
        if kind in ("launch", "drain"):
          key = ctx, uint(row, "ctx_generation", 16)
          if key not in waves:
            fail(f"foreign C041 {kind} owner {key}")
          wave = waves[key]
          if kind == "launch":
            _launch(row, wave)
            pending[key] = row
          else:
            if row.keys() != {"edge", "event", "ctx", "ctx_generation"}:
              _invalid("malformed C041 drain")
            if not wave.launch:
              _invalid(f"missing C041 launch for {key}")
            if wave.drain or edge <= wave.end:
              fail(f"C041 drain outside launched lifetime for {key}")
            wave.drain = edge
            count += _drain(stream, wave, pending.pop(key))
        else:
          _invalid("unknown or incomplete C041 arch event")
      _trailer(stream, row, count + 1, "C041 arch")
      if pending or any(not w.drain for w in waves.values()):
        _invalid("missing C041 launch or drain")
  except OSError as exc:
    raise CaptureError("INCOMPLETE", f"cannot read C041 arch: {exc}") from exc


def _retirements(path: Path, waves: dict[tuple[int, int], _Wave], last: int) -> None:
  for edge, row in iter_retirements_raw(path, first_edge=1, last_edge=last):
    wave = waves.get((row["ctx_slot"], row["ctx_generation"]))
    pc, word = row["pc"], row["instruction"]
    delta = uint(row, "fflags", 5)
    if (
      wave is None
      or not wave.launch < edge < wave.drain
      or row["op_seq"] != len(wave.ops)
      or row["subop_id"]
      or row["trap"]
      or row["replace_fflags"]
      or row["replace_vxsat"]
      or row["commits_frm"]
      or row["vxsat"]
      or uint(row, "flags_valid", 1) != bool(delta)
      or pc % 4
      or wave.text.setdefault(pc, word) != word
    ):
      fail(f"retirement owner, PC, sequence or flags mismatch at {edge}")
    wave.retired_flags |= delta
    wave.ops.append(_Op(pc, word, edge, delta, _label(word)))
  for wave in waves.values():
    if not wave.ops:
      _invalid("missing owner retirements")
    if wave.ops[0].pc != wave.entry or wave.flags != wave.retired_flags:
      fail("C041 launch PC or architectural flags disagree with retirement")


def _gates(h: dict, sample: dict, edge: int, ctx: int, wait_v2: bool) -> None:
  gate, reason = h["gate"], h["wait"]
  bypass = False
  if wait_v2:
    if h["release"] and (not h["cfg"] or h["parked"] or h["advance"]):
      fail(f"unsafe config release at {edge} ctx{ctx}")
    # Release belongs to the owner, even without a head or arbitration win.
    # Bypass belongs only to this decoded head, not to an entire prefix.
    bypass = bool(h["release"] and h["valid"] and _label(h["inst"]) in _ARITHMETIC)
    if h["bypass"] != bypass or (bypass and not h["rvv"]):
      fail(f"ordered bypass disagrees with permission or head at {edge} ctx{ctx}")
  if (
    h["pending"] != (h["cfg"] | h["parked"])
    or bool(gate & 64) != bool(h["rvv"] and h["pending"] and not bypass)
    or bool(gate & 16) != bool(h["rvv"] and not h["rvv_space"])
    or (gate & 1 and h["lsu_ready"] and h["lsu_space"])
    or (not h["valid"] and (h["rvv"] or gate & 127))
    # MLU, DVU, scalar float, fence and held carriers are distinct head classes.
    or (gate & 0b10101110 and (h["rvv"] or gate.bit_count() != 1))
    or h["trap"]
  ):
    fail(f"inconsistent scheduler gates at {edge} ctx{ctx}")
  if (
    reason != sample["wait_reason"]
    or (reason == 3 and h["valid"])
    or (reason >= 4 and not h["valid"])
    or (reason == 7 and (not gate or not sample["rob_space"]))
  ):
    fail(f"inconsistent wait_reason at {edge} ctx{ctx}")


class _Slot:
  """C041 at P1 observes old registers, including on the advance and retirement edges."""

  def __init__(self, ctx: int, roster: list[_Wave], trial: str) -> None:
    self.wait_v2 = trial in WAIT_V2
    self.lsu = trial in LSU_MODES
    self.ctx = ctx
    for prev, wave in pairwise(roster):
      if not prev.prime or prev.drain >= wave.start or prev.gen >= wave.gen:
        raise CaptureError("input_error", "overlapping or reversed priming generations")
    self.roster = iter(roster)
    self.wave = next(self.roster, None)
    self.gen = self.seq = self.retired = self.n_retired = 0
    self.cfg = self.flags = self.deltas = 0
    self.park_held = False
    self.stalls = [0] * len(_STALLS)
    self.launch_step = 0
    self.held: dict | None = None
    self.held_epoch = 0

  def _live(self, op: _Op, change: int) -> None:
    # Independent ROB class check for the sealed programs (no F/C CSR writers).
    # These totals never substitute for sampled pending, parked or any gate.
    self.flags += change * op.form.startswith(("v", "mset"))
    self.cfg += change * (op.form in _CONFIG)
    self.deltas += change * bool(op.delta)

  def _release(self, wave: _Wave, edge: int) -> int:
    # The count covers the full issued, unretired roster, not just today's
    # dequeue prefix. Bind the single candidate before consuming retirements.
    if self.cfg == 1:
      for seq in range(self.retired, self.seq):
        op = wave.ops[seq]
        if op.form in _CONFIG:
          if op.form == "vsetivli" and op.retire == edge and not op.delta:
            # Immediate AVL bounds VL; unlike vsetvli, zero cannot reuse VL.
            if (op.word >> 15) & 31 == 0:
              fail(f"release with zero-AVL vsetivli at {edge} ctx{self.ctx}")
            return seq
          break
    fail(f"release without a unique live retiring vset at {edge} ctx{self.ctx}")

  def store(self, edge: int, store: dict, *, vector: bool) -> None:
    wave, seq = self.wave, store["op_seq"]
    if wave is None or store["ctx_generation"] != self.gen or not self.retired <= seq < self.seq:
      fail(f"orphan C041 store at {edge} ctx{self.ctx}")
    op = wave.ops[seq]
    if vector:
      if not op.form.startswith("vse16.") or store["pc"] != op.pc or not store["enables"]:
        fail(f"C041 Frame store parent mismatch at {edge} ctx{self.ctx}")
    elif op.form not in ("sw", "sh") or op.stored:
      fail(f"C041 scalar store parent mismatch at {edge} ctx{self.ctx}")
    op.stored = True

  def step(self, edge: int, h: dict, sample: dict, lanes: list[dict]) -> int:
    ctx, wave = self.ctx, self.wave
    _fields(sample, _COUNTERS)
    _gates(h, sample, edge, ctx, self.wait_v2)
    if h["gen"] != self.gen or h["seq"] != self.seq or sample["next_op_seq"] != self.seq:
      fail(f"generation or next sequence mismatch at {edge} ctx{ctx}")
    if sample["n_retired"] != self.n_retired or sample["rob_space"] != 16 - self.seq + self.retired:
      fail(f"registered retirement count or ROB occupancy mismatch at {edge} ctx{ctx}")
    if (
      h["flags"] != bool(self.flags)
      or h["cfg"] != bool(self.cfg)
      or (h["parked"] and not self.deltas)
      or (self.park_held and not h["parked"])
    ):
      fail(f"live config or flags mismatch at {edge} ctx{ctx}")
    for i, key in enumerate(_STALL_KEYS):
      if sample[key] != self.stalls[i]:
        fail(f"registered {key} mismatch at {edge} ctx{ctx}")
    reason = h["wait"]
    if reason:
      self.stalls[reason - 1] = (self.stalls[reason - 1] + 1) & 0xFFFF
    previous_step, self.launch_step = self.launch_step, sample["launch_state_step"]
    self.n_retired = 0
    if wave is None or edge < wave.launch:
      if lanes or reason:
        fail(f"unlaunched scheduler activity at {edge} ctx{ctx}")
      if self.lsu and h["lsu_bypass"]:
        fail(f"LSU relief without an accepted lane at {edge} ctx{ctx}")
      if h["advance"]:
        if wave is None or edge < wave.start or self.gen >= wave.gen:
          fail(f"unapproved generation advance at {edge} ctx{ctx}")
        wave.advances.append(edge)
        self.gen += 1
        self.seq = self.retired = 0
        self.stalls = [0] * len(_STALL_KEYS)
      if wave is not None and edge >= wave.start:
        wave.stats.add(edge, h, False, 0)
      return 0
    if h["advance"] or wave.gen != self.gen:
      fail(f"wrong running generation at {edge} ctx{ctx}")
    # C2 N3 uses 32 descriptors: launch_progress retains the low 8 bits
    # of {ls_state, 6-bit ls_step}. Entry pulse is WAIT_INSTALL -> DONE.
    if self.launch_step != 0xC0 or (edge == wave.launch and (previous_step != 0x80 or self.seq)):
      fail(f"C041 launch edge mismatch at {edge} ctx{ctx}")
    if h["valid"] and wave.text.get(h["pc"], h["inst"]) != h["inst"]:
      fail(f"head differs from retired text at {edge} ctx{ctx}")
    if lanes and (
      not h["valid"]
      or h["gate"]
      or reason
      or edge == wave.launch
      or lanes[0]["pc"] != h["pc"]
      or lanes[0]["inst"] != h["inst"]
    ):
      fail(f"blocked or mismatched C041 head at {edge} ctx{ctx}")
    # A redirect can discard an unaccepted head, but it also changes this
    # bank's fetch epoch. After STOP the frontend drains without issuing.
    if (
      self.held is not None
      and h["valid"]
      and sample["fetch_epoch"] == self.held_epoch
      and (h["pc"] != self.held["pc"] or h["inst"] != self.held["inst"])
    ):
      fail(f"held head changed without issue or redirect at {edge} ctx{ctx}")
    config_seq = self._release(wave, edge) if self.wait_v2 and h["release"] else None
    self.park_held = bool(h["parked"])
    while self.retired < len(wave.ops) and wave.ops[self.retired].retire == edge:
      if self.retired >= self.seq:
        fail(f"retirement without earlier issue at {edge} ctx{ctx}")
      op = wave.ops[self.retired]
      if (op.form.startswith("vse16.") or op.form in ("sw", "sh")) and not op.stored:
        _invalid(f"missing C041 store for ctx{ctx} seq {self.retired}")
      if op.delta:
        self.park_held = False
      self._live(op, -1)
      self.retired += 1
      self.n_retired += 1
    accepted = vectors = relief = lsu = 0
    for i, lane in enumerate(lanes):
      if not lane["valid"]:
        continue
      if lane["op_seq"] != self.seq:
        fail(f"C041 lane sequence mismatch at {edge} ctx{ctx}:{i}")
      if not lane["ready"]:
        continue
      if i != accepted or self.seq >= len(wave.ops):
        fail(f"non-prefix or extra issue at {edge} ctx{ctx}:{i}")
      op = wave.ops[self.seq]
      if op.pc != lane["pc"] or op.word != lane["inst"] or op.retire <= edge:
        fail(f"C041 accepted lane and retirement disagree at {edge} ctx{ctx}:{i}")
      vector = op.form.startswith(("v", "mset"))
      if not i and h["rvv"] != vector:
        fail(f"RVV head class mismatch at {edge} ctx{ctx}")
      if self.wait_v2 or self.lsu:
        # The sealed programs contain no F/C CSR writers. Do not silently
        # classify an unrecognized configuration or suffix as scalar, or as
        # a lane that needs no LSU credit.
        if op.form == "unknown" or i >= sample["rob_space"]:
          mode = "J" if self.lsu else "H"
          fail(f"unproved {mode} issue form or ROB space at {edge} ctx{ctx}:{i}")
        # Dispatch applies the RVV count compare to every lane, not only to vector
        # ones; a relieved suffix behind a full RVV queue cannot have been accepted.
        if (vector or self.lsu) and vectors >= h["rvv_space"]:
          fail(f"RVV prefix exceeds queue space at {edge} ctx{ctx}:{i}")
        if vector:
          if h["pending"] and (config_seq is None or op.form not in _ARITHMETIC):
            fail(f"unauthorized ordered RVV lane at {edge} ctx{ctx}:{i}")
          vectors += 1
      if self.lsu:
        # Count only preceding requests, not the lane index or subsequent ready levels.
        memory = op.form in _MEMORY_FORMS
        if memory and not h["lsu_ready"]:
          fail(f"memory issue without LSU readiness at {edge} ctx{ctx}:{i}")
        if lsu >= h["lsu_space"]:
          if memory:
            fail(f"memory lane without LSU credit at {edge} ctx{ctx}:{i}")
          relief |= 1 << i
          if edge <= wave.end:
            wave.stats.relief_by_form[op.form] += 1
        lsu += memory
      self._live(op, 1)
      self.seq += 1
      accepted += 1
    if self.lsu and h["lsu_bypass"] != relief:
      fail(f"LSU relief disagrees with the accepted prefix at {edge} ctx{ctx}")
    self.held = h if h["valid"] and not accepted and self.seq < len(wave.ops) else None
    self.held_epoch = sample["fetch_epoch"]
    if edge <= wave.end:
      wave.stats.add(edge, h, bool(lanes), accepted, config_seq)
    if edge == wave.drain:
      if self.retired != len(wave.ops) or self.seq != self.retired or reason or lanes:
        fail(f"unclosed C041 drain at {edge} ctx{ctx}")
      self.wave = next(self.roster, None)
    return accepted


def _joint(slots: list[_Slot], heads: list[dict], dense: dict, sparse: dict) -> None:
  edge, ctx = dense["edge"], uint(dense, "issue_ctx", 1)
  lanes, raw = events(dense, "lanes"), dense["counters"]
  if not isinstance(raw, dict) or raw.keys() != _COUNTER_KEYS or len(lanes) != 4:
    _invalid(f"invalid C041 counter or lane geometry at {edge}")
  for key, bits in _GLOBAL.items():
    uint(raw, key, bits)
  samples = events(raw, "ctx")
  if len(samples) != 2:
    _invalid(f"invalid C041 Context count at {edge}")
  for i, lane in enumerate(lanes):
    _fields(lane, _LANE)
    if lane["lane"] != i or lane["ready"] > lane["valid"]:
      _invalid(f"invalid C041 lane {i} at {edge}")
    if i and lane["valid"] and not lanes[0]["valid"]:
      fail(f"C041 suffix without head at {edge}")
  if any(heads[0][k] != heads[1][k] for k in ("lsu_ready", "lsu_space", "rvv_space")):
    fail(f"shared Scheduler inputs disagree at {edge}")
  if slots[0].lsu:
    # LsuV3 has max(4, instructionLanes) entries; RVV advertises at most two bundles.
    h = heads[0]
    if h["lsu_space"] > len(lanes) or h["rvv_space"] > 2 * len(lanes) or h["lsu_ready"] > h["lsu_space"]:
      fail(f"impossible queue capacity at {edge}")
  if sparse.get("store_completion_source") != sparse.get("store_completion_delivered"):
    fail(f"C041 store source/delivery mismatch at {edge}")
  for store in sparse.get("store_completion_source", ()):
    slots[store["ctx_slot"]].store(edge, store, vector=False)
  for store in sparse.get("rvv_frame_store", ()):
    slots[store["ctx_slot"]].store(edge, store, vector=True)
  retired, first = [], []
  for c, slot in enumerate(slots):
    if slot.n_retired:
      retired.append({"ctx": c, "retire_lanes": slot.n_retired})
    offered = lanes if ctx == c and lanes[0]["valid"] else []
    accepted = slot.step(edge, heads[c], samples[c], offered)
    if accepted and not heads[c]["seq"]:
      first.append({"ctx": c, "pc": heads[c]["pc"], "inst": heads[c]["inst"]})
  for name, expected in (("first_issue", first), ("retire_edge", retired)):
    if expected != sparse.get(name, []):
      if expected and not sparse.get(name):
        _invalid(f"missing C041 {name} at {edge}")
      fail(f"C041 {name} mismatch at {edge}")


def grade_waits(
  path: Path, passive: Path, workload: dict, *, run: str, last_edge: int, trial: str = "R"
) -> dict:
  """Grade one revalidated pair; count each owner's own inclusive commit-to-ACK edges."""
  # R and G read the original v1 wait stream; H and HG their labelled v2 rows, J and JG v3.
  check_trial(trial, "wait trial")
  if (
    not isinstance(run, str)
    or not _RUN.fullmatch(run)
    or type(last_edge) is not int
    or not 1 <= last_edge < 1 << 32
    or not isinstance(workload, dict)
  ):
    raise CaptureError("input_error", "invalid wait run, workload or expected DUT edge window")
  waves = _roster(workload, last_edge)
  probe = passive / "probe"
  _arch(probe / "arch_raw.jsonl", waves, last_edge)
  _retirements(passive / "retirements.jsonl", waves, last_edge)
  slots = [_Slot(c, [w for w in waves.values() if w.ctx == c], trial) for c in range(2)]
  issues = _issues(probe / "issue_raw.jsonl", last_edge)
  for heads, (dense, sparse) in zip(_waits(path, run, last_edge, trial), issues, strict=True):
    _joint(slots, heads, dense, sparse)
  return {
    "measured": {str(w.ctx): w.report(trial) for w in waves.values() if not w.prime},
    "priming": {str(w.ctx): w.report(trial) for w in waves.values() if w.prime},
  }
