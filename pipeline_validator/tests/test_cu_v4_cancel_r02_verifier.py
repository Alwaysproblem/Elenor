"""R02 (P1) tests for cancel/reset/reuse boundary reconstruction, cross-stream W6/WAIT/W1/MARK checks.

Covers:
1. Synthetic N=1 and N=2 parked-WAIT-cancelled positive & negative controls (real `w6_state=0/ok=0`
   void release vs false wake `w6_state=1`, missing release, premature release, spurious unparked release).
2. Synthetic N=1 and N=2 non-zero `MARK_EVENTS` (`pending_to_reset > 0`) positive & negative controls
   (independently reconstructed from unstored Gen-1 allocs while keeping `EV_DONE` immutable; rejects
   self-attested `expected_pending_to_reset`, over/under-reporting, `EV_DONE` overwrite, and bad WAIT).
3. All 11 pristine real `attempt-v4-25-r3` cancel/reset/reuse scenarios (N=1..4) via
   `_check_cancel_reset_raw`.
4. All review R02 counterexamples (`cancel_mutants.json` + coordinated full-summary/stream mutants)
   on isolated copies of real r3 `cancel_reset_reuse_n1/active_mac` and
   `cancel_reset_reuse_n4_bilateral/ctx0_first_cancel`, proving semantic rejection (not digest-only).
"""

from __future__ import annotations

import copy
import json
import shutil
from pathlib import Path
from typing import Any

import pytest

from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError
from hardware.coral_nexus.verification.checkers.cu_terminal_credits import check_v4_cancel_reset_reuse
from hardware.coral_nexus.verification.checkers.cu_v4_cancel_check import (
  BOUNDARY_SCHEMA,
  CANCEL_ROW_CONTRACTS,
  CancelCheckError,
  verify_cancel_point_r02,
)
from hardware.coral_nexus.verification.checkers.cu_v4_examples_verifier import (
  VerifierError,
  _check_cancel_reset_raw,
)
from hardware.coral_nexus.verification.checkers.cu_v4_r07_r08_check import (
  HISTORICAL_PUBLISHED_R3_WITNESS_SHA256,
  attach_historical_regrade_marker,
)
from pipeline_validator.cosim import native_cu
from pipeline_validator.cosim.run import REPO_ROOT

R3_ROOT = REPO_ROOT / "out/coral_nexus/n4-examples/attempt-v4-25-r3"
_PRODUCER = 0x100000007
_HIST_R3_ARCH: dict[str, Any] = {}
attach_historical_regrade_marker(_HIST_R3_ARCH, HISTORICAL_PUBLISHED_R3_WITNESS_SHA256)


def _write_json(path: Path, obj: Any) -> None:
  path.parent.mkdir(parents=True, exist_ok=True)
  path.write_text(json.dumps(obj, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _write_jsonl(path: Path, rows: list[dict[str, Any]]) -> None:
  path.parent.mkdir(parents=True, exist_ok=True)
  path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")


def _cn_wait_imm_hex(slot: int) -> str:
  return hex(0x7D105073 | ((slot & 0x1F) << 15))


def _hex_owner(ctx: int, cgen: int, lgen: int) -> dict[str, Any]:
  return {
    "tile_id": 0,
    "ctx_slot": ctx,
    "ctx_generation": hex(cgen),
    "task_key": {
      "launch_generation": hex(lgen),
      "root_launch_generation": hex(lgen),
      "dispatch_ordinal": "0x0",
      "task_id": "0x0",
      "context_handle": "0x0",
    },
  }


def _int_owner(ctx: int, cgen: int, lgen: int) -> dict[str, Any]:
  return {
    "tile_id": 0,
    "ctx_slot": ctx,
    "ctx_generation": cgen,
    "task_key": {
      "launch_generation": lgen,
      "root_launch_generation": lgen,
      "dispatch_ordinal": 0,
      "task_id": 0,
      "context_handle": 0,
    },
  }


def _pack_tid(slot: int, inc: int) -> str:
  return hex(((slot & 0xFFFFFFFF) << 32) | (inc & 0xFFFFFFFF))


def _seed_synthetic_r02_capture(
  base_dir: Path, *, instances: int, mode: str
) -> tuple[Path, dict[str, Any]]:
  """Build a self-contained synthetic capture for N=1 or N=2.

  `mode`:
    - "parked_wait_cancel": Gen-1 slot 0 completes `done` (waited w6_state=1); slot 1 parks WAIT at
      edge 155, cancels at wire 200 (freeze 201), releases parked WAIT at 201 with `w6_state=0/ok=0`,
      and stores `error` at 205. MARK_EVENTS `pending_to_reset=0`.
    - "nonzero_mark": Gen-1 slot 0 completes `done` at 140 (waited w6_state=1); slot 1 is allocated at
      150, parks WAIT at 155, cancels at wire 200 (freeze 201), releases parked WAIT at 201 with
      `w6_state=0/ok=0`, and stays `EV_PENDING` until `MARK_EVENTS` at 230 (`pending_to_reset=1`).
  """
  assert instances in (1, 2)
  assert mode in ("parked_wait_cancel", "nonzero_mark")
  cdir = base_dir / f"synth_n{instances}_{mode}"
  pdir = cdir / "passive"
  probe = pdir / "probe"
  probe.mkdir(parents=True)

  mark_pending = 1 if mode == "nonzero_mark" else 0
  tk1 = {
    "launch_generation": 0,
    "root_launch_generation": 0,
    "dispatch_ordinal": 0,
    "task_id": 0,
    "context_handle": 0,
  }
  tk2 = {
    "launch_generation": 1,
    "root_launch_generation": 1,
    "dispatch_ordinal": 0,
    "task_id": 0,
    "context_handle": 0,
  }
  ow1 = _int_owner(0, 0, 0)
  ow2 = _int_owner(0, 1, 1)
  how1 = _hex_owner(0, 0, 0)
  how2 = _hex_owner(0, 1, 1)

  admissions = [
    {"owner": ow1, "frame_generation": 1, "bindings": []},
    {"owner": ow2, "frame_generation": 2, "bindings": []},
  ]
  _write_json(pdir / "manifest.json", {"instances": instances, "admissions": admissions})

  reset_phases = [
    {
      "phase": "FREEZE_ISSUE",
      "ack_edge": 215,
      "run_generation": 1,
      "evidence_mask": 0,
      "pending_to_reset": 0,
    },
    {
      "phase": "CANCEL_UNISSUED",
      "ack_edge": 220,
      "run_generation": 1,
      "evidence_mask": 0,
      "pending_to_reset": 0,
    },
    {
      "phase": "DRAIN",
      "ack_edge": 225,
      "run_generation": 1,
      "evidence_mask": 0x3F,
      "pending_to_reset": 0,
      "outstanding_at_drain": 0,
    },
    {
      "phase": "MARK_EVENTS",
      "ack_edge": 230,
      "run_generation": 1,
      "evidence_mask": 0,
      "pending_to_reset": mark_pending,
    },
    {
      "phase": "INVALIDATE_RESIDENCY",
      "ack_edge": 235,
      "run_generation": 1,
      "evidence_mask": 0,
      "pending_to_reset": 0,
      "rtl_inv_mask": 1,
      "py_inv_mask": 1,
    },
    {
      "phase": "REBUILD_CREDIT",
      "ack_edge": 240,
      "run_generation": 1,
      "evidence_mask": 0,
      "pending_to_reset": 0,
    },
    {
      "phase": "RESUME_DONE",
      "ack_edge": 245,
      "run_generation": 1,
      "evidence_mask": 0,
      "pending_to_reset": 0,
    },
  ]
  req_edges = [212, 217, 222, 227, 232, 237, 242]

  bnd_msgs: list[dict[str, Any]] = [
    {
      "edge": 10,
      "seq": 1,
      "type": "TASK_COMMIT",
      "fields": {"txn_id": 1, "ctx_slot": 0, "ctx_generation": 0},
    },
    {
      "edge": 12,
      "seq": 2,
      "type": "TASK_BIND_DESC",
      "fields": {"txn_id": 1, "ctx_slot": 0, "ctx_generation": 0, "desc_index": 0, "binding_generation": 1},
    },
    {
      "edge": 120,
      "seq": 3,
      "type": "MEM_RSP",
      "fields": {"txn_id": 1, "slice_id": 0, "binding_generation": 1, "visibility": 0, "status": 0},
    },
    {"edge": 200, "seq": 4, "type": "CANCEL_TASK", "fields": {"ctx_slot": 0, "ctx_generation": 0, **tk1}},
    {"edge": 201, "seq": 5, "type": "POISON", "fields": {"run_generation": 1}},
    {
      "edge": 208,
      "seq": 6,
      "type": "RETIRE",
      "fields": {"tile_id": 0, "ctx_slot": 0, "ctx_generation": 0, "arena_alloc_gen": 1, **tk1},
    },
    {
      "edge": 210,
      "seq": 7,
      "type": "TASK_COMPLETION",
      "fields": {**tk1, "status": "RESET", "first_fault_ref": 0},
    },
  ]
  seq_i = 10
  for r_edge, rp in zip(req_edges, reset_phases, strict=True):
    bnd_msgs.append(
      {
        "edge": r_edge,
        "seq": seq_i,
        "type": "RESET_PHASE_REQ",
        "fields": {"phase": rp["phase"], "run_generation": 1},
      }
    )
    seq_i += 1
    bnd_msgs.append(
      {
        "edge": rp["ack_edge"],
        "seq": seq_i,
        "type": "RESET_PHASE_ACK",
        "fields": {
          "phase": rp["phase"],
          "run_generation": 1,
          "evidence_mask": rp["evidence_mask"],
          "pending_to_reset": rp["pending_to_reset"],
        },
      }
    )
    seq_i += 1

  bnd_msgs.extend(
    [
      {
        "edge": 260,
        "seq": 30,
        "type": "TASK_COMMIT",
        "fields": {"txn_id": 2, "ctx_slot": 0, "ctx_generation": 1},
      },
      {
        "edge": 262,
        "seq": 31,
        "type": "TICKET_ROLLBACK",
        "fields": {"txn_id": 2, "ctx_slot": 0, "ctx_generation": 1},
      },
      {
        "edge": 265,
        "seq": 32,
        "type": "TASK_COMMIT",
        "fields": {"txn_id": 3, "ctx_slot": 0, "ctx_generation": 1},
      },
      {
        "edge": 267,
        "seq": 33,
        "type": "TASK_BIND_DESC",
        "fields": {
          "txn_id": 3,
          "ctx_slot": 0,
          "ctx_generation": 1,
          "desc_index": 0,
          "binding_generation": 2,
        },
      },
      # Live Gen-2 wire late echoes (inject_edge = 350):
      {
        "edge": 351,
        "seq": 40,
        "type": "CANCEL_TASK",
        "fields": {"ctx_slot": 0, "ctx_generation": 0, **tk1},
      },
      {
        "edge": 351,
        "seq": 41,
        "type": "MEM_RSP",
        "fields": {"txn_id": 1, "slice_id": 0, "binding_generation": 1, "visibility": 0, "status": 0},
      },
      {
        "edge": 351,
        "seq": 42,
        "type": "EVENT_NOTIFY",
        "fields": {
          "tile_id": 0,
          "ctx_slot": 0,
          "ctx_generation": 0,
          "local_event_id": 0,
          "event_generation": 1,
          "sequence": 0,
          "scope": "task_private",
          "status": "DONE",
          "error_code": 0,
        },
      },
      {
        "edge": 352,
        "seq": 43,
        "type": "RETIRE",
        "fields": {"tile_id": 0, "ctx_slot": 0, "ctx_generation": 0, "arena_alloc_gen": 1, **tk1},
      },
      {
        "edge": 353,
        "seq": 44,
        "type": "RESET_PHASE_REQ",
        "fields": {"phase": "DRAIN", "run_generation": 1},
      },
      {
        "edge": 490,
        "seq": 50,
        "type": "RETIRE",
        "fields": {"tile_id": 0, "ctx_slot": 0, "ctx_generation": 1, "arena_alloc_gen": 2, **tk2},
      },
      {
        "edge": 495,
        "seq": 51,
        "type": "TASK_COMPLETION",
        "fields": {**tk2, "status": "DONE", "first_fault_ref": 0},
      },
    ]
  )
  bnd_doc = {
    "schema": BOUNDARY_SCHEMA,
    "session": "00" * 32,
    "last_edge": 500,
    "beat_count": 60,
    "routes": [{"ctx_slot": 0, "enqueue_edge": 1, "route_seq": 0, "task_key": tk1}],
    "tickets": [
      {"accepted_edge": 50, "ctx_slot": 0, "ctx_generation": 0, "txn_id": 1, "task_key": tk1},
      {"accepted_edge": 300, "ctx_slot": 0, "ctx_generation": 1, "txn_id": 3, "task_key": tk2},
    ],
    "reply_queue": [],
    "messages": bnd_msgs,
  }
  _write_json(pdir / "boundary.json", bnd_doc)

  # Build `edges.jsonl` (instance 0; N=2 includes `closure`, N=1 does not).
  by_edge: dict[int, dict[str, Any]] = {}

  def _erow(e: int) -> dict[str, Any]:
    if e not in by_edge:
      row: dict[str, Any] = {"edge": e, "tile": 0, "instance": 0, "transport": [], "terminal": []}
      if instances >= 2:
        row["closure"] = []
      by_edge[e] = row
    return by_edge[e]

  # Gen-1 slot 0 inc 1: alloc@100 -> store(done)@140 -> direct wait_release@141
  _erow(100)["transport"].append(
    {
      "stage": "submit",
      "move_key": 0,
      "logical_slot": 0,
      "incarnation": 1,
      "owner": ow1,
      "frame_generation": 1,
    }
  )
  _erow(140)["terminal"].append(
    {"token_kind": "w6_store", "logical_slot": 0, "incarnation": 1, "terminal_state": "done", "owner": ow1}
  )
  # Gen-1 slot 1 inc 1: alloc@150 -> park@155 -> cancel@200(freeze@201) -> void release@201(ok=0)
  _erow(150)["transport"].append(
    {
      "stage": "chain_open",
      "move_key": 1,
      "logical_slot": 1,
      "incarnation": 1,
      "owner": ow1,
      "frame_generation": 1,
    }
  )
  if mode == "parked_wait_cancel":
    _erow(205)["terminal"].append(
      {
        "token_kind": "w6_store",
        "logical_slot": 1,
        "incarnation": 1,
        "terminal_state": "error",
        "owner": ow1,
      }
    )

  # Gen-2 slot 0 inc 2: alloc@320 -> park@325 -> store(done)@400 -> release@400(ok=1)
  _erow(320)["transport"].append(
    {
      "stage": "submit",
      "move_key": 2,
      "logical_slot": 0,
      "incarnation": 2,
      "owner": ow2,
      "frame_generation": 2,
    }
  )
  _erow(400)["terminal"].append(
    {"token_kind": "w6_store", "logical_slot": 0, "incarnation": 2, "terminal_state": "done", "owner": ow2}
  )

  if instances >= 2:
    _erow(50)["closure"].append({"stage": "task_start", "owner": ow1})
    _erow(100)["closure"].append(
      {
        "stage": "alloc",
        "tile_id": 0,
        "ctx_slot": 0,
        "ctx_generation": 0,
        "logical_slot": 0,
        "frame_generation": 1,
        "incarnation": 1,
        "scope": 0,
        "kind": 1,
        "producer": _PRODUCER,
        "move_key": 0,
      }
    )
    _erow(140)["closure"].append(
      {
        "stage": "w6",
        "tile_id": 0,
        "ctx_slot": 0,
        "ctx_generation": 0,
        "logical_slot": 0,
        "frame_generation": 1,
        "incarnation": 1,
        "scope": 0,
        "producer": _PRODUCER,
        "status": 1,
        "error_code": 0,
        "move_key": 0,
        "source_mask": 1,
        "apply": 1,
      }
    )
    _erow(141)["closure"].extend(
      [
        {
          "stage": "wait",
          "tile_id": 0,
          "ctx_slot": 0,
          "ctx_generation": 0,
          "logical_slot": 0,
          "frame_generation": 1,
          "incarnation": 1,
          "scope": 0,
          "park": 0,
          "ok": 1,
          "fail": 0,
        },
        {
          "stage": "wait_release",
          "tile_id": 0,
          "ctx_slot": 0,
          "ctx_generation": 0,
          "logical_slot": 0,
          "frame_generation": 1,
          "incarnation": 1,
          "scope": 0,
          "ok": 1,
        },
      ]
    )
    _erow(150)["closure"].append(
      {
        "stage": "alloc",
        "tile_id": 0,
        "ctx_slot": 0,
        "ctx_generation": 0,
        "logical_slot": 1,
        "frame_generation": 1,
        "incarnation": 1,
        "scope": 0,
        "kind": 3,
        "producer": _PRODUCER,
        "move_key": 1,
      }
    )
    _erow(155)["closure"].append(
      {
        "stage": "wait",
        "tile_id": 0,
        "ctx_slot": 0,
        "ctx_generation": 0,
        "logical_slot": 1,
        "frame_generation": 1,
        "incarnation": 1,
        "scope": 0,
        "park": 1,
        "ok": 0,
        "fail": 0,
      }
    )
    _erow(201)["closure"].extend(
      [
        {"stage": "task_abort", "owner": ow1, "status": 3, "first_fault_ref": 0},
        {
          "stage": "wait_release",
          "tile_id": 0,
          "ctx_slot": 0,
          "ctx_generation": 0,
          "logical_slot": 1,
          "frame_generation": 1,
          "incarnation": 1,
          "scope": 0,
          "ok": 0,
        },
      ]
    )
    if mode == "parked_wait_cancel":
      _erow(205)["closure"].append(
        {
          "stage": "w6",
          "tile_id": 0,
          "ctx_slot": 0,
          "ctx_generation": 0,
          "logical_slot": 1,
          "frame_generation": 1,
          "incarnation": 1,
          "scope": 0,
          "producer": _PRODUCER,
          "status": 2,
          "error_code": 11,
          "move_key": 1,
          "source_mask": 1,
          "apply": 1,
        }
      )
    _erow(207)["closure"].append(
      {"stage": "retired", "ctx_slot": 0, "ctx_generation": 0, "frame_generation": 1}
    )
    _erow(209)["closure"].append(
      {
        "stage": "task_finish",
        "owner": ow1,
        "status": 3,
        "first_fault_ref": 0,
        "local_reclaimed": 1,
        "w4_closed": 1,
      }
    )
    _erow(210)["closure"].append({"stage": "task_clear", "owner": ow1})
    _erow(300)["closure"].append({"stage": "task_start", "owner": ow2})
    _erow(320)["closure"].append(
      {
        "stage": "alloc",
        "tile_id": 0,
        "ctx_slot": 0,
        "ctx_generation": 1,
        "logical_slot": 0,
        "frame_generation": 2,
        "incarnation": 2,
        "scope": 0,
        "kind": 1,
        "producer": _PRODUCER,
        "move_key": 2,
      }
    )
    _erow(325)["closure"].append(
      {
        "stage": "wait",
        "tile_id": 0,
        "ctx_slot": 0,
        "ctx_generation": 1,
        "logical_slot": 0,
        "frame_generation": 2,
        "incarnation": 2,
        "scope": 0,
        "park": 1,
        "ok": 0,
        "fail": 0,
      }
    )
    _erow(353)["closure"].append(
      {
        "stage": "w6",
        "tile_id": 0,
        "ctx_slot": 0,
        "ctx_generation": 0,
        "logical_slot": 0,
        "frame_generation": 1,
        "incarnation": 0,
        "scope": 0,
        "producer": 0x200000001,
        "status": 1,
        "error_code": 0,
        "move_key": None,
        "source_mask": 2,
        "apply": 0,
      }
    )
    _erow(400)["closure"].extend(
      [
        {
          "stage": "w6",
          "tile_id": 0,
          "ctx_slot": 0,
          "ctx_generation": 1,
          "logical_slot": 0,
          "frame_generation": 2,
          "incarnation": 2,
          "scope": 0,
          "producer": _PRODUCER,
          "status": 1,
          "error_code": 0,
          "move_key": 2,
          "source_mask": 1,
          "apply": 1,
        },
        {
          "stage": "wait_release",
          "tile_id": 0,
          "ctx_slot": 0,
          "ctx_generation": 1,
          "logical_slot": 0,
          "frame_generation": 2,
          "incarnation": 2,
          "scope": 0,
          "ok": 1,
        },
      ]
    )
    _erow(489)["closure"].append(
      {"stage": "retired", "ctx_slot": 0, "ctx_generation": 1, "frame_generation": 2}
    )
    _erow(494)["closure"].append(
      {
        "stage": "task_finish",
        "owner": ow2,
        "status": 0,
        "first_fault_ref": 0,
        "local_reclaimed": 1,
        "w4_closed": 1,
      }
    )
    _erow(495)["closure"].append({"stage": "task_clear", "owner": ow2})

  edge_rows = [by_edge[e] for e in sorted(by_edge)] + [
    {"event": "end", "complete": True, "overflow": False}
  ]
  _write_jsonl(pdir / "edges.jsonl", edge_rows)

  # Build `probe/mfe_w6.jsonl`.
  w6_rows: list[dict[str, Any]] = [
    {"schema": "cn_cu_v4_mfe_w6/v1", "instances": instances},
    {
      "edge": 100,
      "owner": how1,
      "selector": 0,
      "txn_id": "0x0",
      "event_kind": "terminal_alloc",
      "terminal_id": _pack_tid(0, 1),
      "w6_state": 0,
      "wait_event": None,
    },
    {
      "edge": 140,
      "owner": how1,
      "selector": 1,
      "txn_id": "0x0",
      "event_kind": "terminal_store",
      "terminal_id": _pack_tid(0, 1),
      "w6_state": 1,
      "wait_event": None,
    },
    {
      "edge": 141,
      "owner": how1,
      "selector": 0,
      "txn_id": "0x0",
      "event_kind": "wait_release",
      "terminal_id": _pack_tid(0, 1),
      "w6_state": 1,
      "wait_event": _pack_tid(0, 1),
    },
    {
      "edge": 150,
      "owner": how1,
      "selector": 0,
      "txn_id": "0x1",
      "event_kind": "terminal_alloc",
      "terminal_id": _pack_tid(1, 1),
      "w6_state": 0,
      "wait_event": None,
    },
    {
      "edge": 155,
      "owner": how1,
      "selector": 0,
      "txn_id": "0x0",
      "event_kind": "wait_park",
      "terminal_id": _pack_tid(1, 1),
      "w6_state": 1,
      "wait_event": _pack_tid(1, 1),
    },
    {
      "edge": 201,
      "owner": how1,
      "selector": 0,
      "txn_id": "0x0",
      "event_kind": "wait_release",
      "terminal_id": _pack_tid(1, 1),
      "w6_state": 0,
      "wait_event": _pack_tid(1, 1),
    },
  ]
  if mode == "parked_wait_cancel":
    w6_rows.append(
      {
        "edge": 205,
        "owner": how1,
        "selector": 1,
        "txn_id": "0x1",
        "event_kind": "terminal_store",
        "terminal_id": _pack_tid(1, 1),
        "w6_state": 2,
        "wait_event": None,
      }
    )
  w6_rows.extend(
    [
      {
        "edge": 320,
        "owner": how2,
        "selector": 0,
        "txn_id": "0x2",
        "event_kind": "terminal_alloc",
        "terminal_id": _pack_tid(0, 2),
        "w6_state": 0,
        "wait_event": None,
      },
      {
        "edge": 325,
        "owner": how2,
        "selector": 0,
        "txn_id": "0x0",
        "event_kind": "wait_park",
        "terminal_id": _pack_tid(0, 2),
        "w6_state": 1,
        "wait_event": _pack_tid(0, 2),
      },
      {
        "edge": 353,
        "owner": how1,
        "selector": 2,
        "txn_id": "0x0",
        "event_kind": "terminal_store",
        "terminal_id": "0x0",
        "w6_state": 1,
        "wait_event": None,
      },
      {
        "edge": 400,
        "owner": how2,
        "selector": 1,
        "txn_id": "0x2",
        "event_kind": "terminal_store",
        "terminal_id": _pack_tid(0, 2),
        "w6_state": 1,
        "wait_event": None,
      },
      {
        "edge": 400,
        "owner": how2,
        "selector": 0,
        "txn_id": "0x0",
        "event_kind": "wait_release",
        "terminal_id": _pack_tid(0, 2),
        "w6_state": 1,
        "wait_event": _pack_tid(0, 2),
      },
      {"complete": True, "overflow": False},
    ]
  )
  _write_jsonl(probe / "mfe_w6.jsonl", w6_rows)

  # Build `probe/uce_issue.jsonl` matching every CN_WAIT issue.
  uce_rows: list[dict[str, Any]] = [
    {"schema": "cn_cu_v4_uce_issue/v1", "instances": instances},
    {"edge": 141, "stage": "issue", "owner": how1, "insn_word": _cn_wait_imm_hex(0)},
    {"edge": 155, "stage": "issue", "owner": how1, "insn_word": _cn_wait_imm_hex(1)},
    {"edge": 325, "stage": "issue", "owner": how2, "insn_word": _cn_wait_imm_hex(0)},
    {"complete": True, "overflow": False},
  ]
  _write_jsonl(probe / "uce_issue.jsonl", uce_rows)

  # Build `probe/w1_budget.jsonl`.
  tcap = 2 * instances + 8
  w1_rows: list[dict[str, Any]] = [
    {"schema": "cn_cu_v4_w1_budget/v1", "instances": instances},
    {
      "edge": 50,
      "event_kind": "tile_phase_open",
      "reserved_pairs": 1,
      "free_pairs": instances - 1,
      "reserved_terminals": 6,
      "free_terminals": tcap - 6,
    },
    {
      "edge": 208,
      "event_kind": "tile_retire",
      "reserved_pairs": 0,
      "free_pairs": instances,
      "reserved_terminals": 0,
      "free_terminals": tcap,
    },
    {
      "edge": 225,
      "event_kind": "tile_t2g_ctrl",
      "reserved_pairs": 0,
      "free_pairs": instances,
      "reserved_terminals": 0,
      "free_terminals": tcap,
    },
    {
      "edge": 300,
      "event_kind": "tile_phase_open",
      "reserved_pairs": 1,
      "free_pairs": instances - 1,
      "reserved_terminals": 6,
      "free_terminals": tcap - 6,
    },
    {
      "edge": 490,
      "event_kind": "tile_retire",
      "reserved_pairs": 0,
      "free_pairs": instances,
      "reserved_terminals": 0,
      "free_terminals": tcap,
    },
    {"complete": True, "overflow": False},
  ]
  _write_jsonl(probe / "w1_budget.jsonl", w1_rows)

  svc: dict[str, Any] = {
    "verdict": "PASS",
    "timeout_seen": False,
    "full_tile_rtl": True,
    "same_dut_continuous": True,
    "instances": instances,
    "provider": f"cu_exec_v4_n{instances}",
    "cancel_point": "active_mac",
    "sim_session_ids": {"gen1": "0x1000", "reset": "0x1000", "gen2": "0x1000"},
    "port_reset_called": False,
    "window_edges": {
      "gen1_start": 1,
      "gen1_end": 210,
      "reset_start": 212,
      "reset_end": 245,
      "gen2_start": 250,
      "gen2_end": 495,
      "total_posedges": 500,
    },
    "seq_continuity": {
      "t2g_seq_gap_seen": 0,
      "credits_conserved": True,
      "gen1_g2t_ctrl_seq_end": 20,
      "gen2_g2t_ctrl_seq_start": 21,
      "gen1_t2g_ctrl_seq_end": 18,
      "gen2_t2g_ctrl_seq_start": 19,
    },
    "reset_phases": reset_phases,
    "gen1_owners": [{"ctx_slot": 0, "ctx_generation": 0, "first_edge": 50, "last_edge": 210}],
    "gen2_owners": [{"ctx_slot": 0, "ctx_generation": 1, "first_edge": 300, "last_edge": 495}],
    "w1_conservation": {
      "used_pairs_end": 0,
      "used_terminals_end": 0,
      "reserves": 3,
      "releases": 3,
      "peak_pairs": 1,
      "peak_terminals": 6,
      "double_return_detected": False,
      "last_use_double_return": False,
    },
    "immutability": {"gen1_y_sentinel_intact": True, "ev_done_overwritten": 0},
    "slot_reuse": [
      {
        "reused_from_gen1": True,
        "gen1_ctx_slot": 0,
        "gen2_ctx_slot": 0,
        "gen1_ctx_generation": 0,
        "gen2_ctx_generation": 1,
        "gen1_frame_generation": 1,
        "gen2_frame_generation": 2,
        "gen1_bank_base": [0],
        "gen2_bank_base": [0],
        "gen1_bank_bytes": [2048],
        "gen2_bank_bytes": [2048],
        "gen1_program_epoch": 5,
        "gen2_program_epoch": 6,
        "invalidated_in_reset": True,
        "gen2_cold_install_verified": True,
      }
    ],
    "late_echoes": {
      "inject_edge": 350,
      "any_echo_accepted": False,
      "stale_cancels_delta": 1,
      "stale_retires_delta": 1,
      "reset_req_rejects_delta": 1,
      "wire_ev_refused_delta": 1,
      "stale_mem_rsps_delta": 1,
      "stale_bind_rejected": True,
      "group_last_use_stale_delta": 1,
      "group_last_use_gen_mismatch_rejected_delta": 1,
      "group_last_use_rejected_delta": 2,
      "group_reset_ack_rejected_delta": 1,
      "gen1_settled_mem_rsp_count": 1,
      "replayed_mem_rsp_header": {
        "edge": 120,
        "txn_id": 1,
        "slice_id": 0,
        "binding_generation": 1,
        "visibility": 0,
        "status": 0,
      },
    },
    "gen2_result": {"bitwise_exact": True, "faults": [], "proto_err": 0, "fatal_code": 0},
    "paired_normal_passive_checked": True,
    "paired_normal_passive_equal": True,
    "cancel_reuse_anchors": {
      "gen1_accept": 50,
      "cancel_trigger": 199,
      "cancel_wire": 200,
      "gen1_settle": 210,
      "reset_phases": {rp["phase"]: rp["ack_edge"] for rp in reset_phases},
      "gen2_install_e_plus_1": 270,
      "gen2_admit": 300,
      "late_echo_inject": 350,
      "gen2_complete": 495,
    },
  }
  return cdir, svc


def _run_synthetic_r02(cdir: Path, svc: dict[str, Any]) -> tuple[Any, dict[str, Any]]:
  r02 = verify_cancel_point_r02(cdir, p_svc=svc, label=cdir.name)
  rep = copy.deepcopy(svc)
  rep["gen1_owners"] = r02.gen1_owners
  rep["gen2_owners"] = r02.gen2_owners
  rep["move_keys"] = r02.move_keys
  rep["immutability"] = dict(rep["immutability"], ev_done_overwritten=r02.ev_done_overwritten)
  grade = check_v4_cancel_reset_reuse(rep, expected_mark_pending=r02.reconstructed_mark_pending)
  return r02, grade


@pytest.mark.parametrize("instances", [1, 2])
def test_r02_parked_wait_cancel_positive_and_negatives(tmp_path: Path, instances: int) -> None:
  """Positive & negative controls for a real parked WAIT voided by CANCEL (`w6_state=0/ok=0`)."""
  base_cdir, base_svc = _seed_synthetic_r02_capture(
    tmp_path, instances=instances, mode="parked_wait_cancel"
  )

  # Positive: parked WAIT cancelled at freeze (201) with w6_state=0/ok=0 passes cleanly!
  r02, grade = _run_synthetic_r02(base_cdir, base_svc)
  assert grade["verdict"] == "PASS"
  assert r02.reconstructed_mark_pending == 0
  assert r02.wait_summary["cancel_parked_waits"] == 1
  assert r02.wait_summary["done_waits"] == 2
  assert r02.gen1_owners[0]["completed"] == 1
  assert r02.gen1_owners[0]["confirmed_cancelled"] == 1
  assert r02.return_evidence is None

  # Explicit `require_returns=True` without R01-authenticated scope, slot_elf, or pkg_dir fails closed!
  with pytest.raises(CancelCheckError, match=r"requires R01-authenticated scope") as exc_req:
    verify_cancel_point_r02(base_cdir, p_svc=base_svc, label=base_cdir.name, require_returns=True)
  assert exc_req.value.verdict == "input_error"

  # Also check native_cu._v4_read_w6_owner_stats delegates cleanly to the same R02 reconciler.
  g1, g2, mk, ev_over = native_cu._v4_read_w6_owner_stats(
    base_cdir / "passive/edges.jsonl",
    base_svc["gen1_owners"],
    base_svc["gen2_owners"],
    base_svc["window_edges"],
    manifest_path=base_cdir / "passive/manifest.json",
    boundary_path=base_cdir / "passive/boundary.json",
    mfe_w6_path=base_cdir / "passive/probe/mfe_w6.jsonl",
    uce_issue_path=base_cdir / "passive/probe/uce_issue.jsonl",
    instances=instances,
  )
  assert g1[0]["false_wake_count"] == 0 and g2[0]["completed"] == 1 and mk == {"gen1_max": 1, "gen2_min": 2}
  assert ev_over == 0

  def _clone(tag: str) -> tuple[Path, dict[str, Any]]:
    dst = tmp_path / f"pw_{instances}_{tag}"
    shutil.copytree(base_cdir, dst)
    return dst, copy.deepcopy(base_svc)

  # Negative 1: False wake (`w6_state=1` and on N=2 `ok=1`) on cancelled parked WAIT -> FAIL!
  c, s = _clone("false_wake")
  w6p = c / "passive/probe/mfe_w6.jsonl"
  w6_rows = [json.loads(ln) for ln in w6p.read_text().splitlines()]
  for r in w6_rows:
    if r.get("event_kind") == "wait_release" and r.get("edge") == 201:
      r["w6_state"] = 1
  _write_jsonl(w6p, w6_rows)
  if instances >= 2:
    ep = c / "passive/edges.jsonl"
    erows = [json.loads(ln) for ln in ep.read_text().splitlines()]
    for r in erows:
      for ev in r.get("closure") or ():
        if ev.get("stage") == "wait_release" and r.get("edge") == 201:
          ev["ok"] = 1
    _write_jsonl(ep, erows)
  with pytest.raises(CaptureError, match="false_wake_on_cancelled_event"):
    _run_synthetic_r02(c, s)

  # Negative 2: Missing `wait_release` for the parked WAIT -> FAIL!
  c, s = _clone("missing_release")
  w6p = c / "passive/probe/mfe_w6.jsonl"
  w6_rows = [
    json.loads(ln)
    for ln in w6p.read_text().splitlines()
    if not (json.loads(ln).get("event_kind") == "wait_release" and json.loads(ln).get("edge") == 201)
  ]
  _write_jsonl(w6p, w6_rows)
  with pytest.raises(CaptureError, match="missing WAIT release"):
    _run_synthetic_r02(c, s)

  # Negative 3: Premature `wait_release` BEFORE freeze (edge 199 < 201) -> FAIL!
  c, s = _clone("premature_release")
  w6p = c / "passive/probe/mfe_w6.jsonl"
  w6_rows = [json.loads(ln) for ln in w6p.read_text().splitlines()]
  for r in w6_rows:
    if r.get("event_kind") == "wait_release" and r.get("edge") == 201:
      r["edge"] = 199
  _write_jsonl(w6p, w6_rows)
  if instances >= 2:
    ep = c / "passive/edges.jsonl"
    erows = [json.loads(ln) for ln in ep.read_text().splitlines()]
    rel_ev = None
    for r in erows:
      if r.get("edge") == 201:
        kept = []
        for ev in r["closure"]:
          if ev.get("stage") == "wait_release":
            rel_ev = ev
          else:
            kept.append(ev)
        r["closure"] = kept
    assert rel_ev is not None
    erows.insert(
      0, {"edge": 199, "tile": 0, "instance": 0, "transport": [], "terminal": [], "closure": [rel_ev]}
    )
    _write_jsonl(ep, erows)
  with pytest.raises(CaptureError, match="WAIT release w6_state"):
    _run_synthetic_r02(c, s)

  # Negative 4: Spurious `wait_release(w6_state=0)` on cancelled txn without `wait_park` -> FAIL!
  c, s = _clone("unparked_cancel_release")
  w6p = c / "passive/probe/mfe_w6.jsonl"
  w6_rows = [
    json.loads(ln)
    for ln in w6p.read_text().splitlines()
    if not (json.loads(ln).get("event_kind") == "wait_park" and json.loads(ln).get("edge") == 155)
  ]
  _write_jsonl(w6p, w6_rows)
  with pytest.raises(CaptureError, match="WAIT release w6_state"):
    _run_synthetic_r02(c, s)


@pytest.mark.parametrize("instances", [1, 2])
def test_r02_nonzero_mark_events_positive_and_negatives(tmp_path: Path, instances: int) -> None:
  """Positive & negative controls for non-zero `MARK_EVENTS` (`pending_to_reset=1`, `EV_DONE` immutable)."""
  base_cdir, base_svc = _seed_synthetic_r02_capture(tmp_path, instances=instances, mode="nonzero_mark")

  # Positive: 1 Gen-1 alloc left EV_PENDING through DRAIN -> MARK_EVENTS converts it (pending_to_reset=1),
  # while slot 0 remains EV_DONE!
  r02, grade = _run_synthetic_r02(base_cdir, base_svc)
  assert grade["verdict"] == "PASS"
  assert r02.reconstructed_mark_pending == 1
  assert r02.gen1_owners[0]["completed"] == 1
  assert r02.gen1_owners[0]["confirmed_cancelled"] == 1
  assert r02.gen1_owners[0]["marked_reset"] == 1
  assert r02.gen1_owners[0]["outstanding"] == 0
  assert r02.ev_done_overwritten == 0

  def _clone(tag: str) -> tuple[Path, dict[str, Any]]:
    dst = tmp_path / f"mk_{instances}_{tag}"
    shutil.copytree(base_cdir, dst)
    return dst, copy.deepcopy(base_svc)

  # Negative 1: Self-attested `fake_mark` (`pending_to_reset=2` + `expected_pending_to_reset=2`) -> FAIL!
  c, s = _clone("self_attested_mark")
  s["reset_phases"][3]["pending_to_reset"] = 2
  s["reset_phases"][3]["expected_pending_to_reset"] = 2
  with pytest.raises(CancelCheckError, match="self-attested expected_pending_to_reset"):
    _run_synthetic_r02(c, s)

  # Negative 2: Coordinated over-reported MARK (`pending_to_reset=2` in BOTH boundary & services,
  # without self-attested key) -> reconstructed pending is 1 != 2 -> FAIL!
  c, s = _clone("over_reported_mark")
  s["reset_phases"][3]["pending_to_reset"] = 2
  bp = c / "passive/boundary.json"
  bdoc = json.loads(bp.read_text())
  for m in bdoc["messages"]:
    if m.get("type") == "RESET_PHASE_ACK" and m["fields"]["phase"] == "MARK_EVENTS":
      m["fields"]["pending_to_reset"] = 2
  _write_json(bp, bdoc)
  with pytest.raises(
    CancelCheckError, match="MARK_EVENTS pending_to_reset=2 != reconstructed pending allocs=1"
  ):
    _run_synthetic_r02(c, s)

  # Negative 3: Under-reported MARK (`pending_to_reset=0` across boundary & services, 1 unstored) -> FAIL!
  c, s = _clone("under_reported_mark")
  s["reset_phases"][3]["pending_to_reset"] = 0
  bp = c / "passive/boundary.json"
  bdoc = json.loads(bp.read_text())
  for m in bdoc["messages"]:
    if m.get("type") == "RESET_PHASE_ACK" and m["fields"]["phase"] == "MARK_EVENTS":
      m["fields"]["pending_to_reset"] = 0
  _write_json(bp, bdoc)
  with pytest.raises(
    CancelCheckError, match="MARK_EVENTS pending_to_reset=0 != reconstructed pending allocs=1"
  ):
    _run_synthetic_r02(c, s)

  # Negative 4: Persisted `EV_DONE` overwritten by a second store across cancel/MARK -> FAIL!
  c, s = _clone("ev_done_overwritten")
  ep = c / "passive/edges.jsonl"
  erows = [json.loads(ln) for ln in ep.read_text().splitlines()]
  ow1 = _int_owner(0, 0, 0)
  for r in erows:
    if r.get("edge") == 201:
      r["terminal"].append(
        {
          "token_kind": "w6_store",
          "logical_slot": 0,
          "incarnation": 1,
          "terminal_state": "error",
          "owner": ow1,
        }
      )
      if instances >= 2:
        r["closure"].append(
          {
            "stage": "w6",
            "tile_id": 0,
            "ctx_slot": 0,
            "ctx_generation": 0,
            "logical_slot": 0,
            "frame_generation": 1,
            "incarnation": 1,
            "scope": 0,
            "producer": _PRODUCER,
            "status": 2,
            "error_code": 11,
            "move_key": 0,
            "source_mask": 1,
            "apply": 1,
          }
        )
  _write_jsonl(ep, erows)
  w6p = c / "passive/probe/mfe_w6.jsonl"
  w6_rows = [json.loads(ln) for ln in w6p.read_text().splitlines()]
  w6_rows.insert(
    -1,
    {
      "edge": 201,
      "owner": _hex_owner(0, 0, 0),
      "selector": 1,
      "txn_id": "0x0",
      "event_kind": "terminal_store",
      "terminal_id": _pack_tid(0, 1),
      "w6_state": 2,
      "wait_event": None,
    },
  )
  _write_jsonl(w6p, w6_rows)
  with pytest.raises(CaptureError, match=r"EV_DONE overwritten|cross-stream|obligation crossed"):
    _run_synthetic_r02(c, s)


@pytest.mark.skipif(not R3_ROOT.is_dir(), reason="r3 baseline not present in workspace")
def test_r02_all_11_pristine_r3_scenarios_pass_end_to_end() -> None:
  """All 11 pristine real `attempt-v4-25-r3` cancel/reset/reuse scenarios (N=1..4) recompute PASS."""
  seen_inodes: dict[tuple[int, int], Path] = {}
  seen_nonces: dict[str, Path] = {}
  total_cps = 0
  for rid, contracts in CANCEL_ROW_CONTRACTS.items():
    row_spec = {"id": rid, "raw_relpath": f"architecture/{rid}", "cancel_points": list(contracts)}
    res = _check_cancel_reset_raw(R3_ROOT, row_spec, _HIST_R3_ARCH, seen_inodes, seen_nonces, set())
    assert res["verdict"] == "PASS"
    assert set(res["cancel_points"]) == set(contracts)
    total_cps += len(contracts)
  assert total_cps == 11


def _seed_isolated_r3_row(
  tmp_path: Path, row_id: str, cp: str, build_key: str
) -> tuple[Path, Path, dict[str, Any]]:
  base = tmp_path / f"iso_{row_id}_{cp}"
  shutil.copytree(R3_ROOT / "configs", base / "configs")
  shutil.copytree(R3_ROOT / "builds_sync" / build_key, base / "builds_sync" / build_key)
  contracts = CANCEL_ROW_CONTRACTS[row_id]
  for c in contracts.values():
    pkg_src = R3_ROOT / c.pkg_relpath
    pkg_dst = base / c.pkg_relpath
    if not pkg_dst.exists():
      shutil.copytree(pkg_src, pkg_dst)
  shutil.copytree(R3_ROOT / "architecture" / row_id, base / "architecture" / row_id)
  row_spec = {"id": row_id, "raw_relpath": f"architecture/{row_id}", "cancel_points": list(contracts)}
  return base, base / "architecture" / row_id / cp, row_spec


@pytest.mark.skipif(not R3_ROOT.is_dir(), reason="r3 baseline not present in workspace")
def test_r02_real_r3_n1_active_mac_rejects_all_review_mutants(tmp_path: Path) -> None:
  """Reproduce & reject ALL review R02 mutants on isolated `cancel_reset_reuse_n1/active_mac`."""
  base, _, row_spec = _seed_isolated_r3_row(tmp_path, "cancel_reset_reuse_n1", "active_mac", "v4_n1")
  assert _check_cancel_reset_raw(base, row_spec, _HIST_R3_ARCH, {}, {}, set())["verdict"] == "PASS"

  def _clone(tag: str) -> tuple[Path, Path]:
    dst = tmp_path / f"n1_{tag}"
    shutil.copytree(base, dst)
    return dst, dst / "architecture/cancel_reset_reuse_n1/active_mac"

  # 1. `bad_inc`: line 3121 edges.jsonl incarnation 1 -> 2
  r, c = _clone("bad_inc")
  ep = c / "passive/edges.jsonl"
  lines = ep.read_text().splitlines()
  row = json.loads(lines[3120])
  row["terminal"][0]["incarnation"] = 2
  lines[3120] = json.dumps(row)
  ep.write_text("\n".join(lines) + "\n", encoding="utf-8")
  with pytest.raises(VerifierError) as exc:
    _check_cancel_reset_raw(r, row_spec, _HIST_R3_ARCH, {}, {}, set())
  assert exc.value.exit_code == 1

  # 2a. `late_chain_open`: move chain_open from L3003@3002 to L3111@3110 after CANCEL@3107
  r, c = _clone("late_chain_open_edges")
  ep = c / "passive/edges.jsonl"
  lines = ep.read_text().splitlines()
  r3002 = json.loads(lines[3002])
  r3110 = json.loads(lines[3110])
  ev_chain = r3002["transport"].pop(0)
  r3110["transport"].append(ev_chain)
  lines[3002] = json.dumps(r3002)
  lines[3110] = json.dumps(r3110)
  ep.write_text("\n".join(lines) + "\n", encoding="utf-8")
  with pytest.raises(VerifierError, match="action accepted after freeze") as exc:
    _check_cancel_reset_raw(r, row_spec, _HIST_R3_ARCH, {}, {}, set())
  assert exc.value.exit_code == 1

  # 2b. `late_chain_open` coordinated across BOTH edges.jsonl AND mfe_w6.jsonl -> still fails freeze!
  w6p = c / "passive/probe/mfe_w6.jsonl"
  w6_rows = [json.loads(ln) for ln in w6p.read_text().splitlines()]
  for wr in w6_rows:
    if wr.get("event_kind") == "terminal_alloc" and wr.get("edge") == 3002:
      wr["edge"] = 3110
  _write_jsonl(w6p, w6_rows)
  with pytest.raises(VerifierError, match="action accepted after freeze") as exc:
    _check_cancel_reset_raw(r, row_spec, _HIST_R3_ARCH, {}, {}, set())
  assert exc.value.exit_code == 1

  # 3a. `error_to_done` (exact review mutant: L3121@3120 terminal_state error -> done)
  r, c = _clone("error_to_done")
  ep = c / "passive/edges.jsonl"
  lines = ep.read_text().splitlines()
  row = json.loads(lines[3120])
  row["terminal"][0]["terminal_state"] = "done"
  lines[3120] = json.dumps(row)
  ep.write_text("\n".join(lines) + "\n", encoding="utf-8")
  with pytest.raises(VerifierError, match="terminal state violates freeze boundary") as exc:
    _check_cancel_reset_raw(r, row_spec, _HIST_R3_ARCH, {}, {}, set())
  assert exc.value.exit_code == 1

  # 3b. `error_to_done` coordinated across edges.jsonl + mfe_w6.jsonl + report.json -> STILL fails freeze!
  w6p = c / "passive/probe/mfe_w6.jsonl"
  w6_rows = [json.loads(ln) for ln in w6p.read_text().splitlines()]
  for wr in w6_rows:
    if wr.get("event_kind") == "terminal_store" and wr.get("edge") == 3120:
      wr["w6_state"] = 1
  _write_jsonl(w6p, w6_rows)
  rep = json.loads((c / "report.json").read_text())
  rep["gen1_owners"][0]["completed"] = 4
  rep["gen1_owners"][0]["confirmed_cancelled"] = 1
  _write_json(c / "report.json", rep)
  with pytest.raises(VerifierError, match="terminal state violates freeze boundary") as exc:
    _check_cancel_reset_raw(r, row_spec, _HIST_R3_ARCH, {}, {}, set())
  assert exc.value.exit_code == 1

  # 4. `bad_reply`: change replayed_mem_rsp_header binding_generation 1 -> 2 across normal/passive/report!
  r, c = _clone("bad_reply")
  for p in (c / "normal/services.json", c / "passive/services.json", c / "report.json"):
    doc = json.loads(p.read_text())
    doc["late_echoes"]["replayed_mem_rsp_header"]["binding_generation"] = 2
    _write_json(p, doc)
  with pytest.raises(VerifierError, match="replayed_mem_rsp_header") as exc:
    _check_cancel_reset_raw(r, row_spec, _HIST_R3_ARCH, {}, {}, set())
  assert exc.value.exit_code == 1

  # 5a. `fake_mark`: self-attested MARK_EVENTS pending_to_reset=2 + expected_pending_to_reset=2!
  r, c = _clone("fake_mark_self_attest")
  for p in (c / "normal/services.json", c / "passive/services.json", c / "report.json"):
    doc = json.loads(p.read_text())
    doc["reset_phases"][3]["pending_to_reset"] = 2
    doc["reset_phases"][3]["expected_pending_to_reset"] = 2
    _write_json(p, doc)
  with pytest.raises(VerifierError, match="self-attested expected_pending_to_reset") as exc:
    _check_cancel_reset_raw(r, row_spec, _HIST_R3_ARCH, {}, {}, set())
  assert exc.value.exit_code == 1

  # 5b. `fake_mark` coordinated across normal/passive services, report, AND normal/passive boundary.json!
  r, c = _clone("fake_mark_coordinated")
  for p in (c / "normal/services.json", c / "passive/services.json", c / "report.json"):
    doc = json.loads(p.read_text())
    doc["reset_phases"][3]["pending_to_reset"] = 2
    _write_json(p, doc)
  for side in ("normal", "passive"):
    bp = c / side / "boundary.json"
    bdoc = json.loads(bp.read_text())
    for m in bdoc["messages"]:
      if m.get("type") == "RESET_PHASE_ACK" and m["fields"]["phase"] == "MARK_EVENTS":
        m["fields"]["pending_to_reset"] = 2
    _write_json(bp, bdoc)
  with pytest.raises(
    VerifierError, match="MARK_EVENTS pending_to_reset=2 != reconstructed pending allocs=0"
  ) as exc:
    _check_cancel_reset_raw(r, row_spec, _HIST_R3_ARCH, {}, {}, set())
  assert exc.value.exit_code == 1

  # 6a. `drop_wait`: drop all 9 wait_release lines in mfe_w6.jsonl -> FAIL!
  r, c = _clone("drop_wait_all")
  w6p = c / "passive/probe/mfe_w6.jsonl"
  w6_rows = [
    json.loads(ln)
    for ln in w6p.read_text().splitlines()
    if json.loads(ln).get("event_kind") != "wait_release"
  ]
  _write_jsonl(w6p, w6_rows)
  with pytest.raises(VerifierError, match="missing WAIT release") as exc:
    _check_cancel_reset_raw(r, row_spec, _HIST_R3_ARCH, {}, {}, set())
  assert exc.value.exit_code == 1

  # 6b. `drop_wait` single-line (drop ONLY L167, one unparked Gen-1 wait_release) -> caught via uce_issue!
  r, c = _clone("drop_wait_single_g1")
  w6p = c / "passive/probe/mfe_w6.jsonl"
  lines = w6p.read_text().splitlines()
  assert json.loads(lines[166])["event_kind"] == "wait_release"
  del lines[166]
  w6p.write_text("\n".join(lines) + "\n", encoding="utf-8")
  with pytest.raises(VerifierError, match="missing WAIT release") as exc:
    _check_cancel_reset_raw(r, row_spec, _HIST_R3_ARCH, {}, {}, set())
  assert exc.value.exit_code == 1

  # 7. `bad_wait_state`: flip w6_state 1 -> 0 on L167 (and all 9) -> FAIL!
  r, c = _clone("bad_wait_state")
  w6p = c / "passive/probe/mfe_w6.jsonl"
  w6_rows = [json.loads(ln) for ln in w6p.read_text().splitlines()]
  for wr in w6_rows:
    if wr.get("event_kind") == "wait_release":
      wr["w6_state"] = 0
  _write_jsonl(w6p, w6_rows)
  with pytest.raises(VerifierError, match="WAIT release w6_state") as exc:
    _check_cancel_reset_raw(r, row_spec, _HIST_R3_ARCH, {}, {}, set())
  assert exc.value.exit_code == 1

  # 8. Missing probe streams (`mfe_w6`, `w1_budget`, `uce_issue`, `w4_payload`, `stall_and_am`,
  # `request.json`) -> INCOMPLETE (2)!
  for probe_name in (
    "mfe_w6.jsonl",
    "w1_budget.jsonl",
    "uce_issue.jsonl",
    "w4_payload.jsonl",
    "stall_and_am.jsonl",
    "request.json",
  ):
    r, c = _clone(f"missing_{probe_name}")
    (c / "passive/probe" / probe_name).unlink()
    with pytest.raises(VerifierError) as exc:
      _check_cancel_reset_raw(r, row_spec, _HIST_R3_ARCH, {}, {}, set())
    assert exc.value.exit_code == 2

  # 9. Composite error priority: R02 semantic FAIL (`error_to_done`) + missing `w4_payload.jsonl`
  # (INCOMPLETE) MUST preserve Plan §9.3 precedence `FAIL` (1) > `INCOMPLETE` (2)!
  r, c = _clone("composite_fail_over_incomplete")
  ep = c / "passive/edges.jsonl"
  lines = ep.read_text().splitlines()
  row = json.loads(lines[3120])
  row["terminal"][0]["terminal_state"] = "done"
  lines[3120] = json.dumps(row)
  ep.write_text("\n".join(lines) + "\n", encoding="utf-8")
  (c / "passive/probe/w4_payload.jsonl").unlink()
  with pytest.raises(VerifierError, match=r"R02 semantic failure precedes incomplete") as exc:
    _check_cancel_reset_raw(r, row_spec, _HIST_R3_ARCH, {}, {}, set())
  assert exc.value.exit_code == 1


@pytest.mark.skipif(not R3_ROOT.is_dir(), reason="r3 baseline not present in workspace")
def test_r02_real_r3_n4_ctx0_first_cancel_rejects_abort_terminal_and_w1_mutants(tmp_path: Path) -> None:
  """Reproduce & reject N4 R02 mutants (`drop_task_abort`, `bad_terminal_copy`, W1, error->done)."""
  base, _, row_spec = _seed_isolated_r3_row(
    tmp_path, "cancel_reset_reuse_n4_bilateral", "ctx0_first_cancel", "v4_n4"
  )
  assert _check_cancel_reset_raw(base, row_spec, _HIST_R3_ARCH, {}, {}, set())["verdict"] == "PASS"

  def _clone(tag: str) -> tuple[Path, Path]:
    dst = tmp_path / f"n4_{tag}"
    shutil.copytree(base, dst)
    return dst, dst / "architecture/cancel_reset_reuse_n4_bilateral/ctx0_first_cancel"

  # 1. `drop_task_abort`: delete `task_abort` from L17442 in edges.jsonl -> FAIL!
  r, c = _clone("drop_task_abort")
  ep = c / "passive/edges.jsonl"
  lines = ep.read_text().splitlines()
  row = json.loads(lines[17441])
  before_len = len(row["closure"])
  row["closure"] = [ev for ev in row["closure"] if ev.get("stage") != "task_abort"]
  assert len(row["closure"]) == before_len - 1
  lines[17441] = json.dumps(row)
  ep.write_text("\n".join(lines) + "\n", encoding="utf-8")
  with pytest.raises(VerifierError, match="missing closure task_abort") as exc:
    _check_cancel_reset_raw(r, row_spec, _HIST_R3_ARCH, {}, {}, set())
  assert exc.value.exit_code == 1

  # 2. `bad_terminal_copy`: mutate L17522 `terminal` copy (`error`->`done`), leaving `closure.w6` intact!
  r, c = _clone("bad_terminal_copy")
  ep = c / "passive/edges.jsonl"
  lines = ep.read_text().splitlines()
  row = json.loads(lines[17521])
  assert row["terminal"][0]["terminal_state"] == "error"
  row["terminal"][0]["terminal_state"] = "done"
  lines[17521] = json.dumps(row)
  ep.write_text("\n".join(lines) + "\n", encoding="utf-8")
  with pytest.raises(VerifierError, match=r"terminal state violates freeze boundary|cross-stream") as exc:
    _check_cancel_reset_raw(r, row_spec, _HIST_R3_ARCH, {}, {}, set())
  assert exc.value.exit_code == 1

  # 3. `bad_terminal_copy` incarnation change on `terminal` copy only -> cross-stream mismatch FAIL!
  r, c = _clone("bad_terminal_copy_inc")
  ep = c / "passive/edges.jsonl"
  lines = ep.read_text().splitlines()
  row = json.loads(lines[17521])
  row["terminal"][0]["incarnation"] = 9
  lines[17521] = json.dumps(row)
  ep.write_text("\n".join(lines) + "\n", encoding="utf-8")
  with pytest.raises(VerifierError, match=r"cross-stream|obligation crossed") as exc:
    _check_cancel_reset_raw(r, row_spec, _HIST_R3_ARCH, {}, {}, set())
  assert exc.value.exit_code == 1

  # 4. Coordinated N4 `error_to_done` across `terminal`, `closure.w6`, `mfe_w6.jsonl`, AND `report.json`!
  r, c = _clone("coord_error_to_done")
  ep = c / "passive/edges.jsonl"
  lines = ep.read_text().splitlines()
  row = json.loads(lines[17521])
  row["terminal"][0]["terminal_state"] = "done"
  for ev in row["closure"]:
    if ev.get("stage") == "w6" and ev.get("apply") == 1:
      ev["status"] = 1
      ev["error_code"] = 0
  lines[17521] = json.dumps(row)
  ep.write_text("\n".join(lines) + "\n", encoding="utf-8")
  w6p = c / "passive/probe/mfe_w6.jsonl"
  w6_rows = [json.loads(ln) for ln in w6p.read_text().splitlines()]
  for wr in w6_rows:
    if wr.get("event_kind") == "terminal_store" and wr.get("edge") == 4381:
      wr["w6_state"] = 1
  _write_jsonl(w6p, w6_rows)
  rep = json.loads((c / "report.json").read_text())
  for ow in rep["gen1_owners"]:
    if ow["ctx_slot"] == 0:
      ow["completed"] += 1
      ow["confirmed_cancelled"] -= 1
  _write_json(c / "report.json", rep)
  with pytest.raises(VerifierError, match="terminal state violates freeze boundary") as exc:
    _check_cancel_reset_raw(r, row_spec, _HIST_R3_ARCH, {}, {}, set())
  assert exc.value.exit_code == 1

  # 5. W1 credit tamper: mutate `w1_budget.jsonl` final balance (reserved_pairs 0->1, free_pairs 4->3)!
  r, c = _clone("w1_unsettled")
  w1p = c / "passive/probe/w1_budget.jsonl"
  w1_rows: list[dict[str, Any]] = [json.loads(ln) for ln in w1p.read_text().splitlines()]
  w1_rows[-2]["reserved_pairs"] = 1
  w1_rows[-2]["free_pairs"] = 3
  _write_jsonl(w1p, w1_rows)
  with pytest.raises(VerifierError, match="w1_budget unsettled at EOF") as exc:
    _check_cancel_reset_raw(r, row_spec, _HIST_R3_ARCH, {}, {}, set())
  assert exc.value.exit_code == 1

  # 6. W1 coordinated summary tamper: inflate `w1_conservation.reserves/releases` 5 -> 9 across all 3 JSONs!
  r, c = _clone("w1_summary_inflate")
  for p in (c / "normal/services.json", c / "passive/services.json", c / "report.json"):
    doc = json.loads(p.read_text())
    doc["w1_conservation"]["reserves"] = 9
    doc["w1_conservation"]["releases"] = 9
    _write_json(p, doc)
  with pytest.raises(VerifierError, match=r"w1_conservation .* != boundary") as exc:
    _check_cancel_reset_raw(r, row_spec, _HIST_R3_ARCH, {}, {}, set())
  assert exc.value.exit_code == 1
