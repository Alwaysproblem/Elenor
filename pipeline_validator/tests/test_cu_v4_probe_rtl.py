"""Card V4-08 acceptance: §6 strictly read-only observation side-streams (cn_cu_v4_probe/v1),
preserved native cn_cu_edges/v1 + original RVV streams, 32-bit saturating bounds, C++17 framing
unit tests, O(1) strict checker positive/negative controls, live N=1..4 normal-vs-passive
byte-for-byte non-interference, single-stream overflow isolation, live AT-06 same-owner RVV/matrix
overlap + serial negative control, API refusals, and strict symbol absence on R5/CS1."""

from __future__ import annotations

import ctypes
import hashlib
import importlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError
from hardware.coral_nexus.verification.checkers.cu_v4_probe_check import (
  V4_PROBE_STREAMS,
  check_at06_rvv_matrix_overlap,
  check_normal_vs_passive_non_interference,
  iter_v4_probe_stream,
  load_v4_probe_contract,
  verify_v4_probe_bundle,
)
from hardware.coral_nexus.verification.formal.cu.check_v4_probe_coi import analyze_ast_coi
from hardware.coral_nexus.verification.unit.cu import run_n1_execution as n1_run
from pipeline_validator.cosim import abi as cn_abi, cu_capture
from pipeline_validator.cosim.cu_execution import compile_cu
from pipeline_validator.cosim.rtl_backend import RtlTileBackend
from pipeline_validator.cosim.run import _fault_records, _residual_pending, drive_group
from pipeline_validator.memory.byte_store import ByteStore
from pipeline_validator.package.binding_ir import H
from pipeline_validator.tests.test_cu_v4_exec_rtl import (
  _build_v4_kernel_release,
  _cfg,
  _v4_matmul_vrf_binding,
)
from pipeline_validator.tile_group import TileGroup

V4_BUILD_ROOT_ENV = os.environ.get("CN_CU_V4_BUILD_ROOT")
V4_BUILD_ROOT = Path(V4_BUILD_ROOT_ENV) if V4_BUILD_ROOT_ENV else None
R5_N1_LIB_ENV = os.environ.get("CN_CU_R5_N1_LIBRARY")
R5_N1_LIB = Path(R5_N1_LIB_ENV) if R5_N1_LIB_ENV else None
CS1_C2_LIB_ENV = os.environ.get("CN_CU_CS1_C2_LIBRARY")
CS1_C2_LIB = Path(CS1_C2_LIB_ENV) if CS1_C2_LIB_ENV else None

requires_v4_builds = pytest.mark.skipif(
  V4_BUILD_ROOT is None or not (V4_BUILD_ROOT / "v4_n1/libcn_cosim.so").is_file(),
  reason="CN_CU_V4_BUILD_ROOT not set (build v4_n1..4 via CN_BUILD_CU_V4=1 cn build)",
)
requires_r5_and_cs1 = pytest.mark.skipif(
  R5_N1_LIB is None or not R5_N1_LIB.is_file() or CS1_C2_LIB is None or not CS1_C2_LIB.is_file(),
  reason="CN_CU_R5_N1_LIBRARY / CN_CU_CS1_C2_LIBRARY not set",
)


def _v4_lib_and_receipt(n: int) -> tuple[Path, str]:
  assert V4_BUILD_ROOT is not None
  bdir = V4_BUILD_ROOT / f"v4_n{n}"
  lib = bdir / "libcn_cosim.so"
  meta = bdir / "build_meta.json"
  assert lib.is_file(), f"missing V4 library {lib}"
  assert meta.is_file(), f"missing V4 build receipt {meta}"
  return lib, hashlib.sha256(meta.read_bytes()).hexdigest()


def _sample_owner(ctx: int = 0, gen: int = 1) -> dict[str, Any]:
  return {
    "tile_id": 0,
    "ctx_slot": ctx,
    "ctx_generation": hex(gen),
    "task_key": {
      "launch_generation": "0x1",
      "root_launch_generation": "0x1",
      "dispatch_ordinal": "0x0",
      "task_id": "0x10",
      "context_handle": "0x100",
    },
  }


def _sample_row(stream: str, seq: int, edge: int | None, run: str, **overrides: Any) -> dict[str, Any]:
  base: dict[str, Any] = {"seq": seq, "edge": edge, "run": run, "owner": _sample_owner()}
  if stream == "w4_payload":
    base.update(
      {
        "frame_generation": "0x1",
        "path_kind": "scalar_req",
        "req_id": "0x1",
        "bank": None,
        "addr": 64,
        "byte_mask": "0xf",
        "byte_enable": "0xf",
        "payload_hex": "deadbeef",
        "resp_status": 0,
        "visible": 0,
        "last_reader_close": 0,
      }
    )
  elif stream == "w1_budget":
    base.update(
      {
        "link_beat": 0 if edge is not None else None,
        "event_kind": "tile_g2t_ctrl" if edge is not None else "group_plan",
        "program_epoch": "0x10000000001",
        "ticket_key": "0xabc",
        "reserved_pairs": 1,
        "free_pairs": 3,
        "reserved_terminals": 6,
        "free_terminals": 10,
        "phase_grant_mask": "0x1",
        "last_use_locked": 0,
      }
    )
    if edge is None:
      base["host_cycle"] = 0
  elif stream == "stall_and_am":
    base.update(
      {
        "instance": 0,
        "chain": 0,
        "bank": 0,
        "operand_group": 0,
        "group_generation": "0x1",
        "k_cursor": 0,
        "active_mask": "0xffff",
        "effective_work": 8,
        "source_delivery_kind": "vrf_mac",
        "drain_row": None,
        "drain_word": "0x0",
        "stall_bits": [],
        "stall_mask": "0x0",
        "pe_block": 0,
        "diag_zero_or_cancel": 0,
      }
    )
  elif stream == "uce_issue":
    base.update(
      {
        "lane": 0,
        "stage": "issue",
        "op_seq": seq,
        "pc": "0x80",
        "insn_word": "0x00000013",
        "parent_tag": None,
        "valid_ready": "11",
      }
    )
  elif stream == "mfe_w6":
    base.update(
      {
        "selector": 0,
        "txn_id": "0x1",
        "event_kind": "submit",
        "direction": "inbound",
        "frame_offset": 0,
        "l2_offset": 0,
        "byte_length": 64,
        "remote_ack": 0,
        "terminal_id": "0x1",
        "w6_state": 0,
        "wait_event": None,
      }
    )
  base.update(overrides)
  return base


def _write_synthetic_stream(
  path: Path,
  *,
  stream: str,
  run: str,
  bounds: dict[str, int],
  rows: list[dict[str, Any]],
  last_edge: int,
  instances: int = 4,
  trailer: dict[str, Any] | None = None,
  extra_bytes: bytes = b"",
  schema_override: str | None = None,
) -> None:
  contract = load_v4_probe_contract()
  hdr = {
    "schema": schema_override or contract["streams"][stream]["schema"],
    "family": contract["side_stream_family"],
    "stream": stream,
    "run_identity_digest": run,
    "capture_request_digest": cu_capture.v4_stream_request_digest(run, stream, bounds),
    "tile": 0,
    "contexts": 2,
    "instances": instances,
  }
  lines = [json.dumps(hdr, separators=(",", ":"))]
  for row in rows:
    lines.append(json.dumps(row, separators=(",", ":")))
  tr = (
    trailer
    if trailer is not None
    else {
      "complete": True,
      "records": len(rows),
      "first_edge": 1 if last_edge > 0 else 0,
      "last_edge": last_edge,
      "overflow": False,
    }
  )
  lines.append(json.dumps(tr, separators=(",", ":")))
  path.write_bytes(("\n".join(lines) + "\n").encode("utf-8") + extra_bytes)


# ---------------------------------------------------------------------------
# 1. Host unit tests: YAML contract parity, 5-stream controls, AT-06, C++17 framing
# ---------------------------------------------------------------------------


def test_v4_probe_yaml_contract_parity() -> None:
  c = load_v4_probe_contract()
  assert c["native_base_header"] == "cn_cu_edges/v1"
  assert c["side_stream_family"] == "cn_cu_v4_probe/v1"
  assert c["edge_counter_bits"] == 32
  assert c["at_max_accepted"] == (1 << 32) - 1
  assert c["overflow_verdict"] == "INCOMPLETE"
  assert tuple(c["streams"].keys()) == cu_capture.V4_PROBE_STREAMS
  assert len(c["preserved_original_rvv_streams"]) == 3
  assert c["streams"]["stall_and_am"]["stall_bit_names"] == [
    "no_parent",
    "missing_row",
    "am_seed",
    "issue",
    "rs_rob",
    "return",
    "vrf_lsu",
    "bank",
    "mfe",
    "credit",
  ]
  assert c["streams"]["uce_issue"]["stages"] == ["issue", "stall", "e2_accept", "return", "retire"]


@pytest.mark.parametrize("stream", V4_PROBE_STREAMS)
def test_v4_probe_per_stream_positive_and_negative_controls(tmp_path: Path, stream: str) -> None:
  run = "a" * 64
  bounds = {"max_edges": 1000, "max_edge_records": 100, "max_row_bytes": 4096, "max_total_bytes": 65536}
  p = tmp_path / f"{stream}.jsonl"

  # 1. Valid multi-row stream.
  rows = [_sample_row(stream, 0, 1, run), _sample_row(stream, 1, 2, run)]
  _write_synthetic_stream(p, stream=stream, run=run, bounds=bounds, rows=rows, last_edge=10)
  out = list(
    iter_v4_probe_stream(p, stream=stream, request_bounds=bounds, run=run, instances=4, last_edge=10)
  )
  assert len(out) == 2

  # 2. Legal-zero stream (0 records, complete=True).
  _write_synthetic_stream(p, stream=stream, run=run, bounds=bounds, rows=[], last_edge=10)
  assert (
    list(iter_v4_probe_stream(p, stream=stream, request_bounds=bounds, run=run, instances=4, last_edge=10))
    == []
  )

  # 3. Middle-row seq gap rejected as INCOMPLETE.
  bad_gap = [_sample_row(stream, 0, 1, run), _sample_row(stream, 2, 2, run)]
  _write_synthetic_stream(p, stream=stream, run=run, bounds=bounds, rows=bad_gap, last_edge=10)
  with pytest.raises(CaptureError) as exc:
    list(iter_v4_probe_stream(p, stream=stream, request_bounds=bounds, run=run, instances=4, last_edge=10))
  assert exc.value.verdict == "INCOMPLETE"

  # 4. Tail-row drop (trailer claims 3 records, only 2 written) rejected as INCOMPLETE.
  _write_synthetic_stream(
    p,
    stream=stream,
    run=run,
    bounds=bounds,
    rows=rows,
    last_edge=10,
    trailer={"complete": True, "records": 3, "first_edge": 1, "last_edge": 10, "overflow": False},
  )
  with pytest.raises(CaptureError) as exc:
    list(iter_v4_probe_stream(p, stream=stream, request_bounds=bounds, run=run, instances=4, last_edge=10))
  assert exc.value.verdict == "INCOMPLETE"

  # 5. Missing trailer / truncated line rejected as INCOMPLETE.
  p.write_bytes(p.read_bytes().rsplit(b"\n", 2)[0] + b"\n")
  with pytest.raises(CaptureError) as exc:
    list(iter_v4_probe_stream(p, stream=stream, request_bounds=bounds, run=run, instances=4, last_edge=10))
  assert exc.value.verdict == "INCOMPLETE"

  # 6. Overflow trailer rejected as INCOMPLETE.
  _write_synthetic_stream(
    p,
    stream=stream,
    run=run,
    bounds=bounds,
    rows=rows,
    last_edge=10,
    trailer={
      "complete": False,
      "records": 2,
      "first_edge": 1,
      "last_edge": 10,
      "overflow": True,
      "incomplete": True,
    },
  )
  with pytest.raises(CaptureError) as exc:
    list(iter_v4_probe_stream(p, stream=stream, request_bounds=bounds, run=run, instances=4, last_edge=10))
  assert exc.value.verdict == "INCOMPLETE"

  # 7. Non-hex 64-bit owner.ctx_generation rejected as INCOMPLETE.
  bad_hex = [_sample_row(stream, 0, 1, run, owner={**_sample_owner(), "ctx_generation": 123})]
  _write_synthetic_stream(p, stream=stream, run=run, bounds=bounds, rows=bad_hex, last_edge=10)
  with pytest.raises(CaptureError) as exc:
    list(iter_v4_probe_stream(p, stream=stream, request_bounds=bounds, run=run, instances=4, last_edge=10))
  assert exc.value.verdict == "INCOMPLETE"

  # 8. Cross-run stitching rejected as FAIL.
  bad_run = [_sample_row(stream, 0, 1, "b" * 64)]
  _write_synthetic_stream(p, stream=stream, run=run, bounds=bounds, rows=bad_run, last_edge=10)
  with pytest.raises(CaptureError) as exc:
    list(iter_v4_probe_stream(p, stream=stream, request_bounds=bounds, run=run, instances=4, last_edge=10))
  assert exc.value.verdict == "FAIL"


def test_v4_probe_mfe_remote_write_ack_and_w1_owner_controls(tmp_path: Path) -> None:
  run = "e" * 64
  bounds = {"max_edges": 100, "max_edge_records": 10, "max_row_bytes": 4096, "max_total_bytes": 65536}
  p = tmp_path / "mfe_w6.jsonl"
  # Positive: outbound remote_write_ack with remote_ack=1 and inbound seg_resp with remote_ack=0.
  good_rows = [
    _sample_row("mfe_w6", 0, 1, run, event_kind="seg_resp", direction="inbound", remote_ack=0),
    _sample_row("mfe_w6", 1, 2, run, event_kind="remote_write_ack", direction="outbound", remote_ack=1),
  ]
  _write_synthetic_stream(p, stream="mfe_w6", run=run, bounds=bounds, rows=good_rows, last_edge=10)
  assert (
    len(
      list(
        iter_v4_probe_stream(p, stream="mfe_w6", request_bounds=bounds, run=run, instances=4, last_edge=10)
      )
    )
    == 2
  )

  # Negatives: inbound remote_write_ack, inbound remote_ack=1, outbound remote_write_ack with remote_ack=0,
  # and outbound seg_resp with remote_ack=1 MUST all be rejected.
  bad_mfe_cases = [
    {"event_kind": "remote_write_ack", "direction": "inbound", "remote_ack": 1},
    {"event_kind": "seg_resp", "direction": "inbound", "remote_ack": 1},
    {"event_kind": "remote_write_ack", "direction": "outbound", "remote_ack": 0},
    {"event_kind": "seg_resp", "direction": "outbound", "remote_ack": 1},
  ]
  for overrides in bad_mfe_cases:
    _write_synthetic_stream(
      p,
      stream="mfe_w6",
      run=run,
      bounds=bounds,
      rows=[_sample_row("mfe_w6", 0, 1, run, **overrides)],
      last_edge=10,
    )
    with pytest.raises(CaptureError) as exc:
      list(
        iter_v4_probe_stream(p, stream="mfe_w6", request_bounds=bounds, run=run, instances=4, last_edge=10)
      )
    assert exc.value.verdict == "INCOMPLETE"

  # W1 owner: null is permitted for tile-global link beats, forbidden for ctx-bound group/phase events.
  pw1 = tmp_path / "w1_budget.jsonl"
  _write_synthetic_stream(
    pw1,
    stream="w1_budget",
    run=run,
    bounds=bounds,
    rows=[_sample_row("w1_budget", 0, 1, run, link_beat=0, owner=None, event_kind="tile_g2t_ctrl")],
    last_edge=10,
  )
  assert (
    len(
      list(
        iter_v4_probe_stream(
          pw1, stream="w1_budget", request_bounds=bounds, run=run, instances=4, last_edge=10
        )
      )
    )
    == 1
  )
  _write_synthetic_stream(
    pw1,
    stream="w1_budget",
    run=run,
    bounds=bounds,
    rows=[_sample_row("w1_budget", 0, 1, run, link_beat=None, owner=None, event_kind="tile_phase_open")],
    last_edge=10,
  )
  with pytest.raises(CaptureError) as exc:
    list(
      iter_v4_probe_stream(
        pw1, stream="w1_budget", request_bounds=bounds, run=run, instances=4, last_edge=10
      )
    )
  assert exc.value.verdict == "INCOMPLETE"


def test_v4_probe_coi_ast_analyzer_lhs_index_containers_and_leak_kinds(tmp_path: Path) -> None:
  def make_ast(extra_stmts: list[dict[str, Any]], extra_cells: list[dict[str, Any]] | None = None) -> Path:
    doc = {
      "modulesp": [
        {
          "type": "MODULE",
          "name": "coral_tile_scalar_top",
          "stmtsp": [
            {
              "type": "VAR",
              "name": "cncu_v4_sreq_fire",
              "addr": "0x1",
              "direction": "NONE",
              "varType": "VAR",
            },
            {
              "type": "VAR",
              "name": "fatal_code",
              "addr": "0x2",
              "direction": "OUTPUT",
              "isPrimaryIO": True,
              "varType": "PORT",
            },
            {"type": "VAR", "name": "func_arr", "addr": "0x3", "direction": "NONE", "varType": "VAR"},
            {"type": "CELL", "name": "u_v4_probe_pack", "modName": "cu_v4_probe_pack", "pinsp": []},
            *(extra_cells or []),
            *extra_stmts,
          ],
        }
      ]
    }
    p = tmp_path / "syn_ast.json"
    p.write_text(json.dumps(doc), encoding="utf-8")
    return p

  # Clean baseline passes.
  rep_clean = analyze_ast_coi(make_ast([]))
  assert rep_clean["pass"] is True and rep_clean["violation_count"] == 0

  # 1. LHS dynamic array index read from probe net (`func_arr[cncu_v4_sreq_fire] <= 1'b1`) is caught.
  lhs_idx_stmt = {
    "type": "ALWAYS",
    "keyword": "always_ff",
    "stmtsp": [
      {
        "type": "ASSIGNDLY",
        "loc": "syn:1",
        "lhsp": [
          {
            "type": "ARRAYSEL",
            "fromp": [{"type": "VARREF", "varp": "0x3", "access": "WR"}],
            "bitp": [{"type": "VARREF", "varp": "0x1", "access": "RD"}],
          }
        ],
        "rhsp": [{"type": "CONST", "name": "1'h1"}],
      }
    ],
  }
  rep_lhs = analyze_ast_coi(make_ast([lhs_idx_stmt]))
  assert rep_lhs["pass"] is False and any(
    v["kind"] == "FUNCTIONAL_NET_LEAK" and v["target"] == "func_arr" for v in rep_lhs["violations"]
  )

  # 2. Leak inside GENFOR / INITIAL container is caught as PRIMARY_OUTPUT_LEAK.
  genfor_stmt = {
    "type": "GENFOR",
    "name": "g_leak",
    "stmtsp": [
      {
        "type": "INITIAL",
        "stmtsp": [
          {
            "type": "ASSIGN",
            "loc": "syn:2",
            "lhsp": [{"type": "VARREF", "varp": "0x2", "access": "WR"}],
            "rhsp": [{"type": "VARREF", "varp": "0x1", "access": "RD"}],
          }
        ],
      }
    ],
  }
  rep_po = analyze_ast_coi(make_ast([genfor_stmt]))
  assert rep_po["pass"] is False and any(
    v["kind"] == "PRIMARY_OUTPUT_LEAK" and v["target"] == "fatal_code" for v in rep_po["violations"]
  )

  # 3. Leak into non-probe submodule input pin is caught as SUBMODULE_INPUT_LEAK.
  sub_cell = {
    "type": "CELL",
    "name": "u_core",
    "modName": "coral_core",
    "pinsp": [{"name": "stall_i", "exprp": [{"type": "VARREF", "varp": "0x1", "access": "RD"}]}],
  }
  rep_sub = analyze_ast_coi(make_ast([], extra_cells=[sub_cell]))
  assert rep_sub["pass"] is False and any(
    v["kind"] == "SUBMODULE_INPUT_LEAK" and "u_core.stall_i" in v["target"] for v in rep_sub["violations"]
  )


def test_v4_probe_32bit_bounds_edges_v2_and_deferred_fields(tmp_path: Path) -> None:
  run = "c" * 64
  max32 = (1 << 32) - 1
  ceil32 = 1 << 32
  p = tmp_path / "w1_budget.jsonl"

  # max_edges = 2^32 accepts 4294967295 and rejects 4294967296.
  b_ceil = {"max_edges": ceil32, "max_edge_records": 10, "max_row_bytes": 4096, "max_total_bytes": 65536}
  rows_edge = [
    _sample_row("w1_budget", 0, None, run, host_cycle=0, last_use_locked=1),
    _sample_row("w1_budget", 1, max32, run, link_beat=0, event_kind="tile_g2t_ctrl", last_use_locked=1),
  ]
  _write_synthetic_stream(p, stream="w1_budget", run=run, bounds=b_ceil, rows=rows_edge, last_edge=max32)
  assert (
    len(
      list(
        iter_v4_probe_stream(
          p, stream="w1_budget", request_bounds=b_ceil, run=run, instances=4, last_edge=max32
        )
      )
    )
    == 2
  )
  with pytest.raises(CaptureError) as exc:
    list(
      iter_v4_probe_stream(
        p, stream="w1_budget", request_bounds=b_ceil, run=run, instances=4, last_edge=ceil32
      )
    )
  assert exc.value.verdict == "INCOMPLETE"

  # max_edges = 2^32 - 1 rejects 4294967295.
  b_max = {"max_edges": max32, "max_edge_records": 10, "max_row_bytes": 4096, "max_total_bytes": 65536}
  _write_synthetic_stream(p, stream="w1_budget", run=run, bounds=b_max, rows=[], last_edge=max32)
  with pytest.raises(CaptureError) as exc:
    list(
      iter_v4_probe_stream(
        p, stream="w1_budget", request_bounds=b_max, run=run, instances=4, last_edge=max32
      )
    )
  assert exc.value.verdict == "INCOMPLETE"

  # w1_budget edge=null requires link_beat=null and host_cycle >= 0.
  bad_w1 = [_sample_row("w1_budget", 0, None, run, link_beat=0, host_cycle=0)]
  _write_synthetic_stream(p, stream="w1_budget", run=run, bounds=b_ceil, rows=bad_w1, last_edge=10)
  with pytest.raises(CaptureError) as exc:
    list(
      iter_v4_probe_stream(p, stream="w1_budget", request_bounds=b_ceil, run=run, instances=4, last_edge=10)
    )
  assert exc.value.verdict == "INCOMPLETE"

  # Deferred live fields (preload_mac, last_reader_close=1) parse cleanly.
  p_st = tmp_path / "stall_and_am.jsonl"
  _write_synthetic_stream(
    p_st,
    stream="stall_and_am",
    run=run,
    bounds=b_ceil,
    rows=[
      _sample_row("stall_and_am", 0, 5, run, source_delivery_kind="preload_mac", stall_bits=["credit"])
    ],
    last_edge=10,
  )
  assert (
    len(
      list(
        iter_v4_probe_stream(
          p_st, stream="stall_and_am", request_bounds=b_ceil, run=run, instances=4, last_edge=10
        )
      )
    )
    == 1
  )

  p_w4 = tmp_path / "w4_payload.jsonl"
  _write_synthetic_stream(
    p_w4,
    stream="w4_payload",
    run=run,
    bounds=b_ceil,
    rows=[_sample_row("w4_payload", 0, 5, run, path_kind="vec_rsp", last_reader_close=1)],
    last_edge=10,
  )
  assert (
    len(
      list(
        iter_v4_probe_stream(
          p_w4, stream="w4_payload", request_bounds=b_ceil, run=run, instances=4, last_edge=10
        )
      )
    )
    == 1
  )

  # cn_cu_edges/v2 header in passive/edges.jsonl MUST be rejected as input_error.
  passive = tmp_path / "passive_bad_edges"
  (passive / "probe").mkdir(parents=True)
  base_req = {"run": run, **cu_capture.N1_LIMITS}
  (passive / "request.json").write_text(json.dumps(base_req, sort_keys=True) + "\n")
  (passive / "probe/request.json").write_text(
    json.dumps(
      {
        "schema": "cn_cu_v4_probe_request/v1",
        "run": run,
        "streams": dict.fromkeys(V4_PROBE_STREAMS, cu_capture.N1_LIMITS),
      }
    )
    + "\n"
  )
  (passive / "edges.jsonl").write_text(
    json.dumps({"schema": "cn_cu_edges/v2", "run_identity_digest": run, "capture_request_digest": "0" * 64})
    + "\n"
  )
  with pytest.raises(CaptureError) as exc:
    verify_v4_probe_bundle(passive, instances=4, last_edge=10, check_rvv=False)
  assert exc.value.verdict == "input_error"


def test_at06_overlap_checker_positive_and_four_negatives(tmp_path: Path) -> None:
  run = "d" * 64
  bounds = cu_capture.N1_LIMITS

  def write_pair(sub: str, uop_rows: list[dict[str, Any]], stall_rows: list[dict[str, Any]]) -> Path:
    d = tmp_path / sub
    d.mkdir()
    uop_lines = [json.dumps({"schema": "cn_probe_rvv_falu_uop/v1", "tile": 0, "rs_lanes": 2, "vlenb": 16})]
    uop_lines += [json.dumps(r) for r in uop_rows]
    uop_lines.append(
      json.dumps(
        {"event": "end", "records": len(uop_rows), "first_edge": 1, "last_edge": 100, "complete": True}
      )
    )
    (d / "rvv_falu_uop.jsonl").write_text("\n".join(uop_lines) + "\n")
    _write_synthetic_stream(
      d / "stall_and_am.jsonl",
      stream="stall_and_am",
      run=run,
      bounds=bounds,
      rows=stall_rows,
      last_edge=100,
    )
    return d

  # Positive: same owner ctx=0 gen=1 overlaps [10, 30] at edge 20.
  uops_pos = [
    {
      "edge": 10,
      "event": "issue",
      "unit": 0,
      "ctx_slot": 0,
      "ctx_generation": 1,
      "op_seq": 5,
      "rob_entry": 1,
      "uop_idx": 0,
      "last_uop": 1,
      "uop_type": 0,
      "active_byte_mask": 255,
      "sew": 2,
    },
    {
      "edge": 30,
      "event": "return",
      "unit": 0,
      "ctx_slot": 0,
      "ctx_generation": 1,
      "op_seq": 5,
      "rob_entry": 1,
      "uop_idx": 0,
      "last_uop": 1,
      "uop_type": 0,
      "active_byte_mask": 255,
      "sew": 2,
    },
  ]
  macs_pos = [_sample_row("stall_and_am", 0, 20, run, owner=_sample_owner(0, 1))]
  d_pos = write_pair("pos", uops_pos, macs_pos)
  res = check_at06_rvv_matrix_overlap(
    d_pos,
    expected_owner_ctx=0,
    flags_by_ctx={0: 0, 1: 0},
    expected_flags_by_ctx={0: 0, 1: 0},
    expect_overlap=True,
  )
  assert res["same_owner_overlap_count"] == 1

  # Negative 1: cross-context only (RVV ctx=1, MAC ctx=0).
  uops_xctx = [{**r, "ctx_slot": 1} for r in uops_pos]
  d_xctx = write_pair("neg_xctx", uops_xctx, macs_pos)
  with pytest.raises(CaptureError) as exc:
    check_at06_rvv_matrix_overlap(d_xctx, expected_owner_ctx=0, expect_overlap=True)
  assert exc.value.verdict == "FAIL"

  # Negative 2: serial post-op (MAC at 20, RVV at [40, 50]).
  uops_serial = [{**uops_pos[0], "edge": 40}, {**uops_pos[1], "edge": 50}]
  d_serial = write_pair("neg_serial", uops_serial, macs_pos)
  with pytest.raises(CaptureError):
    check_at06_rvv_matrix_overlap(d_serial, expected_owner_ctx=0, expect_overlap=True)
  neg_ok = check_at06_rvv_matrix_overlap(d_serial, expected_owner_ctx=0, expect_overlap=False)
  assert neg_ok["same_owner_overlap_count"] == 0

  # Negative 3: zero-mask / cancelled PE accept at edge 20 is NOT effective work.
  macs_diag = [
    _sample_row(
      "stall_and_am",
      0,
      20,
      run,
      owner=_sample_owner(0, 1),
      source_delivery_kind="diag_zero_or_cancel",
      active_mask="0x0",
      effective_work=0,
      diag_zero_or_cancel=1,
    )
  ]
  d_diag = write_pair("neg_diag", uops_pos, macs_diag)
  with pytest.raises(CaptureError):
    check_at06_rvv_matrix_overlap(d_diag, expected_owner_ctx=0, expect_overlap=True)

  # Negative 4: flag crosstalk rejected.
  with pytest.raises(CaptureError):
    check_at06_rvv_matrix_overlap(
      d_pos,
      expected_owner_ctx=0,
      flags_by_ctx={0: 1, 1: 1},
      expected_flags_by_ctx={0: 1, 1: 0},
      expect_overlap=True,
    )


def test_cpp17_v4_probe_framing_32bit_boundaries(tmp_path: Path) -> None:
  src = tmp_path / "test_framing.cc"
  bin_path = tmp_path / "test_framing"
  inc = (H / "sim/cabi/cn_v4_probe.inc").resolve()
  src.write_text(
    f"""#define CN_V4_PROBE_FRAMING_ONLY 1
#include <cassert>
#include <cstdio>
#include <cstring>
#include "{inc}"

int main() {{
  V4ProbeStream s;
  s.max_edges = 4294967296ULL; // 2^32
  s.max_records = 2;
  s.max_row_bytes = 32;
  s.remaining_bytes = 40;
  // 2^32 - 1 accepted when max_edges == 2^32; 2^32 rejected.
  assert(v4_stream_edge_open(s, 4294967295ULL, 1) == true);
  assert(v4_stream_edge_open(s, 4294967296ULL, 1) == false);
  // max_edges == 2^32 - 1 rejects 2^32 - 1.
  s.max_edges = 4294967295ULL;
  assert(v4_stream_edge_open(s, 4294967295ULL, 1) == false);
  assert(v4_stream_edge_open(s, 4294967294ULL, 1) == true);
  // Row-bytes & total-bytes overflow latch overflow=true and finish complete=false.
  s.max_edges = 4294967296ULL;
  const std::string p = "{tmp_path / "cpp_stream.jsonl"}";
  s.file = std::fopen(p.c_str(), "w");
  assert(s.file != nullptr);
  assert(v4_stream_write_row(s, "{{\\"seq\\":0}}") == true);
  assert(s.count == 1 && !s.overflow);
  assert(v4_stream_write_row(s, std::string(33, 'x')) == false);
  assert(s.overflow == true);
  assert(v4_stream_finish(s, 4294967295ULL) == true);
  // Verify lossless 64-bit / 32-bit / LE byte hex helpers.
  assert(v4_hex_u64(0xffffffffffffffffULL) == "0xffffffffffffffff");
  assert(v4_hex_u32(0x3ffu) == "0x3ff");
  const uint32_t sample_word = 0xdeadbeefu;
  assert(v4_hex_bytes_u32_le(&sample_word, 1) == "efbeadde");
  // Legal zero finishes complete=true at 4294967295.
  V4ProbeStream z;
  z.max_edges = 4294967296ULL;
  z.max_records = 1;
  z.max_row_bytes = 64;
  z.remaining_bytes = 64;
  const std::string pz = "{tmp_path / "cpp_zero.jsonl"}";
  z.file = std::fopen(pz.c_str(), "w");
  assert(z.file != nullptr);
  assert(v4_stream_finish(z, 4294967295ULL) == true);
  return 0;
}}
""",
    encoding="utf-8",
  )
  subprocess.run(
    ["g++", "-std=c++17", "-Wall", "-Wextra", "-Werror", "-O2", str(src), "-o", str(bin_path)], check=True
  )
  subprocess.run([str(bin_path)], check=True)
  tr_ov = json.loads((tmp_path / "cpp_stream.jsonl").read_text().splitlines()[-1])
  assert tr_ov["complete"] is False and tr_ov["overflow"] is True and tr_ov["incomplete"] is True
  tr_z = json.loads((tmp_path / "cpp_zero.jsonl").read_text().splitlines()[-1])
  assert tr_z == {
    "complete": True,
    "records": 0,
    "first_edge": 1,
    "last_edge": 4294967295,
    "overflow": False,
  }


# ---------------------------------------------------------------------------
# 2. Live container RTL helpers & tests
# ---------------------------------------------------------------------------


def _run_pair_v4(
  tmp_path: Path,
  *,
  tag: str,
  n: int,
  rel_dir: Path,
  cfg_path: Path,
  cfg: dict[str, Any],
  slot: str,
  epoch: int,
  inputs: dict[str, bytes],
  expected: dict[str, bytes],
  pins: tuple[int, ...] | None = None,
  budget: int = 32000,
  stream_limits: dict[str, dict[str, int]] | None = None,
  emit_host_w1: bool = False,
) -> tuple[Path, Path, dict[str, Any]]:
  lib, receipt_sha = _v4_lib_and_receipt(n)
  pair_dir = tmp_path / f"pair_{tag}_n{n}"
  normal_dir = pair_dir / "normal"
  passive_dir = pair_dir / "passive"
  normal_dir.mkdir(parents=True)
  passive_dir.mkdir(parents=True)

  plan = compile_cu(rel_dir, slot, cfg_path, cfg, epoch=epoch, pins=pins)
  scenario_meta = {"tag": tag, "slot": slot, "n": n, "pins": list(pins) if pins else None}
  cap_in = cu_capture.capture_inputs(lib, cfg_path, rel_dir, epoch, inputs, scenario_meta, None)

  def execute_one(dest: Path, *, passive: bool) -> dict[str, Any]:
    supply_run = hashlib.sha256(f"{tag}:{n}:{epoch}".encode()).hexdigest()[:32]
    probe_dir = (dest / "probe") if passive else None
    store = ByteStore()
    admissions: list[dict[str, Any]] = []
    seen_adm: set[tuple[int, int]] = set()

    def record_adm(_cycle: int, machine: TileGroup) -> None:
      for tk in machine.admission.tickets.values():
        k = (tk.ctx_slot, tk.ctx_generation)
        if tk.accepted and k not in seen_adm:
          seen_adm.add(k)
          admissions.append(cu_capture.admission_record(tk))

    with cu_capture.scoped_v4_probe_env(probe_dir, supply_run if passive else None):
      port = RtlTileBackend(
        0,
        library=lib,
        is_unit_stub=False,
        exec_projections=plan.projections,
        exec_target=cfg,
        exec_receipt_sha256=receipt_sha,
        incomplete_out_dir=dest,
      )
      try:
        if passive:
          assert probe_dir is not None
          base_limits = cu_capture.N1_LIMITS | {
            "max_edge_records": n * cu_capture.N1_LIMITS["max_edge_records"],
            "max_total_bytes": n * cu_capture.N1_LIMITS["max_total_bytes"],
            "max_row_bytes": n * cu_capture.N1_LIMITS["max_row_bytes"],
          }
          cu_capture.start_passive_v4(
            port.abi, dest, normal_dir, cap_in, base_limits, stream_limits=stream_limits
          )
          if emit_host_w1:
            cu_capture.emit_v4_w1_event(
              port.abi,
              link_beat=None,
              owner={"ctx_slot": 0, "ctx_generation": 1, "task_key": {}},
              event_kind="group_plan",
              program_epoch=epoch,
              ticket_key=0x11,
              reserved_pairs=1,
              free_pairs=max(0, n - 1),
              reserved_terminals=6,
              free_terminals=max(0, 2 * n + 8 - 6),
              phase_grant_mask=1,
              host_cycle=0,
            )
        group, _prepared, cycle = plan.launch(port, store, inputs, budget)
        first_edge = 1
        window = drive_group(group, {0: port}, cycle, budget, after_step=record_adm)
        if passive and emit_host_w1:
          cu_capture.emit_v4_w1_event(
            port.abi,
            link_beat=0,
            owner={"ctx_slot": 0, "ctx_generation": 1, "task_key": {}},
            event_kind="group_retire",
            program_epoch=epoch,
            ticket_key=0x11,
            reserved_pairs=0,
            free_pairs=n,
            reserved_terminals=0,
            free_terminals=2 * n + 8,
            phase_grant_mask=0,
            host_cycle=-1,
          )
        faults = _fault_records(group)
        pending = _residual_pending(group, {0: port})
        assert window.incomplete is None, window.incomplete
        assert faults == [], faults
        assert pending == [], pending
        assert not group.sequencer.faulted
        assert plan.bindings is not None
        outputs: dict[str, bytes] = {}
        for out_name, exp_bytes in expected.items():
          got = store.read_hbm(plan.bindings[out_name].base_iova, plan.bindings[out_name].size_bytes)
          assert got == exp_bytes, f"{tag} output {out_name} mismatch"
          outputs[out_name] = got
        vme_results: list[cn_abi.VmeTaskResult] = []
        while (res := port.read_vme_result()) is not None:
          vme_results.append(res)
        flags = [
          {
            "ctx_slot": r.ctx_slot,
            "ctx_generation": r.ctx_generation,
            "vme_flags": r.vme_flags,
            "rvv_flags": r.rvv_flags,
            "fflags": r.vme_flags | r.rvv_flags,
            "flags_valid": r.flags_valid,
            "vme_valid": r.vme_valid,
            "edge_ordinal": r.edge_ordinal,
          }
          for r in vme_results
        ]
        st_obj = port.abi.status()
        posedge_count = int(st_obj.posedge_count)
        st = {"posedge_count": posedge_count, "fatal_code": int(st_obj.fatal_code)}
        (dest / "services.json").write_text(json.dumps(st, sort_keys=True, indent=2) + "\n")
        cu_capture.save_window(
          dest,
          passive=passive,
          inputs=cap_in,
          admissions=admissions,
          first_edge=first_edge,
          window=window,
          flags=flags,
          outputs=outputs,
        )
        return {"posedge_count": posedge_count, "supply_run": supply_run, "flags": flags}
      finally:
        port.close()

  norm_meta = execute_one(normal_dir, passive=False)
  pass_meta = execute_one(passive_dir, passive=True)
  assert norm_meta["posedge_count"] == pass_meta["posedge_count"]
  return normal_dir, passive_dir, pass_meta


@requires_v4_builds
@pytest.mark.parametrize("n", [1, 2, 3, 4])
def test_live_v4_n1_to_n4_non_interference_and_five_streams_matrix(tmp_path: Path, n: int) -> None:
  rel_dir, cfg_path, cfg = _build_v4_kernel_release(tmp_path, "matmul", n, shift_slot_b=False)
  kname = "cu_fuse_matmul_relu" if n == 1 else "cu_pair_task"
  inputs, exp_y = n1_run.vectors(kname)
  pins = (0,) if n > 1 else None
  norm, pasv, meta = _run_pair_v4(
    tmp_path,
    tag="matmul",
    n=n,
    rel_dir=rel_dir,
    cfg_path=cfg_path,
    cfg=cfg,
    slot="A",
    epoch=(1 << 46) + n,
    inputs=inputs,
    expected={"Y": exp_y},
    pins=pins,
    emit_host_w1=True,
  )
  ni = check_normal_vs_passive_non_interference(norm, pasv)
  assert ni["non_interference"] is True
  summary = verify_v4_probe_bundle(
    pasv, instances=n, last_edge=meta["posedge_count"], check_rvv=True, supply_run=meta["supply_run"]
  )
  assert summary["native_base_header"] == "cn_cu_edges/v1"
  assert summary["streams"]["w4_payload"]["records"] > 0
  w4_kinds = summary["streams"]["w4_payload"]["kinds"]
  assert w4_kinds.get("bank_write", 0) > 0 and w4_kinds.get("bank_read_deliver", 0) > 0
  assert w4_kinds.get("vec_req", 0) > 0 and w4_kinds.get("vec_rsp", 0) > 0
  assert summary["streams"]["w1_budget"]["kinds"].get("tile_prog_residency", 0) > 0
  assert summary["streams"]["w1_budget"]["kinds"].get("group_plan", 0) == 1
  assert summary["streams"]["w1_budget"]["kinds"].get("group_retire", 0) == 1
  assert summary["streams"]["stall_and_am"]["kinds"].get("vrf_mac", 0) > 0
  assert summary["streams"]["stall_and_am"]["kinds"].get("am_drain", 0) > 0
  assert summary["streams"]["uce_issue"]["kinds"].get("issue", 0) > 0
  assert summary["streams"]["uce_issue"]["kinds"].get("retire", 0) == summary["retire_parity_count"]
  assert summary["streams"]["mfe_w6"]["kinds"].get("submit", 0) > 0
  assert summary["streams"]["mfe_w6"]["kinds"].get("wait_release", 0) > 0
  assert summary["streams"]["mfe_w6"]["kinds"].get("remote_write_ack", 0) > 0
  # Verify Blocker 3 live invariant: zero inbound remote_write_ack / remote_ack=1 and exact
  # once-per-segment outbound byte_length accounting equal to sizeof(Y).
  mfe_rows = [
    json.loads(ln) for ln in (pasv / "probe/mfe_w6.jsonl").read_text(encoding="utf-8").splitlines()[1:-1]
  ]
  wr_acks = [r for r in mfe_rows if r["event_kind"] == "remote_write_ack"]
  assert wr_acks and all(r["direction"] == "outbound" and r["remote_ack"] == 1 for r in wr_acks)
  assert not any(r["direction"] == "inbound" and r["remote_ack"] != 0 for r in mfe_rows)
  assert sum(r["byte_length"] for r in wr_acks) == len(exp_y)
  digests = cu_capture.evidence_digests_v4(norm.parent, include_rvv=True)
  assert len(digests) == 19


@requires_v4_builds
def test_live_v4_n4_pure_rvv_legal_zero_stall_and_am(tmp_path: Path) -> None:
  rel_dir, cfg_path, cfg = _build_v4_kernel_release(tmp_path, "affine", 4, shift_slot_b=False)
  inputs, exp_y = n1_run.vectors("cu_affine_frame")
  norm, pasv, meta = _run_pair_v4(
    tmp_path,
    tag="affine_zero",
    n=4,
    rel_dir=rel_dir,
    cfg_path=cfg_path,
    cfg=cfg,
    slot="A",
    epoch=(1 << 47) + 1,
    inputs=inputs,
    expected={"Y": exp_y},
    pins=(0,),
  )
  check_normal_vs_passive_non_interference(norm, pasv)
  summary = verify_v4_probe_bundle(
    pasv, instances=4, last_edge=meta["posedge_count"], check_rvv=True, supply_run=meta["supply_run"]
  )
  assert summary["streams"]["stall_and_am"]["records"] == 0
  assert summary["streams"]["w4_payload"]["records"] > 0
  assert summary["streams"]["mfe_w6"]["kinds"].get("wait_release", 0) > 0


@requires_v4_builds
@pytest.mark.parametrize(
  ("overflow_stream", "tight_bounds"),
  [
    (
      "w4_payload",
      {"max_edges": 1 << 20, "max_edge_records": 2, "max_row_bytes": 16384, "max_total_bytes": 256 << 20},
    ),
    (
      "uce_issue",
      {"max_edges": 1 << 20, "max_edge_records": 1 << 20, "max_row_bytes": 16384, "max_total_bytes": 512},
    ),
    (
      "mfe_w6",
      {"max_edges": 10, "max_edge_records": 1 << 20, "max_row_bytes": 16384, "max_total_bytes": 256 << 20},
    ),
  ],
)
def test_live_v4_n4_single_stream_overflow_no_backpressure(
  tmp_path: Path, overflow_stream: str, tight_bounds: dict[str, int]
) -> None:
  rel_dir, cfg_path, cfg = _build_v4_kernel_release(tmp_path, "matmul", 4, shift_slot_b=False)
  inputs, exp_y = n1_run.vectors("cu_pair_task")
  limits = {s: dict(cu_capture.N1_LIMITS) for s in V4_PROBE_STREAMS}
  limits[overflow_stream] = tight_bounds
  norm, pasv, meta = _run_pair_v4(
    tmp_path,
    tag=f"ov_{overflow_stream}",
    n=4,
    rel_dir=rel_dir,
    cfg_path=cfg_path,
    cfg=cfg,
    slot="A",
    epoch=(1 << 48) + 2,
    inputs=inputs,
    expected={"Y": exp_y},
    pins=(0,),
    stream_limits=limits,
  )
  # DUT functional output, flags, retirements, and cycle count MUST remain byte-identical!
  check_normal_vs_passive_non_interference(norm, pasv)
  probe_req = json.loads((pasv / "probe/request.json").read_text())
  run = probe_req["run"]
  # Overflowing stream MUST fail checker with INCOMPLETE and carry explicit overflow trailer.
  with pytest.raises(CaptureError) as exc:
    list(
      iter_v4_probe_stream(
        pasv / f"probe/{overflow_stream}.jsonl",
        stream=overflow_stream,
        request_bounds=probe_req["streams"][overflow_stream],
        run=run,
        instances=4,
        last_edge=meta["posedge_count"],
      )
    )
  assert exc.value.verdict == "INCOMPLETE"
  tr = json.loads((pasv / f"probe/{overflow_stream}.jsonl").read_text().splitlines()[-1])
  assert tr["complete"] is False and tr["overflow"] is True and tr["incomplete"] is True
  # Every other stream stays 100% complete!
  for other in V4_PROBE_STREAMS:
    if other == overflow_stream:
      continue
    list(
      iter_v4_probe_stream(
        pasv / f"probe/{other}.jsonl",
        stream=other,
        request_bounds=probe_req["streams"][other],
        run=run,
        instances=4,
        last_edge=meta["posedge_count"],
      )
    )


def _build_at06_overlap_release(tmp_path: Path, n: int) -> tuple[Path, Path, dict[str, Any]]:
  """Build a temp V4 matmul+ReLU release whose same Context fires independent RVV FALU ops
  (on disjoint v0/v24) concurrently during VTFMM_ALT matrix execution, preserving exact Y."""
  scripts_lib = str(H / "scripts/lib")
  if scripts_lib not in sys.path:
    sys.path.insert(0, scripts_lib)
  builder: Any = importlib.import_module("cu_kernel_build")
  orig_lib = builder.LIB
  lib = tmp_path / f"lib_at06_n{n}"
  source = lib / "cu"
  shutil.copytree(orig_lib / "cu", source)
  for filename in ("vme_zvt.inc", "c049_rvv.inc"):
    shutil.copyfile(orig_lib / filename, lib / filename)

  # Patch cu_pair_task.S (the actual assembly compiled for cu_pair_task_v3.yaml on N=2..4):
  # Pre-load 3 disjoint TK2 register groups per iteration (v8/12+v16/20, v10/14+v18/22,
  # v0/4+v24/28), fire 3 back-to-back VTFMM_ALT instructions, and immediately issue
  # independent FP32 m2 RVV FALU ops on disjoint registers (v2, v6, v26, v30) while the
  # matrix chain executes effective BF16 MACs (5*3 + 1 = 16 exact K-pairs).
  asm = source / "cu_pair_task.S"
  asm.write_text(
    """/* AT-06 test-only variant of cu_pair_task.S: same-Context concurrent RVV FALU + VTFMM_ALT. */
#include "cu_fuse.inc"
#include "cu_multi.inc"

CU_OPEN cu_pair_task
  li t2,5120
  add t2,a0,t2
  CN_ZERO_SCRATCH_32 t2
  vsetivli zero,8,e32,m2,ta,ma
  vle32.v v2,(t2)
  vle32.v v6,(t2)
  vle32.v v26,(t2)
  vle32.v v30,(t2)
  CN_VSET_E16_M2 16
  mv t0,a0
  addi t1,a0,1024
  li t3,5
.Lk:
  CU_LOAD_TK2 t0,v8,v12
  CU_LOAD_TK2 t1,v16,v20
  CU_LOAD_TK2 t0,v10,v14
  CU_LOAD_TK2 t1,v18,v22
  CU_LOAD_TK2 t0,v0,v4
  CU_LOAD_TK2 t1,v24,v28
  CU_TK2_MODE 16
  CU_SELECT 1
  VTFMM_ALT 0,8,16
  CU_SELECT 1
  VTFMM_ALT 0,10,18
  CU_SELECT 1
  VTFMM_ALT 0,0,24
  vsetivli zero,8,e32,m2,ta,ma
  vfadd.vv v2,v2,v6
  vfadd.vv v26,v26,v30
  vfadd.vv v2,v2,v6
  vfadd.vv v26,v26,v30
  CN_VSET_E16_M2 16
  addi t3,t3,-1
  bne t3,x0,.Lk
  CU_LOAD_TK2 t0,v8,v12
  CU_LOAD_TK2 t1,v16,v20
  CU_TK2_MODE 16
  CU_SELECT 1
  VTFMM_ALT 0,8,16
  CN_SIGNAL_PHASE 0

  CU_CLOSE 0,2,3072
  CN_WAIT 3
  CU_RELU_STRIPES c=3072, wide=4096, zero=5120, y=2048, stripes=32
  CU_FINISH 4
""",
    encoding="utf-8",
  )

  binding = _v4_matmul_vrf_binding(n)
  cfg_path = H / f"configs/cu_c2_n{n}.yaml"
  config = _cfg(n)
  out_dir = tmp_path / f"release_at06_n{n}"
  builder.LIB = lib
  try:
    builder.build(binding, config, out_dir)
  finally:
    builder.LIB = orig_lib
  return out_dir, cfg_path, config


@requires_v4_builds
@pytest.mark.parametrize("n", [2, 4])
def test_live_v4_at06_same_owner_overlap_and_serial_negative(tmp_path: Path, n: int) -> None:
  # 1. Live positive AT-06 witness on cu_exec_v4_n2 and cu_exec_v4_n4: same Context (ctx 0)
  #    executes independent RVV FALU ops concurrently while its VTFMM_ALT matrix chain executes
  #    effective BF16 MACs, alongside dual-context peer ctx 1 with distinct independent IEEE
  #    fflags (ctx 0 sets NX=0x01 via 1.0 + 2^-9 -> BF16 RNE; ctx 1 stays exact 0x00).
  rel_ov, cfg_path, cfg = _build_at06_overlap_release(tmp_path, n)
  a0_k0 = [1.0] + [0.0] * 15
  a0_k1 = [1.0] + [0.0] * 15
  b0_k0 = [1.0] + [0.0] * 15
  b0_k1 = [1.0 / 512.0] + [0.0] * 15
  inputs_c0 = {"A": n1_run.bf16(a0_k0 + a0_k1 + [0.0] * 480), "B": n1_run.bf16(b0_k0 + b0_k1 + [0.0] * 480)}
  exp_c0 = n1_run.bf16([1.0] + [0.0] * 255)
  a1 = [i - 5 for i in range(16)]
  b1 = [3 - j for j in range(16)]
  inputs_c1 = {"ctx1_A": n1_run.bf16(a1 + [0] * 496), "ctx1_B": n1_run.bf16(b1 + [0] * 496)}
  exp_c1 = n1_run.bf16(max(0, i * j) for i in a1 for j in b1)
  norm, pasv, meta = _run_pair_v4(
    tmp_path,
    tag=f"at06_pos_n{n}",
    n=n,
    rel_dir=rel_ov,
    cfg_path=cfg_path,
    cfg=cfg,
    slot="A",
    epoch=(1 << 49) + n,
    inputs={**inputs_c0, **inputs_c1},
    expected={"Y": exp_c0, "ctx1_Y": exp_c1},
    pins=(0, 1),
    budget=40000,
  )
  check_normal_vs_passive_non_interference(norm, pasv)
  verify_v4_probe_bundle(
    pasv, instances=n, last_edge=meta["posedge_count"], check_rvv=True, supply_run=meta["supply_run"]
  )
  # Blocker 4 live dual-context check: RTL W1 link beats MUST carry real owners for ctx 0 and ctx 1.
  w1_rows = [
    json.loads(ln) for ln in (pasv / "probe/w1_budget.jsonl").read_text(encoding="utf-8").splitlines()[1:-1]
  ]
  for kind in ("tile_g2t_ctrl", "tile_t2g_ctrl", "tile_t2g_evt"):
    seen_ctxs = {
      r["owner"]["ctx_slot"]
      for r in w1_rows
      if r["event_kind"] == kind and isinstance(r.get("owner"), dict)
    }
    assert {0, 1}.issubset(seen_ctxs), f"w1_budget {kind} missing dual-context owners: {seen_ctxs}"

  # Blocker 5 non-tautological independent flag-crosstalk verification (ctx 0 NX=1 vs ctx 1 exact 0).
  flags_map = {f["ctx_slot"]: f["fflags"] for f in meta["flags"]}
  assert set(flags_map.keys()) == {0, 1}, f"missing dual-context flag snapshots: {flags_map}"
  expected_flags = {0: 1, 1: 0}
  ov = check_at06_rvv_matrix_overlap(
    pasv / "probe",
    expected_owner_ctx=0,
    flags_by_ctx=flags_map,
    expected_flags_by_ctx=expected_flags,
    expect_overlap=True,
  )
  assert ov["same_owner_overlap_count"] > 0

  # 2. Live negative control: unmodified serial matmul_vrf + ReLU (matrix finishes before RVV ReLU).
  rel_ser, cfg_path_s, cfg_s = _build_v4_kernel_release(tmp_path, "matmul", n, shift_slot_b=False)
  inputs_ser, exp_ser = n1_run.vectors("cu_pair_task")
  norm_s, pasv_s, _meta_s = _run_pair_v4(
    tmp_path,
    tag=f"at06_serial_neg_n{n}",
    n=n,
    rel_dir=rel_ser,
    cfg_path=cfg_path_s,
    cfg=cfg_s,
    slot="A",
    epoch=(1 << 49) + 10 + n,
    inputs=inputs_ser,
    expected={"Y": exp_ser},
    pins=(0,),
    budget=32000,
  )
  check_normal_vs_passive_non_interference(norm_s, pasv_s)
  ser = check_at06_rvv_matrix_overlap(pasv_s / "probe", expected_owner_ctx=0, expect_overlap=False)
  assert ser["same_owner_overlap_count"] == 0
  assert ser["effective_mac_count"] > 0


@requires_v4_builds
@requires_r5_and_cs1
def test_live_v4_probe_api_refusals_and_symbol_absence_on_r5_and_cs1(tmp_path: Path) -> None:
  # 1. Verify strict symbol absence on R5 and CS1 libraries.
  assert R5_N1_LIB is not None and CS1_C2_LIB is not None
  for label, lib_path in (("r5_n1", R5_N1_LIB), ("cs1_c2", CS1_C2_LIB)):
    cdll = ctypes.CDLL(str(lib_path))
    assert getattr(cdll, "bp_cu_v4_probe_open_v1", None) is None, f"{label} leaked probe_open"
    assert getattr(cdll, "bp_cu_v4_probe_w1_event_v1", None) is None, f"{label} leaked w1_event"

  # 2. Verify V4 API state and argument refusals on live v4_n4.
  lib_n4, receipt_sha = _v4_lib_and_receipt(4)
  good_lims = (ctypes.c_uint64 * 20)(*([1000, 1000, 4096, 65536] * 5))
  zero_lims = (ctypes.c_uint64 * 20)(*([0, 1000, 4096, 65536] * 5))
  ident = (ctypes.c_uint8 * 32).from_buffer_copy(bytes.fromhex("e" * 64))

  def _bind_fns(lib_cdll: ctypes.CDLL) -> tuple[Any, Any]:
    ofn = lib_cdll.bp_cu_v4_probe_open_v1
    ofn.restype = ctypes.c_int
    ofn.argtypes = [
      ctypes.c_void_p,
      ctypes.c_char_p,
      ctypes.POINTER(ctypes.c_uint8),
      ctypes.POINTER(ctypes.c_uint64),
      ctypes.c_uint32,
    ]
    wfn = lib_cdll.bp_cu_v4_probe_w1_event_v1
    wfn.restype = ctypes.c_int
    wfn.argtypes = [
      ctypes.c_void_p,
      ctypes.c_int64,
      ctypes.c_uint64,
      ctypes.c_uint64,
      ctypes.c_uint64,
      ctypes.c_uint64,
      ctypes.c_uint64,
      ctypes.c_uint64,
      ctypes.c_uint64,
      ctypes.c_char_p,
      ctypes.c_uint64,
      ctypes.c_uint64,
      ctypes.c_uint32,
      ctypes.c_uint32,
      ctypes.c_uint32,
      ctypes.c_uint32,
      ctypes.c_uint32,
      ctypes.c_uint32,
      ctypes.c_int64,
    ]
    return ofn, wfn

  with cu_capture.scoped_v4_probe_env(None):
    # 2a. Unbound bare bp_begin session MUST refuse probe_open with CN_ERR_STATE.
    abi = cn_abi.load(lib_n4)
    try:
      abi.begin(
        cn_abi.CnBeginCfg(tile_count=1, tile_id=0, inject_fatal_at_tick=-1, inject_abort_at_tick=-1), ()
      )
      open_fn, w1_fn = _bind_fns(abi._lib)
      p_unbound = tmp_path / "api_unbound"
      p_unbound.mkdir()
      assert open_fn(abi._sim, os.fsencode(p_unbound), ident, good_lims, 5) == cn_abi.CN_ERR_STATE
      assert (
        w1_fn(abi._sim, -1, 0, 1, 0, 0, 0, 0, 0, b"group_plan", 1, 1, 0, 4, 0, 16, 0, 0, 0)
        == cn_abi.CN_ERR_STATE
      )
    finally:
      abi.destroy()

    # 2b. Exec-bound RtlTileBackend session exercises every arg/state refusal & post-P0 refusal.
    rel_dir, cfg_path, cfg = _build_v4_kernel_release(tmp_path, "affine", 4, shift_slot_b=False)
    plan = compile_cu(rel_dir, "A", cfg_path, cfg, epoch=(1 << 50) + 1, pins=(0,))
    port = RtlTileBackend(
      0,
      library=lib_n4,
      is_unit_stub=False,
      exec_projections=plan.projections,
      exec_target=cfg,
      exec_receipt_sha256=receipt_sha,
      incomplete_out_dir=tmp_path / "api_inc1",
    )
    try:
      open_fn, w1_fn = _bind_fns(port.abi._lib)
      sim_ptr = port.abi._sim
      # Calling w1_event before open -> CN_ERR_STATE.
      assert (
        w1_fn(sim_ptr, -1, 0, 1, 0, 0, 0, 0, 0, b"group_plan", 1, 1, 0, 4, 0, 16, 0, 0, 0)
        == cn_abi.CN_ERR_STATE
      )
      # Bad stream_count (4) or zero bound -> CN_ERR_ARGS.
      pdir = tmp_path / "api_probe"
      pdir.mkdir()
      assert open_fn(sim_ptr, os.fsencode(pdir), ident, good_lims, 4) == cn_abi.CN_ERR_ARGS
      assert open_fn(sim_ptr, os.fsencode(pdir), ident, zero_lims, 5) == cn_abi.CN_ERR_ARGS
      # Valid open succeeds; double open -> CN_ERR_STATE.
      assert open_fn(sim_ptr, os.fsencode(pdir), ident, good_lims, 5) == cn_abi.CN_OK
      assert open_fn(sim_ptr, os.fsencode(pdir), ident, good_lims, 5) == cn_abi.CN_ERR_STATE
      # Bad event_kind, link_beat >= 0 at posedges == 0, or missing host_cycle -> CN_ERR_ARGS.
      assert (
        w1_fn(sim_ptr, -1, 0, 1, 0, 0, 0, 0, 0, b"bad_kind", 1, 1, 0, 4, 0, 16, 0, 0, 0)
        == cn_abi.CN_ERR_ARGS
      )
      assert (
        w1_fn(sim_ptr, 0, 0, 1, 0, 0, 0, 0, 0, b"group_plan", 1, 1, 0, 4, 0, 16, 0, 0, -1)
        == cn_abi.CN_ERR_ARGS
      )
      assert (
        w1_fn(sim_ptr, -1, 0, 1, 0, 0, 0, 0, 0, b"group_plan", 1, 1, 0, 4, 0, 16, 0, 0, -1)
        == cn_abi.CN_ERR_ARGS
      )
    finally:
      port.close()

    # 2c. Open after P0 tick -> CN_ERR_STATE.
    port2 = RtlTileBackend(
      0,
      library=lib_n4,
      is_unit_stub=False,
      exec_projections=plan.projections,
      exec_target=cfg,
      exec_receipt_sha256=receipt_sha,
      incomplete_out_dir=tmp_path / "api_inc2",
    )
    try:
      port2.abi.exec_drive([])
      port2.abi.tick()
      open_fn2, _ = _bind_fns(port2.abi._lib)
      pdir2 = tmp_path / "api_probe_after_p0"
      pdir2.mkdir()
      ident2 = (ctypes.c_uint8 * 32).from_buffer_copy(bytes.fromhex("f" * 64))
      assert open_fn2(port2.abi._sim, os.fsencode(pdir2), ident2, good_lims, 5) == cn_abi.CN_ERR_STATE
    finally:
      port2.close()
