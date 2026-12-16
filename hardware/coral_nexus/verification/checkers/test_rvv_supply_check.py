"""T037 directed physical witnesses: holds, split rows, independent scalar owners and stale returns."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError
from hardware.coral_nexus.verification.checkers.rvv_supply_check import SupplyLedger, iter_supply

Row = dict[str, Any]
_RUN = "0123456789abcdef" * 2
_OWNER = {"ctx": 1, "gen": 5, "seq": 43, "sub": 3}
_VEC = dict(_OWNER, pc=0x204, addr=0x10220, write=0, mask=15)
_TXN = (5 << 48) | (43 << 16) | (1 << 8)
_BANK = dict(
  _OWNER,
  base=0x10000,
  spm=64,
  stripe=32,
  eligible=0,
  selected=0,
  accepted=0,
  ready=0,
  held=0,
  txn=0,
  epoch=0,
  parts=[],
  conflicts=0,
  data_fire=0,
  done=0,
  finish=0,
)


def _row(edge: int, **events: Any) -> Row:
  row = {
    "edge": edge,
    "lsu_valid": 0,
    "lsu_ready": 0,
    "dp": [],
    "bus": None,
    "bank": [],
    "scalar": [],
    "response": [],
    "outstanding": 0,
  }
  row.update(events)
  return row


def _vector(*, store: bool = False, split: bool = False, epoch: int = 8) -> list[Row]:
  # One 32-byte stripe after a full round of 16: bank 1, bank byte 64+32.
  cmd = dict(_VEC, write=int(store), mask=0x155 if split else 15)
  rows: list[Row] = []

  def emit(
    state: int = 2, *, launch: Row | None = None, bank: Row | None = None, reply: Row | None = None
  ) -> None:
    bus = dict(cmd, state=state, ready=int(state == 3), launch=launch, reply=reply)
    rows.append(
      _row(len(rows) + 1, bus=bus, outstanding=2 if state in (1, 2) else 0, bank=[bank] if bank else [])
    )

  emit(0)
  emit(1, launch=dict(cmd, ready=0))
  emit(1, launch=dict(cmd, ready=1))
  emit()  # not eligible, not a reservation conflict
  emit(bank=dict(_BANK, eligible=1, ready=1))  # another requester can own this port
  pieces = [[[1, 96, 4]]] if not split else [[[1, 96 + 2 * i, 1] for i in range(4)], [[1, 104, 1]]]
  for index, parts in enumerate(pieces):
    identity = dict(_BANK, txn=_TXN + index, epoch=epoch + index)
    selected = dict(identity, eligible=1, selected=1, parts=parts)
    if not index:
      emit(bank=dict(selected, conflicts=2))
      emit(bank=dict(selected))
    emit(bank=dict(selected, ready=1, accepted=1))
    holder = dict(identity, held=1)
    if not store:
      emit(bank=holder)
    for _ in parts:
      emit(bank=dict(holder, data_fire=1))
    emit(bank=dict(holder, done=1))
    emit(bank=dict(holder, done=1))
    emit(bank=dict(holder, finish=1))
  emit()  # empty cursor publishes a registered response
  reply = dict(_OWNER, mask=0 if store else 0xFFFFFFFF, status=0, error=0, data=[0 if store else 7] * 8)
  if not store:
    emit(reply=dict(reply, ready=0, injected=1))
    emit(reply=dict(reply, ready=0, injected=1))
    emit(reply=dict(reply, ready=0, injected=0))
  emit(reply=dict(reply, ready=1, injected=0))
  emit(3)
  return rows


def _stream(tmp_path: Path, rows: list[Row], *, trial: str = "R", **trailer: Any) -> Path:
  path = tmp_path / "supply.jsonl"
  header: Row = {
    "schema": "cn_probe_rvv_supply/v1",
    "run": _RUN,
    "tile": 0,
    "contexts": 2,
    "banks": 16,
    "dp_lanes": 3,
  }
  if trial in ("G", "HG"):
    header.update(schema="cn_probe_rvv_supply/v2", trial=trial)
  elif trial in ("J", "JG"):
    header.update(schema="cn_probe_rvv_supply/v3", trial=trial)
  end = {"event": "end", "records": len(rows), "complete": True, "first_edge": 1, "last_edge": len(rows)}
  end.update(trailer)
  with path.open("w", encoding="utf-8") as stream:
    for record in [header, *rows, end]:
      stream.write(json.dumps(record) + "\n")
  return path


def _ledger(rows: list[Row], *, trial: str = "R") -> Row:
  ledger = SupplyLedger({0: 2, 1: 5}, trial=trial)
  for row in rows:
    ledger.step(row)
  return ledger.finish()


def test_held_physical_row_is_one_transfer_with_distinct_wait_causes(tmp_path: Path) -> None:
  rows = _vector()
  path = _stream(tmp_path, rows)
  facts = _ledger(list(iter_supply(path, run=_RUN, last_edge=len(rows))))
  (beat,) = facts["vectors"]
  assert (beat["offer_edge"], beat["launch_edge"], beat["reply_edge"], beat["ready_edge"]) == (1, 3, 18, 19)
  assert beat["hold_edges"] == [15, 16]
  assert beat["bank_edges"] == [8]
  assert beat["handoff_intervals"] == {
    "offer_to_launch": [1, 3],
    "launch_to_first_bank": [3, 8],
    "release_to_reply_offer": [13, 15],
    "reply_to_core_ready": [18, 19],
  }
  assert beat["banks"] == [1]
  assert beat["bank_conflict_edges"] == [6]
  assert beat["compounds"][0]["done_edge"] == 11
  summary = facts["summary"]
  assert summary["outstanding_edges"] == 17
  assert summary["peak_outstanding"] == 1
  assert summary["blocked_edges"] == {
    "launch_not_ready": 1,
    "bank_not_eligible": 1,
    "bank_not_selected": 1,
    "bank_other_gate": 1,
    "reply_not_ready": 1,
  }


def test_consecutive_rows_of_one_parent_keep_each_compound_and_epoch() -> None:
  rows = _vector(split=True)
  for row in _vector(epoch=10):
    row["edge"] = len(rows) + 1
    rows.append(row)
  first, second = _ledger(rows)["vectors"]
  assert [c["data_edges"] for c in first["compounds"]] == [[10, 11, 12, 13], [19]]
  assert second["offer_edge"] == first["ready_edge"] + 1
  assert second["bank_edges"] == [first["ready_edge"] + 8]
  for row in rows[-12:-6]:
    row["bank"][0]["epoch"] = 9
  with pytest.raises(CaptureError, match=r"FAIL: .*stale bank holder epoch"):
    _ledger(rows)


def test_finish_cannot_also_be_the_first_done_sample() -> None:
  rows = _vector()
  for row in rows[10:13]:
    bank = row["bank"][0]
    bank["done"] = bank["finish"]
  with pytest.raises(CaptureError, match=r"FAIL: .*finish without earlier terminal"):
    _ledger(rows)


def test_store_has_no_returned_bytes() -> None:
  rows = _vector(store=True)
  (store,) = _ledger(rows)["vectors"]
  assert store["reply_edge"] > store["compounds"][0]["finish_edge"]
  rows[-2]["bus"]["reply"]["mask"] = 15
  with pytest.raises(CaptureError, match=r"FAIL: .*store reply carries read bytes"):
    _ledger(rows)


@pytest.mark.parametrize(
  ("edge", "channel", "change", "reason"),
  [
    (1, "bus", {"gen": 4}, "wrong owner generation"),
    (1, "bus", {"mask": 0}, "empty DBus row"),
    (2, "bus", {"addr": 0x10240}, "held DBus addr"),
    (3, "bus", {"launch": None}, "missing W4 launch"),
    (3, "launch", {"pc": 8}, "launch pc"),
    (4, "bus", {"launch": dict(_VEC, ready=1)}, "extra W4 launch"),
    (4, "row", {"outstanding": 3}, "outstanding bridge bitmap"),
    (6, "bank", {"conflicts": 1}, "conflict outside request"),
    (6, "bank", {"parts": [[2, 96, 4]]}, "stripe mapping"),
    (7, "bank", {"stripe": 64}, "window base/spm/stripe changed"),
    (7, "bank", {"txn": _TXN + 1}, "compound index"),
    (8, "bank", {"ready": 0}, "bank acceptance"),
    (8, "bank", {"parts": [[1, 96, 3]]}, "DBus byte mask"),
    (9, "bank", {"epoch": 7}, "epoch changed"),
    (9, "row", {"bank": []}, "holder disappeared"),
    (10, "bank", {"data_fire": 0}, "done before all data"),
    (10, "bank", {"finish": 1}, "finish without earlier terminal"),
    (15, "reply", {"ready": 1}, "injected hold"),
    (16, "reply", {"gen": 4}, "reply owner gen"),
    (16, "reply", {"sub": 4}, "reply owner sub"),
    (16, "reply", {"data": [8] * 8}, "held W4 reply mask or data"),
    (17, "bus", {"reply": None}, "withdrawn W4 reply"),
    (18, "reply", {"mask": 7}, "misses requested bytes"),
    (19, "bus", {"ready": 0}, "completion ready"),
  ],
)
def test_no_credit_for_broken_vector_chain(edge: int, channel: str, change: Row, reason: str) -> None:
  rows = _vector()
  row = rows[edge - 1]
  target = {"row": row, "bus": row["bus"], "launch": row["bus"]["launch"], "reply": row["bus"]["reply"]}
  (row["bank"][0] if channel == "bank" else target[channel]).update(change)
  with pytest.raises(CaptureError, match=rf"FAIL: .*{reason}"):
    _ledger(rows)


def test_next_edge_response_and_second_bank_port_cannot_create_service() -> None:
  rows = _vector()
  rows[3]["bus"]["reply"] = rows[-2]["bus"]["reply"]
  with pytest.raises(CaptureError, match=r"FAIL: .*reply before bank coverage"):
    _ledger(rows)
  rows = _vector()
  rows[7]["bank"].insert(0, dict(rows[7]["bank"][0], ctx=0, gen=2))
  with pytest.raises(CaptureError, match=r"FAIL: .*concurrent vector bank"):
    _ledger(rows)


def _scalar_rows() -> list[Row]:
  cmd = dict(_OWNER, pc=0x100, addr=0x10002, write=0, bytes=2, ready=1)
  rsp = dict(_OWNER, pc=0x100, write=0, status=0, error=0, ready=1)
  return [
    _row(1, scalar=[dict(cmd, ctx=0, gen=2), dict(cmd, ready=0)]),
    _row(2, scalar=[cmd]),
    _row(3, response=[dict(rsp, ctx=0, gen=2), dict(rsp, ready=0)]),
    _row(4, response=[rsp]),
  ]


def test_scalar_commands_and_replies_close_once_per_context() -> None:
  facts = _ledger(_scalar_rows())
  assert [(s["ctx"], s["launch_edge"], s["reply_edge"]) for s in facts["scalars"]] == [(0, 1, 3), (1, 2, 4)]
  assert facts["summary"]["scalar_request_wait_edges"] == 1
  assert facts["summary"]["scalar_response_wait_edges"] == 1
  assert facts["summary"]["peak_outstanding"] == 0


@pytest.mark.parametrize(
  ("change", "reason"),
  [
    ({"gen": 2}, "owner gen"),
    ({"seq": 44}, "owner seq"),
    ({"sub": 2}, "owner sub"),
    ({"pc": 0x104}, "PC or direction"),
    ({"write": 1}, "PC or direction"),
    ({"status": 1}, "unsuccessful scalar response"),
  ],
)
def test_no_credit_for_stale_scalar_reply(change: Row, reason: str) -> None:
  rows = _scalar_rows()
  rows[-1]["response"][0].update(change)
  with pytest.raises(CaptureError, match=rf"FAIL: .*{reason}"):
    _ledger(rows)


@pytest.mark.parametrize(
  ("field", "value", "reason"),
  [
    ("edge", True, "edge is not uint64"),
    ("outstanding", 4, "outstanding is not uint2"),
    ("lsu_ready", 16, "lsu_ready is not uint4"),
    ("dp", None, "invalid supply dp array"),
    ("scalar", [dict(_scalar_rows()[1]["scalar"][0], sub=256)], "sub is not uint8"),
    ("bank", [dict(_BANK, epoch=1 << 64)], "epoch is not uint64"),
    ("bank", [dict(_BANK, parts=[[0, 65536, 1]])], "invalid supply bank segment"),
    ("bank", [_BANK, _BANK], "duplicate, unordered"),
  ],
)
def test_malformed_rows_do_not_reach_ledger(tmp_path: Path, field: str, value: Any, reason: str) -> None:
  row = _row(1)
  row[field] = value
  with pytest.raises(CaptureError, match=rf"INCOMPLETE: .*{reason}"):
    list(iter_supply(_stream(tmp_path, [row]), run=_RUN, last_edge=1))


def test_strict_nested_payload_and_framing(tmp_path: Path) -> None:
  rows = _vector()
  path = _stream(tmp_path, rows)
  path.write_bytes(path.read_bytes().replace(b'"seq": 43', b'"seq": 43, "seq": 43', 1))
  with pytest.raises(CaptureError, match="INCOMPLETE: duplicate JSON key"):
    list(iter_supply(path, run=_RUN, last_edge=len(rows)))
  rows[-2]["bus"]["reply"]["data"][0] = False
  with pytest.raises(CaptureError, match=r"INCOMPLETE: .*eight uint32"):
    list(iter_supply(_stream(tmp_path, rows), run=_RUN, last_edge=len(rows)))
  del rows[0]["bus"]["launch"]
  with pytest.raises(CaptureError, match="INCOMPLETE: wrong supply bus fields"):
    list(iter_supply(_stream(tmp_path, rows), run=_RUN, last_edge=len(rows)))


def test_supply_window_must_close_before_last_row_is_credited(tmp_path: Path) -> None:
  path = _stream(tmp_path, [_row(1)], complete=1)
  with pytest.raises(CaptureError, match=r"INCOMPLETE: .*supply trailer"):
    next(iter_supply(path, run=_RUN, last_edge=1))
  path = _stream(tmp_path, [_row(1)])
  with pytest.raises(CaptureError, match="input_error: supply run ID mismatch"):
    next(iter_supply(path, run="0" * 32, last_edge=1))
  with path.open("ab") as stream:
    stream.write(b"{}\n")
  with pytest.raises(CaptureError, match="INCOMPLETE: extra bytes"):
    next(iter_supply(path, run=_RUN, last_edge=1))


def _finish_read(*, split: bool = False, epoch: int = 8, word: int = 7) -> list[Row]:
  rows = _vector(split=split, epoch=epoch)
  last = max(i for i, row in enumerate(rows) if row["bank"] and row["bank"][0]["finish"])
  del rows[last + 1]  # No empty acquisition between release and the registered W4 response.
  rows.append(_row(len(rows) + 1))
  for i, row in enumerate(rows):
    row.update(edge=i + 1, read_publish=(1 << _OWNER["ctx"]) if i == last else 0, read_data=None)
    if row["bus"] and row["bus"]["reply"]:
      row["bus"]["reply"]["data"] = [word] * 8
  rows[-1]["read_data"] = [word] * 8
  return rows


@pytest.mark.parametrize("trial", ["G", "HG", "JG"])
def test_final_release_does_not_skip_hold_or_core_data_cycle(tmp_path: Path, trial: str) -> None:
  rows = _finish_read(split=True)
  second = _finish_read(epoch=10, word=9)
  # The next command may appear on the preceding read's data cycle.
  second[0]["read_data"] = rows.pop()["read_data"]
  for row in second:
    row["edge"] = len(rows) + 1
    rows.append(row)
  path = _stream(tmp_path, rows, trial=trial)
  facts = _ledger(list(iter_supply(path, run=_RUN, last_edge=len(rows), trial=trial)), trial=trial)
  a, b = facts["vectors"]
  assert [c["data_edges"] for c in a["compounds"]] == [[10, 11, 12, 13], [19]]
  for beat, word in ((a, 7), (b, 9)):
    release = beat["compounds"][-1]["finish_edge"]
    assert beat["reply_offer_edge"] == release + 1
    assert beat["hold_edges"] == [release + 1, release + 2]
    assert beat["reply_edge"] == release + 4
    assert beat["ready_edge"] == release + 5
    assert beat["read_data_edge"] == release + 6
    assert beat["reply_data"] == [word] * 8
  assert b["offer_edge"] == a["read_data_edge"]
  assert facts["summary"]["peak_outstanding"] == 1
  rows[a["read_data_edge"] - 1]["read_data"] = b["reply_data"]
  with pytest.raises(CaptureError, match="FAIL:"):
    _ledger(rows, trial=trial)


@pytest.mark.parametrize("change", ["missing", "peer", "both", "early", "held", "late", "empty", "extra"])
@pytest.mark.parametrize("trial", ["G", "HG", "JG"])
def test_read_shortcut_requires_exact_last_finish_and_data_cycle(change: str, trial: str) -> None:
  rows = _finish_read(split=True)
  first, last = [r for r in rows if r["bank"] and r["bank"][0]["finish"]]
  if change == "early":
    first["read_publish"] = last["read_publish"]
  elif change in ("missing", "peer", "both"):
    last["read_publish"] = {"missing": 0, "peer": 1, "both": 3}[change]
  elif change == "held":
    rows[-5]["bus"]["ready"] = 1
  elif change == "late":
    # A syntactically valid v2 stream must not accept the old timing.
    delayed = dict(rows[last["edge"]], bus=dict(rows[last["edge"]]["bus"], reply=None))
    rows.insert(last["edge"], delayed)
    for edge, row in enumerate(rows, 1):
      row["edge"] = edge
  elif change == "empty":
    rows[-1]["read_data"] = None
  else:
    rows[-2]["read_data"] = rows[-1]["read_data"]
  with pytest.raises(CaptureError, match="FAIL:"):
    _ledger(rows, trial=trial)


def test_g_store_cannot_borrow_early_publication_or_return_data() -> None:
  rows = [dict(r, read_publish=0, read_data=None) for r in _vector(store=True, split=True)]
  (store,) = _ledger(rows, trial="G")["vectors"]
  finish = store["compounds"][-1]["finish_edge"]
  assert store["reply_offer_edge"] == finish + 2 and store["ready_edge"] == finish + 3
  rows[finish - 1]["read_publish"] = 2
  with pytest.raises(CaptureError, match="FAIL:"):
    _ledger(rows, trial="G")
  rows[finish - 1]["read_publish"] = 0
  rows.append(dict(_row(len(rows) + 1), read_publish=0, read_data=[0] * 8))
  with pytest.raises(CaptureError, match="FAIL:"):
    _ledger(rows, trial="G")


@pytest.mark.parametrize(
  ("written", "expected"),
  [
    ("R", "G"),
    ("G", "R"),
    ("G", "H"),
    ("G", "HG"),
    ("HG", "G"),
    ("HG", "H"),
    ("H", "HG"),
    ("J", "R"),
    ("R", "J"),
    ("JG", "G"),
    ("G", "JG"),
    ("J", "JG"),
    ("JG", "J"),
  ],
)
def test_supply_timing_is_selected_by_caller_not_capture(
  tmp_path: Path, written: str, expected: str
) -> None:
  rows = _finish_read() if written in ("G", "HG", "JG") else _vector()
  with pytest.raises(CaptureError, match="INCOMPLETE:"):
    next(iter_supply(_stream(tmp_path, rows, trial=written), run=_RUN, last_edge=len(rows), trial=expected))


@pytest.mark.parametrize("trial", ["R", "H", "J"])
def test_relabeling_g_as_legacy_still_rejects_the_early_reply(tmp_path: Path, trial: str) -> None:
  rows = _finish_read(split=True)
  for row in rows:
    del row["read_publish"], row["read_data"]
  path = _stream(tmp_path, rows, trial=trial)
  legacy = list(iter_supply(path, run=_RUN, last_edge=len(rows), trial=trial))
  with pytest.raises(CaptureError, match=r"FAIL: .*premature W4 reply"):
    _ledger(legacy, trial=trial)


@pytest.mark.parametrize(
  ("field", "value"),
  [("read_publish", False), ("read_publish", 4), ("read_data", [0] * 7), ("read_data", [0] * 7 + [True])],
)
def test_publication_evidence_is_width_checked(tmp_path: Path, field: str, value: Any) -> None:
  row = dict(_row(1), read_publish=0, read_data=None)
  row[field] = value
  with pytest.raises(CaptureError, match="INCOMPLETE:"):
    next(iter_supply(_stream(tmp_path, [row], trial="G"), run=_RUN, last_edge=1, trial="G"))


def test_trailer_on_ready_is_missing_a_read_sample() -> None:
  with pytest.raises(CaptureError, match="INCOMPLETE:"):
    _ledger(_finish_read()[:-1], trial="G")
