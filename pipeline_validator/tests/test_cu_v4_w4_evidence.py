"""Narrow unit and counterexample tests for shared RTL-exact W4 physical verifier (R04/R24)."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest

from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError
from hardware.coral_nexus.verification.checkers.cu_v4_w4_evidence import (
  DATA_BYTES,
  FRAME_CPU_BASE,
  MfeBoundaryTxn,
  OwnerFrameSpec,
  OwnerKey,
  derive_mfe_beats,
  derive_owner_frames_and_mfe,
  derive_scalar_beats,
  derive_vector_compounds,
  expected_vec_bank_txn,
  match_scalar_bank_txn,
  verify_w4_capture,
  verify_w4_physical_stream,
  verify_w4_raw_triad_capture,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
ATTEMPT_ROOT = REPO_ROOT / "out/coral_nexus/n4-examples/attempt-v4-25-r3"
REVIEW_ROOT = REPO_ROOT / "out/coral_nexus/V4-review-a445c91-7n9h2p_v"


def _owner_dict(ow: OwnerKey) -> dict[str, Any]:
  return {
    "tile_id": ow[0],
    "ctx_slot": ow[1],
    "ctx_generation": ow[2],
    "task_key": {
      "launch_generation": ow[3],
      "root_launch_generation": ow[4],
      "dispatch_ordinal": ow[5],
      "task_id": ow[6],
      "context_handle": ow[7],
    },
  }


def _make_frame(
  ow: OwnerKey, fgen: int, *, reserved: int = 11264, stripe: int = 64, spm_base: int = 2048
) -> OwnerFrameSpec:
  return OwnerFrameSpec(
    owner=ow,
    frame_generation=fgen,
    frame_cpu_base=FRAME_CPU_BASE,
    reserved_bytes=reserved,
    stripe_bytes=stripe,
    spm_base_by_bank=(spm_base,) * 16,
    per_bank_bytes=reserved // 16,
  )


def _encode_insn(name: str) -> int:
  table = {
    "lb": (0x03, 0),
    "lh": (0x03, 1),
    "lw": (0x03, 2),
    "lbu": (0x03, 4),
    "lhu": (0x03, 5),
    "sb": (0x23, 0),
    "sh": (0x23, 1),
    "sw": (0x23, 2),
    "vle8": (0x07, 0),
    "vle16": (0x07, 5),
    "vle32": (0x07, 6),
    "vse8": (0x27, 0),
    "vse16": (0x27, 5),
    "vse32": (0x27, 6),
  }
  op, f3 = table[name]
  return op | (f3 << 12)


class _SynthW4Builder:
  """Compact RTL-faithful synthetic `uce_issue` + `w4_payload` builder for unseen layouts."""

  def __init__(self, frames: dict[tuple[OwnerKey, int], OwnerFrameSpec]) -> None:
    self.frames = frames
    self.mem: dict[tuple[OwnerKey, int, int, int], int] = {}
    self.uce_rows: list[dict[str, Any]] = []
    self.w4_rows: list[dict[str, Any]] = []
    self.mfe_txns: dict[int, MfeBoundaryTxn] = {}
    self.edge = 10
    self.seq = 0
    self.op_seq = 1
    self.rid = 0

  def _w4(
    self,
    ow: OwnerKey,
    fgen: int,
    pk: str,
    *,
    bank: int | None,
    addr: int,
    req_id: int,
    bm: int,
    be: int,
    payload: bytes = b"",
    rstat: int = 0,
    vis: int = 0,
  ) -> dict[str, Any]:
    self.seq += 1
    row = {
      "seq": self.seq,
      "edge": self.edge,
      "owner": _owner_dict(ow),
      "frame_generation": f"0x{fgen:x}",
      "path_kind": pk,
      "bank": bank,
      "addr": addr,
      "req_id": f"0x{req_id:x}",
      "byte_mask": f"0x{bm:x}",
      "byte_enable": f"0x{be:x}",
      "payload_hex": payload.hex(),
      "resp_status": rstat,
      "visible": vis,
    }
    self.w4_rows.append(row)
    return row

  def emit_mfe(
    self, ow: OwnerKey, fgen: int, txn_id: int, local_off: int, data: bytes, *, is_write: bool
  ) -> None:
    fr = self.frames[(ow, fgen)]
    self.mfe_txns[txn_id] = MfeBoundaryTxn(txn_id, ow, fgen, is_write, local_off, len(data), data)
    beats = derive_mfe_beats(fr, local_off, len(data))
    if is_write:
      for beat in beats:
        self.edge += 1
        buf = bytearray(DATA_BYTES)
        for blane, roff in beat.lane_map:
          buf[blane] = data[roff]
          self.mem[(ow, fgen, beat.bank, beat.row_addr + blane)] = data[roff]
        self._w4(
          ow,
          fgen,
          "bank_write",
          bank=beat.bank,
          addr=beat.row_addr,
          req_id=txn_id,
          bm=beat.beat_mask,
          be=beat.beat_mask,
          payload=bytes(buf),
          vis=1,
        )
      self.edge += 1
      self._w4(ow, fgen, "store_visible", bank=None, addr=0, req_id=txn_id, bm=0, be=0, vis=1)
    else:
      for beat in beats:
        self.edge += 1
        self._w4(
          ow,
          fgen,
          "bank_read_issue",
          bank=beat.bank,
          addr=beat.row_addr,
          req_id=txn_id,
          bm=beat.beat_mask,
          be=beat.beat_mask,
        )
        self.edge += 1
        buf = bytearray(DATA_BYTES)
        for blane, _roff in beat.lane_map:
          buf[blane] = self.mem[(ow, fgen, beat.bank, beat.row_addr + blane)]
        self._w4(
          ow,
          fgen,
          "bank_read_deliver",
          bank=None,
          addr=0,
          req_id=txn_id,
          bm=beat.beat_mask,
          be=beat.beat_mask,
          payload=bytes(buf),
        )

  def emit_cpu(
    self,
    ow: OwnerKey,
    fgen: int,
    insn: str,
    cpu_addr: int,
    *,
    mask: int | None = None,
    wdata: bytes = b"",
    pc: int = 0x100,
    subop: int = 0,
  ) -> int:
    fr = self.frames[(ow, fgen)]
    op_seq = self.op_seq
    self.op_seq += 1
    is_vec = insn.startswith(("vle", "vse"))
    is_write = insn in ("sb", "sh", "sw") or insn.startswith("vse")
    self.edge += 1
    self.uce_rows.append(
      {
        "edge": self.edge,
        "stage": "issue",
        "owner": _owner_dict(ow),
        "op_seq": op_seq,
        "pc": f"0x{pc:x}",
        "insn_word": f"0x{_encode_insn(insn):08x}",
      }
    )
    req_id = (op_seq << 8) | subop
    self.edge += 1
    if not is_vec:
      bc = {"sb": 1, "lb": 1, "lbu": 1, "sh": 2, "lh": 2, "lhu": 2, "sw": 4, "lw": 4}[insn]
      bm = (1 << bc) - 1
      self._w4(
        ow,
        fgen,
        "scalar_req",
        bank=None,
        addr=cpu_addr,
        req_id=req_id,
        bm=bm,
        be=bm if is_write else 0,
        payload=wdata.ljust(4, b"\x00") if is_write else b"",
      )
      compounds: tuple[tuple[Any, ...], ...] = (derive_scalar_beats(fr, cpu_addr, bc),)
      rid = self.rid & 0xF
      self.rid += 1
      bank_ids = [
        ((ow[2] & 0xFFFF) << 48) | ((op_seq & 0xFFFFFFFF) << 16) | ((ow[1] & 0xFF) << 8) | (rid << 4)
      ]
    else:
      assert mask is not None
      bm = mask
      self._w4(
        ow,
        fgen,
        "vec_req",
        bank=None,
        addr=cpu_addr,
        req_id=req_id,
        bm=bm,
        be=bm if is_write else 0,
        payload=wdata if is_write else b"",
      )
      compounds = derive_vector_compounds(fr, cpu_addr, bm)
      bank_ids = [expected_vec_bank_txn(ow, op_seq, ci) for ci in range(len(compounds))]

    rdata = bytearray(32 if is_vec else bc)
    for comp, b_id in zip(compounds, bank_ids, strict=True):
      if is_write:
        for beat in comp:
          self.edge += 1
          buf = bytearray(DATA_BYTES)
          for blane, roff in beat.lane_map:
            buf[blane] = wdata[roff]
            self.mem[(ow, fgen, beat.bank, beat.row_addr + blane)] = wdata[roff]
          self._w4(
            ow,
            fgen,
            "bank_write",
            bank=beat.bank,
            addr=beat.row_addr,
            req_id=b_id,
            bm=beat.beat_mask,
            be=beat.beat_mask,
            payload=bytes(buf),
            vis=1,
          )
      else:
        for beat in comp:
          self.edge += 1
          self._w4(
            ow,
            fgen,
            "bank_read_issue",
            bank=beat.bank,
            addr=beat.row_addr,
            req_id=b_id,
            bm=beat.beat_mask,
            be=beat.beat_mask,
          )
        for beat in comp:
          self.edge += 1
          buf = bytearray(DATA_BYTES)
          for blane, roff in beat.lane_map:
            v = self.mem[(ow, fgen, beat.bank, beat.row_addr + blane)]
            buf[blane] = v
            rdata[roff] = v
          self._w4(
            ow,
            fgen,
            "bank_read_deliver",
            bank=None,
            addr=0,
            req_id=b_id,
            bm=beat.beat_mask,
            be=beat.beat_mask,
            payload=bytes(buf),
          )

    if is_write:
      self.edge += 1
      self._w4(ow, fgen, "store_visible", bank=None, addr=cpu_addr, req_id=bank_ids[-1], bm=0, be=0, vis=1)
      self.edge += 1
      self._w4(
        ow,
        fgen,
        "vec_rsp" if is_vec else "scalar_rsp",
        bank=None,
        addr=cpu_addr if is_vec else pc,
        req_id=req_id,
        bm=0,
        be=0,
        vis=1,
      )
    else:
      self.edge += 1
      if not is_vec:
        raw = bytes(rdata)
        if insn == "lb":
          rsp_p = raw + (b"\xff\xff\xff" if (raw[0] & 0x80) else b"\x00\x00\x00")
        elif insn == "lbu":
          rsp_p = raw + b"\x00\x00\x00"
        elif insn == "lh":
          rsp_p = raw + (b"\xff\xff" if (raw[1] & 0x80) else b"\x00\x00")
        elif insn == "lhu":
          rsp_p = raw + b"\x00\x00"
        else:
          rsp_p = raw
        self._w4(ow, fgen, "scalar_rsp", bank=None, addr=pc, req_id=req_id, bm=0xF, be=0xF, payload=rsp_p)
      else:
        self._w4(
          ow, fgen, "vec_rsp", bank=None, addr=cpu_addr, req_id=req_id, bm=bm, be=bm, payload=bytes(rdata)
        )
    self.edge += 1
    self.uce_rows.append({"edge": self.edge, "stage": "retire", "owner": _owner_dict(ow), "op_seq": op_seq})
    return op_seq


def test_rtl_geometry_and_arena_ledger_replay() -> None:
  ow0: OwnerKey = (0, 0, 0, 1, 1, 0, 10, 100)
  ow1: OwnerKey = (0, 1, 0, 1, 1, 1, 11, 101)
  ow0_g2: OwnerKey = (0, 0, 1, 2, 2, 2, 12, 102)
  window = {
    "admissions": [
      {
        "owner": _owner_dict(ow0),
        "frame_generation": 1,
        "bindings": [{"binding_id": 0, "frame_offset": 0, "binding_offset": 0, "bytes": 64}],
      },
      {"owner": _owner_dict(ow1), "frame_generation": 2, "bindings": []},
      {"owner": _owner_dict(ow0_g2), "frame_generation": 3, "bindings": []},
    ]
  }
  boundary = {
    "messages": [
      {
        "type": "TASK_COMMIT",
        "fields": {
          "txn_id": 1,
          "ctx_slot": 0,
          "ctx_generation": 0,
          "launch_generation": 1,
          "root_launch_generation": 1,
          "dispatch_ordinal": 0,
          "task_id": 10,
          "context_handle": 100,
          "l1_reserved_bytes": 11264,
          "l1_stripe_bytes": 64,
        },
      },
      {
        "type": "ACK",
        "fields": {"txn_id": 1, "ack_for_message_type": "TASK_COMMIT", "outcome": "HOLD_READY"},
      },
      {
        "type": "RESOURCE_UPDATE",
        "fields": {"tile_id": 0, "ctx_slot": 0, "ctx_generation": 0, "arena_alloc_gen": 1},
      },
      {
        "type": "TASK_COMMIT",
        "fields": {
          "txn_id": 2,
          "ctx_slot": 1,
          "ctx_generation": 0,
          "launch_generation": 1,
          "root_launch_generation": 1,
          "dispatch_ordinal": 1,
          "task_id": 11,
          "context_handle": 101,
          "l1_reserved_bytes": 11264,
          "l1_stripe_bytes": 64,
        },
      },
      {
        "type": "ACK",
        "fields": {"txn_id": 2, "ack_for_message_type": "TASK_COMMIT", "outcome": "HOLD_READY"},
      },
      {
        "type": "RESOURCE_UPDATE",
        "fields": {"tile_id": 0, "ctx_slot": 1, "ctx_generation": 0, "arena_alloc_gen": 2},
      },
      {"type": "RETIRE", "fields": {"ctx_slot": 0}},
      {
        "type": "TASK_COMMIT",
        "fields": {
          "txn_id": 3,
          "ctx_slot": 0,
          "ctx_generation": 1,
          "launch_generation": 2,
          "root_launch_generation": 2,
          "dispatch_ordinal": 2,
          "task_id": 12,
          "context_handle": 102,
          "l1_reserved_bytes": 4096,
          "l1_stripe_bytes": 128,
        },
      },
      {
        "type": "ACK",
        "fields": {"txn_id": 3, "ack_for_message_type": "TASK_COMMIT", "outcome": "HOLD_READY"},
      },
      {
        "type": "RESOURCE_UPDATE",
        "fields": {"tile_id": 0, "ctx_slot": 0, "ctx_generation": 1, "arena_alloc_gen": 3},
      },
      {
        "type": "MEM_REQ",
        "fields": {
          "txn_id": 99,
          "ctx_slot": 0,
          "ctx_generation": 0,
          "arena_alloc_gen": 1,
          "binding_id": 0,
          "binding_offset": 0,
          "length": 32,
          "mem_op": 0,
        },
        "body": [],
      },
      {"type": "MEM_RSP", "fields": {"txn_id": 99}, "body": [[0, "aa" * 32]]},
    ]
  }
  frames, mfe_txns = derive_owner_frames_and_mfe(window, boundary)
  assert frames[(ow0, 1)].spm_base_by_bank[0] == 2048
  assert frames[(ow1, 2)].spm_base_by_bank[0] == 2752
  assert frames[(ow0_g2, 3)].spm_base_by_bank[0] == 2048
  assert mfe_txns[99].body_bytes == b"\xaa" * 32


def test_rtl_beat_compound_and_txn_id_derivation() -> None:
  ow: OwnerKey = (0, 1, 0x1234, 1, 1, 0, 7, 9)
  fr = _make_frame(ow, 2, reserved=4096, stripe=64, spm_base=2752)

  # Unaligned 4B scalar crossing 32B word boundary within bank 0.
  beats_word = derive_scalar_beats(fr, FRAME_CPU_BASE + 30, 4)
  assert [(b.bank, b.row_addr, b.beat_mask) for b in beats_word] == [
    (0, 2752, 0xC0000000),
    (0, 2784, 0x00000003),
  ]

  # Unaligned 4B scalar crossing 64B stripe boundary -> bank 0 and bank 1!
  beats_bank = derive_scalar_beats(fr, FRAME_CPU_BASE + 62, 4)
  assert [(b.bank, b.row_addr, b.beat_mask) for b in beats_bank] == [
    (0, 2784, 0xC0000000),
    (1, 2752, 0x00000003),
  ]

  # Vector mask with 6 disjoint byte runs splits into 2 compounds (VEC_PIECES=4 -> 4 + 2 runs).
  mask_6runs = 0b0000_0000_0000_0000_0000_0101_0101_0101
  comps = derive_vector_compounds(fr, FRAME_CPU_BASE + 64, mask_6runs)
  assert len(comps) == 2
  assert [b.compound_idx for b in comps[0]] == [0, 0, 0, 0]
  assert [b.compound_idx for b in comps[1]] == [1, 1]
  assert all(b.bank == 1 and b.row_addr == 2752 for c in comps for b in c)

  # Exact v_txn & mk_txn encodings with non-zero gen16 and ctx_slot=1.
  v0 = expected_vec_bank_txn(ow, 0x55, 0)
  v1 = expected_vec_bank_txn(ow, 0x55, 1)
  assert v0 == 0x1234_0000_0055_0100
  assert v1 == 0x1234_0000_0055_0101
  assert match_scalar_bank_txn(0x1234_0000_0055_01B0, ow, 0x55) == 0xB
  assert match_scalar_bank_txn(0x1234_0000_0055_01B1, ow, 0x55) is None
  assert match_scalar_bank_txn(0x1234_0000_0055_00B0, ow, 0x55) is None


def _build_unseen_layout_case() -> tuple[
  dict[tuple[OwnerKey, int], OwnerFrameSpec], _SynthW4Builder, OwnerKey
]:
  ow: OwnerKey = (0, 1, 3, 2, 2, 4, 42, 77)
  frames = {(ow, 2): _make_frame(ow, 2, reserved=8192, stripe=128, spm_base=4096)}
  b = _SynthW4Builder(frames)
  # 1. MFE inbound 64B seed -> sw -> vle32 -> vse16 -> lh/lhu -> sh -> vle16 -> multi-compound -> MFE out.
  b.emit_mfe(ow, 2, 0x101, 0, bytes(range(64)), is_write=True)
  for i in range(8):
    b.emit_cpu(ow, 2, "sw", FRAME_CPU_BASE + 256 + 4 * i, wdata=bytes([0x10 + i, 0x20, 0x30, 0x80 + i]))
  b.emit_cpu(ow, 2, "vle32", FRAME_CPU_BASE + 256, mask=0xFFFFFFFF)
  vec_pat = bytes((0x80 + i) & 0xFF for i in range(32))
  b.emit_cpu(ow, 2, "vse16", FRAME_CPU_BASE + 384, mask=0xFFFFFFFF, wdata=vec_pat)
  b.emit_cpu(ow, 2, "lhu", FRAME_CPU_BASE + 384)
  b.emit_cpu(ow, 2, "lh", FRAME_CPU_BASE + 386)
  for i in range(16):
    b.emit_cpu(ow, 2, "sh", FRAME_CPU_BASE + 512 + 2 * i, wdata=bytes([0xA0 + i, 0x3F]))
  b.emit_cpu(ow, 2, "vle16", FRAME_CPU_BASE + 512, mask=0xFFFFFFFF)
  # Multi-beat unaligned scalar across 32B word & multi-compound vector (>4 runs).
  b.emit_cpu(ow, 2, "sw", FRAME_CPU_BASE + 30, wdata=b"\xde\xad\xbe\xef")
  b.emit_cpu(ow, 2, "lw", FRAME_CPU_BASE + 30)
  b.emit_cpu(ow, 2, "vle8", FRAME_CPU_BASE + 512, mask=0b0101_0101_0101)
  b.emit_mfe(ow, 2, 0x102, 512, b"".join(bytes([0xA0 + i, 0x3F]) for i in range(16)), is_write=False)
  return frames, b, ow


def test_unseen_layout_positive_and_cross_frame_isolation() -> None:
  frames, b, ow = _build_unseen_layout_case()
  counts = verify_w4_physical_stream(b.w4_rows, frames=frames, uce_rows=b.uce_rows, mfe_txns=b.mfe_txns)
  assert counts["mfe_writes"] == 1
  assert counts["mfe_reads"] == 1
  assert counts["scalar_writes"] == 25
  assert counts["scalar_reads"] == 3
  assert counts["vec_writes"] == 1
  assert counts["vec_reads"] == 3

  # Two admitted frames at identical CPU address MUST NOT share shadow write history.
  ow_peer: OwnerKey = (0, 0, 3, 2, 2, 5, 43, 78)
  iso_frames = {
    (ow, 1): _make_frame(ow, 1, reserved=4096, stripe=64, spm_base=2048),
    (ow, 2): _make_frame(ow, 2, reserved=4096, stripe=64, spm_base=2048),
    (ow_peer, 1): _make_frame(ow_peer, 1, reserved=4096, stripe=64, spm_base=2304),
  }
  b_iso = _SynthW4Builder(iso_frames)
  b_iso.emit_cpu(ow, 1, "sw", FRAME_CPU_BASE, wdata=b"\x11\x22\x33\x44")
  for lane, val in enumerate(b"\x11\x22\x33\x44"):
    b_iso.mem[(ow, 2, 0, 2048 + lane)] = val
  b_iso.emit_cpu(ow, 2, "lw", FRAME_CPU_BASE)
  with pytest.raises(CaptureError, match="uninitialized or cross-owner/cross-frame read"):
    verify_w4_physical_stream(b_iso.w4_rows, frames=iso_frames, uce_rows=b_iso.uce_rows)


def test_scalar_fifo_launch_order_and_bank_port_exclusivity() -> None:
  ow: OwnerKey = (0, 0, 0, 1, 1, 0, 1, 1)
  frames = {(ow, 1): _make_frame(ow, 1, reserved=4096, stripe=64, spm_base=2048)}
  b = _SynthW4Builder(frames)
  # Two back-to-back scalar_reqs issued before either bank_write; launching op 2 first must fail.
  b.uce_rows.extend(
    [
      {
        "edge": 1,
        "stage": "issue",
        "owner": _owner_dict(ow),
        "op_seq": 1,
        "pc": "0x10",
        "insn_word": f"0x{_encode_insn('sw'):08x}",
      },
      {
        "edge": 2,
        "stage": "issue",
        "owner": _owner_dict(ow),
        "op_seq": 2,
        "pc": "0x14",
        "insn_word": f"0x{_encode_insn('sw'):08x}",
      },
    ]
  )
  b.edge = 3
  b._w4(
    ow,
    1,
    "scalar_req",
    bank=None,
    addr=FRAME_CPU_BASE,
    req_id=0x100,
    bm=0xF,
    be=0xF,
    payload=b"\x01\x02\x03\x04",
  )
  b.edge = 4
  b._w4(
    ow,
    1,
    "scalar_req",
    bank=None,
    addr=FRAME_CPU_BASE + 4,
    req_id=0x200,
    bm=0xF,
    be=0xF,
    payload=b"\x05\x06\x07\x08",
  )
  b.edge = 5
  b._w4(
    ow,
    1,
    "bank_write",
    bank=0,
    addr=2048,
    req_id=0x20000,
    bm=0xF0,
    be=0xF0,
    payload=b"\x00\x00\x00\x00\x05\x06\x07\x08" + b"\x00" * 24,
    vis=1,
  )
  with pytest.raises(CaptureError, match="scalar bank launch out of issue order"):
    verify_w4_physical_stream(b.w4_rows, frames=frames, uce_rows=b.uce_rows)

  # Bank-port exclusivity: starting a second bank_write before store_visible of the first must fail.
  b2 = _SynthW4Builder(frames)
  b2.uce_rows = list(b.uce_rows)
  b2.edge = 3
  b2._w4(
    ow,
    1,
    "scalar_req",
    bank=None,
    addr=FRAME_CPU_BASE,
    req_id=0x100,
    bm=0xF,
    be=0xF,
    payload=b"\x01\x02\x03\x04",
  )
  b2.edge = 4
  b2._w4(
    ow,
    1,
    "scalar_req",
    bank=None,
    addr=FRAME_CPU_BASE + 4,
    req_id=0x200,
    bm=0xF,
    be=0xF,
    payload=b"\x05\x06\x07\x08",
  )
  b2.edge = 5
  b2._w4(
    ow,
    1,
    "bank_write",
    bank=0,
    addr=2048,
    req_id=0x10000,
    bm=0xF,
    be=0xF,
    payload=b"\x01\x02\x03\x04" + b"\x00" * 28,
    vis=1,
  )
  b2.edge = 6
  b2._w4(
    ow,
    1,
    "bank_write",
    bank=0,
    addr=2048,
    req_id=0x20010,
    bm=0xF0,
    be=0xF0,
    payload=b"\x00\x00\x00\x00\x05\x06\x07\x08" + b"\x00" * 24,
    vis=1,
  )
  with pytest.raises(CaptureError, match="bank port exclusivity violation"):
    verify_w4_physical_stream(b2.w4_rows, frames=frames, uce_rows=b2.uce_rows)


@pytest.mark.parametrize(
  ("mutant", "expected_match"),
  [
    ("wrong_bank", "physical bank mismatch"),
    ("wrong_row_addr", "physical bank row_addr mismatch"),
    ("wrong_beat_mask", "bank beat mask mismatch"),
    ("wrong_bank_write_byte", "bank_write byte mismatch"),
    ("wrong_store_visible_addr", "store_visible addr mismatch"),
    ("wrong_deliver_byte", "bank_read_deliver byte mismatch"),
    ("wrong_deliver_subid", "unmatched bank_read_deliver"),
    ("wrong_vec_rsp_subid", "unmatched vec_rsp"),
    ("wrong_vec_rsp_byte", "vec_rsp lane"),
    ("wrong_scalar_rsp_byte", "scalar_rsp byte"),
    ("wrong_scalar_rsp_sign_ext", "extension mismatch"),
    ("wrong_scalar_rsp_pc", "scalar_rsp pc="),
    ("unadmitted_frame_gen", "unadmitted frame_generation"),
    ("missing_uce", "missing prior uce_issue"),
    ("unclosed_at_eof", "unclosed CPU req"),
    ("missing_mfe_at_eof", "boundary MFE txn"),
  ],
)
def test_synthetic_first_error_rejection(mutant: str, expected_match: str) -> None:
  frames, b, _ow = _build_unseen_layout_case()
  w4 = [dict(r) for r in b.w4_rows]
  uce = [dict(r) for r in b.uce_rows]
  mfe = dict(b.mfe_txns)

  def _first(pk: str, *, skip: int = 0) -> dict[str, Any]:
    hits = [r for r in w4 if r["path_kind"] == pk]
    return hits[skip]

  if mutant == "wrong_bank":
    r = _first("bank_write", skip=2)
    r["bank"] = (int(r["bank"]) + 1) % 16
  elif mutant == "wrong_row_addr":
    r = _first("bank_read_issue")
    r["addr"] = int(r["addr"]) + 32
  elif mutant == "wrong_beat_mask":
    r = _first("bank_write", skip=2)
    r["byte_mask"] = "0x1"
  elif mutant == "wrong_bank_write_byte":
    r = _first("bank_write", skip=2)
    raw = bytearray.fromhex(r["payload_hex"])
    raw[0] ^= 0x01
    r["payload_hex"] = raw.hex()
  elif mutant == "wrong_store_visible_addr":
    r = _first("store_visible", skip=1)
    r["addr"] = int(r["addr"]) + 4
  elif mutant == "wrong_deliver_byte":
    r = _first("bank_read_deliver")
    raw = bytearray.fromhex(r["payload_hex"])
    raw[0] ^= 0x01
    r["payload_hex"] = raw.hex()
  elif mutant == "wrong_deliver_subid":
    r = _first("bank_read_deliver")
    r["req_id"] = hex(int(r["req_id"], 16) ^ 1)
  elif mutant == "wrong_vec_rsp_subid":
    r = _first("vec_rsp")
    r["req_id"] = hex(int(r["req_id"], 16) ^ 1)
  elif mutant == "wrong_vec_rsp_byte":
    r = _first("vec_rsp")
    raw = bytearray.fromhex(r["payload_hex"])
    raw[0] ^= 0x01
    r["payload_hex"] = raw.hex()
  elif mutant == "wrong_scalar_rsp_byte":
    r = next(r for r in w4 if r["path_kind"] == "scalar_rsp" and r["payload_hex"])
    raw = bytearray.fromhex(r["payload_hex"])
    raw[0] ^= 0x01
    r["payload_hex"] = raw.hex()
  elif mutant == "wrong_scalar_rsp_sign_ext":
    # Second scalar read is `lh` of negative BF16-ish 0x8382 -> sign-extended high bytes must be 0xFFFF.
    r = [r for r in w4 if r["path_kind"] == "scalar_rsp" and r["payload_hex"]][1]
    raw = bytearray.fromhex(r["payload_hex"])
    raw[3] = 0x00
    r["payload_hex"] = raw.hex()
  elif mutant == "wrong_scalar_rsp_pc":
    r = _first("scalar_rsp")
    r["addr"] = int(r["addr"]) + 4
  elif mutant == "unadmitted_frame_gen":
    r = _first("vec_req")
    r["frame_generation"] = "0x9"
  elif mutant == "missing_uce":
    uce = [r for r in uce if int(r["op_seq"]) != 1]
  elif mutant == "unclosed_at_eof":
    last_rsp_idx = max(i for i, r in enumerate(w4) if r["path_kind"] in ("vec_rsp", "scalar_rsp"))
    w4.pop(last_rsp_idx)
  elif mutant == "missing_mfe_at_eof":
    w4 = [r for r in w4 if int(r["req_id"], 16) != 0x102]

  with pytest.raises(CaptureError, match=expected_match):
    verify_w4_physical_stream(w4, frames=frames, uce_rows=uce, mfe_txns=mfe)


def _overlay_w4_mutation(
  src_passive: Path, tmp_dir: Path, mut_lines: list[int], field: str, values: list[Any]
) -> Path:
  """Create lightweight read-only symlink overlay of `passive/`, copying ONLY mutated `w4_payload.jsonl`."""
  dst_passive = tmp_dir / "passive"
  dst_probe = dst_passive / "probe"
  dst_probe.mkdir(parents=True, exist_ok=True)
  for item in src_passive.iterdir():
    if item.name != "probe":
      os.symlink(item, dst_passive / item.name)
  for item in (src_passive / "probe").iterdir():
    if item.name != "w4_payload.jsonl":
      os.symlink(item, dst_probe / item.name)
  by_line = dict(zip(mut_lines, values, strict=True))
  with (
    (src_passive / "probe/w4_payload.jsonl").open("r", encoding="utf-8") as fin,
    (dst_probe / "w4_payload.jsonl").open("w", encoding="utf-8") as fout,
  ):
    for lineno, raw in enumerate(fin, start=1):
      if lineno in by_line:
        obj = json.loads(raw)
        obj[field] = by_line[lineno]
        fout.write(json.dumps(obj, separators=(",", ":")) + "\n")
      else:
        fout.write(raw)
  return dst_passive


_REAL_SKIP = pytest.mark.skipif(
  not (ATTEMPT_ROOT.is_dir() and REVIEW_ROOT.is_dir()),
  reason="real attempt-v4-25-r3 capture or review counterexamples not present",
)


@_REAL_SKIP
def test_real_ex5_r04_counterexamples(tmp_path: Path) -> None:
  src_passive = ATTEMPT_ROOT / "runs/cu_n4_matmul_add_matmul/dual/passive"
  req = json.loads((src_passive / "probe/request.json").read_text(encoding="utf-8"))
  win = json.loads((src_passive / "window.json").read_text(encoding="utf-8"))
  last_edge = int(win["status"]["0"]["posedge_count"])
  run_id = str(req["run"])

  # Pristine passes.
  counts = verify_w4_capture(
    src_passive, instances=4, last_edge=last_edge, run_id=run_id, probe_req=req, window=win
  )
  assert counts["vec_reads"] > 0 and counts["scalar_writes"] > 0

  # All 4 review counterexamples in ex5_delivery.json MUST fail locating first error.
  cases = json.loads((REVIEW_ROOT / "ex5_delivery.json").read_text(encoding="utf-8"))
  for name, spec in cases.items():
    if name == "pristine":
      continue
    dst_p = _overlay_w4_mutation(
      src_passive, tmp_path / name, [int(spec["line"])], str(spec["field"]), [spec["after"]]
    )
    with pytest.raises(CaptureError) as exc_info:
      verify_w4_capture(dst_p, instances=4, last_edge=last_edge, run_id=run_id, probe_req=req, window=win)
    assert f"line={spec['line']}" in str(exc_info.value)


@_REAL_SKIP
def test_real_triad_r24_counterexamples(tmp_path: Path) -> None:
  src_cap = ATTEMPT_ROOT / "architecture/repair_w4_cross_path_ordering/ex5_raw_triad"
  pristine = verify_w4_raw_triad_capture(src_cap, instances=4)
  assert pristine["legs"]["sw_to_vle32"] >= 2
  assert pristine["legs"]["vse16_to_lhu"] >= 8
  assert pristine["legs"]["sh_to_vle16"] >= 2

  # All 13 mutants in triad_mutants.json (6 byte flips + 7 structural) MUST fail locating first error.
  cases = json.loads((REVIEW_ROOT / "triad_mutants.json").read_text(encoding="utf-8"))
  for name, spec in cases.items():
    if name == "pristine":
      continue
    mut_cap = tmp_path / name
    _overlay_w4_mutation(
      src_cap / "passive", mut_cap, [int(x) for x in spec["lines"]], str(spec["field"]), list(spec["after"])
    )
    with pytest.raises(CaptureError) as exc_info:
      verify_w4_raw_triad_capture(mut_cap, instances=4)
    first_line = min(int(x) for x in spec["lines"])
    assert f"line={first_line}" in str(exc_info.value)
