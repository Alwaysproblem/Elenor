"""Hermetic v1 batch boundary and W7 v2 measurement contracts."""

from __future__ import annotations

import hashlib
import json
import subprocess
from dataclasses import replace
from fractions import Fraction
from math import prod
from pathlib import Path
from typing import Any

import pytest
import yaml

from hardware.coral_nexus.scripts.lib import cu_validation_cases as cvc
from hardware.coral_nexus.verification.contracts import (
  cu_perf_observation_v2 as obs,
  cu_perf_windows_v2 as win,
  cu_perf_work_v2 as work,
)
from hardware.coral_nexus.verification.contracts.cu_perf_observation_v1 import ObservationError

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
    "schema: cn_vme_onetile/v1\npackage_root: old/legacy\ncases: [matmul_kblock]\n", encoding="utf-8"
  )
  scen_cu = root / "hardware/coral_nexus/verification/scenarios/cu_fuse_onetile.yaml"
  scen_cu.write_text(
    "schema: cn_cu_onetile/v1\ncase: cu_fuse_matmul_relu\npackage_root: old/cu\n", encoding="utf-8"
  )
  scen_w6 = root / "hardware/coral_nexus/verification/scenarios/w6/q4_ctx0_cancel.yaml"
  scen_w6.parent.mkdir(parents=True, exist_ok=True)
  scen_w6.write_text(
    "case: Q4-ctx0\ninject:\n  plan: cu_quad_onetile.yaml\n  package_root: old/n4\n", encoding="utf-8"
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
    "variants": {"A": {"target": "cs1_c2"}, "B": {"target": "cu_c2_n1"}},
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


@pytest.mark.parametrize("claim", ["self_approval", "duplicate_approval", "n4_as_n1", "quoted_false"])
def test_prepare_refuses_untrusted_authority(tmp_path: Path, claim: str) -> None:
  root = tmp_path / "repo"
  prereg, functional = _make_synthetic_repo(root)
  out = tmp_path / "plan"
  args = ["prepare", "--matrix", str(prereg), "--out", str(out), "--root", str(root)]
  if claim == "self_approval":
    doc = yaml.safe_load(prereg.read_bytes())
    doc["approval"].update(
      performance="approved",
      required_before_candidate_measurement=[],
      minimum_throughput_gain=1,
      minimum_effective_mac_utilization=1,
      maximum_short_tail_regression=1,
    )
    prereg.write_text(yaml.safe_dump(doc))
    args.append("--require-performance")
  elif claim == "duplicate_approval":
    prereg.write_text(prereg.read_text().replace("approval:", "approval: {}\napproval:"))
  else:
    doc = yaml.safe_load(functional.read_bytes())
    if claim == "n4_as_n1":
      doc["rows"][-1]["target"] = "cu_c2_n1"
    else:
      doc["rows"][1]["native_vme"] = "false"
    functional.write_text(yaml.safe_dump(doc))
  assert cvc.main(args) == 3
  assert not out.exists()


def test_prepare_rejects_subset_even_with_valid_remaining_inputs(tmp_path: Path) -> None:
  root = tmp_path / "repo"
  prereg, functional = _make_synthetic_repo(root)
  subset = root / "subset.yaml"
  doc = yaml.safe_load(functional.read_bytes())
  doc["rows"] = doc["rows"][:1]
  doc["required_gates"] = ["A"]
  subset.write_text(yaml.safe_dump(doc))
  out = tmp_path / "plan"
  args = ["prepare", "--matrix", str(prereg), "--root", str(root), "--out", str(out)]
  assert cvc.main([*args, "--functional", str(subset)]) == 3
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


Batch = tuple[Path, Path, Path, list[tuple[list[str], dict[str, str]]]]


@pytest.fixture
def completed_batch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Batch:
  root = tmp_path / "repo"
  prereg_path, func_path = _make_synthetic_repo(root)
  plan_dir = root / "out/plan"
  runs_dir = root / "out/runs"
  # A setting left in the invoking shell must not change a CU build or leak to cosim.
  monkeypatch.setenv("CN_BUILD_VME_NATIVE", "1")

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

  # Reject reuse before submitting any command.
  runs_dir.mkdir(parents=True)
  sentinel = runs_dir / "existing"
  sentinel.write_text("keep")
  assert cvc.main(["run", "--plan", str(plan_dir), "--out", str(runs_dir), "--root", str(root)]) == 3
  assert sentinel.read_text() == "keep"
  sentinel.unlink()

  recorded_calls: list[tuple[list[str], dict[str, str]]] = []

  def fake_subprocess_run(
    argv: list[str], *, cwd: Path, env: dict[str, str], capture_output: bool, text: bool, check: bool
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
      legacy = out_path.name == "legacy_matmul"
      case_dir = out_path / "matmul_kblock" if legacy else out_path
      case_dir.mkdir(parents=True, exist_ok=True)
      metadata = {
        "case": "matmul_kblock" if legacy else out_path.name,
        "config_sha256": _sha256(cwd / argv[argv.index("--config") + 1]),
        "library_sha256": _sha256(cwd / argv[argv.index("--library") + 1]),
        "scenario_sha256": _sha256(cwd / argv[argv.index("--scenario") + 1]),
      }
      (case_dir / "manifest.json").write_text(json.dumps(metadata))
      (case_dir / "report.json").write_text('{"verdict":"PASS"}\n')
      seal = {
        "verdict": "PASS",
        "report_sha256": _sha256(case_dir / "report.json"),
        "manifest_sha256": _sha256(case_dir / "manifest.json"),
      }
      (case_dir / "run_end.json").write_text(json.dumps(seal))
    return subprocess.CompletedProcess(argv, 0, "", "")

  monkeypatch.setattr(cvc.subprocess, "run", fake_subprocess_run)

  assert cvc.main(["run", "--plan", str(plan_dir), "--out", str(runs_dir), "--root", str(root)]) == 0

  # Hold the inner numerical gate green. A parent-manifest rejection must not be the
  # accidental result of attempting hardware replay with these synthetic files.
  def fake_eval(index_path: Path) -> tuple[dict[str, Any], dict[str, int]]:
    return (
      {
        "schema": "cn_cu_gates/v1",
        "verdict": "PASS",
        "missing": [],
        "errors": [],
        "rows": [
          {"id": row["id"], "verdict": "PASS", "grade": "N/A" if row["kind"] == "legacy_run" else "E2"}
          for row in json.loads(index_path.read_bytes())["rows"]
        ],
      },
      {"PASS": 0, "FAIL": 1, "INCOMPLETE": 2, "input_error": 3},
    )

  monkeypatch.setattr(cvc, "_evaluate_gates", fake_eval)
  return root, plan_dir, runs_dir, recorded_calls


def test_run_and_grade_end_to_end(completed_batch: Batch) -> None:
  root, plan_dir, runs_dir, recorded_calls = completed_batch
  grade_dir = root / "out/grade"

  # Verify CN_BUILD_VME_NATIVE=1 passed ONLY to cs1_c2 build
  build_calls = [(argv, env) for argv, env in recorded_calls if argv[1] == "build"]
  assert len(build_calls) == 3
  for argv, env in build_calls:
    cfg = argv[argv.index("--config") + 1]
    if cfg.endswith("cs1_c2.yaml"):
      assert env.get("CN_BUILD_VME_NATIVE") == "1"
    else:
      assert "CN_BUILD_VME_NATIVE" not in env
  assert all("CN_BUILD_VME_NATIVE" not in env for argv, env in recorded_calls if argv[1] != "build")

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

  assert (
    cvc.main(
      [
        "grade",
        "--plan",
        str(plan_dir),
        "--runs",
        str(runs_dir),
        "--out",
        str(grade_dir),
        "--root",
        str(root),
      ]
    )
    == 0
  )
  captured_index = json.loads((grade_dir / "index.json").read_bytes())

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


@pytest.mark.parametrize(
  "mutation", ["drop_row", "at", "gates", "build", "binding", "performance", "boolean", "missing_ref"]
)
def test_run_and_grade_rederive_the_whole_plan(completed_batch: Batch, mutation: str) -> None:
  root, plan_dir, runs, calls = completed_batch
  matrix = plan_dir / "matrix.json"
  plan = json.loads(matrix.read_bytes())
  if mutation == "drop_row":
    plan["rows"].pop()
  elif mutation == "at":
    plan["rows"][0]["at"] = ["AT-06"]
  elif mutation == "gates":
    plan["required_gates"].clear()
  elif mutation == "build":
    plan["builds"][0]["native_vme"] = False
  elif mutation == "binding":
    plan["rows"][1]["bindings"] = plan["rows"][0]["bindings"]
  elif mutation == "boolean":
    plan["builds"][0]["native_vme"] = 1
  elif mutation == "missing_ref":
    plan["functional"]["path"] = "unrecorded.yaml"
  else:
    plan["performance"]["status"] = "approved"
  matrix.write_text(json.dumps(plan))
  manifest = runs / "manifest.json"
  recorded = json.loads(manifest.read_bytes())
  recorded["plan"]["sha256"] = _sha256(matrix)
  if mutation == "drop_row":
    recorded["rows"].pop()
  manifest.write_text(json.dumps(recorded))

  args = ["--plan", str(matrix), "--root", str(root)]
  calls.clear()
  assert cvc.main(["run", *args, "--out", str(root / "new-run")]) == 3
  assert not calls
  assert cvc.main(["grade", *args, "--runs", str(runs), "--out", str(root / "grade")]) == 3


@pytest.mark.parametrize(
  "mutation",
  [
    "stale_plan",
    "duplicate_row",
    "missing_row",
    "missing_build",
    "missing_package",
    "missing_digest",
    "wrong_digest",
    "failed_command",
    "foreign_args",
    "scenario_rewritten",
    "wrong_legacy_mode",
    "legacy_library",
    "different_attempt",
    "duplicate_key",
  ],
)
def test_grade_rejects_broken_chain_of_custody(completed_batch: Batch, mutation: str) -> None:
  root, plan, runs, _ = completed_batch
  manifest = runs / "manifest.json"
  doc = json.loads(manifest.read_bytes())
  row = doc["rows"][0]
  if mutation == "stale_plan":
    doc["plan"]["sha256"] = _sha256(manifest)
  elif mutation == "duplicate_row":
    doc["rows"].append(row)
  elif mutation == "missing_row":
    doc["rows"].pop()
  elif mutation == "missing_build":
    doc["builds"].pop()
  elif mutation == "missing_package":
    doc["packages"].pop()
  elif mutation == "missing_digest":
    del row["digests"]["run_end.json"]
  elif mutation == "wrong_digest":
    row["digests"]["report.json"] = row["digests"]["manifest.json"]
  elif mutation == "failed_command":
    row["exit_code"] = 1
  elif mutation == "foreign_args":
    row["argv"][-1] = doc["rows"][1]["argv"][-1]
  elif mutation == "legacy_library":
    (runs / doc["builds"][0]["out"] / "libcn_cosim.so").write_bytes(b"different library")
  elif mutation == "different_attempt":
    # All command lines still agree with each other; only the batch directory is different.
    runs = runs.rename(runs.with_name("another-attempt"))
    manifest = runs / "manifest.json"
  elif mutation == "scenario_rewritten":
    scenario = runs / row["scenario_copy"]["path"]
    scenario.write_text(scenario.read_text().replace("matmul_kblock", "matmul_kblock_tail"))
    row["scenario_copy"]["sha256"] = _sha256(scenario)
  elif mutation == "wrong_legacy_mode":
    folder = runs / row["run_dir"] / "matmul_kblock"
    meta = folder / "manifest.json"
    meta.write_text(json.dumps({**json.loads(meta.read_bytes()), "case": "matmul_kblock_tail"}))
    seal = folder / "run_end.json"
    seal.write_text(json.dumps({**json.loads(seal.read_bytes()), "manifest_sha256": _sha256(meta)}))
    row["digests"].update({"manifest.json": _sha256(meta), "run_end.json": _sha256(seal)})
  text = json.dumps(doc)
  if mutation == "duplicate_key":
    text = '{"exit_code": 1,' + text[1:]
  manifest.write_text(text)
  out = root / "grade"
  args = ["--plan", str(plan), "--runs", str(runs), "--out", str(out), "--root", str(root)]
  assert cvc.main(["grade", *args]) == 3
  if (out / "report.json").exists():
    assert json.loads((out / "report.json").read_bytes())["verdict"] == "input_error"


@pytest.mark.parametrize(("rc", "reason"), [(1, "FAIL"), (2, "INCOMPLETE"), (3, "input_error")])
@pytest.mark.parametrize("has_subcase_seal", [False, True])
def test_stopped_cosim_does_not_admit_stale_successes(
  completed_batch: Batch, rc: int, reason: str, has_subcase_seal: bool
) -> None:
  root, plan, runs, _ = completed_batch
  manifest = runs / "manifest.json"
  doc = json.loads(manifest.read_bytes())
  # The first row finished. The second stopped; the third was never submitted.
  # Stale files exist at both destinations and the inner gate would accept either one.
  doc["rows"].pop()
  doc["exit_code"] = doc["rows"][-1]["exit_code"] = rc
  if not has_subcase_seal:
    doc["rows"][-1]["digests"] = {}
  manifest.write_text(json.dumps(doc))
  out = root / "grade"
  args = ["--plan", str(plan), "--runs", str(runs), "--out", str(out), "--root", str(root)]
  assert cvc.main(["grade", *args]) == rc
  report = json.loads((out / "report.json").read_bytes())
  assert report["verdict"] == reason
  assert [r["verdict"] for r in report["gate"]["rows"]] == ["PASS"]
  assert [(r["id"], r["verdict"]) for r in report["ungraded_rows"]] == [
    ("fuse", reason),
    ("q4_ctx0_cancel", "INCOMPLETE"),
  ]
  assert report["at_rows"]["AT-03"]["verdict"] == reason
  assert report["denominators"]["rows"]["total"] == 3
  assert report["at_rows"]["AT-07"]["verdict"] == "INCOMPLETE"
  assert [r["id"] for r in json.loads((out / "index.json").read_bytes())["rows"]] == ["legacy_matmul"]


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

  def fail_first_build(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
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
    [
      "grade",
      "--plan",
      str(plan_dir),
      "--runs",
      str(runs_dir),
      "--out",
      str(grade_dir),
      "--root",
      str(root),
    ]
  )
  assert grade_rc == 2
  report = json.loads((grade_dir / "report.json").read_text(encoding="utf-8"))
  assert report["verdict"] == "INCOMPLETE"
  assert json.loads((grade_dir / "index.json").read_bytes())["rows"] == []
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


# V2 is a measurement protocol, not an upgrade of the v1 gate or a source of approvals.
_BATCH = "a" * 32
_REG = "b" * 64
_SAME = obs.ComparisonRow("c" * 64, 4096)


def test_v2_observation_is_not_a_v1_registration(tmp_path: Path) -> None:
  out = tmp_path / "plan"
  assert (
    cvc.main(["prepare", "--matrix", str(obs.CONTRACT), "--out", str(out), "--require-performance"]) == 3
  )
  assert not out.exists()
  old = yaml.safe_load(PREREG_PATH.read_bytes())
  policy = obs.load()
  assert policy["authority"]["unapproved"] == {"perf_verdict": "facts_only", "e3": "NOT_EVALUATED"}
  assert set(policy["workloads"]) == {w["id"] for w in old["workloads"]}
  assert set(policy["structure"]["ablation"]) == set(old["controls"]["fixed_instance_count_ablations"])
  for item in old["workloads"]:
    w = policy["workloads"][item["id"]]
    if "m" in item:
      assert w["shape_mnk"] == [item[axis] for axis in ("m", "n", "k")]
      assert prod(w["shape_mnk"]) * item.get("output_blocks", 1) == w["useful_macs"]
    elif item["id"] == "rvv_steady":
      assert w["useful_elements_per_context"] == item["elements"]
    else:
      assert w["useful_macs_per_role"] == prod(old["base_run"]["shape_mnk"])


def test_v2_signature_subject_includes_every_artifact_not_caller_approval() -> None:
  pins = {k: hashlib.sha256(k.encode()).hexdigest() for k in obs.load()["registration"]["artifacts"]}
  original = obs.subject_sha256(pins)
  assert obs.subject_sha256(dict(reversed(pins.items()))) == original
  for k in pins:
    assert obs.subject_sha256(pins | {k: "3" * 64}) != original
    with pytest.raises(ObservationError, match="artifact set"):
      obs.subject_sha256({name: v for name, v in pins.items() if name != k})
  for changed in ({"approval": "approved"}, {"external_basis": "0" * 64}, {"threshold_file": "unsigned"}):
    with pytest.raises(ObservationError, match="input_error"):
      obs.subject_sha256(pins | changed)


@pytest.mark.parametrize("invalid", [None, 0, 1.5, "approved", [0, 1], [True, 3], [1, 0], [1, -2], [2, 4]])
def test_v2_bounds_are_not_defaults_or_rounded_floats(invalid: object) -> None:
  with pytest.raises(ObservationError, match="positive reduced"):
    obs.threshold("minimum_throughput_gain", invalid)
  with pytest.raises(ObservationError, match="peak"):
    obs.threshold("minimum_effective_mac_utilization", [2, 1])
  assert obs.threshold("maximum_short_tail_regression", [1, 13]) == Fraction(1, 13)


def _trial_rows() -> list[obs.Sample]:
  records: list[obs.Sample] = []
  # Pairwise medians would give 1, but the ratio of these medians is 3/2.
  for row, times, queue in (("C", (20, 30, 80), 0), ("D", (20, 40, 10), 13)):
    for temperature, extra in (("cold", 100), ("warm", 0)):
      for i, edges in enumerate(times, start=1):
        tag = 2 * len(records)
        records.append(
          obs.Sample(
            _BATCH,
            _REG,
            row,
            temperature,
            i,
            f"{tag + 1:032x}",
            f"{tag + 2:032x}",
            _SAME,
            edges + extra,
            edges + extra + queue,
            "PASS",
          )
        )
  return records


def test_v2_ratio_of_medians_cannot_hide_a_queue_regression() -> None:
  records = _trial_rows()
  cells = obs.summarize(_BATCH, _REG, {"C": _SAME, "D": _SAME}, reversed(records))
  c, d = cells["C", "warm"], cells["D", "warm"]
  assert d.samples == tuple(records[-3:])
  assert d.throughput == Fraction(4096, 20)
  assert obs.compare(c, d) == obs.Change(Fraction(1, 2), Fraction(-1, 3), Fraction(1, 10))
  assert obs.compare(cells["C", "cold"], cells["D", "cold"]).throughput_gain == Fraction(1, 12)
  with pytest.raises(ObservationError, match="unmatched"):
    obs.compare(c, cells["D", "cold"])
  with pytest.raises(ObservationError, match="unmatched"):
    obs.compare(c, c)


@pytest.mark.parametrize(
  "fault",
  [
    "missing",
    "duplicate",
    "repeat_boolean",
    "batch",
    "seal",
    "paired_reuse",
    "reuse_other_row",
    "controls",
    "extra_work",
    "queue",
    "bool_edges",
    "wrong_temp",
    "different_row",
    "failed",
    "unrun",
    "mixed_failure",
  ],
)
def test_v2_refuses_selection_and_cross_run_splices(fault: str) -> None:
  records = _trial_rows()
  initial = records[0]
  changes: dict[str, dict[str, Any]] = {
    "duplicate": {"repetition": 2},
    "repeat_boolean": {"repetition": True},
    "batch": {"batch": "4" * 32},
    "seal": {"registration_sha256": "d" * 64},
    "paired_reuse": {"passive_run": initial.normal_run},
    "reuse_other_row": {"passive_run": records[-1].normal_run},
    "controls": {"observed": replace(_SAME, controls_sha256="d" * 64)},
    "extra_work": {"observed": replace(_SAME, work=8192)},
    "queue": {"enqueue_through_ack": initial.edges - 1},
    "bool_edges": {"edges": True},
    "wrong_temp": {"temperature": "warm"},
    "different_row": {"row": "D2"},
    "failed": {"functional": "FAIL"},
    "unrun": {"functional": "INCOMPLETE"},
  }
  if fault == "missing":
    records.pop()
  elif fault == "mixed_failure":
    records[0] = replace(initial, functional="INCOMPLETE")
    records[-1] = replace(records[-1], functional="FAIL")
  else:
    records[0] = replace(initial, **changes[fault])
  expected = {"missing": "INCOMPLETE", "failed": "FAIL", "unrun": "INCOMPLETE", "mixed_failure": "FAIL"}
  with pytest.raises(ObservationError) as exc:
    obs.summarize(_BATCH, _REG, {"C": _SAME, "D": _SAME}, records)
  assert exc.value.code == expected.get(fault, "input_error")


_PROGRAM = win.Program(1, 2, bytes.fromhex("ab" * 32), 0, 7)


def _owner(i: int) -> win.Owner:
  return win.Owner("session", (7, 9, i, i, 1), i % 2, i // 2)


def _output(i: int) -> win.Output:
  return win.Output(i, win.Binding(_owner(i), 3, 1, f"Y{i}"), 0, 64)


def _tasks() -> tuple[win.Admission, ...]:
  return tuple(
    win.Admission(_owner(i), _PROGRAM, e - 2, e, e + 1, "hit", 5) for i, e in enumerate((10, 15, 40, 50))
  )


def _acks() -> tuple[win.Ack, ...]:
  return tuple(win.Ack(_output(i).binding, i, 0, 0, 64, e) for i, e in enumerate((31, 33, 57, 63)))


def _roster39() -> tuple[tuple[win.Owner, win.Program], ...]:
  return tuple((_owner(i), _PROGRAM) for i in range(4))


def test_v2_steady_uses_all_registered_interior_blocks_not_aggregate_hits() -> None:
  installs = (win.Install("session", _PROGRAM, 1, 5, 5),)
  starts = tuple(win.BlockStart(i, _owner(i), e) for i, e in enumerate((14, 19, 44, 55)))
  outputs = tuple(map(_output, range(4)))
  observed = win.derive_windows(
    "warm", _roster39(), outputs, _tasks(), installs, _acks()[::-1], win.Steady(1, 1, starts)
  )
  assert observed.batch == win.Span(10, 63) and observed.batch.edges == 54
  assert observed.tasks[_owner(0)] == win.Span(10, 31)
  assert observed.queue[_owner(2)] == 2
  assert observed.interior == (1, 2) and observed.steady == win.Span(19, 57)
  assert observed.blocks[2] == win.Span(44, 57)
  with pytest.raises(ObservationError, match="INCOMPLETE"):
    win.derive_windows(
      "warm", _roster39(), outputs, _tasks(), installs, _acks(), win.Steady(1, 1, starts[1:])
    )
  # An interior task triggered an install. Even a start recorded after READY
  # must not turn the task itself into a warm hit by trimming the cold miss.
  p2 = replace(_PROGRAM, program_id=2, slot=4096)
  cold = (win.Install("session", _PROGRAM, 12, 13, 5), win.Install("session", p2, 18, 22, 6))
  tasks = list(_tasks())
  tasks[0] = replace(tasks[0], kind="install")
  tasks[1] = replace(tasks[1], program=p2, local_handle=6, kind="install")
  roster = tuple((t.owner, t.program) for t in tasks)
  assert win.derive_windows("cold", roster, outputs, tuple(tasks), cold, _acks()).batch == observed.batch
  with pytest.raises(ObservationError, match="misordered block start"):
    win.derive_windows("cold", roster, outputs, tuple(tasks), cold, _acks(), win.Steady(1, 1, starts))
  legal = (starts[0], replace(starts[1], edge=23), *starts[2:])
  with pytest.raises(ObservationError, match="steady"):
    win.derive_windows("cold", roster, outputs, tuple(tasks), cold, _acks(), win.Steady(1, 1, legal))
  with pytest.raises(ObservationError, match="warm"):
    win.derive_windows("warm", roster, outputs, tuple(tasks), cold, _acks())


def test_v2_same_session_slot_reuse_and_actual_l2_visibility() -> None:
  left, right = _owner(0), _owner(2)
  p2 = replace(_PROGRAM, program_id=3, package_hash=bytes.fromhex("cd" * 32))
  installs = (win.Install("session", _PROGRAM, 14, 18, 6, 32), win.Install("session", p2, 43, 51, 8))
  tasks = (
    win.Admission(left, _PROGRAM, 7, 10, 13, "install", 6),
    win.Admission(right, p2, 34, 40, 41, "install", 8),
  )
  inter = replace(_output(0), final=False)
  outputs = (inter, replace(_output(2), size=24), replace(_output(2), block=3, offset=24, size=40))
  acks = (
    win.Ack(inter.binding, 1, 0, 0, 64, 31),
    win.Ack(outputs[1].binding, 2, 1, 32, 32, 56),
    win.Ack(outputs[1].binding, 2, 0, 0, 32, 60),
  )
  roster = ((left, _PROGRAM), (right, p2))
  windows = win.derive_windows("cold", roster, outputs, tasks, installs, acks)
  assert windows.batch == win.Span(10, 60) and windows.batch.edges == 51
  assert windows.tasks[right] == win.Span(40, 60)
  assert windows.queue == {left: 3, right: 6}
  with pytest.raises(ObservationError, match="slot reuse"):
    win.derive_windows(
      "cold", roster, outputs, tasks, (replace(installs[0], invalidated=None), installs[1]), acks
    )
  with pytest.raises(ObservationError, match="evicted"):
    win.derive_windows(
      "cold", roster, outputs, tasks, (replace(installs[0], invalidated=30), installs[1]), acks
    )


@pytest.mark.parametrize(
  ("fault", "code"),
  [
    ("session", "input_error"),
    ("epoch", "input_error"),
    ("handle", "input_error"),
    ("ready", "FAIL"),
    ("evicted", "FAIL"),
    ("cold_hit", "FAIL"),
    ("missing", "INCOMPLETE"),
    ("overflow", "INCOMPLETE"),
    ("gap", "INCOMPLETE"),
    ("duplicate", "FAIL"),
    ("wrong_generation", "input_error"),
    ("overlap", "FAIL"),
    ("alias", "FAIL"),
    ("issued_early", "FAIL"),
    ("bool_edge", "input_error"),
  ],
)
def test_v2_rejects_wrong_residency_and_misattributed_acks(fault: str, code: str) -> None:
  image = win.Install("session", _PROGRAM, 1, 5, 5)
  outputs = list(map(_output, range(4)))
  acks, tasks = list(_acks()), list(_tasks())
  if fault == "session":
    image = replace(image, session="fresh")
  elif fault == "epoch":
    image = replace(image, program=replace(_PROGRAM, epoch=8))
  elif fault == "handle":
    tasks[0] = replace(tasks[0], local_handle=4)
  elif fault == "ready":
    image = replace(image, ready=10)
  elif fault == "evicted":
    image = replace(image, invalidated=62)
  elif fault == "missing":
    acks.pop()
  elif fault == "overflow":
    acks[3] = replace(acks[3], edge=1 << 32)
  elif fault == "gap":
    acks[0] = replace(acks[0], offset=1, size=63)
  elif fault == "duplicate":
    acks[0] = replace(acks[0], txn_id=1)
  elif fault == "wrong_generation":
    acks[0] = replace(acks[0], binding=replace(acks[0].binding, generation=0))
  elif fault == "overlap":
    acks.append(replace(acks[0], txn_id=55))
  elif fault == "alias":
    outputs[1] = replace(outputs[1], binding=replace(outputs[1].binding, backing_id="Y0"))
  elif fault == "issued_early":
    acks[0] = replace(acks[0], edge=11)
  elif fault == "bool_edge":
    acks[0] = replace(acks[0], edge=True)
  with pytest.raises(ObservationError) as exc:
    win.derive_windows(
      "cold" if fault == "cold_hit" else "warm",
      _roster39(),
      tuple(outputs),
      tuple(tasks),
      (image,),
      tuple(acks),
    )
  assert exc.value.code == code


# Exhaust the byte strobes directly from logical cell coordinates; do not call
# the implementation's expected-mask or launch helpers to generate witnesses.
def _pe_window(
  run: str,
  instance: int,
  *,
  tm: int = 16,
  tk: int = 2,
  cols: int = 16,
  steps: int = 2,
  gap: int = 0,
  last_tn: int | None = None,
  n: int = 3,
) -> work.Window:
  mode = "BF16-TAIL" if tm == 12 else f"BF16-MAC-TK{tk}"
  cfg = yaml.safe_load((REPO_ROOT / f"hardware/coral_nexus/configs/cu_c2_n{n}.yaml").read_bytes())
  target = work.Target(cfg["name"], mode, "2" * 64, n, cfg["capabilities_sha256"])
  route = work.Route((0, 1, 3, 0, 0, 1, 3, 1), 7, 0, 2, instance, 1)
  parents = tuple((i + 11, tk * i) for i in range(steps))
  block = work.Block(route, tm, cols, steps * tk, parents, last_tn)
  events = []
  for step, (seq, _) in enumerate(parents):
    masks: dict[tuple[int, int], int] = {}
    for row in range(tm):
      for col in range(last_tn if last_tn is not None and step == steps - 1 else cols):
        key = row // 8 * 2 + col // 8, row % 8 // 2
        start = 32 * (row % 2) + 4 * (col % 8)
        for byte in range(2 * tk):
          masks[key] = masks.get(key, 0) | 1 << (start + byte)
    for (quad, strip), mask in masks.items():
      edge = 10 + (4 + gap) * step + strip + quad // 2 + quad % 2
      events.append(work.Fire(run, edge, route, seq, quad, strip, mask, mask.bit_count() // 2))
  events.sort(key=lambda e: e.edge)
  return work.Window(target, run, 10, events[-1].edge, (block,), tuple(events))


def test_v2_mac_denominator_includes_idle_instances_and_excludes_padding() -> None:
  observed = _pe_window("tail", 1, tm=12, tk=1, cols=11, steps=5, gap=2)
  calibration = tuple(_pe_window(f"sat{i}", i, tm=12, tk=1) for i in range(3))
  report = work.measure_work(observed, calibration)
  assert report.by_instance == (0, 660, 0)
  assert report.edges == 29 and report.macs_per_edge == Fraction(660, 29)
  assert report.peak_per_instance == 48 and report.total_peak == 144
  assert report.utilization == Fraction(660, 29 * 144)
  # A masked final TK2 is not the same work as applying TN=12 to the whole chain.
  assert work.count_work(_pe_window("masked", 0, steps=16, last_tn=12)) == (8064, 0, 0)
  assert work.count_work(_pe_window("masked", 2, steps=16, last_tn=8)) == (0, 0, 7936)


@pytest.mark.parametrize(("tk", "peak"), [(1, 64), (2, 128)])
def test_v2_reference_peak_follows_mode_not_achieved_rate(tk: int, peak: int) -> None:
  observed = _pe_window("candidate", 0, tk=tk, gap=17)
  calibration = tuple(_pe_window(f"sat{i}", i, tk=tk) for i in range(3))
  report = work.measure_work(observed, calibration[::-1])
  assert report.peak_per_instance == peak
  assert report.utilization == Fraction(512 * tk, 27 * peak * 3)
  assert report.macs_per_edge < peak


@pytest.mark.parametrize(
  ("fault", "code"),
  [
    ("missing_idle", "INCOMPLETE"),
    ("duplicate_instance", "input_error"),
    ("reuse", "input_error"),
    ("foreign", "input_error"),
    ("mode", "input_error"),
    ("under", "FAIL"),
    ("one_parent", "INCOMPLETE"),
    ("task_quota", "input_error"),
    ("foreign_caps", "input_error"),
    ("legacy_d", "input_error"),
    ("n4", "input_error"),
    ("wrong_tn", "FAIL"),
    ("cropped", "FAIL"),
  ],
)
def test_v2_rejects_false_peak_witnesses(fault: str, code: str) -> None:
  actual = _pe_window("nominal", 0)
  traces = [_pe_window(f"sat{i}", i) for i in range(3)]
  if fault == "missing_idle":
    traces.pop()
  elif fault == "duplicate_instance":
    traces[2] = _pe_window("sat2", 1)
  elif fault == "reuse":
    traces[0] = actual
  elif fault == "foreign":
    traces[2] = replace(traces[2], target=replace(actual.target, library_sha256="f" * 64))
  elif fault == "mode":
    traces[2] = _pe_window("sat2", 2, tk=1)
  elif fault == "under":
    traces[0] = _pe_window("sat0", 0, gap=1)
  elif fault == "one_parent":
    traces[0] = _pe_window("sat0", 0, steps=1)
  elif fault == "task_quota":
    actual = replace(actual, target=replace(actual.target, instances=1))
  elif fault == "foreign_caps":
    actual = replace(actual, target=replace(actual.target, capabilities_sha256="1" * 64))
  elif fault == "legacy_d":
    actual = replace(actual, target=replace(actual.target, name="cu_c2_n3_rvv"))
  elif fault == "n4":
    actual = _pe_window("n4", 0, n=4)
    assert work.count_work(actual) == (1024, 0, 0, 0)
  elif fault == "wrong_tn":
    traces[1] = _pe_window("sat1", 1, last_tn=12)
  elif fault == "cropped":
    traces[1] = replace(traces[1], first=11)
  with pytest.raises(ObservationError) as exc:
    work.measure_work(actual, tuple(traces))
  assert exc.value.code == code


@pytest.mark.parametrize(
  ("fault", "code"),
  [
    ("owner", "FAIL"),
    ("instance", "FAIL"),
    ("mask", "FAIL"),
    ("padding", "FAIL"),
    ("overlap", "FAIL"),
    ("cross_run", "FAIL"),
    ("incomplete", "INCOMPLETE"),
    ("lost_mask", "INCOMPLETE"),
    ("k_replay", "FAIL"),
    ("fake_stagger", "FAIL"),
    ("bool_lane", "input_error"),
  ],
)
def test_v2_logical_work_is_never_a_proxy_for_real_pe_lanes(fault: str, code: str) -> None:
  actual = _pe_window("tail", 0, tm=12, tk=1, cols=11, steps=5)
  rows = list(actual.fires)
  first = rows[0]
  if fault == "owner":
    rows[0] = replace(first, route=replace(first.route, owner=(*first.route.owner[:-1], 2)))
  elif fault == "instance":
    rows[0] = replace(first, route=replace(first.route, instance=1))
  elif fault == "mask":
    assert first.mask is not None
    rows[0] = replace(first, mask=first.mask << 2)  # same popcount, wrong halfword
  elif fault == "padding":
    rows[0] = replace(first, mask=(1 << 64) - 1, valid_lanes=32)
  elif fault == "overlap":
    rows[1] = first
  elif fault == "cross_run":
    rows[0] = replace(first, run="elsewhere")
  elif fault == "incomplete":
    rows.pop()
  elif fault == "lost_mask":
    rows[0] = replace(first, mask=None)
  elif fault == "k_replay":
    bad = replace(actual.blocks[0], steps=((11, 0), (12, 0), (13, 2), (14, 3), (15, 4)))
    actual = replace(actual, blocks=(bad,))
  elif fault == "fake_stagger":
    rows[-1] = replace(rows[-1], edge=rows[-1].edge + 1)
    actual = replace(actual, last=actual.last + 1)
  elif fault == "bool_lane":
    rows[0] = replace(first, valid_lanes=True)
  with pytest.raises(ObservationError) as exc:
    work.count_work(replace(actual, fires=tuple(rows)))
  assert exc.value.code == code
