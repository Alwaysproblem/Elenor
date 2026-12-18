"""T043-P/Q reader counterexamples. Fixtures here are not measured calibration data."""

from __future__ import annotations

import hashlib
from dataclasses import replace
from fractions import Fraction
from pathlib import Path

import pytest

from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError
from hardware.coral_nexus.verification.checkers.cu_peak_cohort import (
  AFTER_PEER_INPUT,
  DISPATCH_ORDER,
  check_cohort,
)
from hardware.coral_nexus.verification.checkers.cu_peak_plan import Experiment, Program
from hardware.coral_nexus.verification.checkers.cu_peak_rates import cadence
from hardware.coral_nexus.verification.contracts import cu_perf_work_v2 as work
from pipeline_validator.cosim.tile_port import TaskKey


def _trace(kind: str, shifts: tuple[int, ...] = (0, 0, 0, 0)) -> tuple[Experiment, work.Window]:
  # Only VME2 contributes to the numerator. TM12 has two *whole* missing
  # row-pairs in each lower quadrant, not four uniformly thinned blocks.
  job = Experiment(Program(3, kind), 2)
  p = job.program
  target = work.Target(p.target, p.mode, "e" * 64, 3, work._targets()[p.target][1])
  route = work.Route((0, 1, 8, 2, 4, 1, 3, 7), 32, 0, 1, 2, 0)
  rows = 12 if kind == "tm12" else 16
  tk = 1 if kind in ("tk1", "tm12") else 2
  steps = tuple((40 + i * 2, i * tk) for i in range(4))
  block = work.Block(route, rows, 16, 4 * tk, steps)
  events = []
  mask = int("3" * 16 if tk == 1 else "f" * 16, 16)
  for i, ((seq, _), delay) in enumerate(zip(steps, shifts, strict=True)):
    for q, skew in enumerate((0, 1, 1, 2)):
      for strip in range(2 if q >= 2 and rows == 12 else 4):
        edge = 110 + 4 * i + delay + skew + strip
        events.append(work.Fire("live", edge, route, seq, q, strip, mask, 16 * tk))
  events.sort(key=lambda e: e.edge)
  return job, work.Window(target, "live", 110, events[-1].edge, (block,), tuple(events))


@pytest.mark.parametrize(("kind", "rate"), [("legacy", 128), ("tk2", 128), ("tk1", 64), ("tm12", 48)])
def test_sustained_means_whole_periods_not_the_busiest_edge(kind: str, rate: int) -> None:
  job, sample = _trace(kind)
  result = cadence(job, sample)
  assert result["saturation"] == "REACHED"
  assert result["nominal"] == {"first": 114, "stop": 126, "macs": rate * 12}
  assert result["by_instance"] == [0, 0, 16 * rate]
  assert result["cadence_macs_per_edge"] == [rate, 1]
  if kind == "tm12":
    assert max(sum(f.valid_lanes for f in sample.fires if f.edge == e) for e in range(114, 126)) > rate


@pytest.mark.parametrize(("kind", "rate"), [("tk2", 128), ("tk1", 64), ("tm12", 48)])
@pytest.mark.parametrize("start", [1, 2, 3])
def test_one_bubble_cannot_be_repaired_by_picking_another_interval(
  start: int, kind: str, rate: int
) -> None:
  job, sample = _trace(kind, tuple(int(i >= start) for i in range(4)))
  result = cadence(job, sample)
  assert result["saturation"] == "NOT_REACHED"
  assert result["launch_intervals"][start - 1] == 5
  assert Fraction(*result["cadence_macs_per_edge"]) == Fraction(12 * rate, 13)
  assert result["nominal"]["macs"] < rate * 12
  assert result["by_instance"] == [0, 0, 16 * rate]


def test_legal_masked_workload_is_not_a_full_tn_calibration() -> None:
  job, window = _trace("tk2")
  (block,) = window.blocks
  # A last-parent TN=8 is legal for the legacy ablation. Its high-column
  # quadrants are absent, not padding or fake fires with zero lanes.
  fires = tuple(f for f in window.fires if f.op_seq != block.steps[-1][0] or f.pe_block % 2 == 0)
  masked = replace(window, blocks=(replace(block, last_tn=8),), fires=fires, last=fires[-1].edge)
  assert work.count_work(masked) == (0, 0, 16 * (16 * 6 + 8 * 2))
  with pytest.raises(CaptureError, match=r"FAIL: .*full-width"):
    cadence(job, masked)


def test_cannot_replace_a_missing_probe_period_with_valid_peer_work() -> None:
  job, window = _trace("tm12")
  (block,) = window.blocks
  peer = replace(block.route, instance=0, owner=(0, 0, *block.route.owner[2:]))
  probe = replace(block, k=3, steps=block.steps[:3])
  holder = replace(block, route=peer, k=1, steps=((block.steps[-1][0], 0),))
  fires = tuple(replace(f, route=peer) if f.op_seq == holder.steps[0][0] else f for f in window.fires)
  mixed = replace(window, blocks=(probe, holder), fires=fires)
  assert work.count_work(mixed) == (192, 0, 576)
  with pytest.raises(CaptureError, match=r"FAIL: .*isolate the probe"):
    cadence(job, mixed)


@pytest.mark.parametrize(
  ("change", "category"),
  [
    ("empty", "INCOMPLETE"),
    ("displaced", "FAIL"),
    ("prefix", "FAIL"),
    ("suffix", "FAIL"),
    ("wrong_pe", "FAIL"),
    ("other_ctx", "FAIL"),
    ("lost_tail", "INCOMPLETE"),
    ("wrong_half", "FAIL"),
    ("double", "FAIL"),
    ("alias", "FAIL"),
    ("relabel", "input_error"),
  ],
)
def test_bad_physical_evidence_is_not_merely_a_slow_program(change: str, category: str) -> None:
  job, window = _trace("tm12")
  first, *tail = window.fires
  block = window.blocks[0]
  if change == "empty":
    window = replace(window, fires=())
  elif change == "displaced":
    window = replace(window, fires=(replace(first, edge=first.edge + 1), *tail))
  elif change == "prefix":
    window = replace(window, first=window.first - 1)
  elif change == "suffix":
    window = replace(window, last=window.last + 1)
  elif change in ("other_ctx", "wrong_pe"):
    route = (
      replace(block.route, instance=0)
      if change == "wrong_pe"
      else replace(block.route, owner=(0, 0, *block.route.owner[2:]))
    )
    window = replace(
      window,
      blocks=(replace(block, route=route),),
      fires=tuple(replace(f, route=route) for f in window.fires),
    )
  elif change == "lost_tail":
    window = replace(window, fires=window.fires[:-1])
  elif change == "wrong_half":
    window = replace(window, fires=(replace(first, mask=0xCCCCCCCCCCCCCCCC), *tail))
  elif change == "double":
    window = replace(window, fires=(first, *window.fires))
  elif change == "alias":
    window = replace(window, fires=(replace(first, run="other"), *tail))
  else:
    job = replace(job, program=Program(3, "tk1"))
  with pytest.raises(CaptureError) as error:
    cadence(job, window)
  assert error.value.verdict == category


def test_unpinned_or_partial_campaign_does_not_open_a_run(tmp_path: Path) -> None:
  from hardware.coral_nexus.verification.checkers.cu_peak_run import main

  out = tmp_path / "runs"
  inputs = tmp_path / "plan.json"
  inputs.write_text('{"schema":"cn_cu_peak_diagnostic_inputs/v1","cases":{}}')
  options = [
    "--builds",
    str(tmp_path),
    "--packages",
    str(tmp_path),
    "--out",
    str(out),
    "--inputs",
    str(inputs),
  ]

  for pin in ("a" * 64, hashlib.sha256(inputs.read_bytes()).hexdigest()):
    assert main([*options, "--capture", "cu_peak_tk1_n3_i2", "--inputs-sha256", pin]) == 3
    assert not out.exists()


def _pair_events(probe_final: int) -> dict:
  # Wire signals carry a TaskKey but not a Context. In particular their arrival
  # must not be inferred from a P1 helper, retirement or Group's cycle field.
  waves: list[dict] = []
  owners: list[dict] = []
  messages: list[dict] = []
  phases: list[dict] = []
  for ctx, final, released, ack in ((0, 50, 100, 580), (1, probe_final, 260, 490)):
    key = TaskKey(31, 27, ctx, 0, 19).to_wire_fields()
    slot = {"ctx_slot": ctx, "ctx_generation": 9 + ctx}
    owner = {"tile_id": 0, "task_key": key, **slot}
    owners.append({"owner": owner})
    waves.append(
      {
        **slot,
        "wave_id": "probe" if ctx else "peer",
        "program": {"ready_edge": 28 + ctx},
        "admission_edge": 4 + ctx,
        "final_l2_ack_edge": ack,
        "blocks": 1 if ctx else 2,
      }
    )
    messages.append({"type": "PROGRAM_READY", "edge": 28 + ctx, "fields": {"program_id": ctx + 1}})
    messages.append(
      {"type": "TASK_COMMIT_FINAL", "edge": final, "fields": {**slot, **key, "txn_id": 12 + ctx}}
    )
    for index, direction in enumerate(("input_released", "output_ready")):
      edge = ack + 5 if index else released
      fields = {**key, "direction": direction}
      messages.append({"type": "PHASE_SIGNAL", "edge": edge, "fields": fields})
      phases.append({"index": index, "owner": owner, "edge": edge - 2})
  messages.sort(key=lambda m: m["edge"])
  phases.sort(key=lambda p: p["edge"])
  task_events = [
    {"type": m["type"], "cycle": m["edge"] + 103, "fields": m["fields"].copy()}
    for m in messages
    if m["type"] == "PHASE_SIGNAL"
  ]
  return {
    "case": Experiment(Program(3, "tk2"), 2),
    "report": {"admission_edge": 4, "wave_windows": waves},
    "window": {"admissions": owners[::-1]},
    "messages": messages,
    "phases": phases,
    "task_events": task_events,
  }


def test_probe_depends_on_transferred_peer_signal_not_the_internal_helper() -> None:
  early, after = _pair_events(99), _pair_events(101)
  assert check_cohort(policy=DISPATCH_ORDER, **early) == {"final_edges": [50, 99]}
  assert check_cohort(policy=AFTER_PEER_INPUT, **after) == {
    "final_edges": [50, 101],
    "peer_input_edge": 100,
  }
  for policy, sample in (
    (DISPATCH_ORDER, after),
    (AFTER_PEER_INPUT, early),
    (AFTER_PEER_INPUT, _pair_events(100)),
    (DISPATCH_ORDER, _pair_events(100)),
  ):
    with pytest.raises(CaptureError, match=r"^FAIL:"):
      check_cohort(policy=policy, **sample)


@pytest.mark.parametrize("fault", ["wire_key", "receipt", "slot", "early_wire", "early_y", "duplicate"])
def test_wrong_owner_or_early_phase_cannot_authorize_a_probe(fault: str) -> None:
  sample = _pair_events(101)
  wire = next(m for m in sample["messages"] if m["type"] == "PHASE_SIGNAL")
  if fault == "wire_key":
    wire["fields"]["root_launch_generation"] += 1
    sample["task_events"][0]["fields"] = wire["fields"].copy()
  elif fault == "receipt":
    sample["task_events"][0]["fields"]["context_handle"] += 1
  elif fault == "slot":
    first = sample["phases"][0]
    first["owner"] = {**first["owner"], "ctx_generation": 8}
  elif fault == "early_wire":
    wire["edge"] = 97
  elif fault == "early_y":
    sample["phases"][-1]["edge"] = 577
    sample["messages"][-1]["edge"] = 579
  else:
    sample["messages"].append(wire.copy())
  with pytest.raises(CaptureError, match=r"^FAIL:"):
    check_cohort(policy=AFTER_PEER_INPUT, **sample)


def test_single_chain_peer_keeps_the_original_order_in_both_campaigns() -> None:
  for policy in (DISPATCH_ORDER, AFTER_PEER_INPUT):
    for edge in (62, 108):
      sample = _pair_events(edge)
      sample["case"] = Experiment(Program(3, "tk2"), 1)
      sample["report"]["wave_windows"][0]["blocks"] = 1
      if edge < 100:
        assert check_cohort(policy=policy, **sample) == {"final_edges": [50, edge]}
      else:
        with pytest.raises(CaptureError, match=r"^FAIL:"):
          check_cohort(policy=policy, **sample)


def _make_tag(ctx: int, gen: int, seq: int) -> int:
  # Match cu_multi_check._tag_key layout: bit0=ctx, bits[44:13]=op_seq(32b), bits[63:45]=gen.
  return (gen << 45) | ((seq & 0xFFFFFFFF) << 13) | (ctx & 1)


def test_r5_parent_timings_accepts_nonzero_issue_to_e2_delay_and_rejects_violations() -> None:
  from hardware.coral_nexus.verification.checkers.cu_peak_check import ParentBinding
  from hardware.coral_nexus.verification.checkers.cu_peak_run import verify_parent_timings

  case = Experiment(Program(3, "tk2"), 2)
  run = "a" * 64
  probe_owner = (1, 0)
  peer_seqs = [20, 22]
  probe_seqs = [57, 59, 61, 63]
  all_issued: dict[tuple[int, int, int], tuple[int, int, int]] = {}
  bindings: list[ParentBinding] = []
  # Peer on instance 0 with non-zero issue -> e2 delay (2 edges)
  for idx, seq in enumerate(peer_seqs):
    iss = 1000 + 4 * idx
    e2 = iss + 2
    pe = e2 + 5
    ret = pe + 10
    pc = 0x1000 + 4 * seq
    all_issued[0, 0, seq] = (iss, pc, ret)
    bindings.append(ParentBinding(run, 0, 0, seq, pc, _make_tag(0, 0, seq), 0, e2, pe))
  # Probe on instance 2 with non-zero issue -> e2 delay (1 edge) — must NOT hardcode zero delay!
  probe_launches: list[int] = []
  for idx, seq in enumerate(probe_seqs):
    iss = 6000 + 4 * idx
    e2 = iss + 1
    pe = e2 + 6
    ret = pe + 15
    pc = 0x2000 + 4 * seq
    all_issued[1, 0, seq] = (iss, pc, ret)
    probe_launches.append(pe)
    bindings.append(ParentBinding(run, 1, 0, seq, pc, _make_tag(1, 0, seq), 2, e2, pe))

  verify_parent_timings(run, case, probe_owner, probe_seqs, probe_launches, all_issued, tuple(bindings))

  # Probe issue > E2 (exact R5 counterexample)
  bad_probe_issue = dict(all_issued)
  iss, pc, ret = bad_probe_issue[1, 0, 61]
  bad_probe_issue[1, 0, 61] = (bindings[4].e2_edge + 1, pc, ret)
  with pytest.raises(CaptureError, match=r"^FAIL:"):
    verify_parent_timings(
      run, case, probe_owner, probe_seqs, probe_launches, bad_probe_issue, tuple(bindings)
    )

  # Peer (ctx0) issue > E2 must ALSO be rejected
  bad_peer_issue = dict(all_issued)
  iss, pc, ret = bad_peer_issue[0, 0, 20]
  bad_peer_issue[0, 0, 20] = (bindings[0].e2_edge + 1, pc, ret)
  with pytest.raises(CaptureError, match=r"^FAIL:"):
    verify_parent_timings(
      run, case, probe_owner, probe_seqs, probe_launches, bad_peer_issue, tuple(bindings)
    )

  # Cross-generation binding (ctx_generation mismatch)
  bad_gen = list(bindings)
  bad_gen[2] = replace(bad_gen[2], ctx_generation=1, tag=_make_tag(1, 1, 57))
  with pytest.raises(CaptureError, match=r"^FAIL:"):
    verify_parent_timings(run, case, probe_owner, probe_seqs, probe_launches, all_issued, tuple(bad_gen))

  # Wrong parent PC
  bad_pc = list(bindings)
  bad_pc[2] = replace(bad_pc[2], pc=bad_pc[2].pc + 4)
  with pytest.raises(CaptureError, match=r"^FAIL:"):
    verify_parent_timings(run, case, probe_owner, probe_seqs, probe_launches, all_issued, tuple(bad_pc))

  # Wrong tag
  bad_tag = list(bindings)
  bad_tag[2] = replace(bad_tag[2], tag=_make_tag(1, 0, 58))
  with pytest.raises(CaptureError, match=r"^FAIL:"):
    verify_parent_timings(run, case, probe_owner, probe_seqs, probe_launches, all_issued, tuple(bad_tag))

  # Wrong instance for probe (instance 1 instead of 2) & for peer (instance 2 instead of 0/1)
  bad_probe_inst = list(bindings)
  bad_probe_inst[2] = replace(bad_probe_inst[2], instance=1)
  with pytest.raises(CaptureError, match=r"^FAIL:"):
    verify_parent_timings(
      run, case, probe_owner, probe_seqs, probe_launches, all_issued, tuple(bad_probe_inst)
    )

  bad_peer_inst = list(bindings)
  bad_peer_inst[0] = replace(bad_peer_inst[0], instance=2)
  with pytest.raises(CaptureError, match=r"^FAIL:"):
    verify_parent_timings(
      run, case, probe_owner, probe_seqs, probe_launches, all_issued, tuple(bad_peer_inst)
    )

  # Wrong run digest
  bad_run = list(bindings)
  bad_run[2] = replace(bad_run[2], run="b" * 64)
  with pytest.raises(CaptureError, match=r"^FAIL:"):
    verify_parent_timings(run, case, probe_owner, probe_seqs, probe_launches, all_issued, tuple(bad_run))

  # PE launch after retirement
  bad_ret = dict(all_issued)
  iss, pc, ret = bad_ret[1, 0, 57]
  bad_ret[1, 0, 57] = (iss, pc, bindings[2].pe_launch_edge - 1)
  with pytest.raises(CaptureError, match=r"^FAIL:"):
    verify_parent_timings(run, case, probe_owner, probe_seqs, probe_launches, bad_ret, tuple(bindings))
