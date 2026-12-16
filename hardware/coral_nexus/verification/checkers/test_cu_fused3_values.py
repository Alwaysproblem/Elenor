"""Directed witnesses for fused3 arithmetic, active bytes and owner lifetimes."""

from __future__ import annotations

import struct

import pytest

from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError
from hardware.coral_nexus.verification.checkers.cu_fused3_values import (
  _BF16,
  _DRAIN,
  _FP32,
  _TK2,
  _after_wait,
  _before_drain,
  _carried_stripe,
  _combined_pair,
  _early_matrix,
  _integer,
  _issue_and_stores,
  _live_group,
  _load_bytes,
  _next_post,
  _Op,
  _relu,
  _scalar_lane,
  _scratch,
  _step,
  _store_bytes,
)
from hardware.coral_nexus.verification.checkers.cu_multi_program import Chain, Parent
from hardware.coral_nexus.verification.checkers.cu_workloads_check import _ensure_oracle_path
from pipeline_validator.cosim.tile_port import ContextKey, TaskKey
from pipeline_validator.package.cu_operation import ChainBinding, MatrixParent, PhaseGrant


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


def _combined_round() -> tuple[list[_Op], list[Parent]]:
  grant = PhaseGrant(TaskKey(1, 1, 0, 0), ContextKey(0, 0, 1), 9, 5, (0,))
  binding = ChainBinding(grant, 1, 1, 0, 1, 0)
  ops = []
  for i, reg in enumerate((8, 12, 16, 20, 10, 14, 18, 22)):
    load = _op("vle16.v", 0x02005007 | reg << 7, 0, addr=32 * i)
    load.mode = _TK2
    load.data = _load_bytes(load, {"mask": 0xFFFFFFFF, "data": [0] * 8})
    ops.append(load)
  macs = []
  for i, reg in enumerate((8, 10)):
    matrix = MatrixParent(binding, len(ops), 4 * len(ops), "mac", "BF16-MAC-TK2", 0)
    sources = tuple(range(4 * i, 4 * i + 4))
    macs.append(Parent(matrix, 4, 1, 16, matrix.pc, 20, sources=sources))
    ops.append(_op("vtfmm.alt.tvv", 0xF20810F7 | reg << 20 | (reg + 8) << 15, 0))
  ops.append(_op("vsetivli", 0xCC8 << 20 | 8 << 15 | 0x7057, 0))
  read = _op("vle16.v", 0x02005007 | 15 << 15 | 2 << 7, 1, addr=8192)
  read.data = _load_bytes(read, {"mask": 0xFFFF, "data": [1] * 8})
  ops.append(read)
  for seq, op in enumerate(ops):
    op.row["op_seq"] = seq
  return ops, macs


def test_combined_c_read_follows_both_bound_tk2_parents_not_the_first_vle16() -> None:
  ops, macs = _combined_round()
  matrix = _early_matrix(macs, ops)
  read = _next_post(ops, 0, matrix, "vle16.v")
  assert ops[read].addr == 8192 and ops[read].data == struct.pack("<4I", 1, 1, 1, 1)
  _combined_pair(ops, macs, 0, read, 0)
  with pytest.raises(CaptureError, match="missing its next-chain TK2 pair"):
    _combined_pair(ops, macs, 1, read, 0)
  with pytest.raises(CaptureError, match="unclaimed non-C VLE16"):
    _next_post(ops, 0, matrix - {5}, "vle16.v")
  ops[5].mode = _BF16
  with pytest.raises(CaptureError, match="invalid or reused TK2 source"):
    _early_matrix(macs, ops)


@pytest.mark.parametrize("form", ["vzext.vf2", "vsll.vi"])
def test_combined_integer_writer_cannot_overwrite_a_live_operand_or_zero(form: str) -> None:
  ops, macs = _combined_round()
  word = 0x4A032057 | 2 << 20 if form == "vzext.vf2" else 0x96083057 | 4 << 20
  ops[4] = _op(form, word | 8 << 7, 0, fp32=True)
  with pytest.raises(CaptureError, match="overwritten live vector group from seq 0 at seq 4"):
    _early_matrix(macs, ops)
  zero = _op("vle32.v", 0x02006007 | 30 << 7, 0, fp32=True)
  with pytest.raises(CaptureError, match="overwritten live vector group"):
    _live_group([zero, _op(form, word | 30 << 7, 0, fp32=True)], 0, 2, 2)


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


def test_grouped_scratch_rejects_wrong_unsampled_lane_and_late_completion() -> None:
  lanes = (1, 2, 3, 4, 5, 6, 7, 0x8000)
  read = _op("vle32.v", 0x02006007 | 17 << 15 | 26 << 7, 1 << 16, fp32=True, addr=10240)
  read.accepted = 19
  read.data = struct.pack("<8I", *(x << 16 for x in lanes))
  with pytest.raises(CaptureError, match="stale FP32 scratch"):
    _scratch(read, lanes, 10240, 19)
  read.data = read.data[:-4] + bytes(4)
  with pytest.raises(CaptureError, match="wrong or stale FP32 scratch"):
    _scratch(read, lanes, 10240, 18)


@pytest.mark.parametrize(("reg", "base"), [(15, 8192), (16, 6144)])
def test_grouped_pointer_cannot_repeat_the_last_stripe(reg: int, base: int) -> None:
  step = _op("addi", 0x13 | 16 << 20 | reg << 15 | reg << 7, base + 48)
  with pytest.raises(CaptureError, match="pointer step"):
    _step(step, reg, base + 48)


@pytest.mark.parametrize("before_max", [True, False])
def test_grouped_input_and_result_live_through_their_last_use(before_max: bool) -> None:
  read = _op("vle32.v", 0x02006007 | 17 << 15 | 26 << 7, 0, fp32=True)
  maximum = _op("vfmax.vv", 0x1A001057 | 26 << 20 | 30 << 15 | 26 << 7, 0, fp32=True)
  narrow = _op("vfncvtbf16.f.f.w", 0x4A0E9057 | 26 << 20 | 24 << 7, 0)
  store = _op("vse16.v", 0x02005027 | 16 << 15 | 24 << 7, 0)
  if before_max:
    overwrite = _op("vle16.v", 0x02005007 | 26 << 7, 0)
    ops = [read, overwrite, maximum, narrow, store]
  else:
    overwrite = _op("vfncvtbf16.f.f.w", 0x4A0E9057 | 6 << 20 | 27 << 7, 0)
    ops = [read, maximum, overwrite, narrow, store]
  for seq, op in enumerate(ops):
    op.row["op_seq"] = seq
  with pytest.raises(CaptureError, match="overwritten live vector group"):
    _carried_stripe(ops, 26, read, maximum, narrow, store)


def test_store_from_prime_cannot_complete_same_measured_seq() -> None:
  store = _op("sw", 0x2023 | 29 << 20, 0, addr=10240)
  lane = {"op_seq": 0, "valid": 1, "ready": 1, "pc": 512, "inst": store.row["instruction"]}
  acceptance = {"edge": 11, "issue_ctx": 0, "lanes": [lane]}
  prior = [{"ctx_slot": 0, "ctx_generation": 0, "op_seq": 0, "subop_id": 0}]
  sparse = {"store_completion_source": prior, "store_completion_delivered": prior}
  with pytest.raises(CaptureError, match="input_error: foreign C041 store owner"):
    _issue_and_stores([store], iter([(acceptance, {}), ({"edge": 12, "lanes": []}, sparse)]), 11, 12, 10)


def test_interleaved_group_cannot_lose_only_its_high_register() -> None:
  zero = _op("vle32.v", 0x02006007 | 30 << 7, 0, fp32=True)
  narrow = _op("vfncvtbf16.f.f.w", 0x4A0E9057 | 4 << 20 | 31 << 7, 0)
  with pytest.raises(CaptureError, match="overwritten live vector group"):
    _live_group([zero, narrow], 0, 2, 2)

  row = _op("vtmv.v.t", 0x43F06057 | 5 << 15 | 4 << 7, 0)
  narrow = _op("vfncvtbf16.f.f.w", 0x4A0E9057 | 8 << 20 | 6 << 7, 0)
  narrow.mode = _DRAIN
  with pytest.raises(CaptureError, match="overwritten live vector group"):
    _live_group([row, narrow], 0, 2, 4)


def test_early_stripes_wait_for_own_wakeup_and_close_before_next_drain() -> None:
  grant = PhaseGrant(TaskKey(1, 1, 0, 0), ContextKey(0, 0, 1), 9, 5, (0,))
  chain = Chain(ChainBinding(grant, 0, 1, 0, 0, 0), {"move_key": 3}, end_seq=10)
  wait = {"action": chain.entry, "op_seq": 11, "retired": 20, "success": 37}
  assert _after_wait(chain, wait) == 37
  with pytest.raises(CaptureError, match="matching chain END and WAIT"):
    _after_wait(chain, {**wait, "action": {"move_key": 6}})

  following = Chain(ChainBinding(grant, 1, 1, 0, 1, 0), {"move_key": 6})
  drain = MatrixParent(following.binding, 100, 32, "drain", "FP32-MAC", 0, 0)
  following.parents.append(Parent(drain, 5, 1, 16, 32, 180))
  following.drain_edges = {150: 0, 151: 1}
  store = _op("vse16.v", 0x02005027 | 24 << 7, 0)
  store.row["op_seq"] = 90
  store.closed = 150
  with pytest.raises(CaptureError, match="before the next chain drain"):
    _before_drain(store, following)
  store.closed = 149
  store.row["op_seq"] = 101
  with pytest.raises(CaptureError, match="before the next chain drain"):
    _before_drain(store, following)
