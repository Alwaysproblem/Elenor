"""Hand-authored N1 traces; no fixture relies on the producer's counters or timing."""

from __future__ import annotations

import pytest

from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError
from hardware.coral_nexus.verification.checkers.cu_n1_check import check_n1


def _transfer() -> tuple[list[dict], list[dict]]:
  owner = {
    "tile_id": 0,
    "ctx_slot": 1,
    "ctx_generation": 3,
    "task_key": {
      "launch_generation": 7,
      "root_launch_generation": 6,
      "dispatch_ordinal": 4,
      "task_id": 9,
      "context_handle": 2,
    },
  }
  view = {
    "binding_id": 8,
    "binding_generation": 6,
    "dir_in": 1,
    "readable": 1,
    "writable": 0,
    "frame_offset": 0,
    "binding_offset": 0,
    "bytes": 256,
  }
  admissions = [{"owner": owner, "bindings": [view], "frame_generation": 4}]
  vector = {
    "ctx_slot": 1,
    "ctx_generation": 3,
    "op_seq": 12,
    "subop": 0,
    "address": 1024,
    "length": 32,
    "write": 0,
  }
  rows: list[dict] = [
    {
      "run": "cold",
      "edge": edge,
      "tile": 0,
      "instance": 0,
      "owner": None,
      "phase_generation": None,
      "entries": [],
      "compute": [],
      "transport": [],
      "vector": None,
      "terminal": [],
      "helper": None,
      "phase_signal": None,
    }
    for edge in range(15)
  ]
  rows[0]["entries"] = [{"owner": owner, "frame_generation": 4, "frame_base": 1024}]
  header = {"binding": 8, "binding_generation": 6, "inbound": 1, "frame_generation": 4, "move_key": 53}
  token = {"owner": owner, "logical_slot": 12, "incarnation": 9}
  extent = {"length": 64, "frame_offset": 0, "l2_offset": 32}
  rows[1]["transport"] = [
    header | token | extent | {"stage": "submit", "action": 5, "op_seq": 10, "credit_delta": 1}
  ]
  for n, kind in enumerate(
    ("remote_req", "remote_rsp", "local_req", "frame_write", "frame_write", "local_rsp", "remote_ack"), 2
  ):
    leg = header | {
      "stage": kind,
      "segment": 71,
      "ctx_slot": 1,
      "ctx_generation": 3,
      "credit_delta": 0,
      "status": 0,
    }
    rows[n]["transport"] = [leg | extent if kind.endswith("_req") else leg]
  rows[9]["transport"] = [{"move_key": 53, "stage": "move_terminal", "status": 0, "credit_delta": -1}]
  rows[10]["terminal"] = [token | {"token_kind": "w6_store", "terminal_state": "done"}]
  rows[11]["vector"] = vector | {"stage": "request"}
  rows[12]["vector"] = vector | {"stage": "response", "matched": 1, "status": 0}
  for index in (0, 1):
    rows[13 + index]["phase_signal"] = {"owner": owner, "index": index}
  return rows, admissions


def test_descriptor_and_segment_have_distinct_keys_and_release_points() -> None:
  rows, tasks = _transfer()
  facts = check_n1(rows, tasks, work={1: 0}, outcome="done")
  (move,) = facts["actions"]
  (piece,) = move["legs"]
  assert (move["move_key"], piece["segment"]) == (53, 71)
  assert piece["beats"] == [5, 6]
  assert [piece["local_rsp"], piece["remote_ack"], move["terminal"], move["published"]] == [7, 8, 9, 10]
  assert (facts["vectors"][0]["accepted"], facts["vectors"][0]["closed"]) == (11, 12)


def test_phase_reuse_waits_for_storage_and_engine_settlement() -> None:
  rows, tasks = _transfer()
  owner = tasks[0]["owner"]

  def control(stage, tag):
    return {
      "stage": stage,
      "owner": owner,
      "credit_delta": 0,
      "frame_generation": 4,
      "logical_slot": tag,
      "action": tag,
      "incarnation": 1,
      "move_key": tag,
      "op_seq": tag,
      "grant_generation": 7,
    }

  def store(tag):
    return {
      "owner": owner,
      "token_kind": "w6_store",
      "terminal_state": "done",
      "logical_slot": tag,
      "incarnation": 1,
    }

  rows[2]["transport"].append(control("phase_open", 1))
  rows[3]["terminal"] = [store(1)]
  rows[4]["transport"].append(control("chain_open", 2) | {"instance_mask": 1})
  for row in rows[5:9]:
    row.update(owner=owner, phase_generation=7)
  rows[6]["terminal"] = [store(2)]
  release = {
    "stage": "phase_release",
    "move_key": 2,
    "credit_delta": 0,
    "grant_generation": 7,
    "settled": 1,
  }
  rows[8]["transport"].append(release)
  facts = check_n1(rows, tasks, work={1: 0}, outcome="done")
  chain = facts["actions"][-1]
  assert (chain["published"], chain["released"]) == (6, 8)
  for field in ("grant_generation", "settled"):
    rows[8]["transport"][-1] = release | {field: 0}
    with pytest.raises(CaptureError, match="phase release"):
      check_n1(rows, tasks, work={1: 0}, outcome="done")
  rows[5]["transport"].append(release)
  with pytest.raises(CaptureError, match="before matching W6"):
    check_n1(rows, tasks, work={1: 0}, outcome="done")


@pytest.mark.parametrize("write", [0, 1])
def test_backpressure_preserves_original_owner_and_span(write: int) -> None:
  rows, tasks = _transfer()
  for i in (11, 12):
    rows[i]["vector"]["write"] = write
  hold = rows[11]["vector"] | {"stage": "held"}
  at = 11 if write else 12
  rows.insert(at, rows[1] | {"transport": [], "vector": hold})
  for edge, row in enumerate(rows):
    row["edge"] = edge
  facts = check_n1(rows, tasks, work={1: 0}, outcome="done")
  assert facts["holds"] == [hold | {"edge": at}]
  hold["op_seq"] += 1
  with pytest.raises(CaptureError, match=r"matching live request|different store"):
    check_n1(rows, tasks, work={1: 0}, outcome="done")


@pytest.mark.parametrize(
  "edge,field",
  [
    (1, "ctx_generation"),
    (2, "segment"),
    (3, "binding_generation"),
    (4, "frame_offset"),
    (6, "frame_generation"),
    (8, "move_key"),
    (9, "credit_delta"),
    (10, "incarnation"),
    (12, "subop"),
  ],
)
def test_foreign_credit_or_owner_does_not_close_our_transfer(edge: int, field: str) -> None:
  rows, tasks = _transfer()
  row = rows[edge]
  item = row["vector"] or (row["transport"] or row["terminal"])[0]
  if edge == 1:
    item["owner"] = item["owner"] | {field: 4}
  else:
    item[field] += 1
  with pytest.raises(CaptureError):
    check_n1(rows, tasks, work={1: 0}, outcome="done")


@pytest.mark.parametrize("edge", [3, 6, 7, 8, 9, 10, 12])
def test_removing_a_single_accepted_beat_cannot_pass(edge: int) -> None:
  rows, tasks = _transfer()
  rows[edge].update(transport=[], terminal=[], vector=None)
  with pytest.raises(CaptureError):
    check_n1(rows, tasks, work={1: 0}, outcome="done")


def test_w6_cannot_precede_terminal_even_with_correct_final_bytes() -> None:
  rows, tasks = _transfer()
  rows[8]["terminal"], rows[10]["terminal"] = rows[10]["terminal"], []
  with pytest.raises(CaptureError, match="W6 publication before move terminal"):
    check_n1(rows, tasks, work={1: 0}, outcome="done")
