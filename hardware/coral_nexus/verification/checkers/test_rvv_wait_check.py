"""T043-F: consumer-visible attribution and tampered C041/wait joins."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError
from hardware.coral_nexus.verification.checkers.rvv_wait_check import grade_waits

_RUN = "abc31415" * 4
_ADD = 0x02001057
_SET = 0xCC847057
_LOAD = 0x02005007
_ADDI = 0x13
_WORDS = (_ADD, _SET, _ADDI, _LOAD)
_STALLS = ("event", "region", "fetch", "csr", "operand", "dest", "engine_queue")


def _head() -> dict:
  return {
    "valid": 0,
    "pc": 0,
    "inst": 0,
    "gen": 0,
    "seq": 0,
    "advance": 0,
    "rvv": 0,
    "cfg": 0,
    "parked": 0,
    "pending": 0,
    "gate": 0,
    "wait": 0,
    "lsu_space": 4,
    "lsu_ready": 1,
    "rvv_space": 3,
    "trap": 0,
    "flags": 0,
  }


def _sample() -> dict:
  return {
    **{f"stall_{k}": 0 for k in _STALLS},
    "n_retired": 0,
    "rob_space": 16,
    "next_op_seq": 0,
    "wait_reason": 0,
    "fetch_epoch": 0,
    "launch_state_step": 0,
  }


def _issue(edge: int) -> dict:
  return {
    "event": "issue_edge",
    "edge": edge,
    "issue_ctx": 0,
    "lanes": [{"lane": i, "valid": 0, "ready": 0, "pc": 0, "inst": 0, "op_seq": 0} for i in range(4)],
    "counters": {
      "ctx": [_sample(), _sample()],
      "fetch_stale_rejected": 0,
      "stale_rf_rejected": 0,
      "stale_rob_rejected": 0,
    },
  }


def _write(path: Path, rows: list[dict]) -> None:
  path.write_text("".join(json.dumps(row) + "\n" for row in rows))


class _Capture:
  def __init__(self, root: Path, *, warm_dual: bool = False) -> None:
    self.root = root
    self.probe = root / "probe"
    self.probe.mkdir()
    self.path = root / "rvv_wait.jsonl"
    self.last = 37 if warm_dual else 16
    self.workload: dict = {
      "temperature": "warm" if warm_dual else "cold",
      "wave_windows": [],
      "architectural_flags": [],
    }
    self.wait: list[dict] = [
      {"schema": "cn_probe_rvv_wait/v1", "run": _RUN, "tile": 0, "contexts": 2, "instances": 3}
    ]
    self.issue: list[dict] = [{"schema": "cn_probe_issue/v1", "tile": 0, "lanes": 4}]
    self.arch: list[dict] = [
      {"schema": "cn_probe_arch/v1", "tile": 0, "gpr0_const_zero": True, "frame_byte_origin": "bank_addr"}
    ]
    self.retire: list[dict] = []
    self.sparse: list[dict] = []
    for edge in range(1, self.last + 1):
      self.wait.append({"edge": edge, "ctx": [_head(), _head()]})
      self.issue.append(_issue(edge))
    self.wait.append({"event": "end", "complete": True, "records": self.last})
    self._wave(0, 0, 1, prime=warm_dual)
    if warm_dual:
      # Shared code is primed once. Only ctx0 resets its old counter bank.
      self._wave(0, 1, 18)
      self._wave(1, 0, 22)

  def _wave(self, ctx: int, gen: int, start: int, *, prime: bool = False) -> None:
    key = {"ctx_slot": ctx, "ctx_generation": gen}
    flags = (4 if prime else 1) << ctx
    windows = self.workload["wave_windows"]
    owner = dict(
      **key,
      tile_id=0,
      task_id=0,
      context_handle=0,
      launch_generation=0,
      root_launch_generation=0,
      dispatch_ordinal=len(windows),
    )
    windows.append(dict(**key, warmup=prime, admission_edge=start, final_l2_ack_edge=start + 12, edges=13))
    self.workload["architectural_flags"].append(dict(**key, rvv=flags))
    self.arch.extend(
      [
        {
          "event": "launch",
          "edge": start + 3,
          "ctx": ctx,
          "ctx_generation": gen,
          "owner": owner,
          "pc": 0,
          "first_owner_op_seq": 0,
          "a0_valid": 1,
          "window_valid": 1,
          "place_valid": 1,
          "window_cpu_base": 65536,
          "a0": 65536,
          "stripe": 1,
          "reserved": 16,
          "arena_generation": gen + 1,
          "window_base": [2048] * 16,
          "window_bytes": [1] * 16,
        },
        {"event": "drain", "edge": start + 14, "ctx": ctx, "ctx_generation": gen},
        {"event": "rf", "edge": start + 14, "ctx": ctx, "regs": [0] * 32},
        {"event": "fpr", "edge": start + 14, "ctx": ctx, "regs": [0] * 32},
        {"event": "csr", "edge": start + 14, "ctx": ctx, "frm": 0, "fflags": flags, "fcsr": flags},
      ]
    )
    self.arch.extend(
      {
        "event": "frame_byte",
        "edge": start + 14,
        "ctx": ctx,
        "bank": i,
        "byte": 2048,
        "data": i,
        "valid": 1,
      }
      for i in range(16)
    )
    # One flagged op, a config with a scalar suffix, then a load. The flag
    # may arrive and retire together (prime) or be parked until retirement.
    for i, k in enumerate((8, 9, 9, 12)):
      reg = flags if i == 0 else 0
      words = [ctx, gen, i, 0, i * 4, _WORDS[i], 127, 0, 0, int(bool(reg)), reg, 0, 0, 0, 0, 0]
      self.retire.append(
        {"tile": 0, "lane": ctx * 8 + int(i == 2), "edge_ordinal": start + k, "words": words}
      )
    self.sparse.append({"event": "first_issue", "edge": start + 4, "ctx": ctx, "pc": 0, "inst": _ADD})
    for k, n in ((9, 1), (10, 2), (13, 1)):
      self.sparse.append({"event": "retire_edge", "edge": start + k, "ctx": ctx, "retire_lanes": n})
    stalls = {f"stall_{k}": 0 for k in _STALLS}
    if gen:
      self.wait[start + 1]["ctx"][ctx]["advance"] = 1
    for edge in range(start + 2, self.last + 1):
      k = edge - start
      heads, dense = self.wait[edge]["ctx"], self.issue[edge]
      h, sample = heads[ctx], dense["counters"]["ctx"][ctx]
      seq = 0 if k <= 4 else 1 if k == 5 else 3 if k <= 11 else 4
      h.update(gen=gen, seq=seq, flags=int(5 <= k <= 9 or k == 12))
      sample.update(stalls, next_op_seq=seq, launch_state_step=128 if k == 2 else 192 if k <= 14 else 0)
      sample["fetch_epoch"] = 2 * gen + int(k >= 9) + int(k >= 10)
      sample["rob_space"] = 16 - {5: 1, 6: 3, 7: 3, 8: 3, 9: 2, 12: 1}.get(k, 0)
      sample["n_retired"] = {9: 1, 10: 2, 13: 1}.get(k, 0)
      if k == 3:
        h["wait"] = 3
      if k in (4, 5, 10, 11):
        h.update(valid=1, rvv=1, inst=_WORDS[seq], pc=seq * 4)
        dense["issue_ctx"] = ctx
        for lane in range(2 if k == 5 else 1):
          i = seq + lane
          dense["lanes"][lane].update(valid=1, ready=int(k != 10), inst=_WORDS[i], pc=i * 4, op_seq=i)
      if 6 <= k <= 8:
        h.update(valid=1, rvv=1, pc=12, inst=_LOAD, pending=1, cfg=1, gate=64, wait=7)
        if not prime and k >= 7:
          h["parked"] = 1
        if prime and k < 8:
          h["wait"] = 5
        if not prime and not ctx and k < 8:
          for peer in heads:
            peer.update(rvv_space=0, lsu_ready=0)
          h["gate"] |= 17
      if k == 9:
        # Wrong-path PC has no retirement. The pending config is real, but
        # it is not an ordered gate for this head and contributes no credit.
        h.update(valid=1, pc=80, inst=_ADDI, wait=5, cfg=1, pending=1)
      sample["wait_reason"] = h["wait"]
      if h["wait"]:
        stalls["stall_" + _STALLS[h["wait"] - 1]] += 1

  def save(self) -> None:
    _write(self.path, self.wait)
    for name, rows in (("arch", self.arch), ("issue", self.issue + self.sparse)):
      ordered = sorted(rows, key=lambda r: (r.get("edge", 0), r.get("ctx", -1)))
      ordered.append({"event": "end", "complete": True, "records": len(ordered) + 1})
      _write(self.probe / f"{name}_raw.jsonl", ordered)
    _write(
      self.root / "retirements.jsonl", sorted(self.retire, key=lambda r: (r["edge_ordinal"], r["lane"]))
    )

  def grade(self) -> dict:
    return grade_waits(self.path, self.root, self.workload, run=_RUN, last_edge=self.last)


def test_disjoint_gates_are_not_hidden_by_wait_priority(tmp_path: Path) -> None:
  capture = _Capture(tmp_path)
  capture.save()
  wave = capture.grade()["measured"]["0"]
  assert wave["engine_combinations"] == {
    "lsu+rvv+ordered.cfg": 1,
    "lsu+rvv+ordered.cfg+ordered.parked": 1,
    "ordered.cfg+ordered.parked": 1,
  }
  assert wave["engine_combinations_by_form"] == {"vle16.v": wave["engine_combinations"]}
  assert wave["engine_pairs_nonadditive"]["ordered.cfg+ordered.parked"] == 2
  assert wave["longest_runs"]["cause:ordered.cfg"] == 3
  assert wave["longest_runs"]["cause:ordered.parked"] == 2
  assert wave["combinations_by_reason"]["operand"] == {"none": 1}
  assert wave["raw_edges_nonadditive"]["pending_without_ordered_gate"] == 1
  assert wave["reasons"]["none"] == 8
  assert (wave["offered_edges"], wave["issue_edges"], wave["accepted_instructions"]) == (4, 3, 4)


def test_shared_program_primes_one_slot_and_resets_only_its_counters(tmp_path: Path) -> None:
  capture = _Capture(tmp_path, warm_dual=True)
  capture.save()
  result = capture.grade()
  prime = result["priming"]["0"]
  a, b = result["measured"]["0"], result["measured"]["1"]
  assert (prime["fflags"], a["fflags"], b["fflags"]) == (4, 1, 2)
  assert (a["advance_edges"], b["advance_edges"]) == ([19], [])
  assert prime["reasons"]["engine_queue"] == 1
  assert prime["combinations_by_reason"]["operand"]["ordered.cfg"] == 2
  assert a["reasons"]["engine_queue"] == b["reasons"]["engine_queue"] == 3
  assert b["engine_combinations"] == {"ordered.cfg": 1, "ordered.cfg+ordered.parked": 2}
  assert a["engine_causes_nonadditive"]["lsu"] == 2
  assert a["final_l2_ack_edge"] < b["final_l2_ack_edge"]


@pytest.mark.parametrize(
  ("edge", "field", "value", "reason"),
  [
    (7, "gate", 17, "scheduler gates"),
    (7, "gate", 83, "scheduler gates"),
    (7, "rvv_space", 1, "shared Scheduler"),
    (7, "pending", 0, "scheduler gates"),
    (7, "wait", 5, "wait_reason"),
    (8, "pc", 124, "held head changed"),
    (8, "flags", 0, "live config or flags"),
    (9, "parked", 0, "live config or flags"),
    (10, "seq", 2, "next sequence"),
    (11, "pc", 120, "mismatched C041 head"),
    (12, "gen", 1, "generation"),
  ],
)
def test_reject_shifted_or_conflicting_head(
  tmp_path: Path, edge: int, field: str, value: int, reason: str
) -> None:
  capture = _Capture(tmp_path)
  capture.wait[edge]["ctx"][0][field] = value
  capture.save()
  with pytest.raises(CaptureError, match=rf"FAIL: .*{reason}"):
    capture.grade()


@pytest.mark.parametrize(
  ("fault", "reason"),
  [
    ("peer", "FAIL: .*C041 head"),
    ("suffix", "FAIL: .*lane sequence"),
    ("first", "INCOMPLETE: missing C041 first_issue"),
    ("early", "FAIL: .*retirement without earlier issue"),
    ("count", "FAIL: .*registered retirement"),
    ("before_reset", "FAIL: .*stall_engine_queue"),
    ("after_reset", "FAIL: .*stall_engine_queue"),
    ("launch", "FAIL: .*launch edge"),
    ("flags", "FAIL: .*drain flags"),
  ],
)
def test_join_rejects_unrelated_or_late_evidence(tmp_path: Path, fault: str, reason: str) -> None:
  c = _Capture(tmp_path, warm_dual=True)
  if fault == "peer":
    c.issue[26]["issue_ctx"] = 0
  elif fault == "suffix":
    c.issue[23]["lanes"][1]["op_seq"] = 1
  elif fault == "first":
    c.sparse.pop(0)
  elif fault == "early":
    c.retire[0]["edge_ordinal"] = 5
  elif fault == "count":
    c.issue[28]["counters"]["ctx"][0]["n_retired"] = 1
  elif fault == "before_reset":
    c.issue[19]["counters"]["ctx"][0]["stall_engine_queue"] = 0
  elif fault == "after_reset":
    c.issue[20]["counters"]["ctx"][0]["stall_engine_queue"] = 1
  elif fault == "launch":
    next(r for r in c.arch if r.get("event") == "launch" and r["ctx_generation"] == 1)["edge"] -= 1
  else:
    next(r for r in c.arch if r.get("event") == "csr" and r["edge"] == 32).update(fflags=4, fcsr=4)
  c.save()
  with pytest.raises(CaptureError, match=reason):
    c.grade()


@pytest.mark.parametrize("fault", ["bool", "alias", "gap", "duplicate", "missing", "trailer", "run"])
def test_strict_wait_stream(tmp_path: Path, fault: str) -> None:
  c = _Capture(tmp_path)
  if fault == "bool":
    c.wait[1]["ctx"][1]["cfg"] = False
  elif fault == "alias":
    c.wait[1]["ctx"][1]["config"] = 0
  elif fault == "gap":
    del c.wait[8]
  elif fault == "trailer":
    c.wait[-1]["records"] -= 1
  elif fault == "run":
    c.wait[0]["run"] = "9" * 32
  c.save()
  if fault == "duplicate":
    c.path.write_text(c.path.read_text().replace('"gen": 0', '"gen": 0, "gen": 0', 1))
  elif fault == "missing":
    c.path.unlink()
  with pytest.raises(CaptureError, match="input_error:" if fault == "run" else "INCOMPLETE:"):
    c.grade()
