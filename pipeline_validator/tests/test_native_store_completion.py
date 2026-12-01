from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from pipeline_validator.cosim.abi import NativeRetirement
from pipeline_validator.cosim.native_store_completion import (
  DELIVERED,
  SOURCE,
  T02_FAILURE,
  check_store_completions,
  replay_store_completions,
)

DELAY = 32
STORE = 0x40552023  # sw t0, 0x400(a0)
LOAD = 0x00452283  # lw t0, 4(a0)


def _dispatch(c: int, k: int, edge: int, *, offered=False, invalid=False, other_pc=False) -> dict:
  lane = {
    "lane": 0,
    "valid": int(not invalid),
    "ready": int(not (offered or invalid)),
    "pc": 0x2010 + 12 * k if other_pc else 0x1010 + 12 * k,
    "inst": STORE,
    "op_seq": 4 + 3 * k,
  }
  idle = {"lane": 1, "valid": 0, "ready": 0, "pc": 0, "inst": 0, "op_seq": 0}
  return {
    "edge": edge,
    "event": "issue_edge",
    "issue_ctx": c,
    "lanes": [lane, dict(idle), dict(idle), dict(idle)],
  }


def _streams(
  early: bool = False,
  base: int = 700,
  *,
  lag: int = 1,
  skip: int = 1,
  dispatch: int | None = None,
  twice: bool = False,
  **lane: bool,
) -> tuple[list[dict], list[tuple[int, list[int]]]]:
  """Two Contexts executing the same eight stores 20 edges apart: probe rows and retirement rows.

  ``early`` models the owner-blind ROB: store ``k`` retires ``lag`` edges after the delivery of
  store ``k - skip`` of its own partition, together with the load that precedes it. ``dispatch``
  records each store's accepted dispatch lane that many edges before its LSU acceptance.
  """
  sources = {(c, k): base + 20 * k + 5 * c for c in (0, 1) for k in range(8)}
  delivered = {key: edge + DELAY for key, edge in sources.items()}
  rows: list[dict] = [{"schema": "cn_probe_issue/v1", "tile": 0, "lanes": 4}]
  for (c, k), edge in sources.items():
    for event, at in ((SOURCE, edge), (DELIVERED, delivered[c, k])):
      rows.append(
        {"edge": at, "event": event, "ctx_slot": c, "ctx_generation": 0, "op_seq": 4 + 3 * k, "subop_id": 0}
      )
    if dispatch is not None:
      rows.append(_dispatch(c, k, edge - dispatch, **lane))
      if twice:
        rows.append(_dispatch(c, k, edge - dispatch + 2, **lane))
  rows = [rows[0], *sorted(rows[1:], key=lambda row: row["edge"])]
  rows.append({"event": "end", "records": len(rows) + 1, "complete": True})
  retirements = []
  for c in (0, 1):
    for k in range(8):
      store_edge = delivered[c, k - skip] + lag if early and k >= skip else delivered[c, k] + 1
      retirements.append((store_edge, [c, 0, 4 + 3 * k, 0, 0x1010 + 12 * k, STORE, 127, 0, *([0] * 8)]))
      if k < 7:
        load_edge = store_edge if early else store_edge + 1
        retirements.append((load_edge, [c, 0, 5 + 3 * k, 0, 0x1014 + 12 * k, LOAD, 5, 7, *([0] * 8)]))
  retirements.sort(key=lambda r: (r[0], r[1][0]))
  return rows, retirements


def _lanes(retirements: list[tuple[int, list[int]]], *, tile: int = 0):
  return [(tile, NativeRetirement(0, edge, tuple(words))) for edge, words in retirements]


def _probe(path: Path, rows: list[dict]) -> Path:
  path.write_text("".join(json.dumps(row) + "\n" for row in rows))
  return path


def _sha(path: Path) -> str:
  return hashlib.sha256(path.read_bytes()).hexdigest()


def test_overlapping_same_pc_stores_retire_after_their_own_completion(tmp_path: Path) -> None:
  rows, retirements = _streams()
  witness = check_store_completions(_probe(tmp_path / "issue_raw.jsonl", rows), DELAY, _lanes(retirements))
  assert witness["store_count"] == 16 and witness["early_retirements"] == []
  assert witness["delay"] == DELAY and witness["issue_sha256"] == _sha(tmp_path / "issue_raw.jsonl")
  assert [hex(pair["pc"]) for pair in witness["same_pc_pairs"]] == [hex(0x1010 + 12 * k) for k in range(8)]
  assert all(
    [o["ctx_slot"] for o in pair["owners"]] == [0, 1]
    and [o["op_seq"] for o in pair["owners"]] == [4 + 3 * k] * 2
    for k, pair in enumerate(witness["same_pc_pairs"])
  )
  assert witness["overlap_pairs"] == 14 and witness["max_inflight"] == 2
  assert witness["partitions"] == {
    str(c): {"store_count": 8, "overlap_pairs": 7, "max_inflight": 2, "early_retirements": 0}
    for c in (0, 1)
  }
  assert witness == json.loads(json.dumps(witness))


def test_early_retirements_are_exactly_the_stores_preceding_their_own_delivery(tmp_path: Path) -> None:
  rows, retirements = _streams(early=True)
  witness = check_store_completions(_probe(tmp_path / "issue_raw.jsonl", rows), DELAY, _lanes(retirements))
  early = witness["early_retirements"]
  assert [(e["ctx_slot"], e["op_seq"]) for e in early] == [(c, 7 + 3 * k) for k in range(7) for c in (0, 1)]
  assert all(
    e["lead_edges"] == 19
    and e["source_edge"] + DELAY == e["delivered_edge"]
    and e["dispatch_edge"] is None
    and e["live_edge"] == e["source_edge"]
    and e["borrowed_edge"] == e["retire_edge"] - 1
    and e["same_partition_deliveries"][0]["op_seq"] == e["op_seq"] - 3
    and e["same_partition_deliveries"][0]["edge"] == e["retire_edge"] - 1
    and {d["ctx_generation"] for d in e["same_partition_deliveries"]} == {0}
    for e in early
  )
  assert witness["store_count"] == 16 and witness["min_retire_lead"] == -19
  assert witness["partitions"]["1"]["early_retirements"] == 7
  assert witness == json.loads(json.dumps(witness))


@pytest.mark.parametrize(
  "streams, attributed",
  [
    ({"lag": 0}, False),  # the only delivery while live sits on the retire edge itself
    ({"skip": 2}, False),  # no older delivery arrived once the store was sourced
    ({"skip": 2, "dispatch": 60}, True),  # the store was dispatched long before it was sourced
    ({"lag": 15}, True),  # the ROB latched the readiness: a later retirement is still explained
    ({"skip": 2, "dispatch": 60, "offered": True}, False),  # presented, not accepted
    ({"skip": 2, "dispatch": 60, "invalid": True}, False),  # invalid lane
    ({"skip": 2, "dispatch": 60, "other_pc": True}, False),  # another instruction at this op_seq
    ({"skip": 2, "dispatch": 60, "twice": True}, False),  # reused (Context, op_seq): ambiguous
  ],
)
def test_attribution_needs_an_older_delivery_strictly_before_retirement_while_live(
  tmp_path: Path, streams: dict, attributed: bool
) -> None:
  rows, retirements = _streams(early=True, **streams)
  witness = check_store_completions(_probe(tmp_path / "issue_raw.jsonl", rows), DELAY, _lanes(retirements))
  early = witness["early_retirements"]
  assert early and all(e["retire_edge"] < e["delivered_edge"] for e in early)
  if attributed:
    assert all(
      e["live_edge"] <= e["borrowed_edge"] < e["retire_edge"]
      and e["live_edge"] == (e["dispatch_edge"] if e["dispatch_edge"] is not None else e["source_edge"])
      for e in early
    )
  else:
    assert all(e["borrowed_edge"] is None for e in early)
  if streams.get("dispatch") == 60 and not any(streams.get(k) for k in ("offered", "invalid", "twice")):
    assert all(
      (e["dispatch_edge"] == e["source_edge"] - 60) is (e["borrowed_edge"] is not None) for e in early
    )


def test_younger_completion_does_not_explain_an_older_stores_early_retirement(tmp_path: Path) -> None:
  rows, retirements = _streams()
  # Slot 0 completes seq 7 before seq 4. Seq 4 then retires early while seq 7's completion
  # is visible. The other slot continues retiring normally and must not set the age cutoff.
  for row in rows[1:-1]:
    if row["ctx_slot"] == 0 and row["op_seq"] in (4, 7):
      row["op_seq"] = {4: 7, 7: 4}[row["op_seq"]]
  witness = check_store_completions(_probe(tmp_path / "issue_raw.jsonl", rows), DELAY, _lanes(retirements))
  (early,) = witness["early_retirements"]
  assert (early["ctx_slot"], early["op_seq"]) == (0, 4)
  assert early["same_partition_deliveries"] == [] and early["borrowed_edge"] is None


def test_dispatch_evidence_is_only_an_accepted_matching_lane(tmp_path: Path) -> None:
  rows, retirements = _streams(early=True, skip=2, dispatch=60)
  witness = check_store_completions(_probe(tmp_path / "issue_raw.jsonl", rows), DELAY, _lanes(retirements))
  assert {e["dispatch_edge"] for e in witness["early_retirements"]} == {
    640 + 20 * k + 5 * c for k in range(2, 8) for c in (0, 1)
  }
  # A store cannot be accepted by the LSU before it was dispatched.
  late = next(
    r
    for r in rows
    if r.get("event") == "issue_edge" and r["issue_ctx"] == 0 and r["lanes"][0]["op_seq"] == 10
  )
  late["edge"] += 65
  raw = _probe(tmp_path / "late.jsonl", [rows[0], *sorted(rows[1:-1], key=lambda r: r["edge"]), rows[-1]])
  with pytest.raises(ValueError, match="before its dispatch"):
    check_store_completions(raw, DELAY, _lanes(retirements))


@pytest.mark.parametrize("missing", ["shared_pc", "overlap"])
def test_serial_or_different_text_does_not_exercise_the_store_owner_key(
  tmp_path: Path, missing: str
) -> None:
  rows, retired = _streams()
  if missing == "shared_pc":
    for _, words in retired:
      words[4] += words[0] * 0x1000
  else:
    for row in rows[1:-1]:
      row["edge"] += row["op_seq"] * DELAY
    rows[1:-1] = sorted(rows[1:-1], key=lambda row: row["edge"])
    retired = [(edge + words[2] * DELAY, words) for edge, words in retired]
  with pytest.raises(ValueError, match=r"same store PCs|overlapped"):
    check_store_completions(_probe(tmp_path / "issue_raw.jsonl", rows), DELAY, _lanes(retired))


@pytest.mark.parametrize("delay", [0, -1, True, "32", 32.0, None])
def test_the_delay_must_be_a_positive_integer(tmp_path: Path, delay: object) -> None:
  rows, retirements = _streams()
  raw = _probe(tmp_path / "issue_raw.jsonl", rows)
  with pytest.raises(ValueError, match="T02: the store completion delay"):
    check_store_completions(raw, delay, _lanes(retirements))  # type: ignore[arg-type]


@pytest.mark.parametrize(
  "defect",
  [
    "delay_off_by_one",
    "lost_delivery",
    "delivery_without_source",
    "duplicate_source",
    "duplicate_delivery",
    "store_without_completion",
    "completion_never_retired",
    "completion_names_non_store",
    "retired_twice",
    "no_trailer",
    "after_trailer",
    "trailer_count",
    "trailer_incomplete",
    "bad_header",
    "other_tile_header",
    "edge_order",
    "zero_edge",
    "extra_field",
    "missing_field",
    "bool_value",
    "string_value",
    "no_stores",
    "other_tile_retirement",
    "issue_lanes_not_a_list",
    "issue_ctx_string",
    "issue_lane_without_valid",
    "issue_lane_boolean_ready",
    "issue_lane_op_seq_missing",
  ],
)
def test_incomplete_or_inconsistent_evidence_is_rejected(tmp_path: Path, defect: str) -> None:
  rows, retirements = _streams(dispatch=60)
  events = [r for r in rows if r.get("event") in (SOURCE, DELIVERED)]
  first, second = events[0], events[1]
  issue = next(r for r in rows if r.get("event") == "issue_edge")
  if defect == "delay_off_by_one":
    second["edge"] += 1
  elif defect == "lost_delivery":
    rows.remove(second)
  elif defect == "delivery_without_source":
    rows.remove(first)
  elif defect == "duplicate_source":
    rows.insert(rows.index(first) + 1, dict(first))
  elif defect == "duplicate_delivery":
    rows.insert(rows.index(second) + 1, dict(second))
  elif defect == "store_without_completion":
    rows.remove(first)
    rows.remove(second)
  elif defect == "completion_never_retired":
    retirements = [r for r in retirements if r[1][2] != 4 or r[1][0] != 0]
  elif defect == "completion_names_non_store":
    store = next(r for r in retirements if r[1][2] == 4 and r[1][0] == 0)
    store[1][5] = LOAD
  elif defect == "retired_twice":
    dup = next(r for r in retirements if r[1][2] == 4 and r[1][0] == 0)
    retirements.append((dup[0], list(dup[1])))
  elif defect == "no_trailer":
    rows.pop()
  elif defect == "after_trailer":
    rows.append({"edge": 2000, "event": "retire_edge", "ctx": 0, "retire_lanes": 0})
  elif defect == "trailer_count":
    rows[-1]["records"] -= 1
  elif defect == "trailer_incomplete":
    rows[-1]["complete"] = False
  elif defect == "bad_header":
    rows[0]["schema"] = "cn_probe_issue/v2"
  elif defect == "other_tile_header":
    rows[0]["tile"] = 1
  elif defect == "edge_order":
    first["edge"] = 1000
  elif defect == "zero_edge":
    rows[1]["edge"] = 0
  elif defect == "extra_field":
    first["pc"] = 0x1010
  elif defect == "missing_field":
    del first["subop_id"]
  elif defect == "bool_value":
    first["op_seq"] = True
  elif defect == "string_value":
    first["ctx_generation"] = "0"
  elif defect == "no_stores":
    rows, retirements = [rows[0], {"event": "end", "records": 2, "complete": True}], []
  elif defect == "issue_lanes_not_a_list":
    issue["lanes"] = {}
  elif defect == "issue_ctx_string":
    issue["issue_ctx"] = "0"
  elif defect == "issue_lane_without_valid":
    del issue["lanes"][0]["valid"]
  elif defect == "issue_lane_boolean_ready":
    issue["lanes"][0]["ready"] = True
  elif defect == "issue_lane_op_seq_missing":
    del issue["lanes"][0]["op_seq"]
  raw = _probe(tmp_path / "issue_raw.jsonl", rows)
  with pytest.raises(ValueError, match=r"^T02: "):
    check_store_completions(
      raw, DELAY, _lanes(retirements, tile=1 if defect == "other_tile_retirement" else 0)
    )


def _sealed(root: Path, early: bool = False, base: int = 700) -> tuple[Path, dict, dict]:
  directory = root / "case"
  (directory / "rtl").mkdir(parents=True)
  rows, retirements = _streams(early, base)
  raw = _probe(directory / "rtl/issue_raw.jsonl", rows)
  lane_rows = [{"tile": 0, "lane": 0, "edge_ordinal": edge, "words": words} for edge, words in retirements]
  (directory / "retirements.jsonl").write_text("".join(json.dumps(r) + "\n" for r in lane_rows))
  witness = check_store_completions(raw, DELAY, _lanes(retirements))
  report = json.loads(
    json.dumps(
      {
        "retire_records": {"count": len(lane_rows), "sha256": _sha(directory / "retirements.jsonl")},
        "store_completion": witness,
        "issue_raw_sha256": _sha(raw),
        "failures": [T02_FAILURE] if early else [],
      }
    )
  )
  return directory, report, witness


def test_replay_recomputes_the_sealed_witness_from_the_pinned_bytes(tmp_path: Path) -> None:
  for early in (False, True):
    directory, report, witness = _sealed(tmp_path / str(early), early)
    assert replay_store_completions(directory, DELAY, report) == witness


@pytest.mark.parametrize(
  "swap",
  [
    "raw",
    "retirements",
    "witness",
    "witness_early_list",
    "missing_witness",
    "missing_pin",
    "count",
    "records",
    "delay",
  ],
)
def test_replay_rejects_swapped_or_edited_evidence(tmp_path: Path, swap: str) -> None:
  directory, report, _ = _sealed(tmp_path / "positive")
  other, other_report, _ = _sealed(tmp_path / "negative", early=True, base=800)
  reason = "recomputed store-completion witness differs"
  if swap == "raw":
    (directory / "rtl/issue_raw.jsonl").write_bytes((other / "rtl/issue_raw.jsonl").read_bytes())
    reason = "issue stream does not match"
  elif swap == "retirements":
    (directory / "retirements.jsonl").write_bytes((other / "retirements.jsonl").read_bytes())
    reason = "retirement stream does not match"
  elif swap == "witness":
    report["store_completion"] = other_report["store_completion"]
  elif swap == "witness_early_list":
    report["store_completion"]["early_retirements"] = other_report["store_completion"]["early_retirements"]
  elif swap == "missing_witness":
    report["store_completion"] = None
    reason = "no sealed store-completion witness"
  elif swap == "missing_pin":
    del report["issue_raw_sha256"]
    reason = "no sealed store-completion witness"
  elif swap == "count":
    report["retire_records"]["count"] += 1
    reason = "retirement stream does not match"
  elif swap == "records":
    report["retire_records"] = None
    reason = "no retirement stream receipt"
  elif swap == "delay":
    reason = "32 edges after acceptance, not 16"
  with pytest.raises(ValueError, match="T02:"):
    replay_store_completions(directory, 16 if swap == "delay" else DELAY, report)
  with pytest.raises(ValueError, match=reason):
    replay_store_completions(directory, 16 if swap == "delay" else DELAY, report)
