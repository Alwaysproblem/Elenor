"""Consumer-level perturbations of a small cold-run check_n1 result and its wire peer."""

from __future__ import annotations

import json

import pytest

from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError
from hardware.coral_nexus.verification.checkers.cu_execution_check import (
  _pe_masks,
  _r5_waits,
  _store_masks,
  _visible_stores,
  check_execution,
)
from hardware.coral_nexus.verification.checkers.cu_reuse_check import _handoff


def _sample(blocks: int = 1, *, inplace: bool = False, refetch: bool = False, ctx: int = 0) -> dict:
  # Two tiny rows per matrix operand. As on the real bus, two Y half-stores
  # present the same aligned vector span; the wire carries the logical bytes.
  task = dict.fromkeys(
    ("launch_generation", "root_launch_generation", "dispatch_ordinal", "task_id", "context_handle"), 5
  )
  owner = {"tile_id": 0, "ctx_slot": ctx, "ctx_generation": 4, "task_key": task}
  views: list[dict] = []
  bindings: list[dict] = []
  regions: list[dict] = []
  ins: list[dict] = []
  outs: list[dict] = []
  operands = [("A", 0, 64 * blocks), ("B", 128, 64 * blocks)] if blocks else [("X", 0, 32)]
  y = bytes(range(32 * max(1, blocks)))
  for i, (name, start, size) in enumerate([*operands, ("Y", 256, len(y))]):
    incoming = name != "Y"
    views.append(
      {
        "desc_index": i,
        "binding_id": 10 + i,
        "binding_generation": 7,
        "dir_in": int(incoming),
        "readable": int(incoming),
        "writable": int(not incoming),
        "frame_offset": start,
        "binding_offset": 0,
        "bytes": size,
      }
    )
    bindings.append({"name": name, "access": "r" if incoming else "w", "byte_length": size})
    regions.append(
      {"name": name, "kind": "input" if incoming else "output", "offset": start, "size_bytes": size}
    )
    (ins if incoming else outs).append({"actual_view": name})
  if blocks and not inplace:
    regions.append({"name": "C", "kind": "scratch", "offset": 384, "size_bytes": 32})
  regions.append({"name": "W", "kind": "scratch", "offset": 512, "size_bytes": 96})
  rules: list[dict] = []
  counts: dict[str, int] = {}
  actions: list[dict] = []
  vectors: list[dict] = []
  external: list[dict] = []
  helpers: list[dict] = []
  macs: list[int] = []

  def action(index: int, edge: int, published: int, kind: str, **extra) -> dict:
    if index == len(rules):
      rules.append(dict(kind=kind, event=index, **extra))
    counts[str(index)] = counts.get(str(index), 0) + 1
    a = {
      "stage": "submit" if kind == "move" else kind + "_open",
      "move_key": len(actions),
      "op_seq": edge,
      "action": index,
      "logical_slot": index,
      "incarnation": counts[str(index)],
      "owner": owner,
      "frame_generation": 3,
      "accepted": edge,
      "published": published,
      "terminal_state": "done",
    }
    actions.append(a)
    return a

  def move(index: int, edge: int, operand: int, part: int = 0) -> None:
    view = views[operand]
    incoming = view["dir_in"]
    size = view["bytes"] // (blocks or 2)
    off = part * size
    frame = view["frame_offset"] + off
    a = action(
      index,
      edge,
      edge + 9,
      "move",
      binding=operand,
      carrier="static_index" if blocks else "dynamic_range",
      direction="l2_to_frame" if incoming else "frame_to_l2",
      frame_offset=frame if blocks else view["frame_offset"],
      l2_offset=off if blocks else 0,
      byte_length=size if blocks else view["bytes"],
    )
    beat = edge + (4 if incoming else 2)
    txn = 100 + len(external)
    span = {"frame_offset": frame, "l2_offset": off, "length": size}
    leg = dict(
      **span,
      segment=txn,
      beats=[beat, beat + 1] if size > 32 else [beat],
      remote_req=edge + (1 if incoming else 5),
      remote_ack=edge + 7,
    )
    a.update(
      **span,
      binding=view["binding_id"],
      binding_generation=7,
      inbound=incoming,
      terminal=edge + 8,
      legs=[leg],
    )
    external.append(
      {
        "tile_id": 0,
        "ctx_slot": ctx,
        "ctx_generation": 4,
        "txn_id": txn,
        "slice_id": 0,
        "slice_count": 1,
        "arena_alloc_gen": 3,
        "scope_epoch": 0,
        "binding_id": 10 + operand,
        "binding_generation": 7,
        "mem_op": 1 - incoming,
        "binding_offset": off,
        "length": size,
        "payload_hex": "" if incoming else y[off : off + size].hex(),
      }
    )

  def vector(edge: int, offset: int, write: int = 0) -> None:
    vectors.append(
      {
        "accepted": edge,
        "closed": edge + 2,
        "address": 4096 + offset,
        "length": 32,
        "write": write,
        "op_seq": edge,
      }
    )

  if blocks:
    move(0, 1, 0)
    move(1, 11, 1)
    for b in range(blocks):
      t = 100 * b
      action(2, t + 21, t + 23, "phase")
      action(3, t + 24, t + 97, "chain")
      vector(t + 26, b * 64)
      vector(t + 29, 128 + b * 64)
      if b == 0 and blocks == 2:
        move(4, 30, 0, 1)
        move(5, 44, 1, 1)
        if refetch:
          move(0, 67, 0)
          helpers.append({"stage": "order_wait", "op_seq": 67, "action": 0, "edge": 65})
      if b == 1:
        move(6, 132, 2)
      vector(t + 64, b * 64 + 32)
      vector(t + 68, 128 + b * 64 + 32)
      macs.extend(t + edge for edge in (33, 34, 38, 53, 76))
      vector(t + 80, 256 + 32 * b if inplace else 384, 1)
      vector(t + 102, 512)
      vector(t + 105, 256 + 32 * b, 1)
      vector(t + 110, 544)
      vector(t + 113, 256 + 32 * b, 1)
    move(len(rules), 100 * blocks + 20, 2, blocks - 1)
  else:
    for b in range(2):
      move(0, 40 * b + 1, 0, b)
      vector(40 * b + 11, 512)
      vector(40 * b + 14, 256, 1)
      move(1, 40 * b + 18, 1, b)
  signals = [{"owner": owner, "index": i, "edge": edge} for i, edge in enumerate((99, 250))]
  return {
    "facts": {
      "frame_bases": {ctx: 4096},
      "actions": actions,
      "helpers": helpers,
      "vectors": vectors,
      "phases": signals,
      "mac_edges": {ctx: macs},
    },
    "admission": {"owner": owner, "frame_generation": 3, "bindings": views},
    "kernel": {
      "ins": ins,
      "outs": outs,
      "frame_envelope": {"regions": regions},
      "setup_policy": {"actions": rules, "bindings": bindings},
    },
    "incarnations": counts,
    "blocks": blocks,
    "inplace": inplace,
    "outputs": {"Y": y},
    "external": external,
  }


def test_affine_uses_the_admitted_context_one_frame_and_wire_identity() -> None:
  result = check_execution(**_sample(0, ctx=1))
  assert [r["ctx_slot"] for r in result["requests"]] == [1, 1, 1, 1]
  assert result["blocks"][1]["postprocessing"][0]["store"]["offset"] == 256


def test_pingpong_reports_only_actual_bank_and_pe_intersections() -> None:
  result = json.loads(json.dumps(check_execution(**_sample(2, refetch=True))))
  assert result["overlap"] == {
    "inbound": [{"edge": 34, "compute_block": 0, "move_block": 1, "segment": 102}],
    "outbound": [{"edge": 134, "compute_block": 1, "move_block": 0, "segment": 105}],
  }
  assert result["moves"][4]["order_wait_edges"] == [65]
  assert result["blocks"][0]["operands"][0]["reads"][-1]["closed"] == 66
  assert [r["binding_offset"] for r in result["requests"] if r["mem_op"]] == [0, 32]


@pytest.mark.parametrize("bad", ["extra_writer", "extra_reader", "duplicate"])
def test_local_reuse_never_donates_l2_authority(bad: str) -> None:
  case = _sample(2, refetch=True)
  views = case["admission"]["bindings"]
  if bad == "duplicate":
    views.append(dict(views[0]))
  elif bad == "extra_writer":
    views[0]["writable"] = 1
  else:
    views[-1]["readable"] = 1
  error = "descriptor set differs" if bad == "duplicate" else "binding permissions differ"
  with pytest.raises(CaptureError, match=f"FAIL: W1 {error}"):
    check_execution(**case)


@pytest.mark.parametrize("offset", [0, 2, 16])
def test_scratch_waits_for_all_intersecting_readers_not_adjacent_bytes(offset: int) -> None:
  # One ingress covers both rows. The old reader at [16,32) is slow; it
  # blocks a store crossing byte 16 even if a newer read has already closed.
  rows = [(2, 16, 16, 10, 30), (3, 0, 32, 13, 18), (4, offset, 16, 20, 34), (5, offset, 16, 36, 39)]
  accesses = {}
  for seq, addr, size, accepted, closed in rows:
    accesses[seq] = dict(
      seq=seq, offset=addr, byte_length=size, pc=4 * (seq - 1), accepted=accepted, closed=closed,
      beats=[{"written": 33} if seq == 4 else {}],
    )

  def spec(seq):
    return {k: accesses[seq][k] for k in ("seq", "offset", "byte_length")}

  prior = [spec(3)] if not offset else [spec(2), spec(3)]
  plan = dict(
    offset=offset, byte_length=16, pc_begin=12, pc_end=20,
    prior_reads=prior, stores=[spec(4)], reads=[spec(5)],
  )
  move = dict(op_seq=0, inbound=True, frame_offset=0, length=32, accepted=1, published=6, move_key=1)

  def replay():
    return _handoff(plan, {s: a for s, a in accesses.items() if offset or s != 2}, [move], {})

  if offset:
    for edge in (20, 30):
      accesses[4]["accepted"] = edge
      with pytest.raises(CaptureError, match="last overlapping read response"):
        replay()
    accesses[4]["accepted"] = 31
  assert replay()["first_store_accepted"] == (31 if offset else 20)
  accesses[5]["accepted"] = 34
  with pytest.raises(CaptureError, match="preceding overlapping write"):
    replay()


@pytest.mark.parametrize(("hole", "direction"), [(34, "inbound"), (134, "outbound")])
def test_an_idle_hole_in_the_mac_window_does_not_count(hole: int, direction: str) -> None:
  case = _sample(2)
  case["facts"]["mac_edges"][0].remove(hole)
  with pytest.raises(CaptureError, match=f"INCOMPLETE: no {direction} bank beat"):
    check_execution(**case)


def test_refetch_wait_does_not_prove_last_old_read_returned() -> None:
  case = _sample(2, refetch=True)
  case["facts"]["vectors"][2]["closed"] = 68
  with pytest.raises(CaptureError, match=r"FAIL: .*WAR"):
    check_execution(**case)


def test_duplicate_submit_with_fresh_tag_and_new_incarnation() -> None:
  case = _sample(2, refetch=True)
  case["incarnations"]["0"] = 1
  with pytest.raises(CaptureError, match=r"FAIL: .*incarnation"):
    check_execution(**case)


def test_inplace_intermediate_write_cannot_hide_behind_correct_y() -> None:
  case = _sample(inplace=True)
  assert check_execution(**case)["blocks"][0]["drain_stores"][0]["offset"] == 256
  req = case["external"][-1]
  case["external"].insert(-1, {**req, "txn_id": 800, "payload_hex": "ff" * req["length"]})
  with pytest.raises(CaptureError, match=r"FAIL: .*unaccounted"):
    check_execution(**case)


@pytest.mark.parametrize(
  "field",
  [
    "ctx_slot",
    "ctx_generation",
    "arena_alloc_gen",
    "binding_id",
    "binding_generation",
    "binding_offset",
    "length",
    "txn_id",
    "mem_op",
  ],
)
def test_wire_frame_must_match_the_actual_segment(field: str) -> None:
  case = _sample(2)
  case["external"][-1][field] += 1
  with pytest.raises(CaptureError, match=r"FAIL: .*MEM_REQ"):
    check_execution(**case)


def test_wire_payload_is_checked_at_its_own_binding_offset() -> None:
  case = _sample(2)
  case["external"][-1]["payload_hex"] = case["external"][-2]["payload_hex"]
  with pytest.raises(CaptureError, match=r"FAIL: .*payload"):
    check_execution(**case)


def test_reordered_wire_frames_do_not_match_even_if_all_ids_are_present() -> None:
  case = _sample()
  case["external"].reverse()
  with pytest.raises(CaptureError, match=r"FAIL: .*txn_id"):
    check_execution(**case)


def test_lost_request_is_incomplete_not_a_clean_run() -> None:
  case = _sample()
  case["external"].pop()
  with pytest.raises(CaptureError, match="INCOMPLETE: missing external"):
    check_execution(**case)


def test_affine_dynamic_ranges_cannot_repeat_first_destination() -> None:
  case = _sample(0)
  assert [m["l2_offset"] for m in check_execution(**case)["moves"]] == [0, 0, 16, 16]
  case["facts"]["actions"][-1]["l2_offset"] = 0
  with pytest.raises(CaptureError, match=r"FAIL: .*subrange"):
    check_execution(**case)


def test_matrix_input_read_not_just_mac_must_follow_publication() -> None:
  case = _sample()
  case["facts"]["actions"][1].update(terminal=29, published=30)
  with pytest.raises(CaptureError, match="FAIL: operand consumed"):
    check_execution(**case)


def test_c_drain_does_not_substitute_for_final_y_store() -> None:
  case = _sample(inplace=True)
  case["facts"]["vectors"].pop()
  with pytest.raises(CaptureError, match="INCOMPLETE: missing Y store"):
    check_execution(**case)


def test_mover_must_wait_for_store_response_not_just_issue() -> None:
  case = _sample()
  case["facts"]["vectors"][-1]["closed"] = 121
  with pytest.raises(CaptureError, match=r"FAIL: .*RAW"):
    check_execution(**case)


def test_output_ready_waits_for_last_terminal_not_local_bank_read() -> None:
  case = _sample()
  case["facts"]["phases"][1]["edge"] = 127
  with pytest.raises(CaptureError, match=r"FAIL: .*OUTPUT_READY"):
    check_execution(**case)


@pytest.mark.parametrize("parked", [False, True])
def test_r5_wait_joins_by_incarnation_not_same_edge_serialization(parked):
  action = _sample(0)["facts"]["actions"][0]
  edge = action["published"]
  key = {
    "tile_id": 0,
    "ctx_slot": 0,
    "ctx_generation": 4,
    "frame_generation": 3,
    "logical_slot": 0,
    "incarnation": 1,
    "scope": 0,
  }
  release = dict(key, stage="wait_release", ok=1)
  wait = dict(key, stage="wait", ok=int(not parked), park=int(parked), fail=0)
  terminal = dict(key, stage="w6", move_key=0, apply=1, error_code=0)
  rows = [
    {"edge": edge - 1, "closure": [wait] if parked else []},
    {"edge": edge, "closure": [release, terminal] if parked else [release, terminal, wait]},
  ]
  assert _r5_waits(rows, [action], {}) == {0: edge}
  release["incarnation"] += 1
  with pytest.raises(CaptureError, match="generation"):
    _r5_waits(rows, [action], {})
  release["incarnation"] -= 1
  rows[1]["closure"].remove(release)
  rows[0]["closure"].append(release)
  with pytest.raises(CaptureError, match="premature"):
    _r5_waits(rows, [action], {})


def test_packed_store_requires_both_real_responses_and_exact_byte_enables():
  # The second 11-column row straddles a 32-byte line. Both halves must be visible.
  move = {"frame_offset": 0, "length": 264, "accepted": 50}
  proof = {"l2_offset": 0, "runs": [
    {"vector_store": True, "store_seq": 15, "l2_offset": 22, "byte_length": 22}
  ]}
  start = dict(op_seq=14, write=1, accepted=20, closed=30, address=4096, length=32)
  end = dict(start, accepted=32, closed=40, address=4128)
  assert _visible_stores(move, proof, [start, end], 4096, 90) == 40
  with pytest.raises(CaptureError, match="missing visible"):
    _visible_stores(move, proof, [start, dict(end, op_seq=13)], 4096, 90)
  plan = [{"seq": 15, "pc": 40, "frame_offset": 22, "byte_length": 22}]
  first = dict(ctx_slot=1, ctx_generation=3, op_seq=14, pc=40, addr=4096, enables=((1 << 10) - 1) << 22)
  second = dict(first, addr=4128, enables=(1 << 12) - 1)
  _store_masks([first, second], plan, {1: 4096}, {1: 3}, 0)
  for dirty in (first["enables"] | 1 << 21, first["enables"] ^ 1 << 22):
    with pytest.raises(CaptureError, match="Frame store"):
      _store_masks([dict(first, enables=dirty), second], plan, {1: 4096}, {1: 3}, 0)


def test_tk1_inactive_half_cannot_substitute_for_active_bytes():
  progress = {"mac_steps": [{"seq": 1, "chain": 0, "tk": 1}]}
  policy = {"chains": [{"m": 12, "n": 11}]}
  owner = _sample()["admission"]["owner"]
  beats = []
  for block in range(4):
    cols = 3 if block % 2 else 8
    half = sum(3 << (4 * i) for i in range(cols))
    for strip in range(2 if block >= 2 else 4):
      beats.append({
        "tag": 4 << 45, "pe_block": block, "strip": strip, "stage": "bf16_pe_accept",
        "mask": half | (half << 32), "valid_lanes": 2 * cols,
      })
  rows = [{"owner": owner, "compute": beats}]
  _pe_masks(rows, progress, policy, {0: 4}, True)
  # Keep popcount and the aggregate 132 MACs, but exchange one live and one inactive byte.
  beats[-1]["mask"] ^= 0b0101
  with pytest.raises(CaptureError, match="incorrectly masked"):
    _pe_masks(rows, progress, policy, {0: 4}, True)
