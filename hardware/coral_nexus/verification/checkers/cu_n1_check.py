"""N1 P1 checker. Join independently by W1 owner, descriptor tag and wire segment ID.

No timing constants. A bank data beat, the local response, remote ACK, MFE terminal,
W6 publication and program phase signal are distinct events.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, NoReturn

from hardware.coral_nexus.scripts.derive_w4_bounds import bounds_env, load_constraints
from hardware.coral_nexus.verification.checkers.cu_edges_check import (
  CaptureError,
  Counts,
  events,
  fail,
  owner_key,
  uint,
)

_IN = ("remote_req", "remote_rsp", "local_req", "frame_write", "local_rsp", "remote_ack")
_OUT = ("local_req", "frame_read", "local_rsp", "remote_req", "remote_rsp", "remote_ack")
_VECTOR_KEY = ("ctx_slot", "ctx_generation", "op_seq", "subop", "address", "length", "write")


def _missing(reason: str) -> NoReturn:
  raise CaptureError("INCOMPLETE", reason)


def _extent(record: dict) -> tuple[int, int, int]:
  return uint(record, "frame_offset", 32), uint(record, "l2_offset", 32), uint(record, "length", 32)


def _binding(record: dict) -> tuple[int, ...]:
  return tuple(
    uint(record, k, 32) for k in ("frame_generation", "binding", "binding_generation", "inbound")
  )


@dataclass
class _Move:
  submit: dict
  accepted: int
  owner: tuple[int, ...]
  beat_bytes: int
  done_bytes: int = 0
  segment: int | None = None
  size: int = 0
  cancel: int | None = None
  terminal: int | None = None
  legs: list[dict] = field(default_factory=list)

  def leg(self, event: dict, edge: int, used: set[int]) -> None:
    stage = event["stage"]
    inbound = self.submit["inbound"]
    seq = _IN if inbound else _OUT
    if _binding(event) != _binding(self.submit) or self.owner[1:3] != (
      uint(event, "ctx_slot"),
      uint(event, "ctx_generation"),
    ):
      fail("segment owner or allocation generation differs from descriptor")
    segment = uint(event, "segment", 32)
    if self.segment is None:
      if stage != seq[0] or segment in used:
        fail("segment does not start with a unique request")
      used.add(segment)
      self.segment = segment
      self.size = uint(event, "length", 32)
      self.legs.append({"segment": segment, "beats": []})
    if self.segment != segment:
      fail("wrong segment or reused live descriptor")
    leg = self.legs[-1]
    status = uint(event, "status", 32)
    if stage == "remote_ack" and self.cancel is not None and status == 1:
      if not inbound or "remote_rsp" not in leg or "local_req" in leg:
        fail("isolation ACK did not settle a cancelled inbound response")
      leg["isolated"] = edge
      self.segment = None
      return
    if status:
      fail(f"unexpected {stage} status {status}")
    if stage not in seq or (stage in leg and stage not in ("frame_read", "frame_write")):
      fail(f"unexpected or duplicate service: {stage}")
    index = seq.index(stage)
    if index and seq[index - 1] not in leg:
      _missing(f"{stage} without {seq[index - 1]}")
    if index and leg[seq[index - 1]] >= edge:
      fail("impossible same-segment handshake order")
    if stage in ("remote_req", "local_req"):
      frame, l2, n = _extent(self.submit)
      if (
        not self.size
        or self.done_bytes + self.size > n
        or _extent(event) != (frame + self.done_bytes, l2 + self.done_bytes, self.size)
      ):
        fail("segment skipped, repeated or exceeded descriptor bytes")
      leg.update(frame_offset=event["frame_offset"], l2_offset=event["l2_offset"], length=self.size)
    if stage in ("frame_read", "frame_write"):
      if "local_rsp" in leg or (leg["beats"] and leg["beats"][-1] >= edge):
        fail("bank beat repeated or delivered after settlement")
      leg["beats"].append(edge)
    if stage == "local_rsp":
      # The N1 Frame allocator aligns stripes and bank bases to a bank word. A segment
      # starting within a word needs every touched beat, not just any write/read pulse.
      touched = (leg["frame_offset"] % self.beat_bytes + self.size + self.beat_bytes - 1) // self.beat_bytes
      if len(leg["beats"]) != touched:
        _missing("bank data beat count does not cover the accepted range")
    leg[stage] = edge
    if stage == "remote_ack":
      self.done_bytes += self.size
      self.segment = None

  def close(self, event: dict, edge: int, *, scoped: bool = False) -> None:
    if self.segment is not None:
      _missing("descriptor closed with a segment outstanding")
    if self.legs and max(self.legs[-1].get(k, 0) for k in ("remote_ack", "isolated")) >= edge:
      fail("descriptor terminal before wire settlement")
    status = uint(event, "status", 2)
    # A late mark can lose to a completed descriptor. The effect cannot be
    # rolled back; require the full successful byte proof in that case.
    if self.cancel is not None and not (scoped and status == 0):
      if status != 1 or not self.submit["inbound"]:
        fail("expected an isolated inbound cancellation")
    elif status != 0:
      fail("unsuccessful descriptor without cancellation")
    elif self.done_bytes != self.submit["length"]:
      _missing("descriptor closed without complete byte coverage")
    self.terminal = edge


def _check_authority(admission: dict, submit: dict) -> None:
  frame, l2, size = _extent(submit)
  for view in admission["bindings"]:
    if view["binding_id"] != uint(submit, "binding", 32):
      continue
    if (
      uint(submit, "inbound", 1) != view["dir_in"]
      or uint(submit, "binding_generation", 32) != view["binding_generation"]
      or not view["readable" if submit["inbound"] else "writable"]
      or not size
      or not view["frame_offset"] <= frame <= view["frame_offset"] + view["bytes"] - size
      or not view["binding_offset"] <= l2 <= view["binding_offset"] + view["bytes"] - size
    ):
      fail("descriptor exceeds admitted W1 binding, permissions or Frame")
    return
  fail("descriptor binding is not a W1 allocation")


def check_n1(
  rows: list[dict],
  admissions: list[dict],
  *,
  work: dict[int, int],
  outcome: str,
  allow_dual_bank: bool = False,
) -> dict:
  """Validate one cold window. `work` is the independent BF16 operand-pair count per Context."""
  return _check_services(
    rows,
    admissions,
    work=work,
    outcome=outcome,
    multi=False,
    allow_dual_bank=allow_dual_bank,
  )


def _check_services(
  rows: list[dict],
  admissions: list[dict],
  *,
  work: dict[int, int],
  outcome: str,
  multi: bool,
  cancel_edges: dict[int, int] | None = None,
  allow_dual_bank: bool = False,
) -> dict:
  """Check the once-per-Tile W1/MFE/vector/W6 buses, sampled on instance zero.

  N1 additionally has an exclusive chain on this same row. Multi-instance
  grants, PE work and release require all simultaneous rows, checked together
  by cu_multi_check rather than projecting them onto a fictitious N1 lease.
  """
  if not rows or not admissions:
    _missing("missing edge or admission records")
  if outcome not in ("done", "cancel", "fault"):
    raise CaptureError("input_error", "unknown N1 outcome")
  tasks = {owner_key(a.get("owner")): a for a in admissions}
  if (
    len(tasks) != len(admissions)
    or len({o[1] for o in tasks}) != len(tasks)
    or set(work) != {o[1] for o in tasks}
  ):
    fail("ambiguous owner or expected work set")
  scoped = cancel_edges is not None
  if scoped and (not multi or outcome == "done" or set(cancel_edges or ()) != work.keys()):
    fail("invalid scoped cancellation window")

  def cancelled(ctx: int, edge: int) -> bool:
    return cancel_edges is not None and edge >= cancel_edges[ctx]

  entered: dict[tuple, int] = {}
  ops: dict[int, dict] = {}
  credits: dict[tuple, int] = {}
  seen_events: set[tuple] = set()
  inflight: set[tuple] = set()
  active: dict[tuple, int] = {}
  moves: dict[int, _Move] = {}
  segments: set[int] = set()
  seen_work: set[tuple] = set()
  pairs = dict.fromkeys(work, 0)
  vectors: list[dict] = []
  vector: dict[str, Any] | None = None
  held_store: tuple | None = None
  held_read: dict | None = None
  holds: list[dict] = []
  mac_edges: dict[int, list[int]] = {c: [] for c in work}
  phases: list[dict] = []
  helpers: list[dict] = []
  counts = Counts()
  beat_bytes = int(bounds_env(load_constraints())["l1_bank_bytes_per_cycle"])
  live_chain: tuple | None = None
  stored_chain: int | None = None
  open_chains: set[int] = set()
  stored_chains: set[int] = set()
  phase: dict[tuple, int] = {}
  previous_grant: dict[tuple, int] = {}

  def admitted(item: dict) -> tuple[int, ...]:
    key = owner_key(item.get("owner"))
    if key not in entered:
      fail("event for unadmitted owner or generation")
    return key

  for row in rows:
    edge = uint(row, "edge", counts.width)
    if row["run"] != rows[0]["run"] or row["tile"] != 0 or row["instance"] != 0:
      fail("cross-run or non-N1 attribution")
    if not multi and row.keys() != {
      "run",
      "edge",
      "tile",
      "instance",
      "owner",
      "phase_generation",
      "entries",
      "vector",
      "compute",
      "transport",
      "helper",
      "terminal",
      "phase_signal",
    }:
      _missing("missing or unknown N1 P1 sampling fields")
    for entry in events(row, "entries"):
      o = owner_key(entry.get("owner"))
      if o in entered or o not in tasks or uint(entry, "frame_generation") != tasks[o]["frame_generation"]:
        fail("entry does not match independent W1 Task and Frame generation")
      entered[o] = uint(entry, "frame_base", 32)
    # P1 retains the mapping through release, possibly beyond W6 storage.
    lease = admitted(row) if row["owner"] is not None else None
    generation = uint(row, "phase_generation") if lease is not None else row["phase_generation"]
    if not multi and (lease != live_chain or generation != (phase[lease] if lease is not None else None)):
      fail("wrong chain owner or phase generation")
    for item in () if multi else events(row, "compute"):
      if allow_dual_bank:
        if not open_chains:
          fail("PE work after durable chain result")
      elif stored_chain is not None:
        fail("PE work after durable chain result")
      if item.get("stage") != "bf16_pe_accept" or lease is None:
        _missing("compute has no live PE source")
      if (uint(item, "ctx_slot"), uint(item, "ctx_generation")) != lease[1:3]:
        fail("PE parent differs from physical lease")
      identity = tuple(uint(item, k) for k in ("op_seq", "pe_block", "strip", "mt_index", "logical_chain"))
      if (lease, identity) in seen_work:
        fail("duplicate PE work")
      seen_work.add((lease, identity))
      lanes = uint(item, "valid_lanes")
      if not lanes:
        fail("padding reported as PE work")
      counts.add("m_valid_lanes", lanes)
      pairs[lease[1]] += lanes
      if not mac_edges[lease[1]] or mac_edges[lease[1]][-1] != edge:
        mac_edges[lease[1]].append(edge)
    release_tag = None
    for event in events(row, "transport"):
      counts.add("transport_events")
      stage = event.get("stage")
      if event.get("unmatched") or not isinstance(stage, str):
        _missing("unmatched service or stale response")
      tag = uint(event, "move_key", 32)
      delta = event.get("credit_delta")
      if type(delta) is not int or delta != int(stage == "submit") - int(stage == "move_terminal"):
        fail("unbalanced descriptor credit")
      if not multi and stage == "phase_release":
        if (
          release_tag is not None
          or lease is None
          or uint(event, "grant_generation") != generation
          or not uint(event, "settled", 1)
        ):
          fail("stale, duplicate or unsettled phase release")
        release_tag = tag
        continue
      if stage in ("submit", "phase_open", "chain_open"):
        o = admitted(event)
        if tag in ops or uint(event, "frame_generation") != tasks[o]["frame_generation"]:
          fail("repeated tag or wrong Frame generation")
        token = (o, uint(event, "logical_slot"), uint(event, "incarnation"))
        if token in seen_events or token[:2] in active:
          fail("duplicate or still occupied event slot")
        seen_events.add(token)
        active[token[:2]] = tag
        credits[token] = tag
        uint(event, "action")
        uint(event, "op_seq")
        ops[tag] = {**event, "accepted": edge}
        if stage == "submit":
          _check_authority(tasks[o], event)
          direction = (o, event["inbound"])
          if direction in inflight:
            fail("multiple live moves in one direction")
          inflight.add(direction)
          moves[tag] = _Move(event, edge, o, beat_bytes)
        elif multi:
          continue  # Multi grants and opens are matched against all instance lanes.
        elif stage == "phase_open":
          if phase:
            fail("overlapping phases on a single instance")
          grant = uint(event, "grant_generation")
          if grant <= previous_grant.get(o, 0):
            fail("stale phase grant")
          phase[o] = previous_grant[o] = grant
        else:
          if allow_dual_bank:
            if o not in phase or (live_chain is not None and live_chain != o) or len(open_chains) >= 2:
              fail("chain opened without the exclusive phase or exceeds dual-bank capacity")
            if uint(event, "grant_generation") != phase[o] or uint(event, "instance_mask") != 1:
              fail("chain not bound to the live N1 phase mapping")
            live_chain = o
            open_chains.add(tag)
          else:
            if o not in phase or live_chain is not None:
              fail("chain opened without the exclusive phase")
            if uint(event, "grant_generation") != phase[o] or uint(event, "instance_mask") != 1:
              fail("chain not bound to the live N1 phase mapping")
            live_chain = o
        continue
      move = moves.get(tag)
      if move is None or move.terminal is not None or move.accepted >= edge:
        fail("service has no live descriptor")
      if stage == "cancel":
        allowed = cancelled(move.owner[1], edge) if scoped else outcome == "cancel"
        if move.cancel is not None or not allowed:
          fail("unexpected or duplicate move cancellation")
        move.cancel = edge
      elif stage == "move_terminal":
        move.close(event, edge, scoped=scoped)
        inflight.remove((move.owner, move.submit["inbound"]))
      elif stage in _IN or stage in _OUT:
        move.leg(event, edge, segments)
      else:
        _missing(f"unknown service stage {stage}")
    v = row["vector"]
    if held_read is not None:
      if (
        not isinstance(v, dict)
        or v.get("stage") not in ("response", "held")
        or any(held_read[k] != v[k] for k in ("matched", "status", "data", "mask"))
      ):
        fail("held read response disappeared or changed before acceptance")
      held_read = None
    if v is not None:
      if not isinstance(v, dict):
        _missing("invalid vector access")
      key = tuple(uint(v, k) for k in _VECTOR_KEY)
      if key[:2] not in {o[1:3] for o in entered} or key[-1] > 1 or not key[-2]:
        fail("invalid vector owner or span")
      if v.get("stage") == "held":
        if key[-1]:
          if vector is not None or (held_store is not None and held_store != key):
            fail("backpressured store changed before acceptance")
          held_store = key
        elif vector is None or tuple(vector[k] for k in _VECTOR_KEY) != key:
          fail("read response held without a matching live request")
        elif multi:
          uint(v, "injected", 1)
          held_read = v
        holds.append({**v, "edge": edge})
      elif v.get("stage") == "request" and vector is None:
        if held_store is not None and held_store != key:
          fail("accepted a different store after backpressure")
        held_store = None
        vector = {**v, "accepted": edge}
      elif v.get("stage") == "response" and vector is not None:
        status = uint(v, "status")
        if (
          key != tuple(vector[k] for k in _VECTOR_KEY)
          or uint(v, "matched", 1) != 1
          or (status != 0 and not (status == 1 and cancelled(key[0], edge)))
        ):
          fail("vector settlement for a different owner, extent or outcome")
        vectors.append({**vector, "closed": edge, **({"status": status} if scoped else {})})
        vector = None
      else:
        _missing("vector request/response mismatch")
    for token_row in events(row, "terminal"):
      counts.add("terminal_events")
      o = admitted(token_row)
      token = (o, uint(token_row, "logical_slot"), uint(token_row, "incarnation"))
      if token_row.get("token_kind") != "w6_store" or token not in credits:
        fail("unknown or repeated W6 publication")
      tag = credits.pop(token)
      del active[token[:2]]
      op = ops[tag]
      if op["accepted"] >= edge:
        fail("publication before acceptance")
      expected = "error" if cancelled(o[1], edge) else "done"
      if tag in moves:
        move = moves[tag]
        if move.terminal is None or move.terminal >= edge:
          fail("W6 publication before move terminal")
        if move.cancel is not None:
          expected = "error"
      elif not multi and op["stage"] == "chain_open":
        if live_chain != o:
          fail("wrong lease released")
        if allow_dual_bank:
          if tag not in open_chains:
            fail("unknown or duplicate dual-bank chain terminal")
          open_chains.remove(tag)
          stored_chains.add(tag)
        else:
          stored_chain = tag
      if token_row.get("terminal_state") != expected:
        fail("W6 outcome differs from descriptor settlement")
      op.update(published=edge, terminal_state=expected)
    if release_tag is not None:
      if allow_dual_bank:
        if open_chains or release_tag not in stored_chains or live_chain is None:
          fail("phase released before matching W6 storage")
        ops[release_tag]["released"] = edge
        del phase[live_chain]
        stored_chains.clear()
        live_chain = None
      else:
        if stored_chain != release_tag or live_chain is None:
          fail("phase released before matching W6 storage")
        ops[release_tag]["released"] = edge
        del phase[live_chain]
        stored_chain = live_chain = None
    for name, target in (("phase_signal", phases), ("helper", helpers)):
      item = row[name]
      if item is not None:
        if not isinstance(item, dict):
          _missing(f"malformed {name}")
        admitted(item)
        if name == "phase_signal":
          uint(item, "index", 1)
        else:
          if item.get("stage") not in ("order_wait", "fault") and not (
            multi and item.get("stage") == "half_wait"
          ):
            _missing("unknown helper diagnostic")
          uint(item, "action")
          uint(item, "op_seq")
        target.append({**item, "edge": edge})
  if entered.keys() != tasks.keys() or credits or vector is not None or held_store is not None or phase:
    _missing("incomplete launch, W6, vector or lease closure")
  if not multi and pairs != work:
    _missing(f"PE work differs from reference: {pairs} != {work}")
  if outcome == "done" and (not moves or not vectors):
    _missing("no move or vector evidence")
  if not scoped and (outcome == "cancel") != any(m.cancel is not None for m in moves.values()):
    fail("missing or unexpected descriptor cancellation")
  if sum(item["stage"] == "fault" for item in helpers) != int(outcome == "fault"):
    fail("wrong number of helper faults")
  for o in entered:
    signals = [p["index"] for p in phases if owner_key(p["owner"]) == o]
    if scoped:
      if signals not in ([], [0]) or any(
        owner_key(p["owner"]) == o and cancelled(o[1], p["edge"]) for p in phases
      ):
        fail("phase signal after cancellation or premature output")
    elif signals != ([0, 1] if outcome == "done" else []):
      fail("missing, early or repeated phase signal")
  for tag, move in moves.items():
    ops[tag].update(legs=move.legs, cancel=move.cancel, terminal=move.terminal)
  return {
    "frame_bases": {o[1]: base for o, base in entered.items()},
    "pairs": pairs,
    "mac_edges": mac_edges,
    "counts": counts.values,
    "actions": list(ops.values()),
    "vectors": vectors,
    "holds": holds,
    "phases": phases,
    "helpers": helpers,
  }
