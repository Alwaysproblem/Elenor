"""T-11: a partially accepted bundle keeps its withheld suffix until the prefix is consumed.

``rtl/issue_raw.jsonl`` (``cn_probe_issue/v1``) is dense: every probe tick carries the scheduler's
offered lanes and the dispatch acceptance at the CS1 boundary. A valid lane without acceptance is
the withheld suffix of a partial accept; its ``op_seq`` is a provisional allocation and never an
identity, and an invalid lane carries no payload. With the T-11 injection every dense record also
carries a ``t11`` sample of the verification-only issue-resource gate at the helper ingress: the
seeded permit and the directed ``cycles``-edge hold of Context 0's first ``EVENT_WAIT 0``.
This witness pins the edge that dispatches the prefix with exactly its three withheld lanes,
follows those three instructions in Context 0's fetch bank from the next sampled edge after that
dispatch, through peer presentations and bubbles alike, until each dispatches in order, requires a
sample on every held edge with nothing consumed, popped or reallocated, checks that the release is
one physical handshake (helper acceptance, dispatch and bank pop on the same edge), joins every
Context's accepted lanes to the sealed native retirements, and requires the seed to have denied at
least one other real offer that was later accepted unchanged. A withheld lane whose bank payload
differs from the canonical one is reported as ``held_payload_changed`` with each changed lane's
1-based bundle position and measured expected and observed pc and word (``deformed``). Missing or
malformed evidence is rejected with ``ValueError``; wrong behaviour is listed in ``violations``
and never passes.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Never

from .abi import NativeRetirement
from .native_store_completion import read_retirements

ISSUE_SCHEMA = "cn_probe_issue/v1"
T11 = "t11"
T11_BITS = (
  "jitter",
  "hold",
  "hold_done",
  "offer_valid",
  "resource_ready",
  "adapter_valid",
  "adapter_ready",
  "issue_ready",
  "accepted",
  "fault",
)
T11_UINTS = (
  "ctx_generation",
  "seed",
  "cycles",
  "lfsr",
  "deny_run",
  "hold_left",
  "ctx0_submit_fires",
  "kind",
  "pc",
  "inst",
  "op_seq",
  "fetch_epoch",
  "next_op_seq",
)
PEER_BITS = ("offer_valid", "resource_ready", "adapter_ready", "issue_ready", "accepted")
PEER_UINTS = ("ctx_generation", "inst", "pc", "op_seq")
#: Sample fields kept once the streaming gate protocol consumed the rest.
DROPPED = ("lfsr", "deny_run", "owner_ready", "owner_ready_core", "fault", "peer")
EVENTS = frozenset(
  {
    "issue_edge",
    "first_issue",
    "retire_edge",
    "store_completion_source",
    "store_completion_delivered",
    "scalar_load_accepted",
    "scalar_head_hold",
  }
)
T11_FAILURE = "T11: partial-accept witness reported violations"
DIRECT = frozenset(
  {
    "non_prefix_accept",
    "head_consumed_during_hold",
    "suffix_popped_during_hold",
    "held_payload_changed",
    "withheld_suffix_retired_early",
  }
)
JOIN = frozenset({"accepted_lane_never_retired", "retirement_without_acceptance", "stream_mismatch"})
STIMULUS = frozenset(
  {
    "hold_length_mismatch",
    "release_handshake_mismatch",
    "resource_handshake_mismatch",
    "ready_jitter_not_observed",
    "seed_denial_unobserved",
    "target_bundle_mismatch",
    "hold_not_engaged",
  }
)
OTHER = frozenset({"owner_epoch_changed", "peer_not_independent"})
#: Violation codes by class. ``prefix`` is the partial-accept class: ``direct`` observation at
#: Context 0's boundary or fetch bank, or its ``join`` consequence in the retire stream. Only
#: ``stimulus`` codes leave the run unproven rather than wrong.
PARTIAL_ACCEPT_CODES = {
  "prefix": DIRECT | JOIN,
  "direct": DIRECT,
  "join": JOIN,
  "stimulus": STIMULUS,
  "other": OTHER,
}

TARGET_CTX = 0
TARGET_GENERATION = 0
TARGET_OP_SEQ = 0
MFE_SUBMIT0 = 0x7D005073  # csrrwi x0, MFE_SUBMIT, 0
EVENT_WAIT0 = 0x7D105073  # csrrwi x0, EVENT_WAIT, 0
TARGET_BUNDLE = ((0, MFE_SUBMIT0), (4, EVENT_WAIT0), (8, 0x00052283), (12, 0x00728293))
SUBMIT_KIND, WAIT_KIND = 0, 1
HEAD = (WAIT_KIND, 4, EVENT_WAIT0)
BANK = tuple((1, pc, inst) for pc, inst in TARGET_BUNDLE)
#: What the prefix and the release samples must attest: kind, pc, inst, offer, resource_ready,
#: adapter_valid, adapter_ready, issue_ready, accepted, hold_done, pop[0], head, identity.
PREFIX = (SUBMIT_KIND, 0, MFE_SUBMIT0, 1, 1, 1, 1, 1, 1, 0, True, True, True)
RELEASE = (*HEAD, 1, 1, 1, 1, 1, 1, 1, True, True, True)
LANES = 4
U32 = 2**32
MAX_VIOLATIONS = 64
#: Edges the first and the last permit transition of a 128-edge hold must span.
JITTER_SPAN_EDGES = 100


def _fail(what: str) -> Never:
  raise ValueError(f"T11: {what}")


def _uint(value: object, what: str) -> int:
  if type(value) is not int or not 0 <= value < U32:
    _fail(f"{what} is not an unsigned 32-bit decimal integer")
  return value


def _bit(value: object, what: str) -> int:
  if type(value) is not int or value not in (0, 1):
    _fail(f"{what} is not a probe bit")
  return value


def _context(value: object, what: str, contexts: int) -> int:
  if type(value) is not int or not 0 <= value < contexts:
    _fail(f"{what} is not a Context slot")
  return value


def _bits(value: object, what: str) -> tuple[int, ...]:
  if not isinstance(value, list) or len(value) != LANES:
    _fail(f"{what} is not four probe bits")
  return tuple(_bit(bit, what) for bit in value)


def _bank(value: object, what: str) -> tuple[tuple[int, int, int], ...]:
  """A Context's fetch bank: ``(valid, pc, inst)`` per lane, lane 0 being its head."""
  if not isinstance(value, list) or len(value) != LANES:
    _fail(f"{what} has no fetch bank")
  bank = []
  for lane in value:
    if not isinstance(lane, dict):
      _fail(f"{what} has a malformed fetch lane")
    bank.append(
      (
        _bit(lane.get("valid"), f"{what} valid"),
        _uint(lane.get("pc"), f"{what} pc"),
        _uint(lane.get("inst"), f"{what} inst"),
      )
    )
  return tuple(bank)


def _lfsr(state: int) -> int:
  """One tick of the seeded permit register (x^16 + x^14 + x^13 + x^11 + 1)."""
  return ((state << 1) | ((state & 0xB400).bit_count() & 1)) & 0xFFFF


def _t11(row: dict[str, Any], contexts: int) -> dict[str, Any] | None:
  """The nested ``t11`` sample of one dense record, or ``None`` when the record has none."""
  obj = row.get(T11)
  if obj is None:
    return None
  what = f"{T11} sample at edge {row['edge']}"
  peer = obj.get("peer") if isinstance(obj, dict) else None
  if not isinstance(obj, dict) or obj.get("ctx") != TARGET_CTX or not isinstance(peer, dict):
    _fail(f"{what} is malformed")
  sample: dict[str, Any] = {name: _bit(obj.get(name), f"{what} {name}") for name in T11_BITS}
  sample.update({name: _uint(obj.get(name), f"{what} {name}") for name in T11_UINTS})
  sample.update(
    edge=row["edge"],
    owner_ready=_bits(obj.get("owner_ready"), f"{what} owner_ready"),
    owner_ready_core=_bits(obj.get("owner_ready_core"), f"{what} owner_ready_core"),
    pop=_bits(obj.get("pop"), f"{what} pop"),
    fetch=_bank(obj.get("fetch"), f"{what} fetch"),
    peer=None,
  )
  if sample["lfsr"] > 0xFFFF or sample["deny_run"] > 7:
    _fail(f"{what} is out of range")
  if _bit(peer.get("offer_valid"), f"{what} peer.offer_valid"):
    offer = {name: _bit(peer.get(name), f"{what} peer.{name}") for name in PEER_BITS}
    offer.update({name: _uint(peer.get(name), f"{what} peer.{name}") for name in PEER_UINTS})
    offer["ctx"] = _context(peer.get("ctx"), f"{what} peer.ctx", contexts)
    sample["peer"] = offer
  return sample


def _gate_tick(state: dict[str, Any], s: dict[str, Any]) -> None:
  """Streaming gate protocol of one tick; afterwards only the fields later checks need remain.

  The permit is the attested seed's LFSR (its first row is the seed state) under the bounded
  denial rule. Outside the forced hold the permit alone gates a ready resource on both sides of
  the handshake; inside it the event.wait hint stays low so the Core holds Context 0 off. The
  Core's hint is the physical readiness gated by the permit, and nothing faults.
  """
  add = state["add"]
  previous = state["register"]
  seed = s["seed"]
  if previous is None:
    register = ((seed ^ (seed >> 16)) & 0xFFFF) or 0xACE1
  else:
    register = _lfsr(previous)
  if not state["broken_lfsr"] and (
    s["lfsr"] != register
    or s["jitter"] != int(bool(s["lfsr"] & 1) or s["deny_run"] >= 7)
    or (previous is not None and s["deny_run"] != (0 if state["jitter"] else min(state["deny_run"] + 1, 7)))
  ):
    add(
      "ready_jitter_not_observed",
      s["edge"],
      "the permit register is not the bounded LFSR of the seed",
      TARGET_CTX,
    )
    state["broken_lfsr"] = True
  state.update(register=s["lfsr"], jitter=s["jitter"], deny_run=s["deny_run"])
  if s["ctx_generation"] != TARGET_GENERATION and not state["broken_generation"]:
    add("owner_epoch_changed", s["edge"], f"Context 0 ran generation {s['ctx_generation']}", TARGET_CTX)
    state["broken_generation"] = True
  peer = s["peer"]
  gate = int(s["jitter"] and not s["hold"])
  # the Core's hint is the physical readiness gated by the permit, except that its event.wait bit
  # is a presentation-independent retry permit (the raw bit rises only while a WAIT is offered)
  hint = (
    int(s["owner_ready"][0] and s["jitter"]),
    s["jitter"],
    int(s["owner_ready"][2] and s["jitter"]),
    int(s["owner_ready"][3] and s["jitter"]),
  )
  offer_ok = not s["offer_valid"] or (
    s["kind"] <= 3
    and s["resource_ready"] == s["owner_ready"][s["kind"]]
    and s["adapter_valid"] == gate
    and s["issue_ready"] == int(bool(s["adapter_ready"]) and gate)
    and s["accepted"] == int(bool(s["issue_ready"]))
  )
  peer_ok = not peer or (
    peer["issue_ready"] == int(bool(peer["adapter_ready"]) and s["jitter"])
    and peer["accepted"] == peer["issue_ready"]
  )
  if not state["broken_handshake"] and not (
    offer_ok and peer_ok and s["owner_ready_core"] == hint and not s["fault"]
  ):
    whose = TARGET_CTX if offer_ok and not s["fault"] else peer["ctx"] if peer else TARGET_CTX
    add(
      "resource_handshake_mismatch",
      s["edge"],
      f"offer {offer_ok} peer {peer_ok} hint {s['owner_ready_core'] == hint} fault {s['fault']}",
      whose,
    )
    state["broken_handshake"] = True
  # A real offer the permit denied outside the hold (the resource was ready) is a seed denial
  # once the very same operation is accepted later; the map holds one pending denial per operation.
  offers = (
    [
      (
        TARGET_CTX,
        s["op_seq"],
        s["pc"],
        s["inst"],
        s["resource_ready"],
        s["jitter"],
        s["hold"],
        s["accepted"],
      )
    ]
    if s["offer_valid"]
    else []
  )
  if peer:
    offers.append(
      (
        peer["ctx"],
        peer["op_seq"],
        peer["pc"],
        peer["inst"],
        peer["resource_ready"],
        s["jitter"],
        0,
        peer["accepted"],
      )
    )
  for ctx, seq, pc, inst, ready, jitter, hold, accepted in offers:
    key = (ctx, seq, pc, inst)
    if accepted:
      if key in state["pending"]:
        state["denials"].append((state["pending"].pop(key), ctx, pc, s["edge"]))
    elif ready and not jitter and not hold:
      state["pending"].setdefault(key, s["edge"])
  for name in DROPPED:
    del s[name]


def _issue_edge(row: dict[str, Any], number: int, state: dict[str, Any]) -> None:
  """Fold one dense record: accepted lanes, Context 0's presented bundles, crossed prefixes, ``t11``."""
  edge = row["edge"]
  what = f"issue record at edge {edge}"
  lanes, counters = row.get("lanes"), row.get("counters")
  ctxs = counters.get("ctx") if isinstance(counters, dict) else None
  if (
    not isinstance(lanes, list)
    or len(lanes) != LANES
    or not isinstance(ctxs, list)
    or not 1 <= len(ctxs) <= 8
  ):
    _fail(f"issue stream line {number} is malformed")
  if state["contexts"] is None:
    state["contexts"] = len(ctxs)
  elif len(ctxs) != state["contexts"]:
    _fail(f"{what} changes the Context count")
  ctx = _context(row.get("issue_ctx"), f"{what} issue_ctx", len(ctxs))
  sample = _t11(row, len(ctxs))
  if state["sampled"] is None:
    state["sampled"] = sample is not None
  elif state["sampled"] != (sample is not None):
    _fail(f"{T11} samples are not dense at edge {edge}")
  if sample is not None:
    _gate_tick(state, sample)
    state["samples"].append(sample)
  parsed = []
  for lane in lanes:
    if not isinstance(lane, dict):
      _fail(f"{what} has a malformed lane")
    valid, ready = _bit(lane.get("valid"), f"{what} valid"), _bit(lane.get("ready"), f"{what} ready")
    if valid:
      parsed.append(
        (
          valid,
          ready,
          _uint(lane.get("pc"), f"{what} pc"),
          _uint(lane.get("inst"), f"{what} inst"),
          _uint(lane.get("op_seq"), f"{what} op_seq"),
        )
      )
    else:
      parsed.append((0, ready, 0, 0, 0))  # a non-presented lane carries don't-care payload
  if ctx == TARGET_CTX:
    withheld = False
    crossed = False
    for valid, ready, _, _, _ in parsed:
      crossed = crossed or bool(valid and ready and withheld)
      withheld = withheld or bool(valid and not ready)
    if crossed:
      state["add"](
        "non_prefix_accept", edge, "Context 0 accepted a lane behind a withheld older lane", TARGET_CTX
      )
    if parsed[0][0]:
      state["bundles"][edge] = tuple(parsed)
    if any(valid and ready for valid, ready, _, _, _ in parsed):
      state["dispatch"][edge] = tuple(parsed)
  for valid, ready, pc, inst, seq in parsed:
    if valid and ready:
      state["accepted"].setdefault(ctx, []).append((edge, seq, pc, inst))


def _read_probe(raw: Path) -> dict[str, Any]:
  """Stream one sealed probe file into the facts this witness needs; anything else is rejected."""
  violations: list[dict[str, Any]] = []
  state: dict[str, Any] = {
    "contexts": None,
    "sampled": None,
    "samples": [],
    "bundles": {},
    "dispatch": {},
    "accepted": {},
    "retire_lanes": {},
    "pending": {},
    "denials": [],
    "register": None,
    "jitter": 0,
    "deny_run": 0,
    "broken_lfsr": False,
    "broken_generation": False,
    "broken_handshake": False,
    "add": lambda code, edge, detail, ctx=None, **typed: violations.append(
      {"code": code, "ctx_slot": ctx, "edge": edge, "detail": detail, **typed}
    ),
  }
  sha = hashlib.sha256()
  last = dense = 0
  trailer = False
  with raw.open("rb") as stream:
    for number, line in enumerate(stream, 1):
      sha.update(line)
      try:
        row = json.loads(line)
      except ValueError as exc:
        raise ValueError(f"T11: issue stream line {number} is not JSON") from exc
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
      if event not in EVENTS:
        _fail(f"unknown issue probe event {event!r} at line {number}")
      edge = _uint(row.get("edge"), f"{event} edge")
      if edge < 1:
        _fail(f"{event} edge is not positive")
      if edge < last:
        _fail(f"issue stream edge order breaks at line {number}")
      last = edge
      if event == "issue_edge":
        if edge != dense + 1:
          _fail(f"issue stream is not dense at edge {edge}")
        dense = edge
        _issue_edge(row, number, state)
      elif event == "retire_edge":
        ctx = _context(row.get("ctx"), f"{event} ctx", state["contexts"] or 1)
        lanes = _uint(row.get("retire_lanes"), f"{event} retire_lanes")
        if lanes < 1:
          _fail(f"{event} at edge {edge} retires no lane")
        state["retire_lanes"][ctx] = state["retire_lanes"].get(ctx, 0) + lanes
  if not trailer:
    _fail("incomplete issue stream")
  if state["contexts"] is None:
    _fail("issue stream has no issue_edge record")
  if len({(s["seed"], s["cycles"]) for s in state["samples"]}) > 1:
    _fail(f"{T11} samples attest different seeds or hold lengths")
  return {**state, "sha": sha.hexdigest(), "probe_edges": dense, "violations": violations}


def _retired(
  retirements: list[tuple[int, NativeRetirement]], probe: dict[str, Any]
) -> dict[int, list[tuple[int, int, int, int, int]]]:
  """Sealed retirements per Context slot as ``(ordinal, generation, op_seq, pc, inst)``.

  The probe's own ``retire_edge`` witness must count exactly these lanes and no retirement may
  lie beyond the last dense tick: either way the issue stream does not cover the sealed run.
  """
  retired: dict[int, list[tuple[int, int, int, int, int]]] = {}
  for position, (tile, lane) in enumerate(retirements):
    if tile != 0:
      _fail(f"retirement {position} is on Tile {tile}")
    ctx, generation, seq, pc, inst = (
      lane.field(name) for name in ("ctx_slot", "ctx_generation", "op_seq", "pc", "instruction")
    )
    if not 0 <= ctx < probe["contexts"]:
      _fail(f"retirement {position} names Context {ctx}")
    if lane.edge_ordinal > probe["probe_edges"]:
      _fail(f"retirement {position} at edge {lane.edge_ordinal} lies beyond the issue stream")
    retired.setdefault(ctx, []).append((lane.edge_ordinal, generation, seq, pc, inst))
  for ctx in sorted(retired.keys() | probe["retire_lanes"].keys()):
    if len(retired.get(ctx, [])) != probe["retire_lanes"].get(ctx, 0):
      _fail(f"the probe retire witness does not account for the sealed retirements of Context {ctx}")
  if not retired:
    _fail("no native retirement was observed")
  return retired


def _sample(probe: dict[str, Any], edge: int) -> dict[str, Any] | None:
  return probe["samples"][edge - 1] if probe["samples"] and 1 <= edge <= len(probe["samples"]) else None


def _facts(s: dict[str, Any]) -> tuple:
  return (
    s["kind"],
    s["pc"],
    s["inst"],
    s["offer_valid"],
    s["resource_ready"],
    s["adapter_valid"],
    s["adapter_ready"],
    s["issue_ready"],
    s["accepted"],
    s["hold_done"],
    bool(s["pop"][0]),
    s["fetch"][0] == BANK[0] if s["kind"] == SUBMIT_KIND else s["fetch"][0] == HEAD,
    (s["ctx_generation"], s["op_seq"]) == (TARGET_GENERATION, s["next_op_seq"]),
  )


def _target(probe: dict[str, Any], add: Any) -> dict[str, Any]:
  """Pin the edge that dispatches Context 0's PC0 prefix with exactly its three withheld lanes."""
  target: dict[str, Any] = {
    "ctx_slot": TARGET_CTX,
    "ctx_generation": TARGET_GENERATION,
    "fetch_epoch": None,
    "first_offer_edge": None,
    "prefix_edge": None,
    "prefix": [],
    "suffix": [],
  }
  accepted = probe["accepted"].get(TARGET_CTX, [])
  prefix = next((a for a in accepted if a[2:] == (0, MFE_SUBMIT0)), None)
  if prefix is None:
    add("target_bundle_mismatch", 0, "Context 0 never dispatched its PC0 MFE_SUBMIT 0", TARGET_CTX)
    return target
  edge = prefix[0]
  sample = _sample(probe, edge)
  lanes = probe["bundles"].get(edge)
  want = tuple((1, int(i == 0), pc, inst) for i, (pc, inst) in enumerate(TARGET_BUNDLE))
  target["prefix_edge"] = edge
  if accepted[0] != prefix or prefix[1] != TARGET_OP_SEQ:
    add(
      "target_bundle_mismatch",
      edge,
      "the PC0 MFE_SUBMIT 0 with op_seq 0 is not Context 0's first dispatch",
      TARGET_CTX,
    )
  if lanes is None or tuple(lane[:4] for lane in lanes) != want:
    add(
      "target_bundle_mismatch", edge, f"the dispatch boundary at the prefix edge shows {lanes}", TARGET_CTX
    )
  if sample is None or _facts(sample) != PREFIX or sample["fetch"] != BANK or sample["pop"] != (1, 0, 0, 0):
    add(
      "target_bundle_mismatch",
      edge,
      "the prefix edge does not physically consume Context 0's MFE_SUBMIT 0",
      TARGET_CTX,
    )
  target.update(
    first_offer_edge=next(
      (
        s["edge"]
        for s in probe["samples"]
        if s["offer_valid"] and s["kind"] == SUBMIT_KIND and s["pc"] == 0
      ),
      None,
    ),
    prefix=[{"op_seq": prefix[1], "pc": 0, "instruction": MFE_SUBMIT0}],
    suffix=[{"pc": pc, "instruction": inst} for pc, inst in TARGET_BUNDLE[1:]],
    fetch_epoch=sample["fetch_epoch"] if sample else None,
  )
  return target


def _episode(
  probe: dict[str, Any], target: dict[str, Any], cycles: int, add: Any
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
  """The forced hold of Context 0's first EVENT_WAIT 0, its release and its permit; or ``None``."""
  samples = probe["samples"]
  if not samples:
    return None, None
  denials = probe["denials"]
  jitter: dict[str, Any] = {
    "seed": samples[0]["seed"],
    "cycles": samples[0]["cycles"],
    "seed_denials": len(denials),
    "seed_denial_example": None
    if not denials
    else {
      "ctx_slot": denials[0][1],
      "pc": denials[0][2],
      "denied_edge": denials[0][0],
      "accepted_edge": denials[0][3],
    },
  }
  if jitter["cycles"] != cycles:
    _fail(f"the probe attests a hold of {jitter['cycles']} cycles, not the configured {cycles}")
  held = [s for s in samples if s["hold"]]
  if not held:
    return None, jitter
  first, last = held[0], held[-1]
  start = first["edge"]
  stop = start + cycles  # the first edge after the window
  if [s["edge"] for s in held] != list(range(start, stop)) or any(
    s["hold_left"] != stop - 1 - s["edge"] for s in held
  ):
    add(
      "hold_length_mismatch",
      start,
      f"the hold covered {len(held)} edges, not the contiguous {cycles}",
      TARGET_CTX,
    )
  if any(s["hold_done"] != int(s["edge"] >= stop) for s in samples):
    add(
      "hold_length_mismatch", stop, "hold_done does not mark exactly the ticks after the window", TARGET_CTX
    )
  if target["prefix_edge"] is None or start <= target["prefix_edge"]:
    add("target_bundle_mismatch", start, "the hold engaged before Context 0's prefix dispatch", TARGET_CTX)
  if (first["offer_valid"], first["kind"], first["pc"], first["inst"]) != (1, *HEAD) or first[
    "ctx0_submit_fires"
  ] < 1:
    add(
      "target_bundle_mismatch",
      start,
      "the hold did not engage on Context 0's offered EVENT_WAIT 0 after its MFE_SUBMIT 0",
      TARGET_CTX,
    )
  if any(s["offer_valid"] and s["kind"] == WAIT_KIND for s in samples[: start - 1]):
    add("target_bundle_mismatch", start, "Context 0 offered an EVENT_WAIT before the held one", TARGET_CTX)
  release = next((s for s in samples[stop - 1 :] if s["accepted"]), None)
  identity = (first["ctx_generation"], first["fetch_epoch"], TARGET_OP_SEQ + 1)
  for s in held:
    if s["accepted"]:
      add(
        "head_consumed_during_hold",
        s["edge"],
        "the held head was accepted inside the hold window",
        TARGET_CTX,
      )
      break
    if (s["ctx_generation"], s["fetch_epoch"], s["next_op_seq"]) != identity or (
      s["offer_valid"] and s["op_seq"] != s["next_op_seq"]
    ):
      add(
        "owner_epoch_changed",
        s["edge"],
        "owner generation, epoch or op_seq allocation changed while held",
        TARGET_CTX,
      )
      break
  # The three anchored withheld lanes, followed on every sampled edge after the prefix dispatch,
  # through peer presentations and bubbles alike (the bank is Context 0's own whichever Context
  # the scheduler presents), until each is proven dispatched. On every such edge Context 0's
  # physical bank pop mask must equal, lane by lane, the mask of Context 0 lanes the dispatch
  # boundary actually fired (never inferred from a count): before the release edge both must be
  # empty, through the hold, its peer and bubble edges and the lag alike; from the release on the
  # fired lanes are a prefix, each popped lane is consumed only by its own dispatch of the bank's
  # measured payload. A finding never ends the scan: only a dispatch proven to be the outstanding
  # original suffix lane ``k`` (popped and fired in the same lane with the bank's payload, the
  # dispatch's own op_seq ``k`` and the canonical or a measured pc) retires it from the follow, and
  # a lane still outstanding at the end of the stream is a finding. A withheld lane's provisional
  # op_seq is never consulted. A changed payload is reported once per changed lane and value, so a
  # changed withheld payload never hides a mismatched pop; ``suffix_samples`` and
  # ``suffix_sha256`` cover the edges up to and including the first changed payload (or the whole
  # follow when none changed). Younger refill lanes are not tracked.
  dispatch = probe["dispatch"]  # Context 0's own boundary only: a peer's dispatch is a zero mask
  fires: dict[int, list[tuple]] = {}
  for a in probe["accepted"].get(TARGET_CTX, []):
    fires.setdefault(a[0], []).append(a[1:])
  queue = BANK[1:]
  followed: list[dict[str, Any]] = []
  changed: set[tuple[int, tuple[int, int, int]]] = set()
  release_edge = release["edge"] if release is not None else None
  for s in samples[target["prefix_edge"] :] if target["prefix_edge"] is not None else []:
    if not queue:
      break
    edge = s["edge"]
    if not changed:
      followed.append(s)
    fired = dispatch.get(edge, ((0, 0, 0, 0, 0),) * LANES)
    mask = tuple(int(bool(valid and ready)) for valid, ready, _, _, _ in fired)
    pop = s["pop"]
    outstanding = len(BANK) - len(queue)  # 1-based bundle position of the oldest outstanding lane
    deformed = [
      (outstanding + lane, want, got)
      for lane, (want, got) in enumerate(zip(queue, s["fetch"]))
      if got != want and (outstanding + lane, got) not in changed
    ]
    if deformed:
      # Each changed lane's measured physical payload against the canonical one it must keep:
      # the fetch bank's pc and word, expected and observed, and the lane's 1-based position in
      # the original bundle (1 is the held head).
      changed.update((k, got) for k, _, got in deformed)
      add(
        "held_payload_changed",
        edge,
        f"the withheld lanes changed: bank={s['fetch']} outstanding={queue}",
        TARGET_CTX,
        deformed=[
          {
            "suffix_lane": k,
            "expected": {"pc": want[1], "instruction": want[2]},
            "observed": {"pc": got[1], "instruction": got[2]},
          }
          for k, want, got in deformed
        ],
      )
    head = outstanding == 1  # the held head is still the bank's oldest lane
    if release_edge is None or edge < release_edge:
      # nothing may be popped or dispatched before the release, whoever the scheduler presents
      if head and (pop[0] or mask[0]):
        add(
          "head_consumed_during_hold",
          edge,
          f"Context 0 popped lanes {pop} and dispatched lanes {mask} before the release",
          TARGET_CTX,
        )
      if any(pop[int(head) :]) or any(mask[int(head) :]):
        add(
          "suffix_popped_during_hold",
          edge,
          f"Context 0 popped lanes {pop} and dispatched lanes {mask} before the release, "
          f"outstanding {queue}",
          TARGET_CTX,
        )
      continue
    if pop != mask:
      add(
        "head_consumed_during_hold" if head and pop[0] != mask[0] else "suffix_popped_during_hold",
        edge,
        f"Context 0 popped lanes {pop} but dispatched lanes {mask}, outstanding {queue}",
        TARGET_CTX,
      )
    if mask != tuple(int(lane < sum(mask)) for lane in range(LANES)):
      add(
        "non_prefix_accept",
        edge,
        f"Context 0 dispatched lanes {mask} ahead of the outstanding {queue}",
        TARGET_CTX,
      )
    # The bank compacts over every popped lane, dispatched or not: an original lane popped without
    # its own proven dispatch is physically lost (a finding) and the follow keeps guarding the rest.
    for lane, (want, got, (valid, ready, pc, inst, seq)) in enumerate(zip(queue, s["fetch"], fired)):
      k = outstanding + lane
      if pop[lane] and not (
        valid and ready and (1, pc, inst) == got and seq == k and (pc == want[1] or (k, got) in changed)
      ):
        add(
          "suffix_popped_during_hold",
          edge,
          f"Context 0 popped bank lane {got} as outstanding suffix lane {k} {want} without its "
          f"own dispatch (fired valid {valid} ready {ready} op_seq {seq} {(pc, inst)})",
          TARGET_CTX,
        )
    queue = tuple(q for lane, q in enumerate(queue) if not pop[lane])
  else:
    if queue and release_edge is not None:
      add(
        "suffix_popped_during_hold",
        samples[-1]["edge"],
        f"Context 0 never dispatched the outstanding {queue} after the release",
        TARGET_CTX,
      )
  bits = [s["jitter"] for s in held]
  transitions = [i for i in range(1, len(bits)) if bits[i] != bits[i - 1]]
  span = transitions[-1] - transitions[0] if transitions else 0
  jitter.update(
    ticks=len(held),
    toggles=len(transitions),
    high=sum(bits),
    span=span,
    bits_sha256=hashlib.sha256(bytes(bits)).hexdigest(),
  )
  if (
    len(transitions) < 2 or not 0 < jitter["high"] < len(bits) or span < min(cycles - 1, JITTER_SPAN_EDGES)
  ):
    add(
      "ready_jitter_not_observed",
      last["edge"],
      f"the permit made {len(transitions)} transitions with span {span}",
      TARGET_CTX,
    )
  if not denials:
    add(
      "seed_denial_unobserved",
      last["edge"],
      "the seed never denied an offered ready resource outside the hold",
      None,
    )
  episode: dict[str, Any] = {
    "first_edge": start,
    "hold_first_edge": start,
    "hold_last_edge": last["edge"],
    "held_cycles": len(held),
    "suffix_samples": len(followed),
    "suffix_sha256": hashlib.sha256(
      b"".join(f"{s['edge']}:{s['fetch'][:3]}".encode() for s in followed)
    ).hexdigest(),
  }
  if release is None:
    return episode, jitter
  episode.update(
    release_edge=release["edge"],
    release_lag=release["edge"] - stop,
    op_seq_at_release=release["op_seq"],
    head={"pc": HEAD[1], "instruction": HEAD[2]},
    suffix=[{"lane": lane, "pc": q[1], "instruction": q[2]} for lane, q in enumerate(BANK[1:], 1)],
  )
  if (
    _facts(release) != RELEASE
    or release["fetch"][:3] != BANK[1:]
    or release["next_op_seq"] != TARGET_OP_SEQ + 1
  ):
    add(
      "release_handshake_mismatch",
      release["edge"],
      "the release is not the genuine handshake of the unchanged head",
      TARGET_CTX,
    )
  if fires.get(release["edge"]) != [(release["op_seq"], *HEAD[1:])]:
    add(
      "release_handshake_mismatch",
      release["edge"],
      "the dispatch boundary did not fire exactly the held head on the release edge",
      TARGET_CTX,
    )
  return episode, jitter


def _join(
  probe: dict[str, Any], retired: dict[int, list], episode: dict[str, Any] | None, add: Any
) -> dict[str, Any]:
  """Every Context: accepted lanes and sealed retirements are the same ``(op_seq, pc, inst)`` run."""
  joined = 0
  release = (
    (episode["release_edge"], episode["op_seq_at_release"])
    if episode and "release_edge" in episode
    else None
  )
  for r in retired.get(TARGET_CTX, []):
    if r[1] != TARGET_GENERATION:
      add("owner_epoch_changed", r[0], f"Context 0 retired generation {r[1]}", TARGET_CTX)
      break
  for ctx in sorted(probe["accepted"].keys() | retired.keys()):
    accepted = probe["accepted"].get(ctx, [])
    lanes = retired.get(ctx, [])
    for position, (a, r) in enumerate(zip(accepted, lanes)):
      if a[1:] != r[2:]:
        add(
          "stream_mismatch",
          r[0],
          f"Context {ctx} accepted {a[1:]} but retired {r[2:]} at position {position}",
          ctx,
        )
        break
      joined += 1
      if ctx == TARGET_CTX and release is not None and a[1] >= release[1] and r[0] <= release[0]:
        add(
          "withheld_suffix_retired_early",
          r[0],
          f"Context 0 op_seq {a[1]} retired at edge {r[0]}, before the release",
          ctx,
        )
        break
      if r[0] < a[0]:
        add(
          "stream_mismatch",
          r[0],
          f"Context {ctx} op_seq {a[1]} retired at edge {r[0]} before its acceptance at edge {a[0]}",
          ctx,
        )
        break
    for a in accepted[len(lanes) :]:
      add(
        "accepted_lane_never_retired",
        a[0],
        f"Context {ctx} op_seq {a[1]} pc {a[2]:#x} accepted at edge {a[0]} never retired",
        ctx,
      )
    for r in lanes[len(accepted) :]:
      add(
        "retirement_without_acceptance",
        r[0],
        f"Context {ctx} op_seq {r[2]} pc {r[3]:#x} retired at edge {r[0]} unaccepted",
        ctx,
      )
  return {
    "total": sum(len(v) for v in retired.values()),
    "per_ctx": {str(c): len(v) for c, v in sorted(retired.items())},
    "joined": joined,
  }


def check_partial_accept(
  raw: Path, cycles: int, retirements: list[tuple[int, NativeRetirement]], *, posedge_count: int
) -> dict[str, Any]:
  """Return the T-11 witness of one sealed capture or reject the evidence with ``ValueError``.

  ``cycles`` is the configured issue-ready hold and ``posedge_count`` the capture window's own
  posedge count: the dense issue stream must span exactly that many ticks, so a clipped stream
  with a rewritten trailer is rejected here, at capture and in replay alike. ``genuine`` is true
  only when the whole stimulus was observed as configured and ``violations`` is empty. Wrong
  behaviour is listed in ``violations`` (``{"code", "ctx_slot", "edge", "detail"}``, classes in
  ``PARTIAL_ACCEPT_CODES``) and never raises, even when the hold never engaged; missing or
  malformed evidence raises.
  """
  if type(cycles) is not int or cycles <= 0:
    _fail(f"the issue-ready jitter window must be a positive integer, not {cycles!r}")
  if type(posedge_count) is not int or posedge_count < 1:
    _fail(f"the capture window must be a positive posedge count, not {posedge_count!r}")
  probe = _read_probe(raw)
  if probe["probe_edges"] != posedge_count:
    _fail(f"issue stream spans {probe['probe_edges']} ticks, not the {posedge_count} of the capture window")
  retired = _retired(retirements, probe)
  add = probe["add"]
  violations = probe["violations"]

  target = _target(probe, add)
  episode, jitter = _episode(probe, target, cycles, add)
  peer = None
  if episode is not None:
    first, last = episode["hold_first_edge"], episode.get("release_edge", episode["hold_last_edge"])
    if probe["contexts"] > 1:
      window = sorted(
        r[0] for c, rows in retired.items() if c != TARGET_CTX for r in rows if first <= r[0] <= last
      )
      accepted = [
        a for c, rows in probe["accepted"].items() if c != TARGET_CTX for a in rows if first <= a[0] <= last
      ]
      peer = {
        "ctx_slots": sorted(c for c in retired if c != TARGET_CTX),
        "accepted": len(accepted),
        "retirements": len(window),
        "first_retire_edge": min(window, default=None),
        "last_retire_edge": max(window, default=None),
      }
      if not window:
        add("peer_not_independent", last, "no peer Context retired while Context 0's head was held", None)
  else:
    add(
      "hold_not_engaged",
      target["prefix_edge"] or 0,
      "the forced hold of Context 0's first EVENT_WAIT 0 never engaged",
      TARGET_CTX,
    )
  joined = _join(probe, retired, episode, add)
  violations.sort(key=lambda v: (v["edge"], v["code"], str(v["ctx_slot"]), v["detail"]))
  complete = episode is not None and "release_edge" in episode
  if not complete and all(v["code"] == "hold_not_engaged" for v in violations):
    _fail(
      "no T-11 hold episode in a complete issue stream"
      if episode is None
      else "the held head was never released"
    )
  return {
    "genuine": complete and not violations,
    "hold_cycles": cycles,
    "issue_sha256": probe["sha"],
    "probe_edges": probe["probe_edges"],
    "target": target,
    "episode": episode,
    "jitter": jitter,
    "peer": peer,
    "retired": joined,
    "violations": violations[:MAX_VIOLATIONS],
    "violation_count": len(violations),
  }


def replay_partial_accept(directory: Path, cycles: int, report: dict[str, Any]) -> dict[str, Any]:
  """Recompute the sealed witness from the pinned raw bytes; any difference is rejected."""
  raw = directory / "rtl/issue_raw.jsonl"
  recorded = report.get("partial_accept")
  pin = report.get("issue_raw_sha256")
  if not isinstance(recorded, dict) or not isinstance(pin, str):
    _fail("capture report has no sealed partial-accept witness")
  records = report.get("retire_records")
  if not isinstance(records, dict):
    _fail("capture report has no retirement stream receipt")
  try:
    lanes = read_retirements(directory / "retirements.jsonl", receipt=records)
  except ValueError as exc:
    raise ValueError(f"T11: {str(exc).removeprefix('T02: ')}") from exc
  status = report.get("bp_status", {})
  count = status.get("0", status.get(0)) if isinstance(status, dict) else None
  if not isinstance(count, dict):
    _fail("capture report has no sealed capture window")
  posedge = count.get("posedge_count")
  if type(posedge) is not int:
    _fail("capture report has no integer posedge_count")
  witness = check_partial_accept(raw, cycles, lanes, posedge_count=posedge)
  if witness["issue_sha256"] != pin:
    _fail("issue stream does not match the sealed capture report")
  if witness != recorded:
    _fail("recomputed partial-accept witness differs from the sealed capture report")
  return witness


def release_intact(raw: Path, edge: int, *, younger: dict[int, tuple[int, int]]) -> bool:
  """Whether the raw stream's release ``edge`` shows the physical handshake of the unchanged head.

  Re-read from the sealed stream, never from a witness: the head's own release facts (``RELEASE``)
  with no other lane popped, its ``next_op_seq``, exactly that head fired at the dispatch boundary,
  and every bank lane behind it that differs from the canonical payload is one of ``younger``
  (suffix lane to its measured pc and word) and still valid. A consumer waives the witness's
  release finding on this alone: that code also covers a bad accept, pop or sequence, which no
  younger change explains.
  """
  with raw.open("rb") as stream:
    for line in stream:
      row = json.loads(line)
      if row.get("event") != "issue_edge" or row.get("edge") != edge:
        continue
      what = f"release record at edge {edge}"
      ctxs = row["counters"]["ctx"]
      sample = _t11(row, len(ctxs))
      if sample is None or row.get("issue_ctx") != TARGET_CTX:
        return False
      fired = [
        (
          _uint(lane["op_seq"], f"{what} op_seq"),
          _uint(lane["pc"], f"{what} pc"),
          _uint(lane["inst"], f"{what} inst"),
        )
        for lane in row["lanes"]
        if _bit(lane.get("valid"), f"{what} valid") and _bit(lane.get("ready"), f"{what} ready")
      ]
      return (
        _facts(sample) == RELEASE
        and sample["pop"] == (1, 0, 0, 0)
        and sample["next_op_seq"] == TARGET_OP_SEQ + 1
        and fired == [(sample["op_seq"], *HEAD[1:])]
        and all(
          got == want or (index > 0 and got == (1, *younger.get(index + 1, (None, None))))
          for index, (want, got) in enumerate(zip(BANK[1:], sample["fetch"][:3]))
        )
      )
  return False
