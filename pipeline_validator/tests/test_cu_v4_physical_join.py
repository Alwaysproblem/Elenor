from __future__ import annotations

import copy
import json
import os
import struct
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

import pytest
import yaml

from hardware.coral_nexus.verification.checkers import cu_multi_check, cu_pipeline_check
from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError
from hardware.coral_nexus.verification.checkers.cu_v4_examples_verifier import (
  _DEFAULT_SLOTS_BY_MODE,
  _const_oracle,
  _eval_arch_oracle_spec,
  _expected_general_params,
  _load_policies_from_release,
  _prepare_launch_from_root,
  _resolve_release_spec,
  _slot_by_owner_from_window,
)
from hardware.coral_nexus.verification.checkers.cu_v4_general_check import check_v4_general_pair
from hardware.coral_nexus.verification.checkers.cu_v4_physical_join import (
  V4PhysicalJoinVerifier,
  iter_lockstep_edge_batches,
  parse_w1_phase_grants,
)
from hardware.coral_nexus.verification.oracle.cu_v4_example_inputs import (
  EXAMPLE_SPECS,
  evaluate_example_oracle,
)
from pipeline_validator.config import _StrictHwYamlLoader

_RUN = "a" * 64
_R3_ROOT = Path(__file__).resolve().parents[2] / "out/coral_nexus/n4-examples/attempt-v4-25-r3"


def _mk_owner(ctx: int, gen: int, *, task_id: int | None = None) -> dict[str, Any]:
  tid = ctx if task_id is None else task_id
  return {
    "tile_id": 0,
    "ctx_slot": ctx,
    "ctx_generation": hex(gen),
    "task_key": {
      "launch_generation": "0x1",
      "root_launch_generation": "0x1",
      "dispatch_ordinal": hex(ctx),
      "task_id": hex(tid),
      "context_handle": hex(gen),
    },
  }


def _pack_words(words: list[int]) -> str:
  assert len(words) == 8
  return struct.pack("<8I", *words).hex()


def _run_strict_join(fx: dict[str, Any]) -> Any:
  sbo: dict[tuple[int, int], str] = fx["slot_by_owner"]
  known = set(sbo)
  lo16 = {(c, g & 0xFFFF): (c, g) for c, g in known}
  lo32 = {(c, g & 0xFFFFFFFF): (c, g) for c, g in known}
  tk_map: dict[tuple[int, int], tuple[int, int, int, int, int]] = {}

  def _chk_run(row: Any, sname: str) -> None:
    if row.get("run") != _RUN:
      raise CaptureError("FAIL", f"{sname}: bad run")

  closed_grants = parse_w1_phase_grants(
    fx["w1_rows"],
    instances=fx["instances"],
    policies_by_slot=fx["policies_by_slot"],
    slot_by_owner=sbo,
    known_owners=known,
    owners_lo16=lo16,
    owners_lo32=lo32,
    check_run=_chk_run,
    record_owner=lambda _o, _ob, _w: None,
    check_quota=False,
  )
  joiner = V4PhysicalJoinVerifier(
    instances=fx["instances"],
    policies_by_slot=fx["policies_by_slot"],
    slot_by_owner=sbo,
    closed_grants=closed_grants,
    expected_run=_RUN,
    tile_id=0,
    owner_task_keys=tk_map or None,
    text_bases_by_slot=fx["text_bases_by_slot"],
    strict=True,
    expect_w4_stream=True,
    expect_uce_stream=True,
  )
  for cur_edge, e_b, s_b, u_b, w4_b in iter_lockstep_edge_batches(
    fx["edges_rows"], fx["stall_rows"], fx["uce_rows"], fx["w4_rows"]
  ):
    joiner.step_edge(cur_edge, e_b, s_b, u_b, w4_b)
  return joiner.finish()


def _build_strict_n1_preload() -> dict[str, Any]:
  """Minimal strict-mode N=1 preload capture with 8 L words, 1 MAC beat, 1 drain row (16 beats)."""
  own = _mk_owner(0, 1)
  pol = {
    "task_pairs": 1,
    "actions": [{"kind": "chain", "logical_slot": 0, "bank": 0, "event": 2}],
    "chains": [
      {
        "source": "preload",
        "first_group": 0,
        "m": 1,
        "m_mask": 0x1,
        "n": 4,
        "n_mask": 0xF,
        "k": 4,
        "slice_k": 4,
      }
    ],
    "operations": [
      {"step": "mac", "chain": 0, "pc_begin": 0x100, "pc_end": 0x120},
      {"step": "drain", "chain": 0, "pc_begin": 0x200, "pc_end": 0x220},
    ],
  }
  words = [0x1100 + i for i in range(8)]
  drain_mk = 0x55AA
  mac_tag = 0x1001
  dr_tag = 0x1002
  w1_rows = [
    {
      "run": _RUN,
      "edge": 10,
      "event_kind": "tile_phase_open",
      "owner": copy.deepcopy(own),
      "ticket_key": "0x1",
      "phase_grant_mask": "0x1",
      "phase_vme_quota": 1,
    },
    {
      "run": _RUN,
      "edge": 80,
      "event_kind": "tile_phase_release",
      "owner": copy.deepcopy(own),
      "ticket_key": "0x1",
      "phase_grant_mask": "0x1",
      "phase_vme_quota": 1,
    },
  ]

  def _erow(edge: int, **kw: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
      "run": _RUN,
      "edge": edge,
      "instance": 0,
      "owner": copy.deepcopy(own),
      "phase_generation": 1,
      "entries": [],
      "transport": [],
      "vector": [],
      "L": [],
      "operand": [],
      "compute": [],
      "D": [],
    }
    base.update(kw)
    return base

  edges_rows: list[dict[str, Any]] = [
    _erow(
      10,
      owner=None,
      phase_generation=None,
      entries=[{"stage": "phase_open", "owner": copy.deepcopy(own), "grant_generation": 1}],
    ),
    _erow(
      12,
      transport=[
        {
          "stage": "chain_open",
          "owner": copy.deepcopy(own),
          "logical_slot": 2,
          "grant_generation": 1,
          "move_key": drain_mk,
        }
      ],
    ),
    _erow(15, vector={"stage": "response", "write": 0, "ctx_slot": 0, "ctx_generation": 1, "op_seq": 7}),
  ]
  w4_rows = [
    {
      "run": _RUN,
      "edge": 15,
      "owner": copy.deepcopy(own),
      "path_kind": "vec_rsp",
      "visible": 0,
      "producer_kind": "local_frame",
      "source_lock_id": 1,
      "move_txn": "0x20",
      "preload_side": "A",
      "req_id": hex(7 << 8),
      "payload_hex": _pack_words(words),
    }
  ]
  stall_rows: list[dict[str, Any]] = [
    {
      "run": _RUN,
      "edge": 15,
      "instance": 0,
      "owner": copy.deepcopy(own),
      "source_delivery_kind": "preload_fill",
      "stall_bits": "0x0",
      "chain": 0,
      "operand_group": 0,
      "group_generation": "0x0",
      "producer_kind": "local_frame",
      "source_lock_id": 1,
      "move_txn": "0x20",
      "preload_side": "A",
    }
  ]
  for wi, wval in enumerate(words):
    e_i = 20 + wi
    edges_rows.append(_erow(e_i))
    stall_rows.append(
      {
        "run": _RUN,
        "edge": e_i,
        "instance": 0,
        "owner": copy.deepcopy(own),
        "source_delivery_kind": "preload_l_write",
        "stall_bits": "0x0",
        "chain": 0,
        "operand_group": 0,
        "group_generation": "0x0" if wi == 0 else "0x1",
        "l_slice": 0,
        "l_word": wi,
        "row_index": 0,
        "producer_kind": "local_frame",
        "source_lock_id": 1,
        "move_txn": "0x20",
        "preload_side": "A",
        "drain_word": hex(wval),
      }
    )

  uce_rows: list[dict[str, Any]] = [
    {
      "run": _RUN,
      "edge": 30,
      "stage": "e2_accept",
      "owner": copy.deepcopy(own),
      "op_seq": 100,
      "pc": "0x100",
      "parent_tag": hex(mac_tag),
    },
    {
      "run": _RUN,
      "edge": 36,
      "stage": "return",
      "return_source": "vme_rt",
      "owner": copy.deepcopy(own),
      "op_seq": 100,
      "parent_tag": hex(mac_tag),
    },
    {
      "run": _RUN,
      "edge": 40,
      "stage": "e2_accept",
      "owner": copy.deepcopy(own),
      "op_seq": 101,
      "pc": "0x200",
      "parent_tag": hex(dr_tag),
    },
  ]
  edges_rows.append(
    _erow(
      34,
      compute=[
        {
          "stage": "bf16_pe_accept",
          "ctx_slot": 0,
          "ctx_generation": 1,
          "op_seq": 100,
          "logical_chain": 0,
          "pe_block": 0,
          "strip": 0,
          "mt_index": 0,
          "valid_lanes": 16,
          "mask": "0xffffffff",
          "a": [1, 2],
          "b": [3, 4],
        }
      ],
    )
  )
  stall_rows.append(
    {
      "run": _RUN,
      "edge": 34,
      "instance": 0,
      "owner": copy.deepcopy(own),
      "source_delivery_kind": "preload_mac",
      "stall_bits": "0x0",
      "chain": 0,
      "bank": 0,
      "operand_group": 0,
      "group_generation": "0x1",
      "parent_tag": hex(mac_tag),
      "pe_block": 0,
      "pe_strip": 0,
      "active_mask": "0xffffffff",
      "effective_work": 16,
      "pe_a": [1, 2],
      "pe_b": [3, 4],
    }
  )
  for col in range(16):
    e_d = 45 + col
    edges_rows.append(_erow(e_d))
    stall_rows.append(
      {
        "run": _RUN,
        "edge": e_d,
        "instance": 0,
        "owner": copy.deepcopy(own),
        "source_delivery_kind": "am_drain",
        "stall_bits": "0x0",
        "chain": 0,
        "bank": 0,
        "drain_txn": hex(drain_mk),
        "drain_row": 0,
        "drain_word": hex(0x7000 + col),
      }
    )
  for ri in range(4):
    uce_rows.append(
      {
        "run": _RUN,
        "edge": 65 + ri,
        "stage": "return",
        "return_source": "vme_drain",
        "owner": copy.deepcopy(own),
        "op_seq": 101,
        "parent_tag": hex(dr_tag),
      }
    )
  edges_rows.sort(key=lambda r: int(r["edge"]))
  stall_rows.sort(key=lambda r: int(r["edge"]))
  uce_rows.sort(key=lambda r: int(r["edge"]))
  return {
    "instances": 1,
    "policies_by_slot": {"A": pol},
    "slot_by_owner": {(0, 1): "A"},
    "text_bases_by_slot": {"A": 0},
    "w1_rows": w1_rows,
    "edges_rows": edges_rows,
    "stall_rows": stall_rows,
    "uce_rows": uce_rows,
    "w4_rows": w4_rows,
  }


def _build_strict_multi() -> dict[str, Any]:
  """Minimal strict-mode N=2 capture: chain 0 (inst 0, preload) & chain 1 (inst 1, vrf)."""
  own = _mk_owner(0, 1)
  pol = {
    "task_pairs": 1,
    "actions": [
      {"kind": "chain", "logical_slot": 0, "bank": 0, "event": 2},
      {"kind": "chain", "logical_slot": 1, "bank": 0, "event": 3},
    ],
    "chains": [
      {
        "source": "preload",
        "first_group": 0,
        "m": 1,
        "m_mask": 0x1,
        "n": 4,
        "n_mask": 0xF,
        "k": 4,
        "slice_k": 4,
      },
      {
        "source": "vrf",
        "first_group": 0,
        "m": 1,
        "m_mask": 0x1,
        "n": 4,
        "n_mask": 0xF,
        "k": 4,
        "slice_k": 4,
      },
    ],
    "operations": [
      {"step": "mac", "chain": 0, "pc_begin": 0x100, "pc_end": 0x120},
      {"step": "mac", "chain": 1, "pc_begin": 0x140, "pc_end": 0x160},
      {"step": "drain", "chain": 0, "pc_begin": 0x200, "pc_end": 0x220},
    ],
  }
  words = [0x2200 + i for i in range(8)]
  mk0 = 0x6001
  mk1 = 0x6002
  tag_m0 = (1 << 45) | (200 << 13) | 0
  tag_m1 = (1 << 45) | (201 << 13) | 0
  tag_d0 = (1 << 45) | (202 << 13) | 0
  w1_rows = [
    {
      "run": _RUN,
      "edge": 10,
      "event_kind": "tile_phase_open",
      "owner": copy.deepcopy(own),
      "ticket_key": "0x1",
      "phase_grant_mask": "0x3",
      "phase_vme_quota": 2,
    },
    {
      "run": _RUN,
      "edge": 90,
      "event_kind": "tile_phase_release",
      "owner": copy.deepcopy(own),
      "ticket_key": "0x1",
      "phase_grant_mask": "0x3",
      "phase_vme_quota": 2,
    },
  ]

  edges_by_key: dict[tuple[int, int], dict[str, Any]] = {}

  def _ensure_pair(edge: int, *, owned: bool = True) -> tuple[dict[str, Any], dict[str, Any]]:
    for inst in (0, 1):
      if (edge, inst) not in edges_by_key:
        edges_by_key[(edge, inst)] = {
          "run": _RUN,
          "edge": edge,
          "instance": inst,
          "owner": copy.deepcopy(own) if owned else None,
          "phase_generation": 1 if owned else None,
          "entries": [],
          "transport": [],
          "frontend": [],
          "pipeline": [],
          "L": [],
          "operand": [],
          "compute": [],
          "D": [],
          "chains": [
            {"logical_chain": 0 if inst == 0 else 1, "am_bank": 0, "move_key": mk0 if inst == 0 else mk1},
            None,
          ]
          if owned
          else [None, None],
        }
    return edges_by_key[(edge, 0)], edges_by_key[(edge, 1)]

  e10_0, _ = _ensure_pair(10, owned=False)
  e10_0["entries"].append(
    {"stage": "phase_open", "owner": copy.deepcopy(own), "mapping": [1, 2], "grant_generation": 1}
  )
  e12_0, e12_1 = _ensure_pair(12)
  e12_0["transport"].append(
    {
      "stage": "chain_open",
      "owner": copy.deepcopy(own),
      "logical_chain": 0,
      "grant_generation": 1,
      "move_key": mk0,
    }
  )
  e12_1["transport"].append(
    {
      "stage": "chain_open",
      "owner": copy.deepcopy(own),
      "logical_chain": 1,
      "grant_generation": 1,
      "move_key": mk1,
    }
  )

  # Preload fill + 8 L beats on inst 0 (non-common edges 20..27)
  e15_0, _ = _ensure_pair(15)
  e15_0["operand"].append(
    {
      "stage": "fill",
      "ctx_slot": 0,
      "ctx_generation": 1,
      "block": 0,
      "operand_group": 0,
      "op_seq": 1,
      "move_key": 0x20,
      "side": 0,
      "fragment": {"slice_index": 0, "group_generation": 0},
      "data": list(words),
    }
  )
  w4_rows = [
    {
      "run": _RUN,
      "edge": 15,
      "owner": copy.deepcopy(own),
      "path_kind": "vec_rsp",
      "visible": 0,
      "producer_kind": "local_frame",
      "source_lock_id": 1,
      "move_txn": "0x20",
      "preload_side": "A",
      "req_id": "0x100",
      "payload_hex": _pack_words(words),
    }
  ]
  stall_rows: list[dict[str, Any]] = [
    {
      "run": _RUN,
      "edge": 15,
      "instance": 0,
      "owner": copy.deepcopy(own),
      "source_delivery_kind": "preload_fill",
      "stall_bits": "0x0",
      "chain": 0,
      "operand_group": 0,
      "group_generation": "0x0",
      "producer_kind": "local_frame",
      "source_lock_id": 1,
      "move_txn": "0x20",
      "preload_side": "A",
    }
  ]
  for wi, wval in enumerate(words):
    e_i = 20 + wi
    er0, _ = _ensure_pair(e_i)
    gg_i = 0 if wi == 0 else 1
    er0["L"].append(
      {
        "ctx_slot": 0,
        "ctx_generation": 1,
        "block": 0,
        "operand_group": 0,
        "phase_generation": 1,
        "fragment": {"slice_index": 0, "group_generation": gg_i, "logical_slot": 0},
        "valid_bytes": 4,
        "word": wi,
        "data": wval,
        "move_key": 0x20,
        "side": 0,
      }
    )
    stall_rows.append(
      {
        "run": _RUN,
        "edge": e_i,
        "instance": 0,
        "owner": copy.deepcopy(own),
        "source_delivery_kind": "preload_l_write",
        "stall_bits": "0x0",
        "chain": 0,
        "operand_group": 0,
        "group_generation": hex(gg_i),
        "row_index": 0,
        "producer_kind": "local_frame",
        "source_lock_id": 1,
        "move_txn": "0x20",
        "preload_side": "A",
        "drain_word": hex(wval),
      }
    )

  # E2 accept + mode + MAC beats on chain 0 (inst 0, edge 35) and chain 1 (inst 1, edge 42)
  e30_0, e30_1 = _ensure_pair(30)
  e30_0["frontend"].append(
    {
      "stage": "e2",
      "armed": 1,
      "ctx_slot": 0,
      "tag": tag_m0,
      "instance_mask": 1,
      "operation": 0,
      "class": 5,
      "am_bank": 0,
      "pc": 0x100,
      "move_key": mk0,
    }
  )
  e30_1["frontend"].append(
    {
      "stage": "e2",
      "armed": 1,
      "ctx_slot": 0,
      "tag": tag_m1,
      "instance_mask": 2,
      "operation": 1,
      "class": 5,
      "am_bank": 0,
      "pc": 0x140,
      "move_key": mk1,
    }
  )
  e32_0, e32_1 = _ensure_pair(32)
  e32_0["frontend"].append(
    {"stage": "mode", "accepted": 1, "ctx_slot": 0, "class": 5, "tag": tag_m0, "pc": 0x100}
  )
  e32_1["frontend"].append(
    {"stage": "mode", "accepted": 1, "ctx_slot": 0, "class": 5, "tag": tag_m1, "pc": 0x140}
  )

  e35_0, _ = _ensure_pair(35)
  e35_0["operand"].append(
    {
      "stage": "consume",
      "ctx_slot": 0,
      "ctx_generation": 1,
      "block": 0,
      "operand_group": 0,
      "fragment": {"slice_index": 0, "group_generation": 1},
      "tag": tag_m0,
    }
  )
  e35_0["compute"].append(
    {
      "stage": "bf16_pe_accept",
      "tag": tag_m0,
      "pe_block": 0,
      "strip": 0,
      "mt_index": 0,
      "valid_lanes": 16,
      "mask": "0xffffffff",
      "a": [10, 20],
      "b": [30, 40],
    }
  )
  stall_rows.append(
    {
      "run": _RUN,
      "edge": 35,
      "instance": 0,
      "owner": copy.deepcopy(own),
      "source_delivery_kind": "preload_mac",
      "stall_bits": "0x0",
      "chain": 0,
      "bank": 0,
      "operand_group": 0,
      "group_generation": "0x1",
      "parent_tag": hex(tag_m0),
      "pe_block": 0,
      "pe_strip": 0,
      "active_mask": "0xffffffff",
      "effective_work": 16,
      "pe_a": [10, 20],
      "pe_b": [30, 40],
    }
  )
  e38_0, _ = _ensure_pair(38)
  e38_0["operand"].append(
    {
      "stage": "release",
      "ctx_slot": 0,
      "ctx_generation": 1,
      "block": 0,
      "operand_group": 0,
      "fragment": {"slice_index": 0, "group_generation": 1},
      "tag": tag_m0,
    }
  )
  e38_0["pipeline"].append({"stage": "retire", "tag": tag_m0})

  _, e42_1 = _ensure_pair(42)
  e42_1["compute"].append(
    {
      "stage": "bf16_pe_accept",
      "tag": tag_m1,
      "pe_block": 0,
      "strip": 0,
      "mt_index": 0,
      "valid_lanes": 16,
      "mask": "0xffffffff",
      "a": [50, 60],
      "b": [70, 80],
    }
  )
  stall_rows.append(
    {
      "run": _RUN,
      "edge": 42,
      "instance": 1,
      "owner": copy.deepcopy(own),
      "source_delivery_kind": "vrf_mac",
      "stall_bits": "0x0",
      "chain": 1,
      "bank": 0,
      "operand_group": 0,
      "group_generation": "0x0",
      "parent_tag": hex(tag_m1),
      "pe_block": 0,
      "pe_strip": 0,
      "active_mask": "0xffffffff",
      "effective_work": 16,
      "pe_a": [50, 60],
      "pe_b": [70, 80],
    }
  )
  _, e45_1 = _ensure_pair(45)
  e45_1["pipeline"].append({"stage": "retire", "tag": tag_m1})

  # Drain row for chain 0 on inst 0 (edges 55..70)
  e50_0, _ = _ensure_pair(50)
  e50_0["frontend"].append(
    {
      "stage": "e2",
      "armed": 1,
      "ctx_slot": 0,
      "tag": tag_d0,
      "instance_mask": 1,
      "operation": 2,
      "class": 6,
      "am_bank": 0,
      "pc": 0x200,
      "move_key": mk0,
    }
  )
  e52_0, _ = _ensure_pair(52)
  e52_0["frontend"].append(
    {"stage": "mode", "accepted": 1, "ctx_slot": 0, "class": 6, "tag": tag_d0, "pc": 0x200}
  )
  for col in range(16):
    e_d = 55 + col
    er0, _ = _ensure_pair(e_d)
    d_val = 0x8000 + col
    er0["D"].append(
      {
        "logical_chain": 0,
        "am_bank": 0,
        "move_key": mk0,
        "row": 0,
        "column": col,
        "row_beat": col,
        "data": d_val,
      }
    )
    stall_rows.append(
      {
        "run": _RUN,
        "edge": e_d,
        "instance": 0,
        "owner": copy.deepcopy(own),
        "source_delivery_kind": "am_drain",
        "stall_bits": "0x0",
        "chain": 0,
        "bank": 0,
        "drain_txn": hex(mk0),
        "drain_row": 0,
        "drain_word": hex(d_val),
      }
    )
  e75_0, _ = _ensure_pair(75)
  e75_0["frontend"].append({"stage": "rv_done", "ctx_slot": 0, "ctx_generation": 1, "op_seq": 202})

  uce_rows: list[dict[str, Any]] = [
    {
      "run": _RUN,
      "edge": 30,
      "stage": "e2_accept",
      "owner": copy.deepcopy(own),
      "op_seq": 200,
      "pc": "0x100",
      "parent_tag": hex(tag_m0),
    },
    {
      "run": _RUN,
      "edge": 30,
      "stage": "e2_accept",
      "owner": copy.deepcopy(own),
      "op_seq": 201,
      "pc": "0x140",
      "parent_tag": hex(tag_m1),
    },
    {
      "run": _RUN,
      "edge": 38,
      "stage": "return",
      "return_source": "vme_rt",
      "owner": copy.deepcopy(own),
      "op_seq": 200,
      "parent_tag": hex(tag_m0),
    },
    {
      "run": _RUN,
      "edge": 45,
      "stage": "return",
      "return_source": "vme_rt",
      "owner": copy.deepcopy(own),
      "op_seq": 201,
      "parent_tag": hex(tag_m1),
    },
    {
      "run": _RUN,
      "edge": 50,
      "stage": "e2_accept",
      "owner": copy.deepcopy(own),
      "op_seq": 202,
      "pc": "0x200",
      "parent_tag": hex(tag_d0),
    },
  ]
  for ri in range(4):
    uce_rows.append(
      {
        "run": _RUN,
        "edge": 72 + ri,
        "stage": "return",
        "return_source": "vme_drain",
        "owner": copy.deepcopy(own),
        "op_seq": 202,
        "parent_tag": hex(tag_d0),
      }
    )

  edges_rows = [edges_by_key[k] for k in sorted(edges_by_key)]
  stall_rows.sort(key=lambda r: (int(r["edge"]), int(r["instance"])))
  uce_rows.sort(key=lambda r: int(r["edge"]))
  return {
    "instances": 2,
    "policies_by_slot": {"A": pol},
    "slot_by_owner": {(0, 1): "A"},
    "text_bases_by_slot": {"A": 0},
    "w1_rows": w1_rows,
    "edges_rows": edges_rows,
    "stall_rows": stall_rows,
    "uce_rows": uce_rows,
    "w4_rows": w4_rows,
  }


def test_strict_n1_preload_positive() -> None:
  summ = _run_strict_join(_build_strict_n1_preload())
  assert summ.l_beats_total == 8
  assert summ.m_beats_total == 1
  assert summ.d_beats_total == 16
  assert summ.e2_parents_total == 2
  assert summ.vme_rt_returns_total == 1
  assert summ.vme_drain_returns_total == 4


@pytest.mark.parametrize(
  ("mutant", "pattern"),
  [
    ("bad_positive_ggen_mac", r"group_generation|wrong_generation"),
    ("bad_positive_ggen_lwrite", r"ggen|wrong_generation"),
    ("wrong_n1_op_seq", r"op_seq"),
    ("wrong_n1_logical_chain", r"logical_chain"),
    ("bad_n1_parent_tag", r"parent_tag"),
    ("wrong_n1_drain_txn", r"transaction mismatch"),
    ("corrupt_l_payload_word", r"L data mismatch"),
    ("delete_l_beat", r"L data mismatch|l_word|incomplete preload_l_write"),
    ("delete_m_beat_both", r"0 lanes|incomplete_or_excess_chain_macs"),
    ("delete_d_beat", r"incomplete_am_drain_row"),
    ("missing_vme_rt", r"missing_return_for_e2_parent"),
    ("wrong_owner_task_key", r"task_key"),
    ("wrong_bank", r"wrong_bank"),
  ],
)
def test_strict_n1_preload_negatives(mutant: str, pattern: str) -> None:
  fx = _build_strict_n1_preload()
  if mutant == "bad_positive_ggen_mac":
    next(r for r in fx["stall_rows"] if r["source_delivery_kind"] == "preload_mac")["group_generation"] = (
      "0x2a"
    )
  elif mutant == "bad_positive_ggen_lwrite":
    next(r for r in fx["stall_rows"] if r.get("l_word") == 3)["group_generation"] = "0x2a"
  elif mutant == "wrong_n1_op_seq":
    next(r for r in fx["edges_rows"] if r["compute"])["compute"][0]["op_seq"] = 999
  elif mutant == "wrong_n1_logical_chain":
    next(r for r in fx["edges_rows"] if r["compute"])["compute"][0]["logical_chain"] = 1
  elif mutant == "bad_n1_parent_tag":
    next(r for r in fx["stall_rows"] if r["source_delivery_kind"] == "preload_mac")["parent_tag"] = (
      "0xdeadbeef"
    )
  elif mutant == "wrong_n1_drain_txn":
    next(r for r in fx["stall_rows"] if r["source_delivery_kind"] == "am_drain")["drain_txn"] = "0x9999"
  elif mutant == "corrupt_l_payload_word":
    row = next(r for r in fx["stall_rows"] if r.get("l_word") == 2)
    row["drain_word"] = hex(int(row["drain_word"], 16) ^ 1)
  elif mutant == "delete_l_beat":
    fx["stall_rows"] = [r for r in fx["stall_rows"] if r.get("l_word") != 3]
  elif mutant == "delete_m_beat_both":
    fx["stall_rows"] = [r for r in fx["stall_rows"] if r["source_delivery_kind"] != "preload_mac"]
    for er in fx["edges_rows"]:
      er["compute"] = []
  elif mutant == "delete_d_beat":
    dropped = False
    kept = []
    for r in fx["stall_rows"]:
      if not dropped and r["source_delivery_kind"] == "am_drain":
        dropped = True
        continue
      kept.append(r)
    fx["stall_rows"] = kept
  elif mutant == "missing_vme_rt":
    fx["uce_rows"] = [r for r in fx["uce_rows"] if r.get("return_source") != "vme_rt"]
  elif mutant == "wrong_owner_task_key":
    next(r for r in fx["stall_rows"] if r["source_delivery_kind"] == "preload_mac")["owner"]["task_key"][
      "task_id"
    ] = "0x9"
  elif mutant == "wrong_bank":
    next(r for r in fx["stall_rows"] if r["source_delivery_kind"] == "am_drain")["bank"] = 1
  else:
    raise AssertionError(mutant)

  with pytest.raises(CaptureError, match=pattern):
    _run_strict_join(fx)


def test_strict_multi_positive() -> None:
  summ = _run_strict_join(_build_strict_multi())
  assert summ.l_beats_total == 8
  assert summ.m_beats_total == 2
  assert summ.d_beats_total == 16
  assert summ.e2_parents_total == 3
  assert summ.vme_rt_returns_total == 2
  assert summ.vme_drain_returns_total == 4


@pytest.mark.parametrize(
  ("mutant", "pattern"),
  [
    ("balanced_swap_chains", r"chain mismatch"),
    ("balanced_swap_tags", r"parent_tag mismatch"),
    ("bad_positive_ggen_multi", r"group_generation|wrong_generation"),
    ("delete_edges_l_non_common", r"L parity mismatch"),
    ("delete_stall_l_non_common", r"L parity mismatch"),
    ("delete_edges_d_non_common", r"D parity mismatch"),
    ("delete_both_d_non_common", r"column order mismatch|incomplete_am_drain_row"),
    ("delete_both_m_non_common", r"0 lanes|incomplete_or_excess_chain_macs"),
    ("wrong_d_move_key_both", r"transaction mismatch"),
    ("wrong_pe_subcoord", r"parity mismatch|pe_strip"),
    ("wrong_phase_generation", r"phase_generation"),
    ("wrong_instance", r"parity mismatch|instance"),
    ("wrong_active_mask", r"active_mask|parity mismatch"),
  ],
)
def test_strict_multi_negatives(mutant: str, pattern: str) -> None:
  fx = _build_strict_multi()
  mac_rows = [r for r in fx["stall_rows"] if r["source_delivery_kind"] in ("preload_mac", "vrf_mac")]
  assert len(mac_rows) == 2
  if mutant == "balanced_swap_chains":
    mac_rows[0]["chain"], mac_rows[1]["chain"] = mac_rows[1]["chain"], mac_rows[0]["chain"]
  elif mutant == "balanced_swap_tags":
    mac_rows[0]["parent_tag"], mac_rows[1]["parent_tag"] = (
      mac_rows[1]["parent_tag"],
      mac_rows[0]["parent_tag"],
    )
  elif mutant == "bad_positive_ggen_multi":
    mac_rows[0]["group_generation"] = "0x2a"
  elif mutant == "delete_edges_l_non_common":
    next(r for r in fx["edges_rows"] if r["L"])["L"] = []
  elif mutant == "delete_stall_l_non_common":
    first_l = next(r for r in fx["stall_rows"] if r["source_delivery_kind"] == "preload_l_write")
    fx["stall_rows"].remove(first_l)
  elif mutant == "delete_edges_d_non_common":
    next(r for r in fx["edges_rows"] if r["D"])["D"] = []
  elif mutant == "delete_both_d_non_common":
    first_d_edge = next(r["edge"] for r in fx["edges_rows"] if r["D"])
    for er in fx["edges_rows"]:
      if er["edge"] == first_d_edge:
        er["D"] = []
    fx["stall_rows"] = [
      r
      for r in fx["stall_rows"]
      if not (r["edge"] == first_d_edge and r["source_delivery_kind"] == "am_drain")
    ]
  elif mutant == "delete_both_m_non_common":
    m_edge = mac_rows[0]["edge"]
    fx["stall_rows"].remove(mac_rows[0])
    for er in fx["edges_rows"]:
      if er["edge"] == m_edge and er["instance"] == 0:
        er["compute"] = []
  elif mutant == "wrong_d_move_key_both":
    er_d = next(r for r in fx["edges_rows"] if r["D"])
    er_d["D"][0]["move_key"] = 0x7777
    next(
      r for r in fx["stall_rows"] if r["edge"] == er_d["edge"] and r["source_delivery_kind"] == "am_drain"
    )["drain_txn"] = "0x7777"
  elif mutant == "wrong_pe_subcoord":
    mac_rows[0]["pe_strip"] = 1
  elif mutant == "wrong_phase_generation":
    next(r for r in fx["edges_rows"] if r["edge"] == 35 and r["instance"] == 0)["phase_generation"] = 9
  elif mutant == "wrong_instance":
    mac_rows[0]["instance"] = 1
  elif mutant == "wrong_active_mask":
    mac_rows[0]["active_mask"] = "0x0000ffff"
  else:
    raise AssertionError(mutant)

  with pytest.raises(CaptureError, match=pattern):
    _run_strict_join(fx)


# ---------------------------------------------------------------------------
# Real-copy production-entrypoint mutant tests (read-only over attempt-v4-25-r3)
# ---------------------------------------------------------------------------


def _renumber_probe_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
  """Keep probe JSONL framing valid after deletions so semantic join checks fire directly."""
  seq = 0
  for row in rows:
    if "seq" in row:
      row["seq"] = seq
      seq += 1
    elif "records" in row and "complete" in row:
      row["records"] = seq
  return rows


def _clone_capture_with_mutations(
  src_dir: Path,
  dst_dir: Path,
  mutators: Mapping[str, Callable[[list[dict[str, Any]]], list[dict[str, Any]]]],
) -> Path:
  """Symlink untouched files and copy+mutate only targeted JSONL files inside dst_dir."""
  dst_dir.mkdir(parents=True, exist_ok=True)
  mut_parts = {Path(rel).parts for rel in mutators}
  parent_dirs: set[tuple[str, ...]] = set()
  for parts in mut_parts:
    for i in range(1, len(parts)):
      parent_dirs.add(parts[:i])

  def _copy_tree(cur_src: Path, cur_dst: Path, rel_parts: tuple[str, ...]) -> None:
    cur_dst.mkdir(parents=True, exist_ok=True)
    for child in cur_src.iterdir():
      c_parts = (*rel_parts, child.name)
      target = cur_dst / child.name
      if c_parts in mut_parts:
        rel_key = "/".join(c_parts)
        rows = [json.loads(line) for line in child.read_text(encoding="utf-8").splitlines() if line.strip()]
        new_rows = mutators[rel_key](rows)
        if "probe" in c_parts:
          new_rows = _renumber_probe_rows(new_rows)
        target.write_text(
          "".join(json.dumps(r, separators=(",", ":")) + "\n" for r in new_rows), encoding="utf-8"
        )
      elif c_parts in parent_dirs:
        _copy_tree(child, target, c_parts)
      else:
        os.symlink(child.resolve(), target)

  _copy_tree(src_dir, dst_dir, ())
  return dst_dir


def _non_common_edge(stall_rows: list[dict[str, Any]], *, kind: str) -> int:
  kinds_by_ei: dict[tuple[int, int], set[str]] = {}
  for r in stall_rows:
    sdk = str(r.get("source_delivery_kind", ""))
    if sdk in ("preload_l_write", "preload_mac", "vrf_mac", "am_drain"):
      kinds_by_ei.setdefault((int(r["edge"]), int(r["instance"])), set()).add(sdk)
  for r in stall_rows:
    if r.get("source_delivery_kind") == kind:
      kset = kinds_by_ei[(int(r["edge"]), int(r["instance"]))]
      if len(kset) == 1:
        return int(r["edge"])
  raise AssertionError(f"no non-common edge found for {kind}")


@pytest.mark.skipif(not _R3_ROOT.exists(), reason="r3 evidence tree not present")
def test_real_copy_triple_n1_production_mutants(tmp_path: Path) -> None:
  base = _R3_ROOT / "architecture/triple_lmd_n1"
  meta = json.loads((base / "case_index.json").read_text(encoding="utf-8"))
  scfg = meta["subcases"]["full_pool"]
  src_dir = base / "full_pool"
  pols = _load_policies_from_release(_resolve_release_spec(_R3_ROOT, scfg["release_relpath"]))
  sbo = _slot_by_owner_from_window(src_dir, {int(k): str(v) for k, v in scfg["slots_by_ctx"].items()})

  def _run(d: Path) -> dict[str, Any]:
    return cu_pipeline_check.v4_diagnose_full_pool_pipeline(
      d, instances=1, policies_by_slot=pols, slot_by_owner=sbo, pool_layout="1"
    )

  pristine = _run(src_dir)
  assert pristine["integrity_verdict"] == "PASS" and pristine["capability_verdict"] == "PASS"

  stall_src = [
    json.loads(ln)
    for ln in (src_dir / "passive/probe/stall_and_am.jsonl").read_text(encoding="utf-8").splitlines()
    if ln.strip()
  ]
  mac_target = next(r for r in stall_src if r.get("source_delivery_kind") == "preload_mac")
  mac_edge = int(mac_target["edge"])
  nc_l_edge = _non_common_edge(stall_src, kind="preload_l_write")
  nc_d_edge = _non_common_edge(stall_src, kind="am_drain")
  nc_m_edge = _non_common_edge(stall_src, kind="preload_mac")

  def _mut_ggen(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    for r in rows:
      if r.get("edge") == mac_edge and r.get("source_delivery_kind") == "preload_mac":
        r["group_generation"] = "0x2a"
        break
    return rows

  def _mut_tag(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    for r in rows:
      if r.get("edge") == mac_edge and r.get("source_delivery_kind") == "preload_mac":
        r["parent_tag"] = "0xdeadbeef"
        break
    return rows

  def _mut_op_seq(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    for r in rows:
      if r.get("edge") == mac_edge and r.get("compute"):
        r["compute"][0]["op_seq"] = 0
        break
    return rows

  def _mut_chain(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    for r in rows:
      if r.get("edge") == mac_edge and r.get("compute"):
        r["compute"][0]["logical_chain"] = 0 if int(r["compute"][0]["logical_chain"]) != 0 else 1
        break
    return rows

  def _mut_dtxn(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    for r in rows:
      if r.get("edge") == nc_d_edge and r.get("source_delivery_kind") == "am_drain":
        r["drain_txn"] = "0x999999"
        break
    return rows

  def _del_nc_l(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
      r
      for r in rows
      if not (r.get("edge") == nc_l_edge and r.get("source_delivery_kind") == "preload_l_write")
    ]

  def _del_nc_d(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
      r for r in rows if not (r.get("edge") == nc_d_edge and r.get("source_delivery_kind") == "am_drain")
    ]

  def _del_nc_m_s(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
      r for r in rows if not (r.get("edge") == nc_m_edge and r.get("source_delivery_kind") == "preload_mac")
    ]

  def _del_nc_m_e(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    for r in rows:
      if r.get("edge") == nc_m_edge:
        r["compute"] = []
    return rows

  cases: list[tuple[str, dict[str, Callable[[list[dict[str, Any]]], list[dict[str, Any]]]], str]] = [
    ("bad_ggen", {"passive/probe/stall_and_am.jsonl": _mut_ggen}, r"group_generation"),
    ("bad_tag", {"passive/probe/stall_and_am.jsonl": _mut_tag}, r"parent_tag"),
    ("wrong_op_seq", {"passive/edges.jsonl": _mut_op_seq}, r"op_seq"),
    ("wrong_chain", {"passive/edges.jsonl": _mut_chain}, r"logical_chain"),
    ("wrong_drain_txn", {"passive/probe/stall_and_am.jsonl": _mut_dtxn}, r"transaction mismatch"),
    (
      "del_nc_l",
      {"passive/probe/stall_and_am.jsonl": _del_nc_l},
      r"L data mismatch|l_word|incomplete preload_l_write",
    ),
    ("del_nc_d", {"passive/probe/stall_and_am.jsonl": _del_nc_d}, r"incomplete_am_drain_row"),
    (
      "del_nc_m_both",
      {"passive/probe/stall_and_am.jsonl": _del_nc_m_s, "passive/edges.jsonl": _del_nc_m_e},
      r"incomplete_or_excess_chain_macs|0 lanes",
    ),
  ]
  for name, muts, pat in cases:
    clone = _clone_capture_with_mutations(src_dir, tmp_path / name, muts)
    with pytest.raises(CaptureError, match=pat):
      _run(clone)


@pytest.mark.skipif(not _R3_ROOT.exists(), reason="r3 evidence tree not present")
def test_real_copy_triple_n4_and_four_mac_production_mutants(tmp_path: Path) -> None:
  # 1. triple_lmd_n4_2plus2
  t4_base = _R3_ROOT / "architecture/triple_lmd_n4_2plus2"
  t4_meta = json.loads((t4_base / "case_index.json").read_text(encoding="utf-8"))
  t4_scfg = t4_meta["subcases"]["full_pool"]
  t4_dir = t4_base / "full_pool"
  t4_pols = _load_policies_from_release(_resolve_release_spec(_R3_ROOT, t4_scfg["release_relpath"]))
  t4_sbo = _slot_by_owner_from_window(t4_dir, {int(k): str(v) for k, v in t4_scfg["slots_by_ctx"].items()})

  def _run_t4(d: Path) -> dict[str, Any]:
    return cu_pipeline_check.v4_diagnose_full_pool_pipeline(
      d, instances=4, policies_by_slot=t4_pols, slot_by_owner=t4_sbo, pool_layout="2+2"
    )

  assert _run_t4(t4_dir)["capability_verdict"] == "PASS"

  t4_stall = [
    json.loads(ln)
    for ln in (t4_dir / "passive/probe/stall_and_am.jsonl").read_text(encoding="utf-8").splitlines()
    if ln.strip()
  ]
  t4_mac_e = int(next(r for r in t4_stall if r.get("source_delivery_kind") == "preload_mac")["edge"])
  t4_nc_l = _non_common_edge(t4_stall, kind="preload_l_write")
  t4_nc_d = _non_common_edge(t4_stall, kind="am_drain")

  def _t4_bad_ggen(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    for r in rows:
      if r.get("edge") == t4_mac_e and r.get("source_delivery_kind") == "preload_mac":
        r["group_generation"] = "0x2a"
        break
    return rows

  def _t4_del_l(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    for r in rows:
      if r.get("edge") == t4_nc_l and r.get("L"):
        r["L"] = []
        break
    return rows

  def _t4_del_d(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    for r in rows:
      if r.get("edge") == t4_nc_d and r.get("D"):
        r["D"] = []
        break
    return rows

  for name, muts, pat in [
    ("t4_ggen", {"passive/probe/stall_and_am.jsonl": _t4_bad_ggen}, r"group_generation"),
    ("t4_del_nc_l", {"passive/edges.jsonl": _t4_del_l}, r"L parity mismatch"),
    ("t4_del_nc_d", {"passive/edges.jsonl": _t4_del_d}, r"D parity mismatch"),
  ]:
    clone = _clone_capture_with_mutations(t4_dir, tmp_path / name, muts)
    with pytest.raises(CaptureError, match=pat):
      _run_t4(clone)

  # 2. four_mac_n4_2plus2/default_2plus2
  fm_base = _R3_ROOT / "architecture/four_mac_n4_2plus2"
  fm_meta = json.loads((fm_base / "case_index.json").read_text(encoding="utf-8"))
  fm_pols = _load_policies_from_release(_R3_ROOT / fm_meta["release_relpath"])
  fm_dir = fm_base / "default_2plus2"
  fm_sbo = _slot_by_owner_from_window(fm_dir, {0: "A", 1: "B"})

  def _run_fm(d: Path) -> dict[str, Any]:
    return cu_multi_check.v4_diagnose_concurrent_mac_capture(
      d,
      instances=4,
      policies_by_slot=fm_pols,
      slot_by_owner=fm_sbo,
      topology="2+2",
      injected=False,
      task_limit=2,
    )

  assert _run_fm(fm_dir)["capability_verdict"] == "PASS"

  fm_stall = [
    json.loads(ln)
    for ln in (fm_dir / "passive/probe/stall_and_am.jsonl").read_text(encoding="utf-8").splitlines()
    if ln.strip()
  ]
  fm_m0 = next(
    r for r in fm_stall if r.get("source_delivery_kind") == "preload_mac" and int(r["chain"]) == 0
  )
  fm_m1 = next(
    r
    for r in fm_stall
    if r.get("source_delivery_kind") == "preload_mac"
    and r["owner"]["ctx_slot"] == fm_m0["owner"]["ctx_slot"]
    and int(r["chain"]) == 1
    and int(r["effective_work"]) == int(fm_m0["effective_work"])
  )
  e0, i0, e1, i1 = int(fm_m0["edge"]), int(fm_m0["instance"]), int(fm_m1["edge"]), int(fm_m1["instance"])

  def _fm_swap_tags(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    r0 = next(
      r
      for r in rows
      if r.get("edge") == e0 and r.get("instance") == i0 and r.get("source_delivery_kind") == "preload_mac"
    )
    r1 = next(
      r
      for r in rows
      if r.get("edge") == e1 and r.get("instance") == i1 and r.get("source_delivery_kind") == "preload_mac"
    )
    r0["parent_tag"], r1["parent_tag"] = r1["parent_tag"], r0["parent_tag"]
    return rows

  def _fm_bad_ggen(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    for r in rows:
      if r.get("edge") == e0 and r.get("instance") == i0 and r.get("source_delivery_kind") == "preload_mac":
        r["group_generation"] = "0x2a"
        break
    return rows

  for name, muts, pat in [
    ("fm_swap_tags", {"passive/probe/stall_and_am.jsonl": _fm_swap_tags}, r"parent_tag mismatch"),
    ("fm_bad_ggen", {"passive/probe/stall_and_am.jsonl": _fm_bad_ggen}, r"group_generation"),
  ]:
    clone = _clone_capture_with_mutations(fm_dir, tmp_path / name, muts)
    with pytest.raises(CaptureError, match=pat):
      _run_fm(clone)


@pytest.mark.skipif(not _R3_ROOT.exists(), reason="r3 evidence tree not present")
def test_real_copy_general_vrf_preload_and_n1_production_mutants(tmp_path: Path) -> None:
  cfg_n4 = _R3_ROOT / "configs/cu_c2_n4.yaml"
  lib_n4 = _R3_ROOT / "build/libcn_cosim.so"

  # 1. Ex2 VRF dual: balanced swap_chains & swap_tags (exact review counterexamples) + wrong drain_txn
  ex2 = "cu_n4_matmul"
  spec2 = EXAMPLE_SPECS[ex2]
  logical2 = {
    c: {
      t: (_R3_ROOT / "inputs" / ex2 / "logical" / f"ctx{c}_{t}.bin").read_bytes() for t in spec2.input_names
    }
    for c in (0, 1)
  }
  ora2 = evaluate_example_oracle(ex2, logical2)
  scen2_p = _R3_ROOT / "plans" / ex2 / "dual.yaml"
  launch2 = _prepare_launch_from_root(
    yaml.load(scen2_p.read_bytes(), Loader=_StrictHwYamlLoader), scen2_p, _R3_ROOT, cfg_n4, lib_n4
  )
  exp_m2, exp_s2, exp_b2 = _expected_general_params(ex2, "dual")
  exp_sl2 = {(c, 0): _DEFAULT_SLOTS_BY_MODE["dual"][c] for c in (0, 1)}
  ex2_dir = _R3_ROOT / "runs" / ex2 / "dual"

  def _run_ex2(d: Path, *, verify_published: bool = False) -> dict[str, Any]:
    return check_v4_general_pair(
      launch2,
      d,
      oracle=_const_oracle({c: ora2.expected_by_ctx[c] for c in (0, 1)}),
      expected_chain_macs_by_owner=exp_m2,
      expected_seed_count_by_owner=exp_s2,
      expected_reused_banks_by_owner=exp_b2,
      expected_slots_by_owner=exp_sl2,
      forbid_intermediate_l2_writes=True,
      verify_published=verify_published,
    )

  assert (
    _run_ex2(ex2_dir, verify_published=True)["general_check"]["mac_accounting"]["physical_join"]["m_beats"]
    == 1024
  )

  ex2_stall = [
    json.loads(ln)
    for ln in (ex2_dir / "passive/probe/stall_and_am.jsonl").read_text(encoding="utf-8").splitlines()
    if ln.strip()
  ]
  v0 = next(
    r
    for r in ex2_stall
    if r.get("source_delivery_kind") == "vrf_mac" and r["owner"]["ctx_slot"] == 0 and int(r["chain"]) == 0
  )
  v1 = next(
    r
    for r in ex2_stall
    if r.get("source_delivery_kind") == "vrf_mac"
    and r["owner"]["ctx_slot"] == 0
    and int(r["chain"]) == 1
    and int(r["effective_work"]) == int(v0["effective_work"])
  )
  ve0, vi0, ve1, vi1 = int(v0["edge"]), int(v0["instance"]), int(v1["edge"]), int(v1["instance"])

  def _vrf_swap_chains(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    r0 = next(
      r
      for r in rows
      if r.get("edge") == ve0 and r.get("instance") == vi0 and r.get("source_delivery_kind") == "vrf_mac"
    )
    r1 = next(
      r
      for r in rows
      if r.get("edge") == ve1 and r.get("instance") == vi1 and r.get("source_delivery_kind") == "vrf_mac"
    )
    r0["chain"], r1["chain"] = r1["chain"], r0["chain"]
    return rows

  def _vrf_swap_tags(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    r0 = next(
      r
      for r in rows
      if r.get("edge") == ve0 and r.get("instance") == vi0 and r.get("source_delivery_kind") == "vrf_mac"
    )
    r1 = next(
      r
      for r in rows
      if r.get("edge") == ve1 and r.get("instance") == vi1 and r.get("source_delivery_kind") == "vrf_mac"
    )
    r0["parent_tag"], r1["parent_tag"] = r1["parent_tag"], r0["parent_tag"]
    return rows

  def _vrf_bad_dtxn(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    for r in rows:
      if r.get("source_delivery_kind") == "am_drain":
        r["drain_txn"] = "0x999999"
        break
    return rows

  for name, muts, pat in [
    ("ex2_swap_chains", {"passive/probe/stall_and_am.jsonl": _vrf_swap_chains}, r"chain mismatch"),
    ("ex2_swap_tags", {"passive/probe/stall_and_am.jsonl": _vrf_swap_tags}, r"parent_tag mismatch"),
    ("ex2_bad_dtxn", {"passive/probe/stall_and_am.jsonl": _vrf_bad_dtxn}, r"transaction mismatch"),
  ]:
    clone = _clone_capture_with_mutations(ex2_dir, tmp_path / name, muts)
    with pytest.raises(CaptureError, match=pat):
      _run_ex2(clone)

  # 2. General N=1 (at03 non_builtin_affine_inplace_n1): wrong op_seq & wrong drain_txn
  at03_base = _R3_ROOT / "architecture/at03_v4_custom_fusion_and_general_programs"
  at03_meta = json.loads((at03_base / "case_index.json").read_text(encoding="utf-8"))
  scfg = at03_meta["subcases"]["non_builtin_affine_inplace_n1"]
  n1_dir = at03_base / "non_builtin_affine_inplace_n1"
  n1_scen = at03_base / str(scfg["scenario_relpath"])
  n1_launch = _prepare_launch_from_root(
    yaml.load(n1_scen.read_bytes(), Loader=_StrictHwYamlLoader),
    n1_scen,
    _R3_ROOT,
    _R3_ROOT / "configs/cu_c2_n1.yaml",
    _R3_ROOT / "builds_sync/v4_n1/libcn_cosim.so",
  )
  n1_ora = _eval_arch_oracle_spec(scfg["oracle_spec"], n1_launch.inputs, at03_base)
  n1_exp = (
    {
      (int(k.split(":")[0]), int(k.split(":")[1])): {int(ck): int(cv) for ck, cv in v.items()}
      for k, v in scfg["expected_chain_macs"].items()
    }
    if scfg.get("expected_chain_macs") is not None
    else None
  )

  def _run_n1(d: Path, *, verify_published: bool = False) -> dict[str, Any]:
    return check_v4_general_pair(
      n1_launch,
      d,
      oracle=_const_oracle(n1_ora),
      expected_chain_macs_by_owner=n1_exp,
      forbid_intermediate_l2_writes=True,
      verify_published=verify_published,
    )

  assert (
    _run_n1(n1_dir, verify_published=True)["general_check"]["mac_accounting"]["physical_join"]["m_beats"]
    == 32
  )

  def _n1_bad_op_seq(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    for r in rows:
      if r.get("compute"):
        r["compute"][0]["op_seq"] = 0
        break
    return rows

  def _n1_bad_dtxn(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    for r in rows:
      if r.get("source_delivery_kind") == "am_drain":
        r["drain_txn"] = "0x888888"
        break
    return rows

  for name, muts, pat in [
    ("at03_n1_op_seq", {"passive/edges.jsonl": _n1_bad_op_seq}, r"op_seq"),
    ("at03_n1_dtxn", {"passive/probe/stall_and_am.jsonl": _n1_bad_dtxn}, r"transaction mismatch"),
  ]:
    clone = _clone_capture_with_mutations(n1_dir, tmp_path / name, muts)
    with pytest.raises(CaptureError, match=pat):
      _run_n1(clone)

  # 3. Ex3 PRELOAD (cu_n4_matmul_kloop/ctx0): wrong non-zero ggen, deleted non-common L, wrong L move_txn
  ex3 = "cu_n4_matmul_kloop"
  spec3 = EXAMPLE_SPECS[ex3]
  logical3 = {
    c: {
      t: (_R3_ROOT / "inputs" / ex3 / "logical" / f"ctx{c}_{t}.bin").read_bytes() for t in spec3.input_names
    }
    for c in (0, 1)
  }
  ora3 = evaluate_example_oracle(ex3, logical3)
  scen3_p = _R3_ROOT / "plans" / ex3 / "ctx0.yaml"
  launch3 = _prepare_launch_from_root(
    yaml.load(scen3_p.read_bytes(), Loader=_StrictHwYamlLoader), scen3_p, _R3_ROOT, cfg_n4, lib_n4
  )
  exp_m3, exp_s3, exp_b3 = _expected_general_params(ex3, "ctx0")
  ex3_dir = _R3_ROOT / "runs" / ex3 / "ctx0"

  def _run_ex3(d: Path, *, verify_published: bool = False) -> dict[str, Any]:
    return check_v4_general_pair(
      launch3,
      d,
      oracle=_const_oracle({0: ora3.expected_by_ctx[0]}),
      expected_chain_macs_by_owner=exp_m3,
      expected_seed_count_by_owner=exp_s3,
      expected_reused_banks_by_owner=exp_b3,
      expected_slots_by_owner={(0, 0): _DEFAULT_SLOTS_BY_MODE["ctx0"][0]},
      forbid_intermediate_l2_writes=True,
      verify_published=verify_published,
    )

  assert (
    _run_ex3(ex3_dir, verify_published=True)["general_check"]["mac_accounting"]["physical_join"]["l_beats"]
    == 8192
  )

  def _ex3_bad_ggen(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    for r in rows:
      if r.get("source_delivery_kind") == "preload_mac":
        r["group_generation"] = "0x2a"
        break
    return rows

  def _ex3_del_l(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    for r in rows:
      if r.get("L"):
        r["L"] = []
        break
    return rows

  def _ex3_swap_l_mtxn(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    l_rows = [r for r in rows if r.get("source_delivery_kind") == "preload_l_write"]
    first = l_rows[0]
    other = next(r for r in l_rows if r.get("move_txn") != first.get("move_txn"))
    first["move_txn"] = other["move_txn"]
    return rows

  for name, muts, pat in [
    ("ex3_bad_ggen", {"passive/probe/stall_and_am.jsonl": _ex3_bad_ggen}, r"group_generation"),
    ("ex3_del_l", {"passive/edges.jsonl": _ex3_del_l}, r"L parity mismatch"),
    ("ex3_swap_l_mtxn", {"passive/probe/stall_and_am.jsonl": _ex3_swap_l_mtxn}, r"metadata.*!= fill"),
  ]:
    clone = _clone_capture_with_mutations(ex3_dir, tmp_path / name, muts)
    with pytest.raises(CaptureError, match=pat):
      _run_ex3(clone)
