"""R27/P1 Staging Helper & Standalone CLI for any V4-25/26/27 archive batch.

Stages read-only raw artifacts (V4-24 LeanHardware leaf/mutants, elaborated COI, W3 targeted
mutants, 6 baseline JUnit XMLs + 3 live-rerun XMLs/logs/commands/identity/sources, C022 raw
cur/ref reports + per-Tile PMUs, sources_verify/G1/G1-cu, negative_mutation_gate, live R25
recomputation) into any target archive root, dynamically generates `formal/final_dependency_map.json`,
and runs the pure-offline R27 hard gate (`0=PASS / 1=FAIL / 2=INCOMPLETE / 3=input_error`).
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[5]
if str(_REPO_ROOT) not in sys.path:
  sys.path.insert(0, str(_REPO_ROOT))

from hardware.coral_nexus.verification.checkers.cu_v4_archive_verifier import (  # noqa: E402
  VERDICT_EXIT,
  combine_verdicts,
)
from hardware.coral_nexus.verification.checkers.cu_v4_negative_gate import (  # noqa: E402
  VERIFIER_SNAPSHOT_FILES,
  run_negative_mutation_gate,
  verify_negative_mutation_gate,
)
from hardware.coral_nexus.verification.checkers.cu_v4_r27_gate_check import (  # noqa: E402
  BASELINE_JUNIT_SUITES,
  C022_SCENARIOS,
  LIVE_RERUN_SPECS,
  SYNC_BUILD_TARGETS,
  V4_24_LAYER1_MUTANTS,
  V4_24_LAYER2_MUTANTS,
  _read_batch_materialization,
  build_final_dependency_map,
  recompute_c022_equivalence,
  recompute_junit_reconciliation,
  recompute_r25_negative_check,
  recompute_warm_reuse_audit,
  verify_r27_formal_and_gates,
)


def _copy_file(src: Path, dst: Path) -> None:
  if not src.is_file():
    raise FileNotFoundError(f"missing required source file: {src}")
  dst.parent.mkdir(parents=True, exist_ok=True)
  shutil.copyfile(src, dst)


def _write_json(path: Path, doc: Any) -> None:
  path.parent.mkdir(parents=True, exist_ok=True)
  path.write_text(json.dumps(doc, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _stage_v4_24(out_root: Path, v4_24_dir: Path) -> None:
  """Stage V4-24 LeanHardware leaf/cold/mutant artifacts (supports raw V4-24 dir OR already-staged dir)."""
  v24_dst = out_root / "formal/v4_24"
  v24_dst.mkdir(parents=True, exist_ok=True)
  is_raw = (v4_24_dir / "formal/audit.json").is_file()
  if is_raw:
    pairs = (
      ("formal/audit.json", "audit.json"),
      ("receipt.json", "receipt.json"),
      ("formal/leaf_green/cold/audit.json", "leaf_green_cold_audit.json"),
      ("formal/leaf_green/cold/result.json", "leaf_green_cold_result.json"),
      ("formal/leaf_green/cold/proof.json", "leaf_green_cold_proof.json"),
      ("formal/leaf_green/cold/build.json", "leaf_green_cold_build.json"),
    )
    if (v4_24_dir / "formal/layer2.log").is_file():
      _copy_file(v4_24_dir / "formal/layer2.log", v24_dst / "layer2.log")
    for mname in V4_24_LAYER1_MUTANTS:
      _copy_file(
        v4_24_dir / f"formal/mutants_rtl/{mname}/run/cold/result.json",
        v24_dst / f"mutants_rtl/{mname}_result.json",
      )
    for sname in V4_24_LAYER2_MUTANTS:
      _copy_file(v4_24_dir / f"formal/mutants_spec/{sname}.log", v24_dst / f"mutants_spec/{sname}.log")
  else:
    pairs = (
      ("audit.json", "audit.json"),
      ("receipt.json", "receipt.json"),
      ("leaf_green_cold_audit.json", "leaf_green_cold_audit.json"),
      ("leaf_green_cold_result.json", "leaf_green_cold_result.json"),
      ("leaf_green_cold_proof.json", "leaf_green_cold_proof.json"),
      ("leaf_green_cold_build.json", "leaf_green_cold_build.json"),
    )
    if (v4_24_dir / "layer2.log").is_file():
      _copy_file(v4_24_dir / "layer2.log", v24_dst / "layer2.log")
    for mname in V4_24_LAYER1_MUTANTS:
      _copy_file(
        v4_24_dir / f"mutants_rtl/{mname}_result.json", v24_dst / f"mutants_rtl/{mname}_result.json"
      )
    for sname in V4_24_LAYER2_MUTANTS:
      _copy_file(v4_24_dir / f"mutants_spec/{sname}.log", v24_dst / f"mutants_spec/{sname}.log")
  for src_rel, dst_rel in pairs:
    _copy_file(v4_24_dir / src_rel, v24_dst / dst_rel)


def _stage_coi(out_root: Path, coi_dir: Path, *, coi_subdir: str = "coi_r3") -> None:
  coi_dst = out_root / f"formal/{coi_subdir}"
  coi_dst.mkdir(parents=True, exist_ok=True)
  for nested_rel, flat_name in (
    ("v4_n1/v4_n1_coi_report.json", "v4_n1_coi_report.json"),
    ("v4_n4/v4_n4_coi_report.json", "v4_n4_coi_report.json"),
    ("v4_n1_mut/v4_n1_mutant_coi_report.json", "v4_n1_mutant_coi_report.json"),
  ):
    src = coi_dir / nested_rel if (coi_dir / nested_rel).is_file() else (coi_dir / flat_name)
    _copy_file(src, coi_dst / flat_name)


def _stage_minimal_batch_inputs(
  out_root: Path,
  *,
  v4_25_src: Path | None,
  v4_26_src: Path | None,
  stage_snapshot: bool,
  repo_root: Path = _REPO_ROOT,
) -> None:
  """Optionally stage minimal R27-referenced V4-25/V4-26/snapshot inputs without copying full traces."""
  if v4_25_src is not None:
    _copy_file(v4_25_src / "receipt.json", out_root / "v4_25/receipt.json")
    for tgt in SYNC_BUILD_TARGETS:
      for rel in ("build_meta.json", "library.sha256", "work/materialize_manifest.json"):
        _copy_file(v4_25_src / f"builds_sync/{tgt}/{rel}", out_root / f"v4_25/builds_sync/{tgt}/{rel}")
  if v4_26_src is not None:
    _copy_file(v4_26_src / "profile/receipt.json", out_root / "v4_26/profile/receipt.json")
    pair_rel = "profile/runs/ablation/both_double/warm/rep1"
    pair_src = v4_26_src / pair_rel
    if not pair_src.is_dir():
      raise FileNotFoundError(f"missing R25 warm ablation pair: {pair_src}")
    for fp in sorted(pair_src.rglob("*")):
      if fp.is_file() and not fp.is_symlink():
        _copy_file(fp, out_root / "v4_26" / pair_rel / fp.relative_to(pair_src))
  if stage_snapshot:
    snap = out_root / "tools/repo_snapshot"
    for rel in (
      "hardware/coral_nexus/rtl/top/coral_tile_scalar_top.sv",
      "hardware/coral_nexus/rtl/top/cu_probe_inc.svh",
      "hardware/coral_nexus/rtl/vme/cu_v4_supply_arb_gate.sv",
      "hardware/coral_nexus/verification/formal/cu/v4_supply_arb/FrozenSpec.lean",
      "hardware/coral_nexus/verification/formal/cu/v4_supply_arb/Rewrite.lean",
      "hardware/coral_nexus/verification/formal/cu/V4SupplyArb.lean",
      "hardware/coral_nexus/protocol/baseline_python.json",
      *VERIFIER_SNAPSHOT_FILES,
    ):
      _copy_file(repo_root / rel, snap / rel)


def _copy_negative_gate_bundle(src_gates: Path, dst_gates: Path) -> None:
  _copy_file(src_gates / "negative_mutation_gate.json", dst_gates / "negative_mutation_gate.json")
  src_raw = src_gates / "negative_mutation_raw"
  if not src_raw.is_dir():
    raise FileNotFoundError(f"missing negative_mutation_raw directory under {src_gates}")
  dst_raw = dst_gates / "negative_mutation_raw"
  if dst_raw.exists():
    shutil.rmtree(dst_raw)
  dst_raw.mkdir(parents=True, exist_ok=True)
  for fp in sorted(src_raw.glob("*.json")):
    _copy_file(fp, dst_raw / fp.name)


def _discover_v4_25_witness(out_root: Path, explicit: Path | None) -> Path | None:
  if explicit is not None:
    return explicit
  wit_dir = out_root / "witnesses"
  if wit_dir.is_dir():
    cands = sorted(wit_dir.glob("witness-v4-25-*.yaml"))
    if cands:
      return cands[0]
  return None


def _remove_negative_gate_bundle(gates_dir: Path) -> None:
  ng_json = gates_dir / "negative_mutation_gate.json"
  if ng_json.is_file():
    ng_json.unlink()
  ng_raw = gates_dir / "negative_mutation_raw"
  if ng_raw.is_dir():
    shutil.rmtree(ng_raw)


def stage_r27_formal_and_gates(
  out_root: Path,
  *,
  gates_src: Path,
  live_rerun_src: Path,
  w3_src: Path,
  v4_24_dir: Path,
  coi_dir: Path,
  coi_subdir: str = "coi_r3",
  v4_25_src: Path | None = None,
  v4_26_src: Path | None = None,
  stage_snapshot: bool = False,
  repo_root: Path = _REPO_ROOT,
  v4_25_witness: Path | None = None,
  negative_gate_src: Path | None = None,
  narrow_test_at04_overlay: Path | None = None,
  narrow_test_witness_draft: Path | None = None,
  narrow_test_precapture_dir: Path | None = None,
  allow_narrow_test: bool = False,
  case_timeout_sec: float = 120.0,
) -> dict[str, Any]:
  """Stage all raw R27 formal + gate + live-rerun artifacts into `out_root` and recompute summaries.

  All source directories are treated strictly read-only. Never blindly copies stale v1
  `negative_mutation_gate.json`; either stages pre-verified v2 batch-bound receipts from
  `negative_gate_src` / `gates_src` or live-executes all 41 controlled production negative
  mutations against this batch. Dynamically generates:
  - `formal/v4_26_warm_reuse/audit.json` (from raw W3 mutant receipts + W3 XML)
  - `gates/c022_equivalence/{tile_pmu_compare.json,report.json}` (from raw cur/ref + baseline)
  - `gates/junit_reconciliation.json` (from raw 6 baseline + 3 live-rerun XMLs)
  - `gates/negative_mutation_raw/*.json` + `gates/negative_mutation_gate.json` (v2 batch-bound)
  - `gates/r25_negative_check.json` (from live recomputation on raw `v4_26/.../both_double/warm/rep1`)
  - `formal/final_dependency_map.json` (dynamically from actual staged `out_root` files)
  """
  out_root.mkdir(parents=True, exist_ok=True)
  _stage_minimal_batch_inputs(
    out_root, v4_25_src=v4_25_src, v4_26_src=v4_26_src, stage_snapshot=stage_snapshot, repo_root=repo_root
  )

  # 1. V4-24 LeanHardware leaf + elaborated COI
  _stage_v4_24(out_root, v4_24_dir)
  _stage_coi(out_root, coi_dir, coi_subdir=coi_subdir)

  # 2. Core gates: sources_verify, G1, G1 --scope cu (negative_mutation_gate is staged/run in step 7.5)
  for rel in (
    "sources_verify/sources_report.json",
    "gate_g1/g1_gate_report.json",
    "gate_g1_cu/g1_gate_report.json",
  ):
    _copy_file(gates_src / rel, out_root / "gates" / rel)

  # 3. Raw 6 baseline JUnit XMLs (+ baseline unit summaries/logs if present)
  base_dst = out_root / "gates/junit/baseline"
  base_dst.mkdir(parents=True, exist_ok=True)
  base_xmls: dict[str, Path] = {}
  for suite in BASELINE_JUNIT_SUITES:
    src = (w3_src / "junit.xml") if suite == "w3_targeted_r3" else (gates_src / f"junit/{suite}.xml")
    dst = base_dst / f"{suite}.xml"
    _copy_file(src, dst)
    base_xmls[suite] = dst
  for usub in ("unit_contracts", "unit_cu", "unit_w7"):
    for fn in ("summary.json", "pytest.log"):
      sp = gates_src / usub / fn
      if sp.is_file():
        _copy_file(sp, out_root / f"gates/junit/baseline_logs/{usub}/{fn}")

  # 4. Raw 3 live-rerun XMLs, commands, exit codes, logs, scripts, identity, cu_transport_meta & sources
  live_dst = out_root / "gates/junit/live_rerun"
  live_dst.mkdir(parents=True, exist_ok=True)
  _copy_file(live_rerun_src / "identity_manifest.json", live_dst / "identity_manifest.json")
  live_xmls: dict[str, Path] = {}
  live_rcs: dict[str, int] = {}
  for run_name, _ in LIVE_RERUN_SPECS:
    dst_xml = live_dst / f"raw_junit/{run_name}.xml"
    _copy_file(live_rerun_src / f"raw_junit/{run_name}.xml", dst_xml)
    live_xmls[run_name] = dst_xml
    for ext in (".cmd", ".rc", ".stdout.log"):
      _copy_file(live_rerun_src / f"logs/{run_name}{ext}", live_dst / f"logs/{run_name}{ext}")
    _copy_file(live_rerun_src / f"scripts/run_{run_name}.sh", live_dst / f"scripts/run_{run_name}.sh")
    live_rcs[run_name] = int((live_dst / f"logs/{run_name}.rc").read_text(encoding="utf-8").strip())
  for ext in (".cmd", ".rc", ".stdout.log"):
    _copy_file(
      live_rerun_src / f"logs/build_cu_transport_r3{ext}", live_dst / f"logs/build_cu_transport_r3{ext}"
    )
  ct_src = live_rerun_src / "builds/cu_transport_r3"
  ct_dst = live_dst / "cu_transport_meta"
  for srel, drel in (
    ("build_meta.json", "build_meta.json"),
    ("library.sha256", "library.sha256"),
    ("provider_readback.json", "provider_readback.json"),
    ("work/materialize_manifest.json", "materialize_manifest.json"),
  ):
    _copy_file(ct_src / srel, ct_dst / drel)

  # Stage referenced dependency sources into snapshot/test_sources so all 28 identity digests verify offline
  idm = json.loads((live_dst / "identity_manifest.json").read_text(encoding="utf-8"))
  snap = out_root / "tools/repo_snapshot"
  for rel in sorted((idm.get("dependency_file_sha256") or {}).keys()):
    if not (snap / rel).is_file():
      src_dep = repo_root / rel
      if src_dep.is_file():
        if stage_snapshot and not rel.startswith("pipeline_validator/tests/"):
          _copy_file(src_dep, snap / rel)
        else:
          _copy_file(src_dep, live_dst / "test_sources" / rel)

  junit_doc, junit_errs = recompute_junit_reconciliation(base_xmls, live_xmls, live_exit_codes=live_rcs)
  if junit_errs:
    raise RuntimeError(f"R27 JUnit recomputation failed during staging: {junit_errs[:5]}")
  _write_json(out_root / "gates/junit_reconciliation.json", junit_doc)

  # 5. Raw W3 targeted mutant receipts + recomputed formal/v4_26_warm_reuse/audit.json
  w3_raw_dst = out_root / "formal/v4_26_warm_reuse/w3_raw"
  w3_raw_dst.mkdir(parents=True, exist_ok=True)
  w3_rec_src = w3_src / "receipts"
  for fname in (
    "v4_15_last_use_endpoint.json",
    "v4_15_last_use_multi.json",
    "v4_15_last_use_v4_n1.json",
    "v4_24_supply_arb.json",
    "materialize_manifest.json",
  ):
    _copy_file(w3_rec_src / fname, w3_raw_dst / fname)
  warm_doc, warm_errs = recompute_warm_reuse_audit(w3_raw_dst, base_xmls["w3_targeted_r3"])
  if warm_errs:
    raise RuntimeError(f"R27 W3 warm_reuse recomputation failed during staging: {warm_errs[:5]}")
  _write_json(out_root / "formal/v4_26_warm_reuse/audit.json", warm_doc)

  # 6. C022 raw cur/ref reports + per-Tile PMUs + actual_baseline + recomputed report/tile_pmu_compare
  c022_src = gates_src / "c022_equivalence"
  c022_dst = out_root / "gates/c022_equivalence"
  _copy_file(c022_src / "actual_baseline.json", c022_dst / "actual_baseline.json")
  for side in ("cur", "ref"):
    for sc in C022_SCENARIOS:
      _copy_file(c022_src / f"{side}/{sc}.report.json", c022_dst / f"{side}/{sc}.report.json")
      _copy_file(c022_src / f"{side}/{sc}.tile_pmu.json", c022_dst / f"{side}/{sc}.tile_pmu.json")
  base_ref_p = (
    snap / "hardware/coral_nexus/protocol/baseline_python.json"
    if (snap / "hardware/coral_nexus/protocol/baseline_python.json").is_file()
    else (repo_root / "hardware/coral_nexus/protocol/baseline_python.json")
  )
  c022_rep, c022_errs = recompute_c022_equivalence(c022_dst, base_ref_p)
  if c022_errs:
    raise RuntimeError(f"R27 C022 recomputation failed during staging: {c022_errs[:5]}")
  _write_json(c022_dst / "tile_pmu_compare.json", c022_rep["tile_pmu_compare"])
  _write_json(c022_dst / "report.json", c022_rep)

  # 7. R25 live recomputation on raw warm ablation capture (true COMMIT-ACK main window!)
  r25_pair = out_root / "v4_26/profile/runs/ablation/both_double/warm/rep1"
  r25_doc, r25_errs = recompute_r25_negative_check(r25_pair, instances=3)
  if r25_errs:
    raise RuntimeError(f"R27 R25 recomputation failed during staging: {r25_errs[:5]}")
  _write_json(out_root / "gates/r25_negative_check.json", r25_doc)

  # 7.5 Controlled production negative-mutation gate (v2 batch-bound raw receipts; never copy stale v1!)
  effective_narrow = (
    allow_narrow_test
    or (narrow_test_at04_overlay is not None)
    or (narrow_test_witness_draft is not None)
    or (narrow_test_precapture_dir is not None)
  )
  mat_errs: list[tuple[str, str]] = []
  b_mat_sha, b_tree_dig, _ = _read_batch_materialization(out_root, mat_errs)
  if mat_errs:
    raise RuntimeError(f"R27 batch materialization invalid during staging: {mat_errs[:3]}")

  reused_neg = False
  if negative_gate_src is not None:
    _copy_negative_gate_bundle(negative_gate_src, out_root / "gates")
    _, neg_errs = verify_negative_mutation_gate(
      out_root, batch_mat_sha=b_mat_sha, batch_tree_dig=b_tree_dig, allow_narrow_test=effective_narrow
    )
    if neg_errs:
      _remove_negative_gate_bundle(out_root / "gates")
      raise RuntimeError(
        f"R27 pre-generated negative_gate_src failed batch-bound verification: {neg_errs[:5]}"
      )
    reused_neg = True
  elif (gates_src / "negative_mutation_raw").is_dir() and (
    gates_src / "negative_mutation_gate.json"
  ).is_file():
    _copy_negative_gate_bundle(gates_src, out_root / "gates")
    _, neg_errs = verify_negative_mutation_gate(
      out_root, batch_mat_sha=b_mat_sha, batch_tree_dig=b_tree_dig, allow_narrow_test=effective_narrow
    )
    if not neg_errs:
      reused_neg = True
    else:
      _remove_negative_gate_bundle(out_root / "gates")

  if not reused_neg:
    eff_v25 = (out_root / "v4_25") if (out_root / "v4_25/architecture").is_dir() else v4_25_src
    if eff_v25 is None or not (eff_v25 / "architecture").is_dir():
      raise RuntimeError(
        "R27 negative mutation gate requires either batch-bound v2 --negative-gate-src or full "
        "v4_25 captures (in out_root/v4_25 or --v4-25-src); refusing to copy stale v1 r3 JSON"
      )
    eff_wit = narrow_test_witness_draft or _discover_v4_25_witness(out_root, v4_25_witness)
    if eff_wit is None or not eff_wit.is_file():
      raise RuntimeError(
        "R27 negative mutation gate requires V4-25 witness YAML (--v4-25-witness, "
        "out_root/witnesses/witness-v4-25-*.yaml, or --narrow-test-witness-draft)"
      )
    snap_root = out_root / "tools/repo_snapshot"
    ver_src_root = (
      snap_root if all((snap_root / rel).is_file() for rel in VERIFIER_SNAPSHOT_FILES) else repo_root
    )
    run_negative_mutation_gate(
      v4_25_root=eff_v25,
      v4_25_witness=eff_wit,
      g1_cu_report_path=out_root / "gates/gate_g1_cu/g1_gate_report.json",
      v4_24_dir=out_root / "formal/v4_24",
      out_gates_dir=out_root / "gates",
      repo_root=ver_src_root,
      narrow_test_at04_overlay=narrow_test_at04_overlay,
      allow_draft_witness_for_narrow_test=narrow_test_witness_draft is not None,
      allow_narrow_test=effective_narrow,
      narrow_test_precapture_dir=narrow_test_precapture_dir,
      case_timeout_sec=case_timeout_sec,
    )
    _, neg_errs = verify_negative_mutation_gate(
      out_root, batch_mat_sha=b_mat_sha, batch_tree_dig=b_tree_dig, allow_narrow_test=effective_narrow
    )
    if neg_errs:
      raise RuntimeError(f"R27 freshly generated negative gate failed self-verification: {neg_errs[:5]}")

  # 8. Dynamic final_dependency_map.json bound to actual staged out_root inputs (fixes 20/23)
  dag_doc = build_final_dependency_map(out_root, coi_subdir=coi_subdir)
  _write_json(out_root / "formal/final_dependency_map.json", dag_doc)

  neg_gate_doc = json.loads((out_root / "gates/negative_mutation_gate.json").read_text(encoding="utf-8"))
  return {
    "out_root": str(out_root),
    "coi_subdir": coi_subdir,
    "junit_summary": junit_doc["summary"],
    "c022_pass": c022_rep["pass"],
    "r25_measured_window": r25_doc["measured_window"],
    "negative_mutation_gate_counts": dag_doc["negative_mutation_gate_counts"],
    "negative_mutation_gate_batch_mode": (neg_gate_doc.get("batch_binding") or {}).get("batch_mode"),
    "work_tree_digest": dag_doc["synchronized_batch"]["work_tree_digest"],
  }


def verify_r27_root_cli(root: Path, *, allow_narrow_test: bool = False) -> tuple[dict[str, Any], int]:
  summary, errs = verify_r27_formal_and_gates(root, allow_narrow_test=allow_narrow_test)
  verdict, rc = combine_verdicts([v for v, _ in errs] or ["PASS"])
  return {
    "schema": "cn_cu_v4_r27_hard_gate_receipt/v1",
    "verdict": verdict,
    "exit_code": rc,
    "root": str(root),
    "allow_narrow_test": allow_narrow_test,
    "formal_and_gates": summary,
    "errors": [{"verdict": v, "message": m} for v, m in errs],
  }, rc


def main(argv: Sequence[str] | None = None) -> int:
  ap = argparse.ArgumentParser(description=__doc__)
  sub = ap.add_subparsers(dest="cmd", required=True)

  np = sub.add_parser(
    "run-negatives",
    help="Execute all 41 controlled production negative mutations and emit raw receipts + v2 gate JSON",
  )
  np.add_argument("--v4-25-src", type=Path, required=True)
  np.add_argument("--v4-25-witness", type=Path, default=None)
  np.add_argument("--g1-cu-report", type=Path, required=True)
  np.add_argument("--v4-24-dir", type=Path, required=True)
  np.add_argument("--out-gates-dir", type=Path, required=True)
  np.add_argument("--narrow-test-at04-overlay", type=Path, default=None)
  np.add_argument("--narrow-test-witness-draft", type=Path, default=None)
  np.add_argument("--narrow-test-precapture-dir", type=Path, default=None)
  np.add_argument("--allow-narrow-test", action="store_true")
  np.add_argument("--case-timeout-sec", type=float, default=120.0)

  sp = sub.add_parser("stage", help="Stage R27 raw formal/gates/live-rerun artifacts into a batch root")
  sp.add_argument("--out-root", type=Path, required=True)
  sp.add_argument("--gates-src", type=Path, required=True)
  sp.add_argument("--live-rerun-src", type=Path, required=True)
  sp.add_argument("--w3-src", type=Path, required=True)
  sp.add_argument("--v4-24-dir", type=Path, required=True)
  sp.add_argument("--coi-dir", type=Path, required=True)
  sp.add_argument("--coi-subdir", default="coi_r3")
  sp.add_argument("--v4-25-src", type=Path, default=None)
  sp.add_argument("--v4-26-src", type=Path, default=None)
  sp.add_argument("--v4-25-witness", type=Path, default=None)
  sp.add_argument("--negative-gate-src", type=Path, default=None)
  sp.add_argument("--narrow-test-at04-overlay", type=Path, default=None)
  sp.add_argument("--narrow-test-witness-draft", type=Path, default=None)
  sp.add_argument("--narrow-test-precapture-dir", type=Path, default=None)
  sp.add_argument("--allow-narrow-test", action="store_true")
  sp.add_argument("--case-timeout-sec", type=float, default=120.0)
  sp.add_argument("--stage-snapshot", action="store_true")
  sp.add_argument(
    "--verify", action="store_true", help="Run R27 hard-gate verifier immediately after staging"
  )

  vp = sub.add_parser("verify", help="Run pure-offline R27 formal & gates hard gate on a staged root")
  vp.add_argument("--root", type=Path, required=True)
  vp.add_argument(
    "--allow-narrow-test",
    action="store_true",
    help="Allow narrow_test_non_official negative gate batch_mode (NEVER set for official archive signoff)",
  )

  args = ap.parse_args(argv)
  if args.cmd == "run-negatives":
    wit = args.narrow_test_witness_draft or args.v4_25_witness
    if wit is None:
      raise SystemExit("run-negatives requires --v4-25-witness or --narrow-test-witness-draft")
    doc = run_negative_mutation_gate(
      v4_25_root=args.v4_25_src,
      v4_25_witness=wit,
      g1_cu_report_path=args.g1_cu_report,
      v4_24_dir=args.v4_24_dir,
      out_gates_dir=args.out_gates_dir,
      repo_root=_REPO_ROOT,
      narrow_test_at04_overlay=args.narrow_test_at04_overlay,
      allow_draft_witness_for_narrow_test=args.narrow_test_witness_draft is not None,
      allow_narrow_test=args.allow_narrow_test,
      narrow_test_precapture_dir=args.narrow_test_precapture_dir,
      case_timeout_sec=args.case_timeout_sec,
    )
    sys.stdout.write(
      json.dumps(
        {
          "schema": doc["schema"],
          "pass": doc["pass"],
          "rejected_cases": doc["rejected_cases"],
          "total_cases": doc["total_cases"],
          "batch_mode": doc["batch_binding"]["batch_mode"],
          "official_delivery_eligible": doc["batch_binding"]["official_delivery_eligible"],
          "out_gates_dir": str(args.out_gates_dir),
        },
        indent=2,
        sort_keys=True,
      )
      + "\n"
    )
    return 0

  if args.cmd == "stage":
    info = stage_r27_formal_and_gates(
      args.out_root,
      gates_src=args.gates_src,
      live_rerun_src=args.live_rerun_src,
      w3_src=args.w3_src,
      v4_24_dir=args.v4_24_dir,
      coi_dir=args.coi_dir,
      coi_subdir=args.coi_subdir,
      v4_25_src=args.v4_25_src,
      v4_26_src=args.v4_26_src,
      stage_snapshot=args.stage_snapshot,
      v4_25_witness=args.v4_25_witness,
      negative_gate_src=args.negative_gate_src,
      narrow_test_at04_overlay=args.narrow_test_at04_overlay,
      narrow_test_witness_draft=args.narrow_test_witness_draft,
      narrow_test_precapture_dir=args.narrow_test_precapture_dir,
      allow_narrow_test=args.allow_narrow_test,
      case_timeout_sec=args.case_timeout_sec,
    )
    if args.verify:
      rec, rc = verify_r27_root_cli(args.out_root, allow_narrow_test=args.allow_narrow_test)
      sys.stdout.write(json.dumps({"staged": info, "verification": rec}, indent=2, sort_keys=True) + "\n")
      return rc
    sys.stdout.write(json.dumps(info, indent=2, sort_keys=True) + "\n")
    return 0

  if args.cmd == "verify":
    rec, rc = verify_r27_root_cli(args.root, allow_narrow_test=args.allow_narrow_test)
    sys.stdout.write(json.dumps(rec, indent=2, sort_keys=True) + "\n")
    return rc
  return VERDICT_EXIT["input_error"]


if __name__ == "__main__":
  raise SystemExit(main())
