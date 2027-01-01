"""Independent consumer-side semantic verification tests for V4-27 bookmarks (D1, D2, D3).

Exercises `_verify_bookmarks` directly (without trusting producer generators or external manifests)
using small, portable, self-contained fixtures across plaintext and `.jsonl.gz` streams:
- D1: Dual whole-task hold anchors (`LAST_USE_WHOLE_TASK_CONTROL*` + `LAST_USE_WHOLE_TASK_PEER_OPEN*`),
  rejecting end-of-run peer retirement with matching SHA+line+owner, anchor swap, early MATRIX_LAST_USE,
  non-zero lock, premature quota drop, sneak peer open, missing partner, duplicates, and relabeling.
- D2: Four `END_SCOPE` / `END_SCOPE_HELD` legs with `line_index`, `instance`, `track`, `phase`,
  `op_seq`, and active lease binding, rejecting same-edge peer-instance substitution and track mismatch.
- D3: Non-self-reported pre-registration for `ctrl_f_delay_write_final_y_n1/n4` and
  `ctrl_c_hold_c0_drain_n4` (target ctx/txn/final C0 D, baseline shift, WAIT/OUTPUT_READY and C2 AM0
  non-preemption), 11+11 continuous cancel/reset/reuse JSON anchors (`services.json` + `boundary.json`),
  static null-edge JSON counterexamples, generic JSONL instance/track and exact generation checks
  (no 16-bit low-bit guessing), cross-run path/header/row protection, anti-relabeling, anti-duplication,
  roster completeness, and strict verdict precedence (`3 > 1 > 2 > 0`).
"""

from __future__ import annotations

import copy
import gzip
import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest

from hardware.coral_nexus.verification.checkers.cu_v4_archive_verifier import (
  _verify_bookmarks,
  combine_verdicts,
)
from hardware.coral_nexus.verification.checkers.cu_v4_bookmark_check import (
  OFFICIAL_CANCEL_RUNS,
  OFFICIAL_END_SCOPE_LEGS,
  OFFICIAL_PIPE_CONTROL_CONTRACTS,
  OFFICIAL_WHOLE_TASK_RUNS,
)
from hardware.coral_nexus.verification.checkers.cu_v4_derived_trace import sha256_file
from pipeline_validator.cosim.run import REPO_ROOT


def _full_owner(
  ctx: int, gen: int, disp: int, *, tile: int = 0, lg: int = 0, rlg: int = 0, tid: int = 0, ch: int = 0
) -> dict[str, Any]:
  return {
    "tile_id": tile,
    "ctx_slot": ctx,
    "ctx_generation": gen,
    "task_key": {
      "launch_generation": lg,
      "root_launch_generation": rlg,
      "dispatch_ordinal": disp,
      "task_id": tid,
      "context_handle": ch,
    },
  }


def _hex_owner(ctx: int, gen: int, disp: int, *, tile: int = 0) -> dict[str, Any]:
  return {
    "tile_id": tile,
    "ctx_slot": ctx,
    "ctx_generation": hex(gen),
    "task_key": {
      "launch_generation": "0x0",
      "root_launch_generation": "0x0",
      "dispatch_ordinal": hex(disp),
      "task_id": "0x0",
      "context_handle": "0x0",
    },
  }


def _write_json(path: Path, doc: Mapping[str, Any]) -> str:
  path.parent.mkdir(parents=True, exist_ok=True)
  path.write_text(json.dumps(doc, indent=2, sort_keys=True) + "\n", encoding="utf-8")
  return sha256_file(path)


def _write_jsonl(path: Path, rows: Sequence[Mapping[str, Any]], *, gz: bool = False) -> str:
  path.parent.mkdir(parents=True, exist_ok=True)
  body = "".join(json.dumps(r, separators=(",", ":")) + "\n" for r in rows)
  if gz:
    with gzip.open(path, "wt", encoding="utf-8") as fh:
      fh.write(body)
  else:
    path.write_text(body, encoding="utf-8")
  return sha256_file(path)


def _write_capture_meta(
  cap_dir: Path,
  *,
  admissions: Sequence[Mapping[str, Any]],
  last_edge: int,
  extra_manifest: Mapping[str, Any] | None = None,
) -> str:
  man: dict[str, Any] = {
    "schema": "cn_cu_run_identity/v1",
    "mode": "passive",
    "nonce": f"nonce-{cap_dir.name}-{last_edge}",
    "admissions": list(admissions),
  }
  if extra_manifest:
    man.update(extra_manifest)
  man_sha = _write_json(cap_dir / "passive/manifest.json", man)
  win: dict[str, Any] = {
    "closed": True,
    "incomplete": None,
    "first_edge": 1,
    "admissions": list(admissions),
    "status": {"0": {"posedge_count": last_edge, "fatal_code": 0}},
  }
  _write_json(cap_dir / "passive/window.json", win)
  return man_sha


def _run_bm_check(
  root: Path,
  bookmarks: Sequence[Mapping[str, Any]],
  *,
  require_all_families: bool = False,
  bookmark_count: int | None = None,
) -> tuple[str, int, list[tuple[str, str]]]:
  bm_path = root / "derived/bookmarks.json"
  doc: dict[str, Any] = {
    "schema": "cn_cu_v4_bookmarks/v1",
    "bookmark_count": len(bookmarks) if bookmark_count is None else bookmark_count,
    "bookmarks": list(bookmarks),
  }
  _write_json(bm_path, doc)
  _, errs = _verify_bookmarks(root, bm_path, require_all_families=require_all_families)
  verdict, rc = combine_verdicts([v for v, _ in errs] or ["PASS"])
  return verdict, rc, errs


def _has_err(errs: Sequence[tuple[str, str]], verdict: str, substr: str) -> bool:
  return any(v == verdict and substr in m for v, m in errs)


# ---------------------------------------------------------------------------
# D1: Whole-task hold dual anchors (plaintext + gzip, non-hardcoded ctx/gen)
# ---------------------------------------------------------------------------
def _build_whole_task_fixture(
  root: Path,
  *,
  run_id: str,
  gz: bool,
  blocker_ctx: int,
  blocker_gen: int,
  peer_ctx: int,
  peer_gen: int,
  early_last_use: bool = False,
  lock_nonzero: bool = False,
  premature_quota_drop: bool = False,
  sneak_peer_open: bool = False,
) -> dict[str, Any]:
  wt = OFFICIAL_WHOLE_TASK_RUNS[run_id]
  cap_dir = root / wt.raw_capture_relpath
  b_ow_int = _full_owner(blocker_ctx, blocker_gen, 0)
  p_ow_int = _full_owner(peer_ctx, peer_gen, 1)
  b_ow_hex = _hex_owner(blocker_ctx, blocker_gen, 0)
  p_ow_hex = _hex_owner(peer_ctx, peer_gen, 1)
  last_edge = 900
  man_sha = _write_capture_meta(
    cap_dir,
    admissions=[{"frame_generation": 11, "owner": b_ow_int}, {"frame_generation": 12, "owner": p_ow_int}],
    last_edge=last_edge,
  )
  ext = ".gz" if gz else ""
  w1_rel = f"{wt.raw_capture_relpath}/passive/probe/w1_budget.jsonl{ext}"

  rows: list[dict[str, Any]] = [
    {"schema": "cn_cu_v4_w1_budget/v1", "run_identity_digest": man_sha, "instances": 3},
    {
      "seq": 1,
      "edge": None,
      "run": man_sha,
      "owner": b_ow_hex,
      "event_kind": "group_plan",
      "ticket_key": "0x101",
      "reserved_pairs": 0,
      "free_pairs": 3,
      "reserved_terminals": 0,
      "free_terminals": 14,
      "last_use_locked": 0,
    },
    {
      "seq": 2,
      "edge": None,
      "run": man_sha,
      "owner": b_ow_hex,
      "event_kind": "group_admit",
      "ticket_key": "0x101",
      "reserved_pairs": 2,
      "free_pairs": 1,
      "reserved_terminals": 6,
      "free_terminals": 8,
      "last_use_locked": 0,
    },
    {
      "seq": 3,
      "edge": 120,
      "run": man_sha,
      "owner": b_ow_hex,
      "event_kind": "tile_phase_open",
      "ticket_key": "0xb",
      "reserved_pairs": 2,
      "free_pairs": 1,
      "reserved_terminals": 6,
      "free_terminals": 8,
      "last_use_locked": 0,
    },
    {
      "seq": 4,
      "edge": 240,
      "run": man_sha,
      "owner": b_ow_hex,
      "event_kind": "tile_phase_release",
      "ticket_key": "0xb",
      "reserved_pairs": 2,
      "free_pairs": 1,
      "reserved_terminals": 6,
      "free_terminals": 8,
      "last_use_locked": 1 if lock_nonzero else 0,
    },
  ]
  next_seq = 5
  if premature_quota_drop:
    rows.append(
      {
        "seq": next_seq,
        "edge": 300,
        "run": man_sha,
        "owner": None,
        "event_kind": "tile_g2t_ctrl",
        "ticket_key": "0x1",
        "reserved_pairs": 0,
        "free_pairs": 3,
        "reserved_terminals": 0,
        "free_terminals": 14,
        "last_use_locked": 0,
      }
    )
    next_seq += 1
  if early_last_use:
    rows.append(
      {
        "seq": next_seq,
        "edge": 310,
        "run": man_sha,
        "owner": b_ow_hex,
        "event_kind": "tile_matrix_last_use_commit",
        "ticket_key": "0xb",
        "reserved_pairs": 0,
        "free_pairs": 3,
        "reserved_terminals": 0,
        "free_terminals": 14,
        "last_use_locked": 0,
      }
    )
    next_seq += 1

  retire_line = len(rows) + 1
  retire_edge = 410
  rows.append(
    {
      "seq": next_seq,
      "edge": retire_edge,
      "run": man_sha,
      "owner": b_ow_hex,
      "event_kind": "tile_retire",
      "ticket_key": hex(11),
      "reserved_pairs": 0,
      "free_pairs": 3,
      "reserved_terminals": 0,
      "free_terminals": 14,
      "last_use_locked": 0,
    }
  )
  next_seq += 1
  rows.extend(
    [
      {
        "seq": next_seq,
        "edge": None,
        "run": man_sha,
        "owner": b_ow_hex,
        "event_kind": "group_retire",
        "ticket_key": "0x101",
        "reserved_pairs": 0,
        "free_pairs": 3,
        "reserved_terminals": 0,
        "free_terminals": 14,
        "last_use_locked": 0,
      },
      {
        "seq": next_seq + 1,
        "edge": None,
        "run": man_sha,
        "owner": p_ow_hex,
        "event_kind": "group_plan",
        "ticket_key": "0x202",
        "reserved_pairs": 0,
        "free_pairs": 3,
        "reserved_terminals": 0,
        "free_terminals": 14,
        "last_use_locked": 0,
      },
      {
        "seq": next_seq + 2,
        "edge": None,
        "run": man_sha,
        "owner": p_ow_hex,
        "event_kind": "group_admit",
        "ticket_key": "0x202",
        "reserved_pairs": 2,
        "free_pairs": 1,
        "reserved_terminals": 6,
        "free_terminals": 8,
        "last_use_locked": 0,
      },
    ]
  )
  next_seq += 3
  peer_open_line = len(rows) + 1
  peer_open_edge = 390 if sneak_peer_open else 560
  rows.append(
    {
      "seq": next_seq,
      "edge": peer_open_edge,
      "run": man_sha,
      "owner": p_ow_hex,
      "event_kind": "tile_phase_open",
      "ticket_key": "0xc",
      "reserved_pairs": 2,
      "free_pairs": 1,
      "reserved_terminals": 6,
      "free_terminals": 8,
      "last_use_locked": 0,
    }
  )
  next_seq += 1
  rows.append(
    {
      "seq": next_seq,
      "edge": 700,
      "run": man_sha,
      "owner": p_ow_hex,
      "event_kind": "tile_phase_release",
      "ticket_key": "0xc",
      "reserved_pairs": 2,
      "free_pairs": 1,
      "reserved_terminals": 6,
      "free_terminals": 8,
      "last_use_locked": 0,
    }
  )
  next_seq += 1
  peer_retire_line = len(rows) + 1
  peer_retire_edge = 820
  rows.extend(
    [
      {
        "seq": next_seq,
        "edge": peer_retire_edge,
        "run": man_sha,
        "owner": p_ow_hex,
        "event_kind": "tile_retire",
        "ticket_key": hex(12),
        "reserved_pairs": 0,
        "free_pairs": 3,
        "reserved_terminals": 0,
        "free_terminals": 14,
        "last_use_locked": 0,
      },
      {
        "seq": next_seq + 1,
        "edge": None,
        "run": man_sha,
        "owner": p_ow_hex,
        "event_kind": "group_retire",
        "ticket_key": "0x202",
        "reserved_pairs": 0,
        "free_pairs": 3,
        "reserved_terminals": 0,
        "free_terminals": 14,
        "last_use_locked": 0,
      },
      {"complete": True, "records": next_seq + 1},
    ]
  )
  w1_sha = _write_jsonl(root / w1_rel, rows, gz=gz)
  comp = "gzip" if gz else None
  bm_ctrl = {
    "bookmark": wt.control_bookmark,
    "family": "LAST_USE_COUNTEREXAMPLE",
    "kind": "counterexample",
    "case": wt.case,
    "mode": wt.mode,
    "run": wt.run_id,
    "edge": retire_edge,
    "track": f"Task ctx{blocker_ctx} (W1/phase/retire)",
    "owner": f"ctx{blocker_ctx}_gen{blocker_gen}",
    "instance": None,
    "phase": "whole_task_hold",
    "chain": None,
    "pc": None,
    "tag": None,
    "summary": "blocker whole-task hold retire",
    "raw_file": w1_rel,
    "compressed": comp,
    "raw_line": retire_line,
    "line_index": 0,
    "raw_sha256": w1_sha,
  }
  bm_peer = {
    "bookmark": wt.peer_open_bookmark,
    "family": "LAST_USE_COUNTEREXAMPLE",
    "kind": "counterexample",
    "case": wt.case,
    "mode": wt.mode,
    "run": wt.run_id,
    "edge": peer_open_edge,
    "track": f"Task ctx{peer_ctx} (W1/phase/retire)",
    "owner": f"ctx{peer_ctx}_gen{peer_gen}",
    "instance": None,
    "phase": "whole_task_peer_open",
    "chain": None,
    "pc": None,
    "tag": None,
    "summary": "peer first tile_phase_open after blocker retire",
    "raw_file": w1_rel,
    "compressed": comp,
    "raw_line": peer_open_line,
    "line_index": 0,
    "raw_sha256": w1_sha,
  }
  return {
    "wt": wt,
    "w1_rel": w1_rel,
    "w1_sha": w1_sha,
    "bm_ctrl": bm_ctrl,
    "bm_peer": bm_peer,
    "peer_retire_line": peer_retire_line,
    "peer_retire_edge": peer_retire_edge,
  }


def test_d1_whole_task_dual_anchors_plaintext_gzip_and_adversarial_tampers(tmp_path: Path) -> None:
  # 1. Clean plaintext (swapped ctx1 blocker -> ctx0 peer, non-zero gens) & clean gzip pass!
  root = tmp_path / "d1_clean"
  f_v25 = _build_whole_task_fixture(
    root,
    run_id="repair_p2_01_last_use_w1_reclaim/n3_whole_task",
    gz=False,
    blocker_ctx=1,
    blocker_gen=2,
    peer_ctx=0,
    peer_gen=3,
  )
  f_v26 = _build_whole_task_fixture(
    root,
    run_id="profile/control_w1_last_use/n3_whole_task/cold/rep1",
    gz=True,
    blocker_ctx=0,
    blocker_gen=5,
    peer_ctx=1,
    peer_gen=7,
  )
  v, rc, errs = _run_bm_check(
    root, [f_v25["bm_ctrl"], f_v25["bm_peer"], f_v26["bm_ctrl"], f_v26["bm_peer"]]
  )
  assert (v, rc, errs) == ("PASS", 0, [])

  # 2. Old D1 bug with matching SHA + raw_line + owner + track -> point control at final peer retire!
  bm_end_retire = copy.deepcopy(f_v25["bm_ctrl"])
  bm_end_retire["edge"] = f_v25["peer_retire_edge"]
  bm_end_retire["raw_line"] = f_v25["peer_retire_line"]
  bm_end_retire["owner"] = "ctx0_gen3"
  bm_end_retire["track"] = "Task ctx0 (W1/phase/retire)"
  v, rc, errs = _run_bm_check(root, [bm_end_retire, f_v25["bm_peer"]])
  assert (v, rc) == ("FAIL", 1)
  assert _has_err(errs, "FAIL", "blocker tile_retire")

  # 3. Swap hold vs peer anchors (each matches its raw line & owner) -> FAIL
  sw_ctrl = {
    **f_v25["bm_ctrl"],
    "edge": f_v25["bm_peer"]["edge"],
    "raw_line": f_v25["bm_peer"]["raw_line"],
    "owner": f_v25["bm_peer"]["owner"],
    "track": f_v25["bm_peer"]["track"],
  }
  sw_peer = {
    **f_v25["bm_peer"],
    "edge": f_v25["bm_ctrl"]["edge"],
    "raw_line": f_v25["bm_ctrl"]["raw_line"],
    "owner": f_v25["bm_ctrl"]["owner"],
    "track": f_v25["bm_ctrl"]["track"],
  }
  v, rc, errs = _run_bm_check(root, [sw_ctrl, sw_peer])
  assert (v, rc) == ("FAIL", 1)
  assert _has_err(errs, "FAIL", "must precede peer phase_open")

  # 4. Delete peer-open anchor even in local mode -> INCOMPLETE (2)
  v, rc, errs = _run_bm_check(root, [f_v25["bm_ctrl"]])
  assert (v, rc) == ("INCOMPLETE", 2)
  assert _has_err(errs, "INCOMPLETE", "missing required whole-task peer-open bookmark")

  # 5. Duplicate control bookmark -> FAIL (1)
  v, rc, errs = _run_bm_check(root, [f_v25["bm_ctrl"], copy.deepcopy(f_v25["bm_ctrl"]), f_v25["bm_peer"]])
  assert (v, rc) == ("FAIL", 1)
  assert _has_err(errs, "FAIL", "duplicate (run, bookmark)")

  # 6. Wrong suffix / label relabeling -> input_error (3)
  bad_suf = {**f_v25["bm_ctrl"], "bookmark": "LAST_USE_WHOLE_TASK_CONTROL"}
  v, rc, errs = _run_bm_check(root, [bad_suf, f_v25["bm_peer"]])
  assert (v, rc) == ("input_error", 3)
  bad_fam = {**f_v25["bm_ctrl"], "family": "LAST_USE", "kind": "positive"}
  v, rc, errs = _run_bm_check(root, [bad_fam, f_v25["bm_peer"]])
  assert (v, rc) == ("input_error", 3)

  # 7. Cross-run raw_file swap (point n3_whole_task to n3_peer_wake) -> input_error (3)
  wake_rel = (
    "v4_25/architecture/repair_p2_01_last_use_w1_reclaim/n3_peer_wake/passive/probe/w1_budget.jsonl"
  )
  wake_sha = _write_jsonl(root / wake_rel, [{"schema": "cn_cu_v4_w1_budget/v1", "instances": 3}])
  bm_xrun = {**f_v25["bm_ctrl"], "raw_file": wake_rel, "raw_sha256": wake_sha}
  v, rc, errs = _run_bm_check(root, [bm_xrun, f_v25["bm_peer"]])
  assert (v, rc) == ("input_error", 3)
  assert _has_err(errs, "input_error", "cross-run path substitution")

  # 8. Gzip compressed flag mismatch -> FAIL (1)
  bad_comp = {**f_v26["bm_ctrl"], "compressed": None}
  v, rc, errs = _run_bm_check(root, [bad_comp, f_v26["bm_peer"]])
  assert (v, rc) == ("FAIL", 1)
  assert _has_err(errs, "FAIL", "compressed None != 'gzip'")

  # 9. Early MATRIX_LAST_USE, last_use_locked!=0, premature quota drop, sneak peer open -> FAIL (1)
  for case_lbl, kw, expect_sub in (
    ("early_lu", {"early_last_use": True}, "MATRIX_LAST_USE"),
    ("locked", {"lock_nonzero": True}, "last_use_locked"),
    ("drop", {"premature_quota_drop": True}, "unique whole-task hold handoff"),
    ("sneak", {"sneak_peer_open": True}, "unique whole-task hold handoff"),
  ):
    sub_root = tmp_path / f"d1_{case_lbl}"
    fx = _build_whole_task_fixture(
      sub_root,
      run_id="repair_p2_01_last_use_w1_reclaim/n3_whole_task",
      gz=False,
      blocker_ctx=0,
      blocker_gen=0,
      peer_ctx=1,
      peer_gen=0,
      **kw,
    )
    v, rc, errs = _run_bm_check(sub_root, [fx["bm_ctrl"], fx["bm_peer"]])
    assert (v, rc) == ("FAIL", 1), (case_lbl, errs)
    assert _has_err(errs, "FAIL", expect_sub), (case_lbl, errs)


# ---------------------------------------------------------------------------
# D2: Four END_SCOPE / END_SCOPE_HELD legs + same-edge peer-instance tamper
# ---------------------------------------------------------------------------
def _build_end_scope_fixture(
  root: Path,
  *,
  peer_delayed_ctx: int = 1,
  peer_leg_target_inst: int = 3,
  peer_leg_phase: int = 13,
  peer_leg_op_seq: int = 912,
  peer_leg_line_index: int = 1,
) -> dict[str, Any]:
  idx_rel = "v4_25/architecture/repair_p1_05_narrowed_end_scope/case_index.json"
  _write_json(
    root / idx_rel, {"legs": list(OFFICIAL_END_SCOPE_LEGS.keys()), "peer_delayed_ctx": peer_delayed_ctx}
  )
  bms: dict[str, dict[str, Any]] = {}
  peer_same_edge_row: dict[str, Any] = {}
  for leg, (bm_name, fam, kind, is_peer) in OFFICIAL_END_SCOPE_LEGS.items():
    cap_rel = f"v4_25/architecture/repair_p1_05_narrowed_end_scope/{leg}"
    cap_dir = root / cap_rel
    if not is_peer:
      tgt_ctx, tgt_gen = 0, 1
      inst, pgen, op_seq, lidx, end_edge = 0, 4, 512, 0, 220
      adms = [{"frame_generation": 1, "owner": _full_owner(tgt_ctx, tgt_gen, 0)}]
    else:
      tgt_ctx = 1 if peer_delayed_ctx == 0 else 0
      tgt_gen = 4
      inst = peer_leg_target_inst
      pgen = peer_leg_phase
      op_seq = peer_leg_op_seq
      lidx = peer_leg_line_index
      end_edge = 330
      adms = [
        {"frame_generation": 1, "owner": _full_owner(peer_delayed_ctx, 0, 0)},
        {"frame_generation": 2, "owner": _full_owner(tgt_ctx, tgt_gen, 1)},
      ]
    man_sha = _write_capture_meta(cap_dir, admissions=adms, last_edge=500)
    w1_rows: list[dict[str, Any]] = [
      {"schema": "cn_cu_v4_w1_budget/v1", "run_identity_digest": man_sha, "instances": 4},
      {
        "seq": 0,
        "edge": 100,
        "run": man_sha,
        "owner": _hex_owner(tgt_ctx, tgt_gen, 1 if is_peer else 0),
        "event_kind": "tile_phase_open",
        "phase_grant_mask": hex(1 << inst),
        "phase_generation": pgen,
      },
      {
        "seq": 1,
        "edge": 450,
        "run": man_sha,
        "owner": _hex_owner(tgt_ctx, tgt_gen, 1 if is_peer else 0),
        "event_kind": "tile_phase_release",
        "phase_grant_mask": hex(1 << inst),
        "phase_generation": pgen,
      },
      {"complete": True, "records": 2},
    ]
    _write_jsonl(cap_dir / "passive/probe/w1_budget.jsonl", w1_rows)

    ed_rows: list[dict[str, Any]] = [
      {"schema": "cn_cu_edges/v1", "run_identity_digest": man_sha},
      {
        "edge": 100,
        "run": man_sha,
        "tile": 0,
        "instance": 0,
        "owner": None,
        "phase_generation": None,
        "chains": [],
        "transport": [
          {
            "stage": "phase_open",
            "owner": _full_owner(tgt_ctx, tgt_gen, 1 if is_peer else 0),
            "grant_generation": pgen,
            "mapping": [1 << inst],
          }
        ],
      },
    ]
    if is_peer:
      peer_inst = 0 if inst != 0 else 1
      peer_line = len(ed_rows) + 1
      ed_rows.append(
        {
          "edge": end_edge,
          "run": man_sha,
          "tile": 0,
          "instance": peer_inst,
          "owner": _full_owner(peer_delayed_ctx, 0, 0),
          "phase_generation": 2,
          "chains": [{"logical_chain": 0, "end": 1, "op_seq": 701}],
          "transport": [],
        }
      )
      peer_same_edge_row = {
        "line": peer_line,
        "edge": end_edge,
        "instance": peer_inst,
        "owner": f"ctx{peer_delayed_ctx}_gen0",
        "phase": 2,
        "op_seq": 701,
      }
    chains_arr: list[dict[str, Any]] = []
    if lidx > 0:
      chains_arr.append({"logical_chain": 1, "end": 0, "op_seq": 100})
    chains_arr.append({"logical_chain": 0, "end": 1, "op_seq": op_seq})
    tgt_line = len(ed_rows) + 1
    ed_rows.append(
      {
        "edge": end_edge,
        "run": man_sha,
        "tile": 0,
        "instance": inst,
        "owner": _full_owner(tgt_ctx, tgt_gen, 1 if is_peer else 0),
        "phase_generation": pgen,
        "chains": chains_arr,
        "transport": [],
      }
    )
    ed_rows.append({"event": "end", "complete": True})
    ed_rel = f"{cap_rel}/passive/edges.jsonl"
    ed_sha = _write_jsonl(root / ed_rel, ed_rows)
    bms[leg] = {
      "bookmark": bm_name,
      "family": fam,
      "kind": kind,
      "case": "repair_p1_05_narrowed_end_scope",
      "mode": leg,
      "run": f"repair_p1_05_narrowed_end_scope/{leg}",
      "edge": end_edge,
      "track": f"VME {inst} / lease",
      "owner": f"ctx{tgt_ctx}_gen{tgt_gen}",
      "instance": inst,
      "phase": pgen,
      "chain": 0,
      "op_seq": op_seq,
      "pc": None,
      "tag": None,
      "summary": f"END_SCOPE {leg}",
      "raw_file": ed_rel,
      "compressed": None,
      "raw_line": tgt_line,
      "line_index": lidx,
      "raw_sha256": ed_sha,
    }
  return {"bms": bms, "peer_row": peer_same_edge_row, "idx_path": root / idx_rel}


def test_d2_end_scope_four_legs_and_same_edge_peer_track_tamper(tmp_path: Path) -> None:
  root = tmp_path / "d2"
  fx = _build_end_scope_fixture(root)
  bms = fx["bms"]
  v, rc, errs = _run_bm_check(root, list(bms.values()))
  assert (v, rc, errs) == ("PASS", 0, [])

  # 1. Old D2 bug: keep target raw_line, put wrong instance=0 & track="VME 0 / lease" -> FAIL
  bm_wrong_tr = {**bms["peer_ctx1_move_delayed"], "instance": 0, "track": "VME 0 / lease"}
  v, rc, errs = _run_bm_check(root, [bm_wrong_tr])
  assert (v, rc) == ("FAIL", 1)
  assert _has_err(errs, "FAIL", "instance 0 != raw edges C0 instance 3")

  # 2. Same-edge peer-instance substitution with matching SHA + line + owner + instance + track -> FAIL
  pr = fx["peer_row"]
  bm_peer_sub = {
    **bms["peer_ctx1_move_delayed"],
    "raw_line": pr["line"],
    "edge": pr["edge"],
    "instance": pr["instance"],
    "track": f"VME {pr['instance']} / lease",
    "owner": pr["owner"],
    "phase": pr["phase"],
    "op_seq": pr["op_seq"],
    "line_index": 0,
  }
  v, rc, errs = _run_bm_check(root, [bm_peer_sub])
  assert (v, rc) == ("FAIL", 1)
  assert _has_err(errs, "FAIL", "owner 'ctx1_gen0' != target 'ctx0_gen4'")
  assert _has_err(errs, "FAIL", "instance 0 != raw edges C0 instance 3")

  # 3. Wrong line_index / phase / op_seq -> FAIL
  for fld, bad_val, sub in (
    ("line_index", 0, "line_index 0 != chains index 1"),
    ("phase", 8, "phase 8 != raw phase_generation 13"),
    ("op_seq", 779, "op_seq 779 != raw chain.op_seq 912"),
  ):
    bm_bad = {**bms["peer_ctx1_move_delayed"], fld: bad_val}
    v, rc, errs = _run_bm_check(root, [bm_bad])
    assert (v, rc) == ("FAIL", 1), (fld, errs)
    assert _has_err(errs, "FAIL", sub), (fld, errs)

  # 4. Tamper case_index.json (drop leg OR peer_delayed_ctx != 1 even under require_all_families=False) -> 3
  idx_p: Path = fx["idx_path"]
  orig_idx = idx_p.read_text(encoding="utf-8")
  _write_json(idx_p, {"legs": ["baseline"], "peer_delayed_ctx": 1})
  v, rc, errs = _run_bm_check(root, [bms["baseline"]])
  assert (v, rc) == ("input_error", 3)
  assert _has_err(errs, "input_error", "missing pre-registered")
  _write_json(idx_p, {"legs": list(OFFICIAL_END_SCOPE_LEGS.keys()), "peer_delayed_ctx": 0})
  v, rc, errs = _run_bm_check(root, [bms["peer_ctx1_move_delayed"]])
  assert (v, rc) == ("input_error", 3)
  assert _has_err(errs, "input_error", "peer_delayed_ctx=0 != 1")

  # 5. Missing case_index.json or missing w1_budget.jsonl -> INCOMPLETE (2) (never bypassed locally)
  idx_p.unlink()
  v, rc, errs = _run_bm_check(root, [bms["baseline"]])
  assert (v, rc) == ("INCOMPLETE", 2)
  idx_p.write_text(orig_idx, encoding="utf-8")
  w1_p = root / "v4_25/architecture/repair_p1_05_narrowed_end_scope/baseline/passive/probe/w1_budget.jsonl"
  w1_bak = w1_p.read_bytes()
  w1_p.unlink()
  v, rc, errs = _run_bm_check(root, [bms["baseline"]])
  assert (v, rc) == ("INCOMPLETE", 2)
  assert _has_err(errs, "INCOMPLETE", "w1_budget.jsonl")
  w1_p.write_bytes(w1_bak)


# ---------------------------------------------------------------------------
# D3: ctrl_f (n1 & n4) non-self-reported pre-reg, peer ACK spoof, baseline/WAIT
# ---------------------------------------------------------------------------
def _build_pipe_ctrl_f_fixture(
  root: Path,
  *,
  control_name: str,
  base_ack: int,
  ctrl_ack: int,
  min_shift: int = 200,
  peer_ack: int | None = None,
  break_wait: bool = False,
  break_output_ready: bool = False,
  skip_baseline: bool = False,
) -> dict[str, Any]:
  contract = OFFICIAL_PIPE_CONTROL_CONTRACTS[control_name]
  idx_rel = "v4_25/architecture/pipe_controls/case_index.json"
  idx_path = root / idx_rel
  existing_ctrls: dict[str, Any] = {}
  if idx_path.is_file():
    existing_ctrls = dict(json.loads(idx_path.read_text(encoding="utf-8")).get("controls", {}))
  existing_ctrls[control_name] = {
    "control_kind": contract.control_kind,
    "ctx_slot": contract.target_ctx_slot,
    "instances": contract.instances,
    "ctrl_subdir": control_name,
    "base_relpath": contract.baseline_relpath,
    "kwargs": {"min_shift": min_shift},
  }
  _write_json(idx_path, {"controls": existing_ctrls})

  def _write_mfe_cap(
    cap_rel: str,
    *,
    ack_edge: int,
    add_peer_ack: int | None,
    nonce_tag: str,
    bad_wait: bool = False,
    bad_or: bool = False,
  ) -> dict[str, Any]:
    cap_dir = root / cap_rel
    ow0 = _full_owner(0, 0, 0)
    ow0_h = _hex_owner(0, 0, 0)
    adms: list[dict[str, Any]] = [{"frame_generation": 1, "owner": ow0}]
    if contract.instances == 4:
      adms.append({"frame_generation": 2, "owner": _full_owner(1, 0, 1)})
    last_e = max(ack_edge, add_peer_ack or 0) + 100
    man_sha = _write_capture_meta(
      cap_dir, admissions=adms, last_edge=last_e, extra_manifest={"tag": nonce_tag}
    )
    rows: list[dict[str, Any]] = [
      {"schema": "cn_cu_v4_mfe_w6/v1", "run_identity_digest": man_sha, "instances": contract.instances},
      {
        "seq": 0,
        "edge": ack_edge - 80,
        "run": man_sha,
        "owner": ow0_h,
        "txn_id": "0x2c",
        "event_kind": "submit",
        "direction": "outbound",
        "l2_offset": 3008,
        "frame_offset": 13760,
        "remote_ack": 0,
        "terminal_id": "0x900000006",
      },
      {
        "seq": 1,
        "edge": ack_edge - 10,
        "run": man_sha,
        "owner": ow0_h,
        "txn_id": "0x2c",
        "event_kind": "local_close",
        "direction": "outbound",
        "l2_offset": 3008,
        "frame_offset": 13760,
        "remote_ack": 0,
        "terminal_id": "0x1bf",
      },
    ]
    ack_line = len(rows) + 1
    rows.append(
      {
        "seq": 2,
        "edge": ack_edge,
        "run": man_sha,
        "owner": ow0_h,
        "txn_id": "0x2c",
        "event_kind": "remote_write_ack",
        "direction": "outbound",
        "l2_offset": 3008,
        "frame_offset": 13760,
        "remote_ack": 1,
        "terminal_id": "0x1bf",
      }
    )
    wait_edge = (ack_edge - 2) if bad_wait else (ack_edge + 4)
    rows.extend(
      [
        {
          "seq": 3,
          "edge": ack_edge + 4,
          "run": man_sha,
          "owner": ow0_h,
          "txn_id": "0x2c",
          "event_kind": "terminal_store",
          "direction": "control",
          "remote_ack": 0,
          "terminal_id": "0x900000006",
          "w6_state": 1,
        },
        {
          "seq": 4,
          "edge": wait_edge,
          "run": man_sha,
          "owner": ow0_h,
          "txn_id": "0x0",
          "event_kind": "wait_release",
          "direction": "control",
          "remote_ack": 0,
          "terminal_id": "0x900000006",
          "w6_state": 1,
          "wait_event": "0x900000006",
        },
      ]
    )
    peer_info: dict[str, Any] = {}
    if add_peer_ack is not None and contract.instances == 4:
      ow1_h = _hex_owner(1, 0, 1)
      rows.append(
        {
          "seq": 5,
          "edge": add_peer_ack - 50,
          "run": man_sha,
          "owner": ow1_h,
          "txn_id": "0x31",
          "event_kind": "submit",
          "direction": "outbound",
          "l2_offset": 2048,
          "frame_offset": 13760,
          "remote_ack": 0,
          "terminal_id": "0x900000009",
        }
      )
      peer_line = len(rows) + 1
      rows.append(
        {
          "seq": 6,
          "edge": add_peer_ack,
          "run": man_sha,
          "owner": ow1_h,
          "txn_id": "0x31",
          "event_kind": "remote_write_ack",
          "direction": "outbound",
          "l2_offset": 2048,
          "frame_offset": 13760,
          "remote_ack": 1,
          "terminal_id": "0x1ff",
        }
      )
      peer_info = {"line": peer_line, "edge": add_peer_ack, "txn_id": "0x31"}
    rows.append({"complete": True, "records": len(rows) - 1})
    mfe_rel = f"{cap_rel}/passive/probe/mfe_w6.jsonl"
    mfe_sha = _write_jsonl(root / mfe_rel, rows)
    or_edge = (ack_edge - 1) if bad_or else (ack_edge + 10)
    _write_json(
      cap_dir / "passive/boundary.json",
      {
        "session": man_sha,
        "last_edge": last_e,
        "messages": [
          {
            "edge": or_edge,
            "type": "PHASE_SIGNAL",
            "fields": {
              "direction": "output_ready",
              "launch_generation": 0,
              "root_launch_generation": 0,
              "dispatch_ordinal": 0,
              "task_id": 0,
              "context_handle": 0,
            },
          }
        ],
      },
    )
    return {"mfe_rel": mfe_rel, "mfe_sha": mfe_sha, "ack_line": ack_line, "peer": peer_info}

  if not skip_baseline:
    _write_mfe_cap(
      contract.baseline_capture_relpath,
      ack_edge=base_ack,
      add_peer_ack=None,
      nonce_tag=f"base-{control_name}",
    )
  ctrl_cap = f"v4_25/architecture/pipe_controls/{control_name}"
  cinfo = _write_mfe_cap(
    ctrl_cap,
    ack_edge=ctrl_ack,
    add_peer_ack=peer_ack,
    nonce_tag=f"ctrl-{control_name}",
    bad_wait=break_wait,
    bad_or=break_output_ready,
  )
  bm = {
    "bookmark": contract.bookmark_name,
    "family": contract.family,
    "kind": contract.kind,
    "case": "pipe_controls",
    "mode": control_name,
    "run": contract.run_id,
    "edge": ctrl_ack,
    "track": "MFE ctx0 outbound",
    "owner": "ctx0_gen0",
    "instance": None,
    "phase": "outbound_publish_delayed_target",
    "chain": None,
    "pc": None,
    "tag": "0x2c",
    "summary": "ctrl_f delayed final Y",
    "raw_file": cinfo["mfe_rel"],
    "compressed": None,
    "raw_line": cinfo["ack_line"],
    "line_index": 0,
    "raw_sha256": cinfo["mfe_sha"],
  }
  return {"bm": bm, "peer": cinfo["peer"], "idx_path": idx_path}


def test_d3_ctrl_f_n1_and_n4_target_ctx_baseline_and_publish_chain(tmp_path: Path) -> None:
  root = tmp_path / "ctrl_f"
  f_n1 = _build_pipe_ctrl_f_fixture(
    root, control_name="ctrl_f_delay_write_final_y_n1", base_ack=500, ctrl_ack=850
  )
  f_n4 = _build_pipe_ctrl_f_fixture(
    root, control_name="ctrl_f_delay_write_final_y_n4", base_ack=1000, ctrl_ack=1400, peer_ack=1750
  )
  v, rc, errs = _run_bm_check(root, [f_n1["bm"], f_n4["bm"]])
  assert (v, rc, errs) == ("PASS", 0, [])

  # 1. Exact old D3 bug: substitute uninjected peer ctx1 0x31@1750 with matching SHA+line+owner+tag -> FAIL
  peer = f_n4["peer"]
  bm_peer_spoof = {
    **f_n4["bm"],
    "edge": peer["edge"],
    "raw_line": peer["line"],
    "owner": "ctx1_gen0",
    "track": "MFE ctx1 outbound",
    "tag": peer["txn_id"],
  }
  v, rc, errs = _run_bm_check(root, [bm_peer_spoof])
  assert (v, rc) == ("FAIL", 1)
  assert _has_err(errs, "FAIL", "pre-registered target 'ctx0_gen0'")
  assert _has_err(errs, "FAIL", "target final Y txn '0x2c'")

  # 2. Tamper case_index.json (ctx_slot=1, arbitrary base_relpath, min_shift=0) -> input_error (3)
  idx_p: Path = f_n4["idx_path"]
  orig_idx = idx_p.read_text(encoding="utf-8")
  for mut_lbl, mut_fn, sub in (
    ("ctx", lambda c: c.__setitem__("ctx_slot", 1), "non-self-reported pre-registered 0"),
    ("base", lambda c: c.__setitem__("base_relpath", "architecture/fake/full_pool"), "arbitrary baseline"),
    ("shift0", lambda c: c["kwargs"].__setitem__("min_shift", 0), "cannot weaken or zero min_shift"),
  ):
    doc = json.loads(orig_idx)
    mut_fn(doc["controls"]["ctrl_f_delay_write_final_y_n4"])
    _write_json(idx_p, doc)
    v, rc, errs = _run_bm_check(root, [f_n4["bm"]])
    assert (v, rc) == ("input_error", 3), (mut_lbl, errs)
    assert _has_err(errs, "input_error", sub), (mut_lbl, errs)
  idx_p.write_text(orig_idx, encoding="utf-8")

  # 3. Insufficient baseline shift (+100 < 200) -> FAIL (1)
  r_small = tmp_path / "ctrl_f_small_shift"
  fs = _build_pipe_ctrl_f_fixture(
    r_small, control_name="ctrl_f_delay_write_final_y_n1", base_ack=500, ctrl_ack=600
  )
  v, rc, errs = _run_bm_check(r_small, [fs["bm"]])
  assert (v, rc) == ("FAIL", 1)
  assert _has_err(errs, "FAIL", "baseline shift 100")

  # 4. Broken WAIT / OUTPUT_READY publish chain -> FAIL (1)
  for lbl, kw in (("bad_wait", {"break_wait": True}), ("bad_or", {"break_output_ready": True})):
    r_b = tmp_path / f"ctrl_f_{lbl}"
    fb = _build_pipe_ctrl_f_fixture(
      r_b, control_name="ctrl_f_delay_write_final_y_n1", base_ack=500, ctrl_ack=850, **kw
    )
    v, rc, errs = _run_bm_check(r_b, [fb["bm"]])
    assert (v, rc) == ("FAIL", 1), (lbl, errs)
    assert _has_err(errs, "FAIL", "broken Y publish chain"), (lbl, errs)

  # 5. Missing baseline capture -> INCOMPLETE (2)
  r_miss = tmp_path / "ctrl_f_no_base"
  fm = _build_pipe_ctrl_f_fixture(
    r_miss, control_name="ctrl_f_delay_write_final_y_n1", base_ack=500, ctrl_ack=850, skip_baseline=True
  )
  v, rc, errs = _run_bm_check(r_miss, [fm["bm"]])
  assert (v, rc) == ("INCOMPLETE", 2)


# ---------------------------------------------------------------------------
# D3: ctrl_c (n4) final C0 D binding, baseline delta & C2 AM0 non-preemption
# ---------------------------------------------------------------------------
def _build_pipe_ctrl_c_fixture(
  root: Path,
  *,
  base_c0_drain: int = 800,
  ctrl_c0_drain: int = 1060,
  min_shift: int = 150,
  preempt_c2_open: bool = False,
  preempt_c2_mac: bool = False,
  skip_baseline: bool = False,
) -> dict[str, Any]:
  contract = OFFICIAL_PIPE_CONTROL_CONTRACTS["ctrl_c_hold_c0_drain_n4"]
  idx_rel = "v4_25/architecture/pipe_controls/case_index.json"
  idx_path = root / idx_rel
  _write_json(
    idx_path,
    {
      "controls": {
        "ctrl_c_hold_c0_drain_n4": {
          "control_kind": contract.control_kind,
          "ctx_slot": contract.target_ctx_slot,
          "instances": contract.instances,
          "ctrl_subdir": "ctrl_c_hold_c0_drain_n4",
          "base_relpath": contract.baseline_relpath,
          "release_relpath": "architecture/triple_lmd_n4_2plus2/pkg/release_A",
          "slots_by_ctx": {"0": "A", "1": "B"},
          "kwargs": {"min_shift": min_shift},
        }
      }
    },
  )
  # Slot A policy: 6 chains across logical_slot 0 (ch 0,1,2) and logical_slot 1 (ch 3,4,5)
  _write_json(
    root / "v4_25/architecture/triple_lmd_n4_2plus2/pkg/release_A/A/package.json",
    {
      "binding_manifest": {
        "kernels": [
          {
            "setup_policy": {
              "actions": [
                {"kind": "phase", "instances": 2, "event": 0},
                {"kind": "chain", "logical_slot": 0, "bank": 0, "event": 1},
                {"kind": "chain", "logical_slot": 0, "bank": 1, "event": 2},
                {"kind": "chain", "logical_slot": 0, "bank": 0, "event": 3},
                {"kind": "chain", "logical_slot": 1, "bank": 0, "event": 4},
                {"kind": "chain", "logical_slot": 1, "bank": 1, "event": 5},
                {"kind": "chain", "logical_slot": 1, "bank": 0, "event": 6},
              ],
              "chains": [{"phase": 0} for _ in range(6)],
            }
          }
        ]
      }
    },
  )

  def _write_ctrl_c_cap(
    cap_rel: str, *, final_c0_edge: int, nonce_tag: str, bad_open: bool = False, bad_mac: bool = False
  ) -> dict[str, Any]:
    cap_dir = root / cap_rel
    ow0 = _full_owner(0, 0, 0)
    ow0_h = _hex_owner(0, 0, 0)
    ow1 = _full_owner(1, 0, 1)
    ow1_h = _hex_owner(1, 0, 1)
    last_e = final_c0_edge + 200
    man_sha = _write_capture_meta(
      cap_dir,
      admissions=[{"frame_generation": 1, "owner": ow0}, {"frame_generation": 2, "owner": ow1}],
      last_edge=last_e,
      extra_manifest={"tag": nonce_tag},
    )
    c0_end_e = final_c0_edge + 5
    c0_wait_e = final_c0_edge + 8
    c2_open_e = (c0_wait_e - 1) if bad_open else (final_c0_edge + 12)
    c2_mac_e = (c2_open_e - 1) if bad_mac else (final_c0_edge + 30)

    stall_rows: list[dict[str, Any]] = [
      {"schema": "cn_cu_v4_stall_and_am/v1", "run_identity_digest": man_sha, "instances": 4},
      # Line 2: Other C0 chain (inst=0, ch=0) finishes earlier
      {
        "seq": 0,
        "edge": final_c0_edge - 90,
        "run": man_sha,
        "instance": 0,
        "owner": ow0_h,
        "chain": 0,
        "bank": 0,
        "source_delivery_kind": "am_drain",
        "effective_work": 0,
        "diag_zero_or_cancel": 0,
      },
      # Line 3: Earlier beat of final C0 chain (inst=1, ch=3)
      {
        "seq": 1,
        "edge": final_c0_edge - 20,
        "run": man_sha,
        "instance": 1,
        "owner": ow0_h,
        "chain": 3,
        "bank": 0,
        "source_delivery_kind": "am_drain",
        "effective_work": 0,
        "diag_zero_or_cancel": 0,
      },
      # Line 4: True final target C0 D (inst=1, ch=3)
      {
        "seq": 2,
        "edge": final_c0_edge,
        "run": man_sha,
        "instance": 1,
        "owner": ow0_h,
        "chain": 3,
        "bank": 0,
        "source_delivery_kind": "am_drain",
        "effective_work": 0,
        "diag_zero_or_cancel": 0,
      },
      # Line 5: C2 AM0 MAC on ch=5
      {
        "seq": 3,
        "edge": c2_mac_e,
        "run": man_sha,
        "instance": 1,
        "owner": ow0_h,
        "chain": 5,
        "bank": 0,
        "source_delivery_kind": "preload_mac",
        "effective_work": 32,
        "diag_zero_or_cancel": 0,
      },
      # Line 6: C2 D drain on ch=5 (NOT C0!)
      {
        "seq": 4,
        "edge": final_c0_edge + 60,
        "run": man_sha,
        "instance": 1,
        "owner": ow0_h,
        "chain": 5,
        "bank": 0,
        "source_delivery_kind": "am_drain",
        "effective_work": 0,
        "diag_zero_or_cancel": 0,
      },
      # Line 7: Peer ctx1 C0 D on inst=3, ch=3
      {
        "seq": 5,
        "edge": final_c0_edge + 80,
        "run": man_sha,
        "instance": 3,
        "owner": ow1_h,
        "chain": 3,
        "bank": 0,
        "source_delivery_kind": "am_drain",
        "effective_work": 0,
        "diag_zero_or_cancel": 0,
      },
      {"complete": True, "records": 6},
    ]
    st_rel = f"{cap_rel}/passive/probe/stall_and_am.jsonl"
    st_sha = _write_jsonl(root / st_rel, stall_rows)

    _write_jsonl(
      cap_dir / "passive/probe/w1_budget.jsonl",
      [
        {"schema": "cn_cu_v4_w1_budget/v1", "run_identity_digest": man_sha, "instances": 4},
        {
          "seq": 0,
          "edge": 100,
          "run": man_sha,
          "owner": ow0_h,
          "event_kind": "tile_phase_open",
          "phase_grant_mask": "0x3",
          "phase_generation": 5,
        },
        {
          "seq": 1,
          "edge": last_e - 10,
          "run": man_sha,
          "owner": ow0_h,
          "event_kind": "tile_phase_release",
          "phase_grant_mask": "0x3",
          "phase_generation": 5,
        },
        {"complete": True, "records": 2},
      ],
    )
    _write_jsonl(
      cap_dir / "passive/edges.jsonl",
      [
        {"schema": "cn_cu_edges/v1", "run_identity_digest": man_sha},
        {
          "edge": 100,
          "run": man_sha,
          "instance": 0,
          "owner": ow0,
          "phase_generation": 5,
          "chains": [],
          "D": [],
          "frontend": [],
          "transport": [{"stage": "phase_open", "owner": ow0, "grant_generation": 5, "mapping": [1, 2]}],
        },
        {
          "edge": final_c0_edge,
          "run": man_sha,
          "instance": 1,
          "owner": ow0,
          "phase_generation": 5,
          "chains": [{"logical_chain": 3, "end": 0}],
          "D": [{"logical_chain": 3, "am_bank": 0}],
        },
        {
          "edge": c0_end_e,
          "run": man_sha,
          "instance": 1,
          "owner": ow0,
          "phase_generation": 5,
          "chains": [{"logical_chain": 3, "end": 1}],
          "D": [],
        },
        {
          "edge": c0_wait_e,
          "run": man_sha,
          "instance": 0,
          "owner": ow0,
          "phase_generation": 5,
          "chains": [],
          "D": [],
          "frontend": [{"stage": "wait_success", "ctx_slot": 0, "ctx_generation": 0, "logical_slot": 4}],
          "transport": [],
        },
        {
          "edge": c2_open_e,
          "run": man_sha,
          "instance": 0,
          "owner": ow0,
          "phase_generation": 5,
          "chains": [],
          "D": [],
          "frontend": [],
          "transport": [{"stage": "chain_open", "owner": ow0, "logical_chain": 5, "logical_slot": 6}],
        },
        {"event": "end", "complete": True},
      ],
    )
    return {"st_rel": st_rel, "st_sha": st_sha}

  if not skip_baseline:
    _write_ctrl_c_cap(
      contract.baseline_capture_relpath, final_c0_edge=base_c0_drain, nonce_tag="base-ctrl-c"
    )
  ctrl_cap = "v4_25/architecture/pipe_controls/ctrl_c_hold_c0_drain_n4"
  cinfo = _write_ctrl_c_cap(
    ctrl_cap,
    final_c0_edge=ctrl_c0_drain,
    nonce_tag="ctrl-ctrl-c",
    bad_open=preempt_c2_open,
    bad_mac=preempt_c2_mac,
  )
  bm = {
    "bookmark": contract.bookmark_name,
    "family": contract.family,
    "kind": contract.kind,
    "case": "pipe_controls",
    "mode": "ctrl_c_hold_c0_drain_n4",
    "run": contract.run_id,
    "edge": ctrl_c0_drain,
    "track": "VME 1 / D",
    "owner": "ctx0_gen0",
    "instance": 1,
    "phase": "delayed_final_c0_drain",
    "chain": 3,
    "pc": None,
    "tag": None,
    "summary": "ctrl_c delayed final C0 drain",
    "raw_file": cinfo["st_rel"],
    "compressed": None,
    "raw_line": 4,
    "line_index": 0,
    "raw_sha256": cinfo["st_sha"],
  }
  return {"bm": bm, "idx_path": idx_path}


def test_d3_ctrl_c_n4_final_c0_drain_baseline_and_am0_non_preemption(tmp_path: Path) -> None:
  root = tmp_path / "ctrl_c"
  fx = _build_pipe_ctrl_c_fixture(root)
  bm = fx["bm"]
  v, rc, errs = _run_bm_check(root, [bm])
  assert (v, rc, errs) == ("PASS", 0, [])

  # 1. Substitute other valid D rows (matching SHA+line+owner+inst+track+chain!) -> ALL FAIL
  alt_ds = (
    ("other_c0_inst0", {"raw_line": 2, "edge": 970, "instance": 0, "track": "VME 0 / D", "chain": 0}),
    ("earlier_beat", {"raw_line": 3, "edge": 1040, "instance": 1, "track": "VME 1 / D", "chain": 3}),
    ("c2_drain", {"raw_line": 6, "edge": 1120, "instance": 1, "track": "VME 1 / D", "chain": 5}),
    (
      "peer_ctx1_drain",
      {"raw_line": 7, "edge": 1140, "instance": 3, "track": "VME 3 / D", "owner": "ctx1_gen0", "chain": 3},
    ),
  )
  for lbl, patch in alt_ds:
    v, rc, errs = _run_bm_check(root, [{**bm, **patch}])
    assert (v, rc) == ("FAIL", 1), (lbl, errs)
    assert any(v_ == "FAIL" and "final C0 D" in m for v_, m in errs), (lbl, errs)

  # 2. Tamper case_index.json registration -> input_error (3)
  idx_p: Path = fx["idx_path"]
  orig = idx_p.read_text(encoding="utf-8")
  for mut_fn in (
    lambda c: c.__setitem__("base_relpath", "architecture/triple_lmd_n1/full_pool"),
    lambda c: c["kwargs"].__setitem__("min_shift", 0),
    lambda c: c.__setitem__("ctx_slot", 1),
  ):
    doc = json.loads(orig)
    mut_fn(doc["controls"]["ctrl_c_hold_c0_drain_n4"])
    _write_json(idx_p, doc)
    v, rc, _ = _run_bm_check(root, [bm])
    assert (v, rc) == ("input_error", 3)
  idx_p.write_text(orig, encoding="utf-8")

  # 3. Insufficient baseline shift (+80 < 150) -> FAIL (1)
  r_sh = tmp_path / "ctrl_c_short"
  fx_sh = _build_pipe_ctrl_c_fixture(r_sh, base_c0_drain=800, ctrl_c0_drain=880)
  v, rc, errs = _run_bm_check(r_sh, [fx_sh["bm"]])
  assert (v, rc) == ("FAIL", 1)
  assert _has_err(errs, "FAIL", "baseline shift 80")

  # 4. C2 AM0 preemption (chain_open <= wait_success OR C2 MAC <= chain_open) -> FAIL (1)
  for lbl, kw in (("preempt_open", {"preempt_c2_open": True}), ("preempt_mac", {"preempt_c2_mac": True})):
    r_p = tmp_path / f"ctrl_c_{lbl}"
    fx_p = _build_pipe_ctrl_c_fixture(r_p, **kw)
    v, rc, errs = _run_bm_check(r_p, [fx_p["bm"]])
    assert (v, rc) == ("FAIL", 1), (lbl, errs)
    assert _has_err(errs, "FAIL", "C2 AM0 preemption"), (lbl, errs)

  # 5. Missing baseline capture, slot policy, or w1_budget -> INCOMPLETE (2) even under require_all=False
  r_nb = tmp_path / "ctrl_c_nobase"
  fx_nb = _build_pipe_ctrl_c_fixture(r_nb, skip_baseline=True)
  v, rc, _ = _run_bm_check(r_nb, [fx_nb["bm"]])
  assert (v, rc) == ("INCOMPLETE", 2)
  pkg_p = root / "v4_25/architecture/triple_lmd_n4_2plus2/pkg/release_A/A/package.json"
  pkg_bak = pkg_p.read_bytes()
  pkg_p.unlink()
  v, rc, errs = _run_bm_check(root, [bm])
  assert (v, rc) == ("INCOMPLETE", 2)
  assert _has_err(errs, "INCOMPLETE", "package.json")
  pkg_p.write_bytes(pkg_bak)
  w1_c = root / "v4_25/architecture/pipe_controls/ctrl_c_hold_c0_drain_n4/passive/probe/w1_budget.jsonl"
  w1_c_bak = w1_c.read_bytes()
  w1_c.unlink()
  v, rc, errs = _run_bm_check(root, [bm])
  assert (v, rc) == ("INCOMPLETE", 2)
  assert _has_err(errs, "INCOMPLETE", "w1_budget.jsonl")
  w1_c.write_bytes(w1_c_bak)


# ---------------------------------------------------------------------------
# D3: Cancel/reset/reuse JSON anchors (services.json + boundary.json)
# ---------------------------------------------------------------------------
def _build_cancel_fixture(
  root: Path,
  *,
  run_id: str,
  gen1_end: int = 200,
  reset_start: int = 202,
  port_reset_called: bool = False,
  same_dut_continuous: bool = True,
  swap_reset_phase: bool = False,
  bad_drain_mask: bool = False,
  bad_bnd_ack: bool = False,
  any_echo_accepted: bool = False,
  zero_reject_delta: bool = False,
  wrong_cancel_point: str | None = None,
  wrong_session: bool = False,
  skip_boundary: bool = False,
) -> dict[str, Any]:
  cr = OFFICIAL_CANCEL_RUNS[run_id]
  cap_dir = root / cr.raw_capture_relpath
  man_sha = _write_json(
    cap_dir / "passive/manifest.json",
    {
      "schema": "cn_cu_run_identity/v1",
      "cancel_point": cr.mode,
      "instances": cr.instances,
      "nonce": f"cancel-{cr.mode}",
    },
  )
  rphases = {
    "FREEZE_ISSUE": reset_start + 10,
    "CANCEL_UNISSUED": reset_start + 20,
    "DRAIN": (reset_start + 5) if swap_reset_phase else (reset_start + 30),
    "MARK_EVENTS": reset_start + 40,
    "INVALIDATE_RESIDENCY": reset_start + 50,
    "REBUILD_CREDIT": reset_start + 60,
    "RESUME_DONE": reset_start + 70,
  }
  c_trig = gen1_end - 30
  c_wire = gen1_end - 20
  g2_start = rphases["RESUME_DONE"] + 2
  g2_inst = g2_start + 10
  g2_adm = g2_inst + 15
  le_inj = g2_adm + 20
  g2_done = le_inj + 100
  tot_edges = g2_done + 5

  svc_doc = {
    "cancel_point": wrong_cancel_point or cr.mode,
    "instances": cr.instances,
    "same_dut_continuous": same_dut_continuous,
    "port_reset_called": port_reset_called,
    "timeout_seen": False,
    "window_edges": {
      "gen1_start": 1,
      "gen1_end": gen1_end,
      "reset_start": reset_start,
      "reset_end": rphases["RESUME_DONE"],
      "gen2_start": g2_start,
      "gen2_end": g2_done,
      "total_posedges": tot_edges,
    },
    "cancel_reuse_anchors": {
      "gen1_accept": 50,
      "cancel_trigger": c_trig,
      "cancel_wire": c_wire,
      "gen1_settle": gen1_end,
      "reset_phases": rphases,
      "gen2_install_e_plus_1": g2_inst,
      "gen2_admit": g2_adm,
      "late_echo_inject": le_inj,
      "gen2_complete": g2_done,
    },
    "reset_phases": [{"phase": k, "ack_edge": v} for k, v in rphases.items()],
    "late_echoes": {
      "any_echo_accepted": any_echo_accepted,
      "stale_bind_rejected": True,
      "inject_edge": le_inj,
      "stale_bind_reject_edge": le_inj,
      "cancel_faults_delta": 0,
      "stale_mem_rsps_delta": 0 if zero_reject_delta else 1,
      "stale_cancels_delta": 1,
      "stale_retires_delta": 1,
      "wire_ev_refused_delta": 1,
      "group_last_use_gen_mismatch_rejected_delta": 1,
    },
  }
  svc_rel = f"{cr.raw_capture_relpath}/passive/services.json"
  svc_sha = _write_json(root / svc_rel, svc_doc)

  if not skip_boundary:
    msgs: list[dict[str, Any]] = [
      {"edge": 1, "type": "RUN_BEGIN", "fields": {"run_generation": 1}},
      {"edge": c_wire, "type": "CANCEL_TASK", "fields": {"ctx_slot": 0}},
    ]
    for pname, pedge in rphases.items():
      flds: dict[str, Any] = {"phase": pname}
      if pname == "DRAIN":
        flds["evidence_mask"] = 0x1F if bad_drain_mask else 0x3F
      msgs.append(
        {
          "edge": (pedge + 1) if (bad_bnd_ack and pname == "RESUME_DONE") else pedge,
          "type": "RESET_PHASE_ACK",
          "fields": flds,
        }
      )
    msgs.append({"edge": g2_start, "type": "RUN_BEGIN", "fields": {"run_generation": 2}})
    _write_json(
      cap_dir / "passive/boundary.json",
      {"session": ("f" * 64) if wrong_session else man_sha, "last_edge": tot_edges, "messages": msgs},
    )

  bm_reuse = {
    "bookmark": cr.reuse_bookmark,
    "family": "CANCEL_REUSE",
    "kind": "positive",
    "case": cr.case,
    "mode": cr.mode,
    "run": cr.run_id,
    "edge": c_trig,
    "track": "Boundary / Reset",
    "owner": "gen1->reset->gen2",
    "instance": None,
    "phase": "7_phase_reset_continuous",
    "chain": None,
    "pc": None,
    "tag": None,
    "summary": "continuous cancel reuse",
    "raw_file": svc_rel,
    "compressed": None,
    "raw_line": 1,
    "line_index": 0,
    "raw_sha256": svc_sha,
  }
  bm_echo = {
    "bookmark": cr.late_echo_bookmark,
    "family": "CANCEL_LATE_ECHO_REJECTED",
    "kind": "counterexample",
    "case": cr.case,
    "mode": cr.mode,
    "run": cr.run_id,
    "edge": le_inj,
    "track": "Boundary / Reset",
    "owner": "stale_gen1_rejected_by_gen2",
    "instance": None,
    "phase": "post_reset_gen2",
    "chain": None,
    "pc": None,
    "tag": None,
    "summary": "services.json aggregate late-echo rejection",
    "raw_file": svc_rel,
    "compressed": None,
    "raw_line": 1,
    "line_index": 0,
    "raw_sha256": svc_sha,
  }
  return {"bm_reuse": bm_reuse, "bm_echo": bm_echo, "svc_rel": svc_rel, "svc_sha": svc_sha}


def test_d3_cancel_json_continuous_reset_boundary_and_late_echo_aggregate(tmp_path: Path) -> None:
  root = tmp_path / "cancel"
  fx_n1 = _build_cancel_fixture(
    root, run_id="cancel_reset_reuse_n1/mid_dma_load", gen1_end=200, reset_start=202
  )
  fx_n4 = _build_cancel_fixture(
    root,
    run_id="cancel_reset_reuse_n4_bilateral/bilateral_simultaneous_cancel_and_poison",
    gen1_end=300,
    reset_start=300,
  )
  v, rc, errs = _run_bm_check(
    root, [fx_n1["bm_reuse"], fx_n1["bm_echo"], fx_n4["bm_reuse"], fx_n4["bm_echo"]]
  )
  assert (v, rc, errs) == ("PASS", 0, [])

  # 1. Wrong bookmark edge vs cancel_trigger / late_echo_inject (valid SHA!) -> FAIL (1), zero dupes
  v, rc, errs = _run_bm_check(
    root, [{**fx_n1["bm_reuse"], "edge": fx_n1["bm_reuse"]["edge"] + 1}, fx_n1["bm_echo"]]
  )
  assert (v, rc) == ("FAIL", 1)
  assert len(errs) == 1
  assert _has_err(errs, "FAIL", "cancel_reuse_anchors.cancel_trigger")
  v, rc, errs = _run_bm_check(root, [{**fx_n1["bm_echo"], "edge": fx_n1["bm_echo"]["edge"] + 1}])
  assert (v, rc) == ("FAIL", 1)
  assert _has_err(errs, "FAIL", "cancel_reuse_anchors.late_echo_inject")

  # 2. Cross-run services.json substitution (mid_dma_load pointing at active_mac) -> input_error (3)
  fx_act = _build_cancel_fixture(root, run_id="cancel_reset_reuse_n1/active_mac")
  bm_swap = {**fx_n1["bm_reuse"], "raw_file": fx_act["svc_rel"], "raw_sha256": fx_act["svc_sha"]}
  v, rc, errs = _run_bm_check(root, [bm_swap])
  assert (v, rc) == ("input_error", 3)
  assert _has_err(errs, "input_error", "cross-run path substitution")

  # 3. Semantic & boundary tampers on isolated cancel fixtures
  cases: list[tuple[str, dict[str, Any], str, int, str]] = [
    ("port_reset", {"port_reset_called": True}, "FAIL", 1, "port_reset_called"),
    ("not_cont", {"same_dut_continuous": False}, "FAIL", 1, "same_dut_continuous"),
    ("phase_ord", {"swap_reset_phase": True}, "FAIL", 1, "reset phase order violated"),
    ("drain_mask", {"bad_drain_mask": True}, "FAIL", 1, "evidence_mask"),
    ("bnd_ack", {"bad_bnd_ack": True}, "FAIL", 1, "RESET_PHASE_ACK"),
    ("echo_acc", {"any_echo_accepted": True}, "FAIL", 1, "any_echo_accepted"),
    ("zero_rej", {"zero_reject_delta": True}, "FAIL", 1, "stale_mem_rsps_delta"),
    ("bad_cp", {"wrong_cancel_point": "active_mac"}, "input_error", 3, "cancel_point"),
    ("bad_sess", {"wrong_session": True}, "input_error", 3, "session"),
    ("no_bnd", {"skip_boundary": True}, "INCOMPLETE", 2, "boundary.json"),
  ]
  for lbl, kw, exp_v, exp_rc, exp_sub in cases:
    sub_r = tmp_path / f"cancel_{lbl}"
    fx = _build_cancel_fixture(sub_r, run_id="cancel_reset_reuse_n1/mid_dma_load", **kw)
    v, rc, errs = _run_bm_check(sub_r, [fx["bm_reuse"], fx["bm_echo"]])
    assert (v, rc) == (exp_v, exp_rc), (lbl, errs)
    assert _has_err(errs, exp_v, exp_sub), (lbl, errs)


# ---------------------------------------------------------------------------
# D3: Static null-edge JSON counterexamples (Ex5 oracle diff & AT-02a hold)
# ---------------------------------------------------------------------------
def _build_static_json_fixtures(root: Path) -> dict[str, Any]:
  ex5_rel = "derived/ex5_counterexamples.json"
  ex5_doc = {
    "schema": "cn_cu_v4_ex5_counterexamples/v1",
    "contexts": {
      "ctx0": {
        "wrong_transpose": {
          "first_tk_diff": {"correct_tk_hex": "0x3f80", "wrong_untransposed_hex": "0x4000"},
          "first_y_diff": {"oracle_y_hex": "0x3f80", "wrong_transpose_y_hex": "0x4040"},
        },
        "skipped_add": {"oracle_t_hex": "0x3f80", "skipped_add_c_hex": "0x0000"},
        "wrong_rounding": {"primary_first_diff": {"oracle_y_hex": "0x3f80", "no_rne_y_hex": "0x3f81"}},
      },
      "ctx1": {
        "wrong_transpose": {
          "first_tk_diff": {"correct_tk_hex": "0x3e80", "wrong_untransposed_hex": "0x3f00"},
          "first_y_diff": {"oracle_y_hex": "0x3e80", "wrong_transpose_y_hex": "0x3f00"},
        },
        "skipped_add": {"oracle_t_hex": "0x3e80", "skipped_add_c_hex": "0x0000"},
        "wrong_rounding": {"primary_first_diff": None},
      },
    },
  }
  ex5_sha = _write_json(root / ex5_rel, ex5_doc)
  bm_ex5 = {
    "bookmark": "EX5_WRONG_TRANSPOSE_AND_ROUNDING_FIRST_DIFF",
    "family": "EX5_COUNTEREXAMPLE",
    "kind": "counterexample",
    "case": "cu_n4_matmul_add_matmul",
    "mode": "dual",
    "run": "cu_n4_matmul_add_matmul/dual",
    "edge": None,
    "track": "Oracle / Ex5",
    "owner": "ctx0+ctx1",
    "instance": None,
    "phase": "stage1+stage2",
    "chain": None,
    "pc": None,
    "tag": None,
    "summary": "Ex5 oracle counterexample",
    "raw_file": ex5_rel,
    "compressed": None,
    "raw_line": 1,
    "line_index": 0,
    "raw_sha256": ex5_sha,
  }

  at_rel = "v4_25/architecture/at02a_v4_quota_and_deadlock_controls/wait_for_future_release.json"
  at_doc = {
    "id": "wait_for_future_release",
    "category": "DEADLOCK_GUARD",
    "layer": "w1_admission",
    "enforcement_scope": "w1_admission",
    "python_replay_kind": "w1_wait_for_future_release",
    "config_relpath": "configs/cu_c2_n3.yaml",
    "reason_code": "W1_PREMATURE_ADMIT_REFUSED",
    "hold_cycles": 3,
    "task_a_pairs": 2,
    "task_b_pairs": 2,
    "zero_illegal_side_effects": {"verified": True, "posedge_count": 0, "w1_credits_leaked": 0},
  }
  at_sha = _write_json(root / at_rel, at_doc)
  bm_at = {
    "bookmark": "LAST_USE_RECEIPT_BACKPRESSURE_HOLD",
    "family": "LAST_USE_COUNTEREXAMPLE",
    "kind": "counterexample",
    "case": "at02a_v4_quota_and_deadlock_controls",
    "mode": "wait_for_future_release",
    "run": "at02a_v4_quota_and_deadlock_controls",
    "edge": None,
    "track": "Task ctx0 (W1/phase/retire)",
    "owner": "ctx0_gen0",
    "instance": None,
    "phase": "option_a_3cycle_hold",
    "chain": None,
    "pc": None,
    "tag": None,
    "summary": "3-cycle hold",
    "raw_file": at_rel,
    "compressed": None,
    "raw_line": 1,
    "line_index": 0,
    "raw_sha256": at_sha,
  }
  return {
    "ex5_doc": ex5_doc,
    "ex5_path": root / ex5_rel,
    "bm_ex5": bm_ex5,
    "at_doc": at_doc,
    "at_path": root / at_rel,
    "bm_at": bm_at,
  }


def test_d3_static_null_edge_json_counterexamples_and_schema_identity(tmp_path: Path) -> None:
  root = tmp_path / "static_json"
  fx = _build_static_json_fixtures(root)
  v, rc, errs = _run_bm_check(root, [fx["bm_ex5"], fx["bm_at"]])
  assert (v, rc, errs) == ("PASS", 0, [])

  # 1. Non-null edge on static counterexample -> FAIL (1)
  v, rc, errs = _run_bm_check(root, [{**fx["bm_ex5"], "edge": 42}])
  assert (v, rc) == ("FAIL", 1)
  assert _has_err(errs, "FAIL", "must be null")

  # 2. Relabeling static JSON under a forged bookmark name -> input_error (3)
  v, rc, errs = _run_bm_check(root, [{**fx["bm_at"], "bookmark": "FORGED_STATIC_CE"}])
  assert (v, rc) == ("input_error", 3)
  assert _has_err(errs, "input_error", "identity/relabel mismatch")

  # 3. Wrong JSON schema in ex5_counterexamples.json -> input_error (3)
  bad_ex5_schema = copy.deepcopy(fx["ex5_doc"])
  bad_ex5_schema["schema"] = "cn_cu_v4_ex5_counterexamples/v99"
  sha_bad_s = _write_json(fx["ex5_path"], bad_ex5_schema)
  v, rc, errs = _run_bm_check(root, [{**fx["bm_ex5"], "raw_sha256": sha_bad_s}])
  assert (v, rc) == ("input_error", 3)

  # 4. Vacuous Ex5 first_tk_diff -> FAIL (1)
  vac_ex5 = copy.deepcopy(fx["ex5_doc"])
  vac_ex5["contexts"]["ctx0"]["wrong_transpose"]["first_tk_diff"]["wrong_untransposed_hex"] = "0x3f80"
  sha_vac = _write_json(fx["ex5_path"], vac_ex5)
  v, rc, errs = _run_bm_check(root, [{**fx["bm_ex5"], "raw_sha256": sha_vac}])
  assert (v, rc) == ("FAIL", 1)
  assert _has_err(errs, "FAIL", "vacuous/invalid first_tk_diff")

  # 5. Tampered AT-02a hold_cycles & credit leak -> FAIL (1)
  bad_at = copy.deepcopy(fx["at_doc"])
  bad_at["hold_cycles"] = 0
  bad_at["zero_illegal_side_effects"]["w1_credits_leaked"] = 1
  sha_at = _write_json(fx["at_path"], bad_at)
  v, rc, errs = _run_bm_check(root, [{**fx["bm_at"], "raw_sha256": sha_at}])
  assert (v, rc) == ("FAIL", 1)
  assert _has_err(errs, "FAIL", "hold_cycles=0 != 3")
  assert _has_err(errs, "FAIL", "zero_illegal_side_effects")


# ---------------------------------------------------------------------------
# D3: Generic JSONL instance/track, exact gen (no 16-bit guess), roster & 3>1>2>0
# ---------------------------------------------------------------------------
def test_d3_generic_jsonl_instance_lowbit_gen_cross_run_roster_and_precedence(tmp_path: Path) -> None:
  root = tmp_path / "generic"
  cap_lmd = "v4_25/architecture/triple_lmd_n1/full_pool"
  man_lmd = _write_capture_meta(
    root / cap_lmd, admissions=[{"frame_generation": 1, "owner": _full_owner(0, 0, 0)}], last_edge=300
  )
  st_rel = f"{cap_lmd}/passive/probe/stall_and_am.jsonl"
  st_sha = _write_jsonl(
    root / st_rel,
    [
      {"schema": "cn_cu_v4_stall_and_am/v1", "run_identity_digest": man_lmd, "instances": 1},
      {
        "seq": 0,
        "edge": 150,
        "run": man_lmd,
        "instance": 0,
        "owner": _hex_owner(0, 0, 0),
        "source_delivery_kind": "preload_mac",
        "effective_work": 32,
        "diag_zero_or_cancel": 0,
      },
      {
        "seq": 1,
        "edge": 151,
        "run": man_lmd,
        "instance": 1,
        "owner": _hex_owner(0, 0, 0),
        "source_delivery_kind": "preload_mac",
        "effective_work": 32,
        "diag_zero_or_cancel": 0,
      },
      {"complete": True, "records": 2},
    ],
  )
  bm_lmd0 = {
    "bookmark": "LMD/0",
    "family": "LMD/0",
    "kind": "positive",
    "case": "triple_lmd_n1",
    "mode": "full_pool",
    "run": "triple_lmd_n1/full_pool",
    "edge": 150,
    "track": "VME 0 / L,M,D",
    "owner": "ctx0_gen0",
    "instance": 0,
    "phase": "phase=3",
    "chain": "block0+1+2",
    "pc": None,
    "tag": None,
    "summary": "LMD/0",
    "raw_file": st_rel,
    "compressed": None,
    "raw_line": 2,
    "line_index": 0,
    "raw_sha256": st_sha,
  }
  v, rc, errs = _run_bm_check(root, [bm_lmd0])
  assert (v, rc, errs) == ("PASS", 0, [])

  # 1. Wrong instance/track on LMD/0 (pointing to raw_line 3 with instance=1) -> FAIL (1)
  v, rc, errs = _run_bm_check(root, [{**bm_lmd0, "raw_line": 3, "edge": 151}])
  assert (v, rc) == ("FAIL", 1)
  assert _has_err(errs, "FAIL", "instance 0 != raw_line 3 instance 1")

  # 2. 16-bit low-bit generation spoof (ctx0_gen65536 vs raw ctx0_gen0) -> FAIL (1)
  v, rc, errs = _run_bm_check(root, [{**bm_lmd0, "owner": "ctx0_gen65536"}])
  assert (v, rc) == ("FAIL", 1)
  assert _has_err(errs, "FAIL", "owner ctx0_gen65536 != raw_line 2 owner ctx0_gen0")

  # 3. Cross-run stream header run_identity_digest mismatch -> input_error (3)
  bad_hdr_sha = _write_jsonl(
    root / st_rel,
    [
      {"schema": "cn_cu_v4_stall_and_am/v1", "run_identity_digest": "a" * 64, "instances": 1},
      {
        "seq": 0,
        "edge": 150,
        "run": "a" * 64,
        "instance": 0,
        "owner": _hex_owner(0, 0, 0),
        "source_delivery_kind": "preload_mac",
        "effective_work": 32,
        "diag_zero_or_cancel": 0,
      },
    ],
  )
  v, rc, errs = _run_bm_check(root, [{**bm_lmd0, "raw_sha256": bad_hdr_sha}])
  assert (v, rc) == ("input_error", 3)
  assert _has_err(errs, "input_error", "cross-run stream swap")
  assert _has_err(errs, "input_error", "cross-run row stitching")

  # Restore clean stream for roster / precedence checks
  st_sha = _write_jsonl(
    root / st_rel,
    [
      {"schema": "cn_cu_v4_stall_and_am/v1", "run_identity_digest": man_lmd, "instances": 1},
      {
        "seq": 0,
        "edge": 150,
        "run": man_lmd,
        "instance": 0,
        "owner": _hex_owner(0, 0, 0),
        "source_delivery_kind": "preload_mac",
        "effective_work": 32,
        "diag_zero_or_cancel": 0,
      },
    ],
  )
  bm_lmd0["raw_sha256"] = st_sha

  # 4. Production full-archive completeness (require_all_families=True) rejects deletion -> INCOMPLETE (2)
  v, rc, errs = _run_bm_check(root, [bm_lmd0], require_all_families=True)
  assert (v, rc) == ("INCOMPLETE", 2)
  assert _has_err(errs, "INCOMPLETE", "missing mandatory official bookmark")

  # 5. Verdict precedence 3 > 1 > 2 > 0:
  # 5a. Missing raw_line (INCOMPLETE) + bad owner (FAIL) -> FAIL (1)
  bm_miss_line = {**bm_lmd0, "raw_line": 99}
  bm_bad_owner = {**bm_lmd0, "owner": "ctx0_gen65536"}
  v, rc, errs = _run_bm_check(root, [bm_miss_line, bm_bad_owner])
  assert (v, rc) == ("FAIL", 1)
  assert _has_err(errs, "INCOMPLETE", "raw_line 99 missing")
  assert _has_err(errs, "FAIL", "owner ctx0_gen65536")

  # 5b. Add relabeled bookmark (input_error) alongside FAIL + INCOMPLETE -> input_error (3)
  # Also holds locally when require_all_families=False (no local bypass on official runs!)
  bm_relabel = {**bm_lmd0, "bookmark": "FORGED_LMD_LABEL", "family": "LMD/0"}
  v_loc, rc_loc, errs_loc = _run_bm_check(root, [bm_relabel], require_all_families=False)
  assert (v_loc, rc_loc) == ("input_error", 3)
  assert _has_err(errs_loc, "input_error", "relabeled or unregistered bookmark")
  v, rc, errs = _run_bm_check(root, [bm_miss_line, bm_bad_owner, bm_relabel], require_all_families=True)
  assert (v, rc) == ("input_error", 3)
  assert _has_err(errs, "input_error", "relabeled or unregistered bookmark")


# ---------------------------------------------------------------------------
# Read-only real r5 errata sanity check (skipped cleanly when r5 absent)
# ---------------------------------------------------------------------------
def test_real_r5_errata_bookmarks_rejected_locally_without_false_positives() -> None:
  r5_root = REPO_ROOT / "out/coral_nexus/n4-examples/attempt-v4-27-r5"
  bm_path = r5_root / "derived/bookmarks.json"
  if not bm_path.is_file():
    pytest.skip(f"read-only r5 errata archive not present: {r5_root}")

  _, errs = _verify_bookmarks(r5_root, bm_path, require_all_families=True)
  verdict, rc = combine_verdicts([v for v, _ in errs] or ["PASS"])
  assert (verdict, rc) == ("FAIL", 1), errs

  # Must catch BOTH r5 D1 bugs (end-of-run ctx1 retire + missing PEER_OPEN)
  assert _has_err(errs, "FAIL", "LAST_USE_WHOLE_TASK_CONTROL/repair_p2_01_last_use_w1_reclaim")
  assert _has_err(errs, "FAIL", "LAST_USE_WHOLE_TASK_CONTROL'")
  assert _has_err(errs, "INCOMPLETE", "LAST_USE_WHOLE_TASK_PEER_OPEN")

  # Must catch r5 D2 peer_ctx1_move_delayed wrong instance/track (0 vs 1) + null phase/op_seq
  assert _has_err(errs, "FAIL", "END_SCOPE/peer_ctx1_move_delayed")
  assert _has_err(errs, "FAIL", "raw edges C0 instance 1")

  # Zero false positives on clean r5 D3 (ctrl_f, ctrl_c, 11+11 cancel, 40 Ex5, static CE)
  assert not any("D3(" in m or "R23 " in m for _v, m in errs), [
    e for e in errs if "D3(" in e[1] or "R23 " in e[1]
  ]
