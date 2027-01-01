"""Generation-side unit tests for V4-27/r6 bookmark defects D1, D2, D3, N1, and README surface.

Covers:
1. D1 whole-task hold dual bookmarks (`LAST_USE_WHOLE_TASK_CONTROL*` + `LAST_USE_WHOLE_TASK_PEER_OPEN*`):
   end-to-end streaming extraction (plaintext ctx-swap & gzip same-ctx multi-gen), Perfetto/trace.txt
   alignment, exact schema (no extra fields), and rejections for early MATRIX_LAST_USE, premature quota
   drop, sneak tile_phase_open, premature peer admission, wrong ticket/frame_generation, unadmitted
   TaskKey/owner, missing W1/admission facts, 3-task ambiguity, and the old end-of-run-only bug.
2. D2 `END_SCOPE` / `END_SCOPE_HELD` strict raw `edges.jsonl` C0 binding:
   end-to-end streaming extraction with swapped `peer_delayed_ctx=0`, swapped `instance=3`, non-fixed
   `phase=13`, `op_seq=912`, `chains[1]` (`line_index=1`), single-owner `END_SCOPE_HELD` on `ctx1`,
   Perfetto/trace.txt alignment, non-retirement wording, and rejections for missing/corrupt
   `case_index.json`, missing C0, missing `op_seq`/`phase_generation`, unadmitted owner, grant/instance
   mismatch (old `inst=0` bug cannot pass), and multi-owner/same-edge ambiguity.
3. D3 fallback removal & N1 honest late-echo wording:
   strict `_load_pipe_ctrl_meta`, `ctrl_c` no arbitrary `CU.D` fallback, `ctrl_f` no cross-ctx fallback
   and `OUTPUT_READY > remote_ack`, `cancel_anchors` no default-to-1 fallback and full causal order,
   and explicit `services.json` aggregate summary wording for N1 (never claiming per-packet raw probes).
4. User surface (`_render_derived_readme`):
   exports both whole-task dual anchors, all four END instances/tracks/phases/op_seqs, and honest N1
   wording dynamically from real bookmarks.
5. Read-only generation alignment smoke check on `attempt-v4-27-r5` raw captures when present on disk
   (generation-side alignment only; does NOT claim consumer/offline verifier self-signoff).
"""

from __future__ import annotations

import copy
import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest

from hardware.coral_nexus.verification.checkers.cu_v4_derived_trace import (
  DEFAULT_OBJDUMP_BIN,
  DerivedTraceError,
  build_elf_index,
  detect_capture_profile,
  emit_perfetto_traces,
  extract_raw_capture_facts,
  generate_and_verify_disasm,
  sha256_file,
  write_trace_txt,
)
from hardware.coral_nexus.verification.unit.cu.run_v4_archive import (
  DerivedRunSpec,
  _extract_run_bookmarks,
  _render_derived_readme,
  build_official_run_roster,
)
from pipeline_validator.tests.test_cu_v4_derived_and_archive import (
  _NOP_WORD,
  _RET_WORD,
  _make_minimal_elf32,
  _make_objdump_shim,
  _write_formal_synthetic_boundary,
  _write_jsonl,
)

_REPO_ROOT = Path(__file__).resolve().parents[2]
_R5_ARCHIVE_ROOT = _REPO_ROOT / "out/coral_nexus/n4-examples/attempt-v4-27-r5"
_SHA_A = "a" * 64
_SHA_B = "b" * 64
_SHA_C = "c" * 64
_STD_BOOKMARK_KEYS = frozenset(
  {
    "bookmark",
    "family",
    "kind",
    "case",
    "mode",
    "run",
    "edge",
    "track",
    "owner",
    "instance",
    "phase",
    "chain",
    "pc",
    "tag",
    "summary",
    "raw_file",
    "compressed",
    "raw_line",
    "line_index",
    "raw_sha256",
  }
)
_STUB_SQL_AUDIT: dict[str, Any] = {
  "verdict": "PASS",
  "q2_four_mac_edges_count": 0,
  "q2_four_mac_sample_edges": [],
  "q3_triple_lmd_count": 0,
  "q3_triple_lmd_instances": [],
  "lmd_multiset_count": 0,
}


def _mk_full_owner(
  ctx: int, gen: int, disp: int, *, tile: int = 0, lg: int = 0, rlg: int = 0, tid: int = 0, ch: int = 0
) -> tuple[int, int, int, int, int, int, int, int]:
  return (tile, ctx, gen, lg, rlg, disp, tid, ch)


def _owner_json(
  f_ow: tuple[int, int, int, int, int, int, int, int], *, hex_gen: bool = False
) -> dict[str, Any]:
  tile, ctx, gen, lg, rlg, disp, tid, ch = f_ow
  return {
    "tile_id": tile,
    "ctx_slot": ctx,
    "ctx_generation": hex(gen) if hex_gen else gen,
    "task_key": {
      "launch_generation": hex(lg) if hex_gen else lg,
      "root_launch_generation": hex(rlg) if hex_gen else rlg,
      "dispatch_ordinal": hex(disp) if hex_gen else disp,
      "task_id": hex(tid) if hex_gen else tid,
      "context_handle": hex(ch) if hex_gen else ch,
    },
  }


def _perfetto_bookmark_markers(vol_path: Path) -> dict[str, dict[str, Any]]:
  doc = json.loads(vol_path.read_text(encoding="utf-8"))
  out: dict[str, dict[str, Any]] = {}
  for ev in doc["traceEvents"]:
    if ev.get("ph") == "i" and ev.get("s") == "g" and ev.get("pid") == 10 and ev.get("tid") == 0:
      out[str(ev["name"])] = ev
  return out


def _setup_synthetic_packages(arch_root: Path, *, dual_slot: bool = True) -> dict[str, str]:
  pkg_dir = arch_root / "packages/synth_bm"
  slots = (("A", 0x0), ("B", 0x1000)) if dual_slot else (("A", 0x0),)
  elf_shas: dict[str, str] = {}
  for sl, base in slots:
    sdir = pkg_dir / sl
    sdir.mkdir(parents=True, exist_ok=True)
    ep = sdir / "image.elf"
    ep.write_bytes(_make_minimal_elf32(base, [_NOP_WORD, _RET_WORD]))
    elf_shas[sl] = sha256_file(ep)
  return elf_shas


def _write_synthetic_uce_and_retires(
  passive: Path,
  probe: Path,
  *,
  instances: int,
  tasks: Sequence[tuple[tuple[int, int, int, int, int, int, int, int], int, int]],
  gz: bool = False,
) -> None:
  """Write 1-to-1 matched `retirements.jsonl` and `probe/uce_issue.jsonl(.gz)` for synthetic tasks.

  Each task entry is `(full_owner, retire_edge, pc)`.
  """
  ext = ".gz" if gz else ""
  ret_rows: list[dict[str, Any]] = []
  uce_rows: list[dict[str, Any]] = [{"schema": "cn_cu_v4_uce_issue/v1", "instances": instances}]
  seq = 0
  for f_ow, r_edge, pc in tasks:
    ctx, gen = f_ow[1], f_ow[2]
    ret_rows.append(
      {
        "edge_ordinal": r_edge,
        "lane": 0,
        "tile": 0,
        "words": [ctx, gen, 0, 0, pc, _NOP_WORD, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0],
      }
    )
    ow_j = _owner_json(f_ow, hex_gen=True)
    for stg, e_val in (("issue", r_edge - 1), ("retire", r_edge)):
      uce_rows.append(
        {
          "seq": seq,
          "edge": e_val,
          "stage": stg,
          "lane": 0,
          "owner": ow_j,
          "op_seq": 0,
          "valid_ready": "11",
          "pc": hex(pc),
          "insn_word": hex(_NOP_WORD),
          "parent_tag": None,
          "return_source": None,
        }
      )
      seq += 1
  uce_rows.append({"complete": True, "records": seq})
  _write_jsonl(passive / "retirements.jsonl", ret_rows, gz=False)
  _write_jsonl(probe / f"uce_issue.jsonl{ext}", uce_rows, gz=gz)


def _write_whole_task_capture(
  arch_root: Path,
  cap_rel: str,
  *,
  elf_shas: dict[str, str],
  blocker: tuple[int, int, int, int, int, int, int, int],
  peer: tuple[int, int, int, int, int, int, int, int],
  blocker_pc: int,
  peer_pc: int,
  blocker_retire_edge: int,
  peer_open_edge: int,
  gz: bool = False,
) -> Path:
  cap_dir = arch_root / cap_rel
  passive = cap_dir / "passive"
  probe = passive / "probe"
  probe.mkdir(parents=True, exist_ok=True)
  ext = ".gz" if gz else ""
  last_edge = peer_open_edge + 90

  run_id, _bnd = _write_formal_synthetic_boundary(
    passive,
    elf_shas=elf_shas,
    last_edge=last_edge,
    tasks_spec=[
      {
        "ctx_slot": blocker[1],
        "ctx_generation": blocker[2],
        "dispatch_ordinal": blocker[5],
        "enqueue_edge": 2,
        "commit_edge": 5,
        "final_edge": 20,
        "write_ack_edge": blocker_retire_edge - 8,
        "output_ready_edge": blocker_retire_edge - 4,
        "retire_edge": blocker_retire_edge,
        "done_edge": blocker_retire_edge + 2,
      },
      {
        "ctx_slot": peer[1],
        "ctx_generation": peer[2],
        "dispatch_ordinal": peer[5],
        "enqueue_edge": blocker_retire_edge + 6,
        "commit_edge": blocker_retire_edge + 10,
        "final_edge": blocker_retire_edge + 25,
        "write_ack_edge": peer_open_edge + 45,
        "output_ready_edge": peer_open_edge + 50,
        "retire_edge": peer_open_edge + 58,
        "done_edge": peer_open_edge + 62,
      },
    ],
  )
  (passive / "services.json").write_text(json.dumps({"faults": [], "flags": []}), encoding="utf-8")
  _write_synthetic_uce_and_retires(
    passive,
    probe,
    instances=3,
    tasks=[(blocker, 40, blocker_pc), (peer, peer_open_edge + 10, peer_pc)],
    gz=gz,
  )
  _write_jsonl(
    passive / f"edges.jsonl{ext}",
    [{"schema": "cn_cu_edges/v1", "run_identity_digest": run_id}, {"event": "end", "records": 0}],
    gz=gz,
  )
  _write_jsonl(
    probe / f"stall_and_am.jsonl{ext}",
    [{"schema": "cn_cu_v4_stall_and_am/v1", "instances": 3}, {"complete": True, "records": 0}],
    gz=gz,
  )

  b_ow = _owner_json(blocker, hex_gen=True)
  p_ow = _owner_json(peer, hex_gen=True)
  w1_rows: list[dict[str, Any]] = [
    {"schema": "cn_cu_v4_w1_budget/v1", "instances": 3},
    {
      "seq": 0,
      "edge": None,
      "host_cycle": 10,
      "owner": b_ow,
      "event_kind": "group_plan",
      "ticket_key": "0x1",
      "reserved_pairs": 0,
      "free_pairs": 3,
      "reserved_terminals": 0,
      "free_terminals": 14,
      "phase_grant_mask": "0x0",
      "last_use_locked": 0,
    },
    {
      "seq": 1,
      "edge": None,
      "host_cycle": 15,
      "owner": p_ow,
      "event_kind": "group_plan",
      "ticket_key": "0x2",
      "reserved_pairs": 2,
      "free_pairs": 1,
      "reserved_terminals": 8,
      "free_terminals": 6,
      "phase_grant_mask": "0x0",
      "last_use_locked": 0,
    },
    {
      "seq": 2,
      "edge": None,
      "host_cycle": 20,
      "owner": b_ow,
      "event_kind": "group_admit",
      "ticket_key": "0x1",
      "reserved_pairs": 2,
      "free_pairs": 1,
      "reserved_terminals": 8,
      "free_terminals": 6,
      "phase_grant_mask": "0x0",
      "last_use_locked": 0,
    },
    {
      "seq": 3,
      "edge": 26,
      "owner": b_ow,
      "event_kind": "tile_prog_residency",
      "ticket_key": "0x101",
      "reserved_pairs": 0,
      "free_pairs": 3,
      "reserved_terminals": 0,
      "free_terminals": 14,
      "phase_grant_mask": "0x0",
      "last_use_locked": 0,
    },
    {
      "seq": 4,
      "edge": 30,
      "owner": b_ow,
      "event_kind": "tile_phase_open",
      "ticket_key": "0x3",
      "reserved_pairs": 2,
      "free_pairs": 1,
      "reserved_terminals": 8,
      "free_terminals": 6,
      "phase_grant_mask": "0x3",
      "last_use_locked": 0,
    },
    {
      "seq": 5,
      "edge": 60,
      "owner": b_ow,
      "event_kind": "tile_phase_release",
      "ticket_key": "0x0",
      "reserved_pairs": 2,
      "free_pairs": 1,
      "reserved_terminals": 8,
      "free_terminals": 6,
      "phase_grant_mask": "0x3",
      "last_use_locked": 0,
    },
    {
      "seq": 6,
      "edge": blocker_retire_edge - 12,
      "owner": b_ow,
      "event_kind": "tile_t2g_evt",
      "ticket_key": "0x0",
      "reserved_pairs": 2,
      "free_pairs": 1,
      "reserved_terminals": 8,
      "free_terminals": 6,
      "phase_grant_mask": "0x0",
      "last_use_locked": 0,
    },
    {
      "seq": 7,
      "edge": blocker_retire_edge,
      "owner": b_ow,
      "event_kind": "tile_retire",
      "ticket_key": "0x1",
      "reserved_pairs": 0,
      "free_pairs": 3,
      "reserved_terminals": 0,
      "free_terminals": 14,
      "phase_grant_mask": "0x0",
      "last_use_locked": 0,
    },
    {
      "seq": 8,
      "edge": None,
      "host_cycle": 120,
      "owner": b_ow,
      "event_kind": "group_retire",
      "ticket_key": "0x1",
      "reserved_pairs": 2,
      "free_pairs": 1,
      "reserved_terminals": 8,
      "free_terminals": 6,
      "phase_grant_mask": "0x0",
      "last_use_locked": 0,
    },
    {
      "seq": 9,
      "edge": None,
      "host_cycle": 125,
      "owner": p_ow,
      "event_kind": "group_rollback",
      "ticket_key": "0x2",
      "reserved_pairs": 2,
      "free_pairs": 1,
      "reserved_terminals": 8,
      "free_terminals": 6,
      "phase_grant_mask": "0x0",
      "last_use_locked": 0,
    },
    {
      "seq": 10,
      "edge": None,
      "host_cycle": 130,
      "owner": p_ow,
      "event_kind": "group_plan",
      "ticket_key": "0x3",
      "reserved_pairs": 0,
      "free_pairs": 3,
      "reserved_terminals": 0,
      "free_terminals": 14,
      "phase_grant_mask": "0x0",
      "last_use_locked": 0,
    },
    {
      "seq": 11,
      "edge": None,
      "host_cycle": 140,
      "owner": p_ow,
      "event_kind": "group_admit",
      "ticket_key": "0x3",
      "reserved_pairs": 2,
      "free_pairs": 1,
      "reserved_terminals": 8,
      "free_terminals": 6,
      "phase_grant_mask": "0x0",
      "last_use_locked": 0,
    },
    {
      "seq": 12,
      "edge": peer_open_edge,
      "owner": p_ow,
      "event_kind": "tile_phase_open",
      "ticket_key": "0x9",
      "reserved_pairs": 2,
      "free_pairs": 1,
      "reserved_terminals": 8,
      "free_terminals": 6,
      "phase_grant_mask": "0x3",
      "last_use_locked": 0,
    },
    {
      "seq": 13,
      "edge": peer_open_edge + 28,
      "owner": p_ow,
      "event_kind": "tile_phase_release",
      "ticket_key": "0x0",
      "reserved_pairs": 2,
      "free_pairs": 1,
      "reserved_terminals": 8,
      "free_terminals": 6,
      "phase_grant_mask": "0x3",
      "last_use_locked": 0,
    },
    {
      "seq": 14,
      "edge": peer_open_edge + 58,
      "owner": p_ow,
      "event_kind": "tile_retire",
      "ticket_key": "0x2",
      "reserved_pairs": 0,
      "free_pairs": 3,
      "reserved_terminals": 0,
      "free_terminals": 14,
      "phase_grant_mask": "0x0",
      "last_use_locked": 0,
    },
    {
      "seq": 15,
      "edge": None,
      "host_cycle": 240,
      "owner": p_ow,
      "event_kind": "group_retire",
      "ticket_key": "0x3",
      "reserved_pairs": 0,
      "free_pairs": 3,
      "reserved_terminals": 0,
      "free_terminals": 14,
      "phase_grant_mask": "0x0",
      "last_use_locked": 0,
    },
    {"complete": True, "records": 16},
  ]
  _write_jsonl(probe / f"w1_budget.jsonl{ext}", w1_rows, gz=gz)
  return cap_dir


def _mk_whole_task_facts_direct(
  *,
  blocker: tuple[int, int, int, int, int, int, int, int] | None = None,
  peer: tuple[int, int, int, int, int, int, int, int] | None = None,
  compressed: str | None = None,
) -> dict[str, Any]:
  b_ow = blocker or _mk_full_owner(1, 0, 0)
  p_ow = peer or _mk_full_owner(0, 0, 1)
  raw_file = "v4_25/w1_budget.jsonl.gz" if compressed == "gzip" else "v4_25/w1_budget.jsonl"

  def _ev(
    seq: int,
    rline: int,
    ek: str,
    f_ow: tuple[int, int, int, int, int, int, int, int],
    tkey: int,
    rp: int,
    fp: int,
    rt: int,
    ft: int,
    *,
    edge: int | None = None,
  ) -> dict[str, Any]:
    out: dict[str, Any] = {
      "seq": seq,
      "event_kind": ek,
      "owner": (f_ow[1], f_ow[2]) if edge is not None else f"ctx{f_ow[1]}_gen{f_ow[2]}",
      "owner_pair": (f_ow[1], f_ow[2]),
      "full_owner": f_ow,
      "ticket_key": tkey,
      "reserved_pairs": rp,
      "free_pairs": fp,
      "reserved_terminals": rt,
      "free_terminals": ft,
      "last_use_locked": 0,
      "raw_file": raw_file,
      "raw_line": rline,
      "raw_sha256": _SHA_A,
      "compressed": compressed,
    }
    if edge is not None:
      out["edge"] = edge
      out["phase_grant_mask"] = 0x3
      out["phase_generation"] = 0
    else:
      out["host_cycle"] = seq * 10
    return out

  grp = [
    _ev(0, 2, "group_plan", b_ow, 1, 0, 3, 0, 14),
    _ev(1, 3, "group_admit", b_ow, 1, 2, 1, 8, 6),
    _ev(6, 8, "group_retire", b_ow, 1, 2, 1, 8, 6),
    _ev(7, 9, "group_plan", p_ow, 3, 0, 3, 0, 14),
    _ev(8, 10, "group_admit", p_ow, 3, 2, 1, 8, 6),
    _ev(12, 14, "group_retire", p_ow, 3, 0, 3, 0, 14),
  ]
  dut = [
    _ev(2, 4, "tile_phase_open", b_ow, 3, 2, 1, 8, 6, edge=310),
    _ev(3, 5, "tile_phase_release", b_ow, 0, 2, 1, 8, 6, edge=620),
    _ev(4, 6, "tile_t2g_evt", b_ow, 0, 2, 1, 8, 6, edge=880),
    _ev(5, 7, "tile_retire", b_ow, 1, 0, 3, 0, 14, edge=940),
    _ev(9, 11, "tile_phase_open", p_ow, 9, 2, 1, 8, 6, edge=1290),
    _ev(10, 12, "tile_phase_release", p_ow, 0, 2, 1, 8, 6, edge=1510),
    _ev(11, 13, "tile_retire", p_ow, 2, 0, 3, 0, 14, edge=1980),
  ]
  return {
    "instances": 3,
    "last_edge": 2200,
    "admitted_full_owners": {
      b_ow: {
        "owner_pair": (b_ow[1], b_ow[2]),
        "owner": f"ctx{b_ow[1]}_gen{b_ow[2]}",
        "frame_generation": 1,
      },
      p_ow: {
        "owner_pair": (p_ow[1], p_ow[2]),
        "owner": f"ctx{p_ow[1]}_gen{p_ow[2]}",
        "frame_generation": 2,
      },
    },
    "w1_meta": {"relpath": raw_file, "sha256": _SHA_A, "compressed": compressed},
    "stall_meta": {"relpath": "v4_25/stall.jsonl", "sha256": _SHA_B, "compressed": None},
    "mfe_meta": {"relpath": "v4_25/mfe.jsonl", "sha256": _SHA_C, "compressed": None},
    "services_meta": {"relpath": "v4_25/services.json", "sha256": _SHA_A},
    "w1_dut_events": dut,
    "group_cycle_milestones": grp,
    "last_use_milestones": [],
    "agg_lmd": {},
    "mfe_out_moves": [],
  }


def _mk_end_scope_spec(mode: str) -> DerivedRunSpec:
  return DerivedRunSpec(
    run_id=f"repair_p1_05_narrowed_end_scope/{mode}",
    group="repair",
    case_label="repair_p1_05_narrowed_end_scope",
    mode_label=mode,
    raw_capture_relpath=f"v4_25/architecture/repair_p1_05_narrowed_end_scope/{mode}",
    out_subdir=f"architecture/repair_p1_05_narrowed_end_scope/{mode}",
    stem=f"end_scope_{mode}",
    bookmark_tags=("END_SCOPE",),
    note=f"P1-05 {mode}",
  )


def _mk_end_scope_root(tmp_path: Path, *, peer_delayed_ctx: int = 1) -> Path:
  idx_p = tmp_path / "v4_25/architecture/repair_p1_05_narrowed_end_scope/case_index.json"
  idx_p.parent.mkdir(parents=True, exist_ok=True)
  idx_p.write_text(
    json.dumps(
      {
        "baseline_scenario_relpath": "baseline_scenario.yaml",
        "legs": ["related_store_held", "disjoint_p_delayed", "peer_ctx1_move_delayed"],
        "peer_delayed_ctx": peer_delayed_ctx,
        "peer_inputs_dir": "peer_dual_inputs",
      }
    ),
    encoding="utf-8",
  )
  return tmp_path


def _mk_pipe_ctrl_root(tmp_path: Path, controls: Mapping[str, Any]) -> Path:
  idx_p = tmp_path / "v4_25/architecture/pipe_controls/case_index.json"
  idx_p.parent.mkdir(parents=True, exist_ok=True)
  idx_p.write_text(json.dumps({"controls": dict(controls)}), encoding="utf-8")
  return tmp_path


def _mk_cancel_facts(
  *,
  last_edge: int = 20000,
  anchors: dict[str, Any] | None = None,
  late_echoes: dict[str, Any] | None = None,
  same_dut_continuous: Any = True,
  port_reset_called: Any = False,
) -> dict[str, Any]:
  ca = (
    anchors
    if anchors is not None
    else {
      "gen1_accept": 1500,
      "cancel_trigger": 4100,
      "cancel_wire": 4101,
      "gen1_settle": 4420,
      "reset_phases": {
        "FREEZE_ISSUE": 4430,
        "CANCEL_UNISSUED": 4438,
        "DRAIN": 4446,
        "MARK_EVENTS": 4454,
        "INVALIDATE_RESIDENCY": 4462,
        "REBUILD_CREDIT": 4720,
        "RESUME_DONE": 4726,
      },
      "gen2_install_e_plus_1": 6500,
      "gen2_admit": 6512,
      "late_echo_inject": 7890,
      "gen2_complete": 16200,
    }
  )
  le = (
    late_echoes
    if late_echoes is not None
    else {
      "any_echo_accepted": False,
      "inject_edge": 7890,
      "stale_bind_rejected": True,
      "stale_mem_rsps_delta": 1,
      "stale_cancels_delta": 1,
      "stale_retires_delta": 1,
      "wire_ev_refused_delta": 1,
      "group_last_use_gen_mismatch_rejected_delta": 1,
    }
  )
  return {
    "instances": 4,
    "last_edge": last_edge,
    "stall_meta": {"relpath": "v4_25/stall.jsonl", "sha256": _SHA_B, "compressed": None},
    "mfe_meta": {"relpath": "v4_25/mfe.jsonl", "sha256": _SHA_C, "compressed": None},
    "services_meta": {
      "relpath": "v4_25/architecture/cancel_reset_reuse_n4_bilateral/test/passive/services.json",
      "sha256": _SHA_A,
      "same_dut_continuous": same_dut_continuous,
      "port_reset_called": port_reset_called,
    },
    "cancel_anchors": ca,
    "late_echoes": le,
    "agg_lmd": {},
    "mfe_out_moves": [],
  }


# ---------------------------------------------------------------------------
# D1: Whole-task hold dual bookmarks (end-to-end streaming + strict negatives)
# ---------------------------------------------------------------------------
def test_d1_end_to_end_plaintext_ctx_swap_and_gzip_multigen(tmp_path: Path) -> None:
  arch_root = tmp_path / "arch"
  arch_root.mkdir()
  objdump = _make_objdump_shim(tmp_path)
  elf_shas = _setup_synthetic_packages(arch_root, dual_slot=True)
  elf_index = build_elf_index([arch_root / "packages"])

  # Case A: plaintext, ctx swap (blocker ctx1_gen0 -> peer ctx0_gen0), non-fixed edges 108 -> 152
  spec_v25 = DerivedRunSpec(
    run_id="repair_p2_01_last_use_w1_reclaim/n3_whole_task",
    group="repair",
    case_label="repair_p2_01_last_use_w1_reclaim",
    mode_label="n3_whole_task",
    raw_capture_relpath="v4_25/architecture/repair_p2_01_last_use_w1_reclaim/n3_whole_task",
    out_subdir="architecture/repair_p2_01_last_use_w1_reclaim/n3_whole_task",
    stem="wt_v25",
    bookmark_tags=("LAST_USE_WHOLE",),
  )
  cap_a = _write_whole_task_capture(
    arch_root,
    spec_v25.raw_capture_relpath,
    elf_shas=elf_shas,
    blocker=_mk_full_owner(1, 0, 0),
    peer=_mk_full_owner(0, 0, 1),
    blocker_pc=0x1000,
    peer_pc=0x0,
    blocker_retire_edge=108,
    peer_open_edge=152,
    gz=False,
  )
  prof_a = detect_capture_profile(cap_a, elf_index)
  dinfo_a = generate_and_verify_disasm(cap_a, prof_a, tmp_path / "a.disasm.txt", objdump_bin=objdump)
  facts_a = extract_raw_capture_facts(cap_a, prof_a, dinfo_a, rel_prefix=spec_v25.raw_capture_relpath)
  bms_a = _extract_run_bookmarks(spec_v25, facts_a, None, arch_root)

  assert len(bms_a) == 2
  bm_hold, bm_peer = bms_a
  assert set(bm_hold) == _STD_BOOKMARK_KEYS
  assert set(bm_peer) == _STD_BOOKMARK_KEYS
  assert bm_hold["bookmark"] == "LAST_USE_WHOLE_TASK_CONTROL/repair_p2_01_last_use_w1_reclaim"
  assert bm_hold["family"] == "LAST_USE_COUNTEREXAMPLE"
  assert bm_hold["kind"] == "counterexample"
  assert bm_hold["phase"] == "whole_task_hold"
  assert bm_hold["edge"] == 108
  assert bm_hold["owner"] == "ctx1_gen0"
  assert bm_hold["track"] == "Task ctx1 (W1/phase/retire)"
  assert bm_hold["raw_line"] == 9
  assert bm_hold["compressed"] is None
  assert bm_hold["line_index"] == 0
  assert bm_hold["instance"] is None and bm_hold["chain"] is None
  assert bm_hold["pc"] is None and bm_hold["tag"] is None
  assert "ctx1_gen0" in bm_hold["summary"] and "ctx0_gen0" in bm_hold["summary"]
  assert "108" in bm_hold["summary"] and "152" in bm_hold["summary"]

  assert bm_peer["bookmark"] == "LAST_USE_WHOLE_TASK_PEER_OPEN/repair_p2_01_last_use_w1_reclaim"
  assert bm_peer["family"] == "LAST_USE_COUNTEREXAMPLE"
  assert bm_peer["kind"] == "counterexample"
  assert bm_peer["phase"] == "whole_task_peer_open"
  assert bm_peer["edge"] == 152
  assert bm_peer["owner"] == "ctx0_gen0"
  assert bm_peer["track"] == "Task ctx0 (W1/phase/retire)"
  assert bm_peer["raw_line"] == 14
  assert bm_peer["compressed"] is None
  assert bm_peer["line_index"] == 0
  assert bm_peer["instance"] is None and bm_peer["chain"] is None
  assert "ctx1_gen0" in bm_peer["summary"] and "ctx0_gen0" in bm_peer["summary"]
  assert bm_hold["raw_sha256"] == sha256_file(cap_a / "passive/probe/w1_budget.jsonl")
  assert bm_peer["raw_sha256"] == bm_hold["raw_sha256"]

  # Perfetto searchable markers + trace.txt alignment
  vols_a = emit_perfetto_traces(facts_a, bms_a, tmp_path / "out_a", "wt_a", include_vme=True)
  markers_a = _perfetto_bookmark_markers(vols_a[0]["path"])
  assert set(markers_a) == {bm_hold["bookmark"], bm_peer["bookmark"]}
  assert markers_a[bm_hold["bookmark"]]["ts"] == 108
  assert markers_a[bm_hold["bookmark"]]["args"]["raw_line"] == 9
  assert markers_a[bm_peer["bookmark"]]["ts"] == 152
  assert markers_a[bm_peer["bookmark"]]["args"]["raw_line"] == 14
  trace_a = tmp_path / "out_a/wt_a.trace.txt"
  write_trace_txt(
    trace_a,
    run_label=spec_v25.run_id,
    profile=prof_a,
    disasm_info=dinfo_a,
    facts=facts_a,
    sql_audit=_STUB_SQL_AUDIT,
    bookmarks_for_run=bms_a,
  )
  ttxt_a = trace_a.read_text(encoding="utf-8")
  assert f"{bm_hold['bookmark']} edge=108 track=Task ctx1 (W1/phase/retire)" in ttxt_a
  assert f"{bm_peer['bookmark']} edge=152 track=Task ctx0 (W1/phase/retire)" in ttxt_a

  # Case B: gzip, same-ctx multi-gen (blocker ctx0_gen1 -> peer ctx0_gen2), no suffix on profile run
  spec_v26 = DerivedRunSpec(
    run_id="profile/control_w1_last_use/n3_whole_task/cold/rep1",
    group="profile",
    case_label="control_w1_last_use",
    mode_label="n3_whole_task_cold_rep1",
    raw_capture_relpath="v4_26/profile/runs/control_w1_last_use/n3_whole_task/cold/rep1",
    out_subdir="profile/control_w1_last_use/n3_whole_task_cold_rep1",
    stem="wt_v26",
    bookmark_tags=("LAST_USE_WHOLE",),
  )
  cap_b = _write_whole_task_capture(
    arch_root,
    spec_v26.raw_capture_relpath,
    elf_shas={"A": elf_shas["A"]},
    blocker=_mk_full_owner(0, 1, 0),
    peer=_mk_full_owner(0, 2, 1),
    blocker_pc=0x0,
    peer_pc=0x0,
    blocker_retire_edge=111,
    peer_open_edge=155,
    gz=True,
  )
  prof_b = detect_capture_profile(cap_b, elf_index)
  dinfo_b = generate_and_verify_disasm(cap_b, prof_b, tmp_path / "b.disasm.txt", objdump_bin=objdump)
  facts_b = extract_raw_capture_facts(cap_b, prof_b, dinfo_b, rel_prefix=spec_v26.raw_capture_relpath)
  bms_b = _extract_run_bookmarks(spec_v26, facts_b, None, arch_root)

  assert len(bms_b) == 2
  assert bms_b[0]["bookmark"] == "LAST_USE_WHOLE_TASK_CONTROL"
  assert bms_b[0]["edge"] == 111
  assert bms_b[0]["owner"] == "ctx0_gen1"
  assert bms_b[0]["track"] == "Task ctx0 (W1/phase/retire)"
  assert bms_b[0]["compressed"] == "gzip"
  assert bms_b[0]["raw_line"] == 9
  assert bms_b[1]["bookmark"] == "LAST_USE_WHOLE_TASK_PEER_OPEN"
  assert bms_b[1]["edge"] == 155
  assert bms_b[1]["owner"] == "ctx0_gen2"
  assert bms_b[1]["track"] == "Task ctx0 (W1/phase/retire)"
  assert bms_b[1]["compressed"] == "gzip"
  assert bms_b[1]["raw_line"] == 14
  assert bms_b[0]["raw_sha256"] == sha256_file(cap_b / "passive/probe/w1_budget.jsonl.gz")


def test_d1_rejects_early_last_use_sneak_open_wrong_owner_ambiguity_and_missing(tmp_path: Path) -> None:
  spec = DerivedRunSpec(
    run_id="profile/control_w1_last_use/n3_whole_task/cold/rep1",
    group="profile",
    case_label="control_w1_last_use",
    mode_label="n3_whole_task_cold_rep1",
    raw_capture_relpath="v4_26/profile/runs/control_w1_last_use/n3_whole_task/cold/rep1",
    out_subdir="profile/control_w1_last_use/n3_whole_task_cold_rep1",
    stem="wt_neg",
    bookmark_tags=("LAST_USE_WHOLE",),
  )
  base = _mk_whole_task_facts_direct()
  ok = _extract_run_bookmarks(spec, base, None, tmp_path)
  assert [b["edge"] for b in ok] == [940, 1290]

  # 1. Early MATRIX_LAST_USE milestone rejected
  f1 = copy.deepcopy(base)
  f1["last_use_milestones"] = [{"edge": 650, "owner": "ctx1_gen0"}]
  with pytest.raises(DerivedTraceError, match="MATRIX_LAST_USE"):
    _extract_run_bookmarks(spec, f1, None, tmp_path)

  # 2. last_use_locked != 0 rejected
  f2 = copy.deepcopy(base)
  f2["w1_dut_events"][2]["last_use_locked"] = 1
  with pytest.raises(DerivedTraceError, match="last_use_locked"):
    _extract_run_bookmarks(spec, f2, None, tmp_path)

  # 3. Premature quota drop between tile_phase_release and tile_retire rejected
  f3 = copy.deepcopy(base)
  f3["w1_dut_events"][2]["reserved_pairs"] = 0
  f3["w1_dut_events"][2]["free_pairs"] = 3
  with pytest.raises(DerivedTraceError, match="unique whole-task hold"):
    _extract_run_bookmarks(spec, f3, None, tmp_path)

  # 4. Sneak tile_phase_open (+ balanced release) by peer inside blocker's hold window rejected
  f4 = copy.deepcopy(base)
  p_ow = _mk_full_owner(0, 0, 1)
  f4_p_plan = next(
    e for e in f4["group_cycle_milestones"] if e["event_kind"] == "group_plan" and e["ticket_key"] == 3
  )
  f4_p_adm = next(
    e for e in f4["group_cycle_milestones"] if e["event_kind"] == "group_admit" and e["ticket_key"] == 3
  )
  f4_p_plan["raw_line"], f4_p_plan["seq"] = 2, 1
  f4_p_adm["raw_line"], f4_p_adm["seq"] = 3, 2
  f4["w1_dut_events"].extend(
    [
      {
        "seq": 5,
        "edge": 700,
        "event_kind": "tile_phase_open",
        "owner": (0, 0),
        "owner_pair": (0, 0),
        "full_owner": p_ow,
        "ticket_key": 8,
        "reserved_pairs": 2,
        "free_pairs": 1,
        "reserved_terminals": 8,
        "free_terminals": 6,
        "last_use_locked": 0,
        "raw_file": "v4_25/w1_budget.jsonl",
        "raw_line": 6,
        "raw_sha256": _SHA_A,
        "compressed": None,
      },
      {
        "seq": 6,
        "edge": 750,
        "event_kind": "tile_phase_release",
        "owner": (0, 0),
        "owner_pair": (0, 0),
        "full_owner": p_ow,
        "ticket_key": 0,
        "reserved_pairs": 2,
        "free_pairs": 1,
        "reserved_terminals": 8,
        "free_terminals": 6,
        "last_use_locked": 0,
        "raw_file": "v4_25/w1_budget.jsonl",
        "raw_line": 6,
        "raw_sha256": _SHA_A,
        "compressed": None,
      },
    ]
  )
  for idx_ev, ev in enumerate(
    sorted([*f4["w1_dut_events"], *f4["group_cycle_milestones"]], key=lambda x: (x["raw_line"], x["seq"]))
  ):
    ev["seq"] = idx_ev
    ev["raw_line"] = idx_ev + 2
  with pytest.raises(DerivedTraceError, match="unique whole-task hold"):
    _extract_run_bookmarks(spec, f4, None, tmp_path)

  # 5. Peer group_admit precedes blocker group_retire -> rejected
  f5 = copy.deepcopy(base)
  g_ret_a = next(
    e for e in f5["group_cycle_milestones"] if e["event_kind"] == "group_retire" and e["ticket_key"] == 1
  )
  p_plan = next(
    e for e in f5["group_cycle_milestones"] if e["event_kind"] == "group_plan" and e["ticket_key"] == 3
  )
  p_adm = next(
    e for e in f5["group_cycle_milestones"] if e["event_kind"] == "group_admit" and e["ticket_key"] == 3
  )
  p_plan["seq"], p_plan["raw_line"] = 6, 8
  p_adm["seq"], p_adm["raw_line"] = 7, 9
  g_ret_a["seq"], g_ret_a["raw_line"] = 8, 10
  with pytest.raises(DerivedTraceError, match="group_admit"):
    _extract_run_bookmarks(spec, f5, None, tmp_path)

  # 6. tile_retire ticket_key != admitted frame_generation -> rejected
  f6 = copy.deepcopy(base)
  f6["w1_dut_events"][3]["ticket_key"] = 99
  with pytest.raises(DerivedTraceError, match="frame_generation"):
    _extract_run_bookmarks(spec, f6, None, tmp_path)

  # 7. Unadmitted TaskKey / wrong dispatch_ordinal on blocker tile_retire -> rejected
  f7 = copy.deepcopy(base)
  f7["w1_dut_events"][3]["full_owner"] = _mk_full_owner(1, 0, 77)
  with pytest.raises(DerivedTraceError, match="unadmitted full_owner"):
    _extract_run_bookmarks(spec, f7, None, tmp_path)

  # 8. Missing W1 facts or missing admitted_full_owners -> rejected (no silent skip)
  f8a = copy.deepcopy(base)
  f8a["w1_dut_events"] = []
  with pytest.raises(DerivedTraceError, match="missing w1_dut_events"):
    _extract_run_bookmarks(spec, f8a, None, tmp_path)

  f8b = copy.deepcopy(base)
  f8b["admitted_full_owners"] = {}
  with pytest.raises(DerivedTraceError, match="missing admitted_full_owners"):
    _extract_run_bookmarks(spec, f8b, None, tmp_path)

  # 9. Ambiguous 3-task serial chain (A -> B -> C has 2 valid handoffs) -> rejected
  f9 = copy.deepcopy(base)
  c_ow = _mk_full_owner(1, 1, 2)
  f9["admitted_full_owners"][c_ow] = {"owner_pair": (1, 1), "owner": "ctx1_gen1", "frame_generation": 3}
  f9["last_edge"] = 3500
  f9["group_cycle_milestones"].extend(
    [
      {
        "seq": 13,
        "event_kind": "group_plan",
        "host_cycle": 130,
        "owner": "ctx1_gen1",
        "owner_pair": (1, 1),
        "full_owner": c_ow,
        "ticket_key": 5,
        "reserved_pairs": 0,
        "free_pairs": 3,
        "reserved_terminals": 0,
        "free_terminals": 14,
        "last_use_locked": 0,
        "raw_file": "v4_25/w1_budget.jsonl",
        "raw_line": 15,
        "raw_sha256": _SHA_A,
        "compressed": None,
      },
      {
        "seq": 14,
        "event_kind": "group_admit",
        "host_cycle": 140,
        "owner": "ctx1_gen1",
        "owner_pair": (1, 1),
        "full_owner": c_ow,
        "ticket_key": 5,
        "reserved_pairs": 2,
        "free_pairs": 1,
        "reserved_terminals": 8,
        "free_terminals": 6,
        "last_use_locked": 0,
        "raw_file": "v4_25/w1_budget.jsonl",
        "raw_line": 16,
        "raw_sha256": _SHA_A,
        "compressed": None,
      },
      {
        "seq": 18,
        "event_kind": "group_retire",
        "host_cycle": 180,
        "owner": "ctx1_gen1",
        "owner_pair": (1, 1),
        "full_owner": c_ow,
        "ticket_key": 5,
        "reserved_pairs": 0,
        "free_pairs": 3,
        "reserved_terminals": 0,
        "free_terminals": 14,
        "last_use_locked": 0,
        "raw_file": "v4_25/w1_budget.jsonl",
        "raw_line": 20,
        "raw_sha256": _SHA_A,
        "compressed": None,
      },
    ]
  )
  f9["w1_dut_events"].extend(
    [
      {
        "seq": 15,
        "edge": 2200,
        "event_kind": "tile_phase_open",
        "owner": (1, 1),
        "owner_pair": (1, 1),
        "full_owner": c_ow,
        "ticket_key": 12,
        "reserved_pairs": 2,
        "free_pairs": 1,
        "reserved_terminals": 8,
        "free_terminals": 6,
        "last_use_locked": 0,
        "raw_file": "v4_25/w1_budget.jsonl",
        "raw_line": 17,
        "raw_sha256": _SHA_A,
        "compressed": None,
      },
      {
        "seq": 16,
        "edge": 2500,
        "event_kind": "tile_phase_release",
        "owner": (1, 1),
        "owner_pair": (1, 1),
        "full_owner": c_ow,
        "ticket_key": 0,
        "reserved_pairs": 2,
        "free_pairs": 1,
        "reserved_terminals": 8,
        "free_terminals": 6,
        "last_use_locked": 0,
        "raw_file": "v4_25/w1_budget.jsonl",
        "raw_line": 18,
        "raw_sha256": _SHA_A,
        "compressed": None,
      },
      {
        "seq": 17,
        "edge": 2900,
        "event_kind": "tile_retire",
        "owner": (1, 1),
        "owner_pair": (1, 1),
        "full_owner": c_ow,
        "ticket_key": 3,
        "reserved_pairs": 0,
        "free_pairs": 3,
        "reserved_terminals": 0,
        "free_terminals": 14,
        "last_use_locked": 0,
        "raw_file": "v4_25/w1_budget.jsonl",
        "raw_line": 19,
        "raw_sha256": _SHA_A,
        "compressed": None,
      },
    ]
  )
  with pytest.raises(DerivedTraceError, match="found 2"):
    _extract_run_bookmarks(spec, f9, None, tmp_path)

  # 10. Old D1 end-of-run-only pattern (single task retiring with no waiting peer) -> rejected
  f10 = copy.deepcopy(base)
  b_only = _mk_full_owner(1, 0, 0)
  f10["admitted_full_owners"] = {b_only: f10["admitted_full_owners"][b_only]}
  with pytest.raises(DerivedTraceError, match=">=2 distinct admitted owners"):
    _extract_run_bookmarks(spec, f10, None, tmp_path)


# ---------------------------------------------------------------------------
# D2: END_SCOPE / END_SCOPE_HELD strict raw edges binding
# ---------------------------------------------------------------------------
def test_d2_end_to_end_peer_ctx_swap_instance_swap_chains_index_and_held(tmp_path: Path) -> None:
  arch_root = _mk_end_scope_root(tmp_path / "arch", peer_delayed_ctx=0)
  objdump = _make_objdump_shim(tmp_path)
  elf_shas = _setup_synthetic_packages(arch_root, dual_slot=True)
  elf_index = build_elf_index([arch_root / "packages"])

  # Case A: peer_delayed_ctx=0 -> target is ctx1_gen3 on VME 3, phase=13, op_seq=912, chains[1] (idx=1)
  peer_ow = _mk_full_owner(0, 0, 0)
  tgt_ow = _mk_full_owner(1, 3, 1)
  spec_peer = _mk_end_scope_spec("peer_ctx1_move_delayed")
  cap_dir = arch_root / spec_peer.raw_capture_relpath
  passive = cap_dir / "passive"
  probe = passive / "probe"
  probe.mkdir(parents=True, exist_ok=True)
  run_id, _bnd = _write_formal_synthetic_boundary(
    passive,
    elf_shas=elf_shas,
    last_edge=120,
    tasks_spec=[
      {
        "ctx_slot": 0,
        "ctx_generation": 0,
        "dispatch_ordinal": 0,
        "enqueue_edge": 2,
        "commit_edge": 5,
        "final_edge": 20,
        "write_ack_edge": 85,
        "output_ready_edge": 90,
        "retire_edge": 95,
        "done_edge": 98,
      },
      {
        "ctx_slot": 1,
        "ctx_generation": 3,
        "dispatch_ordinal": 1,
        "enqueue_edge": 24,
        "commit_edge": 27,
        "final_edge": 36,
        "write_ack_edge": 100,
        "output_ready_edge": 104,
        "retire_edge": 108,
        "done_edge": 112,
      },
    ],
  )
  (passive / "services.json").write_text(json.dumps({"faults": [], "flags": []}), encoding="utf-8")
  _write_synthetic_uce_and_retires(
    passive, probe, instances=4, tasks=[(peer_ow, 30, 0x0), (tgt_ow, 45, 0x1000)]
  )
  _write_jsonl(
    probe / "stall_and_am.jsonl",
    [{"schema": "cn_cu_v4_stall_and_am/v1", "instances": 4}, {"complete": True, "records": 0}],
  )
  _write_jsonl(
    probe / "w1_budget.jsonl",
    [
      {"schema": "cn_cu_v4_w1_budget/v1", "instances": 4},
      {
        "seq": 0,
        "edge": 28,
        "owner": _owner_json(peer_ow, hex_gen=True),
        "event_kind": "tile_phase_open",
        "phase_grant_mask": "0x1",
        "phase_generation": 4,
        "reserved_pairs": 1,
        "free_pairs": 3,
        "reserved_terminals": 4,
        "free_terminals": 12,
      },
      {
        "seq": 1,
        "edge": 40,
        "owner": _owner_json(tgt_ow, hex_gen=True),
        "event_kind": "tile_phase_open",
        "phase_grant_mask": "0x8",
        "phase_generation": 13,
        "reserved_pairs": 2,
        "free_pairs": 2,
        "reserved_terminals": 8,
        "free_terminals": 8,
      },
      {
        "seq": 2,
        "edge": 80,
        "owner": _owner_json(peer_ow, hex_gen=True),
        "event_kind": "tile_phase_release",
        "phase_grant_mask": "0x1",
        "phase_generation": 4,
        "reserved_pairs": 1,
        "free_pairs": 3,
        "reserved_terminals": 4,
        "free_terminals": 12,
      },
      {
        "seq": 3,
        "edge": 82,
        "owner": _owner_json(tgt_ow, hex_gen=True),
        "event_kind": "tile_phase_release",
        "phase_grant_mask": "0x8",
        "phase_generation": 13,
        "reserved_pairs": 0,
        "free_pairs": 4,
        "reserved_terminals": 0,
        "free_terminals": 16,
      },
      {"complete": True, "records": 4},
    ],
  )
  # Peer ctx0_gen0 emits C0 end=1 earlier on inst 0 at edge 53 (line 2);
  # target ctx1_gen3 emits C0 end=1 at edge 61 on inst 3 at chains[1] (line 3, line_index=1)!
  _write_jsonl(
    passive / "edges.jsonl",
    [
      {"schema": "cn_cu_edges/v1", "run_identity_digest": run_id},
      {
        "edge": 53,
        "run": run_id,
        "tile": 0,
        "instance": 0,
        "owner": _owner_json(peer_ow),
        "phase_generation": 4,
        "chains": [{"logical_chain": 0, "end": 1, "op_seq": 501}],
        "L": [],
        "compute": [],
        "D": [],
        "operand": [],
      },
      {
        "edge": 61,
        "run": run_id,
        "tile": 0,
        "instance": 3,
        "owner": _owner_json(tgt_ow),
        "phase_generation": 13,
        "chains": [
          {"logical_chain": 1, "end": 0, "op_seq": 911},
          {"logical_chain": 0, "end": 1, "op_seq": 912},
        ],
        "L": [],
        "compute": [],
        "D": [],
        "operand": [],
      },
      {
        "edge": 70,
        "run": run_id,
        "tile": 0,
        "instance": 3,
        "owner": _owner_json(tgt_ow),
        "phase_generation": 13,
        "chains": [{"logical_chain": 1, "end": 1, "op_seq": 990}],
        "L": [],
        "compute": [],
        "D": [],
        "operand": [],
      },
      {"event": "end", "records": 3},
    ],
  )

  prof = detect_capture_profile(cap_dir, elf_index)
  dinfo = generate_and_verify_disasm(cap_dir, prof, tmp_path / "es.disasm.txt", objdump_bin=objdump)
  facts = extract_raw_capture_facts(cap_dir, prof, dinfo, rel_prefix=spec_peer.raw_capture_relpath)
  bms = _extract_run_bookmarks(spec_peer, facts, None, arch_root)

  assert len(bms) == 1
  bm = bms[0]
  assert bm["bookmark"] == "END_SCOPE/peer_ctx1_move_delayed"
  assert bm["family"] == "END_SCOPE"
  assert bm["kind"] == "positive"
  assert bm["edge"] == 61
  assert bm["owner"] == "ctx1_gen3"
  assert bm["instance"] == 3
  assert bm["track"] == "VME 3 / lease"
  assert bm["phase"] == 13
  assert bm["chain"] == 0
  assert bm["op_seq"] == 912
  assert bm["raw_line"] == 3
  assert bm["line_index"] == 1
  assert bm["raw_sha256"] == sha256_file(passive / "edges.jsonl")
  assert "retire" not in bm["summary"].lower() and "退休" not in bm["summary"]

  vols = emit_perfetto_traces(facts, bms, tmp_path / "out_es", "es", include_vme=True)
  markers = _perfetto_bookmark_markers(vols[0]["path"])
  assert markers["END_SCOPE/peer_ctx1_move_delayed"]["ts"] == 61
  assert markers["END_SCOPE/peer_ctx1_move_delayed"]["args"]["raw_line"] == 3
  trace_p = tmp_path / "out_es/es.trace.txt"
  write_trace_txt(
    trace_p,
    run_label=spec_peer.run_id,
    profile=prof,
    disasm_info=dinfo,
    facts=facts,
    sql_audit=_STUB_SQL_AUDIT,
    bookmarks_for_run=bms,
  )
  ttxt = trace_p.read_text(encoding="utf-8")
  assert "END_SCOPE/peer_ctx1_move_delayed edge=61 track=VME 3 / lease" in ttxt
  assert ":3[1]" in ttxt

  # Case B: single-owner END_SCOPE_HELD on ctx1_gen2, instance=2, phase=7, op_seq=444
  held_ow = _mk_full_owner(1, 2, 0)
  held_spec = _mk_end_scope_spec("related_store_held")
  held_facts: dict[str, Any] = {
    "instances": 4,
    "last_edge": 1000,
    "admitted_full_owners": {held_ow: {"owner_pair": (1, 2), "owner": "ctx1_gen2", "frame_generation": 1}},
    "grants": [{"owner": (1, 2), "t_open": 400, "t_rel": 900, "grant_mask": 0x4, "phase_generation": 7}],
    "chain_end_events": [
      {
        "edge": 688,
        "raw_line": 412,
        "line_index": 0,
        "instance": 2,
        "owner": "ctx1_gen2",
        "owner_pair": (1, 2),
        "full_owner": held_ow,
        "phase_generation": 7,
        "logical_chain": 0,
        "op_seq": 444,
        "raw_file": "v4_25/edges.jsonl",
        "raw_sha256": _SHA_A,
        "compressed": None,
      }
    ],
    "stall_meta": {"relpath": "v4_25/stall.jsonl", "sha256": _SHA_B, "compressed": None},
    "mfe_meta": {"relpath": "v4_25/mfe.jsonl", "sha256": _SHA_C, "compressed": None},
    "agg_lmd": {},
    "mfe_out_moves": [],
  }
  held_bms = _extract_run_bookmarks(held_spec, held_facts, None, arch_root)
  assert len(held_bms) == 1
  hb = held_bms[0]
  assert hb["bookmark"] == "END_SCOPE_HELD"
  assert hb["family"] == "END_SCOPE_HELD"
  assert hb["kind"] == "counterexample"
  assert hb["owner"] == "ctx1_gen2"
  assert hb["instance"] == 2
  assert hb["track"] == "VME 2 / lease"
  assert hb["phase"] == 7
  assert hb["op_seq"] == 444
  assert hb["line_index"] == 0


def test_d2_rejects_missing_index_missing_c0_wrong_grant_and_ambiguity(tmp_path: Path) -> None:
  root_ok = _mk_end_scope_root(tmp_path / "ok_root", peer_delayed_ctx=1)
  tgt_ow = _mk_full_owner(0, 0, 1)
  peer_ow = _mk_full_owner(1, 0, 0)
  spec_peer = _mk_end_scope_spec("peer_ctx1_move_delayed")

  base_facts: dict[str, Any] = {
    "instances": 4,
    "last_edge": 10000,
    "admitted_full_owners": {
      peer_ow: {"owner_pair": (1, 0), "owner": "ctx1_gen0", "frame_generation": 1},
      tgt_ow: {"owner_pair": (0, 0), "owner": "ctx0_gen0", "frame_generation": 2},
    },
    "grants": [
      {"owner": (1, 0), "t_open": 3000, "t_rel": 8600, "grant_mask": 0x1, "phase_generation": 4},
      {"owner": (0, 0), "t_open": 4400, "t_rel": 9400, "grant_mask": 0x2, "phase_generation": 8},
    ],
    "chain_end_events": [
      {
        "edge": 7279,
        "raw_line": 29114,
        "line_index": 0,
        "instance": 0,
        "owner": "ctx1_gen0",
        "owner_pair": (1, 0),
        "full_owner": peer_ow,
        "phase_generation": 4,
        "logical_chain": 0,
        "op_seq": 779,
        "raw_file": "v4_25/edges.jsonl",
        "raw_sha256": _SHA_A,
        "compressed": None,
      },
      {
        "edge": 8287,
        "raw_line": 33147,
        "line_index": 0,
        "instance": 1,
        "owner": "ctx0_gen0",
        "owner_pair": (0, 0),
        "full_owner": tgt_ow,
        "phase_generation": 8,
        "logical_chain": 0,
        "op_seq": 779,
        "raw_file": "v4_25/edges.jsonl",
        "raw_sha256": _SHA_A,
        "compressed": None,
      },
    ],
    "stall_meta": {"relpath": "v4_25/stall.jsonl", "sha256": _SHA_B, "compressed": None},
    "mfe_meta": {"relpath": "v4_25/mfe.jsonl", "sha256": _SHA_C, "compressed": None},
    "agg_lmd": {},
    "mfe_out_moves": [],
  }

  # 1. Missing case_index.json -> INCOMPLETE
  with pytest.raises(DerivedTraceError) as exc_miss:
    _extract_run_bookmarks(spec_peer, base_facts, None, tmp_path / "missing_root")
  assert exc_miss.value.verdict == "INCOMPLETE"

  # 2. Corrupt case_index.json -> FAIL
  bad_root = tmp_path / "bad_root"
  bad_idx = bad_root / "v4_25/architecture/repair_p1_05_narrowed_end_scope/case_index.json"
  bad_idx.parent.mkdir(parents=True, exist_ok=True)
  bad_idx.write_text("{not-json", encoding="utf-8")
  with pytest.raises(DerivedTraceError, match="malformed JSON"):
    _extract_run_bookmarks(spec_peer, base_facts, None, bad_root)

  # 3. Old D2 wrong instance=0 on ctx0_gen0 (whose lease is on inst=1) -> rejected!
  f_old_d2 = copy.deepcopy(base_facts)
  f_old_d2["chain_end_events"][1]["instance"] = 0
  with pytest.raises(DerivedTraceError, match="no active lease grant"):
    _extract_run_bookmarks(spec_peer, f_old_d2, None, root_ok)

  # 4. Missing C0 (only C1 present for target) -> rejected
  f_no_c0 = copy.deepcopy(base_facts)
  f_no_c0["chain_end_events"][1]["logical_chain"] = 1
  with pytest.raises(DerivedTraceError, match="no logical_chain=0"):
    _extract_run_bookmarks(spec_peer, f_no_c0, None, root_ok)

  # 5. Missing op_seq or phase_generation -> rejected
  f_no_op = copy.deepcopy(base_facts)
  f_no_op["chain_end_events"][1]["op_seq"] = None
  with pytest.raises(DerivedTraceError, match="op_seq"):
    _extract_run_bookmarks(spec_peer, f_no_op, None, root_ok)

  f_no_pg = copy.deepcopy(base_facts)
  f_no_pg["chain_end_events"][1]["phase_generation"] = None
  with pytest.raises(DerivedTraceError, match="phase_generation"):
    _extract_run_bookmarks(spec_peer, f_no_pg, None, root_ok)

  # 6. Unadmitted full_owner (wrong dispatch_ordinal) -> rejected
  f_bad_ow = copy.deepcopy(base_facts)
  f_bad_ow["chain_end_events"][1]["full_owner"] = _mk_full_owner(0, 0, 9)
  with pytest.raises(DerivedTraceError, match="unadmitted full_owner"):
    _extract_run_bookmarks(spec_peer, f_bad_ow, None, root_ok)

  # 7. Multi-owner ambiguity on single-owner leg (`baseline`) -> rejected
  with pytest.raises(DerivedTraceError, match="ambiguous multiple admitted owners"):
    _extract_run_bookmarks(_mk_end_scope_spec("baseline"), base_facts, None, root_ok)

  # 8. Same-edge ambiguity (two earliest C0 end=1 events at same edge) -> rejected
  f_dup = copy.deepcopy(base_facts)
  dup_ev = copy.deepcopy(f_dup["chain_end_events"][1])
  dup_ev["line_index"] = 1
  f_dup["chain_end_events"].append(dup_ev)
  with pytest.raises(DerivedTraceError, match="ambiguous multiple earliest C0"):
    _extract_run_bookmarks(spec_peer, f_dup, None, root_ok)


# ---------------------------------------------------------------------------
# D3 & N1: Disable misleading fallbacks + honest N1 wording
# ---------------------------------------------------------------------------
def test_d3_pipe_ctrl_meta_and_ctrl_c_strict_no_fallback(tmp_path: Path) -> None:
  spec = DerivedRunSpec(
    run_id="pipe_controls/ctrl_c_hold_c0_drain_n4",
    group="repair",
    case_label="pipe_controls",
    mode_label="ctrl_c_hold_c0_drain_n4",
    raw_capture_relpath="v4_25/architecture/pipe_controls/ctrl_c_hold_c0_drain_n4",
    out_subdir="architecture/pipe_controls/ctrl_c_hold_c0_drain_n4",
    stem="ctrl_c",
    bookmark_tags=("LMD_DELAYED_DRAIN",),
  )
  root = _mk_pipe_ctrl_root(
    tmp_path / "ok",
    {
      "ctrl_c_hold_c0_drain_n4": {
        "control_kind": "hold_consume_c0_drain",
        "ctx_slot": 1,
        "instances": 4,
        "kwargs": {"min_shift": 175},
      }
    },
  )
  ow0 = _mk_full_owner(0, 0, 0)
  ow1 = _mk_full_owner(1, 0, 1)
  facts: dict[str, Any] = {
    "instances": 4,
    "last_edge": 9000,
    "admitted_full_owners": {
      ow0: {"owner_pair": (0, 0), "owner": "ctx0_gen0", "frame_generation": 1},
      ow1: {"owner_pair": (1, 0), "owner": "ctx1_gen0", "frame_generation": 2},
    },
    "stall_meta": {"relpath": "v4_25/stall.jsonl", "sha256": _SHA_B, "compressed": None},
    "mfe_meta": {"relpath": "v4_25/mfe.jsonl", "sha256": _SHA_C, "compressed": None},
    "agg_lmd": {
      (4100, 0, "CU.D", 0): {
        "name": "CU.D",
        "edge": 4100,
        "instance": 0,
        "block": 0,
        "chain": 0,
        "owner": "ctx0_gen0",
        "full_owner": ow0,
        "raw_lines": [10],
      },
      (4210, 2, "CU.D", 0): {
        "name": "CU.D",
        "edge": 4210,
        "instance": 2,
        "block": 0,
        "chain": 3,
        "owner": "ctx1_gen0",
        "full_owner": ow1,
        "raw_lines": [22, 23],
      },
      (4500, 2, "CU.D", 1): {
        "name": "CU.D",
        "edge": 4500,
        "instance": 2,
        "block": 1,
        "chain": 4,
        "owner": "ctx1_gen0",
        "full_owner": ow1,
        "raw_lines": [30],
      },
    },
    "mfe_out_moves": [],
  }
  bms = _extract_run_bookmarks(spec, facts, None, root)
  assert len(bms) == 1
  bm = bms[0]
  assert bm["bookmark"] == "LMD_DELAYED_DRAIN_AM0_WAIT"
  assert bm["owner"] == "ctx1_gen0"
  assert bm["instance"] == 2
  assert bm["track"] == "VME 2 / D"
  assert bm["edge"] == 4210
  assert bm["chain"] == 3
  assert bm["raw_line"] == 23
  assert "min_shift=175" in bm["summary"]

  # Missing case_index.json -> INCOMPLETE (no {} fallback)
  with pytest.raises(DerivedTraceError) as exc_miss:
    _extract_run_bookmarks(spec, facts, None, tmp_path / "missing")
  assert exc_miss.value.verdict == "INCOMPLETE"

  # Corrupt case_index.json -> FAIL (no {} fallback)
  bad_root = tmp_path / "corrupt"
  bad_idx = bad_root / "v4_25/architecture/pipe_controls/case_index.json"
  bad_idx.parent.mkdir(parents=True, exist_ok=True)
  bad_idx.write_text("{corrupt", encoding="utf-8")
  with pytest.raises(DerivedTraceError, match="malformed JSON"):
    _extract_run_bookmarks(spec, facts, None, bad_root)

  # Missing target C0 (block=0) with block=1 present -> FAIL (NO fallback to arbitrary CU.D!)
  f_no_c0 = copy.deepcopy(facts)
  del f_no_c0["agg_lmd"][(4210, 2, "CU.D", 0)]
  with pytest.raises(DerivedTraceError, match=r"no fallback to arbitrary CU\.D"):
    _extract_run_bookmarks(spec, f_no_c0, None, root)

  # Multi-gen ambiguity on registered target ctx_slot -> FAIL
  f_mgen = copy.deepcopy(facts)
  ow1_g1 = _mk_full_owner(1, 1, 2)
  f_mgen["admitted_full_owners"][ow1_g1] = {
    "owner_pair": (1, 1),
    "owner": "ctx1_gen1",
    "frame_generation": 3,
  }
  with pytest.raises(DerivedTraceError, match="expected unique admitted owner"):
    _extract_run_bookmarks(spec, f_mgen, None, root)


def test_d3_ctrl_f_strict_no_peer_ctx_fallback_and_output_ready_order(tmp_path: Path) -> None:
  spec = DerivedRunSpec(
    run_id="pipe_controls/ctrl_f_delay_write_final_y_n4",
    group="repair",
    case_label="pipe_controls",
    mode_label="ctrl_f_delay_write_final_y_n4",
    raw_capture_relpath="v4_25/architecture/pipe_controls/ctrl_f_delay_write_final_y_n4",
    out_subdir="architecture/pipe_controls/ctrl_f_delay_write_final_y_n4",
    stem="ctrl_f",
    bookmark_tags=("Y_VISIBLE_DELAYED",),
  )
  root = _mk_pipe_ctrl_root(
    tmp_path / "ok",
    {
      "ctrl_f_delay_write_final_y_n4": {
        "control_kind": "delay_write_final_y",
        "ctx_slot": 1,
        "instances": 4,
        "kwargs": {"min_shift": 250},
      }
    },
  )
  ow0 = _mk_full_owner(0, 0, 0)
  ow1 = _mk_full_owner(1, 0, 1)
  facts: dict[str, Any] = {
    "instances": 4,
    "last_edge": 12000,
    "first_admit_edge": 400,
    "admitted_full_owners": {
      ow0: {"owner_pair": (0, 0), "owner": "ctx0_gen0", "frame_generation": 1},
      ow1: {"owner_pair": (1, 0), "owner": "ctx1_gen0", "frame_generation": 2},
    },
    "output_ready_by_owner": {"ctx0_gen0": 9500, "ctx1_gen0": 8410},
    "stall_meta": {"relpath": "v4_25/stall.jsonl", "sha256": _SHA_B, "compressed": None},
    "mfe_meta": {"relpath": "v4_25/mfe.jsonl", "sha256": _SHA_C, "compressed": None},
    "agg_lmd": {},
    "mfe_out_moves": [
      {
        "owner": (0, 0),
        "full_owner": ow0,
        "remote_ack_full_owner": ow0,
        "txn_id": "0x31",
        "submit": 8800,
        "local_close": 9000,
        "remote_ack": 9400,
        "remote_ack_line": 200,
        "wait_release": 9404,
      },
      {
        "owner": (1, 0),
        "full_owner": ow1,
        "remote_ack_full_owner": ow1,
        "txn_id": "0x2c",
        "submit": 7800,
        "local_close": 8100,
        "remote_ack": 8400,
        "remote_ack_line": 150,
        "wait_release": 8404,
      },
    ],
  }
  bms = _extract_run_bookmarks(spec, facts, None, root)
  assert len(bms) == 1
  bm = bms[0]
  assert bm["bookmark"] == "Y_VISIBLE_ACK_DELAYED"
  assert bm["owner"] == "ctx1_gen0"
  assert bm["track"] == "MFE ctx1 outbound"
  assert bm["edge"] == 8400
  assert bm["tag"] == "0x2c"
  assert bm["raw_line"] == 150
  assert "min_shift=250" in bm["summary"]

  # Target ctx1 missing remote_ack while peer ctx0 has one -> FAIL (NO fallback to ctx0!)
  f_no_tgt = copy.deepcopy(facts)
  f_no_tgt["mfe_out_moves"] = [f_no_tgt["mfe_out_moves"][0]]
  with pytest.raises(DerivedTraceError, match="no fallback to other ctx"):
    _extract_run_bookmarks(spec, f_no_tgt, None, root)

  # Empty mfe_out_moves -> FAIL (must not silently skip)
  f_empty = copy.deepcopy(facts)
  f_empty["mfe_out_moves"] = []
  with pytest.raises(DerivedTraceError, match="missing outbound MFE moves"):
    _extract_run_bookmarks(spec, f_empty, None, root)

  # OUTPUT_READY <= remote_ack -> FAIL
  f_bad_or = copy.deepcopy(facts)
  f_bad_or["output_ready_by_owner"]["ctx1_gen0"] = 8400
  with pytest.raises(DerivedTraceError, match="OUTPUT_READY"):
    _extract_run_bookmarks(spec, f_bad_or, None, root)

  # remote_ack_full_owner mismatch -> FAIL
  f_bad_ow = copy.deepcopy(facts)
  f_bad_ow["mfe_out_moves"][1]["remote_ack_full_owner"] = _mk_full_owner(1, 0, 99)
  with pytest.raises(DerivedTraceError, match="remote_write_ack full_owner"):
    _extract_run_bookmarks(spec, f_bad_ow, None, root)

  # Missing or non-strict wait_release -> FAIL (no unobserved success / pseudo-default)
  f_no_wait = copy.deepcopy(facts)
  f_no_wait["mfe_out_moves"][1]["wait_release"] = None
  with pytest.raises(DerivedTraceError, match="wait_release"):
    _extract_run_bookmarks(spec, f_no_wait, None, root)
  f_eq_wait = copy.deepcopy(facts)
  f_eq_wait["mfe_out_moves"][1]["wait_release"] = 8400
  with pytest.raises(DerivedTraceError, match="wait_release"):
    _extract_run_bookmarks(spec, f_eq_wait, None, root)


def test_d3_cancel_anchors_strict_no_default_one_and_honest_n1_summary(tmp_path: Path) -> None:
  spec = DerivedRunSpec(
    run_id="cancel_reset_reuse_n4_bilateral/bilateral_simultaneous_cancel_and_poison",
    group="architecture",
    case_label="cancel_reset_reuse_n4_bilateral",
    mode_label="bilateral_simultaneous_cancel_and_poison",
    raw_capture_relpath=(
      "v4_25/architecture/cancel_reset_reuse_n4_bilateral/bilateral_simultaneous_cancel_and_poison"
    ),
    out_subdir="architecture/cancel_reset_reuse_n4_bilateral/bilateral_simultaneous_cancel_and_poison",
    stem="cancel_bi",
    bookmark_tags=("CANCEL_REUSE",),
  )
  facts = _mk_cancel_facts()
  bms = _extract_run_bookmarks(spec, facts, None, tmp_path)
  assert len(bms) == 2
  bm_re, bm_le = bms
  assert bm_re["bookmark"] == "CANCEL_REUSE" and bm_re["edge"] == 4100
  assert bm_le["bookmark"] == "CANCEL_LATE_ECHO_REJECTED" and bm_le["edge"] == 7890
  # Honest N1 wording: explicitly services.json aggregate summary, not per-packet raw probe sampling
  assert "services.json aggregate late-echo rejection summary" in bm_le["summary"]
  assert "not independent per-packet raw probe sampling" in bm_le["summary"]

  # Missing cancel_anchors -> FAIL (no silent skip)
  f_none = _mk_cancel_facts()
  f_none["cancel_anchors"] = None
  with pytest.raises(DerivedTraceError, match="missing cancel_reuse_anchors"):
    _extract_run_bookmarks(spec, f_none, None, tmp_path)

  # Missing cancel_trigger -> FAIL (NO default to 1!)
  f_no_trig = _mk_cancel_facts()
  del f_no_trig["cancel_anchors"]["cancel_trigger"]
  with pytest.raises(DerivedTraceError, match="cancel_trigger"):
    _extract_run_bookmarks(spec, f_no_trig, None, tmp_path)

  # port_reset_called=True -> FAIL
  with pytest.raises(DerivedTraceError, match="port_reset_called"):
    _extract_run_bookmarks(spec, _mk_cancel_facts(port_reset_called=True), None, tmp_path)

  # Out-of-order reset phases -> FAIL
  f_bad_rp = _mk_cancel_facts()
  f_bad_rp["cancel_anchors"]["reset_phases"]["DRAIN"] = 4425
  with pytest.raises(DerivedTraceError, match="reset phase order violated"):
    _extract_run_bookmarks(spec, f_bad_rp, None, tmp_path)

  # any_echo_accepted=True -> FAIL
  f_acc = _mk_cancel_facts()
  f_acc["late_echoes"]["any_echo_accepted"] = True
  with pytest.raises(DerivedTraceError, match="any_echo_accepted"):
    _extract_run_bookmarks(spec, f_acc, None, tmp_path)

  # inject_edge mismatch -> FAIL
  f_inj = _mk_cancel_facts()
  f_inj["late_echoes"]["inject_edge"] = 7891
  with pytest.raises(DerivedTraceError, match="inject_edge"):
    _extract_run_bookmarks(spec, f_inj, None, tmp_path)


# ---------------------------------------------------------------------------
# User surface: README dynamic export from real bookmarks
# ---------------------------------------------------------------------------
def test_readme_renders_both_whole_task_dual_anchors_end_instances_and_honest_n1(tmp_path: Path) -> None:
  stub_runs = [
    {
      "id": rid,
      "group": grp,
      "case": rid.split("/")[0],
      "mode": rid.split("/")[-1],
      "perfetto_relpaths": [f"derived/{idx}.perfetto.json"],
      "trace_txt_relpath": f"derived/{idx}.trace.txt",
      "disasm_relpath": f"derived/{idx}.disasm.txt",
      "sql_audit_relpath": f"derived/{idx}.sql-audit.json",
      "raw_capture_relpath": f"v4_25/{idx}",
      "slots_summary": {"A": {"status": "EXECUTED_IN_THIS_RUN"}},
      "sql_verdict": "PASS",
      "sql_q1_errors": 0,
      "sql_q2_count": 4,
      "sql_q3_count": 8,
      "sql_lmd_count": 12,
    }
    for idx, (rid, grp) in enumerate(
      (
        ("four_mac_n4_2plus2/default_2plus2", "architecture"),
        ("triple_lmd_n4_2plus2/full_pool", "architecture"),
        ("repair_p1_05_narrowed_end_scope/baseline", "repair"),
        ("repair_p1_05_narrowed_end_scope/disjoint_p_delayed", "repair"),
        ("repair_p1_05_narrowed_end_scope/peer_ctx1_move_delayed", "repair"),
        ("repair_p1_05_narrowed_end_scope/related_store_held", "repair"),
        ("repair_p2_01_last_use_w1_reclaim/n3_whole_task", "repair"),
        ("profile/control_w1_last_use/n3_whole_task/cold/rep1", "profile"),
      )
    )
  ]
  bms = [
    {
      "bookmark": "END_SCOPE/baseline",
      "family": "END_SCOPE",
      "kind": "positive",
      "run": "repair_p1_05_narrowed_end_scope/baseline",
      "edge": 6101,
      "owner": "ctx1_gen0",
      "track": "VME 2 / lease",
      "instance": 2,
      "phase": 5,
      "chain": 0,
      "op_seq": 701,
    },
    {
      "bookmark": "END_SCOPE/disjoint_p_delayed",
      "family": "END_SCOPE",
      "kind": "positive",
      "run": "repair_p1_05_narrowed_end_scope/disjoint_p_delayed",
      "edge": 6102,
      "owner": "ctx1_gen0",
      "track": "VME 2 / lease",
      "instance": 2,
      "phase": 5,
      "chain": 0,
      "op_seq": 702,
    },
    {
      "bookmark": "END_SCOPE/peer_ctx1_move_delayed",
      "family": "END_SCOPE",
      "kind": "positive",
      "run": "repair_p1_05_narrowed_end_scope/peer_ctx1_move_delayed",
      "edge": 8111,
      "owner": "ctx1_gen3",
      "track": "VME 3 / lease",
      "instance": 3,
      "phase": 13,
      "chain": 0,
      "op_seq": 912,
    },
    {
      "bookmark": "END_SCOPE_HELD",
      "family": "END_SCOPE_HELD",
      "kind": "counterexample",
      "run": "repair_p1_05_narrowed_end_scope/related_store_held",
      "edge": 6444,
      "owner": "ctx1_gen0",
      "track": "VME 2 / lease",
      "instance": 2,
      "phase": 6,
      "chain": 0,
      "op_seq": 703,
    },
    {
      "bookmark": "LAST_USE_WHOLE_TASK_CONTROL/repair_p2_01_last_use_w1_reclaim",
      "family": "LAST_USE_COUNTEREXAMPLE",
      "kind": "counterexample",
      "run": "repair_p2_01_last_use_w1_reclaim/n3_whole_task",
      "edge": 9101,
      "owner": "ctx1_gen0",
      "track": "Task ctx1 (W1/phase/retire)",
    },
    {
      "bookmark": "LAST_USE_WHOLE_TASK_PEER_OPEN/repair_p2_01_last_use_w1_reclaim",
      "family": "LAST_USE_COUNTEREXAMPLE",
      "kind": "counterexample",
      "run": "repair_p2_01_last_use_w1_reclaim/n3_whole_task",
      "edge": 9502,
      "owner": "ctx0_gen0",
      "track": "Task ctx0 (W1/phase/retire)",
    },
    {
      "bookmark": "LAST_USE_WHOLE_TASK_CONTROL",
      "family": "LAST_USE_COUNTEREXAMPLE",
      "kind": "counterexample",
      "run": "profile/control_w1_last_use/n3_whole_task/cold/rep1",
      "edge": 9203,
      "owner": "ctx0_gen1",
      "track": "Task ctx0 (W1/phase/retire)",
    },
    {
      "bookmark": "LAST_USE_WHOLE_TASK_PEER_OPEN",
      "family": "LAST_USE_COUNTEREXAMPLE",
      "kind": "counterexample",
      "run": "profile/control_w1_last_use/n3_whole_task/cold/rep1",
      "edge": 9604,
      "owner": "ctx0_gen2",
      "track": "Task ctx0 (W1/phase/retire)",
    },
  ]
  coi = {
    "v4_n1": {"classification": "VERIFIED_ELABORATED_COI", "pass": True},
    "v4_n4": {"classification": "VERIFIED_ELABORATED_COI", "pass": True},
    "v4_n1_mut": {"classification": "VERIFIED_ELABORATED_COI", "pass": True},
  }
  md = _render_derived_readme(tmp_path, stub_runs, bms, {}, {}, {}, {}, coi)
  # Both whole-task controls and all 4 dual anchors dynamically exported
  assert "`LAST_USE_WHOLE_TASK_CONTROL/repair_p2_01_last_use_w1_reclaim`@9101" in md
  assert "`LAST_USE_WHOLE_TASK_PEER_OPEN/repair_p2_01_last_use_w1_reclaim`@9502" in md
  assert "`LAST_USE_WHOLE_TASK_CONTROL`@9203" in md
  assert "`LAST_USE_WHOLE_TASK_PEER_OPEN`@9604" in md
  # All 4 END bookmarks export real instance, track, phase, and op_seq
  assert "`VME 3 / lease`, `instance=3`, `phase=13`, `chain=0`, `op_seq=912`" in md
  assert "edge `6101`, `ctx1_gen0`, `VME 2 / lease`, `instance=2`, `phase=5`, `chain=0`, `op_seq=701`" in md
  assert "edge `6444`, `ctx1_gen0`, `VME 2 / lease`, `instance=2`, `phase=6`, `chain=0`, `op_seq=703`" in md
  # Honest N1 wording in README
  assert "聚合拒收计数摘要, 非逐包原始探针采样" in md
  # Empty bookmarks degrade cleanly to N/A
  md_empty = _render_derived_readme(tmp_path, stub_runs[:2], [], {}, {}, {}, {}, coi)
  assert "`END_SCOPE_HELD` (N/A" in md_empty


# ---------------------------------------------------------------------------
# Read-only real r5 corpus generation alignment check (not consumer signoff)
# ---------------------------------------------------------------------------
def test_real_r5_generation_alignment_readonly(tmp_path: Path) -> None:
  if not (_R5_ARCHIVE_ROOT / "derived/index.json").is_file():
    pytest.skip(f"read-only r5 evidence not present: {_R5_ARCHIVE_ROOT}")
  objdump = (
    _R5_ARCHIVE_ROOT / "tools/llvm-objdump"
    if (_R5_ARCHIVE_ROOT / "tools/llvm-objdump").is_file()
    else DEFAULT_OBJDUMP_BIN
  )
  if not objdump.is_file():
    pytest.skip(f"pinned llvm-objdump not present: {objdump}")

  elf_index = build_elf_index(
    [
      _R5_ARCHIVE_ROOT / "v4_25/packages",
      _R5_ARCHIVE_ROOT / "v4_25/architecture",
      _R5_ARCHIVE_ROOT / "v4_26/packages",
    ]
  )
  by_id = {s.run_id: s for s in build_official_run_roster()}
  disasm_cache: dict[str, dict[str, Any]] = {}

  def _gen_for(rid: str) -> list[dict[str, Any]]:
    spec = by_id[rid]
    cdir = _R5_ARCHIVE_ROOT / spec.raw_capture_relpath
    prof = detect_capture_profile(cdir, elf_index)
    dinfo = generate_and_verify_disasm(
      cdir, prof, tmp_path / f"{spec.stem}.disasm.txt", objdump_bin=objdump, disasm_cache=disasm_cache
    )
    facts = extract_raw_capture_facts(cdir, prof, dinfo, rel_prefix=spec.raw_capture_relpath)
    return _extract_run_bookmarks(spec, facts, None, _R5_ARCHIVE_ROOT)

  # D1 v4_25 plaintext: 10056 (L79) -> 13035 (L150), NOT ctx1 19897
  wt_v25 = _gen_for("repair_p2_01_last_use_w1_reclaim/n3_whole_task")
  assert [b["bookmark"] for b in wt_v25] == [
    "LAST_USE_WHOLE_TASK_CONTROL/repair_p2_01_last_use_w1_reclaim",
    "LAST_USE_WHOLE_TASK_PEER_OPEN/repair_p2_01_last_use_w1_reclaim",
  ]
  assert (wt_v25[0]["edge"], wt_v25[0]["raw_line"], wt_v25[0]["owner"], wt_v25[0]["compressed"]) == (
    10056,
    79,
    "ctx0_gen0",
    None,
  )
  assert (wt_v25[1]["edge"], wt_v25[1]["raw_line"], wt_v25[1]["owner"], wt_v25[1]["compressed"]) == (
    13035,
    150,
    "ctx1_gen0",
    None,
  )

  # D1 v4_26 gzip: 10280 (L79) -> 11597 (L103), NOT ctx1 18676
  wt_v26 = _gen_for("profile/control_w1_last_use/n3_whole_task/cold/rep1")
  assert [b["bookmark"] for b in wt_v26] == ["LAST_USE_WHOLE_TASK_CONTROL", "LAST_USE_WHOLE_TASK_PEER_OPEN"]
  assert (wt_v26[0]["edge"], wt_v26[0]["raw_line"], wt_v26[0]["owner"], wt_v26[0]["compressed"]) == (
    10280,
    79,
    "ctx0_gen0",
    "gzip",
  )
  assert (wt_v26[1]["edge"], wt_v26[1]["raw_line"], wt_v26[1]["owner"], wt_v26[1]["compressed"]) == (
    11597,
    103,
    "ctx1_gen0",
    "gzip",
  )

  # D2: all four P1-05 legs
  es_peer = _gen_for("repair_p1_05_narrowed_end_scope/peer_ctx1_move_delayed")[0]
  assert (
    es_peer["edge"],
    es_peer["raw_line"],
    es_peer["owner"],
    es_peer["instance"],
    es_peer["track"],
    es_peer["phase"],
    es_peer["chain"],
    es_peer["op_seq"],
    es_peer["line_index"],
  ) == (8287, 33147, "ctx0_gen0", 1, "VME 1 / lease", 8, 0, 779, 0)
  for leg, exp_edge, exp_line in (
    ("baseline", 6553, 26210),
    ("related_store_held", 6803, 27210),
    ("disjoint_p_delayed", 6546, 26182),
  ):
    bm_es = _gen_for(f"repair_p1_05_narrowed_end_scope/{leg}")[0]
    assert (
      bm_es["edge"],
      bm_es["raw_line"],
      bm_es["owner"],
      bm_es["instance"],
      bm_es["track"],
      bm_es["phase"],
      bm_es["chain"],
      bm_es["op_seq"],
      bm_es["line_index"],
    ) == (exp_edge, exp_line, "ctx0_gen0", 0, "VME 0 / lease", 3, 0, 779, 0)

  # D3: ctrl_c, ctrl_f (n1 & n4), and cancel_reset_reuse_n4_bilateral
  cc = _gen_for("pipe_controls/ctrl_c_hold_c0_drain_n4")[0]
  assert (cc["owner"], cc["instance"], cc["chain"], cc["edge"]) == ("ctx0_gen0", 1, 3, 18666)
  cf4 = _gen_for("pipe_controls/ctrl_f_delay_write_final_y_n4")[0]
  assert (cf4["owner"], cf4["tag"], cf4["edge"], cf4["raw_line"]) == ("ctx0_gen0", "0x2c", 25786, 2427)
  cf1 = _gen_for("pipe_controls/ctrl_f_delay_write_final_y_n1")[0]
  assert (cf1["owner"], cf1["tag"], cf1["edge"], cf1["raw_line"]) == ("ctx0_gen0", "0xc", 11879, 655)
  cr_bms = _gen_for("cancel_reset_reuse_n4_bilateral/bilateral_simultaneous_cancel_and_poison")
  assert [b["edge"] for b in cr_bms] == [4359, 8001]
  assert "services.json aggregate late-echo rejection summary" in cr_bms[1]["summary"]
