"""Directed witnesses for deferred fused3 arithmetic, active bytes and owner lifetimes."""

from __future__ import annotations

import struct

import pytest

from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError
from hardware.coral_nexus.verification.checkers.cu_fused3_values import (
  _BF16,
  _FP32,
  _integer,
  _issue_and_stores,
  _load_bytes,
  _Op,
  _relu,
  _scalar_lane,
  _store_bytes,
)
from hardware.coral_nexus.verification.checkers.cu_workloads_check import _ensure_oracle_path


def _op(form: str, word: int, sample: int, *, fp32: bool = False, addr: int | None = None) -> _Op:
  vector = form.startswith("v")
  row = {
    "ctx_slot": 0,
    "ctx_generation": 1,
    "op_seq": 0,
    "pc": 512,
    "instruction": word,
    "raw_debug_idx": (64 if vector else 0) + ((word >> 7) & 31),
    "scalar_data_low32": sample,
    "flags_valid": 0,
    "fflags": 0,
  }
  return _Op(row, form, 20, _FP32 if fp32 else _BF16, addr, issue=11)


def test_shift_is_unsigned_bit_placement_even_for_snan() -> None:
  lanes = (0xFF81, 1, 0, 0, 0x8000, 0, 0, 0)
  load = _op("vle16.v", 0x02005007 | 2 << 7, 0x0001FF81)
  extend = _op("vzext.vf2", 0x4A032057 | 2 << 20 | 4 << 7, 0xFF81, fp32=True)
  shift = _op("vsll.vi", 0x96083057 | 4 << 20 | 6 << 7, 0x80000000, fp32=True)
  _integer(load, extend, shift, lanes)
  extend.row["scalar_data_low32"] = 0xFFFFFF81
  with pytest.raises(CaptureError, match="low word mismatch"):
    _integer(load, extend, shift, lanes)
  extend.row["scalar_data_low32"] = 0xFF81
  shift.row.update(flags_valid=1, fflags=16)
  with pytest.raises(CaptureError, match="flags mismatch"):
    _integer(load, extend, shift, lanes)


def test_relu_checks_unsampled_lanes_positive_zero_and_arithmetic_flags() -> None:
  _ensure_oracle_path()
  lanes = (0x8000, 0xBF80, 0x7F81, 0x7FC0, 0x3F80, 1, 0xFF80, 0x7F80)
  y = struct.pack("<8H", 0, 0, 0, 0, 0x3F80, 1, 0, 0x7F80)
  maximum = _op("vfmax.vv", 0x1A001057 | 6 << 20 | 30 << 15 | 26 << 7, 0, fp32=True)
  maximum.row.update(flags_valid=1, fflags=16)
  narrow = _op("vfncvtbf16.f.f.w", 0x4A0E9057 | 26 << 20 | 24 << 7, 0)
  store = _op("vse16.v", 0x02005027 | 24 << 7, 0)
  assert _relu(lanes, 30, 6, maximum, narrow, store, y) == (16, 0)
  with pytest.raises(CaptureError, match="delivered Y"):
    _relu(lanes, 30, 6, maximum, narrow, store, y[:-2] + b"\0\0")
  with pytest.raises(CaptureError, match="positive zero"):
    _relu(lanes, 8, 6, maximum, narrow, store, y)
  maximum.row.update(flags_valid=0, fflags=0)
  with pytest.raises(CaptureError, match="flags mismatch"):
    _relu(lanes, 30, 6, maximum, narrow, store, y)


def test_half_line_uses_the_addressed_bytes_not_a_popcount() -> None:
  load = _op("vle16.v", 0x02005007 | 2 << 7, 0x80003F80, addr=0x2010)
  reply = {"mask": 0xFFFF0000, "data": [0xDEADBEEF] * 4 + [0x80003F80, 1, 2, 3]}
  assert _load_bytes(load, reply) == struct.pack("<4I", 0x80003F80, 1, 2, 3)
  with pytest.raises(CaptureError, match="byte coverage"):
    _load_bytes(load, {**reply, "mask": 0xFFFF})
  store = _op("vse16.v", 0x02005027 | 24 << 7, 0, addr=0x1810)
  with pytest.raises(CaptureError, match="store bytes"):
    _store_bytes(store, {"pc": 512, "addr": 0x1800, "enables": 0xFFFF})


def test_scalar_rejects_stale_scratch_and_nonzero_low_bits() -> None:
  load = _op("lhu", 0x5003 | 29 << 7, 0xBF80, addr=8192)
  shift = _op("slli", 0x1013 | 16 << 20 | 29 << 15 | 29 << 7, 0xBF800000)
  store = _op("sw", 0x2023 | 29 << 20, 0, addr=10240)
  _scalar_lane(load, shift, store, 0xBF80, 8192, 10240, 10)
  with pytest.raises(CaptureError, match="scratch reuse"):
    _scalar_lane(load, shift, store, 0xBF80, 8192, 10240, 11)
  shift.row["scalar_data_low32"] |= 1
  with pytest.raises(CaptureError, match="scratch store"):
    _scalar_lane(load, shift, store, 0xBF80, 8192, 10240, 10)


def test_store_from_prime_cannot_complete_same_measured_seq() -> None:
  store = _op("sw", 0x2023 | 29 << 20, 0, addr=10240)
  lane = {"op_seq": 0, "valid": 1, "ready": 1, "pc": 512, "inst": store.row["instruction"]}
  acceptance = {"edge": 11, "issue_ctx": 0, "lanes": [lane]}
  prior = [{"ctx_slot": 0, "ctx_generation": 0, "op_seq": 0, "subop_id": 0}]
  sparse = {"store_completion_source": prior, "store_completion_delivered": prior}
  with pytest.raises(CaptureError, match="input_error: foreign C041 store owner"):
    _issue_and_stores([store], iter([(acceptance, {}), ({"edge": 12, "lanes": []}, sparse)]), 11, 12, 10)
