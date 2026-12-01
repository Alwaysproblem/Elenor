"""Unit tests for pipeline_validator.cosim.native_old_fetch (T-07)."""

from __future__ import annotations

import json
import struct
from pathlib import Path

import pytest

from pipeline_validator.cosim.abi import NativeRetirement
from pipeline_validator.cosim.native_old_fetch import (
  BRANCH_INDEX,
  IMAGE_WORDS,
  NOT_TAKEN_RETIRE_RECORDS,
  SCHEMA,
  TAKEN_RETIRE_RECORDS,
  TAKEN_TARGET_INDEX,
  OldFetchContradiction,
  OldFetchIncomplete,
  check_old_fetch,
  replay_old_fetch,
)


def _encode_beq(offset_bytes: int, rs1: int = 5, rs2: int = 6) -> int:
  assert offset_bytes % 2 == 0
  imm = offset_bytes & 0x1FFF
  b12 = (imm >> 12) & 1
  b11 = (imm >> 11) & 1
  b10_5 = (imm >> 5) & 0x3F
  b4_1 = (imm >> 1) & 0xF
  return (
    (b12 << 31) | (b10_5 << 25) | (rs2 << 20) | (rs1 << 15) | (0 << 12) | (b4_1 << 8) | (b11 << 7) | 0x63
  )


def _fake_redirect_text() -> tuple[bytes, tuple[int, ...]]:
  words = [0x00000013 + (i << 20) for i in range(IMAGE_WORDS)]
  words[BRANCH_INDEX] = _encode_beq(4 * (TAKEN_TARGET_INDEX - BRANCH_INDEX))
  return struct.pack(f"<{IMAGE_WORDS}I", *words), tuple(words)


def _lane(ctx: int, gen: int, op_seq: int, pc: int, inst: int, *, edge: int = 10) -> NativeRetirement:
  words = [0] * 16
  words[0] = ctx
  words[1] = gen
  words[2] = op_seq
  words[4] = pc
  words[5] = inst
  return NativeRetirement(edge_ordinal=edge, lane=0, words=tuple(words))


def _owners(text: bytes, *, dual: bool = True) -> list[dict]:
  rows = [
    {
      "ctx_slot": 0,
      "ctx_generation": 0,
      "first_op_seq": 0,
      "retire_records": TAKEN_RETIRE_RECORDS,
      "text_base": 0x0,
      "text": text,
    }
  ]
  if dual:
    rows.append(
      {
        "ctx_slot": 1,
        "ctx_generation": 0,
        "first_op_seq": 0,
        "retire_records": NOT_TAKEN_RETIRE_RECORDS,
        "text_base": 0x0,
        "text": text,
      }
    )
  return rows


def _genuine_stream(words: tuple[int, ...], *, dual: bool = True) -> list[tuple[int, NativeRetirement]]:
  out: list[tuple[int, NativeRetirement]] = []
  taken_idx = list(range(0, BRANCH_INDEX + 1)) + list(range(TAKEN_TARGET_INDEX, IMAGE_WORDS))
  for seq, widx in enumerate(taken_idx):
    out.append((0, _lane(0, 0, seq, 4 * widx, words[widx], edge=100 + seq)))
  if dual:
    for seq in range(NOT_TAKEN_RETIRE_RECORDS):
      out.append((0, _lane(1, 0, seq, 4 * seq, words[seq], edge=200 + seq)))
  return out


def test_genuine_c1_and_c2_pass() -> None:
  text, words = _fake_redirect_text()
  for dual in (False, True):
    res = check_old_fetch(_genuine_stream(words, dual=dual), owners=_owners(text, dual=dual))
    assert res["schema"] == SCHEMA
    assert res["verdict"] == "GENUINE"
    assert res["violation_count"] == 0
    assert all(owner["intact"] for owner in res["owners"])


def test_old_epoch_fallthrough_retired_is_typed_defect_with_peer_intact() -> None:
  text, words = _fake_redirect_text()
  leaked_idx = (
    list(range(0, BRANCH_INDEX + 1)) + list(range(16, 32)) + list(range(TAKEN_TARGET_INDEX, IMAGE_WORDS))
  )
  stream: list[tuple[int, NativeRetirement]] = [
    (0, _lane(0, 0, seq, 4 * widx, words[widx], edge=100 + seq)) for seq, widx in enumerate(leaked_idx)
  ]
  for seq in range(NOT_TAKEN_RETIRE_RECORDS):
    stream.append((0, _lane(1, 0, seq, 4 * seq, words[seq], edge=300 + seq)))
  res = check_old_fetch(stream, owners=_owners(text, dual=True))
  assert res["verdict"] == "OLD_EPOCH_ACCEPTED"
  assert res["violation_count"] == 1
  v = res["violations"][0]
  assert v["code"] == "old_epoch_fallthrough_retired"
  assert v["ctx_slot"] == 0
  assert v["op_seq"] == 5
  assert v["expected_pc"] == 0x9C
  assert v["observed_pc"] == 0x40
  assert v["fallthrough_count"] == 16
  assert res["owners"][1]["intact"] is True


def test_peer_corruption_prevents_clean_old_epoch_classification() -> None:
  text, words = _fake_redirect_text()
  leaked_idx = (
    list(range(0, BRANCH_INDEX + 1)) + list(range(16, 20)) + list(range(TAKEN_TARGET_INDEX, IMAGE_WORDS))
  )
  stream: list[tuple[int, NativeRetirement]] = [
    (0, _lane(0, 0, seq, 4 * widx, words[widx], edge=100 + seq)) for seq, widx in enumerate(leaked_idx)
  ]
  # Truncate peer Context 1 stream
  for seq in range(NOT_TAKEN_RETIRE_RECORDS - 2):
    stream.append((0, _lane(1, 0, seq, 4 * seq, words[seq], edge=300 + seq)))
  res = check_old_fetch(stream, owners=_owners(text, dual=True))
  assert res["verdict"] == "CORRUPTED"
  assert {v["code"] for v in res["violations"]} == {"old_epoch_fallthrough_retired", "peer_fetch_corrupted"}


def test_replay_old_fetch_detects_tampering(tmp_path: Path) -> None:
  text, words = _fake_redirect_text()
  owners = _owners(text, dual=False)
  stream = _genuine_stream(words, dual=False)
  witness = check_old_fetch(stream, owners=owners)
  lines = [
    json.dumps({"tile": t, "edge_ordinal": lane.edge_ordinal, "lane": lane.lane, "words": list(lane.words)})
    for t, lane in stream
  ]
  (tmp_path / "retirements.jsonl").write_text("\n".join(lines) + "\n")
  replayed = replay_old_fetch(tmp_path, {"old_fetch": witness}, owners=owners)
  assert replayed == witness

  tampered = dict(witness, verdict="OLD_EPOCH_ACCEPTED")
  with pytest.raises(OldFetchContradiction):
    replay_old_fetch(tmp_path, {"old_fetch": tampered}, owners=owners)

  with pytest.raises(OldFetchIncomplete):
    replay_old_fetch(tmp_path, {}, owners=owners)
