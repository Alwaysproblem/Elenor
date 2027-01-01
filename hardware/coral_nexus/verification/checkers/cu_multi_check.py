"""Authenticate CU per-instance accepted work and closure on one cold P1 window.

Tile-wide service and frontend buses occur once, on row zero. All instance
rows for an edge are simultaneous. Only the intersection of effective PE
accepts is a concurrency witness; E2, retirement and busy are not substitutes.
"""

from __future__ import annotations

import hashlib
import struct
from collections import Counter, defaultdict, deque
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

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
  _pcs,
  bind_phase,
  decode_tss,
  replay_instructions,
)
from hardware.coral_nexus.verification.checkers.cu_n1_check import _check_services
from hardware.coral_nexus.verification.checkers.cu_pipeline_check import (
  _LINE,
  _SIDE,
  _numeric,
  _words,
  check_pipeline,
)
from pipeline_validator.package import PackageError
from pipeline_validator.package.cu_operand import operand_stream
from pipeline_validator.package.cu_progress import _form
from pipeline_validator.package.instruction_coverage import WIDEN_FORMS

_CLASS = {"seed": 4, "mac": 5, "drain": 6}
# Proof-only v2 N3 controls selected from the unperturbed T036 pair.
# bp_cu_exercise_v1 selects a sequence, not a Context. Require that exactly
# one read in the entire run owns it; the third field identifies its peer.
SUPPLY_HOLD_EDGES = 192
SUPPLY_HOLD_PAIRS = ((1, 928, 1083), (1, 32, 326), (0, 330, 38))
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


def _complete_mac(parent: Parent, m: int = 16) -> bool:
  # Each block accepts two active rows per strip. R5 may stop partway
  # through the lower pair of blocks; legacy chains still have 16 rows.
  return all(
    strips == (min(4, max(0, (m + 1) // 2 - 4 * (b // 2))) if _mask(parent.tn, b) else 0)
    for b, strips in enumerate(parent.strips)
  )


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
            or (step == "mac" and not _complete_mac(parent, len(chain.drain_words)))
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
  rows: list[dict],
  common: list[dict],
  phases: dict[int, Phase],
  n: int,
  counts: Counts,
  *,
  asymmetric: str | None = None,
  am_rotation: bool = False,
) -> dict:
  tags: dict[int, Parent] = {}
  drains: dict[tuple[int, ...], Parent] = {}
  instances = [_Instance() for _ in range(n)]
  returns: list[dict] = []
  full_grant = None
  four_live = None
  held_responses = 0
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
      if (asymmetric or am_rotation) and pipeline:
        held_responses += sum(e["stage"] == "drain_hold" for e in pipeline)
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
      if closing:
        if not pipe.closed() or pipe.draining is not None:
          fail("phase released with pending RS, staging or response entries")
        # The Phase retains the evidence. A later owner may use this same
        # instance before declaring its first chain; no old AM route survives.
        pipe.chains.clear()
    if commit_mask != uint(tile, "commit_mask", n) or flag_mask != uint(tile, "flag_mask", 4 * n):
      fail("missing simultaneous commit or flag lane")
    if (n == 4 or asymmetric or am_rotation) and len(leased) == n and full_grant is None:
      # Only after *all* simultaneous physical rows matched the live grants.
      full_grant = {
        "edge": edge,
        "instances": [
          {
            "instance": rows[j]["instance"],
            "ctx_slot": rows[j]["owner"]["ctx_slot"],
            "logical_slot": rows[j]["logical_slot"],
            "phase_generation": rows[j]["phase_generation"],
            "line": j + 2,  # one-based edges.jsonl, including the header
          }
          for j in range(index * n, (index + 1) * n)
        ],
      }
    if asymmetric and len(leased) == n and four_live is None:
      indexes = range(index * n, (index + 1) * n)
      if sum(rows[j]["bank_live"].bit_count() for j in indexes) == 4:
        # _check_slot has joined each live bit to this instance's seed and
        # publication. Never combine bank observations from different edges.
        four_live = {
          "edge": edge,
          "banks": [
            {
              "ctx_slot": rows[j]["owner"]["ctx_slot"],
              "logical_slot": rows[j]["logical_slot"],
              "logical_chain": state["logical_chain"],
              "instance": rows[j]["instance"],
              "am_bank": bank,
              "move_key": state["move_key"],
              "line": j + 2,
            }
            for j in indexes
            for bank, state in enumerate(rows[j]["chains"])
            if rows[j]["bank_live"] & (1 << bank)
          ],
        }
    if (commit_mask or flag_mask) and (witness := _simultaneous_return(edge, commit_mask, flag_mask)):
      returns.append(witness)
  if drains or any(not p.released or p.next_parent != len(p.parents) for p in phases.values()):
    _missing("missing E2, drain retirement or phase release")
  for phase in phases.values():
    _release_fence(phase.released, phase.stop_retired, phase.chains)
  report: dict = {"accepted_parents": len(tags), "simultaneous_returns": returns}
  if n == 4:
    if len(phases) == 2 and full_grant is None:
      _missing("no single edge with two simultaneous two-instance grants")
    report["quad"] = {"full_grant": full_grant}
  elif asymmetric:
    if asymmetric == "hold":
      from pipeline_validator.cosim.cu_plan import QUAD_DRAIN_HOLD

      if held_responses != QUAD_DRAIN_HOLD:
        fail("unexpected total number of withheld asymmetric drain responses")
    elif held_responses:
      fail("unscheduled asymmetric drain hold")
    if len(phases) == 2 and (full_grant is None or four_live is None):
      _missing("no simultaneous 2+1 grant with four independent live AM banks")
    report["asymmetric"] = {"full_grant": full_grant, "four_live": four_live}
  elif am_rotation:
    if full_grant is None:
      _missing("no simultaneous two-owner AM rotation grant")
    report["am_rotation"] = {"full_grant": full_grant, "held_responses": held_responses}
  return report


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
  return [_mac_witness(edge, chains) for edge in hits]


def _mac_witness(edge: int, chains: list[Chain]) -> dict:
  return {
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
      if edge in c.macs
    ],
  }


def _mac_rows(rows: list[dict], edge: int, chains: list[Chain], n: int) -> dict:
  witness = _mac_witness(edge, chains)
  start = (edge - rows[0]["edge"]) * n
  lines = {rows[j]["instance"]: j + 2 for j in range(start, start + n)}
  for item in witness["instances"]:
    item["line"] = lines[item["instance"]]
  return witness


def _quad_intersection(rows: list[dict], chains: list[Chain], quad: dict) -> list[dict]:
  """Two per-Task intersections, then the intersection of their *unions*."""
  groups: dict[int, list[Chain]] = {}
  for chain in chains:
    groups.setdefault(chain.binding.grant.context.ctx_slot, []).append(chain)
  if (
    len({c.binding.instance for c in chains}) != len(chains)
    or len({c.binding.grant.task_key for c in chains}) != len(groups)
  ):
    fail("quad chains require private physical instances and distinct Tasks")
  by_context = {}
  work = {}
  for ctx, pair in groups.items():
    if len(pair) != 2 or pair[0].binding.grant != pair[1].binding.grant:
      fail("expected two chains on one Task grant")
    left, right = (c.macs.keys() for c in pair)
    by_context[ctx] = sorted(left & right)
    if not by_context[ctx]:
      _missing(f"no same-Task useful MAC intersection for ctx{ctx}")
    work[ctx] = left | right
  dual = len(groups) == 2
  hits = sorted(work[0] & work[1]) if dual else next(iter(by_context.values()))
  if not hits:
    _missing("no cross-Task useful MAC intersection")
  shared = []
  all_four = []
  for edge in hits:
    witness = _mac_rows(rows, edge, chains, 4)
    if len(witness["instances"]) == 4:
      all_four.append(edge)  # raw lines are on this exact common_mac_edges witness
    shared.append(witness)
  quad.update(by_context=by_context, all_four=all_four)
  return shared


def _asymmetric_intersection(
  rows: list[dict], phases: dict[int, Phase], coverage: dict, *, baseline: bool
) -> list[dict]:
  """Count physical VME work, not PE blocks or two AM banks on the same VME."""
  work = {}
  by_context = {}
  witnesses = {}
  for ctx, phase in phases.items():
    pair = list(phase.chains.values())
    left, right = (c.macs.keys() for c in pair)
    work[ctx] = left | right
    hits = sorted(left & right) if pair[0].binding.instance != pair[1].binding.instance else []
    if baseline and len(phase.grant.instances) == 2 and not hits:
      _missing(f"no same-Task useful MAC intersection for ctx{ctx}")
    by_context[ctx] = hits
    witnesses[ctx] = [_mac_rows(rows, edge, pair, 3) for edge in hits]
  cross = sorted(work[0] & work[1]) if len(work) == 2 else []
  if baseline and len(work) == 2 and not cross:
    _missing("no cross-Task useful MAC intersection in asymmetric dual/base")
  shared = []
  all_three = []
  for edge in cross:
    # One raw row per physical participant. Successive TK2 parents from
    # the two banks may occupy different PE blocks at the same edge.
    start = (edge - rows[0]["edge"]) * 3
    participants = []
    for j in range(start, start + 3):
      row = rows[j]
      if not row["compute"]:
        continue
      ctx = row["owner"]["ctx_slot"]
      participants.append({
        "instance": row["instance"],
        "ctx_slot": ctx,
        "phase_generation": row["phase_generation"],
        "logical_chains": [
          c.binding.chain for c in phases[ctx].chains.values()
          if c.binding.instance == row["instance"] and edge in c.macs
        ],
        "valid_lanes": sum(e["valid_lanes"] for e in row["compute"]),
        "line": j + 2,
      })
    shared.append({"edge": edge, "instances": participants})
    if len(participants) == 3:
      all_three.append(edge)
  coverage.update(
    by_context=by_context, by_context_witnesses=witnesses, cross_task=cross, all_three=all_three
  )
  return shared if len(work) == 2 else next(iter(witnesses.values()))


def _held_edges(rows: list[dict], instance: int, tag: int | None) -> list[int]:
  """Edges on which a drain's own response (not a child) was withheld."""
  return [
    row["edge"]
    for row in rows
    if row["instance"] == instance
    for item in row["pipeline"]
    if item["stage"] == "drain_hold" and item["tag"] == tag and not item["child"]
  ]


def _rotation_request(row: dict, chain: Chain, parent: Parent) -> bool:
  # cncu_pop is VME uopVld & uopRdy, not RS enqueue or an MT data beat.
  # _Instance checked the RS head, prior matrix commits and both return FIFOs;
  # credit only the first child of this particular completed C0 parent.
  return (
    parent.checked <= row["edge"] < parent.delivered
    and parent.popped == parent.written == parent.children
    and row["bank_live"] & (1 << chain.binding.bank) != 0
    and any(
      e["stage"] == "rs_pop"
      and e["tag"] == parent.tag
      and e["child"] == 0
      and e["lane"] == 0
      and e["row"] == parent.matrix.drain_row
      and e["am_bank"] == chain.binding.bank
      and e["move_key"] == chain.entry["move_key"]
      for e in row["pipeline"]
    )
  )


def _peer_progress(
  rows: list[dict],
  held: list[int],
  ctx: int,
  instances: int,
  *,
  rotation: tuple[Chain, Parent] | None = None,
) -> dict | None:
  """First physical peer transfer on a held edge, after _physical authenticated every row."""
  base = rows[0]["edge"]
  for j in range((held[0] - base) * instances, (held[-1] + 1 - base) * instances):
    row = rows[j]
    if not row["owner"] or row["owner"]["ctx_slot"] == ctx:
      continue
    if rotation is not None:
      chain, _ = rotation
      if (
        row["instance"] != chain.binding.instance
        or row["owner"] != chain.entry["owner"]
        or row["phase_generation"] != chain.binding.grant.phase_generation
        or row["logical_slot"] != chain.binding.logical_slot
      ):
        continue
    stage = "compute" if row["compute"] else "D" if row["D"] else None
    if not stage:
      stage = next(
        (e["stage"] for e in row["pipeline"] if e["stage"] in ("vmert", "drain", "writeback")), None
      )
    if not stage and rotation is not None and _rotation_request(row, *rotation):
      stage = "rs_pop"
    if stage:
      return {
        "edge": row["edge"],
        "ctx_slot": row["owner"]["ctx_slot"],
        "instance": row["instance"],
        "stage": stage,
        "line": j + 2,
      }
  return None


def _quad_hold(
  rows: list[dict], phases: dict[int, Phase], inject: dict, *, instances: int = 4, am_rotation: bool = False
) -> dict:
  """The first E2 drain of either chain selects the owner, not a preassigned instance."""
  from pipeline_validator.cosim.cu_plan import QUAD_DRAIN_HOLD

  if phases.keys() != {0, 1} or set(inject) != {"kind", "ctx", "action", "operand", "hold"}:
    fail("invalid dual drain exercise")
  firsts = {
    owner: min(
      ((slot, p) for slot, ch in ph.chains.items() for p in ch.parents if p.matrix.step == "drain"),
      key=lambda item: item[1].accepted,
    )
    for owner, ph in phases.items()
  }
  ctx = min(firsts, key=lambda owner: firsts[owner][1].accepted)
  peer = next(owner for owner in firsts if owner != ctx)
  slot, parent = firsts[ctx]
  other = firsts[peer][1]
  binding = parent.matrix.binding
  if (
    other.accepted == parent.accepted
    or (am_rotation and (instances != 2 or slot != 0 or firsts[peer][0] != 0))
    or binding.grant.context.ctx_slot != ctx
    or inject["kind"] != "hold_drain"
    or uint(inject, "ctx", 1) != ctx
    or uint(inject, "action", 5) != phases[ctx].chains[slot].entry["action"]
    or uint(inject, "operand", 32) != parent.matrix.op_seq
    or uint(inject, "hold", 32) != QUAD_DRAIN_HOLD
  ):
    fail("drain hold differs from the first accepted VTMV or scheduled duration")
  # The one-shot stimulus must not have reached the peer's own first drain.
  if _held_edges(rows, other.matrix.binding.instance, other.tag):
    fail("peer drain held by the single-owner stimulus")
  # _Instance has already checked the continuous valid, ROB key, ordered
  # child, four staged words, actual return and eventual writeback.
  base = rows[0]["edge"]
  held, accepted = [], None
  for j in range((parent.accepted - base) * instances, (parent.delivered - base) * instances):
    row = rows[j]
    if row["instance"] != binding.instance:
      continue
    for item in row["pipeline"]:
      if item["stage"] in ("drain_hold", "drain") and item["tag"] == parent.tag and not item["child"]:
        if item["stage"] == "drain":
          accepted = row["edge"]
        else:
          held.append(row["edge"])
  if (
    len(held) != inject["hold"]
    or accepted != held[-1] + 1
    or any(edge != held[0] + offset for offset, edge in enumerate(held))
  ):
    fail("first drain child not continuously held through the scheduled release")
  rotation = None
  if am_rotation:
    if other.matrix.binding.instance == binding.instance:
      fail("AM rotation peer shares the held instance")
    if not phases[peer].entry["accepted"] < held[0] <= held[-1] <= phases[peer].released:
      _missing("peer grant not live throughout the held AM drain")
    rotation = phases[peer].chains[0], other
  progress = _peer_progress(rows, held, ctx, instances, rotation=rotation)
  if progress is None:
    _missing("no independent peer progress during the held drain")
  return {
    **inject,
    "instance": binding.instance,
    "tag": parent.tag,
    "first": held[0],
    "last": held[-1],
    "accepted": accepted,
    "peer_progress": progress,
  }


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


def _input_rows(case: Any) -> tuple[int, ...]:
  """Invert the oracle's useful pair count: only the final TK2 may have a short TN."""
  if len(case.chain_pairs) != case.blocks or len(case.chain_last_tn) != case.blocks:
    fail("missing per-chain oracle extent")
  rows = []
  for pairs, tn in zip(case.chain_pairs, case.chain_last_tn, strict=True):
    if type(pairs) is not int or type(tn) is not int or not 1 <= tn <= 16:
      fail("invalid TK2 pair count or final TN")
    full, remainder = divmod(pairs - 16 * tn * 2, 16 * 16 * 2)
    k = 2 * (full + 1)
    if remainder or not 0 < k <= _SIDE // _LINE.size:
      fail("oracle work does not describe a whole in-bounds TK2 prefix")
    rows.append(k)
  return tuple(rows)


def _widen_post(
  rows: list[dict], y: dict, phase: Phase, start: int, scratch: list[dict], progress: dict, text: bytes
) -> list[dict]:
  """Join the replayed ELF's post-WAIT operations to the actual aligned W4 transfers."""
  waits = [phase.waits[c.entry["logical_slot"]] for c in phase.chains.values()]
  # check_success authenticates W6 release at max(WAIT acceptance, publication).
  # A parked WAIT can retire before that publication; require both fences.
  ready = max(phase.released, *(w["retired"] for w in waits))
  waited = max(w["op_seq"] for w in waits)
  count = 64  # Two complete 16x16 C blocks, eight BF16 elements per stripe.
  forms = progress["effective_forms"]
  if (
    y["length"] != count * 16
    or len(rows) != 1 + 2 * count
    or rows[0]["accepted"] <= ready
    or rows[-1]["closed"] >= y["accepted"]
    or forms.get("vle32.v") != 1
    or any(forms.get(op) != count for op in (*WIDEN_FORMS, "vfmax.vv"))
    or progress["c_y_witness"] != {"matrix_drain_stores": 32, "final_output_stores": count}
  ):
    fail("incomplete or premature BF16 C postprocessing")
  spans = {s["pc"]: s for s in progress["memory_spans"]}
  visits: dict[int, tuple[int, int, int]] = {}
  # replay_instructions checked every ordinal against these same counted loops,
  # words and owner. The Loader proves register dataflow, VL and vector modes.
  ops = (
    (seq, pc, op)
    for seq, pc in enumerate(_pcs(text, progress["loops"]))
    if seq > waited
    and (op := _form(struct.unpack_from("<I", text, pc)[0], multi=True)) is not None
    and op.startswith("v")
    and op != "vsetivli"
  )

  def take(expected: str) -> tuple[int, int]:
    seq, pc, op = next(ops, (-1, -1, None))
    if op != expected:
      fail(f"expected retired {expected} in BF16 C postprocessing")
    return seq, pc

  def transfer(row: dict, op: str, base: int, index: int) -> None:
    seq, pc = take(op)
    span = spans[pc]
    # Each unrolled site advances monotonically through a subset of half-lines.
    address = base + index * 16
    size = _LINE.size if op == "vle32.v" else 16
    first, _, n = visits.get(pc, (address, address, 0))
    visits[pc] = first, address + size, n + 1
    if (
      span["op"] != op
      or row["op_seq"] != seq
      or row["write"] != int(op == "vse16.v")
      or row["subop"]
      or row["length"] != _LINE.size
      or row["offset"] != address - address % _LINE.size
      or (op == "vle16.v" and row["closed"] > phase.loads.get(seq, -1))
    ):
      fail(f"BF16 postprocessing {op} differs from audited span, ordinal or aligned row")

  zero = rows[0]["offset"]
  if start % 32 or y["frame_offset"] % 32 or zero % 32 or not any(
    r["offset"] != start and r["offset"] <= zero and zero + 32 <= r["offset"] + r["size_bytes"]
    for r in scratch
  ):
    fail("expected distinct aligned C, Y and FP32 +0 spans")
  transfer(rows[0], "vle32.v", zero, 0)
  pairs = []
  for i in range(count):
    read, store = rows[2 * i + 1], rows[2 * i + 2]
    transfer(read, "vle16.v", start, i)
    for op in ("vzext.vf2", "vsll.vi", "vfmax.vv", "vfncvtbf16.f.f.w"):
      take(op)
    transfer(store, "vse16.v", y["frame_offset"], i)
    if not read["closed"] < store["accepted"] < store["closed"] < y["accepted"]:
      fail("BF16 C read or final Y store not closed before consumption")
    pairs.append({"read": read, "store": store})
  if next(ops, None) is not None:
    fail("extra vector operation after BF16 C postprocessing")
  for pc, actual in visits.items():
    span = spans[pc]
    if actual != (span["min"], span["end"], span["count"]):
      fail(f"BF16 C or Y visits disagree with audited span at {pc:#x}")
  return pairs


def _vectors(
  rows: list[dict],
  moves: list[dict],
  phase: Phase,
  kernel: dict,
  base: int,
  progress: dict,
  row_bytes: int,
  k_rows: tuple[int, ...],
  widen_text: bytes | None,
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
  if not phase.stream and (
    any(m["length"] != count * _SIDE for m in inputs)
    or abs(inputs[0]["frame_offset"] - inputs[1]["frame_offset"]) < count * _SIDE
  ):
    fail("wrong or aliased direct operand capacity")
  for m in () if phase.stream else inputs:
    for ordinal, chain in phase.chains.items():
      start = m["frame_offset"] + ordinal * _SIDE
      # Select the whole reserved stride so even an extra read in the
      # unused suffix is rejected by the exact prefix coverage check.
      reads = [v for v in matrix if not v["write"] and start <= v["offset"] < start + _SIDE]
      _cover(reads, start, k_rows[ordinal] * _LINE.size, m["name"])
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
  if widen_text is not None:
    pairs = _widen_post(post, y, phase, start, scratch, progress, widen_text)
    return {"drain_stores": stores, "postprocessing": pairs}
  stripes = [s for s in progress["memory_spans"] if s["op"] == "vle32.v" and s["count"] > 1]
  if len(stripes) != 1:
    fail("ambiguous FP32 stripe in audited matrix program")
  return {"drain_stores": stores, "postprocessing": _post(post, y, ready, scratch, stripe=stripes[0])}


def _drain_digest(chains: dict[int, Chain], retired_flags: dict[int, int] | None = None) -> str:
  # The CU runner loads the independent oracle before grading. Check C, not
  # only post-ReLU Y, which can hide a misplaced negative column.
  from bitwise_rvv_fp32 import vfncvtbf16_f_f_w
  from vme_kernel_scenarios import bf16_bytes

  digest = hashlib.sha256()
  for i in range(len(chains)):
    chain = chains[i]
    if retired_flags is not None:
      narrow = {p.matrix.drain_row: p.narrow_seq for p in chain.parents if p.matrix.step == "drain"}
    for row, words in enumerate(chain.drain_words):
      result = vfncvtbf16_f_f_w(words)
      if retired_flags is not None:
        seq = narrow[row]
        if seq is None or retired_flags.get(seq, 0) != result.fflags_delta:
          fail(f"retired narrowing flags differ from raw D on chain {i} row {row}")
      digest.update(bf16_bytes(result.lanes))
  return digest.hexdigest()


def _direct_numeric(
  common: list[dict],
  phase: Phase,
  case: Any,
  vectors: list[dict],
  report: dict,
  base: int,
  k_rows: tuple[int, ...],
  *,
  bf16_post: bool,
) -> list[dict]:
  """Original RVV path: tie each TK2 input to its retired VLE and W4 response.

  Unlike the T009 stream there is no operand RAM fill. Reuse its C047
  comparisons of every raw FP32 D word, TK2 flag delta and pre-ReLU stripe.
  """
  reads = [r for r in vectors if not r["write"]]
  pre = [r for r in reads if r["accepted"] <= phase.released]
  by_seq = {r["op_seq"]: r for r in pre}
  inputs = 2 * sum(k_rows)
  stripes_per_chain = 32  # 16 x 16 elements, eight per vector
  stripes_expected = stripes_per_chain * len(phase.chains)
  if (
    len(pre) != inputs
    or len(by_seq) != len(pre)
    # _Replay records all VLE16 retirements. _widen_post already matched
    # the distinct post-WAIT C producers; only pre-release rows can feed TK2.
    or len(phase.loads) != inputs + (stripes_expected if bf16_post else 0)
    or not by_seq.keys() <= phase.loads.keys()
    or len(reads) != inputs + 1 + stripes_expected
    or len(report["postprocessing"]) != stripes_expected
    or any(len(case.inputs[name]) != len(phase.chains) * _SIDE for name in ("A", "B"))
  ):
    fail("dual chains require distinct TK2 input producers and complete postprocessing")
  first = common[0]["edge"]
  for index, read in enumerate(reads):
    response = common[read["closed"] - first]["vector"]
    mask = 0xFFFFFFFF
    if bf16_post and index > inputs:  # The first post read is still one full FP32 +0 line.
      mask = 0xFFFF << (16 * ((index - inputs - 1) % 2))
    if read["subop"] or read["length"] != _LINE.size or uint(response, "mask", 32) != mask:
      fail("incomplete dual-chain vector response")
  post = [common[r["closed"] - first]["vector"] for r in reads if r["accepted"] > phase.released]
  _words(post[0], "data", (0,) * 8)
  stripes = post[1:]
  if any(
    r["op_seq"] != s["read"]["op_seq"] for r, s in zip(stripes, report["postprocessing"], strict=True)
  ):
    fail("dual-chain ReLU did not read the ordered C stripes")
  moves = {m["name"]: m for m in report["moves"] if m["inbound"]}
  numeric = []
  for i, chain in phase.chains.items():
    macs = [p for p in chain.parents if p.matrix.step == "mac"]
    if 2 * len(macs) != k_rows[i]:
      fail(f"chain {i} TK2 parent count differs from the independent K extent")
    payload = []
    for side, name in enumerate(("A", "B")):
      start = i * _SIDE
      data = case.inputs[name][start : start + k_rows[i] * _LINE.size]
      payload.append(data)
      for row in range(k_rows[i]):
        seq = macs[row // 2].sources[2 * side + row % 2]
        if seq not in by_seq:
          fail("missing or repeated retired TK2 producer")
        read = by_seq.pop(seq)
        offset = row * _LINE.size
        if (
          read["address"] != base + moves[name]["frame_offset"] + start + offset
          or read["closed"] > phase.loads[seq]
        ):
          fail("operand differs from the retired TK2 producer or K row")
        _words(common[read["closed"] - first]["vector"], "data", _LINE.unpack_from(data, offset))
    y = case.outputs["Y"][512 * i : 512 * (i + 1)]
    numeric.append(_numeric(case, chain, macs, tuple(payload), y, stripes, bf16_post=bf16_post))
    rvv = 0
    for p in chain.parents:
      if p.matrix.step == "mac" and phase.retired_flags.pop(p.matrix.op_seq, 0) != p.flags:
        fail("retired VME flags differ from physical TK2 parent")
      if p.narrow_seq is not None:
        rvv |= phase.retired_flags.pop(p.narrow_seq, 0)
    if rvv != case.chain_rvv_flags[i]:
      fail("retired RVV flags differ from own chain narrowing")
  if by_seq or phase.retired_flags:
    fail("unconsumed input or unattributed retirement flags")
  return numeric


def _supply_hold(facts: dict, injection: dict) -> dict:
  """Validate an asymmetric, single-owner W4 return stall, not a held VME drain."""
  ctx, seq = uint(injection, "ctx", 1), uint(injection, "operand", 32)
  if (
    injection.keys() != {"kind", "stimulus", "action", "ctx", "operand", "hold"}
    or injection["kind"] != "overlap"
    or injection["stimulus"] != "hold_read"
    or uint(injection, "action", 5) != 0
    or uint(injection, "hold", 32) != SUPPLY_HOLD_EDGES
    or not any((ctx, seq) == (owner, target) for owner, target, _ in SUPPLY_HOLD_PAIRS)
  ):
    fail("unscheduled W4 supply pressure")
  reads = [v for v in facts["vectors"] if not v["write"] and v["op_seq"] == seq]
  if len(reads) != 1 or reads[0]["ctx_slot"] != ctx:
    fail("W4 supply target is ambiguous or belongs to the peer")
  read = reads[0]
  first = read["closed"] - SUPPLY_HOLD_EDGES
  identity = ("ctx_slot", "ctx_generation", "op_seq", "subop", "write", "address", "length")
  if (
    len(facts["holds"]) != SUPPLY_HOLD_EDGES
    or first <= read["accepted"]
    or any(
      h["edge"] != first + offset
      or not uint(h, "injected", 1)
      or any(h[k] != read[k] for k in identity)
      for offset, h in enumerate(facts["holds"])
    )
  ):
    fail("expected one continuous, owner-exact W4 response hold through transfer")
  return {
    "ctx": ctx,
    "operand": seq,
    "first": first,
    "last": read["closed"] - 1,
    "accepted": read["closed"],
    "hold": SUPPLY_HOLD_EDGES,
  }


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
  asymmetric: str | None = None,
  am_rotation: bool = False,
) -> dict:
  """Grade a normal/passive pair authenticated by read_pair(instances=...)."""
  try:
    first = uint(window, "first_edge", 32)
    last = uint(window["status"]["0"], "posedge_count", 32)
    quad = instances == 4
    mixed = asymmetric is not None
    if type(am_rotation) is not bool:
      fail("invalid AM rotation selection")
    if am_rotation:
      if (
        mixed
        or instances != 2
        or not cases.keys() == programs.keys() == kernels.keys() == progress.keys() == {0, 1}
        or any(
          programs[c].target["name"] != "cu_c2_n2"
          or programs[c].release.scenario["name"] != "cu_pipeline3"
          or not operand_stream(kernels[c]["setup_policy"])
          or kernels[c]["setup_policy"]["task_pairs"] != 1
          or kernels[c]["setup_policy"]["target_sha256"] != programs[c].target["capabilities_sha256"]
          for c in cases
        )
        or programs[0].image.package_hash != programs[1].image.package_hash
        or (
          injection is not None
          and (not isinstance(injection, dict) or injection.get("kind") != "hold_drain")
        )
      ):
        fail("AM rotation requires two pinned N2 streams of the same image and only drain pressure")
    elif mixed:
      if (
        instances != 3
        or asymmetric not in ("base", "reversed", "hold", "short", "supply_hold")
        or (asymmetric != "base" and cases.keys() != {0, 1})
        or (injection is not None) != (asymmetric in ("hold", "supply_hold"))
        or not cases.keys() == programs.keys() == kernels.keys() == progress.keys()
      ):
        fail("invalid asymmetric launch or unplanned pressure")
    elif instances not in (2, 3, 4) or (instances == 3 and len(cases) != 1):
      fail("unsupported multi-instance physical configuration or owner count")
    stream = am_rotation or any(operand_stream(kernels[c]["setup_policy"]) for c in cases)
    if stream and not am_rotation and (instances != 3 or set(cases) != {0} or mixed):
      fail("the operand stream witness requires N3 and only Context zero")
    if not stream and not (quad or mixed) and injection:
      fail("unscheduled injection on a multi-instance workload")
    common = _window(rows, first, last, instances)
    work = {ctx: case.pairs for ctx, case in cases.items()}
    facts = _check_services(common, window["admissions"], work=work, outcome="done", multi=True)
    if (facts["holds"] and not stream and asymmetric != "supply_hold") or any(
      uint(r, "ctx_slot") not in cases for r in external
    ):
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
      (instances in (2, 4) or mixed)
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
      expected_blocks = 3 if stream else programs[ctx].target["capabilities"]["task_limit"]
      demand = 1 if stream else case.blocks
      if mixed:
        policy = kernel["setup_policy"]
        demand = policy["task_pairs"]
        routes = [(a["logical_slot"], a["bank"]) for a in policy["actions"] if a["kind"] == "chain"]
        if (
          ctx not in (0, 1)
          or demand != (2 if ctx == 0 else 1)
          or routes != ([(0, 0), (1, 0)] if ctx == 0 else [(0, 0), (0, 1)])
        ):
          fail("wrong asymmetric demand or logical chain/bank assignment")
        expected_blocks = len(routes)
      if case.blocks != expected_blocks or sum(case.chain_pairs) != case.pairs:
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
        demand,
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
    widened = {ctx for ctx in phases if not WIDEN_FORMS.isdisjoint(progress[ctx]["effective_forms"])}
    if widened and (asymmetric != "base" or widened != phases.keys()):
      fail("integer widening requires an unperturbed N3 schedule with matching postprocessing")
    identity = replay_instructions(
      retirements, phases, programs, kernels, progress, first, last, asymmetric=mixed
    )
    counts = Counts()
    report = _physical(
      rows, common, phases, instances, counts, asymmetric=asymmetric, am_rotation=am_rotation
    )
    if am_rotation:
      if phases[0].grant.task_key == phases[1].grant.task_key:
        fail("AM rotation requires independent Task owners")
      rotation = report["am_rotation"]
      if injection is not None:
        rotation["hold"] = _quad_hold(rows, phases, injection, instances=instances, am_rotation=True)
      if rotation["held_responses"] != (injection["hold"] if injection is not None else 0):
        fail("unscheduled or misdirected AM rotation drain pressure")
    if quad or mixed:
      pool = report["asymmetric" if mixed else "quad"]
      pool["retirement_identity_sha256"] = identity
      if injection is not None:
        if asymmetric == "supply_hold":
          pool["supply_hold"] = _supply_hold(facts, injection)
        else:
          pool["hold"] = _quad_hold(rows, phases, injection, instances=instances)
    for ctx, phase in phases.items():
      case = cases[ctx]
      task_report = reports[ctx]
      task_report["released"] = phase.released
      task_report["stop_retired"] = phase.stop_retired
      task_report["chains"] = [
        _chain_report(chain, case.chain_pairs[i], case.chain_vme_flags[i], case.chain_last_tn[i])
        for i, chain in phase.chains.items()
      ]
      bf16_post = ctx in widened
      task_report["drain_sha256"] = _drain_digest(phase.chains, phase.retired_flags if bf16_post else None)
      if task_report["drain_sha256"] != case.drain_sha256:
        fail("staged D columns differ from independent pre-ReLU C")
      vectors = [v for v in facts["vectors"] if v["ctx_slot"] == ctx]
      base = facts["frame_bases"][ctx]
      row_bytes = programs[ctx].target["capabilities"]["drain_buffer_per_instance"]["row_bytes"]
      k_rows = _input_rows(case)
      if asymmetric == "short" and ctx == 1 and k_rows[0] >= k_rows[1]:
        fail("short control requires a shorter first K chain on the banked instance")
      task_report.update(
        _vectors(
          vectors,
          task_report["moves"],
          phase,
          kernels[ctx],
          base,
          progress[ctx],
          row_bytes,
          k_rows,
          programs[ctx].image.text if bf16_post else None,
        )
      )
      if quad or mixed:
        task_report["numeric"] = _direct_numeric(
          common, phase, case, vectors, task_report, base, k_rows, bf16_post=bf16_post
        )
      if mixed:
        task_report["retirement_identity_sha256"] = phase.retirement_identity_sha256
      if stream:
        pipeline_facts = facts
        if am_rotation:
          # Both ELFs reuse op_seq values. Only this owner's W4 responses
          # and holds may populate its local producers and interlocks.
          pipeline_facts = {
            "vectors": vectors,
            "holds": [r for r in facts["holds"] if r["ctx_slot"] == ctx],
            "frame_bases": facts["frame_bases"],
          }
        destination = task_report if am_rotation else report
        destination["pipeline"] = check_pipeline(
          rows,
          common,
          phase,
          case,
          kernels[ctx]["setup_policy"],
          task_report,
          pipeline_facts,
          injection or {},
          uint(window, "group_end_cycle"),
          counts,
          am_rotation=am_rotation,
        )
    chains = [c for p in phases.values() for c in p.chains.values()]
    if quad:
      shared = _quad_intersection(rows, chains, report["quad"])
    elif mixed:
      shared = _asymmetric_intersection(
        rows, phases, report["asymmetric"], baseline=asymmetric == "base"
      )
    else:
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


# ===========================================================================
# V4-23: O(1)-Memory Streaming Concurrent MAC & FOUR_MAC Diagnostics
# (AT-01, AT-02, four_mac_n4_2plus2; signoff_scope: diagnostic_completeness_only)
# ===========================================================================

_V4_MULTI_TOPOLOGIES = frozenset(("1", "single_1", "single_2", "1+1", "2+1", "2+2"))
_V4_PIPELINE_RETURN_STAGES = frozenset(("vmert", "commit", "settle", "retire", "fpexp", "flags"))
_V4_RETIRED_TAG_RING_LIMIT = 256


def _v4_extract_task_key(owner_obj: Any, where: str) -> tuple[int, int, int, int, int]:
  """Extract the full 5-tuple TaskKey from an owner dict (CONCERN-3)."""
  from hardware.coral_nexus.verification.checkers.cu_pipeline_check import _v4_hex_int

  if not isinstance(owner_obj, Mapping) or not isinstance(owner_obj.get("task_key"), Mapping):
    fail(f"{where}: owner missing full 5-tuple task_key")
  tk = owner_obj["task_key"]
  return (
    _v4_hex_int(tk["launch_generation"], f"{where}.launch_generation"),
    _v4_hex_int(tk["root_launch_generation"], f"{where}.root_launch_generation"),
    _v4_hex_int(tk["dispatch_ordinal"], f"{where}.dispatch_ordinal"),
    _v4_hex_int(tk["task_id"], f"{where}.task_id"),
    _v4_hex_int(tk["context_handle"], f"{where}.context_handle"),
  )


def _v4_expected_chain_macs(pol: Mapping[str, Any]) -> dict[int, int]:
  """Compute exact mathematical BF16 MAC count per logical chain from setup_policy/v4."""
  out: dict[int, int] = {}
  for idx, ch in enumerate(pol.get("chains", ())):
    m_active = int(ch["m_mask"]).bit_count() if "m_mask" in ch else int(ch["m"])
    n_active = int(ch["n_mask"]).bit_count() if "n_mask" in ch else int(ch["n"])
    out[idx] = m_active * n_active * int(ch["k"])
  return out


def _v4_policy_chain_banks(pol: Mapping[str, Any]) -> dict[int, tuple[int, int]]:
  """Map chain index -> (logical_slot, am_bank) from chain actions in setup_policy/v4."""
  chain_actions = [a for a in pol.get("actions", ()) if a.get("kind") == "chain"]
  return {idx: (int(a["logical_slot"]), int(a["bank"])) for idx, a in enumerate(chain_actions)}


def _v4_detect_services_injection(
  services_doc: Mapping[str, Any] | None,
) -> tuple[bool, list[str], dict[int, int]]:
  """Inspect passive/services.json for injected MEMORY-link delays (BLOCKER-4 + Note #3).

  Joins services["delays"][*]["segment"] against services["requests"][*]["txn_id"] to attribute
  delayed beats per ctx_slot accurately.
  """
  if not isinstance(services_doc, Mapping):
    return False, [], {}
  sources: list[str] = []
  delayed_by_ctx: dict[int, int] = {}
  txn_to_ctx: dict[int, int] = {}
  for req in services_doc.get("requests") or ():
    if isinstance(req, Mapping) and "txn_id" in req and "ctx_slot" in req:
      txn_to_ctx[int(req["txn_id"])] = int(req["ctx_slot"])
  delays = services_doc.get("delays")
  if isinstance(delays, list) and delays:
    sources.append(f"services.delays:{len(delays)}")
    for d in delays:
      if not isinstance(d, Mapping):
        continue
      seg = d.get("segment")
      ctx = txn_to_ctx.get(int(seg)) if seg is not None else None
      if ctx is None and "ctx_slot" in d:
        ctx = int(d["ctx_slot"])
      if ctx is not None:
        delayed_by_ctx[ctx] = delayed_by_ctx.get(ctx, 0) + 1
  if services_doc.get("injection") is not None:
    sources.append("services.injection")
  withheld = services_doc.get("withheld")
  if isinstance(withheld, int) and withheld > 0:
    sources.append(f"services.withheld:{withheld}")
  return bool(sources), sources, delayed_by_ctx


def _v4_classify_unmet_prereq(
  stall_hist: Counter[str], *, in_grant: bool, l_fires: int, d_valids: int
) -> str:
  """Classify first unmet prerequisite for V4-24 root-cause attribution (Plan §7.3(6))."""
  if not in_grant:
    return "no_grant"
  if not stall_hist:
    if l_fires > 0:
      return "operand_preload_in_flight"
    if d_valids > 0:
      return "am_drain_in_flight"
    return "no_parent_or_idle"
  top = stall_hist.most_common(1)[0][0]
  if top in ("issue", "no_parent"):
    return "no_parent_or_issue"
  if top in ("vrf_lsu", "operand", "missing_row"):
    return "operand_or_vrf_lsu"
  if top in ("am_seed", "am_drain", "drain"):
    return "am_seed_or_drain"
  if top in ("bank", "route", "rs_rob"):
    return "route_or_bank_conflict"
  if top in ("mfe", "credit"):
    return "mfe_or_credit"
  return f"stall:{top}"


def v4_diagnose_concurrent_mac_streams(
  *,
  instances: int,
  policies_by_slot: Mapping[str, Mapping[str, Any]],
  slot_by_owner: Mapping[tuple[int, int], str],
  edges_rows: Iterable[dict[str, Any]],
  stall_rows: Iterable[dict[str, Any]],
  w1_rows: Iterable[dict[str, Any]],
  uce_rows: Iterable[dict[str, Any]] = (),
  mfe_rows: Iterable[dict[str, Any]] = (),
  w4_rows: Iterable[dict[str, Any]] = (),
  expected_run: str | None = None,
  tile_id: int = 0,
  topology: str = "2+2",
  injected: bool = False,
  services_doc: Mapping[str, Any] | None = None,
  task_limit: int | None = None,
  owner_task_keys: Mapping[tuple[int, int], tuple[int, int, int, int, int]] | None = None,
  strict_physical_join: bool = False,
  text_bases_by_slot: Mapping[str, int] | None = None,
) -> dict[str, Any]:
  """O(1)-memory streaming concurrent MAC & FOUR_MAC diagnostic checker for V4-23.

  Authenticates E2 -> PE -> Return & L/M/D provenance via the shared `V4PhysicalJoinVerifier`,
  physical-instance deduplication, exact mathematical MAC work, full 5-tuple TaskKey distinctness,
  quota bounds, raw-stream injection detection, bank_live dual-AM capacity, and bounded O(1)
  full-grant partial-MAC diagnostic snapshots. Never promotes injected or incomplete runs to PASS.
  """
  from hardware.coral_nexus.verification.checkers.cu_pipeline_check import (
    _v4_compute_shared_grant_intervals,
    _v4_edge_in_intervals,
    _v4_find_grant_for_inst,
  )
  from hardware.coral_nexus.verification.checkers.cu_v4_physical_join import (
    V4PhysicalJoinVerifier,
    iter_lockstep_edge_batches,
    parse_w1_phase_grants,
  )

  if instances not in (1, 2, 3, 4):
    fail(f"unsupported physical_instance_count {instances}")
  if topology not in _V4_MULTI_TOPOLOGIES:
    fail(f"unsupported V4-23 topology {topology!r}")

  known_owners = set(slot_by_owner.keys())
  owners_lo16: dict[tuple[int, int], tuple[int, int]] = {}
  owners_lo32: dict[tuple[int, int], tuple[int, int]] = {}
  for c_slot, c_gen in known_owners:
    owners_lo16[(c_slot, c_gen & 0xFFFF)] = (c_slot, c_gen)
    owners_lo32[(c_slot, c_gen & 0xFFFFFFFF)] = (c_slot, c_gen)

  locked_run = expected_run
  task_key_by_owner: dict[tuple[int, int], tuple[int, int, int, int, int]] = (
    dict(owner_task_keys) if owner_task_keys is not None else {}
  )

  def _check_run(row: Mapping[str, Any], stream_name: str) -> None:
    nonlocal locked_run
    r_run = row.get("run")
    if not isinstance(r_run, str) or not r_run:
      fail(f"{stream_name}: missing run digest")
    if locked_run is None:
      locked_run = r_run
    elif r_run != locked_run:
      fail(f"cross_run_or_adjacent_edge_stitching: {stream_name} run {r_run} != {locked_run}")
    if "tile" in row and row["tile"] is not None and int(row["tile"]) != tile_id:
      fail(f"cross_tile_stitching: {stream_name} tile {row['tile']} != {tile_id}")

  def _record_tk(own: tuple[int, int], owner_obj: Any, where: str) -> None:
    if isinstance(owner_obj, Mapping) and isinstance(owner_obj.get("task_key"), Mapping):
      tk = _v4_extract_task_key(owner_obj, where)
      prev = task_key_by_owner.get(own)
      if prev is not None and prev != tk:
        fail(f"conflicting_task_key: owner {own} changed task_key {prev} -> {tk}")
      task_key_by_owner[own] = tk
    elif strict_physical_join:
      fail(f"{where}: owner {own} missing full 5-tuple task_key")

  # Precompute policy metadata (banks & exact expected MAC counts).
  pol_banks: dict[str, dict[int, tuple[int, int]]] = {}
  pol_exp_macs: dict[str, dict[int, int]] = {}
  for sname, pol in policies_by_slot.items():
    pol_banks[sname] = _v4_policy_chain_banks(pol)
    pol_exp_macs[sname] = _v4_expected_chain_macs(pol)

  # ---- 1. Parse W1 phase grants (t_open, t_rel, grant_mask, quota) ----
  closed_grants = parse_w1_phase_grants(
    w1_rows,
    instances=instances,
    policies_by_slot=policies_by_slot,
    slot_by_owner=slot_by_owner,
    known_owners=known_owners,
    owners_lo16=owners_lo16,
    owners_lo32=owners_lo32,
    check_run=_check_run,
    record_owner=_record_tk,
    task_limit=task_limit,
    check_quota=True,
  )

  # Touch mfe_rows only to verify run lock (keeps streaming O(1)).
  for row in mfe_rows:
    _check_run(row, "mfe_w6")

  # ---- 2. Independent raw injection detection from services.json (BLOCKER-4) ----
  svc_inj, svc_inj_sources, delayed_beats_by_ctx = _v4_detect_services_injection(services_doc)
  raw_injection_sources: list[str] = list(svc_inj_sources)
  raw_injection_edges: list[int] = []

  # ---- 3. Lockstep O(1) streaming through shared V4PhysicalJoinVerifier ----
  joiner = V4PhysicalJoinVerifier(
    instances=instances,
    policies_by_slot=policies_by_slot,
    slot_by_owner=slot_by_owner,
    closed_grants=closed_grants,
    expected_run=locked_run,
    tile_id=tile_id,
    owner_task_keys=task_key_by_owner,
    text_bases_by_slot=text_bases_by_slot,
    strict=strict_physical_join,
    expect_w4_stream=strict_physical_join,
    expect_uce_stream=strict_physical_join,
    allow_legacy_vrf_chain_lag=not strict_physical_join,
  )

  # Exact O(1) counters & bounded samples:
  chain_mac_bounds: dict[tuple[tuple[int, int], int], list[int]] = {}
  per_inst_mac_edges_count: dict[int, int] = dict.fromkeys(range(instances), 0)
  per_inst_mac_bounds: dict[int, list[int] | None] = dict.fromkeys(range(instances), None)
  per_inst_l_fires: dict[int, int] = dict.fromkeys(range(instances), 0)
  per_inst_d_valids: dict[int, int] = dict.fromkeys(range(instances), 0)

  max_live_am_banks = 0
  four_live_am_edges_count = 0
  four_live_am_sample_edges: list[int] = []

  same_task_2vme_count: dict[str, int] = defaultdict(int)
  same_task_2vme_samples: dict[str, list[dict[str, Any]]] = defaultdict(list)
  cross_task_mac_count = 0
  cross_task_mac_samples: list[dict[str, Any]] = []
  all_n_mac_count = 0
  all_n_mac_samples: list[dict[str, Any]] = []

  active_inst_histogram: Counter[int] = Counter()
  shared_active_inst_histogram: Counter[int] = Counter()
  max_simultaneous_mac_instances = 0
  peak_edge_snapshot: dict[str, Any] | None = None

  partial_first: list[dict[str, Any]] = []
  partial_peak: list[dict[str, Any]] = []
  partial_last: deque[dict[str, Any]] = deque(maxlen=4)
  partial_total_edges = 0

  prev_mac_edge: int | None = None
  prev_mac_insts: set[int] = set()
  stitched_adjacent_pairs: list[list[int]] = []

  last_mac_edge_by_inst: dict[int, int | None] = dict.fromkeys(range(instances), None)
  closest_gap_to_full: int | None = None

  shared_intervals = _v4_compute_shared_grant_intervals(closed_grants, instances)

  for cur_edge, e_batch, s_batch, u_batch, w4_batch in iter_lockstep_edge_batches(
    edges_rows, stall_rows, uce_rows, w4_rows
  ):
    facts = joiner.step_edge(cur_edge, e_batch, s_batch, u_batch, w4_batch)
    if facts.raw_injection_hit:
      for src in facts.raw_injection_sources:
        if src not in raw_injection_sources:
          raw_injection_sources.append(src)
      if len(raw_injection_edges) < 16:
        raw_injection_edges.append(cur_edge)

    for inst, erow in facts.edge_row_by_inst.items():
      if erow.get("l_fire"):
        per_inst_l_fires[inst] += 1
      if erow.get("d_valid"):
        per_inst_d_valids[inst] += 1

    if facts.tile_live_am > max_live_am_banks:
      max_live_am_banks = facts.tile_live_am
    if facts.tile_live_am >= 4:
      four_live_am_edges_count += 1
      if len(four_live_am_sample_edges) < 16:
        four_live_am_sample_edges.append(cur_edge)

    # Collapse authenticated per-beat M records onto physical instances (1 entry per physical instance)
    by_inst_m: dict[int, list[Any]] = defaultdict(list)
    for mb in facts.m_beats:
      by_inst_m[mb.instance].append(mb)
      bnds = chain_mac_bounds.get((mb.owner, mb.chain))
      if bnds is None:
        chain_mac_bounds[(mb.owner, mb.chain)] = [cur_edge, cur_edge]
      else:
        bnds[1] = cur_edge

    active_insts_at_edge: dict[int, dict[str, Any]] = {}
    for inst, mlist in by_inst_m.items():
      eff_own = mlist[0].owner
      inst_lanes = sum(m.valid_lanes for m in mlist)
      inst_chains = sorted({m.chain for m in mlist})
      inst_blocks = len({m.pe_block for m in mlist})
      per_inst_mac_edges_count[inst] += 1
      ibnds = per_inst_mac_bounds[inst]
      if ibnds is None:
        per_inst_mac_bounds[inst] = [cur_edge, cur_edge]
      else:
        ibnds[1] = cur_edge
      last_mac_edge_by_inst[inst] = cur_edge
      active_insts_at_edge[inst] = {
        "instance": inst,
        "owner": eff_own,
        "owner_str": f"ctx{eff_own[0]}_gen{eff_own[1]}",
        "task_key": joiner.task_key_by_owner.get(eff_own),
        "phase_generation": mlist[0].phase_generation,
        "logical_chains": inst_chains,
        "valid_lanes": inst_lanes,
        "pe_blocks": inst_blocks,
        "line": facts.edge_line_by_inst.get(inst),
      }

    # ---- 3d. Same-edge concurrency & full-grant partial-MAC snapshot accumulation ----
    n_active = len(active_insts_at_edge)
    in_shared = _v4_edge_in_intervals(shared_intervals, cur_edge)
    if n_active > 0 or in_shared:
      active_inst_histogram[n_active] += 1
    if in_shared:
      shared_active_inst_histogram[n_active] += 1

    if n_active > 0:
      by_own_at_edge: dict[tuple[int, int], list[dict[str, Any]]] = defaultdict(list)
      for rec in active_insts_at_edge.values():
        by_own_at_edge[rec["owner"]].append(rec)

      for own_k, recs in by_own_at_edge.items():
        if len(recs) >= 2:
          ostr = f"ctx{own_k[0]}_gen{own_k[1]}"
          same_task_2vme_count[ostr] += 1
          if len(same_task_2vme_samples[ostr]) < 8:
            same_task_2vme_samples[ostr].append(
              {
                "edge": cur_edge,
                "instances": [
                  {k: v for k, v in r.items() if k not in ("owner", "task_key")} for r in recs
                ],
              }
            )

      distinct_tks = {
        rec["task_key"] for rec in active_insts_at_edge.values() if rec["task_key"] is not None
      }
      if len(by_own_at_edge) >= 2 and len(distinct_tks) >= 2:
        cross_task_mac_count += 1
        if len(cross_task_mac_samples) < 8:
          cross_task_mac_samples.append(
            {
              "edge": cur_edge,
              "instances": [
                {k: v for k, v in active_insts_at_edge[i].items() if k not in ("owner", "task_key")}
                for i in sorted(active_insts_at_edge)
              ],
            }
          )

      if n_active > max_simultaneous_mac_instances:
        max_simultaneous_mac_instances = n_active
        peak_edge_snapshot = {
          "edge": cur_edge,
          "in_shared_full_pool_window": in_shared,
          "active_count": n_active,
          "instances": [
            {k: v for k, v in active_insts_at_edge[i].items() if k not in ("owner", "task_key")}
            for i in sorted(active_insts_at_edge)
          ],
        }

      full_hit = False
      if in_shared and n_active == instances and len(by_own_at_edge) == 2 and len(distinct_tks) == 2:
        counts_sorted = sorted(len(v) for v in by_own_at_edge.values())
        if (
          (topology == "1+1" and instances == 2 and counts_sorted == [1, 1])
          or (topology == "2+1" and instances == 3 and counts_sorted == [1, 2])
          or (topology == "2+2" and instances == 4 and counts_sorted == [2, 2])
        ):
          full_hit = True
          all_n_mac_count += 1
          if len(all_n_mac_samples) < 16:
            all_n_mac_samples.append(
              {
                "edge": cur_edge,
                "run": joiner.locked_run,
                "tile": tile_id,
                "instances": [
                  {
                    k: v
                    for k, v in active_insts_at_edge[i].items()
                    if k not in ("owner", "task_key")
                  }
                  for i in range(instances)
                ],
              }
            )

      cur_inst_set = set(active_insts_at_edge.keys())
      if (
        prev_mac_edge is not None
        and cur_edge == prev_mac_edge + 1
        and len(prev_mac_insts) < instances
        and len(cur_inst_set) < instances
        and (prev_mac_insts | cur_inst_set) == set(range(instances))
        and len(stitched_adjacent_pairs) < 8
      ):
        stitched_adjacent_pairs.append([prev_mac_edge, cur_edge])
      prev_mac_edge = cur_edge
      prev_mac_insts = cur_inst_set

      if in_shared and not full_hit:
        missing_now = [i for i in range(instances) if i not in active_insts_at_edge]
        if missing_now and all(last_mac_edge_by_inst[m] is not None for m in missing_now):
          gap_now = max(cur_edge - int(last_mac_edge_by_inst[m]) for m in missing_now)  # type: ignore[arg-type]
          if closest_gap_to_full is None or gap_now < closest_gap_to_full:
            closest_gap_to_full = gap_now

      if in_shared and 1 <= n_active < instances:
        partial_total_edges += 1
        missing_facts: list[dict[str, Any]] = []
        for mi in range(instances):
          if mi in active_insts_at_edge:
            continue
          mrow = facts.edge_row_by_inst.get(mi, {})
          mg = _v4_find_grant_for_inst(closed_grants, cur_edge, mi)
          missing_facts.append(
            {
              "instance": mi,
              "owner": f"ctx{mg['owner'][0]}_gen{mg['owner'][1]}" if mg is not None else None,
              "phase_generation": int(mg["phase_generation"]) if mg is not None else None,
              "stall_bits": list(facts.stall_bits_by_inst.get(mi, ())),
              "source_delivery_kind": facts.stall_kind_by_inst.get(mi),
              "l_fire": int(mrow.get("l_fire") or 0),
              "d_valid": int(mrow.get("d_valid") or 0),
              "bank_live": int(mrow.get("bank_live") or 0),
              "line": facts.edge_line_by_inst.get(mi),
            }
          )
        snap = {
          "edge": cur_edge,
          "active_count": n_active,
          "active_instances": sorted(active_insts_at_edge.keys()),
          "missing_instances": [mf["instance"] for mf in missing_facts],
          "missing_facts": missing_facts,
        }
        if len(partial_first) < 4:
          partial_first.append(snap)
        partial_last.append(snap)
        if not partial_peak or n_active > partial_peak[0]["active_count"]:
          partial_peak = [snap]
        elif n_active == partial_peak[0]["active_count"] and len(partial_peak) < 4:
          partial_peak.append(snap)

  # ---- 4. Post-EOF Integrity & Anti-Forgery Assertions ----
  summary = joiner.finish()
  locked_run = summary.locked_run
  seen_edges_count = summary.edges_streamed
  observed_am_banks_by_inst = summary.observed_banks_by_inst
  per_inst_diag_zero_cancel = summary.diag_zero_cancel_by_inst
  per_inst_stall_hist = summary.stall_hist_by_inst

  # 4b. Fail-closed independent injection refusal (BLOCKER-4):
  raw_injection_detected = bool(raw_injection_sources) or svc_inj
  if raw_injection_detected and not injected:
    fail(
      f"artificial_fixed_delay_or_injected_alignment_used_to_sign_capability: "
      f"raw injection detected ({raw_injection_sources}) while injected=False"
    )

  # 4c. Exact mathematical MAC work conservation per (owner, chain) (BLOCKER-2):
  mac_work_by_owner: dict[str, dict[str, Any]] = {}
  for own in sorted(known_owners):
    ostr = f"ctx{own[0]}_gen{own[1]}"
    sname = slot_by_owner[own]
    exp_map = pol_exp_macs[sname]
    per_ch_rep: dict[str, dict[str, int]] = {}
    for ch_id, exp_v in sorted(exp_map.items()):
      got_v = int(summary.macs_by_owner_chain[own].get(ch_id, 0))
      if got_v != exp_v:
        fail(
          f"duplicate_or_recomputed_macs: owner {own} chain {ch_id} "
          f"actual effective MACs {got_v} != expected {exp_v}"
        )
      per_ch_rep[str(ch_id)] = {"expected": exp_v, "actual": got_v}
    mac_work_by_owner[ostr] = per_ch_rep

  # 4d. Asymmetric dual-AM continuation diagnostic (CONCERN-1):
  asym_continuations: list[dict[str, Any]] = []
  for own in sorted(known_owners):
    sname = slot_by_owner[own]
    pol = policies_by_slot[sname]
    by_slot: dict[int, list[tuple[int, int, int]]] = defaultdict(list)
    for ch_id, ch_spec in enumerate(pol.get("chains", ())):
      lslot, bk = pol_banks[sname][ch_id]
      by_slot[lslot].append((ch_id, bk, int(ch_spec["k"])))
    for lslot, entries in by_slot.items():
      if len(entries) == 2 and entries[0][2] != entries[1][2]:
        entries.sort(key=lambda t: t[2])
        short_ch, short_bk, short_k = entries[0]
        long_ch, long_bk, long_k = entries[1]
        sb = chain_mac_bounds.get((own, short_ch))
        lb = chain_mac_bounds.get((own, long_ch))
        cont_ok = bool(sb is not None and lb is not None and lb[1] > sb[1])
        asym_continuations.append(
          {
            "owner": f"ctx{own[0]}_gen{own[1]}",
            "logical_slot": lslot,
            "short_chain": short_ch,
            "short_bank": short_bk,
            "short_k": short_k,
            "short_mac_span": sb,
            "long_chain": long_ch,
            "long_bank": long_bk,
            "long_k": long_k,
            "long_mac_span": lb,
            "continued_after_short_chain": cont_ok,
          }
        )

  # Deduplicate capped partial_mac_windows (<= 12 entries: first 4, peak 4, last 4):
  partial_windows_capped: list[dict[str, Any]] = []
  seen_pe: set[int] = set()
  for bucket in (partial_first, partial_peak, list(partial_last)):
    for item in bucket:
      if item["edge"] not in seen_pe:
        seen_pe.add(item["edge"])
        partial_windows_capped.append(item)

  # ---- 5. Honest Capability Verdict & Pinpointed V4-24 Blocker Attribution ----
  blockers_for_v4_24: list[dict[str, Any]] = []
  missing_instances: list[int] = []
  cap_ok = False

  if injected or raw_injection_detected:
    cap_ok = False
    blockers_for_v4_24.append(
      {
        "reason": "injected_run_cannot_sign_capability",
        "raw_injection_sources": raw_injection_sources,
      }
    )
  elif topology in ("1", "single_1"):
    granted = sorted(
      {i for g in closed_grants for i in range(instances) if (int(g["grant_mask"]) >> i) & 1}
    )
    cap_ok = bool(granted) and all(per_inst_mac_edges_count[i] > 0 for i in granted)
    missing_instances = [i for i in granted if per_inst_mac_edges_count[i] == 0]
  elif topology == "single_2":
    if len(known_owners) != 1:
      fail(f"topology 'single_2' expects 1 owner, got {len(known_owners)}")
    sole_own = next(iter(known_owners))
    sole_str = f"ctx{sole_own[0]}_gen{sole_own[1]}"
    cap_ok = same_task_2vme_count.get(sole_str, 0) > 0
    if not cap_ok:
      granted = sorted(
        {i for g in closed_grants for i in range(instances) if (int(g["grant_mask"]) >> i) & 1}
      )
      missing_instances = granted
  else:
    # Full-pool 1+1, 2+1, 2+2 (FOUR_MAC):
    cap_ok = bool(shared_intervals) and all_n_mac_count > 0
    if not cap_ok:
      peak_active = (
        {int(item["instance"]) for item in peak_edge_snapshot["instances"]}
        if peak_edge_snapshot is not None
        else set()
      )
      missing_instances = [i for i in range(instances) if i not in peak_active]
      reasons: list[str] = []
      if not shared_intervals:
        reasons.append("empty_shared_full_pool_grant_window")
      if stitched_adjacent_pairs:
        reasons.append("adjacent_edges_stitched_only")
      else:
        reasons.append(f"max_simultaneous_mac_instances_{max_simultaneous_mac_instances}_below_{instances}")
      for inst in range(instances):
        in_g = any((int(g["grant_mask"]) >> inst) & 1 for g in closed_grants)
        blockers_for_v4_24.append(
          {
            "instance": inst,
            "reasons": reasons,
            "mac_edges_count": per_inst_mac_edges_count[inst],
            "mac_span": per_inst_mac_bounds[inst],
            "first_unmet_prerequisite": _v4_classify_unmet_prereq(
              per_inst_stall_hist[inst],
              in_grant=in_g,
              l_fires=per_inst_l_fires[inst],
              d_valids=per_inst_d_valids[inst],
            ),
            "dominant_stall_bits": dict(per_inst_stall_hist[inst].most_common(5)),
            "closest_gap_to_full": closest_gap_to_full,
          }
        )

  four_mac_bookmark: dict[str, Any] | None = None
  if topology == "2+2" and instances == 4:
    four_mac_bookmark = {
      "bookmark": "FOUR_MAC",
      "verdict": "PASS" if cap_ok else "FAIL",
      "injected_run": bool(injected or raw_injection_detected),
      "all_four_mac_edges_count": all_n_mac_count,
      "sample_witnesses": all_n_mac_samples[:8],
      "max_simultaneous_mac_instances": max_simultaneous_mac_instances,
      "peak_edge_snapshot": peak_edge_snapshot,
      "full_grant_partial_mac_total_edges": partial_total_edges,
      "full_grant_partial_mac_windows": partial_windows_capped,
      "stitched_adjacent_pairs": stitched_adjacent_pairs,
    }

  return {
    "schema": "cn_cu_v4_multi_mac_diag/v1",
    "run": locked_run,
    "tile": tile_id,
    "instances": instances,
    "topology": topology,
    "injected_run": bool(injected or raw_injection_detected),
    "raw_injection_detected": raw_injection_detected,
    "raw_injection_sources": raw_injection_sources,
    "delayed_beats_by_ctx": delayed_beats_by_ctx,
    "edges_streamed": seen_edges_count,
    "shared_full_pool_grant_window": [list(iv) for iv in shared_intervals],
    "phase_grants": [
      {
        "owner": f"ctx{g['owner'][0]}_gen{g['owner'][1]}",
        "ctx_slot": g["owner"][0],
        "t_open": int(g["t_open"]),
        "t_rel": int(g["t_rel"]),
        "phase_grant_mask": hex(int(g["grant_mask"])),
        "phase_generation": int(g["phase_generation"]),
      }
      for g in closed_grants
    ],
    "mac_work_by_owner": mac_work_by_owner,
    "per_instance": {
      str(i): {
        "mac_edges_count": per_inst_mac_edges_count[i],
        "mac_span": per_inst_mac_bounds[i],
        "observed_am_banks": sorted(observed_am_banks_by_inst[i]),
        "diag_zero_or_cancel": per_inst_diag_zero_cancel[i],
        "stall_bits_histogram": dict(per_inst_stall_hist[i]),
      }
      for i in range(instances)
    },
    "dual_am_capacity": {
      "max_live_am_banks": max_live_am_banks,
      "four_live_am_edges_count": four_live_am_edges_count,
      "four_live_am_sample_edges": four_live_am_sample_edges,
      "asymmetric_continuations": asym_continuations,
    },
    "concurrency": {
      "max_simultaneous_mac_instances": max_simultaneous_mac_instances,
      "active_instance_histogram": {str(k): v for k, v in sorted(active_inst_histogram.items())},
      "shared_window_active_histogram": {
        str(k): v for k, v in sorted(shared_active_inst_histogram.items())
      },
      "same_task_2vme_mac_counts": dict(sorted(same_task_2vme_count.items())),
      "same_task_2vme_samples": dict(sorted(same_task_2vme_samples.items())),
      "cross_task_mac_count": cross_task_mac_count,
      "cross_task_mac_samples": cross_task_mac_samples,
      "all_n_mac_count": all_n_mac_count,
      "all_n_mac_samples": all_n_mac_samples,
      "stitched_adjacent_pairs": stitched_adjacent_pairs,
      "peak_edge_snapshot": peak_edge_snapshot,
      "closest_gap_to_full": closest_gap_to_full,
      "full_grant_partial_mac_total_edges": partial_total_edges,
      "full_grant_partial_mac_windows": partial_windows_capped,
    },
    "four_mac_bookmark": four_mac_bookmark,
    "integrity_verdict": "PASS",
    "capability_verdict": "PASS" if cap_ok else "FAIL",
    "missing_instances": missing_instances,
    "blockers_for_v4_24": blockers_for_v4_24,
  }


def v4_diagnose_concurrent_mac_capture(
  capture_dir: Path,
  *,
  instances: int,
  policies_by_slot: Mapping[str, Mapping[str, Any]],
  slot_by_owner: Mapping[tuple[int, int], str],
  topology: str,
  injected: bool = False,
  task_limit: int | None = None,
) -> dict[str, Any]:
  """Stream a cn_cu_v4_onetile/v1 capture directory through v4_diagnose_concurrent_mac_streams."""
  from hardware.coral_nexus.verification.checkers.cu_edges_check import iter_pair_rows
  from hardware.coral_nexus.verification.checkers.cu_v4_physical_join import load_capture_join_context
  from hardware.coral_nexus.verification.checkers.cu_v4_probe_check import iter_v4_probe_stream

  ctx = load_capture_join_context(capture_dir)

  return v4_diagnose_concurrent_mac_streams(
    instances=instances,
    policies_by_slot=policies_by_slot,
    slot_by_owner=slot_by_owner,
    edges_rows=iter_pair_rows(ctx.passive_dir, ctx.window, instances=instances),
    stall_rows=iter_v4_probe_stream(
      ctx.probe_dir / "stall_and_am.jsonl",
      stream="stall_and_am",
      request_bounds=ctx.streams_req["stall_and_am"],
      run=ctx.passive_run,
      instances=instances,
      last_edge=ctx.last_edge,
    ),
    w1_rows=iter_v4_probe_stream(
      ctx.probe_dir / "w1_budget.jsonl",
      stream="w1_budget",
      request_bounds=ctx.streams_req["w1_budget"],
      run=ctx.passive_run,
      instances=instances,
      last_edge=ctx.last_edge,
    ),
    uce_rows=iter_v4_probe_stream(
      ctx.probe_dir / "uce_issue.jsonl",
      stream="uce_issue",
      request_bounds=ctx.streams_req["uce_issue"],
      run=ctx.passive_run,
      instances=instances,
      last_edge=ctx.last_edge,
    ),
    mfe_rows=iter_v4_probe_stream(
      ctx.probe_dir / "mfe_w6.jsonl",
      stream="mfe_w6",
      request_bounds=ctx.streams_req["mfe_w6"],
      run=ctx.passive_run,
      instances=instances,
      last_edge=ctx.last_edge,
    ),
    w4_rows=iter_v4_probe_stream(
      ctx.probe_dir / "w4_payload.jsonl",
      stream="w4_payload",
      request_bounds=ctx.streams_req["w4_payload"],
      run=ctx.passive_run,
      instances=instances,
      last_edge=ctx.last_edge,
    ),
    expected_run=ctx.passive_run,
    tile_id=0,
    topology=topology,
    injected=injected,
    services_doc=ctx.services_doc,
    task_limit=task_limit,
    owner_task_keys=ctx.owner_task_keys,
    strict_physical_join=True,
    text_bases_by_slot=ctx.text_bases_by_slot,
  )


def v4_evaluate_multi_control(
  control_kind: str,
  *,
  baseline_diag: Mapping[str, Any],
  control_diag: Mapping[str, Any],
  baseline_metrics: Mapping[str, Any] | None = None,
  control_metrics: Mapping[str, Any] | None = None,
  min_shift: int = 150,
) -> dict[str, Any]:
  """Evaluate AT-02 reverse-submit fairness (MAT-19) & single-side backpressure isolation."""
  if control_kind == "reverse_submit":
    fwd_grants = baseline_diag["phase_grants"]
    rev_grants = control_diag["phase_grants"]
    if len(fwd_grants) < 2 or len(rev_grants) < 2:
      fail("reverse_submit_starvation: expected at least 2 phase grants in both forward and reverse runs")
    fwd_first_ctx = int(fwd_grants[0]["ctx_slot"])
    rev_first_ctx = int(rev_grants[0]["ctx_slot"])
    if rev_first_ctx == fwd_first_ctx:
      fail(
        f"reverse_submit_starvation: first granted context did not reverse "
        f"(fwd={fwd_first_ctx}, rev={rev_first_ctx})"
      )
    fwd_masks = {int(g["ctx_slot"]): int(str(g["phase_grant_mask"]), 16) for g in fwd_grants}
    rev_masks = {int(g["ctx_slot"]): int(str(g["phase_grant_mask"]), 16) for g in rev_grants}
    if fwd_masks.get(0) == rev_masks.get(0) or fwd_masks.get(1) == rev_masks.get(1):
      fail(
        f"hardcoded_physical_instance_in_program: physical grant masks failed to flip under reverse submit "
        f"(fwd={fwd_masks}, rev={rev_masks})"
      )
    if baseline_diag.get("integrity_verdict") != "PASS" or control_diag.get("integrity_verdict") != "PASS":
      fail("reverse_submit_starvation: integrity failure in forward or reverse run")
    return {
      "control": control_kind,
      "verdict": "PASS",
      "fwd_first_ctx": fwd_first_ctx,
      "rev_first_ctx": rev_first_ctx,
      "fwd_masks": {str(k): hex(v) for k, v in sorted(fwd_masks.items())},
      "rev_masks": {str(k): hex(v) for k, v in sorted(rev_masks.items())},
      "rev_all_n_mac_count": int(control_diag["concurrency"]["all_n_mac_count"]),
    }

  if control_kind == "single_side_backpressure":
    bm = baseline_metrics or {}
    cm = control_metrics or {}
    target_ctx = int(cm.get("target_ctx", 0))
    peer_ctx = 1 - target_ctx
    delayed = {int(k): int(v) for k, v in (control_diag.get("delayed_beats_by_ctx") or {}).items()}
    if delayed.get(target_ctx, 0) <= 0:
      fail(f"single_side_backpressure_corrupts_peer: target ctx{target_ctx} had 0 delayed beats")
    if delayed.get(peer_ctx, 0) != 0:
      fail(
        f"single_side_backpressure_corrupts_peer: peer ctx{peer_ctx} unexpectedly delayed "
        f"({delayed.get(peer_ctx)} beats)"
      )
    if not control_diag.get("injected_run") or control_diag.get("capability_verdict") != "FAIL":
      fail(
        "artificial_fixed_delay_or_injected_alignment_used_to_sign_capability: "
        "injected backpressure run MUST NOT pass capability_verdict"
      )
    b_close = int(bm["target_inbound_close"])
    c_close = int(cm["target_inbound_close"])
    shift = c_close - b_close
    if shift < min_shift:
      fail(
        f"single_side_backpressure_corrupts_peer: target ctx{target_ctx} inbound close shift "
        f"{shift} < {min_shift}"
      )
    peer_first_mac = int(cm["peer_first_mac"])
    if not (peer_first_mac < c_close):
      fail(
        f"single_side_backpressure_corrupts_peer: peer ctx{peer_ctx} first MAC ({peer_first_mac}) "
        f"did not progress before target ctx{target_ctx} delayed inbound close ({c_close})"
      )
    return {
      "control": control_kind,
      "verdict": "PASS",
      "target_ctx": target_ctx,
      "peer_ctx": peer_ctx,
      "delayed_beats_by_ctx": {str(k): v for k, v in sorted(delayed.items())},
      "target_inbound_shift": shift,
      "peer_first_mac": peer_first_mac,
      "target_inbound_close": c_close,
    }

  fail(f"unknown V4-23 multi-MAC control kind: {control_kind!r}")
