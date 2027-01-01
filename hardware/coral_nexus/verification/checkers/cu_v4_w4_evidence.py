"""Shared streaming RTL-exact W4 physical transaction & byte-level evidence verifier (R04/R24).

Reused by BOTH Ex5 (VRF + Stage 2 PRELOAD + alt-layout) and RAW triad (`sw->vle32`, `vse16->lhu`,
`sh->vle16`) without relying on summaries, guessed encodings, hardcoded Frame offsets, or test-case
special-casing. Derives EVERY physical bank, 32 B bank row address, sub-transaction compound, byte
enable/mask, and transaction ID directly from production RTL:
  - Geometry (`c029_params_pkg.sv`): `BANK_COUNT=16`, `BANK_BYTES=65536`, `SYSTEM_RESERVED_BYTES=2048`,
    `DATA_BYTES=32`.
  - Owner Frame placement (`arena_ledger.sv` `HOLD_SCAN`, `tile_ctrl_endpoint.sv`, `launch_ctl.sv`):
    first-fit per-bank `spm_base` aligned to `l1_stripe_bytes`, `FRAME_CPU_BASE=0x10000`, bound to
    admitted full 8-tuple owner and `frame_generation` (`arena_alloc_gen`).
  - Transaction IDs (`lsu_mslot.sv`, `mfe_l1_port.sv`, `cn_v4_probe.inc`):
      * CPU `scalar_req/rsp` & `vec_req/rsp`: `(op_seq << 8) | subop_id`.
      * Scalar bank (`mk_txn`): `{ctx_gen[15:0], op_seq[31:0], ctx_slot[7:0], rid[3:0], 4'b0}`.
      * Vector bank (`v_txn`): `{ctx_gen[15:0], op_seq[31:0], ctx_slot[7:0], v_comp[7:0]}`.
      * MFE bank (`mfe_l1_port.sv`): exact 32-bit wire `txn_id` from `boundary.json` `MEM_REQ`.
  - Physical shadow memory keyed strictly by `(full_owner, frame_generation, bank, bank_byte_addr)`:
    different owners or Frame generations can NEVER share write history, even at identical CPU
    addresses or reused physical banks.
"""

from __future__ import annotations

import json
from collections import deque
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError, fail
from hardware.coral_nexus.verification.checkers.cu_v4_physical_join import parse_uint_or_hex
from hardware.coral_nexus.verification.checkers.cu_v4_probe_check import iter_v4_probe_stream

# Production RTL constants (`c029_params_pkg.sv`, `lsu_mslot.sv`, `launch_ctl.sv`).
BANK_COUNT = 16
BANK_BYTES = 65536
SYSTEM_RESERVED_BYTES = 2048
DATA_BYTES = 32
VEC_BYTES = 32
VEC_PIECES = 4
LSU_CREDIT_CAP = 16
FRAME_CPU_BASE = 0x10000

# Full 8-tuple owner identity:
# (tile_id, ctx_slot, ctx_generation, launch_gen, root_launch_gen, dispatch_ord, task_id, ctx_handle)
OwnerKey = tuple[int, int, int, int, int, int, int, int]

_SCALAR_LOAD_F3: dict[int, tuple[str, int]] = {
  0: ("lb", 1),
  1: ("lh", 2),
  2: ("lw", 4),
  4: ("lbu", 1),
  5: ("lhu", 2),
}
_SCALAR_STORE_F3: dict[int, tuple[str, int]] = {0: ("sb", 1), 1: ("sh", 2), 2: ("sw", 4)}
_VEC_MEM_F3: dict[int, str] = {0: "8", 5: "16", 6: "32"}


def _align_up(value: int, quantum: int) -> int:
  return ((value + quantum - 1) // quantum) * quantum


def _fmt_owner(owner: OwnerKey) -> str:
  return f"tile={owner[0]} ctx={owner[1]} gen={owner[2]} disp={owner[5]} task={owner[6]}"


def parse_full_owner(owner_obj: Any, where: str) -> OwnerKey:
  """Parse full 8-tuple owner identity; reject any missing field or negative value."""
  if not isinstance(owner_obj, Mapping) or not isinstance(owner_obj.get("task_key"), Mapping):
    fail(f"{where}: missing full owner/task_key mapping: {owner_obj!r}")
  tk = owner_obj["task_key"]
  return (
    parse_uint_or_hex(owner_obj.get("tile_id"), f"{where}.tile_id"),
    parse_uint_or_hex(owner_obj.get("ctx_slot"), f"{where}.ctx_slot"),
    parse_uint_or_hex(owner_obj.get("ctx_generation"), f"{where}.ctx_generation"),
    parse_uint_or_hex(tk.get("launch_generation"), f"{where}.launch_generation"),
    parse_uint_or_hex(tk.get("root_launch_generation"), f"{where}.root_launch_generation"),
    parse_uint_or_hex(tk.get("dispatch_ordinal"), f"{where}.dispatch_ordinal"),
    parse_uint_or_hex(tk.get("task_id"), f"{where}.task_id"),
    parse_uint_or_hex(tk.get("context_handle"), f"{where}.context_handle"),
  )


def decode_w4_mem_insn(insn_word: int) -> tuple[str, str, bool, int | None] | None:
  """Decode RV32I scalar or RVV vector memory instruction -> `(name, channel, is_write, width)`."""
  opcode = insn_word & 0x7F
  funct3 = (insn_word >> 12) & 0x7
  if opcode == 0x03:
    spec = _SCALAR_LOAD_F3.get(funct3)
    return (spec[0], "scalar", False, spec[1]) if spec is not None else None
  if opcode == 0x23:
    spec = _SCALAR_STORE_F3.get(funct3)
    return (spec[0], "scalar", True, spec[1]) if spec is not None else None
  if opcode == 0x07:
    suffix = _VEC_MEM_F3.get(funct3)
    return (f"vle{suffix}", "vec", False, None) if suffix is not None else None
  if opcode == 0x27:
    suffix = _VEC_MEM_F3.get(funct3)
    return (f"vse{suffix}", "vec", True, None) if suffix is not None else None
  return None


def decode_req_id(req_id: int) -> tuple[int, int]:
  """Decode `scalar_req/rsp` or `vec_req/rsp` `req_id` = `(op_seq << 8) | subop_id`."""
  return (req_id >> 8, req_id & 0xFF)


def expected_vec_bank_txn(owner: OwnerKey, op_seq: int, comp_idx: int) -> int:
  """Exact `lsu_mslot.sv` vector bank `v_txn` = `{gen16, op_seq[31:0], ctx[7:0], v_comp[7:0]}`."""
  return (
    ((owner[2] & 0xFFFF) << 48)
    | ((op_seq & 0xFFFFFFFF) << 16)
    | ((owner[1] & 0xFF) << 8)
    | (comp_idx & 0xFF)
  )


def match_scalar_bank_txn(bank_req_id: int, owner: OwnerKey, op_seq: int) -> int | None:
  """Validate `lsu_mslot.sv` `mk_txn` = `{gen16, op_seq[31:0], ctx[7:0], rid[3:0], 4'b0}`; return `rid`."""
  if ((bank_req_id >> 48) & 0xFFFF) != (owner[2] & 0xFFFF):
    return None
  if ((bank_req_id >> 16) & 0xFFFFFFFF) != (op_seq & 0xFFFFFFFF):
    return None
  if ((bank_req_id >> 8) & 0xFF) != (owner[1] & 0xFF):
    return None
  if (bank_req_id & 0xF) != 0:
    return None
  return (bank_req_id >> 4) & 0xF


@dataclass(frozen=True, slots=True)
class OwnerFrameSpec:
  owner: OwnerKey
  frame_generation: int
  frame_cpu_base: int
  reserved_bytes: int
  stripe_bytes: int
  spm_base_by_bank: tuple[int, ...]
  per_bank_bytes: int


@dataclass(frozen=True, slots=True)
class MfeBoundaryTxn:
  txn_id: int
  owner: OwnerKey
  frame_generation: int
  is_write: bool
  local_offset: int
  length: int
  body_bytes: bytes


@dataclass(frozen=True, slots=True)
class ExpectedBankBeat:
  compound_idx: int
  bank: int
  row_addr: int
  beat_mask: int
  lane_map: tuple[tuple[int, int], ...]  # ((bank_lane 0..31, req_byte_offset), ...)


@dataclass(frozen=True, slots=True)
class ShadowByte:
  value: int
  bank_write_edge: int
  store_visible_edge: int
  producer_channel: str
  producer_insn: str
  producer_op_seq: int


@dataclass(frozen=True, slots=True)
class W4CompletedTxn:
  owner: OwnerKey
  frame_generation: int
  channel: str  # "scalar" | "vec"
  insn_name: str | None
  op_seq: int
  subop_id: int
  is_write: bool
  cpu_addr: int
  mask: int
  req_edge: int
  bank_first_edge: int
  bank_last_edge: int
  store_vis_edge: int | None
  rsp_edge: int
  payload_bytes: bytes  # scalar: bc bytes; vec: 32 bytes (active lanes valid)
  read_producers: Mapping[int, ShadowByte]  # req_byte_offset -> producer ShadowByte (reads only)
  rsp_row: Mapping[str, Any]


def _expand_segment_beats(
  compound_idx: int, bank: int, seg_addr: int, seg_len: int, poff: int
) -> list[ExpectedBankBeat]:
  """Mirror `l1_bank.sv` `seg_beats` + `beat_en` + `cu_probe_inc.svh` 32 B aligned row address."""
  if not (0 <= bank < BANK_COUNT):
    fail(f"physical bank {bank} out of range [0, {BANK_COUNT})")
  if seg_len <= 0 or seg_addr < SYSTEM_RESERVED_BYTES or seg_addr + seg_len > BANK_BYTES:
    fail(
      f"physical bank segment [{seg_addr}, +{seg_len}) on bank {bank} escapes user SPM "
      f"[{SYSTEM_RESERVED_BYTES}, {BANK_BYTES})"
    )
  n_beats = ((seg_addr % DATA_BYTES) + seg_len + DATA_BYTES - 1) // DATA_BYTES
  base_word = (seg_addr // DATA_BYTES) * DATA_BYTES
  out: list[ExpectedBankBeat] = []
  for k in range(n_beats):
    row_addr = base_word + k * DATA_BYTES
    mask = 0
    lmap: list[tuple[int, int]] = []
    for lane in range(DATA_BYTES):
      ba = row_addr + lane
      if seg_addr <= ba < seg_addr + seg_len:
        mask |= 1 << lane
        lmap.append((lane, poff + (ba - seg_addr)))
    out.append(ExpectedBankBeat(compound_idx, bank, row_addr, mask, tuple(lmap)))
  return out


def derive_scalar_beats(
  frame: OwnerFrameSpec, cpu_addr: int, byte_count: int
) -> tuple[ExpectedBankBeat, ...]:
  """Exact `lsu_mslot.sv` scalar stripe split and `l1_bank.sv` beat expansion."""
  if byte_count not in (1, 2, 4):
    fail(f"illegal scalar byte_count={byte_count} at addr=0x{cpu_addr:x}")
  rel = cpu_addr - frame.frame_cpu_base
  if rel < 0 or rel + byte_count > frame.reserved_bytes:
    fail(
      f"scalar access [0x{cpu_addr:x}, +{byte_count}) escapes owner Frame "
      f"[0x{frame.frame_cpu_base:x}, +{frame.reserved_bytes})"
    )
  out: list[ExpectedBankBeat] = []
  rem = byte_count
  poff = 0
  stripe = frame.stripe_bytes
  spm_base = frame.spm_base_by_bank[0]
  while rem > 0:
    si, pi = divmod(rel, stripe)
    row = si // BANK_COUNT
    run = min(stripe - pi, rem)
    bank = si % BANK_COUNT
    seg_addr = spm_base + row * stripe + pi
    out.extend(_expand_segment_beats(0, bank, seg_addr, run, poff))
    rel += run
    rem -= run
    poff += run
  return tuple(out)


def derive_vector_compounds(
  frame: OwnerFrameSpec, cpu_addr: int, mask: int
) -> tuple[tuple[ExpectedBankBeat, ...], ...]:
  """Exact `lsu_mslot.sv` vector per-lane translation, maximal runs, and `VEC_PIECES` compounds."""
  if (cpu_addr & (DATA_BYTES - 1)) != 0:
    fail(f"misaligned vector addr=0x{cpu_addr:x} (must be 32 B aligned)")
  if mask <= 0 or (mask & ~((1 << VEC_BYTES) - 1)) != 0:
    fail(f"illegal vector byte_mask=0x{mask:x} at addr=0x{cpu_addr:x}")
  stripe = frame.stripe_bytes
  spm_base = frame.spm_base_by_bank[0]
  lanes: list[tuple[int, int, int]] = []
  for b in range(VEC_BYTES):
    if (mask >> b) & 1:
      drel = (cpu_addr + b) - frame.frame_cpu_base
      if drel < 0 or drel >= frame.reserved_bytes:
        fail(
          f"vector byte 0x{cpu_addr + b:x} (lane {b}) escapes owner Frame "
          f"[0x{frame.frame_cpu_base:x}, +{frame.reserved_bytes})"
        )
      dsi, dpi = divmod(drel, stripe)
      bank = dsi % BANK_COUNT
      baddr = spm_base + (dsi // BANK_COUNT) * stripe + dpi
      if baddr >= BANK_BYTES:
        fail(f"vector byte 0x{cpu_addr + b:x} maps past BANK_BYTES ({baddr})")
      lanes.append((b, bank, baddr))
  runs: list[tuple[int, int, int, int]] = []  # (bank, seg_addr, seg_len, poff)
  for b, bank, baddr in lanes:
    if (
      runs and b == runs[-1][3] + runs[-1][2] and bank == runs[-1][0] and baddr == runs[-1][1] + runs[-1][2]
    ):
      rb, ra, rlen, rpoff = runs[-1]
      runs[-1] = (rb, ra, rlen + 1, rpoff)
    else:
      runs.append((bank, baddr, 1, b))
  compounds: list[tuple[ExpectedBankBeat, ...]] = []
  for start in range(0, len(runs), VEC_PIECES):
    comp_idx = start // VEC_PIECES
    cbeats: list[ExpectedBankBeat] = []
    for rb, ra, rlen, rpoff in runs[start : start + VEC_PIECES]:
      cbeats.extend(_expand_segment_beats(comp_idx, rb, ra, rlen, rpoff))
    compounds.append(tuple(cbeats))
  return tuple(compounds)


def derive_mfe_beats(frame: OwnerFrameSpec, local_offset: int, length: int) -> tuple[ExpectedBankBeat, ...]:
  """Exact `mfe_l1_port.sv` stripe split and `l1_bank.sv` beat expansion."""
  if length <= 0 or local_offset < 0 or local_offset + length > frame.reserved_bytes:
    fail(f"MFE local range [{local_offset}, +{length}) escapes owner Frame reserved={frame.reserved_bytes}")
  out: list[ExpectedBankBeat] = []
  p = local_offset
  rem = length
  poff = 0
  stripe = frame.stripe_bytes
  while rem > 0:
    si, pi = divmod(p, stripe)
    row = si // BANK_COUNT
    run = min(stripe - pi, rem)
    bank = si % BANK_COUNT
    seg_addr = frame.spm_base_by_bank[bank] + row * stripe + pi
    out.extend(_expand_segment_beats(0, bank, seg_addr, run, poff))
    p += run
    rem -= run
    poff += run
  return tuple(out)


def derive_owner_frames_and_mfe(
  window: Mapping[str, Any], boundary: Mapping[str, Any]
) -> tuple[dict[tuple[OwnerKey, int], OwnerFrameSpec], dict[int, MfeBoundaryTxn]]:
  """Replay `arena_ledger.sv` on `boundary.json` + `window.json` for owner Frame maps & MFE txns."""
  admitted: dict[tuple[OwnerKey, int], Mapping[str, Any]] = {}
  descs_by_key: dict[tuple[int, int, int, int], tuple[int, int, int]] = {}
  owner_by_ctx_gen_fg: dict[tuple[int, int, int], OwnerKey] = {}
  for adm in window.get("admissions", ()):
    ow = parse_full_owner(adm.get("owner"), "window.admissions.owner")
    fg = parse_uint_or_hex(adm.get("frame_generation"), "window.admissions.frame_generation")
    if fg < 1:
      fail(f"window.admissions invalid frame_generation={fg} for {_fmt_owner(ow)}")
    if (ow, fg) in admitted:
      fail(f"window.admissions duplicate (owner, frame_generation) ({_fmt_owner(ow)}, fgen={fg})")
    admitted[(ow, fg)] = adm
    owner_by_ctx_gen_fg[(ow[1], ow[2], fg)] = ow
    for d in adm.get("bindings", ()):
      bid = int(d["binding_id"])
      descs_by_key[(ow[1], ow[2], fg, bid)] = (
        int(d["frame_offset"]),
        int(d["binding_offset"]),
        int(d["bytes"]),
      )
  if not admitted:
    fail("window.json has zero admissions; cannot derive owner Frame mapping")

  held_by_ctx: dict[int, tuple[list[int], list[int]]] = {}
  pending_commit: dict[int, tuple[tuple[int, int, int, int, int, int, int], int, int, int]] = {}
  active_by_ctx: dict[
    int, tuple[tuple[int, int, int, int, int, int, int], int, int, tuple[int, ...], int]
  ] = {}
  frames: dict[tuple[OwnerKey, int], OwnerFrameSpec] = {}
  mfe_raw: dict[int, dict[str, Any]] = {}

  for msg in boundary.get("messages", ()):
    mtype = str(msg.get("type", ""))
    fields = msg.get("fields")
    if not isinstance(fields, Mapping):
      continue
    if mtype == "TASK_COMMIT":
      c = int(fields["ctx_slot"])
      res = int(fields["l1_reserved_bytes"])
      stripe = int(fields["l1_stripe_bytes"])
      if stripe <= 0 or res <= 0 or (res % BANK_COUNT) != 0:
        fail(f"boundary TASK_COMMIT invalid L1 layout reserved={res} stripe={stripe} on ctx={c}")
      ow_tail = (
        c,
        int(fields["ctx_generation"]),
        int(fields["launch_generation"]),
        int(fields["root_launch_generation"]),
        int(fields["dispatch_ordinal"]),
        int(fields["task_id"]),
        int(fields["context_handle"]),
      )
      pending_commit[int(fields["txn_id"])] = (ow_tail, c, res, stripe)
    elif mtype == "ACK" and fields.get("ack_for_message_type") == "TASK_COMMIT":
      if fields.get("outcome") != "HOLD_READY":
        continue
      tid = int(fields["txn_id"])
      commit = pending_commit.get(tid)
      if commit is None:
        fail(f"boundary HOLD_READY ACK for unknown TASK_COMMIT txn_id={tid}")
      ow_tail, c, res, stripe = commit
      per_bank = res // BANK_COUNT
      starts: list[int] = []
      sizes: list[int] = []
      passes = max(2, len(held_by_ctx) + 1)
      for b in range(BANK_COUNT):
        pbase = b * BANK_BYTES
        cand = _align_up(pbase + SYSTEM_RESERVED_BYTES, stripe) - pbase
        for _ in range(passes):
          bumped = cand
          for ostarts, osizes in held_by_ctx.values():
            s, e = ostarts[b], ostarts[b] + osizes[b]
            if e > s and cand < e and s < cand + per_bank and e > bumped:
              bumped = e
          cand = _align_up(pbase + bumped, stripe) - pbase
        if cand + per_bank > BANK_BYTES:
          fail(f"boundary HOLD_SCAN overflow on ctx={c} bank={b}: [{cand}, +{per_bank})")
        starts.append(cand)
        sizes.append(per_bank)
      held_by_ctx[c] = (starts, sizes)
      active_by_ctx[c] = (ow_tail, res, stripe, tuple(starts), per_bank)
    elif mtype == "ACK" and fields.get("ack_for_message_type") == "TASK_ROLLBACK":
      if fields.get("outcome") == "ACCEPTED":
        tid = int(fields["txn_id"])
        commit = pending_commit.get(tid)
        if commit is not None:
          held_by_ctx.pop(commit[1], None)
          active_by_ctx.pop(commit[1], None)
    elif mtype == "RESOURCE_UPDATE" and int(fields.get("arena_alloc_gen", 0)) > 0:
      c = int(fields["ctx_slot"])
      fgen = int(fields["arena_alloc_gen"])
      tile_id = int(fields.get("tile_id", 0))
      act = active_by_ctx.get(c)
      if act is None:
        fail(f"boundary RESOURCE_UPDATE arena_alloc_gen={fgen} on ctx={c} without active HOLD")
      ow_tail, res, stripe, starts_t, per_bank = act
      ow_ru: OwnerKey = (tile_id, *ow_tail)
      frames[(ow_ru, fgen)] = OwnerFrameSpec(
        owner=ow_ru,
        frame_generation=fgen,
        frame_cpu_base=FRAME_CPU_BASE,
        reserved_bytes=res,
        stripe_bytes=stripe,
        spm_base_by_bank=starts_t,
        per_bank_bytes=per_bank,
      )
    elif mtype == "RETIRE":
      c = int(fields["ctx_slot"])
      held_by_ctx.pop(c, None)
      active_by_ctx.pop(c, None)
    elif mtype == "MEM_REQ":
      tid = int(fields["txn_id"])
      c = int(fields["ctx_slot"])
      g = int(fields["ctx_generation"])
      fg = int(fields["arena_alloc_gen"])
      bid = int(fields["binding_id"])
      ow_m = owner_by_ctx_gen_fg.get((c, g, fg))
      dinfo = descs_by_key.get((c, g, fg, bid))
      if ow_m is None or dinfo is None:
        fail(
          f"boundary MEM_REQ txn_id={tid} references unadmitted (ctx={c}, gen={g}, fgen={fg}, bid={bid})"
        )
      foff, boff_d, dbytes = dinfo
      boff = int(fields["binding_offset"])
      length = int(fields["length"])
      if boff < boff_d or (boff - boff_d) + length > dbytes:
        fail(
          f"boundary MEM_REQ txn_id={tid} binding_offset={boff}+{length} escapes descriptor "
          f"[{boff_d}, +{dbytes})"
        )
      body = bytes.fromhex("".join(str(seg[1]) for seg in msg.get("body", ())))
      mfe_raw[tid] = {
        "owner": ow_m,
        "fg": fg,
        "is_write": int(fields["mem_op"]) == 0,
        "loff": foff + (boff - boff_d),
        "length": length,
        "body": body,
      }
    elif mtype == "MEM_RSP":
      tid = int(fields["txn_id"])
      rec = mfe_raw.get(tid)
      if rec is not None and rec["is_write"]:
        body = bytes.fromhex("".join(str(seg[1]) for seg in msg.get("body", ())))
        if body:
          rec["body"] = body

  for key in admitted:
    if key not in frames:
      fail(f"admitted ({_fmt_owner(key[0])}, fgen={key[1]}) missing boundary TASK_COMMIT/RESOURCE_UPDATE")

  mfe_txns: dict[int, MfeBoundaryTxn] = {}
  for tid, rec in mfe_raw.items():
    body = rec["body"]
    if len(body) != rec["length"]:
      fail(f"boundary MFE txn_id={tid} body length {len(body)} != declared {rec['length']}")
    mfe_txns[tid] = MfeBoundaryTxn(
      txn_id=tid,
      owner=rec["owner"],
      frame_generation=rec["fg"],
      is_write=rec["is_write"],
      local_offset=rec["loff"],
      length=rec["length"],
      body_bytes=body,
    )
  return frames, mfe_txns


def _expected_scalar_ext(raw_bytes: bytes, insn_name: str | None) -> bytes | None:
  if insn_name == "lbu" and len(raw_bytes) == 1:
    return raw_bytes + b"\x00\x00\x00"
  if insn_name == "lb" and len(raw_bytes) == 1:
    fill = b"\xff" if (raw_bytes[0] & 0x80) else b"\x00"
    return raw_bytes + fill * 3
  if insn_name == "lhu" and len(raw_bytes) == 2:
    return raw_bytes + b"\x00\x00"
  if insn_name == "lh" and len(raw_bytes) == 2:
    fill = b"\xff" if (raw_bytes[1] & 0x80) else b"\x00"
    return raw_bytes + fill * 2
  if insn_name == "lw" and len(raw_bytes) == 4:
    return raw_bytes
  return None


@dataclass(slots=True)
class _InflightTxn:
  owner: OwnerKey
  frame_generation: int
  channel: str  # "scalar" | "vec" | "mfe"
  req_id: int
  op_seq: int
  subop_id: int
  is_write: bool
  cpu_addr: int
  mask: int
  byte_count: int  # scalar: 1/2/4; vec: 32; mfe: length
  req_edge: int
  insn_name: str | None
  uce_issue_edge: int | None
  uce_pc: int | None
  write_bytes: bytes
  compounds: tuple[tuple[ExpectedBankBeat, ...], ...]
  comp_idx: int = 0
  beat_idx: int = 0
  delivered_beats: int = 0
  bank_req_id: int | None = None
  scalar_rid: int | None = None
  bank_first_edge: int | None = None
  bank_last_edge: int | None = None
  store_vis_edge: int | None = None
  last_brd_edge: int | None = None
  written_bytes: list[tuple[int, int, int, int]] = field(default_factory=list)
  read_bytes: bytearray = field(default_factory=bytearray)
  read_producers: dict[int, ShadowByte] = field(default_factory=dict)
  mfe_body: bytes = b""

  @property
  def total_beats(self) -> int:
    return sum(len(c) for c in self.compounds)


class W4PhysicalStreamVerifier:
  """Streaming O(in-flight + Frame) verifier for `w4_payload.jsonl` joined with `uce_issue.jsonl`."""

  def __init__(
    self,
    frames: Mapping[tuple[OwnerKey, int], OwnerFrameSpec],
    *,
    mfe_txns: Mapping[int, MfeBoundaryTxn] | None = None,
    require_uce_issue: bool = True,
    on_txn: Callable[[W4CompletedTxn], None] | None = None,
  ) -> None:
    self._frames: dict[tuple[OwnerKey, int], OwnerFrameSpec] = dict(frames)
    self._admitted_fgens: dict[OwnerKey, list[int]] = {}
    for ow, fg in sorted(frames):
      self._admitted_fgens.setdefault(ow, []).append(fg)
    self._mfe_txns: dict[int, MfeBoundaryTxn] = dict(mfe_txns) if mfe_txns is not None else {}
    self._mfe_started: set[int] = set()
    self._mfe_completed: set[int] = set()
    self._require_uce = require_uce_issue
    self._on_txn = on_txn

    # Bounded live UCE memory ops (inserted on stage=="issue", evicted after stage=="retire").
    self._live_uce: dict[tuple[OwnerKey, int], tuple[int, int, str, str, bool, int | None]] = {}
    self._retired_uce: deque[tuple[int, OwnerKey, int]] = deque()

    # Physical shadow memory strictly isolated by (full_owner, frame_generation, bank, bank_byte_addr).
    self._shadow: dict[tuple[OwnerKey, int, int, int], ShadowByte] = {}

    # In-flight transaction tables.
    self._pending_cpu: dict[tuple[OwnerKey, int, str, int], _InflightTxn] = {}
    self._unstarted_scalar_q: dict[tuple[OwnerKey, int], deque[int]] = {}
    self._active_vec_by_frame: dict[tuple[OwnerKey, int], int] = {}
    self._active_bank: dict[tuple[OwnerKey, int, int], _InflightTxn] = {}
    self._active_bank_ctx: dict[int, tuple[OwnerKey, int, int]] = {}
    self._active_scalar_rids: dict[tuple[OwnerKey, int], set[int]] = {}
    self._pending_sv: dict[tuple[OwnerKey, int, int], _InflightTxn] = {}
    self._pending_rd: dict[
      tuple[OwnerKey, int, int], deque[tuple[_InflightTxn, ExpectedBankBeat, int]]
    ] = {}

    self._counts: dict[str, int] = {
      "scalar_writes": 0,
      "scalar_reads": 0,
      "vec_writes": 0,
      "vec_reads": 0,
      "mfe_writes": 0,
      "mfe_reads": 0,
      "pe_consume": 0,
    }

  def observe_uce_row(self, row: Mapping[str, Any]) -> None:
    stage = str(row.get("stage", ""))
    if stage not in ("issue", "retire"):
      return
    ow = parse_full_owner(row.get("owner"), "uce_issue.owner")
    op_seq = int(row["op_seq"])
    edge = int(row["edge"])
    key = (ow, op_seq)
    if stage == "issue":
      insn_word = parse_uint_or_hex(row.get("insn_word"), "uce_issue.insn_word")
      decoded = decode_w4_mem_insn(insn_word)
      if decoded is None:
        return
      if key in self._live_uce:
        fail(f"uce_issue edge {edge}: duplicate memory issue for {_fmt_owner(ow)} op_seq=0x{op_seq:x}")
      pc = parse_uint_or_hex(row.get("pc"), "uce_issue.pc")
      name, ch, is_w, width = decoded
      self._live_uce[key] = (edge, pc, name, ch, is_w, width)
    elif key in self._live_uce:
      self._retired_uce.append((edge, ow, op_seq))

  def _gc_retired_uce(self, cur_edge: int) -> None:
    while self._retired_uce and self._retired_uce[0][0] < cur_edge:
      _, ow, op_seq = self._retired_uce.popleft()
      if not any(k[0] == ow and st.op_seq == op_seq for k, st in self._pending_cpu.items()):
        self._live_uce.pop((ow, op_seq), None)

  def _loc(self, row: Mapping[str, Any], line_no: int | None) -> str:
    seq = row.get("seq")
    edge = row.get("edge")
    pk = row.get("path_kind")
    pos = f"line={line_no}" if line_no is not None else f"seq={seq}"
    return f"w4_payload {pos} edge={edge} {pk}"

  def _require_frame(self, ow: OwnerKey, fgen: int, loc: str) -> OwnerFrameSpec:
    fr = self._frames.get((ow, fgen))
    if fr is None:
      exp_fg = self._admitted_fgens.get(ow)
      fail(f"{loc}: unadmitted frame_generation=0x{fgen:x} for {_fmt_owner(ow)} (admitted={exp_fg})")
    return fr

  def observe_w4_row(self, row: Mapping[str, Any], *, line_no: int | None = None) -> None:
    loc = self._loc(row, line_no)
    pk = str(row.get("path_kind", ""))
    ow = parse_full_owner(row.get("owner"), f"{loc}.owner")
    fgen = parse_uint_or_hex(row.get("frame_generation"), f"{loc}.frame_generation")
    fr = self._require_frame(ow, fgen, loc)
    edge = int(row["edge"])
    self._gc_retired_uce(edge)

    if pk == "pe_consume":
      bank = row.get("bank")
      addr = int(row["addr"])
      phex = str(row.get("payload_hex", ""))
      if type(bank) is not int or bank < 0 or addr != 0 or len(phex) != 256:
        fail(f"{loc}: malformed pe_consume bank={bank!r} addr={addr} payload_hex_len={len(phex)}")
      self._counts["pe_consume"] += 1
      return

    req_id = parse_uint_or_hex(row.get("req_id"), f"{loc}.req_id")
    bm = parse_uint_or_hex(row.get("byte_mask"), f"{loc}.byte_mask")
    be = parse_uint_or_hex(row.get("byte_enable"), f"{loc}.byte_enable")
    phex = str(row.get("payload_hex", ""))
    pbytes = bytes.fromhex(phex) if phex else b""
    bank = row.get("bank")
    addr = int(row["addr"])
    rstat = int(row.get("resp_status", -1))
    vis = int(row.get("visible", -1))

    if pk in ("scalar_req", "vec_req"):
      self._on_cpu_req(loc, pk, ow, fgen, fr, edge, req_id, bank, addr, bm, be, pbytes, rstat, vis)
    elif pk in ("bank_write", "bank_read_issue"):
      self._on_bank_op(loc, pk, ow, fgen, fr, edge, req_id, bank, addr, bm, be, pbytes, rstat, vis)
    elif pk == "store_visible":
      self._on_store_visible(loc, ow, fgen, edge, req_id, bank, addr, bm, be, pbytes, rstat, vis)
    elif pk == "bank_read_deliver":
      self._on_bank_read_deliver(loc, ow, fgen, edge, req_id, bank, addr, bm, be, pbytes, rstat, vis)
    elif pk in ("scalar_rsp", "vec_rsp"):
      self._on_cpu_rsp(loc, pk, ow, fgen, edge, req_id, bank, addr, bm, be, pbytes, rstat, vis, row)
    else:
      fail(f"{loc}: unsupported path_kind {pk!r}")

  def _on_cpu_req(
    self,
    loc: str,
    pk: str,
    ow: OwnerKey,
    fgen: int,
    fr: OwnerFrameSpec,
    edge: int,
    req_id: int,
    bank: Any,
    addr: int,
    bm: int,
    be: int,
    pbytes: bytes,
    rstat: int,
    vis: int,
  ) -> None:
    if bank is not None or rstat != 0 or vis != 0:
      fail(f"{loc}: bad header fields bank={bank!r} resp_status={rstat} visible={vis}")
    channel = "scalar" if pk == "scalar_req" else "vec"
    is_write = be != 0
    op_seq, subop_id = decode_req_id(req_id)

    if channel == "scalar":
      bc = bm.bit_count()
      if bc not in (1, 2, 4) or bm != (1 << bc) - 1:
        fail(f"{loc}: illegal scalar byte_mask=0x{bm:x} req_id=0x{req_id:x}")
      if is_write:
        if be != bm or len(pbytes) != 4:
          fail(f"{loc}: scalar write bad byte_enable=0x{be:x} or payload_len={len(pbytes)}")
      elif len(pbytes) != 0:
        fail(f"{loc}: scalar read carries unexpected payload_len={len(pbytes)}")
      compounds: tuple[tuple[ExpectedBankBeat, ...], ...] = (derive_scalar_beats(fr, addr, bc),)
      mask = bm
      rdata_len = bc
    else:
      if bm <= 0 or (bm & ~((1 << VEC_BYTES) - 1)) != 0:
        fail(f"{loc}: illegal vec byte_mask=0x{bm:x} req_id=0x{req_id:x}")
      if is_write:
        if be != bm or len(pbytes) != VEC_BYTES:
          fail(f"{loc}: vec write bad byte_enable=0x{be:x} or payload_len={len(pbytes)}")
      elif len(pbytes) != 0:
        fail(f"{loc}: vec read carries unexpected payload_len={len(pbytes)}")
      compounds = derive_vector_compounds(fr, addr, bm)
      bc = VEC_BYTES
      mask = bm
      rdata_len = VEC_BYTES

    insn_name: str | None = None
    uce_edge: int | None = None
    uce_pc: int | None = None
    if self._require_uce:
      uinfo = self._live_uce.get((ow, op_seq))
      if uinfo is None:
        fail(f"{loc}: missing prior uce_issue for {_fmt_owner(ow)} op_seq=0x{op_seq:x} req_id=0x{req_id:x}")
      uce_edge, uce_pc, insn_name, u_ch, u_wr, u_width = uinfo
      if not (uce_edge < edge):
        fail(f"{loc}: {pk} edge {edge} did not follow uce_issue edge {uce_edge} for op_seq=0x{op_seq:x}")
      if u_ch != channel or u_wr != is_write:
        fail(
          f"{loc}: uce_issue {insn_name} ({u_ch}, write={u_wr}) disagrees with "
          f"{pk} (write={is_write}) op_seq=0x{op_seq:x}"
        )
      if u_width is not None and u_width != bc:
        fail(f"{loc}: uce_issue {insn_name} width {u_width} != scalar byte_count {bc} op_seq=0x{op_seq:x}")

    pkey = (ow, fgen, channel, req_id)
    if pkey in self._pending_cpu:
      fail(f"{loc}: duplicate in-flight {pk} req_id=0x{req_id:x} for {_fmt_owner(ow)}")
    if channel == "vec":
      prev_v = self._active_vec_by_frame.get((ow, fgen))
      if prev_v is not None:
        fail(
          f"{loc}: overlapping vec_req req_id=0x{req_id:x} while prev vec_req=0x{prev_v:x} "
          f"is still in flight for {_fmt_owner(ow)}"
        )
      self._active_vec_by_frame[(ow, fgen)] = req_id
    else:
      self._unstarted_scalar_q.setdefault((ow, fgen), deque()).append(req_id)
    self._pending_cpu[pkey] = _InflightTxn(
      owner=ow,
      frame_generation=fgen,
      channel=channel,
      req_id=req_id,
      op_seq=op_seq,
      subop_id=subop_id,
      is_write=is_write,
      cpu_addr=addr,
      mask=mask,
      byte_count=bc,
      req_edge=edge,
      insn_name=insn_name,
      uce_issue_edge=uce_edge,
      uce_pc=uce_pc,
      write_bytes=pbytes[:bc] if is_write else b"",
      compounds=compounds,
      read_bytes=bytearray(rdata_len),
    )

  def _resolve_bank_txn(
    self, loc: str, ow: OwnerKey, fgen: int, fr: OwnerFrameSpec, req_id: int, is_write: bool
  ) -> _InflightTxn:
    bk = (ow, fgen, req_id)
    st = self._active_bank.get(bk)
    if st is not None:
      if st.is_write != is_write:
        fail(f"{loc}: direction mismatch on active bank txn req_id=0x{req_id:x}")
      return st

    ctx = ow[1]
    held_bk = self._active_bank_ctx.get(ctx)
    if held_bk is not None:
      fail(
        f"{loc}: bank port exclusivity violation on ctx={ctx}: starting req_id=0x{req_id:x} "
        f"while req_id=0x{held_bk[2]:x} still holds the port"
      )

    # 1. Exact vector compound match (`v_txn = {gen16, op_seq, ctx, v_comp}`).
    seq32 = (req_id >> 16) & 0xFFFFFFFF
    vec_rid = self._active_vec_by_frame.get((ow, fgen))
    if vec_rid is not None:
      vst = self._pending_cpu[(ow, fgen, "vec", vec_rid)]
      if vst.is_write == is_write and vst.comp_idx < len(vst.compounds):
        exp_vtxn = expected_vec_bank_txn(ow, vst.op_seq, vst.comp_idx)
        if req_id == exp_vtxn:
          vst.bank_req_id = req_id
          self._active_bank[bk] = vst
          self._active_bank_ctx[ctx] = bk
          return vst
        if seq32 == vst.op_seq:
          fail(
            f"{loc}: vector bank req_id=0x{req_id:x} != expected v_txn=0x{exp_vtxn:x} "
            f"(op_seq=0x{vst.op_seq:x} comp={vst.comp_idx}) for {_fmt_owner(ow)}"
          )

    # 2. Exact scalar `mk_txn` match in strict FIFO `scalar_req` order (`lsu_mslot.sv` `o_reg_spm`).
    sq = self._unstarted_scalar_q.get((ow, fgen))
    if sq:
      head_rid = sq[0]
      sst = self._pending_cpu[(ow, fgen, "scalar", head_rid)]
      if sst.is_write == is_write and seq32 == sst.op_seq:
        rid = match_scalar_bank_txn(req_id, ow, sst.op_seq)
        if rid is None:
          fail(
            f"{loc}: scalar bank req_id=0x{req_id:x} violates mk_txn encoding for "
            f"{_fmt_owner(ow)} op_seq=0x{sst.op_seq:x}"
          )
        used_rids = self._active_scalar_rids.setdefault((ow, fgen), set())
        if rid in used_rids:
          fail(f"{loc}: duplicate live scalar rid={rid} in req_id=0x{req_id:x} for {_fmt_owner(ow)}")
        used_rids.add(rid)
        sq.popleft()
        sst.bank_req_id = req_id
        sst.scalar_rid = rid
        self._active_bank[bk] = sst
        self._active_bank_ctx[ctx] = bk
        return sst
      for later_rid in sq:
        if later_rid == head_rid:
          continue
        lst = self._pending_cpu[(ow, fgen, "scalar", later_rid)]
        if lst.op_seq == seq32:
          fail(
            f"{loc}: scalar bank launch out of issue order for {_fmt_owner(ow)}: "
            f"launched op_seq=0x{seq32:x} ahead of older pending op_seq=0x{sst.op_seq:x}"
          )

    # 3. Exact MFE boundary transaction match.
    minfo = self._mfe_txns.get(req_id)
    if (
      minfo is not None
      and minfo.owner == ow
      and minfo.frame_generation == fgen
      and minfo.is_write == is_write
      and req_id not in self._mfe_started
    ):
      self._mfe_started.add(req_id)
      beats = derive_mfe_beats(fr, minfo.local_offset, minfo.length)
      mst = _InflightTxn(
        owner=ow,
        frame_generation=fgen,
        channel="mfe",
        req_id=req_id,
        op_seq=req_id,
        subop_id=0,
        is_write=is_write,
        cpu_addr=0,
        mask=0,
        byte_count=minfo.length,
        req_edge=0,
        insn_name="mfe",
        uce_issue_edge=None,
        uce_pc=None,
        write_bytes=minfo.body_bytes if is_write else b"",
        compounds=(beats,),
        bank_req_id=req_id,
        read_bytes=bytearray(minfo.length),
        mfe_body=minfo.body_bytes,
      )
      self._active_bank[bk] = mst
      self._active_bank_ctx[ctx] = bk
      return mst

    fail(
      f"{loc}: unmatched/orphan bank op req_id=0x{req_id:x} (is_write={is_write}) "
      f"for {_fmt_owner(ow)} fgen=0x{fgen:x}"
    )

  def _on_bank_op(
    self,
    loc: str,
    pk: str,
    ow: OwnerKey,
    fgen: int,
    fr: OwnerFrameSpec,
    edge: int,
    req_id: int,
    bank: Any,
    addr: int,
    bm: int,
    be: int,
    pbytes: bytes,
    rstat: int,
    vis: int,
  ) -> None:
    is_write = pk == "bank_write"
    if type(bank) is not int or not (0 <= bank < BANK_COUNT):
      fail(f"{loc}: invalid bank={bank!r} req_id=0x{req_id:x}")
    if rstat != 0 or vis != (1 if is_write else 0):
      fail(f"{loc}: bad resp_status={rstat} or visible={vis} req_id=0x{req_id:x}")
    if is_write and len(pbytes) != DATA_BYTES:
      fail(f"{loc}: bank_write payload_len={len(pbytes)} != {DATA_BYTES} req_id=0x{req_id:x}")
    if (not is_write) and len(pbytes) != 0:
      fail(f"{loc}: bank_read_issue carries unexpected payload_len={len(pbytes)} req_id=0x{req_id:x}")

    st = self._resolve_bank_txn(loc, ow, fgen, fr, req_id, is_write)
    comp_beats = st.compounds[st.comp_idx]
    if st.beat_idx >= len(comp_beats):
      fail(f"{loc}: unexpected extra beat for req_id=0x{req_id:x}")
    beat = comp_beats[st.beat_idx]

    if bank != beat.bank:
      fail(
        f"{loc}: physical bank mismatch for {_fmt_owner(ow)} fgen=0x{fgen:x} req_id=0x{req_id:x} "
        f"cpu_addr=0x{st.cpu_addr:x}: got bank={bank} != expected bank={beat.bank}"
      )
    if addr != beat.row_addr:
      fail(
        f"{loc}: physical bank row_addr mismatch for {_fmt_owner(ow)} fgen=0x{fgen:x} "
        f"req_id=0x{req_id:x} cpu_addr=0x{st.cpu_addr:x} bank={bank}: "
        f"got addr={addr} != expected {beat.row_addr}"
      )
    if bm != beat.beat_mask or be != beat.beat_mask:
      fail(
        f"{loc}: bank beat mask mismatch for req_id=0x{req_id:x} bank={bank} addr={addr}: "
        f"got bm=0x{bm:x} be=0x{be:x} != expected 0x{beat.beat_mask:x}"
      )
    if st.channel != "mfe" and not (st.req_edge < edge):
      fail(f"{loc}: {pk} edge {edge} <= req_edge {st.req_edge} for req_id=0x{req_id:x}")
    if st.bank_last_edge is not None and not (st.bank_last_edge < edge):
      fail(f"{loc}: {pk} edge {edge} <= prev bank beat edge {st.bank_last_edge} req_id=0x{req_id:x}")
    if st.bank_first_edge is None:
      st.bank_first_edge = edge
    st.bank_last_edge = edge

    bk = (ow, fgen, req_id)
    if is_write:
      for blane, roff in beat.lane_map:
        got_b = pbytes[blane]
        exp_b = st.write_bytes[roff]
        if got_b != exp_b:
          fail(
            f"{loc}: bank_write byte mismatch for {_fmt_owner(ow)} fgen=0x{fgen:x} "
            f"req_id=0x{req_id:x} cpu_addr=0x{st.cpu_addr + roff:x} bank={bank} "
            f"bank_addr={addr + blane} lane={blane}: got 0x{got_b:02x} != req 0x{exp_b:02x}"
          )
        st.written_bytes.append((bank, addr + blane, got_b, edge))
      st.beat_idx += 1
      if st.beat_idx == len(comp_beats):
        del self._active_bank[bk]
        st.comp_idx += 1
        st.beat_idx = 0
        if st.comp_idx == len(st.compounds):
          if bk in self._pending_sv:
            fail(f"{loc}: duplicate pending store_visible for req_id=0x{req_id:x}")
          self._pending_sv[bk] = st
        else:
          # Intermediate multi-compound vector write releases bank port before next compound.
          self._active_bank_ctx.pop(ow[1], None)
    else:
      self._pending_rd.setdefault(bk, deque()).append((st, beat, edge))
      st.beat_idx += 1
      if st.beat_idx == len(comp_beats):
        del self._active_bank[bk]
        st.comp_idx += 1
        st.beat_idx = 0

  def _on_store_visible(
    self,
    loc: str,
    ow: OwnerKey,
    fgen: int,
    edge: int,
    req_id: int,
    bank: Any,
    addr: int,
    bm: int,
    be: int,
    pbytes: bytes,
    rstat: int,
    vis: int,
  ) -> None:
    bk = (ow, fgen, req_id)
    st = self._pending_sv.pop(bk, None)
    if st is None:
      fail(f"{loc}: unmatched store_visible req_id=0x{req_id:x} for {_fmt_owner(ow)} fgen=0x{fgen:x}")
    if bank is not None or bm != 0 or be != 0 or pbytes or rstat != 0 or vis != 1:
      fail(
        f"{loc}: bad store_visible metadata bank={bank!r} bm=0x{bm:x} be=0x{be:x} "
        f"resp_status={rstat} visible={vis}"
      )
    exp_addr = 0 if st.channel == "mfe" else st.cpu_addr
    if addr != exp_addr:
      fail(
        f"{loc}: store_visible addr mismatch for {_fmt_owner(ow)} fgen=0x{fgen:x} "
        f"req_id=0x{req_id:x}: got addr={addr} != expected {exp_addr}"
      )
    if st.bank_last_edge is None or not (st.bank_last_edge < edge):
      fail(
        f"{loc}: store_visible edge {edge} <= last bank_write edge {st.bank_last_edge} req_id=0x{req_id:x}"
      )
    st.store_vis_edge = edge
    self._active_bank_ctx.pop(ow[1], None)
    prod_insn = st.insn_name or st.channel
    for b_idx, baddr, bval, bw_edge in st.written_bytes:
      self._shadow[(ow, fgen, b_idx, baddr)] = ShadowByte(
        value=bval,
        bank_write_edge=bw_edge,
        store_visible_edge=edge,
        producer_channel=st.channel,
        producer_insn=prod_insn,
        producer_op_seq=st.op_seq,
      )
    if st.channel == "mfe":
      self._mfe_completed.add(st.req_id)
      self._counts["mfe_writes"] += 1

  def _on_bank_read_deliver(
    self,
    loc: str,
    ow: OwnerKey,
    fgen: int,
    edge: int,
    req_id: int,
    bank: Any,
    addr: int,
    bm: int,
    be: int,
    pbytes: bytes,
    rstat: int,
    vis: int,
  ) -> None:
    bk = (ow, fgen, req_id)
    q = self._pending_rd.get(bk)
    if not q:
      fail(
        f"{loc}: unmatched bank_read_deliver req_id=0x{req_id:x} for {_fmt_owner(ow)} "
        f"fgen=0x{fgen:x} (no matching bank_read_issue)"
      )
    st, beat, bri_edge = q.popleft()
    if not q:
      del self._pending_rd[bk]
    if bank is not None or addr != 0 or rstat != 0 or vis != 0:
      fail(f"{loc}: bad bank_read_deliver header bank={bank!r} addr={addr} rstat={rstat} vis={vis}")
    if bm != beat.beat_mask or be != beat.beat_mask or len(pbytes) != DATA_BYTES:
      fail(
        f"{loc}: bank_read_deliver mask/len mismatch req_id=0x{req_id:x}: "
        f"got bm=0x{bm:x} be=0x{be:x} len={len(pbytes)} != expected 0x{beat.beat_mask:x}/{DATA_BYTES}"
      )
    if not (bri_edge < edge):
      fail(f"{loc}: bank_read_deliver edge {edge} <= bank_read_issue edge {bri_edge} req_id=0x{req_id:x}")

    for blane, roff in beat.lane_map:
      val = pbytes[blane]
      baddr = beat.row_addr + blane
      sh = self._shadow.get((ow, fgen, beat.bank, baddr))
      if sh is None:
        fail(
          f"{loc}: uninitialized or cross-owner/cross-frame read at bank={beat.bank} "
          f"bank_addr={baddr} (cpu_addr=0x{st.cpu_addr + roff:x}) for {_fmt_owner(ow)} fgen=0x{fgen:x}"
        )
      if not (sh.bank_write_edge < bri_edge and sh.store_visible_edge < bri_edge):
        fail(
          f"{loc}: physical RAW ordering violation at bank={beat.bank} bank_addr={baddr} "
          f"(cpu_addr=0x{st.cpu_addr + roff:x}): prod {sh.producer_insn} op_seq=0x{sh.producer_op_seq:x} "
          f"bw={sh.bank_write_edge} sv={sh.store_visible_edge} vs bri={bri_edge}"
        )
      if val != sh.value:
        fail(
          f"{loc}: bank_read_deliver byte mismatch at bank={beat.bank} bank_addr={baddr} "
          f"lane={blane} (cpu_addr=0x{st.cpu_addr + roff:x}) req_id=0x{req_id:x}: "
          f"got 0x{val:02x} != physical shadow 0x{sh.value:02x} "
          f"(written by {sh.producer_insn} op_seq=0x{sh.producer_op_seq:x} at edge {sh.bank_write_edge})"
        )
      st.read_bytes[roff] = val
      st.read_producers[roff] = sh

    st.delivered_beats += 1
    st.last_brd_edge = edge
    if bk not in self._active_bank and bk not in self._pending_rd:
      self._active_bank_ctx.pop(ow[1], None)
    if st.channel == "mfe" and st.delivered_beats == st.total_beats:
      if bytes(st.read_bytes) != st.mfe_body:
        for i, (gb, eb) in enumerate(zip(st.read_bytes, st.mfe_body, strict=True)):
          if gb != eb:
            fail(
              f"{loc}: MFE outbound read txn_id=0x{st.req_id:x} byte {i} mismatch: "
              f"bank_read_deliver 0x{gb:02x} != boundary MEM_REQ 0x{eb:02x}"
            )
      self._mfe_completed.add(st.req_id)
      self._counts["mfe_reads"] += 1

  def _on_cpu_rsp(
    self,
    loc: str,
    pk: str,
    ow: OwnerKey,
    fgen: int,
    edge: int,
    req_id: int,
    bank: Any,
    addr: int,
    bm: int,
    be: int,
    pbytes: bytes,
    rstat: int,
    vis: int,
    row: Mapping[str, Any],
  ) -> None:
    channel = "scalar" if pk == "scalar_rsp" else "vec"
    pkey = (ow, fgen, channel, req_id)
    st = self._pending_cpu.pop(pkey, None)
    if st is None:
      fail(
        f"{loc}: unmatched {pk} req_id=0x{req_id:x} for {_fmt_owner(ow)} fgen=0x{fgen:x} "
        "(missing req or mismatched subop_id/req_id)"
      )
    if st.scalar_rid is not None:
      self._active_scalar_rids.get((ow, fgen), set()).discard(st.scalar_rid)
    if channel == "vec":
      self._active_vec_by_frame.pop((ow, fgen), None)
    if bank is not None or rstat != 0:
      fail(f"{loc}: bad {pk} bank={bank!r} resp_status={rstat} req_id=0x{req_id:x}")
    if channel == "scalar":
      if st.uce_pc is not None and addr != st.uce_pc:
        fail(f"{loc}: scalar_rsp pc=0x{addr:x} != uce_issue pc=0x{st.uce_pc:x} req_id=0x{req_id:x}")
    elif addr != st.cpu_addr:
      fail(f"{loc}: vec_rsp addr=0x{addr:x} != vec_req addr=0x{st.cpu_addr:x} req_id=0x{req_id:x}")

    if st.is_write:
      if st.store_vis_edge is None or not (st.store_vis_edge < edge):
        fail(
          f"{loc}: write {pk} edge {edge} missing or not after store_visible {st.store_vis_edge} "
          f"req_id=0x{req_id:x}"
        )
      if vis != 1 or bm != 0 or be != 0 or pbytes:
        fail(f"{loc}: write {pk} bad visible={vis} bm=0x{bm:x} be=0x{be:x} payload_len={len(pbytes)}")
      self._counts[f"{channel}_writes"] += 1
      payload_out = st.write_bytes
    else:
      if st.delivered_beats != st.total_beats or st.last_brd_edge is None or not (st.last_brd_edge < edge):
        fail(
          f"{loc}: read {pk} edge {edge} delivered {st.delivered_beats}/{st.total_beats} beats "
          f"(last_brd={st.last_brd_edge}) req_id=0x{req_id:x}"
        )
      if vis != 0:
        fail(f"{loc}: read {pk} visible={vis} != 0 req_id=0x{req_id:x}")
      if channel == "scalar":
        if bm != 0xF or be != 0xF or len(pbytes) != 4:
          fail(f"{loc}: scalar read rsp bad bm=0x{bm:x} be=0x{be:x} payload_len={len(pbytes)}")
        delivered = bytes(st.read_bytes)
        if pbytes[: st.byte_count] != delivered:
          for i in range(st.byte_count):
            if pbytes[i] != delivered[i]:
              fail(
                f"{loc}: scalar_rsp byte {i} (cpu_addr=0x{st.cpu_addr + i:x}) mismatch "
                f"req_id=0x{req_id:x}: rsp=0x{pbytes[i]:02x} != bank_read_deliver=0x{delivered[i]:02x}"
              )
        exp_ext = _expected_scalar_ext(delivered, st.insn_name)
        if exp_ext is not None and pbytes != exp_ext:
          fail(
            f"{loc}: scalar_rsp {st.insn_name} extension mismatch req_id=0x{req_id:x}: "
            f"got {pbytes.hex()} != expected {exp_ext.hex()}"
          )
        payload_out = delivered
      else:
        if bm != st.mask or be != st.mask or len(pbytes) != VEC_BYTES:
          fail(
            f"{loc}: vec read rsp bad bm=0x{bm:x} be=0x{be:x} len={len(pbytes)} "
            f"(expected mask=0x{st.mask:x})"
          )
        for b in range(VEC_BYTES):
          if ((st.mask >> b) & 1) and pbytes[b] != st.read_bytes[b]:
            fail(
              f"{loc}: vec_rsp lane {b} (cpu_addr=0x{st.cpu_addr + b:x}) mismatch "
              f"req_id=0x{req_id:x}: rsp=0x{pbytes[b]:02x} != bank_read_deliver=0x{st.read_bytes[b]:02x}"
            )
        payload_out = bytes(st.read_bytes)
      self._counts[f"{channel}_reads"] += 1

    if self._on_txn is not None:
      assert st.bank_first_edge is not None and st.bank_last_edge is not None
      self._on_txn(
        W4CompletedTxn(
          owner=ow,
          frame_generation=fgen,
          channel=channel,
          insn_name=st.insn_name,
          op_seq=st.op_seq,
          subop_id=st.subop_id,
          is_write=st.is_write,
          cpu_addr=st.cpu_addr,
          mask=st.mask,
          req_edge=st.req_edge,
          bank_first_edge=st.bank_first_edge,
          bank_last_edge=st.bank_last_edge,
          store_vis_edge=st.store_vis_edge,
          rsp_edge=edge,
          payload_bytes=payload_out,
          read_producers=st.read_producers,
          rsp_row=row,
        )
      )

  def finish(self) -> dict[str, int]:
    """Verify zero unclosed in-flight W4 or MFE transactions at EOF."""
    if self._pending_cpu:
      sample = next(iter(self._pending_cpu.values()))
      fail(
        f"w4_payload EOF: {len(self._pending_cpu)} unclosed CPU req(s), "
        f"first={sample.channel} {_fmt_owner(sample.owner)} "
        f"req_id=0x{sample.req_id:x} edge={sample.req_edge}"
      )
    if self._active_bank:
      sample = next(iter(self._active_bank.values()))
      fail(
        f"w4_payload EOF: {len(self._active_bank)} incomplete bank beat sequence(s), "
        f"first={sample.channel} req_id=0x{sample.bank_req_id or sample.req_id:x}"
      )
    if self._pending_sv:
      sample = next(iter(self._pending_sv.values()))
      fail(
        f"w4_payload EOF: {len(self._pending_sv)} bank_write(s) missing store_visible, "
        f"first={sample.channel} req_id=0x{sample.bank_req_id or sample.req_id:x}"
      )
    if self._pending_rd:
      bk, q = next(iter(self._pending_rd.items()))
      fail(
        f"w4_payload EOF: {len(self._pending_rd)} bank_read_issue(s) missing bank_read_deliver, "
        f"first=req_id=0x{bk[2]:x} issued_at={q[0][2]}"
      )
    missing_mfe = set(self._mfe_txns) - self._mfe_completed
    if missing_mfe:
      first_tid = min(missing_mfe)
      fail(f"w4_payload EOF: {len(missing_mfe)} boundary MFE txn(s) missing from W4, first=0x{first_tid:x}")
    return dict(self._counts)


def verify_w4_physical_stream(
  w4_rows: Iterable[Mapping[str, Any]],
  *,
  frames: Mapping[tuple[OwnerKey, int], OwnerFrameSpec],
  uce_rows: Iterable[Mapping[str, Any]] | None = None,
  mfe_txns: Mapping[int, MfeBoundaryTxn] | None = None,
  require_uce_issue: bool = True,
  on_txn: Callable[[W4CompletedTxn], None] | None = None,
) -> dict[str, int]:
  """Merge-stream `uce_issue` and `w4_payload` in O(in-flight + Frame) memory, locating first error."""
  verifier = W4PhysicalStreamVerifier(
    frames, mfe_txns=mfe_txns, require_uce_issue=require_uce_issue, on_txn=on_txn
  )
  uce_it: Iterator[Mapping[str, Any]] | None = iter(uce_rows) if uce_rows is not None else None
  next_uce: Mapping[str, Any] | None = next(uce_it, None) if uce_it is not None else None

  for idx, row in enumerate(w4_rows, start=2):
    edge = int(row["edge"])
    while next_uce is not None and int(next_uce["edge"]) <= edge:
      verifier.observe_uce_row(next_uce)
      next_uce = next(uce_it, None) if uce_it is not None else None
    verifier.observe_w4_row(row, line_no=idx)

  # Drain remaining UCE rows to EOF so probe stream trailer & truncation checks always run.
  while next_uce is not None:
    verifier.observe_uce_row(next_uce)
    next_uce = next(uce_it, None) if uce_it is not None else None

  return verifier.finish()


def verify_w4_capture(
  passive_dir: Path,
  *,
  instances: int,
  last_edge: int,
  run_id: str,
  probe_req: Mapping[str, Any],
  window: Mapping[str, Any] | None = None,
  boundary: Mapping[str, Any] | None = None,
  require_uce_issue: bool = True,
  on_txn: Callable[[W4CompletedTxn], None] | None = None,
) -> dict[str, int]:
  """Stream-verify `passive/probe/{w4_payload,uce_issue}.jsonl` against `window.json` + `boundary.json`."""
  win = (
    window if window is not None else json.loads((passive_dir / "window.json").read_text(encoding="utf-8"))
  )
  bnd = (
    boundary
    if boundary is not None
    else json.loads((passive_dir / "boundary.json").read_text(encoding="utf-8"))
  )
  frames, mfe_txns = derive_owner_frames_and_mfe(win, bnd)
  probe_dir = passive_dir / "probe"
  w4_stream = iter_v4_probe_stream(
    probe_dir / "w4_payload.jsonl",
    stream="w4_payload",
    request_bounds=probe_req["streams"]["w4_payload"],
    run=run_id,
    instances=instances,
    last_edge=last_edge,
  )
  uce_stream = (
    iter_v4_probe_stream(
      probe_dir / "uce_issue.jsonl",
      stream="uce_issue",
      request_bounds=probe_req["streams"]["uce_issue"],
      run=run_id,
      instances=instances,
      last_edge=last_edge,
    )
    if require_uce_issue
    else None
  )
  return verify_w4_physical_stream(
    w4_stream,
    frames=frames,
    uce_rows=uce_stream,
    mfe_txns=mfe_txns,
    require_uce_issue=require_uce_issue,
    on_txn=on_txn,
  )


def verify_w4_raw_triad_capture(
  cap_dir: Path,
  *,
  instances: int = 4,
  min_sw_to_vle32: int = 2,
  min_vse16_to_lhu: int = 8,
  min_sh_to_vle16: int = 2,
) -> dict[str, Any]:
  """Verify R24 cross-path RAW triad (`sw->vle32`, `vse16->lhu`, `sh->vle16`) via the shared engine."""
  passive = cap_dir / "passive"
  probe_dir = passive / "probe"
  req_p = probe_dir / "probe_request.json"
  if not req_p.is_file():
    req_p = probe_dir / "request.json"
  if not req_p.is_file():
    raise CaptureError("INCOMPLETE", f"missing probe request JSON in {probe_dir}")
  probe_req = json.loads(req_p.read_text(encoding="utf-8"))
  run_id = str(probe_req.get("run", ""))
  if not run_id:
    raise CaptureError("INCOMPLETE", f"missing run id in {req_p}")
  win = json.loads((passive / "window.json").read_text(encoding="utf-8"))
  status_map = win.get("status")
  if isinstance(status_map, Mapping) and "0" in status_map:
    last_edge = int(status_map["0"]["posedge_count"])
  else:
    raise CaptureError("INCOMPLETE", f"missing status.0.posedge_count in {passive / 'window.json'}")

  leg_counts: dict[str, int] = {"sw_to_vle32": 0, "vse16_to_lhu": 0, "sh_to_vle16": 0}
  prod_ops: dict[str, set[tuple[OwnerKey, int, int]]] = {"sw": set(), "vse16": set(), "sh": set()}

  def _on_txn(txn: W4CompletedTxn) -> None:
    if txn.is_write or not txn.read_producers:
      return
    prods = list(txn.read_producers.values())
    if txn.insn_name == "vle32" and all(p.producer_insn == "sw" for p in prods):
      leg_counts["sw_to_vle32"] += 1
      for p in prods:
        prod_ops["sw"].add((txn.owner, txn.frame_generation, p.producer_op_seq))
    elif txn.insn_name == "lhu" and all(p.producer_insn == "vse16" for p in prods):
      leg_counts["vse16_to_lhu"] += 1
      for p in prods:
        prod_ops["vse16"].add((txn.owner, txn.frame_generation, p.producer_op_seq))
    elif txn.insn_name == "vle16" and all(p.producer_insn == "sh" for p in prods):
      leg_counts["sh_to_vle16"] += 1
      for p in prods:
        prod_ops["sh"].add((txn.owner, txn.frame_generation, p.producer_op_seq))

  counts = verify_w4_capture(
    passive,
    instances=instances,
    last_edge=last_edge,
    run_id=run_id,
    probe_req=probe_req,
    window=win,
    require_uce_issue=True,
    on_txn=_on_txn,
  )
  store_counts = {k: len(v) for k, v in prod_ops.items()}
  if (
    leg_counts["sw_to_vle32"] < min_sw_to_vle32
    or leg_counts["vse16_to_lhu"] < min_vse16_to_lhu
    or leg_counts["sh_to_vle16"] < min_sh_to_vle16
  ):
    fail(f"W4 RAW triad incomplete closure: legs={leg_counts} stores={store_counts}")
  return {"legs": leg_counts, "stores": store_counts, "counts": counts}


__all__ = [
  "BANK_BYTES",
  "BANK_COUNT",
  "DATA_BYTES",
  "FRAME_CPU_BASE",
  "LSU_CREDIT_CAP",
  "SYSTEM_RESERVED_BYTES",
  "VEC_BYTES",
  "VEC_PIECES",
  "ExpectedBankBeat",
  "MfeBoundaryTxn",
  "OwnerFrameSpec",
  "OwnerKey",
  "ShadowByte",
  "W4CompletedTxn",
  "W4PhysicalStreamVerifier",
  "decode_req_id",
  "decode_w4_mem_insn",
  "derive_mfe_beats",
  "derive_owner_frames_and_mfe",
  "derive_scalar_beats",
  "derive_vector_compounds",
  "expected_vec_bank_txn",
  "match_scalar_bank_txn",
  "parse_full_owner",
  "verify_w4_capture",
  "verify_w4_physical_stream",
  "verify_w4_raw_triad_capture",
]
