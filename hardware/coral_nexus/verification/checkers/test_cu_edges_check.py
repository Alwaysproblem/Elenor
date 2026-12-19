"""Independent serialized windows for the T012-A reader; none are DUT measurements."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from hardware.coral_nexus.verification.checkers.cu_edges_check import (
  CaptureError,
  pipeline_intersections,
  read_framed_rows,
  read_r5_entry,
  read_v4_entry,
)

RUN = "cold-n1"
IDENTITY = hashlib.sha256(b"independent-run-manifest").hexdigest()


def _row(edge: int, instance: int = 0) -> dict[str, Any]:
  return {
    "run": RUN,
    "edge": edge,
    "tile": 0,
    "instance": instance,
    "owner": {"task_key": 37, "tile_id": 0, "ctx_slot": 0, "ctx_generation": 2},
    "phase_generation": 3,
    "transport": [],
  }


def _dump(record: object) -> bytes:
  return json.dumps(record, separators=(",", ":")).encode()


def _window(path: Path, rows: list[dict], **changes: int) -> dict[str, Any]:
  payload = [_dump(row) for row in rows]
  req = {
    "run": RUN,
    "max_edges": max(row["edge"] for row in rows) + 1,
    "max_edge_records": len(rows),
    "max_row_bytes": max(map(len, payload)),
    "max_total_bytes": sum(map(len, payload)),
    **changes,
  }
  # Independently encode the published T002 negotiation digest, not the reader's header.
  header = {
    "schema": "cn_cu_edges/v1",
    "capture_request_digest": hashlib.sha256(json.dumps(req, sort_keys=True).encode()).hexdigest(),
    "run_identity_digest": IDENTITY,
  }
  path.write_bytes(
    b"\n".join([_dump(header), *payload, _dump({"complete": True, "records": len(rows)}), b""])
  )
  return req


def _read(path: Path, request: dict, first: int = 10, last: int = 11, instances: int = 1) -> list[dict]:
  return read_framed_rows(
    path,
    request=request,
    run=RUN,
    identity_digest=IDENTITY,
    first_edge=first,
    last_edge=last,
    instances=instances,
  )


def test_nonzero_window_exact_limits_and_idle_edge(tmp_path: Path) -> None:
  path = tmp_path / "edges.jsonl"
  rows = [_row(10), _row(11)]
  rows[0]["transport"] = [{"stage": "local_read", "move_key": 7, "credit_delta": 0}]
  assert _read(path, _window(path, rows)) == rows


def test_instance_order_is_not_time_or_identity(tmp_path: Path) -> None:
  path = tmp_path / "edges.jsonl"
  rows = [_row(10, 1), _row(10, 0), _row(11, 0), _row(11, 1)]
  assert _read(path, _window(path, rows), instances=2) == rows
  rows[-1]["instance"] = 0
  req = _window(path, rows)
  with pytest.raises(CaptureError, match="INCOMPLETE: unexpected or repeated instance"):
    _read(path, req, instances=2)


@pytest.mark.parametrize("change", ["omit", "fold", "short_budget", "wrong_count"])
def test_quad_window_requires_all_four_rows_even_on_idle_edges(tmp_path: Path, change: str) -> None:
  path = tmp_path / "edges.jsonl"
  rows = [_row(edge, i) for edge in (10, 11) for i in (3, 0, 2, 1)]
  assert _read(path, _window(path, rows), instances=4) == rows
  if change == "omit":
    del rows[4]
  elif change == "fold":
    rows[4]["instance"] &= 1
  bounds = {"max_edge_records": 7} if change == "short_budget" else {}
  with pytest.raises(CaptureError, match="INCOMPLETE"):
    _read(path, _window(path, rows, **bounds), instances=3 if change == "wrong_count" else 4)


@pytest.mark.parametrize("edges", [[9, 10], [11, 12], [10, 12], [11, 10], [10, 10], [10]])
def test_missing_boundary_gap_reordering_or_short_self_consistent_tail(
  tmp_path: Path, edges: list[int]
) -> None:
  path = tmp_path / "edges.jsonl"
  req = _window(
    path, [_row(edge) for edge in edges], max_edges=14, max_edge_records=4, max_total_bytes=1000
  )
  with pytest.raises(CaptureError, match="INCOMPLETE"):
    _read(path, req)


@pytest.mark.parametrize("field", ["max_edges", "max_edge_records", "max_row_bytes", "max_total_bytes"])
def test_one_beyond_each_negotiated_bound(tmp_path: Path, field: str) -> None:
  path = tmp_path / "edges.jsonl"
  rows = [_row(10), _row(11)]
  req = _window(path, rows)
  req = _window(path, rows, **{field: req[field] - 1})
  with pytest.raises(CaptureError, match="INCOMPLETE"):
    _read(path, req)


def test_largest_edge_and_first_overflow(tmp_path: Path) -> None:
  path = tmp_path / "edges.jsonl"
  last = (1 << 32) - 1
  for edge in (last, last + 1):
    rows = [_row(edge)]
    req = _window(path, rows)
    if edge == last:
      assert _read(path, req, edge, edge) == rows
    else:
      with pytest.raises(CaptureError, match="INCOMPLETE: independent window"):
        _read(path, req, edge, edge)


@pytest.mark.parametrize(
  ("part", "before", "after", "verdict"),
  [
    (0, IDENTITY.encode(), b"a" * 64, "input_error"),
    (0, b'"capture_request_digest":"', b'"capture_request_digest":"b', "input_error"),
    (0, b"cn_cu_edges/v1", b"cn_probe_issue/v1", "input_error"),
    (1, b'"run":"cold-n1"', b'"run":"warm-n1"', "FAIL"),
    (1, b'"tile":0', b'"tile":false', "INCOMPLETE"),
    (1, b'"edge":10', b'"edge":10,"edge":10', "INCOMPLETE"),
    (1, b'"ctx_slot":0', b'"ctx_slot":0,"ctx_slot":1', "INCOMPLETE"),
    (1, b'"instance":0', b'"instance":true', "INCOMPLETE"),
    (1, b'"owner":', b'"lost_owner":', "INCOMPLETE"),
    (1, b"cold-n1", b"\xff", "INCOMPLETE"),
    (2, b'"edge":11', b'"edge":NaN', "INCOMPLETE"),
    (3, b'"records":2', b'"records":1', "INCOMPLETE"),
    (3, b'"complete":true', b'"complete":false,"overflow":true', "INCOMPLETE"),
    (3, b'"complete":true', b'"complete":1', "INCOMPLETE"),
  ],
)
def test_malformed_or_mismatched_record(
  tmp_path: Path, part: int, before: bytes, after: bytes, verdict: str
) -> None:
  path = tmp_path / "edges.jsonl"
  req = _window(path, [_row(10), _row(11)], max_row_bytes=1000, max_total_bytes=2000)
  lines = path.read_bytes().splitlines(keepends=True)
  assert before in lines[part]
  lines[part] = lines[part].replace(before, after)
  path.write_bytes(b"".join(lines))
  with pytest.raises(CaptureError) as caught:
    _read(path, req)
  assert caught.value.verdict == verdict


@pytest.mark.parametrize("corruption", ["absent", "no_trailer", "no_lf", "crlf", "after_trailer"])
def test_never_return_a_diagnostic_prefix(tmp_path: Path, corruption: str) -> None:
  path = tmp_path / "edges.jsonl"
  req = _window(path, [_row(10), _row(11)])
  data = path.read_bytes()
  if corruption == "absent":
    path.unlink()
  else:
    path.write_bytes(
      {
        "no_trailer": data[: data.rfind(b"{")],
        "no_lf": data[:-1],
        "crlf": data.replace(b"\n", b"\r\n"),
        "after_trailer": data + b"{}\n",
      }[corruption]
    )
  with pytest.raises(CaptureError, match="INCOMPLETE"):
    _read(path, req)


def _sample(edge: int, kinds: str, **changes: Any) -> dict:
  owner = {
    "task_key": {
      "launch_generation": 11,
      "root_launch_generation": 6,
      "dispatch_ordinal": 7,
      "task_id": 2,
      "context_handle": 5,
    },
    "tile_id": 0,
    "ctx_slot": 1,
    "ctx_generation": 2,
  }
  return _row(edge) | {
    "owner": owner,
    "L": [{"operand_group": 0, "block": 2, "valid_bytes": 32}] if "L" in kinds else [],
    "M": [{"logical_chain": 1, "am_bank": 1, "k_step": 3, "valid_lanes": 8, "work_id": edge}]
    if "M" in kinds
    else [],
    "D": [{"logical_chain": 0, "am_bank": 0, "row_beat": 2}] if "D" in kinds else [],
    **changes,
  }


def _intersect(*rows: dict) -> list[dict]:
  return pipeline_intersections(list(rows), block=2, compute=(1, 1), drain=(0, 0))


def test_one_real_common_edge_with_raw_witnesses() -> None:
  row = _sample(10, "LMD")
  (report,) = _intersect(row, _sample(11, "MD"))
  assert report["common_edges"] == [10]
  assert report["witness"] == {k: row[k][0] for k in "LMD"}
  assert (report["|L∩M|"], report["|M∩D|"], report["|L∩M∩D|"]) == (1, 2, 1)


@pytest.mark.parametrize(
  "mismatch", ["adjacent", "instance", "phase_generation", "owner", "run", "bank", "block"]
)
def test_no_cross_group_or_pairwise_pipeline(mismatch: str) -> None:
  first, second = _sample(10, "LM"), _sample(10, "D")
  if mismatch == "adjacent":
    second = _sample(11, "MD")
  elif mismatch == "owner":
    second["owner"]["task_key"]["dispatch_ordinal"] += 1
  elif mismatch == "bank":
    second["D"][0]["am_bank"] = 1
  elif mismatch == "block":
    first["L"][0]["block"] = 0
  elif mismatch == "run":
    second["run"] = "another"
  else:
    second[mismatch] += 1
  with pytest.raises(CaptureError, match="FAIL"):
    _intersect(first, second)


def test_lane_overflow_is_not_a_wrapped_small_count() -> None:
  at_max = _sample(10, "LMD")
  at_max["M"][0]["valid_lanes"] = (1 << 32) - 1
  assert _intersect(at_max)[0]["common_edges"] == [10]
  extra = _sample(11, "M")
  extra["M"][0]["valid_lanes"] = 1
  with pytest.raises(CaptureError, match="INCOMPLETE: OVERFLOW: m_valid_lanes"):
    _intersect(at_max, extra)


def test_mac_echo_unsupported_source_and_unknown_owner() -> None:
  with pytest.raises(CaptureError, match="duplicate MAC work"):
    _intersect(_sample(10, "LMD"), _sample(11, "M", M=_sample(10, "M")["M"]))
  with pytest.raises(CaptureError, match="INCOMPLETE: missing Task owner"):
    _intersect(_sample(10, "LMD", owner=None))
  with pytest.raises(CaptureError, match="INCOMPLETE"):
    _intersect(_row(10) | {"compute": [{"stage": "retirement"}]})


def test_entry_diagnostic_does_not_extend_issue_v1_or_accept_a_prefix(tmp_path: Path) -> None:
  header = {"schema": "cn_probe_r5_entry/v1", "table_version": 3, "tile": 0, "contexts": 2, "instances": 3}
  fields = (
    "start pending live legacy accepted placed ready active complete slot cam setup identity owner sp size "
    "desc perturb helper_pc word mfe_fire mover_valid submit word_fire word_slot word_index word_count"
  )
  sample = {"event": "r5_eligibility", "edge": 1, **dict.fromkeys(fields.split(), 0)}
  last = {**sample, "edge": 2, "word_index": 1024, "word_count": 1025, "word_fire": 1}
  store = {
    "edge": 2,
    "event": "rvv_frame_store",
    "ctx_slot": 0,
    "ctx_generation": 2,
    "op_seq": 42,
    "subop_id": 4,
    "pc": 24,
    "addr": 128,
    "enables": 1023,
    "bank": 4,
  }
  peer = {**store, "ctx_slot": 1}
  end = {"event": "end", "records": 6, "complete": True}
  path = tmp_path / "r5_entry.jsonl"

  def decode(*rows: dict):
    path.write_bytes(b"".join(_dump(r) + b"\n" for r in rows))
    return read_r5_entry(path, instances=3, last_edge=2)

  assert decode(header, sample, last, store, peer, end) == ([sample, last], [store, peer])
  for bad in (
    ({**header, "schema": "cn_probe_issue/v1"}, sample, last, store, peer, end),
    (header, sample, {**end, "records": 3}),
    (header, sample, sample, store, peer, end),
    (header, sample, last, store, store, end),
    (header, sample, last, store, peer),
    (header, sample, last, store, peer, {**end, "complete": 1}),
    (header, sample, last, store, peer, {**end, "records": 5}),
    (header, sample, last, store, peer, end, end),
  ):
    with pytest.raises(CaptureError, match="INCOMPLETE"):
      decode(*bad)


def test_v4_entry_diagnostic_validates_schema_and_gate_fields(tmp_path: Path) -> None:
  header = {"schema": "cn_probe_v4_entry/v1", "table_version": 4, "tile": 0, "contexts": 2, "instances": 4}
  fields = (
    "start pending live legacy accepted placed ready active complete struct_ok unwired supported "
    "slot cam setup identity owner sp size desc perturb helper_pc word mfe_fire mover_valid submit "
    "word_fire word_slot word_index word_count"
  )
  sample = {"event": "v4_eligibility", "edge": 1, **dict.fromkeys(fields.split(), 0)}
  last = {
    **sample,
    "edge": 2,
    "struct_ok": 3,
    "unwired": 0,
    "supported": 3,
    "word_index": 1500,
    "word_count": 1501,
    "word_fire": 1,
  }
  store = {
    "edge": 2,
    "event": "rvv_frame_store",
    "ctx_slot": 0,
    "ctx_generation": 2,
    "op_seq": 42,
    "subop_id": 4,
    "pc": 24,
    "addr": 128,
    "enables": 1023,
    "bank": 4,
  }
  peer = {**store, "ctx_slot": 1}
  end = {"event": "end", "records": 6, "complete": True}
  path = tmp_path / "v4_entry.jsonl"

  def decode(*rows: dict):
    path.write_bytes(b"".join(_dump(r) + b"\n" for r in rows))
    return read_v4_entry(path, instances=4, last_edge=2)

  assert decode(header, sample, last, store, peer, end) == ([sample, last], [store, peer])
  missing_struct = {k: v for k, v in sample.items() if k != "struct_ok"}
  for bad in (
    ({**header, "schema": "cn_probe_r5_entry/v1"}, sample, last, store, peer, end),
    ({**header, "table_version": 3}, sample, last, store, peer, end),
    (header, missing_struct, last, store, peer, end),
    (header, {**sample, "event": "r5_eligibility"}, last, store, peer, end),
    (header, sample, {**end, "records": 3}),
    (header, sample, last, store, peer),
    (header, sample, last, store, peer, {**end, "records": 5}),
  ):
    with pytest.raises(CaptureError, match="INCOMPLETE"):
      decode(*bad)
