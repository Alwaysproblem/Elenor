"""T009 edge-set controls and differential regrade of the real paired RTL windows."""

from __future__ import annotations

from copy import deepcopy

import pytest

from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError, Counts
from hardware.coral_nexus.verification.checkers.cu_multi_check import check_multi
from hardware.coral_nexus.verification.checkers.cu_pipeline_check import _intersection


def test_adjacent_lm_and_md_are_not_a_triple() -> None:
  load, mac, drain = {10: 27}, {10: (27, 1), 11: (30, 0)}, {11: 30}
  result = _intersection(load, mac, drain, Counts(), required=False)
  assert result["|L∩M|"] == result["|M∩D|"] == 1
  assert not result["common_edges"]
  with pytest.raises(CaptureError, match="triple-common DUT edge"):
    _intersection(load, mac, drain, Counts(), required=True)
  load[11] = 30
  assert _intersection(load, mac, drain, Counts(), required=True)["common_edges"] == [11]


def test_same_edge_different_raw_instance_is_not_a_triple() -> None:
  with pytest.raises(CaptureError, match="different raw rows"):
    _intersection({7: 18}, {7: (19, 0)}, {7: 19}, Counts(), required=True)


class _Controls:
  """Share immutable source rows, never a partially graded or edited capture."""

  def __init__(self, rows: list[dict], window: dict, kwargs: dict):
    self.rows = rows
    self.window = window
    self.kwargs = kwargs
    self.grade = check_multi(rows, window, **kwargs)
    if self.grade["common_mac_edges"]:
      raise AssertionError("a single instance cannot establish the T007 dual-instance witness")
    self.pipeline = self.grade["pipeline"]
    self.task = self.grade["tasks"][0]
    self.p = self.pipeline["instance"]
    self.attempt = rows.copy()
    self.rejected: dict[str, dict] = {}

  def index(self, edge: int, instance: int | None = None) -> int:
    n = self.grade["instances"]
    lo = (edge - self.window["first_edge"]) * n
    p = self.p if instance is None else instance
    return next(i for i in range(lo, lo + n) if self.rows[i]["instance"] == p)

  def reject(
    self, name: str, changes: dict[int, dict], reason: str, *, inject: dict | None = None
  ) -> None:
    for i, row in changes.items():
      self.attempt[i] = row
    try:
      kwargs = self.kwargs if inject is None else self.kwargs | {"injection": inject}
      check_multi(self.attempt, self.window, **kwargs)
    except CaptureError as exc:
      if reason not in str(exc) or exc.verdict not in ("FAIL", "INCOMPLETE"):
        raise AssertionError(f"{name} failed for the wrong reason: {exc}") from exc
      self.rejected[name] = {
        "reason": str(exc),
        "records": [
          {"row_index": i, "edge": r["edge"], "instance": r["instance"]} for i, r in changes.items()
        ],
      }
    else:
      raise AssertionError(f"pipeline mutation survived: {name}")
    finally:
      for i in changes:
        self.attempt[i] = self.rows[i]

  def event(self, stage: str, **match: int) -> tuple[int, int]:
    return next(
      (i, j)
      for i, row in enumerate(self.rows)
      for j, op in enumerate(row["operand"])
      if op["stage"] == stage and all(op[k] == v for k, v in match.items())
    )

  def flip(self, name: str, i: int, field: str, j: int, key: str, reason: str) -> None:
    row = deepcopy(self.rows[i])
    item = row[field][j]
    if isinstance(item[key], list):
      item[key][0] ^= 1
    else:
      item[key] ^= 1
    self.reject(name, {i: row}, reason)

  def pairs_only(self) -> None:
    # Exercise the exact intersection gate separately: a missing physical
    # word would (correctly) fail conservation *before* reaching that gate.
    p = self.pipeline
    ml = set(p["m_edges"]) & set(p["l_edges"])
    md = set(p["m_edges"]) & set(p["d_edges"])
    first, second = min(
      ((a, b) for a in ml for b in md if a != b), key=lambda pair: abs(pair[1] - pair[0] - 1)
    )
    left, right = self.index(first), self.index(second)
    assert self.rows[left]["L"] and self.rows[right]["D"]
    tags = {r["tag"] for r in self.task["chains"][1]["parents"] if r["step"] == "mac"}
    mac = {}
    for i in (left, right):
      row = self.rows[i]
      mac[row["edge"]] = i, next(j for j, e in enumerate(row["compute"]) if e["tag"] in tags)
    with pytest.raises(CaptureError, match="triple-common DUT edge") as exc:
      _intersection({first: left}, mac, {second: right}, Counts(), required=True)
    self.rejected["pairs_only"] = {
      "reason": str(exc.value),
      "lm": first,
      "md": second,
      "row_indexes": [left, right],
    }

  def source(self) -> None:
    witness = self.pipeline["indexes"][0]
    i = witness["row_index"]
    row = self.rows[i]
    j = self.index(row["edge"], (self.p + 1) % self.grade["instances"])
    beat = row["L"][0]
    self.reject(
      "foreign_instance",
      {i: row | {"L": [], "l_fire": 0}, j: self.rows[j] | {"L": [beat], "l_fire": 1}},
      "without a granted stream instance",
    )
    self.reject("missing_l", {i: row | {"L": []}}, "RAM write enable")
    self.reject("duplicate_l", {i: row | {"L": [beat, beat]}}, "RAM write enable")
    self.reject("missing_write", {i: row | {"L": [], "l_fire": 0}}, "accepted staged line")
    self.reject("missing_d", {i: row | {"D": []}}, "MT-to-staging handshake")
    for key in ("phase_generation", "ctx_generation", "operand_group"):
      self.flip("wrong_l_" + key, i, "L", 0, key, "foreign L identity")
    for key in ("row", "side", "op_seq", "move_key"):
      self.flip("wrong_l_" + key, i, "L", 0, key, "VLE row or original MOVE")
    for key in ("data", "word", "valid_bytes"):
      self.flip("wrong_l_" + key, i, "L", 0, key, "wrong L word")
    for key in ("a", "b"):
      self.flip("wrong_pe_" + key, i, "compute", witness["compute"], key, "wrong bf16_pe_accept")
    self.flip("wrong_d_bank", i, "D", 0, "am_bank", "active drain identity")
    self.flip("wrong_d_chain", i, "D", 0, "logical_chain", "active drain identity")
    self.reject(
      "wrong_row_phase", {i: row | {"phase_generation": row["phase_generation"] + 1}}, "grant owner"
    )
    self.reject("early_am_release", {i: row | {"bank_live": 2}}, "physical AM lifetime")
    # Move a real L beat onto the response for the very same line, and
    # doctor its write enable too. The serializer cannot write on fill.
    fill, _ = self.event("fill", op_seq=beat["op_seq"])
    self.reject(
      "l_from_w4_response",
      {fill: self.rows[fill] | {"L": [beat], "l_fire": 1}, i: row | {"L": [], "l_fire": 0}},
      "accepted staged line",
    )
    r = self.index(self.rows[fill]["edge"], 0)
    bad = deepcopy(self.rows[r])
    bad["vector"]["data"][0] ^= 1
    self.reject("wrong_w4_payload", {r: bad}, "response")

  def lifetimes(self) -> None:
    old, a = self.event("fill", block=0, side=0, row=0)
    new, b = self.event("fill", block=2, side=0, row=0)
    changed = deepcopy(self.rows[new])
    changed["operand"][b] = self.rows[old]["operand"][a]
    self.reject("late_old_fill", {new: changed}, "simultaneous W4 read response")
    self.flip("early_half_release", old, "operand", a, "half_release", "last independent read")
    self.flip("wrong_fill_bytes", new, "operand", b, "data", "wrong fill data")
    last, a = self.event("fill", block=0, side=0, half_release=1)
    self.flip("missing_half_release", last, "operand", a, "half_release", "last independent read")
    release, pos = self.event("release", block=0)
    late = deepcopy(self.rows[release])
    free = late["operand"].pop(pos)
    early = self.rows[last]
    self.reject(
      "single_release",
      {last: early | {"operand": [*early["operand"], free]}, release: late},
      "true final VMERT",
    )
    self.reject("missing_group_release", {release: late}, "group refill before final consumption")
    self.flip("stale_group_release", release, "operand", pos, "b_move_key", "stale source")
    use, pos = self.event("consume", block=1, step=0)
    for key in ("a", "b", "vrf_a", "vrf_b"):
      self.flip("wrong_" + key, use, "operand", pos, key, "wrong consume")
    self.flip("wrong_step", use, "operand", pos, "step", "wrong K step")
    self.flip("wrong_consumer", use, "operand", pos, "tag", "matching MAC parent")
    self.flip("wrong_source", use, "operand", pos, "a_move_key", "stale source")
    row = deepcopy(self.rows[use])
    row["operand"].pop(pos)
    self.reject("missing_consume", {use: row}, "missing MAC operand consumption")
    # Re-time the one genuine submit, removing only its now-obsolete wait
    # samples. The external requests, eventual payloads and final Y survive.
    a2 = next(m for m in self.task["moves"] if m["move_key"] == self.pipeline["halves"][4]["move_key"])
    source = self.index(a2["accepted"], 0)
    target = self.index(self.pipeline["halves"][0]["last_response"], 0)
    src = deepcopy(self.rows[source])
    move = next(t for t in src["transport"] if t["stage"] == "submit")
    src["transport"].remove(move)
    changes = {source: src}
    for edge in a2["order_wait_edges"] + a2["half_wait_edges"]:
      i = self.index(edge, 0)
      changes[i] = self.rows[i] | {"helper": None}
    dst = self.rows[target]
    changes[target] = dst | {"transport": [*dst["transport"], move], "helper": None}
    self.reject("refill_before_old_response", changes, "half overwritten before")
    wait = self.index(self.pipeline["waits"][self.task["chains"][0]["entry"]["logical_slot"]], 0)
    pos = next(j for j, e in enumerate(self.rows[wait]["frontend"]) if e["stage"] == "wait_success")
    self.flip("stale_wait", wait, "frontend", pos, "incarnation", "WAIT success")

  def numeric(self) -> None:
    from bitwise_rvv_fp32 import vfncvtbf16_f_f_w

    # Flip an FP32 bit that RNE discards, consistently through both response
    # hops. A BF16-only or post-ReLU-only oracle cannot catch this mutation.
    for index, row in enumerate(self.rows):
      if not row["D"] or row["D"][0]["column"]:
        continue
      d = row["D"][0]
      vals = vfncvtbf16_f_f_w([d["data"], d["data"] ^ 1]).lanes
      if vals[0] == vals[1]:
        i = index
        break
    else:
      raise AssertionError("no genuine FP32 word with an invisible BF16 low bit")
    parents = self.task["chains"][d["logical_chain"]]["parents"]
    tag = next(p["tag"] for p in parents if p["drain_row"] == d["row"])
    changes = {i: row | {"D": [d | {"data": d["data"] ^ 1}]}}
    for j in range(i + 1, len(self.rows)):
      done = False
      for pos, e in enumerate(self.rows[j]["pipeline"]):
        if e["tag"] != tag or e["stage"] not in ("drain", "drain_hold", "writeback") or e.get("child", 0):
          continue
        if j not in changes:
          changes[j] = deepcopy(self.rows[j])
        changes[j]["pipeline"][pos]["data"][0] ^= 1
        done = e["stage"] == "writeback"
      if done:
        break
    self.reject("rod_hidden_by_bf16", changes, "raw FP32 D words")
    # The chain's aggregate flags are unchanged. A wrong individual delta
    # must still disagree with the oracle at the authentic commit tag.
    chain = next(c for c in self.task["chains"] if c["flags"])
    parent = next(p for p in chain["parents"] if p["step"] == "mac" and not p["flags"])
    i, tile = self.index(parent["vmert"]), self.index(parent["vmert"], 0)
    delta = {"tag": parent["tag"], "pe_block": 0, "bits": chain["flags"]}
    changed = deepcopy(self.rows[i])
    changed["pipeline"].extend(
      [delta | {"stage": "fpexp", "ctx_slot": 0}, delta | {"stage": "flags"}]
    )
    changes = {i: changed}
    if tile != i:
      changes[tile] = self.rows[tile].copy()
    changes[tile]["flag_mask"] |= 1 << (4 * self.p)
    self.reject("parent_flag_hidden_by_sticky", changes, "TK2 parent flags")
    i = self.index(self.task["postprocessing"][-1]["read"]["closed"], 0)
    changed = deepcopy(self.rows[i])
    changed["vector"]["data"][0] ^= 1
    self.reject("wrong_relu_operand", {i: changed}, "wrong response data")

  def stress(self, injection: dict) -> None:
    if injection["kind"] == "delay_read":
      d = injection["delays"][0]
      for key, val in (("accepted", d["release"] - 1), ("segment", d["segment"] ^ 1), ("edge", 0)):
        bad = deepcopy(injection)
        bad["delays"][0][key] = val
        self.reject("wrong_delay_" + key, {}, "delayed response", inject=bad)
      shifted = deepcopy(injection)
      for delay in shifted["delays"]:
        for field in ("first", "release", "accepted"):
          delay[field] += self.window["group_end_cycle"] + 1
      self.reject("delay_after_close", {}, "delayed response", inject=shifted)
      return
    name = injection["stimulus"]
    self.reject("wrong_" + name + "_target", {}, "wrong target", inject=injection | {"operand": 0})
    edge = self.pipeline["injected"][name][0]
    if name == "hold_read":
      i = self.index(edge, 0)
      bad = deepcopy(self.rows[i])
      bad["vector"]["data"][0] ^= 1
      self.reject("unstable_read_hold", {i: bad}, "held read response")
      bad = deepcopy(self.rows[i])
      bad["vector"]["injected"] = 0
    else:
      i = self.index(edge)
      bad = deepcopy(self.rows[i])
      bad["operand"] = [op for op in bad["operand"] if op["stage"] != "hold"]
    self.reject("short_" + name, {i: bad}, "wrong target or duration")


def regrade_pipeline(rows: list[dict], window: dict, **kwargs) -> dict:
  """Run via test_cu_multi_check.regrade_run after the authenticated pair has closed."""
  controls = _Controls(rows, window, kwargs)
  injection = kwargs["injection"]
  if injection.get("kind"):
    controls.stress(injection)
  else:
    controls.pairs_only()
    controls.source()
    controls.lifetimes()
    controls.numeric()
  return {
    "run": rows[0]["run"],
    "pipeline": controls.pipeline,
    "counts": controls.grade["counts"],
    "rejected": controls.rejected,
  }
