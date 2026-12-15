"""T009 edge-set controls and differential regrade of the real paired RTL windows."""

from __future__ import annotations

from copy import deepcopy

import pytest

from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError, Counts
from hardware.coral_nexus.verification.checkers.cu_multi_check import _Instance, check_multi
from hardware.coral_nexus.verification.checkers.cu_pipeline_check import (
  _first_level,
  _intersection,
  _Line,
  _OperandRAM,
  _parents,
  require_slice_overlap,
)
from hardware.coral_nexus.verification.checkers.cu_slice_program import Load, Plan, Slice
from hardware.coral_nexus.verification.checkers.test_cu_multi_check import _chain, _parent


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


@pytest.mark.parametrize("am_rotation", [False, True])
def test_common_rows_retain_their_own_pair_counts_and_lane_indexes(am_rotation: bool) -> None:
  counts = Counts()
  result = _intersection(
    {10: 27, 11: 30},
    {10: (27, 1), 11: (30, 2), 12: (33, 0)},
    {11: 30, 12: 33},
    counts,
    required=True,
    am_rotation=am_rotation,
  )
  assert counts.values == {"|L∩M|": 2, "|M∩D|": 2, "|L∩M∩D|": 1}
  assert all(result[k] == count for k, count in counts.values.items())
  triple = {"edge": 11, "row_index": 30, "line": 32, "compute": 2, "D": 0}
  assert result["common_edges"] == [11]
  assert result["indexes"] == [triple | {"L": 0}]
  if am_rotation:
    assert result["md_indexes"] == [
      triple,
      {"edge": 12, "row_index": 33, "line": 35, "compute": 0, "D": 0},
    ]
  else:
    assert "md_indexes" not in result


@pytest.mark.parametrize("pair", ["L/M", "M/D"])
@pytest.mark.parametrize("am_rotation", [False, True])
@pytest.mark.parametrize(("required", "triple"), [(False, False), (True, False), (True, True)])
def test_borrowed_pair_is_invalid_even_beside_a_real_triple(
  pair: str, am_rotation: bool, required: bool, triple: bool
) -> None:
  load, mac, drain = {}, {11: (30, 1)}, {}
  if triple:
    load[10] = drain[10] = 27
    mac[10] = 27, 0
  if pair == "L/M":
    load[11] = 31
  else:
    drain[11] = 31
  counts = Counts()
  with pytest.raises(CaptureError, match=f"FAIL: {pair} attributed to different raw rows at edge 11"):
    _intersection(load, mac, drain, counts, required=required, am_rotation=am_rotation)
  assert not counts.values


def test_first_level_uses_c1_bank_beats_and_c0_accepted_responses_only() -> None:
  inputs = {
    (1, 0): {"legs": [{"remote_rsp": 10, "local_req": 12, "beats": [17, 18], "local_rsp": 19}]},
    (1, 1): {"legs": [{"beats": [40, 41]}, {"beats": [65, 66]}]},
    (2, 0): {"legs": [{"beats": [70]}]},
  }
  lines = {
    1: _Line(0, 0, 0, {}, {"accepted": 8, "closed": 10}, (), last_word=18),
    2: _Line(0, 1, 0, {}, {"accepted": 65, "closed": 70}, ()),
    3: _Line(1, 0, 0, {}, {"accepted": 38, "closed": 40}, ()),
  }
  assert _first_level(inputs, lines, required=False) == ({17, 18, 40, 41, 65, 66}, [])
  with pytest.raises(CaptureError, match="FAIL: no C1 MFE write coincides with a real C0 half read"):
    _first_level(inputs, lines, required=True)
  lines[2].read["closed"] = 66
  lines[1].read["closed"] = 17
  lines[1].last_word = 25
  assert _first_level(inputs, lines, required=True)[1] == [17, 66]


def test_r5_drain_must_use_its_actual_retirement_lane() -> None:
  chain = _chain(1, 1, 3)
  parent = _parent(chain, "drain", 10)
  key = (1, 7, 10)
  plan = Plan(parents={key: parent}, drain_lanes={key: 8})
  done = {"stage": "rv_done", "ctx_slot": 1, "ctx_generation": 7, "op_seq": 10, "lane": 8}
  for other in (0, 9):
    with pytest.raises(CaptureError, match="misplaced R5 drain"):
      _parents([{"edge": parent.retired, "frontend": [done | {"lane": other}]}], plan, [])
  _parents([{"edge": parent.retired, "frontend": [done]}], plan, [])
  assert parent.delivered == parent.retired


def _crossing(*, pe_on_fill: bool = False, damaged_field: str | None = None) -> dict:
  # The older slice already owns group 0. The next slice's first A word
  # allocates group 1; a W4 response alone must not count as an L edge.
  chain = _chain(1, 1, 3)
  _parent(chain, "seed", 8).vmert = 22
  parent = _parent(chain, "mac", 15)
  tag = parent.tag
  assert tag is not None
  pipe = _Instance(chains={1: chain})
  pipe.rs.extend((tag, i) for i in range(parent.children))
  old = Slice({"slice_index": 0, "operand_group": 0}, chain)
  younger = Slice(
    {
      "chain": 1,
      "incarnation": 1,
      "logical_slot": 1,
      "slice_index": 1,
      "operand_group": 1,
      "group_generation": 1,
      "k_begin": 2,
      "k_end": 4,
    },
    chain,
  )
  lines = tuple(
    Load(j // 2, j % 2, 8 + 4 * j, 9 + j, j // 2, 10 + j, 32, ((j + 1) * 0x10001,) * 8, written=25)
    for j in range(4)
  )
  load = Load(0, 0, 8, 16, 0, 30, 32, tuple(range(8)))
  plan = Plan(fills={30: (younger, load)})
  ram = _OperandRAM(live=[old, None], generation=[1, 0])
  fragment = {
    "schema": "cn_cu_fragment/v1",
    "incarnation": 1,
    "slice_index": 1,
    "logical_slot": 1,
    "rows": 2,
    "group_generation": 0,
    "group_live": 0,
  }
  key = {
    "ctx_slot": 1,
    "ctx_generation": 7,
    "phase_generation": 5,
    "block": 1,
    "operand_group": 1,
    "move_key": 0,
    "op_seq": 16,
    "side": 0,
    "row": 0,
  }
  fill = dict(key, stage="fill", data=list(load.words), half_release=0, fragment=fragment)
  word: dict = dict(key, word=0, valid_bytes=4, data=0, fragment=fragment.copy())
  if damaged_field:
    word["fragment"][damaged_field] ^= 1
  pe = {
    "stage": "bf16_pe_accept",
    "tag": tag,
    "pe_block": 0,
    "strip": 0,
    "mt_index": 0,
    "valid_lanes": 32,
    "mask": (1 << 64) - 1,
    "a": [0x00020001] * 2,
    "b": [0x00040003] * 8,
  }
  hits: dict = {chain.entry["move_key"]: {}}
  for index, edge in enumerate((30, 31)):
    row = {
      "edge": edge,
      "instance": 2,
      "logical_slot": 1,
      "phase_generation": 5,
      "operand": [fill] if not index else [],
      "l_fire": index,
      "L": [word] if index else [],
      "compute": [pe] if (edge == 30) == pe_on_fill else [],
    }
    ram.sample(row, index * 3 + 2, pipe, plan, {tag: parent}, {tag: (old, 0, lines)}, hits)
  return hits[chain.entry["move_key"]]


def test_preload_requires_an_actual_next_slice_write_on_the_pe_edge() -> None:
  assert not _crossing(pe_on_fill=True)
  hit = _crossing()
  assert hit == {
    31: {"edge": 31, "row_index": 5, "line": 7, "L": 0, "compute": 0, "load_slice": 1, "mac_slice": 0}
  }


@pytest.mark.parametrize(
  "field", ["slice_index", "logical_slot", "incarnation", "rows", "group_generation", "group_live"]
)
def test_first_word_cannot_borrow_a_slice_or_claim_post_edge_state(field: str) -> None:
  with pytest.raises(CaptureError, match="FAIL"):
    _crossing(damaged_field=field)


@pytest.mark.parametrize("loss", ["empty", "no_l", "one_slice", "no_hit", "same_slice", "peer_line"])
def test_each_target_chain_needs_its_own_real_crossing(loss: str) -> None:
  first: dict = {
    "l_fires": 1, "slices": [{}, {}], "indexes": list(_crossing().values()), "common_edges": [31]
  }
  other = deepcopy(first)
  if loss == "no_l":
    other["l_fires"] = 0
  elif loss == "one_slice":
    other["slices"].pop()
  elif loss == "no_hit":
    other.update(indexes=[], common_edges=[])
  elif loss == "same_slice":
    other["indexes"][0]["load_slice"] = 0
  elif loss == "peer_line":
    other["indexes"][0]["line"] += 1
  report = {"schema": "cn_cu_slices/v1", "run": "test", "chains": [] if loss == "empty" else [first, other]}
  with pytest.raises(CaptureError) as caught:
    require_slice_overlap(report)
  assert caught.value.verdict == ("INCOMPLETE" if loss == "empty" else "FAIL")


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

  def reject(self, name: str, changes: dict[int, dict], reason: str, *, inject: dict | None = None) -> None:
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
    # Retain a true triple whenever the borrowed pair is on another edge.
    # AT-05a itself does not require more than one triple.
    for pair, edge, i in (("L/M", first, left), ("M/D", second, right)):
      peer = self.index(edge, (self.p + 1) % self.grade["instances"])
      load, drain = {}, {}
      compute = {edge: mac[edge]}
      indexes = [i, peer]
      witness = next((w for w in p["indexes"] if w["edge"] != edge), None)
      if witness is not None:
        t, k = witness["edge"], witness["row_index"]
        load[t] = drain[t] = k
        compute[t] = k, witness["compute"]
        indexes.append(k)
      if pair == "L/M":
        load[edge] = peer
      else:
        drain[edge] = peer
      with pytest.raises(CaptureError, match=f"FAIL: {pair} attributed to different raw rows") as exc:
        _intersection(load, compute, drain, Counts(), required=True)
      self.rejected["cross_lane_" + pair.replace("/", "").lower()] = {
        "reason": str(exc.value),
        "row_indexes": indexes,
      }

  def first_level(self) -> None:
    edge = self.pipeline["mfe_read_edges"][0]
    i = self.index(edge, 0)
    row = self.rows[i]
    j = next(j for j, e in enumerate(row["transport"]) if e["stage"] == "frame_write")
    self.flip("stale_mfe_write", i, "transport", j, "ctx_generation", "FAIL: segment owner")
    self.flip("wrong_mfe_segment", i, "transport", j, "segment", "FAIL: wrong segment")
    bad = deepcopy(row)
    bad["vector"]["ctx_generation"] ^= 1
    self.reject("stale_old_read", {i: bad}, "FAIL: invalid vector owner")
    # Keep every handshake and its place in the segment order, but remove
    # every coincidence. Only the first-level overlap gate should reject.
    legs = {
      leg["segment"]: leg
      for move in self.task["moves"]
      if move["inbound"] and move["block"] == 1
      for leg in move["legs"]
    }
    changes: dict[int, dict] = {}
    for hit in self.pipeline["mfe_read_edges"]:
      src = self.index(hit, 0)
      transport = self.rows[src]["transport"].copy()
      j = next(k for k, event in enumerate(transport) if event["stage"] == "frame_write")
      beat = transport.pop(j)
      leg = legs[beat["segment"]]
      beats = leg["beats"]
      pos = beats.index(hit)
      before = beats[pos - 1] if pos else leg["local_req"]
      after = beats[pos + 1] if pos + 1 < len(beats) else leg["local_rsp"]
      for target in range(before + 1, after):
        dst = self.index(target, 0)
        candidate = self.rows[dst]
        if dst not in changes and not candidate["transport"] and candidate["vector"] is None:
          changes[src] = self.rows[src] | {"transport": transport}
          changes[dst] = candidate | {"transport": [beat]}
          break
      else:
        raise AssertionError(f"no free edge to retime C1 write at {hit} within its segment")
    self.reject("retimed_mfe_write", changes, "FAIL: no C1 MFE write coincides with a real C0 half read")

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
    changed["pipeline"].extend([delta | {"stage": "fpexp", "ctx_slot": 0}, delta | {"stage": "flags"}])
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
    controls.first_level()
    controls.source()
    controls.lifetimes()
    controls.numeric()
  return {
    "run": rows[0]["run"],
    "pipeline": controls.pipeline,
    "counts": controls.grade["counts"],
    "rejected": controls.rejected,
  }
