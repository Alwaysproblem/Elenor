"""C4 numeric bitwise checker registered into `cn verify` (C047 / W7-02).

Invokes the independent integer bitwise oracle (`verification/oracle/oracle_main.py:check`)
against numeric / region-FSM run directories referenced by a verification manifest:
- Re-hashes every declared evidence file (`sha256`) before trusting it (`HASH_MISMATCH` -> FAIL).
- Zero ULP tolerance: any single-bit mismatch against the sealed normative profile fails with
  `RTL_VS_PROFILE` and exact `bit_diff` (`lsb_diff_bit`, `xor_mask`).
- KD-01 policy: DUT MUST match normative `max-normal` (`OVF-ACC-01`). Raw Spike `±Inf` is
  surfaced strictly in `kd01_diagnostics` and NEVER relaxes DUT grading; any manifest key
  attempting to enable known-deviation or ULP relaxation fails with `POLICY_VIOLATION`.
- Missing required oracle class (`oracle_kind == "NONE"`) returns `BLOCKED(oracle 证据不足)`.
"""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
H = HERE.parents[1]
REPO = H.parents[1]
ORACLE_DIR = H / "verification/oracle"

if str(ORACLE_DIR) not in sys.path:
  sys.path.insert(0, str(ORACLE_DIR))

import oracle_main as om  # noqa: E402


def _sha256_file(path: Path) -> str:
  return hashlib.sha256(path.read_bytes()).hexdigest()


def _resolve_path(raw: str, manifest_dir: Path) -> Path:
  p = Path(raw)
  if p.is_absolute():
    return p
  cand = manifest_dir / p
  if cand.exists():
    return cand
  return REPO / p


def check_run_dir(
  t_id: str,
  run_dir: Path | str,
  *,
  capability_doc: dict[str, Any] | None = None,
) -> dict[str, Any]:
  """Run C4 numeric/bitwise verification on one run directory via `oracle_main.check`."""
  return om.check(t_id, Path(run_dir), capability_doc=capability_doc)


def verify_manifest(manifest_path: Path | str, out_dir: Path | str) -> dict[str, Any]:
  """Verify a manifest's evidence files (existence + SHA-256) and execute all C4 numeric runs.

  Called directly by `hardware/coral_nexus/scripts/handlers/verify.sh` (`cn verify`).
  """
  mpath = Path(manifest_path).resolve()
  mdir = mpath.parent
  out = Path(out_dir)
  out.mkdir(parents=True, exist_ok=True)
  manifest = json.loads(mpath.read_text())

  top_forbidden = sorted(k for k in om.FORBIDDEN_RELAXATION_KEYS if manifest.get(k))
  checks: list[dict[str, Any]] = []
  verified = True
  if top_forbidden:
    verified = False
    checks.append(
      {
        "evidence": "manifest.policy",
        "pass": False,
        "reason": "POLICY_VIOLATION:KNOWN_DEVIATION_RELAXATION_FORBIDDEN",
        "forbidden_keys": top_forbidden,
      }
    )

  for entry in manifest.get("evidence") or []:
    p = _resolve_path(str(entry["path"]), mdir)
    exists = p.is_file()
    want_sha = entry.get("sha256")
    sha_ok = True
    actual_sha: str | None = None
    if exists and want_sha:
      actual_sha = _sha256_file(p)
      sha_ok = actual_sha == str(want_sha)
    ok = exists and sha_ok
    rec: dict[str, Any] = {"evidence": entry.get("name", str(p)), "pass": ok}
    if not exists:
      rec["reason"] = "MISSING_EVIDENCE"
    elif not sha_ok:
      rec["reason"] = "HASH_MISMATCH"
      rec["expected_sha256"] = str(want_sha)
      rec["actual_sha256"] = actual_sha
    checks.append(rec)
    if not ok:
      verified = False

  c4_results: list[dict[str, Any]] = []
  c4_entries = list(manifest.get("c4_numeric") or manifest.get("numeric_runs") or [])
  for item in c4_entries:
    t_id = str(item.get("t_id", "T-29"))
    rdir = _resolve_path(str(item["run_dir"]), mdir)
    if not rdir.is_dir():
      verified = False
      c4_results.append(
        {"t_id": t_id, "run_dir": str(rdir), "t_verdict": "FAIL", "reason": "MISSING_RUN_DIR"}
      )
      checks.append({"evidence": f"c4:{t_id}", "pass": False, "reason": "MISSING_RUN_DIR"})
      continue

    # Optional input/output digest verification before running C4 oracle.
    digest_fail: str | None = None
    for fname, key in (("oracle_input.json", "input_sha256"), ("dut_output.json", "dut_sha256")):
      want = item.get(key)
      fpath = rdir / fname
      if want:
        if not fpath.is_file():
          digest_fail = f"MISSING_{fname.upper()}"
          break
        if _sha256_file(fpath) != str(want):
          digest_fail = f"HASH_MISMATCH:{fname}"
          break

    if digest_fail is not None:
      verified = False
      c4_results.append({"t_id": t_id, "run_dir": str(rdir), "t_verdict": "FAIL", "reason": digest_fail})
      checks.append({"evidence": f"c4:{t_id}", "pass": False, "reason": digest_fail})
      continue

    try:
      verdict = check_run_dir(t_id, rdir)
    except om.OracleError as exc:
      verified = False
      c4_results.append(
        {
          "t_id": t_id,
          "run_dir": str(rdir),
          "t_verdict": "FAIL",
          "reason": f"ORACLE_ERROR:{exc.code}",
          "detail": exc.detail,
        }
      )
      checks.append({"evidence": f"c4:{t_id}", "pass": False, "reason": f"ORACLE_ERROR:{exc.code}"})
      continue

    ok = verdict.get("t_verdict") == "PASS"
    c4_results.append(verdict)
    chk_reason = (verdict.get("checker") or [{}])[0].get("reason", verdict.get("t_verdict"))
    checks.append(
      {
        "evidence": f"c4:{t_id}",
        "pass": ok,
        "t_verdict": verdict.get("t_verdict"),
        "reason": chk_reason,
        "kd01_diagnostics": verdict.get("kd01_diagnostics") or [],
      }
    )
    if not ok:
      verified = False

  g3_summary: dict[str, Any] | None = None
  requires_g3 = (
    manifest.get("schema") == "cn_w3_cs1_manifest/v1"
    or manifest.get("card") == "C053"
    or "matrix_ref" in manifest
  )
  if requires_g3 or "g3_runs" in manifest:
    raw_g3 = manifest.get("g3_runs")
    if not isinstance(raw_g3, list) or len(raw_g3) == 0:
      verified = False
      checks.append({"evidence": "g3:runs", "pass": False, "reason": "MISSING_G3_RUNS"})
    else:
      if str(HERE.parent) not in sys.path:
        sys.path.insert(0, str(HERE.parent))
      from checkers import g3_region_terminal as g3_chk

      g3_ok, g3_checks, g3_summary = g3_chk.verify_g3_runs(manifest, mdir, out)
      checks.extend(g3_checks)
      if not g3_ok:
        verified = False

  report: dict[str, Any] = {
    "schema": "cn_verify_report/v1",
    "manifest": str(mpath),
    "verified": verified,
    "checks": checks,
  }
  if c4_results:
    report["c4_numeric"] = c4_results
  if g3_summary is not None:
    report["g3_summary"] = g3_summary

  (out / "verify_report.json").write_text(json.dumps(report, indent=2, sort_keys=True) + "\n")
  return report


def main(argv: list[str] | None = None) -> int:
  import argparse

  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument("--manifest", required=True)
  parser.add_argument("--out", required=True)
  args = parser.parse_args(argv)
  report = verify_manifest(Path(args.manifest), Path(args.out))
  print(json.dumps(report, indent=2, sort_keys=True))
  return 0 if report["verified"] else 1


if __name__ == "__main__":
  raise SystemExit(main())
