#!/usr/bin/env python3
"""C053 / W3-05 manifest aggregator: gather all 11 real-RTL `w3_*` runs into `cs1_manifest.json`.

Fail-closed guarantees:
  - Reads the committed scenario matrix (`hardware/coral_nexus/verification/matrix/w3_scenarios.yaml`).
  - Refuses (exit 1) if any required scenario/subcase directory, `manifest.json`, `report.json`,
    `run_end.json`, `retirements.jsonl`, `trace/evidence.json`, or (for VME runs)
    `probe/vme_region_raw.jsonl` is missing, if any `incomplete.json` exists, or if duplicate
    `run_dir` entries occur.
  - Derives C047 C4 `numeric_vme_rvv` run artifacts under `<cosim_root>/c4_numeric_runs/`
    strictly from REAL observed DUT facts (real HBM `output.bin` + real `VME_RESULT` twin-ledger
    flags; real passive hardware `probe/vme_region_raw.jsonl` + `retirements.jsonl` using actual
    sealed policy tables `reference` / `c048_tm12` and combined 2-Context N=1 dual contention).
    Zero per-cell fflags, intermediate FP32 bits, or `passed: true` constants are fabricated.
  - Pins SHA-256 digests of every referenced artifact so any post-hoc edit is caught by `cn verify`.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import yaml

SCRIPTS_DIR = Path(__file__).resolve().parent
H = SCRIPTS_DIR.parent
REPO = H.parents[1]
VERIF_DIR = H / "verification"
ORACLE_DIR = VERIF_DIR / "oracle"

for _p in (REPO, VERIF_DIR, ORACLE_DIR):
  if str(_p) not in sys.path:
    sys.path.insert(0, str(_p))

from checkers import g3_region_terminal as g3_chk  # noqa: E402

MANIFEST_SCHEMA = "cn_w3_cs1_manifest/v1"
DEFAULT_MATRIX = VERIF_DIR / "matrix/w3_scenarios.yaml"


def _sha256_file(path: Path) -> str:
  return hashlib.sha256(path.read_bytes()).hexdigest()


def _rel_or_abs(path: Path) -> str:
  resolved = path.resolve()
  if resolved.is_relative_to(REPO):
    return str(resolved.relative_to(REPO))
  return str(resolved)


def _write_json(path: Path, payload: Mapping[str, Any]) -> str:
  path.parent.mkdir(parents=True, exist_ok=True)
  data = (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")
  path.write_bytes(data)
  return hashlib.sha256(data).hexdigest()


def _build_c4_numeric_runs(cosim_root: Path, c4_dir: Path) -> list[dict[str, Any]]:
  """Build C047 `numeric_vme_rvv` run directories strictly from real observed DUT artifacts."""
  c4_entries: list[dict[str, Any]] = []

  # 1. T-29: real RTL malignant HBM outputs & real VME_RESULT twin-ledger flags (zero synthesis).
  t29_dir = c4_dir / "t29_vme_malignant"
  t29_cases: list[dict[str, Any]] = []
  t29_dut: list[dict[str, Any]] = []

  for cname in ("matmul_kblock_malignant", "matmul_kblock_tail_malignant"):
    rdir = cosim_root / "w3_vme_malignant_numeric" / cname
    out_path = rdir / "output.bin"
    rep = json.loads((rdir / "report.json").read_text(encoding="utf-8"))
    obs_flags = rep.get("observed_flags") or {}
    t29_cases.append({"id": cname, "kind": "vme_hbm_matmul", "case_name": cname})
    t29_dut.append(
      {
        "id": cname,
        "output_bin_path": _rel_or_abs(out_path),
        "output_sha256": _sha256_file(out_path),
        "observed_vme_fflags": int(obs_flags["vme"]),
        "observed_rvv_fflags": int(obs_flags["rvv"]),
      }
    )

  t29_inp_sha = _write_json(
    t29_dir / "oracle_input.json",
    {
      "mode": "numeric_vme_rvv",
      "oracle_class": "vme.fp32_acc_rod_max_norm",
      "run_id": "c053_t29_malignant",
      "scenario_id": "w3_vme_malignant_numeric",
      "phase": "G3",
      "t_scope": "mandatory",
      "numeric_cases": t29_cases,
    },
  )
  t29_dut_sha = _write_json(t29_dir / "dut_output.json", {"cases": t29_dut})
  c4_entries.append(
    {
      "t_id": "T-29",
      "run_dir": _rel_or_abs(t29_dir),
      "input_sha256": t29_inp_sha,
      "dut_sha256": t29_dut_sha,
    }
  )

  # 2. T-62 & T-68: real hardware-grounded VME region sequences from `probe/vme_region_raw.jsonl`
  # + `retirements.jsonl` using actual sealed policy tables (`reference` / `c048_tm12`) and
  # combined 2-Context N=1 dual contention + real negative missing-mset fault.
  t62_dir = c4_dir / "t62_vme_region_sequences"
  t62_cases: list[dict[str, Any]] = []
  t62_dut: list[dict[str, Any]] = []

  specs = (
    (
      "matmul_kblock_full",
      cosim_root / "w3_vme_families/matmul_kblock",
      (0,),
      1,
      {"0": "reference"},
      "reference",
    ),
    (
      "matmul_kblock_tail",
      cosim_root / "w3_vme_families/matmul_kblock_tail",
      (0,),
      1,
      {"0": "c048_tm12"},
      "c048_tm12",
    ),
    (
      "dual_contention",
      cosim_root / "w3_vme_dual_contention/dual",
      (0, 1),
      2,
      {"0": "reference", "1": "reference"},
      "reference",
    ),
    (
      "missing_mset_fault",
      cosim_root / "w3_vme_missing_mset_fault",
      (0,),
      1,
      {"0": "reference"},
      "reference",
    ),
  )

  for label, rdir, ctxs, num_ctx, pol_tables, mt in specs:
    probe, perrs = g3_chk.parse_vme_region_probe(rdir / "probe/vme_region_raw.jsonl")
    if perrs or probe is None:
      raise RuntimeError(f"cannot build T-62 case {label}: {perrs}")
    decoded = g3_chk.decode_vme_retirements(rdir / "retirements.jsonl")
    rep = json.loads((rdir / "report.json").read_text(encoding="utf-8"))
    events = g3_chk.build_region_oracle_events_from_probe(
      decoded, probe, expected_contexts=ctxs, mode_table=mt
    )
    t62_cases.append(
      {
        "id": label,
        "kind": "region_sequence",
        "num_contexts": num_ctx,
        "num_instances": 1,
        "policy_tables": pol_tables,
        "events": events,
      }
    )
    # Derive DUT observed verdict & fault_code directly from real DUT probe + report (never hardcoded).
    df_faults = [ev for ev in probe["events"] if ev.get("event") == "df_fault_pulse"]
    fail_acks = [ev for ev in probe["events"] if ev.get("event") == "w6_fail_term_ack"]
    dut_passed = (rep.get("verdict") == "PASS") and (len(df_faults) == 0) and (len(fail_acks) == 0)
    dut_rec: dict[str, Any] = {"id": label, "passed": dut_passed}
    if not dut_passed and df_faults:
      hw_code = int(df_faults[0].get("fault_code", -1))
      dut_rec["fault_code"] = g3_chk.PFLT_CODE_TO_ORACLE_NAME.get(hw_code, f"HW_PFLT_{hw_code}")
    t62_dut.append(dut_rec)

  t62_inp_sha = _write_json(
    t62_dir / "oracle_input.json",
    {
      "mode": "numeric_vme_rvv",
      "oracle_class": "vme.region_decl_fsm",
      "run_id": "c053_t62_region_fsm",
      "scenario_id": "w3_vme_region_sequences",
      "phase": "G3",
      "t_scope": "mandatory",
      "numeric_cases": t62_cases,
    },
  )
  t62_dut_sha = _write_json(t62_dir / "dut_output.json", {"cases": t62_dut})
  c4_entries.append(
    {
      "t_id": "T-62",
      "run_dir": _rel_or_abs(t62_dir),
      "input_sha256": t62_inp_sha,
      "dut_sha256": t62_dut_sha,
    }
  )

  return c4_entries


def aggregate_manifests(
  *, cosim_root: Path, out_path: Path, matrix_path: Path = DEFAULT_MATRIX
) -> dict[str, Any]:
  """Aggregate all 11 W3 cosim scenarios into one sealed `cs1_manifest.json` (fail-closed)."""
  matrix = yaml.safe_load(matrix_path.read_text(encoding="utf-8"))
  cosim_root = Path(cosim_root).resolve()
  out_path = Path(out_path).resolve()

  errors: list[str] = []
  evidence_entries: list[dict[str, Any]] = []
  g3_runs: list[dict[str, Any]] = []
  families_seen: set[str] = set()
  seen_run_dirs: set[Path] = set()

  for scen in matrix.get("scenarios") or []:
    sname = str(scen["name"])
    sclass = str(scen["class"])
    scen_dir = cosim_root / sname
    if not scen_dir.is_dir():
      errors.append(f"missing scenario directory: {scen_dir}")
      continue

    for sub in scen.get("subcases") or []:
      sub_name = str(sub["name"])
      run_dir = (scen_dir if sub_name == "." else (scen_dir / sub_name)).resolve()
      label = f"{sname}/{sub_name}" if sub_name != "." else sname
      if not run_dir.is_dir():
        errors.append(f"missing subcase directory: {label} ({run_dir})")
        continue
      if run_dir in seen_run_dirs:
        errors.append(f"duplicate run_dir for {label}: {run_dir}")
        continue
      seen_run_dirs.add(run_dir)
      if (run_dir / "incomplete.json").exists():
        errors.append(f"incomplete.json present in {label}")
        continue

      required_files = [
        "manifest.json",
        "report.json",
        "run_end.json",
        "retirements.jsonl",
        "trace/evidence.json",
        "trace/window.json",
      ]
      if sname.startswith("w3_vme_"):
        required_files.append("probe/vme_region_raw.jsonl")

      files_sha: dict[str, str] = {}
      missing_local = False
      for rel in required_files:
        fp = run_dir / rel
        if not fp.is_file():
          errors.append(f"{label}: missing required artifact {rel}")
          missing_local = True
        else:
          sha = _sha256_file(fp)
          files_sha[rel] = sha
          evidence_entries.append({"name": f"{label}:{rel}", "path": _rel_or_abs(fp), "sha256": sha})

      # Pin output binary files whenever present.
      for out_name in ("output.bin", "output_ctx0.bin", "output_ctx1.bin"):
        op = run_dir / out_name
        if op.is_file():
          sha = _sha256_file(op)
          files_sha[out_name] = sha
          evidence_entries.append({"name": f"{label}:{out_name}", "path": _rel_or_abs(op), "sha256": sha})

      if missing_local:
        continue

      report = json.loads((run_dir / "report.json").read_text(encoding="utf-8"))
      families_seen.add(str(sub["family"]))
      g3_runs.append(
        {
          "scenario": sname,
          "subcase": sub_name,
          "class": sclass,
          "family": str(sub["family"]),
          "variant": str(sub["variant"]),
          "mode_table": sub.get("mode_table"),
          "run_dir": _rel_or_abs(run_dir),
          "verdict": report.get("verdict"),
          "outcome_satisfied": report.get("outcome_satisfied"),
          "files_sha256": files_sha,
        }
      )

  if errors:
    raise RuntimeError("C053 manifest aggregation refused (fail-closed):\n  - " + "\n  - ".join(errors))

  c4_entries = _build_c4_numeric_runs(cosim_root, cosim_root / "c4_numeric_runs")
  manifest: dict[str, Any] = {
    "schema": MANIFEST_SCHEMA,
    "card": "C053",
    "workstream": "W3-05",
    "target": str(matrix.get("target", "cs1_c2")),
    "rtl_tile_mask": str(matrix.get("rtl_tile_mask", "0x1")),
    "matrix_ref": _rel_or_abs(matrix_path),
    "matrix_sha256": _sha256_file(matrix_path),
    "t_coverage": {
      "covered": list(matrix.get("t_rows_covered") or []),
      "deferred_to_cs2": list(matrix.get("deferred_to_cs2") or []),
    },
    "family_coverage": {
      "expected": matrix.get("family_coverage") or {},
      "observed_families": sorted(families_seen),
      "total_runs": len(g3_runs),
    },
    "evidence": evidence_entries,
    "c4_numeric": c4_entries,
    "g3_runs": g3_runs,
  }
  _write_json(out_path, manifest)
  return manifest


def main(argv: list[str] | None = None) -> int:
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument("--cosim-root", required=True, type=Path, help="Directory holding w3_* run subdirs.")
  parser.add_argument("--out", required=True, type=Path, help="Output path for cs1_manifest.json.")
  parser.add_argument("--matrix", type=Path, default=DEFAULT_MATRIX)
  args = parser.parse_args(argv)
  try:
    manifest = aggregate_manifests(
      cosim_root=args.cosim_root, out_path=args.out, matrix_path=args.matrix
    )
  except Exception as exc:
    print(f"ERROR: {exc}", file=sys.stderr)
    return 1
  print(
    json.dumps(
      {
        "manifest": str(args.out.resolve()),
        "total_runs": len(manifest["g3_runs"]),
        "evidence_files": len(manifest["evidence"]),
        "c4_numeric_runs": len(manifest["c4_numeric"]),
      },
      indent=2,
      sort_keys=True,
    )
  )
  return 0


if __name__ == "__main__":
  raise SystemExit(main())
