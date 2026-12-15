"""R3 operand proof for one generation of a fixed-N ablation program.

The MFE reserves Frame bytes until their last distinct W4 response. The W3
operand group has a separate lifetime ending at the final MAC's VMERT. Neither
boundary is a chain END, a WAIT, or an inference from an overlap count.
"""

from __future__ import annotations

from typing import Any

from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError, Counts, fail, uint
from hardware.coral_nexus.verification.checkers.cu_multi_program import Phase
from hardware.coral_nexus.verification.checkers.cu_pipeline_check import (
  _LINE,
  _SIDE,
  _bindings,
  _Line,
  _Step,
  _Stream,
  _words,
)


def _half(move: dict, rows: list[_Line], wait: int, previous: dict | None) -> dict:
  # Acceptance reserves the whole range, even before the first MFE bank write.
  # A held final response is still a live reader, including its acceptance edge.
  if previous is not None:
    if move["accepted"] <= previous["last_response"]:
      fail("half overwritten before the last old read response")
    if any(
      not previous["accepted"] < edge <= previous["last_response"] for edge in move["half_wait_edges"]
    ):
      fail("half wait outside the old half lifetime")
  elif move["half_wait_edges"]:
    fail("first use of a half reported a recycling stall")
  final = max(rows, key=lambda line: line.read["closed"])
  final.final = True
  legs = move["legs"]
  return {
    "block": final.block,
    "side": final.side,
    "move_key": move["move_key"],
    "frame_offset": move["frame_offset"],
    "previous_last_response": previous["last_response"] if previous is not None else None,
    "accepted": move["accepted"],
    "frame_writes": sum(len(leg["beats"]) for leg in legs),
    "first_frame_write": legs[0]["beats"][0],
    "last_frame_write": legs[-1]["beats"][-1],
    "local_visible": legs[-1]["local_rsp"],
    "wait": wait,
    "first_request": min(line.read["accepted"] for line in rows),
    "last_response": final.read["closed"],
    "last_seq": final.read["op_seq"],
  }


def _sources(
  phase: Phase,
  case: Any,
  inputs: dict,
  facts: dict,
  common: list[dict],
  groups: tuple[int, ...],
  single_half: bool,
) -> tuple[dict[int, _Line], dict[int, _Step], list[dict]]:
  """Follow retired vs2/vs1 register producers, never the block or row claimed by L."""
  base = facts["frame_bases"][phase.grant.context.ctx_slot]
  starts = tuple(base + inputs[0, side]["frame_offset"] for side in range(2))
  if abs(starts[0] - starts[1]) < 3 * _SIDE or any(start % _LINE.size for start in starts):
    fail("aliased or misaligned ablation input views")
  reads = {}
  for v in facts["vectors"]:
    if v["write"]:
      address = v["address"]
      if any(address < start + 3 * _SIDE and start < address + v["length"] for start in starts):
        fail("vector store aliases a read-only ablation input")
    elif v["accepted"] <= phase.released:
      seq = v["op_seq"]
      if seq in reads:
        fail("duplicate VLE16 source response")
      reads[seq] = v
  if len(reads) != 192 or reads.keys() != phase.loads.keys():
    fail("VLE16 sources do not cover the 192 retired input producers")

  lines: dict[int, _Line] = {}
  steps: dict[int, _Step] = {}
  halves: list[dict] = []
  by_offset: dict[int, dict] = {}
  for block, group in enumerate(groups):
    macs = [p for p in phase.chains[block].parents if p.matrix.step == "mac"]
    if len(macs) != 16 or any(p.group != group or len(p.sources) != 4 for p in macs):
      fail("wrong ablation operand group, TK2 count or VLE16 source arity")
    for side, name in enumerate(("A", "B")):
      move = inputs[block, side]
      offset = move["frame_offset"]
      half = 0 if single_half else block % 2
      if move["name"] != name or base + offset != starts[side] + half * _SIDE:
        fail("wrong input side or Frame half for ablation schedule")
      data = case.inputs[name]
      if len(data) != 3 * _SIDE:
        fail("wrong K-major ablation input extent")
      wait = phase.waits[move["logical_slot"]]
      rows = []
      for row in range(32):
        seq = macs[row // 2].sources[2 * side + row % 2]
        read = reads.pop(seq, None)
        if read is None:
          fail(f"block {block}: missing or reused retired VLE16 source {seq}")
        closed = read["closed"]
        if (
          read["subop"] != 0
          or read["length"] != _LINE.size
          or read["address"] != base + offset + row * _LINE.size
          or not wait["success"] < read["accepted"] < closed <= phase.loads[seq]
          or wait["op_seq"] >= seq
        ):
          fail(f"block {block}: VLE16 source differs from waited MOVE span, row or lifetime")
        response = common[closed - common[0]["edge"]]["vector"]
        if uint(response, "mask", 32) != 0xFFFFFFFF:
          fail("incomplete VLE16 source response mask")
        words = _LINE.unpack_from(data, block * _SIDE + row * _LINE.size)
        _words(response, "data", words)
        line = _Line(block, side, row, move, read, words)
        lines[seq] = line
        rows.append(line)
      report = _half(move, rows, wait["success"], by_offset.get(offset))
      by_offset[offset] = report
      halves.append(report)
    for index, parent in enumerate(macs):
      if parent.tag is None or parent.tag in steps:
        fail("missing or repeated ablation MAC parent tag")
      steps[parent.tag] = _Step(parent, index, tuple(lines[seq] for seq in parent.sources))
  return lines, steps, halves


def check_operands(
  *,
  rows: list[dict],
  common: list[dict],
  phase: Phase,
  case: Any,
  moves: list[dict],
  facts: dict,
  kernel: dict,
  groups: tuple[int, ...],
  single_half: bool,
) -> dict:
  """Replay one authenticated _physical/_check_services window, including idle edges."""
  # All four sealed programs open the next alternate bank before closing
  # the previous chain to keep slot 0 alive. This does not require overlapping
  # seeds, MACs or drains. Only the MAC parents select the operand layout.
  if groups != ((0, 0, 0) if single_half else (0, 1, 0)) or set(phase.chains) != {0, 1, 2}:
    fail("invalid fixed-N ablation group or block layout")
  inputs = _bindings(phase, kernel["setup_policy"], moves)
  lines, steps, halves = _sources(phase, case, inputs, facts, common, groups, single_half)
  stream = _Stream(phase, inputs, lines, steps, Counts(), layout=groups)
  (instance,) = phase.grant.instances

  # Only inbound frame_write handshakes count as prefetch. Keep them distinct
  # from the W4 -> W3 line handoff, the eight later L writes and PE acceptance.
  writes = {
    edge: block
    for (block, _), move in inputs.items()
    if block
    for leg in move["legs"]
    for edge in leg["beats"]
  }
  overlap: dict[tuple[int, int], dict] = {
    (new, old): {
      "mfe_block": new,
      "older_block": old,
      "mfe_read_edges": [],
      "mfe_l_edges": [],
      "mfe_mac_edges": [],
    }
    for new in range(1, 3)
    for old in range(new)
  }
  for index, row in enumerate(rows):
    if row["instance"] != instance or not (
      stream.pending or row["operand"] or row["l_fire"] or row["compute"]
    ):
      continue
    try:
      stream.sample(row, index)
    except (KeyError, TypeError) as exc:
      raise CaptureError("INCOMPLETE", f"malformed operand event at edge {row['edge']}: {exc}") from exc
    edge = row["edge"]
    new = writes.get(edge)
    if new is not None:
      for old in range(new):
        hit = overlap[new, old]
        if any(op["stage"] == "fill" and op["block"] == old for op in row["operand"]):
          hit["mfe_read_edges"].append(edge)
        if row["L"] and row["L"][0]["block"] == old:
          hit["mfe_l_edges"].append(edge)
        if edge in phase.chains[old].macs:
          hit["mfe_mac_edges"].append(edge)
  reports = stream.finish()
  if any(h["injected"] for h in stream.holds) or any(
    h["injected"] for h in facts["holds"] if not h["write"]
  ):
    fail("injected operand or vector hold in ablation window")
  return {
    "halves": halves,
    "groups": reports,
    "vle_rows": len(lines),
    "l_fires": stream.counts.values["l_fires"],
    "mac_consumptions": len(steps),
    "mfe_overlaps": list(overlap.values()),
    "stalls": {
      "half": sum(len(m["half_wait_edges"]) for m in inputs.values()),
      "order": sum(len(m["order_wait_edges"]) for m in inputs.values()),
      "vector": len(facts["holds"]),
      "operand": len(stream.holds),
    },
  }
