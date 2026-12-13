"""T009: join the W4 and W3 transfers to independent VLE and matrix parents.

The caller checks every physical row, including idle and ungranted instances,
and closes the RS, VMERT, drain, store and W6 paths. This pass checks the two
separate input lifetimes and the actual values that crossed each boundary.
"""

from __future__ import annotations

import hashlib
import struct
from dataclasses import dataclass, field
from functools import lru_cache
from itertools import pairwise
from typing import Any

from hardware.coral_nexus.verification.checkers.cu_edges_check import Counts, fail, uint
from hardware.coral_nexus.verification.checkers.cu_execution_check import _missing
from hardware.coral_nexus.verification.checkers.cu_multi_program import Chain, Parent, Phase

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
  case: Any, chain: Chain, macs: list[Parent], inputs: tuple[bytes, ...], output: bytes, stripes: list[dict]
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
    _words(stripes[32 * i + offset // 8], "data", tuple(v << 16 for v in bf16[offset : offset + 8]))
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
    # Each PE operand packs the two BF16 values of a K pair vertically.
    block = item["pe_block"]
    for name, start, size, side in (
      ("a", (block >> 1) * 8 + 2 * item["strip"], 2, 0),
      ("b", (block & 1) * 8, 8, 1),
    ):
      lo, hi = self.lines[side * 2 : side * 2 + 2]
      pairs = tuple(
        ((lo.data[i // 2] >> (16 * (i & 1))) & 0xFFFF)
        | (((hi.data[i // 2] >> (16 * (i & 1))) & 0xFFFF) << 16)
        for i in range(start, start + size)
      )
      _words(item, name, pairs)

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

  def identity(self, item: dict, stage: str) -> int:
    ctx = self.phase.grant.context
    block = uint(item, "block", 6)
    if (
      item.keys() != _FIELDS.get(stage)
      or block not in self.phase.chains
      or uint(item, "ctx_slot", 1) != ctx.ctx_slot
      or uint(item, "ctx_generation", 16) != ctx.ctx_generation
      or uint(item, "phase_generation") != self.phase.grant.phase_generation
      or uint(item, "operand_group", 1) != block % 2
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
    if block in self.released or self.groups.setdefault(block % 2, block) != block:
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
    if self.groups.get(block % 2) != block or any(
      uint(item, key, 32) != self.inputs[block, side]["move_key"] for side, key in enumerate(_SOURCE)
    ):
      fail("operand group read or release with stale source transaction")
    if stage == "consume":
      step.consume(item, edge)
    elif stage == "release":
      if step.index != 15 or not 0 < step.consumed < edge or step.parent.vmert != edge:
        fail("operand release before or after true final VMERT")
      del self.groups[block % 2]
      self.released[block] = edge
    else:
      fail("unexpected operand stage")

  def sample(self, row: dict, index: int) -> None:
    edge = row["edge"]
    self.write(row, index)
    for pos, event in enumerate(row["compute"]):
      step = self.steps[event["tag"]]
      block = step.parent.matrix.binding.chain
      if self.groups.get(block % 2) != block:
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
        if row["l_fire"] or self.released.get(block - 2) == edge:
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
          "group": block % 2,
          "first_fill": min(line.read["closed"] for s in ordered for line in s.lines),
          "ready": [max(line.last_word for line in s.lines) for s in ordered],
          "first_pe": [s.first for s in ordered],
          "consume": [s.consumed for s in ordered],
          "release": self.released[block],
        }
      )
    return reports


def _intersection(
  load: dict, mac: dict, drain: dict, counts: Counts, *, required: bool, am_rotation: bool = False
) -> dict:
  """The keys below are *accepted DUT edges* on this one validated grant."""
  lm, md = load.keys() & mac.keys(), mac.keys() & drain.keys()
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
    if drain[edge] != index or (edge in load and load[edge] != index):
      fail("L/M/D attributed to different raw rows")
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
  lines, steps, halves, numeric = _preloads(
    phase, case, inputs, facts, common, case.outputs[y["name"]], responses[1:]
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
  writes = {edge for s in range(2) for leg in inputs[1, s]["legs"] for edge in leg["beats"]}
  read_edges = {line.read["closed"] for line in lines.values() if line.block == 0}
  first_level = sorted(writes & read_edges)
  if required and not am_rotation and not first_level:
    fail("no C1 MFE write coincides with a real C0 half read response")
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
