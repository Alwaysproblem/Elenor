"""T041 fixed-capacity scheduling controls, reconstructed from the two physical runs.

The R3 lease survives an alternate-bank open. AM serialization means WAIT before
next seed, not removing a physical bank. The separate B control measures Frame
prefetch over an N1 calculation, never an R3 operand-RAM or AM event.
"""

from __future__ import annotations

import struct
from collections.abc import Iterator, Mapping
from dataclasses import replace
from fractions import Fraction
from itertools import groupby, islice, pairwise
from pathlib import Path
from typing import Any

from hardware.coral_nexus.verification.checkers.cu_ablation_activity import _crossings, analyze_activity
from hardware.coral_nexus.verification.checkers.cu_ablation_b import grade_b
from hardware.coral_nexus.verification.checkers.cu_ablation_operands import check_operands
from hardware.coral_nexus.verification.checkers.cu_closure import check_success
from hardware.coral_nexus.verification.checkers.cu_edges_check import (
  CaptureError,
  Counts,
  events,
  fail,
  iter_pair_rows,
  owner_key,
  uint,
)
from hardware.coral_nexus.verification.checkers.cu_execution_check import _bind, _missing, _pair_requests
from hardware.coral_nexus.verification.checkers.cu_multi_check import (
  _chain_report,
  _drain_digest,
  _input_rows,
  _physical,
  _vectors,
  _window,
)
from hardware.coral_nexus.verification.checkers.cu_multi_program import _Replay, bind_phase
from hardware.coral_nexus.verification.checkers.cu_n1_check import _check_services
from hardware.coral_nexus.verification.checkers.cu_pipeline_check import (
  _LINE,
  _SIDE,
  _numeric,
  _post_responses,
)
from hardware.coral_nexus.verification.checkers.cu_regrade import same_json
from hardware.coral_nexus.verification.checkers.cu_workload_boundary_check import _end, _messages, _payload
from hardware.coral_nexus.verification.checkers.cu_workload_plan import WorkloadRow, _primed, workload_rows
from hardware.coral_nexus.verification.checkers.cu_workload_run import PreparedRow
from hardware.coral_nexus.verification.checkers.cu_workload_schedule import WaveSpec
from hardware.coral_nexus.verification.checkers.cu_workloads_check import (
  H,
  WorkloadCase,
  _ensure_oracle_path,
  _load_json_strict,
  enforce_facts_only,
  grade_envelope,
  grade_workload,
)
from hardware.coral_nexus.verification.checkers.rvv_at06_check import iter_retirements_raw
from pipeline_validator.cosim.cu_execution import CuProgram
from pipeline_validator.cosim.cu_tasks import check_reservation
from pipeline_validator.cosim.native_vme_dual import collect_dispatches
from pipeline_validator.execution_ir import launch_descriptors
from pipeline_validator.package.cu_progress import _form

ORACLE_PATH = H / "verification/scenarios/cu_multi_oracle.yaml"
CELL_PACKAGES = {
  "serial": "cu_ablation_serial",
  "operand_double_only": "cu_ablation_op_double",
  "am_double_only": "cu_ablation_am_double",
  "both_double": "cu_pipeline3",
}
B_PACKAGES = {"B_serial": "cu_dense_serial_n1", "B_buffered": "cu_dense_buffered_n1"}
ABLATION_CELLS = tuple(CELL_PACKAGES)


def _case() -> Any:
  _ensure_oracle_path()
  from cu_scenarios import load_task_case

  case = load_task_case(ORACLE_PATH, "cu_pipeline3", 0, quad=False)
  if case.chain_last_tn != (16, 12, 8) or case.pairs != 24192 or _input_rows(case) != (32, 32, 32):
    fail("expected three independent TK2 chains with the registered final masks")
  return case


def ablation_rows(temperature: str) -> tuple[WorkloadRow, ...]:
  """Four masked K32 schedules; B separately uses the full registered long-K data and dispatches."""
  dense = next(r for r in workload_rows("dense_steady", temperature) if r.name == "B_serial")
  case = _case()
  y = case.outputs["Y"]
  ref = WorkloadCase(
    "cu_pipeline3.ctx0",
    case.inputs,
    case.outputs,
    case.vme_flags,
    case.rvv_flags,
    case.pairs,
    case.blocks,
    per_block_y=tuple(y[i : i + 512] for i in range(0, len(y), 512)),
    per_block_vme_flags=case.chain_vme_flags,
    per_block_rvv_flags=case.chain_rvv_flags,
  )
  wave = WaveSpec("masked", 0, "A", ref)
  return (
    *(
      _primed(WorkloadRow("ablation", name, "C", temperature, (program,), (wave,)))
      for name, program in CELL_PACKAGES.items()
    ),
    *(replace(dense, name=name, programs=(program,)) for name, program in B_PACKAGES.items()),
  )


def _swap(serial: bytes, buffered: bytes) -> tuple[int, int]:
  """Only transpose the B1 submit and a live, independent pointer materialization."""
  if len(serial) != len(buffered) or len(serial) % 4:
    fail("B text length differs")
  changes = [
    (off, a[0], b[0])
    for off, (a, b) in enumerate(
      zip(struct.iter_unpack("<I", serial), struct.iter_unpack("<I", buffered), strict=True)
    )
    if a != b
  ]
  if len(changes) != 2:
    fail("B requires exactly two changed words")
  (early, offset, submit), (late, other, pointer) = changes
  if (
    (offset, submit) != (pointer, other)
    or _form(offset) != "lui"
    or (offset >> 12) != 4
    or _form(submit) != "nexus.cu.action.submit"
    or (submit >> 15) & 31 != 4
  ):
    fail("B schedules differ beyond moving the second-half submit")
  return 4 * early, 4 * late


def _resources(item: PreparedRow) -> dict:
  hw = item.hw
  keys = ("library_sha256", "build_sha256", "work_tree_digest", "target_sha256", "numeric_profile_sha256")
  return {
    **{k: item.identity[k] for k in keys},
    "capabilities": item.target["capabilities"],
    "frame_bytes": item.images["A"].view["binding_manifest"]["kernels"][0]["setup_policy"]["frame_bytes"],
    "model": {
      name: str(getattr(hw, name))
      for name in (
        "clock_mhz",
        "hbm_bandwidth_gbs",
        "group_dma_bandwidth_gbs",
        "num_dma_channels",
        "group_sram_banks",
        "l2_bank_bandwidth_gbs",
        "tile_l1_bandwidth_gbs",
        "mfe_bandwidth_gbs",
        "mfe_load_channels",
        "mfe_store_channels",
      )
    },
  }


def check_programs(ready: Mapping[str, PreparedRow]) -> None:
  """Do not start either axis with unequal inputs, capacity, mode or traffic layout."""
  if ready.keys() != CELL_PACKAGES.keys() | B_PACKAGES.keys():
    raise CaptureError("input_error", "incomplete ablation program roster")
  for programs, n in ((CELL_PACKAGES, 3), (B_PACKAGES, 1)):
    first = ready[next(iter(programs))]
    for key, name in programs.items():
      item = ready[key]
      kernel = item.images["A"].view["binding_manifest"]["kernels"][0]
      base = first.images["A"].view["binding_manifest"]["kernels"][0]
      if (
        item.row.name != key
        or item.row.programs != (name,)
        or item.row.waves != first.row.waves
        or item.target["capabilities"]["physical_instance_count"] != n
        or item.target["capabilities"]["rvv_service_variant"] != "original"
        or item.identity["inputs_sha256"] != first.identity["inputs_sha256"]
        or not same_json(_resources(item), _resources(first))
        or any(kernel[k] != base[k] for k in ("frame_envelope", "ins", "outs"))
        or kernel["setup_policy"]["task_pairs"] != 1
      ):
        raise CaptureError("input_error", f"{key}: different controls, quota, Frame or ports")
  serial, buffered = (ready[name] for name in B_PACKAGES)
  for slot in ("A", "B"):
    a, b = serial.release.packages[slot], buffered.release.packages[slot]
    if (
      a.view["binding_manifest"]["kernels"][0]["setup_policy"]
      != b.view["binding_manifest"]["kernels"][0]["setup_policy"]
    ):
      fail("B MOVE, binding, event or compute policy differs")
    _swap(a.text, b.text)


def _charges(journal: dict) -> dict[int, int]:
  # PLAN can be refused without a charge. A COMMIT already owns a W1
  # reservation even if STALE/WAIT unwinds it instead of reaching FINAL.
  charges: dict[int, int] = {}
  for msg in events(journal, "messages"):
    if msg["type"] == "TASK_COMMIT":
      txn = uint(msg["fields"], "txn_id")
      if txn in charges:
        fail("COMMIT charged the same transaction twice")
      charges[txn] = len(charges) + 1
  return charges


def _reservation(item: PreparedRow, passive: Path, journal: dict) -> dict:
  """Check the detached W1 snapshots against accepted FINALs, not PLAN retries."""
  snapshots = events(_load_json_strict(passive / "services.json"), "reservations")
  tickets = [t for t in journal["tickets"] if "accepted_edge" in t]
  admissions = events(_load_json_strict(passive / "manifest.json"), "admissions")
  if (
    len(snapshots) != len(item.row.waves)
    or len(tickets) != len(snapshots)
    or len(admissions) != len(snapshots)
  ):
    _missing("incomplete ablation capacity evidence")
  setup = next(
    p.identity
    for p in item.provider_args["exec_projections"]
    if p.identity.package_hash.hex() == item.images["A"].package_hash
  )
  charges = _charges(journal)
  for snapshot, ticket, adm in zip(snapshots, tickets, admissions, strict=True):
    txn = uint(ticket, "txn_id")
    charged = charges.get(txn)
    if (
      ticket["task_key"] != adm["owner"]["task_key"]
      or uint(snapshot, "tile_id")
      or len(events(snapshot, "holders")) != 1
      or uint(snapshot, "used_pairs") != 1
      or charged is None
      or uint(snapshot, "reserves") != charged
      or uint(snapshot, "releases") != charged - 1
      or snapshot["holders"][0]["state"] != "accepted"
      or events(snapshot, "waiters")
    ):
      fail("unmatched W1 reservation or nonexclusive measurement")
    check_reservation(snapshot, adm["owner"], setup, item.target, 1, txn)
  holder = snapshots[0]["holders"][0]
  return {k: holder[k] for k in ("pairs", "am_payload_bytes", "terminal_records")}


def _link_moves(
  moves: list[dict], adm: dict, outputs: dict, bus: dict[str, list[dict]], ack: int
) -> list[int]:
  """Join the observed transport to MEM_REQ/RSP/TERMINAL_ACK on both sides of the adapter."""
  owner = adm["owner"]
  requests = [
    r for r in bus["MEM_REQ"] if all(r["fields"][k] == owner[k] for k in ("ctx_slot", "ctx_generation"))
  ]
  external = [
    r["fields"] | {"payload_hex": _payload(r, r["fields"]["length"]).hex() if r["fields"]["mem_op"] else ""}
    for r in requests
  ]
  _pair_requests(moves, adm, outputs, external)
  replies = {m["fields"]["txn_id"]: m for m in bus["MEM_RSP"]}
  terminals = {m["fields"]["txn_id"]: m for m in bus["TERMINAL_ACK"]}
  by_id = {m["fields"]["txn_id"]: m for m in requests}
  writes = [0, 0, 0]
  for move in moves:
    for leg in move["legs"]:
      tag = leg["segment"]
      req, rsp, term = by_id[tag], replies[tag], terminals[tag]
      if not (
        leg["remote_req"]
        <= req["edge"]
        <= _end(req)
        < rsp["edge"]
        <= _end(rsp)
        <= leg["remote_rsp"]
        < leg["remote_ack"]
        <= term["edge"]
        <= move["terminal"]
      ):
        fail("boundary message outside its physical segment")
      if not move["inbound"]:
        i = leg["l2_offset"] // 512
        if not 0 <= i < 3 or leg["l2_offset"] + leg["length"] > 512 * (i + 1):
          fail("Y transaction straddles independent output blocks")
        writes[i] = max(writes[i], rsp["edge"])
  if not 0 < writes[0] < writes[1] < writes[2] == ack:
    fail("physical Y transfer differs from final L2 visibility")
  return writes


def _generation(
  item: PreparedRow,
  case: Any,
  adm: dict,
  bounds: dict,
  rows: list[dict],
  first: int,
  last: int,
  bus: dict[str, list[dict]],
  retired: Iterator[tuple[int, dict]],
  previous: dict[int, dict] | None,
  incarnations: dict[str, int],
  keys: set[int],
) -> tuple[dict, dict[int, dict]]:
  cell = item.row.name
  owner = adm["owner"]
  start, ack = bounds["admission_edge"], bounds["final_l2_ack_edge"]
  single = cell in ("serial", "am_double_only")
  groups = (0, 0, 0) if single else (0, 1, 0)
  kernel = item.images["A"].to_dict()["binding_manifest"]["kernels"][0]
  proof = item.progress["A"]
  common = _window(rows, first, last, 3)
  facts = _check_services(common, [adm], work={0: case.pairs}, outcome="done", multi=True)
  moves, _ = _bind(
    facts,
    adm,
    kernel,
    proof["event_incarnations"],
    3,
    1,
    grouped=True,
    stream=True,
    single_half=single,
    prior_incarnations=incarnations,
  )
  for act in facts["actions"]:
    if act["move_key"] in keys or act["accepted"] < start:
      fail("cross-generation action or traffic before admission")
    keys.add(act["move_key"])
    incarnations[str(act["logical_slot"])] = act["incarnation"]
  visible = _link_moves(moves, adm, case.outputs, bus, ack)
  role = collect_dispatches(item.entry)[owner["task_key"]["dispatch_ordinal"]][2]
  program = CuProgram(
    item.target,
    item.release,
    "A",
    item.provider_args["exec_projections"],
    item.hw,
    item.program,
    item.entry,
    tuple(launch_descriptors(role)),
    item.bindings,
  )
  phase = bind_phase(adm, facts["actions"], kernel, program, proof, 3, 1, stream=True)
  replay = _Replay(phase, program, kernel, proof, asymmetric=False)
  retired_flags = {}
  for edge, record in retired:
    if not start <= edge <= last:
      fail("retirement outside its own admitted generation")
    if record["flags_valid"] and record["fflags"]:
      retired_flags[record["op_seq"]] = record["fflags"]
    replay.accept(record, edge)
  replay.finish()
  counts = Counts()
  _physical(rows, common, {0: phase}, 3, counts)
  closed = check_success(common, {0: phase}, [adm], facts["actions"], {0: proof}, previous=previous)[0]
  if closed["start"] <= start or closed["stop"] <= ack:
    fail("missing admission-to-ACK or store-to-STOP closure")
  chains = [
    _chain_report(phase.chains[i], case.chain_pairs[i], case.chain_vme_flags[i], case.chain_last_tn[i])
    for i in range(3)
  ]
  drain = _drain_digest(phase.chains, retired_flags)
  if drain != case.drain_sha256:
    fail("pre-ReLU C differs from independent C047")
  stores = _vectors(
    facts["vectors"],
    moves,
    phase,
    kernel,
    facts["frame_bases"][0],
    proof,
    _LINE.size,
    _input_rows(case),
    None,
  )
  stripes = _post_responses(
    common, phase, case, {**stores, "moves": moves, "signals": facts["phases"]}, facts
  )
  numeric = []
  for block in range(3):
    chain = phase.chains[block]
    macs = [m for m in chain.parents if m.matrix.step == "mac"]
    data = tuple(case.inputs[name][block * _SIDE : (block + 1) * _SIDE] for name in ("A", "B"))
    numeric.append(
      _numeric(case, chain, macs, data, case.outputs["Y"][512 * block : 512 * (block + 1)], stripes)
    )
  operands = check_operands(
    rows=rows,
    common=common,
    phase=phase,
    case=case,
    moves=moves,
    facts=facts,
    kernel=kernel,
    groups=groups,
    single_half=single,
  )
  activity = analyze_activity(
    cell, rows, phase, owner, admission=start, ack=ack, row_offset=3 * (first - 1)
  )
  activity["intervals"]["visible_y"] = [b - a for a, b in pairwise(visible)]
  if activity["m_valid_lanes"] != case.pairs or activity["partition"]["total_edges"] != bounds["edges"]:
    fail("wrong measured work or Task partition")
  if cell == "serial" and any(
    h["accepted"] <= activity["block_edge_spans"][str(h["block"] - 1)]["D"][1]
    for h in operands["halves"]
    if h["block"]
  ):
    fail("serial input MOVE before prior drain")
  mac_edges = set().union(*(ch.macs.keys() for ch in phase.chains.values()))
  return {
    "owner": owner,
    "frame_generation": adm["frame_generation"],
    "run": rows[0]["run"],
    "phase_generation": phase.grant.phase_generation,
    "first_edge": first,
    "last_edge": last,
    "retirements": replay.seq,
    "closure": closed,
    "block_ack_edges": visible,
    "banks": [c["am_bank"] for c in chains],
    "operand_groups": list(groups),
    "l1_half_mode": "single_half" if single else "dual_half",
    "chains": chains,
    "operands": operands,
    "numeric": numeric,
    "drain_sha256": drain,
    "vme_flags": case.vme_flags,
    "rvv_flags": case.rvv_flags,
    "instance_activity_histogram": {"0": bounds["edges"] - len(mac_edges), "1": len(mac_edges)},
    "multi_instance_mac_edges": 0,
    **activity,
  }, {s["ctx_slot"]: s for s in common[-1]["closure"] if s["stage"] == "state" and s["ctx_slot"] == 0}


def _n3(item: PreparedRow, passive: Path, report: dict, window: dict, journal: dict) -> dict:
  """Split only at authenticated W1 admission. Never renumber an edge, W6 incarnation or raw line."""
  case = _case()
  bus = _messages(journal)
  rows = iter_pair_rows(passive, window, instances=3)
  first = uint(window, "first_edge")
  last = uint(window["status"]["0"], "posedge_count")
  records = iter_retirements_raw(passive / "retirements.jsonl", first_edge=first, last_edge=last)
  by_owner = groupby(records, key=lambda pair: (pair[1]["ctx_slot"], pair[1]["ctx_generation"]))
  windows = events(report, "wave_windows")
  admissions = events(window, "admissions")
  if len(windows) != 1 + int(item.row.temperature == "warm") or len(admissions) != len(windows):
    _missing("incomplete priming or measured generation")
  incarnations: dict[str, int] = {}
  keys: set[int] = set()
  previous = None
  result = []
  for i, (adm, w) in enumerate(zip(admissions, windows, strict=True)):
    key = owner_key(adm["owner"])
    identity, retired = next(by_owner, (None, None))
    stop = windows[i + 1]["admission_edge"] - 1 if i + 1 < len(windows) else last
    if (
      key[1] != 0
      or key[5] != i
      or identity != key[1:3]
      or retired is None
      or identity != (w["ctx_slot"], w["ctx_generation"])
      or w["warmup"] != (i + 1 < len(windows))
      or not first <= w["admission_edge"] < w["final_l2_ack_edge"] < stop
    ):
      fail("misordered ablation generation, admission, warmup or retirement")
    sample, previous = _generation(
      item,
      case,
      adm,
      w,
      list(islice(rows, 3 * (stop - first + 1))),
      first,
      stop,
      bus,
      retired,
      previous,
      incarnations,
      keys,
    )
    result.append(sample)
    first = stop + 1
  if next(rows, None) is not None or next(by_owner, None) is not None:
    fail("extra ablation physical or retired work")
  return {**result[-1], "priming": result[:-1]}


def grade_ablation_cell(prepared: PreparedRow, dest: Path) -> dict:
  """Reconstruct one cell including the original ELF, every physical edge and both outputs."""
  name = prepared.row.name
  if name not in (CELL_PACKAGES | B_PACKAGES) or prepared.row.programs != (
    (CELL_PACKAGES | B_PACKAGES)[name],
  ):
    raise CaptureError("input_error", "unknown ablation control or program")
  passive = dest / "passive"
  journal = _load_json_strict(passive / "boundary.json")
  if name in B_PACKAGES:
    report = grade_workload(prepared, dest)
    report["prefetch"] = grade_b(prepared, dest, report)
  else:
    report, window = grade_envelope(prepared, dest)
    report.update(_n3(prepared, passive, report, window, journal))
  return {
    **report,
    "schema": "cn_cu_ablation_cell/v2",
    "verdict": "PASS",
    "resources": _resources(prepared),
    "reservation": _reservation(prepared, passive, journal),
    "inputs_sha256": prepared.identity["inputs_sha256"],
    "effective_macs_per_task_edge": [report["useful_macs"], report["task_window_edges"]],
  }


def _partition(cell: str, row: dict) -> dict:
  """Reconcile the closed task and both block boundaries, retaining regression signs."""
  first, ack = uint(row, "admission_edge"), uint(row, "final_l2_ack_edge")
  load = row["block_edge_spans"]["0"]["L"][0]
  drain = row["block_edge_spans"]["2"]["D"][1]
  total = uint(row, "task_window_edges")
  if not first <= load < drain <= ack or total != ack - first + 1:
    fail(f"{cell}: mismatched Task and VME windows")
  spans = {"prefix_edges": load - first, "stage_edges": drain - load + 1, "suffix_edges": ack - drain}
  if not same_json(
    row["partition"],
    {
      **spans,
      "admission_edge": first,
      "first_l_edge": load,
      "last_d_edge": drain,
      "ack_edge": ack,
      "total_edges": total,
    },
  ):
    fail(f"{cell}: double-counted or displaced partition boundary")
  return spans


def _verify_crossings(cell: str, row: dict) -> None:
  """Require the raw row references as well as the counts, even in a summary comparison."""
  kinds = {
    "L_M": ("L1_M0", "L2_M1"),
    "M_D": ("M1_D0", "M2_D1"),
    "L_D": ("L1_D0", "L2_D1", "L2_D0"),
    "L_M_D": ("L2_M1_D0",),
  }
  witnesses = row["witnesses"]
  hits: dict[str, dict] = {}
  places: dict[str, set[tuple[int, int]]] = {}
  for kind, names in kinds.items():
    hits[kind] = {}
    for name in names:
      points = places[name] = set()
      if name not in witnesses:
        continue
      refs = events(witnesses, name)
      for rec in refs:
        edge, index = uint(rec, "edge"), uint(rec, "row_index")
        if (
          uint(rec, "line") != index + 2
          or index // 3 != edge - 1
          or not row["admission_edge"] <= edge <= row["final_l2_ack_edge"]
        ):
          fail("wrong ablation witness edge or line")
        points.add((edge, index))
      if not points or len(points) != len(refs) or len({e for e, _ in points}) != len(points):
        fail("missing or repeated ablation witness")
      hits[kind][name] = refs
  if (
    witnesses.keys() - places.keys()
    or places["L2_M1_D0"] != places["L2_M1"] & places["M1_D0"]
    or not places["L2_M1_D0"] <= places["L2_D0"]
    or not same_json(_crossings(cell, hits), row["cross_block_counts"])
  ):
    fail(f"{cell}: inconsistent pair or triple witnesses")


def _delta(row: dict, base: dict) -> dict:
  a, b = row["task_window_edges"], base["task_window_edges"]
  gain = Fraction(b, a) - 1
  return {
    "task_edges": a,
    "delta_task_edges": a - b,
    "regression": a > b,
    "throughput_gain": [gain.numerator, gain.denominator],
    "delta_enqueue_through_ack": row["enqueue_through_ack"] - base["enqueue_through_ack"],
  }


def grade_ablation_suite(plan: tuple[WorkloadRow, ...], reports: Mapping[str, dict]) -> dict:
  """Only combine freshly reconstructed reports of the same temperature, programs and campaign."""
  enforce_facts_only()
  roster = CELL_PACKAGES | B_PACKAGES
  if set(reports) != set(roster) or tuple(r.name for r in plan) != tuple(roster):
    _missing("incomplete ablation suite")
  temperature = plan[0].temperature
  serial = reports["serial"]
  seen: set[str] = set()
  for control in plan:
    key = control.name
    row = reports[key]
    base = serial if key in CELL_PACKAGES else reports["B_serial"]
    if (
      row.get("schema") != "cn_cu_ablation_cell/v2"
      or row.get("verdict") != "PASS"
      or row.get("row") != key
      or row.get("temperature") != temperature
      or control.temperature != temperature
      or row.get("target") != control.target
      or row.get("variant") != control.variant
      or row.get("threshold_evaluated") is not False
      or row.get("e3") != "NOT_EVALUATED"
      or row.get("perf_verdict") != "facts_only"
      or row.get("batch") != serial.get("batch")
      or control.programs != (roster[key],)
    ):
      fail("unverified cell, wrong batch, residency, row or invented performance verdict")
    for mode in ("normal", "passive"):
      nonce = row["runs"][mode]
      if not nonce or nonce in seen:
        fail("borrowed ablation run")
      seen.add(nonce)
    if not all(
      same_json(row[field], base[field])
      for field in (
        "resources",
        "reservation",
        "inputs_sha256",
        "total_tasks",
        "l2_read_bytes",
        "l2_write_bytes",
        "useful_macs",
        "useful_output_elements",
        "final_y_sha256",
        "outputs_sha256",
        "architectural_flags",
      )
    ):
      fail(f"{key}: unequal work, inputs, flags, output, resources, W1 charge or traffic")
    if (
      row["reservation"]["pairs"] != 1
      or row["resources"]["capabilities"]["physical_instance_count"] != (3 if base is serial else 1)
      or row["task_window_edges"] != row["final_l2_ack_edge"] - row["admission_edge"] + 1
      or row["task_window_edges"] <= 0
    ):
      fail("wrong ablation quota, physical target or closed window")
  cells = {}
  original = _partition("serial", serial)
  for name in ABLATION_CELLS:
    row = reports[name]
    _verify_crossings(name, row)
    if (
      row["useful_macs"] != 24192
      or row["m_valid_lanes"] != row["useful_macs"]
      or row["banks"] != [0, 1, 0]
      or row["total_tasks"] != 1
      or not all(
        same_json(row[k], serial[k]) for k in ("drain_sha256", "numeric", "vme_flags", "rvv_flags")
      )
    ):
      fail(f"{name}: masked chain, flags or raw C mismatch")
    phases = _partition(name, row)
    changes = {k: v - original[k] for k, v in phases.items()}
    full = _delta(row, serial)
    if sum(changes.values()) != full["delta_task_edges"]:
      fail("partition deltas do not close")
    cells[name] = {
      **full,
      "phases": phases,
      "delta_phases": changes,
      "intervals": row["intervals"],
      "cross_block_counts": row["cross_block_counts"],
    }
  b = {}
  for name in B_PACKAGES:
    report = reports[name]
    count = uint(report["prefetch"], "measured_overlap_edges")
    if (
      bool(count) != (name == "B_buffered")
      or report["useful_macs"] != 1048576
      or report["total_tasks"] != 8
      or report["vme_edges"]["steady_useful_macs"] != 524288
      or report["steady_window"]["block_ids"] != list(range(4, 12))
    ):
      fail("B serial or buffered schedule lacks the registered handoff or long-K comparison")
    b[name] = {
      **_delta(report, reports["B_serial"]),
      "frame_write_mac_edges": count,
      "steady_edges": report["steady_window"]["edges"],
      "intervals": report["steady_window"]["intervals"],
    }
  return {
    "schema": "cn_cu_ablation_suite/v2",
    "verdict": "PASS",
    "perf_verdict": "facts_only",
    "threshold_evaluated": False,
    "e3": "NOT_EVALUATED",
    "temperature": temperature,
    "batch": serial["batch"],
    "capacity": "unchanged within each axis; serialized use is not a smaller physical allocation",
    "N3": cells,
    "B": b,
  }
