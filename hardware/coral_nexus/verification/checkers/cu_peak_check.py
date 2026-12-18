"""T043-P: physical BF16 work of one probe VME while a real peer holds every lower instance.

One cold pair, one generation per Context. N=1 replays the T043-N sidecar join. N>=2 feeds each
dense v1 edge to the T040 workload reader and to the T042 saturation reader together, and both
must attribute every PE strip alike. The returned Window holds only the probe's chain on the
measured instance; the peer's chains are checked and reported, never credited. No rate,
saturation or threshold is decided here: a slow but complete trace remains a measurement.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from hardware.coral_nexus.verification.checkers import (
  cu_gate_peak_v2 as saturation,
  cu_peak_plan as plan,
  cu_workload_pe as pe,
)
from hardware.coral_nexus.verification.checkers.cu_edges_check import (
  CaptureError,
  events,
  fail,
  iter_pair_rows,
  owner_key,
  uint,
)
from hardware.coral_nexus.verification.checkers.cu_execution_check import _missing
from hardware.coral_nexus.verification.checkers.cu_multi_check import _tag_key
from hardware.coral_nexus.verification.checkers.cu_n1_pe_check import _Join
from hardware.coral_nexus.verification.checkers.cu_n1_pe_stream import iter_n1_pe_rows, n1_pe_bound
from hardware.coral_nexus.verification.checkers.rvv_at06_check import iter_retirements_raw
from hardware.coral_nexus.verification.contracts import cu_perf_work_v2 as work
from hardware.coral_nexus.verification.contracts.cu_perf_observation_v1 import ObservationError
from pipeline_validator.package import PackageError, parse_strict

if TYPE_CHECKING:
  from hardware.coral_nexus.verification.checkers.cu_workload_run import PreparedRow
  from hardware.coral_nexus.verification.checkers.cu_workload_schedule import WaveSpec


@dataclass(frozen=True, slots=True)
class ParentBinding:
  """Authenticated cross-stream identity tying one MAC parent's E2 accept to its PE launch."""

  run: str
  ctx_slot: int
  ctx_generation: int
  op_seq: int
  pc: int
  tag: int
  instance: int
  e2_edge: int
  pe_launch_edge: int


@dataclass(slots=True)
class _Role:
  """One admitted Task. Lifecycle edges are read from reader state after each accepted edge."""

  wave: WaveSpec
  task: pe._Task
  instances: tuple[int, ...]
  entered: int = 0
  opened: int = 0
  released: int = 0
  terminals: dict[int, int] = field(default_factory=dict)
  fires: tuple[work.Fire, ...] = ()
  counts: tuple[int, ...] = ()
  sample: work.Window | None = None
  e2_parents: dict[int, tuple[int, int, int, int, int, int]] = field(default_factory=dict)
  pe_launches: dict[int, tuple[int, int, int]] = field(default_factory=dict)


def _roster(case: plan.Experiment, item: PreparedRow) -> tuple[plan.Program, dict[str, plan.Program]]:
  """Accept only the closed cold roster: an optional ctx0 peer dispatched before one probe."""
  if type(case) is not plan.Experiment or type(case.program) is not plan.Program:
    raise CaptureError("input_error", "expected a closed T043-P experiment")
  p = case.program
  waves = list(item.row.waves)
  probe = [w for w in waves if w.wave_id == "probe"]
  peer = [w for w in waves if w.wave_id == "peer"]
  if (
    case not in plan.EXPERIMENTS
    or item.identity["threshold_registration_sha256"] is not None
    or "measurement" in item.identity
    or item.row.name != case.name
    or item.row.workload != "peak"
    or item.row.temperature != "cold"
    or item.row.target != p.target
    or item.row.programs != tuple(x.name for x in case.programs)
    or item.target["name"] != p.target
    or item.target["capabilities"]["physical_instance_count"] != p.n
    or len(probe) != 1
    or bool(peer) != (case.instance > 0)
    or len(waves) != 1 + int(case.instance > 0)
    or any(w.warmup for w in waves)
    or len({w.ctx for w in waves}) != len(waves)
    or probe[0].ctx != int(case.instance > 0)
    or (peer and (peer[0].ctx != 0 or waves.index(peer[0]) > waves.index(probe[0])))
  ):
    raise CaptureError("input_error", "pair is not the cold single-generation T043-P roster")
  programs = case.programs
  return p, dict(zip("AB"[: len(programs)], programs, strict=True))


def _observe(roles: dict[int, _Role], tile: dict, edge: int) -> None:
  """Record lifecycle edges from state the readers have just accepted. Nothing is decided here."""
  for event in events(tile, "terminal"):
    role = roles.get(owner_key(event["owner"])[1])
    if role is not None:
      role.terminals[uint(event, "logical_slot")] = edge
  for role in roles.values():
    task = role.task
    if task.entered and not role.entered:
      role.entered = edge
    if task.grant is not None:
      if not role.opened:
        role.opened = edge
    elif role.opened and not role.released:
      role.released = edge


def _single(
  roles: dict[int, _Role], capture: pe._Capture, item: PreparedRow, passive: Path, window: dict, run: str
) -> None:
  """N=1: join the real mask sidecar to the v1 rows; both streams must end together."""
  if not n1_pe_bound(item):
    raise CaptureError("input_error", "the N1 PE sidecar was not explicitly requested")
  join = _Join(capture, run)
  v1, sidecar = iter_pair_rows(passive, window, instances=1), iter_n1_pe_rows(passive, window)
  for line, (counted, sample) in enumerate(zip(v1, sidecar, strict=True), 2):
    edge = counted["edge"]
    join.row(sample, counted, edge)
    capture.sample([counted], [line], edge)
    for pe_ev in events(sample, "compute"):
      if uint(pe_ev, "pe_block", 2) == 0 and uint(pe_ev, "strip", 2) == 0:
        tag = uint(pe_ev, "tag")
        ctx, gen, seq = _tag_key(tag)
        role = roles.get(ctx)
        if role is None or role.task.owner[1:3] != (ctx, gen) or seq in role.pe_launches:
          fail("duplicate or foreign N1 PE launch tag")
        role.pe_launches[seq] = (tag, 0, edge)
    _observe(roles, counted, edge)
  (role,) = roles.values()
  # The N1 reader authenticates the entire Task, not just its MAC interval.
  # Project only after it has checked every strip, END and W6 publication.
  whole = join.finish(run)
  role.fires = whole.fires
  role.sample = replace(whole, first=whole.fires[0].edge, last=whole.fires[-1].edge)
  role.counts = (sum(f.valid_lanes for f in role.fires),)
  ctx, gen = role.task.owner[1:3]
  for block in role.sample.blocks:
    for seq, _ in block.steps:
      parent = join.parents.get((ctx, gen, seq))
      if parent is None or _tag_key(parent.tag) != (ctx, gen, seq):
        fail("missing or mismatched N1 E2 parent binding")
      role.e2_parents[seq] = (ctx, gen, parent.op.pc, parent.tag, 0, parent.accepted)


def _shared(roles: dict[int, _Role], capture: pe._Capture, passive: Path, window: dict, run: str) -> None:
  """N>=2: the T040 workload reader and the T042 saturation reader consume the same dense rows."""
  streams: dict[tuple[int, int], list[tuple[int, dict[str, int]]]] = {
    (ctx, role.task.owner[2]): [] for ctx, role in roles.items()
  }
  status = window["status"]["0"]
  for edge, r in iter_retirements_raw(
    passive / "retirements.jsonl",
    first_edge=uint(window, "first_edge"),
    last_edge=uint(status, "posedge_count"),
  ):
    stream = streams.get((r["ctx_slot"], r["ctx_generation"]))
    if stream is None:
      fail("retirement outside scheduled CU owners")
    stream.append((edge, r))
  targets = {role.task.target for role in roles.values()}
  if len(targets) != 1:
    raise CaptureError("input_error", "T043-P roles must share one target, mode and library")
  (target,) = targets
  readers: dict[int, saturation._Calibration] = {}
  for ctx, role in roles.items():
    task = role.task
    readers[ctx] = saturation._Calibration(
      target, role.instances, task.text, task.base, streams[ctx, task.owner[2]]
    )
  n = len(capture.pipes)
  rows: list[dict] = [{} for _ in range(n)]
  lines = [0] * n
  seen = 0
  settling: dict[int, int] = {}
  for line, row in enumerate(iter_pair_rows(passive, window, instances=n), 2):
    inst = row["instance"]
    rows[inst], lines[inst] = row, line
    seen |= 1 << inst
    if seen < (1 << n) - 1:
      continue
    # Both physical readers match each tag to a parent. Additionally, the
    # unflushed RvvFrontEnd must settle it in the same lane on the next P1.
    next_lanes: dict[int, int] = {}
    for event in events(rows[0], "frontend"):
      if event["stage"] == "e2":
        next_lanes[uint(event, "lane", 2)] = uint(event, "tag")
      elif event["stage"] == "mode" and settling.pop(uint(event, "lane", 2), None) != uint(event, "tag"):
        fail("mode check differs from preceding E2 lane or tag")
    if settling:
      _missing("missing mode check on the edge after E2")
    settling = next_lanes
    capture.sample(rows, lines, row["edge"])
    saturation._sample(rows, readers)
    cur_edge = row["edge"]
    for event in events(rows[0], "frontend"):
      if event["stage"] != "e2":
        continue
      tag = uint(event, "tag")
      ctx, gen, seq = _tag_key(tag)
      e2_role = roles.get(ctx)
      parent = capture.tags.get(tag)
      sat_parent = readers[ctx].tags.get(tag) if ctx in readers else None
      if parent is not None and parent.matrix.step == "mac":
        if (
          e2_role is None
          or sat_parent is None
          or e2_role.task.owner[1:3] != (ctx, gen)
          or parent.accepted != cur_edge
          or sat_parent.accepted != cur_edge
          or parent.pc != uint(event, "pc", 32)
          or sat_parent.pc != parent.pc
          or parent.matrix.binding.instance != sat_parent.matrix.binding.instance
          or uint(event, "instance_mask", 4) != 1 << parent.matrix.binding.instance
          or seq in e2_role.e2_parents
        ):
          fail("inconsistent E2 MAC parent binding across readers")
        e2_role.e2_parents[seq] = (ctx, gen, parent.pc, tag, parent.matrix.binding.instance, cur_edge)
    for idx, inst_row in enumerate(rows):
      for pe_ev in events(inst_row, "compute"):
        if uint(pe_ev, "pe_block", 2) == 0 and uint(pe_ev, "strip", 2) == 0:
          tag = uint(pe_ev, "tag")
          ctx, gen, seq = _tag_key(tag)
          pe_role = roles.get(ctx)
          if pe_role is None or pe_role.task.owner[1:3] != (ctx, gen) or seq in pe_role.pe_launches:
            fail("duplicate or foreign multi-VME PE launch tag")
          pe_role.pe_launches[seq] = (tag, idx, cur_edge)
    _observe(roles, rows[0], cur_edge)
    seen = 0
  if settling:
    _missing("capture ended with an unsettled E2 lane")
  for role in sorted(roles.values(), key=lambda r: r.task.owner[5]):
    task = role.task
    role.fires = tuple(task.fires)
    role.counts = task.finish(run)
    if sum(role.counts) != role.wave.case.useful_macs:
      fail("physical MAC work differs from independent wave oracle")
    role.sample = readers[task.owner[1]].finish(run)
    blocks: list[work.Block] = []
    for b in task.blocks.values():
      if b.route is None:
        _missing("missing chain grant")
      blocks.append(work.Block(b.route, task.m, task.n, task.k, tuple(b.steps)))
    if (
      role.sample.fires != role.fires
      or role.sample.blocks != tuple(blocks)
      or work.count_work(role.sample) != role.counts
    ):
      fail("T040 and T042 readers disagree on the physical MAC strips")


def _closure(capture: pe._Capture) -> None:
  if capture.active or capture.tags or any(not p.closed() or p.chains for p in capture.pipes):
    _missing("unclosed CU phase, matrix parent or VME pipeline")


def _probe(case: plan.Experiment, item: PreparedRow, roles: list[_Role]) -> work.Window:
  """The returned Window is exactly the probe's one chain on the measured physical VME."""
  p = case.program
  probe = roles[-1]
  sample = probe.sample
  if sample is None or len(sample.blocks) != 1:
    _missing("missing probe work window")
  (block,) = sample.blocks
  route = block.route
  if route is None:
    _missing("missing probe route")
  expected = [0] * p.n
  expected[case.instance] = probe.wave.case.useful_macs
  target = work.Target(
    p.target, p.mode, item.identity["library_sha256"], p.n, item.target["capabilities_sha256"]
  )
  span = probe.fires[0].edge, probe.fires[-1].edge
  if (
    route.owner != probe.task.owner
    or (route.chain, route.instance) != (0, case.instance)
    or (block.m, block.n, block.k, block.last_tn) != (p.m, p.tn, p.k, None)
    or len(block.steps) != plan.PARENTS
    or sample.target != target
    or (sample.first, sample.last, sample.fires) != (*span, probe.fires)
    or probe.counts != tuple(expected)
  ):
    fail("probe window is not the single measured chain on its physical VME")
  return sample


def _chain(role: _Role, block: pe._Block) -> tuple[dict[str, Any], dict[str, Any]]:
  """Facts of one closed chain: its lease, K launches, strips, and the instance it attributes."""
  route, lease = block.route, block.chain
  if route is None or lease is None:
    _missing("missing chain grant")
  # W6 publication is keyed by the static event slot, not by the dynamic chain ordinal.
  slot = role.task.actions[role.task.ordinals[route.chain]]["event"]
  fires = [f for f in role.fires if f.route == route]
  launches = [f.edge for f in fires if not f.pe_block and not f.strip]
  macs = sum(f.valid_lanes for f in fires)
  first, last = (fires[0].edge, fires[-1].edge) if fires else (None, None)
  facts = {
    "logical_chain": route.chain,
    "instance": route.instance,
    "am_bank": route.bank,
    "incarnation": route.incarnation,
    "move_key": lease.entry["move_key"],
    "chain_open_edge": lease.entry["accepted"],
    "mac_op_seq": [seq for seq, _ in block.steps],
    "mac_launch_edges": launches,
    "end_op_seq": lease.end_seq,
    "end_retired_edge": lease.end_retired,
    "settled_edge": lease.ended if role.task.multi else None,
    "w6_published_edge": role.terminals[slot],
    "useful_macs": macs,
    "m_fires": len(fires),
    "first_mac_edge": first,
    "last_mac_edge": last,
  }
  held = {
    "wave_id": role.wave.wave_id,
    "ctx_slot": role.task.owner[1],
    "phase_generation": route.phase,
    "open_edge": role.opened,
    "release_edge": role.released,
    "useful_macs": macs,
    "m_fires": len(fires),
    "first_mac_edge": first,
    "last_mac_edge": last,
  }
  return facts, held


def _ledger(
  case: plan.Experiment, roles: list[_Role], capture: pe._Capture, run: str, epoch: int, report: dict
) -> dict[str, Any]:
  """Serializable holds, MAC attribution, first/last edges and counts of every physical VME."""
  by_instance: dict[int, dict[str, Any]] = {}
  phases: list[dict[str, Any]] = []
  for role in roles:
    task = role.task
    chains: list[dict[str, Any]] = []
    generations: set[int] = set()
    for block in task.blocks.values():
      facts, held = _chain(role, block)
      chains.append(facts)
      by_instance[facts["instance"]] = held
      generations.add(held["phase_generation"])
    if len(generations) != 1 or sorted(c["instance"] for c in chains) != sorted(role.instances):
      fail("granted physical VMEs differ from the experiment")
    phases.append(
      {
        "wave_id": role.wave.wave_id,
        "dispatch_ordinal": task.owner[5],
        "ctx_slot": task.owner[1],
        "ctx_generation": task.owner[2],
        "instances": list(role.instances),
        "phase_generation": generations.pop(),
        "entered_edge": role.entered,
        "phase_open_edge": role.opened,
        "release_edge": role.released,
        "hold_edges": role.released - role.opened + 1,
        "admission_edge": task.first,
        "final_l2_ack_edge": task.last,
        "useful_macs": sum(role.counts),
        "m_fires": len(role.fires),
        "first_mac_edge": role.fires[0].edge,
        "last_mac_edge": role.fires[-1].edge,
        "chains": chains,
        "w6_published": {str(s): e for s, e in sorted(role.terminals.items())},
      }
    )
  n = len(capture.pipes)
  # Only the probe and lower-numbered holders should have work. Keep idle
  # physical slots in the accounting without inventing a phase for them.
  if set(by_instance) != set(range(case.instance + 1)) or any(capture.edges[case.instance + 1 :]):
    fail("physical VME attribution differs from the probe and lower holders")
  probe, peer = roles[-1], roles[0] if len(roles) == 2 else None
  handoff = None
  if peer is not None:
    first, last = probe.fires[0].edge, probe.fires[-1].edge
    grant, complete = peer.opened < probe.opened, last <= peer.released
    handoff = {
      "lower_instances": list(peer.instances),
      "peer_phase_open_edge": peer.opened,
      "probe_phase_open_edge": probe.opened,
      "probe_first_mac_edge": first,
      "probe_last_mac_edge": last,
      "peer_release_edge": peer.released,
      "probe_release_edge": probe.released,
      "held_through_grant": grant,
      "held_through_work": complete,
    }
    if not (grant and complete):
      fail(f"lower VMEs not held by the peer through the probe's grant and complete work: {handoff}")
  total = sum(sum(role.counts) for role in roles)
  if total != report.get("useful_macs"):
    fail("physical MAC work differs from the graded workload")
  return {
    "run": run,
    "program_epoch": epoch,
    "instance": case.instance,
    "instances": n,
    "mode": case.program.mode,
    "useful_macs": {
      "probe": sum(probe.counts),
      "peer": 0 if peer is None else sum(peer.counts),
      "total": total,
    },
    "phases": phases,
    "by_instance": {str(i): by_instance.get(i) for i in range(n)},
    "handoff": handoff,
    "mac_edges_per_instance": {str(i): v for i, v in enumerate(capture.edges)},
    "concurrent_mac_edges": {str(k): capture.hist[k] for k in range(1, n + 1)},
    "dual_context_concurrent_edges": capture.common["dual_context"],
    "same_task_multi_vme_concurrent_edges": capture.common["same_task_multi_vme"],
    "evidence_scope": "accepted_parent_and_physical_byte_masks",
  }


def _collect_bindings(roles: list[_Role], run: str) -> tuple[ParentBinding, ...]:
  """Collect and cross-check E2-to-PE parent bindings across every admitted role (peer and probe)."""
  bindings: list[ParentBinding] = []
  for role in roles:
    ctx, gen = role.task.owner[1:3]
    for block in role.task.blocks.values():
      route = block.route
      if route is None:
        _missing("missing chain grant")
      for seq, _ in block.steps:
        e2 = role.e2_parents.get(seq)
        pe_l = role.pe_launches.get(seq)
        if e2 is None or pe_l is None:
          fail(f"missing E2 or PE launch binding for ctx={ctx} op_seq={seq}")
        e2_ctx, e2_gen, e2_pc, e2_tag, e2_inst, e2_edge = e2
        pe_tag, pe_inst, pe_edge = pe_l
        if (
          (e2_ctx, e2_gen) != (ctx, gen)
          or e2_tag != pe_tag
          or _tag_key(e2_tag) != (ctx, gen, seq)
          or e2_inst != pe_inst
          or e2_inst != route.instance
          or e2_inst not in role.instances
          or e2_edge > pe_edge
        ):
          fail(f"mismatched E2-to-PE binding for ctx={ctx} op_seq={seq}")
        bindings.append(
          ParentBinding(
            run=run,
            ctx_slot=ctx,
            ctx_generation=gen,
            op_seq=seq,
            pc=e2_pc,
            tag=e2_tag,
            instance=e2_inst,
            e2_edge=e2_edge,
            pe_launch_edge=pe_edge,
          )
        )
  return tuple(bindings)


def _physical(
  case: plan.Experiment, item: PreparedRow, pair: Path, report: dict, window: dict
) -> tuple[work.Window, dict[str, Any], tuple[ParentBinding, ...]]:
  program, slots = _roster(case, item)
  passive = pair / "passive"
  raw = (passive / "manifest.json").read_bytes()
  run = hashlib.sha256(raw).hexdigest()
  manifest = parse_strict(raw.decode())
  if manifest.get("library_sha256") != item.identity["library_sha256"]:
    raise CaptureError("input_error", "passive session library differs from the prepared row")
  tasks = pe._tasks(
    list(item.row.waves),
    item.images,
    item.progress,
    passive,
    item.target,
    window,
    report,
    manifest,
    calibration=slots,
  )
  capture = pe._Capture(tasks, program.n, uint(manifest, "program_epoch"))
  lower, measured = tuple(range(case.instance)), (case.instance,)
  roles = {
    owner[1]: _Role(task.wave, task, lower if task.wave.wave_id == "peer" else measured)
    for owner, task in tasks.items()
  }
  if program.n == 1:
    _single(roles, capture, item, passive, window, run)
  else:
    _shared(roles, capture, passive, window, run)
  _closure(capture)
  ordered = sorted(roles.values(), key=lambda r: r.task.owner[5])
  sample = _probe(case, item, ordered)
  ledger = _ledger(case, ordered, capture, run, uint(manifest, "program_epoch"), report)
  bindings = _collect_bindings(ordered, run)
  return sample, ledger, bindings


def physical_with_bindings(
  case: plan.Experiment, item: PreparedRow, pair: Path, report: dict, window: dict
) -> tuple[work.Window, dict[str, Any], tuple[ParentBinding, ...]]:
  """Grade every Context of one cold pair; return probe Window, ledger, and all MAC ParentBindings."""
  try:
    return _physical(case, item, pair, report, window)
  except CaptureError:
    raise
  except ObservationError as exc:
    raise CaptureError(exc.code, exc.detail) from exc
  except PackageError as exc:
    raise CaptureError("input_error", f"invalid CU workload identity: {exc}") from exc
  except (OSError, ValueError, KeyError, TypeError, IndexError, AttributeError) as exc:
    raise CaptureError("INCOMPLETE", f"missing or malformed peak evidence: {exc}") from exc


def physical(
  case: plan.Experiment, item: PreparedRow, pair: Path, report: dict, window: dict
) -> tuple[work.Window, dict[str, Any]]:
  """Grade every Context of one cold pair; return the probe chain's Window and a JSON ledger."""
  sample, ledger, _ = physical_with_bindings(case, item, pair, report, window)
  return sample, ledger
