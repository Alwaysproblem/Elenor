"""Join W4 and W3 transfers to independent VLE and matrix parents.

T009 checks a previously authenticated three-block pipeline. R5 instead
replays the actual grant, bank and full-tag parent stream for variable-K
slices, retaining the two independent input lifetimes at each boundary.
"""

from __future__ import annotations

import hashlib
import struct
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field
from functools import lru_cache
from itertools import pairwise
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
      or any(
        data[first + j] != bf16[offset + 2 * j] | (bf16[offset + 2 * j + 1] << 16) for j in range(4)
      )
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
  phase: Phase,
  case: Any,
  inputs: dict,
  facts: dict,
  common: list[dict],
  output: bytes,
  stripes: list[dict],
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


def _first_level(
  inputs: dict, lines: dict[int, _Line], *, required: bool
) -> tuple[set[int], list[int]]:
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
  lines, steps, halves, numeric = _preloads(
    phase, case, inputs, facts, common, case.outputs["Y"], stripes
  )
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
          parent.tag is not None or key[2] <= previous.get(ctx, -1)
          or not uint(item, "armed", 1) or uint(item, "operation") != parent.operation
          or uint(item, "operand_group") != 0  # v3 has no static group selector
          or uint(item, "instance_mask") != 1 << b.instance or uint(item, "am_bank") != b.bank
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
          parent.tag != tag or parent.checked or not parent.accepted < edge <= parent.retired
          or not uint(item, "accepted", 1) or uint(item, "mt_index") != matrix.mt
          or not mode or mode["name"] != matrix.mode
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
      (resident is not None and resident is not part) or part.released
      or uint(item, "side") != line.side or uint(item, "row") != line.row
      or uint(item, "move_key") != line.move or uint(item, "op_seq") != line.seq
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
      uint(item, "word") != index or uint(item, "valid_bytes") != min(4, line.width - 4 * index)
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
        chain is None or chain.binding != b or chain.ended or not chain.parents[0].vmert
        or pipe.draining is chain or parent.vmert or parent.pushed != parent.children
        or blocks & (1 << block) or parent.strips[block] != strip or uint(pe, "mt_index") != 4 * b.bank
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
        load and load.chain is part.chain and load.proof["slice_index"] == part.proof["slice_index"] + 1
        and load.proof["operand_group"] != part.proof["operand_group"]
      ):
        hits[chain.entry["move_key"]].setdefault(edge, {
          "edge": edge, "row_index": index, "line": index + 2, "L": 0, "compute": pos,
          "load_slice": load.proof["slice_index"], "mac_slice": part.proof["slice_index"],
        })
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
        tag != head or uint(item, "move_key") != part.chain.entry["move_key"]
        or any(pipe.rs[j] != (tag, j) for j in range(4))
      ):
        fail("R5 operand event does not match RS head")
      if stage == "hold":
        resident = self.live[g]
        if (
          parent.strips[0] or uint(item, "step") != ((resident.consumed if resident else 0) & 31)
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
          if not isinstance(data, list) or len(data) != 16 or any(
            type(w) is not int or not 0 <= w < 1 << 32 for w in data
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
        uint(row, "conflict", 1) or not isinstance(row["chains"], list) or len(row["chains"]) != 2
        or len(words) != (uint(row, "d_valid", 1) & uint(row, "d_ready", 1))
      ):
        fail("conflicting R5 bank or drain handshake")
      if p not in leases:
        if (
          any(row[k] is not None for k in ("owner", "phase_generation", "logical_slot"))
          or any(x is not None for x in row["chains"]) or busy & (1 << p) or uint(row, "bank_live")
          or pipeline or row["d_valid"] or uint(row, "l_fire", 1)
          or any(events(row, k) for k in ("compute", "L", "operand"))
        ):
          fail("ungranted R5 instance claims work or routing")
        continue
      owner, grant, slot = leases[p]
      closing = releases[grant] == edge
      if (
        owner_key(row["owner"]) != owner or uint(row, "logical_slot") != slot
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
          if pipe.draining is not chain or not pipe.closed() or any(
            sent != 4 for sent in pipe.sent[:len(chain.drain_words)]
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
        slices.append({
          "slice_index": s["slice_index"], "operand_group": s["operand_group"],
          "group_generation": part.generation, "logical_generation": s["group_generation"],
          "k_begin": s["k_begin"], "k_end": s["k_end"], "l_fires": part.fires,
          "first_fill": min(line.closed for line in part.loads.values()),
          "last_word": max(line.written for line in part.loads.values()),
          "consume": [p.final_leading_strip for p in part.steps],
          "vmert": [p.vmert for p in part.steps], "tags": [p.tag for p in part.steps],
          "release": part.released,
        })
      chains.append({
        "ctx_slot": b.grant.context.ctx_slot, "ctx_generation": b.grant.context.ctx_generation,
        "logical_chain": b.chain, "incarnation": b.incarnation, "logical_slot": b.logical_slot,
        "instance": b.instance, "phase_generation": b.grant.phase_generation, "am_bank": b.bank,
        "move_key": key, "slices": slices, "mac_steps": sum(len(p.steps) for p in parts),
        "m_valid_lanes": sum(p.pairs for p in chain.parents), "l_fires": sum(p.fires for p in parts),
        "seed": chain.parents[0].vmert, "drain_rows": len(chain.drain_words),
        "common_edges": list(hits[key]), "indexes": list(hits[key].values()),
      })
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


def v4_validate_operand_group(
  policy: dict,
  *,
  chain: int,
  slice_index: int,
  operand_group: int,
) -> int:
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
  stitched_adjacent_pairs = sorted(
    (e, e + 1) for e in lm_only_edges if (e + 1) in md_only_edges
  ) + sorted((e - 1, e) for e in lm_only_edges if (e - 1) in md_only_edges)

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
