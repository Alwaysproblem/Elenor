"""Join linked input-to-scratch epochs to real W4 handoffs in a successful R5 window."""

from __future__ import annotations

from collections import defaultdict
from typing import TYPE_CHECKING

from hardware.coral_nexus.verification.checkers.cu_edges_check import events, fail, owner_key, uint
from pipeline_validator.package.cu_progress import _form

if TYPE_CHECKING:
  from pipeline_validator.cosim.abi import NativeRetirement
  from pipeline_validator.cosim.cu_execution import CuProgram


def _overlap(epoch: dict, start: int, size: int) -> bool:
  return start < epoch["offset"] + epoch["byte_length"] and epoch["offset"] < start + size


def _handoff(epoch: dict, accesses: dict[int, dict], moves: list[dict], releases: dict[int, int]) -> dict:
  """Replay the linked order, comparing actual edges only for conflicting bytes."""
  report = dict(epoch)
  timeline = []
  lo = epoch["offset"]
  hi = lo + epoch["byte_length"]
  for move in moves:
    if _overlap(epoch, move["frame_offset"], move["length"]):
      if not move["inbound"]:
        fail("scratch conversion aliased an outbound Frame source")
      timeline.append((move["op_seq"] + 1, "inbound", move))
  for role in ("prior_reads", "stores", "reads"):
    report[role] = []
    for spec in events(epoch, role):
      access = accesses.pop(spec["seq"], None)
      if (
        access is None
        or ("written" in access["beats"][0]) != (role == "stores")
        or access["offset"] != spec["offset"]
        or access["byte_length"] != spec["byte_length"]
      ):
        fail("Frame reuse access differs from the linked interval")
      start, size, pc = access["offset"], access["byte_length"], access["pc"]
      if role == "prior_reads":
        if pc >= epoch["pc_begin"]:
          fail("old reader outside the input lifetime or backing")
      elif not (epoch["pc_begin"] <= pc < epoch["pc_end"] and lo <= start <= hi - size):
        fail("scratch access outside its PC or byte interval")
      timeline.append((spec["seq"], role, access))
      report[role].append(access)
  if accesses:
    fail("unlinked Frame reader or writer on converted backing")
  if not report["stores"]:
    fail("Frame reuse without an actual scratch write")

  # A load may span two rows or two future epochs. Keep its *last* response
  # for every affected byte. Reads do not order each other, even across PCs.
  # An inbound refresh is an overwrite, never a scratch initializer.
  state: dict[int, tuple[int, int, bool]] = {}
  converted = False
  for _, role, op in sorted(timeline, key=lambda item: item[0]):
    if role == "inbound":
      if converted:
        fail("inbound MOVE refreshed a converted Frame range")
      start, size = op["frame_offset"], op["length"]
      closed = releases.get(op["move_key"], op["published"])
    else:
      start, size, closed = op["offset"], op["byte_length"], op["closed"]
      if role == "stores":
        converted = True
      elif (role == "reads") != converted:
        fail("uninitialized scratch read or retired input reentry")
    for byte in range(max(start, lo), min(start + size, hi)):
      visible, last_read, scratch = state.get(byte, (0, 0, False))
      if not visible and role != "inbound":
        fail("Frame reuse without a preceding admitted input MOVE")
      if visible >= op["accepted"]:
        fail("Frame access before the preceding overlapping write was visible")
      if role in ("inbound", "stores"):
        if last_read >= op["accepted"]:
          fail("Frame overwrite before the last overlapping read response")
        state[byte] = closed, 0, role == "stores"
      else:
        if scratch != (role == "reads"):
          fail("scratch read lacks a visible write to every requested byte")
        state[byte] = visible, max(last_read, closed), scratch
  report["last_prior_read_closed"] = max((a["closed"] for a in report["prior_reads"]), default=None)
  report["first_store_accepted"] = min(a["accepted"] for a in report["stores"])
  report["last_store_closed"] = max(a["closed"] for a in report["stores"])
  return report


def check_frame_reuse(
  linked: dict,
  program: CuProgram,
  task: dict,
  common: list[dict],
  facts: dict,
  moves: list[dict],
  releases: dict[int, int],
  vectors: list[dict],
  writes: list[dict],
  retired: list[tuple[int, NativeRetirement]],
) -> list[dict]:
  """After _check_services and _store_masks, one admitted owner per live Context."""
  epochs = events(linked, "ranges")
  if linked["schema"] != "cn_cu_frame_reuse/v1" or not epochs:
    fail("invalid linked Frame reuse proof")
  _, ctx, gen = owner_key(task["owner"])[:3]
  base = facts["frame_bases"][ctx]
  # Both placements use the same CPU window, even for an ELF linked in slot B.
  if base != program.release.packages["A"].view["image"]["link_layout"]["data_base"]:
    fail("Frame entry differs from the verified CPU window")
  text = program.setup.text_base
  frame_size = program.image.view["binding_manifest"]["kernels"][0]["setup_policy"]["frame_bytes"]
  # The vector bridge has a single outstanding row. _check_services already
  # joined its request, stable holds and final successful owner-matched response.
  requests = defaultdict(list)
  for v in vectors:
    requests[v["op_seq"]].append(v)
  held = defaultdict(list)
  for h in facts["holds"]:
    if h["ctx_slot"] == ctx:
      held[h["op_seq"], h["address"]].append(h)
  strobes = {}
  for w in writes:
    if w["ctx_slot"] == ctx:
      key = w["op_seq"], w["addr"]
      if key in strobes:
        fail("ambiguous Frame bank write for one aligned vector row")
      strobes[key] = w

  # A single old read may protect more than one later disjoint scratch
  # interval. Charge it independently to every intersected epoch.
  pending: list[dict[int, dict]] = [{} for _ in epochs]
  regs = {0: 0, 10: base}
  vl = 0
  for _, r in retired:
    if r.field("ctx_slot") != ctx:
      continue
    word, seq = r.field("instruction"), r.field("op_seq")
    op, rs = _form(word, multi=True), (word >> 15) & 31
    if op == "vsetivli":
      vl = rs
    elif op == "msettn":
      vl = regs[rs]
    elif op in ("lhu", "sw", "sh"):
      imm = word >> 20 if op == "lhu" else ((word >> 25) << 5) | ((word >> 7) & 31)
      offset = regs[rs] + ((imm ^ 2048) - 2048) - base
      if any(_overlap(e, offset, 4 if op == "sw" else 2) for e in epochs):
        fail("scalar Frame reuse has no vector-port settlement proof")
    elif op in ("vle16.v", "vle32.v", "vse16.v"):
      write = op == "vse16.v"
      start = regs[rs]
      size = vl * (4 if op == "vle32.v" else 2)
      offset = start - base
      if not size or not 0 <= offset <= frame_size - size or r.field("subop_id"):
        fail("unproved retired vector address, width or subop")
      targets = [
        seen for e, seen in zip(epochs, pending, strict=True) if _overlap(e, offset, size)
      ]
      lines = set(range(start & ~31, start + size, 32))
      beats = []
      for v in requests.pop(seq, ()):
        line = v["address"]
        first, last = v["accepted"], v["closed"]
        if (
          line not in lines
          or v["length"] != 32
          or v["subop"]
          or v["write"] != write
          or not first < last <= r.edge_ordinal
        ):
          fail("repeated, stale or misdirected Frame request or late response")
        lines.remove(line)
        holds = held.pop((seq, line), ())
        if targets:
          beat = {
            "address": line,
            "accepted": first,
            "closed": last,
            "held": [h["edge"] for h in holds],
          }
          beats.append(beat)
        if write:
          strobe = strobes.pop((seq, line), None)
          if (
            strobe is None
            or strobe["pc"] != r.field("pc")
            or strobe["subop_id"] != v["subop"]
            or strobe["enables"] != uint(v, "mask", 32)
            or uint(v, "interlock", 1)
            or uint(v, "injected", 1)
            or not first < strobe["edge"] < last
          ):
            fail("Frame bank write outside its matched vector transaction")
          for h in holds:
            if (
              h["edge"] >= first
              or uint(h, "mask", 32) != strobe["enables"]
              or not (uint(h, "interlock", 1) | uint(h, "injected", 1))
            ):
              fail("held Frame store changed lanes or lacks a blocking gate")
          if targets:
            beat.update(
              enables=strobe["enables"],
              written=strobe["edge"],
              interlock=[h["edge"] for h in holds if h["interlock"]],
              injected=[h["edge"] for h in holds if h["injected"]],
            )
        else:
          # Also check apparently adjacent loads on a shared bus row. The
          # retired extent cannot attest which lanes W4 actually returned.
          mask = uint(common[last - common[0]["edge"]]["vector"], "mask", 32)
          begin, end = max(start, line), min(start + size, line + 32)
          if mask != ((1 << (end - begin)) - 1) << (begin - line):
            fail("Frame response mask differs from the retired vector extent")
          if targets:
            beat["mask"] = mask
      if lines:
        fail("missing Frame request or split-row response")
      if targets:
        access = {
          "seq": seq + 1,
          "pc": r.field("pc") - text,
          "offset": offset,
          "byte_length": size,
          "accepted": beats[0]["accepted"],
          "closed": beats[-1]["closed"],
          "retired": r.edge_ordinal,
          "beats": beats,
        }
        for seen in targets:
          seen[seq + 1] = access
    dest = r.field("raw_debug_idx")
    if 0 < dest < 32:
      regs[dest] = r.field("scalar_data_low32")
  if requests or held or strobes:
    fail("unowned vector, held beat or Frame strobe")
  return [
    {
      "owner": task["owner"],
      "ctx_slot": ctx,
      "ctx_generation": gen,
      "frame_generation": task["frame_generation"],
      "frame_base": base,
      **_handoff(epoch, seen, moves, releases),
    }
    for epoch, seen in zip(epochs, pending, strict=True)
  ]
