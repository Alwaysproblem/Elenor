"""Same-x5 banked-register witness: does a Context's own consumer depend on the peer's scoreboard.

With ``CN041_BANKED_REGISTER=1`` every dense ``issue_edge`` of ``rtl/issue_raw.jsonl``
(``cn_probe_issue/v1``) carries a ``banked_register`` object: each Context slot's physical
fetch-bank head (valid/pc/inst), its ownership generation, and that bank's real registered and
combinational scoreboards (``sb_regd``/``sb_comb``, bit 5 is x5; ``sb_comb`` includes same-edge
write forwarding). ``counters.ctx[slot].wait_reason`` (NONE 0, EVENT 1, REGION 2, FETCH 3,
CSR 4, OPERAND 5, DEST 6, ENGINE_QUEUE 7) plus the following sample's ``stall_operand`` increment
modulo 2^16 is the independent physical operand-stall measurement of the same edge.

The witness joins those bytes against the physical held head of ``check_retire_head`` (Context 0's
held lw x5) and Context 1's first own ``(lw x5, OP-IMM x5 <- x5)`` retirement pair. INDEPENDENT
requires the consumer to issue before the peer clears with no peer-hazard edge and every own-x5
pair to issue and retire inside the hold. FALSE_DEPENDENCY requires the whole window from B's own
combinational clear until exactly the peer x5 clear to be operand-only hazard samples, then only
arbitration samples, then the same operation to fire within ``RESUME_LIMIT``. Anything malformed
raises ``ValueError``; well-formed but causally unestablished evidence is UNPROVEN with sorted
codes, never a guess.
"""

from __future__ import annotations

import hashlib
import json
from itertools import pairwise
from pathlib import Path
from typing import Any, Never

from .abi import NativeRetirement
from .native_retire_head import check_retire_head
from .native_store_completion import read_retirements

BANK_FAILURE = (
  "banked_register: Context 1's x5 consumer was held by the peer Context's x5 scoreboard "
  "(false shared-register dependency)"
)
BANK_UNPROVEN = "banked_register: same-x5 independence was not established"

ISSUE_SCHEMA = "cn_probe_issue/v1"
LANES = 4
U32 = 2**32
X5 = 5
RESUME_LIMIT = 64

_NONE, _EVENT, _REGION, _FETCH, _CSR, _OPERAND, _DEST, _ENGINE = range(8)
_CONTRARY = frozenset((_EVENT, _REGION, _FETCH, _CSR))
_ARBITRATION = frozenset((_NONE, _DEST, _ENGINE))


def _fail(what: str) -> Never:
  raise ValueError(f"banked_register: {what}")


def _uint(value: object, what: str) -> int:
  if type(value) is not int or not 0 <= value < U32:
    _fail(f"{what} is not an unsigned 32-bit decimal integer")
  return value


def _bit(value: object, what: str) -> int:
  if type(value) is not int or value not in (0, 1):
    _fail(f"{what} is not a bit")
  return value


def _is_lw_x5(instruction: int) -> bool:
  return instruction & 0x707F == 0x2003 and instruction >> 7 & 31 == X5


def _is_opimm_x5(instruction: int) -> bool:
  return instruction & 0x707F == 0x0013 and instruction >> 15 & 31 == X5


def _imm12(instruction: int) -> int:
  return (instruction >> 20) - ((instruction >> 31) << 12)


def _banked_sample(row: dict[str, Any]) -> list[dict[str, int]]:
  """The two slot-order banked samples of one dense record, each exact and unsigned."""
  edge = row["edge"]
  obj = row.get("banked_register")
  what = f"banked_register sample at edge {edge}"
  if not isinstance(obj, dict) or not isinstance(obj.get("ctx"), list) or len(obj["ctx"]) != 2:
    _fail(f"malformed {what}")
  samples = []
  for entry in obj["ctx"]:
    if not isinstance(entry, dict) or set(entry) != {
      "ctx_generation",
      "head_valid",
      "head_pc",
      "head_inst",
      "sb_regd",
      "sb_comb",
    }:
      _fail(f"malformed {what}")
    samples.append(
      {
        "ctx_generation": _uint(entry["ctx_generation"], f"{what} ctx_generation"),
        "head_valid": _bit(entry["head_valid"], f"{what} head_valid"),
        "head_pc": _uint(entry["head_pc"], f"{what} head_pc"),
        "head_inst": _uint(entry["head_inst"], f"{what} head_inst"),
        "sb_regd": _uint(entry["sb_regd"], f"{what} sb_regd"),
        "sb_comb": _uint(entry["sb_comb"], f"{what} sb_comb"),
      }
    )
  return samples


def _counter_sample(row: dict[str, Any]) -> list[dict[str, int]]:
  """``(wait_reason, stall_operand, fetch_epoch)`` of both Contexts of one dense record."""
  edge = row["edge"]
  what = f"counters sample at edge {edge}"
  counters = row.get("counters")
  if (
    not isinstance(counters, dict) or not isinstance(counters.get("ctx"), list) or len(counters["ctx"]) != 2
  ):
    _fail(f"malformed {what}")
  samples = []
  for entry in counters["ctx"]:
    if not isinstance(entry, dict) or not {"wait_reason", "stall_operand", "fetch_epoch"} <= set(entry):
      _fail(f"malformed {what}")
    reason, operand = entry["wait_reason"], entry["stall_operand"]
    if type(reason) is not int or not 0 <= reason <= 7:
      _fail(f"{what} wait_reason is not an IssueStallReason")
    if type(operand) is not int or not 0 <= operand < 65536:
      _fail(f"{what} stall_operand is not a 16-bit count")
    samples.append(
      {
        "wait_reason": reason,
        "stall_operand": operand,
        "fetch_epoch": _uint(entry["fetch_epoch"], f"{what} fetch_epoch"),
      }
    )
  return samples


def _read_stream(raw: Path) -> dict[str, Any]:
  """Every dense record's banked/counter/dispatch sample, the fire index and the stream digest."""
  edges: dict[int, dict[str, Any]] = {}
  fires: dict[tuple[int, int], tuple[int, int, int, int]] = {}
  sha = hashlib.sha256()
  last = dense = 0
  trailer = False
  with raw.open("rb") as stream:
    for number, line in enumerate(stream, 1):
      sha.update(line)
      try:
        row = json.loads(line)
      except ValueError as exc:
        raise ValueError(f"banked_register: issue stream line {number} is not JSON") from exc
      if not isinstance(row, dict):
        _fail(f"issue stream line {number} is not a JSON object")
      if number == 1:
        if row.get("schema") != ISSUE_SCHEMA or row.get("tile") != 0 or row.get("lanes") != LANES:
          _fail("wrong issue probe header")
        continue
      if trailer:
        _fail("records after probe trailer")
      event = row.get("event")
      if event == "end":
        if row.get("complete") is not True or row.get("records") != number:
          _fail("incomplete issue stream")
        trailer = True
        continue
      if type(event) is not str:
        _fail(f"issue stream line {number} has no event")
      edge = row.get("edge")
      if type(edge) is not int or edge < 1:
        _fail(f"{event} edge is not positive")
      if edge < last:
        _fail(f"issue stream edge order breaks at line {number}")
      last = edge
      if event != "issue_edge":
        continue
      if edge != dense + 1:
        _fail(f"issue stream is not dense at edge {edge}")
      dense = edge
      if type(row.get("issue_ctx")) is not int or not 0 <= row["issue_ctx"] <= 1:
        _fail(f"issue_ctx at edge {edge} is not a physical Context slot")
      lanes = row.get("lanes")
      if not isinstance(lanes, list) or len(lanes) != LANES:
        _fail(f"malformed lane bundle at edge {edge}")
      fired = []
      for index, lane in enumerate(lanes):
        what = f"lane {index} at edge {edge}"
        if not isinstance(lane, dict) or not {"lane", "valid", "ready", "pc", "inst", "op_seq"} <= set(
          lane
        ):
          _fail(f"malformed {what}")
        if type(lane["lane"]) is not int or lane["lane"] != index:
          _fail(f"{what} label does not match its position")
        valid = _bit(lane["valid"], f"{what} valid")
        ready = _bit(lane["ready"], f"{what} ready")
        pc = _uint(lane["pc"], f"{what} pc")
        inst = _uint(lane["inst"], f"{what} inst")
        op_seq = _uint(lane["op_seq"], f"{what} op_seq")
        if valid and ready:
          fired.append((index, pc, inst, op_seq))
          identity = (row["issue_ctx"], op_seq)
          if identity in fires:
            _fail(f"duplicate fire of ctx{identity[0]} op_seq {op_seq}")
          fires[identity] = (edge, index, pc, inst)
      edges[edge] = {
        "banked": _banked_sample(row),
        "counters": _counter_sample(row),
        "fired": fired,
        "issue_ctx": row["issue_ctx"],
      }
  if not trailer:
    _fail("incomplete issue stream")
  if not dense:
    _fail("issue stream has no issue_edge record")
  return {"edges": edges, "fires": fires, "sha": sha.hexdigest(), "probe_edges": dense}


def _retirements(lanes: list[tuple[int, NativeRetirement]]) -> dict[int, list[NativeRetirement]]:
  """Sealed retirements per Context slot in op_seq order; malformed lanes reject the evidence."""
  streams: dict[int, list[NativeRetirement]] = {0: [], 1: []}
  for position, (tile, lane) in enumerate(lanes):
    if tile != 0:
      _fail(f"retirement {position} is on Tile {tile}")
    ctx = lane.field("ctx_slot")
    if ctx not in (0, 1):
      _fail(f"retirement {position} is on unexpected Context {ctx}")
    streams[ctx].append(lane)
  return {ctx: sorted(stream, key=lambda lane: lane.field("op_seq")) for ctx, stream in streams.items()}


def check_banked_register(
  raw: Path, lanes: list[tuple[int, NativeRetirement]], head: dict[str, Any], *, posedge_count: int
) -> dict[str, Any]:
  """Return the measured same-x5 witness or reject malformed evidence with ``ValueError``.

  ``head`` is the independently recomputed physical T-09 witness of the same stream: Context 0's
  held lw is the peer hazard's cause. A verdict is INDEPENDENT or FALSE_DEPENDENCY only when every
  dense edge of the causal window is accounted for; a single contrary, missing or contradicting
  sample is UNPROVEN.
  """
  if type(posedge_count) is not int or posedge_count < 1:
    _fail(f"the capture window must be a positive posedge count, not {posedge_count!r}")
  if not isinstance(head, dict):
    _fail("the physical held head was not established")
  try:
    accept = head["accept_completion_edge"]
    deliver = head["deliver_to_core_edge"]
    head_retire = head["retire_edge"]
    head_ctx, head_gen = head["ctx_slot"], head["ctx_generation"]
    head_seq, head_pc, head_inst, head_data = (
      head["op_seq"],
      head["pc"],
      head["instruction"],
      head["data"],
    )
  except (KeyError, TypeError) as exc:
    raise ValueError(f"banked_register: malformed held-head witness: {exc}") from exc
  if not all(
    type(v) is int
    for v in (accept, deliver, head_retire, head_ctx, head_gen, head_seq, head_pc, head_inst, head_data)
  ):
    _fail("malformed held-head witness")
  probe = _read_stream(raw)
  edges, fires, dense = probe["edges"], probe["fires"], probe["probe_edges"]
  if dense != posedge_count:
    _fail(f"issue stream spans {dense} ticks, not the {posedge_count} of the capture window")
  streams = _retirements(lanes)

  def busy(edge: int, ctx: int) -> bool:
    return bool(edges[edge]["banked"][ctx]["sb_comb"] >> X5 & 1)

  def reason(edge: int, ctx: int) -> tuple[int, int | None]:
    """The physical wait class of one edge and its own operand-counter increment."""
    following = edges.get(edge + 1)
    delta = None
    if following is not None:
      counter = edges[edge]["counters"][ctx]["stall_operand"]
      delta = (following["counters"][ctx]["stall_operand"] - counter) % 65536
    return edges[edge]["counters"][ctx]["wait_reason"], delta

  def hazard(edge: int, ctx: int) -> bool:
    wr, delta = reason(edge, ctx)
    return wr == _OPERAND and delta == 1

  def fired_by(edge: int, ctx: int) -> bool:
    """Whether this Context's own lane bundle fired at this edge (the probe's one owner)."""
    return bool(edges[edge]["fired"]) and edges[edge]["issue_ctx"] == ctx

  unproven: set[str] = set()
  violations: list[dict[str, Any]] = []

  def x5_mismatch(ctx: int, op_seq: int, expected: int, observed: int) -> None:
    unproven.add("X5_DATA_MISMATCH")
    violations.append(
      {
        "code": "X5_DATA_MISMATCH",
        "ctx_slot": ctx,
        "op_seq": op_seq,
        "expected": expected,
        "observed": observed,
      }
    )

  # Context 0's x5 of the held lw: one contiguous `sb_comb` busy run covering the whole hold,
  # cleared no earlier than its delivery and no later than one edge after its retirement.
  if not _is_lw_x5(head_inst):
    unproven.add("HEAD_NOT_X5")
  peer_busy_first = peer_clear = None
  if accept in edges:
    clear = accept
    while clear in edges and busy(clear, 0):
      clear += 1
    if clear in edges:
      peer_clear = clear
      first = accept
      while first - 1 in edges and busy(first - 1, 0):
        first -= 1
      peer_busy_first = first if first < clear else None
      if clear == accept or not deliver <= clear <= head_retire + 1:
        unproven.add("PEER_X5_NOT_HELD")
      end = clear
    else:
      unproven.add("PEER_X5_NOT_HELD")
      end = dense + 1
    for edge in range(accept, min(end, dense + 1)):
      if edges[edge]["banked"][0]["ctx_generation"] != head_gen:
        unproven.add("GENERATION_CHANGED")
        break
  else:
    unproven.add("PEER_X5_NOT_HELD")

  def fire_of(ctx: int, op_seq: int, pc: int, inst: int) -> tuple[int | None, int | None]:
    """``(edge, lane)`` of this retirement's dispatch acceptance, or ``(None, None)``."""
    fire = fires.get((ctx, op_seq))
    if fire is None or (fire[2], fire[3]) != (pc, inst):
      return None, None
    return fire[0], fire[1]

  def retire_facts(lane: NativeRetirement) -> tuple[int, int, int, int, int, int, int]:
    return (
      lane.edge_ordinal,
      lane.field("ctx_generation"),
      lane.field("op_seq"),
      lane.field("pc"),
      lane.field("instruction"),
      lane.field("scalar_data_low32"),
      lane.field("trap"),
    )

  # Context 1's first own lw x5 retirement and its OP-IMM x5 consumer, the causal pair.
  load_lane = next((lane for lane in streams[1] if _is_lw_x5(lane.field("instruction"))), None)
  load = consumer_lane = None
  if load_lane is None:
    unproven.add("NO_OWN_LOAD")
  else:
    l_retire, l_gen, l_seq, l_pc, l_inst, l_data, _ = retire_facts(load_lane)
    l_fire, _ = fire_of(1, l_seq, l_pc, l_inst)
    load = {
      "ctx_slot": 1,
      "ctx_generation": l_gen,
      "op_seq": l_seq,
      "pc": l_pc,
      "instruction": l_inst,
      "rd": X5,
      "fire_edge": l_fire,
      "retire_edge": l_retire,
      "data": l_data,
    }
    if load_lane.field("trap") or load_lane.field("raw_debug_idx") != X5:
      unproven.add("NO_OWN_LOAD")
    if l_fire is None or not accept < l_fire:
      unproven.add("OWN_LOAD_OUTSIDE_HOLD")
    elif edges[l_fire]["banked"][1]["ctx_generation"] != l_gen:
      unproven.add("GENERATION_CHANGED")
    if not accept < l_retire < deliver or (l_fire is not None and l_retire < l_fire):
      unproven.add("OWN_LOAD_OUTSIDE_HOLD")
    consumer_lane = next(
      (
        lane
        for lane in streams[1]
        if lane.field("op_seq") == l_seq + 1 and _is_opimm_x5(lane.field("instruction"))
      ),
      None,
    )
    if consumer_lane is None:
      unproven.add("NO_CONSUMER")

  consumer = None
  stall = resume = None
  own_wait_edges = peer_hazard_edges = other_stall_edges = 0
  arbitration_edges = post_release_peer_edges = overlap_edges = 0
  if load is not None and consumer_lane is not None:
    c_retire, c_gen, c_seq, c_pc, c_inst, c_data, c_trap = retire_facts(consumer_lane)
    c_fire, c_lane = fire_of(1, c_seq, c_pc, c_inst)
    rd, rs1, imm = c_inst >> 7 & 31, c_inst >> 15 & 31, _imm12(c_inst)
    consumer = {
      "ctx_slot": 1,
      "ctx_generation": c_gen,
      "op_seq": c_seq,
      "pc": c_pc,
      "instruction": c_inst,
      "rs1": rs1,
      "rd": rd,
      "imm": imm,
      "presented_edge": None,
      "own_clear_edge": None,
      "fire_edge": c_fire,
      "fire_lane": c_lane,
      "retire_edge": c_retire,
      "data": c_data,
    }
    load_data = load["data"]
    load_pc = load["pc"]
    load_retire = load["retire_edge"]
    assert isinstance(load_data, int) and isinstance(load_pc, int) and isinstance(load_retire, int)
    if c_gen != load["ctx_generation"]:
      unproven.add("GENERATION_CHANGED")
    if c_data != (load_data + imm) % U32:
      x5_mismatch(1, c_seq, (load_data + imm) % U32, c_data)
    if c_trap or consumer_lane.field("raw_debug_idx") != rd or (c_fire is not None and c_retire < c_fire):
      unproven.add("CONSUMER_NOT_RETIRED")
    if c_pc != load_pc + 4:
      unproven.add("NO_CONSUMER")
    elif load["fire_edge"] is not None:
      presented = next(
        (
          edge
          for edge in range(load["fire_edge"] + 1, dense + 1)
          if edges[edge]["banked"][1]["head_valid"]
          and (edges[edge]["banked"][1]["head_pc"], edges[edge]["banked"][1]["head_inst"]) == (c_pc, c_inst)
        ),
        None,
      )
      own_clear = None
      if presented is None:
        unproven.add("CONSUMER_NOT_PRESENTED")
      else:
        consumer["presented_edge"] = presented
        own_clear = next((edge for edge in range(presented, dense + 1) if not busy(edge, 1)), None)
        if own_clear is None:
          unproven.add("OWN_X5_NOT_TRACKED")
        else:
          consumer["own_clear_edge"] = own_clear
          # The load's own writeback is the only clear: its x5 must have been live, non-trivially,
          # until at most that retirement, and that retirement must precede the peer clear.
          if any(not busy(edge, 1) for edge in range(load["fire_edge"] + 1, own_clear)):
            unproven.add("OWN_X5_NOT_TRACKED")
          if own_clear - load["fire_edge"] <= 1 or own_clear > load_retire:
            unproven.add("OWN_X5_NOT_TRACKED")
          if peer_clear is None or load_retire >= peer_clear:
            unproven.add("PEER_X5_NOT_HELD")
        if c_fire is not None:
          if c_fire < presented:
            unproven.add("CONSUMER_NOT_PRESENTED")
          else:
            epoch = edges[presented]["counters"][1]["fetch_epoch"]
            for edge in range(presented, c_fire + 1):
              sample, counters = edges[edge]["banked"][1], edges[edge]["counters"][1]
              if (
                sample["head_valid"] != 1
                or (sample["head_pc"], sample["head_inst"]) != (c_pc, c_inst)
                or sample["ctx_generation"] != c_gen
                or counters["fetch_epoch"] != epoch
              ):
                unproven.add("HEAD_UNSTABLE")
                break
            overlap_edges = sum(1 for edge in range(presented, c_fire) if busy(edge, 0))
          if busy(c_fire, 1):
            unproven.add("FIRED_WHILE_OWN_BUSY")
          # Scheduler.scala's counted-stall term excludes a Context that issues this edge: a real
          # dispatch fire and an operand-stall sample of the same Context are mutually exclusive.
          if hazard(c_fire, 1):
            unproven.add("CONTRARY_WAIT_CLASS")
          if own_clear is not None and any(busy(edge, 1) for edge in range(own_clear, c_fire)):
            unproven.add("OWN_X5_REBUSY")
        if own_clear is not None and c_fire is not None and c_fire > own_clear:
          # The causal window: B's own combinational clear through the edge its consumer fires.
          for edge in range(own_clear, c_fire):
            if fired_by(edge, 1):
              # A dispatched B lane on a credited hold edge contradicts the stall it claims.
              unproven.add("CONTRARY_WAIT_CLASS")
              other_stall_edges += 1
              continue
            wr, delta = reason(edge, 1)
            if wr in _CONTRARY:
              unproven.add("CONTRARY_WAIT_CLASS")
              other_stall_edges += 1
            elif peer_clear is not None and edge < peer_clear:
              if busy(edge, 0) and wr == _OPERAND and delta == 1:
                peer_hazard_edges += 1
              else:
                other_stall_edges += 1
            elif wr == _OPERAND and delta == 1:
              if busy(edge, 0):
                post_release_peer_edges += 1
              else:
                other_stall_edges += 1
            elif wr in _ARBITRATION and delta == 0:
              arbitration_edges += 1
            else:
              other_stall_edges += 1
          if (
            peer_clear is not None
            and c_fire >= peer_clear
            and (post_release_peer_edges + arbitration_edges != c_fire - peer_clear)
          ):
            unproven.add("MIXED_WINDOW")
        if c_fire is None:
          unproven.add("NO_RESUME")
        elif peer_clear is not None and c_fire >= peer_clear:
          if c_fire - peer_clear > RESUME_LIMIT:
            unproven.add("NO_RESUME")
          elif own_clear is not None:
            stall = {"start_edge": own_clear, "end_edge": peer_clear - 1, "length": peer_clear - own_clear}
            resume = {"edge": c_fire, "lane": c_lane, "op_seq": c_seq, "pc": c_pc, "instruction": c_inst}

  # Context 0's own x5 consumer of the held lw: independent evidence of distinct per-owner data.
  peer_consumer = None
  for lane in streams[0]:
    if lane.field("op_seq") == head_seq + 1 and _is_opimm_x5(lane.field("instruction")):
      p_retire, p_gen, p_seq, p_pc, p_inst, p_data, p_trap = retire_facts(lane)
      p_fire, _ = fire_of(0, p_seq, p_pc, p_inst)
      if p_gen != head_gen:
        unproven.add("GENERATION_CHANGED")
      if p_fire is None or p_retire < p_fire or p_trap:
        unproven.add("CONSUMER_NOT_RETIRED")
      peer_consumer = {
        "op_seq": p_seq,
        "pc": p_pc,
        "instruction": p_inst,
        "fire_edge": p_fire,
        "retire_edge": p_retire,
        "data": p_data,
      }
      break
  if peer_consumer is None:
    unproven.add("NO_CONSUMER")

  # Every own-x5 pair of Context 1: whether its consumer issued and retired strictly inside the hold.
  pairs: list[dict[str, Any]] = []
  stream = streams[1]
  for first, second in pairwise(stream):
    fi, si = first.field("instruction"), second.field("instruction")
    if not (_is_lw_x5(fi) and _is_opimm_x5(si) and second.field("op_seq") == first.field("op_seq") + 1):
      continue
    q_fire, _ = fire_of(1, second.field("op_seq"), second.field("pc"), si)
    if q_fire is None or second.edge_ordinal < q_fire:
      unproven.add("CONSUMER_NOT_RETIRED")
    elif accept < q_fire < deliver and not q_fire < second.edge_ordinal < deliver:
      # A consumer that issued inside the hold is the oldest B operation; it cannot then retire
      # only after the peer cleared. Half the pair inside the hold is a mixed measurement.
      unproven.add("PAIRS_OUTSIDE_HOLD")
    if second.field("ctx_generation") != first.field("ctx_generation"):
      unproven.add("GENERATION_CHANGED")
    q_data, q_load_data, q_imm = (
      second.field("scalar_data_low32"),
      first.field("scalar_data_low32"),
      _imm12(si),
    )
    if q_data != (q_load_data + q_imm) % U32:
      x5_mismatch(1, second.field("op_seq"), (q_load_data + q_imm) % U32, q_data)
    pairs.append(
      {
        "load_op_seq": first.field("op_seq"),
        "load_data": q_load_data,
        "consumer_op_seq": second.field("op_seq"),
        "consumer_pc": second.field("pc"),
        "imm": q_imm,
        "consumer_data": q_data,
        "fire_edge": q_fire,
        "retire_edge": second.edge_ordinal,
        "in_hold": bool(q_fire is not None and accept < q_fire < second.edge_ordinal < deliver),
      }
    )
  pairs_total = len(pairs)
  consumers_in_hold = sum(1 for pair in pairs if pair["in_hold"])
  peer_retired_in_hold = sum(1 for lane in streams[1] if accept < lane.edge_ordinal < deliver)

  c_fire = consumer["fire_edge"] if consumer else None
  own_clear = consumer["own_clear_edge"] if consumer else None
  verdict = "UNPROVEN"
  if not unproven and not violations:
    if (
      c_fire is not None
      and peer_clear is not None
      and c_fire < peer_clear
      and peer_hazard_edges == 0
      and pairs_total > 0
      and consumers_in_hold == pairs_total
    ):
      verdict = "INDEPENDENT"
    elif (
      c_fire is not None
      and peer_clear is not None
      and own_clear is not None
      and c_fire >= peer_clear
      and other_stall_edges == 0
      and peer_hazard_edges == peer_clear - own_clear
      and arbitration_edges == c_fire - peer_clear
      and c_fire - peer_clear <= RESUME_LIMIT
    ):
      verdict = "FALSE_DEPENDENCY"
    else:
      unproven.add("MIXED_WINDOW")

  head_out = {
    "ctx_slot": head_ctx,
    "ctx_generation": head_gen,
    "op_seq": head_seq,
    "subop_id": head.get("subop_id"),
    "pc": head_pc,
    "instruction": head_inst,
    "rd": head_inst >> 7 & 31,
    "data": head_data,
    "accept_completion_edge": accept,
    "deliver_to_core_edge": deliver,
    "retire_edge": head_retire,
  }
  if type(head_out["subop_id"]) is not int:
    _fail("malformed held-head witness")
  return {
    "verdict": verdict,
    "unproven": sorted(unproven),
    "violations": violations,
    "head": head_out,
    "peer_x5": {
      "ctx_slot": 0,
      "ctx_generation": head_gen,
      "busy_first_edge": peer_busy_first,
      "clear_edge": peer_clear,
    },
    "load": load,
    "consumer": consumer,
    "peer_consumer": peer_consumer,
    "overlap_edges": overlap_edges,
    "own_wait_edges": own_wait_edges,
    "peer_hazard_edges": peer_hazard_edges,
    "other_stall_edges": other_stall_edges,
    "arbitration_edges": arbitration_edges,
    "post_release_peer_edges": post_release_peer_edges,
    "stall": stall,
    "resume": resume,
    "pairs": pairs,
    "pairs_total": pairs_total,
    "consumers_in_hold": consumers_in_hold,
    "peer_retired_in_hold": peer_retired_in_hold,
    "probe_edges": dense,
    "issue_sha256": probe["sha"],
  }


def replay_banked_register(directory: Path, report: dict[str, Any], cycles: int) -> dict[str, Any]:
  """Recompute the sealed witness from the pinned raw bytes; any difference is rejected."""
  raw = directory / "rtl/issue_raw.jsonl"
  recorded = report.get("banked_register")
  pin = report.get("issue_raw_sha256")
  if not isinstance(recorded, dict) or not isinstance(pin, str):
    _fail("capture report has no sealed banked-register witness")
  records = report.get("retire_records")
  if not isinstance(records, dict):
    _fail("capture report has no retirement stream receipt")
  try:
    lanes = read_retirements(directory / "retirements.jsonl", receipt=records)
  except ValueError as exc:
    raise ValueError(f"banked_register: {str(exc).removeprefix('T02: ')}") from exc
  status = report.get("bp_status", {})
  count = status.get("0", status.get(0)) if isinstance(status, dict) else None
  if not isinstance(count, dict):
    _fail("capture report has no sealed capture window")
  head = check_retire_head(raw, cycles, lanes)
  if head != report.get("retire_head"):
    _fail("rederived T09 head differs from the sealed capture report")
  posedge = count.get("posedge_count")
  if type(posedge) is not int:
    _fail("capture report has no integer posedge_count")
  witness = check_banked_register(raw, lanes, head, posedge_count=posedge)
  if head["issue_sha256"] != witness["issue_sha256"]:
    _fail("T09 and banked witnesses parsed different issue bytes")
  if witness["issue_sha256"] != pin:
    _fail("issue stream does not match the sealed capture report")
  if witness != recorded:
    _fail("recomputed banked-register witness differs from the sealed capture report")
  return witness
