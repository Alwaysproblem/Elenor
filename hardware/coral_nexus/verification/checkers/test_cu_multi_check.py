"""CU multi-instance controls and differential regrading of real passive captures.

The unit-level lane tests below do not construct an execution witness. For an
end-to-end mutation receipt use regrade_run on an already closed native pair.
"""

from __future__ import annotations

import hashlib
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

from hardware.coral_nexus.verification.checkers.cu_closure import _REUSE, _VISIBLE
from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError, Counts, fail, read_pair
from hardware.coral_nexus.verification.checkers.cu_multi_check import (
  _compute,
  _drain_fence,
  _Instance,
  _intersection,
  _quad_hold,
  _quad_intersection,
  _release_fence,
  _simultaneous_return,
  check_multi,
)
from hardware.coral_nexus.verification.checkers.cu_multi_program import Chain, Parent, decode_tss
from pipeline_validator.cosim.tile_port import ContextKey, TaskKey
from pipeline_validator.package.binding_ir import canonical, parse_strict
from pipeline_validator.package.cu_operation import ChainBinding, MatrixParent, PhaseGrant


def _chain(ctx: int, slot: int, n: int, bank: int = 0) -> Chain:
  routes = (ctx,) if n == 2 else (0, 2)
  if n == 4:
    routes = ((3, 1), (0, 2))[ctx]
  grant = PhaseGrant(TaskKey(1, 1, ctx, ctx), ContextKey(0, ctx, 7), 9, 5, routes)
  return Chain(ChainBinding(grant, slot, 1, slot, bank, routes[slot]), {"move_key": 10 + ctx + slot})


def _parent(chain: Chain, step: str, seq: int, row: int = 1) -> Parent:
  tag = (7 << 45) | (seq << 13) | chain.binding.grant.context.ctx_slot
  mode = "BF16-MAC-TK2" if step == "mac" else "FP32-MAC"
  matrix = MatrixParent(chain.binding, seq, 32, step, mode, 0, row if step == "drain" else None)
  parent = Parent(matrix, 0, 0, 12 if step == "mac" else 16, 32, 80, tag, accepted=20, checked=21)
  parent.pushed = parent.children
  chain.parents.append(parent)
  return parent


def test_simultaneous_flags_must_cross_instances_not_just_pe_blocks() -> None:
  assert _simultaneous_return(18, 0, 0x0003) is None
  assert _simultaneous_return(18, 0, 0x00F0) is None
  witness = _simultaneous_return(19, 0, 0x0403)
  assert witness is not None
  assert (witness["flag_instances"], witness["flag_mask"]) == (0b101, 0x0403)
  fourth = _simultaneous_return(20, 0, 0x8001)
  assert fourth is not None and fourth["flag_instances"] == 0b1001


@pytest.mark.parametrize("mt", [0, 4, 8, 12])
def test_drain_selector_keeps_aligned_tile_separate_from_row(mt: int) -> None:
  tss = (mt << 27) | 11
  assert decode_tss(tss) == (mt, 11)
  for bit in (4, 24, 31):
    with pytest.raises(CaptureError, match="invalid drain TSS"):
      decode_tss(tss | (1 << bit))


def test_equal_popcount_cannot_replace_the_actual_tail_columns() -> None:
  chain = _chain(0, 1, 3, bank=1)
  parent = _parent(chain, "mac", 15)
  tag = parent.tag
  assert tag is not None
  beat = {
    "stage": "bf16_pe_accept",
    "tag": tag,
    "mt_index": 4,
    "pe_block": 3,
    "strip": 0,
    "mask": 0x0000FFFF0000FFFF,
    "valid_lanes": 16,
  }
  _compute(31, [beat], {1: chain}, {tag: parent}, Counts())
  assert chain.macs == {31: 16}
  with pytest.raises(CaptureError, match="masked PE"):
    _compute(32, [beat | {"strip": 1, "mt_index": 0}], {1: chain}, {tag: parent}, Counts())
  with pytest.raises(CaptureError, match="masked PE"):
    _compute(32, [beat | {"strip": 1, "mask": 0xFFFF0000FFFF0000}], {1: chain}, {tag: parent}, Counts())


def test_same_mt_and_op_seq_on_other_owner_do_not_authorize_a_beat() -> None:
  left = _chain(0, 0, 2)
  right = _chain(1, 0, 2)
  parent = _parent(left, "mac", 42)
  _parent(right, "mac", 42)
  tag = parent.tag
  assert tag is not None
  with pytest.raises(CaptureError, match="own accepted MAC"):
    _compute(31, [{"tag": tag}], {0: right}, {tag: parent}, Counts())


@pytest.mark.parametrize("lost", ["settle", "commit", "vmert"])
def test_missing_lane_cannot_be_replaced_by_a_peer_completion(lost: str) -> None:
  a, b = _chain(0, 0, 2), _chain(1, 0, 2)
  for ctx, chain in enumerate((a, b)):
    parent = _parent(chain, "seed", 10)
    pipe = _Instance(chains={0: chain})
    tag = parent.tag
    assert tag is not None
    pipe.rs.append((tag, 0))
    pop = {"stage": "rs_pop", "tag": tag, "child": 0, "lane": 0, "rob_key": ctx}
    pop.update(am_bank=0, move_key=chain.entry["move_key"])
    pipe.check(40, [pop], {tag: parent})
    assert not pipe.closed()
    events = [{"stage": s, "tag": tag} for s in ("vmert", "commit", "settle") if not ctx or s != lost]
    if not ctx:
      assert pipe.check(44, events, {tag: parent}) == (1, 0)
    else:
      with pytest.raises(CaptureError, match="settlement lane disagree"):
        pipe.check(44, events, {tag: parent})


def test_flag_cutoff_is_physical_commit_not_scalar_delivery() -> None:
  chain = _chain(1, 0, 2)
  parent = _parent(chain, "mac", 23)
  parent.vmert = 36
  parent.strips[0] = 4
  tag = parent.tag
  assert tag is not None
  delta = {"tag": tag, "pe_block": 0, "bits": 4}
  pair: list[dict] = [delta | {"stage": "fpexp", "ctx_slot": 1}, delta | {"stage": "flags"}]
  pipe = _Instance(chains={0: chain})
  assert pipe.check(36, pair, {tag: parent}) == (0, 1)
  with pytest.raises(CaptureError, match="without active PE work"):
    pipe.check(37, pair, {tag: parent})


@pytest.mark.parametrize("which", [0, 1])
def test_drain_store_fenced_by_own_row_and_own_end(which: int) -> None:
  chain = _chain(0, 0, 2)
  chain.macs[25] = 32
  chain.ended, chain.end_seq = 64, 23
  chain.entry["published"] = 66
  # The instruction order is not a substitute for the row index.
  high = _parent(chain, "drain", 14, row=1)
  low = _parent(chain, "drain", 18, row=0)
  high.delivered, high.narrow_seq, high.store_seq = 30, 15, 21
  low.delivered, low.narrow_seq, low.store_seq = 40, 19, 20
  stores = [
    {"offset": 128, "length": 32, "op_seq": 20, "accepted": 41, "closed": 46},
    {"offset": 160, "length": 32, "op_seq": 21, "accepted": 52, "closed": 63},
  ]

  def grade() -> None:
    _drain_fence(stores, {0: chain}, start=128, block_bytes=64, row_bytes=32)

  grade()
  assert [(s["drain_row"], s["rv_done"]) for s in stores] == [(0, 40), (1, 30)]
  store = stores[which]
  seq = store["op_seq"]
  store["op_seq"] = store["narrow_seq"]
  with pytest.raises(CaptureError, match="retired vse16"):
    grade()
  store["op_seq"] = seq
  accepted = store["accepted"]
  store["accepted"] = store["rv_done"]
  with pytest.raises(CaptureError, match="before own row retirement"):
    grade()
  store["accepted"] = accepted
  for late in (chain.ended, chain.ended + 1):
    store["closed"] = late
    with pytest.raises(CaptureError, match="before END"):
      grade()


def test_release_cannot_wait_for_postprocessing_or_stop() -> None:
  chains = {i: _chain(0, i, 3) for i in (0, 1)}
  chains[0].entry["published"] = 51
  chains[1].entry["published"] = 43
  for released in (43, 52):
    with pytest.raises(CaptureError, match="final W6"):
      _release_fence(released, 109, chains)
  for stop in (50, 51):
    with pytest.raises(CaptureError, match="STOP"):
      _release_fence(51, stop, chains)


@pytest.mark.parametrize("lost", ["tag", "child", "rob_key", "last", "data", "held", "writeback"])
def test_async_drain_must_keep_the_accepted_child_and_all_four_words(lost: str) -> None:
  chain = _chain(0, 0, 2)
  parent = _parent(chain, "drain", 31)
  tag = parent.tag
  assert tag is not None
  pipe = _Instance(chains={0: chain})
  pipe.rs.append((tag, 0))
  common = {"tag": tag, "child": 0, "rob_key": 10}
  pop = {"stage": "rs_pop", "lane": 0, "row": 1, "am_bank": 0, "move_key": chain.entry["move_key"]}
  tags = {tag: parent}
  pipe.check(29, [common | pop], tags)
  data = [0x80000000, 0, 0x3F800000, 0x40400000]
  for col, word in enumerate(data):
    pipe.word(
      30 + col,
      {
        "move_key": chain.entry["move_key"],
        "logical_chain": 0,
        "am_bank": 0,
        "row": 1,
        "column": col,
        "row_beat": 16 + col,
        "data": word,
      },
      chain,
    )
  result: dict = common | {"stage": "drain", "last": 0, "write": 1, "data": data}
  # A different child has left the RS when the older response is still held.
  pipe.rs.append((tag, 1))
  pipe.check(
    35,
    [pop | {"tag": tag, "child": 1, "rob_key": 12}, result | {"stage": "drain_hold"}],
    tags,
  )
  if lost == "writeback":
    pipe.check(36, [result], tags)
    bad = {"tag": tag, "stage": "writeback", "rob_key": 12, "write": 1, "data": data}
    with pytest.raises(CaptureError, match="vector drain writeback"):
      pipe.check(36, [bad], tags)
  else:
    if lost == "data":
      result["data"] = data[::-1]
    elif lost != "held":
      result[lost] ^= 1
    with pytest.raises(CaptureError, match=r"drain response|drain payload|matching checked parent"):
      pipe.check(36, [] if lost == "held" else [result], tags)


@pytest.mark.parametrize("n", [2, 3])
def test_only_actual_edge_sets_count_even_if_both_windows_overlap(n: int) -> None:
  a = _chain(0, 0, n)
  b = _chain(1, 0, n) if n == 2 else _chain(0, 1, n)
  _parent(a, "mac", 12)
  _parent(b, "mac", 12 if n == 2 else 14)
  a.macs = {35: 32, 37: 32}
  b.macs = {36: 32, 38: 32}
  if n == 2:
    assert _intersection([a], n) == []
  with pytest.raises(CaptureError, match="no same-DUT-edge"):
    _intersection([a, b], n)
  b.macs[37] = 16
  hits = _intersection([a, b], n)
  assert [h["edge"] for h in hits] == [37]
  assert [item["valid_lanes"] for item in hits[0]["instances"]] == [32, 16]


def test_quad_cross_task_work_need_not_include_both_pairs_at_once() -> None:
  chains = [_chain(ctx, slot, 4) for ctx in (0, 1) for slot in (0, 1)]
  a, b, c, d = chains
  a.macs = {11: 32, 12: 16}
  b.macs = {11: 32}
  c.macs = {13: 32}
  d.macs = {12: 32, 13: 16}
  rows = [{"edge": e, "instance": p} for e in range(11, 14) for p in (3, 0, 2, 1)]
  quad: dict = {}
  hits = _quad_intersection(rows, chains, quad)
  assert quad == {"by_context": {0: [11], 1: [13]}, "all_four": []}
  assert [hit["edge"] for hit in hits] == [12]
  assert [(i["instance"], i["line"]) for i in hits[0]["instances"]] == [(3, 6), (2, 8)]
  b.macs[12] = c.macs[12] = 16
  hits = _quad_intersection(rows, chains, quad)
  assert quad["all_four"] == [12]
  assert {i["line"] for i in hits[0]["instances"]} == {6, 7, 8, 9}
  assert [h["edge"] for h in _quad_intersection(rows, [c, d], quad)] == [12, 13]
  assert quad["all_four"] == []


def test_quad_cannot_stitch_serial_tasks_or_substitute_a_peer_for_own_pair() -> None:
  chains = [_chain(ctx, slot, 4) for ctx in (0, 1) for slot in (0, 1)]
  for chain, edge in zip(chains, (11, 11, 12, 12), strict=True):
    chain.macs[edge] = 32
  with pytest.raises(CaptureError, match="cross-Task"):
    _quad_intersection([], chains, {})
  chains[1].macs = {12: 32}
  for scope in (chains[:2], chains):
    with pytest.raises(CaptureError, match="same-Task"):
      _quad_intersection([], scope, {})
  with pytest.raises(CaptureError, match="private physical"):
    _quad_intersection([], [chains[0], chains[0], *chains[2:]], {})


def _quad_drain_phases() -> tuple[dict, Parent, Parent]:
  """Two Contexts on instances (0, 1) and (2, 3); the earliest drain sits in chain 1."""
  phases, drains = {}, []
  for ctx, routes in enumerate(((0, 1), (2, 3))):
    chains = {}
    for slot in (0, 1):
      grant = PhaseGrant(TaskKey(1, 1, ctx, ctx), ContextKey(0, ctx, 7), 9, 5, routes)
      chains[slot] = Chain(ChainBinding(grant, slot, 1, slot, 0, routes[slot]), {"action": 3 + slot})
      drains.append(_parent(chains[slot], "drain", 101 + 10 * ctx + slot, 0))
    phases[ctx] = SimpleNamespace(chains=chains)
  for parent, accepted in zip(drains, (40, 30, 50, 60), strict=True):
    parent.accepted, parent.delivered = accepted, 150
  return phases, drains[1], drains[2]


def _quad_rows(*items: tuple[int, int, str, int | None]) -> list[dict]:
  rows: list[dict] = [
    {"edge": edge, "instance": p, "owner": {"ctx_slot": p // 2}, "pipeline": [], "compute": [], "D": []}
    for edge in range(1, 201)
    for p in range(4)
  ]
  for edge, instance, stage, tag in items:
    rows[(edge - 1) * 4 + instance]["pipeline"].append({"stage": stage, "tag": tag, "child": 0})
  return rows


def test_quad_hold_follows_the_first_drain_of_either_chain_and_spares_the_peer() -> None:
  phases, victim, peer = _quad_drain_phases()
  rows = _quad_rows(
    *[(edge, 1, "drain_hold", victim.tag) for edge in range(40, 104)], (104, 1, "drain", victim.tag)
  )
  rows[40 * 4 + 2]["compute"] = [{}]
  inject: dict = {"kind": "hold_drain", "ctx": 0, "action": 4, "operand": victim.matrix.op_seq, "hold": 64}
  hold = _quad_hold(rows, phases, inject)
  assert (hold["instance"], hold["first"], hold["last"], hold["accepted"]) == (1, 40, 103, 104)
  assert hold["peer_progress"] == {
    "edge": 41, "ctx_slot": 1, "instance": 2, "stage": "compute", "line": 164
  }
  for field, value in (("ctx", 1), ("action", 3), ("operand", inject["operand"] + 1), ("hold", 63)):
    with pytest.raises(CaptureError, match="drain hold differs"):
      _quad_hold(rows, phases, inject | {field: value})
  with pytest.raises(CaptureError, match="peer drain held"):
    _quad_hold(_quad_rows((45, 2, "drain_hold", peer.tag)), phases, inject)
  quiet = deepcopy(rows)
  quiet[40 * 4 + 2]["compute"] = []
  with pytest.raises(CaptureError, match="no independent peer progress"):
    _quad_hold(quiet, phases, inject)
  peer.accepted = victim.accepted
  with pytest.raises(CaptureError, match="drain hold differs"):
    _quad_hold(rows, phases, inject)


def _quad_mutations(rows: list[dict], positive: dict, reject) -> None:
  tasks = positive["tasks"]
  hold = positive["quad"].get("hold")
  if hold:
    for offset, name, reason in (
      (0, "short_hold", "scheduled release"),
      (1, "lost_pending_child", "held drain response disappeared"),
      (2, "changed_held_payload", "drain payload"),
    ):
      i = next(
        j for j, r in enumerate(rows)
        if r["edge"] == hold["first"] + offset and r["instance"] == hold["instance"]
      )
      changed = deepcopy(rows[i])
      item = next(e for e in changed["pipeline"] if e["stage"] == "drain_hold")
      if offset == 2:
        item["data"][0] ^= 1
      else:
        changed["pipeline"].remove(item)
      reject(name, {i: changed}, reason=reason)
    keys = ("kind", "ctx", "action", "operand", "hold")
    for field, value in (
      ("kind", "operand_hold"),
      ("ctx", 1 - hold["ctx"]),
      ("action", hold["action"] + 1),
      ("operand", hold["operand"] + 1),
      ("hold", hold["hold"] + 1),
    ):
      alien = {k: hold[k] for k in keys} | {field: value}
      reject(f"alien_hold_{field}", {0: rows[0]}, inject=alien, reason="drain hold differs")
    return

  if len(tasks) == 1:
    i = next(
      j for j, r in enumerate(rows)
      if (v := r.get("vector")) and v["stage"] == "response" and not v["write"]
    )
    changed = deepcopy(rows[i])
    changed["vector"]["data"][0] ^= 1
    reject("wrong_w4_operand", {i: changed}, reason="wrong response data")
    return

  # The physical lane is fixed by the fault, not its owner, slot or chain.
  i = next(j for j, r in enumerate(rows) if r["instance"] == 3 and r["compute"])
  reject("missing_fourth_lane", {i: rows[i]}, omit_lane=True, reason="incomplete physical edge window")
  ctx = rows[i]["owner"]["ctx_slot"]
  peer = tasks[1 - ctx]
  reject("borrowed_owner", {i: rows[i] | {"owner": peer["owner"]}}, reason="grant owner")
  k = next(
    j for j, r in enumerate(rows)
    if any(e["stage"] == "e2" and e["instance_mask"] == 8 for e in r.get("frontend", ()))
  )
  changed = deepcopy(rows[k])
  grant = next(e for e in changed["frontend"] if e["stage"] == "e2" and e["instance_mask"] == 8)
  grant["instance_mask"] = 1 << (3 & 1)
  reject("folded_instance_3", {k: changed}, reason="unauthorized E2")
  k = next(j for j, r in enumerate(rows) if r.get("commit_mask", 0) & 8)
  reject(
    "missing_fourth_commit",
    {k: rows[k] | {"commit_mask": rows[k]["commit_mask"] & 7}},
    reason="missing simultaneous commit",
  )
  k = next(j for j, r in enumerate(rows) if r["instance"] == 3 and r["D"])
  row = rows[k]
  d = row["D"][0]
  reject("early_am_free", {k: row | {"bank_live": 0}}, reason="physical AM lifetime")
  reject(
    "wrong_d_bank",
    {k: row | {"D": [d | {"am_bank": 1 - d["am_bank"]}]}},
    reason="active drain identity",
  )

  def response(owner: int) -> tuple[int, dict]:
    chain = next(c for c in tasks[owner]["chains"] if c["logical_chain"] == d["logical_chain"])
    tag = next(p["tag"] for p in chain["parents"] if p["drain_row"] == d["row"])
    return next(
      (j, e) for j, r in enumerate(rows) for e in r["pipeline"]
      if e["tag"] == tag and e["stage"] == "drain" and e["child"] == 0
    )

  k, original = response(ctx)
  other, borrowed = response(1 - ctx)
  changed = rows[k] | {"pipeline": [borrowed if e is original else e for e in rows[k]["pipeline"]]}
  reject(
    "borrowed_drain",
    {k: changed},
    reason="without matching checked parent",
    peer_line=other + 2,
    original_tag=original["tag"],
    borrowed_tag=borrowed["tag"],
  )
  # One Task may legitimately raise no VME flags. Exercise the high flag
  # bits only on a launch in which a nonzero physical delta was present.
  flag_row = next((j for j, r in enumerate(rows) if r.get("flag_mask", 0) & 0xF000), None)
  if flag_row is not None:
    reject(
      "truncated_fourth_flags",
      {flag_row: rows[flag_row] | {"flag_mask": rows[flag_row]["flag_mask"] & 0xFFF}},
      reason="missing simultaneous commit or flag lane",
    )


def regrade_mutations(rows: list[dict], window: dict, **kwargs) -> dict:
  """Mutate one obligation at a time without altering source captures or retirements."""
  return _mutations(rows, window, check_multi(rows, window, **kwargs), **kwargs)


def _mutations(rows: list[dict], window: dict, positive: dict, **kwargs) -> dict:
  quad = positive.get("quad")
  shared = positive["common_mac_edges"]
  if not shared:
    raise ValueError("need a genuine multi-instance MAC intersection")
  concurrent = shared[0]["edge"]
  returns = positive["simultaneous_returns"]
  commits = [r["edge"] for r in returns if r["commit_mask"].bit_count() >= 2]
  flags = [r["edge"] for r in returns if r["flag_instances"].bit_count() >= 2]
  evidence = {}
  attempt = rows.copy()

  def reject(
    name: str,
    changes: dict[int, dict],
    *,
    reason: str = "",
    omit_lane: bool = False,
    inject: dict | None = None,
    **details,
  ) -> None:
    index = next(iter(changes))
    changed = changes[index]
    for i, replacement in changes.items():
      attempt[i] = replacement
    try:
      candidate = [r for r in rows if r["instance"] != changed["instance"]] if omit_lane else attempt
      check_multi(candidate, window, **(kwargs if inject is None else kwargs | {"injection": inject}))
    except CaptureError as exc:
      if exc.verdict not in ("FAIL", "INCOMPLETE"):
        raise
      expected = "INCOMPLETE" if omit_lane else "FAIL"
      if reason and (exc.verdict != expected or reason not in str(exc)):
        raise AssertionError(f"{name} failed for the wrong reason: {exc}") from exc
      evidence[name] = {"edge": changed["edge"], "instance": changed["instance"], "reason": str(exc)}
      if quad is not None:
        evidence[name]["line"] = index + 2
      evidence[name].update(details)
    else:
      raise AssertionError(f"real-row mutation survived: {name}")
    finally:
      for i in changes:
        attempt[i] = rows[i]

  result = {
    "run": rows[0]["run"],
    "common_mac_edges": len(shared),
    "simultaneous_commit_edges": commits,
    "simultaneous_flag_edges": flags,
    "rejected": evidence,
  }
  if quad is not None:
    _quad_mutations(rows, positive, reject)
    return result | {"quad": quad}

  def change(name: str, field: str, stage: str, key: str = "", bit: int = 0, edge: int | None = None):
    for i, row in enumerate(rows):
      if edge is not None and edge != row["edge"]:
        continue
      for j, event in enumerate(row.get(field, ())):
        if event["token_kind" if field == "terminal" else "stage"] != stage:
          continue
        if key == "drain_row" and event["class"] != 6:
          continue
        changed = deepcopy(row)
        if key:
          changed[field][j][key] ^= 1 << bit
        else:
          changed[field].pop(j)
        reject(name, {i: changed})
        return
    raise AssertionError(f"missing genuine source for {name}")

  change("missing_e2", "frontend", "e2")
  change("foreign_pc", "frontend", "e2", "pc", 2)
  change("wrong_operation", "frontend", "e2", "operation")
  change("misrouted_parent", "frontend", "e2", "instance_mask")
  change("wrong_generation", "frontend", "e2", "tag", 45)
  change("wrong_mode", "frontend", "mode", "mtype")
  change("wrong_drain_mt", "frontend", "mode", "drain_row", 29)
  change("wrong_drain_row", "frontend", "mode", "drain_row")
  change("wrong_drain_pattern", "frontend", "mode", "drain_row", 24)
  change("missing_dispatch", "pipeline", "rs_push")
  change("missing_pe", "compute", "bf16_pe_accept", edge=concurrent)
  change("other_rob_slot", "compute", "bf16_pe_accept", "tag", 1, concurrent)
  change("wrong_mask", "compute", "bf16_pe_accept", "mask", 0, concurrent)
  change("lost_settlement", "pipeline", "settle", edge=commits[0] if commits else None)
  change("missing_flags", "pipeline", "flags", edge=flags[0] if flags else None)
  change("wrong_drain_child", "pipeline", "writeback", "rob_key", 1)
  change("wrong_drain_parent", "pipeline", "drain", "tag", 1)
  change("wrong_response_child", "pipeline", "drain", "child")
  change("wrong_response_rob", "pipeline", "drain", "rob_key", 1)
  change("wrong_response_last", "pipeline", "drain", "last")
  change("wrong_e2_bank", "frontend", "e2", "am_bank")
  change("wrong_rs_transaction", "pipeline", "rs_pop", "move_key")
  change("missing_drain_retirement", "frontend", "rv_done")
  change("wrong_terminal", "terminal", "w6_store", "incarnation")
  change("missing_stop", "closure", "stop")
  change("wrong_stop_owner", "closure", "stop", "op_seq")
  change("missing_local_credit", "closure", "task_clear")
  change("unreclaimed_frame", "closure", "task_finish", "local_reclaimed")
  change("missing_w6_apply", "closure", "w6", "apply")
  for name, stage, flag in (
    ("lost_final_store", "task_drain", _VISIBLE),
    ("premature_reuse", "task_finish", _REUSE),
  ):
    i = next(i for i, row in enumerate(rows) if any(e["stage"] == stage for e in row.get("closure", ())))
    mutated = deepcopy(rows[i])
    events = mutated["closure"]
    ctx = next(e["owner"]["ctx_slot"] for e in events if e["stage"] == stage)
    state = next(e for e in events if e["stage"] == "state" and e["ctx_slot"] == ctx)
    state["flags"] ^= flag
    reject(name, {i: mutated}, reason="premature finish/reuse")
  i = next(i for i, r in enumerate(rows) if r["D"])
  row = rows[i]
  word = row["D"][0]
  handshake = "MT-to-staging handshake"
  reject("missing_d", {i: row | {"D": []}}, reason=handshake)
  reject("double_d", {i: row | {"D": [word, word]}}, reason=handshake)
  reject("false_d_backpressure", {i: row | {"d_ready": 0}}, reason=handshake)
  # Even changing the handshake too cannot conceal a missing or replayed
  # column. The reader services a row monotonically, but may interleave rows.
  reject("missing_d_column", {i: row | {"D": [], "d_valid": 0}}, reason="D column")
  j = next(
    j
    for j in range(i + 1, len(rows))
    if rows[j]["instance"] == row["instance"]
    and rows[j]["D"]
    and rows[j]["D"][0]["row"] == word["row"]
  )
  reject("duplicate_d_column", {j: rows[j] | {"D": [word]}}, reason="D column")
  for key in ("am_bank", "move_key", "logical_chain", "row", "column", "row_beat", "data"):
    reason = "D column" if key in ("row", "column", "row_beat") else "active drain identity"
    if key == "data":
      reason = "drain payload"
    bad_word = word | {key: word[key] ^ 1}
    reject(f"wrong_d_{key}", {i: row | {"D": [bad_word]}}, reason=reason)
  reject("early_am_free", {i: row | {"bank_live": 0}}, reason="physical AM lifetime")
  reject(
    "unknown_d_event",
    {i: row | {"D": [word | {"stage": "drain"}]}},
    reason="active drain identity",
  )
  idle = next(j for j, r in enumerate(rows) if r["owner"] is None)
  reject(
    "unowned_d",
    {idle: rows[idle] | {"D": [word], "d_valid": 1, "d_ready": 1}},
    reason="unowned physical work",
  )
  # Replay one authentic, already accepted response on a later empty result port.
  for i, row in enumerate(rows):
    response = next((e for e in row["pipeline"] if e["stage"] == "drain"), None)
    if response is None:
      continue
    j = next(j for j in range(i + 1, len(rows)) if rows[j]["instance"] == row["instance"])
    if any(e["stage"] in ("drain", "drain_hold") for e in rows[j]["pipeline"]):
      continue
    reject(
      "stale_drain_response",
      {j: rows[j] | {"pipeline": [*rows[j]["pipeline"], response]}},
      reason="drain response differs from accepted Zvt request",
    )
    break
  else:
    raise AssertionError("no uncontended result edge after a genuine drain response")
  index = next(i for i, row in enumerate(rows) if row["edge"] == concurrent and row["compute"])
  changed = deepcopy(rows[index])
  changed["owner"]["task_key"]["task_id"] ^= 1
  reject("wrong_task", {index: changed})
  reject("wrong_phase", {index: rows[index] | {"phase_generation": rows[index]["phase_generation"] + 1}})

  n = positive["instances"]
  first = window["first_edge"]

  def tile_index(edge: int) -> int:
    lo = (edge - first) * n
    return next(i for i in range(lo, lo + n) if not rows[i]["instance"])

  # Only move a single real handshake across otherwise empty vector bus
  # cycles. An unrelated request/response ordering error earns no credit.
  def retime_store(early: bool) -> None:
    for ctx, task in positive["tasks"].items():
      for store in task["drain_stores"]:
        if early:
          source, target = store["accepted"], store["rv_done"]
          name, reason = "early_drain_request", "before own row retirement"
        else:
          source, target = store["closed"], store["chain_end"] + 1
          name, reason = "late_drain_response", "before END"
        if any(
          rows[tile_index(e)]["vector"] is not None
          for e in range(min(source, target), max(source, target) + 1)
          if e != source
        ):
          continue
        old, new = tile_index(source), tile_index(target)
        reject(
          name,
          {old: rows[old] | {"vector": None}, new: rows[new] | {"vector": rows[old]["vector"]}},
          reason=reason,
          to_edge=target,
          ctx_slot=ctx,
          logical_chain=store["logical_chain"],
          drain_row=store["drain_row"],
          op_seq=store["op_seq"],
        )
        return
    raise AssertionError("no uncontended measured drain handshake to retime")

  retime_store(True)
  retime_store(False)
  # Relabel both halves with a genuine intervening narrowing sequence.
  # Owner, address, edge and request/response pairing remain unchanged.
  store = next(iter(positive["tasks"].values()))["drain_stores"][0]
  retagged = {}
  for edge in (store["accepted"], store["closed"]):
    i = tile_index(edge)
    retagged[i] = rows[i] | {"vector": rows[i]["vector"] | {"op_seq": store["narrow_seq"]}}
  reject(
    "wrong_drain_store_seq",
    retagged,
    reason="retired vse16.v",
    op_seq=store["op_seq"],
    replaced_by=store["narrow_seq"],
    response_edge=store["closed"],
    address=store["address"],
  )

  # Model an instance-zero-only export, then the stronger loss of both
  # source and delivered flags. Keep the Tile valid mask consistent in both.
  for drop_source in (False, True):
    removed = {"flags", "fpexp"} if drop_source else {"flags"}
    replacements = {}
    for i, row in enumerate(rows):
      if not row["instance"] or not any(e["stage"] in removed for e in row["pipeline"]):
        continue
      replacements[i] = row | {"pipeline": [e for e in row["pipeline"] if e["stage"] not in removed]}
      t = tile_index(row["edge"])
      replacements[t] = rows[t] | {"flag_mask": rows[t]["flag_mask"] & 0xF}
    if not replacements:
      raise AssertionError("no genuine nonzero-instance flags to mute")
    reject(
      "missing_nonzero_flag_source" if drop_source else "muted_nonzero_flags",
      replacements,
      reason="chain flags" if drop_source else "per-block flag delivery",
    )

  # Retain the authentic owner/chain on every intervening edge. Keep all
  # unrelated buses and any peer release intact, including on row zero.
  ctx, task = max(positive["tasks"].items(), key=lambda pair: pair[1]["released"])
  released = task["released"]
  bit = 1 << ctx
  tile = tile_index(released)
  lo = (released - first) * n
  lease = {}
  for r in rows[lo : lo + n]:
    if r["owner"] != task["owner"]:
      continue
    state = {k: r[k] for k in ("owner", "phase_generation", "logical_slot")}
    # Keep each old route visible, but do not replay its one-edge W6 ACK.
    state["chains"] = [
      None if b is None else b | {"terminal_ack": 0, "published": 1} for b in r["chains"]
    ]
    lease[r["instance"]] = state
  for name, target, reason in (
    ("delayed_phase_release", released + 1, "final W6"),
    ("release_after_stop", task["stop_retired"] + 1, "after STOP"),
  ):
    if target > window["status"]["0"]["posedge_count"]:
      raise AssertionError("no retained edge after STOP")
    replacements = {tile: rows[tile] | {"release_mask": rows[tile]["release_mask"] & ~bit}}
    for i in range(lo + n, (target - first + 1) * n):
      row = rows[i]
      p = row["instance"]
      if p and p not in lease:
        continue
      replacement = row | lease.get(p, {})
      if not p:
        replacement["active_mask"] |= bit
        if row["edge"] == target:
          replacement["release_mask"] |= bit
      replacements[i] = replacement
    reject(name, replacements, reason=reason, to_edge=target, ctx_slot=ctx)
  return result


def _quad_admissions(program: Any, pins: tuple[int, ...], window: dict, services: dict) -> None:
  """Reconcile ordered dispatches with W1, irrespective of physical arbitration."""
  from pipeline_validator.cosim.cu_tasks import check_reservation
  from pipeline_validator.cosim.native_vme_dual import collect_dispatches

  tasks = window["admissions"]
  dispatches = collect_dispatches(program.entry)
  expected = [(i, role.context_id) for i, _, role in dispatches]
  actual = [(t["owner"]["task_key"]["dispatch_ordinal"], t["owner"]["ctx_slot"]) for t in tasks]
  if sorted(actual) != expected or tuple(ctx for _, ctx in expected) != pins:
    fail("quad admissions differ from ordered pinned dispatches")
  private = services["private_l2"]
  authorized = {
    (t["owner"]["ctx_slot"], t["owner"]["ctx_generation"], b["binding_id"], b["binding_generation"])
    for t in tasks
    for b in t["bindings"]
  }
  backing = {(b["ctx_slot"], b["ctx_generation"], b["binding_id"], b["generation"]) for b in private}
  if (
    len(private) != len(authorized)
    or len({b["backing_id"] for b in private if b["backing_id"] and b["allocation_id"]}) != len(private)
    or backing != authorized
  ):
    fail("missing or aliased quad private L2 backing")
  capacity = services["capacity"]
  live, closed = capacity["admitted"], capacity["closed"]
  refs = services["program"]["admitted"]
  count = len(tasks)
  pairs = program.target["capabilities"]["task_limit"]
  if (
    len(live) != count
    or len(refs) != count
    or len(live[-1]["holders"]) != count
    or live[-1]["used_pairs"] != pairs * count
    or len({h["txn_id"] for h in live[-1]["holders"]}) != count
    or closed["holders"]
    or closed["used_pairs"]
    or closed["used_terminals"]
    or closed["reserves"] != count
    or closed["releases"] != count
    or services["program"]["releases"] != count
  ):
    fail("incomplete quad W1 or PROGRAM capacity closure")
  setup = program.setup
  for task, snapshot, ref in zip(tasks, live, refs, strict=True):
    owner = task["owner"]
    holders = [h for h in live[-1]["holders"] if h["owner"] == owner and h["state"] == "accepted"]
    if (
      len(holders) != 1
      or ref["owner"] != owner
      or ref["epoch"] != setup.program_epoch
      or ref["slot_address"] != setup.slot_address
      or ref["bytes_served"] != setup.text_bytes
      or not 1 <= ref["refs"] <= count
    ):
      fail("wrong admitted quad owner or PROGRAM pin")
    check_reservation(snapshot, owner, setup, program.target, pairs, holders[0]["txn_id"])


def regrade_run(scenario: Path, dest: Path) -> dict:
  """Read-only regrade. Set PYTHONPATH=.:hardware/coral_nexus/verification/oracle."""
  return _regrade_pair(scenario, dest, reference_only=False)


def _regrade_pair(scenario: Path, dest: Path, *, reference_only: bool) -> dict:
  from cu_scenarios import load_task_case

  from hardware.coral_nexus.verification.contracts.cu_perf_observation_v1 import CONTRACT
  from pipeline_validator.cosim.cu_capture import file_sha256
  from pipeline_validator.cosim.cu_execution import compile_cu
  from pipeline_validator.cosim.cu_plan import MODE_PINS, check_bindings, resolve_plan
  from pipeline_validator.cosim.cu_tasks import check_task_events, task_inputs
  from pipeline_validator.package.binding_ir import H
  from pipeline_validator.package.cu_operand import operand_stream

  doc = yaml.safe_load(scenario.read_bytes())
  root, oracle = resolve_plan(doc)
  config = H / "configs" / f"{doc['target']}.yaml"
  target = yaml.safe_load(config.read_bytes())
  n = target["capabilities"]["physical_instance_count"]
  mode = dest.parent.name
  if mode not in doc["modes"]:
    fail("unscheduled multi-instance launch mode")
  pins = MODE_PINS[mode]
  base = None
  if n == 4 and dest.name != "base":
    if mode != "dual" or dest.name not in ("reversed", "hold"):
      fail("unknown quad cold launch")
    # Rebuild the base before loading the variant, keeping just one dense
    # capture in memory. A report by itself cannot authorize the perturbation.
    base = _regrade_pair(scenario, dest.with_name("base"), reference_only=True)
    if dest.name == "reversed":
      pins = pins[::-1]
  normal, passive = dest / "normal", dest / "passive"
  rows, window = read_pair(normal, passive, instances=n)
  identity = parse_strict((passive / "manifest.json").read_text())
  schedule = identity["scenario"]
  program = compile_cu(root, "A", config, target, 0, pins=pins)
  kernel = program.image.to_dict()["binding_manifest"]["kernels"][0]
  check_bindings(doc, kernel)
  progress = parse_strict((root / program.slot / "cu_progress.json").read_text())
  cases = {c: load_task_case(oracle, doc["case"], c, quad=n == 4) for c in pins}
  inputs = task_inputs(program, cases, kernel)
  services = parse_strict((passive / "services.json").read_text())
  admissions = {
    (a["owner"]["ctx_slot"], a["owner"]["ctx_generation"]): a for a in window["admissions"]
  }
  check_task_events(services["task_events"], admissions)
  edges = file_sha256(passive / "edges.jsonl")
  report = parse_strict((dest / "report.json").read_text())
  digests = {
    str(Path(run) / name): file_sha256(dest / run / name)
    for run in ("normal", "passive")
    for name in ("manifest.json", "window.json", "services.json", "retirements.jsonl")
  }
  if n == 4:
    digests["passive/request.json"] = file_sha256(passive / "request.json")
  if (
    identity["target_sha256"] != file_sha256(config)
    or identity["release_sha256"] != file_sha256(root / "release.yaml")
    or identity["oracle_sha256"] != file_sha256(oracle)
    or identity["inputs_sha256"] != {k: hashlib.sha256(b).hexdigest() for k, b in inputs.items()}
    or schedule["scenario_sha256"] != file_sha256(scenario)
    or schedule["package_hash"] != program.image.package_hash
    or schedule["schedule_sha256"] != program.program.source_hash
    or canonical(schedule["pins"]) != canonical(pins)
    or schedule["mode"] != mode
    or schedule["instances"] != n
    or services != parse_strict((normal / "services.json").read_text())
    or report["edges_sha256"] != edges
    or report["evidence_sha256"] != digests
  ):
    fail("capture, service journal or workload differs from native admission")
  grade = regrade_mutations
  injection = None
  if n == 4:
    _quad_admissions(program, pins, window, services)
    inject = schedule["inject"]
    if base is not None and any(
      identity[k] != base["identity"][k]
      for k in ("library_sha256", "build_sha256", "work_tree_digest", "source")
    ):
      fail("quad control and base do not share the same native build")
    if dest.name == "hold":
      from pipeline_validator.cosim.native_cu import _quad_hold

      if base is None or canonical(inject) != canonical(_quad_hold(base)):
        fail("quad hold differs from the first drain E2 of the authenticated base")
      injection = inject
    elif inject != {}:
      fail("unscheduled quad stimulus")
    bindings = {
      name: {"base_iova": b.base_iova, "size_bytes": b.size_bytes, "permissions": b.permissions}
      for name, b in program.bindings.items()
    }
    if (
      schedule["bindings"] != bindings
      or schedule["case"] != program.release.scenario["name"]
      or schedule["case"] != doc["case"]
      or schedule["slot"] != program.slot
      or schedule["schema"] != doc["schema"]
      or schedule["oracle_source"] != file_sha256(H / "verification/oracle/cu_scenarios.py")
      or identity["program_epoch"] != program.setup.program_epoch
      or identity["residency"] != "cold"
      or identity["observation_contract_sha256"] != file_sha256(CONTRACT)
      or identity["numeric_profile_sha256"] != file_sha256(H / "protocol/w3_numeric_profile_v1.yaml")
      or identity["elf_sha256"] != {s: file_sha256(root / s / "image.elf") for s in ("A", "B")}
      or report["verdict"] != "PASS"
      or report["inject"] != inject
      or report["admissions"] != window["admissions"]
      or report["flags"] != window["flags"]
      or report["outputs"] != window["outputs"]
      or report["retirement_identity_sha256"] != services["retirement_identity_sha256"]
      or report["retirements"] != services["retirements"]
      or services["retirements"] != len(pins) * sum(progress["effective_forms"].values())
      or services["cycles"] != window["group_end_cycle"]
      or report["cycles"] != services["cycles"]
      or report["withheld"] != services["withheld"]
      or any(services[k] for k in ("delays", "withheld", "faults", "residual_pending", "unclosed"))
    ):
      fail("quad schedule, workload or closed service transcript differs from native capture")
  elif operand_stream(kernel["setup_policy"]):
    from hardware.coral_nexus.verification.checkers.test_cu_pipeline_check import regrade_pipeline
    from pipeline_validator.cosim.native_cu import _stimuli

    expected = dict(_stimuli(doc, kernel, mode))[dest.name]
    inject = schedule["inject"]
    if expected.get("kind") == "overlap":
      # check_multi derives the target op_seq afresh from the admitted ELF.
      expected["operand"] = inject["operand"]
    if (
      inject != expected
      or mode not in doc["modes"]
      or report["inject"] != inject
      or report["admissions"] != window["admissions"]
      or report["retirement_identity_sha256"] != services["retirement_identity_sha256"]
      or schedule["case"] != doc["case"]
      or schedule["slot"] != program.slot
      or identity["program_epoch"] != program.setup.program_epoch
    ):
      fail("stream stimulus or admission differs from the sealed run")
    injection = inject | {"delays": services["delays"], "withheld": services["withheld"]}
    grade = regrade_pipeline
  args: dict[str, Any] = {
    "instances": n,
    "programs": dict.fromkeys(pins, program),
    "kernels": dict.fromkeys(pins, kernel),
    "cases": cases,
    "progress": dict.fromkeys(pins, progress),
    "external": services["requests"],
    "retirements": passive / "retirements.jsonl",
    "injection": injection,
  }
  if n == 4:
    positive = check_multi(rows, window, **args)
    if (
      canonical(positive) != canonical(report["witnesses"])
      or positive["quad"]["retirement_identity_sha256"] != services["retirement_identity_sha256"]
    ):
      fail("published witnesses or retirement identity differ from authenticated capture")
    observed = report | {"witnesses": positive}
    if reference_only:
      return observed | {"identity": identity}
    if base is not None:
      from pipeline_validator.cosim.native_cu import _compare_quad

      _compare_quad(base, observed, dest.name)
    result = _mutations(rows, window, positive, **args)
    if base is not None:
      result["base_edges_sha256"] = base["edges_sha256"]
  else:
    result = grade(rows, window, **args)
  return result | {"edges_sha256": edges, "retirements_sha256": file_sha256(passive / "retirements.jsonl")}
