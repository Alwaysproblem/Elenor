"""Unit tests for T011 Phase A cn_probe_rvv_service/v1 reader and bottleneck attribution."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest

from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError
from hardware.coral_nexus.verification.checkers.rvv_service_check import (
  STREAM_SCHEMA,
  attribute,
  read_service,
)


def _write_jsonl(path: Path, records: list[dict[str, Any]]) -> Path:
  with path.open("w", encoding="utf-8", newline="\n") as f:
    for rec in records:
      f.write(json.dumps(rec, separators=(",", ":")) + "\n")
  return path


def _header(dp_lanes: int = 3, rs_lanes: int = 2, tile: int = 0) -> dict[str, Any]:
  return {"schema": STREAM_SCHEMA, "tile": tile, "dp_lanes": dp_lanes, "rs_lanes": rs_lanes}


def _row(
  edge: int,
  *,
  o: int = 0,
  g: int = 0,
  e: int = 1,
  v: int = 0,
  t: list[int] | None = None,
  r: list[int] | None = None,
  p: int = 0,
  q: int = 0,
  u: int = 0,
  a: int = 0,
) -> dict[str, Any]:
  return {
    "edge": edge,
    "o": o,
    "g": g,
    "e": e,
    "v": v,
    "t": [0, 0] if t is None else t,
    "r": [0, 0] if r is None else r,
    "p": p,
    "q": q,
    "u": u,
    "a": a,
  }


def _trailer(records: int, complete: bool = True) -> dict[str, Any]:
  return {"event": "end", "records": records, "complete": complete}


def _clean_stream() -> list[dict[str, Any]]:
  """6-edge clean stream with active window [2..5].

  Edge 1 (pre-window): idle, o=0, u=0.
  Edge 2 (window start): o=0b011 (lanes 0,1 offered: 2 offers);
    lane 0: rob_rdy=1, rs_rdy=1, fire=1 (0b111);
    lane 1: rob_rdy=0, rs_rdy=1, fire=0 (0b010);
    -> g = 0b010_111 = 0x17. RS empty (v=0), no pop, no result.
  Edge 3: o=0b001 (lane 0 offered: 1 offer);
    lane 0: rob_rdy=1, rs_rdy=0, fire=0 (0b001);
    -> g = 0x01. RS has lane 0 & 1 valid (v=0b11), t=[0b0001, 0b0010], r=[0b0001, 0b0010],
    both popped (p=0b11). Unit 0 result valid & blocked (u=0b00_01 = 0x1), no grant.
  Edge 4: o=0, g=0. RS has lane 0 valid (v=0b01), t=[0b0100, 0], r=[0b0001, 0b0001],
    not popped (p=0) -> head_wait, units_idle_with_work.
    Unit 0 result valid & ready (u=0b00_11 = 0x3), grant unit 0 (a=0b01).
  Edge 5 (window end): o=0, g=0. RS lane 0 popped (v=0b01, t=[0b0001, 0], r=[0b0001, 0], p=0b01).
    Unit 1 result valid & ready (u=0b11_00 = 0xC), grant unit 1 (a=0b10).
  Edge 6 (post-window): idle, o=0, u=0.
  """
  rows = [
    _row(1),
    _row(2, o=0b011, g=0b010_111, e=1, v=0, p=0, u=0, a=0),
    _row(
      3,
      o=0b001,
      g=0b001,
      e=0,
      v=0b11,
      t=[0b0001, 0b0010],
      r=[0b0001, 0b0010],
      p=0b11,
      q=0b11,
      u=0b00_01,
      a=0,
    ),
    _row(4, o=0, g=0, e=1, v=0b01, t=[0b0100, 0], r=[0b0001, 0b0001], p=0, u=0b00_11, a=0b01),
    _row(5, o=0, g=0, e=1, v=0b01, t=[0b0001, 0], r=[0b0001, 0], p=0b01, q=0b01, u=0b11_00, a=0b10),
    _row(6),
  ]
  return [_header(), *rows, _trailer(len(rows))]


def test_clean_stream_hand_computed_counts(tmp_path: Path) -> None:
  path = _write_jsonl(tmp_path / "clean.jsonl", _clean_stream())
  header, rows = read_service(path)
  assert len(rows) == 6
  rec = attribute(rows, header)

  assert rec["schema"] == STREAM_SCHEMA
  assert rec["first_edge"] == 2
  assert rec["last_edge"] == 5
  assert rec["window_edges"] == 4

  # Hand-computed over edges 2, 3, 4, 5:
  assert rec["dispatch"] == {
    "offers": 3,  # edge 2: 2, edge 3: 1
    "fires": 1,  # edge 2 lane 0
    "offer_cycles": 2,  # edges 2, 3
    "rob_wait_cycles": 1,  # edge 2 lane 1
    "rs_wait_cycles": 1,  # edge 3 lane 0
    "rob_not_ready_cycles": 2,  # edges 4, 5: lane 0 ROB-ready bit clear
  }
  assert rec["issue"] == {
    "pops": [2, 1],  # unit 0: edges 3,5; unit 1: edge 3
    "head_wait_cycles": 1,  # edge 4
    "tail_ready_cycles": 0,  # edge 4 has lane 1 invalid
    "rs_empty_cycles": 1,  # edge 2
    "issue_cycles": 2,  # edges 3, 5
    "issue_histogram": [2, 1, 1],  # 0, 1, then 2 accepts per edge
    "rs_le_one_cycles": 3,  # edges 2, 4, 5
  }
  assert rec["return"] == {
    "valid_cycles": [2, 1],  # unit 0: edges 3,4; unit 1: edge 5
    "blocked_cycles": [1, 0],  # unit 0: edge 3
    "grants": [1, 1],  # unit 0: edge 4; unit 1: edge 5
    "units_idle_with_work": 1,  # edge 4
  }
  assert rec["ratios"]["issue_cycle_ratio"] == pytest.approx(2 / 4)
  assert rec["ratios"]["rs_empty_ratio"] == pytest.approx(1 / 4)
  assert rec["ratios"]["head_wait_ratio"] == pytest.approx(1 / 4)
  assert rec["ratios"]["tail_ready_of_head_wait_ratio"] == pytest.approx(0.0)
  assert rec["ratios"]["units_idle_with_work_ratio"] == pytest.approx(1 / 4)


def test_head_wait_and_tail_ready_three_edge_example(tmp_path: Path) -> None:
  rows = [
    # Edge 1: head (lane 0) type 0b0100 not ready on either unit (r=[0b0001, 0b0010]),
    # tail (lane 1) type 0b0010 IS ready on unit 1 -> head_wait +1, tail_ready +1.
    _row(1, o=0b001, g=0b111, e=0, v=0b11, t=[0b0100, 0b0010], r=[0b0001, 0b0010], p=0, u=0, a=0),
    # Edge 2: head (lane 0) type 0b0010 IS ready on unit 1 (though not popped),
    # tail (lane 1) type 0b0001 is ready on unit 0 -> head_wait +1, tail_ready +0.
    _row(2, o=0, g=0, e=0, v=0b11, t=[0b0010, 0b0001], r=[0b0001, 0b0010], p=0, u=0, a=0),
    # Edge 3: head popped on unit 0, unit 0 result valid to close window -> head_wait +0.
    _row(3, o=0, g=0, e=1, v=0b01, t=[0b0001, 0], r=[0b0001, 0], p=0b01, q=0b01, u=0b00_11, a=0b01),
  ]
  path = _write_jsonl(tmp_path / "hw.jsonl", [_header(), *rows, _trailer(3)])
  header, parsed = read_service(path)
  rec = attribute(parsed, header)
  assert rec["window_edges"] == 3
  assert rec["issue"]["head_wait_cycles"] == 2
  assert rec["issue"]["tail_ready_cycles"] == 1
  assert rec["ratios"]["tail_ready_of_head_wait_ratio"] == pytest.approx(0.5)


def test_unit_accepts_are_counted_from_q_not_from_the_rs_lane_index(tmp_path: Path) -> None:
  # Edge 1: RS lane 0 is popped but unit 1 accepts it. Edge 2: both lanes, one per unit.
  rows = [
    _row(1, o=0b001, g=0b111, e=1, v=0b01, t=[0b0010, 0], r=[0b0001, 0b0010], p=0b01, q=0b10),
    _row(2, v=0b11, t=[0b0010, 0b0001], r=[0b0001, 0b0010], p=0b11, q=0b11, u=0b11_00),
  ]
  path = _write_jsonl(tmp_path / "crossed.jsonl", [_header(), *rows, _trailer(2)])
  header, parsed = read_service(path)
  rec = attribute(parsed, header)
  assert rec["issue"]["pops"] == [1, 2]
  assert rec["issue"]["issue_cycles"] == 2
  assert rec["issue"]["head_wait_cycles"] == 0


def test_empty_window_incomplete(tmp_path: Path) -> None:
  # Case 1: no offers at all
  p1 = _write_jsonl(tmp_path / "no_offer.jsonl", [_header(), _row(1, u=0b01), _trailer(1)])
  h1, r1 = read_service(p1)
  with pytest.raises(CaptureError, match="empty attribution window"):
    attribute(r1, h1)

  # Case 2: no unit result valid
  p2 = _write_jsonl(tmp_path / "no_res.jsonl", [_header(), _row(1, o=1), _trailer(1)])
  h2, r2 = read_service(p2)
  with pytest.raises(CaptureError, match="empty attribution window"):
    attribute(r2, h2)

  # Case 3: last unit result valid occurs before first offer
  p3 = _write_jsonl(tmp_path / "inv.jsonl", [_header(), _row(1, u=0b01), _row(2, o=1), _trailer(2)])
  h3, r3 = read_service(p3)
  with pytest.raises(CaptureError, match="empty attribution window"):
    attribute(r3, h3)


def test_grant_without_visible_pending_work_is_allowed(tmp_path: Path) -> None:
  # `a` bit set when unit has no pending work is NOT knowable from this stream -> do not reject.
  path = _write_jsonl(tmp_path / "grant.jsonl", [_header(), _row(1, a=0b11), _trailer(1)])
  _, rows = read_service(path)
  assert len(rows) == 1


@pytest.mark.parametrize(
  ("records", "pattern"),
  [
    ([{"tile": 0, "dp_lanes": 3, "rs_lanes": 2}, _trailer(0)], "missing header key"),
    ([{"schema": "wrong/v1", "tile": 0, "dp_lanes": 3, "rs_lanes": 2}, _trailer(0)], "wrong schema"),
    ([_header(dp_lanes=2, rs_lanes=2), _row(1, o=0b100), _trailer(1)], "o exceeds 2-bit width"),
    ([_header(dp_lanes=3, rs_lanes=2), _row(1, v=0b100), _trailer(1)], "v exceeds 2-bit width"),
    ([_header(), _row(1), _row(3), _trailer(2)], "non-contiguous edge"),
    ([{**_header(), "extra": 1}, _trailer(0)], "unknown header key"),
    ([_header(), {**_row(1), "extra": 1}, _trailer(1)], "unknown row key"),
    ([_header(), _row(1), {**_trailer(1), "extra": 1}], "unknown trailer key"),
    ([_header(), _row(1)], "missing trailer"),
    ([_header(), _row(1), _trailer(2)], "trailer records 2 != row count 1"),
    ([_header(), _row(1), _trailer(1, complete=False)], "trailer complete is not true"),
    ([_header(), _row(1), _trailer(1), _row(2)], "row after trailer"),
    ([_header(), _row(1, o=-1), _trailer(1)], "non-integer or negative o"),
    ([_header(), _row(1, o=True), _trailer(1)], "non-integer or negative o"),
    ([_header(rs_lanes=2), _row(1, t=[1, 2, 3]), _trailer(1)], "t length does not match rs_lanes"),
    ([_header(rs_lanes=2), _row(1, r=[1]), _trailer(1)], "r length does not match rs_lanes"),
    ([_header(rs_lanes=2), _row(1, t=[16, 0]), _trailer(1)], r"t\[0\] exceeds 4-bit width"),
    (
      [_header(), _row(1, v=0b01, t=[0b0001, 0b0001], r=[0b0001, 0b0001], p=0b10), _trailer(1)],
      "inconsistent pop mask",
    ),
    ([_header(), _row(1, v=0b01, t=[0b0010, 0], r=[0b0001, 0], p=0b01), _trailer(1)], "ready on no unit"),
    (
      [_header(), _row(1, v=0b01, t=[0b0001, 0], r=[0b0001, 0], p=0b01, q=0b00), _trailer(1)],
      "issued units",
    ),
    (
      [_header(), _row(1, v=0b01, t=[0b0001, 0], r=[0b0001, 0], p=0b01, q=0b100), _trailer(1)],
      "q exceeds 2-bit width",
    ),
    (
      [_header(), _row(1, v=0b01, t=[0b0010, 0], r=[0b0001, 0b0010], p=0b01, q=0b01), _trailer(1)],
      "no compatible assignment",
    ),
    (
      [_header(), _row(1, v=0b11, t=[0b0010, 0b0010], r=[0b0001, 0b0010], p=0b11, q=0b11), _trailer(1)],
      "no compatible assignment",
    ),
  ],
)
def test_framing_rejections(tmp_path: Path, records: list[dict[str, Any]], pattern: str) -> None:
  path = _write_jsonl(tmp_path / "bad.jsonl", records)
  with pytest.raises(CaptureError, match=pattern):
    read_service(path)


def test_a_popped_lane_may_be_ready_only_on_the_other_unit(tmp_path: Path) -> None:
  path = _write_jsonl(
    tmp_path / "cross.jsonl",
    [_header(), _row(1, v=0b01, t=[0b0010, 0], r=[0b0001, 0b0010], p=0b01, q=0b10), _trailer(1)],
  )
  _, rows = read_service(path)
  assert rows[0]["p"] == 0b01


# Fields whose in-range single-bit flips are intentionally NOT detectable by read_service
# because the stream does not carry enough state to cross-check them:
# - e (almost_empty): RS occupancy beyond output-lane valid bits is not in the stream.
# - g (accept gates): dispatch push-fire depends on additional upstream decode/ROB state.
# - u (unit result valid/ready): unit pipeline latency and ROB result-FIFO state are not in the stream.
# - a (arbiter grant): pending work in unit result FIFOs is not knowable from this stream.
# - o (dispatch offer): within dp_lanes width, any offer mask is structurally valid.
# - v, t, r when not violating p & ~v or leaving a popped lane's type ready on no unit.
_INTENTIONALLY_UNDETECTABLE_IN_RANGE_MUTATIONS = (
  "e_flip",
  "g_in_range_flip",
  "u_in_range_flip",
  "a_in_range_flip",
  "o_in_range_flip",
)


def _sweep_detectable_mutations(base: list[dict[str, Any]]) -> list[tuple[str, list[dict[str, Any]]]]:
  """Generate single-row/field mutations on the clean stream that MUST be rejected."""
  mutants: list[tuple[str, list[dict[str, Any]]]] = []

  # 1. Drop any single line (header, any row, or trailer)
  for idx in range(len(base)):
    m = copy.deepcopy(base)
    del m[idx]
    mutants.append((f"drop_line_{idx}", m))

  # 2. Drop any single key from header, a data row (edge 3), or trailer
  for label, line_idx in (("header", 0), ("row3", 3), ("trailer", len(base) - 1)):
    for key in list(base[line_idx].keys()):
      m = copy.deepcopy(base)
      del m[line_idx][key]
      mutants.append((f"drop_{label}_{key}", m))

  # 3. Flip structural/consistency fields on row 3 (index 3, where p=0b11, v=0b11, t=[1,2], r=[1,2])
  # - Flip edge
  m = copy.deepcopy(base)
  m[3]["edge"] += 1
  mutants.append(("flip_row3_edge", m))

  # - Clear v bit 0 while p bit 0 is set (p & ~v)
  m = copy.deepcopy(base)
  m[3]["v"] ^= 0b01
  mutants.append(("flip_row3_v_under_pop", m))

  # - Flip t[0] to a type ready on neither unit while RS lane 0 is popped
  m = copy.deepcopy(base)
  m[3]["t"][0] = 0b0100
  mutants.append(("flip_row3_t0_ready_on_no_unit", m))

  # - Flip r[1] so t[1] & r[1] == 0 while unit 1 is popped
  m = copy.deepcopy(base)
  m[3]["r"][1] = 0b0001
  mutants.append(("flip_row3_r1_mismatch_pop", m))

  # - Out-of-width bit flips on o, g, e, v, p, u, a
  for key, shift in (("o", 3), ("g", 9), ("e", 1), ("v", 2), ("p", 2), ("q", 2), ("u", 4), ("a", 2)):
    m = copy.deepcopy(base)
    m[3][key] |= 1 << shift
    mutants.append((f"overflow_row3_{key}", m))

  # - Flip trailer records and complete
  m = copy.deepcopy(base)
  m[-1]["records"] -= 1
  mutants.append(("flip_trailer_records", m))

  m = copy.deepcopy(base)
  m[-1]["complete"] = False
  mutants.append(("flip_trailer_complete", m))

  return mutants


def test_mutation_sweep_rejects_all_detectable_mutations(tmp_path: Path) -> None:
  base = _clean_stream()
  assert len(_INTENTIONALLY_UNDETECTABLE_IN_RANGE_MUTATIONS) == 5
  mutants = _sweep_detectable_mutations(base)
  assert len(mutants) >= 30
  for name, records in mutants:
    path = _write_jsonl(tmp_path / f"{name}.jsonl", records)
    with pytest.raises(CaptureError, match="INCOMPLETE"):
      read_service(path)
