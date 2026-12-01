"""A delayed consumer is not evidence of a shared scoreboard unless *its own* x5 was ready."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from pipeline_validator.cosim.abi import NativeRetirement
from pipeline_validator.cosim.native_banked_register import check_banked_register, replay_banked_register
from pipeline_validator.cosim.native_retire_head import check_retire_head

LW, ADDI = 0x00052283, 0x00728293
START, CLEAR, OWN_READY, END = 8, 28, 15, 34


def _sample(shared: bool) -> tuple[list[dict], list[tuple[int, NativeRetirement]]]:
  fire = CLEAR if shared else OWN_READY
  # Only the instructions defining this hazard: no second executable or golden oracle in the fixture.
  ops = [
    (0, 2, 3, CLEAR, LW, 1),
    (1, 2, 10, OWN_READY, LW, 0x7FFFFFF9),
    (1, 3, fire, fire + 1, ADDI, 0x80000000),
    (0, 3, CLEAR + 2, CLEAR + 3, ADDI, 8),
  ]
  retired = sorted(
    [
      (0, NativeRetirement(c * 8, done, (c, 0, k, 0, 0x1000 * c + 4 * k, ins, 5, val, *([0] * 8))))
      for c, k, _, done, ins, val in ops
    ],
    key=lambda pair: (pair[1].edge_ordinal, pair[1].lane),
  )
  rows = [{"schema": "cn_probe_issue/v1", "tile": 0, "lanes": 4}]
  count = 0
  for edge in range(1, END + 1):
    blocked = 10 < edge < fire
    owner = 0
    lanes = [{"lane": i, "valid": 0, "ready": 0, "pc": 0, "inst": 0, "op_seq": 0} for i in range(4)]
    for c, k, at, _, ins, _ in ops:
      if edge == at:
        owner = c
        lanes[0].update(valid=1, ready=1, pc=0x1000 * c + k * 4, inst=ins, op_seq=k)
    heads = []
    counters = []
    for c in (0, 1):
      bank_busy = (3 < edge < CLEAR) if c == 0 else (10 < edge < OWN_READY)
      registered_busy = bank_busy or edge == (CLEAR if c == 0 else OWN_READY)
      presented = (3 < edge <= CLEAR + 2) if c == 0 else (10 < edge <= fire)
      load_fires = edge == (3 if c == 0 else 10)
      heads.append(
        {
          "ctx_generation": 0,
          "head_valid": int(presented or load_fires),
          "head_pc": 0x1000 * c + (12 if presented else 8),
          "head_inst": ADDI if presented else LW,
          "sb_regd": int(registered_busy) << 5,
          "sb_comb": int(bank_busy) << 5,
        }
      )
      counters.append(
        {
          "wait_reason": 5 if c == 1 and blocked else 0,
          "stall_operand": count if c == 1 else 0,
          "next_op_seq": 2 + sum(at < edge for ctx, _, at, _, _, _ in ops if ctx == c),
          "rob_space": 15,
          "fetch_epoch": 1,
        }
      )
    rows.append(
      {
        "event": "issue_edge",
        "edge": edge,
        "issue_ctx": owner,
        "lanes": lanes,
        "counters": {"ctx": counters},
        "banked_register": {"ctx": heads},
      }
    )
    if edge == 3:
      rows.append({"event": "scalar_load_accepted", "edge": edge, "pc": 8, "key": 2 << 8})
    if START <= edge <= CLEAR:
      rows.append(
        {
          "event": "scalar_head_hold",
          "edge": edge,
          "stage": 1 if edge == START else 6 if edge == CLEAR else 2,
          "head_live": 1,
          "rsp_key": 512,
          "head_key": 512,
          "rsp_pc": 8,
          "head_pc": 8,
          "inst": LW,
          "data": 1,
        }
      )
    for _, r in retired:
      if r.edge_ordinal == edge:
        rows.append({"event": "retire_edge", "edge": edge, "ctx": r.field("ctx_slot"), "retire_lanes": 1})
    count += int(blocked)
  rows.append({"event": "end", "records": len(rows) + 1, "complete": True})
  return rows, retired


def _judge(path: Path, rows: list[dict], lanes: list[tuple[int, NativeRetirement]]) -> dict:
  path.write_text("".join(json.dumps(row) + "\n" for row in rows))
  head = check_retire_head(path, CLEAR - START, lanes)
  return check_banked_register(path, lanes, head, posedge_count=END)


def test_own_forwarding_and_entire_foreign_stall_have_different_verdicts(tmp_path: Path) -> None:
  green = _judge(tmp_path / "independent", *_sample(False))
  red = _judge(tmp_path / "shared", *_sample(True))
  assert green["verdict"] == "INDEPENDENT" and red["verdict"] == "FALSE_DEPENDENCY"
  assert green["consumer"]["fire_edge"] == green["load"]["retire_edge"] == OWN_READY
  assert green["consumer"]["data"] == red["consumer"]["data"] == 0x80000000
  assert red["peer_hazard_edges"] == CLEAR - OWN_READY and red["consumer"]["fire_edge"] == CLEAR


def test_gate_pairs_measured_counterexample_with_its_exact_control(tmp_path: Path) -> None:
  from hardware.coral_nexus.verification.g2_native_gate import Rejected, banked_register_join

  green = _judge(tmp_path / "independent", *_sample(False))
  red = _judge(tmp_path / "shared", *_sample(True))
  assert banked_register_join(green, green, peers=2) == "SURVIVED"
  assert banked_register_join(green, red, peers=2) == "KILLED"
  # A coherent negative from another generation is not this positive's counterexample.
  for part in ("load", "consumer"):
    red[part]["ctx_generation"] += 1
  with pytest.raises(Rejected, match="differs from the positive"):
    banked_register_join(green, red, peers=2)


@pytest.mark.parametrize(
  "defect",
  [
    "own_busy",
    "clear_only_at_end",
    "peer_clear",
    "other_wait",
    "counter_hole",
    "wrong_head",
    "generation",
    "missing_edge",
    "wrong_bank",
    "retirement_only",
    "bad_x5",
  ],
)
def test_unrelated_waits_and_borrowed_x5_do_not_kill(tmp_path: Path, defect: str) -> None:
  rows, lanes = _sample(True)
  idx = next(i for i, r in enumerate(rows) if r.get("event") == "issue_edge" and r["edge"] == 20)
  r = rows[idx]
  a, b = r["banked_register"]["ctx"]
  if defect == "own_busy":
    b["sb_comb"] |= 32
  elif defect == "clear_only_at_end":
    # The apparent last tick of a peer hazard is not sufficient: B's own load already retired.
    for sample in rows:
      if sample.get("event") == "issue_edge" and OWN_READY <= sample["edge"] < CLEAR - 1:
        sample["banked_register"]["ctx"][1]["sb_comb"] |= 32
  elif defect == "peer_clear":
    a["sb_comb"] &= ~32
  elif defect == "other_wait":
    r["counters"]["ctx"][1]["wait_reason"] = 4
  elif defect == "counter_hole":
    r["counters"]["ctx"][1]["stall_operand"] += 1
  elif defect == "wrong_head":
    b["head_pc"] += 4
  elif defect == "generation":
    b["ctx_generation"] += 1
  elif defect == "missing_edge":
    del rows[idx]
    rows[-1]["records"] = len(rows)
  elif defect == "wrong_bank":
    r["banked_register"]["ctx"] = [b, a]
  elif defect == "retirement_only":
    fire = next(r for r in rows if r.get("event") == "issue_edge" and r["edge"] == CLEAR)
    fire["lanes"][0]["ready"] = 0
  else:
    i = next(i for i, (_, r) in enumerate(lanes) if r.field("ctx_slot") == 1 and r.field("op_seq") == 3)
    t, rec = lanes[i]
    lanes[i] = (t, NativeRetirement(rec.lane, rec.edge_ordinal, (*rec.words[:7], 8, *rec.words[8:])))
  try:
    result = _judge(tmp_path / "issue.jsonl", rows, lanes)
  except ValueError as exc:
    assert "bank" in str(exc).lower() or "hold" in str(exc).lower()
  else:
    assert result["verdict"] == "UNPROVEN" and (result["unproven"] or result["violations"])


@pytest.mark.parametrize(
  "substitution", ["retirements", "only_witness", "only_head", "fresh_issue_and_head"]
)
def test_host_replay_binds_the_decision_to_both_physical_streams(tmp_path: Path, substitution: str) -> None:
  def capture(shared: bool, tag: str) -> tuple[Path, dict]:
    root = tmp_path / tag
    (root / "rtl").mkdir(parents=True)
    raw = root / "rtl/issue_raw.jsonl"
    rows, lanes = _sample(shared)
    w = _judge(raw, rows, lanes)
    data = "".join(
      json.dumps({"tile": t, "lane": r.lane, "edge_ordinal": r.edge_ordinal, "words": r.words}) + "\n"
      for t, r in lanes
    ).encode()
    (root / "retirements.jsonl").write_bytes(data)
    return root, {
      "banked_register": w,
      "retire_head": check_retire_head(raw, CLEAR - START, lanes),
      "issue_raw_sha256": hashlib.sha256(raw.read_bytes()).hexdigest(),
      "retire_records": {"count": len(lanes), "sha256": hashlib.sha256(data).hexdigest()},
      "bp_status": {"0": {"posedge_count": END}},
    }

  green_dir, green = capture(False, "green")
  red_dir, red = capture(True, "red")
  assert replay_banked_register(green_dir, green, CLEAR - START)["verdict"] == "INDEPENDENT"
  assert replay_banked_register(red_dir, red, CLEAR - START)["verdict"] == "FALSE_DEPENDENCY"
  if substitution == "retirements":
    (red_dir / "retirements.jsonl").write_bytes((green_dir / "retirements.jsonl").read_bytes())
  elif substitution == "only_witness":
    red["banked_register"] = green["banked_register"]
  elif substitution == "only_head":
    red["retire_head"] = green["retire_head"]
  else:
    (red_dir / "rtl/issue_raw.jsonl").write_bytes((green_dir / "rtl/issue_raw.jsonl").read_bytes())
    red.update(issue_raw_sha256=green["issue_raw_sha256"], retire_head=green["retire_head"])
  with pytest.raises(ValueError):
    replay_banked_register(red_dir, red, CLEAR - START)
