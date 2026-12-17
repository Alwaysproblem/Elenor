"""Diagnostic rates on the entire predeclared MAC sequence, including all launch bubbles."""

from __future__ import annotations

from fractions import Fraction
from itertools import pairwise

from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError, fail
from hardware.coral_nexus.verification.checkers.cu_gate_peak_v2 import geometry
from hardware.coral_nexus.verification.checkers.cu_peak_plan import PARENTS, Experiment
from hardware.coral_nexus.verification.contracts import cu_perf_work_v2 as work
from hardware.coral_nexus.verification.contracts.cu_perf_observation_v1 import ObservationError


def cadence(case: Experiment, sample: work.Window) -> dict:
  """A complete but slow trace is a measurement. A malformed trace is not one."""
  p = case.program
  if (sample.target.name, sample.target.mode) != (p.target, p.mode):
    raise CaptureError("input_error", "foreign calibration target or mode")
  shape = geometry(sample.target)
  try:
    counts = work.count_work(sample)
  except ObservationError as exc:
    raise CaptureError(exc.code, exc.detail) from exc
  if len(sample.blocks) != 1:
    fail("calibration must isolate the probe chain from all peer work")
  block = sample.blocks[0]
  route = block.route
  if (
    route.instance != case.instance
    or route.owner[1] != int(case.instance != 0)
    or (block.m, block.n, block.k) != (p.m, p.tn, p.k)
    or block.last_tn not in (None, p.tn)
    or len(block.steps) != PARENTS
    or sample.first != sample.fires[0].edge
    or sample.last != sample.fires[-1].edge
  ):
    fail("wrong probe, full-width extent or first/last PE edge")

  # count_work has proved strip uniqueness, coverage and all four skew offsets.
  launches = [f.edge for f in sample.fires if f.pe_block == 0 and f.strip == 0]
  intervals = [b - a for a, b in pairwise(launches)]
  period = shape["initiation_interval"]
  if len(launches) != PARENTS or min(intervals) < period:
    fail("overlapping or missing leading PE strips")
  per_parent = p.m * p.tn * p.tk
  expected = per_parent // period
  # This is the *fixed* T039 cut, not a window shifted to the second actual
  # launch. A later-than-expected start must cost capacity inside the cut.
  first, stop = sample.first + period, sample.first + PARENTS * period
  steady = sum(f.valid_lanes for f in sample.fires if first <= f.edge < stop)
  reached = all(gap == period for gap in intervals)
  if reached != (steady == expected * (stop - first)):
    fail("whole-period lane integral disagrees with consecutive launches")
  if reached:
    try:
      measured = work._saturated_instance(sample, expected)
    except ObservationError as exc:
      raise CaptureError(exc.code, exc.detail) from exc
    if measured != case.instance:
      fail("saturation on the wrong VME")
  # A second diagnostic: the work per launch period over every gap, including
  # the *first* delayed successor. Not a peak, utilization, or task throughput.
  rate = Fraction(per_parent * len(intervals), launches[-1] - launches[0])
  return {
    "instance": case.instance,
    "mode": p.mode,
    "run": sample.run,
    "library_sha256": sample.target.library_sha256,
    "geometry": shape,
    "first_edge": sample.first,
    "last_edge": sample.last,
    "by_instance": list(counts),
    "strips": len(sample.fires),
    "launch_edges": launches,
    "launch_intervals": intervals,
    "op_seq": [seq for seq, _ in block.steps],
    "nominal": {"first": first, "stop": stop, "macs": steady},
    "theoretical_macs_per_edge": expected,
    "cadence_macs_per_edge": [rate.numerator, rate.denominator],
    "saturation": "REACHED" if reached else "NOT_REACHED",
  }
