"""T-02: every native store retires no earlier than the delivery of its own completion.

The RTL probe (``rtl/issue_raw.jsonl``, ``cn_probe_issue/v1``) reports each real store
notification twice: ``store_completion_source`` when NexusScalarLsu accepts the physical
response and ``store_completion_delivered`` when the verification-only fixed delay hands it to
the ROB partition. Both carry the full owner identity and only fire on real transfers. This
witness joins those bytes with the sealed retirement stream by owner and edge; a completion
consumed by another store of the same partition shows up as a retirement that precedes the
delivery of the store's own completion. Scope: the scalar and floating-point stores the LSU
carries; nothing else may produce these events or retire as a store.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Never

from .abi import NativeRetirement

ISSUE_SCHEMA = "cn_probe_issue/v1"
SOURCE = "store_completion_source"
DELIVERED = "store_completion_delivered"
OWNER_FIELDS = ("ctx_slot", "ctx_generation", "op_seq", "subop_id")
Owner = tuple[int, int, int, int]

T02_FAILURE = "T02: store retired before its own completion"


def is_store(instruction: int) -> bool:
  """RV32 S-type and F-store opcodes, or their compressed forms (c.sw, c.fsw, c.swsp, c.fswsp)."""
  if instruction & 3 == 3:
    return instruction & 0x7F in (0x23, 0x27)
  return instruction & 3 in (0, 2) and (instruction >> 13) & 7 in (6, 7)


def _fail(what: str) -> Never:
  raise ValueError(f"T02: {what}")


def _uint(value: object, what: str) -> int:
  if type(value) is not int or value < 0:
    _fail(f"{what} is not an unsigned decimal integer")
  return value


def _identity(row: dict[str, Any], what: str) -> Owner:
  if row.keys() != {"edge", "event", *OWNER_FIELDS}:
    _fail(f"{what} record fields {sorted(row)} are not exactly {sorted(('edge', 'event', *OWNER_FIELDS))}")
  ctx, generation, seq, subop = (_uint(row[field], f"{what}.{field}") for field in OWNER_FIELDS)
  return ctx, generation, seq, subop


def _accepted_lanes(row: dict[str, Any], number: int) -> list[tuple[int, int, int, int]]:
  """``(ctx_slot, op_seq, pc, inst)`` of every lane the dispatch boundary fired in one record.

  An offered lane without acceptance, or an invalid lane, is never a dispatch of anything.
  """
  ctx = _uint(row.get("issue_ctx"), f"issue record {number} issue_ctx")
  lanes = row.get("lanes")
  if not isinstance(lanes, list):
    _fail(f"issue record {number} has no lanes")
  fired = []
  for lane in lanes:
    if not isinstance(lane, dict) or any(
      type(lane.get(key)) is not int or lane[key] not in (0, 1) for key in ("valid", "ready")
    ):
      _fail(f"issue record {number} has a malformed lane")
    if lane["valid"] and lane["ready"]:
      what = f"issue record {number}"
      fired.append(
        (
          ctx,
          _uint(lane.get("op_seq"), f"{what} op_seq"),
          _uint(lane.get("pc"), f"{what} pc"),
          _uint(lane.get("inst"), f"{what} inst"),
        )
      )
  return fired


def _read_probe(
  raw: Path, delay: int
) -> tuple[dict[Owner, int], dict[Owner, int], dict[tuple[int, int], list[tuple[int, int, int]]], str]:
  """Both store completion streams of one sealed probe file, or ``ValueError``."""
  sources: dict[Owner, int] = {}
  delivered: dict[Owner, int] = {}
  dispatch: dict[tuple[int, int], list[tuple[int, int, int]]] = {}
  sha = hashlib.sha256()
  last = 0
  trailer = False
  with raw.open("rb") as stream:
    for number, line in enumerate(stream, 1):
      sha.update(line)
      row = json.loads(line)
      if not isinstance(row, dict):
        _fail(f"issue stream line {number} is not a JSON object")
      if number == 1:
        if row.get("schema") != ISSUE_SCHEMA or row.get("tile") != 0:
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
      edge = _uint(row.get("edge"), f"{event} edge")
      if edge < 1 or edge < last:
        _fail(f"issue stream edge order breaks at line {number}")
      last = edge
      if event in (SOURCE, DELIVERED):
        table = sources if event == SOURCE else delivered
        identity = _identity(row, event)
        if identity in table:
          _fail(f"duplicate {event} for store {identity}")
        table[identity] = edge
      elif event == "issue_edge":
        for lane_ctx, lane_seq, lane_pc, lane_inst in _accepted_lanes(row, number):
          dispatch.setdefault((lane_ctx, lane_seq), []).append((edge, lane_pc, lane_inst))
  if not trailer:
    _fail("incomplete issue stream")
  if not sources:
    _fail("no store completion was observed")
  for identity, edge in sources.items():
    if identity not in delivered:
      _fail(f"store {identity} completion was accepted at edge {edge} but never delivered")
    if delivered[identity] - edge != delay:
      _fail(
        f"store {identity} completion was delivered {delivered[identity] - edge} edges after "
        f"acceptance, not {delay}"
      )
  for identity in delivered.keys() - sources.keys():
    _fail(f"store {identity} completion was delivered without being accepted")
  return sources, delivered, dispatch, sha.hexdigest()


def read_retirements(
  path: Path, *, receipt: dict[str, Any] | None = None
) -> list[tuple[int, NativeRetirement]]:
  """Decode a sealed ``retirements.jsonl``; any malformed record is rejected."""
  lanes: list[tuple[int, NativeRetirement]] = []
  data = path.read_bytes()
  if receipt is not None and hashlib.sha256(data).hexdigest() != receipt.get("sha256"):
    _fail("retirement stream does not match the sealed capture report")
  for number, line in enumerate(data.splitlines(), 1):
    row = json.loads(line)
    try:
      words = tuple(row["words"])
      lane = NativeRetirement(row["lane"], row["edge_ordinal"], words)
      tile = row["tile"]
    except (KeyError, TypeError, ValueError) as exc:
      raise ValueError(f"T02: malformed retirement record {number}") from exc
    if type(tile) is not int or any(type(w) is not int or not 0 <= w < 2**32 for w in words):
      raise ValueError(f"T02: malformed retirement record {number}")
    lanes.append((tile, lane))
  if receipt is not None and receipt.get("count") != len(lanes):
    _fail("retirement stream does not match the sealed capture report")
  return lanes


def check_store_completions(
  raw: Path, delay: int, retirements: list[tuple[int, NativeRetirement]]
) -> dict[str, Any]:
  """Return the observed store-completion facts or reject the evidence with ``ValueError``.

  ``early_retirements`` is exactly the set of stores whose retire edge precedes the delivery edge
  of their own completion; each entry lists the older stores of the same partition whose
  completion had been delivered by then and names the latest one delivered while the store was
  already live in the ROB (``borrowed_edge``, from its dispatch acceptance or its own LSU
  acceptance) strictly before the retirement. The ROB latches a store's readiness, so no upper
  bound exists between such a delivery and the retirement it explains.
  """
  if type(delay) is not int or delay <= 0:
    _fail(f"the store completion delay must be a positive integer, not {delay!r}")
  sources, delivered, dispatch, sha = _read_probe(raw, delay)
  stores: dict[Owner, tuple[int, int, int]] = {}
  for position, (tile, lane) in enumerate(retirements):
    if tile != 0:
      _fail(f"retirement {position} is on Tile {tile}")
    ctx, generation, seq, subop = (lane.field(name) for name in OWNER_FIELDS)
    identity = ctx, generation, seq, subop
    instruction = lane.field("instruction")
    if not is_store(instruction):
      if identity in sources:
        _fail(f"completion {identity} names the retired non-store at pc {lane.field('pc'):#x}")
      continue
    if identity in stores:
      _fail(f"store {identity} retired twice")
    stores[identity] = (lane.edge_ordinal, lane.field("pc"), instruction)
  if not stores:
    _fail("no store retirement was observed")
  for identity in sorted(stores.keys() - sources.keys()):
    _fail(f"store {identity} retired without an observed completion")
  for identity in sorted(sources.keys() - stores.keys()):
    _fail(f"completion {identity} names a store that never retired")
  ordered = sorted(stores, key=lambda o: (stores[o][0], o))
  early: list[dict[str, Any]] = []
  pcs: dict[int, list[dict[str, Any]]] = {}
  leads = []
  for identity in ordered:
    retire_edge, pc, instruction = stores[identity]
    lead = retire_edge - delivered[identity]
    leads.append(lead)
    owner = dict(zip(OWNER_FIELDS, identity, strict=True))
    pcs.setdefault(pc, []).append({**owner, "retire_edge": retire_edge, "instruction": instruction})
    if lead >= 0:
      continue
    source_edge = sources[identity]
    # Only an accepted lane with this store's own identity and instruction proves its ROB entry; a
    # reused (Context, op_seq) with several such acceptances proves nothing about either generation.
    accepted = [
      e for e, p, i in dispatch.get((identity[0], identity[2]), []) if (p, i) == (pc, instruction)
    ]
    dispatch_edge = accepted[0] if len(accepted) == 1 else None
    if dispatch_edge is not None and dispatch_edge > source_edge:
      _fail(f"store {identity} was accepted by the LSU at edge {source_edge} before its dispatch")
    live_edge = source_edge if dispatch_edge is None else dispatch_edge
    older = [
      o
      for o in sorted(delivered, key=lambda o: (-delivered[o], o))
      if o[:2] == identity[:2] and o[2] < identity[2] and delivered[o] <= retire_edge
    ]
    borrowed = [delivered[o] for o in older if live_edge <= delivered[o] < retire_edge]
    early.append(
      {
        **owner,
        "pc": pc,
        "instruction": instruction,
        "retire_edge": retire_edge,
        "source_edge": source_edge,
        "dispatch_edge": dispatch_edge,
        "live_edge": live_edge,
        "delivered_edge": delivered[identity],
        "lead_edges": -lead,
        "borrowed_edge": borrowed[0] if borrowed else None,
        "same_partition_deliveries": [
          {"ctx_generation": o[1], "op_seq": o[2], "subop_id": o[3], "edge": delivered[o]} for o in older
        ],
      }
    )
  partitions: dict[str, dict[str, int]] = {}
  for ctx in sorted({o[0] for o in sources}):
    windows = sorted((sources[o], delivered[o]) for o in sources if o[0] == ctx)
    partitions[str(ctx)] = {
      "store_count": len(windows),
      "overlap_pairs": sum(1 for i, (_, b) in enumerate(windows) for c, _ in windows[i + 1 :] if c < b),
      "max_inflight": max(sum(1 for a, b in windows if a <= t < b) for t, _ in windows),
      "early_retirements": sum(1 for event in early if event["ctx_slot"] == ctx),
    }
  if any({o["ctx_slot"] for o in owners} != {0, 1} for owners in pcs.values()):
    _fail("the two Contexts did not retire the same store PCs")
  if not any(p["overlap_pairs"] for p in partitions.values()):
    _fail("no two completions overlapped in the same ROB partition")
  return {
    "delay": delay,
    "issue_sha256": sha,
    "store_count": len(stores),
    "overlap_pairs": sum(p["overlap_pairs"] for p in partitions.values()),
    "max_inflight": max(p["max_inflight"] for p in partitions.values()),
    "min_retire_lead": min(leads),
    "partitions": partitions,
    "same_pc_pairs": [{"pc": pc, "owners": owners} for pc, owners in sorted(pcs.items())],
    "early_retirements": early,
  }


def replay_store_completions(directory: Path, delay: int, report: dict[str, Any]) -> dict[str, Any]:
  """Recompute the sealed witness from the pinned raw bytes; any difference is rejected."""
  raw = directory / "rtl/issue_raw.jsonl"
  recorded = report.get("store_completion")
  pin = report.get("issue_raw_sha256")
  if not isinstance(recorded, dict) or not isinstance(pin, str):
    _fail("capture report has no sealed store-completion witness")
  retirements = directory / "retirements.jsonl"
  records = report.get("retire_records")
  if not isinstance(records, dict):
    _fail("capture report has no retirement stream receipt")
  lanes = read_retirements(retirements, receipt=records)
  witness = check_store_completions(raw, delay, lanes)
  if witness["issue_sha256"] != pin:
    _fail("issue stream does not match the sealed capture report")
  if witness != recorded:
    _fail("recomputed store-completion witness differs from the sealed capture report")
  return witness
