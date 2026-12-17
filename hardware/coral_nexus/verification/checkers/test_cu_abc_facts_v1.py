"""Unit tests for Route A (A/B/C without D, facts_only) preregistration and independent regrader."""

from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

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
from hardware.coral_nexus.verification.checkers.cu_workload_run import PreparedRow
from hardware.coral_nexus.verification.contracts import (
  cu_perf_observation_v2 as obs,
  cu_perf_work_v2 as work,
)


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


def test_prereg_loads_and_matches_authoritative_v2_partition() -> None:
  doc, digest_hex = plan.load_prereg()
  assert len(digest_hex) == 64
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
    lambda d: d["measurements"]["active_rows"].append(d["measurements"]["suspended_d_rows"].pop(0)),
    lambda d: d["measurements"]["active_rows"].pop(),
    lambda d: d["measurements"].update({"active_comparisons_count": 40}),
    lambda d: d["pins"]["observation_v2"].update({"sha256": "0" * 64}),
  ],
)
def test_prereg_rejects_thresholds_route_b_d_row_or_e3_tampering(tmp_path: Path, mutator: Any) -> None:
  base_doc, _ = plan.load_prereg()
  mutated = copy.deepcopy(base_doc)
  mutator(mutated)
  bad_path = tmp_path / "bad_prereg.yaml"
  bad_path.write_text(yaml.safe_dump(mutated, sort_keys=False), encoding="utf-8")
  with pytest.raises(CaptureError) as exc:
    plan.load_prereg(bad_path)
  assert exc.value.verdict == "input_error"


def test_bind_abc_trial_preserves_n1_pe_contract_and_rejects_bool_rep() -> None:
  _, prereg_sha = plan.load_prereg()
  item = _dummy_b_item(with_n1=True)
  bound = plan.bind_abc_trial(item, prereg_sha, 2)
  assert bound.identity["threshold_registration_sha256"] is None
  assert "measurement" not in bound.identity
  assert bound.identity["scenario"]["abc_facts_registration_sha256"] == prereg_sha
  assert bound.identity["scenario"]["repetition"] == 2
  assert n1_pe_bound(bound) is True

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
  """BLOCKER-1 regression: N=3 ablation reports have NO 'vme_edges' key."""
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

  # Stray MAC on an ungranted instance must fail even if total matches.
  monkeypatch.setattr(work, "count_work", lambda _win: (32, 24160, 0))
  with pytest.raises(CaptureError) as exc:
    grade.extract_physical_work("ablation/serial", item, pair, report)
  assert exc.value.verdict == "FAIL"


def test_extract_physical_work_n1_pe_and_multi_vme_dense_steady(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  # 1) Legacy A -> N/A, Pure RVV -> pure_rvv_no_matrix_work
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

  # 2) N=1 B dense row via grade_n1_pe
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

  # 3) Multi-VME N=3 dense row via _original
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


def test_peak_section_rejects_cross_campaign_aliasing_and_records_dynamic_gaps(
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
  _write_json(peak_p / "case0/normal/manifest.json", {"nonce": "1" * 32})
  _write_json(peak_q / "case0/normal/manifest.json", {"nonce": "2" * 32})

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

  def fake_execute(ns: Any) -> dict[str, Any]:
    is_p = ns.out.name == "peak_p"
    return {
      "schema": "cn_cu_peak_diagnostics/v1",
      "batch": "a" * 32 if is_p else "b" * 32,
      "inputs_sha256": ns.inputs_sha256,
      "sessions": 4,
      "perf_verdict": "facts_only",
      "threshold_evaluated": False,
      "e3": "NOT_EVALUATED",
      "all_instances_reached": {"cu_peak_legacy_n3": not is_p, "cu_peak_tm12_n3": True},
      "cases": {
        "c0": {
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
  seen_inodes: set[tuple[int, int]] = set()
  seen_nonces: set[str] = set()
  res = grade.grade_peak_section(
    root, builds_dir, peak_pkgs, peak_cfg, tree, builds_meta, seen_inodes, seen_nonces
  )
  assert res["peak_p"]["peak_authorized"] is False
  assert res["peak_p"]["not_reached_count"] == 1
  assert res["peak_p"]["not_reached_cases"][0]["cadence_macs_per_edge"] == [512, 5]
  assert res["peak_p"]["cases"]["c0"]["theoretical_macs_per_edge"] == 128
  assert res["peak_q"]["peak_authorized"] is True
  assert res["peak_q"]["not_reached_count"] == 0
  assert res["peak_p"]["utilization_evaluated"] is False
  assert res["peak_q"]["utilization_evaluated"] is False

  # Policy mismatch (after_peer_input placed in peak_p) must fail.
  wrong_p = root / "peak_p_wrong.json"
  wrong_sha = _write_json(wrong_p, plan_q_doc)
  bad_policy_cfg = {
    "peak_p": {"dir": "peak_p", "inputs_path": "peak_p_wrong.json", "inputs_sha256": wrong_sha},
    "peak_q": peak_cfg["peak_q"],
  }
  with pytest.raises(CaptureError) as exc_pol:
    grade.grade_peak_section(root, builds_dir, peak_pkgs, bad_policy_cfg, tree, builds_meta, set(), set())
  assert exc_pol.value.verdict == "input_error"

  # Cross-campaign nonce reuse must fail.
  def aliased_execute(ns: Any) -> dict[str, Any]:
    out = fake_execute(ns)
    out["cases"]["c0"]["runs"]["normal"] = "1" * 32
    return out

  monkeypatch.setattr(peak_run, "execute", aliased_execute)
  with pytest.raises(CaptureError) as exc:
    grade.grade_peak_section(root, builds_dir, peak_pkgs, peak_cfg, tree, builds_meta, set(), set())
  assert exc.value.verdict == "input_error"

  # Tree mismatch must fail.
  with pytest.raises(CaptureError) as exc_tree:
    grade.grade_peak_section(root, builds_dir, peak_pkgs, peak_cfg, "f" * 64, builds_meta, set(), set())
  assert exc_tree.value.verdict == "input_error"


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


def test_functional_requirements_count_matches_prereg() -> None:
  doc, _ = plan.load_prereg()
  floor = functional.requirements()
  assert len(floor["rows"]) == 24
  assert len(floor["at"]) == 11
  assert doc["functional_matrix"]["rows"] == list(floor["rows"])
