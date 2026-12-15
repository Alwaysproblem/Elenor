"""AT-02: independent oneTile occupation and work accounting, including real-run replay."""

from __future__ import annotations

import hashlib
import json
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator
from itertools import groupby
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

from hardware.coral_nexus.verification import cu_gates
from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError
from hardware.coral_nexus.verification.checkers.cu_multi_check import (
  SUPPLY_HOLD_EDGES,
  SUPPLY_HOLD_PAIRS,
  _input_rows,
  _supply_hold,
)
from pipeline_validator.cosim.cu_plan import resolve_plan
from pipeline_validator.cosim.run import CosimInputError

H = Path(__file__).resolve().parents[2]
SCENARIOS = H / "verification/scenarios"
SCENARIO = SCENARIOS / "cu_asymmetric_onetile.yaml"
N3_CONFIG = H / "configs/cu_c2_n3.yaml"


def _owners(
  rows: Iterable[dict], demand: dict[int, int]
) -> Iterator[tuple[int, dict[tuple[int, int], int]]]:
  """Keep physical IDs, not counts: overbooking one unit cannot cover another."""
  for edge, group in groupby(rows, key=lambda r: r["edge"]):
    seen: set[int] = set()
    mapping: dict[tuple[int, int], int] = {}
    for row in group:
      instance = row["instance"]
      assert instance not in seen, "duplicate physical instance"
      seen.add(instance)
      if row["owner"] is None:
        assert not row["compute"] and not row["D"], "unowned physical work"
        continue
      ctx = row["owner"]["ctx_slot"]
      slot = row["logical_slot"]
      assert ctx in demand and slot in range(demand[ctx]), "wrong Task quota"
      assert (ctx, slot) not in mapping, "duplicated logical slot"
      mapping[ctx, slot] = instance
    assert seen == {0, 1, 2}, "missing physical instance"
    for ctx, count in demand.items():
      assert sum(key[0] == ctx for key in mapping) in (0, count), "partially held group"
    yield edge, mapping


def _coverage(rows: list[dict], demand: dict[int, int]) -> tuple[list[int], dict[tuple[int, int], int]]:
  full = []
  routes: dict[tuple[int, int], int] = {}
  for edge, mapping in _owners(rows, demand):
    for key, instance in mapping.items():
      assert routes.setdefault(key, instance) == instance, "live route changed"
    if len(mapping) == sum(demand.values()):
      full.append(edge)
  assert full, "no simultaneous complete grants"
  return full, routes


def _grant(edge: int, *routes: tuple[int, int] | None) -> list[dict]:
  return [
    {
      "edge": edge,
      "instance": i,
      "owner": None if key is None else {"ctx_slot": key[0]},
      "logical_slot": None if key is None else key[1],
      "compute": [],
      "D": [],
    }
    for i, key in enumerate(routes)
  ]


def test_full_pool_is_a_same_edge_property_not_a_union() -> None:
  first = _grant(1, (0, 1), None, (0, 0))
  last = _grant(3, None, (1, 0), None)
  demand = {0: 2, 1: 1}
  with pytest.raises(AssertionError, match="no simultaneous"):
    _coverage(first + last, demand)
  middle = _grant(2, (0, 1), (1, 0), (0, 0))
  assert _coverage(first + middle + last, demand) == ([2], {(0, 0): 2, (0, 1): 0, (1, 0): 1})
  with pytest.raises(AssertionError, match="partially held"):
    _coverage(_grant(1, (0, 1), None, None) + middle, demand)
  with pytest.raises(AssertionError, match="duplicate physical"):
    _coverage([middle[0], middle[1], middle[1]], demand)


def test_two_banks_cannot_substitute_for_a_third_physical_mac() -> None:
  def mac(edge: int, *participants: tuple[int, int]) -> dict:
    return {
      "edge": edge,
      "instances": [{"ctx_slot": c, "instance": p, "valid_lanes": 16} for c, p in participants],
    }

  # A legal non-default placement. The single-instance Task owns physical VME 0.
  grants = [
    {"ctx_slot": c, "logical_slot": slot, "instance": p}
    for c, slot, p in ((1, 0, 0), (0, 0, 2), (0, 1, 1))
  ]
  banks = [r | {"am_bank": 0} for r in grants] + [grants[0] | {"am_bank": 1}]
  pool = {
    "full_grant": {"edge": 10, "instances": grants},
    "four_live": {"edge": 14, "banks": banks},
    "by_context": {0: [15], 1: []},
    "by_context_witnesses": {0: [mac(15, (0, 2), (0, 1))], 1: []},
    "cross_task": [18],
    "all_three": [],
  }
  tasks = {
    c: {"owner": {"ctx_slot": c}, "phase": {"mapping": masks}}
    for c, masks in enumerate(([4, 2], [1, 0]))
  }
  cross = mac(18, (0, 1), (1, 0))

  def grade(control: dict, common: list[dict]) -> bool:
    w = {"tasks": tasks, "asymmetric": control, "common_mac_edges": common}
    ok, _, _ = cu_gates._check_asymmetric_witness({"dual/base": {"witnesses": w}}, cu_gates._contracts())
    return ok

  assert grade(pool, [cross])
  assert not grade(pool | {"cross_task": []}, [])
  assert not grade(pool | {"all_three": [18]}, [mac(18, (0, 1), (1, 0), (1, 0))])
  assert not grade(pool, [mac(18, (1, 1), (0, 0))])
  assert not grade(pool | {"four_live": {"edge": 14, "banks": [*banks[:3], banks[0]]}}, [cross])
  assert grade(pool | {"all_three": [18]}, [mac(18, (0, 1), (0, 2), (1, 0))])


def test_supply_delay_must_name_one_read_and_cover_its_last_offered_edges() -> None:
  ctx, seq, _ = SUPPLY_HOLD_PAIRS[0]
  request = {
    "ctx_slot": ctx, "ctx_generation": 2, "op_seq": seq, "subop": 0,
    "write": 0, "length": 32, "address": 0x11000,
  }
  count = SUPPLY_HOLD_EDGES
  control = {
    "kind": "overlap", "stimulus": "hold_read", "action": 0, "ctx": ctx, "operand": seq, "hold": count,
  }
  read = request | {"accepted": 12, "closed": 20 + count}
  holds = [request | {"edge": 20 + n, "injected": 1} for n in range(count)]
  facts = {"vectors": [read], "holds": holds}
  receipt = _supply_hold(facts, control)
  assert (receipt["first"], receipt["last"], receipt["accepted"]) == (20, 19 + count, 20 + count)
  with pytest.raises(CaptureError, match="ambiguous"):
    _supply_hold(facts | {"vectors": [read, read | {"ctx_slot": 1 - ctx}]}, control)
  for bad in ({"stimulus": "hold_write"}, {"action": True}, {"hold": count + 1}, {"ctx": 1 - ctx}):
    with pytest.raises(CaptureError):
      _supply_hold(facts, control | bad)
  for bad in ({"edge": 23}, {"ctx_generation": 3}, {"ctx_slot": 1 - ctx}, {"injected": 0}):
    with pytest.raises(CaptureError, match="owner-exact"):
      _supply_hold(facts | {"holds": [*holds[:2], holds[2] | bad, *holds[3:]]}, control)
  with pytest.raises(CaptureError, match="owner-exact"):
    _supply_hold(facts | {"vectors": [read | {"closed": 21 + count}]}, control)


def test_existing_single_role_contract_cannot_authorize_mixed_dispatch() -> None:
  plan = yaml.safe_load((SCENARIOS / "cu_dual_chain_onetile.yaml").read_bytes())
  with pytest.raises(CosimInputError, match="requires modes"):
    resolve_plan(plan | {"modes": ["ctx0", "ctx1", "dual"]})


@pytest.mark.parametrize("change", ["slot", "owner", "target", "mode", "peer", "routing", "mask"])
def test_noncanonical_composite_is_refused_before_loading(tmp_path: Path, change: str) -> None:
  from pipeline_validator.cosim.cu_asymmetric import AsymmetricSchedule

  doc = yaml.safe_load(SCENARIO.read_bytes())
  if change == "slot":
    doc["roles"][1]["slot"] = "A"
  elif change == "owner":
    doc["roles"][1]["context"] = 0
  elif change == "target":
    doc["target"] = "cu_c2_n4"
  elif change == "mode":
    doc["modes"] = ["dual"]
  elif change == "peer":
    doc["roles"][1]["release"] = doc["roles"][0]["release"]
  elif change == "routing":
    doc["roles"][0]["instances"] = [0, 1]
  path = tmp_path / "case.yaml"
  path.write_text(yaml.safe_dump(doc))
  with pytest.raises(CosimInputError, match="registered"):
    AsymmetricSchedule(doc, path, N3_CONFIG, tmp_path / "unused.so", mask=3 if change == "mask" else 1)


def test_masked_last_tk2_preserves_k_and_partial_rows_are_rejected() -> None:
  def rows(first: int, second: int) -> tuple[int, ...]:
    return _input_rows(SimpleNamespace(blocks=2, chain_pairs=(first, second), chain_last_tn=(16, 12)))

  assert rows(8192, 8064) == (32, 32)
  assert rows(4096, 8064) == (16, 32)
  for invalid in (0, 4095, 4097, 8192 + 512):
    with pytest.raises(CaptureError, match="TK2 prefix"):
      rows(invalid, 8064)
  with pytest.raises(CaptureError, match="TK2 prefix"):
    rows(4096, 8192)


def test_wide_and_banked_use_distinct_n3_policies_and_private_results() -> None:
  schedule = yaml.safe_load(SCENARIO.read_bytes())
  reference = yaml.safe_load((SCENARIOS / "cu_quad_oracle.yaml").read_bytes())["cases"]
  assert schedule["target"] == "cu_c2_n3"
  assert [(r["context"], r["slot"]) for r in schedule["roles"]] == [(0, "A"), (1, "B")]
  outputs: set[bytes] = set()
  flags: set[tuple[int, int]] = set()
  for role, binding, count in zip(
    schedule["roles"], ("cu_wide_n3", "cu_banked_n3"), (2, 1), strict=True
  ):
    data = yaml.safe_load((H / f"kernels/bindings/{binding}.yaml").read_bytes())
    assert data["target"] == schedule["target"] and data["kernel"] == role["case"]
    policy = data["manifest_kernel"]["setup_policy"]
    assert policy["task_pairs"] == count
    assert [a["instances"] for a in policy["actions"] if a["kind"] == "phase"] == [count]
    routes = [(a["logical_slot"], a["bank"]) for a in policy["actions"] if a["kind"] == "chain"]
    assert routes == ([(0, 0), (1, 0)] if count == 2 else [(0, 0), (0, 1)])
    case = reference[f"{role['case']}.ctx{role['context']}"]
    y = bytes.fromhex(case["expect"]["outputs"]["Y"]["bf16_le_hex"])
    width = 2 * case["equation"]["m"] * case["equation"]["n"]
    assert len(y) == width * len(routes)
    outputs.update(y[i : i + width] for i in range(0, len(y), width))
    flags.update((ch["vme_flags"], ch["rvv_flags"]) for ch in case["chains"].values())
  assert len(outputs) == 4 and len(flags) == 4


def _read(path: Path) -> dict:
  return json.loads(path.read_bytes())


def _inspect(path: Path, refs: dict[int, dict], cancel: bool) -> dict[str, Any]:
  """Cross-check unaggregated owner lanes without reading any published grading verdict."""
  for name in ("services.json", "window.json", "retirements.jsonl"):
    assert (path / "normal" / name).read_bytes() == (path / "passive" / name).read_bytes(), name
  run = path / "passive"
  window, services = _read(run / "window.json"), _read(run / "services.json")
  assert window["closed"] and not window["incomplete"] and not services["residual_pending"]
  owners = {a["owner"]["ctx_slot"]: a["owner"] for a in window["admissions"]}
  assert owners.keys() == refs.keys() and len(owners) == len(window["admissions"])
  demand = {ctx: (2 if ctx == 0 else 1) for ctx in refs}
  cap = services["capacity"]
  admitted, released = cap["admitted"][-1], cap["closed"]
  assert admitted["used_pairs"] == sum(demand.values())
  assert {h["owner"]["ctx_slot"]: h["pairs"] for h in admitted["holders"]} == demand
  assert len({h["package_hash"] for h in admitted["holders"]}) == len(refs)
  assert not released["holders"] and released["reserves"] == released["releases"] == len(refs)
  assert not released["used_pairs"] and not released["used_terminals"]
  assert not services["unclosed"] and services["program"]["releases"] == len(refs)
  with (run / "edges.jsonl").open("rb") as stream:
    header = json.loads(next(stream))
    rows = [json.loads(line) for line in stream]
  trailer = rows.pop()
  assert (
    trailer["complete"] and trailer["records"] == len(rows) == 3 * window["status"]["0"]["posedge_count"]
  )
  full, mapping = _coverage(rows, demand)
  macs: dict[int, set[int]] = defaultdict(set)
  pairs: Counter[tuple[int, int]] = Counter()
  drains: dict[tuple[int, int], set[int]] = defaultdict(set)
  active: Counter[int] = Counter()
  hold: list[int] = []
  allocated: list[int] = []
  stored: list[int] = []
  for row in rows:
    p, edge = row["instance"], row["edge"]
    assert row["tile"] == 0 and row["run"] == header["run_identity_digest"]
    if row["owner"]:
      assert row["owner"] == owners[row["owner"]["ctx_slot"]]
      active[edge] += row["bank_live"].bit_count()
    for item in row["compute"]:
      assert item["stage"] == "bf16_pe_accept" and item["mask"].bit_count() == 2 * item["valid_lanes"]
      if item["valid_lanes"]:
        macs[p].add(edge)
        assert item["mt_index"] in (0, 4)
        pairs[p, item["mt_index"] // 4] += item["valid_lanes"]
    for item in row["D"]:
      bank = item["am_bank"]
      assert row["d_valid"] and row["d_ready"] and item["row_beat"] not in drains[p, bank]
      drains[p, bank].add(item["row_beat"])
    for evt in row["pipeline"]:
      if evt["stage"] == "drain_hold":
        hold.append(edge)
    for evt in row.get("closure", []):
      if evt["stage"] == "alloc":
        allocated.append(evt["move_key"])
      elif evt["stage"] == "w6":
        stored.append(evt["move_key"])
  assert sorted(stored) == sorted(allocated) and len(stored) == len(set(stored)) > 0
  assert bool(hold) == (path.name == "hold")
  work: dict[int, set[int]] = defaultdict(set)
  for (ctx, _slot), p in mapping.items():
    work[ctx].update(macs[p])
  for ctx, ref in refs.items():
    for chain, facts in enumerate(ref["chains"].values()):
      # ctx0 splits across the two instances, ctx1 across the two banks of one instance.
      key = (mapping[ctx, chain], 0) if ctx == 0 else (mapping[ctx, 0], chain)
      if not cancel:
        assert pairs[key] == facts["pairs"]
        assert drains[key] == set(range(ref["equation"]["m"] * ref["equation"]["n"]))
  live = [edge for edge in full if active[edge] == sum(len(c["chains"]) for c in refs.values())]
  assert live, "capacity was reserved but the four physical states were not simultaneously live"
  assert all(work.values())
  if cancel:
    assert not window["outputs"] and not window["flags"]
    assert not list(run.glob("*.bin"))
  else:
    assert len(window["flags"]) == len(refs)
    for ctx, case in refs.items():
      expected = case["expect"]
      (flags,) = (f for f in window["flags"] if f["ctx_slot"] == ctx)
      assert (flags["vme"], flags["rvv"]) == (expected["vme_flags"], expected["rvv_flags"])
      for mode in ("normal", "passive"):
        actual = (path / mode / f"ctx{ctx}_Y.bin").read_bytes()
        assert actual == bytes.fromhex(expected["outputs"]["Y"]["bf16_le_hex"])
        assert hashlib.sha256(actual).hexdigest() == expected["outputs"]["Y"]["sha256"]
  return {
    "routes": {f"ctx{ctx}.{slot}": p for (ctx, slot), p in mapping.items()},
    "first_full": full[0],
    "full_edges": len(full),
    "first_all_live": live[0],
    "all_live_edges": len(live),
    "pairs_by_instance_bank": {f"{p}.{b}": count for (p, b), count in pairs.items()},
    "cross_task_mac": len(work[0] & work[1]) if len(refs) == 2 else 0,
    "three_way_mac": len(set.intersection(*macs.values())) if len(macs) == 3 else 0,
    "held_edges": len(set(hold)),
    "stored": len(stored),
    "group_cycles": services["cycles"],
    "last_edge": window["status"]["0"]["posedge_count"],
  }


def independent_audit(out: Path) -> dict:
  refs = yaml.safe_load((SCENARIOS / "cu_quad_oracle.yaml").read_bytes())["cases"]
  tasks = {ctx: refs[f"cu_dual_chain.ctx{ctx}"] for ctx in (0, 1)}
  result = {}
  for key in (
    "ctx0/base",
    "ctx1/base",
    "dual/base",
    "dual/reversed",
    "dual/hold",
    "dual/cancel0",
    "dual/cancel1",
  ):
    selected = {ctx: case for ctx, case in tasks.items() if key.startswith(("dual/", f"ctx{ctx}/"))}
    result[key] = _inspect(out / key, selected, "cancel" in key)
  assert result["dual/base"]["cross_task_mac"] > 0, "physical work of both Tasks serialized"
  assert result["dual/base"]["routes"] != result["dual/reversed"]["routes"], "fixed Context partition"
  return result
