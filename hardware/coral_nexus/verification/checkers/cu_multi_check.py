"""Authenticate CU per-instance accepted work and closure on one cold P1 window.

Tile-wide service and frontend buses occur once, on row zero. All instance
rows for an edge are simultaneous. Only the intersection of effective PE
accepts is a concurrency witness; E2, retirement and busy are not substitutes.
"""

from __future__ import annotations

import hashlib
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path

from hardware.coral_nexus.verification.checkers.cu_closure import check_success
from hardware.coral_nexus.verification.checkers.cu_edges_check import (
  CaptureError,
  Counts,
  events,
  fail,
  owner_key,
  uint,
)
from hardware.coral_nexus.verification.checkers.cu_execution_check import (
  _bind,
  _cover,
  _missing,
  _pair_requests,
  _post,
)
from hardware.coral_nexus.verification.checkers.cu_multi_program import (
  Chain,
  Parent,
  Phase,
  _modes,
  bind_phase,
  decode_tss,
  replay_instructions,
)
from hardware.coral_nexus.verification.checkers.cu_n1_check import _check_services
from hardware.coral_nexus.verification.checkers.cu_pipeline_check import check_pipeline
from pipeline_validator.package import PackageError
from pipeline_validator.package.cu_operand import operand_stream

_CLASS = {"seed": 4, "mac": 5, "drain": 6}
_INSTANCE = frozenset(
  (
    "run",
    "edge",
    "tile",
    "instance",
    "owner",
    "phase_generation",
    "logical_slot",
    "chains",
    "bank_live",
    "d_valid",
    "l_fire",
    "L",
    "operand",
    "d_ready",
    "D",
    "conflict",
    "compute",
    "pipeline",
  )
)
_TILE = _INSTANCE.union(
  (
    "entries",
    "transport",
    "vector",
    "helper",
    "terminal",
    "phase_signal",
    "frontend",
    "closure",
    "active_mask",
    "release_mask",
    "busy_mask",
    "commit_mask",
    "flag_mask",
  )
)
_D_WORD = frozenset(("move_key", "logical_chain", "am_bank", "row", "column", "row_beat", "data"))
_BANK = frozenset(
  ("logical_chain", "am_bank", "move_key", "end", "closing", "published", "terminal_ack", "settled")
)
_WRITEBACK = frozenset(("stage", "tag", "rob_key", "write", "data"))
_RESPONSE = _WRITEBACK.union(("child", "last"))


def _window(rows: list[dict], first: int, last: int, n: int) -> list[dict]:
  if not rows or len(rows) != (last - first + 1) * n:
    _missing("incomplete physical edge window")
  common = []
  seen = 0
  run = rows[0]["run"]
  for j, row in enumerate(rows):
    p = uint(row, "instance", 2)
    if (
      p >= n
      or seen & (1 << p)
      or uint(row, "edge", 32) != first + j // n
      or uint(row, "tile") != 0
      or row["run"] != run
      or row.keys() != (_INSTANCE if p else _TILE)
    ):
      fail("foreign, malformed, repeated or displaced physical row")
    if not p:
      common.append(row)
    seen = (seen | (1 << p)) if (j + 1) % n else 0
  return common


def _tag_key(tag: int) -> tuple[int, int, int]:
  # NativeRobIdentity.pack: C2 slot, ROB slot/generation, op_seq, Context generation.
  # Only use the decoded triple to join the architectural stream. Every physical
  # event below must keep all 64 bits, including ROB slot and slot generation.
  return tag & 1, tag >> 45, (tag >> 13) & 0xFFFFFFFF


def _frontend(
  row: dict, phases: dict[int, Phase], tags: dict[int, Parent], drains: dict[tuple[int, ...], Parent]
) -> None:
  edge = row["edge"]
  seen = set()
  for e in events(row, "frontend"):
    stage = e["stage"]
    ctx = uint(e, "ctx_slot", 1)
    phase = phases[ctx]
    if stage == "wait_success":
      wait = phase.waits.get(uint(e, "logical_slot"))
      if (
        not phase.stream
        or wait is None
        or "success" in wait
        or edge < wait["action"]["published"]
        or uint(e, "ctx_generation", 16) != phase.grant.context.ctx_generation
        or uint(e, "frame_generation") != wait["action"]["frame_generation"]
        or uint(e, "incarnation") != wait["action"]["incarnation"]
      ):
        fail("stale, premature or unissued WAIT success")
      wait["success"] = edge
      continue
    lane = uint(e, "lane", 4)
    if (stage, lane) in seen:
      fail("duplicate frontend lane")
    seen.add((stage, lane))
    if stage == "rv_done":
      key = (ctx, uint(e, "ctx_generation", 16), uint(e, "op_seq", 32))
      parent = drains.pop(key, None)
      if parent is None or parent.retired != edge or parent.written != parent.children:
        fail("drain retirement missing, repeated or before all vector children")
      parent.delivered = edge
      continue
    tag = uint(e, "tag")
    if stage == "e2":
      if tag in tags or phase.next_parent == len(phase.parents):
        fail("duplicate or extra E2 parent")
      parent = phase.parents[phase.next_parent]
      matrix = parent.matrix
      binding = matrix.binding
      chain = phase.chains[binding.chain]
      if (
        not chain.entry["accepted"] < edge <= parent.retired
        or chain.ended
        or _tag_key(tag) != (ctx, phase.grant.context.ctx_generation, matrix.op_seq)
        or uint(e, "armed", 1) != 1
        or uint(e, "operation", 5) != parent.operation
        or uint(e, "operand_group", 1) != parent.group
        or uint(e, "instance_mask", 4) != 1 << binding.instance
        or uint(e, "am_bank", 1) != binding.bank
        or uint(e, "move_key", 32) != chain.entry["move_key"]
      ):
        fail(f"unauthorized E2 owner, selector or route at edge {edge}")
      phase.next_parent += 1
      parent.tag, parent.accepted = tag, edge
      tags[tag] = parent
      if matrix.step == "drain":
        drains[_tag_key(tag)] = parent
    elif stage == "mode":
      if tag not in tags:
        fail("mode check without E2")
      parent = tags[tag]
      matrix = parent.matrix
      if (
        parent.checked
        or edge <= parent.accepted
        or uint(e, "accepted", 1) != 1
        or uint(e, "mt_index", 4) != matrix.mt
        or _modes().get((uint(e, "mtype", 32), uint(e, "vtype", 32))) != matrix.mode
        or (
          matrix.step == "drain" and decode_tss(uint(e, "drain_row", 32)) != (matrix.mt, matrix.drain_row)
        )
      ):
        fail("rejected, repeated or mismatched matrix mode/row")
      parent.checked = edge
    else:
      fail("unknown frontend event")
    if (
      lane >= 4
      or _tag_key(tag)[0] != ctx
      or uint(e, "pc", 32) != parent.pc
      or uint(e, "class", 4) != _CLASS[matrix.step]
    ):
      fail("E2 or mode lane differs from retired matrix instruction")


def _mask(tn: int, block: int) -> int:
  # W3 BF16 TK2: each of four blocks accepts 2 rows x 8 columns per strip,
  # with four byte enables per cell. The odd blocks take the high TN half.
  cols = min(8, max(0, tn - 8 * (block & 1)))
  half = (1 << (4 * cols)) - 1
  return (half << 32) | half


def _compute(
  edge: int, events_in: list[dict], chains: dict[int, Chain], tags: dict[int, Parent], counts: Counts
) -> None:
  blocks = 0
  for e in events_in:
    parent = tags.get(uint(e, "tag"))
    chain = chains.get(parent.matrix.binding.chain) if parent else None
    if (
      parent is None
      or chain is None
      or parent.matrix.binding != chain.binding
      or parent.matrix.step != "mac"
    ):
      fail("PE beat lacks its own accepted MAC parent")
    block, strip = uint(e, "pe_block", 2), uint(e, "strip", 2)
    mask = uint(e, "mask")
    lanes = uint(e, "valid_lanes", 32)
    if (
      e["stage"] != "bf16_pe_accept"
      or blocks & (1 << block)
      or parent.strips[block] != strip
      or parent.pushed != parent.children
      or parent.vmert
      or uint(e, "mt_index", 4) != 4 * chain.binding.bank
      or not lanes
      or mask != _mask(parent.tn, block)
      or mask.bit_count() != lanes * 2
    ):
      fail(f"duplicate, stale or incorrectly masked PE work at edge {edge}")
    blocks |= 1 << block
    parent.strips[block] += 1
    if block == 0 and strip == 3:
      # The leading block's final strip consumes the physical RS group (cntCr).
      # Other blocks can still be processing that tag after the dequeue.
      parent.final_leading_strip = edge
    parent.pairs += lanes
    counts.add("m_fires")
    counts.add("m_valid_lanes", lanes)
    chain.macs[edge] = chain.macs.get(edge, 0) + lanes


def _complete_mac(parent: Parent) -> bool:
  return all(strips == (4 if _mask(parent.tn, b) else 0) for b, strips in enumerate(parent.strips))


@dataclass
class _Instance:
  rs: deque[tuple[int, int]] = field(default_factory=deque)
  awaiting_vmert: deque[int] = field(default_factory=deque)
  vmert: deque[int] = field(default_factory=deque)
  # RS -> readout and readout -> RVV are distinct FIFOs. The same ROB slot
  # can be recycled, so keep the complete parent tag and child at both hops.
  requests: deque[tuple[int, int, int, int]] = field(default_factory=deque)
  drain: deque[tuple[int, int, int, int]] = field(default_factory=deque)
  draining: Chain | None = None
  chains: dict[int, Chain] = field(default_factory=dict)
  holding: bool = False
  sent: list[int] = field(default_factory=lambda: [0] * 16)

  def word(self, edge: int, item: dict, chain: Chain) -> None:
    """One accepted raw D beat. Prefetch can precede the VTMV for its row."""
    if (
      self.draining is not chain
      or item.keys() != _D_WORD
      or uint(item, "move_key", 32) != chain.entry["move_key"]
      or uint(item, "logical_chain", 6) != chain.binding.chain
      or uint(item, "am_bank", 1) != chain.binding.bank
    ):
      fail("D without a matching active drain identity")
    row, col = uint(item, "row", 4), uint(item, "column", 4)
    beat = uint(item, "row_beat", 8)
    words = chain.drain_words[row]
    if beat != 16 * row + col or col != len(words):
      fail("missing, repeated or reordered D column")
    if col >= 8 and self.sent[row] < 2:
      fail("D overwrote an undelivered half-row")
    words.append(uint(item, "data", 32))
    chain.drain_edges[edge] = beat

  def _response(self, edge: int, item: dict, chain: Chain, parent: Parent) -> None:
    row = parent.matrix.drain_row
    tag, key = item["tag"], uint(item, "rob_key", 32)
    if row is None:
      fail("drain response for a non-drain parent")
    if item["stage"] == "writeback":
      child = parent.written
      if (
        not self.drain
        or self.drain[0][:3] != (tag, child, key)
        or self.drain[0][3] >= edge
        or child >= parent.popped
      ):
        fail("dropped, reordered or duplicate vector drain writeback")
      self.drain.popleft()
      parent.written += 1
    else:
      child = uint(item, "child", 2)
      if (
        not self.requests
        or self.requests[0][:3] != (tag, child, key)
        or self.requests[0][3] >= edge
        or uint(item, "last", 1) != int(child == parent.children - 1)
        or child != self.sent[row]
      ):
        fail("drain response differs from accepted Zvt request")
      self.holding = item["stage"] == "drain_hold"
      if not self.holding:
        self.requests.popleft()
        self.drain.append((tag, child, key, edge))
        self.sent[row] += 1
    # No same-edge bypass from MT. Check the actual 128-bit response and
    # serialized write against the four previously staged words, in lane order.
    start = child * 4
    data = item["data"]
    data_fields = _WRITEBACK if item["stage"] == "writeback" else _RESPONSE
    if (
      data_fields != item.keys()
      or not uint(item, "write", 1)
      or not isinstance(data, list)
      or len(data) != 4
      or any(type(word) is not int for word in data)
      or chain.drain_edges.get(edge) == 16 * row + start + 3
      or data != chain.drain_words[row][start : start + 4]
    ):
      fail("drain payload differs from previously staged D words")

  def check(self, edge: int, items: list[dict], tags: dict[int, Parent]) -> tuple[int, int]:
    commits: dict[str, int] = {}
    source: dict[int, tuple[int, int]] = {}
    flags: dict[int, tuple[int, int]] = {}
    seen: set[tuple[str, int]] = set()
    for item in items:
      stage = item["stage"]
      tag = uint(item, "tag")
      parent = tags.get(tag)
      chain = self.chains.get(parent.matrix.binding.chain) if parent else None
      if (
        parent is None
        or not parent.checked
        or chain is None
        or 0 < chain.ended <= edge
        or parent.matrix.binding != chain.binding
      ):
        fail(f"{stage} without matching checked parent on this instance at edge {edge}")
      step = parent.matrix.step
      lane = 0
      if stage in ("rs_push", "rs_pop"):
        lane = uint(item, "lane", 2)
        child = uint(item, "child", 2)
        if stage == "rs_push":
          if (
            child != parent.pushed
            or child >= parent.children
            or chain.dispatch_index >= len(chain.parents)
            or chain.parents[chain.dispatch_index] is not parent
          ):
            fail("missing, duplicated or reordered child dispatch")
          parent.pushed += 1
          if parent.pushed == parent.children:
            chain.dispatch_index += 1
          self.rs.append((tag, child))
        else:
          if not self.rs or self.rs.popleft() != (tag, child) or parent.popped != child:
            fail("Zvt consumed the wrong RS entry")
          rob_key = uint(item, "rob_key", 32)
          if (
            rob_key & 1 != tag & 1
            or uint(item, "am_bank", 1) != chain.binding.bank
            or uint(item, "move_key", 32) != chain.entry["move_key"]
          ):
            fail("RS child owner, bank or transaction differs from E2")
          if step == "mac" and (uint(item, "vl", 8) != parent.tn or parent.final_leading_strip != edge):
            fail("MAC extent or final leading strip differs from RS dequeue")
          if step == "drain":
            if lane != 0 or uint(item, "row", 8) != parent.matrix.drain_row:
              fail("drain selected a different row or lane")
            if self.draining is None:
              if any(p.matrix.step != "drain" and not p.vmert for p in chain.parents):
                fail("drain started before final matrix commit")
              self.draining = chain
            elif self.draining is not chain:
              fail("two AM readout streams share one instance")
            self.requests.append((tag, child, rob_key, edge))
          parent.popped += 1
          if step != "drain" and parent.popped == parent.children:
            self.awaiting_vmert.append(tag)
      elif stage in ("drain", "drain_hold", "writeback"):
        self._response(edge, item, chain, parent)
        if stage == "drain_hold":
          stage = "drain"  # One response port, held or accepted, never both.
      elif stage in ("vmert", "commit", "settle"):
        commits[stage] = tag
        if stage == "vmert":
          if (
            step == "drain"
            or parent.vmert
            or parent.popped != parent.children
            or (step == "mac" and not _complete_mac(parent))
            or not self.awaiting_vmert
            or self.awaiting_vmert.popleft() != tag
          ):
            fail("early or repeated VMERT completion")
          parent.vmert = edge
          self.vmert.append(tag)
      elif stage == "retire":
        if not self.vmert or self.vmert.popleft() != tag or parent.delivered:
          fail("VMERT serializer lost or reordered a parent")
        parent.delivered = edge
      elif stage in ("fpexp", "flags"):
        lane = uint(item, "pe_block", 2)
        bits = uint(item, "bits", 5)
        # The registered arrived bit changes *after* the VMERT edge. A flag
        # on that edge is legal, one waiting for the later serializer is not.
        if not bits or step != "mac" or not parent.strips[lane] or 0 < parent.vmert < edge:
          fail("flag delta without active PE work")
        if stage == "fpexp" and uint(item, "ctx_slot", 1) != tag & 1:
          fail("flag owner differs from physical parent")
        (source if stage == "fpexp" else flags)[lane] = tag, bits
        parent.flags |= bits
      else:
        fail(f"unknown physical stage {stage}")
      if (stage, lane) in seen:
        fail("duplicate physical lane on one edge")
      seen.add((stage, lane))
    if self.holding and ("drain", 0) not in seen:
      fail("held drain response disappeared under backpressure")
    if commits and (commits.keys() != {"vmert", "commit", "settle"} or len(set(commits.values())) != 1):
      fail("VMERT, exported commit and settlement lane disagree")
    if source != flags:
      fail("lost, spurious or altered per-block flag delivery")
    return int(bool(commits)), sum(1 << b for b in flags)

  def closed(self) -> bool:
    return not (self.rs or self.awaiting_vmert or self.vmert or self.requests or self.drain)


def _check_slot(row: dict, pipe: _Instance, releasing: bool, busy: int) -> None:
  """Check both resident routes, including a closed bank awaiting WAIT/recycle."""
  live = present = 0
  for chain in pipe.chains.values():
    bank = chain.binding.bank
    present |= 1 << bank
    if chain.parents[0].popped and row["edge"] <= chain.entry["published"]:
      live |= 1 << bank
    _check_bank(row, chain, releasing, busy)
    if chain.ended == row["edge"]:
      if pipe.draining is not chain or not pipe.closed() or any(sent != 4 for sent in pipe.sent):
        fail("END with pending RS, staging or response entries")
      pipe.sent = [0] * 16
      pipe.draining = None
  if any(state is not None and not present & (1 << i) for i, state in enumerate(row["chains"])):
    fail("undeclared AM route")
  if row["bank_live"] != live:
    fail("physical AM lifetime differs from seed admission through W6")


def _check_bank(row: dict, chain: Chain, releasing: bool, busy: int) -> None:
  edge, binding = row["edge"], chain.binding
  # Route metadata survives the terminal until reuse or phase release.
  state = row["chains"][binding.bank]
  published = chain.entry["published"]
  if (
    not isinstance(state, dict)
    or state.keys() != (_BANK | {"op_seq"} if uint(state, "end", 1) else _BANK)
    or uint(state, "logical_chain", 6) != binding.chain
    or uint(state, "am_bank", 1) != binding.bank
    or uint(state, "move_key", 32) != chain.entry["move_key"]
    or uint(state, "closing", 1) != int(bool(chain.ended))
    or uint(state, "terminal_ack", 1) != int(edge == published)
    or uint(state, "published", 1) != int(edge > published)
  ):
    fail("chain/AM mapping or incarnation changed")
  settled = uint(state, "settled", 1)
  if state["end"]:
    if (
      chain.ended
      or uint(state, "op_seq", 32) != chain.end_seq
      or edge > chain.end_retired
      or edge >= chain.entry["published"]
      or not settled
      or busy & (1 << binding.instance)
      or any(not p.delivered for p in chain.parents)
    ):
      fail("missing or wrong END before W6")
    chain.ended = edge
  if releasing:
    if not chain.ended or not settled or busy & (1 << binding.instance) or chain.entry["published"] > edge:
      fail("phase released before all own obligations closed")


def _simultaneous_return(edge: int, commit_mask: int, flag_mask: int) -> dict | None:
  # Four PE blocks share one instance. Preserve every block for conservation,
  # but count its physical instance only once for cross-instance coverage.
  flag_instances = 0
  for p in range((flag_mask.bit_length() + 3) // 4):
    if flag_mask & (0xF << (4 * p)):
      flag_instances |= 1 << p
  if commit_mask.bit_count() < 2 and flag_instances.bit_count() < 2:
    return None
  return {
    "edge": edge,
    "commit_mask": commit_mask,
    "flag_mask": flag_mask,
    "flag_instances": flag_instances,
  }


def _physical(
  rows: list[dict], common: list[dict], phases: dict[int, Phase], n: int, counts: Counts
) -> dict:
  tags: dict[int, Parent] = {}
  drains: dict[tuple[int, ...], Parent] = {}
  instances = [_Instance() for _ in range(n)]
  returns: list[dict] = []
  opens: dict[int, list[Chain]] = {}
  for phase in phases.values():
    for chain in phase.chains.values():
      opens.setdefault(chain.entry["accepted"] + 1, []).append(chain)
  for index, tile in enumerate(common):
    edge = tile["edge"]
    active, releasing = uint(tile, "active_mask", 2), uint(tile, "release_mask", 2)
    busy = uint(tile, "busy_mask", n)
    leased: dict[int, tuple[Phase, int]] = {}
    expected_active = 0
    for ctx, phase in phases.items():
      if phase.entry["accepted"] >= edge or phase.released:
        continue
      expected_active |= 1 << ctx
      for slot, p in enumerate(phase.grant.instances):
        if p in leased:
          fail("overlapping grants to one physical instance")
        leased[p] = phase, slot
      if releasing & (1 << ctx):
        phase.released = edge
    if active != expected_active or releasing & ~active:
      fail("missing, early or repeated group release")
    _frontend(tile, phases, tags, drains)
    for new in opens.get(edge, ()):
      slots = instances[new.binding.instance].chains
      old = next((c for c in slots.values() if c.binding.bank == new.binding.bank), None)
      if old is not None:
        wait = leased[new.binding.instance][0].waits[old.entry["logical_slot"]]
        if not old.ended or wait["success"] >= new.entry["accepted"]:
          fail("AM bank recycled before successful WAIT")
        del slots[old.binding.chain]
      slots[new.binding.chain] = new
    commit_mask = flag_mask = 0
    for j in range(index * n, (index + 1) * n):
      row = rows[j]
      p = row["instance"]
      if uint(row, "conflict", 1):
        fail("ambiguous route or mapping")
      pipeline, compute = events(row, "pipeline"), events(row, "compute")
      loads, operands = events(row, "L"), events(row, "operand")
      if len(loads) != uint(row, "l_fire", 1):
        fail("L beat count differs from RAM write enable")
      if (loads or operands) and (p not in leased or not leased[p][0].stream):
        fail("operand work without a granted stream instance")
      if not isinstance(row["chains"], list) or len(row["chains"]) != 2:
        fail("missing or malformed bank routes")
      live = uint(row, "bank_live", 2)
      d_valid, d_ready = uint(row, "d_valid", 1), uint(row, "d_ready", 1)
      words = events(row, "D")
      if len(words) != (d_valid & d_ready):
        fail("D beat count differs from MT-to-staging handshake")
      work = bool(pipeline or compute or d_valid)
      if p not in leased:
        if any(b is not None for b in row["chains"]) or any(
          row[k] is not None for k in ("owner", "phase_generation", "logical_slot")
        ):
          fail("ungranted instance claims an owner")
        if work or live or busy & (1 << p):
          fail("unowned physical work")
        continue
      phase, slot = leased[p]
      if (
        owner_key(row["owner"]) != owner_key(phase.entry["owner"])
        or uint(row, "phase_generation") != phase.grant.phase_generation
        or uint(row, "logical_slot", 1) != slot
      ):
        fail("grant owner, phase or slot changed while live")
      pipe = instances[p]
      closing = phase.released == edge
      _check_slot(row, pipe, closing, busy)
      for op in operands:
        if op["stage"] == "hold" and (
          len(pipe.rs) < 4 or any(pipe.rs[k] != (op["tag"], k) for k in range(4))
        ):
          fail("operand stall without its four live MAC RS children")
      if (work or busy & (1 << p)) and not any(not c.ended for c in pipe.chains.values()):
        fail("physical work outside a live chain")
      if (work or not pipe.closed()) and not busy & (1 << p):
        fail("physical work on an instance reported idle")
      if compute:
        for event in compute:
          parent = tags.get(uint(event, "tag"))
          mac = pipe.chains.get(parent.matrix.binding.chain) if parent else None
          if mac is None or mac.ended or not mac.parents[0].vmert or pipe.draining is mac:
            fail("MAC without a committed seed or after drain started")
          if not phase.stream and ("a" in event or "b" in event):
            fail("stream operand payload on a non-stream MAC")
        _compute(edge, compute, pipe.chains, tags, counts)
      if d_valid and not pipe.draining:
        fail("MT read before first accepted drain request")
      if words:
        if pipe.draining is None:
          fail("D without active drain identity")
        pipe.word(edge, words[0], pipe.draining)
        counts.add("d_fires")
      if pipeline or pipe.holding:
        committed, flags = pipe.check(edge, pipeline, tags)
        commit_mask |= committed << p
        flag_mask |= flags << (4 * p)
      if closing and (not pipe.closed() or pipe.draining is not None):
        fail("phase released with pending RS, staging or response entries")
    if commit_mask != uint(tile, "commit_mask", n) or flag_mask != uint(tile, "flag_mask", 4 * n):
      fail("missing simultaneous commit or flag lane")
    if (commit_mask or flag_mask) and (witness := _simultaneous_return(edge, commit_mask, flag_mask)):
      returns.append(witness)
  if drains or any(not p.released or p.next_parent != len(p.parents) for p in phases.values()):
    _missing("missing E2, drain retirement or phase release")
  for phase in phases.values():
    _release_fence(phase.released, phase.stop_retired, phase.chains)
  return {"accepted_parents": len(tags), "simultaneous_returns": returns}


def _release_fence(released: int, stop: int, chains: dict[int, Chain]) -> None:
  # END has already certified each drain and its engine obligations. W6
  # acceptance of the last terminal is the release edge, not a later gap in
  # this or a peer Task's vector postprocessing.
  if released >= stop:
    fail("phase held through or after STOP retirement")
  if released != max(chain.entry["published"] for chain in chains.values()):
    fail("phase did not release at final W6 chain publication")


def _chain_report(chain: Chain, pairs: int, flags: int, last_tn: int) -> dict:
  if any(len(words) != 16 for words in chain.drain_words):
    fail("incomplete D row coverage")
  macs = [p for p in chain.parents if p.matrix.step == "mac"]
  if not macs or macs[-1].tn != last_tn or any(p.tn != 16 for p in macs[:-1]):
    fail("MAC tail location differs from the independent chain reference")
  observed = 0
  last_commit = 0
  for p in chain.parents:
    if not p.delivered or p.popped != p.children or not p.checked or p.checked >= chain.ended:
      fail("incomplete physical parent at chain END")
    if p.matrix.step != "drain":
      if not last_commit < p.vmert <= p.delivered <= p.retired:
        fail("VMERT order or retirement does not match physical commit")
      last_commit = p.vmert
    if p.matrix.step == "mac" and p.pairs != p.tn * 16 * 2:
      fail("MAC useful pair count differs from audited extent")
    observed |= p.flags
  if observed != flags or sum(chain.macs.values()) != pairs:
    fail("chain flags or effective MAC pairs differ from independent oracle")
  return {
    "logical_chain": chain.binding.chain,
    "logical_slot": chain.binding.logical_slot,
    "instance": chain.binding.instance,
    "am_bank": chain.binding.bank,
    "physical_mt_index": 4 * chain.binding.bank,
    "entry": chain.entry,
    "end": chain.ended,
    "pairs": pairs,
    "flags": observed,
    "mac_edges": list(chain.macs),
    "d_edges": list(chain.drain_edges),
    "parents": [
      {
        "step": p.matrix.step,
        "operation": p.operation,
        "operand_group": p.group,
        "mode": p.matrix.mode,
        "drain_row": p.matrix.drain_row,
        "op_seq": p.matrix.op_seq,
        "pc": p.pc,
        "tag": p.tag,
        "mt_index": p.matrix.mt,
        "tn": p.tn,
        "e2": p.accepted,
        "checked": p.checked,
        "vmert": p.vmert or None,
        "delivered": p.delivered,
        "retired": p.retired,
        "pairs": p.pairs,
        "flags": p.flags,
      }
      for p in chain.parents
    ],
  }


def _intersection(chains: list[Chain], n: int) -> list[dict]:
  if n == 2 and len(chains) == 1:
    return []  # A single pinned Task has quota one, not a concurrency obligation.
  if len(chains) != 2 or chains[0].binding.instance == chains[1].binding.instance:
    fail("concurrency requires two distinct physical instances")
  if n == 2 and chains[0].binding.grant.task_key == chains[1].binding.grant.task_key:
    fail("N2 requires two different Task identities")
  if n == 3 and (
    chains[0].binding.grant != chains[1].binding.grant
    or chains[0].binding.chain == chains[1].binding.chain
    or len({p.matrix.mt for chain in chains for p in chain.parents}) != 1
  ):
    fail("N3 requires one Task with two same-mt chains")
  hits = sorted(chains[0].macs.keys() & chains[1].macs.keys())
  if not hits:
    _missing("no same-DUT-edge useful MAC intersection")
  return [
    {
      "edge": edge,
      "instances": [
        {
          "instance": c.binding.instance,
          "ctx_slot": c.binding.grant.context.ctx_slot,
          "phase_generation": c.binding.grant.phase_generation,
          "logical_chain": c.binding.chain,
          "valid_lanes": c.macs[edge],
        }
        for c in chains
      ],
    }
    for edge in hits
  ]


def _drain_fence(
  stores: list[dict], chains: dict[int, Chain], *, start: int, block_bytes: int, row_bytes: int
) -> None:
  """Bind a physical store span to the retired row of its own chain, never a peer's row."""
  drains = {
    (ordinal, p.matrix.drain_row): p
    for ordinal, chain in chains.items()
    for p in chain.parents
    if p.matrix.step == "drain"
  }
  last_mac = {ordinal: max(chain.macs) for ordinal, chain in chains.items()}
  for store in stores:
    ordinal, offset = divmod(store["offset"] - start, block_bytes)
    row, misaligned = divmod(offset, row_bytes)
    parent = drains.pop((ordinal, row), None)
    if parent is None or misaligned or store["length"] != row_bytes:
      fail("drain store lacks a distinct complete matrix row")
    chain = chains[ordinal]
    if not last_mac[ordinal] < parent.delivered < store["accepted"]:
      fail("drain store request before own row retirement")
    if not store["accepted"] < store["closed"] < chain.ended < chain.entry["published"]:
      fail("drain store response did not close before END")
    if (
      chain.end_seq is None
      or parent.narrow_seq is None
      or parent.store_seq != store["op_seq"]
      or not parent.matrix.op_seq < parent.narrow_seq < store["op_seq"] < chain.end_seq
    ):
      fail("drain store does not match its retired vse16.v")
    store.update(
      logical_chain=ordinal,
      drain_row=row,
      rv_done=parent.delivered,
      narrow_seq=parent.narrow_seq,
      chain_end=chain.ended,
    )
  if drains:
    _missing("unwritten retired matrix rows")


def _vectors(
  rows: list[dict], moves: list[dict], phase: Phase, kernel: dict, base: int, progress: dict, row_bytes: int
) -> dict:
  """TK2 preload, per-chain drain stores and postprocessing use different Frame spans."""
  inputs = [m for m in moves if m["inbound"]]
  outputs = [m for m in moves if not m["inbound"]]
  if len(inputs) != (6 if phase.stream else 2) or len(outputs) != 1 or len({m["name"] for m in moves}) != 3:
    fail("expected exactly one full transfer per sealed view")
  y = outputs[0]
  ready = max(c.entry["published"] for c in phase.chains.values())
  scratch = [r for r in kernel["frame_envelope"]["regions"] if r["kind"] == "scratch"]
  accesses = [{**v, "offset": v["address"] - base} for v in rows]
  matrix = [v for v in accesses if v["accepted"] <= ready]
  post = [v for v in accesses if v["accepted"] > ready]
  count = len(phase.chains)
  for m in () if phase.stream else inputs:
    size = m["length"] // count
    for ordinal, chain in phase.chains.items():
      start = m["frame_offset"] + ordinal * size
      reads = [v for v in matrix if not v["write"] and start <= v["offset"] < start + size]
      _cover(reads, start, size, m["name"])
      if reads[0]["accepted"] <= m["published"] or reads[-1]["closed"] >= max(chain.macs):
        fail("operand access outside own inbound-to-PE window")
  stores = [v for v in matrix if v["write"]]
  if not stores or not any(
    r["offset"] == stores[0]["offset"] and r["size_bytes"] == y["length"] for r in scratch
  ):
    fail("missing distinct C drain region")
  start = stores[0]["offset"]
  _cover(stores, start, y["length"], "C drain")
  _drain_fence(stores, phase.chains, start=start, block_bytes=y["length"] // count, row_bytes=row_bytes)
  for v in matrix:
    if not v["write"] and not any(
      m["frame_offset"] <= v["offset"] < m["frame_offset"] + m["length"] for m in inputs
    ):
      fail("matrix operand read outside sealed inputs")
  stripes = [s for s in progress["memory_spans"] if s["op"] == "vle32.v" and s["count"] > 1]
  if len(stripes) != 1:
    fail("ambiguous FP32 stripe in audited matrix program")
  return {"drain_stores": stores, "postprocessing": _post(post, y, ready, scratch, stripe=stripes[0])}


def _drain_digest(chains: dict[int, Chain]) -> str:
  # The CU runner loads the independent oracle before grading. Check C, not
  # only post-ReLU Y, which can hide a misplaced negative column.
  from bitwise_rvv_fp32 import vfncvtbf16_f_f_w
  from vme_kernel_scenarios import bf16_bytes

  digest = hashlib.sha256()
  for i in range(len(chains)):
    for words in chains[i].drain_words:
      digest.update(bf16_bytes(vfncvtbf16_f_f_w(words).lanes))
  return digest.hexdigest()


def check_multi(
  rows: list[dict],
  window: dict,
  *,
  instances: int,
  kernels: dict,
  cases: dict,
  programs: dict,
  progress: dict,
  external: list[dict],
  retirements: Path,
  injection: dict | None = None,
) -> dict:
  """Grade a normal/passive pair authenticated by read_pair(instances=...)."""
  try:
    first = uint(window, "first_edge", 32)
    last = uint(window["status"]["0"], "posedge_count", 32)
    if instances not in (2, 3) or (instances == 3 and len(cases) != 1):
      fail("unsupported T007 physical configuration or owner count")
    stream = any(operand_stream(kernels[c]["setup_policy"]) for c in cases)
    if stream and (instances != 3 or set(cases) != {0}):
      fail("the operand stream witness requires N3 and only Context zero")
    if not stream and injection:
      fail("unscheduled injection on a multi-instance workload")
    common = _window(rows, first, last, instances)
    work = {ctx: case.pairs for ctx, case in cases.items()}
    facts = _check_services(common, window["admissions"], work=work, outcome="done", multi=True)
    if (facts["holds"] and not stream) or any(uint(r, "ctx_slot") not in cases for r in external):
      fail("unsolicited vector hold or foreign external request")
    outputs = {
      f"ctx{ctx}_{name}": hashlib.sha256(data).hexdigest()
      for ctx, case in cases.items()
      for name, data in case.outputs.items()
    }
    flags = events(window, "flags")
    if window["outputs"] != outputs or len(flags) != len(cases):
      fail("terminal output or flag coverage differs from reference")
    for snapshot in flags:
      uint(snapshot, "ctx_slot", 1)
      uint(snapshot, "ctx_generation", 16)
      uint(snapshot, "vme", 5)
      uint(snapshot, "rvv", 5)
    if (
      instances == 2
      and len(cases) == 2
      and (cases[0].inputs == cases[1].inputs or cases[0].outputs == cases[1].outputs)
    ):
      fail("dual ownership requires distinguishable inputs and outputs")
    phases: dict[int, Phase] = {}
    reports = {}
    for task in window["admissions"]:
      ctx = task["owner"]["ctx_slot"]
      case, kernel = cases[ctx], kernels[ctx]
      if {
        "ctx_slot": ctx,
        "ctx_generation": task["owner"]["ctx_generation"],
        "vme": case.vme_flags,
        "rvv": case.rvv_flags,
      } not in flags:
        fail("flag snapshot differs from admitted owner or independent oracle")
      if case.blocks != (3 if stream else instances - 1) or sum(case.chain_pairs) != case.pairs:
        fail("wrong reference chain count or operand extent")
      subset: dict = {
        key: [a for a in facts[key] if a["owner"]["ctx_slot"] == ctx]
        for key in ("actions", "phases", "helpers")
      }
      subset["frame_bases"] = {ctx: facts["frame_bases"][ctx]}
      audit = progress[ctx]
      moves, _ = _bind(
        subset, task, kernel, audit["event_incarnations"], case.blocks, 1, grouped=True, stream=stream
      )
      phase = bind_phase(
        task,
        subset["actions"],
        kernel,
        programs[ctx],
        audit,
        instances,
        1 if stream else case.blocks,
        stream=stream,
      )
      phases[ctx] = phase
      requests = [r for r in external if r["ctx_slot"] == ctx]
      reports[ctx] = {
        "owner": task["owner"],
        "phase": phase.entry,
        "moves": moves,
        "signals": subset["phases"],
        "requests": _pair_requests(moves, task, case.outputs, requests),
      }
    replay_instructions(retirements, phases, programs, kernels, progress, first, last)
    counts = Counts()
    report = _physical(rows, common, phases, instances, counts)
    for ctx, phase in phases.items():
      case = cases[ctx]
      task_report = reports[ctx]
      task_report["released"] = phase.released
      task_report["stop_retired"] = phase.stop_retired
      task_report["chains"] = [
        _chain_report(chain, case.chain_pairs[i], case.chain_vme_flags[i], case.chain_last_tn[i])
        for i, chain in phase.chains.items()
      ]
      task_report["drain_sha256"] = _drain_digest(phase.chains)
      if task_report["drain_sha256"] != case.drain_sha256:
        fail("staged D columns differ from independent pre-ReLU C")
      vectors = [v for v in facts["vectors"] if v["ctx_slot"] == ctx]
      base = facts["frame_bases"][ctx]
      row_bytes = programs[ctx].target["capabilities"]["drain_buffer_per_instance"]["row_bytes"]
      task_report.update(
        _vectors(vectors, task_report["moves"], phase, kernels[ctx], base, progress[ctx], row_bytes)
      )
      if stream:
        report["pipeline"] = check_pipeline(
          rows,
          common,
          phase,
          case,
          kernels[ctx]["setup_policy"],
          task_report,
          facts,
          injection or {},
          uint(window, "group_end_cycle"),
          counts,
        )
    chains = [c for p in phases.values() for c in p.chains.values()]
    shared = [] if stream else _intersection(chains, instances)
    closure = check_success(common, phases, window["admissions"], facts["actions"], progress)
    return {
      **report,
      "closure": closure,
      "instances": instances,
      "tasks": reports,
      "counts": {**facts["counts"], **counts.values},
      "common_mac_edges": shared,
    }
  except CaptureError:
    raise
  except PackageError as exc:
    raise CaptureError("FAIL", f"unauthorized selector or chain: {exc}") from exc
  except (KeyError, IndexError, TypeError, ValueError, OSError, StopIteration) as exc:
    raise CaptureError("INCOMPLETE", f"missing or malformed multi-instance evidence: {exc}") from exc
