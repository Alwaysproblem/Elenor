"""Replay a *partial* CU instruction window, not a truncated success verdict.

The normal run fixes W1, wire service and retirement. The passive P1 stream
must independently explain every reservation, accepted E2 and publication.
A cancel mark is neither a settlement nor a completion. All times below are
DUT edges except fields explicitly called cycle (the Group clock).
"""

from __future__ import annotations

import hashlib
import struct
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from hardware.coral_nexus.verification.checkers.cu_closure import (
  _ACCEPTED,
  _ENGINE,
  _ENGINE_CLOSED,
  _ISOLATE,
  _LEDGER,
  _LIVE,
  _MFE,
  _PHYSICAL,
  _VEC,
  _chain_fences,
  _context,
  _lifecycle,
  _one,
  _ticket_matches,
  _Trace,
  _w6,
)
from hardware.coral_nexus.verification.checkers.cu_edges_check import (
  CaptureError,
  Counts,
  events,
  fail,
  owner_key,
  read_pair,
  uint,
)
from hardware.coral_nexus.verification.checkers.cu_execution_check import _missing, _pair_requests
from hardware.coral_nexus.verification.checkers.cu_multi_check import (
  _BANK,
  _CLASS,
  _compute,
  _Instance,
  _tag_key,
  _window,
)
from hardware.coral_nexus.verification.checkers.cu_multi_program import (
  Chain,
  Parent,
  _modes,
  _pcs,
  decode_tss,
)
from hardware.coral_nexus.verification.checkers.cu_n1_check import _check_services
from hardware.coral_nexus.verification.checkers.cu_pipeline_check import _FIELDS, _LINE, _words
from hardware.coral_nexus.verification.checkers.cu_terminal_credits import terminal_credits
from pipeline_validator.cosim import wire
from pipeline_validator.cosim.abi import CN_RETIRE_WORD_NAMES, CnAbiError
from pipeline_validator.cosim.cu_budget import CuCapacity
from pipeline_validator.cosim.cu_plan import MODE_PINS
from pipeline_validator.cosim.cu_schedule import global_name
from pipeline_validator.cosim.cu_terminals import NATIVE_CASES
from pipeline_validator.cosim.reset_phase import DRAIN_EVIDENCE_FULL_MASK
from pipeline_validator.cosim.rtl_backend import beat_payload_bytes
from pipeline_validator.cosim.tile_port import ChannelCreditLedger, ContextKey, TaskKey
from pipeline_validator.package.binding_ir import PackageError, canonical, parse_strict
from pipeline_validator.package.cu_frame import bind_progress
from pipeline_validator.package.cu_operand import operand_moves, operand_stream
from pipeline_validator.package.cu_operation import ChainBinding, MatrixParent, PhaseGrant
from pipeline_validator.package.cu_policy_contract import OPERATION_SCHEMA, R5_SCHEMA
from pipeline_validator.package.cu_progress import _PARENTS, R5_VERSION, _form, report_digest

if TYPE_CHECKING:
  from pipeline_validator.cosim.cu_asymmetric import AsymmetricLaunch

_ACTION = {"move": "submit", "phase": "phase_open", "chain": "chain_open"}


@dataclass(frozen=True, slots=True)
class _Image:
  kernel: dict
  progress: dict
  text: bytes
  base: int
  package_hash: str
  epoch: int

  @property
  def policy(self) -> dict:
    return self.kernel["setup_policy"]

  @property
  def r5(self) -> bool:
    return self.policy["schema"] == R5_SCHEMA


@dataclass(slots=True)
class TerminalCapture:
  rows: list[dict]
  window: dict
  services: dict
  retired: list[dict]
  identity: dict
  images: dict[int, _Image]
  asymmetric: bool
  inputs: dict[str, bytes]
  case: dict


def read_terminal_capture(
  normal: Path,
  passive: Path,
  *,
  identity: dict,
  inputs: dict[str, bytes],
  case: dict,
  images: dict[int, _Image] | None = None,
  **shared,
) -> TerminalCapture:
  asymmetric = images is not None
  if images is None:
    scenario = identity["scenario"]
    image = _Image(**shared, package_hash=scenario["package_hash"], epoch=identity["program_epoch"])
    images = dict.fromkeys(scenario["pins"], image)
  n = uint(identity["scenario"], "instances")
  rows, window = read_pair(normal, passive, instances=n)
  for directory in (normal, passive):
    manifest = parse_strict((directory / "manifest.json").read_text())
    for name in ("mode", "admissions", "nonce"):
      del manifest[name]
    if canonical(manifest) != canonical(identity):
      fail("paired capture differs from independently loaded W6 plan, inputs or build")
  service_bytes = (passive / "services.json").read_bytes()
  if (normal / "services.json").read_bytes() != service_bytes:
    fail("passive observer changed the accepted service journal")
  with (passive / "retirements.jsonl").open() as stream:
    retired = [parse_strict(line) for line in stream]
  return TerminalCapture(
    rows, window, parse_strict(service_bytes.decode()), retired, identity, images, asymmetric, inputs, case
  )


def regrade_terminals(
  normal: Path,
  passive: Path,
  *,
  identity: dict,
  kernel: dict,
  progress: dict,
  text: bytes,
  base: int,
  inputs: dict[str, bytes],
  case: dict,
) -> dict:
  """Read-only replay with independently resolved inputs; never consumes report.json."""
  try:
    capture = read_terminal_capture(
      normal,
      passive,
      identity=identity,
      kernel=kernel,
      progress=progress,
      text=text,
      base=base,
      inputs=inputs,
      case=case,
    )
    return _grade(capture)
  except CaptureError:
    raise
  except (wire.WireError, CnAbiError, PackageError) as exc:
    raise CaptureError("FAIL", f"invalid closure protocol: {exc}") from exc
  except (OSError, KeyError, IndexError, TypeError, ValueError, AttributeError, StopIteration) as exc:
    raise CaptureError("INCOMPLETE", f"missing or malformed closure evidence: {exc}") from exc


def regrade_asymmetric_cancel(launch: AsymmetricLaunch, dest: Path) -> dict:
  """Grade the registered AT-02 interruption from the selected A/B releases and raw pair only."""
  from hardware.coral_nexus.verification.checkers.cu_regrade import check_admissions, check_delay_services

  plan = launch.identity["scenario"]
  target = uint(launch.inject, "ctx", 1)
  if (
    plan["schema"] != "cn_cu_asymmetric_onetile/v1"
    or plan["target"] != "cu_c2_n3"
    or plan["instances"] != 3
    or plan["mode"] != "dual"
    or plan["name"] != f"cancel{target}"
    or plan["pins"] != [0, 1]
    or len(plan["roles"]) != 2
    or plan["inject"] != launch.inject
    or launch.inject != {"mode": "dual", "trigger": "dual_mac", "ctx": target}
  ):
    fail("unapproved asymmetric cancellation schedule")
  images = {}
  for ctx, role in enumerate(plan["roles"]):
    selected = launch.programs[ctx]
    setup, kernel = selected.setup, launch.kernels[ctx]
    slot = selected.slot
    if (
      role["context"] != ctx
      or role["slot"] != slot
      or slot != ("A", "B")[ctx]
      or role["program_id"] != setup.program_id
      or role["version"] != setup.program_version
      or role["program_epoch"] != setup.program_epoch
      or role["package_hash"] != selected.image.package_hash
      or role["slot_address"] != setup.text_base
      or role["text_sha256"] != setup.text_sha256.hex()
      or role["task_pairs"] != (2, 1)[ctx]
      or kernel["setup_policy"]["task_pairs"] != role["task_pairs"]
      or kernel != selected.image.to_dict()["binding_manifest"]["kernels"][0]
      or role["progress_sha256"][slot] != kernel["cu_progress"]["sha256"]
      or launch.identity["elf_sha256"][slot] != kernel["linked_slot"]["image_sha256"]
      or operand_stream(kernel["setup_policy"])
    ):
      fail("asymmetric role differs from selected PROGRAM, policy or ELF")
    images[ctx] = _Image(
      kernel,
      launch.progress[ctx],
      selected.image.text,
      setup.text_base,
      selected.image.package_hash,
      setup.program_epoch,
    )
  capture = read_terminal_capture(
    dest / "normal",
    dest / "passive",
    identity=launch.identity,
    inputs=launch.inputs,
    case=plan,
    images=images,
  )
  check_delay_services(launch.inject, capture.services)
  check_admissions(
    launch.program, (0, 1), capture.window, capture.services, multi=True, programs=launch.programs
  )
  try:
    return _grade(capture)
  except (wire.WireError, CnAbiError, PackageError) as exc:
    raise CaptureError("FAIL", f"invalid closure protocol: {exc}") from exc


@dataclass(slots=True)
class _Frame:
  edge: int
  cycle: int
  seq: int
  fields: dict
  end: int
  data: bytearray = field(default_factory=bytearray)


def _wire(c: TerminalCapture, first: int, last: int) -> dict[str, list[_Frame]]:
  """Replay C017 per link. A header alone does not settle a read or install."""
  frames: dict[str, list[_Frame]] = defaultdict(list)
  pending: dict[tuple, tuple[_Frame, int]] = {}
  seq: Counter[tuple] = Counter()
  seen: dict[tuple, int] = {}
  lengths: dict[int, int] = {}
  previous, cycle = first - 1, 0
  for beat in events(c.services, "link"):
    link = beat["channel"], beat["direction"]
    edge, now = uint(beat, "edge"), uint(beat, "cycle")
    if (
      not first <= edge <= last
      or edge < previous
      or now < cycle
      or seen.get(link) == edge
      or (previous >= first and (edge == previous) != (now == cycle))
      or now >= c.window["group_end_cycle"]
      or type(beat["body"]) is not bool
      or beat["body"] != (link in pending)
      or link[1] not in ("G2T", "T2G")
    ):
      fail("unframed, repeated or displaced accepted link beat")
    seen[link] = previous = edge
    cycle = now
    raw = bytes.fromhex(beat["hex"])
    if link in pending:
      frame, remaining = pending[link]
      chunk = beat_payload_bytes(raw, remaining)
      frame.data.extend(chunk)
      frame.end = edge
      if len(chunk) == remaining:
        del pending[link]
      else:
        pending[link] = frame, remaining - len(chunk)
      continue
    decoded = wire.unpack(raw, port=(wire.CHANNELS.index(link[0]), wire.DIRS.index(link[1])))
    if decoded.message_seq != seq[link]:
      fail("wire sequence gap or replay")
    seq[link] += 1
    kind, fields = decoded.message, decoded.values
    frame = _Frame(edge, cycle, decoded.message_seq, fields, edge)
    frames[kind].append(frame)
    if kind == "MEM_REQ":
      if fields["mem_op"] or not fields["length"] or fields["txn_id"] in lengths:
        fail("write or duplicate read on partial workload")
      lengths[fields["txn_id"]] = fields["length"]
    elif kind == "MEM_RSP":
      size = lengths.get(fields["txn_id"])
      if not size or fields["status"] or fields["visibility"]:
        fail("unsolicited or unsuccessful MEM_RSP")
      pending[link] = frame, size
    elif kind == "PROGRAM_READ_RESP":
      if not fields["hbm_chunk_len"]:
        fail("empty PROGRAM response")
      pending[link] = frame, fields["hbm_chunk_len"]
  if pending:
    _missing("accepted response without its complete body")
  if [f.fields | {"payload_hex": f.data.hex()} for f in frames["MEM_REQ"]] != c.services["requests"]:
    fail("accepted MEM_REQ differs from Group journal")
  cancel = [{"cycle": f.cycle, "edge": f.edge, "fields": f.fields} for f in frames["CANCEL_TASK"]]
  if cancel != c.services["cancel"]["accepted"]:
    fail("wire CANCEL_TASK differs from accepted cancel journal")
  for kind in ("PHASE_SIGNAL", "RETIRE_READY", "TASK_COMPLETION"):
    actual = [e for e in c.services["task_events"] if e["type"] == kind]
    if len(actual) != len(frames[kind]) or any(
      f.fields != j["fields"] or not f.cycle <= uint(j, "cycle") < c.window["group_end_cycle"]
      for f, j in zip(frames[kind], actual, strict=True)
    ):
      fail(f"wire {kind} differs from Task service journal")
  if len(c.services["task_events"]) != sum(
    len(frames[k]) for k in ("PHASE_SIGNAL", "RETIRE_READY", "TASK_COMPLETION")
  ):
    fail("unknown Task event")
  return frames


def _closure(c: TerminalCapture, frames: dict, count: int) -> None:
  s = c.services
  status = c.window["status"]["0"]
  if (
    s["status"] != c.window["status"]
    or s["cycles"] != c.window["group_end_cycle"]
    or any(
      uint(status, k)
      for k in (
        "fatal_code",
        "proto_err",
        "message_seq_gap_seen",
        "accepted_but_unreturned_credit",
        "staged_pending",
      )
    )
    or not uint(status, "setup_total")
    or status["setup_total"] != status["setup_committed"]
    or uint(status, "retire_records") != len(c.retired)
    or uint(s, "retirements") != len(c.retired)
    or any(
      s[k] is not True
      for k in ("credit_closed", "seq_closed", "staged_clear", "group_faulted", "reset_done")
    )
    or s["poisoned_reason"] is not None
    or uint(s, "t2g_seq_gap_seen")
    or s["unclosed"] != []
    or s["residual_pending"] != []
    or c.window["outputs"] != {}
    or c.window["flags"] != []
    or canonical(s["credits"]) != canonical(ChannelCreditLedger().snapshot())
  ):
    fail("open or inconsistent ABI, credit, retirement or Group window")
  final = s["capacity"]["closed"]
  admission, retirement = s["admission_stats"], s["retirement"]
  if (
    final["holders"] != []
    or final.get("waiters", []) != []
    or s["capacity"].get("rolled_back", []) != []
    or uint(final, "used_pairs")
    or uint(final, "used_terminals")
    or uint(final, "reserves") != count
    or uint(final, "releases") != count
    or uint(s["program"], "releases") != count
    or uint(admission, "tickets_cancelled") != count
    or uint(admission, "tickets_compensated")
    or uint(admission, "tickets_faulted")
    or uint(retirement, "pending")
    or any(retirement["phases"].values())
    or any(
      uint(admission, k) != count
      for k in ("tickets_accepted", "tickets_completed", "program_references_released")
    )
    or any(
      uint(retirement["stats"], k) != count
      for k in ("retire_ready", "retire_authorized", "task_completions")
    )
    or any(uint(retirement["stats"], k) for k in ("retire_stale", "retire_invalid", "retire_duplicate"))
  ):
    fail("outstanding or unbalanced W1, PROGRAM or retirement credits")
  mem = s["native_services"]
  link = mem["links"]["0"]
  requests = frames["MEM_REQ"]
  if (
    not requests
    or mem["deferred"] != []
    or mem["faults"] != {}
    or set(mem["links"]) != {"0"}
    or uint(link, "terminal_refs_outstanding")
    or uint(link, "fault_answers_owed")
    or any(
      uint(mem["stats"], k)
      for k in ("mem_req_faulted", "deferred_expired", "protocol_faults", "program_rejected")
    )
    or any(uint(mem["stats"], k) != len(requests) for k in ("mem_req_served", "terminal_acks"))
    or any(uint(link["stats"], k) != len(requests) for k in ("requests_accepted", "terminal_acks"))
    or uint(link["stats"], "bytes_written")
    or uint(link["stats"], "bytes_read") != sum(r.fields["length"] for r in requests)
  ):
    fail("unbalanced native MEMORY services")
  run = _one(frames["RUN_BEGIN"], "RUN_BEGIN").fields["run_generation"]
  phases = wire.ENUMS["reset_phase"]
  reqs, acks = frames["RESET_PHASE_REQ"], frames["RESET_PHASE_ACK"]
  if len(reqs) != len(phases) or len(acks) != len(phases):
    _missing("incomplete Group reset handshake")
  previous = 0
  for phase, req, ack in zip(phases, reqs, acks, strict=True):
    expected = {"phase": phase, "run_generation": run}
    mask = DRAIN_EVIDENCE_FULL_MASK if phase == "DRAIN" else 0
    if (
      not previous < req.edge < ack.edge
      or req.fields != expected
      or ack.fields != expected | {"evidence_mask": mask, "pending_to_reset": 0}
    ):
      fail("wrong reset order, generation, pending event or DRAIN evidence")
    previous = ack.edge


def _install(image: _Image, frames: dict) -> tuple[int, _Frame, dict]:
  """Authenticate every accepted chunk against this image, even when two ELFs share text."""
  ready = _one(frames["PROGRAM_READY"], "PROGRAM_READY")
  program = {
    "program_id": image.kernel["linked_slot"]["program_id"],
    "version": image.kernel["kernel_version"],
    "package_hash": bytes.fromhex(image.package_hash),
    "program_epoch": image.epoch,
  }
  install = _one(frames["PROGRAM_INSTALL"], "PROGRAM_INSTALL")
  ack = _one(frames["PROGRAM_INSTALL_ACK"], "PROGRAM_INSTALL_ACK")
  digest = hashlib.sha256(image.text).digest()
  if (
    digest.hex() != image.progress["text_sha256"]
    or image.base != image.kernel["linked_slot"]["text_base"]
    or report_digest(image.progress) != image.kernel["cu_progress"]["sha256"]
    or image.kernel["linked_slot"]["text_bytes"] != len(image.text)
    or image.kernel["cu_progress"]["version"] != image.progress["version"]
    or install.fields != program | {"slot": image.base}
    or ack.fields != program | {"measured_hash": digest, "installed_len": len(image.text)}
    or any(ready.fields[k] != value for k, value in program.items())
    or ack.edge >= ready.edge
  ):
    fail("PROGRAM epoch, bytes or Loader provenance mismatch")
  previous, offset = install.edge, 0
  for req, resp in zip(frames["PROGRAM_READ_REQ"], frames["PROGRAM_READ_RESP"], strict=True):
    if (
      not previous < req.edge < resp.edge
      or req.fields != program
      or resp.fields != program | {"hbm_chunk_len": len(resp.data)}
      or resp.data != memoryview(image.text)[offset : offset + len(resp.data)]
    ):
      fail("PROGRAM body differs from loaded ELF")
    offset += len(resp.data)
    previous = resp.end
  if offset != len(image.text) or previous >= ack.edge:
    _missing("PROGRAM install lacks complete accepted payload")
  return install.edge, ready, program


def _admission(c: TerminalCapture, frames: dict, tasks: dict[int, dict]) -> None:
  """Rebuild W1 authority from PROGRAM, immutable bindings, FINAL and arena update."""
  scenario = c.identity["scenario"]
  # U4/Q4 can share one install. AT-02 has two images on the same link:
  # partition by package and then check every field of the complete key.
  images = {image.package_hash: image for image in c.images.values()}
  streams: dict[str, dict[str, list[_Frame]]] = {key: defaultdict(list) for key in images}
  for kind in (
    "PROGRAM_INSTALL", "PROGRAM_INSTALL_ACK", "PROGRAM_READY", "PROGRAM_READ_REQ", "PROGRAM_READ_RESP"
  ):
    for frame in frames[kind]:
      key = frame.fields["package_hash"].hex()
      if key not in streams:
        fail("PROGRAM traffic for an unselected release")
      streams[key][kind].append(frame)
  installs = {key: _install(image, streams[key]) for key, image in images.items()}
  if c.asymmetric:
    # W5 install_service allocates handle_ctr on each successful cold
    # commit, before ACK. The order is the wire order, not the Context ID.
    for handle, ack in enumerate(frames["PROGRAM_INSTALL_ACK"]):
      _, ready, _ = installs[ack.fields["package_hash"].hex()]
      if ready.fields["local_handle"] != handle:
        fail("PROGRAM_READY did not echo its own cold installation handle")
  count = len(tasks)
  cap = c.services["capacity"]
  holders = cap["admitted"][-1]["holders"]
  pins = c.services["program"]["admitted"]
  backing = events(c.services, "private_l2")
  authorized = {
    (ctx, t["owner"]["ctx_generation"], b["binding_id"], b["binding_generation"])
    for ctx, t in tasks.items()
    for b in t["bindings"]
  }
  if (
    len(backing) != len(authorized)
    or len({b["backing_id"] for b in backing}) != len(backing)
    or any(not b["backing_id"] or not b["allocation_id"] for b in backing)
    or {(b["ctx_slot"], b["ctx_generation"], b["binding_id"], b["generation"]) for b in backing}
    != authorized
  ):
    fail("aliased private backing or wrong W1 binding generation")
  if (
    any(
      len(seq) != count
      for seq in (cap["admitted"], holders, pins, frames["TASK_BIND"], frames["TASK_COMMIT_FINAL"])
    )
    or len(frames["TASK_BIND_DESC"]) != sum(len(t["bindings"]) for t in tasks.values())
    or len({h["txn_id"] for h in holders}) != count
  ):
    fail("W1 reservation or FINAL coverage mismatch")
  budget = CuCapacity.for_target(bytes.fromhex(next(iter(images.values())).policy["target_sha256"]))
  admitted = {h["txn_id"]: h for h in holders}
  # T010 predates the waiter projection. Never accept a partial projection
  # or discard a waiter from a current W1 snapshot.
  with_waiters = any(image.r5 for image in images.values()) or any(
    "waiters" in live for live in (*cap["admitted"], cap["closed"])
  )
  for live in (*cap["admitted"], cap["closed"]):
    if (
      uint(live, "tile_id")
      or any(live["target_sha256"] != image.policy["target_sha256"] for image in images.values())
      or (with_waiters and live.get("waiters") != [])
      or uint(live, "pair_capacity") != budget.pair_capacity
      or budget.pair_capacity != scenario["instances"]
      or uint(live, "task_limit") != budget.task_limit
      or uint(live, "terminal_capacity") != budget.terminal_capacity
      or uint(live, "used_pairs") != sum(uint(h, "pairs") for h in live["holders"])
      or uint(live, "used_terminals") != sum(uint(h, "terminal_records") for h in live["holders"])
      or live["used_pairs"] > budget.pair_capacity
      or live["used_terminals"] > budget.terminal_capacity
    ):
      fail("unfunded or inconsistent W1 budget, terminal credit or residual waiter")
  accepted = set()
  for task, live in zip(tasks.values(), cap["admitted"], strict=True):
    accepted.add(owner_key(task["owner"]))
    funded = live["holders"]
    if (
      uint(live, "reserves") != len(funded)
      or uint(live, "releases")
      or len({h["txn_id"] for h in funded}) != len(funded)
      or not accepted <= {owner_key(h["owner"]) for h in funded if h["state"] == "accepted"}
      or any(
        admitted.get(uint(h, "txn_id")) != h | {"state": "accepted"}
        or (h["terminal_records"], uint(h, "am_payload_bytes")) != budget.charges(h["pairs"])
        for h in funded
      )
    ):
      fail("missing or misattributed W1 reservation or terminal credit")

  def accepted_ack(txn: int, kind: str) -> _Frame:
    ack = _one(
      [f for f in frames["ACK"] if f.fields["txn_id"] == txn and f.fields["ack_for_message_type"] == kind],
      f"{kind} ACK",
    )
    if ack.fields["outcome"] != "ACCEPTED":
      fail(f"unaccepted {kind} at W1")
    return ack

  # BIND need not wait for READY. Each cold install must follow its own
  # first accepted BIND, and each FINAL must follow that image's READY.
  first_bind_ack: dict[str, int] = {}
  for slot, task in tasks.items():
    image = c.images[slot]
    key, policy = image.package_hash, image.policy
    _, ready, program = installs[key]
    owner = task["owner"]
    ctx = _context(owner)
    holder = _one([h for h in holders if h["owner"] == owner], "admitted holder")
    pin = _one([p for p in pins if p["owner"] == owner], "PROGRAM pin")
    txn = holder["txn_id"]
    ticket = ctx | {"txn_id": txn}
    bind = _one([f for f in frames["TASK_BIND"] if f.fields["txn_id"] == txn], "TASK_BIND")
    final = _one([f for f in frames["TASK_COMMIT_FINAL"] if f.fields["txn_id"] == txn], "FINAL")
    bound = accepted_ack(txn, "TASK_BIND")
    ack = accepted_ack(txn, "TASK_COMMIT_FINAL")
    first_bind_ack[key] = min(first_bind_ack.get(key, bound.edge), bound.edge)
    arena = _one(
      [
        f
        for f in frames["RESOURCE_UPDATE"]
        if f.fields["ctx_slot"] == ctx["ctx_slot"] and f.fields["arena_alloc_gen"]
      ],
      "committed Arena",
    )
    descs = [f for f in frames["TASK_BIND_DESC"] if f.fields["txn_id"] == txn]
    if (
      holder["pairs"] != policy["task_pairs"]
      or holder["package_hash"] != key
      or holder["state"] != "accepted"
      or pin["slot_address"] != image.base
      or any(holder[k] != program[k] for k in ("program_id", "version", "program_epoch"))
      or pin["ready_seq"] != ready.seq
      or pin["epoch"] != program["program_epoch"]
      or pin["bytes_served"] != len(image.text)
      or not 1 <= uint(pin, "refs") <= (1 if c.asymmetric else count)
      or len(task["bindings"]) != len(policy["bindings"])
      or [f.fields for f in descs] != [ticket | b for b in task["bindings"]]
      or bind.fields != ticket | program | {"desc_count": len(descs)}
      or final.fields != ticket | owner["task_key"]
      or not bind.edge < bound.edge < final.edge < ack.edge
      or ready.edge >= final.edge
      or descs[-1].edge >= bind.edge
      or arena.edge <= final.edge
      or arena.fields
      != ctx
      | {"tile_id": 0, "version": arena.fields["version"], "arena_alloc_gen": task["frame_generation"]}
    ):
      fail("W1 owner, descriptor, pin or admitted generation mismatch")
  if any(first_bind_ack[key] >= install[0] for key, install in installs.items()):
    fail("cold PROGRAM install before first accepted TASK_BIND")


def _memory(c: TerminalCapture, frames: dict, task: dict, moves: list[dict]) -> None:
  ctx = task["owner"]["ctx_slot"]
  requests = [f for f in frames["MEM_REQ"] if f.fields["ctx_slot"] == ctx]
  _pair_requests(moves, task, {}, [f.fields | {"payload_hex": ""} for f in requests])
  by_id = {r.fields["txn_id"]: r for r in requests}
  for move in moves:
    source = c.inputs[global_name(ctx, move["name"])]
    for leg in move["legs"]:
      txn = leg["segment"]
      request = by_id[txn]
      response = _one([r for r in frames["MEM_RSP"] if r.fields["txn_id"] == txn], "MEM_RSP")
      ack = _one([r for r in frames["TERMINAL_ACK"] if r.fields["txn_id"] == txn], "segment ACK")
      isolated = "isolated" in leg
      start = leg["l2_offset"]
      if (
        not leg["remote_req"] <= request.edge < response.edge <= response.end <= leg["remote_rsp"]
        or not leg["remote_rsp"] < leg["isolated" if isolated else "remote_ack"] <= ack.edge
        or response.fields["binding_generation"] != move["binding_generation"]
        or response.fields["slice_id"]
        or response.data != memoryview(source)[start : start + leg["length"]]
        or ack.fields
        != {
          "txn_id": txn,
          "slice_id": 0,
          "slice_count": 1,
          "final_state": "ISOLATED" if isolated else "COMPLETED",
        }
      ):
        fail("wrong wire response, payload, isolation or segment acknowledgement")


class _Program:
  """Resolve the prefix by the audited loop map, including accepted but unretired parents."""

  def __init__(self, c: TerminalCapture, trace: _Trace, tasks: dict, reports: dict):
    self.images = c.images
    # Each owner's sequence is relative to its selected ELF and audited loops.
    self._pcs = {ctx: _pcs(img.text, img.progress["loops"]) for ctx, img in c.images.items()}
    self.offsets: dict[int, list[int]] = {ctx: [] for ctx in tasks}
    self.retired: dict[tuple[int, int], int] = {}
    self.forms: dict[str, list[tuple[int, int]]] = defaultdict(list)
    self.flags = dict.fromkeys(tasks, 0)
    self.mac_flags: dict[tuple[int, int], int] = {}
    self.tn: dict[tuple[int, int], int] = {}
    self.tss: dict[tuple[int, int], int] = {}
    registers = {ctx: [0] * 32 for ctx in tasks}
    width = dict.fromkeys(tasks, 0)
    identity = hashlib.sha256()
    self.trigger = None
    trigger = c.case["inject"]["trigger"]
    seen = set()
    previous = (trace.first, -1)
    next_seq: Counter[int] = Counter()
    for row in c.retired:
      edge, lane = uint(row, "edge_ordinal"), uint(row, "lane", 4)
      words = row["words"]
      if (
        uint(row, "tile")
        or (edge, lane) <= previous
        or edge > trace.last
        or len(words) != len(CN_RETIRE_WORD_NAMES)
        or any(type(w) is not int or not 0 <= w < 1 << 32 for w in words)
      ):
        fail("invalid native retirement or edge/lane order")
      previous = edge, lane
      r = dict(zip(CN_RETIRE_WORD_NAMES, words, strict=True))
      ctx, seq = r["ctx_slot"], r["op_seq"]
      word = self.word(ctx, seq)
      form = _form(word, multi=True)
      if (
        ctx not in tasks
        or seq != next_seq[ctx]
        or r["ctx_generation"] != tasks[ctx]["owner"]["ctx_generation"]
        or not reports[ctx]["start"] < edge < trace.freeze[ctx]
        or r["subop_id"]
        or r["pc"] != self.images[ctx].base + self.offsets[ctx][seq]
        or r["instruction"] != word
        or form == "nexus.task.ret"
        or (r["trap"]
        and not (trigger == "stale_a2" and form == "nexus.cu.action.submit"))
      ):
        fail("partial retirement differs from admitted ELF, owner or instruction order")
      self.retired[ctx, seq] = edge
      next_seq[ctx] += 1
      identity.update(struct.pack("<7I", 0, *words[:6]))
      value = registers[ctx][(word >> 15) & 31]
      if form == "msettn":
        width[ctx] = value
      if form in _PARENTS:
        self.tn[ctx, seq] = width[ctx]
        if form == "vtmv.v.t":
          self.tss[ctx, seq] = value
      if 0 < r["raw_debug_idx"] < 32:
        registers[ctx][r["raw_debug_idx"]] = r["scalar_data_low32"]
      if uint(r, "flags_valid", 1):
        delta = uint(r, "fflags", 5)
        self.flags[ctx] = delta if r["replace_fflags"] else self.flags[ctx] | delta
        if form == "vtfmm.alt.tvv":
          self.mac_flags[ctx, seq] = delta
        elif self.images[ctx].r5 and delta and form != "vfncvtbf16.f.f.w":
          fail("unattributed R5 retirement flag delta")
      if self.images[ctx].r5 and any(
        uint(r, k, 1) for k in ("replace_fflags", "replace_vxsat", "vxsat", "commits_frm")
      ):
        fail("unexpected R5 retirement CSR side effect")
      if form is not None:
        self.forms[form].append((ctx, seq))
      if self.trigger is None and trigger != "stale_a2":
        if form == ("vtmv.v.t" if trigger == "first_vtmv" else "vtfmm.alt.tvv"):
          seen.add(ctx)
          if seen == tasks.keys():
            self.trigger = row
    if next_seq.keys() != tasks.keys():
      _missing("missing native instruction prefix")
    if identity.hexdigest() != c.services["retirement_identity_sha256"]:
      fail("partial retirement identity differs from captured service window")

  def word(self, ctx: int, seq: int) -> int:
    if ctx not in self.images:
      fail("operation outside admitted PROGRAM owners")
    offsets = self.offsets[ctx]
    while seq >= len(offsets):
      pc = next(self._pcs[ctx], None)
      if pc is None:
        fail("operation outside audited ELF")
      offsets.append(pc)
    if seq < 0:
      fail("operation outside audited ELF")
    return struct.unpack_from("<I", self.images[ctx].text, offsets[seq])[0]

  def action(self, ctx: int, seq: int, kind: str) -> int:
    word = self.word(ctx, seq)
    if _form(word, multi=True) != kind:
      fail(f"expected {kind} at accepted op_seq={seq}")
    return (word >> 15) & 31


def _stimulus(c: TerminalCapture, frames: dict, program: _Program, reports: dict, facts: dict) -> int:
  """Bind the trigger to a real retiring instruction or rejected A2 descriptor."""
  cfg, s = c.case["inject"], c.services
  ctx = cfg["ctx"]
  target, cancel = reports[ctx], s["cancel"]
  ring = _one(s["faults"], "Group fault ring record")
  expected_faults = 0 if c.asymmetric else c.case["expect"]["native"]["fault_reports"]
  if len(frames["FAULT_REPORT"]) != expected_faults:
    fail("wrong number of accepted FAULT_REPORT messages")
  cancels = frames["CANCEL_TASK"]
  if len(cancels) != len(reports):
    fail("missing or additional owner cancellation")
  if len({f.fields["ctx_slot"] for f in cancels}) != len(cancels):
    fail("duplicate CANCEL_TASK")
  for f in cancels:
    owner = reports[f.fields["ctx_slot"]]["owner"]
    if f.fields != owner["task_key"] | _context(owner):
      fail("CANCEL_TASK for a different owner")
  if cfg["trigger"] == "stale_a2":
    action = operand_moves(c.images[ctx].policy)[2][0]
    fault = _one([h for h in facts["helpers"] if h["stage"] == "fault"], "descriptor fault")
    frame = _one(frames["FAULT_REPORT"], "wire FAULT_REPORT")
    r = frame.fields
    if (
      fault["owner"] != target["owner"]
      or fault["action"] != action
      or c.identity["scenario"]["inject"]["action"] != action
      or program.action(ctx, fault["op_seq"], "nexus.cu.action.submit") != action
      or any(a["action"] == action for a in facts["actions"])
      or r["code"] != "INVALID_DESCRIPTOR"
      or r["op_seq"] != fault["op_seq"]
      or r["tile_id"] != 0
      or r["ctx_slot"] != ctx
      or r["ctx_generation"] != target["owner"]["ctx_generation"]
      or fault["edge"] > min(frame.edge, target["abort"])
      or cancel["trigger"] is not None
      or cancel["issued_cycle"] is not None
      or any(
        ring[k] != r[v]
        for k, v in (
          ("code", "code"),
          ("severity", "severity"),
          ("source", "source_id"),
          ("engine_id", "engine_id"),
          ("tile_id", "tile_id"),
          ("context_id", "ctx_slot"),
          ("aux0", "op_seq"),
          ("aux1", "ctx_generation"),
        )
      )
    ):
      fail("fault did not originate from the rejected A2 helper")
    return fault["edge"]
  if (
    program.trigger is None
    or cancel["trigger"] != program.trigger
    or not cancels
    or cancels[0].fields["ctx_slot"] != ctx
    or not program.trigger["edge_ordinal"] < cancels[0].edge <= target["abort"]
    or uint(cancel, "issued_cycle") >= cancels[0].cycle
    or ring["code"] != "ENGINE_INTERNAL_FAULT"
    or ring["tile_id"] != -1
    or frames["RESET_PHASE_REQ"][0].edge <= target["task_completion"]
  ):
    fail("missing or wrong retirement trigger, owner cancel or Group fail-stop")
  anchor = program.trigger["edge_ordinal"]
  if any((b["edge"] <= anchor) != (b["cycle"] <= cancel["issued_cycle"]) for b in s["link"]):
    fail("cancel issue cycle contradicts the retirement trigger")
  if any(
    not f.edge <= reports[slot]["abort"] <= reports[slot]["freeze"]
    for f in cancels
    for slot in (f.fields["ctx_slot"],)
  ):
    fail("cancellation did not follow owner-local Group fail-stop")
  return anchor


def _actions(
  c: TerminalCapture, trace: _Trace, program: _Program, facts: dict, tasks: dict, reports: dict
) -> dict[int, Chain]:
  n = c.identity["scenario"]["instances"]
  counts: Counter[tuple] = Counter()
  actions: dict[int, dict] = {}
  by_seq: dict[tuple[int, int], dict] = {}
  chains: dict[int, Chain] = {}
  ordinals = {
    ctx: [i for i, a in enumerate(img.policy["actions"]) if a["kind"] == "chain"]
    for ctx, img in c.images.items()
  }
  grants: dict[int, PhaseGrant] = {}
  for a in facts["actions"]:
    owner = a["owner"]
    ctx, tag, seq = owner["ctx_slot"], a["move_key"], a["op_seq"]
    image = c.images[ctx]
    policy = image.policy
    idx = program.action(ctx, seq, "nexus.cu.action.submit")
    rule = policy["actions"][idx]
    slot = str(rule["event"])
    counts[ctx, slot] += 1
    if (
      tag != len(actions)
      or (ctx, seq) in by_seq
      or a["action"] != idx
      or a["stage"] != _ACTION[rule["kind"]]
      or a["logical_slot"] != rule["event"]
      or a["incarnation"] != counts[ctx, slot]
      or a["incarnation"] > image.progress["event_incarnations"][slot]
      or not reports[ctx]["start"] < a["accepted"] < trace.freeze[ctx]
      or a["accepted"] > program.retired.get((ctx, seq), trace.freeze[ctx])
      or a["published"] >= reports[ctx]["drain"]
    ):
      fail("unauthorized action, event incarnation or post-cancel issue")
    actions[tag] = by_seq[ctx, seq] = a
    if rule["kind"] == "move":
      view = tasks[ctx]["bindings"][rule["binding"]]
      if (
        not a["inbound"]
        or rule["direction"] != "l2_to_frame"
        or rule["carrier"] != "static_index"
        or a["binding"] != view["binding_id"]
        or a["binding_generation"] != view["binding_generation"]
        or a["length"] != rule["byte_length"]
        or a["frame_offset"] != rule["frame_offset"]
        or a["l2_offset"] != rule["l2_offset"]
        or a["terminal"] is None
      ):
        fail("partial move does not match sealed input binding and extent")
      a["name"] = policy["bindings"][rule["binding"]]["name"]
    elif rule["kind"] == "phase":
      mapping, demand = a["mapping"], rule["instances"]
      if (
        ctx in grants
        or len(mapping) != 2
        or demand != policy["task_pairs"]
        or not 1 <= demand <= min(2, n - 1)
        or a["program_epoch"] != image.epoch
        or uint(a, "grant_generation") != tag + 1
        or a["terminal_state"] != "done"
        or any(
          type(m) is not int or not 0 <= m < 1 << n or m.bit_count() != int(i < demand)
          for i, m in enumerate(mapping)
        )
        or mapping[0] & mapping[1]
      ):
        fail("wrong physical phase grant or epoch")
      routes = tuple(m.bit_length() - 1 for m in mapping[:demand])
      grants[ctx] = PhaseGrant(
        TaskKey(**owner["task_key"]),
        ContextKey(0, ctx, owner["ctx_generation"]),
        a["program_epoch"],
        tag + 1,
        routes,
      )
      reports[ctx]["phase"] = a
    else:
      grant = grants[ctx]
      ordinal, bank, physical_slot = ordinals[ctx].index(idx), rule["bank"], rule["logical_slot"]
      if (
        uint(a, "logical_chain") != ordinal
        or uint(a, "slot_mask") != 1 << (2 * bank + physical_slot)
        or a["grant_generation"] != grant.phase_generation
        or reports[ctx]["phase"]["published"] >= a["accepted"]
        or any(ch.binding.grant == grant and ch.binding.chain == ordinal for ch in chains.values())
      ):
        fail("chain not covered by its own grant and logical bank")
      binding = ChainBinding(
        grant, ordinal, a["incarnation"], physical_slot, bank, grant.instances[physical_slot]
      )
      chains[tag] = Chain(binding, a)
  rejected = {(h["owner"]["ctx_slot"], h["op_seq"]) for h in facts["helpers"] if h["stage"] == "fault"}
  if grants.keys() != tasks.keys() or any(
    seq not in by_seq and seq not in rejected for seq in program.forms["nexus.cu.action.submit"]
  ):
    _missing("missing phase or retired descriptor acceptance")
  return chains


def _parent(
  e: dict, edge: int, c: TerminalCapture, program: _Program, trace: _Trace, chain: Chain
) -> Parent:
  """Authorization comes from the adjacent selector in the audited dynamic ELF."""
  tag = uint(e, "tag")
  ctx, gen, seq = _tag_key(tag)
  binding = chain.binding
  op = program.action(ctx, seq - 1, "nexus.cu.chain.select")
  image = c.images[ctx]
  operation = image.policy["operations"][op]
  step = operation["step"]
  # cu_tile_issue zero-extends the v3 operation row into cu_parent_route.
  # A v2 selector, including group zero, must have its own static field.
  group = 0 if image.r5 else uint(operation, "operand_group", 1)
  word = program.word(ctx, seq)
  offset = program.offsets[ctx][seq]
  audit = [r for r in image.progress["matrix_parents"] if r["operation"] == op and r["pc"] == offset]
  widths = {r["tn"] for r in audit}
  if (
    gen != binding.grant.context.ctx_generation
    or ctx != binding.grant.context.ctx_slot
    or uint(e, "ctx_slot", 1) != ctx
    or uint(e, "instance_mask", 4) != 1 << binding.instance
    or uint(e, "am_bank", 1) != binding.bank
    or uint(e, "class", 4) != _CLASS[step]
    or uint(e, "operation", 5) != op
    or uint(e, "operand_group", 1) != group
    or not operation["pc_begin"] <= offset < operation["pc_end"]
    or uint(e, "pc", 32) != image.base + offset
    or not uint(e, "armed", 1)
    or operation["chain"] != binding.chain
    or _PARENTS.get(_form(word, multi=True) or "") != step
    or not chain.entry["accepted"] < edge < min(chain.ended, trace.freeze[ctx])
    or edge > program.retired.get((ctx, seq), trace.last)
    or not audit
    or len({r["mt"] for r in audit}) != 1
  ):
    fail("unauthorized E2 generation, chain, operation or route")
  tn = program.tn.get((ctx, seq))
  if tn is None:
    tn = _one(list(widths), "unretired parent extent")
  if tn not in widths:
    fail("parent extent outside loaded audit")
  # The ELF names a logical mt; the bank-selected physical PE index is
  # validated separately in _compute. Two resident banks can both name mt0.
  matrix = MatrixParent(
    binding, seq, offset, step, operation["mode"], audit[0]["mt"], tn=tn if image.r5 else None
  )
  parent = Parent(
    matrix,
    op,
    group,
    tn,
    e["pc"],
    program.retired.get((ctx, seq), 0),
    tag,
    accepted=edge,
  )
  chain.parents.append(parent)
  return parent


def _mode(e: dict, edge: int, parent: Parent, program: _Program) -> None:
  matrix = parent.matrix
  ctx, seq = matrix.binding.grant.context.ctx_slot, matrix.op_seq
  if (
    parent.checked
    or edge <= parent.accepted
    or e["ctx_slot"] != ctx
    or e["pc"] != parent.pc
    or uint(e, "class", 4) != _CLASS[matrix.step]
    or uint(e, "mt_index", 4) != matrix.mt
    or _modes().get((uint(e, "mtype", 32), uint(e, "vtype", 32))) != matrix.mode
  ):
    fail("wrong, repeated or cross-owner parent mode")
  if matrix.step == "drain":
    tss = uint(e, "drain_row", 32)
    mt, row = decode_tss(tss)
    if mt != matrix.mt or tss != program.tss.get((ctx, seq), tss):
      fail("VTMV drain row differs from accepted parent")
    parent.matrix = MatrixParent(
      matrix.binding, seq, matrix.pc, matrix.step, matrix.mode, mt, row, matrix.tn
    )
  if uint(e, "accepted", 1):
    parent.checked = edge


@dataclass
class _ClosingPipe(_Instance):
  held_row: int | None = None
  no_write: set[tuple[int, int]] = field(default_factory=set)

  def readout(self, row: dict, frozen: bool, tags: dict[int, Parent], counts: Counts) -> None:
    """Replay MT priority from the previous edge's FIFO head and word prefixes."""
    chain = self.draining
    target = self.held_row
    if chain is not None and target is None:
      if self.requests:
        tag, child, _, _ = self.requests[0]
        parent = tags[tag]
        r = parent.matrix.drain_row
        if (tag, child) not in self.no_write:
          if r is None or parent.matrix.binding != chain.binding:
            fail("foreign readout request")
          if len(chain.drain_words[r]) < 4 * (child + 1):
            target = r
      # Cancel fences speculative reads, not an already stalled MT word
      # or the remaining words of a child accepted before the freeze.
      if target is None and not frozen:
        target = next((r for r, words in enumerate(chain.drain_words) if len(words) < 8), None)
    if bool(row["d_valid"]) != (target is not None):
      fail("missing owed D request or speculative read after cancellation")
    if row["D"]:
      word = row["D"][0]
      if chain is None or word["row"] != target:
        fail("D response bypassed a held or earlier read")
      self.word(row["edge"], word, chain)
      counts.add("d_fires")
      target = None
    self.held_row = target


def _after_cancel(edge: int, pipe: _ClosingPipe, items: list[dict], tags: dict[int, Parent]) -> None:
  """Canceled VMERT drains a FIFO, but is NOT a tracker settle or architectural delivery.

  Canceled drain children still return their exact ROB identity, even when
  the payload has become an isolated no-write response.
  """
  response_due = pipe.holding
  for item in items:
    tag = uint(item, "tag")
    parent = tags.get(tag)
    stage = item["stage"]
    if not parent or parent.matrix.binding.chain not in pipe.chains or not parent.checked:
      fail("unowned response while canceling")
    chain = pipe.chains[parent.matrix.binding.chain]
    if chain.binding != parent.matrix.binding or edge >= chain.ended:
      fail("late response on another instance or closed chain")
    if stage == "rs_pop":
      child = uint(item, "child", 2)
      if (
        not pipe.rs
        or pipe.rs.popleft() != (tag, child)
        or child != parent.popped
        or item["move_key"] != chain.entry["move_key"]
        or item["am_bank"] != chain.binding.bank
      ):
        fail("canceled RS dequeue lost its parent")
      parent.popped += 1
      if parent.matrix.step == "drain":
        if (
          pipe.requests
          or pipe.held_row is not None
          or uint(item, "row", 8) != parent.matrix.drain_row
          or uint(item, "rob_key", 32) & 1 != tag & 1
        ):
          fail("cancel bypassed a live readout request")
        pipe.no_write.add((tag, child))
        pipe.requests.append((tag, child, uint(item, "rob_key", 32), edge))
    elif stage in ("drain", "drain_hold", "writeback"):
      writing = stage == "writeback"
      queue = pipe.drain if writing else pipe.requests
      child = parent.written if writing else uint(item, "child", 2)
      key = uint(item, "rob_key", 32)
      if (
        not queue
        or queue[0][:3] != (tag, child, key)
        or queue[0][3] >= edge
        or parent.matrix.step != "drain"
        or (not writing
        and item["last"] != int(child == 3))
      ):
        fail("canceled drain or writeback lost its original response key")
      if not writing:
        response_due = False
      if (tag, child) not in pipe.no_write:
        pipe._response(edge, item, chain, parent)
        continue
      if uint(item, "write", 1):
        fail("isolated RS child attempted to write")
      _words(item, "data", (0, 0, 0, 0))
      if not writing:
        pipe.holding = stage == "drain_hold"
      if stage != "drain_hold":
        queue.popleft()
        if writing:
          pipe.no_write.remove((tag, child))
          parent.written += 1
        else:
          pipe.drain.append((tag, child, key, edge))
    elif stage == "vmert":
      if not pipe.awaiting_vmert or pipe.awaiting_vmert.popleft() != tag:
        fail("unmatched canceled VMERT")
    elif stage == "retire":
      if not pipe.vmert or pipe.vmert.popleft() != tag:
        fail("unmatched canceled serializer entry")
    elif stage == "fpexp":
      if item["ctx_slot"] != tag & 1 or parent.matrix.step != "mac":
        fail("unowned canceled PE result")
    else:
      fail("new dispatch, flag delivery or commit after cancel")
  if response_due:
    fail("held drain response disappeared during cancel")


def _operands(
  c: TerminalCapture,
  row: dict,
  tile: dict,
  ctx: int,
  phase: dict,
  moves: dict,
  tags: dict,
  pending: dict,
  pairs: tuple,
  freeze: int,
  counts: Counts,
) -> None:
  edge, instance = tile["edge"], row["instance"]
  for item in (*row["L"], *row["operand"]):
    stage = item.get("stage", "L")
    block = uint(item, "block", 6)
    if (
      not pairs
      or item.keys() != _FIELDS.get(stage)
      or item["ctx_slot"] != ctx
      or item["ctx_generation"] != phase["owner"]["ctx_generation"]
      or item["phase_generation"] != phase["grant_generation"]
      or item["operand_group"] != block % 2
      or block >= len(pairs)
      or edge >= freeze
    ):
      fail("unowned, canceled or stale operand")
    if stage in ("fill", "L"):
      side, index = uint(item, "side", 1), uint(item, "row", 5)
      move = moves[ctx, pairs[block][side]]
      if item["move_key"] != move["move_key"] or move["published"] >= edge:
        fail("operand from wrong input transaction")
      start = move["l2_offset"] + index * _LINE.size
      data = _LINE.unpack_from(c.inputs[global_name(ctx, move["name"])], start)
      if stage == "fill":
        v = tile["vector"]
        if (
          instance in pending
          or v is None
          or v["stage"] != "response"
          or v["status"]
          or v["write"]
          or v["op_seq"] != item["op_seq"]
          or v["ctx_slot"] != ctx
        ):
          fail("unmatched W4 operand handoff")
        _words(item, "data", data)
        _words(v, "data", data)
        pending[instance] = (item["op_seq"], item["move_key"], index, 0)
      else:
        word = uint(item, "word", 3)
        if (
          pending.get(instance) != (item["op_seq"], item["move_key"], index, word)
          or uint(item, "valid_bytes") != 4
          or uint(item, "data", 32) != data[word]
        ):
          fail("stale or missing L beat")
        counts.add("l_fires")
        if word == len(data) - 1:
          del pending[instance]
        else:
          pending[instance] = (item["op_seq"], item["move_key"], index, word + 1)
    else:
      parent = tags.get(uint(item, "tag"))
      if (
        not parent
        or parent.matrix.step != "mac"
        or parent.matrix.binding.chain != block
        or parent.matrix.binding.instance != instance
        or not parent.checked
        or (stage == "consume"
        and parent.final_leading_strip != edge)
        or (stage == "release"
        and parent.vmert != edge)
        or (stage != "hold"
        and any(
          item[k] != moves[ctx, i]["move_key"]
          for k, i in zip(("a_move_key", "b_move_key"), pairs[block], strict=True)
        ))
      ):
        fail("operand consumer does not own both producers")


def _banks(row: dict, pipe: _Instance, ctx: int, trace: _Trace, program: _Program) -> None:
  edge, live, present = row["edge"], 0, 0
  for ch in pipe.chains.values():
    b, a = ch.binding, ch.entry
    bank = b.bank
    if present & (1 << bank):
      fail("two live chains claim the same physical AM")
    present |= 1 << bank
    if ch.parents and ch.parents[0].popped and edge <= a["published"]:
      live |= 1 << bank
    state = row["chains"][bank]
    sf = ch.ended
    normal_end = edge == sf and sf < trace.freeze[ctx]
    if (
      not isinstance(state, dict)
      or state.keys() != (_BANK | {"op_seq"} if normal_end else _BANK)
      or uint(state, "logical_chain") != b.chain
      or uint(state, "am_bank") != bank
      or uint(state, "move_key") != a["move_key"]
      or bool(uint(state, "end", 1)) != normal_end
      or uint(state, "closing", 1) != int(edge > sf)
      or uint(state, "terminal_ack", 1) != int(edge == a["published"])
      or uint(state, "published", 1) != int(edge > a["published"])
      or bool(uint(state, "settled", 1)) != bool(trace.state(ctx, edge)["flags"] & _ENGINE_CLOSED)
    ):
      fail("physical chain, AM or reliable terminal lifetime mismatch")
    if normal_end and (
      program.action(ctx, state["op_seq"], "nexus.cu.chain.end") != b.chain
      or not pipe.closed()
      or any(sent != 4 for sent in pipe.sent)
    ):
      fail("successful END without the complete delivered drain")
  if uint(row, "bank_live", 2) != live or any(
    item is not None and not present & (1 << i) for i, item in enumerate(row["chains"])
  ):
    fail("bank freed without durable publication or unregistered route")


def _physical(
  c: TerminalCapture,
  common: list[dict],
  trace: _Trace,
  program: _Program,
  reports: dict,
  chains: dict[int, Chain],
  facts: dict,
) -> dict:
  n = c.identity["scenario"]["instances"]
  pipes = [_ClosingPipe() for _ in range(n)]
  tags: dict[int, Parent] = {}
  by_seq: dict[tuple[int, int, int], int] = {}
  unsettled: list[set[int]] = [set(), set()]
  delta = [0, 0]
  counts = Counts()
  pairs = {
    ctx: operand_moves(img.policy) if operand_stream(img.policy) else () for ctx, img in c.images.items()
  }
  moves = {(m["owner"]["ctx_slot"], m["action"]): m for m in facts["actions"] if m["stage"] == "submit"}
  pending: dict = {}
  # Replay MFE FLIGHT independently of ledger or Tile-wide busy.
  changes: Counter[tuple] = Counter()
  for (ctx, _), move in moves.items():
    changes[move["accepted"] + 1, ctx] += 1
    changes[move["terminal"] + 1, ctx] -= 1
  mfe = [0, 0]
  dispositions: list[dict] = []

  def settle(edge: int, ctx: int, tag: int, kind: str) -> None:
    if tag not in unsettled[ctx] or edge <= tags[tag].accepted:
      fail(f"{kind}: duplicate, foreign or unaccepted parent")
    unsettled[ctx].remove(tag)
    delta[ctx] += 1
    disposition = {"tag": tag, "ctx": ctx, "edge": edge, "kind": kind}
    if n == 4 or c.asymmetric:
      parent = tags[tag]
      disposition.update(instance=parent.matrix.binding.instance, accepted=parent.accepted)
      if c.asymmetric:
        disposition.update(bank=parent.matrix.binding.bank, chain=parent.matrix.binding.chain)
    dispositions.append(disposition)

  for index, tile in enumerate(common):
    edge = tile["edge"]
    active = release = 0
    leased: dict[int, tuple[int, int]] = {}
    for ctx, report in reports.items():
      if report["entry"] <= edge < report["freeze"]:
        current = trace.state(ctx, edge)
        if (
          current["flags"] & (_ACCEPTED | _LIVE) != (_ACCEPTED | _LIVE)
          or current["core_generation"] != report["owner"]["ctx_generation"]
        ):
          fail("lost live Task owner or generation before cancellation")
      phase = report["phase"]
      if phase["accepted"] < edge <= report["released"]:
        active |= 1 << ctx
        release |= int(edge == report["released"]) << ctx
        for slot, mask in enumerate(phase["mapping"]):
          if mask:
            p = mask.bit_length() - 1
            if p in leased:
              fail("physical instance granted to two owners")
            leased[p] = ctx, slot
    if uint(tile, "active_mask", 2) != active or uint(tile, "release_mask", 2) != release:
      fail("early, repeated or delayed group release")
    # Isolate is a registered confirmation, visible with the updated count.
    for item in tile["closure"]:
      if item["stage"] == "isolate":
        ctx, tag = uint(item, "ctx_slot", 1), uint(item, "tag")
        if index == 0 or not trace.state(ctx, edge - 1)["flags"] & _ISOLATE:
          fail("isolation without old-owner physical quiescence")
        settle(edge, ctx, tag, "isolate")
    busy = uint(tile, "busy_mask", n)
    for ctx in range(2):
      state = trace.state(ctx, edge)
      mfe[ctx] += changes[edge, ctx]
      if (
        uint(state, "matrix_count", 8) != len(unsettled[ctx])
        or len(unsettled[ctx]) > 16
        or uint(state, "settle_count", 3) != delta[ctx]
        or bool(state["busy"] & _MFE) != bool(mfe[ctx])
        or bool(state["busy"] & _ENGINE)
        != bool(
          unsettled[ctx] or any(c_slot == ctx and busy & (1 << p) for p, (c_slot, _) in leased.items())
        )
        or (active & (1 << ctx)
        and not state["busy"] & _LEDGER)
      ):
        fail(f"owner MFE, engine or tagged E_lc ledger mismatch at edge {edge} ctx{ctx}")
      delta[ctx] = 0
    lanes = set()
    rejected = set()
    for e in tile["frontend"]:
      stage, ctx = e["stage"], uint(e, "ctx_slot", 1)
      if stage == "wait_success":
        continue
      lane = uint(e, "lane", 4)
      if ctx not in reports or (stage, lane) in lanes or (stage != "rv_done" and lane >= 4):
        fail("unowned or repeated frontend lane")
      lanes.add((stage, lane))
      if stage == "rv_done":
        key = ctx, uint(e, "ctx_generation"), uint(e, "op_seq")
        result = by_seq.get(key)
        if (
          result is None
          or tags[result].matrix.step != "drain"
          or tags[result].retired != edge
          or tags[result].written != tags[result].children
        ):
          fail("unmatched VTMV retirement or incomplete drain")
        settle(edge, ctx, result, stage)
        tags[result].delivered = edge
      elif stage == "e2":
        tag = uint(e, "tag")
        chain = chains.get(uint(e, "move_key", 32))
        if not chain or tag in tags or _tag_key(tag) in by_seq:
          fail("repeated or unbound E2")
        tags[tag] = _parent(e, edge, c, program, trace, chain)
        by_seq[_tag_key(tag)] = tag
        unsettled[ctx].add(tag)
      elif stage == "mode":
        tag = uint(e, "tag")
        if tag not in unsettled[ctx]:
          fail("mode without accepted owner")
        _mode(e, edge, tags[tag], program)
        if not e["accepted"]:
          rejected.add((ctx, lane, tag))
      else:
        fail("unknown frontend event")
    for item in tile["closure"]:
      if item["stage"] == "reject":
        ctx, lane, tag = uint(item, "ctx_slot", 1), uint(item, "lane", 2), uint(item, "tag")
        if (ctx, lane, tag) not in rejected or item["ctx_generation"] != _tag_key(tag)[1]:
          fail("unmatched reject settlement")
        rejected.remove((ctx, lane, tag))
        settle(edge, ctx, tag, "reject")
    if rejected:
      _missing("mode refusal without corresponding tracker rejection")
    commit = flags = 0
    for j in range(index * n, (index + 1) * n):
      row = c.rows[j]
      p = row["instance"]
      work, compute, words = (events(row, k) for k in ("pipeline", "compute", "D"))
      loads, operands = (events(row, k) for k in ("L", "operand"))
      if (
        uint(row, "conflict", 1)
        or len(row["chains"]) != 2
        or len(words) != uint(row, "d_valid", 1) & uint(row, "d_ready", 1)
        or len(loads) != uint(row, "l_fire", 1)
      ):
        fail("ambiguous route or missing physical transfer")
      if p not in leased:
        if (
          work
          or compute
          or loads
          or operands
          or row["d_valid"]
          or row["bank_live"]
          or busy & (1 << p)
          or row["chains"] != [None, None]
          or any(row[k] is not None for k in ("owner", "logical_slot", "phase_generation"))
        ):
          fail("ungranted physical work or old bank after release")
        continue
      ctx, slot = leased[p]
      report, pipe = reports[ctx], pipes[p]
      phase, freeze = report["phase"], trace.freeze[ctx]
      if (
        owner_key(row["owner"]) != owner_key(phase["owner"])
        or uint(row, "logical_slot", 1) != slot
        or row["phase_generation"] != phase["grant_generation"]
        or ((work or compute or row["d_valid"])
        and not busy & (1 << p))
      ):
        fail("lost physical owner or false idle")
      for chain in chains.values():
        if chain.binding.instance == p and edge == chain.entry["accepted"] + 1:
          pipe.chains[chain.binding.chain] = chain
      _banks(row, pipe, ctx, trace, program)
      if pipe.draining is not None or row["d_valid"]:
        pipe.readout(row, edge >= freeze, tags, counts)
      if edge >= freeze:
        if compute:
          fail("new PE work after cancellation")
        if work or pipe.holding:
          _after_cancel(edge, pipe, work, tags)
        pending.pop(p, None)  # uncommitted operand stage is invalidated, not counted as a write
      else:
        if compute:
          _compute(edge, compute, pipe.chains, tags, counts)
        if work or pipe.holding:
          committed, delivered = pipe.check(edge, work, tags)
          commit |= committed << p
          flags |= delivered << (4 * p)
          for item in work:
            if item["stage"] == "settle":
              settle(edge, ctx, item["tag"], "commit")
      if loads or operands:
        _operands(c, row, tile, ctx, phase, moves, tags, pending, pairs[ctx], freeze, counts)
      if release & (1 << ctx) and (
        unsettled[ctx]
        or pipe.requests
        or pipe.drain
        or pipe.no_write
        or pipe.held_row is not None
        or p in pending
      ):
        fail("physical release with old responses outstanding")
    if uint(tile, "commit_mask", n) != commit or uint(tile, "flag_mask", 4 * n) != flags:
      fail("commit or flag projection differs from physical lanes")
  if (n == 4 or c.asymmetric) and any(pipe.awaiting_vmert or pipe.vmert for pipe in pipes):
    fail("cancellation lost an expected VMERT or a queued serializer return")
  if any(unsettled) or any(delta) or any(mfe) or len(dispositions) != len(tags):
    _missing("terminal window ended with unclosed transactions")
  for op in _PARENTS:
    for ctx, seq in program.forms[op]:
      result = by_seq.get((ctx, reports[ctx]["owner"]["ctx_generation"], seq))
      if result is None or not tags[result].delivered or tags[result].delivered > program.retired[ctx, seq]:
        fail("retired matrix parent without its own delivered result")
      if op == "vtfmm.alt.tvv" and tags[result].flags != program.mac_flags.get((ctx, seq), 0):
        fail("retired VME flags differ from physical MAC parent")
  for ctx, report in reports.items():
    parents = [p for t, p in tags.items() if t & 1 == ctx]
    report["parents"] = len(parents)
    report["valid_lanes"] = sum(p.pairs for p in parents)
    report["partial_vme_flags"] = 0
    for parent in parents:
      report["partial_vme_flags"] |= parent.flags
    report["retired_flags"] = program.flags[ctx]
    report["settlements"] = [d for d in dispositions if d["ctx"] == ctx]
  return counts.values


def _full_pool_cancel(
  c: TerminalCapture,
  common: list[dict],
  trace: _Trace,
  frames: dict,
  reports: dict,
  chains: dict,
  anchor: int,
) -> dict:
  """Join the first wire cancellation to four *simultaneously* live AM leases."""
  target = uint(c.case["inject"], "ctx", 1)
  cancels = frames["CANCEL_TASK"]
  if (
    (not c.asymmetric and c.case["case"] != f"Q4-{target}")
    or c.case["inject"]["trigger"] != "dual_mac"
    or c.identity["scenario"]["pins"] != [0, 1]
  ):
    fail("missing pinned dual cancellation or wrong W1 cancellation accounting")
  first, peer = cancels
  # Group cancels the peer in response to the targeted Task's failed
  # completion. Neither the second cancellation nor its timing is injected.
  if peer.edge <= reports[target]["task_completion"]:
    fail("cancellation did not follow owner-local Group fail-stop")

  n = c.identity["scenario"]["instances"]
  capacity = c.services["capacity"]
  full = capacity["admitted"][-1]
  if (
    full["used_pairs"] != n
    or full["used_terminals"] != full["terminal_capacity"]
    or (not c.asymmetric and any(h["pairs"] != full["task_limit"] for h in full["holders"]))
  ):
    fail("incomplete full-pool W1 reservation or misattributed terminal credit")
  for edge, item in trace.bus["isolate"]:
    ctx = item["ctx_slot"]
    prev = common[edge - trace.first - 1]
    # The tracker itself still owes this parent on the isolation edge.
    # Check physical busy separately, on this owner's actual routes only.
    if (
      edge <= trace.freeze[ctx]
      or trace.state(ctx, edge - 1)["busy"] & (_PHYSICAL & ~_ENGINE)
      or any(prev["busy_mask"] & m for m in reports[ctx]["phase"]["mapping"])
    ):
      fail("isolation before owner-local physical quiescence")

  # AT-02's smaller grant carries two distinct AM banks on one instance.
  # Keep the line for each live bank, not just one route per physical row.
  banks = {(ch.binding.instance, ch.binding.bank) for ch in chains.values()}
  if (
    len(chains) != 4
    or len(banks) != len(chains)
    or len({p for p, _ in banks}) != n
    or sum(e["status"] == 2 for _, e in trace.bus["w6"]) != len(chains)
  ):
    fail("expected four failed AM chains covering the physical pool")
  routes = []
  start = (first.edge - trace.first) * n
  for j in range(start, start + n):
    row = c.rows[j]
    for state in row["chains"]:
      if state is None:
        continue
      ch = chains[state["move_key"]]
      b = ch.binding
      ctx = b.grant.context.ctx_slot
      first_mac = min(ch.macs, default=None)
      if (
        not ch.entry["accepted"] < anchor < first.edge <= trace.freeze[ctx] <= ch.ended
        or (not c.asymmetric and (first_mac is None or first_mac > anchor))
        or ch.entry["terminal_state"] != "error"
        or not row["bank_live"] & (1 << b.bank)
      ):
        fail("cancellation missed an active AM or its failure terminal")
      routes.append(
        {
          "line": j + 2,  # One-based edges.jsonl line, including the stream header.
          "instance": b.instance,
          "ctx_slot": ctx,
          "logical_slot": b.logical_slot,
          "move_key": ch.entry["move_key"],
          "bank": b.bank,
          "first_mac": first_mac,
        }
      )
  working = {r["ctx_slot"] for r in routes if r["first_mac"] is not None and r["first_mac"] <= anchor}
  if len(routes) != len(chains) or working != reports.keys():
    fail("first cancellation missed a live bank or useful work by both owners")
  return {"target_ctx": target, "cancel_edge": first.edge, "peer_cancel_edge": peer.edge, "routes": routes}


def _r5_cancel(c: TerminalCapture, ctx: int) -> None:
  """Only the independently loaded full-width VRF program may use this private replay."""
  image = c.images[ctx]
  kernel, policy, proof = image.kernel, image.policy, image.progress
  scenario, injection = c.identity["scenario"], c.case["inject"]
  native = c.case["expect"]["native"]
  if (
    c.asymmetric
    or c.case["case"] != f"R5-ctx{ctx}"
    or injection["mode"] != f"ctx{ctx}"
    or injection["trigger"] != "first_vtmv"
    or "kind" in injection
    or scenario["instances"] != 3
    or scenario["slot"] != "A"
    or uint(native, "terminals") != 1
    or uint(native, "fault_reports")
    or c.services["capacity"]["rolled_back"] != []
    or c.services["delays"] != []
    or uint(c.services, "withheld")
    or kernel["kernel_id"] != "K-CU-DUAL-FULL"
    or policy["task_pairs"] != 2
    or [a["instances"] for a in policy["actions"] if a["kind"] == "phase"] != [2]
    or [(a["logical_slot"], a["bank"]) for a in policy["actions"] if a["kind"] == "chain"]
    != [(0, 0), (1, 0)]
    or [(s["phase"], s["source"], s["family"], s["m"], s["n"], s["k"]) for s in policy["chains"]]
    != [(0, "vrf", "reference", 16, 16, 32)] * 2
    or any("operand_group" in op for op in policy["operations"])
    or proof["version"] != R5_VERSION
    or proof
    != bind_progress(
      proof,
      policy=policy,
      link=kernel["linked_slot"],
      control=proof["control_plane"],
      kernel_version=kernel["kernel_version"],
      frame=kernel["frame_envelope"],
    )
  ):
    fail("unapproved R5 cancellation, VRF chain profile or linked program")


def _grade(c: TerminalCapture) -> dict:
  scenario = c.identity["scenario"]
  injection = c.case["inject"]
  trigger = injection["trigger"]
  fault = trigger == "stale_a2"
  target = uint(injection, "ctx", 1)
  if (
    target not in c.images
    or injection["mode"] not in MODE_PINS
    or canonical(scenario["pins"]) != canonical(MODE_PINS[injection["mode"]])
    or c.images.keys() != set(scenario["pins"])
  ):
    fail("unapproved W6 owner or pin set")
  image = c.images[target]
  policy = image.policy
  if image.r5:
    _r5_cancel(c, target)
  elif (
    any(
      img.policy["schema"] != OPERATION_SCHEMA
      or any("operand_group" not in op for op in img.policy["operations"])
      for img in c.images.values()
    )
    or (not c.asymmetric and c.case["case"] not in NATIVE_CASES)
  ):
    fail("unapproved W6 schedule or operation schema")
  stream = operand_stream(policy)
  stimulus = injection | ({"action": operand_moves(policy)[-1][0]} if fault else {})
  first = uint(c.window, "first_edge", 32)
  last = uint(c.window["status"]["0"], "posedge_count", 32)
  n = uint(scenario, "instances")
  tasks = {owner_key(a["owner"])[1]: a for a in events(c.window, "admissions")}
  if c.asymmetric:
    name, terminals = scenario["name"], 2
  else:
    name, terminals = c.case["case"], c.case["expect"]["native"]["terminals"]
    if (
      (n == 4) != name.startswith("Q4-")
      or scenario["slot"] != image.kernel["linked_slot"]["slot"]
      or c.identity["elf_sha256"][scenario["slot"]] != image.kernel["linked_slot"]["image_sha256"]
      or len(bytes.fromhex(scenario["schedule_sha256"])) != 32
      or uint(c.case["expect"]["native"], "late_drops")
      or scenario["w6"] != name
      or scenario["expect"] != c.case["expect"]
      or scenario["plan_sha256"] != injection["plan_sha256"]
      or c.identity["release_sha256"] != injection["release_sha256"]
      or c.identity["oracle_sha256"] != injection["oracle_sha256"]
    ):
      fail("unapproved W6 schedule, admission, stimulus or workload")
  if (
    n not in (2, 3, 4)
    or set(scenario["pins"]) != tasks.keys()
    or len(tasks) != terminals
    or len(tasks) != len(c.window["admissions"])
    or scenario["inject"] != stimulus
    or scenario["mode"] != injection["mode"]
    or c.identity["inputs_sha256"] != {k: hashlib.sha256(v).hexdigest() for k, v in c.inputs.items()}
    or set(c.window["status"]) != {"0"}
    or any(t["owner"]["tile_id"] != 0 for t in tasks.values())
  ):
    fail("unapproved W6 schedule, admission, stimulus or workload")
  common = _window(c.rows, first, last, n)
  trace = _Trace(common, tasks)
  frames = _wire(c, first, last)
  _closure(c, frames, len(tasks))
  _admission(c, frames, tasks)
  if (
    any(len(frames[k]) != len(tasks) for k in ("RETIRE_READY", "RETIRE", "TASK_COMPLETION"))
    or len(trace.bus["retired"]) != len(tasks)
    or len(frames["MEM_REQ"]) != len(frames["MEM_RSP"])
    or len(frames["MEM_REQ"]) != len(frames["TERMINAL_ACK"])
    or any(r.fields["ctx_slot"] not in tasks for r in frames["MEM_REQ"])
  ):
    fail("extra or missing accepted retirement or memory frames")
  reports = {ctx: _lifecycle(trace, frames, task, fault=fault) for ctx, task in tasks.items()}
  if len({r["drain_seq"] for r in reports.values()}) != len(tasks):
    fail("aliased Task drain sequences")
  program = _Program(c, trace, tasks, reports)
  facts = _check_services(
    common,
    c.window["admissions"],
    work=dict.fromkeys(tasks, 0),
    multi=True,
    outcome="fault" if fault else "cancel",
    cancel_edges=trace.freeze,
  )
  anchor = _stimulus(c, frames, program, reports, facts)
  chains = _actions(c, trace, program, facts, tasks, reports)
  waits = program.forms["nexus.event.wait"]
  releases = _w6(
    trace,
    ((ctx, program.action(ctx, seq, "nexus.event.wait"), program.retired[ctx, seq]) for ctx, seq in waits),
    facts["actions"],
    stream,
    common,
  )
  if len(waits) != len(trace.bus["wait"]):
    fail("WAIT outside the retired cancellation prefix")
  # A second incarnation in the same physical slot must not replace
  # the release protecting the first WAIT's successor.
  for (ctx, seq), (edge, ok) in zip(waits, releases, strict=True):
    successor = program.retired.get((ctx, seq + 1))
    if successor is not None and (not ok or successor <= edge):
      fail("retirement overtook a parked or canceled WAIT")
  _chain_fences(trace, chains, reports)
  credits = terminal_credits(trace, facts["actions"], reports, n)
  if len(facts["phases"]) != len(frames["PHASE_SIGNAL"]):
    fail("unauthorized phase signal on partial run")
  for ctx, task in tasks.items():
    report = reports[ctx]
    entry = _one([r["edge"] for r in common for e in r["entries"] if e["owner"] == task["owner"]], "entry")
    state = trace.state(ctx, entry)
    if (
      not report["start"] < entry < anchor < report["freeze"]
      or not state["flags"] & _LIVE
      or state["core_generation"] != task["owner"]["ctx_generation"]
      or not report["phase"]["published"] < anchor < report["released"]
    ):
      fail("trigger missed active admitted generation")
    report["trigger_state"] = trace.state(ctx, anchor)
    report["freeze_state"] = trace.state(ctx, report["freeze"])
    report["last_state"] = trace.states[ctx][-1]
    for phase in facts["phases"]:
      if phase["owner"] == task["owner"]:
        signal = _one(
          [f for f in frames["PHASE_SIGNAL"] if _ticket_matches(f.fields, task["owner"])], "wire phase"
        )
        if signal.fields["direction"] != "input_released" or signal.edge < phase["edge"]:
          fail("unauthorized phase execution")
    actions = [a for a in facts["actions"] if a["owner"] == task["owner"]]
    moves = [a for a in actions if a["stage"] == "submit"]
    _memory(c, frames, task, moves)
    report["actions"] = actions
    report["entry"] = entry
    reads: set[int] = set()
    for vector in facts["vectors"]:
      if vector["ctx_slot"] != ctx:
        continue
      seq = vector["op_seq"]
      if (
        vector["closed"] >= report["drain"]
        or vector["accepted"] >= report["freeze"]
        or _form(program.word(ctx, seq), multi=True) != ("vse16.v" if vector["write"] else "vle16.v")
        or vector["closed"] > program.retired.get((ctx, seq), last)
        or any(
          not trace.state(ctx, e)["busy"] & _VEC
          for e in range(vector["accepted"] + 1, vector["closed"] + 1)
        )
      ):
        fail("wrong vector ownership, late submission or early closure")
      offset = vector["address"] - facts["frame_bases"][ctx]
      size = vector["length"]
      if vector["write"]:
        if not any(
          region["kind"] == "scratch"
          and region["offset"] <= offset <= region["offset"] + region["size_bytes"] - size
          for region in c.images[ctx].kernel["frame_envelope"]["regions"]
        ):
          fail("drain wrote outside its own Frame scratch")
        continue
      if size != _LINE.size or seq in reads:
        fail("repeated or incomplete VLE producer")
      reads.add(seq)
      move = _one(
        [
          m
          for m in moves
          if m["frame_offset"] <= offset <= m["frame_offset"] + m["length"] - size
          and m["published"] < vector["accepted"]
          and m["terminal_state"] == "done"
        ],
        "completed VLE input producer",
      )
      if not vector["status"]:
        start = move["l2_offset"] + offset - move["frame_offset"]
        source = c.inputs[global_name(ctx, move["name"])]
        reply = common[vector["closed"] - first]["vector"]
        if uint(reply, "mask", 32) != 0xFFFFFFFF:
          fail("incomplete physical VLE byte mask")
        _words(reply, "data", _LINE.unpack_from(source, start))
    if any(slot == ctx and seq not in reads for slot, seq in program.forms["vle16.v"]):
      _missing("retired VLE without its own response")
  counts = _physical(c, common, trace, program, reports, chains, facts)
  active = [ch for ch in chains.values() if ch.entry["accepted"] < anchor < ch.ended]
  if image.r5:
    cancel = frames["CANCEL_TASK"][0].edge
    if (
      len(facts["phases"]) != 1
      or len(active) != 2
      or any(
        not ch.macs
        or max(ch.macs) >= anchor
        or ch.ended < trace.freeze[target]
        or ch.entry["terminal_state"] != "error"
        or not c.rows[(cancel - first) * n + ch.binding.instance]["bank_live"] & (1 << ch.binding.bank)
        for ch in active
      )
    ):
      fail("R5 first VTMV cancellation missed live VRF work or failed chain storage")
  if (
    any(not r["valid_lanes"] for r in reports.values())
    or (trigger == "first_vtmv"
    and (len({ch.binding.instance for ch in active}) != 2 or not counts.get("d_fires")))
    or (trigger == "dual_mac"
    and len({ch.binding.grant.context.ctx_slot for ch in active}) != 2)
    or (fault
    and not {0, 1} <= {ch.binding.chain for ch in active})
    or (stream
    and not counts.get("l_fires"))
  ):
    fail("stimulus missed its required live chain, PE, load or drain witness")
  result = {
    "case": name,
    "instances": n,
    "trigger": trigger,
    "trigger_edge": anchor,
    "tasks": reports,
    "terminal_credits": credits,
    "counts": {
      **facts["counts"],
      **counts,
      "accepted": len(facts["actions"]),
      "stored": len(trace.bus["w6"]),
      "sf": len(trace.bus["sf"]),
      "bank_releases": len(trace.bus["bank_release"]),
      "completed_chains": sum(ch.entry["terminal_state"] == "done" for ch in chains.values()),
      "failed_chains": sum(ch.entry["terminal_state"] == "error" for ch in chains.values()),
      "isolated_parents": len(trace.bus["isolate"]),
      "accepted_parents": sum(r["parents"] for r in reports.values()),
      "late_drops": sum(states[-1]["late_count"] for states in trace.states),
      "terminals": len(frames["TASK_COMPLETION"]),
      "fault_reports": len(frames["FAULT_REPORT"]),
      "vectors": len(facts["vectors"]),
      "waits": len(trace.bus["wait"]),
      "wait_releases": len(trace.bus["wait_release"]),
      "requests": len(frames["MEM_REQ"]),
      "terminal_acks": len(frames["TERMINAL_ACK"]),
    },
  }
  if n == 4 or c.asymmetric:
    key = "asymmetric" if c.asymmetric else "quad"
    result[key] = _full_pool_cancel(c, common, trace, frames, reports, chains, anchor)
  return result
