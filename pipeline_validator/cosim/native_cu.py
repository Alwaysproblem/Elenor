"""One real CU Tile. Scenarios select pinned schedules, never DUT operations or results."""

from __future__ import annotations

import ctypes
import hashlib
import struct
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError, fail, read_pair
from hardware.coral_nexus.verification.checkers.cu_execution_check import check_execution
from hardware.coral_nexus.verification.checkers.cu_n1_check import check_n1

from ..memory.allocator import MemoryInvariantError
from ..memory.byte_store import ByteStore
from ..package import parse_strict
from ..package.cu_operand import operand_moves, operand_stream
from ..package.cu_progress import report_digest
from . import abi
from .cu_capture import N1_LIMITS, admission_record, capture_inputs, file_sha256, save_window, start_passive
from .cu_exec_abi import CuExecError, CuExecSession, verify_exec_receipt
from .cu_execution import CuProgram, compile_cu
from .cu_plan import MODE_PINS, QUAD_DRAIN_HOLD, check_bindings, resolve_plan
from .cu_schedule import global_name
from .cu_tasks import check_reservation, check_task_events, private_storage, task_flags, task_inputs
from .cu_terminals import TerminalJournal, load_case, resolve_case, stimulus
from .native_vme import grade_output
from .native_vme_dual import check_retirements, collect_dispatches
from .rtl_backend import RtlTileBackend, TickObservation
from .run import (
  EXIT_FAIL,
  EXIT_INCOMPLETE,
  EXIT_PASS,
  REPO_ROOT,
  CosimInputError,
  _fault_records,
  _residual_pending,
  _write_json,
  drive_group,
)


class _Port(RtlTileBackend):
  """Journal complete accepted frames before Group service; delay only unpresented responses."""

  def __init__(self, program: CuProgram, library: Path, out: Path, injection: dict):
    self.requests: list[dict] = []
    self.task_events: list[dict] = []
    self.delays: list[dict] = []
    self._delay = injection.get("edges", 0)
    self._direction = injection.get("kind") == "delay_write"
    self._span = None
    if "l2_offset" in injection:
      start = injection["l2_offset"]
      self._span = (start, start + injection["byte_length"])
    self._pending: dict[int, dict] = {}
    self._index = next(
      (v["index"] for v in program.descriptors if v["handle"] == injection.get("handle")), None
    )
    self._cycle = 0
    self.withheld = 0
    super().__init__(
      0,
      library=library,
      is_unit_stub=False,
      exec_projections=program.projections,
      exec_target=program.target,
      incomplete_out_dir=out,
      g2t_not_before=self._not_before,
    )
    self.terminal = TerminalJournal(injection, self.slot_specs) if "trigger" in injection else None
    self.attach_observer(self._observe)

  def _observe(self, tick: TickObservation) -> None:
    self._cycle = tick.cycle
    if self.terminal is not None:
      self.terminal.observe(tick)
    self.withheld += sum(ch == "MEMORY" for ch, _ in tick.withheld)
    if self._pending:
      for beat in tick.g2t_accepted:
        if beat.message_type != "MEM_RSP" or beat.beat_index or not beat.not_before:
          continue
        delay = self._pending.pop(beat.message_seq)
        if beat.not_before != delay["release"] or tick.cycle < beat.not_before:
          fail("wrong release of withheld MEMORY header")
        delay.update(accepted=tick.cycle, edge=tick.posedge)

  def pop_retirement(self) -> abi.NativeRetirement | None:
    record = super().pop_retirement()
    if record is not None and self.terminal is not None:
      self.terminal.retired(record)
    return record

  def pop_inbound(self):
    msg = super().pop_inbound()
    if msg is not None and msg.message_type == "MEM_REQ":
      self.requests.append({**msg.fields, "payload_hex": msg.payload.hex()})
    elif msg is not None and msg.message_type in ("PHASE_SIGNAL", "RETIRE_READY", "TASK_COMPLETION"):
      self.task_events.append({"type": msg.message_type, "cycle": self._cycle, "fields": msg.fields})
    return msg

  def _not_before(self, msg) -> int:
    if self._delay and msg.message_type == "MEM_RSP":
      txn = msg.fields["txn_id"]
      req = next((r for r in reversed(self.requests) if r["txn_id"] == txn), None)
      if (
        req is not None
        and req["binding_id"] == self.delay_binding
        and bool(req["mem_op"]) == self._direction
      ):
        if self._span is not None:
          start, end = self._span
          if not start <= req["binding_offset"] <= end - req["length"]:
            return 0
        first = self._cycle + 1
        delay = {"segment": txn, "first": first, "release": first + self._delay}
        if self._span is not None:
          # Follow the actual header through P1, even if a queued response
          # could not reach the head until after its not-before deadline.
          delay["message_seq"] = msg.message_seq
          self._pending[msg.message_seq] = delay
        self.delays.append(delay)
        return first + self._delay
    return 0

  delay_binding: int | None = None

  def closure_pending(self) -> bool:
    fn = getattr(self.abi._lib, "bp_cu_closure_pending_v1", None)
    if fn is None:
      raise CaptureError("INCOMPLETE", "missing CU endpoint observation")
    fn.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
    fn.restype = ctypes.c_int
    pending = ctypes.c_uint32()
    if fn(self.abi._sim, ctypes.byref(pending)) != abi.CN_OK:
      raise CaptureError("INCOMPLETE", "CU endpoint observation rejected")
    return bool(pending.value)

  def check_delay(self) -> None:
    if self._delay and (not self.delays or not self.withheld):
      fail("scheduled memory backpressure did not reach the link")
    if self._span is not None and (self._pending or self.withheld < self._delay):
      fail("incomplete pipeline input delay or missing P1 acceptance")


def _require_policy(program: CuProgram, library: Path) -> dict:
  handle = abi.load(library)
  try:
    session = CuExecSession(handle, target=program.target)
    session.bind(
      program.projections,
      cfg=abi.CnBeginCfg(tile_count=1, inject_abort_at_tick=-1, inject_fatal_at_tick=-1),
    )
    before = handle.status()
    refusal = handle.exec_drive([])
    if refusal != abi.CN_ERR_STATE or bytes(before) != bytes(handle.status()) or before.posedge_count:
      fail("unattached handle accepted a drive or advanced")
    return {
      "kind": "missing_policy",
      "drive_rc": refusal,
      "posedge_count": before.posedge_count,
      "verdict": "REJECTED_BEFORE_DRIVE",
    }
  finally:
    handle.destroy()


def _exercise(port: _Port, kind: str, action: int, operand: int, hold: int) -> None:
  if not 0 <= action < 32 or not 0 <= operand < 1 << 32 or not 0 <= hold < 1 << 32:
    raise CosimInputError("CU stimulus exceeds its native field")
  fn = getattr(port.abi._lib, "bp_cu_exercise_v1", None)
  if fn is None:
    raise CaptureError("INCOMPLETE", "no CU verification stimulus provider")
  fn.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32]
  fn.restype = ctypes.c_int
  if fn(port.abi._sim, kind.encode(), action, operand, hold) != abi.CN_OK:
    raise CosimInputError("rejected CU stimulus")


def _retirement_identity(retirements: list[tuple[int, abi.NativeRetirement]]) -> str:
  """Preserve architectural order, not the edge/lane packing affected by a stall."""
  digest = hashlib.sha256()
  for tile, record in retirements:
    digest.update(
      struct.pack(
        "<7I",
        tile,
        record.field("ctx_slot"),
        record.field("ctx_generation"),
        record.field("op_seq"),
        record.field("subop_id"),
        record.field("pc"),
        record.field("instruction"),
      )
    )
  return digest.hexdigest()


def _run(
  program: CuProgram,
  library: Path,
  cases: dict[int, Any],
  identity: dict,
  inputs: dict[str, bytes],
  budget: int,
  inject: dict,
  stream: bool,
  directory: Path,
  normal: Path | None,
) -> dict:
  directory.mkdir(parents=True)
  kind = inject.get("kind")
  reject = kind in {"out_of_range", "stale_generation", "write_readonly"}
  instances = program.target["capabilities"]["physical_instance_count"]
  multi = instances > 1
  dispatches = {r.context_id: (ordinal, r.role_id) for ordinal, _, r in collect_dispatches(program.entry)}
  setup = program.setup
  pairs = program.image.view["binding_manifest"]["kernels"][0]["setup_policy"]["task_pairs"]
  port = _Port(program, library, directory, inject)
  store = ByteStore()
  try:
    first = int(port.abi.status().posedge_count) + 1
    if normal is not None:
      limits = N1_LIMITS | {
        "max_edge_records": instances * N1_LIMITS["max_edge_records"],
        "max_total_bytes": instances * N1_LIMITS["max_total_bytes"],
        "max_row_bytes": instances * N1_LIMITS["max_row_bytes"],
      }
      start_passive(port.abi, directory, normal, identity, limits)
    if reject or kind == "overlap":
      _exercise(port, inject["stimulus"], inject["action"], inject["operand"], inject.get("hold", 0))
    elif kind == "hold_drain":
      # The same verification input can stall consumption of a matching MAC
      # or drain. Only E2 chooses the owner, never the host or the instance ID.
      _exercise(port, "hold_consume", inject["action"], inject["operand"], inject["hold"])
    elif inject.get("trigger") == "stale_a2":
      _exercise(port, "stale_generation", inject["action"], 0, 0)
    group, prepared, cycle = program.launch(port, store, inputs, budget)
    admissions: dict[tuple[int, int], dict] = {}
    reservations: list[dict] = []
    storage: list[dict] = []
    pins: list[dict] = []
    used: set[str] = set()

    def observe(_cycle, machine):
      for ticket in machine.admission.tickets.values():
        key = (ticket.ctx_slot, ticket.ctx_generation)
        if ticket.accepted and key not in admissions and ticket.arena_alloc_gen is not None:
          record = admission_record(ticket)
          if (
            ticket.ctx_slot not in cases
            or dispatches[ticket.ctx_slot] != (ticket.key.dispatch_ordinal, ticket.route.binding.role_id)
            or any(ctx == ticket.ctx_slot for ctx, _ in admissions)
          ):
            fail("Task admitted outside its unique pinned dispatch")
          admissions[key] = record
          live = machine.admission.cu_budget_snapshot(ticket.tile_id)
          check_reservation(live, record["owner"], setup, program.target, pairs, ticket.txn_id)
          if len(admissions) == len(cases):
            holders = [row["owner"] for row in live["holders"]]
            if len(holders) != len(cases) or any(r["owner"] not in holders for r in admissions.values()):
              fail("pinned Tasks never held their W1 capacity simultaneously")
          if multi:
            storage.extend(private_storage(ticket, used))
            # A shared pending install and a later warm hit are both legal, but
            # each accepted ticket must own a distinct reference to this image.
            view = machine.program_table.view(prepared.images[program.slot], ticket.tile_id)
            if (
              view is None
              or not ticket.program_ref_owned
              or view.epoch != setup.program_epoch
              or view.slot_address != setup.slot_address
              or view.bytes_served != setup.text_bytes
              or not len(admissions) <= view.refs <= len(cases)
              or ticket.bind_program != {**view.identity.wire_fields(), "program_epoch": view.epoch}
            ):
              fail("accepted Task without its own Loader-verified PROGRAM reference")
            ready = machine.program_ready_wire_seq(ticket.tile_id, view.identity, view.epoch)
            if ready is None or ready > port.g2t_accepted_seq("PROGRAM"):
              fail("accepted Task before PROGRAM_READY crossed the link")
            pins.append(
              {
                "owner": record["owner"],
                "ready_seq": ready,
                "refs": view.refs,
                "bytes_served": view.bytes_served,
                "slot_address": view.slot_address,
                "epoch": view.epoch,
              }
            )
          reservations.append(live)
          if port._index is not None:
            port.delay_binding = next(
              b["binding_id"] for b in record["bindings"] if b["desc_index"] == port._index
            )
      if port.terminal is not None:
        port.terminal.after_step(_cycle, machine, admissions)

    window = drive_group(
      group,
      {0: port},
      cycle,
      budget,
      after_step=observe,
      closure_pending=port.closure_pending if multi else None,
    )
    if window.incomplete is not None:
      _write_json(directory / "incomplete.json", window.incomplete)
      (directory / "retirements.jsonl").write_bytes(window.retire_bytes())
      diagnostic = {"requests": port.requests, "task_events": port.task_events}
      if port.terminal is not None:
        diagnostic.update(port.terminal.services(group, port, window), faults=_fault_records(group))
      _write_json(directory / "services.json", diagnostic)
      raise CaptureError("INCOMPLETE", str(window.incomplete["verdict"]))
    faults = _fault_records(group)
    residual = _residual_pending(group, {0: port})
    if port.observer_errors or residual or len(admissions) != len(cases):
      raise CaptureError("INCOMPLETE", f"admission or closure: {port.observer_errors} {residual}")
    final = group.admission.cu_budget_snapshot(port.tile_id)
    if (
      final is None
      or final["holders"]
      or final["used_pairs"]
      or final["used_terminals"]
      or final["reserves"] != final["releases"]
      or final["reserves"] != len(reservations)
    ):
      fail("W1 capacity reservation or release imbalance")
    image = program.image
    base = image.view["image"]["link_layout"]["text_base"]
    flags = []
    outputs = {}
    for name, expected in inputs.items():
      b = program.bindings[name]
      if store.read_hbm(b.base_iova, b.size_bytes) != expected:
        fail("input canary changed")
    if port.terminal is not None:
      # A partial program is not a successful numerical execution. Check
      # the actual output canaries even if no MEMORY store was observed.
      if port.read_vme_result() is not None:
        fail("cancelled Task emitted a successful flag snapshot")
      for binding in program.bindings.values():
        if binding.permissions == "w" and any(
          store._read_relaxed("hbm", binding.base_iova, binding.size_bytes)[1]
        ):
          fail("cancelled Task wrote output bytes")
    elif reject:
      if (
        not group.sequencer.faulted
        or len(faults) != 1
        or faults[0]["code"] != "INVALID_DESCRIPTOR"
        or port.requests
        or port.read_vme_result() is not None
      ):
        fail(f"expected pre-accept descriptor rejection, got {faults}, requests={len(port.requests)}")
      (oracle,) = cases.values()
      for name in oracle.outputs:
        binding = program.release.bindings[name]
        if any(store._read_relaxed("hbm", binding.base_iova, binding.size_bytes)[1]):
          fail("rejected transfer wrote output bytes")
    else:
      if faults or group.sequencer.faulted:
        fail(f"unexpected DUT fault: {faults}")
      stats, errors = check_retirements(window.retirements, admissions, image.text, base)
      if errors or stats.keys() != cases.keys():
        fail(f"missing or invalid sealed retirement: {errors}")
      results = []
      while (result := port.read_vme_result()) is not None:
        results.append(result)
      flags = task_flags(results, admissions, setup)
      if multi:
        check_task_events(port.task_events, admissions)
      for snapshot in flags:
        ctx = snapshot["ctx_slot"]
        oracle = cases[ctx]
        actual_flags = (snapshot["vme"], snapshot["rvv"])
        for name, expected in oracle.outputs.items():
          b = program.bindings[global_name(ctx, name) if multi else name]
          label = f"ctx{ctx}_{name}" if multi else name
          try:
            outputs[label] = store.read_hbm(b.base_iova, b.size_bytes)
          except MemoryInvariantError as exc:
            fail(f"{label}: missing final HBM bytes: {exc}")
          errors = grade_output(
            expected, outputs[label], (oracle.vme_flags, oracle.rvv_flags), actual_flags
          )
          if errors:
            fail(f"{label}: {errors[:3]}")
    port.check_delay()
    save_window(
      directory,
      passive=normal is not None,
      inputs=identity,
      admissions=list(admissions.values()),
      first_edge=first,
      window=window,
      flags=flags,
      outputs=outputs,
    )
    report = {
      "capacity": {"admitted": reservations, "closed": final},
      "requests": port.requests,
      "delays": port.delays,
      "withheld": port.withheld,
      "faults": faults,
      "retirements": len(window.retirements),
      "residual_pending": residual,
      "unclosed": window.unclosed,
      "cycles": window.end_cycle,
    }
    if port.terminal is not None:
      report.update(port.terminal.services(group, port, window))
    if stream or port.terminal is not None or instances == 4:
      report["retirement_identity_sha256"] = _retirement_identity(window.retirements)
    if multi:
      released = group.admission.stats["program_references_released"]
      resident = group.program_table.view(prepared.images[program.slot], port.tile_id)
      if released != len(cases) or (resident is not None and resident.refs):
        fail("unbalanced PROGRAM references")
      report.update(
        task_events=port.task_events,
        private_l2=storage,
        program={"admitted": pins, "releases": released},
      )
    _write_json(directory / "services.json", report)
    return report
  finally:
    port.close()


def _pipeline_stimuli(injections: list[dict], kernel: dict):
  policy = kernel["setup_policy"]
  actions = policy["actions"]
  blocks = operand_moves(policy)
  first_a, late_a = blocks[0][0], blocks[-1][0]
  first_chain = next(i for i, row in enumerate(actions) if row["kind"] == "chain")
  late = actions[late_a]
  hold = next(i["edges"] for i in injections if i["kind"] == "delay_read")
  for i, item in enumerate(injections):
    name = f"{i}-{item['kind']}"
    if item["kind"] == "delay_read":
      yield name, item | {
        "action": late_a,
        "handle": kernel["ins"][late["binding"]]["handle"],
        "l2_offset": late["l2_offset"],
        "byte_length": late["byte_length"],
      }
    else:
      for target, action in (("read", first_a), ("consume", first_chain)):
        yield f"{name}-{target}", item | {"stimulus": f"hold_{target}", "hold": hold, "action": action}


def _stimuli(doc: dict, kernel: dict, mode: str):
  yield "base", {}
  policy = kernel["setup_policy"]
  if operand_stream(policy):
    yield from _pipeline_stimuli(doc["inject"], kernel)
    return
  for i, item in enumerate(doc.get("inject", [])):
    if item["mode"] != mode:
      continue
    name = f"{i}-{item['kind']}"
    kind = item["kind"]
    if kind == "missing_policy":
      yield name, item
      continue
    idx = next((i for i, b in enumerate(policy["bindings"]) if b["name"] == item.get("binding")), 0)
    view = (*kernel["ins"], *kernel["outs"])[idx]
    actions = [(n, a) for n, a in enumerate(policy["actions"]) if a.get("binding") == idx]
    action, move = actions[0]
    if kind.startswith("delay_"):
      yield name, item | {"handle": view["handle"]}
    elif kind == "out_of_range":
      for field, limit in (
        ("frame_offset", policy["frame_bytes"]),
        ("l2_offset", policy["bindings"][idx]["byte_length"]),
        ("length", move["byte_length"] + 2),
      ):
        yield f"{name}-{field}", item | {"stimulus": field, "operand": limit, "action": action}
    elif kind == "overlap":
      for direction in ("read", "write"):
        holds = [
          p["edges"] for p in doc["inject"] if p["mode"] == mode and p["kind"] == f"delay_{direction}"
        ]
        if not holds or max(holds) >= 1 << 32:
          raise CosimInputError("overlap requires finite read and write stress durations")
        yield (
          f"{name}-{direction}",
          item | {"stimulus": f"hold_{direction}", "hold": max(holds), "action": action},
        )
    else:
      yield name, item | {"stimulus": kind, "action": action, "operand": 0}


def _target_access(witness: dict, inject: dict) -> dict:
  """Choose a dynamic instruction, not an edge, from the unperturbed order."""
  if inject["stimulus"] == "hold_write":
    return witness["blocks"][-1]["postprocessing"][-1]["store"]
  keys = {m["move_key"] for m in witness["moves"] if m["name"] == inject["binding"]}
  for block in witness["blocks"]:
    for group in block.get("operands", ()):
      if group["move_key"] in keys and group["refetches"]:
        return group["reads"][-1]
  raise CosimInputError("overlap needs a sealed re-fetch of the requested input")


def _check_hold(witness: dict, holds: list[dict], inject: dict) -> None:
  access = _target_access(witness, inject)
  if len(holds) != inject["hold"] or any(
    h["op_seq"] != inject["operand"]
    or any(
      h[k] != access[k]
      for k in ("ctx_slot", "ctx_generation", "op_seq", "subop", "address", "length", "write")
    )
    for h in holds
  ):
    fail("missing or misattributed vector backpressure")
  edges = [h["edge"] for h in holds]
  if edges[-1] - edges[0] + 1 != len(edges):
    fail("interrupted vector hold")
  waits: list[int] = []
  for move in witness["moves"]:
    if move["inbound"] == access["write"]:
      continue
    if not move["frame_offset"] <= access["offset"] < move["frame_offset"] + move["length"]:
      continue
    waits.extend(set(move["order_wait_edges"]).intersection(edges))
  if not waits:
    fail("no conflicting helper waited during the old vector hold")
  witness["backpressure"] = {"held": edges, "order_wait": sorted(waits), "op_seq": access["op_seq"]}


def _grade_n1(rows, window, cases, kernel, actual, progress, inject):
  ((ctx, case),) = cases.items()
  rejected = bool(actual["faults"])
  facts = check_n1(
    rows,
    window["admissions"],
    work={ctx: 0 if rejected else case.pairs},
    outcome="fault" if rejected else "done",
  )
  if rejected:
    fault = facts["helpers"][-1]
    if (
      facts["actions"]
      or facts["vectors"]
      or fault["stage"] != "fault"
      or fault["action"] != inject["action"]
      or fault["op_seq"] != actual["faults"][0]["aux0"]
    ):
      fail("rejected descriptor affected the Frame or faulted at another site")
    return {"rejected": fault, "faults": actual["faults"]}
  witnesses = check_execution(
    facts,
    window["admissions"][0],
    kernel,
    blocks=case.blocks,
    inplace=case.inplace,
    outputs=case.outputs,
    external=actual["requests"],
    incarnations=progress["event_incarnations"],
  )
  if inject.get("kind") == "overlap":
    _check_hold(witnesses, facts["holds"], inject)
  elif facts["holds"]:
    fail("unsolicited testbench hold")
  return witnesses


def _check_pipeline_replay(base: dict, run: dict) -> None:
  for field in ("admissions", "retirements", "retirement_identity_sha256", "outputs", "flags"):
    if run[field] != base[field]:
      fail(f"pipeline perturbation changed {field}")
  pipeline = run["witnesses"]["pipeline"]
  baseline = base["witnesses"]["pipeline"]
  targets, original = pipeline["targets"], baseline["targets"]
  if any(targets[key] != original[key] for key in ("hold_read", "hold_consume")):
    fail("old operand operation changed under backpressure")
  if run["inject"]["kind"] == "delay_read" and targets["delay_read"] <= original["delay_read"]:
    fail("late input did not delay the final block's L1 completion")
  # A hold counter alone does not prove that the actual old reader or PE
  # was delayed. In particular, a MAC can be waiting on internal Zvt state.
  stimulus = run["inject"].get("stimulus")
  if stimulus == "hold_read":
    if pipeline["halves"][0]["last_response"] <= baseline["halves"][0]["last_response"]:
      fail("held A0 response did not delay half release")
  elif stimulus == "hold_consume":
    old, held = baseline["groups"][0], pipeline["groups"][0]
    if held["first_pe"][-1] <= old["first_pe"][-1] or held["release"] <= old["release"]:
      fail("held final C0 MAC did not delay PE acceptance and group release")


def _quad_hold(base: dict) -> dict:
  # The first drain E2 wins the one-shot stimulus. Derive the dynamic sequence
  # from the cold run, not the ELF address or a fixed physical allocation.
  drains = [
    (parent["e2"], ctx, chain["entry"]["action"], parent["op_seq"])
    for ctx, task in base["witnesses"]["tasks"].items()
    for chain in task["chains"]
    for parent in chain["parents"]
    if parent["step"] == "drain"
  ]
  edge, ctx, action, seq = min(drains)
  if sum(first == edge for first, *_ in drains) != 1:
    raise CosimInputError("quad drain hold is ambiguous: two first drains were accepted together")
  return {"kind": "hold_drain", "ctx": ctx, "action": action, "operand": seq, "hold": QUAD_DRAIN_HOLD}


def _compare_quad(base: dict, control: dict, name: str) -> None:
  def grants(result: dict) -> list[int]:
    tasks = result["witnesses"]["tasks"]
    return sorted(tasks, key=lambda c: tasks[c]["phase"]["accepted"])

  def flags(result: dict) -> dict:
    return {row["ctx_slot"]: row for row in result["flags"]}

  if (
    control["outputs"] != base["outputs"]
    or control["retirements"] != base["retirements"]
    or flags(control) != flags(base)
  ):
    fail("quad perturbation changed the workload, output or architectural flags")
  if name == "hold":
    inject = control["inject"]

    def delivered(result: dict) -> int:
      task = next(t for c, t in result["witnesses"]["tasks"].items() if int(c) == inject["ctx"])
      return next(
        p["delivered"]
        for chain in task["chains"]
        for p in chain["parents"]
        if p["step"] == "drain" and p["op_seq"] == inject["operand"]
      )

    # A stimulus that left timing alone proves nothing about backpressure.
    if delivered(control) <= delivered(base):
      fail("the held drain was not delayed relative to the baseline")
  elif name == "reversed":
    if grants(control) != grants(base)[::-1]:
      fail("reversing the dispatch did not reverse the actual phase grants")
    for c, task in base["witnesses"]["tasks"].items():
      other = control["witnesses"]["tasks"][c]
      if set(task["phase"]["mapping"]) == set(other["phase"]["mapping"]):
        fail("a fixed Context partition survived reversal of the phase grants")
  else:
    fail(f"quad perturbation without a dedicated comparison: {name}")


@dataclass(frozen=True)
class _Launch:
  program: CuProgram
  cases: dict[int, Any]
  kernel: dict
  inputs: dict[str, bytes]
  progress: dict

  def grading_inputs(self, identity: dict, case: dict) -> dict:
    image = self.program.image
    return {
      "case": case,
      "identity": identity,
      "inputs": self.inputs,
      "kernel": self.kernel,
      "progress": self.progress,
      "text": image.text,
      "base": image.view["image"]["link_layout"]["text_base"],
    }


class _Schedule:
  """Resolve launch and replay through the same target, Loader and oracle checks."""

  def __init__(self, doc: dict, scenario: Path, config: Path, library: Path | None, mask: int):
    self.w6 = None
    if "schema" in doc:
      self.root, self.oracle_path = resolve_plan(doc)
      self.modes = doc["modes"]
    else:
      self.w6 = doc
      doc, self.root, self.oracle_path = resolve_case(doc)
      self.modes = [self.w6["inject"]["mode"]]
    self.doc = doc
    canonical = REPO_ROOT / "hardware/coral_nexus/configs" / f"{doc['target']}.yaml"
    if mask != 1 or library is None or config.read_bytes() != canonical.read_bytes():
      raise CosimInputError("CU requires Tile 0, the matching canonical target and an explicit library")
    self.library, self.config = library, config
    self.target = yaml.safe_load(config.read_bytes())
    self.instances = self.target["capabilities"]["physical_instance_count"]
    try:
      self.meta = verify_exec_receipt(library, target=self.target)
    except CuExecError as exc:
      raise CosimInputError(str(exc)) from exc
    oracle_dir = REPO_ROOT / "hardware/coral_nexus/verification/oracle"
    if str(oracle_dir) not in sys.path:
      sys.path.insert(0, str(oracle_dir))
    self.oracle_source = file_sha256(oracle_dir / "cu_scenarios.py")
    self.scenario_sha256 = file_sha256(scenario)
    scheduled = sorted({c for mode in self.modes for c in MODE_PINS[mode]})
    if self.instances > 1:
      from cu_scenarios import load_task_case

      self.references = {
        c: load_task_case(self.oracle_path, doc["case"], c, quad=self.instances == 4) for c in scheduled
      }
    else:
      from cu_scenarios import load_case as load_n1

      self.references = dict.fromkeys(scheduled, load_n1(self.oracle_path, doc["case"]))

  def compile(self, mode: str, *, reverse: bool = False) -> _Launch:
    pins = MODE_PINS[mode][::-1] if reverse else MODE_PINS[mode]
    if self.instances > 1:
      # Deliberately share the linked image, including PCs, across all pins.
      # Neither PC nor program identity can substitute for the Task key.
      program = compile_cu(self.root, "A", self.config, self.target, 0, pins=pins)
    else:
      (ctx,) = pins
      program = compile_cu(self.root, ("A", "B")[ctx], self.config, self.target, 0, ctx)
    cases = {ctx: self.references[ctx] for ctx in pins}
    kernel = program.image.to_dict()["binding_manifest"]["kernels"][0]
    if program.release.scenario["name"] != self.doc["case"]:
      raise CosimInputError("case and release identities differ")
    check_bindings(self.doc, kernel)
    inputs = task_inputs(program, cases, kernel)
    progress = parse_strict((self.root / program.slot / "cu_progress.json").read_text())
    if report_digest(progress) != kernel["cu_progress"]["sha256"]:
      raise CosimInputError("progress report differs from the Loader-verified ELF audit")
    return _Launch(program, cases, kernel, inputs, progress)

  def variants(self, mode: str, results: dict):
    launch = self.compile(mode)
    if self.w6 is not None:
      yield self.w6["case"], stimulus(self.w6, launch.kernel), launch
      return
    for name, inject in _stimuli(self.doc, launch.kernel, mode):
      yield name, inject, launch
    if self.instances == 4 and mode == "dual":
      yield "hold", _quad_hold(results["dual/base"]), launch
      yield "reversed", {}, self.compile(mode, reverse=True)

  def identity(self, mode: str, launch: _Launch, inject: dict) -> dict:
    program = launch.program
    schedule: dict[str, Any] = {
      "schema": self.doc["schema"],
      "case": self.doc["case"],
      "scenario_sha256": self.scenario_sha256,
      "mode": mode,
      "slot": program.slot,
      "inject": inject,
      "oracle_source": self.oracle_source,
    }
    if self.instances > 1:
      schedule.update(
        schedule_sha256=program.program.source_hash,
        package_hash=program.image.package_hash,
        instances=self.instances,
        pins=list(launch.cases),
        bindings={
          name: {"base_iova": b.base_iova, "size_bytes": b.size_bytes, "permissions": b.permissions}
          for name, b in program.bindings.items()
        },
      )
    if self.w6 is not None:
      schedule.update(w6=self.w6["case"], expect=self.w6["expect"], plan_sha256=inject["plan_sha256"])
    return capture_inputs(
      self.library,
      self.config,
      self.root,
      program.setup.program_epoch,
      launch.inputs,
      schedule,
      self.oracle_path,
    )


def terminal_kwargs(scenario: Path, config: Path, library: Path) -> dict:
  """Recompute the W6 checker's inputs independently of the recorded manifest and report."""
  case = load_case(scenario)
  schedule = _Schedule(case, scenario, config, library, 1)
  (mode,) = schedule.modes
  launch = schedule.compile(mode)
  identity = schedule.identity(mode, launch, stimulus(case, launch.kernel))
  return launch.grading_inputs(identity, case)


def run_plan(doc: dict, scenario: Path, config: Path, library: Path | None, mask: int, out: Path) -> int:
  schedule = _Schedule(doc, scenario, config, library, mask)
  w6, doc = schedule.w6, schedule.doc
  instances = schedule.instances
  multi = instances > 1
  results: dict[str, dict] = {}
  try:
    for mode in schedule.modes:
      for name, inject, launch in schedule.variants(mode, results):
        program, cases, kernel = launch.program, launch.cases, launch.kernel
        pins = tuple(cases)
        stream = operand_stream(kernel["setup_policy"])
        key = f"{mode}/{name}"
        dest = out / key
        if inject.get("kind") == "overlap":
          witness = results[f"{mode}/base"]["witnesses"]
          inject["operand"] = (
            witness["pipeline"]["targets"][inject["stimulus"]]
            if stream
            else _target_access(witness, inject)["op_seq"]
          )
        if inject.get("kind") == "missing_policy":
          results[key] = _require_policy(program, schedule.library)
          _write_json(dest / "report.json", results[key])
          continue
        identity = schedule.identity(mode, launch, inject)
        args = (
          program, schedule.library, cases, identity, launch.inputs, doc["max_cycles"], inject, stream
        )
        baseline = _run(*args, dest / "normal", None)
        actual = _run(*args, dest / "passive", dest / "normal")
        if baseline != actual:
          fail("observation changed the service transcript")
        if w6 is not None:
          from hardware.coral_nexus.verification.checkers.cu_terminals_check import regrade_terminals

          witnesses = regrade_terminals(
            dest / "normal", dest / "passive", **launch.grading_inputs(identity, w6)
          )
          window = parse_strict((dest / "passive/window.json").read_text())
        else:
          rows, window = read_pair(dest / "normal", dest / "passive", instances=instances)
          if multi:
            from hardware.coral_nexus.verification.checkers.cu_multi_check import check_multi

            witnesses = check_multi(
              rows,
              window,
              instances=instances,
              programs=dict.fromkeys(pins, program),
              kernels=dict.fromkeys(pins, kernel),
              cases=cases,
              progress=dict.fromkeys(pins, launch.progress),
              external=actual["requests"],
              retirements=dest / "passive/retirements.jsonl",
              injection=inject | {"delays": actual["delays"], "withheld": actual["withheld"]}
              if stream
              else inject or None,
            )
          else:
            witnesses = _grade_n1(rows, window, cases, kernel, actual, launch.progress, inject)
          del rows
        results[key] = {
          "verdict": "PASS",
          "witnesses": witnesses,
          "retirements": actual["retirements"],
          "cycles": actual["cycles"],
          "withheld": actual["withheld"],
          "outputs": window["outputs"],
          "flags": window["flags"],
          "edges_sha256": file_sha256(dest / "passive/edges.jsonl"),
        }
        if stream or w6 is not None or instances == 4:
          results[key].update(
            inject=inject,
            admissions=window["admissions"],
            retirement_identity_sha256=actual["retirement_identity_sha256"],
          )
          if stream and inject and w6 is None:
            _check_pipeline_replay(results[f"{mode}/base"], results[key])
          if instances == 4 and w6 is None and name != "base":
            _compare_quad(results[f"{mode}/base"], results[key], name)
        if multi:
          results[key]["evidence_sha256"] = {
            str(Path(run) / name): file_sha256(dest / run / name)
            for run in ("normal", "passive")
            for name in ("manifest.json", "window.json", "services.json", "retirements.jsonl")
          }
        if w6 is not None or instances == 4:
          request = "passive/request.json"
          results[key]["evidence_sha256"][request] = file_sha256(dest / request)
        _write_json(dest / "report.json", results[key])
  except CaptureError as exc:
    if exc.verdict == "input_error":
      raise CosimInputError(str(exc)) from exc
    incomplete = exc.verdict == "INCOMPLETE"
    _write_json(
      out / ("incomplete.json" if incomplete else "report.json"),
      {"verdict": exc.verdict, "reason": str(exc)},
    )
    print(exc, file=sys.stderr)
    return EXIT_INCOMPLETE if incomplete else EXIT_FAIL
  _write_json(
    out / "manifest.json",
    {
      "scenario_sha256": schedule.scenario_sha256,
      "library_sha256": schedule.meta["library_sha256"],
      "config_sha256": file_sha256(config),
      "release_sha256": file_sha256(schedule.root / "release.yaml"),
      "oracle_sha256": file_sha256(schedule.oracle_path),
    },
  )
  _write_json(out / "report.json", {"verdict": "PASS", "runs": results})
  _write_json(
    out / "run_end.json",
    {
      "verdict": "PASS",
      "report_sha256": file_sha256(out / "report.json"),
      "manifest_sha256": file_sha256(out / "manifest.json"),
    },
  )
  return EXIT_PASS
