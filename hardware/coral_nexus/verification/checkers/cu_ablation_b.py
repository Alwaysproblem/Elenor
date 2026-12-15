"""T041 B: join N1 Frame beats to the consuming VLEs and the other block's live PE strips.

Run after grade_workload. The original N1 tap has no operand L, AM D, PE words or vector
response payload. Use actual bank beats, request/reply spans, sampled retirement words and
wire payloads. Never label a WAIT retirement as a successful wait or an ACK as a Frame write.
"""

from __future__ import annotations

import struct
from collections.abc import Iterator
from itertools import islice
from pathlib import Path
from typing import TYPE_CHECKING, Any

from hardware.coral_nexus.verification.checkers.cu_edges_check import (
  CaptureError,
  events,
  fail,
  iter_pair_rows,
  owner_key,
  read_pair_window,
  uint,
)
from hardware.coral_nexus.verification.checkers.cu_execution_check import _admitted_views, _missing
from hardware.coral_nexus.verification.checkers.cu_multi_program import _pcs
from hardware.coral_nexus.verification.checkers.cu_n1_check import check_n1
from hardware.coral_nexus.verification.checkers.cu_workload_boundary_check import _end, _messages, _payload
from hardware.coral_nexus.verification.checkers.cu_workloads_check import _load_json_strict
from hardware.coral_nexus.verification.checkers.rvv_at06_check import iter_retirements_raw
from pipeline_validator.cosim.memory_service import STATUS_OK, VIS_L2, VIS_NONE
from pipeline_validator.cosim.native_services import L2_SCOPE_EPOCH
from pipeline_validator.package.cu_progress import _form

if TYPE_CHECKING:
  from hardware.coral_nexus.verification.checkers.cu_workload_run import PreparedRow
  from hardware.coral_nexus.verification.checkers.cu_workload_schedule import WaveSpec

_SUBMIT = "nexus.cu.action.submit"
_WAIT = "nexus.event.wait"
_END = "nexus.cu.chain.end"
_SIGNAL = "nexus.phase.signal"
_FORMS = {
  _SUBMIT,
  _WAIT,
  _END,
  _SIGNAL,
  "vtzero",
  "vtfmm.alt.tvv",
  "vtmv.v.t",
  "vle16.v",
  "vle32.v",
  "vse16.v",
}
# Binding ordinal, binding-relative byte, Frame byte, size. Both schedules retain both halves.
_MOVES = {0: (0, 0, 0, 8192), 1: (1, 0, 8192, 8192), 4: (1, 8192, 16384, 8192), 5: (2, 0, 24576, 1024)}
_Retirements = Iterator[tuple[int, dict[str, int]]]


def _services(rows: Iterator[dict], admission: dict, first: int) -> tuple[dict, dict[int, dict]]:
  # The N1 service checker takes a list. Keep just one generation, coalescing only identical
  # idle lease states; preserve the first idle sample after every event or lease transition.
  active = []
  idle: tuple | None = None
  macs: dict[int, dict] = {}
  for row in rows:
    edge = row["edge"]
    lease = row["owner"], row["phase_generation"]
    if (
      len(row) == 13
      and row["entries"] == row["transport"] == row["compute"] == row["terminal"] == []
      and row["vector"] is row["helper"] is row["phase_signal"] is None
    ):
      if lease == idle:
        continue
      idle = lease
    else:
      idle = None
      if edge < first:
        fail("B service before Task admission")
    active.append(row)
    if row["compute"]:
      macs[edge] = row
    if row["transport"]:
      stages = [e["stage"] for e in events(row, "transport")]
      if len(set(stages)) != len(stages):
        fail("duplicate N1 service on a single physical port")
  return check_n1(active, [admission], work={0: 2 * 16 * 16 * 256}, outcome="done"), macs


def _wire(
  wire: dict[str, Iterator[dict]], admission: dict, views: dict[int, dict], move: dict, wave: WaveSpec
) -> int:
  """N1 has one live read; Y starts after all inputs. Match every segment, not just the last ACK."""
  ordinal, remote, frame, length = _MOVES[move["action"]]
  view = views[ordinal]
  inbound = ordinal < 2
  if (
    (move["binding"], move["binding_generation"]) != (view["binding_id"], view["binding_generation"])
    or (move["l2_offset"], move["frame_offset"], move["length"]) != (remote, frame, length)
    or move["inbound"] != int(inbound)
    or view["binding_offset"] != 0
    or view["frame_offset"] + remote != frame
  ):
    fail("B MOVE differs from the admitted A/B0/B1/Y subrange")
  source = memoryview(wave.case.inputs["AB"[ordinal]] if inbound else wave.case.outputs["Y"])
  generation = admission["owner"]["ctx_generation"]
  last_reply = 0
  previous_terminal = move["accepted"]
  for leg in move["legs"]:
    req, rsp, ack = (next(wire[k], None) for k in ("MEM_REQ", "MEM_RSP", "TERMINAL_ACK"))
    if req is None or rsp is None or ack is None:
      _missing("missing B wire request, response or terminal")
    f = req["fields"]
    reply = rsp["fields"]
    terminal = ack["fields"]
    txn, start, size = leg["segment"], leg["l2_offset"], leg["length"]
    if (
      (f["tile_id"], f["ctx_slot"], f["ctx_generation"]) != (0, 0, generation)
      or f["arena_alloc_gen"] != admission["frame_generation"]
      or f["scope_epoch"] != L2_SCOPE_EPOCH
      or (f["binding_id"], f["binding_generation"]) != (move["binding"], move["binding_generation"])
      or (f["mem_op"], f["binding_offset"], f["length"]) != (int(not inbound), start, size)
      or any(r["txn_id"] != txn or r["slice_id"] for r in (f, reply, terminal))
      or f["slice_count"] != 1
      or terminal["slice_count"] != 1
      or terminal["final_state"] != "COMPLETED"
      or reply["binding_generation"] != move["binding_generation"]
      or reply["status"] != STATUS_OK
      or reply["visibility"] != (VIS_NONE if inbound else VIS_L2)
    ):
      fail("B wire owner, transaction or ACK differs from physical MOVE segment")
    if not (
      # mem_bridge cannot take a new MFE request while sending the previous terminal.
      previous_terminal
      < leg["remote_req"]
      <= req["edge"]
      <= _end(req)
      < rsp["edge"]
      <= _end(rsp)
      <= leg["remote_rsp"]
      < leg["remote_ack"]
      <= ack["edge"]
      <= move["terminal"]
    ):
      fail("B wire response or terminal ACK outside physical segment lifetime")
    if _payload(rsp if inbound else req, size) != source[start : start + size]:
      fail("B wire bytes differ from the selected half or Y")
    last_reply = rsp["edge"]
    previous_terminal = ack["edge"]
  move["last_wire_terminal_edge"] = previous_terminal
  return last_reply


def _instructions(
  prepared: PreparedRow, retired: _Retirements, generation: int, base: int
) -> Iterator[tuple[str, dict]]:
  image = prepared.images["A"]
  text = image.text
  linked = image.view["binding_manifest"]["kernels"][0]["linked_slot"]["text_base"]
  regs = {0: 0, 10: base}
  for seq, offset in enumerate(_pcs(text, prepared.progress["A"]["loops"])):
    rec = next(retired, None)
    if rec is None:
      _missing("truncated B retirement stream")
    edge, r = rec
    word = r["instruction"]
    if (
      (r["ctx_slot"], r["ctx_generation"], r["op_seq"]) != (0, generation, seq)
      or r["pc"] != linked + offset
      or word != struct.unpack_from("<I", text, offset)[0]
      or r["trap"]
      or r["subop_id"]
    ):
      fail("B dynamic PC, owner or instruction differs from the audited program")
    form = _form(word)
    if form is not None and form in _FORMS:
      rs = (word >> 15) & 31
      yield form, {**r, "retired": edge, "rs": rs, "value": regs.get(rs)}
    rd = r["raw_debug_idx"]
    if 0 < rd < 32:
      regs[rd] = r["scalar_data_low32"]


def _consumer_floor(published: int, wait_retired: int) -> int:
  # W6 storage must already be visible. An unparked WAIT can retire on
  # the very edge accepting the next helper; it is not a second W6 store.
  return max(published + 1, wait_retired)


class _Replay:
  def __init__(self, instructions: Iterator[tuple[str, dict]], facts: dict, macs: dict[int, dict]) -> None:
    self.instructions = instructions
    self.actions = iter(facts["actions"])
    self.vectors = iter(facts["vectors"])
    self.base = facts["frame_bases"][0]
    self.input_released = facts["phases"][0]["edge"]
    self.pe: dict[int, list[int]] = {}
    for edge, row in macs.items():
      for pe in row["compute"]:
        seq = pe["op_seq"]
        if seq not in self.pe:
          self.pe[seq] = []
        edges = self.pe[seq]
        if not edges or edges[-1] != edge:
          edges.append(edge)

  def take(self, form: str, rs: int | None = None) -> dict:
    item = next(self.instructions, None)
    if not item:
      _missing(f"missing B {form}")
    op, r = item
    if op != form or (rs is not None and rs != r["rs"]):
      fail(f"B schedule expected {form}({rs}) at PC {r['pc']:#x}")
    return r

  def submit(self, index: int, not_before: int = 1) -> dict:
    r = self.take(_SUBMIT, index)
    act = next(self.actions, None)
    if act is None:
      _missing("missing physical B action")
    if (
      (act["action"], act["op_seq"], act["logical_slot"]) != (index, r["op_seq"], index)
      or not not_before <= act["accepted"] <= r["retired"]
    ):
      fail("B action opened before prior closure or differs from retired submit")
    act["pc"] = r["pc"]
    return act

  def wait(self, act: dict) -> int:
    r = self.take(_WAIT, act["logical_slot"])
    act["wait_retired"] = r["retired"]
    return _consumer_floor(act["published"], r["retired"])

  def vector(
    self, form: str, offset: int, not_before: int, *, vd: int | None = None, data: bytes = b""
  ) -> dict:
    r = self.take(form)
    v = next(self.vectors, None)
    if v is None:
      _missing("missing B vector access")
    address = self.base + offset
    if (
      v["op_seq"] != r["op_seq"]
      or v["subop"]
      or v["write"] != int(form == "vse16.v")
      or v["length"] != 32
      or v["address"] != (address & ~31)
      or r["value"] != address
      or not not_before <= v["accepted"] < v["closed"] <= r["retired"]
    ):
      fail(f"B wrong half, address, ordering or vector parent at PC {r['pc']:#x}")
    if vd is not None:
      # As in rvv_widen_check, m2 samples the low word from either matching write port.
      source_offset = offset if vd < 16 else offset - 8192
      if (
        ((r["instruction"] >> 7) & 31) != vd
        or r["raw_debug_idx"] != 64 + vd
        or r["scalar_data_low32"] not in struct.unpack_from("<I12xI", data, source_offset)
      ):
        fail("B sampled VLE writeback differs from the required operand row")
    v["pc"] = r["pc"]
    return v

  def block(self, wave: WaveSpec, i: int, ready: int, buffered: bool) -> tuple[dict, dict | None]:
    phase = self.submit(2, ready)
    chain = self.submit(3, self.wait(phase))
    launch = chain["accepted"]
    seed = self.take("vtzero")
    sources = ((8, 0, wave.case.inputs["A"]), (16, (1 + i) * 8192, wave.case.inputs["B"]))
    early = None
    mac_edges = []
    first_b = None
    for k in range(128):
      if not i and k == 16 and buffered:
        early = self.submit(4)
      for vd, start, data in sources:
        for part in range(2):
          read = self.vector("vle16.v", start + 64 * k + 32 * part, launch + 1, vd=vd + 4 * part, data=data)
          if vd == 16 and first_b is None:
            first_b = read
      mac = self.take("vtfmm.alt.tvv")
      edges = self.pe.pop(mac["op_seq"], None)
      if not edges:
        _missing("missing B physical MAC for retired TK2 parent")
      if not max(seed["retired"], read["closed"]) < edges[0] <= edges[-1] <= mac["retired"]:
        fail("B PE accepted before its four matching VLE replies or after retirement")
      mac_edges.extend(edges)
    if i and not launch < self.input_released <= self.take(_SIGNAL, 0)["retired"]:
      fail("B INPUT_RELEASED outside second phase or after its retired signal")
    drains = []
    for row in range(16):
      drain = self.take("vtmv.v.t")
      store = self.vector("vse16.v", 25600 + 512 * i + 32 * row, mac_edges[-1] + 1)
      if drain["value"] != row or not mac_edges[-1] < drain["retired"] <= store["closed"]:
        fail("B drain row or timing differs from its physical C store")
      drains.append((drain["retired"], store["closed"]))
    end = self.take(_END, 0)
    ready = self.wait(chain)
    if not drains[-1][1] < end["retired"] <= chain["published"] == chain["released"]:
      fail("B chain released before C store/END closure")
    return {
      "block": i,
      "phase_generation": phase["grant_generation"],
      "chain_incarnation": chain["incarnation"],
      "launch_edge": launch,
      "seed_retired_edge": seed["retired"],
      "first_b_read": first_b,
      "first_mac_edge": mac_edges[0],
      "last_mac_edge": mac_edges[-1],
      "mac_edges": len(set(mac_edges)),
      "first_drain_retired_edge": drains[0][0],
      "last_drain_retired_edge": drains[-1][0],
      "last_c_store_reply_edge": drains[-1][1],
      "end_retired_edge": end["retired"],
      "release_edge": chain["released"],
      "wait_retired_edge": chain["wait_retired"],
      "consumer_not_before": ready,
    }, early

  def finish(self, ready: int, output_ready: int) -> None:
    self.vector("vle32.v", 27648, ready)
    for stripe in range(64):
      read = self.vector("vle32.v", 26624, ready)
      store = self.vector("vse16.v", 24576 + 16 * stripe, read["closed"] + 1)
    out = self.submit(5, store["closed"] + 1)
    settled = self.wait(out)
    if not settled <= output_ready <= self.take(_SIGNAL, 1)["retired"]:
      fail("B output publication precedes Y settlement")
    if (
      self.pe
      or next(self.instructions, None) is not None
      or next(self.actions, None) is not None
      or next(self.vectors, None) is not None
    ):
      fail("extra B physical work, vector access or schedule action")


def _wave(
  prepared: PreparedRow,
  wave: WaveSpec,
  admission: dict,
  bounds: dict,
  rows: Iterator[dict],
  retired: _Retirements,
  wire: dict[str, Iterator[dict]],
  first_edge: int,
) -> dict:
  owner = owner_key(admission["owner"])
  if owner[:3] != (0, 0, bounds["ctx_generation"]) or bounds["wave_id"] != wave.wave_id:
    fail("wrong B generation or wave boundary")
  kernel = prepared.images["A"].view["binding_manifest"]["kernels"][0]
  views = _admitted_views(admission, kernel)
  facts, macs = _services(rows, admission, uint(bounds, "admission_edge"))
  actions = facts["actions"]
  if [a["action"] for a in actions] != [0, 1, 2, 3, 4, 2, 3, 5]:
    fail("B expected four MOVEs and two exclusive phase/chain pairs")
  for h in facts["helpers"]:
    if not any(
      a["action"] == h["action"] and a["op_seq"] == h["op_seq"] and h["edge"] < a["accepted"]
      for a in actions
    ):
      fail("B order wait without its subsequent submit")
  replies = {}
  for act in actions:
    if act["stage"] == "submit":
      replies[act["action"]] = _wire(wire, admission, views, act, wave)
      if act["published"] > facts["phases"][1 - act["inbound"]]["edge"]:
        fail("B phase signal before physical move publication")
  if replies[5] != bounds["final_l2_ack_edge"]:
    fail("B last Y wire ACK differs from the measured Task boundary")
  replay = _Replay(_instructions(prepared, retired, owner[2], facts["frame_bases"][0]), facts, macs)
  a, b0 = replay.submit(0), replay.submit(1)
  ready = max(replay.wait(a), replay.wait(b0))
  buffered = prepared.row.name == "B_buffered"
  c0, early = replay.block(wave, 0, ready, buffered)
  b1 = early if early is not None else replay.submit(4, c0["consumer_not_before"])
  ready = max(c0["consumer_not_before"], replay.wait(b1))
  c1, _ = replay.block(wave, 1, ready, buffered)
  replay.finish(c1["consumer_not_before"], facts["phases"][1]["edge"])
  beats = [edge for leg in b1["legs"] for edge in leg["beats"]]
  common = [edge for edge in beats if edge in macs]
  witness = None
  if buffered:
    if not c0["first_mac_edge"] < b1["accepted"] < c0["last_mac_edge"] or not common:
      fail("buffered B1 requires real Frame write and C0 PE on a common DUT edge")
    if any(macs[e]["phase_generation"] != c0["phase_generation"] for e in common):
      fail("B1 Frame overlap belongs to the wrong phase")
    edge = common[0]
    row = macs[edge]
    beat = next(e for e in row["transport"] if e["stage"] == "frame_write")
    witness = {
      "edge": edge,
      "line": edge - first_edge + 2,
      "instance": 0,
      "phase_generation": row["phase_generation"],
      "frame_write": beat,
      "compute": row["compute"][0],
    }
  elif common:
    fail("serial B1 Frame write overlaps physical compute")
  return {
    "wave_id": wave.wave_id,
    "warmup": wave.warmup,
    "owner": admission["owner"],
    "frame_generation": admission["frame_generation"],
    "actions": [{k: v for k, v in a.items() if k not in ("legs", "owner")} for a in actions],
    "blocks": [c0, c1],
    "intervals": {
      k: c1[k] - c0[k]
      for k in (
        "launch_edge",
        "first_mac_edge",
        "last_mac_edge",
        "first_drain_retired_edge",
        "last_drain_retired_edge",
        "last_c_store_reply_edge",
      )
    },
    "b1_fill": {
      "first_edge": beats[0],
      "last_edge": beats[-1],
      "frame_write_beats": len(beats),
      "segments": len(b1["legs"]),
      "last_mem_rsp_edge": replies[4],
      "last_remote_ack_edge": b1["legs"][-1]["remote_ack"],
      "first_read_edge": c1["first_b_read"]["accepted"],
    },
    "overlap_edges": len(common),
    "witness": witness,
  }


def grade_b(prepared: PreparedRow, dest: Path, report: dict) -> dict:
  """Grade every generation, including primer. Only measured tasks enter overlap totals."""
  try:
    row = prepared.row
    caps = prepared.target["capabilities"]
    policy = prepared.images["A"].view["binding_manifest"]["kernels"][0]["setup_policy"]
    if (
      row.variant != "B"
      or row.name not in ("B_serial", "B_buffered")
      or row.workload != "dense_steady"
      or row.name != report["row"]
      or uint(caps, "physical_instance_count") != 1
      or uint(caps, "task_limit") != 1
      or uint(policy, "task_pairs") != 1
      or uint(policy["actions"][2], "instances") != 1
      or uint(policy["actions"][3], "bank") != 0
      or len(row.measured) != 8
      or len(row.waves) != 8 + int(row.temperature == "warm")
    ):
      raise CaptureError("input_error", "expected fixed N1 B schedule and quota")
    passive = dest / "passive"
    window = read_pair_window(dest / "normal", passive)
    first = uint(window, "first_edge")
    last = uint(window["status"]["0"], "posedge_count")
    rows = iter_pair_rows(passive, window, instances=1)
    retired = iter_retirements_raw(passive / "retirements.jsonl", first_edge=first, last_edge=last)
    messages = _messages(_load_json_strict(passive / "boundary.json"))
    wire = {k: iter(messages[k]) for k in ("MEM_REQ", "MEM_RSP", "TERMINAL_ACK")}
    windows = events(report, "wave_windows")
    admissions = sorted(events(window, "admissions"), key=lambda a: owner_key(a["owner"])[5])
    waves: list[dict[str, Any]] = []
    start = first
    for i, (wave, task, bounds) in enumerate(zip(row.waves, admissions, windows, strict=True)):
      stop = windows[i + 1]["admission_edge"] if i + 1 < len(windows) else last + 1
      if (
        owner_key(task["owner"])[5] != i
        or not start <= bounds["admission_edge"] <= bounds["final_l2_ack_edge"] < stop
      ):
        fail("B tasks must be serialized on ctx0 in dispatch order")
      waves.append(_wave(prepared, wave, task, bounds, islice(rows, stop - start), retired, wire, first))
      start = stop
    if (
      next(rows, None) is not None
      or next(retired, None) is not None
      or any(next(it, None) is not None for it in wire.values())
    ):
      fail("B unexpected trailing traffic or work")
    return {
      "scope": "N1 MFE Frame write x C0 BF16 PE; VLE reply spans and sampled words, no L/D strobes",
      "physical_instances": 1,
      "task_pairs": 1,
      "am_banks_per_instance": caps["am_banks_and_bytes_per_instance"]["banks"],
      "b_frame_bytes": 16384,
      "measured_overlap_edges": sum(w["overlap_edges"] for w in waves if not w["warmup"]),
      "waves": waves,
    }
  except CaptureError:
    raise
  except (OSError, KeyError, TypeError, ValueError, IndexError, AttributeError, struct.error) as exc:
    raise CaptureError("INCOMPLETE", f"missing or malformed B evidence: {exc}") from exc
