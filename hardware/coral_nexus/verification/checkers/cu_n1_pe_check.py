"""Join N1 v1 strip counts and independent P1 mask samples to live, retired matrix parents.

The ordinary regrade owns the program, admissions and chain state. Verify the priming
generations identically, but only count physical work from the measured generations.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from hardware.coral_nexus.verification.checkers import cu_workload_pe as pe
from hardware.coral_nexus.verification.checkers.cu_edges_check import (
  CaptureError,
  events,
  fail,
  iter_pair_rows,
  owner_key,
  read_pair_window,
  uint,
)
from hardware.coral_nexus.verification.checkers.cu_execution_check import _missing
from hardware.coral_nexus.verification.checkers.cu_multi_check import _CLASS, _tag_key
from hardware.coral_nexus.verification.checkers.cu_multi_program import decode_tss
from hardware.coral_nexus.verification.checkers.cu_n1_pe_stream import iter_n1_pe_rows, n1_pe_bound
from hardware.coral_nexus.verification.contracts import cu_perf_work_v2 as work
from hardware.coral_nexus.verification.contracts.cu_perf_observation_v1 import ObservationError
from pipeline_validator.package import PackageError, parse_strict
from pipeline_validator.package.cu_progress import _family_modes

if TYPE_CHECKING:
  from hardware.coral_nexus.verification.checkers.cu_workload_run import PreparedRow

_STRIP = frozenset(("pe_block", "strip", "mt_index", "tag", "mask", "valid_lanes"))
_COUNT = frozenset(
  (
    "stage",
    "pe_block",
    "strip",
    "mt_index",
    "op_seq",
    "ctx_slot",
    "ctx_generation",
    "valid_lanes",
    "logical_chain",
  )
)
_ROW = frozenset(
  ("edge", "run", "tile", "instance", "owner", "phase_generation", "chain", "frontend", "compute")
)
_CHAIN = frozenset(
  (
    "logical_chain",
    "am_bank",
    "move_key",
    "logical_slot",
    "incarnation",
    "frame_generation",
    "program_epoch",
  )
)
_E2 = frozenset(("stage", "lane", "tag", "ctx_slot", "pc", "class"))
_MODE = _E2.union(("accepted", "mt_index", "mtype", "vtype", "vl", "drain_row"))
# coral_tile_scalar_top.sv VME_N: the E2 accept and mode-check lanes of one Tile.
_LANES = 4
# The block record that cu_workloads_check.grade_mac_rows publishes, in its own field order.
_BLOCK = (
  "ctx_slot",
  "ctx_generation",
  "dispatch_ordinal",
  "phase_generation",
  "logical_chain",
  "incarnation",
  "instance",
  "am_bank",
  "useful_macs",
)


def check_strip(
  sample: dict, counted: dict, *, tag: int, route: work.Route, run: str, edge: int
) -> work.Fire:
  """Match the complete E2 tag (including the ROB slot and its generation), not just the count."""
  if (
    not isinstance(sample, dict)
    or not isinstance(counted, dict)
    or sample.keys() != _STRIP
    or counted.keys() != _COUNT
  ):
    _missing("companion PE event or v1 count with unknown or missing fields")
  quad, strip = uint(sample, "pe_block", 2), uint(sample, "strip", 2)
  mt, lanes, mask = uint(sample, "mt_index", 4), uint(sample, "valid_lanes", 32), uint(sample, "mask")
  actual = uint(sample, "tag")
  ctx, gen, seq = _tag_key(actual)
  if (
    counted["stage"] != "bf16_pe_accept"
    or (uint(counted, "pe_block", 2), uint(counted, "strip", 2), uint(counted, "mt_index"))
    != (quad, strip, mt)
    or uint(counted, "valid_lanes", 32) != lanes
    or actual != tag
    or (ctx, gen, seq)
    != (uint(counted, "ctx_slot", 1), uint(counted, "ctx_generation", 16), uint(counted, "op_seq", 32))
    or route.owner[1:3] != (ctx, gen)
    or uint(counted, "logical_chain") != route.chain
    or mt != 4 * route.bank
    or route.instance
  ):
    fail("N1 PE strip differs from its v1 count, full parent tag or granted route")
  if not lanes or mask.bit_count() != 2 * lanes:
    fail("N1 PE strip lane count differs from its actual byte mask")
  return work.Fire(run, edge, route, seq, quad, strip, mask, lanes)


@dataclass(slots=True)
class _Seen:
  """One retired matrix parent between its E2 tile accept and its settled mode check."""

  tag: int
  task: pe._Task
  op: pe._Op
  accepted: int
  lane: int
  checked: int = 0


class _Join:
  """Qualify companion rows against the live ``pe._Capture`` state; own no lease or transport state."""

  def __init__(self, capture: pe._Capture, run: str) -> None:
    self.capture = capture
    self.run = run
    self.owners = {owner[1:3]: task for owner, task in capture.tasks.items()}
    self.order = {key: iter(t.ops) for key, t in self.owners.items()}
    self.parents: dict[tuple[int, int, int], _Seen] = {}

  def row(self, sample: dict, counted: dict, edge: int) -> None:
    """Qualify one companion row against the v1 row of the same edge, before either advances."""
    capture = self.capture
    if sample.keys() != _ROW:
      _missing("companion row with unknown or missing fields")
    if sample["edge"] != edge or sample["run"] != self.run or counted["run"] != self.run:
      fail("companion row is not the v1 row's edge and run")
    owner = sample["owner"]
    if owner is None:
      if (
        sample["phase_generation"] is not None
        or sample["chain"] is not None
        or counted["owner"] is not None
      ):
        fail("companion idle state differs from the v1 lease")
    else:
      key, phase = owner_key(owner), uint(sample, "phase_generation")
      task = capture.tasks.get(key)
      if (
        task is None
        or counted["owner"] is None
        or owner_key(counted["owner"]) != key
        or uint(counted, "phase_generation") != phase
        or len(task.live) != 1
      ):
        fail("companion lease differs from the v1 lease or the single live N1 chain")
      self._chain(sample["chain"], task, next(iter(task.live.values())), phase)
    self._frontend(events(sample, "frontend"), edge)
    self._compute(events(sample, "compute"), events(counted, "compute"), edge)

  def _chain(self, chain: Any, task: pe._Task, block: pe._Block, phase: int) -> None:
    """The latched lease fields must match the v1 chain open W6 key, never a static slot number."""
    if not isinstance(chain, dict) or chain.keys() != _CHAIN:
      _missing("companion chain with unknown or missing fields")
    route, lease = block.route, block.chain
    if route is None or lease is None:
      fail("companion chain without its v1 chain grant")
    if (
      uint(chain, "logical_chain", 6) != route.chain
      or uint(chain, "am_bank", 1) != route.bank
      or uint(chain, "move_key", 32) != lease.entry["move_key"]
      or uint(chain, "logical_slot") != lease.entry["logical_slot"]
      or uint(chain, "incarnation") != route.incarnation
      or uint(chain, "frame_generation") != task.frame
      or uint(chain, "program_epoch") != lease.binding.grant.program_epoch
      or route.phase != phase
    ):
      fail("companion chain key, epoch, frame, bank or grant differs from the v1 chain open")

  def _frontend(self, frontend: list[dict], edge: int) -> None:
    last = (-1, -1)
    for event in frontend:
      stage = event.get("stage")
      if stage == "e2":
        if event.keys() != _E2:
          _missing("companion E2 event with unknown or missing fields")
        order = 0
      elif stage == "mode":
        if event.keys() != _MODE:
          _missing("companion mode event with unknown or missing fields")
        order = 1
      else:
        _missing("unknown companion frontend stage")
      tag, lane = uint(event, "tag"), uint(event, "lane", 4)
      key = (lane, order)
      if lane >= _LANES or key <= last or uint(event, "ctx_slot", 1) != tag & 1:
        fail("companion frontend lane order, duplicate or Context differs")
      last = key
      if order == 0:
        self._e2(event, tag, edge, lane)
      else:
        self._mode(event, tag, edge, lane)

  def _granted(self, task: pe._Task, op: pe._Op, edge: int) -> work.Route:
    """The route of a parent that is live on its accepted N1 chain and not yet retired."""
    block = op.block
    route, chain = block.route, block.chain
    if (
      route is None
      or chain is None
      or task.live.get(block.ordinal) is not block
      or not chain.entry["accepted"] < edge <= op.retired
    ):
      fail("matrix event outside its live granted N1 chain or retired lifetime")
    return route

  def _e2(self, event: dict, tag: int, edge: int, lane: int) -> None:
    ctx, gen, seq = _tag_key(tag)
    task = self.owners.get((ctx, gen))
    op = task.ops.get(seq) if task else None
    if (
      task is None
      or op is None
      or next(self.order[ctx, gen], None) != seq
      or uint(event, "class", 4) != _CLASS[op.step]
      or uint(event, "pc", 32) != op.pc
    ):
      fail("unowned, repeated or wrongly identified E2 tile accept")
    self._granted(task, op, edge)
    self.parents[ctx, gen, seq] = _Seen(tag, task, op, edge, lane)

  def _mode(self, event: dict, tag: int, edge: int, lane: int) -> None:
    parent = self.parents.get(_tag_key(tag))
    # RvvFrontEnd registers inst_accepted[i] into valid_slot_q[i] together with inst_q[i].
    # A successful, non-flushed tile instruction settles in that lane on the very next edge.
    if (
      parent is None
      or parent.tag != tag
      or parent.lane != lane
      or parent.checked
      or edge != parent.accepted + 1
    ):
      fail("mode check without its E2 parent, repeated or displaced")
    op, task = parent.op, parent.task
    if uint(event, "pc", 32) != op.pc or uint(event, "class", 4) != _CLASS[op.step]:
      fail("mode check differs from its E2 parent instruction")
    self._granted(task, op, edge)
    mode = _family_modes(task.family).get((uint(event, "mtype", 32), uint(event, "vtype", 32)))
    drain = uint(event, "drain_row", 32)
    if (
      not uint(event, "accepted", 1)
      or not mode
      or mode["name"] != op.mode
      or uint(event, "mt_index", 4) != op.mt
      or uint(event, "vl", 8) != op.tn
      or (op.step == "drain" and decode_tss(drain) != (op.mt, op.row))
    ):
      fail("rejected or wrong physical matrix mode")
    parent.checked = edge

  def _compute(self, compute: list[dict], counted: list[dict], edge: int) -> None:
    previous = -1
    for index, sample in enumerate(compute):
      if not isinstance(sample, dict) or sample.keys() != _STRIP:
        _missing("companion PE event with unknown or missing fields")
      if index >= len(counted) or not uint(sample, "mask"):
        fail("companion zero-mask or extra BF16 PE accept absent from the v1 lane counts")
      count = counted[index]
      parent = self.parents.get(
        (uint(count, "ctx_slot"), uint(count, "ctx_generation"), uint(count, "op_seq"))
      )
      quad = uint(count, "pe_block", 2)
      if parent is None or parent.op.step != "mac" or not 0 < parent.checked < edge:
        fail("companion PE strip without its settled MAC parent")
      if quad <= previous:
        fail("companion PE blocks are duplicated or out of block order")
      previous = quad
      route = self._granted(parent.task, parent.op, edge)
      parent.task.fires.append(
        check_strip(sample, count, tag=parent.tag, route=route, run=self.run, edge=edge)
      )
    if len(compute) != len(counted):
      fail("companion PE accepts do not match the v1 counts one to one")

  def finish(self, run: str) -> work.Window:
    """Close every wave on its own, then return the measured blocks and strips only."""
    measured: list[pe._Task] = []
    blocks: list[work.Block] = []
    fires: list[work.Fire] = []
    for task in sorted(self.capture.tasks.values(), key=lambda t: t.owner[5]):
      actual = task.finish(run)
      if sum(actual) != task.wave.case.useful_macs:
        fail("physical MAC work differs from independent wave oracle")
      for seq in task.ops:
        parent = self.parents.get((task.owner[1], task.owner[2], seq))
        if parent is None or not parent.checked:
          _missing("retired matrix parent without its E2 tile accept or settled mode")
      parts = []
      for b in task.blocks.values():
        if b.route is None:
          _missing("missing chain grant")
        parts.append(work.Block(b.route, task.m, task.n, task.k, tuple(b.steps)))
      window = work.Window(task.target, run, task.first, task.last, tuple(parts), tuple(task.fires))
      if len(window.fires) != task.count or work.count_work(window) != actual:
        fail("physical masks disagree with the counted N1 strips")
      if not task.wave.warmup:
        measured.append(task)
        blocks.extend(window.blocks)
        fires.extend(window.fires)
    targets = {t.target for t in measured}
    if len(targets) != 1:
      _missing("no measured N1 wave with one target and mode")
    fires.sort(key=lambda f: f.edge)
    return work.Window(
      targets.pop(),
      run,
      min(t.first for t in measured),
      max(t.last for t in measured),
      tuple(blocks),
      tuple(fires),
    )


def grade_n1_pe(prepared: PreparedRow, dest: Path, report: dict) -> work.Window:
  """Check the explicitly selected N1 companion after regrading the pair, not a saved report."""
  from hardware.coral_nexus.verification.checkers.cu_regrade import same_json

  try:
    if not n1_pe_bound(prepared):
      raise CaptureError("input_error", "the N1 PE sidecar was not explicitly requested")
    row = prepared.row
    runs = report.get("runs")
    nonce = runs.get("passive") if isinstance(runs, dict) else None
    if (
      report.get("verdict") != "PASS"
      or report.get("row") != row.name
      or report.get("target") != row.target
      or report.get("temperature") != row.temperature
      or not isinstance(nonce, str)
      or not re.fullmatch("[0-9a-f]{32}", nonce)
      or not isinstance(report.get("wave_windows"), list)
    ):
      raise CaptureError("input_error", "report is not the successful regrade of this N1 row")
    passive = dest / "passive"
    window = read_pair_window(dest / "normal", passive)
    raw = (passive / "manifest.json").read_bytes()
    run = hashlib.sha256(raw).hexdigest()
    manifest = parse_strict(raw.decode())
    if not same_json(
      manifest, prepared.identity | {"mode": "passive", "nonce": nonce, "admissions": window["admissions"]}
    ):
      raise CaptureError("input_error", "passive session differs from the authorized N1 PE diagnostic")
    capture = pe._Capture(
      pe._tasks(
        list(row.waves),
        prepared.images,
        prepared.progress,
        passive,
        prepared.target,
        window,
        report,
        manifest,
      ),
      1,
      uint(manifest, "program_epoch"),
    )
    join = _Join(capture, run)
    for line, (counted, sample) in enumerate(
      zip(iter_pair_rows(passive, window, instances=1), iter_n1_pe_rows(passive, window), strict=True), 2
    ):
      join.row(sample, counted, counted["edge"])
      capture.sample([counted], [line], counted["edge"])
    whole = join.finish(run)
    old = report.get("vme_edges")
    if not isinstance(old, dict) or not isinstance(old.get("blocks"), list):
      raise CaptureError("input_error", "report lacks the regraded v1 strip counts")
    lanes: dict[work.Route, int] = {}
    for fire in whole.fires:
      lanes[fire.route] = lanes.get(fire.route, 0) + fire.valid_lanes
    total = sum(lanes.values())
    if (
      old.get("run") != run
      or old.get("m_fires") != len(whole.fires)
      or old.get("useful_macs") != total
      or old.get("m_valid_lanes") != total
      or report.get("useful_macs") != total
      or (whole.first, whole.last) != (report.get("admission_edge"), report.get("final_l2_ack_edge"))
    ):
      raise CaptureError("input_error", "report is not the regrade of this N1 PE pair")
    if len(old["blocks"]) != len(whole.blocks):
      raise CaptureError("input_error", "regraded blocks differ from the physical blocks")
    for block, prior in zip(whole.blocks, old["blocks"], strict=True):
      route = block.route
      if not isinstance(prior, dict) or (
        route.owner[1],
        route.owner[2],
        route.owner[5],
        route.phase,
        route.chain,
        route.incarnation,
        route.instance,
        route.bank,
        lanes.get(route),
      ) != tuple(prior.get(k) for k in _BLOCK):
        raise CaptureError("input_error", "regraded block differs from its physical route or lanes")
    return whole
  except CaptureError:
    raise
  except ObservationError as exc:
    raise CaptureError(exc.code, exc.detail) from exc
  except PackageError as exc:
    raise CaptureError("input_error", f"invalid CU workload identity: {exc}") from exc
  except (OSError, ValueError, KeyError, TypeError, IndexError, AttributeError) as exc:
    raise CaptureError("INCOMPLETE", f"missing or malformed N1 PE evidence: {exc}") from exc
