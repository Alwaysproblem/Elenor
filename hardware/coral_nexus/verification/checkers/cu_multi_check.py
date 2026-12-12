"""T007: authenticate per-instance accepted work and closure on one cold P1 window.

Tile-wide service and frontend buses occur once, on row zero. All instance
rows for an edge are simultaneous. Only the intersection of effective PE
accepts is a concurrency witness; E2, retirement and busy are not substitutes.
"""

from __future__ import annotations

import hashlib
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path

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
from pipeline_validator.package import PackageError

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
    "chain",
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
    "active_mask",
    "release_mask",
    "busy_mask",
    "commit_mask",
    "flag_mask",
  )
)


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
    stage, lane = e["stage"], uint(e, "lane", 4)
    if (stage, lane) in seen:
      fail("duplicate frontend lane")
    seen.add((stage, lane))
    ctx = uint(e, "ctx_slot", 1)
    phase = phases[ctx]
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
          matrix.step == "drain"
          and decode_tss(uint(e, "drain_row", 32)) != (matrix.mt, matrix.drain_row)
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
  edge: int, events_in: list[dict], chain: Chain, tags: dict[int, Parent], counts: Counts
) -> None:
  blocks = 0
  for e in events_in:
    parent = tags.get(uint(e, "tag"))
    if parent is None or parent.matrix.binding != chain.binding or parent.matrix.step != "mac":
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
      or parent.matrix.mt != uint(e, "mt_index", 4)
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
  drain: deque[tuple[int, int]] = field(default_factory=deque)

  def check(
    self, edge: int, items: list[dict], chain: Chain, tags: dict[int, Parent]
  ) -> tuple[int, int]:
    commits: dict[str, int] = {}
    source: dict[int, tuple[int, int]] = {}
    flags: dict[int, tuple[int, int]] = {}
    seen: set[tuple[str, int]] = set()
    drain_pop = None
    for item in items:
      stage = item["stage"]
      tag = uint(item, "tag")
      parent = tags.get(tag)
      if parent is None or not parent.checked or parent.matrix.binding != chain.binding:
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
          if rob_key & 1 != tag & 1:
            fail("RS child owner differs from E2")
          if step == "mac" and (
            uint(item, "vl", 8) != parent.tn or parent.final_leading_strip != edge
          ):
            fail("MAC extent or final leading strip differs from RS dequeue")
          if step == "drain":
            if lane != 0 or uint(item, "row", 8) != parent.matrix.drain_row:
              fail("drain selected a different row or lane")
            drain_pop = (tag, child, rob_key)
          parent.popped += 1
          if step != "drain" and parent.popped == parent.children:
            self.awaiting_vmert.append(tag)
      elif stage == "drain":
        child = uint(item, "child", 2)
        rob_key = uint(item, "rob_key", 32)
        if drain_pop != (tag, child, rob_key):
          fail("drain enqueue without matching Zvt consumption")
        drain_pop = None
        self.drain.append((tag, rob_key))
      elif stage == "writeback":
        key = tag, uint(item, "rob_key", 32)
        if not self.drain or self.drain.popleft() != key or parent.written >= parent.popped:
          fail("dropped, reordered or duplicate vector drain writeback")
        parent.written += 1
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
    if drain_pop is not None:
      fail("Zvt consumed a drain without enqueuing its response")
    if commits and (commits.keys() != {"vmert", "commit", "settle"} or len(set(commits.values())) != 1):
      fail("VMERT, exported commit and settlement lane disagree")
    if source != flags:
      fail("lost, spurious or altered per-block flag delivery")
    return int(bool(commits)), sum(1 << b for b in flags)

  def closed(self) -> bool:
    return not (self.rs or self.awaiting_vmert or self.vmert or self.drain)


def _check_slot(row: dict, phase: Phase, chain: Chain, releasing: bool, busy: int) -> bool:
  edge, binding = row["edge"], chain.binding
  if (
    owner_key(row["owner"]) != owner_key(phase.entry["owner"])
    or uint(row, "phase_generation") != phase.grant.phase_generation
    or uint(row, "logical_slot", 1) != binding.logical_slot
  ):
    fail("grant owner, phase or slot changed while live")
  state = row["chain"]
  if edge <= chain.entry["accepted"]:
    if state is not None or releasing or busy & (1 << binding.instance):
      fail("route active before chain open")
    return False
  if (
    not isinstance(state, dict)
    or uint(state, "logical_chain", 6) != binding.chain
    or uint(state, "am_bank", 1) != binding.bank
    or uint(state, "move_key", 32) != chain.entry["move_key"]
  ):
    fail("chain/AM mapping or incarnation changed")
  if uint(state, "end", 1):
    if (
      chain.ended
      or uint(state, "op_seq", 32) != chain.end_seq
      or edge > chain.end_retired
      or edge >= chain.entry["published"]
      or not uint(state, "settled", 1)
      or busy & (1 << binding.instance)
      or any(not p.delivered for p in chain.parents)
    ):
      fail("missing or wrong END before W6")
    chain.ended = edge
  if releasing:
    if (
      not chain.ended
      or not uint(state, "settled", 1)
      or busy & (1 << binding.instance)
      or chain.entry["published"] > edge
    ):
      fail("phase released before all own obligations closed")
    phase.selector.complete(binding)
  return True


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
  for index, tile in enumerate(common):
    edge = tile["edge"]
    active, releasing = uint(tile, "active_mask", 2), uint(tile, "release_mask", 2)
    busy = uint(tile, "busy_mask", n)
    leased: dict[int, tuple[Phase, Chain]] = {}
    expected_active = 0
    for ctx, phase in phases.items():
      if phase.entry["accepted"] >= edge or phase.released:
        continue
      expected_active |= 1 << ctx
      for chain in phase.chains.values():
        p = chain.binding.instance
        if p in leased:
          fail("overlapping grants to one physical instance")
        leased[p] = phase, chain
      if releasing & (1 << ctx):
        phase.released = edge
    if active != expected_active or releasing & ~active:
      fail("missing, early or repeated group release")
    _frontend(tile, phases, tags, drains)
    commit_mask = flag_mask = 0
    for j in range(index * n, (index + 1) * n):
      row = rows[j]
      p = row["instance"]
      if uint(row, "conflict", 1):
        fail("ambiguous route or mapping")
      pipeline, compute = events(row, "pipeline"), events(row, "compute")
      if p not in leased:
        if any(row[k] is not None for k in ("owner", "phase_generation", "logical_slot", "chain")):
          fail("ungranted instance claims an owner")
        if pipeline or compute or busy & (1 << p):
          fail("unowned physical work")
        continue
      phase, chain = leased[p]
      closing = phase.released == edge
      if not _check_slot(row, phase, chain, closing, busy):
        if pipeline or compute:
          fail("work before chain open")
        continue
      if (pipeline or compute) and chain.ended:
        fail("physical work after END")
      if (pipeline or compute or not instances[p].closed()) and not busy & (1 << p):
        fail("physical work on an instance reported idle")
      if compute:
        _compute(edge, compute, chain, tags, counts)
      if pipeline:
        committed, flags = instances[p].check(edge, pipeline, chain, tags)
        commit_mask |= committed << p
        flag_mask |= flags << (4 * p)
      if closing and not instances[p].closed():
        fail("phase released with pending RS or response entries")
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
    "entry": chain.entry,
    "end": chain.ended,
    "pairs": pairs,
    "flags": observed,
    "mac_edges": list(chain.macs),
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
  if len(inputs) != 2 or len(outputs) != 1 or len({m["name"] for m in moves}) != 3:
    fail("expected exactly one full transfer per sealed view")
  y = outputs[0]
  ready = max(c.entry["published"] for c in phase.chains.values())
  scratch = [r for r in kernel["frame_envelope"]["regions"] if r["kind"] == "scratch"]
  accesses = [{**v, "offset": v["address"] - base} for v in rows]
  matrix = [v for v in accesses if v["accepted"] <= ready]
  post = [v for v in accesses if v["accepted"] > ready]
  count = len(phase.chains)
  for m in inputs:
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
) -> dict:
  """Grade a normal/passive pair authenticated by read_pair(instances=...)."""
  try:
    first = uint(window, "first_edge", 32)
    last = uint(window["status"]["0"], "posedge_count", 32)
    if instances not in (2, 3) or (instances == 3 and len(cases) != 1):
      fail("unsupported T007 physical configuration or owner count")
    common = _window(rows, first, last, instances)
    work = {ctx: case.pairs for ctx, case in cases.items()}
    facts = _check_services(common, window["admissions"], work=work, outcome="done", multi=True)
    if facts["holds"] or any(uint(r, "ctx_slot") not in cases for r in external):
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
    if instances == 2 and len(cases) == 2 and (
      cases[0].inputs == cases[1].inputs or cases[0].outputs == cases[1].outputs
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
      if case.blocks != instances - 1 or sum(case.chain_pairs) != case.pairs:
        fail("wrong T007 reference chain count or operand extent")
      subset: dict = {
        key: [a for a in facts[key] if a["owner"]["ctx_slot"] == ctx]
        for key in ("actions", "phases", "helpers")
      }
      subset["frame_bases"] = {ctx: facts["frame_bases"][ctx]}
      audit = progress[ctx]
      moves, _ = _bind(subset, task, kernel, audit["event_incarnations"], case.blocks, 1, grouped=True)
      phase = bind_phase(task, subset["actions"], kernel, programs[ctx], audit, instances, case.blocks)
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
      vectors = [v for v in facts["vectors"] if v["ctx_slot"] == ctx]
      base = facts["frame_bases"][ctx]
      row_bytes = programs[ctx].target["capabilities"]["drain_buffer_per_instance"]["row_bytes"]
      task_report.update(
        _vectors(vectors, task_report["moves"], phase, kernels[ctx], base, progress[ctx], row_bytes)
      )
    return {
      **report,
      "instances": instances,
      "tasks": reports,
      "counts": {**facts["counts"], **counts.values},
      "common_mac_edges": _intersection([c for p in phases.values() for c in p.chains.values()], instances),
    }
  except CaptureError:
    raise
  except PackageError as exc:
    raise CaptureError("FAIL", f"unauthorized selector or chain: {exc}") from exc
  except (KeyError, IndexError, TypeError, ValueError, OSError, StopIteration) as exc:
    raise CaptureError("INCOMPLETE", f"missing or malformed multi-instance evidence: {exc}") from exc
