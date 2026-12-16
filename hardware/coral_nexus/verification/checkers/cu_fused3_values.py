"""Replay the deferred or interleaved three-chain C -> ReLU -> Y data path after pair regrade.

W4 supplies the active read bytes, not the contents of a store. Join stores to
C041 byte enables, then check C by readback and Y by the actual delivered image.
A retirement samples one register word; it is not a full vector observation.
"""

from __future__ import annotations

import hashlib
import struct
from collections.abc import Iterator
from dataclasses import dataclass, replace
from itertools import islice
from pathlib import Path
from typing import TYPE_CHECKING

from hardware.coral_nexus.verification.checkers.cu_ablation_operands import check_operands
from hardware.coral_nexus.verification.checkers.cu_closure import check_success
from hardware.coral_nexus.verification.checkers.cu_edges_check import (
  CaptureError,
  Counts,
  events,
  fail,
  iter_pair_rows,
  owner_key,
  uint,
)
from hardware.coral_nexus.verification.checkers.cu_execution_check import _bind, _missing
from hardware.coral_nexus.verification.checkers.cu_multi_check import _drain_fence, _physical, _window
from hardware.coral_nexus.verification.checkers.cu_multi_program import (
  Chain,
  Parent,
  Phase,
  _modes,
  _Replay,
  bind_phase,
)
from hardware.coral_nexus.verification.checkers.cu_n1_check import _check_services
from hardware.coral_nexus.verification.checkers.cu_pipeline_check import _reference
from hardware.coral_nexus.verification.checkers.cu_workloads_check import (
  _ensure_oracle_path,
  _load_json_strict,
  fused3_full_case,
)
from hardware.coral_nexus.verification.checkers.rvv_at06_check import iter_retirements_raw
from hardware.coral_nexus.verification.checkers.rvv_supply_join import _address, _issues
from hardware.coral_nexus.verification.checkers.rvv_widen_check import (
  _read,
  _writeback,
  check_implementation,
)
from pipeline_validator.cosim.cu_execution import CuProgram
from pipeline_validator.cosim.native_vme_dual import collect_dispatches
from pipeline_validator.execution_ir import launch_descriptors
from pipeline_validator.package import PackageError

if TYPE_CHECKING:
  from hardware.coral_nexus.verification.checkers.cu_workload_run import PreparedRow

_C, _Y, _WIDE, _ZERO = 8192, 6144, 10240, 11264
_BF16, _FP32, _DRAIN = (0xCC8, 8), (0xCD1, 8), (0xCC9, 16)
_TK2 = (0x1C9, 16)  # Matrix vtype and TN, distinct from ordinary vsetivli + VL.
_NARROW = "vfncvtbf16.f.f.w"
_VECTOR = {"vle16.v", "vle32.v", "vse16.v"}
_CARRIED = (2, 4, 6, 26)
_HELPERS = {
  "addi",
  "add",
  "slli",
  "lui",
  "bne",
  "msetmtype",
  "msettn",
  "vsetivli",
  "nexus.cu.action.submit",
  "nexus.cu.chain.select",
  "nexus.cu.chain.end",
  "nexus.event.wait",
  "nexus.phase.signal",
  "nexus.task.ret",
}
_Retired = Iterator[tuple[int, dict[str, int]]]
_Issues = Iterator[tuple[dict, dict[str, list[dict]]]]
_BlockMap = dict[tuple[int, int, int], int]


@dataclass(slots=True)
class _Op:
  row: dict
  form: str
  retired: int
  mode: tuple[int, int]
  addr: int | None
  issue: int = 0
  accepted: int = 0
  closed: int = 0
  written: int = 0
  data: bytes = b""

  @property
  def rd(self) -> int:
    return (self.row["instruction"] >> 7) & 31

  @property
  def rs1(self) -> int:
    return (self.row["instruction"] >> 15) & 31

  @property
  def rs2(self) -> int:
    return (self.row["instruction"] >> 20) & 31


def _instructions(
  replay: _Replay, retired: _Retired, count: int, start: int, stop: int, base: int
) -> list[_Op]:
  regs = {0: 0, 10: base}
  mode = (0, 0)
  ops = []
  for edge, row in islice(retired, count):
    if row["ctx_slot"] or row["ctx_generation"] != replay.phase.grant.context.ctx_generation:
      raise CaptureError("input_error", "foreign fused retirement owner")
    if not start <= edge <= stop:
      fail("retirement outside admitted generation")
    form = replay.accept(row, edge)
    if not form or row["commits_frm"] or row["replace_fflags"] or row["vxsat"] or row["replace_vxsat"]:
      fail("unexpected instruction or rounding/flags configuration")
    flags = uint(row, "fflags", 5)
    if uint(row, "flags_valid", 1) != int(bool(flags)) or (
      flags and form not in ("vtfmm.alt.tvv", _NARROW, "vfmax.vv")
    ):
      fail(f"unexpected flags on {form} at seq {row['op_seq']}")
    word = row["instruction"]
    if form == "vsetivli":
      mode = word >> 20, (word >> 15) & 31
    elif form == "msetmtype":
      mode = (0, 0)
    elif form == "msettn" and mode == (0, 0):
      # Do not infer a load's mode from its eventual consumer. Ordinary
      # vsetivli clears mtype even though _Replay retains the last selector mode.
      if _modes().get((replay.mtype, replay.vtype)) == "BF16-MAC-TK2":
        mode = replay.vtype, replay.tn
    ops.append(_Op(row, form, edge, mode, _address(word, form, regs)))
    rd = row["raw_debug_idx"]
    if 0 < rd < 32:
      regs[rd] = row["scalar_data_low32"]
  replay.finish()
  return ops


def _issue_and_stores(ops: list[_Op], issues: _Issues, first: int, stop: int, start: int) -> None:
  # C041 issue lanes have no generation. Split only at the authenticated W1
  # boundary, replay *every* issue against that generation, then match its
  # tagged scalar completions and physical vector stores in their own windows.
  issued = 0
  for dense, sparse in islice(issues, stop - first + 1):
    edge = dense["edge"]
    for lane in events(dense, "lanes"):
      if not (uint(lane, "valid", 1) and uint(lane, "ready", 1)):
        continue
      if uint(dense, "issue_ctx", 1) or issued >= len(ops) or uint(lane, "op_seq", 32) != issued:
        fail(f"foreign or out-of-order C041 issue at {edge}")
      op = ops[issued]
      if (
        not start <= edge < op.retired
        or uint(lane, "pc", 32) != op.row["pc"]
        or uint(lane, "inst", 32) != op.row["instruction"]
      ):
        fail(f"C041 issue differs from the linked retirement at seq {issued}")
      op.issue = edge
      issued += 1
    completions = sparse.get("store_completion_delivered", [])
    if sparse.get("store_completion_source", []) != completions:
      fail("scalar store completion changed before delivery")
    for vector, records in ((False, completions), (True, sparse.get("rvv_frame_store", []))):
      for store in records:
        seq = store["op_seq"]
        if seq >= issued:
          fail("store before issue")
        op = ops[seq]
        if (
          store["ctx_slot"] != op.row["ctx_slot"]
          or store["ctx_generation"] != op.row["ctx_generation"]
          or store["subop_id"]
        ):
          raise CaptureError("input_error", "foreign C041 store owner")
        if op.form != ("vse16.v" if vector else "sw") or op.written or edge > op.retired:
          fail("unexpected, late or repeated store")
        op.written = edge
        if vector:
          _store_bytes(op, store)
  if issued != len(ops):
    _missing("incomplete fused C041 issue stream")


def _store_bytes(op: _Op, store: dict) -> None:
  size = 32 if op.mode == _DRAIN else 16
  if (
    op.addr is None
    or op.addr % size
    or store["pc"] != op.row["pc"]
    or store["addr"] != op.addr & ~31
    or store["enables"] != ((1 << size) - 1) << (op.addr & 31)
  ):
    fail("wrong active C or Y store bytes")


def _load_bytes(op: _Op, response: dict) -> bytes:
  size = 16 if op.form == "vle16.v" and op.mode == _BF16 else 32
  if op.addr is None or op.addr % size:
    fail("invalid fused load address")
  words = response["data"]
  if (
    not isinstance(words, list)
    or len(words) != 8
    or any(type(x) is not int or not 0 <= x < 1 << 32 for x in words)
  ):
    _missing("malformed W4 read payload")
  beat = {
    "mask": ((1 << size) - 1) << (op.addr & 31),
    "reply_mask": uint(response, "mask", 32),
    "reply_data": words,
    "reply_edge": op.closed,
  }
  data = _read(beat, size)
  upper = int.from_bytes(data[16:20], "little") if size == 32 else None
  _writeback(op.row, int.from_bytes(data[:4], "little"), 0, upper=upper)
  return data


def _memory(ops: list[_Op], common: list[dict], facts: dict, supply: dict | None) -> None:
  for beat in facts["vectors"]:
    op = ops[beat["op_seq"]]
    if (
      op.addr is None
      or op.form not in _VECTOR
      or op.accepted
      or beat["address"] != op.addr & ~31
      or beat["length"] != 32
      or beat["subop"]
      or beat["write"] != int(op.form == "vse16.v")
      or not op.issue <= beat["accepted"] < beat["closed"] <= op.retired
    ):
      fail("wrong W4 vector span, instruction or lifetime")
    op.accepted, op.closed = beat["accepted"], beat["closed"]
    if beat["write"]:
      if not op.accepted <= op.written <= op.closed:
        fail("C041 vector store outside its W4 transaction")
    else:
      op.data = _load_bytes(op, common[op.closed - common[0]["edge"]]["vector"])
  for op in ops:
    if op.form in _VECTOR and not op.closed:
      _missing("missing fused W4 vector transaction")
    if op.form == "sw" and not op.written:
      _missing("missing fused scalar completion")
  if supply is None:
    return
  # The single-generation sidecar is additional evidence, never a substitute
  # for a missing CU response. No supply fields are synthesized for warm runs.
  for vector, name in ((True, "vectors"), (False, "scalars")):
    pending = {op.row["op_seq"] for op in ops if op.addr is not None and (op.form in _VECTOR) == vector}
    for beat in events(supply, name):
      seq = beat["seq"]
      if seq not in pending:
        fail("duplicate or foreign cold memory transaction")
      pending.remove(seq)
      op = ops[seq]
      if (beat["ctx"], beat["gen"], beat["sub"], beat["pc"]) != (
        op.row["ctx_slot"],
        op.row["ctx_generation"],
        0,
        op.row["pc"],
      ):
        raise CaptureError("input_error", "cold supply differs from the retired owner")
      if beat["issue_edge"] != op.issue or beat["write"] != int(op.form in ("sw", "vse16.v")):
        fail("cold supply issue or direction mismatch")
      if vector:
        reply = common[op.closed - common[0]["edge"]]["vector"]
        size = len(op.data) or (32 if op.mode == _DRAIN else 16)
        if (
          op.addr is None
          or beat["addr"] != op.addr & ~31
          or beat["mask"] != ((1 << size) - 1) << (op.addr & 31)
          or (beat["launch_edge"], beat["reply_edge"]) != (op.accepted, op.closed)
          or (
            not beat["write"] and (beat["reply_mask"], beat["reply_data"]) != (reply["mask"], reply["data"])
          )
        ):
          fail("cold supply differs from W4 vector data or lifetime")
      elif (
        beat["addr"] != op.addr
        or beat["bytes"] != (4 if op.form == "sw" else 2)
        or not op.issue <= beat["launch_edge"] < beat["reply_edge"] <= op.retired
        or (op.form == "sw" and op.written != beat["reply_edge"])
      ):
        fail("cold scalar address, size or completion mismatch")
    if pending:
      _missing(f"missing cold {name} evidence")


def _drain(chain: Chain, ops: list[_Op], block: int, base: int) -> tuple[bytes, dict]:
  from bitwise_rvv_fp32 import vfncvtbf16_f_f_w

  case = fused3_full_case()
  start = block * 1024
  a, b = (case.inputs[k][start : start + 1024] for k in ("A", "B"))
  tile, flags, _, _, _ = _reference(a, b, 16)
  macs = [p for p in chain.parents if p.matrix.step == "mac"]
  retired_flags = tuple(ops[p.matrix.op_seq].row["fflags"] for p in macs)
  if tuple(p.flags for p in macs) != flags or retired_flags != flags:
    fail(f"TK2 flags disagree with C047 on block {block}")
  rows = [p for p in chain.parents if p.matrix.step == "drain"]
  if [p.matrix.drain_row for p in rows] != list(range(16)):
    fail(f"missing or out-of-order FP32 drain rows on block {block}")
  c = bytearray()
  fp32 = hashlib.sha256()
  drain_flags = 0
  for i, parent in enumerate(rows):
    words = chain.drain_words[i]
    if tuple(words) != tile[i]:
      fail(f"FP32 AM drain differs from C047 on block {block} row {i}")
    fp32.update(struct.pack("<16I", *words))
    # The four serialized Zvt writes finish with child 3 (lanes 12..15).
    _writeback(ops[parent.matrix.op_seq].row, words[12], 0)
    if parent.narrow_seq is None or parent.store_seq is None:
      _missing("missing retired AM row conversion or store")
    narrow, store = ops[parent.narrow_seq], ops[parent.store_seq]
    if narrow.mode != _DRAIN or store.mode != _DRAIN or store.addr != base + _C + 512 * block + i * 32:
      fail("wrong drain mode or C row address")
    result = vfncvtbf16_f_f_w(words)
    row = struct.pack("<16H", *result.lanes)
    lo, hi = struct.unpack_from("<I12xI", row)
    _writeback(narrow.row, lo, result.fflags_delta, upper=hi)
    c.extend(row)
    drain_flags |= result.fflags_delta
  if c != case.per_block_c[block] or drain_flags != case.per_block_drain_rvv_flags[block]:
    fail("BF16 C or drain flags differ from the fused reference")
  return bytes(c), {
    "block_id": block,
    "fp32_sha256": fp32.hexdigest(),
    "c_sha256": hashlib.sha256(c).hexdigest(),
    "tk2_flags": list(flags),
    "drain_flags": drain_flags,
    "arithmetic_flags": 0,
    "narrow_flags": 0,
    "stripes": 0,
  }


def _scalar_lane(
  load: _Op, shift: _Op, store: _Op, value: int, addr: int, scratch: int, after: int
) -> None:
  if (
    load.addr != addr
    or store.addr != scratch
    or not load.rd
    or load.row["raw_debug_idx"] != load.rd
    or shift.rs1 != load.rd
    or shift.rs2 != 16
    or not shift.rd
    or shift.row["raw_debug_idx"] != shift.rd
    or store.rs2 != shift.rd
    or load.row["scalar_data_low32"] != value
    or shift.row["scalar_data_low32"] != value << 16
  ):
    fail(f"wrong scalar C halfword, shift or scratch store at {addr:#x}")
  # The independent halfword load can overlap the previous W4 read. Only
  # writing the shared scratch before that response would clobber it.
  if store.issue <= after:
    fail("scratch reuse before prior W4 response")


def _scratch(read: _Op, lanes: tuple[int, ...], addr: int, filled: int) -> None:
  if (
    read.addr != addr
    or read.mode != _FP32
    or read.accepted <= filled
    or read.data != struct.pack("<8I", *(v << 16 for v in lanes))
  ):
    fail("wrong or stale FP32 scratch readback")


def _step(op: _Op, reg: int, addr: int) -> None:
  if (
    op.rd != reg
    or op.rs1 != reg
    or op.row["instruction"] >> 20 != 16
    or op.row["raw_debug_idx"] != reg
    or op.row["scalar_data_low32"] != addr + 16
  ):
    fail("wrong grouped C or Y pointer step")


def _integer(load: _Op, extend: _Op, shift: _Op, lanes: tuple[int, ...]) -> None:
  if (
    load.mode != _BF16
    or extend.mode != _FP32
    or shift.mode != _FP32
    or extend.rs2 != load.rd
    or shift.rs2 != extend.rd
    or shift.rs1 != 16
  ):
    fail("wrong VL/VTYPE, integer widening source or shift amount")
  _writeback(extend.row, lanes[0], 0, upper=lanes[4])
  _writeback(shift.row, lanes[0] << 16, 0, upper=lanes[4] << 16)


def _relu(
  lanes: tuple[int, ...], zero: int, source: int, maximum: _Op, narrow: _Op, store: _Op, y: bytes
) -> tuple[int, int]:
  import rvv_widen

  if (
    maximum.mode != _FP32
    or maximum.rs2 != source
    or maximum.rs1 != zero
    or source == zero
    or narrow.mode != _BF16
    or narrow.rs2 != maximum.rd
    or store.mode != _BF16
    or store.rd != narrow.rd
  ):
    fail("disconnected ReLU source, positive zero, VL/VTYPE or Y producer")
  result = rvv_widen.stripe("relu", lanes, vl=8)
  expected = struct.pack("<8H", *result.output)
  _writeback(maximum.row, result.arithmetic[0], result.arithmetic_flags, upper=result.arithmetic[4])
  _writeback(narrow.row, int.from_bytes(expected[:4], "little"), result.narrow_flags)
  if expected != y:
    fail("delivered Y differs from the active ReLU stripe")
  return result.arithmetic_flags, result.narrow_flags


def _live_group(ops: list[_Op], start: int, stop: int, width: int) -> None:
  """A matching base register is insufficient: a later write may alias just one member."""
  rd = ops[start].rd
  if rd % width or start >= stop:
    fail(f"misaligned or stale vector producer at seq {start}")
  for seq in range(start + 1, stop):
    op = ops[seq]
    if op.form == "vtmv.v.t":
      count = 4
    elif op.form == _NARROW:
      count = 2 if op.mode == _DRAIN else 1
    elif op.form == "vle16.v":
      count = 1 if op.mode == _BF16 else 2
    elif op.form in ("vle32.v", "vzext.vf2", "vsll.vi", "vfmax.vv"):
      count = 2
    else:
      continue
    if op.rd < rd + width and rd < op.rd + count:
      fail(f"overwritten live vector group from seq {start} at seq {seq}")


def _carried_stripe(ops: list[_Op], reg: int, read: _Op, maximum: _Op, narrow: _Op, store: _Op) -> None:
  # _relu checks both max operands and both downstream data dependencies.
  # In a quartet the max replaces its own input, then stays live across
  # the remaining maxima and the preceding stripes' conversions to v24.
  if (
    read.rs1 != 17
    or read.rd != reg
    or maximum.rd != reg
    or narrow.rd != 24
    or store.rs1 != 16
    or any(not (op.row["instruction"] & (1 << 25)) for op in (read, maximum, narrow, store))
  ):
    fail("wrong grouped scratch, in-place ReLU or v24 output register or mask")
  _live_group(ops, read.row["op_seq"], maximum.row["op_seq"], 2)
  _live_group(ops, maximum.row["op_seq"], narrow.row["op_seq"], 2)


def _early_matrix(parents: list[Parent], ops: list[_Op]) -> set[int]:
  """Only these bound instructions may interrupt ordinary scalar/VRF postprocessing."""
  matrix = set()
  for parent in parents:
    seq = parent.matrix.op_seq
    matrix.add(seq)
    for source in parent.sources:
      load = ops[source]
      if (
        parent.matrix.step != "mac"
        or source in matrix
        or load.form != "vle16.v"
        or load.mode != _TK2
        or not load.row["instruction"] & (1 << 25)
        or len(load.data) != 32
      ):
        fail(f"invalid or reused TK2 source at seq {source}")
      _live_group(ops, source, seq, 2)
      matrix.add(source)
    if parent.matrix.step == "drain":
      if parent.narrow_seq is None or parent.store_seq is None:
        _missing("missing retired AM row conversion or store")
      _live_group(ops, seq, parent.narrow_seq, 4)
      _live_group(ops, parent.narrow_seq, parent.store_seq, 2)
      matrix.update((parent.narrow_seq, parent.store_seq))
  return matrix


def _next_post(ops: list[_Op], cursor: int, matrix: set[int], form: str | None) -> int:
  # A TK2 operand and an ordinary C read have the same opcode. Resolve
  # membership by the bound producer *before* looking for the next stripe.
  while cursor < len(ops):
    if cursor not in matrix:
      op = ops[cursor]
      if op.form == form:
        if form == "vle16.v" and op.mode != _BF16:
          fail(f"unclaimed non-C VLE16 at seq {cursor}")
        break
      if op.form not in _HELPERS:
        fail(f"unclaimed interleaved {op.form} at seq {cursor}")
    cursor += 1
  return cursor


def _combined_pair(ops: list[_Op], macs: list[Parent], start: int, read: int, pair: int) -> None:
  # All eight sources and both consumers must belong to this interval,
  # not merely have retired before some later C stripe in the same block.
  first, second = macs[pair], macs[pair + 1]
  if (
    min(first.sources) < start
    or max(first.sources) >= min(second.sources)
    or not max(second.sources) < first.matrix.op_seq < second.matrix.op_seq == read - 2
    or ops[read - 1].form != "vsetivli"
    or ops[read - 1].rd
    or ops[read - 1].mode != _BF16
  ):
    fail("combined C stripe missing its next-chain TK2 pair or e16 restore")


def _after_wait(chain: Chain, wait: dict) -> int:
  # A parked WAIT can retire before publication. Neither event alone permits C access.
  if wait["action"] != chain.entry or chain.end_seq is None or chain.end_seq >= wait["op_seq"]:
    fail("early stripe has no matching chain END and WAIT")
  return max(wait["retired"], wait["success"])


def _before_drain(store: _Op, following: Chain) -> None:
  first = next(p.matrix.op_seq for p in following.parents if p.matrix.step == "drain")
  if store.row["op_seq"] >= first or store.closed >= min(following.drain_edges):
    fail("early stripes did not finish before the next chain drain")


def _post(
  phase: Phase,
  ops: list[_Op],
  base: int,
  move: dict,
  output: bytes,
  integer: bool,
  owners: _BlockMap,
  *,
  early: bool,
) -> list[dict]:
  case = fused3_full_case()
  if len(output) != 1536 or move["frame_offset"] != _Y or move["length"] != len(output):
    fail("wrong three-block Y extent")
  waits = [phase.waits[i] for i in (3, 6, 9)]
  if early:
    matrix = _early_matrix(phase.parents, ops)
    ready = _after_wait(phase.chains[0], waits[0])
    cursor = 0
  else:
    ready = max(max(w["success"], w["retired"]) for w in waits)
    cursor = waits[-1]["op_seq"] + 1

  def advance(form: str | None) -> None:
    nonlocal cursor
    cursor = _next_post(ops, cursor, matrix, form)

  def take(form: str) -> _Op:
    nonlocal cursor
    if cursor >= move["op_seq"] or ops[cursor].form != form or (early and cursor in matrix):
      schedule = "early" if early else "deferred"
      fail(f"expected {schedule} {form} at seq {cursor}")
    op = ops[cursor]
    cursor += 1
    if op.issue <= ready:
      if early:
        fail("early postprocessing before own chain WAIT")
      fail("deferred postprocessing before all chain WAITs")
    return op

  def pointers() -> None:
    while ops[cursor].form in ("addi", "add", "slli", "lui"):
      take(ops[cursor].form)

  if early:
    advance("sw")
  else:
    pointers()
  filled = 0
  for lane in range(8):
    sw = take("sw")
    if sw.rs2 or sw.addr != base + _ZERO + lane * 4 or (early and integer and sw.rs1 != 5):
      fail("wrong positive-zero scratch source or address")
    filled = max(filled, sw.written)
  take("vsetivli")
  zero = take("vle32.v")
  if zero.mode != _FP32 or zero.addr != base + _ZERO or zero.accepted <= filled or zero.data != bytes(32):
    fail("missing or stale positive-zero vector")
  if early:
    if zero.rd != 30 or (integer and zero.rs1 != 5):
      fail("early ReLU requires the independent v30:v31 positive-zero group")
    _live_group(ops, zero.row["op_seq"], move["op_seq"], 2)
  else:
    pointers()
  if integer and not early:
    take("vsetivli")
  previous_read = zero.closed
  previous_write = 0
  blocks = []

  def prepare(c: bytes, offset: int, addr: int, grouped: bool) -> tuple[tuple[int, ...], _Op, int]:
    nonlocal previous_read
    lanes = struct.unpack_from("<8H", c, offset)
    if integer:
      read = take("vle16.v")
      if read.addr != addr or read.data != c[offset : offset + 16]:
        fail("active BF16 W4 bytes or address differ from the drained C stripe")
      take("vsetivli")
      extend, shift = take("vzext.vf2"), take("vsll.vi")
      if early and (
        (read.rs1, read.rd, extend.rd, shift.rd) != (15, 2, 4, 6)
        or any(not (op.row["instruction"] & (1 << 25)) for op in (read, extend, shift))
      ):
        fail("wrong combined C pointer, widening registers or mask")
      if zero.rd in (read.rd, extend.rd, shift.rd):
        fail("integer stripe overwrote the positive-zero group")
      _integer(read, extend, shift, lanes)
      source = shift.rd
    else:
      filled = 0
      for lane, value in enumerate(lanes):
        load, shift, sw = take("lhu"), take("slli"), take("sw")
        if grouped and (load.rs1, load.rd, shift.rd, sw.rs1) != (15, 29, 29, 17):
          fail("wrong grouped scalar C, t4 or scratch register")
        _scalar_lane(load, shift, sw, value, addr + 2 * lane, base + _WIDE + 4 * lane, previous_read)
        filled = max(filled, sw.written)
      if early and not grouped:
        advance("vsetivli")
      take("vsetivli")
      read = take("vle32.v")
      _scratch(read, lanes, base + _WIDE, filled)
      if grouped:
        _step(take("addi"), 15, addr)
      elif early:
        if read.rd != 4:
          fail("wrong single-stripe early scratch register")
        if ops[cursor].form != "vfmax.vv":
          # The single carried stripe crosses a TK2 pair before its max.
          advance("vsetivli")
          take("vsetivli")
          _live_group(ops, read.row["op_seq"], cursor, 2)
      source = read.rd
    if read.accepted <= previous_read:
      fail("premature or out-of-order ReLU read")
    # Scratch is reused after this response, not after the eventual Y store.
    previous_read = read.closed
    return lanes, read, source

  # In a quartet the first scratch load writes v2:v3. The single-stripe
  # controls instead load v4:v5, either before or after their TK2 pair.
  quartets = False
  if early and not integer:
    first = next(op for op in islice(ops, cursor, None) if op.form == "vle32.v")
    quartets = first.rd == _CARRIED[0]

  for block in range(3):
    if early and block:
      ready = _after_wait(phase.chains[block], waits[block])
    c, facts = _drain(phase.chains[block], ops, block, base)
    y = output[block * 512 : (block + 1) * 512]
    c_base = base + _C + block * 512
    y_base = base + _Y + block * 512
    paired = quartets and block < 2
    if paired or (early and integer and block < 2):
      macs = [p for p in phase.chains[block + 1].parents if p.matrix.step == "mac"]
    offset = 0
    while offset < 512:
      if early:
        start = max(cursor, waits[block]["op_seq"] + 1)
        advance("vle16.v" if integer else "lhu")
        if integer and block < 2 and offset < 7 * 64 and offset % 64 == 0:
          if block == 1 and offset == 0:
            # C2's first pair was consumed in the common front. Its second
            # is the lone TK2 between WAIT 6 and the seven paired rounds.
            lone = macs[1]
            if min(lone.sources) < start or ops[lone.matrix.op_seq + 1].form != "vsetivli":
              fail("missing standalone C2 TK2 after WAIT 6")
            start = lone.matrix.op_seq + 2
          _combined_pair(ops, macs, start, cursor, 2 + offset // 32)
        if cursor <= waits[block]["op_seq"]:
          fail("early C read before own chain WAIT")
      grouped = paired and offset < 7 * 64
      offsets = range(offset, offset + (64 if grouped else 16), 16)
      inputs = [prepare(c, pos, c_base + pos, grouped) for pos in offsets]
      if grouped:
        # K slices 0 and 1 were consumed before this block's seven rounds.
        # Bind both intervening parents and all eight operand producers to
        # this interval of the *following* chain, not a timing window.
        start = cursor
        advance("vsetivli")
        pair = 2 + offset // 32
        for index in (pair, pair + 1):
          parent = macs[index]
          if not start <= parent.matrix.op_seq < cursor or any(s < start for s in parent.sources):
            fail("grouped FP32 inputs did not cross the next TK2 pair")
        take("vsetivli")
      maxima = [take("vfmax.vv") for _ in offsets]
      take("vsetivli")
      for i, pos in enumerate(offsets):
        lanes, read, source = inputs[i]
        maximum = maxima[i]
        if early and (source % 2 or maximum.rd % 2):
          fail("misaligned early FP32 scratch or ReLU group")
        narrow, store = take(_NARROW), take("vse16.v")
        if grouped:
          _carried_stripe(ops, _CARRIED[i], read, maximum, narrow, store)
          _step(take("addi"), 16, y_base + pos)
        elif early and integer:
          if (maximum.rd, narrow.rd, store.rs1) != (26, 24, 16) or any(
            not (op.row["instruction"] & (1 << 25)) for op in (maximum, narrow, store)
          ):
            fail("wrong combined ReLU group, Y pointer or mask")
          _step(take("addi"), 15, c_base + pos)
          _step(take("addi"), 16, y_base + pos)
        if zero.rd == maximum.rd or narrow.rd in (zero.rd, zero.rd + 1):
          fail("ReLU stripe overwrote the positive-zero group")
        if (
          store.addr != y_base + pos
          or not max(previous_read, previous_write) < store.accepted < store.closed < move["accepted"]
        ):
          fail("premature, out-of-order or misaddressed ReLU access")
        arithmetic, converted = _relu(lanes, zero.rd, source, maximum, narrow, store, y[pos : pos + 16])
        r = maximum.row
        owners[r["ctx_slot"], r["ctx_generation"], r["op_seq"]] = block
        facts["arithmetic_flags"] |= arithmetic
        facts["narrow_flags"] |= converted
        facts["stripes"] += 1
        previous_write = store.closed
      offset = offsets.stop
      if not early:
        pointers()
        take("bne")
    if early and block < 2:
      _before_drain(store, phase.chains[block + 1])
    facts["y_sha256"] = hashlib.sha256(y).hexdigest()
    facts["rvv_flags"] = facts["drain_flags"] | facts["arithmetic_flags"] | facts["narrow_flags"]
    if y != case.per_block_y[block] or facts["rvv_flags"] != case.per_block_rvv_flags[block]:
      fail("fused block Y or RVV flags differ from independent reference")
    blocks.append(facts)
  if early:
    advance(None)
  elif cursor != move["op_seq"]:
    fail("extra work between deferred stripes and MOVE Y")
  return blocks


def _generation(
  item: PreparedRow,
  admission: dict,
  wave: dict,
  rows: list[dict],
  first: int,
  stop: int,
  retired: _Retired,
  issues: _Issues,
  incarnations: dict[str, int],
  previous: dict[int, dict] | None,
  supply: dict | None,
  output: bytes,
  integer: bool,
  owners: _BlockMap,
) -> tuple[list[dict], dict[int, dict]]:
  case = fused3_full_case()
  common = _window(rows, first, stop, 3)
  facts = _check_services(common, [admission], work={0: case.useful_macs}, outcome="done", multi=True)
  kernel = item.images["A"].to_dict()["binding_manifest"]["kernels"][0]
  proof = item.progress["A"]
  moves, _ = _bind(
    facts,
    admission,
    kernel,
    proof["event_incarnations"],
    3,
    1,
    grouped=True,
    stream=True,
    prior_incarnations=incarnations,
  )
  for action in facts["actions"]:
    incarnations[str(action["logical_slot"])] = action["incarnation"]
  ordinal = admission["owner"]["task_key"]["dispatch_ordinal"]
  role = collect_dispatches(item.entry)[ordinal][2]
  program = CuProgram(
    item.target,
    item.release,
    "A",
    item.provider_args["exec_projections"],
    item.hw,
    item.program,
    item.entry,
    tuple(launch_descriptors(role)),
    item.bindings,
  )
  phase = bind_phase(admission, facts["actions"], kernel, program, proof, 3, 1, stream=True)
  replay = _Replay(phase, program, kernel, proof, asymmetric=False)
  base = facts["frame_bases"][0]
  start = wave["admission_edge"]
  ops = _instructions(replay, retired, sum(proof["effective_forms"].values()), start, stop, base)
  _physical(rows, common, {0: phase}, 3, Counts())
  check_success(common, {0: phase}, [admission], facts["actions"], {0: proof}, previous=previous)
  _issue_and_stores(ops, issues, first, stop, start)
  _memory(ops, common, facts, supply)
  combined = item.row.programs == ("cu_fused3_combined_n3",)
  early = combined or item.row.programs == ("cu_fused3_early_n3",)
  # _Replay records *all* VLE16s. Only the producers actually consumed by a
  # TK2 parent belong to the operand replay. Check every remaining load below.
  inputs = {seq: phase.loads[seq] for p in phase.parents for seq in p.sources}
  wait = phase.waits[9]["op_seq"]
  drains = {p.store_seq for p in phase.parents if p.matrix.step == "drain"}
  stores: list[dict] = []
  for beat in facts["vectors"]:
    seq = beat["op_seq"]
    if seq in drains:
      if not beat["write"] or beat["address"] != base + _C + 32 * len(stores):
        fail("out-of-order C row store")
      stores.append({**beat, "offset": beat["address"] - base})
    elif not early and seq <= wait and seq not in inputs:
      fail("out-of-order C row store" if beat["write"] else "non-operand read before final WAIT")
  _drain_fence(stores, phase.chains, start=_C, block_bytes=512, row_bytes=32)
  (move,) = (m for m in moves if not m["inbound"])
  if move["action"] != 10 or (early and integer != combined):
    fail("wrong fused output action or early widening implementation")
  if not early and any(
    op.form in ("lhu", "sw", "vfmax.vv", "vzext.vf2", "vsll.vi") and not wait < seq < move["op_seq"]
    for seq, op in enumerate(ops)
  ):
    fail("postprocessing outside deferred WAIT9 -> MOVE Y interval")
  result = _post(phase, ops, base, move, output, integer, owners, early=early)
  # _sources assumes that all pre-release reads are TK2 loads. Only after
  # accounting for every other transaction, project the real matrix reads.
  operands = [v for v in facts["vectors"] if v["write"] or v["op_seq"] in inputs]
  check_operands(
    rows=rows,
    common=common,
    phase=replace(phase, loads=inputs),
    case=case,
    moves=moves,
    facts={**facts, "vectors": operands},
    kernel=kernel,
    groups=(0, 1, 0),
    single_half=False,
  )
  tail = {s["ctx_slot"]: s for s in common[-1]["closure"] if s["stage"] == "state" and not s["ctx_slot"]}
  return result, tail


def check_values(
  item: PreparedRow, passive: Path, report: dict, *, integer: bool, supply: dict | None
) -> tuple[dict, _BlockMap]:
  """Validate each owner, but count only the measured wave. Input report is from regrade_workload_pair."""
  try:
    _ensure_oracle_path()
    check_implementation(item.images["A"].text, integer)
    warm = item.row.temperature == "warm"
    if (
      (item.row.workload, item.row.name, item.row.variant) != ("fused", "C_fused", "C")
      or item.row.temperature not in ("cold", "warm")
      or len(item.row.programs) != 1
      or any(w.slot != "A" or w.ctx or w.case != fused3_full_case() for w in item.row.waves)
      or warm != (supply is None)
    ):
      raise CaptureError("input_error", "expected original fused C with cold-only supply")
    window = _load_json_strict(passive / "window.json")
    admissions = events(window, "admissions")
    waves = events(report, "wave_windows")
    if not len(waves) == len(admissions) == len(item.row.waves) == 1 + int(warm):
      _missing("missing fused generation")
    first = uint(window, "first_edge")
    last = uint(window["status"]["0"], "posedge_count")
    if first != 1 or (supply is not None and supply["observation_edges"] != last):
      raise CaptureError("input_error", "inconsistent fused observation windows")
    rows = iter_pair_rows(passive, window, instances=3)
    retired = iter_retirements_raw(passive / "retirements.jsonl", first_edge=first, last_edge=last)
    issues = _issues(passive / "probe/issue_raw.jsonl", last)
    owners: _BlockMap = {}
    incarnations: dict[str, int] = {}
    previous = None
    for i, (adm, wave, spec) in enumerate(zip(admissions, waves, item.row.waves, strict=True)):
      key = owner_key(adm["owner"])
      stop = waves[i + 1]["admission_edge"] - 1 if i + 1 < len(waves) else last
      if (
        key[:2] != (0, 0)
        or key[5] != i
        or key[1:3] != (wave["ctx_slot"], wave["ctx_generation"])
        or wave["wave_id"] != spec.wave_id
        or wave["warmup"] != spec.warmup
        or spec.warmup != (i + 1 < len(waves))
        or not first <= wave["admission_edge"] < wave["final_l2_ack_edge"] < stop
      ):
        raise CaptureError("input_error", "fused wave does not match its admitted generation")
      blocks, previous = _generation(
        item,
        adm,
        wave,
        list(islice(rows, 3 * (stop - first + 1))),
        first,
        stop,
        retired,
        issues,
        incarnations,
        previous,
        supply,
        (passive / f"{spec.wave_id}.bin").read_bytes(),
        integer,
        owners,
      )
      first = stop + 1
    if next(rows, None) is not None or next(retired, None) is not None or next(issues, None) is not None:
      fail("extra physical, retired or issue work")
    if len(owners) != 96 * len(waves):
      fail("incomplete or aliased ReLU parent identities")
    return {"blocks": blocks, "priming_checked": int(warm)}, owners
  except CaptureError:
    raise
  except PackageError as exc:
    raise CaptureError("input_error", f"invalid fused program: {exc}") from exc
  except (OSError, KeyError, IndexError, AttributeError, TypeError, ValueError, StopIteration) as exc:
    raise CaptureError("INCOMPLETE", f"missing or malformed fused evidence: {exc}") from exc
