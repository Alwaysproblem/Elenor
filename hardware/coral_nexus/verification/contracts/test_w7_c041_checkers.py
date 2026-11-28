"""C041 G2 trace checkers: contract-level unit tests on synthetic archives (W7-03 kill suite).

Every archive here is BUILT BY HAND in the on-disk format of `c041_trace`; it is not a DUT run and
never leaves the test. The runner refuses a stub-backed archive the PASS it would otherwise earn
(KIND_NOT_ALLOWED), so nothing in this file is or can become G2 evidence. What is tested:

  the coherent synthetic run passes C1, C2 and C3 at checker level
  a missing probe is BLOCKED, never inferred; a probe tail without its trailer is not trusted
  an empty window fails every checker; a tampered file is REJECTED by hash
  a seq gap and a double release are caught even after the seal and hashes are recomputed
  the mutation driver: re-sealed seq gap / early read / duplicate reclaim copies are killed by the
  behavioral code only (the copy's integrity stays clean) and the source is never written
  the observer round trip (hand-made TickObservation -> sealed archive -> runner) and the optional
  `g2t_not_before` first-presentation delay (unit stub library; skipped when it is not built)

Card pass-condition clauses (G2_scalar.md C041 step 4): "checker G2 子集跑真实窗口 ... 负例注入 (seq
断档/消费者早读/双重回收) 先 RED 后 GREEN" -> the positive shape is the GREEN reference and each
mutant asserts the exact behavioral code (RED) with a clean archive integrity.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import struct
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

H = Path(__file__).resolve().parents[2]
REPO = H.parents[1]
for _path in (REPO, H / "scripts/lib", H / "verification"):
  if str(_path) not in sys.path:
    sys.path.insert(0, str(_path))

import w7_trace as w7  # noqa: E402
from checkers import c1_format, c2_partial_order, c3_conservation, runner  # noqa: E402

from pipeline_validator.cosim import abi as cn_abi, c041_trace as fmt, wire  # noqa: E402
from pipeline_validator.cosim.tile_port import DEFAULT_CHANNEL_CREDITS  # noqa: E402

TILE = 0
TASK = {
  "launch_generation": 1,
  "root_launch_generation": 1,
  "dispatch_ordinal": 0,
  "task_id": 7,
  "context_handle": 0,
}
CTX = {"ctx_slot": 0, "ctx_generation": 3}
BANKS = 16
LEDGER_USER = 65280  # fixture per-bank user bytes of the Tile ledger
L2_USER = 65536  # fixture per-bank user SPM bytes of the Group pool
LAST_CYCLE = 50
CONFIG_REFS = {
  "seed_list": ["golden-input-sha256"],
  "backpressure_config_ref": "ready_seed=0;no t2g ready override",
  "inject_plan_ref": "none",
  "delay_config_ref": "g2t_not_before=none",
}
STUB_LIBRARY = cn_abi.DEFAULT_STUB


def _sha(data: bytes) -> str:
  return hashlib.sha256(data).hexdigest()


def _dumps(value: Any) -> str:
  return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _codes(report: dict[str, Any], checker: str) -> set[str]:
  return {f["code"] for c in report["checker"] if c["name"] == checker for f in c["findings"]}


def _status(report: dict[str, Any]) -> dict[str, str]:
  return {c["name"]: c["status"] for c in report["checker"]}


class Builder:
  """Hand-built archive in the exact on-disk shape `c041_trace` writes."""

  def __init__(self, *, ticks: bool = True) -> None:
    self.records: list[dict[str, Any]] = []
    self.meta: list[dict[str, Any]] = []
    self.owner_events: list[dict[str, Any]] = []
    self.samples: list[dict[str, Any]] = []
    self.probe: list[str] = []
    self.lanes = 0
    self.seq = 0
    self.msg_seq: dict[tuple[str, str], int] = {}
    self.held: dict[str, int] = {}
    if ticks:  # the observer journals every tick, idle or not
      for cycle in range(1, LAST_CYCLE + 1):
        self.meta.append(
          {
            "record_kind": "tick",
            "cycle": cycle,
            "tile_id": TILE,
            "edge_ordinal": cycle,
            "presented": [],
            "withheld": [],
            "accepted": 0,
          }
        )

  def _record(
    self,
    cycle: int,
    channel: str,
    direction: str,
    kind: str,
    payload: bytes,
    identity: dict[str, Any],
    meta: dict[str, Any],
    message_seq: int | None = None,
  ) -> int:
    seq = self.seq
    self.seq += 1
    digest = _sha(payload)
    record: dict[str, Any] = {
      "seq": seq,
      "cycle": cycle,
      "phase": "P1",
      "protocol": channel,
      "dir": "req" if direction == "G2T" else "resp",
      "port": f"tile{TILE}.{channel}",
      "valid": True,
      "ready": True,
      "accepted": True,
      "len": len(payload),
      "payload_hash": digest,
      "reliability": "R1",
      "kind": kind,
      "payload_bytes": payload,
      "blob_ref": digest,
      "r1_seq": seq,
      "t_id": "T-01",
      "identity": identity,
    }
    if message_seq is not None:
      record["message_seq"] = message_seq
    self.records.append(record)
    self.meta.append({"seq": seq, "cycle": cycle, "tile_id": TILE, "edge_ordinal": cycle, **meta})
    return seq

  def header(self, cycle: int, message_type: str, fields: dict[str, Any]) -> int:
    spec = wire.MESSAGES[wire.MSG_INDEX[message_type]]
    channel, direction = wire.CHANNELS[spec["channel"]], wire.DIRS[spec["dir"]]
    message_seq = self.msg_seq.get((channel, direction), 0)
    self.msg_seq[(channel, direction)] = message_seq + 1
    payload = wire.pack(message_type, fields, message_seq=message_seq)
    identity = {"tile_id": TILE, **{k: v for k, v in fields.items() if k in fmt.IDENTITY_FIELDS}}
    return self._record(
      cycle,
      channel,
      direction,
      message_type,
      payload,
      identity,
      {
        "record_kind": f"{direction.lower()}_header",
        "channel": channel,
        "message_type": message_type,
        "message_seq": message_seq,
        "beat_index": 0,
        "beat_count": 1,
        "tx_message_type": message_type,
        "tx_message_seq": message_seq,
        "tx_not_before": 0,
      },
      message_seq,
    )

  def body(self, cycle: int, channel: str, data: bytes, message_type: str, message_seq: int) -> int:
    return self._record(
      cycle,
      channel,
      "T2G",
      fmt.KIND_BODY,
      data,
      {},
      {
        "record_kind": "t2g_body",
        "channel": channel,
        "message_type": message_type,
        "message_seq": message_seq,
        "beat_index": 1,
        "beat_count": 2,
        "metadata_kind": cn_abi.CN_META_NONE,
        "metadata_value": 0,
      },
    )

  def retire(self, cycle: int, op_seq: int) -> None:
    words = [0] * 16
    words[0], words[1], words[2], words[4], words[5] = (
      CTX["ctx_slot"],
      CTX["ctx_generation"],
      op_seq,
      0x1000 + 4 * op_seq,
      0x00000013,
    )
    payload = struct.pack("<16I", *words)
    self.lanes += 1
    self._record(
      cycle,
      "CTRL",
      "T2G",
      fmt.KIND_RETIRE,
      payload,
      {"tile_id": TILE, "ctx_slot": words[0], "ctx_generation": words[1], "op_seq": op_seq, "subop_id": 0},
      {
        "record_kind": "retire_lane",
        "lane": 0,
        "metadata_kind": cn_abi.CN_META_RETIRE_EDGE,
        "metadata_value": cycle,
      },
    )

  def owner(
    self,
    cycle: int,
    thread: str,
    name: str,
    args: dict[str, Any],
    *,
    track: str = "TileGroup",
    method: str = "instant",
    value: int | None = None,
  ) -> None:
    event: dict[str, Any] = {
      "ordinal": len(self.owner_events),
      "cycle": cycle,
      "position": "p4",
      "after_seq": self.seq - 1,
      "method": method,
      "track": track,
      "thread": thread,
      "name": name,
      "args": args,
    }
    if value is not None:
      event["value"] = value
    self.owner_events.append(event)

  def sample(
    self,
    cycle: int,
    *,
    pins: int,
    backings: int,
    completed: int,
    released: int,
    t2g_write_open: bool = False,
  ) -> None:
    credits = {}
    for channel, capacity in DEFAULT_CHANNEL_CREDITS.items():
      for direction in ("G2T", "T2G"):
        occupancy = 1 if (t2g_write_open and channel == "MEMORY" and direction == "T2G") else 0
        credits[f"{channel}.{direction}"] = {
          "capacity": capacity,
          "available": capacity - occupancy,
          "in_flight": 0,
          "occupancy": occupancy,
        }
    per_bank = [{"bank_id": bank, "allocated_bytes": 0, "free_bytes": L2_USER} for bank in range(BANKS)]
    group = {
      "profile": {
        "initialized": True,
        "run_generation": 0,
        "active_modes": {"l1": "scalar", "l2": "scalar"},
        "generations": {"l1": 1, "l2": 1},
        "issue_gates": {"l1": False, "l2": False},
      },
      "l2": {
        **dict.fromkeys(c3_conservation.L2_LIVE, 0),
        "per_bank_occupancy": per_bank,
        "user_spm_per_bank": L2_USER,
        "allocated_bytes": 0,
        "free_bytes": BANKS * L2_USER,
        "live_backings": backings,
        "pin_count": pins,
      },
      "task_leases": {"active": 1 if pins else 0, "routes": 1 if backings else 0, "retiring": 0},
      "scheduler": {
        "active_contexts": 1 if backings else 0,
        "contexts": [],
        "reserved_l2_bytes": 0,
        "live_l2_bytes": 0,
      },
      "event_table": {"capacity": 4096, "reserved": 0, "quota_reserved": 0, "active": 0, "peak_active": 1},
      "pending_context_admissions": [],
      "unclosed": [],
      "program_refs": {"0": {"0": 0}},
    }
    # Production shape (c041_trace._GROUP_SAMPLERS): the resource payload sits in the "group"
    # entry; retirement, gate_wake, admission and native_services are siblings of it.
    sampler_map = {
      "group": group,
      "retirement": {
        "stats": {"task_completions": completed},
        "pending": 0,
        "phases": {"ready": 0, "authorized": 0},
      },
      "gate_wake": {
        "closed": {"l1": False, "l2": False},
        "epochs": {"l1": 1, "l2": 1},
        "generations": {"l1": 1, "l2": 1},
        "pending_notifies": 0,
        "stats": {},
      },
      "admission": {
        "stats": {
          "tickets_accepted": 1,
          "tickets_completed": completed,
          "program_warm_hits": 1,
          "program_cold_installs": 0,
          "program_references_released": released,
        },
        "live": 1 - completed,
        "tickets": [],
      },
      "native_services": {"stats": {"mem_req_served": 2, "terminal_acks": 2}, "deferred": 0, "faults": {}},
    }
    self.samples.append(
      {
        "ordinal": len(self.samples),
        "cycle": cycle,
        "phase": "P4",
        "after_seq": self.seq - 1,
        "after_owner_ordinal": len(self.owner_events) - 1,
        "posedge": {str(TILE): cycle},
        "ports": {
          str(TILE): {
            "bp_status": {
              "tick_count": cycle,
              "posedge_count": cycle,
              "fatal_code": 0,
              "proto_err": 0,
              "staged_pending": 0,
              "setup_committed": 1,
              "setup_total": 1,
              "retire_records": self.lanes,
            },
            "g2t_accepted_seq": dict.fromkeys(wire.CHANNELS, -1),
            "credits": credits,
            "fatal_latched": False,
            "credit_conserved": True,
          }
        },
        "group": sampler_map,
      }
    )

  def probe_line(self, event: str, edge: int, **fields: Any) -> None:
    row: dict[str, Any] = {"edge": edge, "tile": TILE, "phase": "P1", "event": event}
    if event == "l1_ledger":
      held = fields.get("held", 0)
      row.update(
        pool_version=fields["pool_version"],
        held=[held] * BANKS,
        bound=[0] * BANKS,
        free=[LEDGER_USER - held] * BANKS,
      )
    else:
      row.update(owner={"tile_id": TILE, **CTX, **TASK}, **dict(fields.items()))
    self.probe.append(_dumps(row))


def scalar_run(directory: Path, *, backend: str = "stub", with_probe: bool = True) -> Path:
  """One coherent synthetic Task: admission, loads, a store, three retirements, early release,
  the probe-witnessed terminal chain and the parent cleanup."""
  b = Builder()
  plan = {**TASK, "txn_id": 1, "pool_epoch": 0, "pool_version": 0}
  b.header(10, "TASK_PLAN", plan)
  b.header(
    11,
    "ACK",
    {
      "txn_id": 1,
      "ack_for_message_type": "TASK_PLAN",
      "op_seq": 0,
      "outcome": "ACCEPTED",
      "wait_reason": None,
    },
  )
  b.header(
    12,
    "TASK_COMMIT",
    {**TASK, "txn_id": 1, **CTX, "pool_version": 0, "l1_reserved_bytes": 1024, "l1_stripe_bytes": 64},
  )
  b.owner(
    12,
    "Lifecycle",
    "task_lease_acquire",
    {"tile_id": TILE, **TASK, **CTX, "ctx_id": CTX["ctx_slot"]},
    track="Tile0",
  )
  b.owner(
    12,
    "Scheduler:L2",
    "context_admitted",
    {"context": "fixture", "launch_generation": TASK["launch_generation"], "slot": CTX["ctx_slot"]},
    track="TileGroup",
  )
  b.sample(12, pins=2, backings=1, completed=0, released=0)
  b.header(
    13,
    "ACK",
    {
      "txn_id": 1,
      "ack_for_message_type": "TASK_COMMIT",
      "op_seq": 0,
      "outcome": "HOLD_READY",
      "wait_reason": None,
    },
  )
  b.header(13, "RESOURCE_UPDATE", {"tile_id": TILE, **CTX, "version": 1, "arena_alloc_gen": 0})
  b.header(
    14,
    "TASK_BIND",
    {
      "program_id": 1,
      "version": 1,
      "package_hash": bytes(range(32)),
      "program_epoch": 0,
      "txn_id": 1,
      **CTX,
      "desc_count": 0,
    },
  )
  b.header(
    15,
    "ACK",
    {
      "txn_id": 1,
      "ack_for_message_type": "TASK_BIND",
      "op_seq": 0,
      "outcome": "ACCEPTED",
      "wait_reason": None,
    },
  )
  b.header(16, "TASK_COMMIT_FINAL", {**TASK, "txn_id": 1, **CTX})
  b.header(
    17,
    "ACK",
    {
      "txn_id": 1,
      "ack_for_message_type": "TASK_COMMIT_FINAL",
      "op_seq": 0,
      "outcome": "ACCEPTED",
      "wait_reason": None,
    },
  )
  b.header(17, "RESOURCE_UPDATE", {"tile_id": TILE, **CTX, "version": 1, "arena_alloc_gen": 5})
  b.sample(17, pins=2, backings=1, completed=0, released=0)
  read = {
    "tile_id": TILE,
    **CTX,
    "txn_id": 100,
    "slice_id": 0,
    "slice_count": 1,
    "arena_alloc_gen": 5,
    "binding_id": 1,
    "binding_generation": 1,
    "binding_offset": 0,
    "scope_epoch": 0,
    "mem_op": 0,
    "length": 0,
  }
  b.header(20, "MEM_REQ", read)
  b.header(
    21, "MEM_RSP", {"txn_id": 100, "slice_id": 0, "binding_generation": 1, "visibility": 1, "status": 0}
  )
  b.header(22, "MEM_REQ", {**read, "txn_id": 101, "binding_id": 2, "mem_op": 1, "length": 16})
  b.sample(22, pins=2, backings=1, completed=0, released=0, t2g_write_open=True)
  b.body(23, "MEMORY", bytes(range(16)), "MEM_REQ", 1)
  b.sample(23, pins=2, backings=1, completed=0, released=0)
  b.header(
    24, "MEM_RSP", {"txn_id": 101, "slice_id": 0, "binding_generation": 1, "visibility": 1, "status": 0}
  )
  b.header(25, "TERMINAL_ACK", {"txn_id": 100, "slice_id": 0, "slice_count": 1, "final_state": 0})
  b.header(26, "TERMINAL_ACK", {"txn_id": 101, "slice_id": 0, "slice_count": 1, "final_state": 0})
  for op_seq in range(3):
    b.retire(30 + op_seq, op_seq)
  b.header(33, "PHASE_SIGNAL", {**TASK, "direction": "input_released"})
  b.owner(
    33,
    "Scheduler:L2",
    "phase_aggregate",
    {
      "context_name": "ctx0",
      "device_slot": 0,
      **TASK,
      "phase": "input_released",
      "expected": 1,
      "seen": 1,
      "event_id": "ev_in",
    },
  )
  b.sample(33, pins=1, backings=1, completed=0, released=0)
  if with_probe:
    b.probe_line("l1_ledger", 1, pool_version=0)
    b.probe_line("l1_ledger", 13, pool_version=1, held=64)
    b.probe_line("exec_drained", 40, arena_alloc_gen=5, evidence=7)
    b.probe_line("local_reclaim", 44, arena_alloc_gen=5, pool_version_after=2)
    b.probe_line("completion_stored", 45, status=0, first_fault_ref=0)
    b.probe_line("l1_ledger", 45, pool_version=2)
  b.header(41, "RETIRE_READY", {**TASK, **CTX, "drain_evidence_seq": 31})
  b.header(42, "RETIRE", {**TASK, "tile_id": TILE, **CTX, "arena_alloc_gen": 5})
  b.header(46, "TASK_COMPLETION", {**TASK, "status": "DONE", "first_fault_ref": 0})
  b.owner(
    46,
    "Lifecycle",
    "task_lease_release",
    {"tile_id": TILE, **TASK, **CTX, "ctx_id": CTX["ctx_slot"]},
    track="Tile0",
  )
  # journal the served MEM_REQs so the C2 backing join has wire-level evidence
  b.owner(
    20,
    "Boundary:Services",
    "mem_req_served",
    {"tile_id": TILE, "txn_id": 100, "slice_id": 0, "backing_id": "arena:1:backing:1:input"},
  )
  b.owner(
    30,
    "Boundary:Services",
    "mem_req_served",
    {"tile_id": TILE, "txn_id": 101, "slice_id": 0, "backing_id": "arena:1:backing:1:input"},
  )
  b.owner(46, "Task", "group_task_done", {"event": "ev_out"})
  b.owner(
    46,
    "Memory:L2 Arena",
    "l2_extent_release",
    {
      "backing_id": "arena:1:backing:1:input",
      "arena_id": "arena:1",
      "buffer_id": "input",
      "context_name": "fixture",
      "launch_generation": TASK["launch_generation"],
      "run_generation": 0,
      "tile_id": TILE,
      "logical_bytes": 128,
      "padded_bytes": 128,
      "registered_view_allocation_ids": [],
    },
    method="instant",
    track="L2",
  )
  b.sample(46, pins=0, backings=1, completed=1, released=1)
  b.sample(47, pins=0, backings=0, completed=1, released=1)
  return write_archive(b, directory, backend=backend)


def write_archive(b: Builder, directory: Path, *, backend: str = "stub", probe: bool = True) -> Path:
  directory.mkdir(parents=True)
  (directory / fmt.BLOB_DIR).mkdir()
  marker = b.seq
  b.records.append(
    {
      "seq": marker,
      "cycle": LAST_CYCLE,
      "phase": "P4",
      "protocol": "CTRL",
      "dir": "resp",
      "port": "GROUP.WINDOW_END",
      "valid": False,
      "ready": False,
      "accepted": False,
      "len": 0,
      "payload_hash": _sha(b""),
      "reliability": "R1",
      "kind": fmt.KIND_RUN_END,
      "payload_bytes": b"",
      "r1_seq": marker,
      "t_id": "T-01",
    }
  )
  b.meta.append(
    {"seq": marker, "cycle": LAST_CYCLE, "tile_id": -1, "edge_ordinal": None, "record_kind": "marker"}
  )
  blobs: dict[str, bytes] = {}
  for record in b.records:
    payload = record["payload_bytes"]
    if payload:
      blobs[_sha(payload)] = payload
  manifest = [
    {"sha256": digest, "len": len(data), "blob_kind": "payload"} for digest, data in sorted(blobs.items())
  ]
  for kind, data in (("initial_memory", b"\x01\x02"), ("image_ref", b"\x7fELF")):
    digest = _sha(data)
    blobs[digest] = data
    manifest.append({"sha256": digest, "len": len(data), "blob_kind": kind})
  for digest, data in sorted(blobs.items()):
    (directory / fmt.BLOB_DIR / digest).write_bytes(data)
  window: dict[str, Any] = {
    "schema_ver": fmt.WINDOW_SCHEMA,
    "run_id": "synthetic-run",
    "window_id": "synthetic-window",
    "scenario_id": "synthetic-scenario",
    "t_id": "T-01",
    "window_kind": "full",
    "startup_epoch": {
      "includes_startup": True,
      "clock_ref": "TileGroup.step(cycle)",
      "first_cycle": 1,
      "first_posedge": 1,
    },
    "first_seq": 0,
    "last_seq": marker,
    "record_count": len(b.records),
    "gap_status": "none",
    "end_boundary": {"type": "run_terminal", "cycle": LAST_CYCLE},
    "blob_manifest": manifest,
    "config_refs": CONFIG_REFS,
    "records": b.records,
  }
  window["seal"] = w7.seal_window(window)
  on_disk = {
    **window,
    "records": [{**r, "payload_bytes": r["payload_bytes"].hex()} for r in window["records"]],
  }
  files: dict[str, dict[str, Any]] = {}

  def write(name: str, kind: str, data: bytes) -> None:
    (directory / name).write_bytes(data)
    files[name] = {"sha256": _sha(data), "len": len(data), "kind": kind}

  write(fmt.WINDOW_FILE, "cs1_log", (_dumps(on_disk) + "\n").encode())
  write(fmt.WIRE_META_FILE, "cs1_log", "".join(_dumps(m) + "\n" for m in b.meta).encode())
  write(fmt.OWNER_EVENTS_FILE, "owner", "".join(_dumps(e) + "\n" for e in b.owner_events).encode())
  write(fmt.SAMPLES_FILE, "sample", "".join(_dumps(s) + "\n" for s in b.samples).encode())
  probe_info: dict[str, Any] = {"status": "not_supplied"}
  if probe and b.probe:
    lines = [
      _dumps(
        {
          "schema": "cn_probe/v1",
          "tile": TILE,
          "banks": BANKS,
          "bank_bytes": 65536,
          "user_bytes": LEDGER_USER,
        }
      )
    ]
    lines += b.probe
    lines.append(_dumps({"event": "end", "records": len(lines) + 1, "complete": True}))
    write(fmt.PROBES_FILE, "probe", ("\n".join(lines) + "\n").encode())
    probe_info = {
      "status": "present",
      "source": "rtl/probes.txt",
      "sha256": files[fmt.PROBES_FILE]["sha256"],
    }
  evidence = {
    "schema": fmt.ARCHIVE_SCHEMA,
    "run_id": "synthetic-run",
    "window_id": "synthetic-window",
    "scenario_id": "synthetic-scenario",
    "t_id": "T-01",
    "window_file": fmt.WINDOW_FILE,
    "files": files,
    "blob_manifest": manifest,
    "ports": {
      str(TILE): {
        "backend_kind": backend,
        "library_path": "synthetic",
        "library_sha256": None,
        "gate_notify_consumer": True,
        "final_posedge": LAST_CYCLE,
      }
    },
    "backend_kinds": [backend],
    "cycles": {"first_tick": 1, "last_tick": LAST_CYCLE, "end": LAST_CYCLE},
    "end_boundary": {"type": "run_terminal", "cycle": LAST_CYCLE, "window_kind": "full"},
    "counts": {"records": len(b.records), "owner_events": len(b.owner_events), "samples": len(b.samples)},
    "observer": {
      "errors": {str(TILE): []},
      "sample_errors": [],
      "non_json_values": 0,
      "unserializable_lines": 0,
      "max_records": 5000000,
      "withheld_open_at_end": [],
    },
    "probe": probe_info,
    "evidence_classes": {},
    "record_model": "synthetic test fixture",
    "notes": "hand-built; never evidence of a DUT run",
  }
  (directory / fmt.EVIDENCE_FILE).write_text(json.dumps(evidence, sort_keys=True, indent=2) + "\n")
  return directory


def _rehash(directory: Path, name: str) -> None:
  """Recompute one file's manifest entry, as a careful forger would."""
  path = directory / name
  data = path.read_bytes()
  evidence_path = directory / fmt.EVIDENCE_FILE
  evidence = json.loads(evidence_path.read_text())
  evidence["files"][name] = {
    "sha256": _sha(data),
    "len": len(data),
    "kind": evidence["files"][name]["kind"],
  }
  evidence_path.write_text(json.dumps(evidence, sort_keys=True, indent=2) + "\n")


def _load_hex_window(directory: Path) -> dict[str, Any]:
  window = json.loads((directory / fmt.WINDOW_FILE).read_text())
  for record in window["records"]:
    record["payload_bytes"] = bytes.fromhex(record["payload_bytes"])
  return window


def _store_hex_window(directory: Path, window: dict[str, Any]) -> None:
  on_disk = {
    **window,
    "records": [{**r, "payload_bytes": r["payload_bytes"].hex()} for r in window["records"]],
  }
  (directory / fmt.WINDOW_FILE).write_text(_dumps(on_disk) + "\n")


# ---- positive shape ---------------------------------------------------------------------------


def test_the_coherent_shape_passes_every_checker_but_a_stub_archive_never_passes(tmp_path: Path) -> None:
  report = runner.check_archive(scalar_run(tmp_path / "stub"))
  assert _status(report) == {"C1": "PASS", "C2": "PASS", "C3": "PASS"}, json.dumps(
    report["checker"], indent=1
  )
  assert report["t_verdict"] == "REJECTED"
  assert report["rejected_reason"] == "KIND_NOT_ALLOWED"
  assert report["g2_pass"] is False and report["t_scope"] == "harness_only"


def test_checker_modules_agree_with_the_runner_on_the_same_archive(tmp_path: Path) -> None:
  archive = runner.load_archive(scalar_run(tmp_path / "a"))
  assert archive.integrity == []
  c = w7.Contracts()
  assert c1_format.check(archive, c).status == "PASS"
  assert c2_partial_order.check(archive, c).status == "PASS"
  assert c3_conservation.check(archive, c).status == "PASS"


# ---- missing evidence is BLOCKED, never inferred -----------------------------------------------


def test_a_missing_probe_is_blocked_not_inferred(tmp_path: Path) -> None:
  directory = scalar_run(tmp_path / "a")
  (directory / fmt.PROBES_FILE).unlink()
  evidence_path = directory / fmt.EVIDENCE_FILE
  evidence = json.loads(evidence_path.read_text())
  evidence["files"].pop(fmt.PROBES_FILE)
  evidence["probe"] = {"status": "missing", "source": "rtl/probes.txt"}
  evidence_path.write_text(json.dumps(evidence, sort_keys=True, indent=2) + "\n")
  report = runner.check_archive(directory)
  assert report["t_verdict"] == "BLOCKED" and report["g2_pass"] is False
  assert "MISSING_EVIDENCE" in _codes(report, "C2") and "MISSING_EVIDENCE" in _codes(report, "C3")
  assert report["blocked_by"] == {"kind": "environment_assumption", "ref": report["blocked_by"]["ref"]}


def test_a_probe_tail_without_its_trailer_is_not_trusted(tmp_path: Path) -> None:
  directory = scalar_run(tmp_path / "a")
  path = directory / fmt.PROBES_FILE
  path.write_bytes(("\n".join(path.read_text().splitlines()[:-1]) + "\n").encode())
  _rehash(directory, fmt.PROBES_FILE)
  report = runner.check_archive(directory)
  assert report["t_verdict"] == "BLOCKED"
  assert "PROBE_INVALID" in _codes(report, "C2") and report["probe_status"] == "invalid"


def test_a_probe_line_the_window_never_ticked_fails(tmp_path: Path) -> None:
  directory = scalar_run(tmp_path / "a")
  path = directory / fmt.PROBES_FILE
  lines = path.read_text().splitlines()
  forged = json.loads(lines[6])
  forged["edge"] = 10_000
  lines[6] = _dumps(forged)
  path.write_text("\n".join(lines) + "\n")
  _rehash(directory, fmt.PROBES_FILE)
  report = runner.check_archive(directory)
  assert "PROBE_EDGE_UNKNOWN" in _codes(report, "C2") and report["t_verdict"] == "FAIL"


# ---- empty / tampered -------------------------------------------------------------------------


def test_an_empty_window_fails_every_checker(tmp_path: Path) -> None:
  report = runner.check_archive(write_archive(Builder(), tmp_path / "empty"))
  assert report["t_verdict"] == "FAIL"
  for name in ("C1", "C2", "C3"):
    assert "EMPTY_WINDOW" in _codes(report, name)


def test_a_tampered_file_is_rejected_by_hash_before_any_checker_runs(tmp_path: Path) -> None:
  directory = scalar_run(tmp_path / "a")
  path = directory / fmt.SAMPLES_FILE
  path.write_bytes(path.read_bytes() + b'{"forged":1}\n')
  report = runner.check_archive(directory)
  assert report["t_verdict"] == "REJECTED" and report["rejected_reason"] == "HASH_MISMATCH"
  assert {f["code"] for f in report["archive_findings"]} == {"HASH_MISMATCH"}
  assert _status(report) == {"C1": "BLOCKED", "C2": "BLOCKED", "C3": "BLOCKED"}


def test_a_missing_archive_directory_is_rejected_not_crashing(tmp_path: Path) -> None:
  report = runner.check_archive(tmp_path / "absent")
  assert report["t_verdict"] == "REJECTED" and report["rejected_reason"] == "DANGLING_REF"


# ---- behavioral defects survive a recomputed seal and hashes -----------------------------------


def test_a_seq_gap_fails_even_with_a_recomputed_seal(tmp_path: Path) -> None:
  directory = scalar_run(tmp_path / "a")
  window = _load_hex_window(directory)
  dropped = window["records"][5]["seq"]
  del window["records"][5]
  window["record_count"] = len(window["records"])
  window["seal"] = w7.seal_window(window)
  _store_hex_window(directory, window)
  meta = [
    line
    for line in (directory / fmt.WIRE_META_FILE).read_text().splitlines()
    if json.loads(line).get("seq") != dropped
  ]
  (directory / fmt.WIRE_META_FILE).write_text("\n".join(meta) + "\n")
  _rehash(directory, fmt.WINDOW_FILE)
  _rehash(directory, fmt.WIRE_META_FILE)
  report = runner.check_archive(directory)
  assert report["archive_findings"] == []
  assert "SEQ_GAP" in _codes(report, "C1") and report["t_verdict"] == "FAIL"


def test_a_double_release_is_caught_after_rehash(tmp_path: Path) -> None:
  directory = scalar_run(tmp_path / "a")
  path = directory / fmt.OWNER_EVENTS_FILE
  lines = path.read_text().splitlines()
  index = next(i for i, line in enumerate(lines) if json.loads(line)["name"] == "task_lease_release")
  lines.insert(index + 1, lines[index])
  path.write_text("\n".join(lines) + "\n")
  _rehash(directory, fmt.OWNER_EVENTS_FILE)
  report = runner.check_archive(directory)
  assert report["archive_findings"] == []
  assert "DOUBLE_RELEASE" in _codes(report, "C3") and report["t_verdict"] == "FAIL"


def test_a_retire_lane_op_seq_regression_is_stale_even_when_resealed(tmp_path: Path) -> None:
  directory = scalar_run(tmp_path / "a")
  window = _load_hex_window(directory)
  lane = next(r for r in window["records"] if r["kind"] == fmt.KIND_RETIRE and r["identity"]["op_seq"] == 2)
  words = list(struct.unpack("<16I", lane["payload_bytes"]))
  words[2] = 1
  lane["payload_bytes"] = struct.pack("<16I", *words)
  digest = _sha(lane["payload_bytes"])
  lane.update(payload_hash=digest, blob_ref=digest, identity={**lane["identity"], "op_seq": 1})
  (directory / fmt.BLOB_DIR / digest).write_bytes(lane["payload_bytes"])
  window["blob_manifest"].append({"sha256": digest, "len": 64, "blob_kind": "payload"})
  window["seal"] = w7.seal_window(window)
  _store_hex_window(directory, window)
  _rehash(directory, fmt.WINDOW_FILE)
  report = runner.check_archive(directory)
  assert "RETIRE_OP_SEQ_REGRESSION" in _codes(report, "C2") and report["t_verdict"] == "FAIL"


# ---- mutation driver --------------------------------------------------------------------------


def test_a_gate_epoch_regression_is_caught_after_rehash(tmp_path: Path) -> None:
  """The gate epoch lives in the gate_wake sibling sampler: stepping it backwards between two
  samples is a conservation failure even after the samples file is rehashed."""
  directory = scalar_run(tmp_path / "a")
  path = directory / fmt.SAMPLES_FILE
  rows = [json.loads(line) for line in path.read_text().splitlines()]
  first, second = rows[0]["cycle"], rows[1]["cycle"]
  for row in rows:
    epochs = row["group"]["gate_wake"]["epochs"]
    if row["cycle"] == first:
      epochs["l1"] = 2
    elif row["cycle"] == second:
      epochs["l1"] = 1
    else:
      epochs["l1"] = 2
  path.write_text("".join(_dumps(row) + "\n" for row in rows))
  _rehash(directory, fmt.SAMPLES_FILE)
  report = runner.check_archive(directory)
  assert report["archive_findings"] == []
  assert "GATE_EPOCH_REGRESSION" in _codes(report, "C3") and report["t_verdict"] == "FAIL"


def test_a_legal_peer_free_never_masks_an_inflight_backing_free_in_the_same_interval(
  tmp_path: Path,
) -> None:
  """Two physical frees in one sample interval: ctx0's backing (every access answered) and
  ctx1's backing (one MEM_REQ never answered). Count-only attribution would mask the illegal
  free behind the legal one; the identity rows must not."""
  directory = scalar_run(tmp_path / "a")
  # 1. ctx1 admission so the backing owner key resolves
  owner_path = directory / fmt.OWNER_EVENTS_FILE
  rows = [json.loads(line) for line in owner_path.read_text().splitlines()]
  rows.insert(
    1,
    {
      "ordinal": len(rows) + 900,
      "cycle": 12,
      "position": "p4",
      "after_seq": 0,
      "method": "instant",
      "track": "TileGroup",
      "thread": "Scheduler:L2",
      "name": "context_admitted",
      "args": {"context": "peer", "launch_generation": TASK["launch_generation"], "slot": 1},
    },
  )
  # 2. a second backing release at the same cycle as ctx0's legal free — ctx1's backing, whose
  # MEM_REQ below is never answered
  release = next(row for row in rows if row.get("name") == "l2_extent_release")
  rows.append(
    {
      **release,
      "ordinal": len(rows) + 901,
      "args": {
        **release["args"],
        "backing_id": "arena:2:backing:2:input",
        "arena_id": "arena:2",
        "context_name": "peer",
      },
    }
  )
  # 2b. journal a served MEM_REQ against the peer backing whose TERMINAL_ACK never arrives
  rows.append(
    {
      "cycle": 44,
      "pid": 1,
      "tid": 1,
      "track": f"Tile{TILE}",
      "thread": "Boundary:Services",
      "name": "mem_req_served",
      "ordinal": len(rows) + 902,
      "args": {
        "tile_id": TILE,
        "txn_id": 200,
        "slice_id": 0,
        "backing_id": "arena:2:backing:2:input",
        "detail": "peer backing wire request",
      },
    }
  )
  owner_path.write_text("".join(_dumps(row) + "\n" for row in rows))
  _rehash(directory, fmt.OWNER_EVENTS_FILE)
  # 3. one more backing drop inside the same interval so both releases are accounted for
  samples_path = directory / fmt.SAMPLES_FILE
  sample_rows = [json.loads(line) for line in samples_path.read_text().splitlines()]
  for row in sample_rows:
    if row["cycle"] == 46:
      row["group"]["group"]["l2"]["live_backings"] = 2
    elif row["cycle"] >= 47:
      row["group"]["group"]["l2"]["live_backings"] = 0
  samples_path.write_text("".join(_dumps(row) + "\n" for row in sample_rows))
  _rehash(directory, fmt.SAMPLES_FILE)
  # 4. the unanswered ctx1 MEM_REQ, renumbered into the window ahead of RUN_END
  window = _load_hex_window(directory)
  message_seq = sum(1 for r in window["records"] if r.get("kind") == "MEM_REQ" and r.get("dir") == "req")
  fields = {
    "tile_id": TILE,
    "ctx_slot": 1,
    "ctx_generation": CTX["ctx_generation"],
    "txn_id": 200,
    "slice_id": 0,
    "slice_count": 1,
    "arena_alloc_gen": 5,
    "binding_id": 1,
    "binding_generation": 1,
    "binding_offset": 0,
    "scope_epoch": 0,
    "mem_op": 0,
    "length": 0,
  }
  payload = wire.pack("MEM_REQ", fields, message_seq=message_seq)
  digest = _sha(payload)
  max_seq = max(r["seq"] for r in window["records"])
  record = {
    "seq": max_seq + 1,
    "cycle": 44,
    "phase": "P1",
    "protocol": "MEMORY",
    "dir": "resp",
    "port": f"tile{TILE}.MEMORY",
    "valid": True,
    "ready": True,
    "accepted": True,
    "len": len(payload),
    "payload_hash": digest,
    "reliability": "R1",
    "kind": "MEM_REQ",
    "payload_bytes": payload,
    "blob_ref": digest,
    "r1_seq": max_seq + 1,
    "t_id": "T-01",
    "message_seq": message_seq,
    "identity": {"tile_id": TILE, **{k: v for k, v in fields.items() if k in fmt.IDENTITY_FIELDS}},
  }
  end_index = next(i for i, r in enumerate(window["records"]) if r["kind"] == fmt.KIND_RUN_END)
  window["records"].insert(end_index, record)
  window["blob_manifest"].append({"sha256": digest, "len": len(payload), "blob_kind": "payload"})
  (directory / fmt.BLOB_DIR / digest).write_bytes(payload)
  meta_path = directory / fmt.WIRE_META_FILE
  meta = [json.loads(line) for line in meta_path.read_text().splitlines()]
  meta_row = {
    "seq": max_seq + 1,
    "cycle": 44,
    "tile_id": TILE,
    "edge_ordinal": 44,
    "record_kind": "t2g_header",
    "message_type": "MEM_REQ",
    "message_seq": message_seq,
  }
  # wire_meta pairs records positionally: the new row belongs ahead of every later-cycle entry
  insert_at = next((i for i, m in enumerate(meta) if "seq" in m and int(m.get("cycle", 0)) > 44), len(meta))
  meta.insert(insert_at, meta_row)
  # renumber every record by cycle/seq order; the meta rows follow the same old->new map
  order = sorted(
    range(len(window["records"])),
    key=lambda i: (window["records"][i]["cycle"], window["records"][i]["seq"]),
  )
  renumbered = [window["records"][i] for i in order]
  renumber_map = {row["seq"]: new_seq for new_seq, row in enumerate(renumbered)}
  for new_seq, row in enumerate(renumbered):
    row["seq"] = new_seq
    row["r1_seq"] = new_seq
  window["records"] = renumbered
  for m in meta:
    if "seq" in m:
      m["seq"] = renumber_map[m["seq"]]
  window["first_seq"] = 0
  window["last_seq"] = len(renumbered) - 1
  window["record_count"] = len(renumbered)
  window["seal"] = w7.seal_window(window)
  _store_hex_window(directory, window)
  meta_path.write_text("".join(_dumps(m) + "\n" for m in meta))
  _rehash(directory, fmt.WINDOW_FILE)
  _rehash(directory, fmt.WIRE_META_FILE)
  report = runner.check_archive(directory)
  assert report["archive_findings"] == [], report["archive_findings"][:2]
  assert "FINAL_FREE_BEFORE_LAST_ACCESS" in _codes(report, "C2")
  assert report["t_verdict"] == "FAIL"


def test_a_dropped_served_journal_row_is_blocked_not_masked_by_its_peer(tmp_path: Path) -> None:
  """The base fixture serves two wire MEM_REQs (txn 100, 101) against one backing.  Removing
  one served journal row while retaining the other must NOT yield PASS: the surviving peer row
  cannot prove the dropped request's wire traffic closed before release."""
  directory = scalar_run(tmp_path / "dropped", backend="stub")
  owner_path = directory / fmt.OWNER_EVENTS_FILE
  rows = [json.loads(line) for line in owner_path.read_text().splitlines()]
  served = [row for row in rows if row.get("name") == "mem_req_served"]
  assert len(served) == 2
  # drop the FIRST served row (txn 100); the second (txn 101) survives
  rows.remove(served[0])
  owner_path.write_text("".join(_dumps(row) + "\n" for row in rows))
  _rehash(directory, fmt.OWNER_EVENTS_FILE)
  report = runner.check_archive(directory)
  assert report["archive_findings"] == [], report["archive_findings"][:2]
  codes = _codes(report, "C2")
  assert "FINAL_FREE_WIRE_REQUEST_UNSERVED" in codes, codes
  assert report["t_verdict"] == "BLOCKED"


def test_mutants_are_killed_by_the_behavioral_code_only_and_the_source_survives(tmp_path: Path) -> None:
  source = scalar_run(tmp_path / "positive", backend="rtl")
  assert runner.check_archive(source)["t_verdict"] == "PASS"  # a hand-built archive claiming rtl
  before = {str(p.relative_to(source)): p.read_bytes() for p in sorted(source.rglob("*")) if p.is_file()}
  receipt = runner.mutate_archive(source, tmp_path / "mutants")
  assert receipt["schema"] == runner.MUTATION_SCHEMA
  assert receipt["all_killed"] is True and receipt["source_unchanged"] is True
  after = {str(p.relative_to(source)): p.read_bytes() for p in sorted(source.rglob("*")) if p.is_file()}
  assert after == before
  by_id = {row["id"]: row for row in receipt["mutants"]}
  assert [row["id"] for row in receipt["mutants"]] == ["seq_gap", "early_read", "duplicate_reclaim"]
  assert by_id["seq_gap"]["observed"][0]["code"] == "SEQ_GAP"
  assert by_id["seq_gap"]["target_checker"] == "C1" and by_id["seq_gap"]["checker_status"]["C1"] == "FAIL"
  assert by_id["early_read"]["observed"][0]["code"] == "EARLY_CONSUMER"
  assert (
    by_id["early_read"]["target_checker"] == "C2" and by_id["early_read"]["checker_status"]["C2"] == "FAIL"
  )
  assert by_id["duplicate_reclaim"]["observed"][0]["code"] == "DOUBLE_RELEASE"
  assert by_id["duplicate_reclaim"]["target_checker"] == "C3"
  assert by_id["duplicate_reclaim"]["checker_status"]["C3"] == "FAIL"
  for row in receipt["mutants"]:
    assert row["archive_findings"] == [] and row["t_verdict"] == "FAIL" and row["g2_pass"] is False
    report_path = Path(row["report_path"])
    assert _sha(report_path.read_bytes()) == row["report_sha256"]
    assert json.loads(report_path.read_text())["mutation"]["defective_copy"] is True
    assert row["archive"]["evidence_json_sha256"] == _sha(
      (Path(row["archive_dir"]) / fmt.EVIDENCE_FILE).read_bytes()
    )
  assert (tmp_path / "mutants" / runner.MUTATION_RECEIPT).is_file()


def test_mutation_refuses_a_source_that_is_not_a_positive_archive(tmp_path: Path) -> None:
  with pytest.raises(runner.MutationError):
    runner.mutate_archive(scalar_run(tmp_path / "stub"), tmp_path / "mutants")
  assert not (tmp_path / "mutants").exists()


# ---- observer round trip and the first-presentation delay -------------------------------------
#
# The stub library is built against the container's glibc (2.38) and cannot dlopen on the host,
# so the `RtlTileBackend` half of these tests runs in `coral-nexus-builder:c002` through
# `checkers/in_container_observer.py` (the C025 in-container pattern). The host asserts on the
# JSON report the driver writes and on the sealed archive it leaves under /out.

OBSERVER_DRIVER = H / "verification" / "checkers" / "in_container_observer.py"
STUB_CACHE = STUB_LIBRARY.parent
BUILD_SCRIPT = H / "sim" / "cabi" / "build_cn_abi_stub.sh"
IMAGE = json.loads((H / "env" / "image.lock").read_text())["tag"]
HAVE_DOCKER = shutil.which("docker") is not None and (
  subprocess.run(["docker", "info"], capture_output=True).returncode == 0
)


@pytest.fixture(scope="module")
def observer_in_container(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
  if not HAVE_DOCKER:
    pytest.skip("docker daemon unavailable")
  proc = subprocess.run(["bash", str(BUILD_SCRIPT)], capture_output=True, text=True, check=False)
  if proc.returncode != 0:
    pytest.fail(f"stub library build failed: {proc.stderr[-800:]}")
  out_dir = tmp_path_factory.mktemp("w7_observer") / "run"
  out_dir.mkdir(parents=True)
  cmd = [
    "docker",
    "run",
    "--rm",
    "--user",
    f"{os.getuid()}:{os.getgid()}",
    "--env",
    "HOME=/tmp",
    "-v",
    f"{REPO}:/repo:ro",
    "-v",
    f"{STUB_CACHE.resolve()}:/stub:ro",
    "-v",
    f"{out_dir.resolve()}:/out",
    "-w",
    "/repo",
    IMAGE,
    "python3",
    str(OBSERVER_DRIVER).replace(str(REPO), "/repo"),
    "/repo",
    "/stub/libcn_cosim_stub.so",
    "/out",
  ]
  run = subprocess.run(cmd, capture_output=True, text=True, timeout=600, check=False)
  error = out_dir / "observer_error.txt"
  detail = error.read_text() if error.is_file() else ""
  assert run.returncode == 0, f"stdout:\n{run.stdout[-1200:]}\nstderr:\n{run.stderr[-1200:]}\n{detail}"
  document = json.loads((out_dir / "observer_report.json").read_text())
  document["_out_dir"] = str(out_dir)
  return document


def test_observer_round_trip_seals_a_window_the_runner_can_load(
  observer_in_container: dict[str, Any],
) -> None:
  assert observer_in_container["t_id_refused"] is True
  archive = runner.load_archive(Path(observer_in_container["_out_dir"]) / "trace")
  assert archive.integrity == []
  headers = [e for e in archive.events if e.record_kind in runner.HEADER_KINDS]
  assert [e.message_type for e in headers] == ["RETIRE_READY"]
  assert archive.events[0].edge == 2 and archive.events[0].cycle == 2
  assert len(archive.ticks) == 2 and archive.cycle_of_edge(1) == 1
  assert (
    archive.owner_events[0]["name"] == "retire_ready" and archive.owner_events[0]["position"] == "pre_p0"
  )
  sample = archive.samples[0]
  assert sample["cycle"] == 2 and sample["posedge"] == {"0": 2}
  port = sample["ports"]["0"]
  assert "sample_error" not in port and port["bp_status"]["tick_count"] == 0
  report = observer_in_container["round_trip"]["report"]
  assert report is not None and report["g2_pass"] is False
  assert _status(report)["C1"] == "PASS"


def test_g2t_not_before_withholds_only_the_first_presentation_of_the_header(
  observer_in_container: dict[str, Any],
) -> None:
  not_before = observer_in_container["not_before"]
  assert not_before["message_seq"] == 0
  delayed = [
    [cycle, presented, withheld]
    for cycle, presented, withheld in not_before["seen"]
    if cycle != 1 or not presented or withheld
  ]
  assert delayed[:3] == [[1, False, True], [2, False, True], [3, False, True]]
  assert delayed[3] == [4, True, False]
  assert not_before["observer_errors"] == {"port": [], "control": []}
  assert not_before["credit_invariant"]["port"] is True


def test_a_failing_observer_never_changes_a_step(observer_in_container: dict[str, Any]) -> None:
  failing = observer_in_container["failing"]
  errors = failing["observer_errors"]
  assert len(errors) == 2 and "observer bug" in errors[0]
  assert failing["negative_not_before_refused"] is True
