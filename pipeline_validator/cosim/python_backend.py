"""PythonTileBackend: zero-drift `TilePort` adapter over `ComputeTile` (C022 / W1-02).

Invariants:
- `PythonTileBackend` is the sole execution owner of an un-replaced Python Tile (`backend_kind="python"`).
- `send(msg)` validates pure-value payloads, packs through `wire.py`, reserves G2T channel credit,
  and enqueues into `_outbox`. It NEVER calls `tile.step()` or `uce.step()` and NEVER advances
  simulation cycles or PMU counters.
- `step(cycle, freeze_new_work=...)` executes at most once per integer `cycle`:
  1. Drains `_outbox` through `wire.Rx` and enforces launch/Context generation monotonicity:
     a `TASK_PLAN`, `TASK_COMMIT`, or `TASK_COMMIT_FINAL` carrying a retired `launch_generation`
     or `ctx_generation` is rejected with `stale_plan_rejected += 1`, emits `ACK(outcome="STALE")`,
     and mutates zero Tile state (instruction `op_seq_hint` is never accepted as launch identity).
  2. Advances `self.tile.step(cycle, freeze_new_work=freeze_new_work)` exactly once.
  3. Asserts per-(channel, direction) credit conservation (`available + in_flight + occupancy == cap`).
"""

from __future__ import annotations

from collections import deque
from collections.abc import Mapping
from typing import Any

from ..tile import ComputeTile
from . import wire
from .tile_port import BackendKind, BoundaryMessage, ChannelCreditLedger, CuLastUseReceipt, TaskKey


class PythonTileBackend:
  """`TilePort` implementation wrapping a pure-Python `ComputeTile` with zero behavioral drift."""

  gate_notify_consumer = True

  def __init__(self, tile: ComputeTile, *, channel_capacities: Mapping[str, int] | None = None) -> None:
    self.tile = tile
    self.credits = ChannelCreditLedger(channel_capacities)
    self._rx = wire.Rx()
    self._tx_seq: dict[tuple[str, str], int] = {}
    self._outbox: deque[tuple[BoundaryMessage, bytes]] = deque()
    self._inbound: deque[BoundaryMessage] = deque()
    self._last_step_cycle: int | None = None
    self.steps_run = 0
    self.live_run_generation = 0
    self.live_launch_generation = 0
    self.stale_plan_rejected = 0
    self.accepted_plans: dict[int, dict[str, int]] = {}
    self.gate_notifications: list[tuple[str, str, int]] = []
    # Full C017 lifecycle + Option A MATRIX_LAST_USE state for C022 pure-Python equivalence.
    self._pool_version = 0
    self._next_arena_gen = 1
    self._tickets: dict[TaskKey, dict[str, Any]] = {}
    self._lu_pending: deque[CuLastUseReceipt] = deque()
    self._lu_committed: deque[CuLastUseReceipt] = deque()
    self._lu_hold_rem = 0

  @property
  def tile_id(self) -> int:
    return self.tile.tile_id

  @property
  def backend_kind(self) -> BackendKind:
    return "python"

  def advance_launch_watermark(self, launch_generation: int) -> None:
    if launch_generation > self.live_launch_generation:
      self.live_launch_generation = launch_generation

  def can_accept_context(self, context_id: int | None = None) -> bool:
    return self.tile.can_accept_context(context_id)

  def outbox_ready(self, channel: str = "CTRL") -> bool:
    return self.credits.pool(channel, "G2T").can_send()

  def g2t_accepted_seq(self, channel: str) -> int:
    return self._tx_seq.get((channel, "G2T"), 0) - self.credits.pool(channel, "G2T").in_flight - 1

  def send(self, msg: BoundaryMessage) -> bytes:
    """Enqueue one G2T `BoundaryMessage` without stepping `ComputeTile` or `TileUCE`."""
    if not isinstance(msg, BoundaryMessage):
      raise TypeError(f"PythonTileBackend.send requires BoundaryMessage, got {type(msg).__name__}")
    if msg.direction != "G2T":
      raise ValueError(f"PythonTileBackend.send accepts only G2T messages, got {msg.direction}")
    link = (msg.channel, "G2T")
    seq = self._tx_seq.get(link, 0)
    stamped = BoundaryMessage(
      message_type=msg.message_type,
      channel=msg.channel,
      direction="G2T",
      fields=msg.fields,
      message_seq=seq,
      op_seq_hint=msg.op_seq_hint,
      payload=msg.payload,
    )
    blob = stamped.pack_wire()
    self.credits.pool(msg.channel, "G2T").reserve_on_send()
    self._tx_seq[link] = seq + 1
    self._outbox.append((stamped, blob))
    return blob

  def poll_inbound(self) -> bool:
    return bool(self._inbound)

  def pop_inbound(self) -> BoundaryMessage | None:
    if not self._inbound:
      return None
    msg = self._inbound.popleft()
    self.credits.pool(msg.channel, "T2G").consume_and_return()
    return msg

  def pop_matrix_last_use(self) -> CuLastUseReceipt | None:
    """Pop one committed Option A MATRIX_LAST_USE receipt (C022 parity with RtlTileBackend)."""
    if not self._lu_committed:
      return None
    return self._lu_committed.popleft()

  def set_last_use_hold_cycles(self, hold_cycles: int) -> None:
    """Apply Option A backpressure cycles to pending MATRIX_LAST_USE offers."""
    if isinstance(hold_cycles, bool) or not isinstance(hold_cycles, int) or hold_cycles < 0:
      raise ValueError(f"hold_cycles must be a non-negative int, got {hold_cycles!r}")
    self._lu_hold_rem = hold_cycles

  def offer_matrix_last_use(self, receipt: CuLastUseReceipt) -> None:
    """Stage a Tile-side MATRIX_LAST_USE offer (committed at step() when ready and Task is live)."""
    if not isinstance(receipt, CuLastUseReceipt):
      raise TypeError(f"expected CuLastUseReceipt, got {type(receipt).__name__}")
    self._lu_pending.append(receipt)

  def emit_retire_ready(self, key: TaskKey, *, drain_evidence_seq: int = 1) -> None:
    """Emit RETIRE_READY for a live running Task in pure-Python C022 lifecycle runs."""
    rec = self._tickets.get(key)
    if rec is None or rec["state"] != "running":
      raise RuntimeError(f"Task {key} is not running on tile {self.tile_id}")
    rec["retire_ready"] = True
    self._emit_t2g(
      "RETIRE_READY",
      {
        **key.to_wire_fields(),
        "ctx_slot": rec["ctx_slot"],
        "ctx_generation": rec["ctx_generation"],
        "drain_evidence_seq": drain_evidence_seq,
      },
    )

  def _emit_t2g(self, message_type: str, fields: dict[str, Any]) -> None:
    spec = wire.MESSAGES[wire.MSG_INDEX[message_type]]
    ch = wire.CHANNELS[spec["channel"]]
    link = (ch, "T2G")
    seq = self._tx_seq.get(link, 0)
    msg = BoundaryMessage(
      message_type=message_type, channel=ch, direction="T2G", fields=fields, message_seq=seq
    )
    _ = msg.pack_wire()
    pool = self.credits.pool(ch, "T2G")
    pool.reserve_on_send()
    pool.accept_into_receiver()
    self._tx_seq[link] = seq + 1
    self._inbound.append(msg)

  def _process_outbox(self) -> None:
    while self._outbox:
      msg, blob = self._outbox.popleft()
      g2t_pool = self.credits.pool(msg.channel, "G2T")
      g2t_pool.accept_into_receiver()
      port = (wire.CHANNELS.index(msg.channel), wire.DIRS.index("G2T"))
      decoded = BoundaryMessage.from_wire(blob, expected_port=port)
      code, _words = self._rx.deliver(port, blob)
      g2t_pool.consume_and_return()

      mtype = decoded.message_type
      vals = decoded.fields
      if code == "STALE_GENERATION":
        self.stale_plan_rejected += 1
        if "txn_id" in vals:
          self._emit_t2g(
            "ACK",
            {
              "txn_id": int(vals["txn_id"]),
              "ack_for_message_type": mtype,
              "op_seq": 0,
              "outcome": "STALE",
              "wait_reason": None,
            },
          )
        continue
      if code != "OK":
        if "txn_id" in vals:
          self._emit_t2g(
            "ACK",
            {
              "txn_id": int(vals["txn_id"]),
              "ack_for_message_type": mtype,
              "op_seq": 0,
              "outcome": "FAULT",
              "wait_reason": None,
            },
          )
        continue

      if mtype == "RUN_BEGIN":
        rgen = int(vals["run_generation"])
        if rgen >= self.live_run_generation:
          self.live_run_generation = rgen
      elif mtype in ("TASK_PLAN", "TASK_COMMIT", "TASK_COMMIT_FINAL"):
        lgen = int(vals["launch_generation"])
        # Launch identity is strictly `launch_generation` (and `ctx_generation` via wire.Rx), NEVER
        # an instruction `op_seq_hint`: even a huge op_seq_hint cannot rescue a retired launch.
        if lgen < self.live_launch_generation:
          self.stale_plan_rejected += 1
          self._emit_t2g(
            "ACK",
            {
              "txn_id": int(vals["txn_id"]),
              "ack_for_message_type": mtype,
              "op_seq": 0,
              "outcome": "STALE",
              "wait_reason": None,
            },
          )
          continue
        self.live_launch_generation = lgen
        txn_id = int(vals["txn_id"])
        tkey = TaskKey(
          launch_generation=lgen,
          root_launch_generation=int(vals["root_launch_generation"]),
          dispatch_ordinal=int(vals["dispatch_ordinal"]),
          task_id=int(vals["task_id"]),
          context_handle=int(vals["context_handle"]),
        )
        if mtype == "TASK_PLAN":
          self.accepted_plans[txn_id] = {
            "launch_generation": lgen,
            "dispatch_ordinal": int(vals["dispatch_ordinal"]),
            "task_id": int(vals["task_id"]),
          }
          self._tickets[tkey] = {
            "state": "planned",
            "txn_id": txn_id,
            "ctx_slot": 0,
            "ctx_generation": 0,
            "arena_alloc_gen": 0,
            "cancelled": False,
            "retire_ready": False,
          }
          outcome = "ACCEPTED"
        elif mtype == "TASK_COMMIT":
          rec = self._tickets.get(tkey)
          if rec is not None:
            rec["state"] = "held"
            rec["txn_id"] = txn_id
            rec["ctx_slot"] = int(vals["ctx_slot"])
            rec["ctx_generation"] = int(vals["ctx_generation"])
          self._pool_version += 1
          outcome = "HOLD_READY"
        else:
          rec = self._tickets.get(tkey)
          arena_gen = self._next_arena_gen
          self._next_arena_gen += 1
          if rec is not None:
            rec["state"] = "running"
            rec["txn_id"] = txn_id
            rec["ctx_slot"] = int(vals["ctx_slot"])
            rec["ctx_generation"] = int(vals["ctx_generation"])
            rec["arena_alloc_gen"] = arena_gen
          self._pool_version += 1
          outcome = "ACCEPTED"
        self._emit_t2g(
          "ACK",
          {
            "txn_id": txn_id,
            "ack_for_message_type": mtype,
            "op_seq": 0,
            "outcome": outcome,
            "wait_reason": None,
          },
        )
        if mtype in ("TASK_COMMIT", "TASK_COMMIT_FINAL"):
          rec = self._tickets.get(tkey)
          arena_gen_out = int(rec["arena_alloc_gen"]) if rec is not None else 0
          self._emit_t2g(
            "RESOURCE_UPDATE",
            {
              "tile_id": self.tile_id,
              "ctx_slot": int(vals["ctx_slot"]),
              "ctx_generation": int(vals["ctx_generation"]),
              "version": self._pool_version,
              "arena_alloc_gen": arena_gen_out,
            },
          )
      elif mtype == "TASK_BIND_DESC":
        continue
      elif mtype == "TASK_BIND":
        txn_id = int(vals["txn_id"])
        self._emit_t2g(
          "ACK",
          {
            "txn_id": txn_id,
            "ack_for_message_type": "TASK_BIND",
            "op_seq": 0,
            "outcome": "ACCEPTED",
            "wait_reason": None,
          },
        )
      elif mtype == "TICKET_ROLLBACK":
        txn_id = int(vals["txn_id"])
        tkey = TaskKey(
          launch_generation=int(vals["launch_generation"]),
          root_launch_generation=int(vals["root_launch_generation"]),
          dispatch_ordinal=int(vals["dispatch_ordinal"]),
          task_id=int(vals["task_id"]),
          context_handle=int(vals["context_handle"]),
        )
        rec = self._tickets.get(tkey)
        if rec is None:
          outcome = "STALE"
        elif rec["state"] == "running":
          outcome = "FAULT"
        else:
          was_held = rec["state"] != "planned"
          del self._tickets[tkey]
          self._drop_pending_lu(tkey)
          if was_held:
            self._pool_version += 1
          outcome = "COMPENSATED"
        self._emit_t2g(
          "ACK",
          {
            "txn_id": txn_id,
            "ack_for_message_type": "TICKET_ROLLBACK",
            "op_seq": 0,
            "outcome": outcome,
            "wait_reason": None,
          },
        )
        if outcome == "COMPENSATED":
          self._emit_t2g(
            "RESOURCE_UPDATE",
            {
              "tile_id": self.tile_id,
              "ctx_slot": int(vals["ctx_slot"]),
              "ctx_generation": int(vals["ctx_generation"]),
              "version": self._pool_version,
              "arena_alloc_gen": 0,
            },
          )
      elif mtype == "CANCEL_TASK":
        tkey = TaskKey(
          launch_generation=int(vals["launch_generation"]),
          root_launch_generation=int(vals["root_launch_generation"]),
          dispatch_ordinal=int(vals["dispatch_ordinal"]),
          task_id=int(vals["task_id"]),
          context_handle=int(vals["context_handle"]),
        )
        rec = self._tickets.get(tkey)
        if rec is not None and rec["state"] == "running":
          rec["cancelled"] = True
          self._drop_pending_lu(tkey)
          if not rec["retire_ready"]:
            rec["retire_ready"] = True
            self._emit_t2g(
              "RETIRE_READY",
              {
                **tkey.to_wire_fields(),
                "ctx_slot": rec["ctx_slot"],
                "ctx_generation": rec["ctx_generation"],
                "drain_evidence_seq": 1,
              },
            )
      elif mtype == "RETIRE":
        tkey = TaskKey(
          launch_generation=int(vals["launch_generation"]),
          root_launch_generation=int(vals["root_launch_generation"]),
          dispatch_ordinal=int(vals["dispatch_ordinal"]),
          task_id=int(vals["task_id"]),
          context_handle=int(vals["context_handle"]),
        )
        rec = self._tickets.get(tkey)
        if (
          rec is not None
          and rec["state"] == "running"
          and rec["retire_ready"]
          and rec["arena_alloc_gen"] == int(vals["arena_alloc_gen"])
        ):
          status = "ERROR" if rec["cancelled"] else "DONE"
          del self._tickets[tkey]
          self._drop_pending_lu(tkey)
          self._pool_version += 1
          self._emit_t2g(
            "TASK_COMPLETION", {**tkey.to_wire_fields(), "status": status, "first_fault_ref": 0}
          )
      elif mtype == "QUERY_CAPS":
        self._emit_t2g(
          "CAPS_RESP",
          {
            "txn_id": int(vals["txn_id"]),
            "context_count": len(self.tile.l1_frames),
            "program_slots": 2,
            "stream_supported": True,
          },
        )
      elif mtype == "GATE_NOTIFY":
        self.gate_notifications.append(
          (str(vals["level"]), str(vals["state"]), int(vals["profile_generation"]))
        )

  def _drop_pending_lu(self, key: TaskKey) -> None:
    if self._lu_pending:
      self._lu_pending = deque(r for r in self._lu_pending if r.task_key != key)

  def _step_last_use_channel(self) -> None:
    # Option A single-edge handshake parity: drop offers for cancelled/exited Tasks before
    # checking backpressure; while held (`_lu_hold_rem > 0`), decrement once per cycle without
    # committing; when ready, commit one head receipt into `_lu_committed`.
    while self._lu_pending:
      head = self._lu_pending[0]
      rec = self._tickets.get(head.task_key)
      if rec is not None and (rec["state"] != "running" or rec["cancelled"]):
        self._lu_pending.popleft()
        continue
      if self._lu_hold_rem > 0:
        self._lu_hold_rem -= 1
        break
      self._lu_committed.append(self._lu_pending.popleft())
      break

  def step(self, cycle: int, *, freeze_new_work: bool = False) -> None:
    """Advance this Python Tile once in `cycle` (never twice in the same cycle)."""
    if self._last_step_cycle == cycle:
      raise RuntimeError(f"PythonTileBackend(tile={self.tile_id}) stepped twice in cycle {cycle}")
    self._last_step_cycle = cycle
    self.steps_run += 1
    self._process_outbox()
    self._step_last_use_channel()
    self.tile.step(cycle, freeze_new_work=freeze_new_work)
    self.credits.assert_conserved()

  def drain_context_terminals(self):
    return self.tile.drain_context_terminals()

  def retire_external_events(self, events: set[str] | tuple[str, ...]) -> None:
    self.tile.retire_external_events(events)

  def request_cancel(self, cycle: int) -> None:
    self.tile.uce._clear_engine_queues(unregister=True)
    self.tile.mfe.begin_reset_drain(cycle)

  def reset(self) -> None:
    self._outbox.clear()
    self._inbound.clear()
    self.credits.reset()
    self._rx = wire.Rx()
    self._tx_seq.clear()
    self._last_step_cycle = None
    self.accepted_plans.clear()
    self.gate_notifications.clear()
    self._pool_version = 0
    self._next_arena_gen = 1
    self._tickets.clear()
    self._lu_pending.clear()
    self._lu_committed.clear()
    self._lu_hold_rem = 0
    self.tile.reset()

  def credit_invariant_holds(self) -> bool:
    return self.credits.conserved()

  def snapshot(self) -> dict[str, Any]:
    snap = self.tile.snapshot()
    return {
      **snap,
      "backend_kind": self.backend_kind,
      "port_credits_ok": self.credits.conserved(),
      "stale_plan_rejected": self.stale_plan_rejected,
    }
