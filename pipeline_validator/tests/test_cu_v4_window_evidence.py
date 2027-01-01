"""Narrow R30/P1 tests for formal boundary-backed window evidence & derived trace display."""

from __future__ import annotations

import hashlib
import json
import shutil
from pathlib import Path
from typing import Any

import pytest

from hardware.coral_nexus.verification.checkers import cu_v4_profile_kernels as pk
from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError
from hardware.coral_nexus.verification.checkers.cu_v4_boundary_check import (
  SCHEMA as BOUNDARY_SCHEMA,
  BoundaryLimits,
  grade_v4_boundary,
  wave_window_spec_from_wave,
)
from hardware.coral_nexus.verification.checkers.cu_v4_derived_trace import (
  DerivedTraceError,
  build_elf_index,
  detect_capture_profile,
  extract_raw_capture_facts,
  iter_jsonl_lines,
  parse_hex_or_int,
  resolve_stream_path,
  write_trace_txt,
)
from hardware.coral_nexus.verification.checkers.cu_v4_window_evidence import (
  extract_capture_window_evidence,
  format_task_lifecycle_lines,
  format_window_summary_lines,
  resolve_capture_window_roster,
  resolve_peak_wave_roster,
  resolve_profile_wave_roster,
)
from pipeline_validator.cosim import wire
from pipeline_validator.cosim.program_prepare import load_program_release
from pipeline_validator.cosim.run import REPO_ROOT

ARCHIVE_R2 = REPO_ROOT / "out/coral_nexus/n4-examples/attempt-v4-27-r2"
REVIEW_BASE = REPO_ROOT / "out/coral_nexus/V4-review-a445c91-7n9h2p_v"
HAS_BASELINE = (
  (ARCHIVE_R2 / "derived/index.json").is_file()
  and (REVIEW_BASE / "timeline.json").is_file()
  and (REVIEW_BASE / "profile_recomputed.json").is_file()
)


def _copy_capture_minimal(src: Path, dst: Path) -> Path:
  """Copy manifest/window/boundary/services/report/*.bin of a pair into `dst` (fast, isolated)."""
  for side in ("normal", "passive"):
    sdir = src / side
    ddir = dst / side
    ddir.mkdir(parents=True, exist_ok=True)
    for name in ("manifest.json", "window.json", "boundary.json", "services.json"):
      fp = sdir / name
      if fp.is_file():
        shutil.copyfile(fp, ddir / name)
    for bp in sdir.glob("*.bin"):
      shutil.copyfile(bp, ddir / bp.name)
  rep = src / "report.json"
  if rep.is_file():
    shutil.copyfile(rep, dst / "report.json")
  return dst


def _resign_boundary_session(side_dir: Path, journal: dict[str, Any]) -> None:
  """Write mutated `boundary.json` with matching `session` hash for `side_dir/manifest.json`."""
  journal["session"] = hashlib.sha256((side_dir / "manifest.json").read_bytes()).hexdigest()
  (side_dir / "boundary.json").write_text(
    json.dumps(journal, separators=(",", ":"), sort_keys=True) + "\n", encoding="utf-8"
  )


def _write_manifest_and_resign(side_dir: Path, manifest: dict[str, Any]) -> None:
  raw = (json.dumps(manifest, separators=(",", ":"), sort_keys=True) + "\n").encode("utf-8")
  (side_dir / "manifest.json").write_bytes(raw)
  bnd = json.loads((side_dir / "boundary.json").read_text(encoding="utf-8"))
  bnd["session"] = hashlib.sha256(raw).hexdigest()
  (side_dir / "boundary.json").write_text(
    json.dumps(bnd, separators=(",", ":"), sort_keys=True) + "\n", encoding="utf-8"
  )


def _collect_mfe_acks(capture_dir: Path) -> dict[tuple[int, int], int]:
  passive = capture_dir / "passive"
  win = json.loads((passive / "window.json").read_text(encoding="utf-8"))
  owners = {(int(a["owner"]["ctx_slot"]), int(a["owner"]["ctx_generation"])) for a in win["admissions"]}
  lo16 = {(c, g & 0xFFFF): (c, g) for c, g in owners}
  mfe_map: dict[tuple[int, int], int] = {}
  probe_dir = passive / "probe"
  mfe_p, _ = resolve_stream_path(probe_dir, "mfe_w6.jsonl") if probe_dir.is_dir() else (None, None)
  if mfe_p is None:
    return mfe_map
  for ln, raw in iter_jsonl_lines(mfe_p):
    if ln == 1 or "remote_write_ack" not in raw:
      continue
    obj = json.loads(raw)
    if (
      obj.get("event_kind") == "remote_write_ack"
      and obj.get("direction") == "outbound"
      and int(obj.get("remote_ack", 1)) == 1
    ):
      ow_m = obj.get("owner") or {}
      raw_ow = (int(ow_m["ctx_slot"]), parse_hex_or_int(ow_m["ctx_generation"]))
      ow = raw_ow if raw_ow in owners else lo16.get((raw_ow[0], raw_ow[1] & 0xFFFF))
      if ow is not None:
        e = int(obj["edge"])
        if ow not in mfe_map or e > mfe_map[ow]:
          mfe_map[ow] = e
  return mfe_map


# ---------------------------------------------------------------------------
# 1. Pure-Python Wave Roster Parity & Fail-Closed Validation (No Corpus Needed)
# ---------------------------------------------------------------------------


def test_wave_roster_parity_with_profile_kernels_fast_families() -> None:
  """Lightweight prereg wave roster matches `cu_v4_profile_kernels` without BF16 oracle cost."""
  for temp in ("cold", "warm"):
    rows = [
      *pk._short_tail_rows(temp),
      *pk._fused_rows(temp),
      *pk._rvv_steady_rows(temp),
      *pk._dual_contention_rows(temp),
      *pk._ablation_rows(temp),
      *pk._control_w1_last_use_rows(temp),
    ]
    for raw_row in rows:
      row = pk._primed(raw_row)
      roster = resolve_profile_wave_roster(row.row_key, temp)
      assert roster.kind == "profile"
      assert roster.workload == row.workload
      assert roster.temperature == temp
      assert roster.provider_kind == row.provider_kind
      assert roster.expected_program_epoch == row.expected_program_epoch
      assert roster.steady_exclusions == row.steady_exclusions
      expected_specs = tuple(wave_window_spec_from_wave(w) for w in row.waves)
      assert roster.waves == expected_specs, f"mismatch on {row.row_key} ({temp})"

  for pcase in pk.all_peak_cases():
    row = pcase.to_profile_row()
    roster = resolve_peak_wave_roster(pcase.name)
    assert roster.kind == "peak"
    assert roster.workload == "peak"
    assert roster.steady_exclusions is None
    assert roster.provider_kind == row.provider_kind
    expected_specs = tuple(wave_window_spec_from_wave(w) for w in row.waves)
    assert roster.waves == expected_specs, f"peak mismatch on {pcase.name}"


def test_wave_roster_rejects_unregistered_and_malformed_inputs(tmp_path: Path) -> None:
  with pytest.raises(CaptureError) as exc1:
    resolve_profile_wave_roster("dense_steady/NONEXISTENT_ROW", "cold")
  assert exc1.value.verdict == "input_error"

  with pytest.raises(CaptureError) as exc2:
    resolve_profile_wave_roster("dense_steady/B_serial", "lukewarm")
  assert exc2.value.verdict == "input_error"

  with pytest.raises(CaptureError) as exc3:
    resolve_peak_wave_roster("cu_c2_n9_vme9_tk2_peak_q")
  assert exc3.value.verdict == "input_error"

  # Missing manifest.json -> INCOMPLETE
  cap = tmp_path / "empty_cap"
  (cap / "passive").mkdir(parents=True)
  with pytest.raises(CaptureError) as exc4:
    resolve_capture_window_roster(cap)
  assert exc4.value.verdict == "INCOMPLETE"

  # Non-formal stub boundary.json `{"messages": []}` -> fails closed (never silent fallback)
  (cap / "passive/manifest.json").write_text(
    json.dumps({"mode": "passive", "nonce": "abc", "admissions": []}), encoding="utf-8"
  )
  win_stub: dict[str, Any] = {
    "closed": True,
    "incomplete": None,
    "first_edge": 1,
    "admissions": [],
    "status": {"0": {}},
  }
  (cap / "passive/window.json").write_text(json.dumps(win_stub), encoding="utf-8")
  (cap / "passive/boundary.json").write_text(json.dumps({"messages": []}), encoding="utf-8")
  with pytest.raises(CaptureError) as exc5:
    extract_capture_window_evidence(cap)
  assert exc5.value.verdict in ("INCOMPLETE", "input_error")

  # Missing boundary.json inside `extract_raw_capture_facts` -> DerivedTraceError("INCOMPLETE")
  (cap / "passive/boundary.json").unlink()
  prof = detect_capture_profile(cap, {})
  with pytest.raises(DerivedTraceError) as exc6:
    extract_raw_capture_facts(
      cap, prof, {"executed_slots_by_owner": {}, "slots": {}}, rel_prefix="synth/cap"
    )
  assert exc6.value.verdict == "INCOMPLETE"


def test_dense_steady_and_mfe_prefetch_warm_roster_structure() -> None:
  """Verify 16-block (4,4), 32-block (8,8), and 2-slot C_dual warm priming wave structure."""
  r_n4w = resolve_profile_wave_roster("dense_steady/N4_dual_interleaved", "warm")
  assert r_n4w.steady_exclusions == (4, 4)
  assert r_n4w.waves is not None
  assert [w.wave_id for w in r_n4w.waves] == ["prime_p0", "p0", "p1", "p2", "p3", "p4", "p5", "p6", "p7"]
  assert [w.warmup for w in r_n4w.waves] == [True] + [False] * 8

  r_cw = resolve_profile_wave_roster("dense_steady/C_dual_interleaved", "warm")
  assert r_cw.waves is not None
  assert [w.wave_id for w in r_cw.waves[:3]] == ["prime_p0", "prime_p1", "p0"]
  assert [w.warmup for w in r_cw.waves] == [True, True] + [False] * 8

  r_anfw = resolve_profile_wave_roster("fused/A_nonfused", "warm")
  assert r_anfw.steady_exclusions is None
  assert r_anfw.waves is not None
  assert [w.wave_id for w in r_anfw.waves] == [
    "prime_matrix0",
    "prime_relu0",
    "matrix0",
    "matrix1",
    "matrix2",
    "relu0",
    "relu1",
    "relu2",
  ]
  assert r_anfw.waves[1].input_from == "prime_matrix0"
  assert r_anfw.waves[5].input_from == "matrix0"

  r_2x = resolve_profile_wave_roster("dense_steady/N4_dual_2x_scale", "cold")
  assert r_2x.steady_exclusions == (8, 8)
  assert r_2x.waves is not None and len(r_2x.waves) == 16


# ---------------------------------------------------------------------------
# 2. Real Baseline Corpus Verification: 108 Captures, 17 Profiles, 6 Steady, 222 Enqueues
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not HAS_BASELINE, reason="read-only R30 baseline archive not present")
def test_replay_v4_boundary_windows_exact_parity_with_grade_v4_boundary() -> None:
  """Shared `replay_v4_boundary_windows()` matches `grade_v4_boundary()` on real V4-26 packages."""
  cases_to_check = (
    ("fused/A_nonfused", "cold", "rep1", pk._fused_rows("cold")[0]),
    ("ablation/both_double", "cold", "rep1", pk._ablation_rows("cold")[3]),
    (
      "short_tail/N4_batch",
      "cold",
      "rep1",
      next(r for r in pk._short_tail_rows("cold") if r.name == "N4_batch"),
    ),
    (
      "control_w1_last_use/n3_last_use",
      "cold",
      "rep1",
      next(r for r in pk._control_w1_last_use_rows("cold") if r.name == "n3_last_use"),
    ),
  )
  pkg_root = ARCHIVE_R2 / "v4_26/packages"
  cfg_root = REPO_ROOT / "hardware/coral_nexus/configs"
  for row_key, temp, rep, raw_row in cases_to_check:
    row = pk._primed(raw_row)
    cap = ARCHIVE_R2 / "v4_26/profile/runs" / row_key / temp / rep
    slot_pkgs = {}
    for slot, prog in zip("AB"[: len(row.programs)], row.programs, strict=True):
      pdir = pkg_root / row.config / prog
      rel = load_program_release(pdir / "release.yaml", pdir, config_path=cfg_root / f"{row.config}.yaml")
      slot_pkgs[slot] = rel.packages[slot]
    full_grade = grade_v4_boundary(
      cap / "normal",
      cap / "passive",
      waves=row.waves,
      packages=slot_pkgs,
      workload=row.workload,
      temperature=temp,
      expected_program_epoch=row.expected_program_epoch,
      limits=BoundaryLimits(),
      provider_kind=row.provider_kind,
      steady_exclusions=row.steady_exclusions,
    )
    ev = extract_capture_window_evidence(cap)
    shared = ev["boundary_report"]
    for key in (
      "admission_edge",
      "final_l2_ack_edge",
      "task_window_edges",
      "enqueue_through_ack",
      "measured_queue_edges",
      "total_l2_bytes",
      "l2_read_bytes",
      "l2_write_bytes",
      "total_tasks",
      "steady_window",
      "intermediate_transfers",
      "intermediate_l2_bytes",
      "program_bytes",
      "boundary_beats",
      "boundary_tickets",
      "session",
    ):
      assert shared[key] == full_grade[key], f"{row_key}: mismatch on {key}"
    assert len(shared["wave_windows"]) == len(full_grade["wave_windows"])
    for sw, fw in zip(shared["wave_windows"], full_grade["wave_windows"], strict=True):
      for wk in (
        "wave_id",
        "ctx_slot",
        "ctx_generation",
        "warmup",
        "admission_edge",
        "final_l2_ack_edge",
        "edges",
        "enqueue_edge",
        "queue_edges",
        "final_edge",
        "done_edge",
        "plan_enqueue_edge",
        "plan_attempt_edges",
        "route_to_plan_edges",
        "blocks",
        "useful_macs",
        "l2_read_bytes",
        "l2_write_bytes",
        "program",
      ):
        assert sw[wk] == fw[wk], f"{row_key} wave {fw['wave_id']}: mismatch on {wk}"


@pytest.mark.skipif(not HAS_BASELINE, reason="read-only R30 baseline archive not present")
def test_all_108_derived_captures_17_profiles_6_steady_222_enqueues() -> None:
  """Verify all 108 derived captures against timeline.json, profile_recomputed.json, and receipt."""
  idx = json.loads((ARCHIVE_R2 / "derived/index.json").read_text(encoding="utf-8"))
  tl = json.loads((REVIEW_BASE / "timeline.json").read_text(encoding="utf-8"))
  pr = json.loads((REVIEW_BASE / "profile_recomputed.json").read_text(encoding="utf-8"))
  rec26 = json.loads((ARCHIVE_R2 / "v4_26/profile/receipt.json").read_text(encoding="utf-8"))
  ledger_by_key = {
    f"{r['row']}/{r['temperature']}/rep{r['repetition']}": r for r in rec26["measurement_ledger"]
  }

  runs = idx["runs"]
  assert len(runs) == 108

  enqueue_count = 0
  profile_count = 0
  steady_ids: list[str] = []
  non_steady_profile_count = 0
  mfe_separated_count = 0

  for entry in runs:
    rid = str(entry["id"])
    grp = str(entry["group"])
    cap = ARCHIVE_R2 / str(entry["raw_capture_relpath"])
    mfe_map = _collect_mfe_acks(cap)
    ev = extract_capture_window_evidence(cap, mfe_remote_ack_by_owner=mfe_map)
    ws = ev["window_summary"]
    lc_by_ow = {lc["owner"]: lc for lc in ev["task_lifecycle"]}
    t_ref = tl[rid]

    # 1. All 222 enqueue edges strictly match formal `routes.enqueue_edge` (never `TASK_PLAN`)
    mm_ref = {m[0]: (int(m[1]), int(m[2])) for m in t_ref["enqueue_mismatches"]}
    for ow_s, lc in lc_by_ow.items():
      enqueue_count += 1
      assert ow_s in mm_ref, f"{rid} {ow_s}: missing from baseline mismatch table"
      assert lc["enqueue_edge"] == mm_ref[ow_s][0], f"{rid} {ow_s}: wrong enqueue"
      assert lc["enqueue_edge"] < lc["plan_edge"], f"{rid} {ow_s}: enqueue not before TASK_PLAN"
      assert lc["queue_edges"] == lc["task_commit_edge"] - lc["enqueue_edge"]
      if lc["boundary_remote_ack_edge"] is not None and lc["mfe_remote_ack_edge"] is not None:
        assert lc["boundary_remote_ack_edge"] < lc["mfe_remote_ack_edge"]
        mfe_separated_count += 1

    # 2. All boundary visible remote MEM_RSP ACKs strictly match `timeline.json["mem_rsp_ack"]`
    got_acks = {
      ow_s: lc["boundary_remote_ack_edge"]
      for ow_s, lc in lc_by_ow.items()
      if lc["boundary_remote_ack_edge"] is not None
    }
    assert got_acks == t_ref["mem_rsp_ack"], f"{rid}: boundary ACK mismatch"

    # 3. All 17 profile captures strictly match `profile_recomputed.json` AND `v4_26/profile/receipt.json`
    if grp == "profile":
      profile_count += 1
      pkey = rid[len("profile/") :]
      prow = pr["measurement"][pkey]
      lrow = ledger_by_key[pkey]
      assert ws["measured_main_window"] == prow["main"], f"{rid}: main window mismatch"
      assert ws["measured_main_window_edges"] == prow["task_window_edges"] == lrow["task_window_edges"]
      assert ws["enqueue_through_ack_edges"] == prow["enqueue_through_ack"] == lrow["enqueue_through_ack"]
      assert ws["measured_queue_edges"] == prow["measured_queue_edges"] == lrow["measured_queue_edges"]
      if lrow["steady_edges"] is not None:
        steady_ids.append(rid)
        assert ws["steady_interval"] is not None
        assert ws["steady_interval_edges"] == lrow["steady_edges"]
        assert ws["steady_window"] is not None
        assert ws["steady_window"]["edges"] == lrow["steady_edges"]
      else:
        non_steady_profile_count += 1
        assert ws["steady_interval"] is None
        assert ws["steady_interval_edges"] is None
        assert ws["steady_window"] is None
    else:
      assert ws["steady_interval"] is None, f"{rid}: non-profile must not populate steady_interval"
      assert ws["steady_interval_edges"] is None
      assert ws["steady_window"] is None

  assert enqueue_count == 222
  assert profile_count == 17
  assert len(steady_ids) == 6
  assert non_steady_profile_count == 11
  assert mfe_separated_count == 202


@pytest.mark.skipif(not HAS_BASELINE, reason="read-only R30 baseline archive not present")
def test_n4_warm_rep1_full_derived_trace_and_extra_multi_prime_warm(tmp_path: Path) -> None:
  """Verify N4 warm rep1 through extract_raw_capture_facts + write_trace_txt and multi-prime warm runs."""
  idx = json.loads((ARCHIVE_R2 / "derived/index.json").read_text(encoding="utf-8"))
  by_id = {str(r["id"]): r for r in idx["runs"]}
  rid = "profile/dense_steady/N4_dual_interleaved/warm/rep1"
  rspec = by_id[rid]
  cap = ARCHIVE_R2 / str(rspec["raw_capture_relpath"])

  elf_idx = build_elf_index([ARCHIVE_R2 / "v4_26/packages"])
  prof = detect_capture_profile(cap, elf_idx)
  dinfo = {"executed_slots_by_owner": {}, "slots": rspec["slots_summary"]}
  facts = extract_raw_capture_facts(cap, prof, dinfo, rel_prefix=str(rspec["raw_capture_relpath"]))

  ws = facts["window_summary"]
  assert ws["measured_main_window"] == [27280, 186095]
  assert ws["measured_main_window_edges"] == 158816
  assert ws["enqueue_through_ack_edges"] == 158837
  assert ws["measured_queue_edges"] == [23, 21, 23, 21, 21, 21, 21, 21]
  assert ws["steady_interval"] == [67612, 145974]
  assert ws["steady_interval_edges"] == 78363
  assert ws["steady_window"]["interior_blocks"] == 8
  assert ws["warm_prime_excluded_range"] == [1005, 27259]
  assert ws["first_measured_enqueue_edge"] == 27259
  assert ws["first_measured_commit_edge"] == 27280
  assert ws["first_measured_commit_final_edge"] == 27383
  assert ws["first_session_commit_final_edge"] == 2513

  lc_by_ow = {lc["owner"]: lc for lc in facts["task_lifecycle"]}
  assert lc_by_ow["ctx0_gen0"]["warmup"] is True
  assert lc_by_ow["ctx0_gen0"]["enqueue_edge"] == 1005
  assert lc_by_ow["ctx0_gen0"]["boundary_remote_ack_edge"] == 26396
  assert lc_by_ow["ctx0_gen0"]["mfe_remote_ack_edge"] == 26398
  assert lc_by_ow["ctx0_gen4"]["enqueue_edge"] == 147660
  assert lc_by_ow["ctx0_gen4"]["task_commit_edge"] == 147681
  assert lc_by_ow["ctx0_gen4"]["queue_edges"] == 21
  assert lc_by_ow["ctx0_gen4"]["task_commit_final_edge"] == 147789
  assert lc_by_ow["ctx0_gen4"]["boundary_remote_ack_edge"] == 186095
  assert lc_by_ow["ctx0_gen4"]["boundary_remote_ack_msg_index"] == 11039
  assert lc_by_ow["ctx0_gen4"]["mfe_remote_ack_edge"] == 186097
  assert lc_by_ow["ctx0_gen4"]["output_ready_edge"] == 186107
  assert lc_by_ow["ctx0_gen4"]["retire_edge"] == 186113

  sa = json.loads((ARCHIVE_R2 / str(rspec["sql_audit_relpath"])).read_text(encoding="utf-8"))
  tr_p = tmp_path / "n4_warm.trace.txt"
  write_trace_txt(
    tr_p, run_label=rid, profile=prof, disasm_info=dinfo, facts=facts, sql_audit=sa, bookmarks_for_run=[]
  )
  txt = tr_p.read_text(encoding="utf-8")
  assert "Measured main window (COMMIT..visible_L2_ACK): [27280..186095] edges=158816" in txt
  assert (
    "Steady window (interior blocks [4, 5, 6, 7, 8, 9, 10, 11], exclusions=[4, 4]): "
    "[67612..145974] edges=78363"
  ) in txt
  assert "boundary_l2_ack=186095(msg[11039]) mfe_seen_ack=186097 output_ready=186107 retire=186113" in txt
  assert "Warm prime excluded range (enqueue..done): [1005..27259]" in txt

  # Multi-prime warm runs (2 priming waves: C_dual_interleaved/warm & A_nonfused/warm)
  pr = json.loads((REVIEW_BASE / "profile_recomputed.json").read_text(encoding="utf-8"))
  rec26 = json.loads((ARCHIVE_R2 / "v4_26/profile/receipt.json").read_text(encoding="utf-8"))
  ledger_by_key = {
    f"{r['row']}/{r['temperature']}/rep{r['repetition']}": r for r in rec26["measurement_ledger"]
  }
  for pkey, want_primes in (
    ("dense_steady/C_dual_interleaved/warm/rep1", ["prime_p0", "prime_p1"]),
    ("fused/A_nonfused/warm/rep1", ["prime_matrix0", "prime_relu0"]),
    ("ablation/both_double/warm/rep1", ["prime_ablation"]),
  ):
    ev = extract_capture_window_evidence(ARCHIVE_R2 / "v4_26/profile/runs" / pkey)
    ws_p = ev["window_summary"]
    assert ws_p["warm_prime_window"]["wave_ids"] == want_primes
    assert ws_p["measured_main_window"] == pr["measurement"][pkey]["main"]
    assert ws_p["measured_main_window_edges"] == pr["measurement"][pkey]["task_window_edges"]
    assert ws_p["steady_interval_edges"] == ledger_by_key[pkey]["steady_edges"]


@pytest.mark.skipif(not HAS_BASELINE, reason="read-only R30 baseline archive not present")
def test_cancel_reset_reuse_isolates_late_echo_retire_and_reset_owner() -> None:
  """Cancel+reset+reuse keeps true Gen1 RETIRE (3128), separates late echo (5255), and windows Gen2."""
  cap = ARCHIVE_R2 / "v4_25/architecture/cancel_reset_reuse_n1/active_mac"
  ev = extract_capture_window_evidence(cap, mfe_remote_ack_by_owner=_collect_mfe_acks(cap))
  ws = ev["window_summary"]
  assert ws["measured_main_window"] == [3975, 12622]
  assert ws["measured_main_window_edges"] == 8648
  assert ws["steady_interval"] is None
  assert ws["warm_prime_excluded_range"] is None
  assert ws["cancelled_owners"] == ["ctx0_gen0"]
  lc_by_ow = {lc["owner"]: lc for lc in ev["task_lifecycle"]}
  assert lc_by_ow["ctx0_gen0"]["completion_status"] == "RESET"
  assert lc_by_ow["ctx0_gen0"]["retire_edge"] == 3128
  assert lc_by_ow["ctx0_gen0"]["late_echo_retire_edges"] == [5255]
  assert lc_by_ow["ctx0_gen0"]["boundary_remote_ack_edge"] is None
  assert lc_by_ow["ctx0_gen0"]["mfe_remote_ack_edge"] is None
  assert lc_by_ow["ctx0_gen1"]["completion_status"] == "DONE"
  assert lc_by_ow["ctx0_gen1"]["enqueue_edge"] == 3954
  assert lc_by_ow["ctx0_gen1"]["task_commit_edge"] == 3975
  assert lc_by_ow["ctx0_gen1"]["boundary_remote_ack_edge"] == 12622
  assert lc_by_ow["ctx0_gen1"]["mfe_remote_ack_edge"] == 12624
  assert lc_by_ow["ctx0_gen1"]["retire_edge"] == 12641


# ---------------------------------------------------------------------------
# 3. Adversarial Counterexamples (Isolated Copies Only; Original Baseline Untouched)
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not HAS_BASELINE, reason="read-only R30 baseline archive not present")
def test_counterexample_ignores_poisoned_report_and_services_summary(tmp_path: Path) -> None:
  """Poisoned `report.json` & `services.json` window summaries are never trusted."""
  src = ARCHIVE_R2 / "v4_26/profile/runs/dense_steady/N4_dual_interleaved/warm/rep1"
  cap = _copy_capture_minimal(src, tmp_path / "poison_summary")
  poison = {
    "measured_main_window": [1, 999999],
    "steady_interval": [10, 20],
    "warm_prime_excluded_range": [1, 2],
  }
  (cap / "report.json").write_text(json.dumps(poison), encoding="utf-8")
  svc_p = cap / "passive/services.json"
  svc = json.loads(svc_p.read_text(encoding="utf-8"))
  svc.update(poison)
  svc_p.write_text(json.dumps(svc), encoding="utf-8")

  ev = extract_capture_window_evidence(cap)
  ws = ev["window_summary"]
  assert ws["measured_main_window"] == [27280, 186095]
  assert ws["measured_main_window_edges"] == 158816
  assert ws["steady_interval_edges"] == 78363
  assert ws["warm_prime_excluded_range"] == [1005, 27259]


@pytest.mark.skipif(not HAS_BASELINE, reason="read-only R30 baseline archive not present")
def test_counterexample_never_guesses_warm_from_prime_p0_filename(tmp_path: Path) -> None:
  """Decoy `prime_p0.bin` on cold run does not create warm exclusion; deleting it on warm still works."""
  # (a) Cold run with decoy prime_p0.bin
  cold_src = ARCHIVE_R2 / "v4_26/profile/runs/dense_steady/N4_dual_interleaved/cold/rep1"
  cold_cap = _copy_capture_minimal(cold_src, tmp_path / "cold_with_decoy_prime")
  (cold_cap / "passive/prime_p0.bin").write_bytes(b"\x00" * 1024)
  ev_cold = extract_capture_window_evidence(cold_cap)
  assert ev_cold["window_summary"]["warm_prime_excluded_range"] is None
  assert ev_cold["window_summary"]["measured_main_window"] == [760, 160955]
  assert ev_cold["window_summary"]["steady_interval_edges"] == 78363

  # (b) Warm run with prime_p0.bin deleted
  warm_src = ARCHIVE_R2 / "v4_26/profile/runs/dense_steady/N4_dual_interleaved/warm/rep1"
  warm_cap = _copy_capture_minimal(warm_src, tmp_path / "warm_without_prime_file")
  (warm_cap / "passive/prime_p0.bin").unlink()
  ev_warm = extract_capture_window_evidence(warm_cap)
  assert ev_warm["window_summary"]["warm_prime_excluded_range"] == [1005, 27259]
  assert ev_warm["window_summary"]["measured_main_window"] == [27280, 186095]
  assert ev_warm["window_summary"]["measured_main_window_edges"] == 158816
  assert ev_warm["window_summary"]["steady_interval_edges"] == 78363


@pytest.mark.skipif(not HAS_BASELINE, reason="read-only R30 baseline archive not present")
def test_counterexample_never_uses_retire_as_ack_and_rejects_bad_visibility(tmp_path: Path) -> None:
  """Shifting RETIRE does not shift measured window; dropping or non-VIS_L2 MEM_RSP fails closed."""
  src = ARCHIVE_R2 / "v4_25/runs/cu_n4_pow/dual"

  # (a) Shift final RETIRE edge +5 (still < TASK_COMPLETION) on both sides -> measured window UNCHANGED!
  cap_shift = _copy_capture_minimal(src, tmp_path / "shift_retire")
  for side in ("normal", "passive"):
    sdir = cap_shift / side
    bnd = json.loads((sdir / "boundary.json").read_text(encoding="utf-8"))
    for m in reversed(bnd["messages"]):
      if m["type"] == "RETIRE":
        m["edge"] += 5
        break
    _resign_boundary_session(sdir, bnd)
  ev_shift = extract_capture_window_evidence(cap_shift)
  assert ev_shift["window_summary"]["measured_main_window"] == [233, 1185]
  lc_by_ow = {lc["owner"]: lc for lc in ev_shift["task_lifecycle"]}
  assert lc_by_ow["ctx1_gen0"]["boundary_remote_ack_edge"] == 1185
  assert lc_by_ow["ctx1_gen0"]["retire_edge"] == 1208

  # (b) Drop final write MEM_RSP (while RETIRE stays intact) -> MUST raise INCOMPLETE!
  cap_drop = _copy_capture_minimal(src, tmp_path / "drop_write_ack")
  for side in ("normal", "passive"):
    sdir = cap_drop / side
    bnd = json.loads((sdir / "boundary.json").read_text(encoding="utf-8"))
    last_rsp_idx = max(i for i, m in enumerate(bnd["messages"]) if m["type"] == "MEM_RSP")
    bnd["messages"].pop(last_rsp_idx)
    bnd["reply_queue"].pop()
    bnd["beat_count"] -= 1
    _resign_boundary_session(sdir, bnd)
  with pytest.raises(CaptureError) as exc_drop:
    extract_capture_window_evidence(cap_drop)
  assert exc_drop.value.verdict == "INCOMPLETE"

  # (c) Demote final write MEM_RSP visibility from VIS_L2 (1) to VIS_NONE (0) -> MUST raise FAIL!
  cap_vis = _copy_capture_minimal(src, tmp_path / "bad_vis_ack")
  for side in ("normal", "passive"):
    sdir = cap_vis / side
    bnd = json.loads((sdir / "boundary.json").read_text(encoding="utf-8"))
    rsp_idx = 0
    last_write_rsp = None
    last_write_q_idx = -1
    for m in bnd["messages"]:
      if m["type"] == "MEM_RSP":
        if m["fields"]["visibility"] == 1:
          last_write_rsp = m
          last_write_q_idx = rsp_idx
        rsp_idx += 1
    assert last_write_rsp is not None
    last_write_rsp["fields"]["visibility"] = 0
    bnd["reply_queue"][last_write_q_idx]["header"] = wire.pack(
      "MEM_RSP", last_write_rsp["fields"], last_write_rsp["seq"]
    ).hex()
    _resign_boundary_session(sdir, bnd)
  with pytest.raises(CaptureError) as exc_vis:
    extract_capture_window_evidence(cap_vis)
  assert exc_vis.value.verdict == "FAIL"


@pytest.mark.skipif(not HAS_BASELINE, reason="read-only R30 baseline archive not present")
def test_counterexample_rejects_bad_routes_mfe_causality_and_pair_drift(tmp_path: Path) -> None:
  """Rejects missing/misordered routes, MFE ACK before boundary ACK, warm->cold tamper, and pair drift."""
  src = ARCHIVE_R2 / "v4_25/runs/cu_n4_pow/dual"

  # (a) Truncated routes -> INCOMPLETE (never falls back to TASK_PLAN)
  cap_rt = _copy_capture_minimal(src, tmp_path / "missing_route")
  for side in ("normal", "passive"):
    sdir = cap_rt / side
    bnd = json.loads((sdir / "boundary.json").read_text(encoding="utf-8"))
    bnd["routes"].pop()
    _resign_boundary_session(sdir, bnd)
  with pytest.raises(CaptureError) as exc_rt:
    extract_capture_window_evidence(cap_rt)
  assert exc_rt.value.verdict == "INCOMPLETE"

  # (b) route.enqueue_edge > plan_enqueue_edge -> FAIL
  cap_enq = _copy_capture_minimal(src, tmp_path / "bad_enqueue_order")
  for side in ("normal", "passive"):
    sdir = cap_enq / side
    bnd = json.loads((sdir / "boundary.json").read_text(encoding="utf-8"))
    bnd["routes"][0]["enqueue_edge"] = bnd["tickets"][0]["plan_enqueue_edge"] + 1
    _resign_boundary_session(sdir, bnd)
  with pytest.raises(CaptureError) as exc_enq:
    extract_capture_window_evidence(cap_enq)
  assert exc_enq.value.verdict == "FAIL"

  # (c) MFE seen ACK earlier than boundary visible ACK -> FAIL
  with pytest.raises(CaptureError) as exc_mfe:
    extract_capture_window_evidence(src, mfe_remote_ack_by_owner={(0, 0): 899, (1, 0): 1187})
  assert exc_mfe.value.verdict == "FAIL"

  # (d) Normal vs passive boundary divergence -> FAIL
  cap_div = _copy_capture_minimal(src, tmp_path / "pair_drift")
  nbnd = json.loads((cap_div / "normal/boundary.json").read_text(encoding="utf-8"))
  nbnd["routes"][0]["group_cycle"] += 1
  _resign_boundary_session(cap_div / "normal", nbnd)
  with pytest.raises(CaptureError) as exc_div:
    extract_capture_window_evidence(cap_div)
  assert exc_div.value.verdict == "FAIL"

  # (e) Tampering warm profile manifest temperature from "warm" to "cold" -> fails closed
  warm_src = ARCHIVE_R2 / "v4_26/profile/runs/dense_steady/N4_dual_interleaved/warm/rep1"
  cap_wt = _copy_capture_minimal(warm_src, tmp_path / "tamper_warm_temp")
  for side in ("normal", "passive"):
    sdir = cap_wt / side
    man = json.loads((sdir / "manifest.json").read_text(encoding="utf-8"))
    man["scenario"]["temperature"] = "cold"
    _write_manifest_and_resign(sdir, man)
  with pytest.raises(CaptureError) as exc_wt:
    extract_capture_window_evidence(cap_wt)
  assert exc_wt.value.verdict == "input_error"

  # (f) Formatters render clean human-readable lines without leaking absolute host paths
  ev_ok = extract_capture_window_evidence(src, mfe_remote_ack_by_owner={(0, 0): 902, (1, 0): 1187})
  rendered = "\n".join(
    [
      *format_window_summary_lines(ev_ok["window_summary"]),
      *format_task_lifecycle_lines(ev_ok["task_lifecycle"]),
    ]
  )
  assert "Steady window: None (not applicable)" in rendered
  assert "boundary_l2_ack=1185(msg[57]) mfe_seen_ack=1187" in rendered
  assert "/home/" not in rendered
  assert BOUNDARY_SCHEMA == "cn_cu_workload_boundary/v1"
  assert DerivedTraceError("FAIL", "x").verdict == "FAIL"
