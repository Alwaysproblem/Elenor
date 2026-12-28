"""Join W4 and W3 transfers to independent VLE and matrix parents.

T009 checks a previously authenticated three-block pipeline. R5 instead
replays the actual grant, bank and full-tag parent stream for variable-K
slices, retaining the two independent input lifetimes at each boundary.
"""

from __future__ import annotations

import hashlib
import json
import struct
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from functools import lru_cache
from itertools import pairwise
from pathlib import Path
from typing import TYPE_CHECKING, Any

from hardware.coral_nexus.verification.checkers.cu_edges_check import (
  CaptureError,
  Counts,
  events,
  fail,
  owner_key,
  uint,
)
from hardware.coral_nexus.verification.checkers.cu_execution_check import _missing
from hardware.coral_nexus.verification.checkers.cu_multi_program import Chain, Parent, Phase, decode_tss
from hardware.coral_nexus.verification.checkers.cu_slice_program import Load, Plan, Slice, prepare_slices
from pipeline_validator.package.cu_progress import _family_modes

if TYPE_CHECKING:
  from hardware.coral_nexus.verification.checkers.cu_multi_check import _Instance
  from pipeline_validator.cosim.abi import NativeRetirement
  from pipeline_validator.cosim.cu_execution import CuProgram

# Shared CU full-block geometry: 16x16 BF16 TK2, 32 K rows in each 1024 B side.
_LINE = struct.Struct("<8I")
_SIDE = 32 * _LINE.size
_KEY = frozenset(("ctx_slot", "ctx_generation", "phase_generation", "block", "operand_group"))
_ROW = _KEY.union(("move_key", "side", "row", "op_seq", "data"))
_SOURCE = ("a_move_key", "b_move_key")
_FIELDS = {
  "L": _ROW.union(("word", "valid_bytes")),
  "fill": _ROW.union(("stage", "half_release")),
  "hold": _KEY.union(("stage", "tag", "move_key", "step", "injected")),
  "consume": _KEY.union(("stage", "tag", "move_key", "step", "a", "b", "vrf_a", "vrf_b"), _SOURCE),
  "release": _KEY.union(("stage", "tag"), _SOURCE),
}


def _words(item: dict, key: str, expected: tuple[int, ...]) -> None:
  data = item[key]
  if (
    type(data) is not list
    or len(data) != len(expected)
    or any(type(x) is not int or x != y for x, y in zip(data, expected, strict=True))
  ):
    fail(f"wrong {item.get('stage', 'operand RAM')} {key} words")


@lru_cache(maxsize=4)
def _reference(a: bytes, b: bytes, last_tn: int) -> tuple:
  """C047, keyed only by the immutable inputs and independent oracle tail.

  Compare the FP32 D port *before* BF16 rounding and ReLU. Also keep the
  flags for each individual TK2 update, not just the final sticky bits.
  """
  from bitwise_rvv_fp32 import vfmax_vv, vfncvtbf16_f_f_w
  from bitwise_vme_matmul import vtfmm_tile
  from vme_kernel_scenarios import bf16_bytes

  pair_bytes = 2 * _LINE.size
  steps, remainder = divmod(len(a), pair_bytes)
  if len(a) != len(b) or not 0 < len(a) <= _SIDE or remainder:
    fail("C047 inputs must be equally sized, whole TK2 prefixes within one block")
  if type(last_tn) is not int or not 1 <= last_tn <= 16:
    fail("invalid final TK2 column extent")
  acc = ((0,) * 16,) * 16
  flags = []
  for step in range(steps):
    x, y = (struct.unpack_from("<32H", data, pair_bytes * step) for data in (a, b))
    tn = last_tn if step == steps - 1 else 16
    result = vtfmm_tile(acc, [x[i::16] for i in range(16)], [y[i::16] for i in range(tn)], tn=tn)
    acc = result.tile
    flags.append(result.fflags_delta)
  drain = vfncvtbf16_f_f_w([word for row in acc for word in row])
  relu = vfmax_vv([v << 16 for v in drain.lanes], [0] * 256)
  out = vfncvtbf16_f_f_w(relu.lanes)
  return (
    acc,
    tuple(flags),
    drain.lanes,
    bf16_bytes(out.lanes),
    drain.fflags_delta | relu.fflags_delta | out.fflags_delta,
  )


def _numeric(
  case: Any,
  chain: Chain,
  macs: list[Parent],
  inputs: tuple[bytes, ...],
  output: bytes,
  stripes: list[dict],
  *,
  bf16_post: bool = False,
) -> dict:
  i = chain.binding.chain
  tile, flags, bf16, y, rvv = _reference(inputs[0], inputs[1], case.chain_last_tn[i])
  if tuple(p.flags for p in macs) != flags:
    fail(f"TK2 parent flags differ from C047 on chain {i}")
  if any(tuple(words) != ref for words, ref in zip(chain.drain_words, tile, strict=True)):
    fail(f"raw FP32 D words differ from ROD accumulator on chain {i}")
  if output != y or case.chain_rvv_flags[i] != rvv:
    fail(f"post-ReLU bytes or RVV flags differ on chain {i}")
  for offset in range(0, len(bf16), 8):
    stripe = stripes[32 * i + offset // 8]
    if not bf16_post:
      _words(stripe, "data", tuple(v << 16 for v in bf16[offset : offset + 8]))
      continue
    # W4 returns eight physical words. Only the selected half is valid;
    # adjacent lanes in that half are little-endian packed BF16 values.
    data = stripe["data"]
    first = (offset % 16) // 2
    if (
      type(data) is not list
      or len(data) != 8
      or any(type(word) is not int or not 0 <= word < 1 << 32 for word in data)
      or any(data[first + j] != bf16[offset + 2 * j] | (bf16[offset + 2 * j + 1] << 16) for j in range(4))
    ):
      fail(f"active BF16 C response differs from narrowed C047 D on chain {i} element {offset}")
  return {
    "block": i,
    "fp32_sha256": hashlib.sha256(b"".join(struct.pack("<16I", *r) for r in tile)).hexdigest(),
    "y_sha256": hashlib.sha256(y).hexdigest(),
    "rvv_flags": rvv,
    "tk2_flags": list(flags),
  }


@dataclass(slots=True)
class _Line:
  block: int
  side: int
  row: int
  move: dict
  read: dict
  data: tuple[int, ...]
  last_word: int = 0
  final: bool = False

  def match(self, item: dict) -> None:
    if (
      uint(item, "side", 1) != self.side
      or uint(item, "row", 5) != self.row
      or uint(item, "move_key", 32) != self.move["move_key"]
      or uint(item, "op_seq", 32) != self.read["op_seq"]
      or item["block"] != self.block
    ):
      fail("operand beat differs from VLE row or original MOVE transaction")


def _pe_words(item: dict, a0: tuple, a1: tuple, b0: tuple, b1: tuple) -> None:
  # Each PE operand packs the two BF16 values of a K pair vertically.
  block = item["pe_block"]
  for name, start, size, lo, hi in (
    ("a", (block >> 1) * 8 + 2 * item["strip"], 2, a0, a1),
    ("b", (block & 1) * 8, 8, b0, b1),
  ):
    pairs = tuple(
      ((lo[i // 2] >> (16 * (i & 1))) & 0xFFFF) | (((hi[i // 2] >> (16 * (i & 1))) & 0xFFFF) << 16)
      for i in range(start, start + size)
    )
    _words(item, name, pairs)


@dataclass(slots=True)
class _Step:
  parent: Parent
  index: int
  lines: tuple[_Line, ...]
  first: int = 0
  consumed: int = 0

  def ready(self, edge: int) -> bool:
    return all(0 < line.last_word < edge for line in self.lines)

  def pe(self, item: dict, edge: int) -> None:
    if not self.ready(edge):
      fail("PE read before both K rows of A and B were written")
    if not self.first:
      if item["pe_block"] or item["strip"]:
        fail("MAC did not start at the leading PE strip")
      self.first = edge
    a0, a1, b0, b1 = self.lines
    _pe_words(item, a0.data, a1.data, b0.data, b1.data)

  def consume(self, item: dict, edge: int) -> None:
    if self.consumed or not self.first or self.parent.final_leading_strip != edge:
      fail("operand consumption is not the final accepted MAC RS group")
    for name, pos in (("a", 0), ("b", 2)):
      words = self.lines[pos].data + self.lines[pos + 1].data
      _words(item, name, words)
      _words(item, "vrf_" + name, words)
    self.consumed = edge


def _bindings(phase: Phase, policy: dict, moves: list[dict]) -> dict[tuple[int, int], dict]:
  if policy["task_pairs"] != 1 or len(phase.grant.instances) != 1:
    fail("pipeline witness must reserve and use one slot")
  waits = list(phase.waits.values())
  if any("success" not in w for w in waits):
    _missing("missing successful WAIT for an admitted event")
  if any(a["success"] >= b["success"] for a, b in pairwise(waits)):
    fail("successful WAIT order differs from retired helpers")
  inputs = {}
  for m in moves:
    if not m["inbound"]:
      continue
    side = policy["actions"][m["action"]]["binding"]
    key = m["block"], side
    if side not in (0, 1) or key in inputs or m["length"] != _SIDE:
      fail("expected one full, distinct A/B move per block")
    inputs[key] = m
  for block, chain in phase.chains.items():
    after = policy["events"][chain.entry["logical_slot"]]["after"]
    required = {phase.entry["logical_slot"], *(inputs[block, s]["logical_slot"] for s in range(2))}
    if (
      not required.issubset(after)
      or chain.binding.bank != block % 2
      or chain.binding.logical_slot != 0
      or any(p.matrix.mt for p in chain.parents)
      or any(phase.waits[e]["success"] >= chain.entry["accepted"] for e in required)
    ):
      fail("wrong AM, input dependencies or chain opened before successful WAIT")
  c0, c1, c2 = (phase.chains[i] for i in range(3))
  if not c0.entry["accepted"] < c1.entry["accepted"] < c0.ended < c2.entry["accepted"] < c1.ended:
    fail("expected overlapping AM lifetimes and bank-zero recycling")
  return inputs


def _preloads(
  phase: Phase, case: Any, inputs: dict, facts: dict, common: list[dict], output: bytes, stripes: list[dict]
) -> tuple[dict[int, _Line], dict[int, _Step], list[dict], list[dict]]:
  """Build expectations from the *retired* register producers, not the L probe."""
  reads = [v for v in facts["vectors"] if not v["write"] and v["accepted"] <= phase.released]
  by_seq = {v["op_seq"]: v for v in reads}
  if len(reads) != 192 or len(by_seq) != len(reads) or by_seq.keys() != phase.loads.keys():
    fail("physical reads do not cover the 192 distinct VLE16 producers")
  base = facts["frame_bases"][phase.grant.context.ctx_slot]
  lines: dict[int, _Line] = {}
  steps: dict[int, _Step] = {}
  halves: list[dict] = []
  numerical = []
  for block in range(3):
    chain = phase.chains[block]
    macs = [p for p in chain.parents if p.matrix.step == "mac"]
    if len(macs) != 16 or any(p.group != block % 2 for p in macs):
      fail("wrong operand group or TK2 step count")
    payload = []
    for side in range(2):
      m = inputs[block, side]
      data = case.inputs[m["name"]]
      if len(data) != 3 * _SIDE:
        fail("wrong K-major input extent")
      payload.append(data[block * _SIDE : (block + 1) * _SIDE])
      half = []
      wait = phase.waits[m["logical_slot"]]
      for row in range(32):
        seq = macs[row // 2].sources[side * 2 + row % 2]
        read = by_seq.pop(seq)
        closed = read["closed"]
        if (
          read["subop"] != 0
          or read["length"] != _LINE.size
          or read["address"] != base + m["frame_offset"] + row * _LINE.size
          or not wait["success"] < read["accepted"] < closed <= phase.loads[seq]
          or wait["op_seq"] >= seq
        ):
          fail("VLE differs from the waited MOVE span, K row or producer lifetime")
        rsp = common[closed - common[0]["edge"]]["vector"]
        if uint(rsp, "mask", 32) != 0xFFFFFFFF:
          fail("incomplete W4 vector response mask")
        words = _LINE.unpack_from(payload[-1], row * _LINE.size)
        _words(rsp, "data", words)
        line = _Line(block, side, row, m, read, words)
        lines[seq] = line
        half.append(line)
      final = max(half, key=lambda line: line.read["closed"])
      final.final = True
      halves.append(
        {
          "block": block,
          "side": side,
          "move_key": m["move_key"],
          "frame_offset": m["frame_offset"],
          "local_visible": max(leg["local_rsp"] for leg in m["legs"]),
          "wait": wait["success"],
          "first_request": min(line.read["accepted"] for line in half),
          "last_response": final.read["closed"],
          "last_seq": final.read["op_seq"],
        }
      )
      if block == 2:
        previous = halves[side]["last_response"]
        if m["accepted"] <= previous:
          fail("half overwritten before the last old read response")
        if any(not inputs[0, side]["accepted"] < e <= previous for e in m["half_wait_edges"]):
          fail("half wait outside the old half lifetime")
      elif m["half_wait_edges"]:
        fail("first use of a half reported a recycling stall")
    for k, parent in enumerate(macs):
      if parent.tag is None:
        _missing("MAC without a physical tag")
      steps[parent.tag] = _Step(parent, k, tuple(lines[seq] for seq in parent.sources))
    y = output[512 * block : 512 * (block + 1)]
    numerical.append(_numeric(case, chain, macs, tuple(payload), y, stripes))
  if len({r["y_sha256"] for r in numerical}) != 3 or any(
    len({data[i : i + _SIDE] for i in range(0, len(data), _SIDE)}) != 3 for data in case.inputs.values()
  ):
    fail("pipeline blocks require distinguishable inputs and outputs")
  return lines, steps, halves, numerical


@dataclass(slots=True)
class _Stream:
  phase: Phase
  inputs: dict
  lines: dict[int, _Line]
  steps: dict[int, _Step]
  counts: Counts
  pending: _Line | None = None
  word: int = 0
  groups: dict[int, int] = field(default_factory=dict)
  released: dict[int, int] = field(default_factory=dict)
  holds: list[dict] = field(default_factory=list)
  c0_loads: set[int] = field(default_factory=set)
  l_edges: dict[int, int] = field(default_factory=dict)
  m_edges: dict[int, tuple[int, int]] = field(default_factory=dict)
  d_edges: dict[int, int] = field(default_factory=dict)
  # Physical operand groups are selected by the sealed schedule, not by the AM bank.
  layout: tuple[int, ...] = (0, 1, 0)

  def identity(self, item: dict, stage: str) -> int:
    ctx = self.phase.grant.context
    block = uint(item, "block", 6)
    if (
      item.keys() != _FIELDS.get(stage)
      or block not in self.phase.chains
      or uint(item, "ctx_slot", 1) != ctx.ctx_slot
      or uint(item, "ctx_generation", 16) != ctx.ctx_generation
      or uint(item, "phase_generation") != self.phase.grant.phase_generation
      or uint(item, "operand_group", 1) != self.layout[block]
    ):
      fail(f"foreign {stage} identity, block or group")
    return block

  def write(self, row: dict, index: int) -> None:
    # A one-line stage cannot accept a second line even on the last write.
    # A positive window has no flush: each pending word must make progress.
    edge = row["edge"]
    line = self.pending
    if bool(row["l_fire"]) != (line is not None):
      fail("L write enable not backed by an accepted staged line")
    if line is None:
      return
    item = row["L"][0]
    block = self.identity(item, "L")
    line.match(item)
    if (
      uint(item, "valid_bytes") != 4
      or uint(item, "word", 3) != self.word
      or uint(item, "data", 32) != line.data[self.word]
    ):
      fail("wrong L word order, data or byte coverage")
    self.counts.add("l_fires")
    if block == 2:
      self.l_edges[edge] = index
    elif block == 0:
      self.c0_loads.add(edge)
    self.word += 1
    if self.word == len(line.data):
      line.last_word = edge
      self.pending = None
      self.word = 0

  def fill(self, item: dict, block: int, edge: int) -> None:
    line = self.lines.get(uint(item, "op_seq", 32))
    if line is None or line.read["closed"] != edge or self.pending is not None:
      fail("fill without an independent, simultaneous W4 read response")
    line.match(item)
    _words(item, "data", line.data)
    if uint(item, "half_release", 1) != int(line.final):
      fail("half release is not the last independent read response")
    if block in self.released or self.groups.setdefault(self.layout[block], block) != block:
      fail("group refill before final consumption or after release")
    self.pending = line

  def operation(self, item: dict, block: int, stage: str, edge: int) -> None:
    step = self.steps.get(uint(item, "tag"))
    if step is None or step.parent.matrix.binding.chain != block:
      fail("operand event without a matching MAC parent")
    if stage != "release":
      if (
        uint(item, "move_key", 32) != self.phase.chains[block].entry["move_key"]
        or uint(item, "step", 4) != step.index
      ):
        fail("operand event on wrong K step or chain transaction")
    if stage == "hold":
      injected = uint(item, "injected", 1)
      if step.first or step.parent.checked >= edge or injected != int(step.ready(edge)):
        fail("consumer hold outside its actual prelaunch readiness state")
      self.holds.append({"edge": edge, "op_seq": step.parent.matrix.op_seq, "injected": injected})
      return
    if self.groups.get(self.layout[block]) != block or any(
      uint(item, key, 32) != self.inputs[block, side]["move_key"] for side, key in enumerate(_SOURCE)
    ):
      fail("operand group read or release with stale source transaction")
    if stage == "consume":
      step.consume(item, edge)
    elif stage == "release":
      if step.index != 15 or not 0 < step.consumed < edge or step.parent.vmert != edge:
        fail("operand release before or after true final VMERT")
      del self.groups[self.layout[block]]
      self.released[block] = edge
    else:
      fail("unexpected operand stage")

  def sample(self, row: dict, index: int) -> None:
    edge = row["edge"]
    self.write(row, index)
    for pos, event in enumerate(row["compute"]):
      step = self.steps[event["tag"]]
      block = step.parent.matrix.binding.chain
      if self.groups.get(self.layout[block]) != block:
        fail("PE used a released operand group")
      step.pe(event, edge)
      if block == 1:
        self.m_edges.setdefault(edge, (index, pos))
    if row["D"] and row["D"][0]["logical_chain"] == 0:
      self.d_edges[edge] = index
    seen = set()
    for item in row["operand"]:
      stage = item["stage"]
      block = self.identity(item, stage)
      if stage in seen:
        fail("duplicate operand stage on one physical port")
      seen.add(stage)
      if stage == "fill":
        if row["l_fire"] or any(
          e == edge and self.layout[b] == self.layout[block] for b, e in self.released.items()
        ):
          fail("operand refill during final write or release")
        self.fill(item, block, edge)
      else:
        self.operation(item, block, stage, edge)

  def finish(self) -> list[dict]:
    if self.groups or self.pending or set(self.released) != {0, 1, 2}:
      _missing("unfinished operand group or staged input line")
    if not all(line.last_word for line in self.lines.values()):
      _missing("missing W4 fill or incomplete L coverage")
    if not all(step.consumed for step in self.steps.values()):
      _missing("missing MAC operand consumption")
    reports = []
    for block in range(3):
      ordered = sorted(
        (s for s in self.steps.values() if s.parent.matrix.binding.chain == block), key=lambda s: s.index
      )
      if any(a.consumed >= b.first for a, b in pairwise(ordered)):
        fail("MAC K steps reordered or consumed out of sequence")
      reports.append(
        {
          "block": block,
          "group": self.layout[block],
          "first_fill": min(line.read["closed"] for s in ordered for line in s.lines),
          "ready": [max(line.last_word for line in s.lines) for s in ordered],
          "first_pe": [s.first for s in ordered],
          "consume": [s.consumed for s in ordered],
          "release": self.released[block],
        }
      )
    return reports


def _first_level(inputs: dict, lines: dict[int, _Line], *, required: bool) -> tuple[set[int], list[int]]:
  # _check_services records only accepted frame_write beats on inbound
  # legs. _preloads joins each closed W4 read to its retired VLE producer.
  writes = {edge for s in range(2) for leg in inputs[1, s]["legs"] for edge in leg["beats"]}
  reads = (line.read["closed"] for line in lines.values() if line.block == 0)
  common = sorted(writes.intersection(reads))
  if required and not common:
    fail("no C1 MFE write coincides with a real C0 half read response")
  return writes, common


def _intersection(
  load: dict, mac: dict, drain: dict, counts: Counts, *, required: bool, am_rotation: bool = False
) -> dict:
  """The keys below are *accepted DUT edges* on this one validated grant."""
  lm, md = load.keys() & mac.keys(), mac.keys() & drain.keys()
  # Pair counts are evidence even if no triple is required on this run.
  # Reject a borrowed lane before diagnosing an absent overlap or counting it.
  for edge in lm:
    if load[edge] != mac[edge][0]:
      fail(f"L/M attributed to different raw rows at edge {edge}")
  for edge in md:
    if drain[edge] != mac[edge][0]:
      fail(f"M/D attributed to different raw rows at edge {edge}")
  common = sorted(lm & md)
  if required and am_rotation and not md:
    fail("no same-instance common DUT edge for C1 MAC and C0 drain")
  if required and not am_rotation and not common:
    fail("no triple-common DUT edge for C2 load, C1 MAC and C0 drain")
  sizes = {"|L∩M|": len(lm), "|M∩D|": len(md), "|L∩M∩D|": len(common)}
  for name, count in sizes.items():
    counts.add(name, count)
  indexes = []
  md_indexes = []
  for edge in sorted(md) if am_rotation else common:
    index, pos = mac[edge]
    # Zero-based record indexes; JSONL line one is the header.
    item = {"edge": edge, "row_index": index, "line": index + 2, "compute": pos, "D": 0}
    if am_rotation:
      md_indexes.append(item)
    if edge in load:
      indexes.append(item | {"L": 0})
  return {
    **sizes,
    "common_edges": common,
    "indexes": indexes,
    **({"md_indexes": md_indexes} if am_rotation else {}),
    "l_edges": list(load),
    "m_edges": list(mac),
    "d_edges": list(drain),
  }


def _stress(stream: _Stream, facts: dict, halves: list[dict], inject: dict, group_end: int) -> dict:
  a0, a2 = stream.inputs[0, 0], stream.inputs[2, 0]
  chain = stream.phase.chains[0]
  last = next(p for p in reversed(chain.parents) if p.matrix.step == "mac")
  targets = {
    "hold_read": halves[0]["last_seq"],
    "hold_consume": last.matrix.op_seq,
    "delay_read": halves[4]["local_visible"],
  }
  kind, stimulus = inject.get("kind"), inject.get("stimulus")
  if kind not in (None, "delay_read", "overlap") or (kind and inject["binding"] != a0["name"]):
    fail("unexpected stream perturbation")
  if (kind == "overlap" and stimulus not in ("hold_read", "hold_consume")) or (
    kind != "overlap" and stimulus is not None
  ):
    fail("unexpected stream hold")
  delayed = inject.get("delays", [])
  if kind == "delay_read":
    duration = uint(inject, "edges", 32)
    if (
      not duration
      or uint(inject, "action") != a2["action"]
      or uint(inject, "l2_offset") != a2["l2_offset"]
      or uint(inject, "byte_length") != a2["length"]
      or uint(inject, "withheld") < duration
      or len(delayed) != len(a2["legs"])
    ):
      fail("late input did not withhold the indicated C2 A move")
    if len({uint(d, "message_seq") for d in delayed}) != len(delayed):
      fail("repeated delayed response header")
    for leg, delay in zip(a2["legs"], delayed, strict=True):
      if (
        uint(delay, "segment") != leg["segment"]
        or uint(delay, "release") != uint(delay, "first") + duration
        or not delay["release"] <= uint(delay, "accepted") <= group_end
        or not leg["remote_req"] < uint(delay, "edge") < leg["remote_rsp"]
      ):
        fail("delayed response does not match the original C2 segment or trigger")
  elif delayed or inject.get("withheld"):
    fail("unscheduled memory response withholding")
  reads = facts["holds"]
  if any(r["write"] or r["op_seq"] not in stream.lines for r in reads):
    fail("unsolicited vector stall outside a stream read")
  held = {}
  for name, rows in (("hold_read", reads), ("hold_consume", stream.holds)):
    injected = [r for r in rows if r["injected"]]
    if stimulus != name:
      if injected:
        fail("unsolicited injected stall")
      continue
    seq = targets[name]
    action = a0 if name == "hold_read" else chain.entry
    if (
      not injected
      or uint(inject, "operand", 32) != seq
      or uint(inject, "action") != action["action"]
      or len(injected) != uint(inject, "hold", 32)
      or any(r["op_seq"] != seq for r in injected)
    ):
      fail("wrong target or duration of injected stream stall")
    edges = [r["edge"] for r in injected]
    if name == "hold_read":
      if edges[-1] - edges[0] + 1 != len(edges) or not set(edges).intersection(a2["half_wait_edges"]):
        fail("no conflicting half waited during the held last A read")
    held[name] = edges
  return {
    "targets": targets,
    "injected": held,
    "delays": delayed,
    "stalls": {
      "half": sum(len(m["half_wait_edges"]) for m in stream.inputs.values()),
      "order": sum(len(m["order_wait_edges"]) for m in stream.inputs.values()),
      "vector": len(reads),
      "operand": len(stream.holds),
    },
  }


def _post_responses(common: list[dict], phase: Phase, case: Any, report: dict, facts: dict) -> list[dict]:
  """Bind every FP32 ReLU stripe to a real response after the final chain WAIT."""
  y = next(m for m in report["moves"] if not m["inbound"])
  post = [v for v in facts["vectors"] if not v["write"] and v["accepted"] > phase.released]
  stripes = report["postprocessing"]
  if (
    y["length"] != 1536
    or len(set(case.chain_last_tn)) != 3
    or len(set(case.chain_vme_flags)) != 3
    or len(post) != 97
    or len(stripes) != 96
    or max(phase.waits[c.entry["logical_slot"]]["success"] for c in phase.chains.values())
    >= post[0]["accepted"]
    or any(
      phase.waits[m["logical_slot"]]["success"] >= report["signals"][1 - m["inbound"]]["edge"]
      for m in report["moves"]
    )
  ):
    fail("incomplete output coverage, non-distinct tails/flags or missing WAIT fence")
  responses = [common[v["closed"] - common[0]["edge"]]["vector"] for v in post]
  if any(uint(r, "mask", 32) != 0xFFFFFFFF for r in responses) or any(
    v["op_seq"] != stripe["read"]["op_seq"] for v, stripe in zip(post[1:], stripes, strict=True)
  ):
    fail("postprocessing did not consume one complete FP32 vector per Y stripe")
  _words(responses[0], "data", (0,) * 8)
  return responses[1:]


def check_pipeline(
  rows: list[dict],
  common: list[dict],
  phase: Phase,
  case: Any,
  policy: dict,
  report: dict,
  facts: dict,
  injection: dict,
  group_end: int,
  counts: Counts,
  *,
  am_rotation: bool = False,
) -> dict:
  """Grade the three independent blocks only after common multi-instance authentication."""
  inputs = _bindings(phase, policy, report["moves"])
  stripes = _post_responses(common, phase, case, report, facts)
  lines, steps, halves, numeric = _preloads(phase, case, inputs, facts, common, case.outputs["Y"], stripes)
  stream = _Stream(phase, inputs, lines, steps, counts)
  (instance,) = phase.grant.instances
  for index, row in enumerate(rows):
    if row["instance"] == instance and (
      stream.pending or row["operand"] or row["l_fire"] or row["compute"] or row["D"]
    ):
      stream.sample(row, index)
  groups = stream.finish()
  # Drain pressure is authenticated separately at the physical return
  # port. It never authorizes injecting a vector or operand stall.
  stress = _stress(stream, facts, halves, {} if am_rotation else injection, group_end)
  required = not injection.get("kind")
  writes, first_level = _first_level(inputs, lines, required=required and not am_rotation)
  return {
    "run": rows[0]["run"],
    "tile": phase.grant.context.tile_id,
    "instance": instance,
    "logical_slot": 0,
    "owner": report["owner"],
    "phase_generation": phase.grant.phase_generation,
    "halves": halves,
    "groups": groups,
    "numeric": numeric,
    "waits": {e: w["success"] for e, w in phase.waits.items()},
    "mfe_read_edges": first_level,
    "mfe_l_edges": sorted(writes & stream.c0_loads),
    "mfe_mac_edges": sorted(writes & phase.chains[0].macs.keys()),
    **stress,
    **_intersection(
      stream.l_edges, stream.m_edges, stream.d_edges, counts, required=required, am_rotation=am_rotation
    ),
  }


_FRAGMENT = frozenset(
  ("schema", "incarnation", "slice_index", "logical_slot", "rows", "group_generation", "group_live")
)
_EMPTY = (0,) * 8


def _fragment(item: dict, stage: str, part: Slice, generation: int, live: bool) -> None:
  frag = item.get("fragment")
  fields = _FIELDS[stage]
  if not isinstance(frag, dict) or not _FRAGMENT <= frag.keys() or not fields <= item.keys():
    _missing(f"missing R5 {stage} fragment or payload")
  s = part.proof
  grant = part.chain.binding.grant
  if (
    len(item) != len(fields) + 1
    or frag.keys() != _FRAGMENT
    or frag["schema"] != "cn_cu_fragment/v1"
    or uint(frag, "incarnation") != s["incarnation"]
    or uint(frag, "slice_index") != s["slice_index"]
    or uint(frag, "logical_slot") != s["logical_slot"]
    or uint(frag, "rows") != s["k_end"] - s["k_begin"]
    or uint(frag, "group_generation") != generation
    or uint(frag, "group_live") != int(live)
    or uint(item, "phase_generation") != grant.phase_generation
    or uint(item, "ctx_slot") != grant.context.ctx_slot
    or uint(item, "ctx_generation") != grant.context.ctx_generation
    or uint(item, "block") != s["chain"]
    or uint(item, "operand_group") != s["operand_group"]
  ):
    fail(f"foreign R5 {stage} fragment, physical generation or group state")


def _parents(common: list[dict], plan: Plan, specs: list[dict]) -> dict[int, Parent]:
  from hardware.coral_nexus.verification.checkers.cu_multi_check import _tag_key

  tags: dict[int, Parent] = {}
  chains = {chain.binding: chain for chain in plan.chains}
  previous: dict[int, int] = {}
  for tile in common:
    edge = tile["edge"]
    seen = set()
    for item in events(tile, "frontend"):
      stage = item["stage"]
      if stage == "wait_success":
        continue
      # E2 and mode are issue lanes; rv_done uses the native retirement
      # bus, with distinct physical slots for each Context.
      ctx = uint(item, "ctx_slot", 1)
      lane = uint(item, "lane", 4 if stage == "rv_done" else 2)
      if (stage, lane) in seen:
        fail("repeated or foreign R5 frontend lane")
      seen.add((stage, lane))
      if stage == "rv_done":
        key = ctx, uint(item, "ctx_generation"), uint(item, "op_seq")
        parent = plan.parents.get(key)
        if (
          parent is None
          or parent.matrix.step != "drain"
          or parent.retired != edge
          or plan.drain_lanes[key] != lane
          or parent.delivered
        ):
          fail("duplicate or misplaced R5 drain retirement")
        parent.delivered = edge
        continue
      tag = uint(item, "tag")
      key = _tag_key(tag)
      parent = plan.parents.get(key)
      if parent is None or key[0] != ctx or uint(item, "pc") != parent.pc:
        fail("R5 parent differs from retired owner, sequence or PC")
      matrix = parent.matrix
      b = matrix.binding
      if uint(item, "class") != {"seed": 4, "mac": 5, "drain": 6}[matrix.step]:
        fail("wrong R5 matrix instruction class")
      if stage == "e2":
        if (
          parent.tag is not None
          or key[2] <= previous.get(ctx, -1)
          or not uint(item, "armed", 1)
          or uint(item, "operation") != parent.operation
          or uint(item, "operand_group") != 0  # v3 has no static group selector
          or uint(item, "instance_mask") != 1 << b.instance
          or uint(item, "am_bank") != b.bank
        ):
          fail("repeated or unauthorized R5 E2 selector or route")
        previous[ctx] = key[2]
        parent.tag, parent.accepted = tag, edge
        tags[tag] = parent
        chain = chains[b]
        if uint(item, "move_key") != chain.entry["move_key"] or not (
          chain.entry["accepted"] < edge <= parent.retired < chain.entry["published"]
        ):
          fail("R5 E2 outside its own chain transaction")
      elif stage == "mode":
        mode = _family_modes(specs[b.chain]["family"]).get((uint(item, "mtype"), uint(item, "vtype")))
        if (
          parent.tag != tag
          or parent.checked
          or not parent.accepted < edge <= parent.retired
          or not uint(item, "accepted", 1)
          or uint(item, "mt_index") != matrix.mt
          or not mode
          or mode["name"] != matrix.mode
          or (
            matrix.step == "drain" and decode_tss(uint(item, "drain_row")) != (matrix.mt, matrix.drain_row)
          )
        ):
          fail("rejected, stale or incorrect R5 parent mode or drain row")
        parent.checked = edge
      else:
        fail("unknown R5 frontend event")
  if any(not p.checked or (p.matrix.step == "drain" and not p.delivered) for p in plan.parents.values()):
    _missing("missing R5 parent, mode or drain retirement")
  return tags


@dataclass(slots=True)
class _OperandRAM:
  """One physical VME. Group versions survive lease changes; live slices do not."""

  live: list[Slice | None] = field(default_factory=lambda: [None, None])
  generation: list[int] = field(default_factory=lambda: [0, 0])
  baseline: list[int] = field(default_factory=lambda: [0, 0])
  sources: list[list[int]] = field(default_factory=lambda: [[0, 0], [0, 0]])
  pending: tuple[Slice, Load] | None = None

  def beat(self, row: dict, fill: dict | None, plan: Plan) -> Slice | None:
    edge = row["edge"]
    words = events(row, "L")
    if not words and self.pending is not None:
      _missing("missing R5 staged L word")
    if len(words) != uint(row, "l_fire", 1) or bool(words) != bool(self.pending):
      fail("R5 L differs from staged write enable")
    expected = plan.fills.get(edge)
    if expected and expected[0].chain.binding.instance != row["instance"]:
      expected = None
    if fill is None and expected:
      _missing("missing fill on final preload response")
    if fill is not None and (expected is None or self.pending is not None):
      fail("R5 fill without its own final response or during staged write")
    if expected is None and self.pending is None:
      return None
    if expected is not None:
      part, line = expected
      item, stage = fill, "fill"
    else:
      assert self.pending is not None
      part, line = self.pending
      item, stage = words[0], "L"
    assert item is not None
    g = part.proof["operand_group"]
    resident = self.live[g]
    _fragment(item, stage, part, self.generation[g], resident is not None)
    if (
      (resident is not None and resident is not part)
      or part.released
      or uint(item, "side") != line.side
      or uint(item, "row") != line.row
      or uint(item, "move_key") != line.move
      or uint(item, "op_seq") != line.seq
      or row["phase_generation"] != item["phase_generation"]
      or row["logical_slot"] != item["fragment"]["logical_slot"]
    ):
      fail("R5 operand overwrite, replay or foreign VLE identity")
    if expected is not None:
      _words(item, "data", line.words)
      if uint(item, "half_release", 1) != int(line.final):
        fail("MOVE half release is not its last independent reader")
      self.pending = expected
      return None
    index = edge - line.closed - 1
    if (
      uint(item, "word") != index
      or uint(item, "valid_bytes") != min(4, line.width - 4 * index)
      or uint(item, "data") != line.words[index]
    ):
      fail("wrong R5 L word order, bytes or data")
    part.fires += 1
    if (index + 1) * 4 >= line.width:
      line.written = edge
      self.pending = None
    return part

  def sample(
    self, row: dict, index: int, pipe: _Instance, plan: Plan, tags: dict, steps: dict, hits: dict
  ) -> None:
    edge = row["edge"]
    op = {}
    for item in events(row, "operand"):
      stage = item["stage"]
      if stage not in ("fill", "consume", "release", "hold") or stage in op:
        fail("unexpected or repeated R5 operand stage")
      op[stage] = item
    load = self.beat(row, op.pop("fill", None), plan)
    head = pipe.rs[0][0] if len(pipe.rs) >= 4 else None
    if head in steps and all(pipe.rs[j] == (head, j) for j in range(4)):
      part, _, lines = steps[head]
      if not all(0 < line.written < edge for line in lines) and "hold" not in op:
        _missing("missing R5 operand wait before readiness")
    blocks = 0
    consume_tag = None
    for pos, pe in enumerate(events(row, "compute")):
      tag = uint(pe, "tag")
      parent = tags.get(tag)
      if parent is None or parent.matrix.step != "mac":
        fail("R5 PE lacks full MAC tag")
      b = parent.matrix.binding
      chain = pipe.chains.get(b.chain)
      block, strip = uint(pe, "pe_block", 2), uint(pe, "strip", 2)
      if (
        chain is None
        or chain.binding != b
        or chain.ended
        or not chain.parents[0].vmert
        or pipe.draining is chain
        or parent.vmert
        or parent.pushed != parent.children
        or blocks & (1 << block)
        or parent.strips[block] != strip
        or uint(pe, "mt_index") != 4 * b.bank
      ):
        fail("wrong R5 PE instance, AM, strip order or lifetime")
      blocks |= 1 << block
      parent.strips[block] += 1
      parent.pairs += uint(pe, "valid_lanes")
      if block == 0 and strip == 3:
        parent.final_leading_strip = edge
      if tag not in steps:
        continue
      part, step, lines = steps[tag]
      if (
        self.live[part.proof["operand_group"]] is not part
        or not all(0 < line.written < edge for line in lines)
        or (not block and (step != part.consumed or head != tag))
      ):
        fail("R5 PE before its operand rows were ready or after group release")
      if not block and strip == 3:
        consume_tag = tag
      a0, a1, b0, b1 = _operands(lines)
      _pe_words(pe, a0, a1, b0, b1)
      if (
        load
        and load.chain is part.chain
        and load.proof["slice_index"] == part.proof["slice_index"] + 1
        and load.proof["operand_group"] != part.proof["operand_group"]
      ):
        hits[chain.entry["move_key"]].setdefault(
          edge,
          {
            "edge": edge,
            "row_index": index,
            "line": index + 2,
            "L": 0,
            "compute": pos,
            "load_slice": load.proof["slice_index"],
            "mac_slice": part.proof["slice_index"],
          },
        )
    if consume_tag is not None and "consume" not in op:
      _missing("missing R5 operand consumption")
    for stage, item in op.items():
      tag = uint(item, "tag")
      if tag not in steps:
        if stage == "hold" and tag == head and tags[tag].matrix.step == "mac":
          # VRF-only holds are not preload reads. They have no slice assignment.
          _vrf_hold(item, self)
          continue
        fail("operand event without its complete R5 MAC tag")
      part, step, lines = steps[tag]
      parent = tags[tag]
      g = part.proof["operand_group"]
      _fragment(item, stage, part, self.generation[g], self.live[g] is not None)
      if parent.matrix.binding.instance != row["instance"] or not parent.checked < edge or parent.vmert:
        fail("stale or displaced R5 consumer")
      if stage != "release" and (
        tag != head
        or uint(item, "move_key") != part.chain.entry["move_key"]
        or any(pipe.rs[j] != (tag, j) for j in range(4))
      ):
        fail("R5 operand event does not match RS head")
      if stage == "hold":
        resident = self.live[g]
        if (
          parent.strips[0]
          or uint(item, "step") != ((resident.consumed if resident else 0) & 31)
          or uint(item, "injected", 1) != int(all(0 < line.written < edge for line in lines))
        ):
          fail("R5 hold outside prelaunch readiness")
        continue
      if self.live[g] is not part or any(
        uint(item, name) != self.sources[g][i] for i, name in enumerate(_SOURCE)
      ):
        fail("R5 operand group has wrong MOVE sources")
      if stage == "consume":
        if tag != consume_tag or uint(item, "step") != step or step != part.consumed:
          fail("R5 consume differs from final leading PE strip")
        a0, a1, b0, b1 = _operands(lines)
        _words(item, "a", a0 + a1)
        _words(item, "b", b0 + b1)
        for name in ("vrf_a", "vrf_b"):
          data = item[name]
          if (
            not isinstance(data, list)
            or len(data) != 16
            or any(type(w) is not int or not 0 <= w < 1 << 32 for w in data)
          ):
            _missing("malformed VRF diagnostic")
        part.consumed += 1
      elif parent is not part.steps[-1] or part.consumed != len(part.steps):
        fail("R5 operand release before final consumer")
    # P1 samples pre-edge metadata even when a release and the other group's
    # allocation coincide. Never charge first-word allocation to a mere fill.
    if load:
      g = load.proof["operand_group"]
      if self.live[g] is None:
        self.live[g] = load
        self.generation[g] += 1
        load.generation = self.generation[g]
        if load.generation - self.baseline[g] != load.proof["group_generation"]:
          fail("physical group reuse differs from phase-local slice version")
      # txn_q is the latest first-word write per side, not necessarily the
      # MOVE of the row now executing. Concurrent consumers saw its old value.
      word = row["L"][0]
      if word["word"] == 0:
        self.sources[g][word["side"]] = word["move_key"]

  def returned(self, row: dict, steps: dict) -> None:
    edge = row["edge"]
    release = next((e for e in row["operand"] if e["stage"] == "release"), None)
    for e in row["pipeline"]:
      if e["stage"] != "vmert" or e["tag"] not in steps:
        continue
      part, step, _ = steps[e["tag"]]
      if step >= part.consumed or part.steps[step].final_leading_strip >= edge:
        fail("R5 VMERT before effective consumption")
      if step + 1 == len(part.steps):
        if release is None:
          _missing("missing R5 release on last VMERT")
        if release["tag"] != e["tag"] or any(not p.vmert for p in part.steps):
          fail("R5 release did not close all tagged references")
        g = part.proof["operand_group"]
        self.live[g] = None
        self.sources[g][0] = self.sources[g][1] = 0
        part.released = edge
        return
    if release is not None:
      fail("R5 release without corresponding final VMERT")


def _operands(lines: tuple[Load, ...]) -> tuple:
  if len(lines) == 2:
    return lines[0].words, _EMPTY, lines[1].words, _EMPTY
  return lines[0].words, lines[1].words, lines[2].words, lines[3].words


def _vrf_hold(item: dict, ram: _OperandRAM) -> None:
  fragment = item["fragment"]
  if not isinstance(fragment, dict) or fragment.keys() != _FRAGMENT:
    _missing("missing VRF hold fragment")
  if (
    fragment["schema"] != "cn_cu_fragment/v1"
    or any(uint(fragment, k) for k in ("incarnation", "slice_index", "logical_slot", "rows"))
    or uint(fragment, "group_generation") != ram.generation[0]
    or uint(fragment, "group_live") != int(ram.live[0] is not None)
  ):
    fail("VRF hold falsely attributed to a preload slice")


def _slice_rows(rows: list[dict], common: list[dict], plan: Plan, tags: dict, n: int) -> dict:
  from hardware.coral_nexus.verification.checkers.cu_multi_check import _check_bank, _Instance

  pipes = [_Instance() for _ in range(n)]
  stores = [_OperandRAM() for _ in range(n)]
  steps = {plan.parents[key].tag: step for key, step in plan.steps.items()}
  hits: dict[int, dict] = defaultdict(dict)
  opens = defaultdict(list)
  releases: dict = {}
  for chain in plan.chains:
    opens[chain.entry["accepted"] + 1].append(chain)
    grant = chain.binding.grant
    releases[grant] = max(releases.get(grant, 0), chain.entry["published"])
  starts = defaultdict(list)
  for action, grant in plan.grants:
    starts[action["accepted"] + 1].append((action, grant))
  leases: dict = {}
  active = 0
  for i, tile in enumerate(common):
    edge = tile["edge"]
    for action, grant in starts.get(edge, ()):
      bit = 1 << grant.context.ctx_slot
      if active & bit:
        fail("overlapping R5 grants for one owner")
      active |= bit
      for slot, p in enumerate(grant.instances):
        if p in leases:
          fail("overlapping phase grants on one VME")
        leases[p] = owner_key(action["owner"]), grant, slot
        stores[p].baseline[:] = stores[p].generation
    for chain in opens.get(edge, ()):
      b = chain.binding
      if b.instance not in leases or leases[b.instance][1] != b.grant:
        fail("R5 chain without its own phase lease")
      routes = pipes[b.instance].chains
      old = next((c for c in routes.values() if c.binding.bank == b.bank), None)
      if old is not None:
        if not old.ended or plan.waits[old.entry["move_key"]] >= chain.entry["accepted"]:
          fail("R5 AM reused before earlier WAIT")
        del routes[old.binding.chain]
      routes[b.chain] = chain
    busy = uint(tile, "busy_mask", n)
    release = commits = flags = 0
    for index in range(i * n, (i + 1) * n):
      row = rows[index]
      p = row["instance"]
      pipe, ram = pipes[p], stores[p]
      pipeline, words = events(row, "pipeline"), events(row, "D")
      if (
        uint(row, "conflict", 1)
        or not isinstance(row["chains"], list)
        or len(row["chains"]) != 2
        or len(words) != (uint(row, "d_valid", 1) & uint(row, "d_ready", 1))
      ):
        fail("conflicting R5 bank or drain handshake")
      if p not in leases:
        if (
          any(row[k] is not None for k in ("owner", "phase_generation", "logical_slot"))
          or any(x is not None for x in row["chains"])
          or busy & (1 << p)
          or uint(row, "bank_live")
          or pipeline
          or row["d_valid"]
          or uint(row, "l_fire", 1)
          or any(events(row, k) for k in ("compute", "L", "operand"))
        ):
          fail("ungranted R5 instance claims work or routing")
        continue
      owner, grant, slot = leases[p]
      closing = releases[grant] == edge
      if (
        owner_key(row["owner"]) != owner
        or uint(row, "logical_slot") != slot
        or uint(row, "phase_generation") != grant.phase_generation
      ):
        fail("R5 instance differs from phase_open grant")
      present = live = 0
      for chain in pipe.chains.values():
        bank = 1 << chain.binding.bank
        present |= bank
        if chain.parents[0].popped and edge <= chain.entry["published"]:
          live |= bank
        _check_bank(row, chain, closing, busy)
        if chain.ended == edge:
          if (
            pipe.draining is not chain
            or not pipe.closed()
            or any(sent != 4 for sent in pipe.sent[: len(chain.drain_words)])
          ):
            fail("END before all R5 drain responses")
          pipe.sent = [0] * 16
          pipe.draining = None
      if uint(row, "bank_live") != live or any(
        x is not None and not present & (1 << j) for j, x in enumerate(row["chains"])
      ):
        fail("unowned R5 AM bank or wrong seed lifetime")
      if (pipeline or row["d_valid"] or row["compute"] or not pipe.closed()) and not busy & (1 << p):
        fail("R5 matrix work on idle instance")
      ram.sample(row, index, pipe, plan, tags, steps, hits)
      if row["d_valid"] and pipe.draining is None:
        fail("R5 D before first drain request")
      if words:
        assert pipe.draining is not None
        pipe.word(edge, words[0], pipe.draining)
      if pipeline or pipe.holding:
        for e in pipeline:
          parent = tags.get(uint(e, "tag"))
          if parent is None or edge < parent.checked or edge > parent.retired:
            fail("R5 pipeline outside full parent lifetime")
        committed, flag = pipe.check(edge, pipeline, tags)
        commits |= committed << p
        flags |= flag << (4 * p)
      ram.returned(row, steps)
      if closing:
        if not pipe.closed() or pipe.draining or any(ram.live) or ram.pending:
          _missing("R5 phase closed with incomplete operand or drain stream")
        release |= 1 << grant.context.ctx_slot
        del leases[p]
        pipe.chains.clear()
    if active != uint(tile, "active_mask") or release != uint(tile, "release_mask"):
      fail("R5 grant lifetime does not end at final chain publication")
    if commits != uint(tile, "commit_mask") or flags != uint(tile, "flag_mask"):
      fail("R5 VMERT or flag mask differs from physical returns")
    active &= ~release
  if leases or any(not c.ended for c in plan.chains):
    _missing("unclosed R5 grant or missing END")
  for parent in tags.values():
    if not parent.delivered or parent.popped != parent.children:
      _missing("missing R5 parent response")
    if parent.matrix.step == "drain":
      if parent.written != parent.children:
        _missing("missing R5 vector drain writeback")
    elif not 0 < parent.vmert <= parent.delivered <= parent.retired:
      fail("R5 VMERT did not reach its own retirement")
  return hits


def check_r5_slices(
  rows: list[dict],
  common: list[dict],
  facts: dict,
  program: CuProgram,
  progress: dict,
  inputs: dict[str, bytes],
  retired: list[tuple[int, NativeRetirement]],
) -> dict:
  """Grade authenticated multi-instance R5 inputs after _window, _check_services and _pe_masks."""
  try:
    plan = prepare_slices(common, facts, program, progress, inputs, retired)
    specs = program.image.view["binding_manifest"]["kernels"][0]["setup_policy"]["chains"]
    tags = _parents(common, plan, specs)
    hits = _slice_rows(rows, common, plan, tags, program.target["capabilities"]["physical_instance_count"])
    chains = []
    for chain in plan.chains:
      b = chain.binding
      if specs[b.chain]["source"] != "preload":
        continue
      key = chain.entry["move_key"]
      parts = sorted(plan.slices[key], key=lambda p: p.proof["slice_index"])
      if any(not p.released or p.consumed != len(p.steps) for p in parts):
        _missing("incomplete R5 operand consumption or group release")
      slices = []
      for part in parts:
        s = part.proof
        slices.append(
          {
            "slice_index": s["slice_index"],
            "operand_group": s["operand_group"],
            "group_generation": part.generation,
            "logical_generation": s["group_generation"],
            "k_begin": s["k_begin"],
            "k_end": s["k_end"],
            "l_fires": part.fires,
            "first_fill": min(line.closed for line in part.loads.values()),
            "last_word": max(line.written for line in part.loads.values()),
            "consume": [p.final_leading_strip for p in part.steps],
            "vmert": [p.vmert for p in part.steps],
            "tags": [p.tag for p in part.steps],
            "release": part.released,
          }
        )
      chains.append(
        {
          "ctx_slot": b.grant.context.ctx_slot,
          "ctx_generation": b.grant.context.ctx_generation,
          "logical_chain": b.chain,
          "incarnation": b.incarnation,
          "logical_slot": b.logical_slot,
          "instance": b.instance,
          "phase_generation": b.grant.phase_generation,
          "am_bank": b.bank,
          "move_key": key,
          "slices": slices,
          "mac_steps": sum(len(p.steps) for p in parts),
          "m_valid_lanes": sum(p.pairs for p in chain.parents),
          "l_fires": sum(p.fires for p in parts),
          "seed": chain.parents[0].vmert,
          "drain_rows": len(chain.drain_words),
          "common_edges": list(hits[key]),
          "indexes": list(hits[key].values()),
        }
      )
    if not chains:
      _missing("no R5 preload chains")
    return {"schema": "cn_cu_slices/v1", "run": rows[0]["run"], "chains": chains}
  except (KeyError, IndexError, TypeError, AttributeError) as exc:
    raise CaptureError("INCOMPLETE", f"missing R5 slice evidence: {exc}") from exc


def require_slice_overlap(report: dict) -> None:
  """Additional acceptance gate for runs explicitly targeting cross-slice overlap."""
  if report.get("schema") != "cn_cu_slices/v1" or not report.get("chains"):
    _missing("missing R5 slice report")
  for chain in events(report, "chains"):
    if not uint(chain, "l_fires") or len(events(chain, "slices")) < 2:
      fail("R5 overlap requires nonzero L and multiple slices on every target chain")
    indexes = events(chain, "indexes")
    if not indexes or chain.get("common_edges") != [uint(i, "edge") for i in indexes]:
      fail("no adjacent-slice L/M common edge on target chain")
    previous = 0
    for item in indexes:
      edge = uint(item, "edge")
      if (
        edge <= previous
        or uint(item, "line") != uint(item, "row_index") + 2
        or uint(item, "load_slice") != uint(item, "mac_slice") + 1
        or item["load_slice"] >= len(chain["slices"])
      ):
        fail("invalid or unordered adjacent-slice L/M witness")
      previous = edge


def v4_validate_preload_provenance(
  policy: dict,
  *,
  chain: int,
  side: str,
  producer_kind: str,
  source_lock_id: int,
  move_txn: int,
  observed_inbound_txns: set[int] | frozenset[int] | None = None,
) -> None:
  """Validate one V4 preload event's (producer_kind, source_lock_id, move_txn) against policy.

  Note: MFE `txn_id` is 0-indexed (the first accepted inbound MOVE on a Tile gets `txn_id = 0`),
  so `move_txn == 0` is legal for `external_move` and cross-checked against `observed_inbound_txns`
  when supplied. `local_frame` strictly requires `move_txn == 0`.
  """
  from hardware.coral_nexus.verification.checkers.cu_slice_program import v4_chain_source_lock_bindings

  bindings = v4_chain_source_lock_bindings(policy)
  expected = bindings.get((chain, side))
  if expected is None:
    fail(f"V4 preload provenance for non-preload chain {chain} side {side}")
  exp_kind, exp_lock = expected
  if producer_kind != exp_kind or source_lock_id != exp_lock:
    fail(
      f"V4 chain {chain} side {side}: expected ({exp_kind}, lock {exp_lock}), "
      f"got ({producer_kind}, lock {source_lock_id})"
    )
  if type(move_txn) is not int or not 0 <= move_txn < (1 << 32):
    fail(f"V4 lock {source_lock_id} invalid uint32 move_txn {move_txn!r}")
  if producer_kind == "local_frame" and move_txn != 0:
    fail(f"V4 local_frame lock {source_lock_id} forged non-zero move_txn {move_txn:#x}")
  if (
    producer_kind == "external_move"
    and observed_inbound_txns is not None
    and move_txn not in observed_inbound_txns
  ):
    fail(f"V4 external_move lock {source_lock_id} move_txn {move_txn:#x} absent from inbound moves")


def v4_validate_operand_group(policy: dict, *, chain: int, slice_index: int, operand_group: int) -> int:
  """Validate V4 rotating operand_group == (first_group + slice_index) mod 2 for a preload chain."""
  chains = policy.get("chains")
  if not isinstance(chains, list) or not 0 <= chain < len(chains):
    fail(f"V4 operand_group check: chain {chain} out of range")
  spec = chains[chain]
  if spec.get("source") != "preload":
    fail(f"V4 operand_group check: chain {chain} is not preload")
  fg = spec.get("first_group")
  if type(fg) is not int or fg not in (0, 1):
    fail(f"V4 operand_group check: chain {chain} invalid first_group {fg!r}")
  if type(slice_index) is not int or slice_index < 0:
    fail(f"V4 operand_group check: invalid slice_index {slice_index!r}")
  if type(operand_group) is not int or operand_group not in (0, 1):
    fail(f"V4 operand_group check: invalid operand_group {operand_group!r}")
  expected = (fg + slice_index) & 1
  if operand_group != expected:
    fail(
      f"V4 chain {chain} slice {slice_index}: operand_group {operand_group} != "
      f"(first_group={fg} + slice_index) mod 2 == {expected}"
    )
  return expected


def v4_check_cross_chain_group_overlap(
  policy: dict,
  edge_rows: Iterable[dict],
  *,
  require_triple: bool = False,
  require_cross_chain_lm: bool = False,
) -> dict:
  """Stream-verify V4 independent first_group rotation & same-edge cross-chain L/M/D overlap.

  Checks strictly per-edge (never stitching L∩M at edge t with M∩D at edge t+1):
  - Every preload L/operand fragment satisfies operand_group == (first_group + slice_index) mod 2.
  - Tracks per-(instance, operand_group) monotonic group_generation and early C2 preload
    (L fires for a chain strictly before its chain_open edge, without allocating a 3rd AM bank).
  - Detects same-edge cross-chain L/M overlap (distinct chains & distinct operand groups) and
    same-edge triple L(C2) ∩ M(C1) ∩ D(C0) overlap (three distinct chains on the same instance).
  - Rejects stitched adjacent edges (L∩M at t, M∩D at t+1, zero single-edge L∩M∩D) when
    require_triple=True (P1-03 / AT-05a counterexample `adjacent_edges_LM_then_MD_stitched`).
  """
  chains = policy.get("chains", [])
  chain_open_edge: dict[tuple[int, int], int] = {}
  first_l_edge: dict[tuple[int, int], int] = {}
  max_group_gen: dict[tuple[int, int], int] = {}
  observed_groups_by_chain: dict[int, set[int]] = {}
  same_chain_lm_edges: list[int] = []
  cross_chain_lm_edges: list[int] = []
  triple_lmd_edges: list[int] = []
  lm_only_edges: set[int] = set()
  md_only_edges: set[int] = set()
  # Map parent MAC tag -> (chain, slice_index, operand_group) observed on operand/compute records.
  tag_meta: dict[int, tuple[int, int, int]] = {}

  for row in edge_rows:
    edge = uint(row, "edge")
    inst = uint(row, "instance", 4)
    for ent in (*(row.get("entries") or ()), *(row.get("transport") or ())):
      if ent.get("stage") == "chain_open":
        ch = uint(ent, "logical_chain")
        chain_open_edge.setdefault((inst, ch), edge)
    l_entries: list[tuple[int, int, int]] = []
    for item in row.get("L", ()) or ():
      ch = uint(item, "block")
      grp = uint(item, "operand_group", 1)
      frag = item.get("fragment")
      if isinstance(frag, dict):
        sidx = uint(frag, "slice_index")
        ggen = uint(frag, "group_generation")
        v4_validate_operand_group(policy, chain=ch, slice_index=sidx, operand_group=grp)
        prev_gg = max_group_gen.get((inst, grp), 0)
        if ggen < prev_gg:
          fail(f"edge {edge} inst {inst} group {grp}: group_generation regressed {ggen} < {prev_gg}")
        max_group_gen[(inst, grp)] = ggen
      else:
        sidx = 0
        if 0 <= ch < len(chains) and chains[ch].get("source") == "preload":
          v4_validate_operand_group(policy, chain=ch, slice_index=sidx, operand_group=grp)
      first_l_edge.setdefault((inst, ch), edge)
      observed_groups_by_chain.setdefault(ch, set()).add(grp)
      l_entries.append((ch, sidx, grp))

    for op in row.get("operand", ()) or ():
      stage = op.get("stage")
      if stage not in ("consume", "release"):
        continue
      ch = uint(op, "block")
      grp = uint(op, "operand_group", 1)
      frag = op.get("fragment")
      if isinstance(frag, dict) and 0 <= ch < len(chains) and chains[ch].get("source") == "preload":
        sidx = uint(frag, "slice_index")
        v4_validate_operand_group(policy, chain=ch, slice_index=sidx, operand_group=grp)
        tag = op.get("tag")
        if type(tag) is int:
          tag_meta[tag] = (ch, sidx, grp)

    m_entries: list[tuple[int, int, int]] = []
    for comp in row.get("compute", ()) or ():
      if uint(comp, "valid_lanes") == 0:
        continue
      if "block" in comp and "operand_group" in comp:
        ch = uint(comp, "block")
        grp = uint(comp, "operand_group", 1)
        sidx = uint(comp, "slice_index") if "slice_index" in comp else 0
        if 0 <= ch < len(chains) and chains[ch].get("source") == "preload":
          v4_validate_operand_group(policy, chain=ch, slice_index=sidx, operand_group=grp)
        m_entries.append((ch, sidx, grp))
      else:
        tag = comp.get("tag")
        if type(tag) is int and tag in tag_meta:
          m_entries.append(tag_meta[tag])

    d_chains: set[int] = set()
    for dr in row.get("D", ()) or ():
      if "logical_chain" in dr and dr["logical_chain"] is not None:
        d_chains.add(uint(dr, "logical_chain"))
      elif "block" in dr and dr["block"] is not None:
        d_chains.add(uint(dr, "block"))

    has_cross_lm = False
    has_same_lm = False
    has_triple = False
    has_md = False
    for l_ch, l_sl, l_g in l_entries:
      for m_ch, m_sl, m_g in m_entries:
        if l_ch == m_ch and l_sl == m_sl + 1 and l_g != m_g:
          has_same_lm = True
        if l_ch != m_ch and l_g != m_g:
          has_cross_lm = True
          if any(d_ch != m_ch and d_ch != l_ch for d_ch in d_chains):
            has_triple = True
    for m_ch, _m_sl, _m_g in m_entries:
      if any(d_ch != m_ch for d_ch in d_chains):
        has_md = True

    if has_same_lm:
      same_chain_lm_edges.append(edge)
    if has_cross_lm:
      cross_chain_lm_edges.append(edge)
    if has_triple:
      triple_lmd_edges.append(edge)
    else:
      if has_cross_lm:
        lm_only_edges.add(edge)
      if has_md:
        md_only_edges.add(edge)

  early_preload_chains = sorted(
    ch
    for (inst, ch), l_edge in first_l_edge.items()
    if (inst, ch) in chain_open_edge and l_edge < chain_open_edge[(inst, ch)]
  )
  stitched_adjacent_pairs = sorted((e, e + 1) for e in lm_only_edges if (e + 1) in md_only_edges) + sorted(
    (e - 1, e) for e in lm_only_edges if (e - 1) in md_only_edges
  )

  if require_cross_chain_lm and not cross_chain_lm_edges:
    fail("missing same-edge cross-chain L/M overlap with distinct operand groups")
  if require_triple and not triple_lmd_edges:
    if stitched_adjacent_pairs:
      fail(
        f"adjacent_edges_LM_then_MD_stitched rejected: pairs={stitched_adjacent_pairs[:4]} "
        "without any true single-edge L(C2) ∩ M(C1) ∩ D(C0)"
      )
    fail("missing true single-edge L(C2) ∩ M(C1) ∩ D(C0) triple overlap")

  return {
    "observed_groups_by_chain": {ch: sorted(gs) for ch, gs in sorted(observed_groups_by_chain.items())},
    "max_group_generation": {f"inst{i}_g{g}": v for (i, g), v in sorted(max_group_gen.items())},
    "early_preload_chains": early_preload_chains,
    "same_chain_lm_edges": same_chain_lm_edges,
    "cross_chain_lm_edges": cross_chain_lm_edges,
    "triple_lmd_edges": triple_lmd_edges,
    "stitched_adjacent_pairs": stitched_adjacent_pairs,
  }


# ---------------------------------------------------------------------------
# V4-22: O(1)-memory full-pool (N=1..4) 3-block pipeline diagnostic checker
# ---------------------------------------------------------------------------

_V4_FRAME_CPU_BASE = 0x10000
_V4_CHAIN_END_MASK = 0xFFF07FFF
_V4_CHAIN_END_MATCH = 0x7D905073
_V4_STALL_NAMES: tuple[str, ...] = (
  "no_parent",
  "missing_row",
  "am_seed",
  "issue",
  "rs_rob",
  "return",
  "vrf_lsu",
  "bank",
  "mfe",
  "credit",
)


def _v4_hex_int(val: Any, field_name: str) -> int:
  if type(val) is int:
    if val < 0:
      fail(f"{field_name}: negative integer {val}")
    return val
  if isinstance(val, str) and val.startswith("0x"):
    try:
      return int(val, 16)
    except ValueError as exc:
      fail(f"{field_name}: invalid hex {val!r} ({exc})")
  fail(f"{field_name}: expected uint or 0x hex string, got {val!r}")


def _v4_owner_pair(obj: Any, field_name: str) -> tuple[int, int]:
  if not isinstance(obj, Mapping):
    fail(f"{field_name}: missing owner mapping")
  ctx = uint(dict(obj), "ctx_slot", 1)
  gen_raw = obj.get("ctx_generation")
  gen = _v4_hex_int(gen_raw, f"{field_name}.ctx_generation")
  return ctx, gen


def _v4_resolve_owner(
  ctx: int,
  raw_gen: int,
  known_owners: set[tuple[int, int]],
  owners_lo16: Mapping[tuple[int, int], tuple[int, int]],
  owners_lo32: Mapping[tuple[int, int], tuple[int, int]],
  where: str,
) -> tuple[int, int]:
  if (ctx, raw_gen) in known_owners:
    return (ctx, raw_gen)
  if raw_gen < (1 << 16) and (ctx, raw_gen) in owners_lo16:
    return owners_lo16[(ctx, raw_gen)]
  if raw_gen < (1 << 32) and (ctx, raw_gen) in owners_lo32:
    return owners_lo32[(ctx, raw_gen)]
  fail(f"{where}: unowned or stale owner (ctx={ctx}, gen={raw_gen:#x})")


def _v4_build_policy_chain_meta(policy: Mapping[str, Any]) -> dict[str, Any]:
  """Extract per-chain slot/bank/block_pos/first_group/event/source-lock metadata from v4 policy."""
  from pipeline_validator.package.cu_policy_contract import project_v4_source_locks

  actions = list(policy["actions"])
  chains = list(policy["chains"])
  chain_actions = [a for a in actions if a["kind"] == "chain"]
  if len(chain_actions) != len(chains):
    fail("policy chain actions count differs from chains[]")
  slot_counters: dict[int, int] = defaultdict(int)
  chain_meta: dict[int, dict[str, Any]] = {}
  event_to_chain: dict[int, int] = {}
  for c_idx, (ca, ch) in enumerate(zip(chain_actions, chains, strict=True)):
    lslot = int(ca["logical_slot"])
    bank = int(ca["bank"])
    ev = int(ca["event"])
    bpos = slot_counters[lslot]
    slot_counters[lslot] += 1
    chain_meta[c_idx] = {
      "chain": c_idx,
      "logical_slot": lslot,
      "block_pos": bpos,
      "bank": bank,
      "event": ev,
      "first_group": int(ch.get("first_group", 0)),
      "source": str(ch["source"]),
      "k": int(ch["k"]),
      "slice_k": int(ch.get("slice_k", ch["k"])),
    }
    event_to_chain[ev] = c_idx
  locks = project_v4_source_locks(dict(policy))
  lock_spans = {
    lid: (int(lk["frame_offset"]), int(lk["frame_offset"]) + int(lk["byte_length"]))
    for lid, lk in enumerate(locks)
  }
  # Map output L2 offsets to producing chain index from outputs[] + values[] DAG.
  values = list(policy.get("values", ()))
  l2_out_to_chain: list[tuple[int, int, int]] = []
  for seg in policy.get("outputs", ()):
    lo = int(seg["l2_offset"])
    hi = lo + int(seg["byte_length"])
    vid = int(seg["value_id"])
    seen_v: set[int] = set()
    stk = [vid]
    prod_chains: set[int] = set()
    while stk:
      cur = stk.pop()
      if cur in seen_v or not 0 <= cur < len(values):
        continue
      seen_v.add(cur)
      node = values[cur]
      if node.get("op") == "chain_acc":
        prod_chains.add(int(node["chain"]))
      for child in node.get("in", ()):
        stk.append(int(child))
    if len(prod_chains) == 1:
      l2_out_to_chain.append((lo, hi, next(iter(prod_chains))))
  return {
    "chains": chain_meta,
    "event_to_chain": event_to_chain,
    "lock_spans": lock_spans,
    "l2_out_to_chain": l2_out_to_chain,
    "task_pairs": int(policy["task_pairs"]),
  }


def _v4_spans_overlap(a_lo: int, a_hi: int, b_lo: int, b_hi: int) -> bool:
  return a_lo < b_hi and b_lo < a_hi


def _v4_compute_shared_grant_intervals(
  grants: list[dict[str, Any]], instances: int
) -> list[tuple[int, int]]:
  """Compute exact DUT edge intervals [lo, hi] where active phase grants span all N instances.

  Each grant is active on (t_open, t_rel], i.e. integer edges [t_open + 1, t_rel].
  Raises CaptureError('FAIL') if two concurrently active grants overlap on any physical instance.
  """
  if not grants:
    return []
  full_mask = (1 << instances) - 1
  pts: set[int] = set()
  for g in grants:
    lo = int(g["t_open"]) + 1
    hi = int(g["t_rel"])
    if lo <= hi:
      pts.add(lo)
      pts.add(hi + 1)
  ordered = sorted(pts)
  shared: list[tuple[int, int]] = []
  for a, b in pairwise(ordered):
    seg_lo, seg_hi = a, b - 1
    if seg_lo > seg_hi:
      continue
    union_mask = 0
    for g in grants:
      if int(g["t_open"]) + 1 <= seg_lo and seg_hi <= int(g["t_rel"]):
        m = int(g["grant_mask"])
        if union_mask & m:
          fail(
            f"overlapping physical instance grant mask {union_mask:#x} & {m:#x} "
            f"on edges [{seg_lo}, {seg_hi}]"
          )
        union_mask |= m
    if union_mask == full_mask:
      if shared and shared[-1][1] + 1 == seg_lo:
        shared[-1] = (shared[-1][0], seg_hi)
      else:
        shared.append((seg_lo, seg_hi))
  return shared


def _v4_find_grant_for_inst(grants: list[dict[str, Any]], edge: int, inst: int) -> dict[str, Any] | None:
  bit = 1 << inst
  for g in grants:
    if int(g["t_open"]) < edge <= int(g["t_rel"]) and (int(g["grant_mask"]) & bit):
      return g
  return None


def _v4_edge_in_intervals(intervals: list[tuple[int, int]], edge: int) -> bool:
  return any(lo <= edge <= hi for lo, hi in intervals)


def v4_diagnose_full_pool_streams(
  *,
  instances: int,
  policies_by_slot: Mapping[str, Mapping[str, Any]],
  slot_by_owner: Mapping[tuple[int, int], str],
  edges_rows: Iterable[dict[str, Any]],
  stall_rows: Iterable[dict[str, Any]],
  w4_rows: Iterable[dict[str, Any]],
  mfe_rows: Iterable[dict[str, Any]],
  w1_rows: Iterable[dict[str, Any]],
  uce_rows: Iterable[dict[str, Any]],
  expected_run: str | None = None,
  tile_id: int = 0,
  output_ready_by_owner: Mapping[tuple[int, int], int] | None = None,
  pool_layout: str | None = None,
) -> dict[str, Any]:
  """O(1)-memory streaming full-pool diagnostic across N=1..4 for V4-22 (AT-02b, AT-05, AT-05a, P1-05).

  Separately verifies all 5 diagnostic dimensions:
    1. level1_input_double_buffer (AT-05a L1 + L1 half-reuse WAR integrity)
    2. bidirectional_mfe (AT-05 inbound & outbound frame_read overlap + Y_VISIBLE + Y reuse)
    3. per_instance_md (AT-02b per-instance M(C1) ∩ D(C0) + AM0 preemption guard)
    4. per_instance_triple_lmd (AT-05a L2 / LMD/i inside shared full-pool grant window)
    5. end_scope (P1-05 END timing vs related stores & disjoint/peer MFE)

  Integrity/forgery violations raise CaptureError("FAIL"). Honest capability gaps return
  capability_verdict == "FAIL" with exact measured edge sets and stall/gap attribution for V4-24.
  """
  if instances not in (1, 2, 3, 4):
    fail(f"unsupported physical instance count {instances}")
  if not slot_by_owner:
    fail("slot_by_owner must be non-empty")

  known_owners = set(slot_by_owner.keys())
  owners_lo16: dict[tuple[int, int], tuple[int, int]] = {}
  owners_lo32: dict[tuple[int, int], tuple[int, int]] = {}
  for ctx, gen in known_owners:
    owners_lo16.setdefault((ctx, gen & 0xFFFF), (ctx, gen))
    owners_lo32.setdefault((ctx, gen & 0xFFFFFFFF), (ctx, gen))

  meta_by_slot = {s: _v4_build_policy_chain_meta(pol) for s, pol in policies_by_slot.items()}
  locked_run: str | None = expected_run

  def _check_run(row: Mapping[str, Any], stream_name: str) -> None:
    nonlocal locked_run
    r = row.get("run")
    if type(r) is not str or not r:
      fail(f"{stream_name}: missing run digest")
    if locked_run is None:
      locked_run = r
    elif r != locked_run:
      fail(f"separate_runs_stitched_into_full_pool: {stream_name} run {r!r} != expected {locked_run!r}")

  # ---- 1. Stream w1_budget: authoritative (t_open, t_rel] grant intervals & release masks ----
  open_grants: dict[tuple[int, int], dict[str, Any]] = {}
  closed_grants: list[dict[str, Any]] = []
  for row in w1_rows:
    _check_run(row, "w1_budget")
    ev_kind = str(row.get("event_kind", ""))
    if ev_kind not in ("tile_phase_open", "tile_phase_release"):
      continue
    edge = uint(row, "edge")
    ctx, raw_gen = _v4_owner_pair(row.get("owner"), f"w1_budget.{ev_kind}")
    own = _v4_resolve_owner(ctx, raw_gen, known_owners, owners_lo16, owners_lo32, f"w1_budget.{ev_kind}")
    if ev_kind == "tile_phase_open":
      if own in open_grants:
        fail(f"w1_budget: overlapping tile_phase_open for owner {own} at edge {edge}")
      tkey = _v4_hex_int(row.get("ticket_key", "0x0"), "w1_budget.ticket_key")
      open_grants[own] = {
        "owner": own,
        "t_open": edge,
        "t_rel": None,
        "grant_mask": 0,
        "phase_generation": tkey,
        "open_mask_probe": _v4_hex_int(row.get("phase_grant_mask", "0x0"), "w1_budget.phase_grant_mask"),
      }
    else:
      g = open_grants.pop(own, None)
      if g is None:
        fail(f"w1_budget: tile_phase_release without open grant for owner {own} at edge {edge}")
      rel_mask = _v4_hex_int(row.get("phase_grant_mask", "0x0"), "w1_budget.phase_grant_mask")
      if rel_mask == 0 or (rel_mask & ~((1 << instances) - 1)) != 0:
        fail(f"w1_budget: invalid tile_phase_release phase_grant_mask {rel_mask:#x} at edge {edge}")
      if edge <= int(g["t_open"]):
        fail(f"w1_budget: non-positive grant window ({g['t_open']}, {edge}] for owner {own}")
      g["t_rel"] = edge
      g["grant_mask"] = rel_mask
      closed_grants.append(g)
  if open_grants:
    fail(f"w1_budget: unclosed phase grant(s) at EOF for owners {sorted(open_grants)}")

  # ---- 2. Stream mfe_w6: bounded per-MOVE submit/close/ack/wait ledger ----
  in_moves: dict[tuple[tuple[int, int], int], dict[str, Any]] = {}
  out_moves: dict[tuple[tuple[int, int], int], dict[str, Any]] = {}
  alloc_packed: dict[tuple[tuple[int, int], int], int] = {}
  wait_by_packed: dict[tuple[tuple[int, int], int], int] = {}
  wait_by_event: dict[tuple[tuple[int, int], int], list[int]] = defaultdict(list)
  for row in mfe_rows:
    _check_run(row, "mfe_w6")
    ev_kind = str(row.get("event_kind", ""))
    edge = uint(row, "edge")
    ctx, raw_gen = _v4_owner_pair(row.get("owner"), f"mfe_w6.{ev_kind}")
    own = _v4_resolve_owner(ctx, raw_gen, known_owners, owners_lo16, owners_lo32, f"mfe_w6.{ev_kind}")
    direction = str(row.get("direction", ""))
    txn_id = _v4_hex_int(row.get("txn_id", "0x0"), "mfe_w6.txn_id")
    if ev_kind == "submit" and direction == "inbound":
      in_moves[(own, txn_id)] = {
        "owner": own,
        "txn_id": txn_id,
        "submit_edge": edge,
        "frame_offset": int(row["frame_offset"]),
        "l2_offset": int(row["l2_offset"]),
        "byte_length": int(row["byte_length"]),
        "terminal_id": _v4_hex_int(row["terminal_id"], "mfe_w6.terminal_id"),
        "local_close": None,
        "first_frame_write": None,
      }
    elif ev_kind == "submit" and direction == "outbound":
      out_moves[(own, txn_id)] = {
        "owner": own,
        "txn_id": txn_id,
        "submit_edge": edge,
        "frame_offset": int(row["frame_offset"]),
        "l2_offset": int(row["l2_offset"]),
        "byte_length": int(row["byte_length"]),
        "terminal_id": _v4_hex_int(row["terminal_id"], "mfe_w6.terminal_id"),
        "local_close": None,
        "remote_write_ack": None,
        "wait_release": None,
        "first_frame_read": None,
        "last_visible_store": None,
        "first_reuse_store": None,
      }
    elif ev_kind == "local_close":
      target_map = in_moves if direction == "inbound" else out_moves
      mv = target_map.get((own, txn_id))
      if mv is not None:
        mv["local_close"] = edge if mv["local_close"] is None else max(int(mv["local_close"]), edge)
    elif ev_kind == "remote_write_ack" and direction == "outbound" and int(row.get("remote_ack", 0)) == 1:
      mv = out_moves.get((own, txn_id))
      if mv is not None:
        mv["remote_write_ack"] = (
          edge if mv["remote_write_ack"] is None else max(int(mv["remote_write_ack"]), edge)
        )
    elif ev_kind == "terminal_alloc":
      tid_alloc = _v4_hex_int(row["terminal_id"], "mfe_w6.terminal_id")
      alloc_packed[(own, txn_id)] = tid_alloc
    elif (
      ev_kind == "wait_release" and int(row.get("w6_state", 0)) == 1 and row.get("wait_event") is not None
    ):
      wev = _v4_hex_int(row["wait_event"], "mfe_w6.wait_event")
      if (own, wev) not in wait_by_packed or edge < wait_by_packed[(own, wev)]:
        wait_by_packed[(own, wev)] = edge
      ev_slot = (wev >> 32) & 0xFFFFFFFF
      wait_by_event[(own, ev_slot)].append(edge)

  for mv in out_moves.values():
    alloc_key = alloc_packed.get((mv["owner"], int(mv["txn_id"])), int(mv["terminal_id"]))
    wrel = wait_by_packed.get((mv["owner"], alloc_key))
    if wrel is None:
      wrel = wait_by_packed.get((mv["owner"], int(mv["terminal_id"])))
    mv["wait_release"] = wrel

  # ---- 3. Stream uce_issue: END retire edges per (owner, chain) ----
  end_retire_edge: dict[tuple[tuple[int, int], int], int] = {}
  for row in uce_rows:
    _check_run(row, "uce_issue")
    if row.get("stage") != "retire":
      continue
    insn_raw = row.get("insn_word")
    if insn_raw is None:
      continue
    insn = _v4_hex_int(insn_raw, "uce_issue.insn_word")
    if (insn & _V4_CHAIN_END_MASK) == _V4_CHAIN_END_MATCH:
      ch_id = (insn >> 15) & 0x1F
      ctx, raw_gen = _v4_owner_pair(row.get("owner"), "uce_issue.retire")
      own = _v4_resolve_owner(ctx, raw_gen, known_owners, owners_lo16, owners_lo32, "uce_issue.retire")
      end_retire_edge.setdefault((own, ch_id), uint(row, "edge"))

  # ---- 4. Stream w4_payload: preload vec_rsp spans, last_reader_close & Y store visibility/reuse ----
  # Bounded by <= 10 chains * 2 sides * 32 rows = <= 640 preload reads per owner.
  vec_read_spans_by_edge: dict[tuple[int, tuple[int, int]], list[tuple[int, int, int, int]]] = defaultdict(
    list
  )
  lock_last_reader_close: dict[tuple[tuple[int, int], int, int], int] = {}
  last_store_edge_by_owner_span: dict[tuple[tuple[int, int], int, int], int] = {}
  pending_vec_wr: dict[tuple[tuple[int, int], int], tuple[int, int]] = {}
  out_moves_by_owner: dict[tuple[int, int], list[dict[str, Any]]] = defaultdict(list)
  for mv in out_moves.values():
    out_moves_by_owner[mv["owner"]].append(mv)
  for mvs in out_moves_by_owner.values():
    mvs.sort(key=lambda m: int(m["submit_edge"]))

  for row in w4_rows:
    _check_run(row, "w4_payload")
    pkind = str(row.get("path_kind", ""))
    edge = uint(row, "edge")
    ctx, raw_gen = _v4_owner_pair(row.get("owner"), f"w4_payload.{pkind}")
    own = _v4_resolve_owner(ctx, raw_gen, known_owners, owners_lo16, owners_lo32, f"w4_payload.{pkind}")
    if pkind == "vec_req":
      ben = _v4_hex_int(row.get("byte_enable", "0x0"), "w4_payload.byte_enable")
      if ben != 0:
        req_id = _v4_hex_int(row.get("req_id", "0x0"), "w4_payload.req_id")
        pending_vec_wr[(own, req_id)] = (int(row["addr"]), ben)
    elif pkind == "vec_rsp":
      addr = int(row["addr"])
      if int(row.get("visible", 0)) == 1:
        req_id = _v4_hex_int(row.get("req_id", "0x0"), "w4_payload.req_id")
        vinfo = pending_vec_wr.pop((own, req_id), None)
        s_addr, bmask = (
          vinfo if vinfo is not None else (addr, _v4_hex_int(row["byte_mask"], "w4.byte_mask"))
        )
        if bmask:
          first_b = (bmask & -bmask).bit_length() - 1
          last_b = bmask.bit_length() - 1
          foff = s_addr - _V4_FRAME_CPU_BASE if s_addr >= _V4_FRAME_CPU_BASE else s_addr
          s_lo, s_hi = foff + first_b, foff + last_b + 1
          for omv in out_moves_by_owner.get(own, ()):
            o_lo = int(omv["frame_offset"])
            o_hi = o_lo + int(omv["byte_length"])
            if not _v4_spans_overlap(s_lo, s_hi, o_lo, o_hi):
              continue
            if edge < int(omv["submit_edge"]):
              prev_s = omv["last_visible_store"]
              omv["last_visible_store"] = edge if prev_s is None else max(int(prev_s), edge)
              last_store_edge_by_owner_span[(own, o_lo, o_hi)] = int(omv["last_visible_store"])
            elif edge > int(omv["submit_edge"]):
              prev_r = omv["first_reuse_store"]
              if prev_r is None or edge < int(prev_r):
                omv["first_reuse_store"] = edge
      elif row.get("producer_kind") == "external_move":
        bmask = _v4_hex_int(row["byte_mask"], "w4_payload.byte_mask")
        first_b = (bmask & -bmask).bit_length() - 1 if bmask else 0
        last_b = bmask.bit_length() - 1 if bmask else 31
        foff = addr - _V4_FRAME_CPU_BASE if addr >= _V4_FRAME_CPU_BASE else addr
        r_lo, r_hi = foff + first_b, foff + last_b + 1
        slock = int(row["source_lock_id"])
        mtxn = _v4_hex_int(row["move_txn"], "w4_payload.move_txn")
        vec_read_spans_by_edge[(edge, own)].append((r_lo, r_hi, slock, mtxn))
        if int(row.get("last_reader_close", 0)) == 1:
          lock_last_reader_close[(own, slock, mtxn)] = edge

  # ---- 5. Lockstep O(1)-memory streaming of edges.jsonl & stall_and_am.jsonl ----
  edge_iter = iter(edges_rows)
  stall_iter = iter(stall_rows)
  next_edge_row = next(edge_iter, None)
  next_stall_row = next(stall_iter, None)

  # Bounded O(1) state across the streaming pass:
  inflight_segs: dict[tuple[tuple[int, int], int, int], tuple[bool, int, int]] = {}
  chain_open_edge: dict[tuple[tuple[int, int], int], int] = {}
  phase_open_edges_mapping: dict[tuple[tuple[int, int], int], tuple[int, int]] = {}
  tag_meta: dict[tuple[tuple[int, int], int], tuple[int, int, int]] = {}
  operand_release_edge: dict[tuple[tuple[int, int], int, int, int], int] = {}
  group_reuse_transitions: list[tuple[tuple[int, int], int, int, int, int, int, int]] = []
  last_mac_edge_by_chain: dict[tuple[tuple[int, int], int, int], int] = {}

  # Per-(key, group) P1 pre-edge group_generation state machine (BLOCKER-3c):
  # key_g = (owner, phase_gen, inst, grp)
  grp_state: dict[tuple[tuple[int, int], int, int, int], dict[str, Any]] = {}
  max_group_gen: dict[tuple[int, int], int] = {}
  observed_groups_by_inst_chain: dict[tuple[int, int], set[int]] = defaultdict(set)
  observed_banks_by_inst: dict[int, set[int]] = {i: set() for i in range(instances)}
  first_l_edge_by_inst_chain: dict[tuple[tuple[int, int], int, int], int] = {}

  # Overlap & diagnostic accumulators:
  l1_mfe_write_vs_read_edges: dict[str, list[int]] = defaultdict(list)
  inbound_mfe_vs_mac_edges: dict[str, list[int]] = defaultdict(list)
  outbound_frame_read_vs_mac_edges: dict[str, list[int]] = defaultdict(list)
  outbound_active_vs_mac_edges: dict[str, list[int]] = defaultdict(list)

  per_inst_l_c2: dict[int, list[int]] = {i: [] for i in range(instances)}
  per_inst_m_c1: dict[int, list[int]] = {i: [] for i in range(instances)}
  per_inst_d_c0: dict[int, list[int]] = {i: [] for i in range(instances)}
  per_inst_lm: dict[int, list[int]] = {i: [] for i in range(instances)}
  per_inst_md: dict[int, list[int]] = {i: [] for i in range(instances)}
  per_inst_ld: dict[int, list[int]] = {i: [] for i in range(instances)}
  per_inst_triple: dict[int, list[int]] = {i: [] for i in range(instances)}
  per_inst_triple_keyed: dict[int, list[dict[str, Any]]] = {i: [] for i in range(instances)}
  per_inst_lm_only: dict[int, set[int]] = {i: set() for i in range(instances)}
  per_inst_md_only: dict[int, set[int]] = {i: set() for i in range(instances)}
  per_inst_diag_zero_cancel: dict[int, int] = dict.fromkeys(range(instances), 0)
  per_inst_stall_hist: dict[int, Counter[str]] = {i: Counter() for i in range(instances)}
  per_inst_owner_phase: dict[int, tuple[tuple[int, int], int] | None] = dict.fromkeys(range(instances))
  per_inst_slot_chains: dict[int, set[int]] = {i: set() for i in range(instances)}
  seen_edges_count = 0

  def _pull_edge_batch(target_edge: int) -> list[dict[str, Any]]:
    nonlocal next_edge_row
    out: list[dict[str, Any]] = []
    while next_edge_row is not None and uint(next_edge_row, "edge") == target_edge:
      out.append(next_edge_row)
      next_edge_row = next(edge_iter, None)
    return out

  def _pull_stall_batch(target_edge: int) -> list[dict[str, Any]]:
    nonlocal next_stall_row
    out: list[dict[str, Any]] = []
    while next_stall_row is not None and uint(next_stall_row, "edge") == target_edge:
      out.append(next_stall_row)
      next_stall_row = next(stall_iter, None)
    return out

  while next_edge_row is not None or next_stall_row is not None:
    e_edge = uint(next_edge_row, "edge") if next_edge_row is not None else None
    s_edge = uint(next_stall_row, "edge") if next_stall_row is not None else None
    cur_edge = min(x for x in (e_edge, s_edge) if x is not None)
    e_batch = _pull_edge_batch(cur_edge)
    s_batch = _pull_stall_batch(cur_edge)

    edge_mfe_writes: list[tuple[tuple[int, int], int, int, int]] = []
    edge_mfe_reads: list[tuple[tuple[int, int], int, int, int, int]] = []
    # Per-instance records extracted from edges.jsonl (both N=1 and MULTI):
    edges_l_by_inst: dict[int, list[tuple[tuple[int, int], int, int, int, int]]] = defaultdict(list)
    edges_d_by_inst: dict[int, list[tuple[int, int]]] = defaultdict(list)
    edges_mt_by_inst: dict[int, list[int]] = defaultdict(list)
    edges_comp_by_inst: dict[int, list[tuple[int | None, int | None, int | None, int | None, int]]] = (
      defaultdict(list)
    )

    if e_batch:
      seen_edges_count += 1
      if len(e_batch) != instances:
        fail(f"edges.jsonl edge {cur_edge}: expected {instances} rows, got {len(e_batch)}")
      seen_inst_mask = 0
      for row in e_batch:
        _check_run(row, "edges")
        inst = uint(row, "instance", 4)
        seen_inst_mask |= 1 << inst
        row_own: tuple[int, int] | None = None
        if row.get("owner") is not None:
          r_ctx, r_gen = _v4_owner_pair(row["owner"], f"edges.owner@{cur_edge}")
          row_own = _v4_resolve_owner(
            r_ctx, r_gen, known_owners, owners_lo16, owners_lo32, f"edges.owner@{cur_edge}"
          )
        active_g = _v4_find_grant_for_inst(closed_grants, cur_edge, inst)
        if instances > 1 and row_own is not None:
          if active_g is None or active_g["owner"] != row_own:
            fail(
              f"edges.jsonl edge {cur_edge} inst {inst}: row owner {row_own} disagrees with "
              f"active phase grant {active_g}"
            )
          row_pg = row.get("phase_generation")
          if row_pg is not None:
            pg_int = int(row_pg)
            if int(active_g["phase_generation"]) == 0:
              active_g["phase_generation"] = pg_int
            elif active_g.get("edges_phase_gen") is None:
              active_g["edges_phase_gen"] = pg_int
              active_g["phase_generation"] = pg_int
            elif int(active_g["edges_phase_gen"]) != pg_int:
              fail(
                f"edges.jsonl edge {cur_edge} inst {inst}: phase_generation {pg_int} != "
                f"{active_g['edges_phase_gen']}"
              )

        # Transport & entries records
        for fld in ("entries", "transport"):
          for item in row.get(fld) or ():
            stage = str(item.get("stage", ""))
            if stage == "phase_open" and isinstance(item.get("owner"), Mapping):
              p_ctx, p_gen = _v4_owner_pair(item["owner"], f"edges.phase_open@{cur_edge}")
              p_own = _v4_resolve_owner(
                p_ctx, p_gen, known_owners, owners_lo16, owners_lo32, f"edges.phase_open@{cur_edge}"
              )
              mapping = item.get("mapping")
              if isinstance(mapping, list) and len(mapping) == 2:
                omap = int(mapping[0]) | int(mapping[1])
                gg = int(item.get("grant_generation", 0))
                phase_open_edges_mapping[(p_own, cur_edge)] = (omap, gg)
            elif stage == "chain_open" and isinstance(item.get("owner"), Mapping):
              c_ctx, c_gen = _v4_owner_pair(item["owner"], f"edges.chain_open@{cur_edge}")
              c_own = _v4_resolve_owner(
                c_ctx, c_gen, known_owners, owners_lo16, owners_lo32, f"edges.chain_open@{cur_edge}"
              )
              if "logical_chain" in item and item["logical_chain"] is not None:
                ch_o = uint(item, "logical_chain")
                chain_open_edge.setdefault((c_own, ch_o), cur_edge)
              elif "logical_slot" in item and item["logical_slot"] is not None:
                ev_id = uint(item, "logical_slot")
                s_meta = meta_by_slot[slot_by_owner[c_own]]
                if ev_id in s_meta["event_to_chain"]:
                  chain_open_edge.setdefault((c_own, s_meta["event_to_chain"][ev_id]), cur_edge)
            elif stage == "local_req":
              m_own = _v4_resolve_owner(
                uint(item, "ctx_slot", 1),
                uint(item, "ctx_generation"),
                known_owners,
                owners_lo16,
                owners_lo32,
                f"edges.local_req@{cur_edge}",
              )
              mkey = uint(item, "move_key")
              seg = uint(item, "segment")
              inb = bool(uint(item, "inbound", 1))
              foff = uint(item, "frame_offset")
              mlen = uint(item, "length")
              inflight_segs[(m_own, mkey, seg)] = (inb, foff, mlen)
            elif stage in ("frame_write", "frame_read"):
              m_own = _v4_resolve_owner(
                uint(item, "ctx_slot", 1),
                uint(item, "ctx_generation"),
                known_owners,
                owners_lo16,
                owners_lo32,
                f"edges.{stage}@{cur_edge}",
              )
              mkey = uint(item, "move_key")
              seg = uint(item, "segment")
              inb = bool(uint(item, "inbound", 1))
              seg_info = inflight_segs.get((m_own, mkey, seg))
              if seg_info is None:
                # Require exact local_req provenance (or mfe_w6 submit fallback only if single-segment).
                if "frame_offset" in item and "length" in item:
                  foff, mlen = uint(item, "frame_offset"), uint(item, "length")
                else:
                  fail(
                    f"edges.{stage}@{cur_edge}: missing prior local_req for ({m_own}, {mkey}, seg={seg})"
                  )
              else:
                _sinb, foff, mlen = seg_info
              if stage == "frame_write" and inb:
                imv = in_moves.get((m_own, mkey))
                if imv is not None and imv["first_frame_write"] is None:
                  imv["first_frame_write"] = cur_edge
                edge_mfe_writes.append((m_own, foff, foff + mlen, mkey))
              elif stage == "frame_read" and not inb:
                omv_r = out_moves.get((m_own, mkey))
                if omv_r is not None and omv_r["first_frame_read"] is None:
                  omv_r["first_frame_read"] = cur_edge
                l2_off = int(omv_r["l2_offset"]) if omv_r is not None else -1
                edge_mfe_reads.append((m_own, foff, foff + mlen, mkey, l2_off))
            elif stage == "local_rsp":
              m_own = _v4_resolve_owner(
                uint(item, "ctx_slot", 1),
                uint(item, "ctx_generation"),
                known_owners,
                owners_lo16,
                owners_lo32,
                f"edges.local_rsp@{cur_edge}",
              )
              inflight_segs.pop((m_own, uint(item, "move_key"), uint(item, "segment")), None)

        if instances > 1:
          for item in row.get("L") or ():
            l_own = _v4_resolve_owner(
              uint(item, "ctx_slot", 1),
              uint(item, "ctx_generation"),
              known_owners,
              owners_lo16,
              owners_lo32,
              f"edges.L@{cur_edge}",
            )
            ch_l = uint(item, "block")
            grp_l = uint(item, "operand_group", 1)
            l_pg = uint(item, "phase_generation")
            frag = item.get("fragment")
            sidx_l = uint(frag, "slice_index") if isinstance(frag, dict) else 0
            if active_g is not None and (
              active_g["owner"] != l_own or (int(active_g["phase_generation"]) not in (0, l_pg))
            ):
              fail(
                f"wrong_generation_or_stale_row_counted_as_L: edges.L@{cur_edge} inst {inst} "
                f"owner/phase ({l_own}, {l_pg}) != active grant "
                f"({active_g['owner']}, {active_g['phase_generation']})"
              )
            edges_l_by_inst[inst].append((l_own, ch_l, grp_l, sidx_l, l_pg))

          for op in row.get("operand") or ():
            ostg = str(op.get("stage", ""))
            if ostg not in ("consume", "release"):
              continue
            op_own = _v4_resolve_owner(
              uint(op, "ctx_slot", 1),
              uint(op, "ctx_generation"),
              known_owners,
              owners_lo16,
              owners_lo32,
              f"edges.operand.{ostg}@{cur_edge}",
            )
            ch_op = uint(op, "block")
            grp_op = uint(op, "operand_group", 1)
            frag = op.get("fragment")
            sidx_op = uint(frag, "slice_index") if isinstance(frag, dict) else 0
            if ostg == "release":
              operand_release_edge[(op_own, inst, ch_op, sidx_op)] = cur_edge
            tag_v = op.get("tag")
            if type(tag_v) is int:
              tag_meta[(op_own, tag_v)] = (ch_op, sidx_op, grp_op)

          for comp in row.get("compute") or ():
            vlanes_e = uint(comp, "valid_lanes")
            if vlanes_e > 0:
              mt_e = uint(comp, "mt_index") if comp.get("mt_index") is not None else None
              if mt_e is not None:
                edges_mt_by_inst[inst].append(mt_e)
              edges_comp_by_inst[inst].append(
                (
                  int(comp["tag"]) if comp.get("tag") is not None else None,
                  uint(comp, "pe_block") if comp.get("pe_block") is not None else None,
                  uint(comp, "strip") if comp.get("strip") is not None else None,
                  mt_e,
                  vlanes_e,
                )
              )

          for dr in row.get("D") or ():
            if dr.get("logical_chain") is not None:
              d_ch = uint(dr, "logical_chain")
              if dr.get("am_bank") is not None:
                d_bk = uint(dr, "am_bank", 1)
              elif dr.get("bank") is not None:
                d_bk = uint(dr, "bank", 1)
              else:
                d_bk = -1
              edges_d_by_inst[inst].append((d_ch, d_bk))
        else:
          for comp in row.get("compute") or ():
            vlanes_e = uint(comp, "valid_lanes")
            if vlanes_e > 0:
              mt_e = uint(comp, "mt_index") if comp.get("mt_index") is not None else None
              if mt_e is not None:
                edges_mt_by_inst[inst].append(mt_e)
              edges_comp_by_inst[inst].append(
                (
                  int(comp["tag"]) if comp.get("tag") is not None else None,
                  uint(comp, "pe_block") if comp.get("pe_block") is not None else None,
                  uint(comp, "strip") if comp.get("strip") is not None else None,
                  mt_e,
                  vlanes_e,
                )
              )
      if seen_inst_mask != (1 << instances) - 1:
        fail(f"edges.jsonl edge {cur_edge}: incomplete instance mask {seen_inst_mask:#x}")

    # Process stall_and_am batch at cur_edge
    edge_l_c2: dict[int, list[tuple[tuple[int, int], int, int, int]]] = defaultdict(list)
    edge_m_all: dict[int, list[tuple[tuple[int, int], int, int, int, int]]] = defaultdict(list)
    edge_d_all: dict[int, list[tuple[tuple[int, int], int, int, int]]] = defaultdict(list)

    for row in s_batch:
      _check_run(row, "stall_and_am")
      inst = uint(row, "instance", 4)
      sdk = str(row.get("source_delivery_kind", ""))
      sbits_raw = row.get("stall_bits", [])
      if isinstance(sbits_raw, list):
        for bname in sbits_raw:
          per_inst_stall_hist[inst][str(bname)] += 1
      elif sbits_raw:
        sbits = _v4_hex_int(sbits_raw, "stall_and_am.stall_bits")
        if sbits:
          for bi, bname in enumerate(_V4_STALL_NAMES):
            if (sbits >> bi) & 1:
              per_inst_stall_hist[inst][bname] += 1
      if row.get("owner") is None:
        continue
      s_ctx, s_gen = _v4_owner_pair(row["owner"], f"stall_and_am.{sdk}@{cur_edge}")
      own = _v4_resolve_owner(
        s_ctx, s_gen, known_owners, owners_lo16, owners_lo32, f"stall_and_am.{sdk}@{cur_edge}"
      )
      active_g = _v4_find_grant_for_inst(closed_grants, cur_edge, inst)
      if active_g is None or active_g["owner"] != own:
        if sdk in ("preload_l_write", "preload_mac", "vrf_mac", "am_drain"):
          fail(
            f"cross_instance_or_cross_owner_stitching: stall_and_am.{sdk}@{cur_edge} inst {inst} "
            f"owner {own} disagrees with active grant {active_g}"
          )
        continue
      pgen = int(active_g["phase_generation"])
      slot_name = slot_by_owner[own]
      s_meta = meta_by_slot[slot_name]
      pol = policies_by_slot[slot_name]

      if sdk == "preload_l_write":
        ch = int(row["chain"])
        grp = int(row["operand_group"])
        ggen = _v4_hex_int(row["group_generation"], "stall_and_am.group_generation")
        row_idx_opt: int | None = int(row["row_index"]) if row.get("row_index") is not None else None
        sidx = 0
        if instances > 1:
          el_list = edges_l_by_inst.get(inst)
          if not el_list:
            fail(
              f"stall_and_am/edges L parity mismatch at edge {cur_edge} inst {inst}: "
              f"missing edges.L for stall=({own}, ch={ch}, grp={grp})"
            )
          matched_el = [el for el in el_list if el[0] == own and el[1] == ch and el[2] == grp]
          if not matched_el:
            fail(
              f"stall_and_am/edges L parity mismatch at edge {cur_edge} inst {inst}: "
              f"stall=({own}, ch={ch}, grp={grp}) edges={el_list}"
            )
          sidx = matched_el[0][3]
        elif row.get("l_slice") is not None:
          sidx = int(row["l_slice"])
          if row.get("l_word") is not None and not (0 <= int(row["l_word"]) <= 7):
            fail(f"N=1 preload_l_write invalid l_word {row['l_word']} at edge {cur_edge}")
        v4_validate_operand_group(dict(pol), chain=ch, slice_index=sidx, operand_group=grp)
        cmeta = s_meta["chains"][ch]
        if row_idx_opt is not None and (row_idx_opt < 0 or row_idx_opt >= cmeta["slice_k"]):
          fail(
            f"wrong_generation_or_stale_row_counted_as_L: edge {cur_edge} inst {inst} "
            f"chain {ch} row_index {row_idx_opt} outside [0, {cmeta['slice_k']})"
          )
        # BLOCKER-3c P1 pre-edge group_generation transition check:
        gk = (own, pgen, inst, grp)
        st = grp_state.get(gk)
        if st is None:
          if ggen not in (0, 1):
            fail(
              f"wrong_generation_or_stale_row_counted_as_L: edge {cur_edge} inst {inst} "
              f"chain {ch} group {grp} initial ggen {ggen} must be 0 or 1"
            )
          active_gen = 1
          grp_state[gk] = {
            "chain": ch,
            "slice": sidx,
            "prev_gen": 0,
            "active_gen": active_gen,
            "words": 1,
            "rows_words": Counter({row_idx_opt: 1}) if row_idx_opt is not None else Counter(),
          }
        elif st["chain"] == ch and st["slice"] == sidx:
          st["words"] += 1
          if st["words"] > cmeta["slice_k"] * 16:
            fail(
              f"repeated_slice_advances_cursor: edge {cur_edge} inst {inst} chain {ch} "
              f"exceeded {cmeta['slice_k'] * 16} total A+B L words for slice {sidx}"
            )
          if row_idx_opt is not None:
            st["rows_words"][row_idx_opt] += 1
            if st["rows_words"][row_idx_opt] > 16:  # 8 words A + 8 words B per row_index
              fail(
                f"repeated_slice_advances_cursor: edge {cur_edge} inst {inst} chain {ch} "
                f"row {row_idx_opt} exceeded 16 A+B L words"
              )
          if st["words"] > 1 and ggen != st["active_gen"]:
            fail(
              f"wrong_generation_or_stale_row_counted_as_L: edge {cur_edge} inst {inst} "
              f"chain {ch} group {grp} ggen {ggen} != expected {st['active_gen']}"
            )
        else:
          # Transition to a new (chain, slice) reusing this operand_group!
          old_ch = int(st["chain"])
          old_sidx = int(st["slice"])
          group_reuse_transitions.append((own, inst, grp, old_ch, old_sidx, ch, cur_edge))
          rel_e = operand_release_edge.get((own, inst, old_ch, old_sidx))
          if rel_e is not None and cur_edge <= rel_e:
            fail(
              f"delayed_last_consume_early_group_overwrite: edge {cur_edge} inst {inst} "
              f"chain {ch} overwrote group {grp} before chain {old_ch} release at {rel_e}"
            )
          prev_gen = int(st["active_gen"])
          if ggen < prev_gen or ggen > prev_gen + 1:
            fail(
              f"wrong_generation_or_stale_row_counted_as_L: edge {cur_edge} inst {inst} "
              f"chain {ch} group {grp} transition ggen {ggen} invalid after prev_gen {prev_gen}"
            )
          grp_state[gk] = {
            "chain": ch,
            "slice": sidx,
            "prev_gen": prev_gen,
            "active_gen": prev_gen + 1,
            "words": 1,
            "rows_words": Counter({row_idx_opt: 1}) if row_idx_opt is not None else Counter(),
          }
        max_group_gen[(inst, grp)] = max(max_group_gen.get((inst, grp), 0), ggen)
        observed_groups_by_inst_chain[(inst, ch)].add(grp)
        first_l_edge_by_inst_chain.setdefault((own, inst, ch), cur_edge)
        per_inst_slot_chains[inst].add(ch)
        per_inst_owner_phase[inst] = (own, pgen)
        if cmeta["block_pos"] == 2:
          edge_l_c2[inst].append((own, pgen, ch, grp))
          if not per_inst_l_c2[inst] or per_inst_l_c2[inst][-1] != cur_edge:
            per_inst_l_c2[inst].append(cur_edge)

      elif sdk == "diag_zero_or_cancel" or int(row.get("diag_zero_or_cancel", 0)) == 1:
        per_inst_diag_zero_cancel[inst] += 1

      elif sdk in ("preload_mac", "vrf_mac"):
        amask = _v4_hex_int(row.get("active_mask", "0x0"), "stall_and_am.active_mask")
        eff = int(row.get("effective_work", 0))
        if eff <= 0 or amask == 0:
          per_inst_diag_zero_cancel[inst] += 1
          continue
        if row.get("chain") is None:
          fail(f"stall_and_am.{sdk}@{cur_edge} inst {inst}: missing chain")
        ch = int(row["chain"])
        cmeta = s_meta["chains"][ch]
        mac_ggen = _v4_hex_int(row.get("group_generation", "0x0"), "stall_and_am.group_generation")
        ptag_opt = (
          _v4_hex_int(row["parent_tag"], "stall_and_am.parent_tag")
          if row.get("parent_tag") is not None
          else None
        )
        pe_blk_opt = int(row["pe_block"]) if row.get("pe_block") is not None else None
        pe_strip_opt = int(row["pe_strip"]) if row.get("pe_strip") is not None else None
        if sdk == "preload_mac":
          if row.get("operand_group") is None or mac_ggen <= 0:
            fail(
              f"stall_and_am.preload_mac@{cur_edge} inst {inst} chain {ch}: "
              f"missing operand_group={row.get('operand_group')!r} or zero group_generation={mac_ggen}"
            )
          grp = int(row["operand_group"])
          sidx_m = 0
          if ptag_opt is not None and (own, ptag_opt) in tag_meta:
            t_ch, sidx_m, t_grp = tag_meta[(own, ptag_opt)]
            if t_ch != ch or t_grp != grp:
              fail(
                f"stall_and_am/edges operand mismatch at edge {cur_edge} inst {inst}: "
                f"tag 0x{ptag_opt:x} stall=(ch={ch},grp={grp}) != edges=(ch={t_ch},grp={t_grp})"
              )
          v4_validate_operand_group(dict(pol), chain=ch, slice_index=sidx_m, operand_group=grp)
        else:
          grp = (
            int(row["operand_group"])
            if row.get("operand_group") is not None
            else int(cmeta["first_group"])
          )
        # R03: authoritative bidirectional AM bank verification on BOTH N=1 and MULTI (no policy fallback).
        pol_bank = int(cmeta["bank"])
        got_bk = int(row["bank"]) if row.get("bank") is not None else -1
        if got_bk != pol_bank:
          fail(
            f"return_routed_to_wrong_bank: edge {cur_edge} inst {inst} chain {ch} "
            f"{sdk} bank {got_bk} != policy bank {pol_bank}"
          )
        true_bank = got_bk
        # R03: strict 1:1 bidirectional parity between stall_and_am MAC and edges.jsonl compute.
        comp_cands = edges_comp_by_inst.get(inst)
        if not comp_cands:
          fail(
            f"stall_and_am/edges compute parity mismatch at edge {cur_edge} inst {inst}: "
            f"missing edges.compute for {sdk} ch={ch} pe_block={pe_blk_opt} eff={eff}"
          )
        match_idx: int | None = None
        for ci, (c_tag, c_blk, c_strip, _c_mt, c_lanes) in enumerate(comp_cands):
          if c_lanes != eff:
            continue
          if pe_blk_opt is not None and c_blk is not None and c_blk != pe_blk_opt:
            continue
          if ptag_opt is not None and c_tag is not None and c_tag != ptag_opt:
            continue
          if pe_strip_opt is not None and c_strip is not None and c_strip != pe_strip_opt:
            continue
          match_idx = ci
          break
        if match_idx is None:
          fail(
            f"stall_and_am/edges compute parity mismatch at edge {cur_edge} inst {inst}: "
            f"no edges.compute matched {sdk} ch={ch} tag={row.get('parent_tag')} "
            f"pe_block={pe_blk_opt} strip={pe_strip_opt} eff={eff} in {comp_cands}"
          )
        _m_tag, _m_blk, _m_strip, m_mt, _m_lanes = comp_cands.pop(match_idx)
        if m_mt is not None and ((0 <= m_mt < 4) != (true_bank == 0)):
          fail(
            f"edges.compute mt_index {m_mt} disagrees with bank {true_bank} "
            f"for chain {ch} at edge {cur_edge} inst {inst}"
          )
        observed_banks_by_inst[inst].add(true_bank)
        observed_groups_by_inst_chain[(inst, ch)].add(grp)
        last_mac_edge_by_chain[(own, inst, ch)] = cur_edge
        per_inst_slot_chains[inst].add(ch)
        per_inst_owner_phase[inst] = (own, pgen)
        edge_m_all[inst].append((own, pgen, ch, true_bank, grp))
        if cmeta["block_pos"] == 1:
          if not per_inst_m_c1[inst] or per_inst_m_c1[inst][-1] != cur_edge:
            per_inst_m_c1[inst].append(cur_edge)

      elif sdk == "am_drain":
        d_bank = int(row["bank"]) if row.get("bank") is not None else -1
        if instances == 1:
          if row.get("chain") is None:
            fail(f"N=1 stall_and_am.am_drain missing chain at edge {cur_edge}")
          d_ch = int(row["chain"])
          pol_bk = int(s_meta["chains"][d_ch]["bank"])
          if d_bank != pol_bk:
            fail(
              f"return_routed_to_wrong_bank: N=1 edge {cur_edge} am_drain chain {d_ch} "
              f"bank {d_bank} != policy bank {pol_bk}"
            )
          if (
            row.get("drain_txn") is not None
            and _v4_hex_int(row["drain_txn"], "stall_and_am.drain_txn") == 0
          ):
            fail(f"N=1 stall_and_am.am_drain zero drain_txn at edge {cur_edge}")
        else:
          ed_list = edges_d_by_inst.get(inst, [])
          if not ed_list:
            fail(f"MULTI stall_and_am.am_drain at edge {cur_edge} inst {inst} missing edges.D record")
          d_ch, ed_bk = ed_list[0]
          if row.get("chain") is not None and int(row["chain"]) != d_ch:
            fail(
              f"MULTI am_drain chain mismatch at edge {cur_edge} inst {inst}: "
              f"stall={row['chain']} != edges={d_ch}"
            )
          pol_bk = int(s_meta["chains"][d_ch]["bank"])
          if d_bank != pol_bk or (ed_bk >= 0 and ed_bk != d_bank):
            fail(
              f"MULTI am_drain bank mismatch at edge {cur_edge} inst {inst}: "
              f"stall={d_bank} edges={ed_bk} policy={pol_bk} chain={d_ch}"
            )
        observed_banks_by_inst[inst].add(d_bank)
        per_inst_slot_chains[inst].add(d_ch)
        per_inst_owner_phase[inst] = (own, pgen)
        edge_d_all[inst].append((own, pgen, d_ch, d_bank))
        if s_meta["chains"][d_ch]["block_pos"] == 0:
          if not per_inst_d_c0[inst] or per_inst_d_c0[inst][-1] != cur_edge:
            per_inst_d_c0[inst].append(cur_edge)

    # R03: fail closed if edges.jsonl emitted any compute beat unmatched by stall_and_am.
    for inst_u, rem_comps in edges_comp_by_inst.items():
      if rem_comps:
        fail(
          f"stall_and_am/edges compute parity mismatch at edge {cur_edge} inst {inst_u}: "
          f"{len(rem_comps)} edges.compute event(s) absent from stall_and_am: {rem_comps}"
        )

    # ---- Same-edge Dimension 1 (Level-1 MFE inbound write ∩ disjoint L1 vec_rsp read) ----
    for w_own, w_lo, w_hi, _w_txn in edge_mfe_writes:
      r_spans = vec_read_spans_by_edge.get((cur_edge, w_own), ())
      if any(not _v4_spans_overlap(w_lo, w_hi, r_lo, r_hi) for r_lo, r_hi, _, _ in r_spans):
        ok_str = f"ctx{w_own[0]}_gen{w_own[1]}"
        if not l1_mfe_write_vs_read_edges[ok_str] or l1_mfe_write_vs_read_edges[ok_str][-1] != cur_edge:
          l1_mfe_write_vs_read_edges[ok_str].append(cur_edge)

    # ---- Same-edge Dimension 2 (Bidirectional MFE: inbound ∩ MAC, outbound frame_read ∩ later MAC) ----
    mac_owners_chains: dict[tuple[int, int], set[int]] = defaultdict(set)
    for m_list in edge_m_all.values():
      for m_own, _mpg, m_ch, _mbk, _mgrp in m_list:
        mac_owners_chains[m_own].add(m_ch)
    for w_own, _w_lo, _w_hi, _w_txn in edge_mfe_writes:
      if w_own in mac_owners_chains:
        ok_str = f"ctx{w_own[0]}_gen{w_own[1]}"
        if not inbound_mfe_vs_mac_edges[ok_str] or inbound_mfe_vs_mac_edges[ok_str][-1] != cur_edge:
          inbound_mfe_vs_mac_edges[ok_str].append(cur_edge)
    for r_own, _r_lo, _r_hi, _r_txn, r_l2_off in edge_mfe_reads:
      m_chs = mac_owners_chains.get(r_own)
      if not m_chs:
        continue
      s_meta = meta_by_slot[slot_by_owner[r_own]]
      old_ch_r: int | None = None
      for o_lo, o_hi, pch in s_meta["l2_out_to_chain"]:
        if o_lo <= r_l2_off < o_hi:
          old_ch_r = pch
          break
      if any(old_ch_r is None or m_ch != old_ch_r for m_ch in m_chs):
        ok_str = f"ctx{r_own[0]}_gen{r_own[1]}"
        if (
          not outbound_frame_read_vs_mac_edges[ok_str]
          or outbound_frame_read_vs_mac_edges[ok_str][-1] != cur_edge
        ):
          outbound_frame_read_vs_mac_edges[ok_str].append(cur_edge)
    # Auxiliary metadata only (CONCERN-1: NEVER promotes AT-05 outbound capability to PASS):
    for m_own, m_chs in mac_owners_chains.items():
      s_meta = meta_by_slot[slot_by_owner[m_own]]
      ok_str = f"ctx{m_own[0]}_gen{m_own[1]}"
      for omv in out_moves_by_owner.get(m_own, ()):
        sub_e = int(omv["submit_edge"])
        ack_e = omv["remote_write_ack"]
        if ack_e is None or not (sub_e <= cur_edge <= int(ack_e)):
          continue
        r_l2_off = int(omv["l2_offset"])
        old_ch_aux: int | None = next(
          (pch for o_lo, o_hi, pch in s_meta["l2_out_to_chain"] if o_lo <= r_l2_off < o_hi), None
        )
        if any(old_ch_aux is None or m_ch != old_ch_aux for m_ch in m_chs):
          if (
            not outbound_active_vs_mac_edges[ok_str] or outbound_active_vs_mac_edges[ok_str][-1] != cur_edge
          ):
            outbound_active_vs_mac_edges[ok_str].append(cur_edge)
          break

    # ---- Same-edge Dimensions 3 & 4: strict per-(run, tile, owner, phase_gen, inst) M∩D & L∩M∩D ----
    for inst in range(instances):
      ls = edge_l_c2.get(inst, ())
      ms = edge_m_all.get(inst, ())
      ds = edge_d_all.get(inst, ())
      hit_lm = False
      hit_md = False
      hit_ld = False
      hit_triple: dict[str, Any] | None = None
      for l_own, l_pg, l_ch, _l_grp in ls:
        l_slot = meta_by_slot[slot_by_owner[l_own]]["chains"][l_ch]["logical_slot"]
        for d_own, d_pg, d_ch, _d_bk in ds:
          if d_own == l_own and d_pg == l_pg and d_ch != l_ch:
            d_meta = meta_by_slot[slot_by_owner[d_own]]["chains"][d_ch]
            if d_meta["logical_slot"] == l_slot and d_meta["block_pos"] == 0:
              hit_ld = True
      for m_own, m_pg, m_ch, m_bk, m_grp in ms:
        m_meta = meta_by_slot[slot_by_owner[m_own]]["chains"][m_ch]
        if m_meta["block_pos"] != 1:
          continue
        m_slot = m_meta["logical_slot"]
        for d_own, d_pg, d_ch, d_bk in ds:
          if d_own != m_own or d_pg != m_pg or d_ch == m_ch or d_bk == m_bk:
            continue
          d_meta = meta_by_slot[slot_by_owner[d_own]]["chains"][d_ch]
          if d_meta["logical_slot"] != m_slot or d_meta["block_pos"] != 0:
            continue
          hit_md = True
          for l_own, l_pg, l_ch, l_grp in ls:
            if l_own != m_own or l_pg != m_pg or l_ch == m_ch or l_ch == d_ch or l_grp == m_grp:
              continue
            l_meta = meta_by_slot[slot_by_owner[l_own]]["chains"][l_ch]
            if l_meta["logical_slot"] != m_slot or l_meta["block_pos"] != 2:
              continue
            hit_triple = {
              "edge": cur_edge,
              "run": locked_run,
              "tile": tile_id,
              "owner": f"ctx{m_own[0]}_gen{m_own[1]}",
              "owner_pair": m_own,
              "phase_generation": m_pg,
              "instance": inst,
              "logical_slot": m_slot,
              "l_chain": l_ch,
              "l_group": l_grp,
              "m_chain": m_ch,
              "m_group": m_grp,
              "m_bank": m_bk,
              "d_chain": d_ch,
              "d_bank": d_bk,
            }
            break
        for l_own, l_pg, l_ch, l_grp in ls:
          if l_own == m_own and l_pg == m_pg and l_ch != m_ch and l_grp != m_grp:
            l_meta = meta_by_slot[slot_by_owner[l_own]]["chains"][l_ch]
            if l_meta["logical_slot"] == m_slot and l_meta["block_pos"] == 2:
              hit_lm = True
      if hit_lm:
        per_inst_lm[inst].append(cur_edge)
      if hit_md:
        per_inst_md[inst].append(cur_edge)
      if hit_ld:
        per_inst_ld[inst].append(cur_edge)
      if hit_triple is not None:
        per_inst_triple[inst].append(cur_edge)
        per_inst_triple_keyed[inst].append(hit_triple)
      else:
        if hit_lm:
          per_inst_lm_only[inst].add(cur_edge)
        if hit_md:
          per_inst_md_only[inst].add(cur_edge)

  # ---- 6. Post-EOF Cross-Checks & Integrity Assertions ----
  # 6a. BLOCKER-R2-1: cross-check every grant's tile_phase_release mask against edges phase_open mapping.
  for g in closed_grants:
    own = g["owner"]
    t_open = int(g["t_open"])
    rel_mask = int(g["grant_mask"])
    if instances == 1:
      if rel_mask != 1:
        fail(f"N=1 phase_release mask {rel_mask:#x} != 0x1 for owner {own}")
    else:
      pmap = phase_open_edges_mapping.get((own, t_open))
      if pmap is None:
        fail(
          f"phase_release_mask_mismatch_mapping: owner {own} t_open={t_open} "
          f"missing edges.jsonl phase_open record"
        )
      open_mask, open_gg = pmap
      if rel_mask != open_mask:
        fail(
          f"phase_release_mask_mismatch_mapping: owner {own} t_open={t_open} "
          f"release_mask={rel_mask:#x} != phase_open mapping={open_mask:#x}"
        )
      if int(g["phase_generation"]) == 0 and open_gg > 0:
        g["phase_generation"] = open_gg

  # 6a2. Fail-closed post-EOF group-reuse transition validation (BLOCKER-1):
  # An overwriting preload_l_write MUST occur strictly after the prior chain's operand release.
  for tr_own, tr_inst, tr_grp, tr_old_ch, tr_old_sidx, tr_new_ch, tr_edge in group_reuse_transitions:
    if instances > 1:
      rel_e = operand_release_edge.get((tr_own, tr_inst, tr_old_ch, tr_old_sidx))
      if rel_e is None:
        fail(
          f"delayed_last_consume_early_group_overwrite: edge {tr_edge} inst {tr_inst} "
          f"chain {tr_new_ch} overwrote group {tr_grp} without prior chain {tr_old_ch} operand.release"
        )
      if tr_edge <= rel_e:
        fail(
          f"delayed_last_consume_early_group_overwrite: edge {tr_edge} inst {tr_inst} "
          f"chain {tr_new_ch} overwrote group {tr_grp} before chain {tr_old_ch} release at {rel_e}"
        )
    else:
      lmac = last_mac_edge_by_chain.get((tr_own, tr_inst, tr_old_ch))
      if lmac is None or tr_edge <= lmac:
        fail(
          f"delayed_last_consume_early_group_overwrite: N=1 edge {tr_edge} inst {tr_inst} "
          f"chain {tr_new_ch} overwrote group {tr_grp} before chain {tr_old_ch} last_mac ({lmac})"
        )

  shared_intervals = _v4_compute_shared_grant_intervals(closed_grants, instances)

  # 6b. Half-reuse WAR integrity (AT-05a / AT-05 alias_fails_to_wait).
  half_reuse_war_checks: list[dict[str, Any]] = []
  in_moves_by_owner: dict[tuple[int, int], list[dict[str, Any]]] = defaultdict(list)
  for imv in in_moves.values():
    in_moves_by_owner[imv["owner"]].append(imv)
  for own, mvs in in_moves_by_owner.items():
    mvs.sort(key=lambda m: int(m["submit_edge"]))
    s_meta = meta_by_slot[slot_by_owner[own]]
    for idx_m, m1 in enumerate(mvs):
      m1_lo = int(m1["frame_offset"])
      m1_hi = m1_lo + int(m1["byte_length"])
      for m2 in mvs[idx_m + 1 :]:
        m2_lo = int(m2["frame_offset"])
        m2_hi = m2_lo + int(m2["byte_length"])
        if not _v4_spans_overlap(m1_lo, m1_hi, m2_lo, m2_hi):
          continue
        # Find the last_reader_close edge(s) for m1's txn_id.
        closes = [
          ce
          for (c_own, sl, mtx), ce in lock_last_reader_close.items()
          if c_own == own
          and mtx == int(m1["txn_id"])
          and sl in s_meta["lock_spans"]
          and _v4_spans_overlap(m1_lo, m1_hi, s_meta["lock_spans"][sl][0], s_meta["lock_spans"][sl][1])
        ]
        if not closes:
          continue
        lrc_edge = max(closes)
        ffw = m2["first_frame_write"]
        if ffw is not None:
          if int(ffw) <= lrc_edge:
            fail(
              f"half_reuse_before_last_read: owner {own} refill txn {m2['txn_id']:#x} "
              f"first_frame_write {ffw} <= prior txn {m1['txn_id']:#x} last_reader_close {lrc_edge}"
            )
        elif m2["local_close"] is not None:
          if int(m2["local_close"]) <= lrc_edge:
            fail(
              f"half_reuse_before_last_read: owner {own} refill txn {m2['txn_id']:#x} "
              f"local_close {m2['local_close']} <= prior txn {m1['txn_id']:#x} last_reader_close {lrc_edge}"
            )
        elif int(m2["submit_edge"]) <= lrc_edge:
          fail(
            f"half_reuse_before_last_read: owner {own} refill txn {m2['txn_id']:#x} "
            f"submit {m2['submit_edge']} <= prior txn {m1['txn_id']:#x} last_reader_close {lrc_edge}"
          )
        half_reuse_war_checks.append(
          {
            "owner": f"ctx{own[0]}_gen{own[1]}",
            "frame_offset": m1_lo,
            "byte_length": int(m1["byte_length"]),
            "old_txn": hex(int(m1["txn_id"])),
            "old_last_reader_close": lrc_edge,
            "refill_txn": hex(int(m2["txn_id"])),
            "refill_submit": int(m2["submit_edge"]),
            "refill_first_frame_write": ffw,
          }
        )

  # 6c. Y_VISIBLE & Y reuse integrity (CONCERN-3: full visibility chain + wait_release before reuse).
  y_visible_checks: list[dict[str, Any]] = []
  y_reuse_checks: list[dict[str, Any]] = []
  for own, omvs in out_moves_by_owner.items():
    out_ready = output_ready_by_owner.get(own) if output_ready_by_owner is not None else None
    for idx_o, omv in enumerate(omvs):
      lvs = omv["last_visible_store"]
      sub = int(omv["submit_edge"])
      lcl = omv["local_close"]
      rack = omv["remote_write_ack"]
      wrel = omv["wait_release"]
      if lvs is None or int(lvs) >= sub:
        fail(
          f"y_visible_violation: owner {own} Y txn {omv['txn_id']:#x} "
          f"last_visible_store {lvs} invalid vs submit {sub}"
        )
      if lcl is None or int(lcl) <= sub:
        fail(f"y_visible_violation: owner {own} Y txn {omv['txn_id']:#x} local_close {lcl} <= submit {sub}")
      if rack is None or int(rack) < int(lcl):
        fail(
          f"y_visible_violation: owner {own} Y txn {omv['txn_id']:#x} "
          f"remote_write_ack {rack} < local_close {lcl}"
        )
      if wrel is not None and int(wrel) < int(rack):
        fail(
          f"delayed_final_ack_publishes_early: owner {own} Y txn {omv['txn_id']:#x} "
          f"wait_release {wrel} < remote_write_ack {rack}"
        )
      if output_ready_by_owner is not None:
        if out_ready is None:
          fail(f"delayed_final_ack_publishes_early: owner {own} missing OUTPUT_READY for Y visibility")
        if int(out_ready) <= int(rack):
          fail(
            f"delayed_final_ack_publishes_early: owner {own} OUTPUT_READY {out_ready} "
            f"<= Y txn {omv['txn_id']:#x} remote_write_ack {rack}"
          )
        if wrel is None or int(out_ready) <= int(wrel):
          fail(
            f"delayed_final_ack_publishes_early: owner {own} OUTPUT_READY {out_ready} "
            f"<= Y txn {omv['txn_id']:#x} wait_release {wrel}"
          )
      y_visible_checks.append(
        {
          "owner": f"ctx{own[0]}_gen{own[1]}",
          "txn_id": hex(int(omv["txn_id"])),
          "frame_offset": int(omv["frame_offset"]),
          "l2_offset": int(omv["l2_offset"]),
          "byte_length": int(omv["byte_length"]),
          "last_visible_store": lvs,
          "submit": sub,
          "local_close": lcl,
          "remote_write_ack": rack,
          "wait_release": wrel,
          "output_ready": out_ready,
        }
      )
      # Y buffer reuse check: any later outbound move sharing Frame span or later store to span.
      o_lo = int(omv["frame_offset"])
      o_hi = o_lo + int(omv["byte_length"])
      later_reuse_mv = next(
        (
          m2
          for m2 in omvs[idx_o + 1 :]
          if _v4_spans_overlap(
            o_lo, o_hi, int(m2["frame_offset"]), int(m2["frame_offset"]) + int(m2["byte_length"])
          )
        ),
        None,
      )
      if later_reuse_mv is not None or omv["first_reuse_store"] is not None:
        fst = omv["first_reuse_store"]
        if fst is not None:
          if lcl is not None and int(fst) <= int(lcl):
            fail(f"y_reuse_before_local_close: owner {own} new store {fst} <= old Y local_close {lcl}")
          if wrel is not None and int(fst) <= int(wrel):
            fail(f"y_reuse_before_wait_release: owner {own} new store {fst} <= old Y wait_release {wrel}")
        y_reuse_checks.append(
          {
            "owner": f"ctx{own[0]}_gen{own[1]}",
            "frame_offset": o_lo,
            "old_txn": hex(int(omv["txn_id"])),
            "old_local_close": lcl,
            "old_wait_release": wrel,
            "new_first_store": fst,
            "new_txn": hex(int(later_reuse_mv["txn_id"])) if later_reuse_mv is not None else None,
          }
        )

  # 6d. AM0 preemption guard (delayed_drain_c2_preempts_am0) & END_SCOPE dimension (P1-05).
  end_scope_records: list[dict[str, Any]] = []
  am0_reopen_safe_by_owner_slot: dict[tuple[tuple[int, int], int], bool] = {}
  for own in sorted(known_owners):
    s_meta = meta_by_slot[slot_by_owner[own]]
    by_slot: dict[int, dict[int, int]] = defaultdict(dict)
    for ch_id, cm in s_meta["chains"].items():
      by_slot[int(cm["logical_slot"])][int(cm["block_pos"])] = ch_id
      ev_id = int(cm["event"])
      w_list = wait_by_event.get((own, ev_id), [])
      c_wait = w_list[0] if w_list else None
      c_end = end_retire_edge.get((own, ch_id))
      # Find related store edge (last visible store to this chain's output Y span).
      rel_store: int | None = None
      for omv in out_moves_by_owner.get(own, ()):
        l2_o = int(omv["l2_offset"])
        if any(lo <= l2_o < hi and pch == ch_id for lo, hi, pch in s_meta["l2_out_to_chain"]):
          rel_store = omv["last_visible_store"]
          break
      if rel_store is not None and c_end is not None and int(rel_store) >= int(c_end):
        fail(
          f"end_scope_violation: owner {own} chain {ch_id} "
          f"last_related_store_visible {rel_store} >= end_retire_edge {c_end}"
        )
      if c_end is not None and c_wait is not None and int(c_wait) < int(c_end):
        fail(
          f"end_scope_violation: owner {own} chain {ch_id} "
          f"wait_release {c_wait} < end_retire_edge {c_end}"
        )
      # Collect disjoint own/peer MFE intervals active across c_end.
      disjoint_own_mfe: list[str] = []
      peer_mfe: list[str] = []
      if c_end is not None:
        for imv in in_moves.values():
          m_end = imv["local_close"]
          if m_end is not None and int(imv["submit_edge"]) < int(c_end) < int(m_end):
            if imv["owner"] == own:
              disjoint_own_mfe.append(f"in:{imv['txn_id']:#x}")
            else:
              peer_mfe.append(f"in:ctx{imv['owner'][0]}:{imv['txn_id']:#x}")
        for omv in out_moves.values():
          m_end = omv["remote_write_ack"] or omv["local_close"]
          if m_end is not None and int(omv["submit_edge"]) < int(c_end) < int(m_end):
            if omv["owner"] == own:
              disjoint_own_mfe.append(f"out:{omv['txn_id']:#x}")
            else:
              peer_mfe.append(f"out:ctx{omv['owner'][0]}:{omv['txn_id']:#x}")
      end_scope_records.append(
        {
          "owner": f"ctx{own[0]}_gen{own[1]}",
          "chain": ch_id,
          "logical_slot": int(cm["logical_slot"]),
          "block_pos": int(cm["block_pos"]),
          "last_related_store_visible": rel_store,
          "end_retire_edge": c_end,
          "chain_wait_release_edge": c_wait,
          "concurrent_disjoint_own_mfe": disjoint_own_mfe,
          "concurrent_peer_mfe": peer_mfe,
        }
      )
    for lslot, bmap in by_slot.items():
      c0 = bmap.get(0)
      c2 = bmap.get(2)
      if c0 is not None and c2 is not None:
        c0_ev = int(s_meta["chains"][c0]["event"])
        c0_waits = wait_by_event.get((own, c0_ev), [])
        c0_wait = c0_waits[0] if c0_waits else None
        c2_open = chain_open_edge.get((own, c2))
        if c0_wait is not None and c2_open is not None and c2_open <= c0_wait:
          fail(
            f"delayed_drain_c2_preempts_am0: owner {own} slot {lslot} "
            f"C2(ch={c2}) chain_open {c2_open} <= C0(ch={c0}) wait_release {c0_wait}"
          )
        am0_reopen_safe_by_owner_slot[(own, lslot)] = bool(
          c0_wait is not None and c2_open is not None and c2_open > c0_wait
        )

  # ---- 7. Per-Instance Honest Capability Report & Gap Attribution ----
  per_instance_report: dict[str, dict[str, Any]] = {}
  missing_instances: list[int] = []
  blockers_for_v4_24: list[dict[str, Any]] = []

  for inst in range(instances):
    stitched_pairs = sorted(
      (e, e + 1) for e in per_inst_lm_only[inst] if (e + 1) in per_inst_md_only[inst]
    ) + sorted((e - 1, e) for e in per_inst_lm_only[inst] if (e - 1) in per_inst_md_only[inst])

    in_shared_triples = [
      rec
      for rec in per_inst_triple_keyed[inst]
      if _v4_edge_in_intervals(shared_intervals, int(rec["edge"]))
      and (
        (g := _v4_find_grant_for_inst(closed_grants, int(rec["edge"]), inst)) is not None
        and g["owner"] == rec["owner_pair"]
        and int(g["phase_generation"]) == int(rec["phase_generation"])
      )
    ]
    in_shared_edges = [int(r["edge"]) for r in in_shared_triples]

    # Determine early_preload_before_open & am0_reopen_safe for this instance's owner/slot.
    op_info = per_inst_owner_phase[inst]
    early_preload_ok = False
    am0_reopen_safe = False
    recycled_group_gen = 0
    inst_lslot: int | None = None
    inst_owner_str: str | None = None
    inst_phase_gen: int | None = None
    if op_info is not None:
      own, pgen = op_info
      inst_owner_str = f"ctx{own[0]}_gen{own[1]}"
      inst_phase_gen = pgen
      s_meta = meta_by_slot[slot_by_owner[own]]
      inst_c2s = [ch for ch in per_inst_slot_chains[inst] if int(s_meta["chains"][ch]["block_pos"]) == 2]
      if inst_c2s:
        c2 = inst_c2s[0]
        inst_lslot = int(s_meta["chains"][c2]["logical_slot"])
        fg2 = int(s_meta["chains"][c2]["first_group"])
        fl_c2 = first_l_edge_by_inst_chain.get((own, inst, c2))
        co_c2 = chain_open_edge.get((own, c2))
        early_preload_ok = bool(fl_c2 is not None and co_c2 is not None and fl_c2 < co_c2)
        am0_reopen_safe = am0_reopen_safe_by_owner_slot.get((own, inst_lslot), False)
        recycled_group_gen = max_group_gen.get((inst, fg2), 0)

    inst_pass = bool(
      len(in_shared_edges) > 0
      and len(per_inst_md[inst]) > 0
      and sorted(observed_banks_by_inst[inst]) == [0, 1]
      and early_preload_ok
      and am0_reopen_safe
      and recycled_group_gen >= 2
    )
    gap_diag: dict[str, Any] | None = None
    if not inst_pass:
      missing_instances.append(inst)
      l_edges = per_inst_l_c2[inst]
      md_edges = per_inst_md[inst]
      closest_gap: int | None = None
      if l_edges and md_edges:
        closest_gap = min(abs(le - me) for le in l_edges for me in md_edges)
      reasons: list[str] = []
      if not shared_intervals:
        reasons.append("empty_shared_full_pool_grant_window")
      if not per_inst_triple[inst]:
        if stitched_pairs:
          reasons.append("adjacent_edges_LM_then_MD_stitched_only")
        else:
          reasons.append("zero_single_edge_triple_lmd")
      elif not in_shared_edges:
        reasons.append("triple_outside_shared_full_pool_grant_window")
      if not per_inst_md[inst]:
        reasons.append("zero_md_overlap")
      if sorted(observed_banks_by_inst[inst]) != [0, 1]:
        reasons.append(f"incomplete_am_banks:{sorted(observed_banks_by_inst[inst])}")
      if not early_preload_ok:
        reasons.append("missing_early_c2_preload_before_open")
      if not am0_reopen_safe:
        reasons.append("am0_reopen_not_verified")
      if recycled_group_gen < 2:
        reasons.append(f"recycled_group_gen_below_2:{recycled_group_gen}")
      gap_diag = {
        "reasons": reasons,
        "l_c2_span": [l_edges[0], l_edges[-1]] if l_edges else None,
        "m_c1_span": [per_inst_m_c1[inst][0], per_inst_m_c1[inst][-1]] if per_inst_m_c1[inst] else None,
        "d_c0_span": [per_inst_d_c0[inst][0], per_inst_d_c0[inst][-1]] if per_inst_d_c0[inst] else None,
        "closest_l_to_md_gap": closest_gap,
        "stitched_adjacent_pairs": stitched_pairs[:8],
        "dominant_stall_bits": dict(per_inst_stall_hist[inst].most_common(5)),
      }
      blockers_for_v4_24.append({"instance": inst, **gap_diag})

    per_instance_report[str(inst)] = {
      "instance": inst,
      "owner": inst_owner_str,
      "phase_generation": inst_phase_gen,
      "logical_slot": inst_lslot,
      "observed_banks": sorted(observed_banks_by_inst[inst]),
      "observed_groups_by_chain": {
        str(ch): sorted(gs)
        for (i_k, ch), gs in sorted(observed_groups_by_inst_chain.items())
        if i_k == inst
      },
      "max_group_generation": {f"g{g}": v for (i_k, g), v in sorted(max_group_gen.items()) if i_k == inst},
      "early_preload_before_open": early_preload_ok,
      "am0_reopen_safe": am0_reopen_safe,
      "diag_zero_or_cancel": per_inst_diag_zero_cancel[inst],
      "l_c2_count": len(per_inst_l_c2[inst]),
      "m_c1_count": len(per_inst_m_c1[inst]),
      "d_c0_count": len(per_inst_d_c0[inst]),
      "lm_edges": per_inst_lm[inst],
      "md_edges": per_inst_md[inst],
      "ld_edges": per_inst_ld[inst],
      "triple_lmd_edges": per_inst_triple[inst],
      "triple_lmd_in_shared_window_edges": in_shared_edges,
      "stitched_adjacent_pairs": stitched_pairs,
      "stall_bits_histogram": dict(per_inst_stall_hist[inst]),
      "per_instance_verdict": "PASS" if inst_pass else "FAIL",
      "gap_diagnosis": gap_diag,
    }

  # Dimension verdicts (strict CONCERN-1: outbound capability requires real frame_read ∩ MAC!)
  l1_ok = all(len(l1_mfe_write_vs_read_edges.get(f"ctx{o[0]}_gen{o[1]}", ())) > 0 for o in known_owners)
  inb_ok = all(len(inbound_mfe_vs_mac_edges.get(f"ctx{o[0]}_gen{o[1]}", ())) > 0 for o in known_owners)
  out_ok = all(
    len(outbound_frame_read_vs_mac_edges.get(f"ctx{o[0]}_gen{o[1]}", ())) > 0 for o in known_owners
  )
  md_ok = all(
    len(per_instance_report[str(i)]["md_edges"]) > 0
    and per_instance_report[str(i)]["observed_banks"] == [0, 1]
    and per_instance_report[str(i)]["am0_reopen_safe"]
    for i in range(instances)
  )
  triple_ok = len(missing_instances) == 0 and len(shared_intervals) > 0

  if not l1_ok:
    blockers_for_v4_24.append(
      {"dimension": "level1_input_double_buffer", "reason": "zero_mfe_write_vs_read"}
    )
  if not inb_ok:
    blockers_for_v4_24.append({"dimension": "bidirectional_mfe", "reason": "zero_inbound_mfe_vs_mac"})
  if not out_ok:
    blockers_for_v4_24.append(
      {"dimension": "bidirectional_mfe", "reason": "zero_outbound_frame_read_vs_mac"}
    )

  capability_verdict = "PASS" if (l1_ok and inb_ok and out_ok and md_ok and triple_ok) else "FAIL"
  return {
    "schema": "cn_cu_v4_pipeline_diag/v1",
    "run": locked_run,
    "tile": tile_id,
    "instances": instances,
    "pool_layout": pool_layout or str(instances),
    "edges_streamed": seen_edges_count,
    "shared_full_pool_grant_window": [list(iv) for iv in shared_intervals],
    "phase_grants": [
      {
        "owner": f"ctx{g['owner'][0]}_gen{g['owner'][1]}",
        "t_open": int(g["t_open"]),
        "t_rel": int(g["t_rel"]),
        "phase_grant_mask": hex(int(g["grant_mask"])),
        "phase_generation": int(g["phase_generation"]),
      }
      for g in closed_grants
    ],
    "level1_input_double_buffer": {
      "verdict": "PASS" if l1_ok else "FAIL",
      "mfe_inbound_vs_l1_read_edges": dict(sorted(l1_mfe_write_vs_read_edges.items())),
      "half_reuse_war_checks": half_reuse_war_checks,
    },
    "bidirectional_mfe": {
      "verdict": "PASS" if (inb_ok and out_ok) else "FAIL",
      "inbound_mfe_vs_mac_edges": dict(sorted(inbound_mfe_vs_mac_edges.items())),
      "outbound_frame_read_vs_mac_edges": dict(sorted(outbound_frame_read_vs_mac_edges.items())),
      "outbound_active_vs_mac_edges_auxiliary": dict(sorted(outbound_active_vs_mac_edges.items())),
      "y_visible_checks": y_visible_checks,
      "y_reuse_checks": y_reuse_checks,
    },
    "per_instance_md": {
      "verdict": "PASS" if md_ok else "FAIL",
      "by_instance": {
        str(i): {
          "md_edges": per_instance_report[str(i)]["md_edges"],
          "observed_banks": per_instance_report[str(i)]["observed_banks"],
          "am0_reopen_safe": per_instance_report[str(i)]["am0_reopen_safe"],
        }
        for i in range(instances)
      },
    },
    "per_instance_triple_lmd": {
      "verdict": "PASS" if triple_ok else "FAIL",
      "by_instance": per_instance_report,
    },
    "end_scope": {"records": end_scope_records},
    "integrity_verdict": "PASS",
    "capability_verdict": capability_verdict,
    "missing_instances": missing_instances,
    "blockers_for_v4_24": blockers_for_v4_24,
  }


def _v4_extract_output_ready_edges(
  passive_dir: Path, owners: set[tuple[int, int]]
) -> dict[tuple[int, int], int]:
  """Extract exact OUTPUT_READY (PHASE_SIGNAL phase==1) DUT edge per owner from boundary.json."""
  bpath = passive_dir / "boundary.json"
  if not bpath.is_file():
    return {}
  journal = json.loads(bpath.read_text(encoding="utf-8"))
  by_tk: dict[tuple[int, ...], tuple[int, int]] = {}
  wpath = passive_dir / "window.json"
  if wpath.is_file():
    win = json.loads(wpath.read_text(encoding="utf-8"))
    for adm in win.get("admissions", ()):
      ow = adm["owner"]
      tk = ow["task_key"]
      tkey = (
        int(tk["launch_generation"]),
        int(tk["root_launch_generation"]),
        int(tk["dispatch_ordinal"]),
        int(tk["task_id"]),
        int(tk["context_handle"]),
      )
      by_tk[tkey] = (int(ow["ctx_slot"]), int(ow["ctx_generation"]))
  out: dict[tuple[int, int], int] = {}
  for msg in journal.get("messages", ()):
    if msg.get("type") != "PHASE_SIGNAL":
      continue
    fields = msg.get("fields", {})
    if fields.get("direction") != "output_ready" and int(fields.get("phase", -1)) != 1:
      continue
    edge = int(msg["edge"])
    tkey = (
      int(fields.get("launch_generation", 0)),
      int(fields.get("root_launch_generation", 0)),
      int(fields.get("dispatch_ordinal", 0)),
      int(fields.get("task_id", 0)),
      int(fields.get("context_handle", 0)),
    )
    own = by_tk.get(tkey)
    if own is not None and own in owners:
      out[own] = edge
  return out


def v4_diagnose_full_pool_pipeline(
  capture_dir: Path,
  *,
  instances: int,
  policies_by_slot: Mapping[str, Mapping[str, Any]],
  slot_by_owner: Mapping[tuple[int, int], str],
  pool_layout: str | None = None,
) -> dict[str, Any]:
  """Stream a cn_cu_v4_onetile/v1 capture directory through v4_diagnose_full_pool_streams."""
  from hardware.coral_nexus.verification.checkers.cu_edges_check import iter_pair_rows
  from hardware.coral_nexus.verification.checkers.cu_v4_probe_check import iter_v4_probe_stream
  from pipeline_validator.cosim.cu_capture import file_sha256

  passive = capture_dir / "passive"
  probe_dir = passive / "probe"
  win = json.loads((passive / "window.json").read_text(encoding="utf-8"))
  last_edge = uint(win["status"]["0"], "posedge_count", 32)
  passive_run = file_sha256(passive / "manifest.json")
  probe_req = json.loads((probe_dir / "request.json").read_text(encoding="utf-8"))
  streams_req = probe_req["streams"]
  out_ready = _v4_extract_output_ready_edges(passive, set(slot_by_owner.keys()))

  return v4_diagnose_full_pool_streams(
    instances=instances,
    policies_by_slot=policies_by_slot,
    slot_by_owner=slot_by_owner,
    edges_rows=iter_pair_rows(passive, win, instances=instances),
    stall_rows=iter_v4_probe_stream(
      probe_dir / "stall_and_am.jsonl",
      stream="stall_and_am",
      request_bounds=streams_req["stall_and_am"],
      run=passive_run,
      instances=instances,
      last_edge=last_edge,
    ),
    w4_rows=iter_v4_probe_stream(
      probe_dir / "w4_payload.jsonl",
      stream="w4_payload",
      request_bounds=streams_req["w4_payload"],
      run=passive_run,
      instances=instances,
      last_edge=last_edge,
    ),
    mfe_rows=iter_v4_probe_stream(
      probe_dir / "mfe_w6.jsonl",
      stream="mfe_w6",
      request_bounds=streams_req["mfe_w6"],
      run=passive_run,
      instances=instances,
      last_edge=last_edge,
    ),
    w1_rows=iter_v4_probe_stream(
      probe_dir / "w1_budget.jsonl",
      stream="w1_budget",
      request_bounds=streams_req["w1_budget"],
      run=passive_run,
      instances=instances,
      last_edge=last_edge,
    ),
    uce_rows=iter_v4_probe_stream(
      probe_dir / "uce_issue.jsonl",
      stream="uce_issue",
      request_bounds=streams_req["uce_issue"],
      run=passive_run,
      instances=instances,
      last_edge=last_edge,
    ),
    expected_run=passive_run,
    tile_id=0,
    output_ready_by_owner=out_ready,
    pool_layout=pool_layout,
  )


def v4_evaluate_delay_control(
  control_kind: str,
  *,
  baseline_metrics: Mapping[str, Any],
  delayed_metrics: Mapping[str, Any],
  min_shift: int = 80,
) -> dict[str, Any]:
  """Verify strict two-sided non-vacuous causality for V4-22 Controls A-H (CONCERN-R2-1)."""
  if control_kind == "hold_read_a0":
    b_lrc = int(baseline_metrics["a0_last_reader_close"])
    d_lrc = int(delayed_metrics["a0_last_reader_close"])
    b_ffw = int(baseline_metrics["a2_first_frame_write"])
    d_sub = int(delayed_metrics["a2_submit"])
    d_ffw = int(delayed_metrics["a2_first_frame_write"])
    lrc_shift = d_lrc - b_lrc
    ffw_shift = d_ffw - b_ffw
    if lrc_shift < min_shift:
      fail(f"Control A (hold_read): a0_last_reader_close shift {lrc_shift} < {min_shift}")
    if ffw_shift < min_shift:
      fail(f"Control A (hold_read): a2_first_frame_write shift {ffw_shift} < {min_shift}")
    if not (d_lrc < d_ffw and d_sub < d_ffw):
      fail(f"Control A (hold_read): expected max(lrc={d_lrc}, a2_submit={d_sub}) < a2_ffw({d_ffw})")
    return {
      "control": control_kind,
      "verdict": "PASS",
      "lrc_shift": lrc_shift,
      "ffw_shift": ffw_shift,
      "lrc": d_lrc,
      "a2_submit": d_sub,
      "a2_ffw": d_ffw,
    }

  if control_kind == "hold_consume_c0_mac":
    b_rel = int(baseline_metrics["c0_operand_release"])
    d_rel = int(delayed_metrics["c0_operand_release"])
    b_fl = int(baseline_metrics["c2_first_l"])
    d_fl = int(delayed_metrics["c2_first_l"])
    shift = d_rel - b_rel
    fl_shift = d_fl - b_fl
    if shift < min_shift:
      fail(f"Control B (hold_consume MAC): c0_operand_release shift {shift} < {min_shift}")
    if fl_shift < min_shift:
      fail(f"Control B (hold_consume MAC): c2_first_l shift {fl_shift} < {min_shift}")
    if not (d_rel < d_fl):
      fail(f"Control B (hold_consume MAC): expected c0_release({d_rel}) < c2_first_l({d_fl})")
    return {
      "control": control_kind,
      "verdict": "PASS",
      "shift": shift,
      "c2_first_l_shift": fl_shift,
      "c0_rel": d_rel,
      "c2_first_l": d_fl,
    }

  if control_kind == "hold_consume_c0_drain":
    b_dur = int(baseline_metrics["c0_drain_duration"])
    d_dur = int(delayed_metrics["c0_drain_duration"])
    d_md = int(delayed_metrics["md_edges_count"])
    c0_w = int(delayed_metrics["c0_wait_release"])
    c2_o = int(delayed_metrics["c2_chain_open"])
    shift = d_dur - b_dur
    if shift < min_shift:
      fail(f"Control C (hold_consume drain): drain duration shift {shift} < {min_shift}")
    if d_md <= 0:
      fail("Control C (hold_consume drain): expected C1 M(C1) ∩ D(C0) progress during held drain")
    if not (c0_w < c2_o):
      fail(f"Control C (hold_consume drain): C2 chain_open({c2_o}) <= C0 wait_release({c0_w})")
    return {"control": control_kind, "verdict": "PASS", "shift": shift, "md_edges_count": d_md}

  if control_kind == "hold_write_y0":
    b_st = int(baseline_metrics["y0_last_visible_store"])
    d_st = int(delayed_metrics["y0_last_visible_store"])
    c0_e = int(delayed_metrics["c0_end_retire"])
    c0_w = int(delayed_metrics["c0_wait_release"])
    c2_o = int(delayed_metrics["c2_chain_open"])
    shift = d_st - b_st
    if shift < min_shift:
      fail(f"Control D (hold_write Y0): store visibility shift {shift} < {min_shift}")
    if not (d_st < c0_e < c0_w < c2_o):
      fail(
        f"Control D (hold_write Y0): expected y0_vis({d_st}) < c0_end({c0_e}) "
        f"< c0_wait({c0_w}) < c2_open({c2_o})"
      )
    return {"control": control_kind, "verdict": "PASS", "shift": shift}

  if control_kind == "delay_write_y0":
    y0_sub = int(delayed_metrics["y0_submit"])
    c1_end = int(delayed_metrics["c1_end_retire"])
    c1_wait = int(delayed_metrics["c1_wait_release"])
    y0_ack = int(delayed_metrics["y0_remote_ack"])
    y0_wait = int(delayed_metrics["y0_wait_release"])
    y2_st = int(delayed_metrics["y2_first_store"])
    last_ack = int(delayed_metrics["last_y_remote_ack"])
    last_wait = int(delayed_metrics["last_y_wait_release"])
    out_rdy = int(delayed_metrics["output_ready"])
    if not (y0_sub < c1_end < c1_wait < y0_ack < y0_wait < y2_st):
      fail(
        f"Control E (delay_write Y0): broken two-sided chain "
        f"y0_sub={y0_sub} c1_end={c1_end} c1_wait={c1_wait} y0_ack={y0_ack} y0_wait={y0_wait} y2_st={y2_st}"
      )
    if not (last_ack < last_wait < out_rdy):
      fail(
        f"Control E (delay_write Y0): broken final Y_VISIBLE "
        f"last_ack={last_ack} last_wait={last_wait} out_rdy={out_rdy}"
      )
    return {"control": control_kind, "verdict": "PASS", "c1_end": c1_end, "y0_ack": y0_ack}

  if control_kind == "delay_write_final_y":
    b_ack = int(baseline_metrics["last_y_remote_ack"])
    d_ack = int(delayed_metrics["last_y_remote_ack"])
    d_wait = int(delayed_metrics["last_y_wait_release"])
    d_rdy = int(delayed_metrics["output_ready"])
    shift = d_ack - b_ack
    if shift < min_shift:
      fail(f"Control F (delay_write final Y): ack shift {shift} < {min_shift}")
    if not (d_ack < d_wait < d_rdy):
      fail(f"Control F (delay_write final Y): expected ack({d_ack}) < wait({d_wait}) < out_ready({d_rdy})")
    return {"control": control_kind, "verdict": "PASS", "shift": shift}

  if control_kind == "delay_read_own_disjoint_a2":
    a2_sub = int(delayed_metrics["a2_submit"])
    c0_end = int(delayed_metrics["c0_end_retire"])
    c0_wait = int(delayed_metrics["c0_wait_release"])
    a2_close = int(delayed_metrics["a2_local_close"])
    if not (a2_sub < c0_end < c0_wait < a2_close):
      fail(
        f"Control G (delay_read own disjoint A2): expected "
        f"a2_sub({a2_sub}) < c0_end({c0_end}) < c0_wait({c0_wait}) < a2_close({a2_close})"
      )
    return {"control": control_kind, "verdict": "PASS", "c0_wait": c0_wait, "a2_close": a2_close}

  if control_kind == "delay_read_peer_move":
    p_sub = int(delayed_metrics["peer_move_submit"])
    c0_end = int(delayed_metrics["own_c0_end_retire"])
    c0_wait = int(delayed_metrics["own_c0_wait_release"])
    p_close = int(delayed_metrics["peer_move_local_close"])
    if not (p_sub < c0_end < c0_wait < p_close):
      fail(
        f"Control H (delay_read peer move): expected "
        f"peer_sub({p_sub}) < c0_end({c0_end}) < c0_wait({c0_wait}) < peer_close({p_close})"
      )
    return {"control": control_kind, "verdict": "PASS", "c0_wait": c0_wait, "peer_close": p_close}

  fail(f"unknown V4-22 delay control kind: {control_kind!r}")
