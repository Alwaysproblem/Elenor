"""OneTile workload port. The optional T040 journal observes P1 and Group ownership, never readiness."""

from __future__ import annotations

import ctypes
import hashlib
import json
from pathlib import Path
from typing import TYPE_CHECKING, Any

from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError
from pipeline_validator.cosim import abi, wire
from pipeline_validator.cosim.rtl_backend import RtlTileBackend, TickObservation
from pipeline_validator.cosim.tile_port import BoundaryMessage
from pipeline_validator.runtime.program_table import ProgramIdentity

if TYPE_CHECKING:
  from pipeline_validator.tile_group import TileGroup


SCHEMA = "cn_cu_workload_boundary/v1"
# Separate from both watchdog and DUT queue capacities. Headers and body beats each spend one slot.
MAX_BEATS = 65536
MAX_TICKETS = 256
MAX_FILE_BYTES = 64 << 20


class WorkloadPort(RtlTileBackend):
  """Keep the original workload observations; opt in to complete, separately saved P1 evidence."""

  def __init__(self, library: Path, out: Path, *, record_boundary: bool = False, **kwargs: Any) -> None:
    self.requests: list[dict[str, Any]] = []
    self.task_events: list[dict[str, Any]] = []
    self.admission_edges: list[dict[str, Any]] = []
    self.write_ack_by_owner: dict[tuple[int, int], int] = {}
    self.first_admission_edge: int | None = None
    self.final_l2_ack_edge: int | None = None
    self._write_txn_owner: dict[int, tuple[int, int]] = {}
    self._cycle = 0
    self._record = record_boundary
    self._edge = 0
    self._sampled = 0
    self._error = ""
    self._beats = 0
    self._messages: list[dict[str, Any]] = []
    self._last_header: dict[tuple[str, str], dict[str, Any]] = {}
    self._routes: list[dict[str, Any]] = []
    self._tickets: dict[int, dict[str, Any]] = {}
    self._reply_queue: list[dict[str, Any]] = []
    super().__init__(0, library=library, is_unit_stub=False, incomplete_out_dir=out, **kwargs)
    self._handle = self.abi._sim
    self.attach_observer(self._observe)

  def task_window(self) -> dict[str, int]:
    start, end = self.first_admission_edge, self.final_l2_ack_edge
    if start is None or end is None:
      raise CaptureError("INCOMPLETE", "missing admission or L2 write ACK edge")
    return {"admission_edge": start, "final_l2_ack_edge": end, "task_window_edges": end - start + 1}

  def _beat(self, direction: str, channel: str, data: bytes, body: bool, handle: int | None = None) -> None:
    self._beats += 1
    if self._beats > MAX_BEATS:
      self._error = "boundary beat overflow"
      return
    link = (direction, channel)
    if body:
      self._last_header[link].setdefault("body", []).append([self._edge, data.hex()])
      return
    header = wire.unpack(data, (wire.CHANNELS.index(channel), wire.DIRS.index(direction)))
    row: dict[str, Any] = {
      "edge": self._edge,
      "type": header.message,
      "seq": header.message_seq,
      "fields": {k: v.hex() if isinstance(v, bytes) else v for k, v in header.values.items()},
    }
    if handle is not None:
      row["install_handle"] = handle
    self._messages.append(row)
    self._last_header[link] = row

  def _observe(self, tick: TickObservation) -> None:
    self._cycle = tick.cycle
    if self._record:
      if self._error:
        return
      if tick.posedge != self._edge + 1 or self._edge != self._sampled or tick.posedge >= 1 << 32:
        self._error = "non-contiguous DUT session or missing Group sample"
        return
      self._edge = tick.posedge
      for i, rec in enumerate(tick.records):
        if rec.is_t2g:
          handle = rec.metadata_value if rec.metadata_kind == abi.CN_META_INSTALL_HANDLE else None
          self._beat("T2G", self._ch_by_slot[rec.slot_id][0], rec.data, i in tick.t2g_body, handle)
    for beat in tick.g2t_accepted:
      if self._record:
        self._beat("G2T", beat.channel, beat.beat, beat.beat_index != 0)
      if beat.beat_index != 0:
        continue
      if beat.message_type == "TASK_COMMIT":
        if self.first_admission_edge is None:
          self.first_admission_edge = tick.posedge
        fields = wire.unpack(beat.beat).values
        self.admission_edges.append(
          {"edge": tick.posedge, "ctx_slot": fields["ctx_slot"], "ctx_generation": fields["ctx_generation"]}
        )
      elif beat.message_type == "MEM_RSP":
        txn = wire.unpack(beat.beat).values["txn_id"]
        if txn in self._write_txn_owner:
          self.write_ack_by_owner[self._write_txn_owner[txn]] = tick.posedge
          self.final_l2_ack_edge = tick.posedge

  def send(self, msg: BoundaryMessage) -> bytes:
    header = super().send(msg)
    if self._record and not self._error and msg.message_type == "MEM_RSP":
      # What NativeTileServices returned, before any P1 stall. Not itself evidence of an ACK.
      if len(self._reply_queue) >= MAX_BEATS:
        self._error = "boundary response overflow"
      else:
        self._reply_queue.append({"edge": self._edge, "header": header.hex()})
    return header

  def pop_inbound(self) -> BoundaryMessage | None:
    msg = super().pop_inbound()
    if msg is None or self._error:
      return msg
    if msg.message_type == "MEM_REQ":
      self.requests.append({**msg.fields, "payload_hex": msg.payload.hex()})
      if msg.fields["mem_op"]:
        self._write_txn_owner[msg.fields["txn_id"]] = (msg.fields["ctx_slot"], msg.fields["ctx_generation"])
    elif msg.message_type in ("PHASE_SIGNAL", "RETIRE_READY", "TASK_COMPLETION"):
      self.task_events.append({"type": msg.message_type, "cycle": self._cycle, "fields": msg.fields})
    return msg

  def after_step(self, cycle: int, group: TileGroup) -> None:
    """Group.step advances the port before consuming ACKs, acquiring refs and enqueueing TASK_PLAN."""
    if not self._record or self._error:
      return
    if (
      self._handle is not self.abi._sim
      or group.boundary_ports.get(0) is not self
      or cycle != self._cycle
      or self._sampled + 1 != self._edge
    ):
      self._error = "boundary observer detached from live Tile or Group step"
      return
    self._sampled = self._edge
    # dispatch_role registers a Grid Route even if its Tile slot or CTRL link is busy. The ticket
    # and TASK_PLAN can follow much later. Sample the registration step itself, not a cycle delta.
    if group._route_sequence != len(self._routes):
      for route in group._grid_routes.values():
        if route.ready_seq < len(self._routes):
          continue
        trace = group._role_trace[route.event_id]
        if (
          route.ready_seq != len(self._routes)
          or trace.start_cycle != cycle
          or len(self._routes) >= MAX_TICKETS
          or 0 not in route.expected
        ):
          self._error = "missing Grid registration or boundary route overflow"
          return
        self._routes.append(
          {
            "task_key": group.admission._task_key(route.expected[0]).to_wire_fields(),
            "ctx_slot": route.binding.context_id,
            "route_seq": route.ready_seq,
            "enqueue_edge": self._edge,
            "group_cycle": cycle,
          }
        )
    for ticket in group.admission.tickets.values():
      row = self._tickets.get(ticket.txn_id)
      if row is None:
        if ticket.created_cycle != cycle or len(self._tickets) >= MAX_TICKETS:
          self._error = "missing ticket enqueue or boundary ticket overflow"
          return
        row = {
          "txn_id": ticket.txn_id,
          "plan_seq": ticket.stage_seq["TASK_PLAN"],
          "plan_enqueue_edge": self._edge,
          "route_seq": ticket.route.ready_seq,
          "task_key": ticket.key.to_wire_fields(),
        }
        self._tickets[ticket.txn_id] = row
      if not ticket.program_ref_owned or "accepted_edge" in row:
        continue
      if "acquire_edge" in row and not ticket.accepted:
        continue
      fields = ticket.bind_program
      digest = fields["package_hash"]
      if not isinstance(digest, bytes):
        self._error = "missing PROGRAM binding digest"
        return
      identity = ProgramIdentity(int(fields["program_id"]), int(fields["version"]), digest)
      view = group.program_table.view(identity, ticket.tile_id)
      if view is None or not view.refs or view.invalidate_sent:
        self._error = "missing live PROGRAM reference"
        return
      if "acquire_edge" not in row:
        row.update(
          acquire_edge=self._edge,
          pending=ticket.program_wire_ready_required,
          acquire_handle=view.local_handle,
          completion_id=view.completion_id,
        )
      if ticket.accepted:
        if view.completion_id != row["completion_id"]:
          self._error = "residency changed between BIND and FINAL"
          return
        row.update(
          accepted_edge=self._edge,
          program_id=view.identity.program_id,
          version=view.identity.version,
          package_hash=view.identity.package_hash.hex(),
          slot=view.slot_address,
          epoch=view.epoch,
          local_handle=view.local_handle,
          ready_seq=group.program_ready_wire_seq(ticket.tile_id, view.identity, view.epoch),
          bindings=[
            {
              "binding_id": bid,
              "generation": handle.generation,
              "allocation_id": handle.allocation_id,
              "backing_id": handle.backing_id,
              "bytes": handle.size_bytes,
            }
            for bid, handle in ticket.memory_bindings.items()
          ],
        )

  def save_boundary(self, dest: Path) -> None:
    if not self._record:
      return
    if self._error or self.observer_errors:
      raise CaptureError("INCOMPLETE", self._error or self.observer_errors[0])
    if self._handle is None or self._handle is not self.abi._sim or self._sampled != self._edge:
      raise CaptureError("INCOMPLETE", "missing live boundary session endpoint")
    data = {
      "schema": SCHEMA,
      "session": hashlib.sha256((dest / "manifest.json").read_bytes()).hexdigest(),
      "last_edge": self._sampled,
      "beat_count": self._beats,
      "routes": self._routes,
      "tickets": list(self._tickets.values()),
      "reply_queue": self._reply_queue,
      "messages": self._messages,
    }
    encoded = json.dumps(data, separators=(",", ":"), sort_keys=True).encode() + b"\n"
    if len(encoded) > MAX_FILE_BYTES:
      raise CaptureError("INCOMPLETE", "boundary byte overflow")
    (dest / "boundary.json").write_bytes(encoded)

  def closure_pending(self) -> bool:
    fn = getattr(self.abi._lib, "bp_cu_closure_pending_v1", None)
    if fn is None:
      return False
    fn.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
    fn.restype = ctypes.c_int
    pending = ctypes.c_uint32()
    if fn(self.abi._sim, ctypes.byref(pending)) != abi.CN_OK:
      raise CaptureError("INCOMPLETE", "CU endpoint observation rejected")
    return bool(pending.value)
