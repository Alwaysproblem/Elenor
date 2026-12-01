"""C041/T-11: inspect actual issue, buffered suffix and retirement independently."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from pipeline_validator.cosim.abi import NativeRetirement
from pipeline_validator.cosim.native_partial_accept import check_partial_accept, replay_partial_accept

CYCLES = 128
# C038 image A: MFE_SUBMIT 0, EVENT_WAIT 0, lw x5,0(a0), addi x5,x5,7.
WORDS = (0x7D005073, 0x7D105073, 0x00052283, 0x00728293)
HEADER = {"schema": "cn_probe_issue/v1", "tile": 0, "lanes": 4}


def _write_rows(path: Path, rows: list[dict]) -> Path:
  path.parent.mkdir(parents=True, exist_ok=True)
  path.write_text("".join(json.dumps(row) + "\n" for row in rows))
  return path


def _sha(path: Path) -> str:
  return hashlib.sha256(path.read_bytes()).hexdigest()


def _native(edge: int, seq: int, *, ctx: int = 0) -> tuple[int, NativeRetirement]:
  data = (ctx, 0, seq, 0, ctx * 0x1000 + seq * 4, WORDS[seq], 127, 0, *([0] * 8))
  return 0, NativeRetirement(ctx * 8, edge, data)


@pytest.mark.parametrize(
  "rows",
  [
    [],
    [HEADER],
    [HEADER, {"event": "end", "records": 2, "complete": False}],
    [HEADER, {"event": "end", "records": 25, "complete": True}],
  ],
)
def test_unfinished_probe_is_not_a_protocol_violation(tmp_path: Path, rows: list[dict]) -> None:
  raw = _write_rows(tmp_path / "issue_raw.jsonl", rows)
  with pytest.raises(ValueError, match="T11"):
    check_partial_accept(raw, CYCLES, [_native(3, 0)], posedge_count=4)


def _window(*, wait_gap: int = 0) -> tuple[list[dict], list[tuple[int, NativeRetirement]], int]:
  """A four-instruction C1 example, sampled pre-edge. Only real acceptances pop the bank.

  The first submit is denied by the seed before it is accepted. The WAIT is then held while
  the scheduler alternately presents the bank and inserts bubbles. Its buffered lw/addi stay live.
  """
  rows = [dict(HEADER)]
  retired: list[tuple[int, NativeRetirement]] = []
  seed = state = 0xB400  # initial offer denied; do not use the implementation to compute expected fires
  seq = hold_age = deny_run = 0
  edge = 0
  while seq < len(WORDS) or retired[-1][1].edge_ordinal >= edge:
    edge += 1
    assert edge < CYCLES + 80
    allow = int(bool(state & 1) or deny_run >= 7)
    before_wait = seq == 1 and wait_gap > 0
    wait_gap -= int(before_wait)
    hold = seq == 1 and not before_wait and hold_age < CYCLES
    helper = seq < 2
    present = not before_wait and seq < len(WORDS) and (seq != 1 or hold_age == 0 or allow)
    fire = int(present and (not helper or (allow and not hold)))
    offer = int(helper and present)
    ready = int(offer and allow and not hold)
    physical_ready = [1, int(seq == 1 and ready), 1, 1]  # WAIT ready is presentation-dependent.
    fetch = []
    lanes = []
    for i in range(4):
      n = seq + i
      valid = int(n < len(WORDS))
      pc, inst = (4 * n, WORDS[n]) if valid else (0, 0)
      fetch.append({"valid": valid, "pc": pc, "inst": inst})
      lanes.append(
        {
          "lane": i,
          "valid": valid if present else 0,
          "ready": fire if i == 0 else 0,
          "pc": pc if present else 0,
          "inst": inst if present else 0,
          "op_seq": seq + int(i > 0 and fire),
        }
      )
    t11 = {
      "ctx": 0,
      "ctx_generation": 0,
      "seed": seed,
      "cycles": CYCLES,
      "lfsr": state,
      "jitter": allow,
      "deny_run": deny_run,
      "hold": int(hold),
      "hold_left": CYCLES - 1 - hold_age if hold else 0,
      "hold_done": int(hold_age >= CYCLES),
      "ctx0_submit_fires": int(seq != 0),
      "offer_valid": offer,
      "kind": seq if offer else 255,
      "inst": WORDS[seq] if offer else 0,
      "pc": seq * 4 if offer else 0,
      "op_seq": seq,
      "subop_id": 0,
      "resource_ready": physical_ready[seq] if offer else 0,
      "adapter_valid": ready,
      "adapter_ready": ready,
      "rsp": ready,
      "issue_ready": ready,
      "accepted": ready,
      "fault": 0,
      "owner_ready": physical_ready,
      "owner_ready_core": [allow] * 4,
      "fetch_epoch": 1,
      "next_op_seq": seq,
      "pop": [fire, 0, 0, 0],
      "fetch": fetch,
      "peer": {
        **dict.fromkeys(
          (
            "offer_valid",
            "ctx",
            "ctx_generation",
            "inst",
            "pc",
            "op_seq",
            "resource_ready",
            "adapter_ready",
            "issue_ready",
            "accepted",
          ),
          0,
        ),
        "kind": 255,
      },
    }
    rows.append(
      {
        "event": "issue_edge",
        "edge": edge,
        "issue_ctx": 0,
        "lanes": lanes,
        "counters": {"ctx": [{"next_op_seq": seq, "fetch_epoch": 1}]},
        "t11": t11,
      }
    )
    due = sum(r.edge_ordinal == edge for _, r in retired)
    if due:
      rows.append({"event": "retire_edge", "edge": edge, "ctx": 0, "retire_lanes": due})
    if fire:
      retired.append(_native(edge + 1, seq))
      seq += 1
    hold_age += int(hold)
    deny_run = 0 if allow else deny_run + 1
    state = ((state << 1) & 0xFFFF) | ((state & 0xB400).bit_count() & 1)
  rows.append({"event": "end", "records": len(rows) + 1, "complete": True})
  return rows, retired, edge


def test_compacted_payload_and_committed_sequence_survive_a_real_hold(tmp_path: Path) -> None:
  rows, retired, edges = _window()
  for r in rows:
    if "t11" in r and r["t11"]["hold"]:
      # The fourth lane was not part of the withheld suffix; its invalid payload is don't-care.
      r["t11"]["fetch"][3]["inst"] = r["edge"]
  raw = _write_rows(tmp_path / "rtl/issue_raw.jsonl", rows)
  w = check_partial_accept(raw, CYCLES, retired, posedge_count=edges)
  assert w["genuine"] and not w["violations"], w
  assert w["episode"]["held_cycles"] == CYCLES
  history = _write_rows(
    tmp_path / "retirements.jsonl",
    [{"tile": t, "edge_ordinal": r.edge_ordinal, "lane": r.lane, "words": r.words} for t, r in retired],
  )
  receipt = {
    "partial_accept": w,
    "issue_raw_sha256": _sha(raw),
    "retire_records": {"count": len(retired), "sha256": _sha(history)},
    "bp_status": {"0": {"posedge_count": edges}},
  }
  assert replay_partial_accept(tmp_path, CYCLES, receipt) == w
  with raw.open("ab") as f:
    f.write(b"\n")
  with pytest.raises(ValueError):
    replay_partial_accept(tmp_path, CYCLES, receipt)


def test_retained_suffix_is_already_owned_before_the_wait_is_presented(tmp_path: Path) -> None:
  rows, retired, edges = _window(wait_gap=3)
  raw = _write_rows(tmp_path / "issue.jsonl", rows)
  green = check_partial_accept(raw, CYCLES, retired, posedge_count=edges)
  prefix = green["target"]["prefix_edge"]
  assert green["genuine"] and green["episode"]["hold_first_edge"] == prefix + 4

  # No grant or retirement at this edge: a one-edge word change can only be detected
  # at the physical fetch bank. It has already been restored when the first WAIT is offered.
  gap = next(r for r in rows if r.get("event") == "issue_edge" and r["edge"] == prefix + 2)
  assert not gap["t11"]["hold"] and not any(lane["valid"] for lane in gap["lanes"])
  gap["t11"]["fetch"][2]["inst"] ^= 1 << 20
  red = check_partial_accept(_write_rows(raw, rows), CYCLES, retired, posedge_count=edges)
  assert not red["genuine"]
  assert any(
    v["code"] == "held_payload_changed" and v["ctx_slot"] == 0 and v["edge"] == gap["edge"]
    for v in red["violations"]
  )


@pytest.mark.parametrize(
  "defect",
  [
    "only_first_offer_matched",
    "generation_changed",
    "transient_word",
    "whole_hold",
    "after_release",
    "release_no_pop",
    "false_pop",
    "wrong_sequence",
    "only_idle_jitter",
  ],
)
def test_unchanged_retirements_cannot_hide_issue_side_defects(tmp_path: Path, defect: str) -> None:
  rows, retired, edges = _window()
  issue = [r for r in rows if r.get("event") == "issue_edge"]
  held = [r for r in issue if r["t11"]["hold"]]
  mid = held[len(held) // 2]["t11"]
  if defect == "transient_word":
    mid["fetch"][1]["inst"] ^= 0x100000  # restored next edge; dispatch/retirement never see it
  elif defect == "only_first_offer_matched":
    # The first (seed-denied) offer is correct, but the edge that actually popped PC 0 was not.
    prefix = next(r for r in issue if r["t11"]["accepted"] and r["t11"]["kind"] == 0)
    prefix["lanes"][2]["inst"] ^= 0x100000
  elif defect == "generation_changed":
    mid["ctx_generation"] = 1
  elif defect == "whole_hold":
    # Constant but wrong until the WAIT releases. Comparing samples only to the first held
    # one would bless a payload that never belonged to the initially withheld bundle.
    for r in issue:
      if r["t11"]["next_op_seq"] == 1:
        r["t11"]["fetch"][1]["inst"] ^= 0x100000
  elif defect == "after_release":
    # WAIT has already fired; the originally withheld addi must still survive until IT fires.
    r = next(r for r in issue if r["t11"]["next_op_seq"] == 2)
    r["t11"]["fetch"][1]["pc"] += 4
  elif defect == "release_no_pop":
    release = next(r for r in issue if r["t11"]["accepted"] and r["t11"]["kind"] == 1)
    release["lanes"][0]["ready"] = 0
  elif defect == "false_pop":
    mid["pop"][0] = 1  # a physical fetch bank pop with no adapter handshake
  elif defect == "wrong_sequence":
    mid["next_op_seq"] += 1
    held[len(held) // 2]["counters"]["ctx"][0]["next_op_seq"] += 1
  else:
    for r in issue:
      p = r["t11"]
      if not p["hold"] and p["offer_valid"] and not p["jitter"]:
        p["offer_valid"] = 0  # the random mask only exercised idle cycles, not a real carrier
  raw = _write_rows(tmp_path / "issue_raw.jsonl", rows)
  w = check_partial_accept(raw, CYCLES, retired, posedge_count=edges)
  assert not w["genuine"] and w["violations"], defect


@pytest.mark.parametrize("clip", ["inside_hold", "idle_tail"])
def test_missing_probe_edge_is_unproven_not_a_mutant_kill(tmp_path: Path, clip: str) -> None:
  rows, retired, edges = _window()
  if clip == "inside_hold":
    del rows[next(i for i, row in enumerate(rows) if row.get("t11", {}).get("hold_left") == 57)]
  else:
    # A valid shorter trailer and a complete retirement stream do not cover the final idle edge.
    assert retired[-1][1].edge_ordinal < rows[-2]["edge"] == edges
    del rows[-2]
  rows[-1]["records"] = len(rows)
  with pytest.raises(ValueError, match="T11"):
    check_partial_accept(
      _write_rows(tmp_path / "clipped.jsonl", rows), CYCLES, retired, posedge_count=edges
    )


@pytest.mark.parametrize("when", ["first_deformation", "interior", "last_hold", "after_release"])
def test_deformation_cannot_hide_a_bank_pop_without_dispatch(tmp_path: Path, when: str) -> None:
  from hardware.coral_nexus.verification import g2_native_gate as gate

  rows, retired, edges = _window()
  word = WORDS[3] ^ (1 << 20)
  issue = [r for r in rows if r.get("event") == "issue_edge"]
  held = [r for r in issue if r["t11"]["hold"]]
  # Model the legitimate 0302b negative, not an unrelated end-state failure. The prefix
  # beat is clean; the younger ADDI stays deformed in the fetch bank, dispatch and retirement.
  for r in issue:
    if r["edge"] < held[0]["edge"]:
      continue
    for lane in (*r["t11"]["fetch"], *r["lanes"]):
      if lane["valid"] and lane["pc"] == 12:
        lane["inst"] = word
  tile, addi = retired[-1]
  assert addi.field("pc") == 12
  words = (*addi.words[:5], word, *addi.words[6:])
  retired[-1] = tile, NativeRetirement(addi.lane, addi.edge_ordinal, words)

  raw = _write_rows(tmp_path / "issue.jsonl", rows)
  control = check_partial_accept(raw, CYCLES, retired, posedge_count=edges)
  assert {v["code"] for v in control["violations"]} == {
    "held_payload_changed",
    "release_handshake_mismatch",
  }
  assert control["retired"]["joined"] == len(retired)

  def credit_findings(witness: dict) -> list[dict]:
    return gate._held_suffix_changes(
      witness, 0, witness["target"]["prefix_edge"], witness["episode"]["release_edge"], raw=raw
    )

  assert credit_findings(control)[0]["deformed"][0]["observed"] == {"pc": 12, "instruction": word}

  bad = {
    "first_deformation": held[0],
    "interior": held[len(held) // 2],
    "last_hold": held[-1],
    "after_release": next(r for r in issue if r["t11"]["next_op_seq"] == 2),
  }[when]
  assert not bad["t11"]["pop"][1] and not (bad["lanes"][1]["valid"] and bad["lanes"][1]["ready"])
  bad["t11"]["pop"][1] = 1
  combined = check_partial_accept(_write_rows(raw, rows), CYCLES, retired, posedge_count=edges)
  assert combined["retired"] == control["retired"]
  assert any(
    v["ctx_slot"] == 0 and v["edge"] == bad["edge"] and v["code"] == "suffix_popped_during_hold"
    for v in combined["violations"]
  )
  with pytest.raises(gate.Rejected, match="suffix_popped_during_hold"):
    credit_findings(combined)


def test_deformed_younger_word_does_not_waive_an_extra_pop_at_release(tmp_path: Path) -> None:
  from pipeline_validator.cosim.native_partial_accept import release_intact

  rows, _, _ = _window()
  release = next(r for r in rows if r.get("t11", {}).get("accepted") and r["t11"]["kind"] == 1)
  edge = release["edge"]
  word = WORDS[3] ^ (1 << 20)
  release["t11"]["fetch"][2]["inst"] = word
  raw = _write_rows(tmp_path / "issue.jsonl", rows)
  assert release_intact(raw, edge, younger={3: (12, word)})
  assert not release_intact(raw, edge, younger={})
  release["t11"]["pop"][1] = 1
  assert not release_intact(_write_rows(raw, rows), edge, younger={3: (12, word)})
