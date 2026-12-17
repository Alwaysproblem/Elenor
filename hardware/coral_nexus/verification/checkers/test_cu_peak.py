"""T043-P arithmetic counterexamples. These are reader tests, not measured calibration data."""

from __future__ import annotations

import hashlib
from dataclasses import replace
from fractions import Fraction
from pathlib import Path

import pytest

from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError
from hardware.coral_nexus.verification.checkers.cu_peak_plan import Experiment, Program
from hardware.coral_nexus.verification.checkers.cu_peak_rates import cadence
from hardware.coral_nexus.verification.contracts import cu_perf_work_v2 as work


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
