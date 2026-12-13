"""Hermetic tests for T013 cu_validation_cases.py (prepare / run / grade)."""

from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

from hardware.coral_nexus.scripts.lib import cu_validation_cases as cvc

REPO_ROOT = Path(__file__).resolve().parents[4]
PREREG_PATH = REPO_ROOT / "hardware/coral_nexus/verification/matrix/cu_prereg.yaml"
FUNCTIONAL_PATH = REPO_ROOT / "hardware/coral_nexus/verification/matrix/cu_functional.yaml"


def _sha256(path: Path) -> str:
  return hashlib.sha256(path.read_bytes()).hexdigest()


def _assert_no_abs_paths(obj: Any) -> None:
  if isinstance(obj, dict):
    for k, v in obj.items():
      if k in {"path", "out", "run_dir", "package_root", "scenario_copy", "library"} and isinstance(v, str):
        assert not v.startswith("/"), f"absolute path in {k}: {v}"
      _assert_no_abs_paths(v)
  elif isinstance(obj, list):
    for item in obj:
      _assert_no_abs_paths(item)
  elif isinstance(obj, str):
    assert str(Path.home()) not in obj, f"home path leaked: {obj}"


def _make_synthetic_repo(root: Path) -> tuple[Path, Path]:
  """Create a minimal synthetic repo tree with 3 rows (legacy_run, cu_run, w6 terminal)."""
  req_doc = root / cvc.REQUIREMENTS_DOC
  req_doc.parent.mkdir(parents=True, exist_ok=True)
  req_doc.write_text("requirements\n", encoding="utf-8")

  perf_doc = root / cvc.LEGACY_PERF_CONTRACT
  perf_doc.parent.mkdir(parents=True, exist_ok=True)
  perf_doc.write_text("schema: perf/v1\n", encoding="utf-8")

  base_scen = root / "hardware/coral_nexus/verification/scenarios/matmul_dual_onetile.yaml"
  base_scen.parent.mkdir(parents=True, exist_ok=True)
  base_scen.write_text("schema: cn_vme_onetile/v1\npackage_root: old/pkg\n", encoding="utf-8")

  base_oracle = root / "hardware/coral_nexus/verification/scenarios/w5_matmul_dual.yaml"
  base_oracle.write_text("schema: oracle/v1\n", encoding="utf-8")

  configs = root / cvc.CONFIGS_DIR
  configs.mkdir(parents=True, exist_ok=True)
  for target in ("cs1_c2", "cu_c2_n1", "cu_c2_n4"):
    (configs / f"{target}.yaml").write_text(f"target: {target}\n", encoding="utf-8")

  scen_legacy = root / "hardware/coral_nexus/verification/scenarios/matmul_onetile.yaml"
  scen_legacy.write_text(
    "schema: cn_vme_onetile/v1\npackage_root: old/legacy\ncases: [matmul_kblock]\n",
    encoding="utf-8",
  )
  scen_cu = root / "hardware/coral_nexus/verification/scenarios/cu_fuse_onetile.yaml"
  scen_cu.write_text(
    "schema: cn_cu_onetile/v1\ncase: cu_fuse_matmul_relu\npackage_root: old/cu\n",
    encoding="utf-8",
  )
  scen_w6 = root / "hardware/coral_nexus/verification/scenarios/w6/q4_ctx0_cancel.yaml"
  scen_w6.parent.mkdir(parents=True, exist_ok=True)
  scen_w6.write_text(
    "case: Q4-ctx0\ninject:\n  plan: cu_quad_onetile.yaml\n  package_root: old/n4\n",
    encoding="utf-8",
  )

  bindings = root / "hardware/coral_nexus/kernels/bindings"
  bindings.mkdir(parents=True, exist_ok=True)
  (bindings / "matmul_kblock.yaml").write_text("kernel: matmul_kblock\n", encoding="utf-8")
  (bindings / "cu_fuse_matmul_relu.yaml").write_text("kernel: cu_fuse_matmul_relu\n", encoding="utf-8")
  (bindings / "cu_quad.yaml").write_text("kernel: cu_dual_chain\n", encoding="utf-8")

  prereg_doc = {
    "schema": "cn_cu_prereg/v1",
    "requirements_sha256": _sha256(req_doc),
    "legacy_perf_contract_sha256": _sha256(perf_doc),
    "approval": {
      "performance": "pending_independent_review",
      "required_before_candidate_measurement": [
        "signed_threshold_file_sha256",
        "workload_set_sha256",
        "approved_target_capabilities_sha256",
      ],
      "minimum_throughput_gain": None,
      "minimum_effective_mac_utilization": None,
      "maximum_short_tail_regression": None,
    },
    "variants": {
      "A": {"target": "cs1_c2"},
      "B": {"target": "cu_c2_n1"},
    },
    "base_run": {
      "scenario": "hardware/coral_nexus/verification/scenarios/matmul_dual_onetile.yaml",
      "scenario_sha256": _sha256(base_scen),
      "oracle": "hardware/coral_nexus/verification/scenarios/w5_matmul_dual.yaml",
      "oracle_sha256": _sha256(base_oracle),
      "config_sha256": _sha256(configs / "cs1_c2.yaml"),
    },
    "workloads": [{"id": "dense_steady"}, {"id": "short_tail"}],
  }
  prereg_path = root / "hardware/coral_nexus/verification/matrix/cu_prereg.yaml"
  prereg_path.parent.mkdir(parents=True, exist_ok=True)
  prereg_path.write_text(yaml.safe_dump(prereg_doc, sort_keys=False), encoding="utf-8")

  func_doc = {
    "schema": "cn_cu_functional/v1",
    "required_gates": ["B", "terminal"],
    "rows": [
      {
        "id": "legacy_matmul",
        "variant": "A",
        "gate": "A",
        "kind": "legacy_run",
        "target": "cs1_c2",
        "native_vme": True,
        "sealed_case": "matmul_kblock",
        "scenario": "hardware/coral_nexus/verification/scenarios/matmul_onetile.yaml",
        "packages": ["hardware/coral_nexus/kernels/bindings/matmul_kblock.yaml"],
        "at": ["AT-08"],
      },
      {
        "id": "fuse",
        "variant": "B",
        "gate": "B",
        "kind": "cu_run",
        "target": "cu_c2_n1",
        "scenario": "hardware/coral_nexus/verification/scenarios/cu_fuse_onetile.yaml",
        "packages": ["hardware/coral_nexus/kernels/bindings/cu_fuse_matmul_relu.yaml"],
        "at": ["AT-03", "AT-04"],
      },
      {
        "id": "q4_ctx0_cancel",
        "variant": "N4",
        "gate": "terminal",
        "kind": "cu_run",
        "target": "cu_c2_n4",
        "scenario": "hardware/coral_nexus/verification/scenarios/w6/q4_ctx0_cancel.yaml",
        "packages": ["hardware/coral_nexus/kernels/bindings/cu_quad.yaml"],
        "at": ["AT-07"],
      },
    ],
  }
  func_path = root / "hardware/coral_nexus/verification/matrix/cu_functional.yaml"
  func_path.write_text(yaml.safe_dump(func_doc, sort_keys=False), encoding="utf-8")
  return prereg_path, func_path


def test_prepare_real_repo_is_deterministic_and_relative(tmp_path: Path) -> None:
  out1 = tmp_path / "plan1"
  out2 = tmp_path / "plan2"
  assert cvc.main(["prepare", "--matrix", str(PREREG_PATH), "--out", str(out1)]) == 0
  assert cvc.main(["prepare", "--matrix", str(PREREG_PATH), "--out", str(out2)]) == 0

  raw1 = (out1 / "matrix.json").read_bytes()
  raw2 = (out2 / "matrix.json").read_bytes()
  assert raw1 == raw2

  plan = json.loads(raw1)
  assert plan["schema"] == "cn_cu_validation_plan/v1"
  assert len(plan["rows"]) == 18
  assert len(plan["builds"]) == 5
  assert plan["required_gates"] == ["B", "C", "N2", "N4", "terminal"]
  assert plan["performance"]["status"] == "refused"
  assert plan["performance"]["reason"] == "approval.performance is pending_independent_review"
  assert plan["performance"]["thresholds"] == "null"
  assert len(plan["performance"]["required"]) == 3
  all_five = ["dense_steady", "dual_contention", "fused", "rvv_steady", "short_tail"]
  assert plan["performance"]["workloads_without_formal_program"] == {
    "A": ["dense_steady", "fused", "rvv_steady"],
    "B": all_five,
    "C": all_five,
    "D": all_five,
    "pool_control": all_five,
  }
  cited_at = {a for r in plan["rows"] for a in r["at"]}
  assert [a for a in cvc.AT_ROWS if a not in cited_at] == ["AT-02a", "AT-02b", "AT-06"]
  # cu_dual_chain for N=3 and cu_quad for N=4 must have separate package roots
  pkg_outs = {p["out"] for p in plan["packages"]}
  assert "packages/cu_c2_n3/cu_dual_chain" in pkg_outs
  assert "packages/cu_c2_n4/cu_dual_chain" in pkg_outs
  _assert_no_abs_paths(plan)


def test_prepare_refuses_digest_drift(tmp_path: Path) -> None:
  root = tmp_path / "repo"
  prereg_path, func_path = _make_synthetic_repo(root)
  (root / cvc.REQUIREMENTS_DOC).write_text("tampered\n", encoding="utf-8")

  out = tmp_path / "plan"
  rc = cvc.main(
    [
      "prepare",
      "--matrix",
      str(prereg_path),
      "--functional",
      str(func_path),
      "--out",
      str(out),
      "--root",
      str(root),
    ]
  )
  assert rc == 3
  assert not out.exists()


def test_prepare_require_performance_exits_3_and_writes_nothing(tmp_path: Path) -> None:
  root = tmp_path / "repo"
  prereg_path, func_path = _make_synthetic_repo(root)
  out = tmp_path / "plan"
  rc = cvc.main(
    [
      "prepare",
      "--matrix",
      str(prereg_path),
      "--functional",
      str(func_path),
      "--out",
      str(out),
      "--root",
      str(root),
      "--require-performance",
    ]
  )
  assert rc == 3
  assert not out.exists()


def test_prepare_refuses_target_mismatch_and_non_empty_out(tmp_path: Path) -> None:
  root = tmp_path / "repo"
  prereg_path, func_path = _make_synthetic_repo(root)

  non_empty = tmp_path / "occupied"
  non_empty.mkdir()
  (non_empty / "keep.txt").write_text("x", encoding="utf-8")
  assert (
    cvc.main(
      [
        "prepare",
        "--matrix",
        str(prereg_path),
        "--functional",
        str(func_path),
        "--out",
        str(non_empty),
        "--root",
        str(root),
      ]
    )
    == 3
  )

  # Corrupt variant->target mapping
  func_doc = yaml.safe_load(func_path.read_text(encoding="utf-8"))
  func_doc["rows"][1]["target"] = "cs1_c2"
  func_path.write_text(yaml.safe_dump(func_doc, sort_keys=False), encoding="utf-8")
  out = tmp_path / "plan_bad"
  assert (
    cvc.main(
      [
        "prepare",
        "--matrix",
        str(prereg_path),
        "--functional",
        str(func_path),
        "--out",
        str(out),
        "--root",
        str(root),
      ]
    )
    == 3
  )
  assert not out.exists()


def test_run_and_grade_end_to_end(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
  root = tmp_path / "repo"
  prereg_path, func_path = _make_synthetic_repo(root)
  plan_dir = root / "out/plan"
  runs_dir = root / "out/runs"
  grade_dir = root / "out/grade"

  assert (
    cvc.main(
      [
        "prepare",
        "--matrix",
        str(prereg_path),
        "--functional",
        str(func_path),
        "--out",
        str(plan_dir),
        "--root",
        str(root),
      ]
    )
    == 0
  )

  # Refuses non-empty runs dir
  runs_dir.mkdir(parents=True)
  (runs_dir / "existing").write_text("x", encoding="utf-8")
  assert cvc.main(["run", "--plan", str(plan_dir), "--out", str(runs_dir), "--root", str(root)]) == 3
  (runs_dir / "existing").unlink()

  recorded_calls: list[tuple[list[str], dict[str, str]]] = []

  def fake_subprocess_run(
    argv: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
    capture_output: bool,
    text: bool,
    check: bool,
  ) -> subprocess.CompletedProcess[str]:
    recorded_calls.append((list(argv), dict(env)))
    subcmd = argv[1]
    out_idx = argv.index("--out") + 1
    out_path = cwd / argv[out_idx]
    out_path.mkdir(parents=True, exist_ok=True)
    if subcmd == "build":
      (out_path / "libcn_cosim.so").write_bytes(b"ELF-FAKE-" + out_path.name.encode())
    elif subcmd == "package":
      (out_path / "release.yaml").write_text("schema: release/v1\n", encoding="utf-8")
    elif subcmd == "cosim":
      if out_path.name == "legacy_matmul":
        case_dir = out_path / "matmul_kblock"
        case_dir.mkdir(parents=True, exist_ok=True)
        (case_dir / "run_end.json").write_text('{"verdict":"PASS"}\n', encoding="utf-8")
        (case_dir / "report.json").write_text('{"ok":true}\n', encoding="utf-8")
        (case_dir / "manifest.json").write_text('{"files":[]}\n', encoding="utf-8")
      else:
        (out_path / "run_end.json").write_text('{"verdict":"PASS"}\n', encoding="utf-8")
        (out_path / "report.json").write_text('{"ok":true}\n', encoding="utf-8")
        (out_path / "manifest.json").write_text('{"files":[]}\n', encoding="utf-8")
    return subprocess.CompletedProcess(argv, 0, "", "")

  monkeypatch.setattr(cvc.subprocess, "run", fake_subprocess_run)

  assert cvc.main(["run", "--plan", str(plan_dir), "--out", str(runs_dir), "--root", str(root)]) == 0

  # Verify CN_BUILD_VME_NATIVE=1 passed ONLY to cs1_c2 build
  build_calls = [(argv, env) for argv, env in recorded_calls if argv[1] == "build"]
  assert len(build_calls) == 3
  for argv, env in build_calls:
    cfg = argv[argv.index("--config") + 1]
    if cfg.endswith("cs1_c2.yaml"):
      assert env.get("CN_BUILD_VME_NATIVE") == "1"
    else:
      assert "CN_BUILD_VME_NATIVE" not in env

  # Verify scenario copies rewrote ONLY package_root
  orig_w6 = (root / "hardware/coral_nexus/verification/scenarios/w6/q4_ctx0_cancel.yaml").read_text(
    encoding="utf-8"
  )
  copy_w6 = (runs_dir / "scenarios/q4_ctx0_cancel.yaml").read_text(encoding="utf-8")
  assert copy_w6 == orig_w6.replace("  package_root: old/n4", "  package_root: out/runs/packages/cu_c2_n4")

  manifest = json.loads((runs_dir / "manifest.json").read_text(encoding="utf-8"))
  assert manifest["schema"] == "cn_cu_validation_runs/v1"
  assert len(manifest["rows"]) == 3
  for r in manifest["rows"]:
    assert set(r["digests"]) == {"run_end.json", "report.json", "manifest.json"}
  _assert_no_abs_paths(manifest)

  # Grade with monkeypatched cu_gates.evaluate
  captured_index: dict[str, Any] = {}

  def fake_eval(index_path: Path) -> tuple[dict[str, Any], dict[str, int]]:
    idx = json.loads(index_path.read_text(encoding="utf-8"))
    captured_index.update(idx)
    return (
      {
        "schema": "cn_cu_gates/v1",
        "verdict": "PASS",
        "missing": [],
        "errors": [],
        "rows": [
          {"id": "legacy_matmul", "verdict": "PASS", "grade": "N/A", "reasons": []},
          {"id": "fuse", "verdict": "PASS", "grade": "E2", "reasons": []},
          {"id": "q4_ctx0_cancel", "verdict": "PASS", "grade": "E2", "reasons": []},
        ],
      },
      {"PASS": 0, "FAIL": 1, "INCOMPLETE": 2, "input_error": 3},
    )

  monkeypatch.setattr(cvc, "_evaluate_gates", fake_eval)

  assert (
    cvc.main(["grade", "--plan", str(plan_dir), "--runs", str(runs_dir), "--out", str(grade_dir)])
    == 0
  )

  # Check index structure matches T012 B's index_rows
  assert captured_index["schema"] == "cn_cu_gates_inputs/v1"
  assert captured_index["required"] == ["B", "terminal"]
  by_id = {r["id"]: r for r in captured_index["rows"]}
  assert "library" not in by_id["legacy_matmul"]
  assert by_id["legacy_matmul"]["run"]["path"].endswith("runs/legacy_matmul/matmul_kblock")
  assert "library" in by_id["fuse"]
  assert by_id["fuse"]["library"]["path"].endswith("builds/cu_c2_n1/libcn_cosim.so")

  report = json.loads((grade_dir / "report.json").read_text(encoding="utf-8"))
  assert report["schema"] == "cn_cu_validation_grade/v1"
  assert report["verdict"] == "PASS"
  assert report["performance"]["status"] == "not_measured"
  assert report["denominators"]["rows"] == {
    "PASS": 3,
    "FAIL": 0,
    "INCOMPLETE": 0,
    "input_error": 0,
    "total": 3,
  }
  assert report["denominators"]["grades"] == {"E2": 2, "N/A": 1}
  assert set(report["at_rows"]) == {"AT-03", "AT-04", "AT-07", "AT-08"}
  assert report["at_rows"]["AT-08"]["verdict"] == "PASS"
  assert report["at_rows_without_functional_row"] == [
    a for a in cvc.AT_ROWS if a not in {"AT-03", "AT-04", "AT-07", "AT-08"}
  ]
  _assert_no_abs_paths(report)


def test_run_stops_on_failure_and_records_exit_code(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  root = tmp_path / "repo"
  prereg_path, func_path = _make_synthetic_repo(root)
  plan_dir = root / "out/plan"
  runs_dir = root / "out/runs"
  assert (
    cvc.main(
      [
        "prepare",
        "--matrix",
        str(prereg_path),
        "--functional",
        str(func_path),
        "--out",
        str(plan_dir),
        "--root",
        str(root),
      ]
    )
    == 0
  )

  calls = 0

  def fail_first_build(
    argv: list[str], **_kwargs: Any
  ) -> subprocess.CompletedProcess[str]:
    nonlocal calls
    calls += 1
    return subprocess.CompletedProcess(argv, 7, "", "boom")

  monkeypatch.setattr(cvc.subprocess, "run", fail_first_build)

  rc = cvc.main(["run", "--plan", str(plan_dir), "--out", str(runs_dir), "--root", str(root)])
  assert rc == 7
  assert calls == 1
  manifest = json.loads((runs_dir / "manifest.json").read_text(encoding="utf-8"))
  assert manifest["exit_code"] == 7
  assert len(manifest["builds"]) == 1
  assert manifest["packages"] == []
  assert manifest["rows"] == []

  # Grading a stopped run must emit report.json with INCOMPLETE (exit 2) and full denominators
  grade_dir = root / "out/grade"
  grade_rc = cvc.main(
    ["grade", "--plan", str(plan_dir), "--runs", str(runs_dir), "--out", str(grade_dir)]
  )
  assert grade_rc == 2
  report = json.loads((grade_dir / "report.json").read_text(encoding="utf-8"))
  assert report["verdict"] == "INCOMPLETE"
  assert report["denominators"]["rows"] == {
    "PASS": 0,
    "FAIL": 0,
    "INCOMPLETE": 3,
    "input_error": 0,
    "total": 3,
  }
  assert report["at_rows_without_functional_row"] == [
    a for a in cvc.AT_ROWS if a not in {"AT-03", "AT-04", "AT-07", "AT-08"}
  ]


def test_prepare_refuses_legacy_base_wrong_scenario_and_bad_workload_or_at(tmp_path: Path) -> None:
  root = tmp_path / "repo"
  prereg_path, func_path = _make_synthetic_repo(root)

  # 1. legacy_base_* pointing at a different scenario than base_run.scenario
  func_doc = yaml.safe_load(func_path.read_text(encoding="utf-8"))
  func_doc["rows"][0]["id"] = "legacy_base_ctx0"
  func_doc["rows"][0]["scenario"] = "hardware/coral_nexus/verification/scenarios/matmul_onetile.yaml"
  func_path.write_text(yaml.safe_dump(func_doc, sort_keys=False), encoding="utf-8")
  out1 = tmp_path / "plan1"
  assert (
    cvc.main(
      [
        "prepare",
        "--matrix",
        str(prereg_path),
        "--functional",
        str(func_path),
        "--out",
        str(out1),
        "--root",
        str(root),
      ]
    )
    == 3
  )
  assert not out1.exists()

  # 2. Unregistered workload id
  func_doc["rows"][0]["scenario"] = "hardware/coral_nexus/verification/scenarios/matmul_dual_onetile.yaml"
  func_doc["rows"][0]["workload"] = "nonexistent_workload"
  func_path.write_text(yaml.safe_dump(func_doc, sort_keys=False), encoding="utf-8")
  out2 = tmp_path / "plan2"
  assert (
    cvc.main(
      [
        "prepare",
        "--matrix",
        str(prereg_path),
        "--functional",
        str(func_path),
        "--out",
        str(out2),
        "--root",
        str(root),
      ]
    )
    == 3
  )
  assert not out2.exists()

  # 3. Unknown AT row id
  del func_doc["rows"][0]["workload"]
  func_doc["rows"][0]["at"] = ["AT-99"]
  func_path.write_text(yaml.safe_dump(func_doc, sort_keys=False), encoding="utf-8")
  out3 = tmp_path / "plan3"
  assert (
    cvc.main(
      [
        "prepare",
        "--matrix",
        str(prereg_path),
        "--functional",
        str(func_path),
        "--out",
        str(out3),
        "--root",
        str(root),
      ]
    )
    == 3
  )
  assert not out3.exists()
