"""C044 (W3-03) Verilator driver for `vme_region_lease` & 4 paired negative proofs.

Materializes the pinned upstream `coralnpu` tree with the registered W2/W3/W4
patch series (including `patches/w3/0301-vme-region-lease.patch`), compiles and
runs `tb_vme_region_lease.sv` inside the locked container
`coral-nexus-builder:c002` with `--network=none` and caller UID/GID against:
  - REAL post-0301 `RvvCore` (`RvvFrontEnd` E2 accept-consume + `ctx_config_state_o` + `ZVT_ON`)
  - REAL C033 `event_table` (`EV_KIND_REGION_DONE` reliable terminal records)
  - REAL `vme_region_lease.sv`

Runs:
  1. Clean RTL (all 12 mandatory C044 injection cases + N=2 interface RR check),
     cross-checked cell-by-cell against `tb_region_expectations.md`.
  2. Mutant 1 (`0301-waiter-on-accepted.patch`): waiter registered only on E2 accept
     -> MUST FAIL contention cases (livelock).
  3. Mutant 2 (`0301-cancel-direct-release.patch`): grant-then-cancel directly frees
     instance without drain / W6 fail-terminal settlement -> MUST FAIL Cases 11 & 12.
  4. Mutant 3 (`0301-cancel-publishes-region-done.patch`): cancel drain wrongly emits
     success `region_done` (`EV_DONE`) -> MUST FAIL Cases 11 & 12.
  5. Mutant 4 (`0301-queue-before-park.patch`): queue-before-park allows parked head
     into shared `RvvFrontEnd` (HOL) -> MUST FAIL Case 03.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[5]
H_ROOT = REPO_ROOT / "hardware/coral_nexus"
C042_DRIVER_PATH = H_ROOT / "rtl/vme/percontext/tb_driver.py"
LEASE_RTL = H_ROOT / "rtl/vme/vme_region_lease.sv"
W6_RTL_DIR = H_ROOT / "rtl/w6"
PATCH_0301 = H_ROOT / "patches/w3/0301-vme-region-lease.patch"
EXPECTATIONS_MD = H_ROOT / "verification/unit/w3/tb_region_expectations.md"

MUTANTS: dict[str, Path] = {
  "waiter_on_accepted": H_ROOT / "patches/w3/mutants/0301-waiter-on-accepted.patch",
  "cancel_direct_release": H_ROOT / "patches/w3/mutants/0301-cancel-direct-release.patch",
  "cancel_publishes_region_done": H_ROOT / "patches/w3/mutants/0301-cancel-publishes-region-done.patch",
  "queue_before_park": H_ROOT / "patches/w3/mutants/0301-queue-before-park.patch",
}

# Frozen cell-by-cell expectation table matching `tb_region_expectations.md`
MANDATORY_EXPECTATIONS: dict[str, dict[str, str]] = {
  "01_normal_single_grant_done": {
    "n_scope": "N>=1",
    "waiter_bitmap_peak": "00",
    "waiter_bitmap_final": "00",
    "terminal_ctx0": "region_done",
    "terminal_ctx1": "idle",
    "w6_ev_ctx0": "EV_DONE",
  },
  "02_normal_stall_keeps_pending": {
    "n_scope": "N>=1",
    "waiter_bitmap_peak": "00",
    "waiter_bitmap_final": "00",
    "terminal_ctx0": "region_done",
    "terminal_ctx1": "idle",
    "w6_ev_ctx0": "EV_DONE",
  },
  "03_contention_e1_park_wake_fifo": {
    "n_scope": "N=1_only",
    "waiter_bitmap_peak": "10",
    "waiter_bitmap_final": "00",
    "terminal_ctx0": "region_done",
    "terminal_ctx1": "region_done",
    "w6_ev_ctx0": "EV_DONE",
    "w6_ev_ctx1": "EV_DONE",
  },
  "04_contention_same_cycle_release_req": {
    "n_scope": "N=1_only",
    "waiter_bitmap_peak": "10",
    "waiter_bitmap_final": "00",
    "terminal_ctx0": "region_done",
    "terminal_ctx1": "region_done",
    "w6_ev_ctx0": "EV_DONE",
    "w6_ev_ctx1": "EV_DONE",
  },
  "05_contention_fifo_ordering_c3": {
    "n_scope": "N=1_only",
    "waiter_bitmap_peak": "110",
    "waiter_bitmap_final": "000",
    "terminal_ctx0": "region_done",
    "terminal_ctx1": "region_done",
    "terminal_ctx2": "region_done",
  },
  "06_contention_w6_backpressure": {
    "n_scope": "N=1_only",
    "waiter_bitmap_peak": "10",
    "waiter_bitmap_final": "00",
    "terminal_ctx0": "region_done",
    "terminal_ctx1": "region_done",
    "w6_ev_ctx0": "EV_DONE",
    "w6_ev_ctx1": "EV_DONE",
  },
  "07_conflict_armed_and_nested_fault": {
    "n_scope": "N>=1",
    "waiter_bitmap_peak": "00",
    "waiter_bitmap_final": "00",
    "terminal_ctx0": "FAILED",
    "terminal_ctx1": "FAILED",
    "w6_ev_ctx0": "EV_ERROR",
  },
  "08_conflict_ordering_violations": {
    "n_scope": "N>=1",
    "waiter_bitmap_peak": "00",
    "waiter_bitmap_final": "00",
    "terminal_ctx0": "FAILED",
    "terminal_ctx1": "FAILED",
    "w6_ev_ctx0": "EV_ERROR",
    "w6_ev_ctx1": "EV_ERROR",
  },
  "09_redirect_armed_parked_granted": {
    "n_scope": "N=1_only",
    "waiter_bitmap_peak": "10",
    "waiter_bitmap_final": "00",
    "terminal_ctx0": "region_done",
    "terminal_ctx1": "idle",
    "w6_ev_ctx0": "EV_DONE",
  },
  "10_cancel_parked_no_resume": {
    "n_scope": "N=1_only",
    "waiter_bitmap_peak": "10",
    "waiter_bitmap_final": "00",
    "terminal_ctx0": "region_done",
    "terminal_ctx1": "FAILED",
    "w6_ev_ctx0": "EV_DONE",
  },
  "11_cancel_grant_before_accept": {
    "n_scope": "N=1_only",
    "waiter_bitmap_peak": "10",
    "waiter_bitmap_final": "00",
    "terminal_ctx0": "FAILED",
    "terminal_ctx1": "region_done",
    "w6_ev_ctx0": "EV_ERROR",
    "w6_ev_ctx1": "EV_DONE",
  },
  "12_cancel_active_inflight_gen_guard": {
    "n_scope": "N=1_only",
    "waiter_bitmap_peak": "10",
    "waiter_bitmap_final": "00",
    "terminal_ctx0": "FAILED",
    "terminal_ctx1": "region_done",
    "w6_ev_ctx0": "EV_ERROR",
    "w6_ev_ctx1": "EV_DONE",
  },
}


def _load_c042_driver() -> Any:
  spec = importlib.util.spec_from_file_location("c042_shared_driver_c044", C042_DRIVER_PATH)
  assert spec is not None and spec.loader is not None
  mod = importlib.util.module_from_spec(spec)
  spec.loader.exec_module(mod)
  return mod


def _rvv_core_sources_bash(c042: Any) -> str:
  raw: str = c042._pcctx_sources_bash()
  lines = [ln for ln in raw.splitlines() if "/work/tb/percontext/tb_vme_pcctx.sv" not in ln]
  return "\n".join(lines).replace("PCCTX_SRCS=(", "RVV_CORE_SRCS=(")


def _extract_json(stdout: str, begin_marker: str, end_marker: str) -> dict[str, Any]:
  b = stdout.find(begin_marker)
  e = stdout.find(end_marker)
  if b < 0 or e < 0 or e <= b:
    raise RuntimeError(f"Markers {begin_marker}..{end_marker} missing:\n{stdout[-2500:]}")
  return dict(json.loads(stdout[b + len(begin_marker) : e].strip()))


def _verify_expectations(report: dict[str, Any]) -> list[str]:
  errors: list[str] = []
  cases = report.get("cases") or {}
  for cid, exp in MANDATORY_EXPECTATIONS.items():
    got = cases.get(cid)
    if not isinstance(got, dict):
      errors.append(f"missing case {cid}")
      continue
    if got.get("pass") is not True:
      errors.append(f"{cid}: pass={got.get('pass')!r}")
    for field, want in exp.items():
      if got.get(field) != want:
        errors.append(f"{cid}.{field}: expected {want!r}, got {got.get(field)!r}")
  c13 = cases.get("13_iface_n2_rr_free_instance")
  if not isinstance(c13, dict) or c13.get("pass") is not True:
    errors.append("13_iface_n2_rr_free_instance failed")
  return errors


def _sha256(path: Path) -> str:
  return hashlib.sha256(path.read_bytes()).hexdigest()


def _run_lease_tb(
  c042: Any, coralnpu_dir: Path, lease_sv_path: Path, build_dir: Path, out_dir: Path, label: str
) -> dict[str, Any]:
  build_dir.mkdir(parents=True, exist_ok=True)
  out_dir.mkdir(parents=True, exist_ok=True)
  (build_dir / "rvv_backend_config.svh").write_text(c042.RVV_CONFIG_SVH)
  wflags = " ".join(c042.VERILATOR_WARN_FLAGS)
  mdir = f"/work/build/obj_{label}"
  script = f"""
set -euo pipefail
export VERILATOR_ROOT=/opt/verilator
{_rvv_core_sources_bash(c042)}
/opt/verilator/bin/verilator --binary --sv --timescale 1ns/1ps -j 6 \\
  -O1 -MAKEFLAGS "OPT_FAST=-O0 OPT_SLOW=-O0" \\
  {wflags} \\
  --Mdir {mdir} --top-module tb_vme_region_lease \\
  -I/work/build -I"$RVV/inc" -I"$CC/include" \\
  -y "$RVV/design/Zvt" \\
  -y "$CVFPU/vendor/openc910/C910_RTL_FACTORY/gen_rtl/vfdsu/rtl" \\
  -y "$CVFPU/vendor/opene906/E906_RTL_FACTORY/gen_rtl/clk/rtl" \\
  /work/w6/c033_event_pkg.sv \\
  /work/w6/completion_bus.sv \\
  /work/w6/wait_record.sv \\
  /work/w6/event_table.sv \\
  /work/lease/vme_region_lease.sv \\
  "${{RVV_CORE_SRCS[@]}}" \\
  /work/tb/unit/tb_vme_region_lease.sv
set +e
{mdir}/Vtb_vme_region_lease
sim_rc=$?
echo "SIM_EXIT_CODE=$sim_rc"
exit 0
"""
  uid = os.getuid()
  gid = os.getgid()
  cmd = [
    "docker",
    "run",
    "--rm",
    "--network=none",
    "-u",
    f"{uid}:{gid}",
    "-v",
    f"{coralnpu_dir.resolve()}:/work/coralnpu:ro",
    "-v",
    f"{(H_ROOT / 'rtl/vme').resolve()}:/work/tb:ro",
    "-v",
    f"{W6_RTL_DIR.resolve()}:/work/w6:ro",
    "-v",
    f"{lease_sv_path.parent.resolve()}:/work/lease:ro",
    "-v",
    f"{c042.VENDOR_DIR.resolve()}:/work/vendor:ro",
    "-v",
    f"{c042.VERILATOR_DIR.resolve()}:/opt/verilator:ro",
    "-v",
    f"{build_dir.resolve()}:/work/build:rw",
    c042.IMAGE,
    "bash",
    "-c",
    script,
  ]
  res = subprocess.run(cmd, capture_output=True, text=True, timeout=300, check=False)
  (out_dir / f"{label}.log").write_text(res.stdout + "\n--- STDERR ---\n" + res.stderr)
  if res.returncode != 0:
    raise RuntimeError(
      f"Verilator build failed for {label} (rc={res.returncode}):\n"
      f"{res.stderr[-2500:]}\n{res.stdout[-1500:]}"
    )
  sim_rc = -1
  for ln in reversed(res.stdout.splitlines()):
    if ln.startswith("SIM_EXIT_CODE="):
      sim_rc = int(ln.split("=", 1)[1].strip())
      break
  report = _extract_json(res.stdout, "===C044_REGION_JSON_BEGIN===", "===C044_REGION_JSON_END===")
  report["sim_exit_code"] = sim_rc
  (out_dir / f"{label}.json").write_text(json.dumps(report, indent=2) + "\n")
  return report


def _apply_lease_mutant(mutant_patch: Path, dest_dir: Path) -> Path:
  dest_dir.mkdir(parents=True, exist_ok=True)
  target = dest_dir / "vme_region_lease.sv"
  shutil.copy2(LEASE_RTL, target)
  env = dict(os.environ)
  env["GIT_CEILING_DIRECTORIES"] = str(dest_dir.parent.resolve())
  res = subprocess.run(
    ["git", "apply", "--check", str(mutant_patch.resolve())],
    cwd=dest_dir,
    env=env,
    capture_output=True,
    text=True,
  )
  if res.returncode != 0:
    raise RuntimeError(f"Mutant {mutant_patch.name} --check failed:\n{res.stderr}")
  res = subprocess.run(
    ["git", "apply", str(mutant_patch.resolve())], cwd=dest_dir, env=env, capture_output=True, text=True
  )
  if res.returncode != 0:
    raise RuntimeError(f"Mutant {mutant_patch.name} apply failed:\n{res.stderr}")
  return target


def run_all(out_dir: Path, include_mutants: bool = True) -> dict[str, Any]:
  out_dir.mkdir(parents=True, exist_ok=True)
  c042 = _load_c042_driver()

  summary: dict[str, Any] = {
    "schema": "cn_c044_region_lease_summary/v1",
    "patch_0301_sha256": _sha256(PATCH_0301),
    "lease_rtl_sha256": _sha256(LEASE_RTL),
    "expectations_md_sha256": _sha256(EXPECTATIONS_MD),
    "mutant_sha256": {k: _sha256(p) for k, p in MUTANTS.items()},
  }

  with tempfile.TemporaryDirectory(prefix="c044_w3_") as tmp:
    tmp_p = Path(tmp)
    mat_dir = tmp_p / "mat"
    manifest = c042._materialize_coralnpu(mat_dir)
    coralnpu_dir = mat_dir / "coralnpu"
    summary["materialize_manifest_sha256"] = manifest.get("work_tree_digest", "")

    # Prepare clean + mutant lease RTL files, then run Verilator builds in parallel
    # (capped at 3 concurrent containers x -j 6 to stay well inside RAM/CPU budget).
    clean_dir = tmp_p / "clean_lease"
    clean_dir.mkdir()
    clean_sv = clean_dir / "vme_region_lease.sv"
    shutil.copy2(LEASE_RTL, clean_sv)

    jobs: list[tuple[str, Path, Path, str]] = [("clean", clean_sv, tmp_p / "build_clean", "c044_clean")]
    if include_mutants:
      for name, patch_path in MUTANTS.items():
        mdir = tmp_p / f"mut_{name}"
        msv = _apply_lease_mutant(patch_path, mdir)
        jobs.append((name, msv, tmp_p / f"build_mut_{name}", f"c044_mut_{name}"))

    results: dict[str, dict[str, Any]] = {}
    with ThreadPoolExecutor(max_workers=min(3, len(jobs))) as pool:
      futs = {
        key: pool.submit(_run_lease_tb, c042, coralnpu_dir, sv, bdir, out_dir, lbl)
        for key, sv, bdir, lbl in jobs
      }
      for key, fut in futs.items():
        results[key] = fut.result()

    clean_rep = results["clean"]
    exp_errs = _verify_expectations(clean_rep)
    clean_rep["expectation_errors"] = exp_errs
    summary["clean"] = clean_rep

    mutants_ok = True
    if include_mutants:
      m_reports: dict[str, Any] = {name: results[name] for name in MUTANTS}

      # Verify each mutant specifically killed its targeted cases!
      m1 = m_reports["waiter_on_accepted"]
      m1_killed = (
        m1["sim_exit_code"] != 0
        and m1["cases"]["03_contention_e1_park_wake_fifo"]["pass"] is False
        and m1["cases"]["03_contention_e1_park_wake_fifo"]["waiter_bitmap_peak"] == "00"
      )
      m2 = m_reports["cancel_direct_release"]
      m2_killed = (
        m2["sim_exit_code"] != 0
        and m2["cases"]["11_cancel_grant_before_accept"]["pass"] is False
        and m2["cases"]["11_cancel_grant_before_accept"]["drain_held_before_ack"] is False
        and m2["cases"]["12_cancel_active_inflight_gen_guard"]["pass"] is False
        and m2["cases"]["12_cancel_active_inflight_gen_guard"]["held_while_inflight"] is False
      )
      m3 = m_reports["cancel_publishes_region_done"]
      m3_killed = (
        m3["sim_exit_code"] != 0
        and m3["cases"]["11_cancel_grant_before_accept"]["pass"] is False
        and m3["cases"]["11_cancel_grant_before_accept"]["w6_ev_ctx0"] == "EV_DONE"
        and m3["cases"]["12_cancel_active_inflight_gen_guard"]["pass"] is False
        and m3["cases"]["12_cancel_active_inflight_gen_guard"]["w6_ev_ctx0"] == "EV_DONE"
      )
      m4 = m_reports["queue_before_park"]
      m4_killed = (
        m4["sim_exit_code"] != 0
        and m4["cases"]["03_contention_e1_park_wake_fifo"]["pass"] is False
        and m4["cases"]["03_contention_e1_park_wake_fifo"]["rvv_e2_while_parked"] >= 1
      )
      summary["mutants"] = m_reports
      summary["mutant_kills"] = {
        "waiter_on_accepted": m1_killed,
        "cancel_direct_release": m2_killed,
        "cancel_publishes_region_done": m3_killed,
        "queue_before_park": m4_killed,
      }
      mutants_ok = m1_killed and m2_killed and m3_killed and m4_killed

    summary["overall_pass"] = (
      clean_rep["overall_pass"] is True
      and clean_rep["sim_exit_code"] == 0
      and len(exp_errs) == 0
      and mutants_ok
    )

  (out_dir / "c044_summary.json").write_text(json.dumps(summary, indent=2) + "\n")
  return summary


def main(argv: list[str] | None = None) -> int:
  ap = argparse.ArgumentParser(description="C044 W3-03 region lease Verilator runner")
  ap.add_argument("--out", required=True, type=Path)
  ap.add_argument("--no-mutants", action="store_true")
  args = ap.parse_args(argv)
  res = run_all(args.out, include_mutants=not args.no_mutants)
  out_summary = {"overall_pass": res["overall_pass"], "mutant_kills": res.get("mutant_kills")}
  print(json.dumps(out_summary, indent=2))
  return 0 if res["overall_pass"] else 1


if __name__ == "__main__":
  sys.exit(main())
