"""Join a sealed finite choice to the input, retired operands and the actual P1 MOVE."""

from __future__ import annotations

import struct
from collections import defaultdict
from dataclasses import dataclass
from typing import TYPE_CHECKING

from hardware.coral_nexus.verification.checkers.cu_edges_check import fail, uint
from pipeline_validator.cosim.cu_schedule import global_name
from pipeline_validator.package.cu_progress import R5_SELECTION_VERSION, _form

if TYPE_CHECKING:
  from pipeline_validator.cosim.abi import NativeRetirement
  from pipeline_validator.cosim.cu_launch import InputLaunch


@dataclass(frozen=True, slots=True)
class Selection:
  index: int
  progress: dict
  rejected_action: int | None = None

  @property
  def rejected(self) -> bool:
    return self.rejected_action is not None

  def witness(self, ctx: int) -> dict:
    choice = self.progress["selection"]
    target = next(s for s in self.progress["submissions"] if s["seq"] == choice["submit_seq"])
    return {
      "ctx_slot": ctx,
      "index": self.index,
      **{k: choice[k] for k in ("selector_binding", "selector_offset", "load_seq", "submit_seq")},
      **{k: target[k] for k in ("frame_offset", "l2_offset", "length")},
    }


def resolve_selections(launch: InputLaunch, pins: tuple[int, ...]) -> dict[int, Selection]:
  """Only after authenticating the pair. No DUT observation participates in case selection."""
  proof = launch.progress
  if proof["version"] != R5_SELECTION_VERSION:
    return {}
  choice = proof["selection"]
  cases = choice["cases"]
  policy = launch.program.image.view["binding_manifest"]["kernels"][0]["setup_policy"]
  local = policy["bindings"][choice["selector_binding"]]["name"]
  plans = {}
  for ctx in pins:
    name = global_name(ctx, local) if launch.program.scheduled_bindings is not None else local
    index = struct.unpack_from("<H", launch.inputs[name], choice["selector_offset"])[0]
    if index < len(cases):
      plans[ctx] = Selection(index, proof | cases[index])
      continue

    # There is no valid case here. Only the common prefix *before* the rejected
    # instruction can have been issued. Never use a legal case's target offsets.
    def before_guard(case: dict) -> tuple[list[dict], int]:
      rows = case["submissions"] if "submissions" in case else proof["submissions"]
      guard = choice["submit_seq"]
      return [s for s in rows if s["seq"] < guard], next(s["action"] for s in rows if s["seq"] == guard)

    prior, action = before_guard(cases[0])
    if any(before_guard(case) != (prior, action) for case in cases[1:]):
      fail("no common pre-selection submission prefix")
    plans[ctx] = Selection(index, proof | {"submissions": prior, "deliveries": []}, action)
  return plans


def check_rejection(plan: Selection, window: dict, services: dict) -> None:
  """A real helper fault drains through ERROR, never through the successful phase path."""
  if len(window["admissions"]) != 1 or len(services["faults"]) != 1:
    fail("expected one rejected Task and one descriptor fault")
  owner = window["admissions"][0]["owner"]
  key = owner["task_key"]
  fault = services["faults"][0]
  seq = plan.progress["selection"]["submit_seq"]
  if (
    fault["code"] != "INVALID_DESCRIPTOR"
    or uint(fault, "tile_id") != owner["tile_id"]
    or uint(fault, "context_id") != owner["ctx_slot"]
    or uint(fault, "aux1") != owner["ctx_generation"]
    or uint(fault, "aux0") != seq - 1
    or (uint(fault, "severity"), uint(fault, "source"), uint(fault, "engine_id")) != (1, 2, 1)
    or window["outputs"] != {}
    or window["flags"] != []
    or any(
      uint(window["status"]["0"], k)
      for k in ("accepted_but_unreturned_credit", "fatal_code", "message_seq_gap_seen", "staged_pending")
    )
  ):
    fail("wrong selection fault identity or successful publication")
  events = services["task_events"]
  if [e["type"] for e in events] != ["RETIRE_READY", "TASK_COMPLETION"]:
    fail("missing fault retirement or spurious phase signal")
  ready, completion = events
  fields = ready["fields"]
  drain = uint(fields, "drain_evidence_seq")
  expected = key | {
    "ctx_slot": owner["ctx_slot"],
    "ctx_generation": owner["ctx_generation"],
    "drain_evidence_seq": drain,
  }
  if (
    not drain
    or fields != expected
    or completion["fields"] != key | {"status": "ERROR", "first_fault_ref": 0}
    or not uint(ready, "cycle") < uint(completion, "cycle") < services["cycles"]
  ):
    fail("unowned or unsuccessful fail-stop drain")


def check_isolation(
  common: list[dict],
  task: dict,
  facts: dict,
  retired: list[tuple[int, NativeRetirement]],
) -> None:
  """Multi-VME cancels the rejected submit instead of retiring a trap."""
  from hardware.coral_nexus.verification.checkers.cu_closure import _lifecycle, _Trace, _w6

  ctx = task["owner"]["ctx_slot"]
  trace = _Trace(common, {ctx: task})
  report = _lifecycle(trace, None, task, fault=True)
  fault = facts["helpers"][-1]
  if (
    report["scalar_isolation"] is None
    or report["canceled_entries"] < 1
    or not report["start"] < fault["edge"] < report["freeze"] <= report["abort"]
    or retired[-1][1].edge_ordinal >= report["freeze"]
  ):
    fail("rejected submit lacks a matching unretired entry at isolation")
  waits = (
    (ctx, (r.field("instruction") >> 15) & 31, r.edge_ordinal)
    for _, r in retired
    if _form(r.field("instruction"), multi=True) == "nexus.event.wait"
  )
  _w6(trace, waits, facts["actions"], False, common)


def check_selection(
  plan: Selection,
  ctx: int,
  policy: dict,
  facts: dict,
  actions: list[dict],
  vectors: list[dict],
  releases: dict[int, int],
  retired: list[tuple[int, NativeRetirement]],
) -> None:
  """N1 exposes W6 and retirements, not a WAIT bus or the four staging flops.

  Reconstruct each CSR source from its own retired writer. Require the matching
  terminal before the WAIT successor and check the actual accepted tuple separately.
  """
  choice = plan.progress["selection"]
  base = facts["frame_bases"][ctx]
  regs = {0: 0, 10: base}
  staged: dict[str, int] = {}
  issued = {a["op_seq"]: a for a in actions}
  pending: dict[int, dict] = {}
  inputs: list[dict] = []
  reads = defaultdict(list)
  for v in vectors:
    if not v["write"]:
      reads[v["op_seq"]].append(v)
  if plan.rejected and (facts["vectors"] or facts["holds"] or any(not a["inbound"] for a in actions)):
    fail("unexpected Frame access or output before selection rejection")
  barrier = vl = loaded = 0
  submitted = False
  for _, r in retired:
    if r.field("ctx_slot") != ctx:
      continue
    word, seq = r.field("instruction"), r.field("op_seq") + 1
    op = _form(word, multi=True)
    rd, rs, rt = (word >> 7) & 31, (word >> 15) & 31, (word >> 20) & 31
    dest, data = r.field("raw_debug_idx"), r.field("scalar_data_low32")
    imm = ((word >> 20) ^ 2048) - 2048
    if r.edge_ordinal <= barrier or r.field("subop_id"):
      fail("retirement overtook a selection WAIT or has a foreign subop")
    if seq == choice["load_seq"]:
      address = regs[rs] + imm - base
      source = next(
        (
          a for a in reversed(inputs) if a["frame_offset"] <= address <= a["frame_offset"] + a["length"] - 2
        ),
        None,
      )
      if (
        op != "lhu"
        or not rd
        or dest != rd
        or data != plan.index
        or source is None
        or policy["actions"][source["action"]]["binding"] != choice["selector_binding"]
        or source["l2_offset"] + address - source["frame_offset"] != choice["selector_offset"]
      ):
        fail("selector lhu differs from the waited input or authenticated index")
      # A dependent ALU result may share the load's retirement batch.
      loaded = r.edge_ordinal
    if op and op.startswith("nexus.cu.param."):
      staged[op.removeprefix("nexus.cu.param.")] = regs[rs]
    elif op == "nexus.cu.action.submit":
      rule = policy["actions"][rs]
      target = seq == choice["submit_seq"]
      if target:
        if not loaded or rule.get("carrier") != "dynamic_range":
          fail("selection does not identify a post-load dynamic submit")
        barrier = max(barrier, loaded)
        submitted = True
      if target and plan.rejected:
        if rs != plan.rejected_action or not r.field("trap"):
          fail("unexpected retirement of rejected submit")
        continue
      action = issued.pop(seq - 1)
      if action["action"] != rs or not barrier < action["accepted"] <= r.edge_ordinal:
        fail("wrong P1 action or submit retirement order")
      if rule.get("carrier") == "dynamic_range" and staged != {
        "token": action["logical_slot"],
        **{k: action[k] for k in ("frame_offset", "l2_offset", "length")},
      }:
        fail("retired parameters differ from the accepted MOVE snapshot")
      pending[rule["event"]] = action
      staged.clear()
    elif op == "nexus.event.wait":
      action = pending.pop(rs)
      barrier = max(barrier, releases.get(action["move_key"], action["published"]))
      if action.get("inbound"):
        inputs.append(action)
    elif op == "vsetivli":
      vl = rs
    elif op == "msettn":
      vl = regs[rs]
    elif op in ("vle16.v", "vle32.v"):
      start = regs[rs]
      stop = start + vl * (2 if op == "vle16.v" else 4)
      lines = set(range(start & ~31, stop, 32))
      for v in reads.pop(seq - 1, ()):
        if (
          v["length"] != 32
          or v["address"] not in lines
          or not barrier < v["accepted"] < v["closed"] <= r.edge_ordinal
        ):
          fail("vector read differs from retired Frame address or WAIT order")
        lines.remove(v["address"])
      if lines:
        fail("missing selected Frame vector read")
    if op in ("add", "addi", "lui", "slli", "xor") and rd:
      if op == "lui":
        expected = word & 0xFFFFF000
      elif op == "slli":
        expected = regs[rs] << rt
      elif op == "xor":
        expected = 0 if rs == rt else regs[rs] ^ regs[rt]
      else:
        expected = regs[rs] + (imm if op == "addi" else regs[rt])
      if dest != rd or data != expected & 0xFFFFFFFF:
        fail("retired scalar source differs from linked arithmetic")
    if 0 < dest < 32:
      if dest != rd or op not in ("add", "addi", "lui", "slli", "xor", "lhu", "vsetivli", "msettn"):
        fail("spurious or misdirected scalar writer")
      regs[dest] = data
  if plan.rejected_action is not None:
    # On N1 the instruction traps. On multi-VME it never retires: join
    # the rejected action to the accepted parameter writers, not to a fake row.
    rule = policy["actions"][plan.rejected_action]
    fault = facts["helpers"][-1]
    size = staged["length"]
    if (
      not loaded
      or fault["stage"] != "fault"
      or fault["op_seq"] != choice["submit_seq"] - 1
      or fault["action"] != plan.rejected_action
      or not max(barrier, loaded) < fault["edge"]
      or (submitted and fault["edge"] > retired[-1][1].edge_ordinal)
      or staged.keys() != {"token", "length", "frame_offset", "l2_offset"}
      or staged["token"] != rule["event"]
      or not size
      or all(
        rule[k] <= staged[k] <= rule[k] + rule["byte_length"] - size
        for k in ("l2_offset", "frame_offset")
      )
    ):
      fail("missing pre-accept rejection of the actual out-of-domain descriptor")
    submitted = True
  if not submitted or issued or pending or reads:
    fail("missing selected submit, WAIT or vector owner")
