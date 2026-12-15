"""AT-02a: two independent, two-wide Tasks on one N3 RTL Tile.

Run this module in the builder, then use --replay on the host. This tests W1
serialization, not the N3 2+1 gate, which requires simultaneous reservations.
"""

from __future__ import annotations

import argparse
import json
import struct
import sys
from collections import Counter
from dataclasses import replace
from itertools import groupby
from pathlib import Path
from typing import Any

import yaml

from hardware.coral_nexus.verification.checkers.cu_edges_check import read_pair
from hardware.coral_nexus.verification.checkers.cu_quota_check import check_quota
from hardware.coral_nexus.verification.checkers.cu_regrade import grade_results, same_json
from pipeline_validator.cosim import wire
from pipeline_validator.cosim.cu_capture import (
  N1_LIMITS,
  admission_record,
  capture_inputs,
  evidence_digests,
  save_window,
  start_passive,
)
from pipeline_validator.cosim.cu_exec_abi import verify_exec_receipt
from pipeline_validator.cosim.cu_execution import compile_cu, compile_schedule, sealed_program
from pipeline_validator.cosim.cu_schedule import build_schedule, private_bindings
from pipeline_validator.cosim.cu_tasks import (
  check_reservation,
  check_task_events,
  output_bindings,
  private_storage,
  task_flags,
  task_inputs,
)
from pipeline_validator.cosim.native_cu import _Port
from pipeline_validator.cosim.native_vme_dual import (
  check_retirements,
  collect_dispatches,
  verify_case_roles,
)
from pipeline_validator.cosim.run import REPO_ROOT, _fault_records, _residual_pending, drive_group
from pipeline_validator.memory.byte_store import ByteStore
from pipeline_validator.package import parse_strict
from pipeline_validator.package.cu_policy_contract import OPERATION_SCHEMA, R5_SCHEMA

H = REPO_ROOT / "hardware/coral_nexus"
CONFIG = H / "configs/cu_c2_n3.yaml"
ORACLE = H / "verification/scenarios/cu_quad_oracle.yaml"
PINS = (0, 1)


def _cases(*, full: bool) -> dict:
  oracle = str(H / "verification/oracle")
  if oracle not in sys.path:
    sys.path.insert(0, oracle)
  import cu_scenarios as ref

  cases = {}
  for ctx in PINS:
    case = ref.load_task_case(ORACLE, "cu_dual_chain", ctx, quad=True)
    if full:
      # R5 executes the last TK2 even in columns 12..15. Re-evaluate both
      # chains, including the now-active sNaNs, from the pinned K-major bytes.
      blocks = (
        {f"MAT_{key}": struct.unpack_from("<512H", data, offset) for key, data in case.inputs.items()}
        for offset in (0, 1024)
      )
      recomputed = ref._fusion(*blocks, final_tns=(16, 16))
      assert recomputed.inputs == case.inputs
      case = recomputed
    cases[ctx] = case
  for name, span in (("A", 1024), ("B", 1024), ("Y", 512)):
    blocks_seen = {
      memoryview((case.outputs if name == "Y" else case.inputs)[name])[i : i + span]
      for case in cases.values()
      for i in (0, span)
    }
    assert len(blocks_seen) == 4, f"indistinguishable {name} blocks"
  return cases


def _schedule(root: Path, library: Path, receipt_sha256: str | None = None):
  target = yaml.safe_load(CONFIG.read_bytes())
  # The directed v2 N3 compiler only accepts a single pin. Replicate that
  # verified role below, checking both relocated dispatches against its seal.
  template = compile_cu(root, "A", CONFIG, target, 0, pins=(0,))
  release = template.release
  sealed = sealed_program(root, "A", release)
  (kernel,) = template.image.view["binding_manifest"]["kernels"]
  policy = kernel["setup_policy"]
  full = policy["schema"] == R5_SCHEMA
  assert policy["task_pairs"] == 2
  assert all(p.table_version == (3 if full else 2) for p in template.projections)
  if full:
    assert kernel["kernel_id"] == "K-CU-DUAL-FULL"
    assert [(c["phase"], c["source"], c["family"], c["m"], c["n"], c["k"]) for c in policy["chains"]] == [
      (0, "vrf", "reference", 16, 16, 32)
    ] * 2
    verify_exec_receipt(library, target=target, table_version=3, receipt_sha256=receipt_sha256)
  else:
    assert policy["schema"] == OPERATION_SCHEMA and kernel["kernel_id"] == "K-CU-DUAL-CHAIN"
    assert receipt_sha256 is None, "--receipt-sha256 requires an R5 package"
    verify_exec_receipt(library, target=target)
  source = build_schedule(sealed.source_ir, sealed.entry, kernel, PINS)
  high = max(release.scenario["slots"][s]["hbm_iova"] + len(p.text) for s, p in release.packages.items())
  bindings = private_bindings(release.bindings, high, PINS)
  hw, program, entry = compile_schedule(source, target, bindings)
  dispatches = collect_dispatches(entry)
  (role,) = sealed.entry.role_bindings.values()
  assert not verify_case_roles(dispatches, role, PINS)
  run = replace(template, program=program, hw=hw, entry=entry, scheduled_bindings=bindings)
  cases = _cases(full=full)
  inputs = task_inputs(run, cases, kernel)
  assert tuple(output_bindings(run)) == PINS
  desc = {"case": "at02a", "pins": list(PINS), "instances": 3, "schedule_sha256": program.source_hash}
  if full:
    desc["receipt_sha256"] = receipt_sha256
  identity = capture_inputs(library, CONFIG, root, 0, inputs, desc, ORACLE)
  return run, cases, inputs, identity


class _Observe(_Port):
  edge = 0

  def _observe(self, tick):
    super()._observe(tick)
    self.edge = tick.posedge
    for beat in tick.g2t_accepted:
      if beat.beat_index or beat.message_type not in (
        "TASK_PLAN",
        "TASK_COMMIT",
        "TASK_BIND",
        "TASK_COMMIT_FINAL",
        "TICKET_ROLLBACK",
      ):
        continue
      fields = wire.unpack(beat.beat).values
      self.transfers.append([tick.cycle, tick.posedge, beat.message_type, fields["txn_id"]])

  def __init__(self, run, library, dest, receipt_sha256: str | None):
    self.transfers: list[list] = []
    super().__init__(run, library, dest, {}, receipt_sha256=receipt_sha256)


def _capture(bundle, library: Path, out: Path, mode: str) -> None:
  run, cases, inputs, identity = bundle
  dest = out / mode
  dest.mkdir(parents=True)
  port = _Observe(run, library, dest, identity["scenario"].get("receipt_sha256"))
  store = ByteStore()
  accepted = {}
  used: set[str] = set()
  storage = []
  transitions = []
  previous = None

  def observe(now, group):
    nonlocal previous
    tickets = []
    budget = group.admission.cu_budget_snapshot(0)
    for t in group.admission.tickets.values():
      if t.wait_reason == "WAIT_CAPACITY":
        # PLAN is the only external state. No binding or ownership while waiting.
        assert not t.parent_held and t.cu_budget is None and not t.program_ref_owned
        assert t.bind_descs is None and not t.memory_bindings and not t.accepted
        assert set(t.stage_seq) == {"TASK_PLAN"} and t.arena_alloc_gen is None
        assert group.event_table.get(t.route.event_id).participant_refs == 0
      tickets.append([t.ctx_slot, t.txn_id, t.state.value, t.wait_reason, t.parent_held])
      if t.accepted and t.arena_alloc_gen is not None and t.ctx_slot not in accepted:
        record = admission_record(t)
        storage.extend(private_storage(t, used))
        check_reservation(budget, record["owner"], run.setup, run.target, 2, t.txn_id)
        accepted[t.ctx_slot] = record
    state = (tickets, budget)
    if state != previous:
      transitions.append({"cycle": now, "edge": port.edge, "tickets": tickets, "budget": budget})
      previous = state

  try:
    first = int(port.abi.status().posedge_count) + 1
    if mode == "passive":
      limits = N1_LIMITS | {
        k: 3 * N1_LIMITS[k] for k in ("max_total_bytes", "max_edge_records", "max_row_bytes")
      }
      start_passive(port.abi, dest, out / "normal", identity, limits)
    group, _, cycle = run.launch(port, store, inputs, 80000)
    window = drive_group(
      group, {0: port}, cycle, 80000, after_step=observe, closure_pending=port.closure_pending
    )
    services = {
      "transitions": transitions,
      "private_l2": storage,
      "ctrl": port.transfers,
      "events": port.task_events,
      "stats": group.admission.stats,
      "faults": _fault_records(group),
      "residual": _residual_pending(group, {0: port}),
      "observer_errors": port.observer_errors,
    }
    (dest / "services.json").write_text(json.dumps(services, sort_keys=True, indent=2) + "\n")
    assert window.incomplete is None, window.incomplete
    assert not port.observer_errors and not services["residual"] and not services["faults"]
    owners = {(ctx, r["owner"]["ctx_generation"]): r for ctx, r in accepted.items()}
    stats, errors = check_retirements(window.retirements, owners, run.image.text, run.setup.text_base)
    assert not errors and stats.keys() == cases.keys(), errors
    results = []
    while (result := port.read_vme_result()) is not None:
      results.append(result)
    flags = task_flags(results, owners, run.setup)
    for name, data in inputs.items():
      binding = run.bindings[name]
      assert store.read_hbm(binding.base_iova, binding.size_bytes) == data
    outputs = {
      label: store.read_hbm(binding.base_iova, binding.size_bytes)
      for views in output_bindings(run).values()
      for label, binding in views.items()
    }
    save_window(
      dest,
      passive=mode == "passive",
      inputs=identity,
      admissions=list(accepted.values()),
      first_edge=first,
      window=window,
      flags=flags,
      outputs=outputs,
    )
  finally:
    port.close()


def test_quota_credit_cannot_move_at_phase_release() -> None:
  import pytest

  def active(ctx: int) -> dict[str, Any]:
    return {
      "task_limit": 2,
      "pair_capacity": 3,
      "used_pairs": 2,
      "used_terminals": 8,
      "holders": [{"owner": {"ctx_slot": ctx}}],
    }

  # A has closed its matrix phase but has not delivered TASK_COMPLETION.
  # B could now get two physical lanes; its W1 reservation is still illegal.
  s = {
    "events": [{"type": "TASK_COMPLETION", "cycle": n} for n in (90, 120)],
    "transitions": [
      {
        "cycle": 10,
        "edge": 1,
        "tickets": [[1, 2, "parent_prep", "WAIT_CAPACITY", False]],
        "budget": active(0),
      },
      {"cycle": 89, "edge": 80, "tickets": [], "budget": active(1)},
    ],
  }
  with pytest.raises(AssertionError, match="credit returned before A completion"):
    _check_budget(s)


def _check_budget(s: dict) -> dict:
  """Check control handshakes and capacity separately from instance ownership."""
  done = [e["cycle"] for e in s["events"] if e["type"] == "TASK_COMPLETION"]
  assert len(done) == 2 and done[0] < done[1]
  wait: list[tuple[int, int, int]] = []
  for t in s["transitions"]:
    b = t["budget"]
    assert b["pair_capacity"] == 3 and b["task_limit"] == 2
    assert len(b["holders"]) <= 1, "overbooked pair capacity"
    assert b["used_pairs"] == 2 * len(b["holders"]) and b["used_terminals"] == 8 * len(b["holders"])
    if b["holders"] and b["holders"][0]["owner"]["ctx_slot"] == 1:
      assert t["cycle"] >= done[0], "credit returned before A completion"
    for ctx, txn, state, reason, held in t["tickets"]:
      if reason == "WAIT_CAPACITY":
        assert ctx == 1 and state == "parent_prep" and not held
        assert b["holders"][0]["owner"]["ctx_slot"] == 0
        wait.append((t["cycle"], t["edge"], txn))
  assert wait, "B never reached the W1 capacity barrier"
  begin, edge, waiting = wait[0]
  for t in s["transitions"]:
    if begin <= t["cycle"] < done[0]:
      assert [1, waiting, "parent_prep", "WAIT_CAPACITY", False] in t["tickets"]
      assert t["budget"]["holders"][0]["owner"]["ctx_slot"] == 0
  events = s["ctrl"]
  assert [msg for cycle, _, msg, txn in events if txn == waiting and cycle < done[0]] == ["TASK_PLAN"]
  commits = [(cycle, txn) for cycle, _, msg, txn in events if msg == "TASK_COMMIT_FINAL"]
  assert len(commits) == 2 and commits[0][0] < done[0] < commits[1][0] < done[1]
  first, second = (txn for _, txn in commits)
  assert len({first, waiting, second}) == 3
  # The pool version advanced while B waited. A real rollback must precede
  # B's fresh PLAN and no descriptor or FINAL may be sent for the stale PLAN.
  handoff = [(msg, txn) for cycle, _, msg, txn in events if cycle >= done[0]]
  assert handoff == [
    ("TASK_COMMIT", waiting),
    ("TICKET_ROLLBACK", waiting),
    ("TASK_PLAN", second),
    ("TASK_COMMIT", second),
    ("TASK_BIND", second),
    ("TASK_COMMIT_FINAL", second),
  ], "missing or out-of-order rollback and replan"
  assert any(
    [1, waiting, "compensate", "STALE_VERSION", False] in t["tickets"]
    and t["budget"]["holders"][0]["txn_id"] == waiting
    for t in s["transitions"]
  )
  final = s["transitions"][-1]["budget"]
  assert not final["holders"] and final["reserves"] == final["releases"] == 3
  assert s["stats"]["tickets_compensated"] == 1
  assert s["stats"]["tickets_completed"] == s["stats"]["program_references_released"] == 2
  return {
    "wait_edge": edge,
    "waiting_txn": waiting,
    "replanned_txn": second,
    "finals": commits,
    "done_cycles": done,
    "reserves": final["reserves"],
    "releases": final["releases"],
  }


def _audit(bundle, out: Path) -> dict:
  run, cases, _, identity = bundle
  a, b = out / "normal", out / "passive"
  rows, window = read_pair(a, b, instances=3)
  for path in (a, b):
    doc = json.loads((path / "manifest.json").read_bytes())
    expected = identity | {"mode": path.name, "nonce": doc["nonce"], "admissions": window["admissions"]}
    assert same_json(doc, expected)
  assert (a / "window.json").read_bytes() == (b / "window.json").read_bytes()
  assert (a / "services.json").read_bytes() == (b / "services.json").read_bytes()
  s = parse_strict((b / "services.json").read_text())
  assert not s["faults"] and not s["observer_errors"] and not s["residual"]
  owners = {(r["owner"]["ctx_slot"], r["owner"]["ctx_generation"]): r for r in window["admissions"]}
  assert tuple(ctx for ctx, _ in owners) == PINS and len(window["admissions"]) == len(PINS)
  # Binding IDs repeat across Tasks. Match each local descriptor and
  # generation to exactly one distinct physical backing captured at admission.
  private = s["private_l2"]
  authorized = {
    (ctx, generation, binding["binding_id"], binding["binding_generation"])
    for (ctx, generation), record in owners.items()
    for binding in record["bindings"]
  }
  backing = {
    (row["ctx_slot"], row["ctx_generation"], row["binding_id"], row["generation"]) for row in private
  }
  assert backing == authorized and len(authorized) == len(private) == len(run.bindings)
  backing_ids = {r["backing_id"] for r in private if r["backing_id"] and r["allocation_id"]}
  assert len(backing_ids) == len(private), "missing or aliased private L2 backing"
  check_task_events(s["events"], owners)
  grade_results(out, window, cases, multi=True)
  report = _check_budget(s)
  grants: dict[int, list[int]] = {0: [], 1: []}
  final_edges = [edge for _, edge, msg, _ in s["ctrl"] if msg == "TASK_COMMIT_FINAL"]
  pairs: Counter[tuple[int, int]] = Counter()
  returned: Counter[tuple[int, int]] = Counter()
  closed: Counter[tuple[int, int]] = Counter()
  routes: dict[tuple[int, int], int] = {}
  for edge, samples in groupby(rows, key=lambda r: r["edge"]):
    active = []
    for sample in samples:
      if sample["owner"] is None:
        assert not any(sample[k] for k in ("bank_live", "compute", "pipeline", "D"))
      else:
        active.append(sample)
    if not active:
      continue
    assert len(active) == 2 and {r["logical_slot"] for r in active} == {0, 1}
    owner = active[0]["owner"]
    ctx = owner["ctx_slot"]
    assert owners[ctx, owner["ctx_generation"]]["owner"] == owner
    assert all(r["owner"] == owner for r in active)
    grants[ctx].append(edge)
    for r in active:
      key = ctx, r["logical_slot"]
      assert routes.setdefault(key, r["instance"]) == r["instance"]
      pairs[key] += sum(x["valid_lanes"] for x in r["compute"])
      returned[key] += sum(x["stage"] == "writeback" for x in r["pipeline"])
  for row in rows:
    for t in row.get("terminal", []):
      assert owners[t["owner"]["ctx_slot"], t["owner"]["ctx_generation"]]["owner"] == t["owner"]
      assert t["terminal_state"] == "done"
      closed[t["owner"]["ctx_slot"], t["logical_slot"]] += 1
  assert report["wait_edge"] < grants[0][-1] < grants[1][0]
  for ctx, case in cases.items():
    edges = grants[ctx]
    assert edges[0] > final_edges[ctx]
    assert len(edges) == edges[-1] - edges[0] + 1
    for slot, expected in enumerate(case.chain_pairs):
      assert pairs[ctx, slot] == expected and returned[ctx, slot] == 64
    assert [closed[ctx, n] for n in range(6)] == [1] * 6
    (flags,) = [f for f in window["flags"] if f["ctx_slot"] == ctx]
    assert (a / f"ctx{ctx}_Y.bin").read_bytes() == case.outputs["Y"]
    report[f"ctx{ctx}"] = {
      "grant_edges": [edges[0], edges[-1]],
      "pairs": list(case.chain_pairs),
      "instances": [routes[ctx, n] for n in (0, 1)],
      "flags": flags,
    }
  assert sum(closed.values()) == 12
  report["quota"] = check_quota(rows, window, s, run, b)
  return report | {"package_hash": run.image.package_hash, "evidence": evidence_digests(out)}


def main() -> None:
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument("--package", type=Path, required=True)
  parser.add_argument("--library", type=Path, required=True)
  parser.add_argument("--receipt-sha256", help="required build_meta.json SHA-256 for R5")
  parser.add_argument("--out", type=Path, required=True)
  parser.add_argument("--replay", action="store_true")
  args = parser.parse_args()
  if not __debug__:
    parser.error("assertions required")
  bundle = _schedule(args.package, args.library, args.receipt_sha256)
  if not args.replay:
    for mode in ("normal", "passive"):
      _capture(bundle, args.library, args.out, mode)
  proof = _audit(bundle, args.out)
  data = (json.dumps(proof, indent=2, sort_keys=True) + "\n").encode()
  receipt = args.out / "quota.json"
  if args.replay:
    assert receipt.read_bytes() == data
  else:
    with receipt.open("xb") as f:
      f.write(data)
  print("AT-02a W1 PASS", proof["wait_edge"], proof["done_cycles"])


if __name__ == "__main__":
  main()
