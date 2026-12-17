"""Replay a complete workload boundary pair. No runner durations, hit counters or synthetic C inputs."""

from __future__ import annotations

import hashlib
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass, field
from itertools import pairwise
from math import prod
from pathlib import Path
from typing import TYPE_CHECKING, Any

from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError, fail, owner_key, uint
from hardware.coral_nexus.verification.checkers.cu_workload_boundary import (
  MAX_BEATS,
  MAX_FILE_BYTES,
  MAX_TICKETS,
  SCHEMA,
)
from hardware.coral_nexus.verification.contracts import cu_perf_windows_v2 as perf
from hardware.coral_nexus.verification.contracts.cu_perf_observation_v1 import ObservationError
from pipeline_validator.cosim import wire
from pipeline_validator.cosim.memory_service import STATUS_OK, VIS_L2, VIS_NONE
from pipeline_validator.cosim.native_services import L2_SCOPE_EPOCH
from pipeline_validator.cosim.program_service import CHUNK_BYTES
from pipeline_validator.cosim.tile_port import MEMORY_BLOB_MAX_BYTES, TaskKey
from pipeline_validator.package import PackageError, parse_strict
from pipeline_validator.package.binding_ir import canonical

if TYPE_CHECKING:
  from hardware.coral_nexus.verification.checkers.cu_workload_schedule import WaveSpec
  from pipeline_validator.package import LoadedPackage


@dataclass
class _Task:
  wave: WaveSpec
  owner: perf.Owner
  program: perf.Program
  frame: int
  views: list[dict]
  admission: perf.Admission = field(init=False)
  final: int = field(init=False)
  done: int = field(init=False)
  bindings: list[perf.Binding] = field(default_factory=list)
  allocations: list[str] = field(default_factory=list)
  inputs: list[bytes] = field(default_factory=list)
  writes: list[perf.Ack] = field(default_factory=list)
  first_read: int = field(init=False)
  plan_edges: list[int] = field(default_factory=list)
  read_bytes: int = 0
  write_bytes: int = 0


def _pair(normal: Path, passive: Path) -> tuple[dict, dict, str]:
  runs = []
  for directory, mode in ((normal, "normal"), (passive, "passive")):
    manifest_bytes = (directory / "manifest.json").read_bytes()
    manifest = parse_strict(manifest_bytes.decode())
    window = parse_strict((directory / "window.json").read_text(encoding="utf-8"))
    path = directory / "boundary.json"
    if path.stat().st_size > MAX_FILE_BYTES:
      raise CaptureError("INCOMPLETE", "boundary byte overflow")
    journal = parse_strict(path.read_text(encoding="utf-8"))
    session = journal.pop("session")
    nonce = manifest.pop("nonce")
    if (
      journal["schema"] != SCHEMA
      or manifest.pop("mode") != mode
      or type(nonce) is not str
      or not nonce
      or session != hashlib.sha256(manifest_bytes).hexdigest()
    ):
      raise CaptureError("input_error", "wrong boundary schema, mode or session")
    status = window["status"]["0"]
    if (
      window["closed"] is not True
      or window["incomplete"] is not None
      or uint(window, "first_edge") != 1
      or uint(journal, "last_edge", 32) != uint(status, "posedge_count", 32)
      or any(uint(status, k) for k in ("fatal_code", "message_seq_gap_seen", "proto_err", "staged_pending"))
      or uint(status, "setup_committed") != uint(status, "setup_total")
    ):
      raise CaptureError("INCOMPLETE", "unclosed, truncated or interrupted boundary session")
    if canonical(window["admissions"]) != canonical(manifest["admissions"]):
      fail("admitted owners or binding generations differ from manifest")
    runs.append((nonce, session, manifest, window, journal))
  if runs[0][0] == runs[1][0] or canonical(runs[0][2]) != canonical(runs[1][2]):
    raise CaptureError("input_error", "not distinct boundary runs of the same subject")
  # Equality includes every payload beat, transaction, acquisition and P1 edge. The replay below uses
  # only the passive run's session. Never fill holes from the normal run.
  if canonical(runs[0][3:]) != canonical(runs[1][3:]):
    fail("normal/passive boundary or window differs")
  return journal, window, session


def _messages(journal: dict) -> dict[str, list[dict]]:
  by_type: dict[str, list[dict]] = defaultdict(list)
  sequence: dict[tuple[int, int], int] = defaultdict(int)
  link_end: dict[tuple[int, int], int] = defaultdict(int)
  last = journal["last_edge"]
  beats = previous = 0
  for row in journal["messages"]:
    name, fields = row["type"], row["fields"]
    spec = wire.MESSAGES[wire.MSG_INDEX[name]]
    link = spec["channel"], spec["dir"]
    edge = uint(row, "edge", 32)
    if uint(row, "seq") != sequence[link]:
      raise CaptureError("INCOMPLETE", f"boundary sequence gap on {name}")
    if not previous <= edge <= last or edge <= link_end[link]:
      fail(f"misordered P1 beats on {name}")
    previous = edge
    sequence[link] += 1
    if set(fields) != {f[0] for f in spec["fields"]}:
      raise CaptureError("INCOMPLETE", f"missing or unknown {name} fields")
    for key, kind, _offset, _count, _limit, enum, optional in spec["fields"]:
      value = fields[key]
      if kind == "digest":
        if type(value) is not str or len(value) != 64 or bytes.fromhex(value).hex() != value:
          raise CaptureError("input_error", f"invalid {name}.{key}")
      elif kind == "enum":
        if not (optional and value is None) and value not in wire.ENUMS[enum]:
          fail(f"invalid {name}.{key}")
      else:
        uint(fields, key, 1 if kind == "bool" else 64)
    if ("install_handle" in row) != (name == "PROGRAM_INSTALL_ACK"):
      raise CaptureError("INCOMPLETE", "missing or misplaced PROGRAM_INSTALL_ACK sideband")
    body = row.get("body", [])
    if body and name not in ("MEM_REQ", "MEM_RSP", "PROGRAM_READ_RESP"):
      fail(f"payload on header-only {name}")
    beats += 1 + len(body)
    if beats > MAX_BEATS:
      raise CaptureError("INCOMPLETE", "boundary beat overflow")
    for body_edge, data in body:
      if type(body_edge) is not int or not edge < body_edge <= last or type(data) is not str:
        fail(f"invalid {name} accepted body beat")
      edge = body_edge
    link_end[link] = edge
    by_type[name].append(row)
  if beats != uint(journal, "beat_count"):
    raise CaptureError("INCOMPLETE", "boundary beat count mismatch")
  if by_type["PROGRAM_INVALIDATE"] or by_type["INVALIDATE_ACK"]:
    fail("PROGRAM eviction inside workload session")
  return by_type


def _end(row: dict) -> int:
  return row["body"][-1][0] if row.get("body") else row["edge"]


def _payload(row: dict, length: int) -> bytes:
  # Body words on the pins include zero padding only inside the final word (not transferred bytes).
  raw = bytearray()
  for _, data in row.get("body", ()):
    if not data or len(data) % 16 or len(data) > 2 * CHUNK_BYTES or len(raw) >= length:
      fail("extra or malformed boundary payload beat")
    chunk = bytes.fromhex(data)
    if chunk.hex() != data:
      fail("invalid boundary payload encoding")
    raw.extend(chunk)
  if len(raw) < length:
    raise CaptureError("INCOMPLETE", "missing accepted boundary payload bytes")
  if len(raw) != (length + 7) // 8 * 8 or any(raw[length:]):
    fail("wrong boundary payload length or padding")
  return bytes(raw[:length])


def _one(rows: list[dict], what: str) -> dict:
  if not rows:
    raise CaptureError("INCOMPLETE", f"missing {what}")
  if len(rows) != 1:
    fail(f"duplicate {what}")
  return rows[0]


def _identity(p: perf.Program) -> dict:
  return {
    "program_id": p.program_id,
    "version": p.version,
    "package_hash": p.package_hash.hex(),
    "program_epoch": p.epoch,
  }


def _programs(
  packages: Mapping[str, LoadedPackage], messages: dict[str, list[dict]], session: str
) -> tuple[dict[str, perf.Program], dict[perf.Program, perf.Install], dict[perf.Program, int]]:
  programs: dict[str, perf.Program] = {}
  installs: dict[perf.Program, perf.Install] = {}
  ready_seq: dict[perf.Program, int] = {}
  for slot, package in packages.items():
    (kernel,) = package.view["binding_manifest"]["kernels"]
    pin = kernel["linked_slot"] if "linked_slot" in kernel else kernel["slot_pin"]
    if pin["slot"] != slot or package.view["package_hash"] != package.package_hash:
      raise CaptureError("input_error", "Loader identity differs from workload slot")
    programs[slot] = perf.Program(
      pin["program_id"],
      kernel["kernel_version"],
      bytes.fromhex(package.package_hash),
      package.view["image"]["link_layout"]["text_base"],
      0,  # Fresh Group, no invalidation. Both native and CU workload setups start at epoch zero.
    )
  names = (
    "PROGRAM_INSTALL",
    "PROGRAM_READ_REQ",
    "PROGRAM_READ_RESP",
    "PROGRAM_INSTALL_ACK",
    "PROGRAM_READY",
  )
  streams: dict[int, dict[str, list[dict]]] = defaultdict(lambda: defaultdict(list))
  for name in names:
    for row in messages[name]:
      streams[row["fields"]["program_id"]][name].append(row)
  if set(streams) - {p.program_id for p in programs.values()}:
    raise CaptureError("input_error", "unregistered PROGRAM identity")
  for slot, p in programs.items():
    stream = streams[p.program_id]
    text = packages[slot].text
    identity = _identity(p)
    for rows in stream.values():
      for row in rows:
        if any(row["fields"][k] != v for k, v in identity.items()):
          raise CaptureError("input_error", "wrong PROGRAM identity or epoch")
    start = _one(stream["PROGRAM_INSTALL"], "PROGRAM_INSTALL")
    ack = _one(stream["PROGRAM_INSTALL_ACK"], "PROGRAM_INSTALL_ACK")
    ready = _one(stream["PROGRAM_READY"], "PROGRAM_READY")
    local = uint(ack, "install_handle")
    if (
      start["fields"]["slot"] != p.slot
      or ack["fields"]["installed_len"] != len(text)
      or ack["fields"]["measured_hash"] != hashlib.sha256(text).hexdigest()
      or ready["fields"]["local_handle"] != local
    ):
      fail("PROGRAM slot, measured image or READY handle mismatch")
    requests, responses = stream["PROGRAM_READ_REQ"], stream["PROGRAM_READ_RESP"]
    if len(requests) != len(responses) or len(requests) != (len(text) + CHUNK_BYTES - 1) // CHUNK_BYTES:
      raise CaptureError("INCOMPLETE", "missing PROGRAM request/response or text extent")
    tail = start["edge"]
    for i, (req, rsp) in enumerate(zip(requests, responses, strict=True)):
      chunk = text[i * CHUNK_BYTES : (i + 1) * CHUNK_BYTES]
      if (
        not tail < req["edge"] < rsp["edge"]
        or rsp["fields"]["hbm_chunk_len"] != len(chunk)
        or _payload(rsp, len(chunk)) != chunk
      ):
        fail("PROGRAM chunk order or accepted text differs from Loader")
      tail = _end(rsp)
    if not tail < ack["edge"] < ready["edge"]:
      fail("PROGRAM_INSTALL_ACK/READY before complete text")
    installs[p] = perf.Install(session, p, start["edge"], ready["edge"], local)
    ready_seq[p] = ready["seq"]
  return programs, installs, ready_seq


def _roster(
  waves: list[WaveSpec], window: dict, session: str, programs: dict[str, perf.Program]
) -> list[_Task]:
  by_ordinal: dict[int, _Task] = {}
  for row in window["admissions"]:
    tile, ctx, generation, launch, root, ordinal, task_id, handle = owner_key(row["owner"])
    if tile or ordinal >= len(waves) or ordinal in by_ordinal or waves[ordinal].ctx != ctx:
      raise CaptureError("input_error", "wrong wave, Tile or Context owner")
    # One freshly launched root, one logical task per dispatch. Generation is observed, not inferred
    # from dispatch order: two contexts can exchange their admission order under staggered prefetch.
    if (launch, root, task_id, handle) != (0, 0, 0, 0):
      raise CaptureError("input_error", "foreign root or logical TaskKey")
    wave = waves[ordinal]
    owner = perf.Owner(session, (launch, root, ordinal, task_id, handle), ctx, generation)
    by_ordinal[ordinal] = _Task(
      wave, owner, programs[wave.slot], uint(row, "frame_generation"), row["bindings"]
    )
  if len(by_ordinal) != len(waves):
    raise CaptureError("INCOMPLETE", "missing wave admission owner")
  return [by_ordinal[i] for i in range(len(waves))]


def _bindings(t: _Task, ticket: dict, package: LoadedPackage, source: _Task | None) -> None:
  (kernel,) = package.view["binding_manifest"]["kernels"]
  views = (*kernel["ins"], *kernel["outs"])
  if len(kernel["outs"]) != 1 or len(t.views) != len(views) or len(ticket["bindings"]) != len(views):
    raise CaptureError("input_error", "workload needs one complete descriptor per view and one output")
  inputs = t.wave.case.inputs
  if source is not None:
    if inputs or len(kernel["ins"]) != 1 or source.wave.warmup != t.wave.warmup:
      raise CaptureError(
        "input_error", "intermediate C cannot be seeded, shared with priming or substituted"
      )
    t.inputs.append(source.wave.case.outputs["Y"])
  else:
    names = [v["handle"].upper() for v in kernel["ins"]]
    if "setup_policy" in kernel:
      names = [v["name"] for v in kernel["setup_policy"]["bindings"] if v["access"] == "r"]
    keys = [name if name in inputs else f"MAT_{name}" for name in names]
    if set(keys) != set(inputs) or len(keys) != len(inputs):
      raise CaptureError("input_error", "input roster differs from sealed views")
    t.inputs.extend(inputs[k] for k in keys)
  blobs = [*t.inputs, t.wave.case.outputs["Y"]]
  bound = zip(views, t.views, ticket["bindings"], blobs, strict=True)
  regions = {r["name"]: r for r in kernel.get("frame_envelope", {}).get("regions", ())}
  for i, (view, desc, handle, blob) in enumerate(bound):
    read = int(i < len(t.inputs))
    size = len(blob)
    if view["dtype"] != "bf16" or size != 2 * prod(view["shape"]) or not size:
      raise CaptureError("input_error", "workload byte extent differs from sealed BF16 view")
    generation = uint(handle, "generation")
    if (
      uint(handle, "binding_id") != i + 1
      or uint(handle, "bytes") != size
      or not generation
      or any(type(handle[k]) is not str or not handle[k] for k in ("allocation_id", "backing_id"))
    ):
      fail("wrong live L2 allocation identity, generation or extent")
    required = {
      "desc_index": i,
      "binding_id": i + 1,
      "binding_generation": generation,
      "binding_bytes": size,
      "binding_offset": 0,
      "bytes": size,
      "dir_in": read,
      "readable": read,
      "writable": 1 - read,
    }
    if any(uint(desc, k) != v for k, v in required.items()):
      fail("L2 descriptor differs from sealed direction, extent or live generation")
    frame_offset = uint(desc, "frame_offset")
    if "frame_envelope" in kernel:
      if regions[view["actual_view"]]["offset"] != frame_offset:
        fail("Frame offset differs from sealed CU envelope")
    elif "launch_descriptors" in kernel:
      move = kernel["launch_descriptors"][i]
      if move["frame_offset"] != frame_offset or move["handle"] != view["handle"]:
        fail("Frame offset or handle differs from sealed RVV launch")
    t.allocations.append(handle["allocation_id"])
    t.bindings.append(perf.Binding(t.owner, i + 1, generation, handle["backing_id"]))


def _admissions(
  tasks: list[_Task],
  journal: dict,
  messages: dict[str, list[dict]],
  packages: Mapping[str, LoadedPackage],
  installs: dict[perf.Program, perf.Install],
  ready_seq: dict[perf.Program, int],
) -> None:
  tickets, routes = journal["tickets"], journal["routes"]
  if len(routes) != len(tasks):
    raise CaptureError("INCOMPLETE", "missing or extra Grid registration")
  previous_edge = previous_cycle = 0
  for seq, route in enumerate(routes):
    edge = uint(route, "enqueue_edge", 32)
    cycle = uint(route, "group_cycle")
    if (
      uint(route, "route_seq") != seq
      or not 0 < edge <= journal["last_edge"]
      or edge < previous_edge
      or cycle < previous_cycle
      or (seq and (cycle == previous_cycle) != (edge == previous_edge))
    ):
      fail("misordered Grid Route registration")
    previous_edge, previous_cycle = edge, cycle
  if len(tickets) > MAX_TICKETS:
    raise CaptureError("INCOMPLETE", "boundary ticket overflow")
  by_id = {t.wave.wave_id: t for t in tasks}
  if len(by_id) != len(tasks):
    raise CaptureError("input_error", "duplicate workload wave")
  stages: dict[int, dict[str, list[dict]]] = defaultdict(lambda: defaultdict(list))
  for name in (
    "TASK_PLAN",
    "TASK_COMMIT",
    "TASK_BIND_DESC",
    "TASK_BIND",
    "TASK_COMMIT_FINAL",
    "TICKET_ROLLBACK",
    "ACK",
  ):
    for row in messages[name]:
      f = row["fields"]
      key = name if name != "ACK" else f"ACK:{f['ack_for_message_type']}"
      stages[f["txn_id"]][key].append(row)
  retirement = ("RETIRE_READY", "RETIRE", "TASK_COMPLETION")
  if any(len(messages[name]) != len(tasks) for name in retirement):
    raise CaptureError("INCOMPLETE", "missing or extra retirement owner")
  enrolled: dict[perf.Owner, int] = {}
  live: list[tuple[_Task, dict, int]] = []
  completion = {p: i + 1 for i, p in enumerate(sorted(installs, key=lambda p: installs[p].start))}
  for ticket in tickets:
    txn = uint(ticket, "txn_id")
    if txn not in stages:
      raise CaptureError("INCOMPLETE", "ticket missing corresponding control transaction")
    stage = stages.pop(txn)
    ordinal = uint(ticket["task_key"], "dispatch_ordinal")
    if ordinal >= len(tasks):
      raise CaptureError("input_error", "ticket names unregistered task")
    t = tasks[ordinal]
    task_key = TaskKey(*t.owner.task_key).to_wire_fields()
    context = {"ctx_slot": t.owner.ctx_slot, "ctx_generation": t.owner.ctx_generation}
    if canonical(ticket["task_key"]) != canonical(task_key):
      fail("queued owner differs from W1 TaskKey")
    for records in stage.values():
      for row in records:
        f = row["fields"]
        if "dispatch_ordinal" in f and any(f[k] != v for k, v in task_key.items()):
          fail("control transaction changed TaskKey")
        if "ctx_slot" in f and any(f[k] != v for k, v in context.items()):
          fail("control transaction changed owner generation")
    seq = uint(ticket, "route_seq")
    route = routes[seq]
    if (
      canonical(route["task_key"]) != canonical(task_key)
      or uint(route, "ctx_slot") != t.owner.ctx_slot
      or enrolled.setdefault(t.owner, seq) != seq
    ):
      fail("Grid registration and TASK_PLAN owner differ")
    enqueue = uint(ticket, "plan_enqueue_edge", 32)
    if enqueue < route["enqueue_edge"] or (t.plan_edges and enqueue < t.plan_edges[-1]):
      fail("TASK_PLAN predates Grid registration or a prior attempt")
    t.plan_edges.append(enqueue)
    plan = _one(stage.pop("TASK_PLAN", []), "TASK_PLAN")
    plan_ack = _one(stage.pop("ACK:TASK_PLAN", []), "PLAN ACK")
    if not 0 < enqueue < plan["edge"] <= plan_ack["edge"] or uint(ticket, "plan_seq") != plan["seq"]:
      fail("wrong TASK_PLAN enqueue or receipt order")
    if plan_ack["fields"]["outcome"] == "WAIT" and not stage and "acquire_edge" not in ticket:
      continue
    if plan_ack["fields"]["outcome"] != "ACCEPTED":
      fail("unaccepted TASK_PLAN")
    commit = _one(stage.pop("TASK_COMMIT", []), "TASK_COMMIT")
    hold = _one(stage.pop("ACK:TASK_COMMIT", []), "COMMIT ACK")
    if not plan_ack["edge"] < commit["edge"] <= hold["edge"]:
      fail("wrong TASK_COMMIT order")
    if hold["fields"]["outcome"] in ("STALE", "WAIT"):
      # A rejected attempt is queue time, never a second admission or a warm launch.
      rollback = _one(stage.pop("TICKET_ROLLBACK", []), "TICKET_ROLLBACK")
      proof = _one(stage.pop("ACK:TICKET_ROLLBACK", []), "COMPENSATED")
      if (
        stage
        or "acquire_edge" in ticket
        or proof["fields"]["outcome"] != "COMPENSATED"
        or not hold["edge"] < rollback["edge"] <= proof["edge"]
      ):
        fail("uncompensated admission retry")
      continue
    if hold["fields"]["outcome"] != "HOLD_READY":
      fail("admission never received HOLD_READY")
    descs = stage.pop("TASK_BIND_DESC", [])
    bind = _one(stage.pop("TASK_BIND", []), "TASK_BIND")
    bound = _one(stage.pop("ACK:TASK_BIND", []), "BIND ACK")
    final = _one(stage.pop("TASK_COMMIT_FINAL", []), "TASK_COMMIT_FINAL")
    accepted = _one(stage.pop("ACK:TASK_COMMIT_FINAL", []), "FINAL ACK")
    p = t.program
    install = installs[p]
    if stage or bound["fields"]["outcome"] != "ACCEPTED" or accepted["fields"]["outcome"] != "ACCEPTED":
      fail("extra admission stage or rejected BIND/FINAL")
    if (
      not descs
      or not hold["edge"] < descs[0]["edge"] <= descs[-1]["edge"] < bind["edge"] <= bound["edge"]
      or not bound["edge"] <= uint(ticket, "acquire_edge", 32) < final["edge"] <= accepted["edge"]
      or not install.ready < final["edge"]
      or uint(ticket, "accepted_edge", 32) != accepted["edge"]
    ):
      fail("misordered BIND, PROGRAM acquisition or FINAL")
    expected = [dict(d, txn_id=txn, **context) for d in t.views]
    if canonical([r["fields"] for r in descs]) != canonical(expected):
      fail("accepted TASK_BIND_DESC differs from observed admission")
    if bind["fields"] != dict(_identity(p), txn_id=txn, **context, desc_count=len(descs)):
      raise CaptureError("input_error", "TASK_BIND program, epoch or owner differs from Loader")
    if (
      uint(ticket, "slot") != p.slot
      or uint(ticket, "epoch") != p.epoch
      or uint(ticket, "program_id") != p.program_id
      or uint(ticket, "version") != p.version
      or ticket["package_hash"] != p.package_hash.hex()
      or uint(ticket, "completion_id") != completion[p]
      or uint(ticket, "ready_seq") != ready_seq[p]
      or uint(ticket, "local_handle") != install.local_handle
    ):
      raise CaptureError("input_error", "stale PROGRAM reference, epoch, READY sequence or local handle")
    resources = [
      r
      for r in messages["RESOURCE_UPDATE"]
      if commit["edge"] <= r["edge"]
      and r["fields"]["arena_alloc_gen"] == t.frame
      and all(r["fields"][k] == v for k, v in context.items())
      and not r["fields"]["tile_id"]
    ]
    if not resources or not t.frame:
      raise CaptureError("INCOMPLETE", "missing committed Frame generation")
    tail = accepted["edge"]
    for name in retirement:
      r = _one([r for r in messages[name] if r["fields"]["dispatch_ordinal"] == ordinal], name)
      if r["edge"] <= tail:
        fail("out-of-order retirement on control link")
      tail = r["edge"]
      f = r["fields"]
      if any(f[k] != v for k, v in task_key.items()) or (
        name != "TASK_COMPLETION" and any(f[k] != v for k, v in context.items())
      ):
        fail("retirement changed Task owner")
      if name == "RETIRE" and (f["arena_alloc_gen"] != t.frame or f["tile_id"]):
        fail("retirement changed Frame generation")
      if name == "TASK_COMPLETION" and (f["status"] != "DONE" or f["first_fault_ref"]):
        fail("unsuccessful Task terminal")
    t.done = tail
    t.final = final["edge"]
    source = by_id[t.wave.input_from] if t.wave.input_from is not None else None
    _bindings(t, ticket, packages[t.wave.slot], source)
    live.append((t, ticket, commit["edge"]))
  owners = {t.owner for t, _, _ in live}
  if (
    stages
    or len(live) != len(tasks)
    or len(owners) != len(tasks)
    or len(set(enrolled.values())) != len(tasks)
  ):
    raise CaptureError("INCOMPLETE", "unmatched, missing or duplicate admission")
  starters: set[perf.Program] = set()
  for t, ticket, edge in sorted(live, key=lambda item: item[1]["acquire_edge"]):
    p = t.program
    if ticket["pending"] is True and ticket["acquire_handle"] is None:
      kind = "shared" if p in starters else "install"
      starters.add(p)
    elif ticket["pending"] is False and uint(ticket, "acquire_handle") == installs[p].local_handle:
      kind = "hit"
    else:
      fail("PROGRAM acquire handle does not match live residency")
    t.admission = perf.Admission(
      t.owner,
      p,
      routes[enrolled[t.owner]]["enqueue_edge"],
      edge,
      ticket["acquire_edge"],
      kind,
      ticket["local_handle"],
    )
  for t in tasks:
    for dep in t.wave.dependencies:
      if by_id[dep].done > t.admission.queued:
        fail("scheduled dependency not complete before enqueue")


def _transfers(tasks: list[_Task], messages: dict[str, list[dict]], queue: list[dict]) -> list[dict]:
  by_context = {(t.owner.ctx_slot, t.owner.ctx_generation): t for t in tasks}
  by_wave = {t.wave.wave_id: t for t in tasks}
  segments: dict[perf.Binding, list[tuple[int, bytes, int]]] = defaultdict(list)
  responses, terminals = {}, {}
  if len(queue) != len(messages["MEM_RSP"]):
    raise CaptureError("INCOMPLETE", "missing queued or accepted MEM_RSP")
  for queued, rsp in zip(queue, messages["MEM_RSP"], strict=True):
    qedge = uint(queued, "edge", 32)
    f = rsp["fields"]
    if queued["header"] != wire.pack("MEM_RSP", f, rsp["seq"]).hex() or not 0 < qedge < rsp["edge"]:
      fail("MEM_RSP transaction differs from actual queued service reply")
    key = f["txn_id"], f["slice_id"]
    if key in responses:
      fail("duplicate MEM_RSP transaction/slice")
    responses[key] = (qedge, rsp)
  for terminal in messages["TERMINAL_ACK"]:
    f = terminal["fields"]
    key = f["txn_id"], f["slice_id"]
    if key in terminals or f["final_state"] != "COMPLETED":
      fail("duplicate or unsuccessful memory terminal")
    terminals[key] = terminal
  for req in messages["MEM_REQ"]:
    f = req["fields"]
    key = f["txn_id"], f["slice_id"]
    t = by_context.get((f["ctx_slot"], f["ctx_generation"]))
    if (
      t is None
      or f["tile_id"]
      or f["arena_alloc_gen"] != t.frame
      or f["scope_epoch"] != L2_SCOPE_EPOCH
      or not 1 <= f["binding_id"] <= len(t.bindings)
    ):
      fail("MEM_REQ has no matching Tile, owner, Frame, scope or binding")
    binding = t.bindings[f["binding_id"] - 1]
    write = binding == t.bindings[-1]
    size, offset = f["length"], f["binding_offset"]
    if (
      f["mem_op"] != int(write)
      or f["binding_generation"] != binding.generation
      or not 0 < size <= MEMORY_BLOB_MAX_BYTES
      or f["slice_count"] != 1
      or f["slice_id"]
    ):
      fail("wrong L2 generation, direction, line or native slice")
    if key not in responses or key not in terminals:
      raise CaptureError("INCOMPLETE", "missing MEM_RSP or terminal for request transaction/slice")
    qedge, rsp = responses.pop(key)
    term = terminals.pop(key)
    reply = rsp["fields"]
    if (
      not t.final < req["edge"] <= _end(req) <= qedge < rsp["edge"] <= _end(rsp) <= term["edge"] <= t.done
      or reply["binding_generation"] != binding.generation
      or reply["status"] != STATUS_OK
      or reply["visibility"] != (VIS_L2 if write else VIS_NONE)
      or term["fields"]["slice_count"] != f["slice_count"]
    ):
      fail("invalid request/ACK order, visibility, generation or terminal")
    if (rsp if write else req).get("body"):
      fail("unexpected data on L2 read request or write ACK")
    blob = _payload(req if write else rsp, size)
    segments[binding].append((offset, blob, req["edge"]))
    if write:
      t.writes.append(perf.Ack(binding, *key, offset, size, rsp["edge"]))
      t.write_bytes += size
    else:
      t.read_bytes += size
  if responses or terminals:
    fail("unmatched MEM_RSP or TERMINAL_ACK")

  # A backing is private except for a declared producer/consumer edge. Reconstruct both ends from
  # independent T2G writes and accepted G2T read data, not from a hash of the producer's oracle.
  seen: set[str] = set()
  allocations: set[str] = set()
  consumers = {t.wave.input_from for t in tasks if t.wave.input_from is not None}
  intermediate: list[dict] = []
  actual: dict[perf.Binding, bytes] = {}
  for t in tasks:
    starts: list[int] = []
    for i, binding in enumerate(t.bindings):
      read = i < len(t.inputs)
      expected = t.inputs[i] if read else t.wave.case.outputs["Y"]
      cursor = 0
      pieces = sorted(segments[binding])
      for offset, data, edge in pieces:
        if offset < cursor or offset + len(data) > len(expected):
          fail("duplicate or out-of-range L2 bytes")
        if offset != cursor:
          raise CaptureError("INCOMPLETE", "gap in required L2 extent")
        cursor += len(data)
        if read:
          starts.append(edge)
      if cursor != len(expected):
        raise CaptureError("INCOMPLETE", "missing L2 request/ACK byte coverage")
      blob = b"".join(data for _, data, _ in pieces)
      if blob != expected:
        fail(f"{t.wave.wave_id}: accepted L2 payload differs from workload bytes")
      if read and t.wave.input_from is not None:
        source = by_wave[t.wave.input_from]
        producer = source.bindings[-1]
        if (
          producer.backing_id != binding.backing_id
          or producer.generation != binding.generation
          or source.allocations[-1] != t.allocations[i]
          or actual.get(producer) != blob
          or not source.writes
        ):
          fail("borrowed C: consumer did not read its producer's actual L2 backing and bytes")
        ack = max(a.edge for a in source.writes)
        ready = _one(
          [
            r
            for r in messages["PHASE_SIGNAL"]
            if r["fields"]["direction"] == "output_ready"
            and r["fields"]["dispatch_ordinal"] == source.owner.task_key[2]
          ],
          "producer C output_ready",
        )
        producer_key = TaskKey(*source.owner.task_key).to_wire_fields()
        if (
          any(ready["fields"][k] != v for k, v in producer_key.items())
          or not ack <= ready["edge"] <= t.admission.queued
        ):
          fail("C dependency missing producer publication after write ACK")
        if ack >= min(starts):
          fail("C read before complete producer write ACK coverage")
        if not t.wave.warmup:
          intermediate.append(
            {
              "output_ready_edge": ready["edge"],
              "read_bytes": t.read_bytes,
              "write_bytes": source.write_bytes,
              "producer": source.wave.wave_id,
              "consumer": t.wave.wave_id,
              "backing_id": binding.backing_id,
              "bytes": len(blob),
              "write_ack_edge": ack,
              "first_read_edge": min(starts),
              "sha256": hashlib.sha256(blob).hexdigest(),
            }
          )
      elif binding.backing_id in seen or t.allocations[i] in allocations:
        fail("undeclared L2 backing alias")
      seen.add(binding.backing_id)
      allocations.add(t.allocations[i])
      if not read and t.wave.wave_id in consumers:
        actual[binding] = blob
    t.first_read = min(starts)
  return intermediate


def _span(first: int, last: int) -> dict[str, int]:
  return {"first_edge": first, "last_edge": last, "edges": last - first + 1}


def _derive(
  tasks: list[_Task],
  installs: dict[perf.Program, perf.Install],
  temperature: str,
  exclusions: tuple[int, int] | None,
) -> perf.Windows:
  outputs: list[perf.Output] = []
  starts = []
  consumed = {t.wave.input_from for t in tasks if t.wave.input_from is not None}
  for t in tasks:
    case = t.wave.case
    blocks = case.per_block_y or (case.outputs["Y"],)
    if len(blocks) != case.blocks or b"".join(blocks) != case.outputs["Y"]:
      raise CaptureError("input_error", "workload block partition differs from signed output")
    offset = 0
    for block in blocks:
      ordinal = len(outputs)
      final = t.wave.wave_id not in consumed
      outputs.append(perf.Output(ordinal, t.bindings[-1], offset, len(block), final))
      if final and exclusions is not None:
        # The sealed pair shares A. Its first input MEM_REQ starts both blocks, not a predicted MAC.
        starts.append(perf.BlockStart(ordinal, t.owner, t.first_read))
      offset += len(block)
  return perf.derive_windows(
    temperature,
    tuple((t.owner, t.program) for t in tasks),
    tuple(outputs),
    tuple(t.admission for t in tasks),
    tuple(installs.values()),
    tuple(a for t in tasks for a in t.writes),
    perf.Steady(*exclusions, tuple(starts)) if exclusions is not None else None,
  )


def _report(
  tasks: list[_Task],
  installs: dict[perf.Program, perf.Install],
  intermediate: list[dict],
  temperature: str,
  exclusions: tuple[int, int] | None,
) -> dict[str, Any]:
  measured = [t for t in tasks if not t.wave.warmup]
  priming = [t for t in tasks if t.wave.warmup]
  if not measured or bool(priming) != (temperature == "warm") or temperature not in ("cold", "warm"):
    raise CaptureError("input_error", "temperature requires explicit same-session priming for warm only")
  if priming:
    if tasks[: len(priming)] != priming or max(t.done for t in priming) > min(
      t.admission.queued for t in measured
    ):
      fail("warmup not complete before measured workload enqueue")
    full = _derive(tasks, installs, "cold", None)
    scope = _derive(measured, installs, "warm", exclusions)
  else:
    full = scope = _derive(measured, installs, "cold", exclusions)
  windows = []
  for t in tasks:
    span = full.tasks[t.owner]
    p = t.program
    install = installs[p]
    windows.append(
      {
        "wave_id": t.wave.wave_id,
        "ctx_slot": t.owner.ctx_slot,
        "ctx_generation": t.owner.ctx_generation,
        "warmup": t.wave.warmup,
        "admission_edge": span.first,
        "final_l2_ack_edge": span.last,
        "edges": span.edges,
        "enqueue_edge": t.admission.queued,
        "queue_edges": full.queue[t.owner],
        "plan_enqueue_edge": t.plan_edges[0],
        "plan_attempt_edges": t.plan_edges,
        "route_to_plan_edges": t.plan_edges[0] - t.admission.queued,
        "blocks": t.wave.case.blocks,
        "useful_macs": t.wave.case.useful_macs,
        "l2_read_bytes": t.read_bytes,
        "l2_write_bytes": t.write_bytes,
        "program": {
          "program_id": p.program_id,
          "version": p.version,
          "package_hash": p.package_hash.hex(),
          "slot": p.slot,
          "epoch": p.epoch,
          "local_handle": install.local_handle,
          "kind": t.admission.kind,
          "acquire_edge": t.admission.acquire,
          "install_edge": install.start,
          "ready_edge": install.ready,
        },
      }
    )
  steady = None
  if scope.steady is not None:
    interior = scope.interior
    completion_order = sorted(interior, key=lambda b: scope.blocks[b].last)
    earliest = min(measured[b // 2].admission.edge for b in interior)
    steady = {
      **_span(scope.steady.first, scope.steady.last),
      "admission_through_ack": _span(earliest, scope.steady.last),
      "interior_blocks": len(interior),
      "block_ids": list(interior),
      "completion_order": completion_order,
      "intervals": [scope.blocks[b].last - scope.blocks[a].last for a, b in pairwise(completion_order)],
      "blocks": [{"id": i, **_span(block.first, block.last)} for i, block in scope.blocks.items()],
      "useful_macs": sum(measured[i // 2].wave.case.useful_macs // 2 for i in interior),
    }
  reads = sum(t.read_bytes for t in measured)
  writes = sum(t.write_bytes for t in measured)
  return {
    "admission_edge": scope.batch.first,
    "final_l2_ack_edge": scope.batch.last,
    "task_window_edges": scope.batch.edges,
    "enqueue_through_ack": scope.batch.last - min(t.admission.queued for t in measured) + 1,
    "total_l2_bytes": reads + writes,
    "l2_read_bytes": reads,
    "l2_write_bytes": writes,
    "total_tasks": len(measured),
    "wave_windows": windows,
    "steady_window": steady,
    "intermediate_transfers": intermediate,
    "intermediate_l2_bytes": sum(row["read_bytes"] + row["write_bytes"] for row in intermediate),
  }


def grade_boundary(
  normal: Path,
  passive: Path,
  *,
  waves: list[WaveSpec],
  packages: Mapping[str, LoadedPackage],
  workload: str,
  temperature: str,
  steady_exclusions: tuple[int, int] | None = None,
) -> dict[str, Any]:
  """Recover one comparable workload window from actual transactions under the supplied schedule."""
  if not waves or {w.slot for w in waves} != set(packages):
    raise CaptureError("input_error", "workload must name exactly the selected Loader slots")
  if workload not in (
    "dense_steady",
    "short_tail",
    "dual_contention",
    "fused",
    "rvv_steady",
    "ablation",
    "peak",
  ):
    raise CaptureError("input_error", "unknown workload")
  if steady_exclusions is not None:
    measured = [w for w in waves if not w.warmup]
    if (
      workload != "dense_steady"
      or steady_exclusions != (4, 4)
      or len(measured) != 8
      or any(w.case.blocks != 2 or w.case.useful_macs != 131072 for w in measured)
      or len({b for w in measured for b in w.case.per_block_y}) != 16
    ):
      raise CaptureError("input_error", "dense steady requires the signed 16-block paired partition")
  try:
    journal, window, session = _pair(normal, passive)
    messages = _messages(journal)
    programs, installs, ready_seq = _programs(packages, messages, session)
    tasks = _roster(waves, window, session, programs)
    _admissions(tasks, journal, messages, packages, installs, ready_seq)
    intermediate = _transfers(tasks, messages, journal["reply_queue"])
    result = _report(tasks, installs, intermediate, temperature, steady_exclusions)
    result["program_bytes"] = (
      sum(r["fields"]["hbm_chunk_len"] for r in messages["PROGRAM_READ_RESP"])
      if temperature == "cold"
      else 0
    )
    return result
  except CaptureError:
    raise
  except ObservationError as exc:
    raise CaptureError(exc.code, exc.detail) from exc
  except (
    OSError,
    PackageError,
    ValueError,
    KeyError,
    TypeError,
    AttributeError,
    IndexError,
    wire.WireError,
  ) as exc:
    raise CaptureError("INCOMPLETE", f"missing or malformed boundary evidence: {exc}") from exc
