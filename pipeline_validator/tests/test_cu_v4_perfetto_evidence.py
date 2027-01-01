"""Narrow R22/P1 tests for independent Perfetto SQL semantic auditing (`cu_v4_perfetto_sql_audit`).

Covers:
1. Full per-event semantic projection across all categories (UCE.issue/return/retire/E2/stall_l0,
   W4 addr/bank/visible/deliver, RVV, MFE, W1, BND, CANCEL/RESET, CU.L/M/D full 64-bit masks &
   raw_lines, VME leases & waits, Bookmarks args, W1 counters) + lossless 64-bit values (> 2^53).
2. Genuine multi-volume (2-vol & 3-vol) cross-volume continuation reassembly with zero gaps/overlaps,
   rejecting forged `full_ts`/`full_dur`, gaps, overlaps, orphan/duplicate/mismatched continuations,
   mid-volume fake splits, out-of-order volumes, and edge-atomic violations.
3. Read-only real-corpus verification against `out/coral_nexus/n4-examples/attempt-v4-27-r2` and ALL
   review counterexamples from `out/coral_nexus/V4-review-a445c91-7n9h2p_v/sql_mutants.json` on
   isolated `tmp_path` copies: `cu_n4_pow/dual`, `cu_n4_matmul/dual`, N1 (`triple_lmd_n1/full_pool`),
   cancel with R29 pre-reset retires (`cancel_reset_reuse_n1/active_mac`), and real multi-volume
   (`profile/dense_steady/N4_dual_interleaved/cold/rep1`).
"""

from __future__ import annotations

import copy
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from hardware.coral_nexus.verification.checkers.cu_v4_derived_trace import (
  DEFAULT_OBJDUMP_BIN,
  DEFAULT_TRACE_PROCESSOR_BIN,
  build_elf_index,
  detect_capture_profile,
  emit_perfetto_traces,
  extract_raw_capture_facts,
  generate_and_verify_disasm,
  run_perfetto_sql_audit,
)
from hardware.coral_nexus.verification.unit.cu.run_v4_archive import (
  _extract_run_bookmarks,
  build_official_run_roster,
)

_REPO_ROOT = Path(__file__).resolve().parents[2]
_REAL_ARCHIVE_ROOT = _REPO_ROOT / "out/coral_nexus/n4-examples/attempt-v4-27-r2"
_SQL_MUTANTS_PATH = _REPO_ROOT / "out/coral_nexus/V4-review-a445c91-7n9h2p_v/sql_mutants.json"
_TP_BIN = DEFAULT_TRACE_PROCESSOR_BIN
_OBJDUMP_BIN = (
  _REAL_ARCHIVE_ROOT / "tools/llvm-objdump"
  if (_REAL_ARCHIVE_ROOT / "tools/llvm-objdump").is_file()
  else DEFAULT_OBJDUMP_BIN
)


def _require_pinned_tp() -> Path:
  if not _TP_BIN.is_file():
    pytest.skip(f"pinned trace_processor_shell not found: {_TP_BIN}")
  return _TP_BIN


def _require_real_corpus() -> tuple[Path, Path]:
  tp = _require_pinned_tp()
  if not (_REAL_ARCHIVE_ROOT / "derived/index.json").is_file():
    pytest.skip(f"read-only archive not present: {_REAL_ARCHIVE_ROOT}")
  return _REAL_ARCHIVE_ROOT, tp


def _make_rich_synthetic_facts() -> tuple[dict[str, Any], list[dict[str, Any]]]:
  """Compact facts exercising EVERY event category, R29 provenance, and 64-bit lossless values."""
  run_id = "r22_synth_rich_run"
  big_op_seq = 9007199254740993  # 2**53 + 1: float64 would silently corrupt to 9007199254740992!
  big_gen = (1 << 63) + 7  # > 2**63: requires lossless string owner representation
  scope = f"{run_id}|tile=0|owner=ctx0_gen{big_gen}|phase=3|inst=0"
  agg_lmd: dict[tuple[int, int, str, int], dict[str, Any]] = {
    (20, 0, "CU.L", 2): {
      "name": "CU.L",
      "edge": 20,
      "instance": 0,
      "scope_key": scope,
      "block": 2,
      "chain": 2,
      "owner": f"ctx0_gen{big_gen}",
      "phase_generation": 3,
      "operand_group": 1,
      "group_generation": "0x8000000000000001",
      "word_count": 4,
      "raw_file": "probe/stall_and_am.jsonl",
      "raw_lines": [101, 102],
    },
    (20, 0, "CU.M", 1): {
      "name": "CU.M",
      "edge": 20,
      "instance": 0,
      "scope_key": scope,
      "block": 1,
      "chain": 1,
      "owner": f"ctx0_gen{big_gen}",
      "phase_generation": 3,
      "am_bank": 1,
      "source_kind": "vrf_mac",
      "effective_work": 32,
      "pe_beats": 2,
      "active_mask_hex": "0xffffffffffffffff",
      "raw_file": "probe/stall_and_am.jsonl",
      "raw_lines": [163, 164],
    },
    (20, 0, "CU.D", 0): {
      "name": "CU.D",
      "edge": 20,
      "instance": 0,
      "scope_key": scope,
      "block": 0,
      "chain": 0,
      "owner": f"ctx0_gen{big_gen}",
      "phase_generation": 3,
      "am_bank": 0,
      "drain_words": 8,
      "raw_file": "probe/stall_and_am.jsonl",
      "raw_lines": [210],
    },
  }
  facts: dict[str, Any] = {
    "run_id": run_id,
    "instances": 2,
    "last_edge": 60,
    "grants": [
      {"owner": (0, big_gen), "t_open": 5, "t_rel": 45, "grant_mask": 0x1, "phase_generation": 3},
      {"owner": (1, 2), "t_open": 10, "t_rel": 40, "grant_mask": 0x2, "phase_generation": 4},
    ],
    "w1_dut_events": [
      {
        "edge": 5,
        "event_kind": "tile_phase_open",
        "owner": (0, big_gen),
        "phase_grant_mask": 0x1,
        "phase_generation": 3,
        "last_use_locked": 0,
      },
      {
        "edge": 45,
        "event_kind": "tile_matrix_last_use_commit",
        "owner": (0, big_gen),
        "phase_grant_mask": 0x1,
        "phase_generation": 3,
        "last_use_locked": 1,
      },
    ],
    "w1_counters": [
      {"edge": 5, "reserved_pairs": 1, "free_pairs": 1, "reserved_terminals": 6, "free_terminals": 6},
      {"edge": 45, "reserved_pairs": 0, "free_pairs": 2, "reserved_terminals": 4, "free_terminals": 8},
    ],
    "boundary_events": [
      {
        "edge": 2,
        "type": "TASK_PLAN",
        "fields": {},
        "msg_index": 1,
        "owner": f"ctx0_gen{big_gen}",
        "dispatch_ordinal": 0,
      },
      {
        "edge": 55,
        "type": "PHASE_SIGNAL",
        "fields": {"direction": "output_ready"},
        "msg_index": 12,
        "owner": f"ctx0_gen{big_gen}",
        "dispatch_ordinal": 0,
      },
    ],
    "cancel_anchors": {"cancel_wire": 30, "reset_phases": {"FREEZE_ISSUE": 31, "DRAIN": 35}},
    "uce_issues_by_ctx": {
      0: [{"edge": 6, "gen": big_gen, "op_seq": big_op_seq, "pc_hex": "0x40", "word_hex": "0x7d405073"}],
      1: [{"edge": 11, "gen": 2, "op_seq": 7, "pc_hex": "0x1004", "word_hex": "0x00000013"}],
    },
    "uce_returns_by_ctx": {
      0: [
        {
          "edge": 14,
          "gen": big_gen,
          "op_seq": big_op_seq,
          "parent_tag": "0x8a08a",
          "return_source": "rvv_pu",
        }
      ]
    },
    "uce_stall_spans_by_ctx": {
      0: [{"start": 8, "end": 18, "gen": big_gen, "op_seq": big_op_seq, "pc_hex": "0x44"}]
    },
    "retires_by_ctx": {
      0: [
        {
          "edge": 9,
          "gen": big_gen,
          "op_seq": big_op_seq,
          "pc_hex": "0x40",
          "word_hex": "0x7d405073",
          "source": "uce_issue.retire_pre_reset",
          "generation_phase": "pre_reset_gen1",
          "raw_line": 10,
          "uce_raw_line": 10,
        }
      ]
    },
    "e2_events": [
      {
        "edge": 12,
        "ctx_slot": 0,
        "owner": (0, big_gen),
        "tag": 0x1E01E,
        "pc": 0x40,
        "source": "edges.frontend.e2+uce_issue.e2_accept",
        "op_seq": big_op_seq,
        "word_hex": "0x43e06057",
        "operation": 0,
        "instance_mask": 0x1,
        "am_bank": 1,
        "uce_raw_line": 77,
        "edges_raw_line": 512,
      }
    ],
    "agg_lmd": agg_lmd,
    "diag_zero_events": [{"edge": 25, "instance": 0, "sdk": "diag_zero_or_cancel", "raw_line": 300}],
    "stall_spans_by_inst": {0: [(15, 28, "bank_conflict,vrf_or_lsu_wait")]},
    "w4_spans": [
      {
        "owner": (0, big_gen),
        "channel": "scalar",
        "is_write": False,
        "start": 10,
        "end": 18,
        "addr_hex": "0x10000",
        "byte_enable_hex": "0x0",
        "byte_mask_hex": "0x3",
        "producer_kind": "external_move",
        "bank": 0,
        "bank_addr_hex": "0x800",
        "bank_read_deliver_edge": 13,
      },
      {
        "owner": (0, big_gen),
        "channel": "scalar",
        "is_write": True,
        "start": 21,
        "end": 29,
        "addr_hex": "0x10800",
        "byte_enable_hex": "0xf",
        "byte_mask_hex": "0xf",
        "producer_kind": "",
        "bank": 1,
        "bank_addr_hex": "0x880",
        "bank_write_edge": 23,
        "store_visible_edge": 26,
      },
    ],
    "rvv_spans": [
      {
        "ctx_slot": 0,
        "ctx_generation": big_gen,
        "op_seq": big_op_seq,
        "uop_type": 1,
        "start": 16,
        "end": 26,
        "unit": 0,
        "abm_hex": "0xffffffff",
      }
    ],
    "mfe_events": [
      {
        "edge": 50,
        "owner": (0, big_gen),
        "event_kind": "remote_write_ack",
        "direction": "outbound",
        "txn_id": "0xffffffffffffff01",
        "byte_length": 1024,
        "frame_offset": 0x1000,
      },
      {
        "edge": 52,
        "owner": (0, big_gen),
        "event_kind": "wait_release",
        "direction": "control",
        "txn_id": "0xffffffffffffff01",
        "byte_length": 0,
        "frame_offset": 0,
      },
    ],
    "raw_lmd_multiset": [],
    "raw_four_mac_edges": [],
    "raw_triple_lmd": [(scope, 20)],
  }
  bookmarks = [
    {
      "bookmark": "LMD/0",
      "family": "LMD",
      "kind": "positive",
      "edge": 20,
      "summary": 'triple L/M/D "quoted", comma',
      "raw_file": "probe/stall_and_am.jsonl",
      "raw_line": 163,
    }
  ]
  return facts, bookmarks


def _mutate_and_audit(
  tmp_path: Path,
  base_doc: dict[str, Any],
  facts: dict[str, Any],
  bookmarks: list[dict[str, Any]],
  tag: str,
  mut_fn: Callable[[dict[str, Any]], None],
) -> dict[str, Any]:
  doc = copy.deepcopy(base_doc)
  mut_fn(doc)
  p = tmp_path / f"mut_{tag}.perfetto.json"
  p.write_text(json.dumps(doc, separators=(",", ":")), encoding="utf-8")
  return run_perfetto_sql_audit(
    [p], facts, bookmarks, trace_processor_bin=_TP_BIN, require_triple_instances=(0,), include_vme=True
  )


def _find_ev(doc: dict[str, Any], pred: Callable[[dict[str, Any]], bool]) -> dict[str, Any]:
  hits = [ev for ev in doc["traceEvents"] if pred(ev)]
  assert len(hits) == 1, f"expected 1 matching event, got {len(hits)}"
  return hits[0]


# ---------------------------------------------------------------------------
# 1. Exhaustive per-category & 64-bit lossless synthetic mutant matrix
# ---------------------------------------------------------------------------
def test_r22_full_category_semantic_projection_64bit_and_single_field_mutants(tmp_path: Path) -> None:
  tp_bin = _require_pinned_tp()
  facts, bms = _make_rich_synthetic_facts()
  vols = emit_perfetto_traces(facts, bms, tmp_path, "rich_single", include_vme=True)
  assert len(vols) == 1
  tp = vols[0]["path"]
  sa = run_perfetto_sql_audit(
    [tp], facts, bms, trace_processor_bin=tp_bin, require_triple_instances=(0,), include_vme=True
  )
  assert sa["verdict"] == "PASS", sa["errors"]
  base_doc = json.loads(tp.read_text(encoding="utf-8"))

  def _mut_forge_full_ts(d: dict[str, Any]) -> None:
    ev = _find_ev(d, lambda e: e.get("name") == "UCE.issue" and e.get("ts") == 6)
    ev["ts"] = 7
    ev["args"]["full_ts"] = 6

  def _mut_w4_nested_overlap(d: dict[str, Any]) -> None:
    ev = _find_ev(d, lambda e: e.get("name") == "W4.scalar.W")
    ev["ts"] = 12
    ev["dur"] = 3

  mutants: list[tuple[str, Callable[[dict[str, Any]], None], str]] = [
    # UCE.issue + 64-bit op_seq (> 2^53) + forged full_ts
    (
      "uce_issue_word",
      lambda d: _find_ev(d, lambda e: e.get("name") == "UCE.issue" and e.get("ts") == 6)[
        "args"
      ].__setitem__("word", "0x13"),
      "UCE",
    ),
    (
      "uce_issue_64bit_opseq_lsb",
      lambda d: _find_ev(d, lambda e: e.get("name") == "UCE.issue" and e.get("ts") == 6)[
        "args"
      ].__setitem__("op_seq", 9007199254740992),
      "UCE",
    ),
    ("uce_issue_forged_full_ts", _mut_forge_full_ts, "forged cross-volume metadata"),
    # UCE.return / retire / E2 / stall_l0
    (
      "uce_return_tag",
      lambda d: _find_ev(d, lambda e: e.get("name") == "UCE.return")["args"].__setitem__(
        "tag", "0xdeadbeef"
      ),
      "UCE",
    ),
    (
      "uce_return_source",
      lambda d: _find_ev(d, lambda e: e.get("name") == "UCE.return")["args"].__setitem__(
        "return_source", "vme_rt"
      ),
      "UCE",
    ),
    (
      "uce_retire_source",
      lambda d: _find_ev(d, lambda e: e.get("name") == "UCE.retire")["args"].__setitem__(
        "source", "retirements.jsonl"
      ),
      "UCE",
    ),
    (
      "uce_retire_uce_line",
      lambda d: _find_ev(d, lambda e: e.get("name") == "UCE.retire")["args"].__setitem__(
        "uce_raw_line", 11
      ),
      "UCE",
    ),
    (
      "uce_e2_bank",
      lambda d: _find_ev(d, lambda e: e.get("name") == "UCE.E2")["args"].__setitem__("am_bank", 0),
      "UCE",
    ),
    (
      "uce_e2_edges_line",
      lambda d: _find_ev(d, lambda e: e.get("name") == "UCE.E2")["args"].__setitem__("edges_raw_line", 513),
      "UCE",
    ),
    (
      "uce_stall_pc",
      lambda d: _find_ev(d, lambda e: e.get("name") == "UCE.stall_l0")["args"].__setitem__("pc", "0x48"),
      "UCE",
    ),
    # W4 addr, bank, bank_addr_hex, store_visible_edge, bank_read_deliver_edge, lane overlap
    (
      "w4_addr",
      lambda d: _find_ev(d, lambda e: e.get("name") == "W4.scalar.R")["args"].__setitem__("addr", "0xdead"),
      "W4",
    ),
    (
      "w4_bank",
      lambda d: _find_ev(d, lambda e: e.get("name") == "W4.scalar.W")["args"].__setitem__("bank", 0),
      "W4",
    ),
    (
      "w4_visible_edge",
      lambda d: _find_ev(d, lambda e: e.get("name") == "W4.scalar.W")["args"].__setitem__(
        "store_visible_edge", 1
      ),
      "W4",
    ),
    (
      "w4_deliver_edge",
      lambda d: _find_ev(d, lambda e: e.get("name") == "W4.scalar.R")["args"].__setitem__(
        "bank_read_deliver_edge", 14
      ),
      "W4",
    ),
    (
      "w4_lane_spill_overlap",
      lambda d: _find_ev(d, lambda e: e.get("name") == "W4.scalar.W").__setitem__("ts", 15),
      "slice_spill_overlapping_complete_event",
    ),
    ("w4_lane_nested_overlap", _mut_w4_nested_overlap, "overlapping span"),
    # RVV unit / abm
    (
      "rvv_abm",
      lambda d: _find_ev(d, lambda e: e.get("name") == "RVV.uop1")["args"].__setitem__("abm", "0x0000ffff"),
      "RVV",
    ),
    (
      "rvv_unit",
      lambda d: _find_ev(d, lambda e: e.get("name") == "RVV.uop1")["args"].__setitem__("unit", 1),
      "RVV",
    ),
    # MFE 64-bit txn_id / bytes / frame_offset
    (
      "mfe_64bit_txn_id",
      lambda d: _find_ev(d, lambda e: e.get("name") == "MFE.remote_write_ack")["args"].__setitem__(
        "txn_id", "0xffffffffffffff00"
      ),
      "MFE",
    ),
    (
      "mfe_frame_offset",
      lambda d: _find_ev(d, lambda e: e.get("name") == "MFE.remote_write_ack")["args"].__setitem__(
        "frame_offset", "0x2000"
      ),
      "MFE",
    ),
    # W1 + W1 counter (fractional float + wrong pid)
    (
      "w1_last_use_locked_bool_type",
      lambda d: _find_ev(d, lambda e: e.get("name") == "W1.tile_matrix_last_use_commit")[
        "args"
      ].__setitem__("last_use_locked", True),
      "expected int, got bool",
    ),
    (
      "w1_counter_fractional_val",
      lambda d: _find_ev(d, lambda e: e.get("name") == "W1.pairs" and e.get("ts") == 5)["args"].__setitem__(
        "reserved_pairs", 1.5
      ),
      "non-integer counter",
    ),
    (
      "w1_counter_wrong_pid",
      lambda d: _find_ev(d, lambda e: e.get("name") == "W1.pairs" and e.get("ts") == 5).__setitem__(
        "pid", 30
      ),
      "W1 counter multiset mismatch",
    ),
    # BND + CANCEL/RESET
    (
      "bnd_direction",
      lambda d: _find_ev(d, lambda e: e.get("name") == "BND.PHASE_SIGNAL")["args"].__setitem__(
        "direction", "input_released"
      ),
      "BND",
    ),
    (
      "cancel_edge_shift",
      lambda d: _find_ev(d, lambda e: e.get("name") == "CANCEL.cancel_wire").__setitem__("ts", 31),
      "CANCEL_RESET",
    ),
    (
      "reset_phase_drop",
      lambda d: d["traceEvents"].remove(_find_ev(d, lambda e: e.get("name") == "RESET.DRAIN")),
      "CANCEL_RESET",
    ),
    # CU.L / CU.M / CU.D full 64-bit masks, group_generation, raw_lines, raw_file, type confusion
    (
      "cu_l_64bit_group_gen",
      lambda d: _find_ev(d, lambda e: e.get("name") == "CU.L")["args"].__setitem__(
        "group_generation", "0x8000000000000000"
      ),
      "VME_LMD",
    ),
    (
      "cu_m_64bit_mask_1bit_flip",
      lambda d: _find_ev(d, lambda e: e.get("name") == "CU.M")["args"].__setitem__(
        "active_mask_hex", "0xfffffffffffffffe"
      ),
      "VME_LMD",
    ),
    (
      "cu_m_mask_zero",
      lambda d: _find_ev(d, lambda e: e.get("name") == "CU.M")["args"].__setitem__(
        "active_mask_hex", "0x0"
      ),
      "invalid effective_work",
    ),
    (
      "cu_m_raw_lines",
      lambda d: _find_ev(d, lambda e: e.get("name") == "CU.M")["args"].__setitem__("raw_lines", "1"),
      "VME_LMD",
    ),
    (
      "cu_m_raw_file",
      lambda d: _find_ev(d, lambda e: e.get("name") == "CU.M")["args"].__setitem__(
        "raw_file", "other.jsonl"
      ),
      "VME_LMD",
    ),
    (
      "cu_m_chain_type_confusion",
      lambda d: _find_ev(d, lambda e: e.get("name") == "CU.M")["args"].__setitem__("chain", "1"),
      "expected int, got str",
    ),
    (
      "cu_d_drain_words",
      lambda d: _find_ev(d, lambda e: e.get("name") == "CU.D")["args"].__setitem__("drain_words", 7),
      "VME_LMD",
    ),
    # VME lease owner / dur / phase / duplicate-tid track spoof + wait / diag_zero
    (
      "lease_dur",
      lambda d: _find_ev(
        d, lambda e: str(e.get("name", "")).startswith("lease ") and e.get("pid") == 40
      ).__setitem__("dur", 1),
      "VME_lease_wait",
    ),
    (
      "lease_owner",
      lambda d: _find_ev(d, lambda e: str(e.get("name", "")).startswith("lease ") and e.get("pid") == 40)[
        "args"
      ].__setitem__("owner", "ctx1_gen55"),
      "VME_lease_wait",
    ),
    (
      "lease_duplicate_tid_spoof",
      lambda d: d["traceEvents"].extend(
        [
          {"ph": "M", "pid": 40, "tid": 99, "name": "thread_name", "args": {"name": "VME 0 / lease"}},
          {
            "ph": "X",
            "pid": 40,
            "tid": 99,
            "ts": 46,
            "dur": 2,
            "name": "lease ctx1_gen2 p9",
            "args": {"instance": 0, "owner": "ctx1_gen2", "phase": 9},
          },
        ]
      ),
      "duplicate_track_id_for_name",
    ),
    (
      "wait_stall_bits",
      lambda d: _find_ev(d, lambda e: str(e.get("name", "")).startswith("wait:"))["args"].__setitem__(
        "stall_bits", "bank_conflict"
      ),
      "wait slice name",
    ),
    (
      "diag_zero_raw_line",
      lambda d: _find_ev(d, lambda e: e.get("name") == "CU.diag_zero_or_cancel")["args"].__setitem__(
        "raw_line", 301
      ),
      "VME_lease_wait",
    ),
    # Bookmark args & extra arg & fractional ts
    (
      "bookmark_summary",
      lambda d: _find_ev(d, lambda e: e.get("name") == "LMD/0")["args"].__setitem__("summary", "forged"),
      "Bookmarks",
    ),
    (
      "bookmark_extra_arg",
      lambda d: _find_ev(d, lambda e: e.get("name") == "LMD/0")["args"].__setitem__("extra", 1),
      "unexpected extra arg",
    ),
    (
      "fractional_ts",
      lambda d: _find_ev(d, lambda e: e.get("name") == "CU.D").__setitem__("ts", 20.5),
      "non-cycle-aligned",
    ),
  ]

  for tag, mut_fn, expect_sub in mutants:
    res = _mutate_and_audit(tmp_path, base_doc, facts, bms, tag, mut_fn)
    assert res["verdict"] == "FAIL", f"mutant {tag!r} unexpectedly PASSED!"
    joined = " | ".join(res["errors"])
    assert expect_sub in joined, f"mutant {tag!r}: expected {expect_sub!r} in {joined!r}"


# ---------------------------------------------------------------------------
# 2. Genuine multi-volume (3+ sparse volumes) continuation & tamper matrix
# ---------------------------------------------------------------------------
def test_r22_multivolume_gapless_continuations_and_split_tamper_matrix(tmp_path: Path) -> None:
  tp_bin = _require_pinned_tp()
  facts, bms = _make_rich_synthetic_facts()
  # Tiny max_events_per_volume=4 forces >= 4 sparse volumes where lease, wait, W4, RVV, UCE.stall_l0
  # ALL cross multiple volume boundaries (including 3+ volumes for lease & wait)!
  vols = emit_perfetto_traces(
    facts, bms, tmp_path / "mv", "rich_mv", include_vme=True, max_events_per_volume=4
  )
  vol_paths = [v["path"] for v in vols]
  assert len(vol_paths) >= 4
  sa_ok = run_perfetto_sql_audit(
    vol_paths, facts, bms, trace_processor_bin=tp_bin, require_triple_instances=(0,), include_vme=True
  )
  assert sa_ok["verdict"] == "PASS", sa_ok["errors"]
  assert sa_ok["category_counts"].get("continuations", 0) >= 6

  base_docs = [json.loads(p.read_text(encoding="utf-8")) for p in vol_paths]

  def _run_mv_mut(tag: str, mut_fn: Callable[[list[dict[str, Any]]], None]) -> dict[str, Any]:
    docs = copy.deepcopy(base_docs)
    mut_fn(docs)
    mdir = tmp_path / f"mv_mut_{tag}"
    mdir.mkdir()
    mpaths: list[Path] = []
    for idx, d in enumerate(docs):
      mp = mdir / f"part{idx:03d}.perfetto.json"
      mp.write_text(json.dumps(d, separators=(",", ":")), encoding="utf-8")
      mpaths.append(mp)
    return run_perfetto_sql_audit(
      mpaths, facts, bms, trace_processor_bin=tp_bin, require_triple_instances=(0,), include_vme=True
    )

  # Find the first volume containing the clipped origin of VME 0 lease (pid=40, tid=0)
  v_orig = next(
    i
    for i, d in enumerate(base_docs)
    if any(
      e.get("pid") == 40
      and str(e.get("name", "")).startswith("lease ")
      and e.get("args", {}).get("clipped_end") == 1
      and not e.get("args", {}).get("continuation")
      for e in d["traceEvents"]
    )
  )
  v_next = v_orig + 1

  def _find_lease(doc: dict[str, Any]) -> dict[str, Any]:
    return _find_ev(doc, lambda e: e.get("pid") == 40 and str(e.get("name", "")).startswith("lease "))

  # 1. Gap between v_orig and v_next (shorten origin dur by 1) -> FAIL
  r_gap = _run_mv_mut(
    "gap", lambda ds: _find_lease(ds[v_orig]).__setitem__("dur", _find_lease(ds[v_orig])["dur"] - 1)
  )
  assert r_gap["verdict"] == "FAIL" and any("cross-volume" in e for e in r_gap["errors"]), r_gap["errors"]

  # 2. Overlap between v_orig and v_next (extend origin dur by 1) -> FAIL
  r_ovl = _run_mv_mut(
    "overlap", lambda ds: _find_lease(ds[v_orig]).__setitem__("dur", _find_lease(ds[v_orig])["dur"] + 1)
  )
  assert r_ovl["verdict"] == "FAIL" and any(
    "overflow" in e or "cross-volume" in e for e in r_ovl["errors"]
  ), r_ovl["errors"]

  # 3. Drop continuation in v_next (unclosed origin / skipped middle volume!) -> FAIL
  r_drop = _run_mv_mut("drop_cont", lambda ds: ds[v_next]["traceEvents"].remove(_find_lease(ds[v_next])))
  assert r_drop["verdict"] == "FAIL" and any("cross-volume" in e for e in r_drop["errors"]), r_drop[
    "errors"
  ]

  # 4. Orphan continuation (drop origin in v_orig) -> FAIL
  r_orph = _run_mv_mut("orphan_cont", lambda ds: ds[v_orig]["traceEvents"].remove(_find_lease(ds[v_orig])))
  assert r_orph["verdict"] == "FAIL" and any("orphan continuation" in e for e in r_orph["errors"]), r_orph[
    "errors"
  ]

  # 5. Tamper owner ONLY on continuation in v_next -> FAIL
  r_cow = _run_mv_mut(
    "cont_owner", lambda ds: _find_lease(ds[v_next])["args"].__setitem__("owner", "ctx1_gen2")
  )
  assert r_cow["verdict"] == "FAIL" and any(
    "cross-volume" in e or "lease slice name" in e for e in r_cow["errors"]
  ), r_cow["errors"]

  # 6. Duplicate continuation in v_next -> FAIL
  def _dup_cont(ds: list[dict[str, Any]]) -> None:
    ds[v_next]["traceEvents"].append(copy.deepcopy(_find_lease(ds[v_next])))

  r_dup = _run_mv_mut("dup_cont", _dup_cont)
  assert r_dup["verdict"] == "FAIL", r_dup["errors"]

  # 7. Forged full_ts on an instant UCE.issue inside a multi-volume trace -> FAIL
  def _forge_mv_instant(ds: list[dict[str, Any]]) -> None:
    for d in ds:
      for e in d["traceEvents"]:
        if e.get("name") == "UCE.issue" and e.get("ts") == 6:
          e["ts"] = 7
          e["args"]["full_ts"] = 6
          return

  r_fi = _run_mv_mut("forge_mv_instant", _forge_mv_instant)
  assert r_fi["verdict"] == "FAIL" and any("cross-volume" in e for e in r_fi["errors"]), r_fi["errors"]

  # 8. Out-of-order volumes -> FAIL
  r_ooo = run_perfetto_sql_audit(
    list(reversed(vol_paths)),
    facts,
    bms,
    trace_processor_bin=tp_bin,
    require_triple_instances=(0,),
    include_vme=True,
  )
  assert r_ooo["verdict"] == "FAIL" and any("edge-atomic split violated" in e for e in r_ooo["errors"])

  # 9. Duplicated volume list -> FAIL
  r_dvol = run_perfetto_sql_audit(
    [vol_paths[0], vol_paths[0]], facts, bms, trace_processor_bin=tp_bin, include_vme=True
  )
  assert r_dvol["verdict"] == "FAIL" and any("edge-atomic split violated" in e for e in r_dvol["errors"])


# ---------------------------------------------------------------------------
# 3. Real read-only corpus: ALL sql_mutants.json + N1 + Cancel (R29) + Multi-Vol
# ---------------------------------------------------------------------------
def _derive_real_run(
  root: Path, out_dir: Path, run_id: str, elf_idx: dict[str, Any], dcache: dict[str, dict[str, Any]]
) -> tuple[Any, dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
  roster = {s.run_id: s for s in build_official_run_roster()}
  spec = roster[run_id]
  cap = root / spec.raw_capture_relpath
  prof = detect_capture_profile(cap, elf_idx)
  dinfo = generate_and_verify_disasm(
    cap, prof, out_dir / f"{spec.stem}.disasm.txt", objdump_bin=_OBJDUMP_BIN, disasm_cache=dcache
  )
  facts = extract_raw_capture_facts(cap, prof, dinfo, rel_prefix=spec.raw_capture_relpath)
  bms = _extract_run_bookmarks(spec, facts, None, root)
  vols = emit_perfetto_traces(facts, bms, out_dir, spec.stem, include_vme=prof.has_v4_probes)
  return spec, facts, bms, vols


def test_r22_real_corpus_all_sql_mutants_n1_and_cancel_r29(tmp_path: Path) -> None:
  root, tp_bin = _require_real_corpus()
  assert _SQL_MUTANTS_PATH.is_file(), f"missing review counterexamples: {_SQL_MUTANTS_PATH}"
  sql_mutants: dict[str, dict[str, Any]] = json.loads(_SQL_MUTANTS_PATH.read_text(encoding="utf-8"))
  elf_idx = build_elf_index([root / "v4_25/packages", root / "v4_25/architecture", root / "v4_26/packages"])
  dcache: dict[str, dict[str, Any]] = {}

  # A. Every review counterexample in sql_mutants.json (cu_n4_pow/dual + cu_n4_matmul/dual)
  for rid in ("cu_n4_pow/dual", "cu_n4_matmul/dual"):
    spec, facts, bms, vols = _derive_real_run(root, tmp_path / rid.replace("/", "_"), rid, elf_idx, dcache)
    assert len(vols) == 1
    pristine_sa = run_perfetto_sql_audit(
      [vols[0]["path"]],
      facts,
      bms,
      trace_processor_bin=tp_bin,
      require_four_mac=spec.require_four_mac,
      require_triple_instances=spec.require_triple_instances,
      include_vme=True,
    )
    assert pristine_sa["verdict"] == "PASS", f"{rid} pristine failed: {pristine_sa['errors']}"
    base_doc = json.loads(vols[0]["path"].read_text(encoding="utf-8"))

    for mut_name, mut_spec in sorted(sql_mutants[rid].items()):
      if mut_name == "pristine":
        continue
      before_ev = mut_spec["before"]
      after_ev = mut_spec["after"]
      mut_doc = copy.deepcopy(base_doc)
      replaced = 0
      for idx, ev in enumerate(mut_doc["traceEvents"]):
        if ev == before_ev:
          mut_doc["traceEvents"][idx] = copy.deepcopy(after_ev)
          replaced += 1
          break
      assert replaced == 1, f"{rid}/{mut_name}: before event not found in freshly derived trace"
      mp = tmp_path / f"{rid.replace('/', '_')}_{mut_name}.perfetto.json"
      mp.write_text(json.dumps(mut_doc, separators=(",", ":")), encoding="utf-8")
      mut_sa = run_perfetto_sql_audit([mp], facts, bms, trace_processor_bin=tp_bin, include_vme=True)
      assert mut_sa["verdict"] == "FAIL", f"review mutant {rid}/{mut_name} escaped R22 SQL audit!"

  # B. Real N1 with R29 E2 (`triple_lmd_n1/full_pool`) + targeted E2 tamper
  spec_n1, facts_n1, bms_n1, vols_n1 = _derive_real_run(
    root, tmp_path / "n1", "triple_lmd_n1/full_pool", elf_idx, dcache
  )
  sa_n1 = run_perfetto_sql_audit(
    [v["path"] for v in vols_n1],
    facts_n1,
    bms_n1,
    trace_processor_bin=tp_bin,
    require_triple_instances=spec_n1.require_triple_instances,
    include_vme=True,
  )
  assert sa_n1["verdict"] == "PASS" and sa_n1["q3_triple_lmd_count"] == 6, sa_n1["errors"]
  doc_n1 = json.loads(vols_n1[0]["path"].read_text(encoding="utf-8"))
  e2_hit = next(e for e in doc_n1["traceEvents"] if e.get("name") == "UCE.E2" and e.get("ts") == 2703)
  e2_hit["args"]["uce_raw_line"] = 1
  mp_n1 = tmp_path / "n1_bad_e2.perfetto.json"
  mp_n1.write_text(json.dumps(doc_n1, separators=(",", ":")), encoding="utf-8")
  sa_n1_bad = run_perfetto_sql_audit(
    [mp_n1], facts_n1, bms_n1, trace_processor_bin=tp_bin, require_triple_instances=(0,), include_vme=True
  )
  assert sa_n1_bad["verdict"] == "FAIL"

  # C. Real Cancel with R29 pre-reset retires + CANCEL/RESET (`cancel_reset_reuse_n1/active_mac`)
  _spec_c, facts_c, bms_c, vols_c = _derive_real_run(
    root, tmp_path / "cancel_n1", "cancel_reset_reuse_n1/active_mac", elf_idx, dcache
  )
  sa_c = run_perfetto_sql_audit(
    [v["path"] for v in vols_c], facts_c, bms_c, trace_processor_bin=tp_bin, include_vme=True
  )
  assert sa_c["verdict"] == "PASS", sa_c["errors"]
  assert sa_c["category_counts"].get("CANCEL_RESET", 0) == 15
  base_c = json.loads(vols_c[0]["path"].read_text(encoding="utf-8"))

  # Tamper pre-reset Gen-1 retire word at ts=1775 -> FAIL
  doc_c1 = copy.deepcopy(base_c)
  pre_ret = next(
    e
    for e in doc_c1["traceEvents"]
    if e.get("name") == "UCE.retire"
    and e.get("ts") == 1775
    and e.get("args", {}).get("generation_phase") == "pre_reset_gen1"
  )
  pre_ret["args"]["word"] = "0x13"
  mp_c1 = tmp_path / "cancel_bad_preret.perfetto.json"
  mp_c1.write_text(json.dumps(doc_c1, separators=(",", ":")), encoding="utf-8")
  assert run_perfetto_sql_audit([mp_c1], facts_c, bms_c, trace_processor_bin=tp_bin)["verdict"] == "FAIL"

  # Tamper CANCEL.cancel_wire edge -> FAIL
  doc_c2 = copy.deepcopy(base_c)
  cw_ev = next(e for e in doc_c2["traceEvents"] if e.get("name") == "CANCEL.cancel_wire")
  cw_ev["ts"] = int(cw_ev["ts"]) + 1
  mp_c2 = tmp_path / "cancel_bad_anchor.perfetto.json"
  mp_c2.write_text(json.dumps(doc_c2, separators=(",", ":")), encoding="utf-8")
  assert run_perfetto_sql_audit([mp_c2], facts_c, bms_c, trace_processor_bin=tp_bin)["verdict"] == "FAIL"


def test_r22_real_multivolume_profile_pristine_and_continuation_tampers(tmp_path: Path) -> None:
  """Real 2-volume profile trace (~288k slices): pristine PASS + continuation gap & owner tamper FAIL."""
  root, tp_bin = _require_real_corpus()
  elf_idx = build_elf_index([root / "v4_25/packages", root / "v4_26/packages"])
  dcache: dict[str, dict[str, Any]] = {}
  rid = "profile/dense_steady/N4_dual_interleaved/cold/rep1"
  _spec, facts, bms, vols = _derive_real_run(root, tmp_path / "mv_real", rid, elf_idx, dcache)
  vol_paths = [v["path"] for v in vols]
  assert len(vol_paths) == 2

  sa_ok = run_perfetto_sql_audit(vol_paths, facts, bms, trace_processor_bin=tp_bin, include_vme=True)
  assert sa_ok["verdict"] == "PASS", sa_ok["errors"]
  assert sa_ok["category_counts"].get("continuations", 0) >= 4

  # Tamper continuation in part001: shift ts forward by 1 (1-cycle gap!) -> FAIL
  p1_doc = json.loads(vol_paths[1].read_text(encoding="utf-8"))
  cont_ev = next(e for e in p1_doc["traceEvents"] if e.get("args", {}).get("continuation") == 1)
  cont_ev["ts"] = int(cont_ev["ts"]) + 1
  cont_ev["dur"] = int(cont_ev["dur"]) - 1
  p1_gap = tmp_path / "part001_gap.perfetto.json"
  p1_gap.write_text(json.dumps(p1_doc, separators=(",", ":")), encoding="utf-8")
  sa_gap = run_perfetto_sql_audit(
    [vol_paths[0], p1_gap], facts, bms, trace_processor_bin=tp_bin, include_vme=True
  )
  assert sa_gap["verdict"] == "FAIL" and any("cross-volume" in e for e in sa_gap["errors"]), sa_gap[
    "errors"
  ]

  # Tamper continuation owner ONLY in part001 -> FAIL
  p1_doc2 = json.loads(vol_paths[1].read_text(encoding="utf-8"))
  cont_ev2 = next(e for e in p1_doc2["traceEvents"] if e.get("args", {}).get("continuation") == 1)
  cont_ev2["args"]["owner"] = "ctx1_gen999"
  p1_ow = tmp_path / "part001_owner.perfetto.json"
  p1_ow.write_text(json.dumps(p1_doc2, separators=(",", ":")), encoding="utf-8")
  sa_ow = run_perfetto_sql_audit(
    [vol_paths[0], p1_ow], facts, bms, trace_processor_bin=tp_bin, include_vme=True
  )
  assert sa_ow["verdict"] == "FAIL", sa_ow["errors"]
