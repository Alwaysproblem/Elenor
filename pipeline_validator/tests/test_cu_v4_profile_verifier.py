"""V4-26: Adversarial R1-R9 unit tests for Facts-Only Profile & Peak Verifier."""

from __future__ import annotations

import ast
import gzip
import hashlib
import json
import os
from fractions import Fraction
from pathlib import Path
from types import MappingProxyType
from typing import Any

import pytest

from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError
from hardware.coral_nexus.verification.checkers.cu_v4_peak_diag import (
  classify_peak_gap,
  deduplicate_stall_bits,
  verify_parent_timings_v4,
)
from hardware.coral_nexus.verification.checkers.cu_v4_profile_verifier import (
  _REQUIRED_G1_CHECKS,
  VERDICT_EXIT,
  ProfileVerifyError,
  _assert_legacy_has_no_uce_stream,
  _build_profile_return_inputs,
  _check_external_0444,
  _check_regular_no_alias,
  _passive_stream_view,
  _verify_contract_and_schema_isolation,
  _verify_gates_r2,
  _verify_session_manifest,
  check_row7_mfe_overlap,
  check_row8_last_use_phase_causality,
  combine_verdict,
  compute_r9_comparison,
  compute_v4_profile_subject_sha256,
  verify_prettierignore_pin,
  verify_profile_bundle,
)
from hardware.coral_nexus.verification.checkers.cu_workload_schedule import WaveSpec
from hardware.coral_nexus.verification.checkers.cu_workloads_check import WorkloadCase
from hardware.coral_nexus.verification.contracts import cu_perf_observation_v2 as obs_v2
from hardware.coral_nexus.verification.contracts.cu_perf_observation_v1 import ObservationError
from hardware.coral_nexus.verification.matrix.cu_v4_profile_prereg import (
  ACTIVE_V6_FREEZE_CANDIDATE_SHA256,
  PREREG_PATH,
  format_exact_rational,
  load_prereg,
  load_yaml_strict,
  validate_prereg_doc,
)
from pipeline_validator.package import LoadedPackage
from pipeline_validator.package.binding_ir import H
from pipeline_validator.package.vme_policy import VmePolicyPayload

REPO_ROOT = H.parents[1]


def test_r8_exact_rational_single_rounding() -> None:
  # Route A R8 canonical counterexample: -2167 / 3646 -> "-0.5943"
  assert format_exact_rational(Fraction(-2167, 3646), 4) == "-0.5943"
  # Exact half-even tie breaking (zero float conversion)
  assert format_exact_rational(Fraction(1, 20000), 4) == "0.0000"
  assert format_exact_rational(Fraction(3, 20000), 4) == "0.0002"
  assert format_exact_rational(Fraction(-5, 20000), 4) == "-0.0002"
  assert format_exact_rational(Fraction(-1, 20000), 4) == "0.0000"
  assert format_exact_rational(Fraction(0, 1), 4) == "0.0000"


def test_r4_verdict_precedence_3_1_2_0() -> None:
  assert VERDICT_EXIT == {"PASS": 0, "FAIL": 1, "INCOMPLETE": 2, "input_error": 3}
  assert combine_verdict("PASS", "INCOMPLETE") == "INCOMPLETE"
  assert combine_verdict("INCOMPLETE", "FAIL") == "FAIL"
  assert combine_verdict("FAIL", "INCOMPLETE") == "FAIL"
  assert combine_verdict("FAIL", "input_error") == "input_error"
  assert combine_verdict("input_error", "FAIL") == "input_error"
  assert combine_verdict("input_error", "INCOMPLETE") == "input_error"


def test_r3_prereg_strict_yaml_and_no_thresholds() -> None:
  # Duplicate YAML key rejected
  with pytest.raises(ObservationError) as ei:
    load_yaml_strict(b"a: 1\na: 2\n")
  assert ei.value.code == "input_error"

  doc, _ = load_prereg(PREREG_PATH, verify_pin=True)
  assert doc["authority"]["perf_verdict"] == "facts_only"
  assert doc["authority"]["e3"] == "NOT_EVALUATED"

  # Inject forbidden threshold key -> input_error
  bad_thr = json.loads(json.dumps(doc))
  bad_thr["authority"]["minimum_throughput_gain"] = [1, 2]
  with pytest.raises(ObservationError) as ei2:
    validate_prereg_doc(bad_thr)
  assert ei2.value.code == "input_error"

  # Inject segregated scaling row into equal-work active_comparisons -> input_error
  bad_sc = json.loads(json.dumps(doc))
  bad_sc["measurements"]["active_comparisons"][0] = {
    "baseline": "dense_steady/N4_dual_interleaved",
    "candidate": "dense_steady/N4_dual_2x_scale",
    "axis": "illegal_scaling_compare",
  }
  with pytest.raises(ObservationError) as ei3:
    validate_prereg_doc(bad_sc)
  assert ei3.value.code == "input_error"

  # Wrong peak_q peer_gate for vme1 -> input_error
  bad_pg = json.loads(json.dumps(doc))
  for p in bad_pg["peak_diagnosis"]["pairs"]:
    if p["launch_policy"] == "peak_q" and p["instance"] == 1:
      p["peer_gate"] = "dual_chain_peer_input_released"
      break
  with pytest.raises(ObservationError) as ei4:
    validate_prereg_doc(bad_pg)
  assert ei4.value.code == "input_error"


def test_r1_external_0444_and_subject_recompute(tmp_path: Path) -> None:
  root = tmp_path / "attempt"
  root.mkdir()
  inside = root / "enrollment.json"
  inside.write_text("{}\n", encoding="utf-8")
  os.chmod(inside, 0o444)
  with pytest.raises(ProfileVerifyError) as ei:
    _check_external_0444(inside, root, {}, "enrollment")
  assert ei.value.code == "input_error"

  outside = tmp_path / "enrollment.json"
  outside.write_text("{}\n", encoding="utf-8")
  os.chmod(outside, 0o644)
  with pytest.raises(ProfileVerifyError) as ei2:
    _check_external_0444(outside, root, {}, "enrollment")
  assert ei2.value.code == "input_error"

  os.chmod(outside, 0o444)
  _check_external_0444(outside, root, {}, "enrollment")

  # Recomputing subject_sha256 changes when any build/package/prereg digest mutates (R1 C1/C2)
  s1 = compute_v4_profile_subject_sha256(
    prereg_sha256="a" * 64,
    observation_v2_sha256="b" * 64,
    work_tree_digest="c" * 64,
    builds={"v4_n4": {"library_sha256": "1" * 64}},
    packages={"cu_c2_n4/x": {"release.yaml": "2" * 64}},
    gates={"g1": "3" * 64},
  )
  s2 = compute_v4_profile_subject_sha256(
    prereg_sha256="a" * 64,
    observation_v2_sha256="b" * 64,
    work_tree_digest="c" * 64,
    builds={"v4_n4": {"library_sha256": "9" * 64}},
    packages={"cu_c2_n4/x": {"release.yaml": "2" * 64}},
    gates={"g1": "3" * 64},
  )
  assert s1 != s2
  os.chmod(inside, 0o644)
  os.chmod(outside, 0o644)


def _make_full_g1_report(
  *,
  scope: str | None,
  seal_detail: str | None = None,
  stage: str = "G1",
  exit_code: int = 0,
  failed_check: str | None = None,
  omit_check: str | None = None,
) -> dict[str, Any]:
  checks: list[dict[str, Any]] = []
  for name in ("gate.spec", *_REQUIRED_G1_CHECKS):
    if name == omit_check:
      continue
    checks.append({"check": name, "ok": name != failed_check, "detail": "ok"})
  if seal_detail is not None:
    checks.append({"check": "cu.seal", "ok": failed_check != "cu.seal", "detail": seal_detail})
  rep: dict[str, Any] = {
    "schema": "cn_gate/v1",
    "stage": stage,
    "exit_code": exit_code,
    "pass": True,
    "checks": checks,
  }
  if scope is not None:
    rep["scope"] = scope
  return rep


def test_r2_swapped_g1_and_v5_vs_v6_seal_rejected(tmp_path: Path) -> None:
  iso = _verify_contract_and_schema_isolation()
  assert iso["v1_no_threshold_checked"] is True
  assert iso["cu_gates_schema_isolated"] is True

  def _make_gates(
    base: Path,
    *,
    g1_report: dict[str, Any] | None = None,
    g1_cu_report: dict[str, Any] | None = None,
    g1_scope: str | None = None,
    g1_cu_scope: str = "cu",
    seal_detail: str = ACTIVE_V6_FREEZE_CANDIDATE_SHA256,
  ) -> None:
    (base / "gates/sources").mkdir(parents=True)
    (base / "gates/g1").mkdir(parents=True)
    (base / "gates/g1_cu").mkdir(parents=True)
    (base / "gates/sources/sources_report.json").write_text(
      json.dumps({"schema": "cn_sources_report/v1", "pass": True}), encoding="utf-8"
    )
    (base / "gates/g1/g1_gate_report.json").write_text(
      json.dumps(g1_report or _make_full_g1_report(scope=g1_scope)), encoding="utf-8"
    )
    (base / "gates/g1_cu/g1_gate_report.json").write_text(
      json.dumps(g1_cu_report or _make_full_g1_report(scope=g1_cu_scope, seal_detail=seal_detail)),
      encoding="utf-8",
    )

  # Good v6 seal passes
  good = tmp_path / "good"
  _make_gates(good, g1_scope=None, g1_cu_scope="cu", seal_detail=ACTIVE_V6_FREEZE_CANDIDATE_SHA256)
  info, _ = _verify_gates_r2(
    good, {}, v4_25_receipt_path=None, work_tree_digest="a" * 64, cu_source_sha256="b" * 64
  )
  assert info["cu_seal_v6_candidate_sha256"] == ACTIVE_V6_FREEZE_CANDIDATE_SHA256

  # Swapped G1 as G1_cu -> input_error
  swapped = tmp_path / "swapped"
  _make_gates(swapped, g1_scope="g1", g1_cu_scope="g1", seal_detail=ACTIVE_V6_FREEZE_CANDIDATE_SHA256)
  with pytest.raises(ProfileVerifyError) as ei:
    _verify_gates_r2(
      swapped, {}, v4_25_receipt_path=None, work_tree_digest="a" * 64, cu_source_sha256="b" * 64
    )
  assert ei.value.code == "input_error"

  # Bogus G1 scope -> input_error
  bogus = tmp_path / "bogus"
  _make_gates(bogus, g1_scope="bogus")
  with pytest.raises(ProfileVerifyError) as ei_bg:
    _verify_gates_r2(
      bogus, {}, v4_25_receipt_path=None, work_tree_digest="a" * 64, cu_source_sha256="b" * 64
    )
  assert ei_bg.value.code == "input_error"

  # Missing required check in G1 -> input_error (BLOCKER-2)
  missing_chk = tmp_path / "missing_chk"
  _make_gates(missing_chk, g1_report=_make_full_g1_report(scope=None, omit_check="seal.joint"))
  with pytest.raises(ProfileVerifyError) as ei_mc:
    _verify_gates_r2(
      missing_chk, {}, v4_25_receipt_path=None, work_tree_digest="a" * 64, cu_source_sha256="b" * 64
    )
  assert ei_mc.value.code == "input_error"

  # Failed sub-check with top-level pass=True -> FAIL (BLOCKER-2)
  sub_fail = tmp_path / "sub_fail"
  _make_gates(
    sub_fail,
    g1_cu_report=_make_full_g1_report(
      scope="cu", seal_detail=ACTIVE_V6_FREEZE_CANDIDATE_SHA256, failed_check="protocol.contracts"
    ),
  )
  with pytest.raises(ProfileVerifyError) as ei_sf:
    _verify_gates_r2(
      sub_fail, {}, v4_25_receipt_path=None, work_tree_digest="a" * 64, cu_source_sha256="b" * 64
    )
  assert ei_sf.value.code == "FAIL"

  # Wrong stage / non-zero exit_code -> input_error / FAIL (BLOCKER-2)
  bad_stage = tmp_path / "bad_stage"
  _make_gates(bad_stage, g1_report=_make_full_g1_report(scope=None, stage="G0"))
  with pytest.raises(ProfileVerifyError) as ei_st:
    _verify_gates_r2(
      bad_stage, {}, v4_25_receipt_path=None, work_tree_digest="a" * 64, cu_source_sha256="b" * 64
    )
  assert ei_st.value.code == "input_error"

  bad_ec = tmp_path / "bad_ec"
  _make_gates(bad_ec, g1_report=_make_full_g1_report(scope=None, exit_code=17))
  with pytest.raises(ProfileVerifyError) as ei_ec:
    _verify_gates_r2(
      bad_ec, {}, v4_25_receipt_path=None, work_tree_digest="a" * 64, cu_source_sha256="b" * 64
    )
  assert ei_ec.value.code == "FAIL"

  # Stale v5 seal instead of live v6 seal -> FAIL (CONCERN-3.2!)
  stale_v5 = tmp_path / "stale_v5"
  _make_gates(
    stale_v5,
    g1_scope="g1",
    g1_cu_scope="cu",
    seal_detail="502a378ec5c25cf7f88364df9740473ce950906d62ebb6f81cb63878ea133777",
  )
  with pytest.raises(ProfileVerifyError) as ei2:
    _verify_gates_r2(
      stale_v5, {}, v4_25_receipt_path=None, work_tree_digest="a" * 64, cu_source_sha256="b" * 64
    )
  assert ei2.value.code == "FAIL"


def test_r5_issue_after_e2_rejected() -> None:
  # Tag encoding: bit 0 = ctx, bits [16:1] = gen, bits [48:17] = op_seq (check cu_multi_check._tag_key)
  from hardware.coral_nexus.verification.checkers.cu_multi_check import _tag_key

  # NativeRobIdentity.pack: bit 0 = ctx, bits [44:13] = op_seq, bits [63:45] = ctx_gen
  tag = (1 << 45) | (7 << 13) | 0
  assert _tag_key(tag) == (0, 1, 7)
  key = (0, 1, 7)

  # Valid ordering: issue(10) <= e2(12) <= pe_launch(14) <= retire(20)
  traces = verify_parent_timings_v4(
    e2_macs={key: (12, 3, tag)},
    pe_launches={key: (14, 3)},
    uce_issues={(0, 1, 7): (10, 0x100)},
    uce_e2={(0, 1, 7): (12, 0x100, tag)},
    c041_issue={(0, 7): (10, 0x100)},
    retirements={key: (20, 0x100)},
  )
  assert len(traces) == 1 and traces[0].instance == 3

  # R5 counterexample 1: issue(15) > e2(12) -> FAIL!
  with pytest.raises(CaptureError) as ei:
    verify_parent_timings_v4(
      e2_macs={key: (12, 3, tag)},
      pe_launches={key: (14, 3)},
      uce_issues={(0, 1, 7): (15, 0x100)},
      uce_e2={(0, 1, 7): (12, 0x100, tag)},
      c041_issue={(0, 7): (15, 0x100)},
      retirements={key: (20, 0x100)},
    )
  assert ei.value.verdict == "FAIL"

  # R5 counterexample 2 (CONCERN-1): mutated ctx_generation on uce_issue stage=issue -> INCOMPLETE!
  with pytest.raises(CaptureError) as ei_gen:
    verify_parent_timings_v4(
      e2_macs={key: (12, 3, tag)},
      pe_launches={key: (14, 3)},
      uce_issues={(0, 2, 7): (10, 0x100)},
      uce_e2={(0, 1, 7): (12, 0x100, tag)},
      c041_issue={(0, 7): (10, 0x100)},
      retirements={key: (20, 0x100)},
    )
  assert ei_gen.value.verdict == "INCOMPLETE"


def test_r6_symlink_and_inode_alias_rejected(tmp_path: Path) -> None:
  real = tmp_path / "a.txt"
  real.write_text("hi\n", encoding="utf-8")
  sym = tmp_path / "sym.txt"
  sym.symlink_to(real)
  hard = tmp_path / "hard.txt"
  os.link(real, hard)

  seen: dict[tuple[int, int], Path] = {}
  _check_regular_no_alias(real, seen, "real")
  with pytest.raises(ProfileVerifyError) as ei:
    _check_regular_no_alias(sym, seen, "sym")
  assert ei.value.code == "input_error"
  with pytest.raises(ProfileVerifyError) as ei2:
    _check_regular_no_alias(hard, seen, "hard")
  assert ei2.value.code == "input_error"


def test_r7_prettierignore_pin(tmp_path: Path) -> None:
  verify_prettierignore_pin(REPO_ROOT)
  fake_repo = tmp_path / "fake_repo"
  fake_repo.mkdir()
  (fake_repo / ".prettierignore").write_text("/*.json\n", encoding="utf-8")
  with pytest.raises(ProfileVerifyError) as ei:
    verify_prettierignore_pin(fake_repo)
  assert ei.value.code == "FAIL"


def test_r9_enqueue_only_multiwave_queue_and_steady_regressions() -> None:
  ctrl = obs_v2.ComparisonRow("a" * 64, 1000)
  reg = "b" * 64
  batch = "c" * 32

  def _series(row: str, edges: int, enq: int, prefix: str) -> obs_v2.Series:
    return obs_v2.Series(
      tuple(
        obs_v2.Sample(
          batch=batch,
          registration_sha256=reg,
          row=row,
          temperature="warm",
          repetition=i,
          normal_run=f"{prefix}0{i}" + "1" * 28,
          passive_run=f"{prefix}1{i}" + "1" * 28,
          observed=ctrl,
          edges=edges,
          enqueue_through_ack=enq,
          functional="PASS",
        )
        for i in (1, 2, 3)
      )
    )

  # Counterexample 1: R9 main 100->99, enqueue 106->108 -> enqueue_only_regression!
  r1 = compute_r9_comparison(
    base_row="r_base",
    cand_row="r_cand",
    temperature="warm",
    axis="test",
    alias=None,
    base_series=_series("r_base", 100, 106, "aa"),
    cand_series=_series("r_cand", 99, 108, "bb"),
    base_reps=[{"measured_queue_edges": [6], "steady_edges": None}] * 3,
    cand_reps=[{"measured_queue_edges": [9], "steady_edges": None}] * 3,
  )
  assert r1["task_window_regression"] is False
  assert r1["enqueue_window_regression"] is True
  assert r1["enqueue_only_regression"] is True
  assert r1["queue_wait_regression"] is True
  assert r1["any_regression"] is True

  # Counterexample 2: Multi-wave wave-2 hidden queue regression (CONCERN-5 & 3.6!)
  r2 = compute_r9_comparison(
    base_row="r_base",
    cand_row="r_cand",
    temperature="warm",
    axis="test",
    alias=None,
    base_series=_series("r_base", 200, 200, "cc"),
    cand_series=_series("r_cand", 195, 195, "dd"),
    base_reps=[{"measured_queue_edges": [0, 0, 0, 0], "steady_edges": None}] * 3,
    cand_reps=[{"measured_queue_edges": [0, 25, 0, 0], "steady_edges": None}] * 3,
  )
  assert r2["task_window_regression"] is False
  assert r2["enqueue_window_regression"] is False
  assert r2["queue_deltas"]["batch_queue_delta_edges"] == 0
  assert r2["queue_deltas"]["max_task_queue_delta_edges"] == 25
  assert r2["queue_wait_regression"] is True
  assert r2["any_regression"] is True

  # Counterexample 3: Steady-only regression
  r3 = compute_r9_comparison(
    base_row="r_base",
    cand_row="r_cand",
    temperature="warm",
    axis="test",
    alias=None,
    base_series=_series("r_base", 100, 105, "ee"),
    cand_series=_series("r_cand", 99, 104, "ff"),
    base_reps=[{"measured_queue_edges": [5], "steady_edges": 50}] * 3,
    cand_reps=[{"measured_queue_edges": [5], "steady_edges": 52}] * 3,
  )
  assert r3["task_window_regression"] is False
  assert r3["steady_window_regression"] is True
  assert r3["steady_only_regression"] is True
  assert r3["any_regression"] is True


def test_stall_dedup_and_unknown_or_ambiguous_classifier() -> None:
  # Multi-event edge repeats stall bits on two rows -> deduplicated to 1 edge!
  rows = [
    {"edge": 10, "instance": 2, "stall_bits": ["no_parent", "mfe"]},
    {"edge": 10, "instance": 2, "stall_bits": ["no_parent", "mfe"]},
    {"edge": 11, "instance": 2, "stall_bits": ["no_parent"]},
  ]
  dd = deduplicate_stall_bits(rows, instance_filter=2)
  assert dd["stall_scope"] == "mapped_instance_edges"
  assert dd["per_bit_edge_counts"]["no_parent"] == 2
  assert dd["per_bit_edge_counts"]["mfe"] == 1
  assert dd["stall_union_edges"] == 2  # Never 2 + 1 = 3!

  # Coexisting concurrent stall bits on edge 10 -> unknown_or_ambiguous!
  gap = classify_peak_gap(dd, burst_range=(10, 11))
  assert gap["primary_cause"] == "unknown_or_ambiguous"
  assert gap["raw_stall_bits"] == ["mfe", "no_parent"]

  # Single unambiguous stall bit -> classified directly
  dd_single = deduplicate_stall_bits([{"edge": 11, "instance": 2, "stall_bits": ["issue"]}])
  assert classify_peak_gap(dd_single, burst_range=(10, 12))["primary_cause"] == "issue"


def _write_v4_stream(path: Path, schema: str, body: list[dict[str, Any]]) -> None:
  lines = [
    json.dumps({"schema": schema, "family": "cn_cu_v4_probe/v1"}),
    *(json.dumps(r) for r in body),
    json.dumps(
      {"complete": True, "records": len(body), "first_edge": 1, "last_edge": 100, "overflow": False}
    ),
  ]
  path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def test_row7_concern31_segment_join(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
  """CONCERN-3.1: w4_payload.req_id matches segment (257), NOT move_key (3)."""
  from hardware.coral_nexus.verification.checkers import cu_v4_profile_verifier as vmod

  pair = tmp_path / "pair"
  pdir = pair / "passive/probe"
  pdir.mkdir(parents=True)
  # move_key=3, segment=257 (0x101)
  owner = {
    "tile_id": 0,
    "ctx_slot": 0,
    "ctx_generation": "0x1",
    "task_key": {
      "launch_generation": "0x0",
      "root_launch_generation": "0x0",
      "dispatch_ordinal": "0x0",
      "task_id": "0x0",
      "context_handle": "0x0",
    },
  }
  _write_v4_stream(
    pdir / "w4_payload.jsonl",
    "cn_cu_v4_w4_payload/v1",
    [{"edge": 50, "path_kind": "bank_write", "req_id": "0x0000000000000101"}],
  )
  _write_v4_stream(
    pdir / "mfe_w6.jsonl",
    "cn_cu_v4_mfe_w6/v1",
    [
      {"edge": 48, "direction": "inbound", "txn_id": "0x3", "terminal_id": "0x101"},
      {"edge": 52, "direction": "inbound", "txn_id": "0x3", "terminal_id": "0x101"},
    ],
  )
  _write_v4_stream(
    pdir / "stall_and_am.jsonl",
    "cn_cu_v4_stall_and_am/v1",
    [{"edge": 50, "instance": 0, "owner": owner, "source_delivery_kind": "vrf_mac", "effective_work": 64}],
  )

  def _fake_rpw(_n: Path, _p: Path) -> dict[str, Any]:
    return {}

  def _fake_iter(_p: Path, _w: Any, *, instances: int = 1) -> Any:
    del _p, _w, instances
    return iter(
      [
        {
          "edge": 50,
          "transport": [
            {"stage": "frame_write", "move_key": 3, "segment": 257, "ctx_slot": 0, "ctx_generation": 1}
          ],
        }
      ]
    )

  monkeypatch.setattr(vmod, "read_pair_window", _fake_rpw)
  monkeypatch.setattr(vmod, "iter_pair_rows", _fake_iter)
  res = check_row7_mfe_overlap(pair, n=1, prefetched=True)
  assert res["verified_frame_write_edges"] == 1
  assert res["mfe_mac_overlap_edges"] == 1

  # Now replace req_id with move_key (0x3) instead of segment (0x101) -> MUST FAIL!
  _write_v4_stream(
    pdir / "w4_payload.jsonl",
    "cn_cu_v4_w4_payload/v1",
    [{"edge": 50, "path_kind": "bank_write", "req_id": "0x0000000000000003"}],
  )
  with pytest.raises(ProfileVerifyError) as ei:
    check_row7_mfe_overlap(pair, n=1, prefetched=True)
  assert ei.value.code == "FAIL"


def test_gzip_lossless_stream_view_cap_and_dual_ambiguity(tmp_path: Path) -> None:
  pair = tmp_path / "pair_gz"
  (pair / "normal").mkdir(parents=True)
  (pair / "passive/probe").mkdir(parents=True)
  (pair / "normal/manifest.json").write_text("{}\n", encoding="utf-8")
  (pair / "passive/manifest.json").write_text("{}\n", encoding="utf-8")
  (pair / "passive/request.json").write_text("{}\n", encoding="utf-8")
  (pair / "passive/probe/request.json").write_text("{}\n", encoding="utf-8")
  payload = b'{"schema":"cn_cu_edges/v1"}\n' + (b'{"edge":1}\n' * 100) + b'{"complete":true}\n'
  with gzip.GzipFile(
    filename="", mode="wb", compresslevel=1, fileobj=(pair / "passive/edges.jsonl.gz").open("wb"), mtime=0
  ) as gz:
    gz.write(payload)

  # 1. Valid bounded decompression preserves exact bytes, zero symlinks, and works on read-only pair_dir
  ro_paths: list[Path] = [pair, *pair.rglob("*")]
  try:
    for p in sorted(ro_paths, key=lambda x: len(x.parts), reverse=True):
      os.chmod(p, 0o555 if p.is_dir() else 0o444)
    seen: dict[tuple[int, int], Path] = {}
    with _passive_stream_view(
      pair, seen, label="test_gz", required_passive_streams=[("edges.jsonl", len(payload) + 16)]
    ) as view_dir:
      assert (view_dir / "passive/edges.jsonl").read_bytes() == payload
      for rel in (
        "normal/manifest.json",
        "passive/manifest.json",
        "passive/request.json",
        "passive/probe/request.json",
        "passive/edges.jsonl",
      ):
        vp = view_dir / rel
        assert vp.is_file() and not vp.is_symlink(), f"expected non-symlink regular file: {rel}"
  finally:
    for p in sorted(ro_paths, key=lambda x: len(x.parts)):
      os.chmod(p, 0o755 if p.is_dir() else 0o644)

  # 2. Decompressed byte-cap overflow -> CaptureError("INCOMPLETE") (blocks gzip bombs)
  with pytest.raises(CaptureError) as ei:
    with _passive_stream_view(pair, {}, label="test_bomb", required_passive_streams=[("edges.jsonl", 64)]):
      pass
  assert ei.value.verdict == "INCOMPLETE"

  # 3. Ambiguous dual raw + gz files -> ProfileVerifyError("input_error")
  (pair / "passive/edges.jsonl").write_bytes(payload)
  with pytest.raises(ProfileVerifyError) as ei2:
    with _passive_stream_view(
      pair, {}, label="test_dual", required_passive_streams=[("edges.jsonl", len(payload) + 16)]
    ):
      pass
  assert ei2.value.code == "input_error"


def test_row8_spurious_pre_phase_last_use_rejected() -> None:
  own = {"tile_id": 0, "ctx_slot": 0, "ctx_generation": "0x1"}
  # Valid ordering: phase_open(11651) -> phase_release(16294) -> last_use_commit(16297)
  res = check_row8_last_use_phase_causality(
    [
      {"event_kind": "tile_phase_open", "edge": 11651, "owner": own},
      {"event_kind": "tile_phase_release", "edge": 16294, "owner": own},
      {"event_kind": "tile_matrix_last_use_commit", "edge": 16297, "owner": own},
    ]
  )
  assert res["checked_owners"] == 1

  # Exact warm-reuse bug signature: last_use_commit(10713) before phase_open(11651) -> FAIL!
  with pytest.raises(ProfileVerifyError) as ei:
    check_row8_last_use_phase_causality(
      [
        {"event_kind": "tile_matrix_last_use_commit", "edge": 10713, "owner": own},
        {"event_kind": "tile_phase_open", "edge": 11651, "owner": own},
        {"event_kind": "tile_phase_release", "edge": 16294, "owner": own},
      ]
    )
  assert ei.value.code == "FAIL"


def test_v4_25_linkage_fail_closed(tmp_path: Path) -> None:
  root = tmp_path / "r2_link"
  for sub in ("gates/sources", "gates/g1", "gates/g1_cu"):
    (root / sub).mkdir(parents=True)
  (root / "gates/sources/sources_report.json").write_text(
    json.dumps({"schema": "cn_sources_report/v1", "pass": True}), encoding="utf-8"
  )
  (root / "gates/g1/g1_gate_report.json").write_text(
    json.dumps(_make_full_g1_report(scope="g1")), encoding="utf-8"
  )
  (root / "gates/g1_cu/g1_gate_report.json").write_text(
    json.dumps(_make_full_g1_report(scope="cu", seal_detail=ACTIVE_V6_FREEZE_CANDIDATE_SHA256)),
    encoding="utf-8",
  )

  mat_sha = "1" * 64
  cu_src = "2" * 64
  builds_info = {
    bkey: {
      "library_sha256": f"{idx}" * 64,
      "materialize_manifest_sha256": mat_sha,
      "cu_source_sha256": None if bkey == "cs1_c2_vme" else cu_src,
    }
    for idx, bkey in enumerate(("cs1_c2_vme", "v4_n1", "v4_n2", "v4_n3", "v4_n4"), start=3)
  }

  def _write_r25(name: str, obj: dict[str, Any]) -> Path:
    p = tmp_path / name
    p.write_text(json.dumps(obj), encoding="utf-8")
    return p

  good_doc: dict[str, Any] = {
    "verdict": "PASS",
    "sources_and_builds": {
      "materialize_manifest_sha256": mat_sha,
      "builds_sync": {k: dict(v) for k, v in builds_info.items()},
    },
  }
  r2_good, _ = _verify_gates_r2(
    root,
    {},
    v4_25_receipt_path=_write_r25("good.json", good_doc),
    work_tree_digest="a" * 64,
    cu_source_sha256=cu_src,
    builds_info=builds_info,
  )
  assert r2_good["v4_25_linkage"]["materialize_manifest_sha256"] == mat_sha

  # Missing sources_and_builds -> input_error (never vacuous PASS)
  with pytest.raises(ProfileVerifyError) as ei_miss:
    _verify_gates_r2(
      root,
      {},
      v4_25_receipt_path=_write_r25("missing_sb.json", {"verdict": "PASS"}),
      work_tree_digest="a" * 64,
      cu_source_sha256=cu_src,
      builds_info=builds_info,
    )
  assert ei_miss.value.code == "input_error"

  # Stale cu_source_sha256 -> input_error
  stale_cu = json.loads(json.dumps(good_doc))
  stale_cu["sources_and_builds"]["builds_sync"]["v4_n4"]["cu_source_sha256"] = "9" * 64
  with pytest.raises(ProfileVerifyError) as ei_cu:
    _verify_gates_r2(
      root,
      {},
      v4_25_receipt_path=_write_r25("stale_cu.json", stale_cu),
      work_tree_digest="a" * 64,
      cu_source_sha256=cu_src,
      builds_info=builds_info,
    )
  assert ei_cu.value.code == "input_error"

  # Stale library_sha256 -> input_error
  stale_lib = json.loads(json.dumps(good_doc))
  stale_lib["sources_and_builds"]["builds_sync"]["v4_n1"]["library_sha256"] = "8" * 64
  with pytest.raises(ProfileVerifyError) as ei_lib:
    _verify_gates_r2(
      root,
      {},
      v4_25_receipt_path=_write_r25("stale_lib.json", stale_lib),
      work_tree_digest="a" * 64,
      cu_source_sha256=cu_src,
      builds_info=builds_info,
    )
  assert ei_lib.value.code == "input_error"

  # Non-PASS V4-25 receipt -> FAIL
  bad_verdict = json.loads(json.dumps(good_doc))
  bad_verdict["verdict"] = "FAIL"
  with pytest.raises(ProfileVerifyError) as ei_v:
    _verify_gates_r2(
      root,
      {},
      v4_25_receipt_path=_write_r25("bad_verdict.json", bad_verdict),
      work_tree_digest="a" * 64,
      cu_source_sha256=cu_src,
      builds_info=builds_info,
    )
  assert ei_v.value.code == "FAIL"


def test_blocker1_session_manifest_cross_version_stitching_rejected() -> None:
  builds_info = {
    "v4_n4": {
      "library_sha256": "a" * 64,
      "receipt_sha256": "b" * 64,
      "materialize_manifest_sha256": "c" * 64,
      "cu_source_sha256": "d" * 64,
    }
  }
  base_m: dict[str, Any] = {
    "library_sha256": "a" * 64,
    "build_sha256": "b" * 64,
    "work_tree_digest": "e" * 64,
    "residency": "cold",
    "program_epoch": 0,
    "scenario": {
      "schema": "cn_cu_v4_profile_run/v1",
      "batch": "1" * 32,
      "launch_nonce": "2" * 32,
      "registration_sha256": "f" * 64,
      "observation_v2_sha256": obs_v2.CONTRACT_SHA256,
      "provider": "v4_n4",
      "provider_kind": "cu_v4_n4",
      "target": "cu_c2_n4",
      "row_key": "dense_steady/N4_dual_interleaved",
      "temperature": "cold",
      "peak_peer_gate": None,
    },
  }
  kwargs: dict[str, Any] = {
    "label": "test/normal",
    "builds_info": builds_info,
    "work_tree_digest": "e" * 64,
    "expected_provider": "v4_n4",
    "expected_provider_kind": "cu_v4_n4",
    "expected_target": "cu_c2_n4",
    "expected_row_key": "dense_steady/N4_dual_interleaved",
    "expected_temp": "cold",
    "expected_program_epoch": 0,
    "expected_batch": "1" * 32,
    "expected_launch_nonce": "2" * 32,
    "expected_registration_sha": "f" * 64,
    "expected_peer_gate": None,
  }
  _verify_session_manifest(base_m, **kwargs)
  for mut_desc, mutator in (
    ("stale_library", lambda d: d.__setitem__("library_sha256", "9" * 64)),
    ("stale_build", lambda d: d.__setitem__("build_sha256", "9" * 64)),
    ("stale_tree", lambda d: d.__setitem__("work_tree_digest", "9" * 64)),
    ("wrong_residency", lambda d: d.__setitem__("residency", "warm")),
    ("wrong_temperature", lambda d: d["scenario"].__setitem__("temperature", "warm")),
    ("wrong_provider", lambda d: d["scenario"].__setitem__("provider", "v4_n3")),
    ("wrong_row_key", lambda d: d["scenario"].__setitem__("row_key", "dense_steady/B_serial")),
  ):
    bad = json.loads(json.dumps(base_m))
    mutator(bad)
    with pytest.raises(ProfileVerifyError) as ei:
      _verify_session_manifest(bad, **kwargs)
    assert ei.value.code == "input_error", mut_desc


def test_blocker3_prereg_semantic_mutations_rejected() -> None:
  good_doc, _ = load_prereg(PREREG_PATH, verify_pin=True)

  def _clone() -> dict[str, Any]:
    return json.loads(json.dumps(good_doc))

  # 1. Boolean repetition ID [True, 2, 3] (Python True == 1 trap)
  d_bool = _clone()
  d_bool["sampling"]["repetition_ids"] = [True, 2, 3]
  with pytest.raises(ObservationError) as ei1:
    validate_prereg_doc(d_bool)
  assert ei1.value.code == "input_error"

  # 2. Mutated aggregation to fastest_of_3
  d_fast = _clone()
  d_fast["sampling"]["queue_wait_reduction"]["stage2_across_repetitions"] = "fastest_of_3"
  with pytest.raises(ObservationError) as ei2:
    validate_prereg_doc(d_fast)
  assert ei2.value.code == "input_error"

  # 3. Target <-> provider_kind mismatch on measurement row
  d_pk = _clone()
  d_pk["measurements"]["active_rows"][0]["target"] = "cu_c2_n3"
  with pytest.raises(ObservationError) as ei3:
    validate_prereg_doc(d_pk)
  assert ei3.value.code == "input_error"

  # 4. Wrong peak_p peer_gate
  d_pg = _clone()
  p1 = next(
    p for p in d_pg["peak_diagnosis"]["pairs"] if p["launch_policy"] == "peak_p" and p["instance"] > 0
  )
  p1["peer_gate"] = "not_applicable_instance_0"
  with pytest.raises(ObservationError) as ei4:
    validate_prereg_doc(d_pg)
  assert ei4.value.code == "input_error"

  # 5. Missing limits section
  d_lim = _clone()
  del d_lim["limits"]
  with pytest.raises(ObservationError) as ei5:
    validate_prereg_doc(d_lim)
  assert ei5.value.code == "input_error"


def test_blocker4_witness_mandatory_file_digests_and_schema(tmp_path: Path) -> None:
  root = tmp_path / "bundle"
  root.mkdir()
  enr_p = tmp_path / "enr.json"
  wit_p = tmp_path / "wit.json"
  _, prereg_sha = load_prereg(PREREG_PATH, verify_pin=True)
  enr_doc: dict[str, Any] = {
    "schema": "cn_cu_v4_profile_enrollment/v1",
    "enrolled_at": 1700000000,
    "prereg_sha256": prereg_sha,
    "subject_sha256": "a" * 64,
    "batch": "1" * 32,
    "launch_nonce": "2" * 32,
    "peak_p_batch": "3" * 32,
    "peak_q_batch": "4" * 32,
    "expected_measurement_pairs": 330,
    "expected_peak_pairs": 60,
  }
  enr_p.write_text(json.dumps(enr_doc), encoding="utf-8")
  os.chmod(enr_p, 0o444)
  enr_sha = hashlib.sha256(enr_p.read_bytes()).hexdigest()

  try:
    # Omitted file_digests -> MUST reject as input_error (not skip!)
    wit_no_fd = {
      "schema": "cn_cu_v4_profile_witness/v1",
      "enrollment_sha256": enr_sha,
      "subject_sha256": "a" * 64,
      "closed_at": 1700000010,
      "observed_measurement_pairs": 330,
      "observed_peak_pairs": 60,
    }
    wit_p.write_text(json.dumps(wit_no_fd), encoding="utf-8")
    os.chmod(wit_p, 0o444)
    rec, rc = verify_profile_bundle(root=root, enrollment_path=enr_p, witness_path=wit_p)
    assert rc == 3 and rec["verdict"] == "input_error"

    # Bad witness schema -> input_error
    os.chmod(wit_p, 0o644)
    wit_bad_schema = {
      **wit_no_fd,
      "schema": "bogus/v1",
      "file_digests": {"a": "b"},
      "file_digests_count": 1,
    }
    wit_p.write_text(json.dumps(wit_bad_schema), encoding="utf-8")
    os.chmod(wit_p, 0o444)
    rec2, rc2 = verify_profile_bundle(root=root, enrollment_path=enr_p, witness_path=wit_p)
    assert rc2 == 3 and rec2["verdict"] == "input_error"
  finally:
    for p in (enr_p, wit_p):
      if p.exists():
        os.chmod(p, 0o644)


def test_runner_ast_contains_zero_oracle_or_verdict_math() -> None:
  runner_path = REPO_ROOT / "hardware/coral_nexus/verification/unit/cu/run_v4_profile.py"
  tree = ast.parse(runner_path.read_text(encoding="utf-8"))
  forbidden = {
    "bitwise_vme_matmul",
    "bitwise_rvv_fp32",
    "cu_v4_peak_diag",
    "grade_v4_boundary",
    "cu_perf_work_v2",
    "check_row6_ablation_overlaps",
    "check_row7_mfe_overlap",
    "check_v4_last_use_quota",
  }
  for node in ast.walk(tree):
    if isinstance(node, ast.Import):
      for alias in node.names:
        assert not any(f in alias.name for f in forbidden), f"runner imports forbidden module {alias.name}"
    elif isinstance(node, ast.ImportFrom):
      mod = node.module or ""
      assert not any(f in mod for f in forbidden), f"runner imports forbidden module {mod}"
      for alias in node.names:
        assert alias.name not in forbidden, f"runner imports forbidden symbol {alias.name}"


def test_wave1_r25_warm_prime_only_lmd_fails_closed(tmp_path: Path) -> None:
  """R25 regression: warm-run Row 6 MUST NOT pass on prime-only L∩M∩D when measured window has 0."""
  from hardware.coral_nexus.verification.checkers.cu_v4_profile_verifier import check_row6_ablation_overlaps
  from hardware.coral_nexus.verification.contracts import cu_perf_observation_v1 as obs_c

  pair = tmp_path / "warm_prime_only"
  norm = pair / "normal"
  passive = pair / "passive"
  probe = passive / "probe"
  norm.mkdir(parents=True)
  probe.mkdir(parents=True)

  def _mk_ow(gen_i: int) -> dict[str, Any]:
    return {
      "tile_id": 0,
      "ctx_slot": 0,
      "ctx_generation": gen_i,
      "task_key": {
        "launch_generation": 0,
        "root_launch_generation": 0,
        "dispatch_ordinal": gen_i,
        "task_id": 0,
        "context_handle": 0,
      },
    }

  adms = [{"owner": _mk_ow(0)}, {"owner": _mk_ow(1)}]
  last_edge = 20
  win = {
    "closed": True,
    "incomplete": None,
    "admissions": adms,
    "outputs": {},
    "first_edge": 1,
    "status": {"0": {"posedge_count": last_edge}},
  }
  for d, mode, nonce in ((norm, "normal", "n1"), (passive, "passive", "n2")):
    (d / "manifest.json").write_text(
      json.dumps({"schema": "cn_cu_run_identity/v1", "mode": mode, "nonce": nonce, "admissions": adms}),
      encoding="utf-8",
    )
    (d / "window.json").write_text(json.dumps(win), encoding="utf-8")
    (d / "retirements.jsonl").write_text("", encoding="utf-8")

  run_sha = hashlib.sha256((passive / "manifest.json").read_bytes()).hexdigest()
  req = {
    "schema": "cn_cu_capture_request/v1",
    "run": run_sha,
    "max_edges": 1000,
    "max_edge_records": 1000,
    "max_row_bytes": 65536,
    "max_total_bytes": 10_000_000,
  }
  (passive / "request.json").write_text(json.dumps(req), encoding="utf-8")
  bounds = obs_c.CaptureSession(run_sha).negotiate(req)

  # Prime owner ctx0_gen0 at edge 5 has full L∩M∩D; measured owner ctx0_gen1 at edge 15 has ZERO L∩M∩D!
  edges_rows: list[dict[str, Any]] = [
    {
      "schema": "cn_cu_edges/v1",
      "run_identity_digest": run_sha,
      "capture_request_digest": bounds["request_sha256"],
    }
  ]
  for e in range(1, last_edge + 1):
    gen = 0 if e < 10 else 1
    row: dict[str, Any] = {
      "edge": e,
      "run": run_sha,
      "tile": 0,
      "instance": 0,
      "owner": _mk_ow(gen),
      "phase_generation": gen + 1,
      "L": [],
      "compute": [],
      "D": [],
    }
    if e == 5:
      row["L"] = [{"block": 2, "valid_bytes": 4}]
      row["compute"] = [{"valid_lanes": 32, "logical_chain": 1}]
      row["D"] = [{"logical_chain": 0}]
    elif e == 15:
      row["L"] = [{"block": 2, "valid_bytes": 4}]
      row["D"] = [{"logical_chain": 0}]
    edges_rows.append(row)
  edges_rows.append({"complete": True, "records": last_edge})
  (passive / "edges.jsonl").write_text(
    "\n".join(json.dumps(r) for r in edges_rows) + "\n", encoding="utf-8"
  )
  (probe / "stall_and_am.jsonl").write_text(
    json.dumps({"schema": "cn_cu_v4_stall_and_am/v1"})
    + "\n"
    + json.dumps({"complete": True, "overflow": False, "records": 0})
    + "\n",
    encoding="utf-8",
  )

  with pytest.raises(ProfileVerifyError, match=r"missing required measured L∩M∩D.*prime LMD=1"):
    check_row6_ablation_overlaps(
      pair, cell="both_double", n=1, measured_window=(10, 20), measured_owners={(0, 1)}
    )


def test_r05_profile_return_inputs_multigen_and_legacy_segregation(tmp_path: Path) -> None:
  """R05 profile helpers: bind multi-gen A/B waves to verified ELFs & forbid legacy_A UCE streams."""
  case = WorkloadCase(
    name="r05_return_input", inputs={}, outputs={}, vme_flags=0, rvv_flags=0, useful_macs=0, blocks=0
  )
  empty_policy = VmePolicyPayload(
    is_vme=False,
    mode_table_name="none",
    allow_interblock_vset=False,
    modes=(),
    transitions=(),
    chains=(),
    drain_whitelist_mask=0,
    wait_event_mask=0,
    seed_method_mask=0,
  )

  def _make_pkg(*, package_hash: str, text: bytes, elf_sha256: str, text_base: int) -> LoadedPackage:
    raw: dict[str, Any] = {"image": {"bytes_sha256": elf_sha256, "link_layout": {"text_base": text_base}}}
    view = MappingProxyType(
      {
        "image": MappingProxyType(
          {"bytes_sha256": elf_sha256, "link_layout": MappingProxyType({"text_base": text_base})}
        )
      }
    )
    return LoadedPackage(view=view, package_hash=package_hash, text=text, _raw=raw, vme_policy=empty_policy)

  # 1. Multi-gen dual-slot waves with numeric slot_address (0 / 4096) in wave_windows
  waves = (
    WaveSpec(wave_id="prime_ctx0", ctx=0, slot="A", case=case),
    WaveSpec(wave_id="meas_ctx0", ctx=0, slot="A", case=case),
    WaveSpec(wave_id="meas_ctx1", ctx=1, slot="B", case=case),
  )
  pkg_a = _make_pkg(package_hash="aa" * 32, text=b"\x13\x00\x00\x00", elf_sha256="11" * 32, text_base=0x0)
  pkg_b = _make_pkg(
    package_hash="bb" * 32, text=b"\x67\x80\x00\x00", elf_sha256="22" * 32, text_base=0x1000
  )
  slot_pkgs: dict[str, LoadedPackage] = {"A": pkg_a, "B": pkg_b}
  pass_m = {"elf_sha256": {"A": "11" * 32, "B": "22" * 32}}
  wave_windows = [
    {
      "wave_id": "prime_ctx0",
      "ctx_slot": 0,
      "ctx_generation": 0,
      "program": {"slot": 0, "package_hash": "aa" * 32},
    },
    {
      "wave_id": "meas_ctx0",
      "ctx_slot": 0,
      "ctx_generation": 3,
      "program": {"slot": 0, "package_hash": "aa" * 32},
    },
    {
      "wave_id": "meas_ctx1",
      "ctx_slot": 1,
      "ctx_generation": 2,
      "program": {"slot": 4096, "package_hash": "bb" * 32},
    },
  ]
  sbo, self_map = _build_profile_return_inputs(
    waves=waves,
    wave_windows=wave_windows,
    slot_pkgs=slot_pkgs,
    pass_manifest=pass_m,
    label="dual_contention/N4_dual/warm/rep1",
  )
  assert sbo == {(0, 0): "A", (0, 3): "A", (1, 2): "B"}
  assert self_map == {"A": (b"\x13\x00\x00\x00", 0x0), "B": (b"\x67\x80\x00\x00", 0x1000)}

  # Tampered manifest elf_sha256 MUST fail closed
  with pytest.raises(ProfileVerifyError, match=r"elf_sha256\['B'\]") as e_elf:
    _build_profile_return_inputs(
      waves=waves,
      wave_windows=wave_windows,
      slot_pkgs=slot_pkgs,
      pass_manifest={"elf_sha256": {"A": "11" * 32, "B": "99" * 32}},
      label="dual_contention/N4_dual/warm/rep1",
    )
  assert e_elf.value.code == "input_error"

  # Tampered wave package_hash MUST fail closed
  bad_ww = [
    dict(wave_windows[0]),
    dict(wave_windows[1]),
    {**wave_windows[2], "program": {"slot": 4096, "package_hash": "ff" * 32}},
  ]
  with pytest.raises(ProfileVerifyError, match=r"package_hash") as e_pkg:
    _build_profile_return_inputs(
      waves=waves,
      wave_windows=bad_ww,
      slot_pkgs=slot_pkgs,
      pass_manifest=pass_m,
      label="dual_contention/N4_dual/warm/rep1",
    )
  assert e_pkg.value.code == "FAIL"

  # 2. Legacy A segregation: absent UCE stream passes; present .jsonl or .jsonl.gz fails
  leg = tmp_path / "legacy_pair"
  (leg / "passive/probe").mkdir(parents=True)
  _assert_legacy_has_no_uce_stream(leg, "dual_contention/A_dual/cold/rep1")
  for fname in ("uce_issue.jsonl", "uce_issue.jsonl.gz"):
    p = leg / "passive/probe" / fname
    p.write_bytes(b"fake")
    with pytest.raises(
      ProfileVerifyError, match=r"legacy_vme capture unexpectedly carries uce_issue"
    ) as e_leg:
      _assert_legacy_has_no_uce_stream(leg, "dual_contention/A_dual/cold/rep1")
    assert e_leg.value.code == "FAIL"
    p.unlink()
