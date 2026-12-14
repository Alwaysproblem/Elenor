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
  handshake_counts,
  read_service,
  summarize,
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
  """Three accepted operations, two units. Attribution edges 2..6, FIFO drains at 7.

  Two pushes at edge 2, one at edge 3; the other offers wait for ROB then RS.
  Both units issue on 3, unit 0 stalls its first result on 4 and issues again on 5.
  The two transfers on 5 and the final one on 6 are granted on edges 6 and 7.
  """
  rows = [
    _row(1),
    _row(2, o=0b111, g=0b010_111_111),
    _row(3, o=0b011, g=0b001_111, e=0, v=0b11, t=[0b0001, 0b0010], r=[0b0001, 0b0010], p=0b11, q=0b11),
    _row(4, v=1, t=[4, 0], r=[1, 1], u=0b00_01),
    _row(5, v=1, t=[4, 0], r=[4, 0], p=1, q=1, u=0b11_11),
    _row(6, u=0b00_11, a=0b11),
    _row(7, a=0b01),
  ]
  return [_header(), *rows, _trailer(len(rows))]


def test_clean_stream_hand_computed_counts(tmp_path: Path) -> None:
  path = _write_jsonl(tmp_path / "clean.jsonl", _clean_stream())
  header, rows = read_service(path)
  assert len(rows) == 7
  rec = attribute(rows, header)

  assert rec["schema"] == STREAM_SCHEMA
  assert rec["first_edge"] == 2
  assert rec["last_edge"] == 6
  assert rec["window_edges"] == 5

  # FIFO grants are checked through the end of the capture, not clipped to 2..6.
  assert rec["dispatch"] == {
    "offers": 5,
    "fires": 3,
    "offer_cycles": 2,  # edges 2, 3
    "rob_wait_cycles": 1,  # edge 2 lane 2
    "rs_wait_cycles": 1,  # edge 3 lane 1
    "rob_not_ready_cycles": 3,  # edges 4..6
  }
  assert rec["issue"] == {
    "pops": [2, 1],  # unit 0: edges 3,5; unit 1: edge 3
    "head_wait_cycles": 1,  # edge 4
    "tail_ready_cycles": 0,  # edge 4 has lane 1 invalid
    "rs_empty_cycles": 2,
    "issue_cycles": 2,  # edges 3, 5
    "issue_histogram": [3, 1, 1],
    "rs_le_one_cycles": 4,
  }
  assert rec["return"] == {
    "valid_cycles": [3, 1],
    "blocked_cycles": [1, 0],
    "transfers": [2, 1],
    "grants": [2, 1],
    "last_grant_edge": 7,
    "units_idle_with_work": 1,  # edge 4
  }
  assert rec["ratios"]["issue_cycle_ratio"] == pytest.approx(2 / 5)
  assert rec["ratios"]["rs_empty_ratio"] == pytest.approx(2 / 5)
  assert rec["ratios"]["head_wait_ratio"] == pytest.approx(1 / 5)
  assert rec["ratios"]["tail_ready_of_head_wait_ratio"] == pytest.approx(0.0)
  assert rec["ratios"]["units_idle_with_work_ratio"] == pytest.approx(1 / 5)
  assert rec["ratios"]["return_blocked_ratio"] == pytest.approx(1 / 4)
  assert rec["ratios"]["dispatch_accept_ratio"] == pytest.approx(3 / 5)


def test_window_counts_distinguish_lane_counts_from_stalled_edges(tmp_path: Path) -> None:
  header, rows = read_service(_write_jsonl(tmp_path / "service.jsonl", _clean_stream()))
  full = handshake_counts(iter(rows), header)
  assert full["edges"] == 7
  assert full["dispatch_stall_edges"] == 2
  assert full["rob_wait_edges"] == full["rs_wait_edges"] == 1
  assert full["offer_lanes"] == [2, 2, 1]
  assert full["push_lanes"] == [2, 1, 0]
  assert full["head_wait_edges"] == full["return_blocked_edges"] == 1
  assert full["unit_blocked"] == [1, 0]
  assert full["rs_pops"] == full["unit_issues"] == [2, 1]
  assert full["unit_transfers"] == full["unit_grants"] == [2, 1]
  assert full["issue_histogram"] == [5, 1, 1]

  # A subwindow need not balance: one later FIFO grant belongs outside it.
  clip = handshake_counts(rows[2:6], header)
  assert clip["unit_transfers"] == [2, 1] and clip["unit_grants"] == [1, 1]
  assert clip["dispatch_stall_edges"] == 1 and clip["rob_wait_edges"] == 0


def test_partial_dispatch_and_concurrent_waits_are_unions(tmp_path: Path) -> None:
  # First example is from the 4K run. Only lane 0 is pushed; ROB blocks 1 and 2.
  rows = [
    _row(1, o=7, g=151, u=10),
    _row(2, o=0b101, g=0b000_000_001, u=0b01_01),
    _row(3, o=0b010, g=0b000_011_000, u=0b11_11, a=1),
    _row(4, v=1, p=1, t=[1, 0], r=[0, 1], q=2, a=2),
  ]
  header, parsed = read_service(_write_jsonl(tmp_path / "partial.jsonl", [_header(), *rows, _trailer(4)]))
  first = handshake_counts(parsed[:1], header)
  assert first["push_lanes"] == [1, 0, 0]
  assert first["dispatch_stall_edges"] == first["rob_wait_edges"] == 1
  assert first["rs_wait_edges"] == first["return_blocked_edges"] == 0
  counts = handshake_counts(parsed, header)
  assert counts["dispatch_stall_edges"] == 3
  assert counts["rob_wait_edges"] == 2 and counts["rs_wait_edges"] == 1
  assert counts["unit_blocked"] == [1, 1] and counts["return_blocked_edges"] == 1
  assert counts["rs_pops"] == [1, 0] and counts["unit_issues"] == [0, 1]
  assert counts["unit_grants"] == counts["unit_transfers"] == [1, 1]


@pytest.mark.parametrize("edges", [(1, 1), (2, 1)])
def test_overlapping_or_reversed_spans_cannot_double_count(edges: tuple[int, int]) -> None:
  with pytest.raises(CaptureError, match="INCOMPLETE"):
    handshake_counts((_row(e, o=1, g=7) for e in edges), _header())


@pytest.mark.parametrize("missing", ["o", "g", "v", "p", "q", "u", "a"])
def test_clipped_window_cannot_default_missing_handshakes_to_zero(missing: str) -> None:
  row = _row(1)
  del row[missing]
  with pytest.raises(CaptureError, match="INCOMPLETE"):
    handshake_counts([row], _header())


@pytest.mark.parametrize(
  ("edge", "change"),
  [
    (2, {"g": 0b010_011_111}),  # one push vanished
    (4, {"a": 1}),  # blocked valid is not an accepted result
    (5, {"u": 0b11_01}),  # omit one transfer
    (6, {"u": 0b11_00}),  # same total, wrong unit
    (7, {"a": 0}),  # the last grant falls outside the attribution window
    (7, {"a": 2}),  # move it to the wrong result FIFO
    (7, {"a": 3}),  # double settlement
    (7, {"u": 0b00_01}),  # blocked result with no remaining issue
    (7, {"o": 1, "g": 7}),  # a late dispatch without corresponding work
  ],
)
def test_completed_run_requires_per_unit_closure(tmp_path: Path, edge: int, change: dict[str, int]) -> None:
  stream = _clean_stream()
  stream[edge].update(change)
  path = _write_jsonl(tmp_path / "broken.jsonl", stream)
  with pytest.raises(CaptureError, match="INCOMPLETE"):
    summarize(path)


def test_future_transfer_cannot_pay_an_earlier_grant(tmp_path: Path) -> None:
  stream = _clean_stream()
  # Keep all end counts correct; issue a grant before unit 0's first result handshake.
  stream[4]["a"] = 1
  stream[6]["a"] = 2
  with pytest.raises(CaptureError, match="INCOMPLETE"):
    summarize(_write_jsonl(tmp_path / "early.jsonl", stream))


@pytest.mark.parametrize("stage", ["push", "result"])
def test_balanced_totals_do_not_excuse_work_before_acceptance(tmp_path: Path, stage: str) -> None:
  stream = _clean_stream()
  if stage == "push":
    stream[2]["g"] = 0b010_011_111
    stream[3]["g"] = 0b001_011
    stream[4].update(o=3, g=0b111_111)
  else:
    stream[2]["u"] = 0b11_00
    stream[5]["u"] = 0b00_11
  with pytest.raises(CaptureError, match="INCOMPLETE"):
    summarize(_write_jsonl(tmp_path / "reordered.jsonl", stream))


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
  # Edge 2: RS lane 0 is popped but unit 1 accepts it. Edge 3: both lanes, one per unit.
  rows = [
    _row(1, o=0b111, g=0b111_111_111),
    _row(2, v=0b01, t=[0b0010, 0], r=[0b0001, 0b0010], p=0b01, q=0b10),
    _row(3, e=0, v=0b11, t=[0b0010, 0b0001], r=[0b0001, 0b0010], p=0b11, q=0b11),
    _row(4, u=0b11_00),
    _row(5, u=0b11_11, a=0b10),
    _row(6, a=0b11),
  ]
  path = _write_jsonl(tmp_path / "crossed.jsonl", [_header(), *rows, _trailer(len(rows))])
  header, parsed = read_service(path)
  rec = attribute(parsed, header)
  assert rec["issue"]["pops"] == [1, 2]
  assert rec["issue"]["issue_cycles"] == 2
  assert rec["issue"]["head_wait_cycles"] == 0
  assert rec["return"]["transfers"] == rec["return"]["grants"] == [1, 2]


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
  # A single row is structurally valid. Only the whole-run ledger can enforce grant causality.
  path = _write_jsonl(tmp_path / "grant.jsonl", [_header(), _row(1, a=0b11), _trailer(1)])
  _, rows = read_service(path)
  assert len(rows) == 1


@pytest.mark.parametrize(("o", "g"), [(0b01, 0b111_000), (0b10, 0b110_000), (0b10, 0b101_000)])
def test_dispatch_push_requires_same_lane_offer_and_both_gates(tmp_path: Path, o: int, g: int) -> None:
  path = _write_jsonl(tmp_path / "dispatch.jsonl", [_header(), _row(1, o=o, g=g), _trailer(1)])
  with pytest.raises(CaptureError, match="INCOMPLETE"):
    read_service(path)


@pytest.mark.parametrize(("dp", "rs"), [(0, 2), (3, 0), (17, 2), (3, 17)])
def test_rejects_geometry_outside_capture_abi(tmp_path: Path, dp: int, rs: int) -> None:
  path = _write_jsonl(tmp_path / "geometry.jsonl", [_header(dp, rs), _trailer(0)])
  with pytest.raises(CaptureError, match="INCOMPLETE"):
    read_service(path)


def test_full_width_matching_requires_distinct_compatible_units(tmp_path: Path) -> None:
  # All 16 lanes can issue, but only the first can use unit 15. A greedy assignment fails.
  mask = (1 << 16) - 1
  row = _row(1, v=mask, p=mask, q=mask, e=0, t=[2] + [1] * 15, r=[3] + [1] * 14 + [2])
  stream = [_header(16, 16), row, _trailer(1)]
  _, rows = read_service(_write_jsonl(tmp_path / "max.jsonl", stream))
  assert rows[0]["q"] == mask
  # Every lane still has a compatible unit, but only 15 units accept this type.
  row["t"][0] = 1
  with pytest.raises(CaptureError, match="no compatible assignment"):
    read_service(_write_jsonl(tmp_path / "short.jsonl", stream))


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


# The reader checks structure and per-edge routing. The completed-run tests above separately
# check cumulative dispatch, accepted results and grants; neither layer infers unit latency.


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
  mutants = _sweep_detectable_mutations(base)
  assert len(mutants) >= 30
  for name, records in mutants:
    path = _write_jsonl(tmp_path / f"{name}.jsonl", records)
    with pytest.raises(CaptureError, match="INCOMPLETE"):
      read_service(path)
