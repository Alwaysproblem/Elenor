"""AT-02b: two real N2 Tasks, each running C0/C1/C2 on one VME.

Use the locked builder for acquisition; --replay does not load or drive the library.
The T009 three-way intersection is a different obligation, not a proxy for this one.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path

import yaml

from hardware.coral_nexus.verification.checkers.cu_edges_check import read_pair
from hardware.coral_nexus.verification.checkers.cu_multi_check import check_multi
from hardware.coral_nexus.verification.checkers.cu_regrade import (
  check_admissions,
  check_delay_services,
  quad_hold,
)
from pipeline_validator.cosim.cu_capture import capture_inputs, evidence_digests, file_sha256
from pipeline_validator.cosim.cu_exec_abi import verify_exec_receipt
from pipeline_validator.cosim.cu_execution import CuProgram, compile_cu
from pipeline_validator.cosim.cu_tasks import binding_inputs, check_chain_reference, check_task_events
from pipeline_validator.cosim.native_cu import _run
from pipeline_validator.cosim.native_services import NativeTileServices
from pipeline_validator.cosim.run import REPO_ROOT
from pipeline_validator.package.cu_progress import report_digest

H = REPO_ROOT / "hardware/coral_nexus"
CONFIG = H / "configs/cu_c2_n2.yaml"
ORACLE = H / "verification/scenarios/cu_multi_oracle.yaml"
PINS = (0, 1)
_DEFER = 64
_LAST_A2 = (2944, 3008)  # Last two 64-byte segments of the A binding.


class _LateA2(NativeTileServices):
  """Delay service before a reply is queued. Authorization, data and credits stay with W4."""

  def _settle(self, item, cycle):
    f = item.frame
    if f.ctx_slot == 0 and f.binding_id == 1 and f.binding_offset in _LAST_A2:
      assert f.length == 64 and _DEFER < self.max_defer_cycles
      if cycle < item.first_cycle + _DEFER:
        return None
      assert cycle == item.first_cycle + _DEFER
    return super()._settle(item, cycle)


class _SkewedProgram(CuProgram):
  def launch(self, port, store, inputs, budget):
    group, prepared, cycle = super().launch(port, store, inputs, budget)
    # Before the first Group tick, stagger the two input streams. The DUT
    # still chooses which owner reaches the one-shot drain hold first.
    assert not group.native_services.execution_outstanding()
    group.native_services = _LateA2(group)
    group.native_services.begin_run()
    return group, prepared, cycle


def _cases() -> dict:
  oracle = H / "verification/oracle"
  if str(oracle) not in sys.path:
    sys.path.insert(0, str(oracle))
  import cu_scenarios as ref
  from w3_malignant_scenarios import BF16_SNAN

  # Keep the original C047 stimulus for ctx0. Use signed unit products on
  # ctx1, an overflow on C1 and an active NaN on C2 (not a poisoned tail).
  first = ref.load_task_case(ORACLE, "cu_pipeline3", 0)
  last = ref._unit_operands(0xB205, 8)
  last["MAT_B"][0] = BF16_SNAN
  second = ref._fusion(
    ref._unit_operands(0xB201, 16), ref._overflow_operands(0xB203, 12), last, final_tns=(16, 12, 8)
  )
  cases = {0: first, 1: second}
  for case in cases.values():
    check_chain_reference(case, 3)
    assert case.chain_pairs == (8192, 8064, 7936)
  assert (first.vme_flags, first.rvv_flags) != (second.vme_flags, second.rvv_flags)
  for name, size in (("A", 1024), ("B", 1024), ("Y", 512)):
    blocks: set[bytes] = set()
    for case in cases.values():
      data = (case.outputs if name == "Y" else case.inputs)[name]
      blocks.update(data[i : i + size] for i in range(0, len(data), size))
    assert len(blocks) == 6
  return cases


def _schedule(root: Path, library: Path):
  target = yaml.safe_load(CONFIG.read_bytes())
  verify_exec_receipt(library, target=target)
  program = compile_cu(root, "A", CONFIG, target, 0, pins=PINS)
  assert program.release.scenario["name"] == "cu_pipeline3"
  (kernel,) = program.image.to_dict()["binding_manifest"]["kernels"]
  progress = json.loads((root / "A/cu_progress.json").read_bytes())
  assert report_digest(progress) == kernel["cu_progress"]["sha256"]
  cases = _cases()
  inputs = binding_inputs(program, cases, kernel)
  return program, cases, inputs, kernel, progress


def _joint(
  rows: list[dict], instance: int, owner: dict, generation: int, move: int, tags: set[int]
) -> list[int]:
  """Independent same-row test; no union by Tile or interval comparison."""
  edges = []
  for row in rows:
    if not row["D"] or not row["compute"] or row["instance"] != instance:
      continue
    if row["owner"] != owner or row["phase_generation"] != generation or row["bank_live"] != 3:
      continue
    if not (row["d_valid"] and row["d_ready"]):
      continue
    if not any(d["logical_chain"] == 0 and d["am_bank"] == 0 and d["move_key"] == move for d in row["D"]):
      continue
    if any(
      m["stage"] == "bf16_pe_accept"
      and m["tag"] in tags
      and m["mt_index"] == 4
      and m["valid_lanes"] > 0
      and m["mask"]
      for m in row["compute"]
    ):
      edges.append(row["edge"])
  return edges


def test_overlap_is_not_a_tile_or_time_union() -> None:
  owner = {"ctx_slot": 1, "ctx_generation": 2}
  d = {"am_bank": 0, "move_key": 7, "logical_chain": 0}
  m = {"stage": "bf16_pe_accept", "mt_index": 4, "valid_lanes": 4, "mask": 255, "tag": 11}
  row = {
    "owner": owner,
    "phase_generation": 4,
    "instance": 1,
    "bank_live": 3,
    "edge": 51,
    "compute": [m],
    "D": [d],
    "d_valid": 1,
    "d_ready": 1,
  }

  def joint(*samples):
    return _joint(list(samples), 1, owner, 4, 7, {11})

  assert joint(row) == [51]
  compute_only = row | {"D": []}
  drain_only = row | {"compute": []}
  assert not joint(compute_only, drain_only | {"instance": 0})
  assert not joint(compute_only, drain_only | {"edge": 52})
  for change in (
    {"phase_generation": 5},
    {"owner": owner | {"ctx_generation": 3}},
    {"bank_live": 2},
    {"d_ready": 0},
    {"D": [d | {"move_key": 8}]},
    {"D": [d | {"logical_chain": 2}]},
    {"compute": [m | {"mt_index": 0}]},
    {"compute": [m | {"tag": 12}]},
    {"compute": [m | {"mask": 0}]},
    {"compute": [m | {"valid_lanes": 0}]},
  ):
    assert not joint(row | change)


def test_same_row_md_is_required_but_not_a_t009_triple() -> None:
  import pytest

  from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError, Counts
  from hardware.coral_nexus.verification.checkers.cu_pipeline_check import _intersection

  mac = {23: (44, 1)}
  with pytest.raises(CaptureError, match="different raw rows"):
    _intersection({}, mac, {23: 45}, Counts(), required=True, am_rotation=True)
  with pytest.raises(CaptureError, match="same-instance"):
    _intersection({}, mac, {24: 46}, Counts(), required=True, am_rotation=True)
  hit = _intersection({}, mac, {23: 44}, Counts(), required=True, am_rotation=True)
  assert hit["md_indexes"] == [{"edge": 23, "row_index": 44, "line": 46, "compute": 1, "D": 0}]
  assert not hit["common_edges"]
  with pytest.raises(CaptureError, match="triple-common"):
    _intersection({}, mac, {23: 44}, Counts(), required=True)


def test_rotation_requires_peer_acceptance_before_release() -> None:
  from types import SimpleNamespace

  import pytest

  from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError
  from hardware.coral_nexus.verification.checkers.cu_multi_check import _quad_hold
  from hardware.coral_nexus.verification.checkers.cu_multi_program import Chain, Parent
  from pipeline_validator.cosim.cu_plan import QUAD_DRAIN_HOLD
  from pipeline_validator.cosim.tile_port import ContextKey, TaskKey
  from pipeline_validator.package.cu_operation import ChainBinding, MatrixParent, PhaseGrant

  # Like the physical hold checker, start after _Instance has settled both
  # parents. The ELFs reuse op_seq; even the peer's ROB slot must match.
  first, release = 31, 31 + QUAD_DRAIN_HOLD
  phases: dict = {}
  rows: list[dict] = []
  for ctx, instance in enumerate((1, 0)):
    grant = PhaseGrant(TaskKey(1, 1, ctx, ctx), ContextKey(0, ctx, 7), 9, 5 + ctx, (instance,))
    owner = grant.context.to_wire_fields() | {"task_key": grant.task_key.to_wire_fields()}
    binding = ChainBinding(grant, 0, 1, 0, 0, instance)
    matrix = MatrixParent(binding, 101, 32, "drain", "FP32-MAC", 0, 0)
    tag = (7 << 45) | (matrix.op_seq << 13) | ctx
    e2 = release - 6 if ctx else first - 10
    parent = Parent(matrix, 2, 0, 16, 32, release + 24, tag, accepted=e2, checked=e2 + 1)
    parent.pushed = parent.popped = parent.written = parent.children
    parent.delivered = parent.retired
    chain = Chain(binding, {"action": 3, "owner": owner, "move_key": 5 + ctx}, parents=[parent])
    phases[ctx] = SimpleNamespace(chains={0: chain}, entry={"accepted": 10}, released=release + 40)

  victim, peer = (phases[c].chains[0] for c in PINS)
  response = {
    "tag": victim.parents[0].tag, "child": 0, "last": 0, "rob_key": 0, "write": 1, "data": [1, 2, 3, 4]
  }
  for edge in range(first - 10, release + 24):
    for chain in (victim, peer):
      pipeline = []
      if chain is victim and first <= edge <= release:
        pipeline.append(response | {"stage": "drain" if edge == release else "drain_hold"})
      rows.append({
        "edge": edge,
        "instance": chain.binding.instance,
        "owner": chain.entry["owner"],
        "phase_generation": chain.binding.grant.phase_generation,
        "logical_slot": 0,
        "bank_live": 3,
        "compute": [],
        "D": [],
        "pipeline": pipeline,
      })
  inject = {"kind": "hold_drain", "ctx": 0, "action": 3, "operand": 101, "hold": QUAD_DRAIN_HOLD}
  tag = peer.parents[0].tag
  assert tag is not None
  pop = {
    "stage": "rs_pop", "tag": tag, "lane": 0, "child": 0, "am_bank": 0,
    "move_key": peer.entry["move_key"], "row": 0, "rob_key": 1, "vl": 16,
  }
  index = 2 * (release - 1 - rows[0]["edge"]) + 1
  rows[index - 2]["pipeline"] = [
    {"stage": "rs_push", "tag": tag, "lane": k, "child": k} for k in range(3)
  ]
  rows[index]["pipeline"] = [pop]
  rows[index + 2]["D"] = [{"logical_chain": 0, "am_bank": 0, "move_key": peer.entry["move_key"]}]

  def grade():
    return _quad_hold(rows, phases, inject, instances=2, am_rotation=True)["peer_progress"]

  assert grade() == {
    "edge": release - 1, "ctx_slot": 1, "instance": 0, "stage": "rs_pop", "line": index + 2
  }
  valid = rows[index]
  change: dict
  for change in (
    {"pipeline": []},
    {"pipeline": [pop | {"tag": tag ^ 2}]},
    {"pipeline": [pop | {"child": 1}]},
    {"pipeline": [pop | {"move_key": victim.entry["move_key"]}]},
    {"pipeline": [pop | {"am_bank": 1}]},
    {"owner": None},
    {"owner": valid["owner"] | {"ctx_generation": 8}},
    {"phase_generation": 5},
    {"instance": victim.binding.instance},
    {"bank_live": 2},
  ):
    rows[index] = valid | change
    with pytest.raises(CaptureError, match="INCOMPLETE: no independent peer progress"):
      grade()
  rows[index] = valid | {"pipeline": []}
  rows[index + 2]["pipeline"] = [pop]
  with pytest.raises(CaptureError, match="no independent peer progress"):
    grade()
  rows[index] = valid
  rows[index + 2]["pipeline"] = []
  peer.parents[0].written -= 1
  with pytest.raises(CaptureError, match="no independent peer progress"):
    grade()
  peer.parents[0].written += 1
  phases[1].entry["accepted"] = first
  with pytest.raises(CaptureError, match="peer grant not live"):
    grade()


def _witness(rows, w: dict) -> dict:
  tasks = w["tasks"]
  assert set(tasks) == {0, 1}
  data = {}
  closed: Counter[tuple[int, int]] = Counter()
  for r in rows:
    for t in r.get("terminal", []):
      ctx = t["owner"]["ctx_slot"]
      assert t["owner"] == tasks[ctx]["owner"] and t["terminal_state"] == "done"
      closed[ctx, t["logical_slot"]] += 1
  assert closed == {(ctx, slot): 1 for ctx in PINS for slot in range(11)}
  full_from = max(t["phase"]["accepted"] for t in tasks.values()) + 1
  full_to = min(t["released"] for t in tasks.values())
  assert full_from <= full_to
  for ctx, task in tasks.items():
    first, second, third = task["chains"]
    pipeline = task["pipeline"]
    instance = pipeline["instance"]
    assert [c["am_bank"] for c in task["chains"]] == [0, 1, 0]
    assert {c["instance"] for c in task["chains"]} == {instance}
    assert len({c["entry"]["move_key"] for c in task["chains"]}) == 3
    tags = {p["tag"] for p in second["parents"] if p["step"] == "mac"}
    edges = _joint(
      rows, instance, task["owner"], task["phase"]["grant_generation"], first["entry"]["move_key"], tags
    )
    assert edges == [it["edge"] for it in pipeline["md_indexes"]]
    assert pipeline["m_edges"] == second["mac_edges"] and pipeline["d_edges"] == first["d_edges"]
    triples = []
    for hit in pipeline["md_indexes"]:
      index = hit["row_index"]
      row = rows[index]
      assert hit["line"] == index + 2 and row["edge"] == hit["edge"] and row["instance"] == instance
      assert row["compute"][hit["compute"]]["tag"] in tags and row["D"][hit["D"]]["logical_chain"] == 0
      if row["l_fire"] and row["L"][0]["block"] == 2:
        triples.append(hit["edge"])
    assert len(edges) == pipeline["|M∩D|"]
    assert triples == pipeline["common_edges"] and len(triples) == pipeline["|L∩M∩D|"]
    assert all(full_from <= e <= full_to for e in edges)
    assert edges, f"VME {instance}: no same-row, full-pool M and D"
    returns = [p["delivered"] for p in first["parents"] if p["step"] == "drain"]
    stored = first["entry"]["published"]
    wait = pipeline["waits"][first["entry"]["logical_slot"]]
    reopened = third["entry"]["accepted"]
    assert len(returns) == 16 and len(first["d_edges"]) == 256
    assert max(first["d_edges"]) < max(returns) <= first["end"] < stored <= wait < reopened < second["end"]
    for chain in task["chains"]:
      entry = chain["entry"]
      credit = next(c for c in w["closure"][ctx]["chains"] if c["chain"] == chain["logical_chain"])
      assert credit["outcome"] == "done" and credit["instance"] == instance
      assert credit["move_key"] == entry["move_key"] and credit["bank"] == chain["am_bank"]
      assert credit["sf"] == chain["end"] and credit["stored"] == entry["published"]
      start = (entry["published"] - rows[0]["edge"]) * 2
      assert any(
        e["stage"] == "w6"
        and e["apply"] == 1
        and e["move_key"] == entry["move_key"]
        and all(e[k] == task["owner"][k] for k in ("tile_id", "ctx_slot", "ctx_generation"))
        and all(e[k] == entry[k] for k in ("frame_generation", "logical_slot", "incarnation"))
        for i in (start, start + 1)
        for e in rows[i].get("closure", ())
      )
      assert any(
        t["token_kind"] == "w6_store"
        and t["owner"] == task["owner"]
        and t["logical_slot"] == entry["logical_slot"]
        and t["incarnation"] == entry["incarnation"]
        for i in (start, start + 1)
        for t in rows[i].get("terminal", ())
      )
      success = (pipeline["waits"][entry["logical_slot"]] - rows[0]["edge"]) * 2
      assert success >= start and any(
        e["stage"] == "wait_success"
        and all(e[k] == task["owner"][k] for k in ("ctx_slot", "ctx_generation"))
        and all(e[k] == entry[k] for k in ("frame_generation", "logical_slot", "incarnation"))
        for i in (success, success + 1)
        for e in rows[i].get("frontend", ())
      )
    data[ctx] = {
      "instance": instance,
      "md_edges": edges,
      "last_return": max(returns),
      "sf": first["end"],
      "w6": stored,
      "wait": wait,
      "reopen": reopened,
      "phase_release": task["released"],
    }
  for key in ("|M∩D|", "|L∩M∩D|"):
    assert w["counts"][key] == sum(task["pipeline"][key] for task in tasks.values())
  assert {d["instance"] for d in data.values()} == {0, 1}
  for key in ("fp32_sha256", "y_sha256"):
    assert len({n[key] for t in tasks.values() for n in t["pipeline"]["numeric"]}) == 6
  return {
    "full_grant": [full_from, full_to],
    "by_context": data,
    "both_md": sorted(set(data[0]["md_edges"]) & set(data[1]["md_edges"])),
    "stored": sum(closed.values()),
  }


def _first_child(rows: list[dict], task: dict, hold: dict | None) -> int:
  """Follow C0 child zero from the raw E2 tag to its own writeback and retirement."""
  chain = task["chains"][0]
  entry, owner = chain["entry"], task["owner"]
  parent = min((p for p in chain["parents"] if p["step"] == "drain"), key=lambda p: p["e2"])
  tag, instance = parent["tag"], chain["instance"]
  assert parent["drain_row"] == chain["logical_chain"] == chain["am_bank"] == 0
  assert parent["delivered"] == parent["retired"] < chain["end"]
  assert tag & 1 == owner["ctx_slot"] and tag >> 45 == owner["ctx_generation"]
  assert (tag >> 13) & 0xFFFFFFFF == parent["op_seq"]
  if hold:
    assert hold["tag"] == tag and hold["operand"] == parent["op_seq"]
    assert hold["instance"] == instance and hold["action"] == entry["action"]
  base = rows[0]["edge"]
  events: dict[str, list] = {}
  for i in range(2 * (parent["e2"] - base), 2 * (parent["delivered"] + 1 - base)):
    r = rows[i]
    for f in r.get("frontend", ()):
      if f["stage"] == "e2" and f["tag"] == tag:
        assert f["class"] == 6 and f["armed"] and f["ctx_slot"] == owner["ctx_slot"]
        assert f["instance_mask"] == 1 << instance and f["move_key"] == entry["move_key"]
        assert f["am_bank"] == 0 and r["edge"] == parent["e2"]
        events.setdefault("e2", []).append(i)
      if f["stage"] == "rv_done" and all(f[k] == owner[k] for k in ("ctx_slot", "ctx_generation")):
        if f["op_seq"] == parent["op_seq"]:
          assert r["edge"] == parent["delivered"]
          events.setdefault("rv_done", []).append(i)
    if r["instance"] != instance:
      continue
    assert r["owner"] == owner and r["phase_generation"] == task["phase"]["grant_generation"]
    assert r["bank_live"] & 1 and r["chains"][0]["move_key"] == entry["move_key"]
    for item in r["pipeline"]:
      if item["tag"] == tag:
        events.setdefault(item["stage"], []).append((i, item))
  assert len(events["e2"]) == len(events["rv_done"]) == 1
  assert len(events["rs_pop"]) == len(events["drain"]) == len(events["writeback"]) == 4
  index, pop = events["rs_pop"][0]
  response, child = events["drain"][0]
  written, wb = events["writeback"][0]
  assert pop["lane"] == pop["row"] == pop["am_bank"] == pop["child"] == child["child"] == 0
  assert pop["move_key"] == entry["move_key"] and pop["rob_key"] == child["rob_key"] == wb["rob_key"]
  assert child["write"] == wb["write"] == 1 and child["data"] == wb["data"]
  assert parent["checked"] <= rows[index]["edge"] < chain["d_edges"][0] < rows[response]["edge"]
  assert rows[response]["edge"] < rows[written]["edge"] < parent["delivered"]
  held = events.get("drain_hold", [])
  if hold:
    assert rows[response]["edge"] == hold["accepted"] == hold["last"] + 1
    assert len(held) == hold["hold"] == hold["accepted"] - hold["first"]
    for offset, (i, item) in enumerate(held):
      assert rows[i]["edge"] == hold["first"] + offset and item == child | {"stage": "drain_hold"}
  else:
    assert not held
  return index


def _audit_hold(rows: list[dict], w: dict, inject: dict) -> None:
  hold = w["am_rotation"]["hold"]
  assert all(hold[k] == v for k, v in inject.items())
  victim, peer = w["tasks"][inject["ctx"]], w["tasks"][1 - inject["ctx"]]
  _first_child(rows, victim, hold)
  pop = _first_child(rows, peer, None)
  instance = peer["chains"][0]["instance"]
  assert instance != hold["instance"] and peer["owner"]["task_key"] != victim["owner"]["task_key"]
  base = rows[0]["edge"]
  for i in range(2 * (hold["first"] - base), 2 * (hold["accepted"] - base)):
    r = rows[i]
    if r["instance"] != instance:
      continue
    assert r["owner"] == peer["owner"] and r["phase_generation"] == peer["phase"]["grant_generation"]
    stage: str | None
    if r["compute"]:
      stage = "compute"
    elif r["d_valid"] and r["d_ready"] and r["D"]:
      stage = "D"
    else:
      stage = next(
        (e["stage"] for e in r["pipeline"] if e["stage"] in ("vmert", "drain", "writeback")),
        "rs_pop" if i == pop else None,
      )
    if stage:
      assert hold["peer_progress"] == {
        "edge": r["edge"],
        "instance": instance,
        "ctx_slot": peer["owner"]["ctx_slot"],
        "line": i + 2,
        "stage": stage,
      }
      return
  raise AssertionError("no physical peer progress while the first C0 response was held")


def _audit(bundle, dest: Path, identity, inject):
  program, cases, _, kernel, progress = bundle
  a, b = dest / "normal", dest / "passive"
  rows, window = read_pair(a, b, instances=2)
  for path in (a, b):
    manifest = json.loads((path / "manifest.json").read_bytes())
    assert manifest == identity | {
      "mode": path.name,
      "nonce": manifest["nonce"],
      "admissions": window["admissions"],
    }
    for ctx, case in cases.items():
      assert (path / f"ctx{ctx}_Y.bin").read_bytes() == case.outputs["Y"]
  assert (a / "services.json").read_bytes() == (b / "services.json").read_bytes()
  services = json.loads((b / "services.json").read_bytes())
  assert not services["unclosed"] and not services["residual_pending"] and not services["faults"]
  assert services["retirements"] == 2 * sum(progress["effective_forms"].values())
  check_admissions(program, PINS, window, services, multi=True)
  check_task_events(
    services["task_events"],
    {(r["owner"]["ctx_slot"], r["owner"]["ctx_generation"]): r for r in window["admissions"]},
  )
  check_delay_services(inject, services)
  w = check_multi(
    rows,
    window,
    instances=2,
    kernels=dict.fromkeys(PINS, kernel),
    programs=dict.fromkeys(PINS, program),
    cases=cases,
    progress=dict.fromkeys(PINS, progress),
    external=services["requests"],
    retirements=b / "retirements.jsonl",
    injection=inject or None,
    am_rotation=True,
  )
  report = _witness(rows, w)
  if inject:
    _audit_hold(rows, w, inject)
    hold = w["am_rotation"]["hold"]
    state = report["by_context"][hold["ctx"]]
    assert state["instance"] == hold["instance"]
    assert hold["accepted"] < state["last_return"] < state["w6"] < state["reopen"]
  return {
    "witnesses": w,
    "summary": report,
    "inject": inject,
    "evidence": evidence_digests(dest),
    "flags": window["flags"],
    "outputs": window["outputs"],
    "retirements": services["retirements"],
  }


def _delivered(data: dict, inject: dict) -> int:
  chain = data["witnesses"]["tasks"][inject["ctx"]]["chains"][0]
  return next(p["delivered"] for p in chain["parents"] if p["op_seq"] == inject["operand"])


def _a2_latencies(report: dict) -> list[int]:
  moves = report["witnesses"]["tasks"][0]["moves"]
  (a2,) = (m for m in moves if m["inbound"] and m["name"] == "A" and m["block"] == 2)
  legs = a2["legs"][-2:]
  assert a2["binding"] == 1 and tuple(leg["l2_offset"] for leg in legs) == _LAST_A2
  return [leg["remote_rsp"] - leg["remote_req"] for leg in legs]


def main() -> None:
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument("--package", type=Path, required=True)
  parser.add_argument("--library", type=Path, required=True)
  parser.add_argument("--out", type=Path, required=True)
  parser.add_argument("--replay", action="store_true")
  args = parser.parse_args()
  if not __debug__:
    parser.error("assertions required")
  bundle = _schedule(args.package, args.library)
  program, _cases, inputs, _, _ = bundle
  # The ABI applies one hold per cold run, to the first matching E2 tag.
  # Pair each launch order with its own unheld control, never direct an instance.
  baseline: dict = {}
  held: set[int] = set()
  for name in ("base", "hold", "skew", "skew_hold"):
    skew = name.startswith("skew")
    pressure = name.endswith("hold")
    reference = "skew" if skew else "base"
    dest = args.out / name
    inject: dict = quad_hold(baseline[reference]) if pressure else {}
    scenario = {
      "case": "at02b",
      "name": name,
      "instances": 2,
      "pins": list(PINS),
      "inject": inject,
      "a2_defer_cycles": _DEFER if skew else 0,
      "schedule_sha256": program.program.source_hash,
      "oracle_source": file_sha256(H / "verification/oracle/cu_scenarios.py"),
    }
    identity = capture_inputs(args.library, CONFIG, args.package, 0, inputs, scenario, ORACLE)
    if not args.replay:
      for mode in ("normal", "passive"):
        _run(
          _SkewedProgram(**vars(program)) if skew else program,
          args.library,
          identity,
          inputs,
          80000,
          inject,
          True,
          dest / mode,
          dest / "normal" if mode == "passive" else None,
        )
    report = _audit(bundle, dest, identity, inject)
    if skew:
      original = _a2_latencies(baseline["base"])
      assert all(a >= b + _DEFER for a, b in zip(_a2_latencies(report), original, strict=True))
    if baseline:
      base = baseline["base"]
      assert report["retirements"] == base["retirements"]
      assert report["outputs"] == base["outputs"]
      assert sorted(report["flags"], key=lambda f: f["ctx_slot"]) == sorted(
        base["flags"], key=lambda f: f["ctx_slot"]
      )
    if pressure:
      assert _delivered(report, inject) > _delivered(baseline[reference], inject)
      held.add(report["witnesses"]["am_rotation"]["hold"]["instance"])
    else:
      baseline[name] = report
    encoded = json.dumps(report, sort_keys=True, indent=2) + "\n"
    path = dest / "rotation.json"
    if args.replay:
      assert encoded == path.read_text(), "AM rotation regrade changed"
    else:
      with path.open("x") as f:
        f.write(encoded)
    print(name, "PASS", report["summary"], flush=True)
  assert held == {0, 1}, "the one-shot holds did not actually cover both physical VMEs"


if __name__ == "__main__":
  main()
