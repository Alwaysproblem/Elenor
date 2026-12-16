"""T040: join the sealed instruction stream, actual grants and live BF16 PE work.

The edge stream is dense and can be much larger than memory. Consume it once, retaining
only dynamic parent identities and T039 fires. Legacy N1 reports counts, not byte masks;
its strip check is deliberately not a T039 masked-work or calibration witness.
"""

from __future__ import annotations

import hashlib
import struct
from collections import Counter, deque
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from hardware.coral_nexus.verification.checkers.cu_edges_check import (
  CaptureError,
  events,
  fail,
  owner_key,
  uint,
)
from hardware.coral_nexus.verification.checkers.cu_execution_check import _missing
from hardware.coral_nexus.verification.checkers.cu_multi_check import _CLASS, _Instance, _tag_key
from hardware.coral_nexus.verification.checkers.cu_multi_program import Chain, Parent, _pcs, decode_tss
from hardware.coral_nexus.verification.checkers.rvv_at06_check import iter_retirements_raw
from hardware.coral_nexus.verification.contracts import cu_perf_work_v2 as work
from hardware.coral_nexus.verification.contracts.cu_perf_observation_v1 import ObservationError
from pipeline_validator.cosim.tile_port import ContextKey, TaskKey
from pipeline_validator.package import PackageError, parse_strict
from pipeline_validator.package.cu_frame import target_fingerprint
from pipeline_validator.package.cu_operation import ChainBinding, MatrixParent, PhaseGrant
from pipeline_validator.package.cu_policy_contract import OPERATION_SCHEMA, R5_SCHEMA, SCHEMA
from pipeline_validator.package.cu_progress import _PARENTS, _family_modes, _form, report_digest
from pipeline_validator.package.loader import LoadedPackage

if TYPE_CHECKING:
  from hardware.coral_nexus.verification.checkers.cu_peak_plan import Program
  from hardware.coral_nexus.verification.checkers.cu_workload_schedule import WaveSpec


@dataclass(slots=True)
class _Block:
  """One dynamic chain submission, not one static policy row (N1 reuses row zero)."""

  ordinal: int
  steps: list[tuple[int, int]] = field(default_factory=list)
  end: tuple[int, int] | None = None
  chain: Chain | None = None
  route: work.Route | None = None
  lanes: int = 0
  first: int = 0
  last: int = 0
  last_launch: int = 0


@dataclass(slots=True)
class _Op:
  block: _Block
  pc: int
  retired: int
  step: str
  operation: int
  mt: int
  row: int | None
  mode: str
  tn: int
  seen: int = 0
  launch: int = 0


class _Task:
  def __init__(
    self,
    wave: WaveSpec,
    admission: dict,
    bounds: dict,
    pkg: LoadedPackage,
    proof: dict,
    target: work.Target,
    *,
    calibration: Program | None = None,
  ) -> None:
    self.wave = wave
    self.owner = owner_key(admission["owner"])
    self.frame = uint(admission, "frame_generation")
    self.first = uint(bounds, "admission_edge", 32)
    self.last = uint(bounds, "final_l2_ack_edge", 32)
    if (
      type(wave.warmup) is not bool
      or type(wave.case.blocks) is not int
      or wave.case.blocks < 1
      or type(wave.case.useful_macs) is not int
      or wave.case.useful_macs < 1
    ):
      raise CaptureError("input_error", "invalid CU workload scope or reference volume")
    self.target = target
    self.multi = target.instances > 1
    self.text = pkg.text
    self.pcs = _pcs(self.text, proof["loops"])
    kernel = pkg.view["binding_manifest"]["kernels"][0]
    self.base = kernel["linked_slot"]["text_base"]
    self.policy = policy = kernel["setup_policy"]
    self.actions = policy["actions"]
    self.ordinals = [i for i, a in enumerate(self.actions) if a["kind"] == "chain"]
    self.r5 = policy["schema"] == R5_SCHEMA
    if calibration is not None:
      self._calibrate(calibration)
    elif self.r5:
      (spec,) = policy["chains"]
      self.m, self.n, self.k = spec["m"], spec["n"], spec["k"]
      self.family, self.tk = spec["family"], 1
      if (self.family, self.m, self.n, self.k) != ("c048_tm12", 12, 11, 5):
        raise CaptureError("input_error", "T040 requires the registered R5 short tail")
    else:
      self.family, self.m, self.n, self.tk = "reference", 16, 16, 2
      self.k = wave.case.useful_macs // (wave.case.blocks * self.m * self.n)
      if policy["schema"] != (OPERATION_SCHEMA if self.multi else SCHEMA) or self.k not in (32, 256):
        raise CaptureError("input_error", "unsupported legacy BF16 workload or policy")
    if wave.case.blocks * self.m * self.n * self.k != wave.case.useful_macs:
      raise CaptureError("input_error", "logical block volume differs from workload oracle")
    self.masks = work._masks(self.m, self.n, self.tk) if not self.multi else ()
    self.audit = Counter(
      {(a["operation"], a["pc"], a["mt"], a["tn"]): a["count"] for a in proof.get("matrix_parents", ())}
    )
    self.steps = {s["seq"] - 1: s for s in proof["mac_steps"]} if self.r5 else {}
    self.seq = 0
    self.gpr = [0] * 32
    self.mtype = self.vtype = self.tn = 0
    self.selector: int | None = None
    self.submits: deque[tuple[int, int, int]] = deque()
    self.blocks: dict[int, _Block] = {}
    self.current: dict[int, _Block] = {}
    self.ops: dict[int, _Op] = {}
    self.parents: deque[int] = deque()
    self.entered = False
    self.grant: PhaseGrant | None = None
    self.live: dict[int, _Block] = {}
    self.pending: dict[int, tuple[int, int, _Block | None]] = {}
    self.fires: list[work.Fire] = []
    self.count = 0

  def _calibrate(self, program: Program) -> None:
    """T043-P: take the geometry only from the explicit diagnostic program and bind it to the seal."""
    policy = self.policy
    self.family = "c048_tm12" if program.mode == "BF16-TAIL" else "reference"
    self.m, self.n, self.tk, self.k = program.m, program.tn, program.tk, program.k
    if (
      self.r5 != program.r5
      or (self.target.name, self.target.mode, self.target.instances)
      != (program.target, program.mode, program.n)
      or policy["schema"] != (R5_SCHEMA if program.r5 else OPERATION_SCHEMA if self.multi else SCHEMA)
      or self.wave.case.blocks != program.chains
      or len(self.ordinals) != program.chains
    ):
      raise CaptureError("input_error", "T043-P calibration program differs from its sealed policy")
    if program.r5:
      shape = self.family, self.m, self.n, self.k
      chains = policy["chains"]
      if len(chains) != program.chains or any(
        (c["family"], c["m"], c["n"], c["k"]) != shape for c in chains
      ):
        raise CaptureError("input_error", "T043-P calibration chains differ from the sealed R5 policy")

  def retire(self, edge: int, r: dict) -> None:
    seq, word = r["op_seq"], r["instruction"]
    offset = next(self.pcs, None)
    if (
      offset is None
      or seq != self.seq
      or edge < self.first
      or r["trap"]
      or r["subop_id"]
      or r["pc"] != self.base + offset
      or word != struct.unpack_from("<I", self.text, offset)[0]
    ):
      fail(f"{self.wave.wave_id}: native retirement differs from sealed ELF at op_seq={seq}")
    self.seq += 1
    form = _form(word, multi=self.multi)
    rs = (word >> 15) & 31
    if form == "nexus.cu.action.submit":
      self.submits.append((seq, rs, edge))
      if self.actions[rs]["kind"] == "chain":
        ordinal = self.ordinals.index(rs)
        self.current[ordinal] = self.blocks[seq] = _Block(ordinal)
    elif form == "nexus.cu.chain.end":
      self.current.pop(rs).end = seq, edge
    elif form == "msetmtype":
      self.mtype, self.vtype = self.gpr[rs], self.gpr[(word >> 20) & 31]
      self.tn = 0
    elif form == "msettn":
      self.tn = self.gpr[rs]
    elif form == "nexus.cu.chain.select":
      self.selector = rs
    elif form in _PARENTS:
      step = _PARENTS[form]
      mt, row = decode_tss(self.gpr[rs]) if step == "drain" else ((word >> 8) & 15, None)
      mode = _family_modes(self.family).get((self.mtype, self.vtype))
      if not mode or self.tn != (self.n if step == "mac" else 16):
        fail("retired matrix mode or TN differs from workload")
      ordinal = operation = 0
      if self.multi or self.r5:
        # The one N1 R5 chain binds directly by step and PC, without a selector.
        if self.multi:
          if self.selector is None:
            fail("missing retired matrix selector")
          operation = self.selector
        else:
          (operation,) = (
            i
            for i, a in enumerate(self.policy["operations"])
            if a["step"] == step and a["pc_begin"] <= offset < a["pc_end"]
          )
        rule = self.policy["operations"][operation]
        ordinal = rule["chain"]
        key = operation, offset, mt, self.tn
        if rule["step"] != step or mode["name"] != rule["mode"] or not self.audit[key]:
          fail("retired matrix operation differs from Loader parent proof")
        self.audit[key] -= 1
      elif mode["name"] != ("BF16-MAC-TK2" if step == "mac" else "FP32-MAC") or mt:
        fail("unexpected legacy N1 matrix mode or tile")
      self.selector = None
      block = self.current[ordinal]
      self.ops[seq] = _Op(block, r["pc"], edge, step, operation, mt, row, mode["name"], self.tn)
      if self.multi:
        self.parents.append(seq)
      if step == "mac":
        consumed = len(block.steps) * self.tk
        if self.r5:
          proof = self.steps.pop(seq, None)
          if not proof or (proof["chain"], proof["incarnation"], proof["tk"], proof["consumed_k"]) != (
            ordinal,
            1,
            self.tk,
            consumed,
          ):
            fail("R5 retired MAC differs from the ordered K proof")
        block.steps.append((seq, consumed))
    rd = r["raw_debug_idx"]
    if 0 < rd < 32:
      self.gpr[rd] = r["scalar_data_low32"]

  def submit(self, event: dict, edge: int, epoch: int, pipes: list[_Instance]) -> None:
    if not self.entered or not self.submits or self.frame != uint(event, "frame_generation"):
      fail("unadmitted or extra CU action")
    seq, action, retired = self.submits.popleft()
    rule = self.actions[action]
    slot, inc = uint(event, "logical_slot"), uint(event, "incarnation")
    if (
      (uint(event, "op_seq"), uint(event, "action"), slot) != (seq, action, rule["event"])
      or event["stage"] != {"phase": "phase_open", "chain": "chain_open", "move": "submit"}[rule["kind"]]
      or edge > retired
      or slot in self.pending
    ):
      fail("physical CU action differs from its retired helper")
    block = self.blocks.get(seq)
    self.pending[slot] = inc, edge, block
    if rule["kind"] == "move":
      return
    grant = uint(event, "grant_generation")
    if rule["kind"] == "phase":
      demand = rule["instances"]
      if self.grant or grant != uint(event, "move_key", 32) + 1:
        fail("duplicate or stale CU phase grant")
      instances = (0,)
      if self.multi:
        masks = event["mapping"]
        if (
          uint(event, "program_epoch") != epoch
          or type(masks) is not list
          or len(masks) != 2
          or any(
            type(m) is not int or not 0 <= m < 1 << len(pipes) or m.bit_count() != int(i < demand)
            for i, m in enumerate(masks)
          )
          or masks[0] & masks[1]
        ):
          fail("invalid physical CU mapping or program epoch")
        instances = tuple(m.bit_length() - 1 for m in masks[:demand])
      self.grant = PhaseGrant(
        TaskKey(**event["owner"]["task_key"]), ContextKey(*self.owner[:3]), epoch, grant, instances
      )
      return
    if not self.grant or self.grant.phase_generation != grant or block is None:
      fail("chain outside its accepted phase")
    logical, bank = rule["logical_slot"], rule["bank"]
    inst = self.grant.instances[logical]
    if self.multi:
      if uint(event, "logical_chain") != block.ordinal or uint(event, "slot_mask") != 1 << (
        2 * bank + logical
      ):
        fail("chain differs from sealed logical slot or AM bank")
    elif uint(event, "instance_mask") != 1:
      fail("N1 chain without its physical instance")
    pipe = pipes[inst]
    if any(c.binding.bank == bank for c in pipe.chains.values()):
      fail("AM bank reused before chain publication")
    binding = ChainBinding(self.grant, block.ordinal, inc, logical, bank, inst)
    chain = Chain(binding, {**event, "accepted": edge}, drain_words=[[] for _ in range(self.m)])
    if block.end is None:
      _missing("chain without retired END")
    chain.end_seq, chain.end_retired = block.end
    block.route = work.Route(self.owner, grant, block.ordinal, inc, inst, bank)
    block.chain = pipe.chains[block.ordinal] = chain
    self.live[block.ordinal] = block

  def frontend(self, event: dict, edge: int, tags: dict[int, Parent]) -> None:
    tag = uint(event, "tag")
    ctx, gen, seq = _tag_key(tag)
    op = self.ops.get(seq)
    if (
      (ctx, gen) != self.owner[1:3]
      or op is None
      or uint(event, "pc") != op.pc
      or uint(event, "class") != _CLASS[op.step]
      or edge > op.retired
      or self.live.get(op.block.ordinal) is not op.block
      or not (chain := op.block.chain)
    ):
      fail("matrix frontend event differs from live retired parent")
    binding = chain.binding
    if event["stage"] == "e2":
      group = 0 if self.r5 else self.policy["operations"][op.operation]["operand_group"]
      if (
        not self.parents
        or self.parents.popleft() != seq
        or tag in tags
        or edge <= chain.entry["accepted"]
        or not uint(event, "armed", 1)
        or uint(event, "operation") != op.operation
        or uint(event, "operand_group") != group
        or uint(event, "instance_mask") != 1 << binding.instance
        or uint(event, "am_bank") != binding.bank
        or uint(event, "move_key") != chain.entry["move_key"]
      ):
        fail("duplicate, unordered or wrongly routed E2 matrix parent")
      matrix = MatrixParent(binding, seq, op.pc - self.base, op.step, op.mode, op.mt, op.row, op.tn)
      parent = Parent(matrix, op.operation, group, op.tn, op.pc, op.retired, tag=tag, accepted=edge)
      chain.parents.append(parent)
      tags[tag] = parent
    elif event["stage"] == "mode":
      mode = _family_modes(self.family).get((uint(event, "mtype"), uint(event, "vtype")))
      parent = tags[tag]
      if (
        parent.checked
        or parent.accepted >= edge
        or not uint(event, "accepted", 1)
        or not mode
        or mode["name"] != op.mode
        or uint(event, "mt_index") != op.mt
        or (op.step == "drain" and decode_tss(uint(event, "drain_row")) != (op.mt, op.row))
      ):
        fail("rejected, repeated or wrong physical matrix mode")
      parent.checked = edge
    else:
      fail("unknown matrix frontend stage")

  def compute(
    self, row: dict, records: list[dict], pipe: _Instance, tags: dict[int, Parent], edge: int, inst: int
  ) -> tuple[_Block, int]:
    occupied = 0
    for pe in records:
      if self.multi:
        tag = uint(pe, "tag")
        parent = tags.get(tag)
        if not parent or parent.pushed != parent.children or parent.vmert or parent.matrix.step != "mac":
          fail("PE work without its live, fully dispatched MAC parent")
        ctx, gen, seq = _tag_key(tag)
      else:
        ctx, gen, seq = uint(pe, "ctx_slot"), uint(pe, "ctx_generation"), uint(pe, "op_seq")
      op = self.ops.get(seq)
      if (ctx, gen) != self.owner[1:3] or not op or op.step != "mac" or edge > op.retired:
        fail("PE work differs from retired owner or MAC sequence")
      block = op.block
      route, chain = block.route, block.chain
      quad, strip = uint(pe, "pe_block", 2), uint(pe, "strip", 2)
      lanes = uint(pe, "valid_lanes", 32)
      if (
        route is None
        or chain is None
        or pipe.chains.get(block.ordinal) is not chain
        or edge <= chain.entry["accepted"]
        or chain.ended
        or route.instance != inst
        or uint(pe, "mt_index") != 4 * route.bank
        or pe["stage"] != "bf16_pe_accept"
        or not lanes
        or occupied & (1 << quad)
      ):
        fail("ungranted or duplicate BF16 PE work")
      occupied |= 1 << quad
      if self.multi:
        parent = tags[pe["tag"]]
        if (
          parent.matrix.binding != chain.binding
          or not chain.parents[0].vmert
          or pipe.draining is chain
          or parent.strips[quad] != strip
          or not uint(row, "bank_live", 2) & (1 << route.bank)
        ):
          fail("BF16 strip before seed, out of order or on inactive bank")
        parent.strips[quad] += 1
        if quad == 0 and strip == 3:
          parent.final_leading_strip = edge
        self.fires.append(work.Fire(row["run"], edge, route, seq, quad, strip, uint(pe, "mask"), lanes))
      else:
        # Count enables independently for this strip. No N1 physical-mask field exists.
        bit = 4 * quad + strip
        launch = edge - strip - work._SKEW[quad]
        if (
          "mask" in pe
          or uint(pe, "logical_chain") != block.ordinal
          or op.seen & (1 << bit)
          or self.masks[bit].bit_count() != 2 * lanes
          or (op.launch and op.launch != launch)
          or (not op.launch and launch <= block.last_launch)
        ):
          fail("N1 duplicate, displaced or incorrectly counted BF16 strip")
        op.seen |= 1 << bit
        op.launch = launch
        block.last_launch = max(block.last_launch, launch)
      block.first = block.first or edge
      block.last = edge
      block.lanes += lanes
      self.count += 1
    return block, seq

  def finish(self, run: str) -> tuple[int, ...]:
    if not self.entered or self.grant or self.submits or self.pending or self.parents:
      _missing("incomplete entries, submissions, matrix parents, W6 or grant release")
    blocks = []
    for b in self.blocks.values():
      if not b.route or not b.chain or not b.chain.ended:
        _missing("missing chain grant or END")
      if self.multi:
        blocks.append(work.Block(b.route, self.m, self.n, self.k, tuple(b.steps)))
      elif b.lanes != self.m * self.n * self.k:
        _missing("missing N1 active matrix lanes")
      elif any(self.ops[a].launch >= self.ops[z].launch for (a, _), (z, _) in zip(b.steps, b.steps[1:])):
        fail("out-of-order N1 K launch")
    if self.multi:
      window = work.Window(self.target, run, self.first, self.last, tuple(blocks), tuple(self.fires))
      self.fires.clear()
      return work.count_work(window)
    return (sum(b.lanes for b in self.blocks.values()),)


def _tasks(
  waves: list[WaveSpec],
  packages: Mapping[str, LoadedPackage],
  progress: Mapping[str, dict],
  passive: Path,
  target: dict,
  window: dict,
  boundary: dict,
  manifest: dict,
  *,
  calibration: Mapping[str, Program] | None = None,
) -> dict[tuple[int, ...], _Task]:
  n = uint(target["capabilities"], "physical_instance_count")
  if not 1 <= n <= 3 or not waves or len({w.wave_id for w in waves}) != len(waves):
    raise CaptureError("input_error", "expected scheduled CU N=1,2,3 workload")
  fp = target_fingerprint(target)
  targets = {}
  for slot in {w.slot for w in waves}:
    pkg = packages[slot]
    (kernel,) = pkg.view["binding_manifest"]["kernels"]
    if (
      kernel["linked_slot"]["slot"] != slot
      or kernel["entry_class"] != "cu_frame"
      or pkg.view["target_fingerprint"] != fp
      or kernel["cu_progress"]["sha256"] != report_digest(progress[slot])
    ):
      raise CaptureError("input_error", "wrong CU slot, capability, program class or progress digest")
    mode = "BF16-TAIL" if kernel["setup_policy"]["schema"] == R5_SCHEMA else "BF16-MAC-TK2"
    program = calibration.get(slot) if calibration is not None else None
    if calibration is not None and (program is None or program.n != n or program.target != target["name"]):
      raise CaptureError("input_error", "T043-P calibration slot, target or instance count differs")
    targets[slot] = work.Target(
      target["name"],
      mode if program is None else program.mode,
      manifest["library_sha256"],
      n,
      target["capabilities_sha256"],
    )
  bounds = {(uint(w, "ctx_slot"), uint(w, "ctx_generation")): w for w in events(boundary, "wave_windows")}
  scheduled = dict(enumerate(waves))
  tasks = {}
  for admission in events(window, "admissions"):
    owner = owner_key(admission["owner"])
    wave = scheduled.pop(owner[5], None)
    w = bounds.pop((owner[1], owner[2]), None)
    if (
      not wave
      or not w
      or owner[0]
      or owner[1] != wave.ctx
      or w["wave_id"] != wave.wave_id
      or w["warmup"] is not wave.warmup
    ):
      fail("wave boundary, admission or dispatch ordinal mismatch")
    tasks[owner] = _Task(
      wave,
      admission,
      w,
      packages[wave.slot],
      progress[wave.slot],
      targets[wave.slot],
      calibration=None if calibration is None else calibration[wave.slot],
    )
  if scheduled or bounds or len(boundary["wave_windows"]) != len(waves):
    _missing("incomplete CU wave admissions or boundaries")
  if calibration is not None and len(calibration) != len(targets):
    raise CaptureError("input_error", "T043-P calibration names an unused slot")
  owners = {o[1:3]: t for o, t in tasks.items()}
  status = window["status"]["0"]
  for edge, r in iter_retirements_raw(
    passive / "retirements.jsonl",
    first_edge=uint(window, "first_edge"),
    last_edge=uint(status, "posedge_count"),
  ):
    task = owners.get((r["ctx_slot"], r["ctx_generation"]))
    if not task:
      fail("retirement outside scheduled CU owners")
    task.retire(edge, r)
  if sum(t.seq for t in tasks.values()) != uint(status, "retire_records"):
    _missing("CU retirement count differs from tile status")
  for t in tasks.values():
    if next(t.pcs, None) is not None or t.steps or +t.audit or t.current:
      _missing("incomplete linked instruction or matrix proof stream")
    if len(t.blocks) != t.wave.case.blocks or any(len(b.steps) * t.tk != t.k for b in t.blocks.values()):
      fail("retired K coverage differs from reference blocks")
  return tasks


class _Capture:
  def __init__(self, tasks: dict[tuple[int, ...], _Task], n: int, epoch: int) -> None:
    self.tasks = tasks
    self.epoch = epoch
    self.active: dict[int, _Task] = {}
    self.tags: dict[int, Parent] = {}
    self.pipes = [_Instance() for _ in range(n)]
    self.incarnations: Counter[tuple[int, int]] = Counter()
    self.keys: set[int] = set()
    self.edges = [0] * n
    self.hist: Counter[int] = Counter()
    self.common: Counter[str] = Counter()
    self.witnesses: dict[str, dict] = {}

  def _transport(self, tile: dict, edge: int) -> None:
    for event in events(tile, "transport"):
      stage = event["stage"]
      if stage == "cancel":
        fail("cancelled CU work in a successful workload")
      if stage not in ("phase_open", "chain_open", "submit"):
        continue
      owner = owner_key(event["owner"])
      task = self.tasks.get(owner)
      key = uint(event, "move_key", 32)
      token = owner[1], uint(event, "logical_slot")
      self.incarnations[token] += 1
      if not task or key in self.keys or uint(event, "incarnation") != self.incarnations[token]:
        fail("foreign action owner, reused transaction or wrong event incarnation")
      self.keys.add(key)
      if stage == "phase_open":
        if owner[1] in self.active:
          fail("overlapping CU phases on one Context")
        self.active[owner[1]] = task
      task.submit(event, edge, self.epoch, self.pipes)

  def _close(self, tile: dict, edge: int) -> None:
    release = 0
    for event in events(tile, "terminal"):
      task = self.tasks.get(owner_key(event["owner"]))
      slot = uint(event, "logical_slot")
      if (
        not task
        or slot not in task.pending
        or event["token_kind"] != "w6_store"
        or event["terminal_state"] != "done"
      ):
        fail("foreign, failed or duplicate workload W6 publication")
      inc, opened, block = task.pending.pop(slot)
      if inc != uint(event, "incarnation") or edge <= opened:
        fail("wrong workload terminal incarnation or ordering")
      if block is None:
        continue
      chain = block.chain
      if not chain or chain.end_retired > edge or (task.multi and not chain.ended):
        fail("workload chain published without a matching END")
      if task.multi:
        flags = 0
        for parent in chain.parents:
          if parent.tag is None or self.tags.pop(parent.tag, None) is not parent:
            fail("missing matrix parent identity at publication")
          if parent.matrix.step != "drain" and not 0 < parent.vmert <= parent.delivered <= parent.retired:
            fail("matrix commit or delivery outside its native retirement bound")
          flags |= parent.flags
        expected = task.wave.case.per_block_vme_flags
        if (expected and flags != expected[block.ordinal]) or (
          task.wave.case.blocks == 1 and flags != task.wave.case.vme_flags
        ):
          fail("physical matrix flags differ from independent block oracle")
        # D staging is no longer needed after W6. Keep only the route and work facts.
        chain.drain_words.clear()
        chain.drain_edges.clear()
        chain.parents.clear()
      if not task.multi:
        chain.ended = edge
        releases = [e for e in tile["transport"] if e["stage"] == "phase_release"]
        if (
          len(releases) != 1
          or not uint(releases[0], "settled", 1)
          or uint(releases[0], "move_key") != chain.entry["move_key"]
          or uint(releases[0], "grant_generation") != chain.binding.grant.phase_generation
        ):
          fail("missing or wrong N1 phase release")
      pipe = self.pipes[chain.binding.instance]
      del pipe.chains[block.ordinal]
      del task.live[block.ordinal]
      if not task.live:
        release |= 1 << task.owner[1]
        del self.active[task.owner[1]]
        task.grant = None
    if len(self.pipes) > 1:
      if release != uint(tile, "release_mask", 2):
        fail("physical release differs from last chain terminal")
    elif not release and any(e["stage"] == "phase_release" for e in tile["transport"]):
      fail("N1 release outside chain settlement")

  def _multi(self, tile: dict, edge: int) -> None:
    if uint(tile, "active_mask", 2) != sum(1 << c for c in self.active):
      fail("CU active mask differs from the observed phases")
    frontend = events(tile, "frontend")
    if not frontend:
      return
    seen: set[tuple[str, int]] = set()
    for event in frontend:
      if event["stage"] in ("wait_success", "rv_done"):
        continue
      lane = event["stage"], uint(event, "lane", 2)
      if lane in seen:
        fail("duplicate matrix frontend lane")
      seen.add(lane)
      ctx = uint(event, "ctx_slot", 1)
      if ctx not in self.active:
        fail("frontend parent without an active CU phase")
      self.active[ctx].frontend(event, edge, self.tags)

  def _physical(self, row: dict, pipe: _Instance, edge: int, busy: int) -> tuple[int, int]:
    for chain in pipe.chains.values():
      state = row["chains"][chain.binding.bank]
      if (
        not isinstance(state, dict)
        or uint(state, "logical_chain") != chain.binding.chain
        or uint(state, "move_key") != chain.entry["move_key"]
        or uint(state, "am_bank") != chain.binding.bank
        or uint(state, "closing", 1) != int(bool(chain.ended))
        or uint(state, "published", 1)
      ):
        fail("physical AM route differs from live logical chain")
      if uint(state, "end", 1):
        if (
          chain.ended
          or uint(state, "op_seq") != chain.end_seq
          or edge > chain.end_retired
          or busy
          or not uint(state, "settled", 1)
          or not pipe.closed()
          or pipe.draining is not chain
          or any(n != 4 for n in pipe.sent[: len(chain.drain_words)])
          or any(
            p.popped != p.children
            or not p.checked
            or (p.written != p.children if p.matrix.step == "drain" else not p.delivered)
            for p in chain.parents
          )
        ):
          fail("unsettled matrix parent or wrong physical END")
        chain.ended = edge
        pipe.draining = None
        pipe.sent = [0] * 16
    words = events(row, "D")
    if len(words) != (uint(row, "d_valid", 1) & uint(row, "d_ready", 1)):
      fail("D transfer differs from physical handshake")
    if words:
      if not pipe.draining:
        fail("D without a drain parent")
      pipe.word(edge, words[0], pipe.draining)
    pipeline = events(row, "pipeline")
    if (pipeline or row["compute"]) and not busy:
      fail("work on an idle VME")
    return pipe.check(edge, pipeline, self.tags) if pipeline or pipe.holding else (0, 0)

  def sample(self, rows: list[dict], lines: list[int], edge: int) -> None:
    tile = rows[0]
    for event in events(tile, "entries"):
      task = self.tasks.get(owner_key(event["owner"]))
      if not task or task.entered or uint(event, "frame_generation") != task.frame or edge < task.first:
        fail("wrong workload entry owner, edge or Frame generation")
      task.entered = True
    n = len(self.pipes)
    if n > 1:
      self._multi(tile, edge)
    leased = {}
    for task in self.active.values():
      grant = task.grant
      if not grant:
        fail("missing active physical grant")
      if n > 1 or task.live:
        for slot, inst in enumerate(grant.instances):
          if inst in leased:
            fail("physical VME granted to multiple owners")
          leased[inst] = task, slot, grant.phase_generation
    commits = flags = 0
    hits = []
    for inst, row in enumerate(rows):
      if n > 1 and uint(row, "conflict", 1):
        fail("physical mapping conflict")
      if inst not in leased:
        if row["owner"] is not None or row["phase_generation"] is not None or events(row, "compute"):
          fail("unowned workload grant or PE event")
        if n > 1 and (
          row["pipeline"] or row["D"] or uint(row, "bank_live") or row["logical_slot"] is not None
        ):
          fail("unowned physical VME work")
        continue
      task, slot, generation = leased[inst]
      if (
        owner_key(row["owner"]) != task.owner
        or uint(row, "phase_generation") != generation
        or (n > 1 and uint(row, "logical_slot") != slot)
      ):
        fail("physical VME owner, phase or logical slot differs from grant")
      pipe = self.pipes[inst]
      if records := events(row, "compute"):
        if not task.first <= edge <= task.last:
          fail("physical MAC outside its own admission-to-ACK window")
        block, seq = task.compute(row, records, pipe, self.tags, edge, inst)
        if not task.wave.warmup:
          self.edges[inst] += 1
          hits.append((inst, task, block, seq))
      if n > 1:
        commit, flag = self._physical(row, pipe, edge, uint(tile, "busy_mask", n) & (1 << inst))
        commits |= commit << inst
        flags |= flag << (4 * inst)
    if n > 1 and (commits != uint(tile, "commit_mask", n) or flags != uint(tile, "flag_mask", 4 * n)):
      fail("physical commit or flags lanes disagree")
    self._close(tile, edge)
    self._transport(tile, edge)
    if hits:
      self.hist[len(hits)] += 1
    if len(hits) < 2:
      return
    owners = {t.owner for _, t, _, _ in hits}
    for kind, present in (
      ("multi_vme", True),
      ("triple_vme", len(hits) == 3),
      ("same_task_multi_vme", len(owners) < len(hits)),
      ("dual_context", len(owners) > 1),
    ):
      if present:
        self.common[kind] += 1
        if kind not in self.witnesses:
          self.witnesses[kind] = {
            "edge": edge,
            "records": [
              {
                "line": lines[i],
                "instance": i,
                "wave_id": t.wave.wave_id,
                "ctx_slot": t.owner[1],
                "ctx_generation": t.owner[2],
                "dispatch_ordinal": t.owner[5],
                "op_seq": seq,
                "phase_generation": rows[i]["phase_generation"],
                "logical_chain": b.ordinal,
              }
              for i, t, b, seq in hits
            ],
          }


def grade_mac_rows(
  rows: Iterable[dict],
  window: dict,
  *,
  waves: list[WaveSpec],
  packages: Mapping[str, LoadedPackage],
  progress: Mapping[str, dict],
  passive: Path,
  target: dict,
  boundary: dict,
) -> dict[str, Any]:
  """Grade all waves of an authenticated CU pair; exclude priming waves only from totals."""
  try:
    raw = (passive / "manifest.json").read_bytes()
    run = hashlib.sha256(raw).hexdigest()
    manifest = parse_strict(raw.decode())
    tasks = _tasks(waves, packages, progress, passive, target, window, boundary, manifest)
    n = target["capabilities"]["physical_instance_count"]
    capture = _Capture(tasks, n, uint(manifest, "program_epoch"))
    first = uint(window, "first_edge", 32)
    last = uint(window["status"]["0"], "posedge_count", 32)
    group: list[dict] = [{} for _ in range(n)]
    lines = [0] * n
    seen = 0
    edge = first
    for line, row in enumerate(rows, 2):
      inst = uint(row, "instance", 2)
      if row["run"] != run or uint(row, "tile") or edge > last or uint(row, "edge", 32) != edge:
        fail("cross-run or displaced workload PE row")
      if inst >= n or seen & (1 << inst):
        fail("repeated or foreign physical instance")
      group[inst], lines[inst] = row, line
      seen |= 1 << inst
      if seen == (1 << n) - 1:
        capture.sample(group, lines, edge)
        edge += 1
        seen = 0
    if seen or edge != last + 1:
      _missing("truncated workload PE capture")
    counts = [0] * n
    fires = 0
    blocks: list[dict[str, Any]] = []
    for t in sorted(tasks.values(), key=lambda t: t.owner[5]):
      actual = t.finish(run)
      if sum(actual) != t.wave.case.useful_macs:
        fail("physical MAC work differs from independent wave oracle")
      if t.wave.warmup:
        continue
      for inst, value in enumerate(actual):
        counts[inst] += value
      fires += t.count
      for b in t.blocks.values():
        route = b.route
        if route is None:
          _missing("missing measured route")
        blocks.append(
          {
            "block_id": len(blocks),
            "wave_id": t.wave.wave_id,
            "dispatch_ordinal": t.owner[5],
            "ctx_slot": t.owner[1],
            "ctx_generation": t.owner[2],
            "phase_generation": route.phase,
            "logical_chain": route.chain,
            "incarnation": route.incarnation,
            "instance": route.instance,
            "am_bank": route.bank,
            "useful_macs": b.lanes,
            "first_mac_edge": b.first,
            "last_mac_edge": b.last,
          }
        )
    steady = boundary.get("steady_window")
    interior = None
    if steady:
      ids = steady["block_ids"]
      if (
        not ids
        or ids != sorted(set(ids))
        or len(ids) != steady["interior_blocks"]
        or any(type(i) is not int or not 0 <= i < len(blocks) for i in ids)
        or any(
          not steady["first_edge"]
          <= blocks[i]["first_mac_edge"]
          <= blocks[i]["last_mac_edge"]
          <= steady["last_edge"]
          for i in ids
        )
      ):
        fail("steady MAC blocks differ from the interior boundary")
      interior = sum(blocks[i]["useful_macs"] for i in ids)
    if not blocks or sum(counts) >= 1 << 32:
      _missing("no measured workload MACs or counter overflow")
    return {
      "run": run,
      "m_fires": fires,
      "useful_macs": sum(counts),
      "m_valid_lanes": sum(counts),
      "by_instance": {str(i): v for i, v in enumerate(counts)},
      "mac_edges_per_instance": {str(i): v for i, v in enumerate(capture.edges)},
      "concurrent_vme_mac_histogram": {str(i): capture.hist[i] for i in range(1, n + 1)},
      "any_vme_mac_edges": sum(capture.hist.values()),
      "multi_vme_concurrent_edges": capture.common["multi_vme"],
      "triple_vme_concurrent_edges": capture.common["triple_vme"],
      "same_task_multi_vme_concurrent_edges": capture.common["same_task_multi_vme"],
      "dual_context_concurrent_edges": capture.common["dual_context"],
      "common_edge_witnesses": capture.witnesses,
      "blocks": blocks,
      "steady_useful_macs": interior,
      "physical_masks_observed": n > 1,
      "evidence_scope": "accepted_parent_and_physical_byte_masks"
      if n > 1
      else "N1_strip_counts_only_no_E2_or_byte_mask",
    }
  except CaptureError:
    raise
  except ObservationError as exc:
    raise CaptureError(exc.code, exc.detail) from exc
  except PackageError as exc:
    raise CaptureError("input_error", f"invalid CU workload identity: {exc}") from exc
  except (OSError, ValueError, KeyError, TypeError, IndexError, AttributeError) as exc:
    raise CaptureError("INCOMPLETE", f"missing or malformed CU workload evidence: {exc}") from exc
