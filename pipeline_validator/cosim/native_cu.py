"""One physical Tile, one pinned Task at a time. A scenario selects a schedule, never an operator."""

from __future__ import annotations

import ctypes
import sys
from pathlib import Path
from typing import Any

import yaml

from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError, fail, read_pair
from hardware.coral_nexus.verification.checkers.cu_execution_check import check_execution
from hardware.coral_nexus.verification.checkers.cu_n1_check import check_n1

from ..memory.byte_store import ByteStore
from ..package import parse_strict
from ..package.cu_progress import report_digest
from . import abi
from .cu_capture import N1_LIMITS, admission_record, capture_inputs, file_sha256, save_window, start_passive
from .cu_exec_abi import CU_TARGET_CFG, CuExecSession, verify_exec_receipt
from .cu_execution import CuProgram, compile_cu
from .cu_plan import check_bindings, resolve_plan
from .native_vme import grade_output
from .native_vme_dual import check_retirements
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
    self.delays: list[dict] = []
    self._delay = injection.get("edges", 0)
    self._direction = injection.get("kind") == "delay_write"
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
      incomplete_out_dir=out,
      g2t_not_before=self._not_before,
    )
    self.attach_observer(self._observe)

  def _observe(self, tick: TickObservation) -> None:
    self._cycle = tick.cycle
    self.withheld += sum(ch == "MEMORY" for ch, _ in tick.withheld)

  def pop_inbound(self):
    msg = super().pop_inbound()
    if msg is not None and msg.message_type == "MEM_REQ":
      self.requests.append({**msg.fields, "payload_hex": msg.payload.hex()})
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
        first = self._cycle + 1
        self.delays.append({"segment": txn, "first": first, "release": first + self._delay})
        return first + self._delay
    return 0

  delay_binding: int | None = None


def _require_policy(program: CuProgram, library: Path) -> dict:
  handle = abi.load(library)
  try:
    session = CuExecSession(handle)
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
  fn = getattr(port.abi._lib, "bp_cu_exercise_v1", None)
  if fn is None:
    raise CaptureError("INCOMPLETE", "no N1 verification stimulus provider")
  fn.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32]
  fn.restype = ctypes.c_int
  if fn(port.abi._sim, kind.encode(), action, operand, hold) != abi.CN_OK:
    raise CosimInputError("rejected CU stimulus")


def _run(
  program: CuProgram,
  library: Path,
  oracle: Any,
  identity: dict,
  ctx: int,
  budget: int,
  inject: dict,
  directory: Path,
  normal: Path | None,
) -> dict:
  directory.mkdir(parents=True)
  kind = inject.get("kind")
  reject = kind in {"out_of_range", "stale_generation", "write_readonly"}
  port = _Port(program, library, directory, inject)
  store = ByteStore()
  try:
    first = int(port.abi.status().posedge_count) + 1
    if normal is not None:
      start_passive(port.abi, directory, normal, identity, N1_LIMITS)
    if reject or kind == "overlap":
      _exercise(port, inject["stimulus"], inject["action"], inject["operand"], inject.get("hold", 0))
    group, _, cycle = program.launch(port, store, oracle.inputs, budget)
    admissions: dict[tuple[int, int], dict] = {}
    reservations: list[dict] = []

    def observe(_cycle, machine):
      for ticket in machine.admission.tickets.values():
        key = (ticket.ctx_slot, ticket.ctx_generation)
        if ticket.accepted and key not in admissions and ticket.arena_alloc_gen is not None:
          record = admission_record(ticket)
          admissions[key] = record
          live = machine.admission.cu_budget_snapshot(ticket.tile_id)
          if live is None or len(live["holders"]) != 1:
            fail("accepted Task without an exclusive W1 capacity record")
          holder = live["holders"][0]
          kernel = program.image.view["binding_manifest"]["kernels"][0]
          if (
            holder["owner"] != record["owner"]
            or holder["package_hash"] != program.image.package_hash
            or holder["program_epoch"] != identity["program_epoch"]
            or holder["pairs"] != kernel["setup_policy"]["task_pairs"]
            or live["used_pairs"] != holder["pairs"]
            or live["used_terminals"] != holder["terminal_records"]
          ):
            fail("W1 capacity charge differs from admitted owner or sealed policy")
          reservations.append(live)
          if port._index is not None:
            port.delay_binding = record["bindings"][port._index]["binding_id"]

    window = drive_group(group, {0: port}, cycle, budget, after_step=observe)
    if window.incomplete is not None:
      _write_json(directory / "incomplete.json", window.incomplete)
      raise CaptureError("INCOMPLETE", str(window.incomplete["verdict"]))
    faults = _fault_records(group)
    residual = _residual_pending(group, {0: port})
    if port.observer_errors or residual or len(admissions) != 1:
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
    (owner,) = admissions
    if owner[0] != ctx:
      fail("Task retired on a different Context")
    image = program.image
    base = image.view["image"]["link_layout"]["text_base"]
    flags = []
    outputs = {}
    result = port.read_vme_result()
    for name, expected in oracle.inputs.items():
      b = program.release.bindings[name]
      if store.read_hbm(b.base_iova, b.size_bytes) != expected:
        fail("input canary changed")
    if reject:
      if (
        not group.sequencer.faulted
        or len(faults) != 1
        or faults[0]["code"] != "INVALID_DESCRIPTOR"
        or port.requests
        or result is not None
      ):
        fail(f"expected pre-accept descriptor rejection, got {faults}, requests={len(port.requests)}")
      for name in oracle.outputs:
        binding = program.release.bindings[name]
        if any(store._read_relaxed("hbm", binding.base_iova, binding.size_bytes)[1]):
          fail("rejected transfer wrote output bytes")
    else:
      if faults or group.sequencer.faulted:
        fail(f"unexpected DUT fault: {faults}")
      stats, errors = check_retirements(window.retirements, admissions, image.text, base)
      if errors or ctx not in stats:
        fail(f"missing or invalid sealed retirement: {errors}")
      if result is None or result.task_key is None or not result.flags_valid or not result.vme_valid:
        raise CaptureError("INCOMPLETE", "missing terminal snapshot")
      if (
        (result.ctx_slot, result.ctx_generation) != owner
        or result.task_key.to_wire_fields() != admissions[owner]["owner"]["task_key"]
        or result.package_hash.hex() != image.package_hash
        or result.program_epoch != identity["program_epoch"]
        or result.slot_address != base
        or port.read_vme_result() is not None
      ):
        fail("terminal ownership or multiplicity mismatch")
      actual_flags = (result.vme_flags, result.rvv_flags)
      flags.append(
        {
          "ctx_slot": result.ctx_slot,
          "ctx_generation": result.ctx_generation,
          "vme": result.vme_flags,
          "rvv": result.rvv_flags,
        }
      )
      for name, expected in oracle.outputs.items():
        b = program.release.bindings[name]
        outputs[name] = store.read_hbm(b.base_iova, b.size_bytes)
        errors = grade_output(expected, outputs[name], (oracle.vme_flags, oracle.rvv_flags), actual_flags)
        if errors:
          fail(f"{name}: {errors[:3]}")
    if inject.get("edges") and (not port.delays or not port.withheld):
      fail("scheduled memory backpressure did not reach the link")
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
    _write_json(directory / "services.json", report)
    return report
  finally:
    port.close()


def _stimuli(doc: dict, kernel: dict, mode: str):
  yield "base", {}
  policy = kernel["setup_policy"]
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


def run_plan(doc: dict, scenario: Path, config: Path, library: Path | None, mask: int, out: Path) -> int:
  root, oracle_path = resolve_plan(doc)
  if mask != 1 or library is None or config.read_bytes() != CU_TARGET_CFG.read_bytes():
    raise CosimInputError("CU requires exactly Tile 0, the canonical N1 target and an explicit library")
  if "dual" in doc["modes"]:
    raise CosimInputError("the N1 CU schedule requires a single pinned Task per launch")
  meta = verify_exec_receipt(library)
  if meta.get("target") != doc["target"] or "mutation" in meta:
    raise CosimInputError("wrong CU build")
  oracle_dir = REPO_ROOT / "hardware/coral_nexus/verification/oracle"
  if str(oracle_dir) not in sys.path:
    sys.path.insert(0, str(oracle_dir))
  from cu_scenarios import load_case

  case = load_case(oracle_path, doc["case"])
  target = yaml.safe_load(config.read_bytes())
  results: dict[str, dict] = {}
  try:
    for mode in doc["modes"]:
      ctx = int(mode.removeprefix("ctx"))
      # Exercise both independent link placements when both pins are requested.
      program = compile_cu(root, ("A", "B")[ctx], config, target, 0, ctx)
      kernel = program.image.to_dict()["binding_manifest"]["kernels"][0]
      if program.release.scenario["name"] != doc["case"]:
        raise CosimInputError("case and release identities differ")
      check_bindings(doc, kernel)
      progress = parse_strict((root / program.slot / "cu_progress.json").read_text())
      if report_digest(progress) != kernel["cu_progress"]["sha256"]:
        raise CosimInputError("progress report differs from the Loader-verified ELF audit")
      for name, inject in _stimuli(doc, kernel, mode):
        key = f"{mode}/{name}"
        dest = out / key
        if inject.get("kind") == "overlap":
          inject["operand"] = _target_access(results[f"{mode}/base"]["witnesses"], inject)["op_seq"]
        if inject.get("kind") == "missing_policy":
          results[key] = _require_policy(program, library)
          _write_json(dest / "report.json", results[key])
          continue
        identity = capture_inputs(
          library,
          config,
          root,
          program.projections[0].identity.program_epoch,
          case.inputs,
          {
            "schema": doc["schema"],
            "case": doc["case"],
            "scenario_sha256": file_sha256(scenario),
            "mode": mode,
            "slot": program.slot,
            "inject": inject,
            "oracle_source": file_sha256(oracle_dir / "cu_scenarios.py"),
          },
          oracle_path,
        )
        args = (program, library, case, identity, ctx, doc["max_cycles"], inject)
        baseline = _run(*args, dest / "normal", None)
        actual = _run(*args, dest / "passive", dest / "normal")
        if baseline != actual:
          fail("observation changed the service transcript")
        rows, window = read_pair(dest / "normal", dest / "passive")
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
          witnesses = {"rejected": fault, "faults": actual["faults"]}
        else:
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
      "scenario_sha256": file_sha256(scenario),
      "library_sha256": meta["library_sha256"],
      "config_sha256": file_sha256(config),
      "release_sha256": file_sha256(root / "release.yaml"),
      "oracle_sha256": file_sha256(oracle_path),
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
