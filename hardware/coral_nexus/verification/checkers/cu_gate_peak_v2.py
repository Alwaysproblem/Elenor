"""T042: replay a pinned saturation program and account for the very same PE wires in W7.

The signed plan precedes the library. The enrolled campaign pins the library and every
capture before sampling. Neither a declared rate nor a candidate maximum is an input.
The calibration program is a single straight-line linked text, one phase, one full-TN
chain; its complete native instruction stream identifies all MACs, not a chosen burst.
To reach a nonzero VME on the lowest-free allocator, an independently pinned Context
must first hold all lower instances. Its accepted MACs are checked but never credited.
"""

from __future__ import annotations

import struct
from collections.abc import Iterator
from dataclasses import asdict
from pathlib import Path
from typing import TYPE_CHECKING

from hardware.coral_nexus.verification.checkers import cu_workload_pe as pe
from hardware.coral_nexus.verification.checkers.cu_edges_check import (
  CaptureError,
  events,
  fail,
  iter_framed_rows,
  iter_pair_rows,
  owner_key,
  uint,
)
from hardware.coral_nexus.verification.checkers.cu_execution_check import _missing
from hardware.coral_nexus.verification.checkers.cu_gate_files_v2 import (
  fields,
  hex_id,
  json_object,
  ref,
  sha,
)
from hardware.coral_nexus.verification.checkers.cu_multi_check import (
  _CLASS,
  _INSTANCE,
  _TILE,
  _Instance,
  _tag_key,
)
from hardware.coral_nexus.verification.checkers.cu_multi_program import Chain, Parent
from hardware.coral_nexus.verification.checkers.cu_regrade import same_json
from hardware.coral_nexus.verification.checkers.rvv_at06_check import iter_retirements_raw
from hardware.coral_nexus.verification.contracts import cu_perf_work_v2 as work
from hardware.coral_nexus.verification.contracts.cu_perf_observation_v1 import ObservationError
from pipeline_validator.cosim.tile_port import ContextKey, TaskKey
from pipeline_validator.package import PackageError
from pipeline_validator.package.cu_operation import ChainBinding, MatrixParent, PhaseGrant
from pipeline_validator.package.cu_progress import _family_modes, _form

if TYPE_CHECKING:
  from hardware.coral_nexus.verification.checkers.cu_workload_run import PreparedRow


# cu_exec_v3.json, mode_families.numeric_profile (the projection is pinned by T039).
_PROFILE = "36c5aa5ee8556f48485a9a4f299eb1033e58f53167f85707837285600b2c23a0"


def geometry(target: work.Target) -> dict[str, int]:
  if (
    type(target.name) is not str
    or type(target.instances) is not int
    or target.instances not in (1, 2, 3)
    or work._targets().get(target.name) != (target.instances, target.capabilities_sha256)
    or type(target.mode) is not str
    or target.mode not in work._MODES
  ):
    raise CaptureError("input_error", "unsupported peak target, capability or BF16 mode")
  hex_id(target.library_sha256, "peak library")
  tm, tk = work._MODES[target.mode]
  return {
    "tm": tm,
    "tn": work._TE,
    "tk": tk,
    "operand_bits": 16,
    "accumulator_bits": 32,
    "pe_blocks": len(work._SKEW),
    "rows_per_strip": work._ROWS,
    "columns_per_block": work._SIDE,
    "initiation_interval": work._STRIPS,
  }


def target_for(prepared: PreparedRow) -> work.Target:
  row, config, identity = prepared.row, prepared.target, prepared.identity
  if (
    not row.cu
    or row.variant not in ("B", "C", "D", "pool_control")
    or row.target != config["name"]
    or config["capabilities"]["rvv_service_variant"] != ("enhanced" if row.variant == "D" else "original")
    or identity["numeric_profile_sha256"] != _PROFILE
  ):
    raise CaptureError("input_error", "not an authorized CU matrix target or numeric profile")
  target = work.Target(
    row.target,
    "BF16-TAIL" if row.workload == "short_tail" else "BF16-MAC-TK2",
    identity["library_sha256"],
    config["capabilities"]["physical_instance_count"],
    config["capabilities_sha256"],
  )
  geometry(target)
  return target


def _entries(document: dict) -> Iterator[tuple[work.Target, dict]]:
  fields(document, {"schema", "batch", "numeric_profile_sha256", "targets"}, "peak evidence")
  if document["schema"] != "cn_cu_peak_evidence/v2" or document["numeric_profile_sha256"] != _PROFILE:
    raise CaptureError("input_error", "wrong calibration schema or numeric profile")
  hex_id(document["batch"], "calibration campaign", 32)
  if not events(document, "targets"):
    _missing("missing calibration targets")
  seen = set()
  for item in document["targets"]:
    fields(item, {"target", "geometry", "microkernel", "instances"}, "calibration target")
    target = work.Target(**fields(item["target"], set(work.Target.__annotations__), "peak target"))
    if not same_json(item["geometry"], geometry(target)):
      raise CaptureError("input_error", "foreign calibration geometry")
    key = target.name, target.mode
    if key in seen:
      raise CaptureError("input_error", "repeated calibration target/mode")
    seen.add(key)
    fields(item["microkernel"], {"path", "sha256"}, "saturation microkernel")
    hex_id(item["microkernel"]["sha256"], "saturation microkernel")
    instances = set()
    for row in events(item, "instances"):
      inst = row.get("instance")
      if type(inst) is not int or not 0 <= inst < target.instances or inst in instances:
        raise CaptureError("input_error", "foreign or repeated calibration instance")
      keys = {"instance", "manifest", "request", "edges", "retirements"}
      if inst:
        keys.add("peer")
        if "peer" not in row:
          _missing("nonzero calibration VME requires the lower-instance peer program")
        fields(row["peer"], {"path", "sha256"}, "calibration peer")
        hex_id(row["peer"]["sha256"], "calibration peer")
      fields(row, keys, "calibration run")
      instances.add(inst)
    if len(instances) != target.instances:
      _missing("missing calibration for a configured physical instance")
    yield target, item


def recipe(document: dict) -> dict:
  """Project the enrolled evidence to the exact pre-build, reviewable calibration plan."""
  plans = []
  for target, item in sorted(_entries(document), key=lambda pair: (pair[0].name, pair[0].mode)):
    projected = asdict(target)
    del projected["library_sha256"]
    plans.append(
      {
        "target": projected,
        "geometry": geometry(target),
        "microkernel_sha256": item["microkernel"]["sha256"],
        "peer_microkernel_sha256": {
          str(row["instance"]): row["peer"]["sha256"] for row in item["instances"] if row["instance"]
        },
        "required_instances": list(range(target.instances)),
      }
    )
  return {"schema": "cn_cu_peak_plan/v2", "numeric_profile_sha256": _PROFILE, "targets": plans}


def calibration_nonces(root: Path, document: dict) -> set[str]:
  """Session IDs for the outer gate's cross-campaign uniqueness check after replay."""
  return {
    json_object(ref(root, row["manifest"]))["nonce"]
    for item in document["targets"]
    for row in item["instances"]
  }


def _require_masks(target: work.Target) -> None:
  # This is the pinned v1 count-only provider, not a restriction on one-VME designs.
  # Its captured rows have neither E2 parents nor byte enables (see _Task.compute).
  if target.name == "cu_c2_n1" and target.capabilities_sha256 == work._targets()[target.name][1]:
    _missing("legacy N1 reports strip counts, not captured BF16 PE masks; no sidecar authorized")


def _fire(row: dict, event: dict, route: work.Route, seq: int, move_key: int) -> work.Fire:
  banks = row["chains"]
  if type(banks) is not list or len(banks) != 2 or not isinstance(banks[route.bank], dict):
    _missing("missing physical AM binding for accepted strip")
  binding = banks[route.bank]
  if (
    event.get("stage") != "bf16_pe_accept"
    or uint(row, "instance") != route.instance
    or owner_key(row["owner"]) != route.owner
    or uint(row, "phase_generation") != route.phase
    or uint(binding, "am_bank", 1) != route.bank
    or uint(binding, "logical_chain", 6) != route.chain
    or uint(binding, "move_key", 32) != move_key
    or uint(event, "mt_index", 4) != 4 * route.bank
    or not uint(row, "bank_live", 2) & (1 << route.bank)
  ):
    fail("physical BF16 strip without its live owner, instance, phase or bank")
  return work.Fire(
    row["run"],
    row["edge"],
    route,
    seq,
    uint(event, "pe_block", 2),
    uint(event, "strip", 2),
    uint(event, "mask"),
    uint(event, "valid_lanes", 32),
  )


class _Calibration:
  """One pinned program and its whole phase, including every granted physical slot."""

  def __init__(
    self,
    target: work.Target,
    instances: tuple[int, ...],
    text: bytes,
    base: int,
    retired: list[tuple[int, dict[str, int]]],
  ):
    self.target, self.instances = target, instances
    self.tm, self.tk = work._MODES[target.mode]
    self.macs: dict[int, tuple[int, int, int, int]] = {}
    self.submits: dict[int, tuple[int, int]] = {}
    self.owner = self._program(text, base, retired)
    self.order = iter(self.macs)
    self.grant: PhaseGrant | None = None
    self.released = False
    self.routes: dict[int, work.Route] = {}
    self.pipes = {i: _Instance() for i in instances}
    self.tags: dict[int, Parent] = {}
    self.fires: list[work.Fire] = []

  def _program(self, text: bytes, base: int, retired: list[tuple[int, dict[str, int]]]) -> tuple[int, int]:
    """Check the entire linked text, not a burst selected after seeing a trace."""
    if base % 4 or not text or len(text) % 4 or len(text) > 4096:
      raise CaptureError("input_error", "invalid linked calibration text extent")
    if len(retired) != len(text) // 4:
      _missing("incomplete calibration program retirement stream")
    owner = retired[0][1]["ctx_slot"], retired[0][1]["ctx_generation"]
    selector = None
    for seq, (edge, r) in enumerate(retired):
      word = struct.unpack_from("<I", text, seq * 4)[0]
      if (
        (r["ctx_slot"], r["ctx_generation"]) != owner
        or r["op_seq"] != seq
        or r["pc"] != base + 4 * seq
        or r["instruction"] != word
        or r["trap"]
        or r["subop_id"]
      ):
        fail("foreign calibration program, owner or retirement sequence")
      form = _form(word, multi=True)
      rs = (word >> 15) & 31
      if form == "vtfmm.alt.tvv":
        if selector is None:
          fail("calibration MAC without a retired operation selector")
        self.macs[seq] = r["pc"], word >> 8 & 15, selector, edge
      elif form == "nexus.cu.action.submit":
        self.submits[seq] = rs, edge
      selector = rs if form == "nexus.cu.chain.select" else None
    return owner

  def transport(self, event: dict, edge: int) -> None:
    stage = event["stage"]
    if stage == "cancel":
      fail("cancelled saturation work")
    if stage not in ("phase_open", "chain_open", "submit"):
      return
    owner = owner_key(event["owner"])
    action = self.submits.pop(uint(event, "op_seq", 32), None)
    if (
      owner[1:3] != self.owner
      or owner[0]
      or not action
      or action[0] != uint(event, "action")
      or action[1] < edge
    ):
      fail("foreign calibration program, owner or action")
    if stage == "submit":
      return
    phase = uint(event, "grant_generation")
    if stage == "phase_open":
      mapping = [1 << i for i in self.instances] + [0] * (2 - len(self.instances))
      if (
        self.grant is not None
        or not same_json(event["mapping"], mapping)
        or phase != uint(event, "move_key", 32) + 1
      ):
        fail("wrong saturation physical grant")
      self.owner_key = owner
      self.grant = PhaseGrant(
        TaskKey(**event["owner"]["task_key"]),
        ContextKey(*owner[:3]),
        uint(event, "program_epoch"),
        phase,
        self.instances,
      )
      return
    mask = uint(event, "slot_mask", 4)
    slot = (mask.bit_length() - 1) % 2
    if (
      self.grant is None
      or self.released
      or mask.bit_count() != 1
      or slot >= len(self.instances)
      or self.instances[slot] in self.routes
      or self.grant.task_key != TaskKey(**event["owner"]["task_key"])
      or self.grant.phase_generation != phase
    ):
      fail("wrong or repeated saturation chain binding")
    chain, inc, bank = uint(event, "logical_chain", 6), uint(event, "incarnation"), int(mask > 2)
    inst = self.instances[slot]
    self.routes[inst] = work.Route(owner, phase, chain, inc, inst, bank)
    binding = ChainBinding(self.grant, chain, inc, slot, bank, inst)
    self.pipes[inst].chains[chain] = Chain(
      binding, {**event, "accepted": edge}, drain_words=[[] for _ in range(self.tm)]
    )

  def frontend(self, event: dict, edge: int) -> None:
    stage = event["stage"]
    if stage not in ("e2", "mode") or uint(event, "class", 4) != _CLASS["mac"]:
      return
    tag = uint(event, "tag")
    ctx, generation, seq = _tag_key(tag)
    if stage == "e2":
      inst = uint(event, "instance_mask", 4).bit_length() - 1
    elif tag in self.tags:
      inst = self.tags[tag].matrix.binding.instance
    else:
      fail("mode without calibration E2")
    route = self.routes.get(inst)
    if (
      route is None
      or (ctx, generation) != self.owner
      or uint(event, "ctx_slot", 1) != ctx
      or seq not in self.macs
    ):
      fail("foreign calibration MAC tag or ungranted parent")
    pc, mt, operation, retired = self.macs[seq]
    chain = self.pipes[inst].chains[route.chain]
    if uint(event, "pc", 32) != pc or mt != 4 * route.bank or not chain.entry["accepted"] < edge <= retired:
      fail("calibration parent differs from retired MAC or bank")
    if stage == "e2":
      if (
        next(self.order, None) != seq
        or tag in self.tags
        or not uint(event, "armed", 1)
        or uint(event, "operation", 5) != operation
        or uint(event, "am_bank", 1) != route.bank
        or uint(event, "instance_mask", 4) != 1 << inst
        or uint(event, "move_key", 32) != chain.entry["move_key"]
      ):
        fail("duplicate, displaced or wrongly routed saturation MAC")
      matrix = MatrixParent(chain.binding, seq, pc, "mac", self.target.mode, mt, tn=work._TE)
      parent = Parent(
        matrix, operation, uint(event, "operand_group", 1), work._TE, pc, retired, tag=tag, accepted=edge
      )
      self.tags[tag] = parent
      chain.parents.append(parent)
    else:
      family = "c048_tm12" if self.target.mode == "BF16-TAIL" else "reference"
      mode = _family_modes(family).get((uint(event, "mtype", 32), uint(event, "vtype", 32)))
      if (
        tag not in self.tags
        or self.tags[tag].checked
        or self.tags[tag].accepted >= edge
        or not uint(event, "accepted", 1)
        or uint(event, "mt_index", 4) != mt
        or not mode
        or mode["name"] != self.target.mode
      ):
        fail("missing accepted parent or mismatched calibration mode")
      self.tags[tag].checked = edge

  def sample(self, row: dict) -> None:
    edge, inst = row["edge"], row["instance"]
    slot = self.instances.index(inst)
    if (
      self.grant is None
      or self.released
      or owner_key(row["owner"]) != self.owner_key
      or uint(row, "phase_generation") != self.grant.phase_generation
      or uint(row, "logical_slot") != slot
    ):
      fail("physical calibration grant without its live owner, phase or slot")
    pipe = self.pipes[inst]
    for event in events(row, "compute"):
      parent = self.tags.get(uint(event, "tag"))
      route = self.routes.get(inst)
      if (
        route is None
        or not parent
        or parent.pushed != parent.children
        or parent.vmert
        or edge > parent.retired
        or parent.matrix.binding.instance != inst
      ):
        fail("calibration PE work outside its live MAC parent")
      key = pipe.chains[route.chain].entry["move_key"]
      fire = _fire(row, event, route, parent.matrix.op_seq, key)
      if parent.strips[fire.pe_block] != fire.strip:
        fail("duplicate or out-of-order saturation strip")
      parent.strips[fire.pe_block] += 1
      if not fire.pe_block and fire.strip == work._STRIPS - 1:
        parent.final_leading_strip = edge
      self.fires.append(fire)
    # Exclude seed and drain traffic. For every MAC the original physical checker
    # enforces all RS children, VL, VMERT, serialization, and paired flags.
    items = []
    for item in events(row, "pipeline"):
      tag = uint(item, "tag")
      ctx, generation, seq = _tag_key(tag)
      if (ctx, generation) != self.owner or (seq in self.macs and tag not in self.tags):
        fail("foreign or unaccepted calibration pipeline tag")
      if tag in self.tags:
        items.append(item)
    if items:
      pipe.check(edge, items, self.tags)

  def finish(self, run: str) -> work.Window:
    if (
      not self.released
      or self.submits
      or len(self.routes) != len(self.instances)
      or not self.fires
      or len(self.tags) != len(self.macs)
      or any(not pipe.closed() for pipe in self.pipes.values())
      or any(not 0 < p.vmert <= p.delivered <= p.retired for p in self.tags.values())
    ):
      _missing("incomplete calibration grants, PE work or MAC commits")
    blocks = []
    for inst in self.instances:
      route = self.routes[inst]
      parents = self.pipes[inst].chains[route.chain].parents
      if not parents:
        _missing("reserved calibration slot without a MAC parent")
      steps = tuple((p.matrix.op_seq, i * self.tk) for i, p in enumerate(parents))
      blocks.append(work.Block(route, self.tm, work._TE, self.tk * len(steps), steps))
    return work.Window(
      self.target, run, self.fires[0].edge, self.fires[-1].edge, tuple(blocks), tuple(self.fires)
    )


def _unperturbed(row: dict) -> None:
  vector = row.get("vector")
  if (vector and vector.get("injected")) or any(event.get("injected") for event in row["operand"]):
    raise CaptureError("input_error", "injected memory or operand stall in performance evidence")


def _sample(rows: list[dict], owners: dict[int, _Calibration]) -> None:
  """Replay the old grants, releases and then the new lowest-free grant at this edge."""
  tile = rows[0]
  edge = tile["edge"]
  active = {c: a for c, a in owners.items() if a.grant is not None and not a.released}
  live = sum(1 << c for c in active)
  released = uint(tile, "release_mask", 2)
  if uint(tile, "active_mask", 2) != live or released & ~live:
    fail("calibration active mask or release disagrees with physical grants")
  for event in events(tile, "frontend"):
    ctx = uint(event, "ctx_slot", 1)
    if ctx not in owners:
      fail("foreign calibration frontend owner")
    if event["stage"] in ("e2", "mode"):
      if ctx not in active:
        fail("ungranted calibration frontend parent")
      active[ctx].frontend(event, edge)
  leased = {inst: phase for phase in active.values() for inst in phase.instances}
  for inst, row in enumerate(rows):
    _unperturbed(row)
    if row.keys() != (_INSTANCE if inst else _TILE):
      _missing("incomplete calibration P1 physical wires")
    if uint(row, "conflict", 1):
      fail("physical conflict in calibration")
    if inst in leased:
      leased[inst].sample(row)
    elif (
      row["owner"] is not None
      or row["phase_generation"] is not None
      or row["logical_slot"] is not None
      or events(row, "compute")
      or events(row, "pipeline")
      or uint(row, "bank_live", 2)
    ):
      fail("unowned physical calibration work")
  for ctx, phase in active.items():
    if released & (1 << ctx):
      phase.released = True
      for inst in phase.instances:
        del leased[inst]
  opened = False
  for event in events(tile, "transport"):
    if event["stage"] not in ("phase_open", "chain_open", "submit", "cancel"):
      continue
    ctx = owner_key(event["owner"])[1]
    if ctx not in owners:
      fail("foreign calibration transport owner")
    phase = owners[ctx]
    if event["stage"] == "phase_open":
      free = tuple(i for i in range(len(rows)) if i not in leased)
      if opened or free[: len(phase.instances)] != phase.instances:
        fail("calibration grant bypasses lowest-free VME or lacks a live peer reservation")
      opened = True
    phase.transport(event, edge)


def _witness(
  root: Path, target: work.Target, item: dict, row: dict, batch: str, text: bytes, nonces: set[str]
) -> work.Window:
  manifest = json_object(ref(root, row["manifest"]))
  run = row["manifest"]["sha256"]
  pins = {
    "schema": "cn_cu_peak_run/v2",
    "batch": batch,
    "target": item["target"],
    "geometry": item["geometry"],
    "numeric_profile_sha256": _PROFILE,
    "microkernel_sha256": item["microkernel"]["sha256"],
    "instance": row["instance"],
  }
  peer = None
  if row["instance"]:
    peer = ref(root, row["peer"])
    if peer.stat().st_size > 4096:
      raise CaptureError("input_error", "peer text exceeds linked slot")
    pins["peer_microkernel_sha256"] = row["peer"]["sha256"]
    pins["peer_text_base"] = uint(manifest, "peer_text_base", 32)
  fields(manifest, {*pins, "nonce", "text_base", "first_edge", "last_edge"}, "calibration manifest")
  if not same_json({key: manifest[key] for key in pins}, pins):
    raise CaptureError("input_error", "foreign calibration campaign, target, program or instance")
  nonce = hex_id(manifest["nonce"], "calibration nonce", 32)
  if nonce in nonces:
    raise CaptureError("input_error", "repeated calibration session")
  nonces.add(nonce)
  first, last = uint(manifest, "first_edge", 32), uint(manifest, "last_edge", 32)
  if first != 1 or last < first:
    raise CaptureError("input_error", "expected full calibration DUT observation window")
  # A cold one-owner run can only reach VME0. Pin both programs and split the
  # complete retirement stream by Context, never by the measured clock interval.
  instance = row["instance"]
  measured = int(instance > 0)
  retired: list[list[tuple[int, dict[str, int]]]] = [[] for _ in range(measured + 1)]
  for edge, record in iter_retirements_raw(ref(root, row["retirements"]), first_edge=first, last_edge=last):
    ctx = record["ctx_slot"]
    if ctx > measured or len(retired[ctx]) >= 1024:
      fail("unexpected owner or retirement outside calibration program")
    retired[ctx].append((edge, record))
  owners = {
    measured: _Calibration(target, (instance,), text, uint(manifest, "text_base", 32), retired[measured])
  }
  if peer is not None:
    owners[0] = _Calibration(
      target, tuple(range(instance)), peer.read_bytes(), manifest["peer_text_base"], retired[0]
    )
  group: list[dict] = [{} for _ in range(target.instances)]
  seen = 0
  for wire in iter_framed_rows(
    ref(root, row["edges"]),
    request=json_object(ref(root, row["request"])),
    run=run,
    identity_digest=run,
    first_edge=first,
    last_edge=last,
    instances=target.instances,
  ):
    group[wire["instance"]] = wire
    seen += 1
    if seen == target.instances:
      _sample(group, owners)
      seen = 0
  if peer is not None:
    work.count_work(owners[0].finish(run))
  result = owners[measured].finish(run)
  tm, tk = work._mode(result)
  if work._saturated_instance(result, tm * work._TE * tk // work._STRIPS) != instance:
    fail("saturation on foreign instance")
  return result


def calibrations(
  root: Path, document: dict, targets: set[work.Target]
) -> dict[work.Target, tuple[work.Window, ...]]:
  """Replay exactly the prepared matrix's targets/modes, including normally idle instances."""
  try:
    entries = dict(_entries(document))
    if entries.keys() - targets:
      raise CaptureError("input_error", "foreign calibration target, mode or library")
    if targets - entries.keys():
      _missing("missing saturation target or mode")
    result = {}
    nonces: set[str] = set()
    for target, item in entries.items():
      _require_masks(target)
      program = ref(root, item["microkernel"])
      if program.stat().st_size > 4096:
        raise CaptureError("input_error", "calibration text exceeds linked slot")
      text = program.read_bytes()
      result[target] = tuple(
        _witness(root, target, item, row, document["batch"], text, nonces) for row in item["instances"]
      )
    return result
  except CaptureError:
    raise
  except ObservationError as exc:
    raise CaptureError(exc.code, exc.detail) from exc
  except PackageError as exc:
    raise CaptureError("input_error", f"invalid calibration program binding: {exc}") from exc
  except (OSError, KeyError, TypeError, IndexError) as exc:
    raise CaptureError("INCOMPLETE", f"missing or malformed calibration wires: {exc}") from exc


def _original(
  item: PreparedRow, passive: Path, report: dict, window: dict, manifest: dict, target: work.Target
) -> tuple[list[work.Block], tuple[work.Fire, ...]]:
  """Retain T040 Fire records before _Task.finish reduces each wave to counters."""
  tasks = pe._tasks(
    list(item.row.waves), item.images, item.progress, passive, item.target, window, report, manifest
  )
  capture = pe._Capture(tasks, target.instances, uint(manifest, "program_epoch"))
  rows: list[dict] = [{} for _ in range(target.instances)]
  lines = [0] * target.instances
  for line, row in enumerate(iter_pair_rows(passive, window, instances=target.instances), 2):
    _unperturbed(row)
    inst = row["instance"]
    rows[inst], lines[inst] = row, line
    if (line - 1) % target.instances == 0:
      capture.sample(rows, lines, row["edge"])
  blocks = []
  fires = []
  for task in sorted(tasks.values(), key=lambda t: t.owner[5]):
    if task.target != target:
      raise CaptureError("input_error", "MAC mode or target differs from the loaded program")
    if task.wave.warmup:
      continue
    for block in task.blocks.values():
      if not block.route or not block.chain or not block.chain.ended:
        _missing("unclosed measured workload chain")
      blocks.append(work.Block(block.route, task.m, task.n, task.k, tuple(block.steps)))
    fires.extend(task.fires)
  fires.sort(key=lambda f: f.edge)
  return blocks, tuple(fires)


def _masked(
  passive: Path, report: dict, window: dict, target: work.Target
) -> tuple[list[work.Block], tuple[work.Fire, ...]]:
  """T041 has a different TN only on each chain's final parent, including overlapped K."""
  from hardware.coral_nexus.verification.checkers.cu_ablation_check import _case

  tails = _case().chain_last_tn
  owner = owner_key(report["owner"])
  blocks = []
  tags = {}
  chains = events(report, "chains")
  if len(chains) != len(tails):
    _missing("incomplete masked ablation chain roster")
  for chain, tail in zip(chains, tails, strict=True):
    route = work.Route(
      owner,
      report["phase_generation"],
      chain["logical_chain"],
      chain["entry"]["incarnation"],
      chain["instance"],
      chain["am_bank"],
    )
    steps: list[tuple[int, int]] = []
    for p in events(chain, "parents"):
      if p["step"] != "mac":
        continue
      if p["mode"] != target.mode or p["tag"] in tags:
        fail("wrong mode or repeated ablation MAC parent")
      tags[p["tag"]] = route, p, chain["entry"]["move_key"]
      steps.append((p["op_seq"], 2 * len(steps)))
    blocks.append(work.Block(route, 16, 16, 32, tuple(steps), tail))
  fires = []
  for row in iter_pair_rows(passive, window, instances=target.instances):
    _unperturbed(row)
    if row["edge"] < report["first_edge"]:  # T041's separately regraded priming generation.
      continue
    for event in events(row, "compute"):
      tag = uint(event, "tag")
      if tag not in tags:
        fail("ablation PE strip with no matching retired MAC parent")
      route, parent, key = tags[tag]
      if not parent["checked"] <= row["edge"] <= parent["vmert"]:
        fail("ablation strip outside live parent")
      fires.append(_fire(row, event, route, parent["op_seq"], key))
  return blocks, tuple(fires)


def _facts(window: work.Window, saturation: tuple[work.Window, ...], expected: int) -> tuple[int, int, int]:
  facts = work.measure_work(window, saturation)
  if facts.useful_macs != expected or facts.utilization > 1:
    fail("accepted MACs disagree with scheduled work or exceed configured peak")
  return facts.useful_macs, facts.edges, facts.total_peak


def measure(
  prepared: PreparedRow, dest: Path, report: dict, saturation: tuple[work.Window, ...]
) -> dict[str, tuple[int, int, int]]:
  """Consume a freshly regraded T040/T041 row, never a serialized runner report."""
  target = target_for(prepared)
  _require_masks(target)
  passive = dest / "passive"
  try:
    window = json_object(passive / "window.json")
    manifest = json_object(passive / "manifest.json")
    run = sha(passive / "manifest.json")
    masked = prepared.row.workload == "ablation"
    if (
      run != (report["run"] if masked else report["vme_edges"]["run"])
      or report["verdict"] != "PASS"
      or report["row"] != prepared.row.name
      or report["target"] != target.name
      or report["temperature"] != prepared.row.temperature
      or not same_json(
        manifest,
        prepared.identity
        | {"mode": "passive", "nonce": report["runs"]["passive"], "admissions": window["admissions"]},
      )
    ):
      raise CaptureError("input_error", "foreign or unsuccessful regraded physical sample")
    if masked:
      blocks, fires = _masked(passive, report, window, target)
    else:
      blocks, fires = _original(prepared, passive, report, window, manifest, target)
    first, last = report["admission_edge"], report["final_l2_ack_edge"]
    waves = [w for w in events(report, "wave_windows") if not w["warmup"]]
    if (
      not waves
      or first != min(w["admission_edge"] for w in waves)
      or last != max(w["final_l2_ack_edge"] for w in waves)
      or last - first + 1 != report["task_window_edges"]
    ):
      fail("wrong whole-workload window")
    whole = work.Window(target, run, first, last, tuple(blocks), fires)
    result = {"task": _facts(whole, saturation, report["useful_macs"])}
    if prepared.row.workload == "dense_steady":
      steady = report["steady_window"]
      if not steady or steady["block_ids"] != list(range(4, 12)) or len(blocks) != 16:
        _missing("incomplete predeclared long-K interior")
      bounds = {b["id"]: b for b in events(steady, "blocks")}
      if bounds.keys() != set(range(16)):
        _missing("incomplete long-K block boundaries")
      if steady["first_edge"] != min(bounds[i]["first_edge"] for i in steady["block_ids"]) or steady[
        "last_edge"
      ] != max(bounds[i]["last_edge"] for i in steady["block_ids"]):
        fail("cropped long-K interior window")
      interior = tuple(blocks[i] for i in steady["block_ids"])
      routes = {block.route for block in interior}
      selected = tuple(f for f in fires if f.route in routes)
      span = work.Window(target, run, steady["first_edge"], steady["last_edge"], interior, selected)
      result["steady"] = _facts(span, saturation, steady["useful_macs"])
      if result["steady"][1] != steady["edges"]:
        fail("wrong long-K interior window")
    return result
  except CaptureError:
    raise
  except ObservationError as exc:
    raise CaptureError(exc.code, exc.detail) from exc
  except (OSError, KeyError, TypeError, IndexError) as exc:
    raise CaptureError("INCOMPLETE", f"missing or malformed physical work evidence: {exc}") from exc
