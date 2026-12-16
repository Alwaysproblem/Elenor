"""T043-F: physical ownership cuts, accepted stores and non-additive bridge timing."""

from __future__ import annotations

import pytest

from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError
from hardware.coral_nexus.verification.checkers.cu_n1_check import _Move
from hardware.coral_nexus.verification.checkers.rvv_bridge_check import (
  _cu_transfers,
  _replay,
  _source,
  _Wave,
  _waves,
)
from hardware.coral_nexus.verification.checkers.test_rvv_supply_check import _row, _vector


def _idle(edge: int) -> tuple[dict, dict]:
  lanes = [{"lane": i, "valid": 0, "ready": 0, "pc": 0, "inst": 0, "op_seq": 0} for i in range(4)]
  return {"edge": edge, "issue_ctx": 0, "lanes": lanes}, {}


def _access(
  wave: _Wave, rows: list[dict], issues: list[tuple[dict, dict]], *, store: bool, epoch: int
) -> None:
  # Reuse T037's real state sequence including not-selected, conflict and other-gate waits.
  # These aligned, single-parent e16 accesses carry eight lanes, without the injected holds.
  start, seq = len(rows) + 1, wave.instructions
  pc = 4 * seq
  word = (1 << 25) | (8 << 15) | (5 << 12) | (2 << 7) | (0x27 if store else 0x07)
  owner = {"ctx": wave.ctx, "gen": wave.gen, "seq": seq, "sub": 0}
  txn = wave.gen << 48 | seq << 16 | wave.ctx << 8
  for row in _vector(store=store, epoch=epoch):
    bus = row["bus"]
    reply = bus["reply"]
    if reply and reply["injected"]:
      continue
    if reply:
      reply.update(owner, mask=0 if store else 0xFFFF)
    bus.update(owner, mask=0xFFFF, pc=pc)
    if bus["launch"]:
      bus["launch"].update(owner, mask=0xFFFF, pc=pc)
    edge = len(rows) + 1
    dense, sparse = _idle(edge)
    row.update(edge=edge, outstanding=(1 << wave.ctx) if row["outstanding"] else 0)
    if edge == start:
      row.update(lsu_valid=1, lsu_ready=1)
      dense["issue_ctx"] = wave.ctx
      dense["lanes"][0].update(valid=1, ready=1, op_seq=seq, inst=word, pc=pc)
    for bank in row["bank"]:
      bank.update(owner)
      if bank["txn"]:
        bank["txn"] = txn
      if bank["parts"]:
        bank["parts"][0][2] = 16
      if store and bank["data_fire"]:
        sparse["rvv_frame_store"] = [
          {
            "ctx_slot": wave.ctx,
            "ctx_generation": wave.gen,
            "op_seq": seq,
            "subop_id": 0,
            "pc": pc,
            "addr": bus["addr"],
            "bank": 1,
            "enables": bus["mask"],
          }
        ]
    rows.append(row)
    issues.append((dense, sparse))
  wave.vl, wave.regs[8] = 8, 0x10220
  wave.retire(
    len(rows),
    {
      "op_seq": seq,
      "instruction": word,
      "pc": pc,
      "trap": 0,
      "subop_id": 0,
      "raw_debug_idx": 126 if store else 66,
      "scalar_data_low32": 7,
      "fflags": 0,
    },
  )


def _session() -> tuple[dict, list[dict], list[tuple[dict, dict]]]:
  waves = {}
  rows: list[dict] = []
  issues: list[tuple[dict, dict]] = []
  for priming, gen, epoch in ((True, 5, 8), (False, 9, 13)):
    first = len(rows) + 1
    a = waves[0, gen] = _Wave(0, gen, first, 1000, priming, 0x220, 16)
    b = waves[1, gen] = _Wave(1, gen, first + 2, 1000, priming, 0x220, 16)
    _access(a, rows, issues, store=False, epoch=epoch)
    _access(b, rows, issues, store=False, epoch=epoch)
    _access(a, rows, issues, store=True, epoch=epoch + 1)
    a.ack = len(rows) + 5  # Context 1 still owns the single slot at Context 0's ACK.
    _access(b, rows, issues, store=True, epoch=epoch + 1)
    b.ack = len(rows)
    rows.append(_row(len(rows) + 1))
    issues.append(_idle(len(rows)))
  return waves, rows, issues


def test_shared_image_is_primed_once_before_both_measured_contexts() -> None:
  admissions = []
  cuts = []
  for i, (ctx, gen, first, ack) in enumerate(((0, 0, 10, 80), (0, 1, 92, 200), (1, 0, 95, 204))):
    key = {
      "launch_generation": 0,
      "root_launch_generation": 0,
      "dispatch_ordinal": i,
      "task_id": 0,
      "context_handle": 0,
    }
    owner = {"tile_id": 0, "ctx_slot": ctx, "ctx_generation": gen, "task_key": key}
    admissions.append({"owner": owner, "bindings": [{"dir_in": 0, "frame_offset": 16384, "bytes": 8192}]})
    cuts.append(
      {
        "ctx_slot": ctx,
        "ctx_generation": gen,
        "admission_edge": first,
        "final_l2_ack_edge": ack,
        "l2_write_bytes": 8192,
        "warmup": i == 0,
      }
    )
  work = {
    "workload": "rvv_steady",
    "temperature": "warm",
    "observation_window_edges": 210,
    "wave_windows": cuts,
  }
  window = {
    "closed": True,
    "incomplete": None,
    "first_edge": 1,
    "status": {"0": {"posedge_count": 210}},
    "admissions": admissions,
  }
  waves = _waves(work, window, 210)
  assert {k: v.ack for k, v in waves.items() if not v.warmup} == {(0, 1): 200, (1, 0): 204}
  cuts[2]["admission_edge"] = 80
  with pytest.raises(CaptureError, match="overlapping bridge priming"):
    _waves(work, window, 210)


def test_warm_owner_change_preserves_peer_occupancy_and_counts_only_completed_beats() -> None:
  waves, rows, issues = _session()
  result = _replay(waves, rows, issues)
  assert result["summary"]["vector_beats"] == 8
  for wave in waves.values():
    report = wave.report(False, result["summary"]["blocked_edges"])
    read, write = report["read"], report["write"]
    assert read["vector_beats"] == write["vector_beats"] == 1
    assert read["bytes"] == write["bytes"] == 16
    assert read["bank_conflict_edges"] == write["bank_conflict_edges"] == 1
    assert read["blocked_edges"]["reply_not_ready"] == 1
    assert write["blocked_edges"]["reply_not_ready"] == 0
    assert read["first"]["gen"] == write["last"]["gen"] == wave.gen
    assert read["accepted_beats_by_bank"] == {"1": 1}
    last = report["last_y_store"]
    compound = last["compounds"][0]
    assert last["launch_edge"] < compound["accept_edge"] < last["store_edge"] < compound["finish_edge"]
    assert compound["finish_edge"] < last["reply_edge"] < last["ready_edge"] <= wave.ack
    assert write["offer_to_ready_edges"] == last["ready_edge"] - last["offer_edge"]
    assert report["last_y_data_to_ack"] == wave.ack - last["store_edge"]
    assert report["last_y_ready_to_ack"] == (5 if wave.ctx == 0 else 0)


@pytest.mark.parametrize("cut", ["accepted", "finish", "reply"])
def test_no_handoff_at_submission_release_or_reply_before_core_ready(cut: str) -> None:
  waves, rows, issues = _session()
  for row in rows:
    if row["bus"]["reply"] if cut == "reply" else row["bank"] and row["bank"][0][cut]:
      waves[0, 5].ack = row["edge"]
      break
  with pytest.raises(CaptureError, match="unreleased bridge"):
    _replay(waves, rows, issues)


def test_reused_seq_cannot_borrow_prime_generation_or_epoch() -> None:
  waves, rows, issues = _session()
  first = waves[0, 9].first
  rows[first - 1]["bus"]["gen"] = 5
  with pytest.raises(CaptureError, match="wrong owner generation"):
    _replay(waves, rows, issues)
  waves, rows, issues = _session()
  for row in rows[first - 1 :]:
    if row["bank"] and row["bank"][0]["epoch"]:
      row["bank"][0]["epoch"] = 9  # prime's final accepted compound, not fresh on re-admission
  with pytest.raises(CaptureError, match="stale bank holder epoch"):
    _replay(waves, rows, issues)


def test_store_moved_to_release_is_not_a_physical_data_transfer() -> None:
  waves, rows, issues = _session()
  data = next(i for i, (_, sparse) in enumerate(issues) if "rvv_frame_store" in sparse)
  release = next(i for i in range(data, len(rows)) if rows[i]["bank"][0]["finish"])
  issues[release][1]["rvv_frame_store"] = issues[data][1].pop("rvv_frame_store")
  with pytest.raises(CaptureError, match="Frame write at bank data edge"):
    _replay(waves, rows, issues)


def test_cu_journal_cannot_replace_read_with_earlier_owners_payload() -> None:
  waves, rows, issues = _session()
  _replay(waves, rows, issues)
  (v,) = waves[0, 9].reads
  key = {
    "ctx_slot": 0,
    "ctx_generation": 9,
    "op_seq": 0,
    "subop": 0,
    "address": v["addr"],
    "length": 32,
    "write": 0,
  }
  rsp = dict(key, stage="response", matched=1, status=0, mask=v["mask"], data=v["reply_data"])
  journal = [
    {"edge": v["launch_edge"], "instance": 0, "vector": dict(key, stage="request")},
    {"edge": v["reply_edge"], "instance": 0, "vector": rsp},
  ]
  _cu_transfers(journal, [v])
  rsp["ctx_generation"] = 5
  with pytest.raises(CaptureError, match="crossed CU"):
    _cu_transfers(journal, [v])
  rsp.update(ctx_generation=9, data=[7, 7, 0, 7, 7, 7, 7, 7])
  with pytest.raises(CaptureError, match="different read bytes"):
    _cu_transfers(journal, [v])
  with pytest.raises(CaptureError, match="extra CU"):
    _cu_transfers(journal, [])


def test_missing_measured_read_is_not_supplied_by_matching_prime_seq() -> None:
  waves, rows, issues = _session()
  wave = waves[0, 9]
  for row in rows[wave.first - 1 :]:
    bus = row["bus"]
    if not bus or bus["ctx"] or bus["write"]:
      break
    row.update(bus=None, bank=[], outstanding=0)
  result = _replay(waves, rows, issues)
  with pytest.raises(CaptureError, match="INCOMPLETE: missing bridge service"):
    wave.report(False, result["summary"]["blocked_edges"])


def test_injected_reply_cannot_be_charged_as_natural_backpressure() -> None:
  waves, rows, issues = _session()
  held = next(row["bus"]["reply"] for row in rows if row["bus"]["reply"])
  held["injected"] = 1
  with pytest.raises(CaptureError, match="injected W4 hold"):
    _replay(waves, rows, issues)


def test_last_y_store_uses_second_frame_word_and_wire_ack_not_move_rsp() -> None:
  key = {"frame_generation": 2, "binding": 3, "binding_generation": 1, "inbound": 0}
  span = {"frame_offset": 64, "l2_offset": 0, "length": 64}
  move = _Move(dict(key, move_key=21, **span), 10, (0, 0, 1), 32)
  used: set[int] = set()
  for stage, edge in (
    ("local_req", 12),
    ("frame_read", 15),
    ("frame_read", 19),
    ("local_rsp", 23),
    ("remote_req", 24),
    ("remote_rsp", 33),
    ("remote_ack", 34),
  ):
    event = dict(key, stage=stage, segment=240, ctx_slot=0, ctx_generation=1, status=0)
    if stage in ("local_req", "remote_req"):
      event.update(span)
    move.leg(event, edge, used)
  move.close({"status": 0}, 36)
  store = {"frame_offset": 112, "mask": 0xFFFF0000, "ctx": 0, "gen": 1, "ready_edge": 9}
  report = {"last_y_store": store, "final_l2_ack_edge": 31}
  wire = {"txn_id": 240, "slice_id": 0, "binding_generation": 1}
  req = dict(
    wire,
    ctx_slot=0,
    ctx_generation=1,
    arena_alloc_gen=2,
    binding_id=3,
    binding_offset=0,
    length=64,
    mem_op=1,
  )
  messages = {
    "MEM_REQ": [{"edge": 27, "body": [[30, "00" * 64]], "fields": req}],
    "MEM_RSP": [{"edge": 31, "fields": dict(wire, status=0, visibility=1)}],
  }
  source = _source(report, move, messages)
  assert source["frame_read_edge"] == 19
  assert source["frame_read_to_ack"] == 12
  assert source["mem_rsp_edge"] == 31 < source["remote_rsp_edge"]
  req["binding_offset"] = 64
  with pytest.raises(CaptureError, match="outbound MOVE"):
    _source(report, move, messages)


@pytest.mark.parametrize("trial", ["G", "HG"])
def test_y_ack_and_retire_must_cover_core_read_data_not_just_ready(trial: str) -> None:
  def sample() -> tuple[_Wave, list[dict], list[tuple[dict, dict]]]:
    rows: list[dict] = []
    issues: list[tuple[dict, dict]] = []
    wave = _Wave(0, 5, 1, 100, False, 0x220, 16)
    _access(wave, rows, issues, store=False, epoch=8)
    finish = next(r for r in rows if r["bank"] and r["bank"][0]["finish"])
    del rows[finish["edge"]], issues[finish["edge"]]
    rows.append(_row(len(rows) + 1))
    issues.append(_idle(len(rows)))
    for edge, (row, (issue, _)) in enumerate(zip(rows, issues, strict=True), 1):
      row.update(edge=edge, read_publish=int(row is finish), read_data=None)
      issue["edge"] = edge
    rows[-1]["read_data"] = [7] * 8
    wave.ack = len(rows)
    return wave, rows, issues

  wave, rows, issues = sample()
  (read,) = _replay({(0, 5): wave}, rows, issues, trial=trial)["vectors"]
  assert read["ready_edge"] + 1 == read["read_data_edge"] == wave.ack
  for before_data in ("ack", "retire"):
    wave, rows, issues = sample()
    if before_data == "ack":
      wave.ack -= 1
    else:
      wave.accesses[0].retired -= 1
    with pytest.raises(CaptureError, match="FAIL:"):
      _replay({(0, 5): wave}, rows, issues, trial=trial)
