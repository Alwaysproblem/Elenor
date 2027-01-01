"""Narrow tests for R29 (108-run roster, N=1 E2 & cancel pre-reset retire reconciliation,
controlled adjacent-cycle LMD counterexample) and R23 (Ex5 40-coordinate bookmark gate).

Reads original captures in `out/coral_nexus/n4-examples/attempt-v4-27-r2` strictly read-only;
all adversarial mutations run exclusively on isolated copies inside `tmp_path`.
"""

from __future__ import annotations

import copy
import gzip
import json
import shutil
from pathlib import Path
from typing import Any

import pytest

from hardware.coral_nexus.verification.checkers.cu_v4_archive_verifier import (
  _independent_raw_slice_counts,
  _verify_bookmarks,
)
from hardware.coral_nexus.verification.checkers.cu_v4_derived_contracts import (
  CONTROLLED_LMD_COUNTEREXAMPLE_RELPATH,
  CONTROLLED_LMD_OBSERVATION_KIND,
  CONTROLLED_LMD_PERFETTO_RELPATH,
  EXPECTED_ARCHIVE_RUN_COUNT,
  EXPECTED_CANCEL_RUN_COUNT,
  EXPECTED_EX5_BOOKMARK_COUNT,
  EXPECTED_LEGACY_RUN_IDS,
  EXPECTED_N1_RUN_COUNT,
  EXPECTED_UCE_RUN_COUNT,
  OFFICIAL_ARCHIVE_RUN_CONTRACTS,
  REAL_DUT_LMD_OBSERVATION_KIND,
  build_lmd_adjacent_cycle_counterexample,
  reconcile_uce_e2_and_retires,
  validate_full_archive_run_roster,
  verify_ex5_coordinate_bookmarks,
  verify_lmd_adjacent_counterexample,
)
from hardware.coral_nexus.verification.checkers.cu_v4_derived_trace import (
  DEFAULT_OBJDUMP_BIN,
  DEFAULT_TRACE_PROCESSOR_BIN,
  build_elf_index,
  build_ex5_512_table,
  detect_capture_profile,
  emit_perfetto_traces,
  extract_raw_capture_facts,
  generate_and_verify_disasm,
  run_perfetto_sql_audit,
  sha256_file,
  write_trace_txt,
)
from hardware.coral_nexus.verification.unit.cu.run_v4_archive import (
  _extract_run_bookmarks,
  build_official_run_roster,
)

_REPO_ROOT = Path(__file__).resolve().parents[2]
_REAL_ARCHIVE_ROOT = _REPO_ROOT / "out/coral_nexus/n4-examples/attempt-v4-27-r2"
_TP_BIN = (
  _REAL_ARCHIVE_ROOT / "tools/trace_processor_shell"
  if (_REAL_ARCHIVE_ROOT / "tools/trace_processor_shell").is_file()
  else DEFAULT_TRACE_PROCESSOR_BIN
)
_OBJDUMP_BIN = (
  _REAL_ARCHIVE_ROOT / "tools/llvm-objdump"
  if (_REAL_ARCHIVE_ROOT / "tools/llvm-objdump").is_file()
  else DEFAULT_OBJDUMP_BIN
)


def _require_real_archive() -> Path:
  if not (_REAL_ARCHIVE_ROOT / "derived/index.json").is_file():
    pytest.skip(f"read-only archive corpus not present: {_REAL_ARCHIVE_ROOT}")
  return _REAL_ARCHIVE_ROOT


def _copy_capture_isolated(src_cap: Path, dst_cap: Path) -> Path:
  shutil.copytree(src_cap, dst_cap)
  return dst_cap


def _read_jsonl_lines(path: Path) -> tuple[list[str], bool]:
  if path.suffix == ".gz":
    with gzip.open(path, "rt", encoding="utf-8") as fh:
      return fh.read().splitlines(), True
  return path.read_text(encoding="utf-8").splitlines(), False


def _write_jsonl_lines(path: Path, lines: list[str], gz: bool) -> None:
  data = ("\n".join(lines) + "\n").encode("utf-8")
  if gz:
    with gzip.open(path, "wb") as fh:
      fh.write(data)
  else:
    path.write_bytes(data)


def _find_stream(base: Path, name: str) -> Path:
  for cand in (base / name, base / f"{name}.gz"):
    if cand.is_file():
      return cand
  raise FileNotFoundError(f"stream {name} not found under {base}")


# ---------------------------------------------------------------------------
# R29-1: Exact 108-item roster enforcement (zero missing / dup / extra / weakening)
# ---------------------------------------------------------------------------
def test_r29_official_108_roster_contract_and_tamper_enforcement() -> None:
  roster = build_official_run_roster()
  assert len(roster) == EXPECTED_ARCHIVE_RUN_COUNT == 108
  assert len(OFFICIAL_ARCHIVE_RUN_CONTRACTS) == EXPECTED_ARCHIVE_RUN_COUNT == 108
  assert {s.run_id for s in roster} == set(OFFICIAL_ARCHIVE_RUN_CONTRACTS)

  uce_cnt = sum(1 for c in OFFICIAL_ARCHIVE_RUN_CONTRACTS.values() if c["has_uce_stream"])
  leg_ids = {rid for rid, c in OFFICIAL_ARCHIVE_RUN_CONTRACTS.items() if c["is_legacy"]}
  assert uce_cnt == EXPECTED_UCE_RUN_COUNT == 107
  assert leg_ids == EXPECTED_LEGACY_RUN_IDS == {"profile/fused/A_nonfused/cold/rep1"}

  # Build valid 108-entry index_doc matching every contract
  valid_runs: list[dict[str, Any]] = []
  for spec in roster:
    c = OFFICIAL_ARCHIVE_RUN_CONTRACTS[spec.run_id]
    ent: dict[str, Any] = {
      "id": spec.run_id,
      "group": spec.group,
      "raw_capture_relpath": spec.raw_capture_relpath,
      "require_four_mac": spec.require_four_mac,
      "require_triple_instances": list(spec.require_triple_instances)
      if spec.require_triple_instances is not None
      else None,
      "require_empty_triple": spec.require_empty_triple,
      "stage2_preload": spec.stage2_preload,
      "has_uce_stream": c["has_uce_stream"],
      "profile_kind": "legacy_cs1_nonfused" if c["is_legacy"] else "v4_dual_slot",
    }
    if spec.is_ex5:
      ent["ex5_512_relpath"] = f"derived/{spec.out_subdir}/ex5_512_table.json"
    valid_runs.append(ent)
  valid_idx: dict[str, Any] = {
    "runs": valid_runs,
    "stream_partition": {
      "total_runs": EXPECTED_ARCHIVE_RUN_COUNT,
      "uce_stream_runs": EXPECTED_UCE_RUN_COUNT,
      "legacy_no_uce_runs": sorted(EXPECTED_LEGACY_RUN_IDS),
    },
  }
  assert validate_full_archive_run_roster(valid_runs, index_doc=valid_idx) == []

  # 1. Drop a previously unguarded profile/peak run -> FAIL
  for drop_id in ("profile/dense_steady/B_serial/cold/rep1", "peak/cu_c2_n4_vme3_tk2_peak_q"):
    dropped = [r for r in valid_runs if r["id"] != drop_id]
    assert len(dropped) == EXPECTED_ARCHIVE_RUN_COUNT - 1
    errs = validate_full_archive_run_roster(dropped, index_doc=valid_idx)
    assert any(v == "FAIL" and drop_id in m for v, m in errs), errs

  # 2. Add 1 extra fabricated run -> FAIL
  extra_runs = [*valid_runs, {**valid_runs[0], "id": "extra/fabricated_run"}]
  errs = validate_full_archive_run_roster(extra_runs, index_doc=valid_idx)
  assert any(v == "FAIL" and "unexpected extra" in m for v, m in errs), errs

  # 3. Duplicate 1 run -> FAIL
  dup_runs = [*valid_runs[:-1], copy.deepcopy(valid_runs[0])]
  errs = validate_full_archive_run_roster(dup_runs, index_doc=valid_idx)
  assert any(v == "FAIL" and "duplicate" in m for v, m in errs), errs

  # 4. Weaken positive/negative/stress/Ex5/legacy contracts -> FAIL
  def _mut_run(rid: str, key: str, val: Any) -> list[tuple[str, str]]:
    m = copy.deepcopy(valid_runs)
    for r in m:
      if r["id"] == rid:
        r[key] = val
    return validate_full_archive_run_roster(m, index_doc=valid_idx)

  assert any(
    "require_four_mac" in m
    for _, m in _mut_run("four_mac_n4_2plus2/default_2plus2", "require_four_mac", False)
  )
  assert any(
    "require_triple_instances" in m
    for _, m in _mut_run("triple_lmd_n4_2plus2/full_pool", "require_triple_instances", [0, 1])
  )
  assert any(
    "require_empty_triple" in m
    for _, m in _mut_run("profile/ablation/serial/cold/rep1", "require_empty_triple", False)
  )
  assert any(
    "ex5_512_relpath" in m for _, m in _mut_run("cu_n4_matmul_add_matmul/dual", "ex5_512_relpath", None)
  )
  assert any(
    "stage2_preload" in m
    for _, m in _mut_run("gen_ex5_stage2_local_preload_control/dual", "stage2_preload", False)
  )
  assert any("has_uce_stream" in m for _, m in _mut_run("triple_lmd_n1/full_pool", "has_uce_stream", False))
  assert any(
    "illegally downgraded to legacy" in m
    for _, m in _mut_run("triple_lmd_n1/full_pool", "profile_kind", "legacy_cs1_nonfused")
  )
  assert any(
    "legacy control misclassified" in m
    for _, m in _mut_run("profile/fused/A_nonfused/cold/rep1", "profile_kind", "v4_dual_slot")
  )

  # 5. Corrupt stream_partition -> FAIL
  bad_idx = copy.deepcopy(valid_idx)
  bad_idx["stream_partition"]["uce_stream_runs"] = 106
  errs = validate_full_archive_run_roster(valid_runs, index_doc=bad_idx)
  assert any("uce_stream_runs" in m for _, m in errs), errs


# ---------------------------------------------------------------------------
# R29-2: Full 108-run real corpus UCE E2 / cancel pre-reset retire / legacy audit
# ---------------------------------------------------------------------------
def test_r29_real_corpus_108_uce_e2_cancel_retire_and_legacy_reconciliation() -> None:
  root = _require_real_archive()
  roster = build_official_run_roster()
  idx_old = json.loads((root / "derived/index.json").read_text(encoding="utf-8"))
  old_meta = {r["id"]: r for r in idx_old["runs"]}

  uce_runs = 0
  legacy_runs = 0
  n1_runs = 0
  cancel_runs = 0
  n1_e2_total = 0
  multi_e2_total = 0
  pre_ret_total = 0
  post_ret_total = 0
  ret_total = 0
  cancelled_unret_total = 0

  for spec in roster:
    cap = root / spec.raw_capture_relpath
    om = old_meta[spec.run_id]
    is_legacy = spec.run_id in EXPECTED_LEGACY_RUN_IDS
    res = reconcile_uce_e2_and_retires(
      cap,
      instances=int(om["instances"]),
      last_edge=int(om["last_edge"]),
      has_v4_probes=not is_legacy,
      rel_prefix=spec.raw_capture_relpath,
    )
    c = res["counts"]
    if res["has_uce_stream"]:
      uce_runs += 1
      if int(om["instances"]) == 1:
        n1_runs += 1
    else:
      legacy_runs += 1
    if res["is_cancel_run"]:
      cancel_runs += 1
    n1_e2_total += int(c["uce_e2_from_side_n1"])
    multi_e2_total += int(c["uce_e2_cross_checked_multi"])
    pre_ret_total += int(c["retire_pre_reset"])
    post_ret_total += int(c["retire_post_reset"])
    ret_total += int(c["retire_total"])
    cancelled_unret_total += int(c["cancelled_unretired_ops"])

    # Spot-check review-cited N=1 & cancel captures
    if spec.run_id == "triple_lmd_n1/full_pool":
      assert c["uce_e2_from_side_n1"] == 99 and c["uce_e2_cross_checked_multi"] == 0
      hit = [ev for ev in res["e2_events"] if ev["edge"] == 2703 and ev["op_seq"] == 15]
      assert len(hit) == 1
      assert hit[0]["tag"] == 0x1E01E and hit[0]["pc"] == 0x3C and hit[0]["uce_raw_line"] == 77
      assert hit[0]["source"] == "uce_issue.e2_accept"
      assert hit[0]["operation"] is None and hit[0]["instance_mask"] is None and hit[0]["am_bank"] is None
    elif spec.run_id == "cancel_reset_reuse_n1/active_mac":
      assert c["uce_e2_from_side_n1"] == 68
      assert c["retire_pre_reset"] == 42 and c["retire_post_reset"] == 1709 and c["retire_total"] == 1751
      all_rets = [r for v in res["retires_by_ctx"].values() for r in v]
      pre_edges = sorted(r["edge"] for r in all_rets if r["generation_phase"] == "pre_reset_gen1")
      post_edges = sorted(r["edge"] for r in all_rets if r["generation_phase"] == "post_reset_gen2")
      assert len(pre_edges) == 42 and pre_edges[0] == 1775
      assert len(post_edges) == 1709 and post_edges[0] == 5268
      # Zero duplicate (ctx, gen, op_seq) keys
      ret_keys = [(r["ctx"], r["gen"], r["op_seq"]) for r in all_rets]
      assert len(ret_keys) == len(set(ret_keys)) == 1751
    elif spec.run_id == "profile/fused/A_nonfused/cold/rep1":
      assert res["has_uce_stream"] is False
      assert res["stream_class"] == "legacy_nonfused_no_uce_stream"
      assert c["retire_total"] == 7647 and c["uce_e2_total"] == 0

  assert uce_runs == EXPECTED_UCE_RUN_COUNT == 107
  assert legacy_runs == 1
  assert n1_runs == EXPECTED_N1_RUN_COUNT == 13
  assert cancel_runs == EXPECTED_CANCEL_RUN_COUNT == 11
  assert n1_e2_total == 7788
  assert multi_e2_total == 21465
  assert pre_ret_total == 12867
  assert post_ret_total == 37755
  assert ret_total == 496181
  assert cancelled_unret_total == 60


# ---------------------------------------------------------------------------
# R29-3: End-to-end Perfetto + SQL + independent raw audit on real representatives
# ---------------------------------------------------------------------------
def test_r29_real_representative_perfetto_sql_and_independent_audit(tmp_path: Path) -> None:
  root = _require_real_archive()
  elf_idx = build_elf_index([root / "v4_25/packages", root / "v4_25/architecture", root / "v4_26/packages"])
  roster_by_id = {s.run_id: s for s in build_official_run_roster()}
  dcache: dict[str, dict[str, Any]] = {}

  reps = (
    ("triple_lmd_n1/full_pool", 99, 0, True),
    ("cancel_reset_reuse_n1/active_mac", 68, 42, True),
    ("triple_lmd_n4_2plus2/full_pool", 396, 0, True),
    ("profile/fused/A_nonfused/cold/rep1", 0, 0, False),
  )
  for rid, want_e2, want_pre_ret, want_has_uce in reps:
    spec = roster_by_id[rid]
    cap = root / spec.raw_capture_relpath
    out_d = tmp_path / spec.out_subdir
    out_d.mkdir(parents=True, exist_ok=True)
    prof = detect_capture_profile(cap, elf_idx)
    dinfo = generate_and_verify_disasm(
      cap, prof, out_d / f"{spec.stem}.disasm.txt", objdump_bin=_OBJDUMP_BIN, disasm_cache=dcache
    )
    facts = extract_raw_capture_facts(cap, prof, dinfo, rel_prefix=spec.raw_capture_relpath)
    assert facts["uce_stream_summary"]["has_uce_stream"] is want_has_uce
    assert facts["uce_stream_summary"]["counts"]["uce_e2_total"] == want_e2
    assert facts["uce_stream_summary"]["counts"]["retire_pre_reset"] == want_pre_ret

    bms = _extract_run_bookmarks(spec, facts, None, root)
    if rid == "triple_lmd_n4_2plus2/full_pool":
      # Must NEVER emit a 367-cycle non-adjacent window as LMD_STITCHED_ONLY!
      assert facts["raw_lmd_adjacent_only"] == []
      assert len(facts["raw_lmd_nonadjacent_pairwise_only"]) >= 1
      assert all(b["family"] != "LMD_STITCHED_ONLY" for b in bms)
      na_bms = [b for b in bms if b["family"] == "LMD_NONADJACENT_PAIRWISE_ONLY"]
      assert len(na_bms) == 1 and int(na_bms[0]["edge_gap"]) > 1

    vols = emit_perfetto_traces(facts, bms, out_d, spec.stem, include_vme=prof.has_v4_probes)
    sa = run_perfetto_sql_audit(
      [v["path"] for v in vols],
      facts,
      bms,
      trace_processor_bin=_TP_BIN,
      require_four_mac=spec.require_four_mac,
      require_triple_instances=spec.require_triple_instances,
      require_empty_triple=spec.require_empty_triple,
      include_vme=prof.has_v4_probes,
    )
    assert sa["verdict"] == "PASS", f"{rid}: {sa['errors']}"
    indep = _independent_raw_slice_counts(
      cap,
      prof.last_edge,
      instances=prof.instances,
      include_vme=prof.has_v4_probes,
      rel_prefix=spec.raw_capture_relpath,
    )
    assert sa["category_counts"].get("UCE", 0) == indep["uce_total"], (rid, sa["category_counts"], indep)
    assert indep["uce_e2"] == want_e2 and indep["retire_pre_reset"] == want_pre_ret

    tr_p = out_d / f"{spec.stem}.trace.txt"
    write_trace_txt(
      tr_p, run_label=rid, profile=prof, disasm_info=dinfo, facts=facts, sql_audit=sa, bookmarks_for_run=bms
    )
    tr_txt = tr_p.read_text(encoding="utf-8")
    assert "UCE stream summary:" in tr_txt


# ---------------------------------------------------------------------------
# R29-4: Isolated-copy adversarial tamper rejections on UCE E2 / cancel retires
# ---------------------------------------------------------------------------
def test_r29_isolated_copy_adversarial_uce_and_retire_tampers(tmp_path: Path) -> None:
  root = _require_real_archive()
  idx_old = {
    r["id"]: r for r in json.loads((root / "derived/index.json").read_text(encoding="utf-8"))["runs"]
  }

  # (a) Multi-way E2 tag tamper on isolated copy of triple_lmd_n4_2plus2/full_pool -> FAIL
  m_id = "triple_lmd_n4_2plus2/full_pool"
  m_meta = idx_old[m_id]
  cap_a = _copy_capture_isolated(root / m_meta["raw_capture_relpath"], tmp_path / "tamper_e2_tag")
  uce_p = _find_stream(cap_a / "passive/probe", "uce_issue.jsonl")
  lines, gz = _read_jsonl_lines(uce_p)
  mutated = False
  for i in range(1, len(lines)):
    o = json.loads(lines[i])
    if o.get("stage") == "e2_accept":
      o["parent_tag"] = hex(int(str(o["parent_tag"]), 0) ^ 1)
      lines[i] = json.dumps(o, separators=(",", ":"))
      mutated = True
      break
  assert mutated
  _write_jsonl_lines(uce_p, lines, gz)
  with pytest.raises(ValueError, match="FAIL:"):
    reconcile_uce_e2_and_retires(
      cap_a,
      instances=int(m_meta["instances"]),
      last_edge=int(m_meta["last_edge"]),
      has_v4_probes=True,
      rel_prefix=m_id,
    )

  # (b) Drop 1 edges.jsonl frontend.e2 row on multi-way -> FAIL
  cap_b = _copy_capture_isolated(root / m_meta["raw_capture_relpath"], tmp_path / "tamper_drop_edges_e2")
  ed_p = _find_stream(cap_b / "passive", "edges.jsonl")
  elines, egz = _read_jsonl_lines(ed_p)
  dropped = False
  for i in range(1, len(elines)):
    o = json.loads(elines[i])
    fe = o.get("frontend") or []
    if any(isinstance(x, dict) and x.get("stage") == "e2" for x in fe):
      o["frontend"] = [x for x in fe if not (isinstance(x, dict) and x.get("stage") == "e2")]
      elines[i] = json.dumps(o, separators=(",", ":"))
      dropped = True
      break
  assert dropped
  _write_jsonl_lines(ed_p, elines, egz)
  with pytest.raises(ValueError, match=r"FAIL:.*missing from edges\.jsonl"):
    reconcile_uce_e2_and_retires(
      cap_b,
      instances=int(m_meta["instances"]),
      last_edge=int(m_meta["last_edge"]),
      has_v4_probes=True,
      rel_prefix=m_id,
    )

  # (c) Cancel pre-reset Gen-1 retire word corruption -> FAIL
  c_id = "cancel_reset_reuse_n1/active_mac"
  c_meta = idx_old[c_id]
  cap_c = _copy_capture_isolated(root / c_meta["raw_capture_relpath"], tmp_path / "tamper_cancel_word")
  cuce = _find_stream(cap_c / "passive/probe", "uce_issue.jsonl")
  clines, cgz = _read_jsonl_lines(cuce)
  mut_c = False
  for i in range(1, len(clines)):
    o = json.loads(clines[i])
    if o.get("stage") == "retire" and int(o.get("edge", 0)) == 1775:
      o["insn_word"] = hex(int(str(o["insn_word"]), 0) ^ 0xFF)
      clines[i] = json.dumps(o, separators=(",", ":"))
      mut_c = True
      break
  assert mut_c
  _write_jsonl_lines(cuce, clines, cgz)
  with pytest.raises(ValueError, match=r"FAIL:.*(?:disagrees with|mismatches) issue"):
    reconcile_uce_e2_and_retires(
      cap_c,
      instances=int(c_meta["instances"]),
      last_edge=int(c_meta["last_edge"]),
      has_v4_probes=True,
      rel_prefix=c_id,
    )

  # (d) Drop 1 post-reset row from retirements.jsonl on cancel run -> FAIL
  cap_d = _copy_capture_isolated(root / c_meta["raw_capture_relpath"], tmp_path / "tamper_cancel_drop_post")
  cret = _find_stream(cap_d / "passive", "retirements.jsonl")
  rlines, rgz = _read_jsonl_lines(cret)
  _write_jsonl_lines(cret, rlines[1:], rgz)
  with pytest.raises(ValueError, match=r"FAIL:.*post-reset retire"):
    reconcile_uce_e2_and_retires(
      cap_d,
      instances=int(c_meta["instances"]),
      last_edge=int(c_meta["last_edge"]),
      has_v4_probes=True,
      rel_prefix=c_id,
    )

  # (e) Delete uce_issue.jsonl on V4 capture -> INCOMPLETE
  cap_e = _copy_capture_isolated(root / c_meta["raw_capture_relpath"], tmp_path / "tamper_del_uce")
  _find_stream(cap_e / "passive/probe", "uce_issue.jsonl").unlink()
  with pytest.raises(ValueError, match="INCOMPLETE:"):
    reconcile_uce_e2_and_retires(
      cap_e,
      instances=int(c_meta["instances"]),
      last_edge=int(c_meta["last_edge"]),
      has_v4_probes=True,
      rel_prefix=c_id,
    )

  # (f) Inject uce_issue.jsonl onto legacy A_nonfused capture -> FAIL
  l_id = "profile/fused/A_nonfused/cold/rep1"
  l_meta = idx_old[l_id]
  cap_f = _copy_capture_isolated(root / l_meta["raw_capture_relpath"], tmp_path / "tamper_legacy_uce")
  (cap_f / "passive/probe").mkdir(parents=True, exist_ok=True)
  (cap_f / "passive/probe/uce_issue.jsonl").write_text(
    '{"schema":"cn_cu_v4_uce_issue/v1"}\n', encoding="utf-8"
  )
  with pytest.raises(ValueError, match="FAIL: legacy"):
    reconcile_uce_e2_and_retires(
      cap_f,
      instances=int(l_meta["instances"]),
      last_edge=int(l_meta["last_edge"]),
      has_v4_probes=False,
      rel_prefix=l_id,
    )


# ---------------------------------------------------------------------------
# R29-5: Controlled adjacent-cycle LMD counterexample (t=LM / t+1=MD) & rejections
# ---------------------------------------------------------------------------
def test_r29_controlled_lmd_adjacent_counterexample_and_gate_rejections(tmp_path: Path) -> None:
  doc = build_lmd_adjacent_cycle_counterexample(
    tmp_path, trace_processor_bin=_TP_BIN, real_dut_adjacent_gap1_count=0
  )
  assert doc["observation_kind"] == CONTROLLED_LMD_OBSERVATION_KIND
  assert doc["is_dut_observation"] is False
  assert doc["lm_edge"] == 100 and doc["md_edge"] == 101 and doc["edge_gap"] == 1
  assert doc["sql_q3_adjacent_count"] == 0
  assert doc["sql_q3_same_edge_discrimination_count"] == 1

  doc_path = tmp_path / CONTROLLED_LMD_COUNTEREXAMPLE_RELPATH
  assert verify_lmd_adjacent_counterexample(tmp_path, doc_path, trace_processor_bin=_TP_BIN) == []

  # Valid controlled LMD_STITCHED_ONLY bookmark passes _verify_bookmarks
  bm_valid = {
    "bookmark": "LMD_STITCHED_ONLY",
    "family": "LMD_STITCHED_ONLY",
    "kind": "counterexample",
    "observation_kind": CONTROLLED_LMD_OBSERVATION_KIND,
    "is_dut_observation": False,
    "lm_edge": 100,
    "md_edge": 101,
    "edge_gap": 1,
    "case": "lmd_adjacent_controlled_counterexample",
    "mode": "t_only_LM_t_plus_1_only_MD",
    "run": "controlled_lmd_adjacent_t_lm_t1_md",
    "edge": None,
    "track": "VME 0 / L,M,D (Controlled Synthetic)",
    "owner": "ctx0_gen0",
    "instance": 0,
    "phase": "controlled_gap1_non_stitch",
    "chain": "block0+1+2",
    "pc": None,
    "tag": None,
    "summary": "Controlled synthetic counterexample: t=100 only LM / t+1=101 only MD",
    "raw_file": CONTROLLED_LMD_COUNTEREXAMPLE_RELPATH,
    "compressed": None,
    "raw_line": 1,
    "line_index": 0,
    "raw_sha256": sha256_file(doc_path),
  }
  bm_p = tmp_path / "derived/bookmarks.json"
  bm_p.write_text(json.dumps({"bookmarks": [bm_valid]}, indent=2) + "\n", encoding="utf-8")
  _, errs = _verify_bookmarks(tmp_path, bm_p, require_all_families=False, trace_processor_bin=_TP_BIN)
  assert errs == [], errs

  # Rejection 1: 367-cycle-gap bookmark masquerading as LMD_STITCHED_ONLY -> FAIL
  bm_367 = copy.deepcopy(bm_valid)
  bm_367["lm_edge"] = 6946
  bm_367["md_edge"] = 7313
  bm_367["edge_gap"] = 367
  bm_p.write_text(json.dumps({"bookmarks": [bm_367]}, indent=2) + "\n", encoding="utf-8")
  _, errs = _verify_bookmarks(tmp_path, bm_p, require_all_families=False, trace_processor_bin=_TP_BIN)
  assert any(v == "FAIL" and "edge_gap==1" in m for v, m in errs), errs

  # Rejection 2: Controlled counterexample falsely claiming is_dut_observation=True -> FAIL
  bm_fake_dut = copy.deepcopy(bm_valid)
  bm_fake_dut["is_dut_observation"] = True
  bm_p.write_text(json.dumps({"bookmarks": [bm_fake_dut]}, indent=2) + "\n", encoding="utf-8")
  _, errs = _verify_bookmarks(tmp_path, bm_p, require_all_families=False, trace_processor_bin=_TP_BIN)
  assert any(v == "FAIL" and "is_dut_observation=False" in m for v, m in errs), errs

  # Rejection 3: Fake REAL_DUT_OBSERVATION pointing at a raw JSONL lacking t=LM-only / t+1=MD-only -> FAIL
  fake_stall_rel = "v4_25/architecture/triple_lmd_n4_2plus2/full_pool/passive/probe/stall_and_am.jsonl"
  fake_stall = tmp_path / fake_stall_rel
  fake_stall.parent.mkdir(parents=True, exist_ok=True)
  fake_stall.write_text(
    '{"schema":"cn_cu_v4_stall_and_am/v1","instances":4}\n'
    '{"edge":100,"instance":0,"source_delivery_kind":"preload_mac","effective_work":32,"diag_zero_or_cancel":0}\n'
    '{"edge":101,"instance":0,"source_delivery_kind":"am_drain"}\n',
    encoding="utf-8",
  )
  bm_fake_real = {
    **bm_valid,
    "case": "triple_lmd_n4_2plus2",
    "mode": "full_pool",
    "run": "triple_lmd_n4_2plus2/full_pool",
    "edge": 100,
    "owner": None,
    "observation_kind": REAL_DUT_LMD_OBSERVATION_KIND,
    "is_dut_observation": True,
    "raw_file": fake_stall_rel,
    "raw_line": 2,
    "raw_sha256": sha256_file(fake_stall),
  }
  bm_p.write_text(json.dumps({"bookmarks": [bm_fake_real]}, indent=2) + "\n", encoding="utf-8")
  _, errs = _verify_bookmarks(tmp_path, bm_p, require_all_families=False, trace_processor_bin=_TP_BIN)
  assert any(v == "FAIL" and "REAL_DUT LMD_STITCHED_ONLY stream check failed" in m for v, m in errs), errs

  # Rejection 4: Stitch CU.D(block=0) from t+1=101 onto t=100 in Perfetto -> live SQL Q3!=0 FAIL!
  perf_p = tmp_path / CONTROLLED_LMD_PERFETTO_RELPATH
  pobj = json.loads(perf_p.read_text(encoding="utf-8"))
  for ev in pobj["traceEvents"]:
    if ev.get("name") == "CU.D":
      ev["ts"] = 100
      ev["args"]["edge"] = 100
  perf_p.write_text(json.dumps(pobj), encoding="utf-8")
  doc_mut = copy.deepcopy(doc)
  doc_mut["perfetto_sha256"] = sha256_file(perf_p)
  doc_path.write_text(json.dumps(doc_mut, indent=2) + "\n", encoding="utf-8")
  errs = verify_lmd_adjacent_counterexample(tmp_path, doc_path, trace_processor_bin=_TP_BIN)
  assert any(v == "FAIL" and "SQL Q3==0" in m for v, m in errs), errs


# ---------------------------------------------------------------------------
# R23: All 40 real Ex5 coordinate bookmarks + independent gate tamper rejections
# ---------------------------------------------------------------------------
def test_r23_real_ex5_40_coordinate_bookmarks_and_adversarial_gate(tmp_path: Path) -> None:
  root = _require_real_archive()
  elf_idx = build_elf_index([root / "v4_25/packages", root / "v4_25/architecture", root / "v4_26/packages"])
  ex5_in_dir = root / "v4_25/inputs/cu_n4_matmul_add_matmul/logical"
  ex5_inputs = {
    c: {k: (ex5_in_dir / f"ctx{c}_{k}.bin").read_bytes() for k in ("A", "B", "D", "W")} for c in (0, 1)
  }
  roster_by_id = {s.run_id: s for s in build_official_run_roster()}
  dcache: dict[str, dict[str, Any]] = {}

  ex5_ids = (
    "cu_n4_matmul_add_matmul/ctx0",
    "cu_n4_matmul_add_matmul/ctx1",
    "cu_n4_matmul_add_matmul/dual",
    "cu_n4_matmul_add_matmul/slot_swap",
    "gen_ex5_stage2_local_preload_control/dual",
  )
  all_ex5_bms: list[dict[str, Any]] = []
  for rid in ex5_ids:
    spec = roster_by_id[rid]
    cap = root / spec.raw_capture_relpath
    prof = detect_capture_profile(cap, elf_idx)
    dinfo = generate_and_verify_disasm(
      cap, prof, tmp_path / f"{spec.stem}.disasm.txt", objdump_bin=_OBJDUMP_BIN, disasm_cache=dcache
    )
    tbl = build_ex5_512_table(
      cap, prof, dinfo, ex5_inputs, rel_prefix=spec.raw_capture_relpath, stage2_preload=spec.stage2_preload
    )
    min_facts: dict[str, Any] = {
      "raw_file_info": {},
      "stall_meta": {},
      "mfe_meta": {},
      "services_meta": {},
      "raw_four_mac_edges": [],
      "raw_triple_lmd": [],
      "raw_lmd_adjacent_only": [],
      "raw_lmd_nonadjacent_pairwise_only": [],
      "raw_lmd_wrong_inst": [],
      "end_retire_by_owner_chain": {},
      "last_use_milestones": [],
      "cancel_anchors": None,
      "mfe_out_moves": [],
    }
    run_bms = _extract_run_bookmarks(spec, min_facts, tbl, root)
    all_ex5_bms.extend(b for b in run_bms if b["family"] == "EX5/TK")

  assert len(all_ex5_bms) == EXPECTED_EX5_BOOKMARK_COUNT == 40
  # Independent gate passes 40/40 against read-only raw streams!
  assert verify_ex5_coordinate_bookmarks(root, list(enumerate(all_ex5_bms)), require_all_40=True) == []

  # Verify all 16 non-origin (3,19) and (15,31) bookmarks separate parent_first vs covering element!
  non_origin = [b for b in all_ex5_bms if (b["coord"]["m"], b["coord"]["k"]) in ((3, 19), (15, 31))]
  assert len(non_origin) == 16
  for b in non_origin:
    for ch in ("C2", "C3"):
      cd = b["stage2_chains"][ch]
      assert cd["elem_edge"] > cd["parent_first_edge"], (b["run"], b["bookmark"], ch, cd)

  # Exact spot-check on review-cited dual ctx0_gen0 (3,19) & (15,31)
  by_key = {(b["run"], b["owner"], b["coord"]["m"], b["coord"]["k"]): b for b in all_ex5_bms}
  b319 = by_key[("cu_n4_matmul_add_matmul/dual", "ctx0_gen0", 3, 19)]
  assert b319["stage2_chains"]["C2"]["parent_first_edge"] == 34443
  assert b319["stage2_chains"]["C2"]["elem_edge"] == 34444
  assert b319["stage2_chains"]["C2"]["parent_tag"] == "0x244e44e"
  assert b319["stage2_chains"]["C2"]["parent_pc"] == "0x61c"
  assert b319["stage2_chains"]["C2"]["pe_a_hex"] == "0x3fa0"
  assert b319["stage2_chains"]["C2"]["pe_a_source"] == "stall_and_am"
  assert b319["stage2_chains"]["C3"]["parent_first_edge"] == 34471
  assert b319["stage2_chains"]["C3"]["elem_edge"] == 34472
  assert b319["stage2_chains"]["C3"]["parent_tag"] == "0x245a45a"
  assert b319["stage2_chains"]["C3"]["parent_pc"] == "0x634"

  b_pre = by_key[("gen_ex5_stage2_local_preload_control/dual", "ctx0_gen0", 3, 19)]
  assert b_pre["stage2_chains"]["C2"]["pe_a_source"] == "edges+stall_and_am"
  assert b_pre["stage2_chains"]["C3"]["pe_a_source"] == "edges+stall_and_am"

  # Adversarial tampers on isolated bookmark copies (must ALL FAIL independent gate!)
  sha_cache: dict[str, str] = {}

  def _check_single_tamper(mut_fn: Any, expect_substr: str) -> None:
    bm_copy = copy.deepcopy(b319)
    mut_fn(bm_copy)
    errs = verify_ex5_coordinate_bookmarks(root, [(0, bm_copy)], require_all_40=False, sha_cache=sha_cache)
    assert any(v == "FAIL" and expect_substr in m for v, m in errs), (expect_substr, errs)

  # 1. Revert covering element back to parent_first_edge (old R23 bug!) -> FAIL
  def _t_revert_elem(b: dict[str, Any]) -> None:
    b["stage2_chains"]["C2"]["elem_edge"] = b["stage2_chains"]["C2"]["parent_first_edge"]
    b["stage2_chains"]["C2"]["elem_line"] = b["stage2_chains"]["C2"]["parent_first_line"]

  _check_single_tamper(_t_revert_elem, "must be > parent_first_edge")

  # 2. Point parent_first_line to covering element (strip=1, non-origin!) -> FAIL
  b00 = copy.deepcopy(by_key[("cu_n4_matmul_add_matmul/dual", "ctx0_gen0", 0, 0)])
  b00["stage2_chains"]["C2"]["parent_first_edge"] = b319["stage2_chains"]["C2"]["elem_edge"]
  b00["stage2_chains"]["C2"]["parent_first_line"] = b319["stage2_chains"]["C2"]["elem_line"]
  errs_pf = verify_ex5_coordinate_bookmarks(root, [(0, b00)], require_all_40=False, sha_cache=sha_cache)
  assert any(v == "FAIL" for v, _ in errs_pf), errs_pf

  # 3. Tamper parent_tag -> FAIL
  def _t_tag(b: dict[str, Any]) -> None:
    b["stage2_chains"]["C2"]["parent_tag"] = "0xdeadbeef"
    b["tag"] = "C2:0xdeadbeef/C3:0x245a45a"

  _check_single_tamper(_t_tag, "0xdeadbeef")

  # 4. Tamper parent_pc -> FAIL
  def _t_pc(b: dict[str, Any]) -> None:
    b["stage2_chains"]["C2"]["parent_pc"] = "0x620"
    b["pc"] = "C2:0x620/C3:0x634"

  _check_single_tamper(_t_pc, "mismatch")

  # 5. Tamper compute_idx -> FAIL
  _check_single_tamper(lambda b: b["stage2_chains"]["C2"].__setitem__("compute_idx", 9), "out of range")

  # 6. Tamper strip / pe_a_lane -> FAIL
  _check_single_tamper(lambda b: b["stage2_chains"]["C2"].__setitem__("strip", 2), "geometry/lane mismatch")
  _check_single_tamper(
    lambda b: b["stage2_chains"]["C2"].__setitem__("pe_a_lane", 0), "geometry/lane mismatch"
  )

  # 7. Tamper bit pattern (BF16 hex across all fields so only raw stream catches it!) -> FAIL
  def _t_bits(b: dict[str, Any]) -> None:
    b["bit_pattern"]["t_hw_hex"] = "0x3f80"
    b["bit_pattern"]["tk_hw_hex"] = "0x3f80"
    b["bit_pattern"]["c2_pe_a_hex"] = "0x3f80"
    b["bit_pattern"]["c3_pe_a_hex"] = "0x3f80"
    b["stage2_chains"]["C2"]["pe_a_hex"] = "0x3f80"
    b["stage2_chains"]["C3"]["pe_a_hex"] = "0x3f80"

  _check_single_tamper(_t_bits, "0x3fa0")

  # 8. Tamper supply_line in stall_and_am.jsonl -> FAIL
  _check_single_tamper(
    lambda b: b["stage2_chains"]["C2"].__setitem__(
      "supply_line", b["stage2_chains"]["C2"]["supply_line"] + 1
    ),
    "stall_and_am supply mismatch",
  )

  # 9. Tamper pe_a_source on VRF -> FAIL
  _check_single_tamper(
    lambda b: b["stage2_chains"]["C2"].__setitem__("pe_a_source", "edges+stall_and_am"), "VRF pe_a_source"
  )

  # 10. Tamper sh_vis_line -> FAIL (owner or edge mismatch)
  _check_single_tamper(
    lambda b: b["tk_supply"].__setitem__("sh_vis_line", b["tk_supply"]["sh_vis_line"] + 1), "w4 sh_vis_line"
  )

  # 10b. Tamper Ex5 instance & 16-bit low-bit ctx_generation spoof -> FAIL
  def _t_inst(b: dict[str, Any]) -> None:
    alt_i = 0 if b["stage2_chains"]["C2"]["instance"] != 0 else 1
    b["stage2_chains"]["C2"]["instance"] = alt_i
    b["instance"] = f"C2:{alt_i}/C3:{b['stage2_chains']['C3']['instance']}"

  _check_single_tamper(_t_inst, "instance")
  _check_single_tamper(lambda b: b.__setitem__("owner", "ctx0_gen65536"), "w4 sh_vis_line owner")

  # 11. Drop 1 of 40 bookmarks (39/40) with require_all_40=True -> FAIL
  errs_39 = verify_ex5_coordinate_bookmarks(
    root, list(enumerate(all_ex5_bms[:-1])), require_all_40=True, sha_cache=sha_cache
  )
  assert any(v == "FAIL" and "expected exactly 40" in m for v, m in errs_39), errs_39
