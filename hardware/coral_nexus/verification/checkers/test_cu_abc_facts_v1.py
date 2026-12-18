"""Unit tests for Route A (A/B/C without D, facts_only) preregistration, witness, and regrader."""

from __future__ import annotations

import copy
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

from hardware.coral_nexus.protocol import cu_freeze
from hardware.coral_nexus.verification import cu_gates
from hardware.coral_nexus.verification.checkers import (
  cu_abc_facts_grade as grade,
  cu_abc_facts_plan as plan,
  cu_gate_functional_v2 as functional,
  cu_gate_metrics_v2 as metrics,
  cu_gate_peak_v2 as peaks,
  cu_n1_pe_check as n1_pe_check,
  cu_peak_plan as peak_plan,
  cu_peak_run as peak_run,
)
from hardware.coral_nexus.verification.checkers.cu_edges_check import CaptureError
from hardware.coral_nexus.verification.checkers.cu_n1_pe_stream import N1_PE_SCHEMA, n1_pe_bound
from hardware.coral_nexus.verification.checkers.cu_workload_plan import WorkloadRow
from hardware.coral_nexus.verification.checkers.cu_workload_run import PreparedRow, capture_pair
from hardware.coral_nexus.verification.contracts import (
  cu_perf_observation_v2 as obs,
  cu_perf_work_v2 as work,
)
from hardware.coral_nexus.verification.gates import (  # type: ignore[attr-defined]
  G1_STAGE,
  GATE_SCHEMA,
  REQUIRED_G1_CHECKS,
)
from pipeline_validator.cosim import cu_capture


def _write_json(path: Path, doc: Any) -> str:
  path.parent.mkdir(parents=True, exist_ok=True)
  raw = (json.dumps(doc, sort_keys=True, indent=2) + "\n").encode("utf-8")
  path.write_bytes(raw)
  return hashlib.sha256(raw).hexdigest()


def _base_services() -> dict[str, Any]:
  return {
    "arch_retire_rvv_flags": [],
    "cycles": 1000,
    "faults": [],
    "group_dma": [],
    "reservations": [],
    "residual_pending": [],
    "retirements": 10,
    "task_events": [],
    "unclosed": [],
  }


def _make_prepared_row(
  *,
  workload: str,
  name: str,
  variant: str,
  target_name: str,
  instances: int,
  with_n1: bool = False,
  provider: str | None = None,
) -> PreparedRow:
  row = WorkloadRow(workload, name, variant, "cold", ("dummy",), ())
  eff_provider = provider if provider is not None else row.provider
  scenario: dict[str, Any] = {
    "schema": "cn_cu_workload_run/v2",
    "workload": workload,
    "row": name,
    "variant": variant,
    "target": target_name,
    "provider": eff_provider,
    "temperature": "cold",
    "batch": "1" * 32,
  }
  if with_n1:
    scenario["n1_pe_schema"] = N1_PE_SCHEMA
  target = {
    "name": target_name,
    "capabilities": {"physical_instance_count": instances, "rvv_service_variant": "original"},
  }
  identity: dict[str, Any] = {"threshold_registration_sha256": None, "scenario": scenario}
  placeholder: Any = SimpleNamespace()
  return PreparedRow(
    row=row,
    library=Path("/nonexistent/libcn_cosim.so"),
    target=target,
    provider_args={},
    release=placeholder,
    images={},
    progress={},
    hw=placeholder,
    program=placeholder,
    entry=placeholder,
    bindings={},
    seeds={},
    outputs={},
    identity=identity,
    budget=300_000,
  )


def _dummy_b_item(*, with_n1: bool = True, provider: str = "cu_c2_n1") -> PreparedRow:
  return _make_prepared_row(
    workload="dense_steady",
    name="B_serial",
    variant="B",
    target_name="cu_c2_n1",
    instances=1,
    with_n1=with_n1,
    provider=provider,
  )


def _dummy_builds_meta(tree: str = "a" * 64) -> dict[str, dict[str, Any]]:
  return {
    prov: {
      "build_sha256": hashlib.sha256(f"build:{prov}".encode()).hexdigest(),
      "library_sha256": hashlib.sha256(f"lib:{prov}".encode()).hexdigest(),
      "materialize_manifest_sha256": hashlib.sha256(b"mat").hexdigest(),
      "work_tree_digest": tree,
      "target": plan.EXPECTED_BUILD_SPECS[prov]["target"],
    }
    for prov in plan.EXECUTION_PROVIDERS
  }


def _make_g1_report(cu: bool, seal_sha: str, *, failed_check: str | None = None) -> dict[str, Any]:
  names = ["gate.spec", *REQUIRED_G1_CHECKS.keys()]
  if cu:
    names.append("cu.seal")
  checks = [
    {"check": name, "ok": name != failed_check, "detail": seal_sha if name == "cu.seal" else "ok"}
    for name in names
  ]
  doc: dict[str, Any] = {
    "schema": GATE_SCHEMA,
    "stage": G1_STAGE,
    "evaluated_at": "2026-12-18T00:00:00+00:00",
    "pass": failed_check is None,
    "exit_code": 0 if failed_check is None else 17,
    "checks": checks,
  }
  if cu:
    doc["scope"] = "cu"
  return doc


def test_prereg_loads_and_matches_authoritative_v2_partition() -> None:
  doc, digest_hex = plan.load_prereg()
  assert digest_hex == plan.PREREG_SHA256
  assert doc["schema"] == plan.PREREG_SCHEMA
  assert doc["authority"]["perf_verdict"] == "facts_only"
  assert doc["authority"]["threshold_evaluated"] is False
  assert doc["authority"]["e3"] == "NOT_EVALUATED"
  assert doc["authority"]["thresholds"] is None
  assert doc["authority"]["d_variant"] == "suspended"
  assert doc["authority"]["route_b_enabled"] is False

  active = doc["measurements"]["active_rows"]
  suspended = doc["measurements"]["suspended_d_rows"]
  assert len(active) == 37
  assert len(suspended) == 6
  assert set(active) | set(suspended) == set(metrics.ROW_IDS)
  assert not (set(active) & set(suspended))
  assert len(doc["measurements"]["n1_pe_rows"]) == 11
  assert doc["measurements"]["active_comparisons_count"] == 41
  assert doc["measurements"]["suspended_d_comparisons_count"] == 17
  assert len(doc["functional_matrix"]["rows"]) == 24
  assert len(doc["functional_matrix"]["ats"]) == 11
  assert doc["peak_calibration"]["programs_count"] == 16
  assert set(doc["providers"]["execution"]) == set(plan.EXECUTION_PROVIDERS)
  assert len(plan.active_row_specs("cold")) == 37
  assert len(plan.active_row_specs("warm")) == 37


@pytest.mark.parametrize(
  "mutator",
  [
    lambda d: d["authority"].update({"minimum_throughput_gain": [11, 10]}),
    lambda d: d["authority"].update({"thresholds": {"x": 1}}),
    lambda d: d["authority"].update({"e3": "PASS"}),
    lambda d: d["authority"].update({"perf_verdict": "approved"}),
    lambda d: d["authority"].update({"threshold_evaluated": True}),
    lambda d: d["authority"].update({"d_variant": "active"}),
    lambda d: d["authority"].update({"route_b_enabled": True}),
    lambda d: d["authority"]["rvv_archive"].update({"branch": "   "}),
    lambda d: d["measurements"]["active_rows"].append(d["measurements"]["suspended_d_rows"].pop(0)),
    lambda d: d["measurements"]["active_rows"].pop(),
    lambda d: d["measurements"].update({"active_comparisons_count": 40}),
    lambda d: d["pins"]["observation_v2"].update({"sha256": "0" * 64}),
    # R3: five reviewer counterexamples + pin path substitution + duplicate steady_rows
    lambda d: d["measurements"]["sampling"].update({"aggregation": "fastest_of_three"}),
    lambda d: d["measurements"]["sampling"].update({"repetition_ids": [True, 2, 3]}),
    lambda d: d["providers"]["execution"]["cu_c2_n3"].update({"config": "cs1_c2"}),
    lambda d: d["functional_matrix"].update({"w6_release_pins": {}}),
    lambda d: d.update({"observability_matrix": {}}),
    lambda d: d["pins"]["configs"]["cu_c2_n3"].update(d["pins"]["configs"]["cs1_c2"]),
    lambda d: d["measurements"]["sampling"]["steady_rows"].append("dense_steady/B_serial"),
    lambda d: d["peak_calibration"].update({"historical_reference_gaps": []}),
  ],
)
def test_r3_prereg_rejects_resigned_semantic_mutations(tmp_path: Path, mutator: Any) -> None:
  base_doc, _ = plan.load_prereg()
  mutated = copy.deepcopy(base_doc)
  mutator(mutated)
  bad_path = tmp_path / "bad_prereg.yaml"
  raw = yaml.safe_dump(mutated, sort_keys=False).encode("utf-8")
  bad_path.write_bytes(raw)
  resigned_sha = hashlib.sha256(raw).hexdigest()
  # Even when caller passes the re-signed digest, semantic checks must reject with input_error.
  with pytest.raises(CaptureError) as exc:
    plan.load_prereg(bad_path, expected_sha256=resigned_sha)
  assert exc.value.verdict == "input_error"


def test_r3_prereg_rejects_whitespace_drift_against_external_pin(tmp_path: Path) -> None:
  copy_path = tmp_path / "reformatted_prereg.yaml"
  copy_path.write_bytes(plan.DEFAULT_PREREG.read_bytes() + b"\n")
  assert hashlib.sha256(copy_path.read_bytes()).hexdigest() != plan.PREREG_SHA256
  with pytest.raises(CaptureError) as exc:
    plan.load_prereg(copy_path)
  assert exc.value.verdict == "input_error"


def test_bind_abc_trial_preserves_n1_pe_contract_and_prelaunch_fields() -> None:
  _, prereg_sha = plan.load_prereg()
  item = _dummy_b_item(with_n1=True)
  bound = plan.bind_abc_trial(item, prereg_sha, 2)
  assert bound.identity["threshold_registration_sha256"] is None
  assert "measurement" not in bound.identity
  assert bound.identity["scenario"]["abc_facts_registration_sha256"] == prereg_sha
  assert bound.identity["scenario"]["repetition"] == 2
  assert "enrollment_sha256" not in bound.identity["scenario"]
  assert n1_pe_bound(bound) is True

  bound_pre = plan.bind_abc_trial(
    item, prereg_sha, 2, enrollment_sha256="b" * 64, launch_nonce="c" * 32, subject_sha256="d" * 64
  )
  assert bound_pre.identity["scenario"]["enrollment_sha256"] == "b" * 64
  assert bound_pre.identity["scenario"]["launch_nonce"] == "c" * 32
  assert bound_pre.identity["scenario"]["subject_sha256"] == "d" * 64

  # Partial pre-launch binding must be rejected.
  with pytest.raises(CaptureError) as exc_partial:
    plan.bind_abc_trial(item, prereg_sha, 1, enrollment_sha256="b" * 64)
  assert exc_partial.value.verdict == "input_error"

  bad_reps: list[Any] = [True, False, 0, 4, "1"]
  for bad_rep in bad_reps:
    with pytest.raises(CaptureError):
      plan.bind_abc_trial(item, prereg_sha, bad_rep)

  with pytest.raises(CaptureError):
    plan.bind_abc_trial(item, "not-a-hex-digest", 1)

  bad_item = _dummy_b_item(with_n1=True)
  bad_item.identity["measurement"] = {"row": "dense_steady/B_serial"}
  with pytest.raises(CaptureError):
    plan.bind_abc_trial(bad_item, prereg_sha, 1)


def test_r1_capture_nonce_plumbing_flows_into_manifests(tmp_path: Path) -> None:
  normal_dir = tmp_path / "normal"
  passive_dir = tmp_path / "passive"
  normal_dir.mkdir()
  passive_dir.mkdir()
  ident = {"schema": "cn_cu_run_identity/v1", "scenario": {"row": "B_serial"}}
  admissions = [{"owner": {"ctx_slot": 0, "ctx_generation": 0}}]
  n_nonce = "1234567890abcdef1234567890abcdef"
  p_nonce = "fedcba0987654321fedcba0987654321"

  run_n = cu_capture._manifest(normal_dir, "normal", ident, admissions, nonce=n_nonce)
  m_norm = json.loads((normal_dir / "manifest.json").read_bytes())
  assert m_norm["nonce"] == n_nonce
  assert run_n == hashlib.sha256((normal_dir / "manifest.json").read_bytes()).hexdigest()

  run_p = cu_capture.commit_passive(passive_dir, normal_dir, ident, nonce=p_nonce)
  m_pass = json.loads((passive_dir / "manifest.json").read_bytes())
  assert m_pass["nonce"] == p_nonce
  assert run_p == hashlib.sha256((passive_dir / "manifest.json").read_bytes()).hexdigest()

  with pytest.raises(CaptureError) as exc_bad:
    cu_capture._manifest(normal_dir, "normal", ident, admissions, nonce="NOT_HEX")
  assert exc_bad.value.verdict == "input_error"

  with pytest.raises(CaptureError) as exc_same:
    capture_pair(_dummy_b_item(), tmp_path / "pair", normal_nonce=n_nonce, passive_nonce=n_nonce)
  assert exc_same.value.verdict == "input_error"


@pytest.mark.parametrize("mode", ("normal", "passive"))
@pytest.mark.parametrize(
  "mutation",
  [
    lambda s: s.update({"debug": True}),
    lambda s: s.update({"injection": {"kind": "hold"}}),
    lambda s: s.pop("group_dma"),
    lambda s: s.update({"faults": [{"code": "ERR"}]}),
    lambda s: s.update({"residual_pending": ["x"]}),
    lambda s: s.update({"unclosed": ["y"]}),
  ],
)
def test_verify_services_json_rejects_extra_missing_debug_or_faults(
  tmp_path: Path, mode: str, mutation: Any
) -> None:
  pair = tmp_path / "pair"
  for m in ("normal", "passive"):
    svc = _base_services()
    if m == mode:
      mutation(svc)
    _write_json(pair / m / "services.json", svc)
  with pytest.raises(CaptureError):
    grade.verify_services_json(pair)


def test_verify_services_json_accepts_clean_pair(tmp_path: Path) -> None:
  pair = tmp_path / "pair"
  for m in ("normal", "passive"):
    _write_json(pair / m / "services.json", _base_services())
  out = grade.verify_services_json(pair)
  assert set(out) == {"normal", "passive"}


def _make_route(instance: int, chain: int = 0) -> work.Route:
  owner = (0, 0, 0, 0, 0, 0)
  return work.Route(owner=owner, phase=1, chain=chain, incarnation=0, instance=instance, bank=0)


def test_extract_physical_work_n3_ablation_without_vme_edges(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  pair = tmp_path / "ablation_serial"
  _write_json(pair / "passive/window.json", {"admissions": []})
  _write_json(pair / "passive/manifest.json", {"mode": "passive"})

  target = work.Target("cu_c2_n3", "BF16-MAC-TK2", "a" * 64, 3, "b" * 64)
  item = _make_prepared_row(
    workload="ablation", name="serial", variant="C", target_name="cu_c2_n3", instances=3
  )
  report = {
    "admission_edge": 100,
    "final_l2_ack_edge": 500,
    "useful_macs": 24192,
    "m_valid_lanes": 24192,
    "granted_instance": 1,
  }
  assert "vme_edges" not in report

  route = _make_route(instance=1)
  blocks = [work.Block(route, 16, 16, 32, ((0, 0),))]
  fires = (work.Fire("run", 150, route, 0, 0, 0, 0xFFFF_FFFF_FFFF_FFFF, 32),)

  monkeypatch.setattr(peaks, "target_for", lambda _item: target)
  monkeypatch.setattr(peaks, "_masked", lambda _p, _r, _w, _t: (blocks, fires))
  monkeypatch.setattr(work, "count_work", lambda _win: (0, 24192, 0))

  phys = grade.extract_physical_work("ablation/serial", item, pair, report)
  assert phys == {
    "source": "multi_vme_ablation_masked",
    "by_instance": [0, 24192, 0],
    "useful_macs": 24192,
    "fires": 1,
    "granted_instance": 1,
  }

  monkeypatch.setattr(work, "count_work", lambda _win: (32, 24160, 0))
  with pytest.raises(CaptureError) as exc:
    grade.extract_physical_work("ablation/serial", item, pair, report)
  assert exc.value.verdict == "FAIL"


def test_extract_physical_work_n1_pe_and_multi_vme_dense_steady(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  a_item = _make_prepared_row(
    workload="short_tail", name="A_single", variant="A", target_name="cs1_c2", instances=1
  )
  assert grade.extract_physical_work("short_tail/A_single", a_item, tmp_path, {}) == {
    "source": "legacy_unobservable_N/A"
  }
  rvv_item = _make_prepared_row(
    workload="rvv_steady", name="C_single", variant="C", target_name="cu_c2_n3", instances=3
  )
  assert grade.extract_physical_work("rvv_steady/C_single", rvv_item, tmp_path, {}) == {
    "source": "pure_rvv_no_matrix_work"
  }

  b_item = _dummy_b_item(with_n1=True)
  target_n1 = work.Target("cu_c2_n1", "BF16-MAC-TK2", "a" * 64, 1, "b" * 64)
  blocks_16 = [work.Block(_make_route(0, chain=i), 16, 16, 256, ((i, 0),)) for i in range(16)]
  fires_n1 = tuple(
    work.Fire("run", 100 + i, blocks_16[i].route, i, 0, 0, 0xFFFF_FFFF_FFFF_FFFF, 65_536) for i in range(16)
  )
  win_n1 = work.Window(target_n1, "run", 100, 1000, tuple(blocks_16), fires_n1)
  steady_blocks = [{"id": i, "first_edge": 100 + 10 * i, "last_edge": 109 + 10 * i} for i in range(16)]
  report_dense = {
    "admission_edge": 100,
    "final_l2_ack_edge": 1000,
    "useful_macs": 1_048_576,
    "steady_window": {
      "block_ids": list(range(4, 12)),
      "blocks": steady_blocks,
      "first_edge": 140,
      "last_edge": 219,
      "edges": 80,
      "useful_macs": 524_288,
    },
  }
  monkeypatch.setattr(n1_pe_check, "grade_n1_pe", lambda _i, _d, _r: win_n1)
  monkeypatch.setattr(work, "count_work", lambda _w: (524_288,))
  phys_b = grade.extract_physical_work("dense_steady/B_serial", b_item, tmp_path, report_dense)
  assert phys_b["source"] == "n1_pe_physical_masks"
  assert phys_b["useful_macs"] == 1_048_576
  assert phys_b["steady_useful_macs"] == 524_288
  assert phys_b["mask_histogram"] == {"ffffffffffffffff": 16}

  pair_c = tmp_path / "dense_c"
  _write_json(pair_c / "passive/window.json", {"admissions": []})
  _write_json(pair_c / "passive/manifest.json", {"mode": "passive"})
  c_item = _make_prepared_row(
    workload="dense_steady", name="C_same_task_pair", variant="C", target_name="cu_c2_n3", instances=3
  )
  target_n3 = work.Target("cu_c2_n3", "BF16-MAC-TK2", "a" * 64, 3, "b" * 64)
  monkeypatch.setattr(peaks, "target_for", lambda _i: target_n3)
  monkeypatch.setattr(peaks, "_original", lambda _i, _p, _r, _w, _m, _t: (blocks_16, fires_n1))
  calls = iter([(524_288, 524_288, 0), (262_144, 262_144, 0)])
  monkeypatch.setattr(work, "count_work", lambda _w: next(calls))
  phys_c = grade.extract_physical_work("dense_steady/C_same_task_pair", c_item, pair_c, report_dense)
  assert phys_c["source"] == "multi_vme_physical_masks"
  assert phys_c["by_instance"] == [524_288, 524_288, 0]
  assert phys_c["steady_useful_macs"] == 524_288


def test_policy_scanner_allows_facts_only_and_rejects_forbidden_claims_or_thresholds() -> None:
  clean = {
    "perf_verdict": "facts_only",
    "threshold_evaluated": False,
    "e3": "NOT_EVALUATED",
    "route_b_enabled": False,
    "nested": {"threshold_registration_sha256": None},
  }
  assert plan.policy_violations(clean) == []

  for bad in (
    {"perf_verdict": "approved"},
    {"e3": "PASS"},
    {"threshold_evaluated": True},
    {"route_b_enabled": True},
    {"minimum_throughput_gain": [11, 10]},
    {"thresholds": None},
    {"fmax": 1.0},
    {"rtl_cycles": 42},
    {"threshold_registration_sha256": "a" * 64},
  ):
    assert plan.policy_violations(bad), f"expected policy violation for {bad}"


def test_schema_isolation_frozen_cu_gates_rejects_route_a_index(tmp_path: Path) -> None:
  idx = tmp_path / "route_a_index.json"
  _write_json(idx, {"schema": plan.INDEX_SCHEMA, "batch": "1" * 32})
  res = cu_gates.evaluate(idx)
  assert res["verdict"] == "input_error"
  assert cu_gates.EXIT_CODES[res["verdict"]] == 3


def test_r2_g1_and_g1_cu_strict_verification(tmp_path: Path) -> None:
  seal_sha = cu_freeze.run("verify")["candidate_sha256"]
  g1_path = tmp_path / "gates/G1/g1_gate_report.json"
  g1_cu_path = tmp_path / "gates/G1_cu/g1_gate_report.json"
  g1_sha = _write_json(g1_path, _make_g1_report(False, seal_sha))
  g1_cu_sha = _write_json(g1_cu_path, _make_g1_report(True, seal_sha))

  # Positive: distinct G1 (8 checks, no scope) and G1_cu (9 checks, scope='cu', matching cu.seal)
  seen: set[tuple[int, int]] = set()
  res_g1 = grade._verify_g1_report(
    tmp_path, "G1", {"path": "gates/G1/g1_gate_report.json", "sha256": g1_sha}, seal_sha, seen
  )
  res_cu = grade._verify_g1_report(
    tmp_path, "G1_cu", {"path": "gates/G1_cu/g1_gate_report.json", "sha256": g1_cu_sha}, seal_sha, seen
  )
  assert res_g1["checks_count"] == 8 and res_g1["scope"] is None
  assert res_cu["checks_count"] == 9 and res_cu["scope"] == "cu" and res_cu["cu_seal_sha256"] == seal_sha

  # Swapped G1 as G1_cu -> input_error
  with pytest.raises(CaptureError) as exc_swap1:
    grade._verify_g1_report(
      tmp_path, "G1_cu", {"path": "gates/G1/g1_gate_report.json", "sha256": g1_sha}, seal_sha, set()
    )
  assert exc_swap1.value.verdict == "input_error"

  # Swapped G1_cu as G1 -> input_error
  with pytest.raises(CaptureError) as exc_swap2:
    grade._verify_g1_report(
      tmp_path, "G1", {"path": "gates/G1_cu/g1_gate_report.json", "sha256": g1_cu_sha}, seal_sha, set()
    )
  assert exc_swap2.value.verdict == "input_error"

  # Hardlinked copy aliasing same inode -> input_error
  hl_path = tmp_path / "gates/G1_hl/g1_gate_report.json"
  hl_path.parent.mkdir(parents=True)
  os.link(g1_path, hl_path)
  seen_hl: set[tuple[int, int]] = set()
  grade._verify_g1_report(
    tmp_path, "G1", {"path": "gates/G1/g1_gate_report.json", "sha256": g1_sha}, seal_sha, seen_hl
  )
  with pytest.raises(CaptureError) as exc_hl:
    grade._verify_g1_report(
      tmp_path, "G1", {"path": "gates/G1_hl/g1_gate_report.json", "sha256": g1_sha}, seal_sha, seen_hl
    )
  assert exc_hl.value.verdict == "input_error"

  # Missing required check -> input_error
  missing_chk = _make_g1_report(False, seal_sha)
  missing_chk["checks"].pop()
  miss_sha = _write_json(tmp_path / "gates/miss.json", missing_chk)
  with pytest.raises(CaptureError) as exc_miss:
    grade._verify_g1_report(
      tmp_path, "G1", {"path": "gates/miss.json", "sha256": miss_sha}, seal_sha, set()
    )
  assert exc_miss.value.verdict == "input_error"

  # Sub-check failed with forged top-level pass=True -> input_error
  forged_top = _make_g1_report(True, seal_sha, failed_check="seal.joint")
  forged_top["pass"] = True
  forged_top["exit_code"] = 0
  forged_sha = _write_json(tmp_path / "gates/forged.json", forged_top)
  with pytest.raises(CaptureError) as exc_forged:
    grade._verify_g1_report(
      tmp_path, "G1_cu", {"path": "gates/forged.json", "sha256": forged_sha}, seal_sha, set()
    )
  assert exc_forged.value.verdict == "input_error"

  # Genuine failed gate -> FAIL
  gen_fail = _make_g1_report(True, seal_sha, failed_check="cu.seal")
  gen_fail_sha = _write_json(tmp_path / "gates/fail.json", gen_fail)
  with pytest.raises(CaptureError) as exc_fail:
    grade._verify_g1_report(
      tmp_path, "G1_cu", {"path": "gates/fail.json", "sha256": gen_fail_sha}, seal_sha, set()
    )
  assert exc_fail.value.verdict == "FAIL"

  # Wrong cu.seal digest -> input_error
  bad_seal_sha = _write_json(tmp_path / "gates/bad_seal.json", _make_g1_report(True, "f" * 64))
  with pytest.raises(CaptureError) as exc_seal:
    grade._verify_g1_report(
      tmp_path, "G1_cu", {"path": "gates/bad_seal.json", "sha256": bad_seal_sha}, seal_sha, set()
    )
  assert exc_seal.value.verdict == "input_error"

  # Missing file -> INCOMPLETE
  with pytest.raises(CaptureError) as exc_inc:
    grade._verify_g1_report(
      tmp_path, "G1", {"path": "gates/nonexistent.json", "sha256": g1_sha}, seal_sha, set()
    )
  assert exc_inc.value.verdict == "INCOMPLETE"


def test_r1_external_witness_validation_and_security_boundaries(tmp_path: Path) -> None:
  archive_dir = tmp_path / "archive"
  ext_dir = tmp_path / "external"
  archive_dir.mkdir()
  ext_dir.mkdir()

  floor = functional.requirements()
  setups = {name: hashlib.sha256(f"setup:{name}".encode()).hexdigest() for name in floor["rows"]}
  subject_sha = plan.compute_subject_sha256("a" * 64, _dummy_builds_meta("a" * 64))
  peak_in = {"peak_p": ("1" * 32, "2" * 64), "peak_q": ("3" * 32, "4" * 64)}
  enr_path = ext_dir / "enrollment.json"
  enr_doc, enr_sha = plan.create_pre_launch_enrollment(
    prereg_sha256=plan.PREREG_SHA256,
    subject_sha256=subject_sha,
    functional_setups=setups,
    peak_inputs=peak_in,
    out_path=enr_path,
    enrolled_at=1_700_000_000,
  )
  idx_path = archive_dir / "index.json"
  idx_sha = _write_json(idx_path, {"schema": plan.INDEX_SCHEMA, "batch": enr_doc["batch"]})
  peak_close = {
    camp: {e.name: hashlib.sha256(f"{camp}:{e.name}".encode()).hexdigest() for e in peak_plan.EXPERIMENTS}
    for camp in ("peak_p", "peak_q")
  }
  wit_doc = {
    "schema": plan.WITNESS_SCHEMA,
    "provenance": "pre_launch_witnessed",
    "enrolled_at": 1_700_000_000,
    "closed_at": 1_700_000_100,
    "prereg_sha256": plan.PREREG_SHA256,
    "batch": enr_doc["batch"],
    "launch_nonce": enr_doc["launch_nonce"],
    "subject_sha256": subject_sha,
    "enrollment_path": "enrollment.json",
    "enrollment_sha256": enr_sha,
    "close_index_sha256": idx_sha,
    "peak_close_reports": peak_close,
  }
  wit_path = ext_dir / "witness.json"
  wit_sha = _write_json(wit_path, wit_doc)

  verified = plan.verify_external_witness(
    wit_path, wit_sha, idx_path, plan.PREREG_SHA256, seen_inodes=set(), now=1_700_000_200
  )
  assert verified.provenance == "pre_launch_witnessed"
  assert len(verified.enrolled_measurements) == 222
  assert len(verified.enrolled_functional) == 24
  assert len(verified.enrolled_peaks["peak_p"]["cases"]) == 24

  # Witness inside archive directory -> input_error
  in_tree_wit = archive_dir / "witness.json"
  in_tree_sha = _write_json(in_tree_wit, wit_doc)
  with pytest.raises(CaptureError) as exc_in:
    plan.verify_external_witness(
      in_tree_wit, in_tree_sha, idx_path, plan.PREREG_SHA256, seen_inodes=set(), now=1_700_000_200
    )
  assert exc_in.value.verdict == "input_error"

  # Symlinked witness -> input_error
  sym_wit = ext_dir / "sym_witness.json"
  sym_wit.symlink_to(wit_path)
  with pytest.raises(CaptureError) as exc_sym:
    plan.verify_external_witness(
      sym_wit, wit_sha, idx_path, plan.PREREG_SHA256, seen_inodes=set(), now=1_700_000_200
    )
  assert exc_sym.value.verdict == "input_error"

  # Bad chronology (closed_at <= enrolled_at) -> input_error
  bad_time = copy.deepcopy(wit_doc)
  bad_time["closed_at"] = bad_time["enrolled_at"]
  bad_time_path = ext_dir / "bad_time.json"
  bad_time_sha = _write_json(bad_time_path, bad_time)
  with pytest.raises(CaptureError) as exc_time:
    plan.verify_external_witness(
      bad_time_path, bad_time_sha, idx_path, plan.PREREG_SHA256, seen_inodes=set(), now=1_700_000_200
    )
  assert exc_time.value.verdict == "input_error"

  # Mutated index after close -> input_error
  _write_json(idx_path, {"schema": plan.INDEX_SCHEMA, "batch": "f" * 32})
  with pytest.raises(CaptureError) as exc_close:
    plan.verify_external_witness(
      wit_path, wit_sha, idx_path, plan.PREREG_SHA256, seen_inodes=set(), now=1_700_000_200
    )
  assert exc_close.value.verdict == "input_error"


def test_r1_and_r4_functional_section_subject_recompute_w6_and_verdict_propagation(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  tree = "a" * 64
  builds_meta = _dummy_builds_meta(tree)
  real_subject = plan.compute_subject_sha256(tree, builds_meta)

  # R1: Forged subject_sha256 rejected BEFORE calling functional.regrade
  with pytest.raises(CaptureError) as exc_subj:
    grade.grade_functional_section(
      tmp_path,
      "1" * 32,
      "9" * 64,
      plan.PREREG_SHA256,
      "2" * 32,
      {},
      {},
      tree,
      builds_meta,
      plan.EXPECTED_W6_RELEASE_PINS,
      set(),
      set(),
    )
  assert exc_subj.value.verdict == "input_error"

  # R1: Mismatched index_enrollment vs external enrolled_functional -> input_error
  with pytest.raises(CaptureError) as exc_enr:
    grade.grade_functional_section(
      tmp_path,
      "1" * 32,
      real_subject,
      plan.PREREG_SHA256,
      "2" * 32,
      {"a": 1},
      {},
      tree,
      builds_meta,
      plan.EXPECTED_W6_RELEASE_PINS,
      set(),
      set(),
      index_enrollment={"a": 2},
    )
  assert exc_enr.value.verdict == "input_error"

  # R4: Propagate INCOMPLETE, FAIL, input_error with failing row names (never fold INCOMPLETE -> FAIL!)
  for verdict_case in ("INCOMPLETE", "FAIL", "input_error"):
    monkeypatch.setattr(
      functional,
      "regrade",
      lambda *_a, _v=verdict_case, **_kw: {
        "verdict": _v,
        "rows": {"legacy_base_ctx0": {"verdict": _v}, "fuse": {"verdict": "PASS"}},
        "at": {"AT-08": _v},
        "errors": [f"legacy_base_ctx0: {_v}: synthetic"],
        "runs": [],
      },
    )
    with pytest.raises(CaptureError) as exc_v:
      grade.grade_functional_section(
        tmp_path,
        "1" * 32,
        real_subject,
        plan.PREREG_SHA256,
        "2" * 32,
        {},
        {},
        tree,
        builds_meta,
        plan.EXPECTED_W6_RELEASE_PINS,
        set(),
        set(),
      )
    assert exc_v.value.verdict == verdict_case
    assert "legacy_base_ctx0" in str(exc_v.value)


def test_r1_peak_section_rejects_post_close_substitution_and_cross_aliasing(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  root = tmp_path / "archive"
  tree = "a" * 64
  peak_providers = sorted({p.provider for p in peak_plan.PROGRAMS})
  builds_meta = {
    prov: {"build_sha256": hashlib.sha256(prov.encode()).hexdigest()} for prov in peak_providers
  }
  builds_dir = root / "builds"
  peak_pkgs = root / "peak_packages"
  builds_dir.mkdir(parents=True)
  peak_pkgs.mkdir(parents=True)

  peak_p = root / "peak_p"
  peak_q = root / "peak_q"
  _write_json(peak_p / "c0/normal/manifest.json", {"nonce": "1" * 32})
  _write_json(peak_q / "c0/normal/manifest.json", {"nonce": "2" * 32})

  plan_p_doc = {
    "schema": "cn_cu_peak_diagnostic_inputs/v1",
    "batch": "a" * 32,
    "inputs": {"tree_sha256": tree, "builds": {k: v["build_sha256"] for k, v in builds_meta.items()}},
    "cases": {"c0": {"scenario": {"probe": {"launch_policy": peak_run.DISPATCH_ORDER}}}},
  }
  plan_q_doc = {
    "schema": "cn_cu_peak_diagnostic_inputs/v1",
    "batch": "b" * 32,
    "inputs": {"tree_sha256": tree, "builds": {k: v["build_sha256"] for k, v in builds_meta.items()}},
    "cases": {"c0": {"scenario": {"probe": {"launch_policy": peak_run.AFTER_PEER_INPUT}}}},
  }
  sha_p = _write_json(root / "peak_p_inputs.json", plan_p_doc)
  sha_q = _write_json(root / "peak_q_inputs.json", plan_q_doc)

  peak_cfg = {
    "peak_p": {"dir": "peak_p", "inputs_path": "peak_p_inputs.json", "inputs_sha256": sha_p},
    "peak_q": {"dir": "peak_q", "inputs_path": "peak_q_inputs.json", "inputs_sha256": sha_q},
  }
  enrolled_peaks = {
    "peak_p": {
      "batch": "a" * 32,
      "inputs_sha256": sha_p,
      "cases": {"c0": {"normal_run": "1" * 32, "passive_run": "2" * 32}},
    },
    "peak_q": {
      "batch": "b" * 32,
      "inputs_sha256": sha_q,
      "cases": {"c0": {"normal_run": "3" * 32, "passive_run": "4" * 32}},
    },
  }
  peak_close = {"peak_p": {"c0": "c" * 64}, "peak_q": {"c0": "d" * 64}}

  def fake_execute(ns: Any) -> dict[str, Any]:
    is_p = ns.out.name == "peak_p"
    return {
      "schema": "cn_cu_peak_diagnostics/v1",
      "batch": "a" * 32 if is_p else "b" * 32,
      "inputs_sha256": ns.inputs_sha256,
      "sessions": 2,
      "perf_verdict": "facts_only",
      "threshold_evaluated": False,
      "e3": "NOT_EVALUATED",
      "all_instances_reached": {"cu_peak_legacy_n3": not is_p, "cu_peak_tm12_n3": True},
      "cases": {
        "c0": {
          "report_sha256": "c" * 64 if is_p else "d" * 64,
          "runs": {"normal": ("1" if is_p else "3") * 32, "passive": ("2" if is_p else "4") * 32},
          "physical": {
            "saturation": "NOT_REACHED" if is_p else "REACHED",
            "cadence_macs_per_edge": [512, 5] if is_p else [128, 1],
            "theoretical_macs_per_edge": 128,
            "launch_intervals": [5, 5],
            "launch_edges": [10, 15, 20],
            "issue_edges": [8, 13, 18],
            "retire_edges": [12, 17, 22],
          },
        }
      },
    }

  monkeypatch.setattr(peak_run, "execute", fake_execute)
  batch_ids: set[str] = set()
  sess_ids: set[str] = set()
  res = grade.grade_peak_section(
    root,
    builds_dir,
    peak_pkgs,
    peak_cfg,
    enrolled_peaks,
    peak_close,
    tree,
    builds_meta,
    set(),
    set(),
    batch_launch_ids=batch_ids,
    session_nonces=sess_ids,
  )
  assert res["peak_p"]["peak_authorized"] is False
  assert res["peak_q"]["peak_authorized"] is True
  assert batch_ids == {"a" * 32, "b" * 32}
  assert sess_ids == {"1" * 32, "2" * 32, "3" * 32, "4" * 32}

  # BLOCKER-2: Post-close peak report substitution (same index, altered report_sha256) -> input_error
  def substituted_report(ns: Any) -> dict[str, Any]:
    out = fake_execute(ns)
    if ns.out.name == "peak_q":
      out["cases"]["c0"]["report_sha256"] = "e" * 64
    return out

  monkeypatch.setattr(peak_run, "execute", substituted_report)
  with pytest.raises(CaptureError) as exc_sub:
    grade.grade_peak_section(
      root, builds_dir, peak_pkgs, peak_cfg, enrolled_peaks, peak_close, tree, builds_meta, set(), set()
    )
  assert exc_sub.value.verdict == "input_error"

  # BLOCKER-2: Substituted peak session nonce -> input_error
  def substituted_nonce(ns: Any) -> dict[str, Any]:
    out = fake_execute(ns)
    if ns.out.name == "peak_q":
      out["cases"]["c0"]["runs"]["normal"] = "9" * 32
    return out

  monkeypatch.setattr(peak_run, "execute", substituted_nonce)
  with pytest.raises(CaptureError) as exc_nonce:
    grade.grade_peak_section(
      root, builds_dir, peak_pkgs, peak_cfg, enrolled_peaks, peak_close, tree, builds_meta, set(), set()
    )
  assert exc_nonce.value.verdict == "input_error"


def test_r9_evaluate_comparisons_retains_enqueue_only_regression() -> None:
  """Counterexample: primary task window improves (100 -> 99), enqueue window regresses (106 -> 108)."""
  ctrl = obs.ComparisonRow("c" * 64, 1000)

  def _series(row: str, temp: str, edges: int, enq: int, offset: int) -> obs.Series:
    return obs.Series(
      tuple(
        obs.Sample(
          "1" * 32,
          "2" * 64,
          row,
          temp,
          r,
          f"{offset + r:032x}",
          f"{offset + 10 + r:032x}",
          ctrl,
          edges,
          enq,
          "PASS",
        )
        for r in (1, 2, 3)
      )
    )

  series = {
    ("base_row", "cold"): _series("base_row", "cold", 100, 106, 100),
    ("cand_row", "cold"): _series("cand_row", "cold", 99, 108, 200),
    ("base_row", "warm"): _series("base_row", "warm", 100, 106, 300),
    ("cand_row", "warm"): _series("cand_row", "warm", 99, 105, 400),
  }
  comps, regs = grade.evaluate_comparisons(
    series, [{"baseline": "base_row", "candidate": "cand_row", "axis": "queue_test"}]
  )
  assert len(comps) == 2
  cold_cmp = next(c for c in comps if c["temperature"] == "cold")
  warm_cmp = next(c for c in comps if c["temperature"] == "warm")
  assert cold_cmp["task_window_regression"] is False
  assert cold_cmp["enqueue_window_regression"] is True
  assert cold_cmp["enqueue_only_regression"] is True
  assert cold_cmp["regression"] is True
  assert warm_cmp["regression"] is False
  assert regs == [cold_cmp]


def test_r4_cli_exit_codes_for_input_error_incomplete_fail_and_pass(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  # Direct CLI subprocess test for missing witness -> exit 3 (input_error)
  idx = tmp_path / "index.json"
  _write_json(idx, {"schema": plan.INDEX_SCHEMA})
  proc = subprocess.run(
    [
      sys.executable,
      "-m",
      "hardware.coral_nexus.verification.checkers.cu_abc_facts_grade",
      "--index",
      str(idx),
      "--witness",
      str(tmp_path / "missing_witness.json"),
      "--witness-sha256",
      "a" * 64,
    ],
    capture_output=True,
    text=True,
    check=False,
  )
  assert proc.returncode == 3

  # Direct CLI subprocess test for missing index -> exit 2 (INCOMPLETE)
  proc_inc = subprocess.run(
    [
      sys.executable,
      "-m",
      "hardware.coral_nexus.verification.checkers.cu_abc_facts_grade",
      "--index",
      str(tmp_path / "nonexistent_index.json"),
      "--witness",
      str(tmp_path / "missing_witness.json"),
      "--witness-sha256",
      "a" * 64,
    ],
    capture_output=True,
    text=True,
    check=False,
  )
  assert proc_inc.returncode == 2

  # main() exit-code mapping for FAIL (1), INCOMPLETE (2), input_error (3), PASS (0)
  for exc_obj, expected_rc in (
    (CaptureError("FAIL", "wrong output"), 1),
    (CaptureError("INCOMPLETE", "missing raw file"), 2),
    (CaptureError("input_error", "bad witness"), 3),
    (obs.ObservationError("INCOMPLETE", "obs missing"), 2),
    (ValueError("malformed"), 3),
  ):
    monkeypatch.setattr(
      grade, "grade_abc_archive", lambda *_a, _e=exc_obj, **_kw: (_ for _ in ()).throw(_e)
    )
    rc = grade.main(["--index", str(idx), "--witness", str(idx), "--witness-sha256", "a" * 64])
    assert rc == expected_rc

  monkeypatch.setattr(grade, "grade_abc_archive", lambda *_a, **_kw: {"schema": plan.RECEIPT_SCHEMA})
  out_file = tmp_path / "receipt.json"
  assert (
    grade.main(
      ["--index", str(idx), "--witness", str(idx), "--witness-sha256", "a" * 64, "--out", str(out_file)]
    )
    == 0
  )
  assert json.loads(out_file.read_text())["schema"] == plan.RECEIPT_SCHEMA


def test_steady_and_contention_exact_rational_aggregation() -> None:
  rows_telemetry: dict[tuple[str, str, int], dict[str, Any]] = {}
  for row_id in sorted(plan.DENSE_STEADY_ROWS):
    for temp in ("cold", "warm"):
      base = 100_000 if temp == "cold" else 90_000
      for rep, delta in ((1, 20), (2, 0), (3, 10)):
        rows_telemetry[row_id, temp, rep] = {"steady_window": {"edges": base + delta}}

  ctrl = obs.ComparisonRow("c" * 64, 8192)
  task_series: dict[tuple[str, str], obs.Series] = {}
  for variant, (c0, c1, dual) in (
    ("A", (2000, 2000, 3500)),
    ("B", (9000, 9000, 18500)),
    ("pool_control", (9500, 9500, 10500)),
    ("C", (9500, 9500, 10500)),
  ):
    for mode, edges in (("ctx0", c0), ("ctx1", c1), ("dual", dual)):
      for temp in ("cold", "warm"):
        samples_3 = tuple(
          obs.Sample(
            "1" * 32,
            "2" * 64,
            f"dual_contention/{variant}_{mode}",
            temp,
            r,
            f"{r}" * 32,
            f"{r + 3}" * 32,
            ctrl,
            edges,
            edges + 5,
            "PASS",
          )
          for r in (1, 2, 3)
        )
        task_series[f"dual_contention/{variant}_{mode}", temp] = obs.Series(samples_3)

  steady, contention = grade.aggregate_steady_and_contention(rows_telemetry, task_series)
  assert steady["dense_steady/B_serial"]["cold"]["median_edges"] == 100_010
  assert steady["dense_steady/B_serial"]["warm"]["median_edges"] == 90_010
  assert contention["B"]["cold"]["dual_over_solo_sum"]["rational"] == [37, 36]
  assert contention["C"]["cold"]["dual_over_solo_sum"]["rational"] == [21, 38]


def test_r1_historical_manifest_rejected_under_pre_launch_witnessed(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  """Historical manifests without pre-launch scenario stamps MUST fail under pre_launch_witnessed."""
  row_id = "short_tail/A_single"
  item = _make_prepared_row(
    workload="short_tail", name="A_single", variant="A", target_name="cs1_c2", instances=1
  )
  bound_hist = plan.bind_abc_trial(item, plan.PREREG_SHA256, 1)
  normal_nonce = "1" * 32
  passive_nonce = "2" * 32

  rel = f"measurements/{row_id}/cold/1"
  pair_dir = tmp_path / rel
  members: dict[str, str] = {}
  for req in sorted(plan.required_abc_files(bound_hist)):
    p = pair_dir / req
    if req == "normal/manifest.json":
      members[req] = _write_json(
        p, bound_hist.identity | {"mode": "normal", "nonce": normal_nonce, "admissions": [{"task": 1}]}
      )
    elif req == "passive/manifest.json":
      members[req] = _write_json(
        p, bound_hist.identity | {"mode": "passive", "nonce": passive_nonce, "admissions": [{"task": 1}]}
      )
    else:
      members[req] = _write_json(p, {"ok": True})

  monkeypatch.setattr(grade, "_TEMPS", ("cold",))
  monkeypatch.setattr(grade, "_REPS", (1,))
  study = plan.AbcStudy(
    tree_sha256="a" * 64,
    builds_meta=_dummy_builds_meta("a" * 64),
    inputs={},
    items={(row_id, "cold"): item},
    controls={row_id: obs.ComparisonRow("c" * 64, 100)},
  )
  monkeypatch.setattr(plan, "expected_non_d_rows", lambda: (row_id,))
  monkeypatch.setattr(grade, "expected_non_d_rows", lambda: (row_id,))

  samples_list = [
    {
      "row": row_id,
      "temperature": "cold",
      "repetition": 1,
      "status": "captured",
      "normal_run": normal_nonce,
      "passive_run": passive_nonce,
      "members": members,
    }
  ]
  enrolled = {(row_id, "cold", 1): (normal_nonce, passive_nonce)}

  with pytest.raises(CaptureError) as exc:
    grade.grade_measurements(
      tmp_path,
      study,
      "b" * 32,
      plan.PREREG_SHA256,
      samples_list,
      enrolled,
      set(),
      set(),
      provenance="pre_launch_witnessed",
      enrollment_sha256="e" * 64,
      launch_nonce="f" * 32,
      subject_sha256="d" * 64,
    )
  assert exc.value.verdict == "input_error"
  assert "manifest identity mismatch" in str(exc.value)


def test_r1_w6_release_pin_mismatch_on_u4a_and_q4_ctx0_cancel(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  """Tampered W6 release.yaml on u4a or q4_ctx0_cancel (cu_dual_chain/release.yaml) -> input_error."""
  tree = "a" * 64
  builds_meta = _dummy_builds_meta(tree)
  real_subject = plan.compute_subject_sha256(tree, builds_meta)
  floor = functional.requirements()

  pins: dict[str, str] = {}
  for row, (pin_name, rel_path) in plan.W6_FUNCTIONAL_RELEASE_PATHS.items():
    payload = f"pin:{pin_name}".encode()
    pins[pin_name] = hashlib.sha256(payload).hexdigest()
    p = tmp_path / "functional" / row / rel_path
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(payload)

  fake_rows: dict[str, dict[str, Any]] = {}
  for row_name in floor["rows"]:
    run_file = tmp_path / "functional" / row_name / "run/ok.txt"
    run_file.parent.mkdir(parents=True, exist_ok=True)
    run_file.write_text(f"ok:{row_name}\n", encoding="utf-8")
    provider = "cu_exec_r5_n3" if row_name == "quota_r5" else "cs1_c2"
    bmeta = builds_meta[provider]
    fake_rows[row_name] = {
      "verdict": "PASS",
      "target": "cs1_c2",
      "work_tree_digest": tree,
      "build_sha256": bmeta["build_sha256"],
      "library_sha256": bmeta["library_sha256"],
      "facts": {"row": row_name},
    }

  monkeypatch.setattr(
    functional,
    "regrade",
    lambda *_a, **_kw: {
      "verdict": "PASS",
      "rows": fake_rows,
      "at": dict.fromkeys(floor["at"], "PASS"),
      "errors": [],
      "runs": [],
    },
  )

  # Baseline valid pins pass
  res = grade.grade_functional_section(
    tmp_path,
    "1" * 32,
    real_subject,
    plan.PREREG_SHA256,
    "2" * 32,
    {},
    {},
    tree,
    builds_meta,
    pins,
    set(),
    set(),
  )
  assert res["verdict"] == "PASS"
  assert res["w6_release_pins_verified"] == len(plan.W6_FUNCTIONAL_RELEASE_PATHS)

  # Tamper u4a release.yaml -> input_error
  u4a_pin, u4a_rel = plan.W6_FUNCTIONAL_RELEASE_PATHS["u4a"]
  (tmp_path / "functional/u4a" / u4a_rel).write_bytes(b"tampered-u4a")
  with pytest.raises(CaptureError) as exc_u4a:
    grade.grade_functional_section(
      tmp_path,
      "1" * 32,
      real_subject,
      plan.PREREG_SHA256,
      "2" * 32,
      {},
      {},
      tree,
      builds_meta,
      pins,
      set(),
      set(),
    )
  assert exc_u4a.value.verdict == "input_error"
  assert "u4a" in str(exc_u4a.value)

  # Restore u4a and tamper q4_ctx0_cancel (packages/cu_dual_chain/release.yaml) -> input_error
  (tmp_path / "functional/u4a" / u4a_rel).write_bytes(f"pin:{u4a_pin}".encode())
  _, q4_rel = plan.W6_FUNCTIONAL_RELEASE_PATHS["q4_ctx0_cancel"]
  (tmp_path / "functional/q4_ctx0_cancel" / q4_rel).write_bytes(b"tampered-q4")
  with pytest.raises(CaptureError) as exc_q4:
    grade.grade_functional_section(
      tmp_path,
      "1" * 32,
      real_subject,
      plan.PREREG_SHA256,
      "2" * 32,
      {},
      {},
      tree,
      builds_meta,
      pins,
      set(),
      set(),
    )
  assert exc_q4.value.verdict == "input_error"
  assert "q4_ctx0_cancel" in str(exc_q4.value)


def test_r3_verify_unified_builds_rejects_wrong_target_and_flags(tmp_path: Path) -> None:
  """verify_unified_builds must reject wrong target, vme_native, or cu_exec_* flags."""
  image_tag = json.loads((plan.REPO_ROOT / "hardware/coral_nexus/env/image.lock").read_text())["tag"]
  builds_dir = tmp_path / "builds"
  tree = "c" * 64

  def _populate(mut_name: str | None = None, mut_kv: dict[str, Any] | None = None) -> None:
    for name, spec in plan.EXPECTED_BUILD_SPECS.items():
      folder = builds_dir / name
      folder.mkdir(parents=True, exist_ok=True)
      lib = folder / "libcn_cosim.so"
      lib.write_bytes(f"lib:{name}".encode())
      mat = folder / "work/materialize_manifest.json"
      mat_sha = _write_json(mat, {"work_tree_digest": tree})
      rb = folder / "provider_readback.json"
      rb_doc = {"dlopen": "ok", "target": spec["target"]}
      _write_json(rb, rb_doc)
      receipt: dict[str, Any] = {
        "schema": "cn_cosim_build/v1",
        "mutation": None,
        "target": spec["target"],
        "vme_native": spec["vme_native"],
        "cu_transport": spec["cu_transport"],
        "bazel_target": spec["bazel_target"],
        "context_count": 2,
        "library_sha256": hashlib.sha256(lib.read_bytes()).hexdigest(),
        "materialize_manifest_sha256": mat_sha,
        "provider_readback": rb_doc,
        "image": image_tag,
        "offline": {"network": "none"},
      }
      if spec["flag"] is not None:
        receipt[spec["flag"]] = True
      if name == mut_name and mut_kv:
        receipt.update(mut_kv)
      _write_json(folder / "build_meta.json", receipt)

  _populate()
  got_tree, meta = plan.verify_unified_builds(builds_dir, require_transport=True)
  assert got_tree == tree and len(meta) == 9

  for mut_name, mut_kv in (
    ("cu_c2_n3", {"target": "cu_c2_n1"}),
    ("cu_c2_n3", {"vme_native": True}),
    ("cs1_c2", {"vme_native": False}),
    ("cu_c2_n3", {"cu_exec_n3": False}),
    ("cu_exec_r5_n3", {"cu_exec_r5_n3": False}),
    ("cs1_c2", {"cu_transport": True}),
  ):
    _populate(mut_name, mut_kv)
    with pytest.raises(CaptureError) as exc:
      plan.verify_unified_builds(builds_dir, require_transport=True)
    assert exc.value.verdict == "input_error"


def test_r4_functional_section_mixed_row_precedence(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  """Mixed row verdicts follow W7 v2 precedence: input_error > FAIL > INCOMPLETE > PASS."""
  tree = "a" * 64
  builds_meta = _dummy_builds_meta(tree)
  real_subject = plan.compute_subject_sha256(tree, builds_meta)
  floor = functional.requirements()

  cases = (
    ({"legacy_base_ctx0": {"verdict": "FAIL"}, "fuse": {"verdict": "INCOMPLETE"}}, "FAIL"),
    ({"legacy_base_ctx0": {"verdict": "input_error"}, "fuse": {"verdict": "FAIL"}}, "input_error"),
    ({"legacy_base_ctx0": {"verdict": "PASS"}, "fuse": {"verdict": "INCOMPLETE"}}, "INCOMPLETE"),
  )
  for overrides, expected_verdict in cases:
    rows_map = {r: {"verdict": "PASS"} for r in floor["rows"]}
    rows_map.update(overrides)
    monkeypatch.setattr(
      functional,
      "regrade",
      lambda *_a, _r=rows_map, **_kw: {
        "verdict": "PASS",  # deliberately inconsistent top-level to test row/at precedence merge
        "rows": _r,
        "at": dict.fromkeys(floor["at"], "PASS"),
        "errors": [],
        "runs": [],
      },
    )
    with pytest.raises(CaptureError) as exc:
      grade.grade_functional_section(
        tmp_path,
        "1" * 32,
        real_subject,
        plan.PREREG_SHA256,
        "2" * 32,
        {},
        {},
        tree,
        builds_meta,
        {},
        set(),
        set(),
      )
    assert exc.value.verdict == expected_verdict


def test_functional_requirements_count_matches_prereg() -> None:
  doc, _ = plan.load_prereg()
  floor = functional.requirements()
  assert len(floor["rows"]) == 24
  assert len(floor["at"]) == 11
  assert doc["functional_matrix"]["rows"] == list(floor["rows"])
