"""T043-F: replay the original single-slot bridge over a complete regraded C2 session."""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path

from hardware.coral_nexus.scripts.derive_w4_bounds import bounds_env, load_constraints
from hardware.coral_nexus.verification.checkers.cu_edges_check import (
  CaptureError,
  events,
  fail,
  iter_pair_rows,
  owner_key,
  uint,
)
from hardware.coral_nexus.verification.checkers.cu_n1_check import (
  _OUT,
  _VECTOR_KEY,
  _check_authority,
  _Move,
)
from hardware.coral_nexus.verification.checkers.cu_workload_boundary_check import _end, _messages, _one
from hardware.coral_nexus.verification.checkers.cu_workloads_check import rvv_steady_4k_case
from hardware.coral_nexus.verification.checkers.rvv_at06_check import (
  _load_json_strict,
  iter_retirements_raw,
)
from hardware.coral_nexus.verification.checkers.rvv_supply_check import (
  SupplyLedger,
  _fast_read,
  iter_supply,
)
from hardware.coral_nexus.verification.checkers.rvv_supply_join import (
  _LANE,
  _MEMORY_FORMS,
  _SCALAR,
  _VECTOR,
  _address,
  _cross_owner,
  _fields,
  _form,
  _issues,
)
from hardware.coral_nexus.verification.checkers.rvv_widen_check import _read, _writeback
from pipeline_validator.cosim.memory_service import STATUS_OK, VIS_L2

_Key = tuple[int, int]


@dataclass(slots=True)
class _Access:
  row: dict
  retired: int
  form: str
  address: int
  size: int
  issue: int = 0


@dataclass(slots=True)
class _Wave:
  ctx: int
  gen: int
  first: int
  ack: int
  warmup: bool
  y: int
  size: int
  regs: dict[int, int] = field(default_factory=lambda: {0: 0})
  vl: int = 0
  instructions: int = 0
  accesses: dict[int, _Access] = field(default_factory=dict)
  reads: list[dict] = field(default_factory=list)
  writes: list[dict] = field(default_factory=list)
  scalar_commands: int = 0

  def retire(self, edge: int, row: dict) -> None:
    # Control instructions (including task_ret) can retire AFTER the Y ACK.
    seq, word = row["op_seq"], row["instruction"]
    if edge < self.first or seq != self.instructions or row["trap"] or row["subop_id"]:
      fail(f"invalid bridge retirement ctx{self.ctx} gen{self.gen} seq{seq} at {edge}")
    self.instructions += 1
    form = _form(word)
    if form == "vsetivli":
      self.vl = word >> 15 & 31
    elif form == "msettn":
      self.vl = self.regs.get(word >> 15 & 31, 0)
    addr = _address(word, form, self.regs)
    if addr is not None:
      size = self.vl * _VECTOR[form] if form in _VECTOR else _SCALAR[form]
      if edge > self.ack or (form in _VECTOR and (size not in (16, 32) or addr % size)):
        fail(f"late or unsupported memory parent ctx{self.ctx} seq{seq} at {edge}")
      self.accesses[seq] = _Access(row, edge, form, addr, size)
    rd = row["raw_debug_idx"]
    if 0 < rd < 32:
      self.regs[rd] = row["scalar_data_low32"]

  def accept(self, lane: dict, edge: int) -> None:
    op = self.accesses.get(lane["op_seq"])
    if (
      op is None
      or op.issue
      or not self.first <= edge < op.retired
      or (lane["pc"], lane["inst"]) != (op.row["pc"], op.row["instruction"])
    ):
      fail(f"memory issue differs from retired parent ctx{self.ctx} at {edge}")
    op.issue = edge

  def bind(self, beat: dict, vector: bool, stores: dict[int, dict], fast_read: bool) -> None:
    seq = beat["seq"]
    op = self.accesses.pop(seq, None)
    end = beat["ready_edge"] if vector else beat["reply_edge"]
    if (
      op is None
      or (beat["ctx"], beat["gen"], beat["sub"], beat["pc"]) != (self.ctx, self.gen, 0, op.row["pc"])
      or vector != (op.form in _VECTOR)
      or beat["write"] != int(op.form in ("vse16.v", "sw", "sh"))
      or not self.first <= op.issue <= beat["offer_edge"] < end <= op.retired <= self.ack
    ):
      fail(f"wrong or duplicate memory parent, direction or lifetime ctx{self.ctx} seq{seq}")
    if not vector:
      if (beat["addr"], beat["bytes"]) != (op.address, op.size):
        fail(f"scalar address or width mismatch at seq{seq}")
      self.scalar_commands += 1
      return
    if beat["hold_edges"]:
      fail("injected W4 hold in unperturbed bridge run")
    if fast_read and not beat["write"] and beat["read_data_edge"] > op.retired:
      # The Core samples the read data one cycle after ready; the parent cannot retire first.
      fail(f"Core read data after retirement ctx{self.ctx} seq{seq}")
    # The four sealed cells have one naturally aligned, unmasked row per memory parent.
    mask = ((1 << op.size) - 1) << (op.address & 31)
    if beat["addr"] != op.address & ~31 or beat["mask"] != mask:
      fail(f"wrong DBus address or active bytes ctx{self.ctx} seq{seq}")
    beat.update(issue_edge=op.issue, retire_edge=op.retired, frame_offset=op.address - beat["base"])
    if beat["write"]:
      _store(beat, stores)
      self.writes.append(beat)
    else:
      data = _read(beat, op.size)
      upper = int.from_bytes(data[16:20], "little") if op.size == 32 else None
      _writeback(op.row, int.from_bytes(data[:4], "little"), 0, upper=upper)
      self.reads.append(beat)

  def report(self, pure: bool, blocked: dict) -> dict:
    if self.accesses or not self.reads or not self.writes:
      raise CaptureError("INCOMPLETE", f"missing bridge service ctx{self.ctx} generation {self.gen}")
    if pure:
      _inputs(self.ctx, self.reads)
    # The fused drain stores C as well as Y. Only the output binding feeds the final MOVE.
    output = [v for v in self.writes if self.y <= v["frame_offset"] < self.y + self.size]
    if len(output) * 16 != self.size or any(
      v["frame_offset"] != self.y + 16 * i or v["mask"].bit_count() != 16 for i, v in enumerate(output)
    ):
      fail(f"Frame writes do not cover the admitted Y once in order ctx{self.ctx}")
    last = output[-1]
    return {
      "ctx_generation": self.gen,
      "admission_edge": self.first,
      "final_l2_ack_edge": self.ack,
      "scalar_commands": self.scalar_commands,
      "read": _service(self.reads, blocked),
      "write": _service(self.writes, blocked),
      "y_bytes": self.size,
      "last_y_store": _witness(last),
      "last_y_data_to_ack": self.ack - last["store_edge"],
      "last_y_ready_to_ack": self.ack - last["ready_edge"],
    }


def _waves(work: dict, window: dict, last: int) -> dict[_Key, _Wave]:
  status = window.get("status")
  if (
    type(last) is not int
    or last < 1
    or window.get("closed") is not True
    or window.get("incomplete", True) is not None
    or uint(window, "first_edge") != 1
    or not isinstance(status, dict)
    or status.keys() != {"0"}
    or not isinstance(status["0"], dict)
    or uint(status["0"], "posedge_count", 32) != last
    or uint(work, "observation_window_edges") != last
    or work.get("workload") not in ("fused", "rvv_steady")
    or work.get("temperature") not in ("cold", "warm")
  ):
    raise CaptureError("input_error", "wrong bridge workload or oneTile observation window")
  outputs = {}
  for adm in events(window, "admissions"):
    tile, ctx, gen, *_ = owner_key(adm.get("owner"))
    views = [v for v in events(adm, "bindings") if not uint(v, "dir_in", 1)]
    if tile or (ctx, gen) in outputs or len(views) != 1:
      fail("ambiguous bridge admission or output binding")
    outputs[ctx, gen] = uint(views[0], "frame_offset", 32), uint(views[0], "bytes", 32)
  waves: dict[_Key, _Wave] = {}
  prime: dict[int, int] = {}
  measured: dict[int, int] = {}
  for w in events(work, "wave_windows"):
    key = ctx, gen = uint(w, "ctx_slot", 1), uint(w, "ctx_generation", 16)
    first, ack = uint(w, "admission_edge"), uint(w, "final_l2_ack_edge")
    warmup = w.get("warmup")
    if type(warmup) is not bool or key not in outputs or not 1 <= first < ack <= last:
      raise CaptureError("input_error", "invalid or unadmitted bridge generation")
    y, size = outputs.pop(key)
    cut = prime if warmup else measured
    if ctx in cut or not size or size != uint(w, "l2_write_bytes"):
      fail("duplicate bridge wave or inconsistent Y binding")
    cut[ctx] = ack if warmup else first
    waves[key] = _Wave(ctx, gen, first, ack, warmup, y, size)
  if (
    outputs
    or not measured
    or bool(prime) != (work["temperature"] == "warm")
    # _primed fences one install per distinct program slot, not per Context.
    # In C_dual the same A image serves ctx0 generation 1 and ctx1 generation 0.
    or (prime and (not prime.keys() <= measured.keys() or max(prime.values()) >= min(measured.values())))
  ):
    raise CaptureError("input_error", "missing or overlapping bridge priming and measurement waves")
  return waves


def _store(beat: dict, stores: dict[int, dict]) -> None:
  # C041 observes the bank data handshake, not submission, completion or release.
  edge = beat["compounds"][0]["data_edges"][0]
  store = stores.pop(edge, None)
  if (
    store is None
    or tuple(store[k] for k in ("ctx_slot", "ctx_generation", "op_seq", "subop_id", "pc", "addr"))
    != tuple(beat[k] for k in ("ctx", "gen", "seq", "sub", "pc", "addr"))
    or store["enables"] != beat["mask"]
    or beat["banks"] != [store["bank"]]
  ):
    fail(f"missing or mismatched C041 Frame write at bank data edge {edge}")
  beat["store_edge"] = edge


def _inputs(ctx: int, reads: list[dict]) -> None:
  # Pure RVV has no CU vector journal. Check every active byte against the C049 input.
  case = rvv_steady_4k_case(ctx)
  if len(reads) != 2 * (case.n // 8):
    fail(f"wrong 4K input read count ctx{ctx}")
  for i, beat in enumerate(reads):
    stripe, side = divmod(i, 2)
    offset = stripe * 16
    expected = case.frame[("in0_offset", "in1_offset")[side]] + offset
    raw = case.input_bytes[("X", "B")[side]]
    if beat["frame_offset"] != expected or _read(beat, 16) != raw[offset : offset + 16]:
      fail(f"wrong 4K input bytes or address ctx{ctx} stripe{stripe} side{side}")


def _outbound(rows: Iterable[dict], window: dict, moves: dict[_Key, _Move]) -> Iterator[dict]:
  """Replay the actual outbound W4 legs while consuming the fused CU journal once."""
  admissions = {owner_key(a["owner"]): a for a in events(window, "admissions")}
  width = int(bounds_env(load_constraints())["l1_bank_bytes_per_cycle"])
  live: dict[int, _Move] = {}
  used: set[int] = set()
  for row in rows:
    if row["instance"]:
      continue
    edge = row["edge"]
    for event in events(row, "transport"):
      stage = event.get("stage")
      tag = uint(event, "move_key", 32)
      if stage == "submit" and not uint(event, "inbound", 1):
        owner = owner_key(event.get("owner"))
        key = owner[1], owner[2]
        adm = admissions.get(owner)
        if (
          adm is None
          or key in moves
          or tag in live
          or uint(event, "frame_generation", 32) != uint(adm, "frame_generation", 32)
        ):
          fail(f"duplicate or foreign outbound MOVE at {edge}")
        _check_authority(adm, event)
        moves[key] = live[tag] = _Move(event, edge, owner, width)
      elif tag in live:
        if stage == "move_terminal":
          live.pop(tag).close(event, edge)
        elif stage in _OUT:
          live[tag].leg(event, edge, used)
        else:
          fail(f"unexpected outbound MOVE stage at {edge}")
      elif stage in _OUT and not uint(event, "inbound", 1):
        fail(f"orphan outbound MOVE segment at {edge}")
    yield row
  if live:
    raise CaptureError("INCOMPLETE", "unclosed outbound MOVE")


def _source(report: dict, move: _Move, messages: dict[str, list[dict]]) -> dict:
  """Locate the Frame beat covering the final Y store, not merely the last submit or terminal."""
  store, ack = report["last_y_store"], report["final_l2_ack_edge"]
  start, size = store["frame_offset"], store["mask"].bit_count()
  leg = _one(
    [
      leg for leg in move.legs if leg["frame_offset"] <= start <= leg["frame_offset"] + leg["length"] - size
    ],
    "outbound segment covering the last Y store",
  )
  # _Move.leg validates the count of physical words touched, including partial words.
  first = leg["frame_offset"] // move.beat_bytes
  index, within = divmod(start, move.beat_bytes)
  if within + size > move.beat_bytes:
    fail("last Y store straddles Frame source beats")
  source = leg["beats"][index - first]
  txn = leg["segment"]
  req, rsp = (
    _one([m for m in messages[name] if m["fields"]["txn_id"] == txn], f"Y segment {txn} {name}")
    for name in ("MEM_REQ", "MEM_RSP")
  )
  f, reply, submit = req["fields"], rsp["fields"], move.submit
  if (
    (f["ctx_slot"], f["ctx_generation"]) != (store["ctx"], store["gen"])
    or f["arena_alloc_gen"] != submit["frame_generation"]
    or f["binding_id"] != submit["binding"]
    or f["binding_generation"] != submit["binding_generation"]
    or reply["binding_generation"] != f["binding_generation"]
    or (f["binding_offset"], f["length"]) != (leg["l2_offset"], leg["length"])
    or not f["mem_op"]
    or f["slice_id"] != reply["slice_id"]
    or reply["status"] != STATUS_OK
    or reply["visibility"] != VIS_L2
    or rsp["edge"] != ack
    or not store["ready_edge"] < move.accepted < source < leg["remote_req"] <= req["edge"]
    or not _end(req) < ack <= leg["remote_rsp"]
  ):
    fail("last Y store, outbound MOVE and successful L2 write ACK disagree")
  return {
    "move_key": submit["move_key"],
    "submit_edge": move.accepted,
    "segment": txn,
    "segment_frame_offset": leg["frame_offset"],
    "segment_bytes": leg["length"],
    "local_req_edge": leg["local_req"],
    "frame_read_edge": source,
    "frame_read_index": index - first,
    "frame_read_to_ack": ack - source,
    "local_rsp_edge": leg["local_rsp"],
    "remote_req_edge": leg["remote_req"],
    "mem_req_edge": req["edge"],
    "mem_rsp_edge": ack,
    "remote_rsp_edge": leg["remote_rsp"],
  }


def _cu_transfers(rows: Iterable[dict], vectors: list[dict]) -> None:
  """Join every fused request and response to the separate, framed CU journal in wire order."""
  actual = ((r["edge"], r["vector"]) for r in rows if not r["instance"] and r["vector"] is not None)
  for v in vectors:
    key = (v["ctx"], v["gen"], v["seq"], v["sub"], v["addr"], 32, v["write"])
    for stage, edge in (("request", v["launch_edge"]), ("response", v["reply_edge"])):
      seen, item = next(actual, (None, None))
      if not isinstance(item, dict) or seen != edge or item.get("stage") != stage:
        fail(f"W4 {stage} at {edge} differs from CU journal at {seen}")
      fields = {"stage", *_VECTOR_KEY}
      if tuple(uint(item, k, 32) for k in _VECTOR_KEY) != key:
        fail(f"crossed CU and bridge identities at {edge}")
      if stage == "response":
        fields.update(("matched", "status"))
        if not uint(item, "matched", 1) or uint(item, "status"):
          fail(f"unsuccessful CU vector response at {edge}")
        if not v["write"]:
          fields.update(("mask", "data"))
          words = item.get("data")
          if (
            not isinstance(words, list)
            or any(type(word) is not int for word in words)
            or words != v["reply_data"]
            or uint(item, "mask", 32) != v["reply_mask"]
          ):
            fail(f"CU and supply returned different read bytes at {edge}")
      if item.keys() != fields:
        raise CaptureError("INCOMPLETE", "unexpected CU vector fields")
  if next(actual, None) is not None:
    fail("extra CU vector transfer")


def _issue(row: dict, dense: dict, sparse: dict, active: dict[int, _Wave], stores: dict) -> None:
  edge = row["edge"]
  ctx = uint(dense, "issue_ctx", 1)
  lanes = events(dense, "lanes")
  if len(lanes) != 4:
    raise CaptureError("INCOMPLETE", "invalid C041 issue width")
  for i, lane in enumerate(lanes):
    _fields(lane, _LANE)
    if lane["lane"] != i or lane["ready"] > lane["valid"]:
      fail(f"invalid C041 issue lane at {edge}")
    fire = row["lsu_valid"] & row["lsu_ready"] & (1 << i)
    if bool(fire) != (bool(lane["ready"]) and _form(lane["inst"]) in _MEMORY_FORMS):
      fail(f"LSU fire differs from C041 acceptance at {edge}")
    if fire:
      if ctx not in active:
        fail(f"LSU acceptance outside admitted wave at {edge}")
      active[ctx].accept(lane, edge)
  for store in sparse.get("rvv_frame_store", ()):
    if edge in stores:
      fail(f"duplicate physical vector write at {edge}")
    stores[edge] = store


def _replay(
  waves: dict[_Key, _Wave], rows: Iterable[dict], issues: Iterable[tuple[dict, dict]], *, trial: str = "R"
) -> dict:
  # One ledger and physical clock for the entire capture. An ACK closes only its own
  # Context. Never restart the edge or bank epoch counters at a generation change.
  starts: dict[int, list[_Wave]] = defaultdict(list)
  ends: dict[int, list[_Wave]] = defaultdict(list)
  for wave in waves.values():
    starts[wave.first].append(wave)
    ends[wave.ack].append(wave)
  ledger = SupplyLedger({w.ctx: w.gen for w in starts[min(starts)]}, trial=trial)
  active: dict[int, _Wave] = {}
  stores: dict[int, dict] = {}
  for row, (dense, sparse) in zip(rows, issues, strict=True):
    edge = row["edge"]
    for wave in starts.get(edge, ()):
      active[wave.ctx] = wave
      ledger.owners[wave.ctx] = wave.gen
    for dp in row["dp"]:
      ctx = dp["ctx"]
      if ctx not in active or dp["tag"] >> 45 != active[ctx].gen or dp["tag"] & 1 != ctx:
        fail(f"foreign or out-of-window DP owner at {edge}")
    _issue(row, dense, sparse, active, stores)
    ledger.step(row)
    for wave in ends.get(edge, ()):
      ctx = wave.ctx
      if ctx in ledger.pending or (ledger.beat is not None and ledger.beat.record["ctx"] == ctx):
        fail(f"unreleased bridge or scalar transaction at ctx{ctx} Y ACK {edge}")
      if ledger.read_data is not None and ledger.read_data["ctx"] == ctx:
        fail(f"Core read data cycle pending at ctx{ctx} Y ACK {edge}")
      del active[ctx], ledger.owners[ctx]
      ledger.windows.pop(ctx, None)  # a subsequent admitted Frame may have a new placement
  result = ledger.finish()
  for vector, name in ((True, "vectors"), (False, "scalars")):
    for beat in result[name]:
      waves[beat["ctx"], beat["gen"]].bind(beat, vector, stores, ledger.fast_read)
  if stores:
    fail(f"unmatched physical vector write at {next(iter(stores))}")
  return result


def _witness(v: dict) -> dict:
  return {
    **{k: v[k] for k in ("ctx", "gen", "seq", "sub", "pc", "addr", "frame_offset", "mask", "banks")},
    "issue_edge": v["issue_edge"],
    "offer_edge": v["offer_edge"],
    "launch_edge": v["launch_edge"],
    "compounds": v["compounds"],
    "reply_offer_edge": v["reply_offer_edge"],
    "reply_edge": v["reply_edge"],
    "ready_edge": v["ready_edge"],
    "retire_edge": v["retire_edge"],
    **({"store_edge": v["store_edge"]} if v["write"] else {}),
    **({"read_data_edge": v["read_data_edge"]} if "read_data_edge" in v else {}),
  }


def _service(beats: list[dict], blocked: dict) -> dict:
  # [offer, ready) partitions elapsed bridge time. The issue and retirement tails
  # overlap other instructions and are not additional exclusive bridge cycles.
  elapsed: Counter[str] = Counter()
  waits = dict.fromkeys(blocked, 0)
  banks: Counter[str] = Counter()
  for v in beats:
    for name, (begin, end) in v["handoff_intervals"].items():
      elapsed[name] += end - begin
    elapsed["first_bank_to_release"] += v["compounds"][-1]["finish_edge"] - v["bank_edges"][0]
    elapsed["reply_offer_to_transfer"] += v["reply_edge"] - v["reply_offer_edge"]
    for name, spans in v["blocked"].items():
      waits[name] += sum(b - a + 1 for a, b in spans)
    banks.update(str(bank) for bank in v["banks"])
  return {
    "vector_beats": len(beats),
    "bytes": sum(v["mask"].bit_count() for v in beats),
    "bank_compounds": sum(len(v["compounds"]) for v in beats),
    "accepted_beats_by_bank": dict(banks),
    "bank_conflict_edges": sum(len(v["bank_conflict_edges"]) for v in beats),
    "blocked_edges": waits,
    "elapsed_edges": dict(elapsed),
    "offer_to_ready_edges": sum(elapsed.values()),
    "outstanding_edges": sum(v["ready_edge"] - v["offer_edge"] - 1 for v in beats),
    "issue_to_offer_sum": sum(v["offer_edge"] - v["issue_edge"] for v in beats),
    "ready_to_retire_sum": sum(v["retire_edge"] - v["ready_edge"] for v in beats),
    "first": _witness(beats[0]),
    "last": _witness(beats[-1]),
  }


def grade_bridge(
  path: Path, passive: Path, workload: dict, *, run: str, last_edge: int, trial: str = "R"
) -> dict:
  """Use the regraded per-owner W1..L2 windows, not the union of both Contexts."""
  _fast_read(trial)  # reject an unknown trial before opening any capture
  window = _load_json_strict(passive / "window.json")
  waves = _waves(workload, window, last_edge)
  for edge, row in iter_retirements_raw(passive / "retirements.jsonl", first_edge=1, last_edge=last_edge):
    owner = row["ctx_slot"], row["ctx_generation"]
    if owner not in waves:
      fail(f"foreign bridge retirement at {edge}")
    waves[owner].retire(edge, row)
  if sum(w.instructions for w in waves.values()) != uint(window["status"]["0"], "retire_records"):
    raise CaptureError("INCOMPLETE", "bridge retirement count differs from window")
  result = _replay(
    waves,
    iter_supply(path, run=run, last_edge=last_edge, trial=trial),
    _issues(passive / "probe/issue_raw.jsonl", last_edge),
    trial=trial,
  )
  pure = workload["workload"] == "rvv_steady"
  moves: dict[_Key, _Move] = {}
  if not pure:
    rows = _outbound(iter_pair_rows(passive, window, instances=3), window, moves)
    _cu_transfers(rows, result["vectors"])
    if moves.keys() != waves.keys():
      raise CaptureError("INCOMPLETE", "missing outbound Y MOVE for fused generation")
    messages = _messages(_load_json_strict(passive / "boundary.json"))
  measured = [v for v in result["vectors"] if not waves[v["ctx"], v["gen"]].warmup]
  report: dict = {"measured": {}, "priming": {}, "cross_owner": _cross_owner(measured)}
  for wave in waves.values():
    group = "priming" if wave.warmup else "measured"
    summary = wave.report(pure, result["summary"]["blocked_edges"])
    if not pure:
      summary["last_y_source"] = _source(summary, moves[wave.ctx, wave.gen], messages)
    report[group][str(wave.ctx)] = summary
  return report
