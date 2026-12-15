"""T039: useful BF16 work and utilization facts, not an execution or performance grant.

The reviewer supplies one authenticated, single-mode window: target and DUT bounds from
independent evidence, Blocks from the work oracle and ordered MAC proof, Fires from the
complete effective PE stream joined to accepted parents and their latched grants. Never
synthesize a Fire or its mask from the proof. In particular, counts alone (legacy N1
cn_cu_probe.inc) do not identify the active BF16 halfwords.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from fractions import Fraction
from functools import cache
from pathlib import Path

from hardware.coral_nexus.verification.contracts.cu_perf_observation_v1 import ObservationError
from hardware.coral_nexus.verification.contracts.cu_perf_observation_v2 import _read_pin


@cache
def _targets() -> dict[str, tuple[int, str]]:
  # Pin the reviewed projection rather than maintaining another roster of capability hashes.
  path = Path(__file__).resolve().parents[2] / "protocol/cu_exec_v3.json"
  raw = _read_pin(path, "577e81155b1998f62dc7301f050872bf4e23627d3668d2705e2ded7767e31562")
  return {
    name: (target["physical_instance_count"], target["capabilities_sha256"])
    for name, target in json.loads(raw)["targets"]["supported"].items()
  }


# w3_numeric_profile_v1.yaml:87-117; rvv_backend_define.svh:206-220. VLEN=128,
# COMPRATIO=4/TE. Each quadrant accepts two rows by eight columns per strip.
_TE = 128 // 8
_SIDE = _TE // 2
_STRIPS = _TE // 4
_ROWS = _SIDE // _STRIPS
_MODES = {"BF16-MAC-TK2": (_TE, 2), "BF16-MAC-TK1": (_TE, 1), "BF16-TAIL": (12, 1)}
# Zvt/zvt_pe_array.sv:214-231,311-339. Both allowed TM exceed TE/2: cntMax00=3.
# The other quadrants trail the leading strip, not extra serial issue cycles.
_SKEW = (0, 1, 1, 2)


@dataclass(frozen=True, slots=True)
class Target:
  name: str
  mode: str
  library_sha256: str
  instances: int
  capabilities_sha256: str


@dataclass(frozen=True, slots=True)
class Route:
  owner: tuple[int, ...]  # cu_edges_check.owner_key, including the entire Task key
  phase: int  # phase_generation
  chain: int
  incarnation: int
  instance: int
  bank: int


@dataclass(frozen=True, slots=True)
class Block:
  route: Route
  m: int
  n: int
  k: int
  steps: tuple[tuple[int, int], ...]  # (DUT op_seq, consumed_k), both zero-based
  last_tn: int | None = None  # Legacy masked TK2 ablations narrow only the final parent, not all K.


@dataclass(frozen=True, slots=True)
class Fire:
  run: str
  edge: int
  route: Route
  op_seq: int
  pe_block: int
  strip: int
  mask: int | None
  valid_lanes: int


@dataclass(frozen=True, slots=True)
class Window:
  target: Target
  run: str
  first: int
  last: int
  blocks: tuple[Block, ...]
  fires: tuple[Fire, ...]  # nondecreasing DUT edge, including simultaneous instances


@dataclass(frozen=True, slots=True)
class WorkFacts:
  useful_macs: int
  by_instance: tuple[int, ...]
  edges: int
  macs_per_edge: Fraction
  peak_per_instance: int
  total_peak: int
  utilization: Fraction


def _uint(value: int, field: str, bits: int = 64) -> None:
  if type(value) is not int or not 0 <= value < 1 << bits:
    raise ObservationError("input_error", f"invalid unsigned {field}")


def _route(route: Route) -> None:
  if type(route) is not Route or type(route.owner) is not tuple or len(route.owner) != 8:
    raise ObservationError("input_error", "invalid PE route or Task owner")
  for part in route.owner:
    _uint(part, "owner")
  if route.owner[0] != 0 or route.owner[1] >= 2:
    raise ObservationError("input_error", "not a oneTile C2 owner")
  _uint(route.phase, "phase_generation")
  _uint(route.chain, "logical_chain", 6)
  _uint(route.incarnation, "incarnation")
  _uint(route.instance, "instance")
  _uint(route.bank, "am_bank", 1)


def _mode(window: Window) -> tuple[int, int]:
  if type(window) is not Window or type(window.target) is not Target:
    raise ObservationError("input_error", "expected a target-bound work window")
  target = window.target
  _uint(target.instances, "physical_instance_count")
  if (
    type(target.name) is not str
    or type(target.capabilities_sha256) is not str
    or _targets().get(target.name) != (target.instances, target.capabilities_sha256)
    or type(target.library_sha256) is not str
    or not re.fullmatch("[0-9a-f]{64}", target.library_sha256)
    or not target.library_sha256.strip("0")
    or type(target.mode) is not str
    or target.mode not in _MODES
  ):
    raise ObservationError("input_error", "unknown BF16 target, capability, library or mode")
  _uint(window.first, "first DUT edge")
  _uint(window.last, "last DUT edge")
  if window.last >= 1 << 32:
    raise ObservationError("INCOMPLETE", "DUT edge overflow")
  if type(window.run) is not str or not window.run.strip() or window.first > window.last:
    raise ObservationError("input_error", "invalid run or inclusive DUT window")
  if type(window.blocks) is not tuple or type(window.fires) is not tuple:
    raise ObservationError("input_error", "expected immutable blocks and accepted PE rows")
  if not window.blocks:
    raise ObservationError("INCOMPLETE", "missing reference blocks")
  return _MODES[target.mode]


def _masks(m: int, n: int, tk: int) -> tuple[int, ...]:
  # Zvt/zvt_pe_array.sv:78-100 and zvt_pe_block.sv:76,106. One nibble per
  # cell: TK1 enables 0011, never 1100; TK2 enables 1111. Both TM are even.
  cell = (1 << (2 * tk)) - 1
  masks = []
  for quadrant in range(len(_SKEW)):
    cols = min(_SIDE, max(0, n - (quadrant % 2) * _SIDE))
    row = sum(cell << (4 * col) for col in range(cols))
    pair = row | (row << (4 * _SIDE))
    for strip in range(_STRIPS):
      start = (quadrant // 2) * _SIDE + strip * _ROWS
      masks.append(pair if start < m else 0)
  return tuple(masks)


@dataclass(slots=True)
class _Parent:
  route: Route
  masks: tuple[int, ...]
  seen: int = 0  # one bit per (quadrant, strip), not a set entry per MAC
  launch: int | None = None


def _plan(window: Window, tm: int, tk: int) -> dict[tuple[int, int, int], _Parent]:
  parents: dict[tuple[int, int, int], _Parent] = {}
  logical = set()
  for block in window.blocks:
    if type(block) is not Block or type(block.steps) is not tuple:
      raise ObservationError("input_error", "invalid logical work block")
    route = block.route
    _route(route)
    identity = (route.owner, route.phase, route.chain, route.incarnation)
    if identity in logical:
      raise ObservationError("FAIL", "duplicate logical block, even if rerouted")
    logical.add(identity)
    _uint(block.m, "M", 32)
    _uint(block.n, "N", 32)
    _uint(block.k, "K", 32)
    # cu_progress.py:145-165; cu_pipeline_check.py:_reference restricts TN
    # only for the last two K terms of a masked three-block control.
    if (
      route.instance >= window.target.instances
      or block.m != tm
      or not 1 <= block.n <= _TE
      or (tm == _TE and block.n != _TE)
      or not block.k
      or block.k % tk
    ):
      raise ObservationError("input_error", "block shape, instance or K incompatible with mode")
    masks = _masks(tm, block.n, tk)
    final_masks = masks
    if block.last_tn is not None:
      _uint(block.last_tn, "last TN", 32)
      if tk != 2 or block.last_tn not in (8, 12, _TE):
        raise ObservationError("input_error", "invalid final TK2 mask")
      final_masks = _masks(tm, block.last_tn, tk)
    previous = -1
    for index, step in enumerate(block.steps):
      if type(step) is not tuple or len(step) != 2:
        raise ObservationError("input_error", "invalid MAC proof step")
      seq, consumed = step
      _uint(seq, "op_seq", 32)
      _uint(consumed, "consumed_k", 32)
      key = (route.owner[1], route.owner[2], seq)
      if seq <= previous or key in parents or consumed != index * tk or consumed >= block.k:
        raise ObservationError("FAIL", "duplicate parent or noncontiguous, repeated or padded K")
      parents[key] = _Parent(route, final_masks if consumed + tk == block.k else masks)
      previous = seq
    if len(block.steps) * tk != block.k:
      raise ObservationError("INCOMPLETE", "missing reference K steps")
  return parents


def count_work(window: Window) -> tuple[int, ...]:
  """Reconcile useful MACs by physical instance, including zeros; no peak needed."""
  tm, tk = _mode(window)
  parents = _plan(window, tm, tk)
  counts = [0] * window.target.instances
  previous = window.first
  occupied = 0
  for fire in window.fires:
    if type(fire) is not Fire or type(fire.run) is not str:
      raise ObservationError("input_error", "invalid accepted PE row")
    _uint(fire.edge, "PE edge", 32)
    _uint(fire.op_seq, "op_seq", 32)
    _uint(fire.pe_block, "pe_block", 2)
    _uint(fire.strip, "strip", 2)
    _uint(fire.valid_lanes, "valid_lanes", 32)
    _route(fire.route)
    if fire.run != window.run or not previous <= fire.edge <= window.last:
      raise ObservationError("FAIL", "cross-run, out-of-window or reordered PE row")
    owner = fire.route.owner
    parent = parents.get((owner[1], owner[2], fire.op_seq))
    if parent is None or parent.route != fire.route:
      raise ObservationError("FAIL", "PE parent, owner, phase, chain, incarnation, instance or bank")
    instance = fire.route.instance
    if fire.edge != previous:
      occupied = 0
      previous = fire.edge
    slot = 1 << (instance * len(_SKEW) + fire.pe_block)
    index = fire.pe_block * _STRIPS + fire.strip
    if occupied & slot or parent.seen & (1 << index):
      raise ObservationError("FAIL", "duplicate physical PE slot or logical strip")
    occupied |= slot
    parent.seen |= 1 << index
    if fire.mask is None:
      raise ObservationError("INCOMPLETE", "missing actual BF16 PE byte mask")
    _uint(fire.mask, "PE mask")
    if not fire.mask or fire.mask != parent.masks[index] or fire.mask.bit_count() != 2 * fire.valid_lanes:
      raise ObservationError("FAIL", "wrong BF16 mask, padding or lane count")
    launch = fire.edge - fire.strip - _SKEW[fire.pe_block]
    if parent.launch is not None and parent.launch != launch:
      raise ObservationError("FAIL", "PE strips disagree on parent launch cadence")
    parent.launch = launch
    counts[instance] += fire.valid_lanes

  # All observed strips are distinct, in-range, and have exact masks. Equality
  # with the independent logical volume therefore also proves no active holes.
  total = sum(counts)
  if total >= 1 << 32:
    raise ObservationError("INCOMPLETE", "m_valid_lanes overflow")
  expected = sum(b.m * (b.n * (b.k - tk) + (b.last_tn or b.n) * tk) for b in window.blocks)
  if total != expected:
    raise ObservationError("INCOMPLETE", "missing active PE work")
  last: dict[Route, int] = {}
  for parent in parents.values():  # insertion order is logical K order within each route
    if parent.launch is None or parent.launch <= last.get(parent.route, -1):
      raise ObservationError("FAIL", "out-of-order K launch")
    last[parent.route] = parent.launch
  return tuple(counts)


def _saturated_instance(witness: Window, peak: int) -> int:
  counts = count_work(witness)
  instance = witness.blocks[0].route.instance
  if any(
    b.n != _TE or b.last_tn not in (None, _TE) or b.route.instance != instance for b in witness.blocks
  ):
    raise ObservationError("FAIL", "saturation requires full TN on one physical instance")
  steps = sum(len(b.steps) for b in witness.blocks)
  if steps < 2:
    raise ObservationError("INCOMPLETE", "saturation needs consecutive launches")
  # Full commands include staggered fill and drain. Measure *actual* steady PE
  # lanes over whole periods from the second launch through the last leading
  # strip, never the maximum busy edge or a conveniently cropped sub-interval.
  start = witness.first + _STRIPS
  stop = witness.first + steps * _STRIPS
  steady = sum(f.valid_lanes for f in witness.fires if start <= f.edge < stop)
  if (
    witness.fires[0].edge != witness.first
    or witness.fires[-1].edge != witness.last
    or counts[instance] != peak * steps * _STRIPS
    or steady != peak * (stop - start)
  ):
    raise ObservationError("FAIL", "saturation window or steady PE rate disagrees with mode peak")
  return instance


def measure_work(window: Window, saturation: tuple[Window, ...]) -> WorkFacts:
  """Require independent same-library and same-mode calibration for every configured VME."""
  counts = count_work(window)
  target = window.target
  if target.instances == 4:
    raise ObservationError("input_error", "N4 is functional evidence only")
  if type(saturation) is not tuple:
    raise ObservationError("input_error", "expected saturation windows")
  tm, tk = _MODES[target.mode]
  peak = tm * _TE * tk // _STRIPS
  instances = set()
  runs = {window.run}
  for witness in saturation:
    if type(witness) is not Window or witness.target != target:
      raise ObservationError("input_error", "saturation target, mode or library mismatch")
    instance = _saturated_instance(witness, peak)
    if witness.run in runs or instance in instances:
      raise ObservationError("input_error", "reused saturation run or instance")
    runs.add(witness.run)
    instances.add(instance)
  if len(instances) != target.instances:
    raise ObservationError("INCOMPLETE", "missing saturation for a configured instance")
  edges = window.last - window.first + 1
  total = sum(counts)
  total_peak = peak * target.instances
  return WorkFacts(
    total, counts, edges, Fraction(total, edges), peak, total_peak, Fraction(total, edges * total_peak)
  )
