"""C043 (W3-02) Verilator driver for RVV cfg/flags/LSU/cancel & paired negative proofs.

Materializes the pinned upstream `coralnpu` tree with the registered W2/W3/W4
patch series (including `patches/w3/0202-rvv-cfg-flags-lsu-cancel.patch`),
compiles and runs inside the locked container `coral-nexus-builder:c002` with
`--network=none` and caller UID/GID:
  1. `tb_rvv_cfg_flags.sv` (CTX=2 clean + CTX=1 sanity): Groups 1 (cfg) & 2 (flags).
  2. `tb_rvv_lsu_owner.sv` (CTX=2 clean over REAL C031 `lsu_mslot` + C029 `l1_bank`):
     Group 3 (LSU) — RVV masked/unmasked vle/vse, cross-Context backpressure/OOO,
     Zvt vtle/vtse owner/txn/gen round-trip & foreign-owner reject.
  3. `tb_rvv_owner_cancel.sv` (`-DC043_FULL_CANCEL` over REAL C031 `lsu_mslot` + `l1_bank`):
     Group 4 (cancel) — in-flight LSU non-drop, credit conservation, unaccepted purge,
     peer survival until Group fail-stop, same-beat ctx_generation invalidation.
  4. Paired negative mutant 1 (`0202-cancel-clear-inflight.patch`): MUST FAIL Group 4.
  5. Paired negative mutant 2 (`0202-strip-lsu-rsp-owner.patch`): MUST FAIL Group 3.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[5]
H_ROOT = REPO_ROOT / "hardware/coral_nexus"
C042_DRIVER_PATH = H_ROOT / "rtl/vme/percontext/tb_driver.py"
PATCH_0202 = H_ROOT / "patches/w3/0202-rvv-cfg-flags-lsu-cancel.patch"
MUTANT_CANCEL = H_ROOT / "patches/w3/mutants/0202-cancel-clear-inflight.patch"
MUTANT_OWNER = H_ROOT / "patches/w3/mutants/0202-strip-lsu-rsp-owner.patch"
MUTANT_PARENT = H_ROOT / "patches/w3/mutants/0202-strip-parent-key.patch"
MEM_RTL_DIR = H_ROOT / "rtl/memory"


def _load_c042_driver() -> Any:
  spec = importlib.util.spec_from_file_location("c042_shared_driver", C042_DRIVER_PATH)
  assert spec is not None and spec.loader is not None
  mod = importlib.util.module_from_spec(spec)
  spec.loader.exec_module(mod)
  return mod


def _rvv_core_sources_bash(c042: Any) -> str:
  raw: str = c042._pcctx_sources_bash()
  # Replace the C042 TB entry with RVV_CORE_SRCS array for reuse across C043 benches.
  lines = [ln for ln in raw.splitlines() if "/work/tb/percontext/tb_vme_pcctx.sv" not in ln]
  return "\n".join(lines).replace("PCCTX_SRCS=(", "RVV_CORE_SRCS=(")


def _run_in_container_with_mem(
  c042: Any, coralnpu_dir: Path, build_dir: Path, script: str, timeout_s: int = 300
) -> subprocess.CompletedProcess[str]:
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
    f"{MEM_RTL_DIR.resolve()}:/work/mem:ro",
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
  return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout_s, check=False)


def _extract_json(stdout: str, begin_marker: str, end_marker: str) -> dict[str, Any]:
  b = stdout.find(begin_marker)
  e = stdout.find(end_marker)
  if b < 0 or e < 0 or e <= b:
    raise RuntimeError(f"Markers {begin_marker}..{end_marker} missing:\n{stdout[-2000:]}")
  return dict(json.loads(stdout[b + len(begin_marker) : e].strip()))


def _run_tb(
  c042: Any,
  coralnpu_dir: Path,
  build_dir: Path,
  out_dir: Path,
  top_module: str,
  tb_rel_path: str,
  begin_marker: str,
  end_marker: str,
  label: str,
  include_c031_mem: bool = False,
  extra_vflags: list[str] | None = None,
) -> dict[str, Any]:
  build_dir.mkdir(parents=True, exist_ok=True)
  out_dir.mkdir(parents=True, exist_ok=True)
  (build_dir / "rvv_backend_config.svh").write_text(c042.RVV_CONFIG_SVH)
  wflags = " ".join(c042.VERILATOR_WARN_FLAGS + (extra_vflags or []))
  mdir = f"/work/build/obj_{label}"
  mem_srcs = (
    "/work/mem/c029_params_pkg.sv /work/mem/c031_lsu_pkg.sv /work/mem/l1_bank.sv"
    " /work/mem/cu_v4_cross_order_gate.sv /work/mem/lsu_mslot.sv"
    if include_c031_mem
    else ""
  )
  script = f"""
set -euo pipefail
export VERILATOR_ROOT=/opt/verilator
{_rvv_core_sources_bash(c042)}
/opt/verilator/bin/verilator --binary --sv --timescale 1ns/1ps -j "$(nproc)" \\
  -O1 -MAKEFLAGS "OPT_FAST=-O0 OPT_SLOW=-O0" \\
  {wflags} \\
  --Mdir {mdir} --top-module {top_module} \\
  -I/work/build -I"$RVV/inc" -I"$CC/include" \\
  -y "$RVV/design/Zvt" \\
  -y "$CVFPU/vendor/openc910/C910_RTL_FACTORY/gen_rtl/vfdsu/rtl" \\
  -y "$CVFPU/vendor/opene906/E906_RTL_FACTORY/gen_rtl/clk/rtl" \\
  {mem_srcs} \\
  "${{RVV_CORE_SRCS[@]}}" \\
  /work/tb/{tb_rel_path}
set +e
{mdir}/V{top_module}
sim_rc=$?
echo "SIM_EXIT_CODE=$sim_rc"
exit 0
"""
  res = _run_in_container_with_mem(c042, coralnpu_dir, build_dir, script, timeout_s=300)
  (out_dir / f"{label}.log").write_text(res.stdout + "\n--- STDERR ---\n" + res.stderr)
  if res.returncode != 0:
    raise RuntimeError(
      f"Verilator build failed for {label} (rc={res.returncode}):\n"
      f"{res.stderr[-2500:]}\n{res.stdout[-1500:]}"
    )
  report = _extract_json(res.stdout, begin_marker, end_marker)
  report["sim_exit_code"] = (
    int(res.stdout.split("SIM_EXIT_CODE=")[-1].splitlines()[0].strip())
    if "SIM_EXIT_CODE=" in res.stdout
    else -1
  )
  (out_dir / f"{label}.json").write_text(json.dumps(report, indent=2) + "\n")
  return report


def run_all(out_dir: Path, include_c1: bool = True, include_mutants: bool = True) -> dict[str, Any]:
  c042 = _load_c042_driver()
  out_dir.mkdir(parents=True, exist_ok=True)
  with tempfile.TemporaryDirectory(prefix="c043_w3_") as td:
    tmp = Path(td)
    clean_src = tmp / "clean_src"
    clean_build = tmp / "clean_build"
    clean_manifest = c042._materialize_coralnpu(clean_src)
    clean_coralnpu = clean_src / "coralnpu"

    cfg_flags_c2 = _run_tb(
      c042,
      clean_coralnpu,
      clean_build,
      out_dir,
      top_module="tb_rvv_cfg_flags",
      tb_rel_path="unit/tb_rvv_cfg_flags.sv",
      begin_marker="CFG_FLAGS_JSON_BEGIN",
      end_marker="CFG_FLAGS_JSON_END",
      label="cfg_flags_c2",
      include_c031_mem=False,
      extra_vflags=["-GCTX=2"],
    )

    cfg_flags_c1: dict[str, Any] | None = None
    if include_c1:
      cfg_flags_c1 = _run_tb(
        c042,
        clean_coralnpu,
        clean_build,
        out_dir,
        top_module="tb_rvv_cfg_flags",
        tb_rel_path="unit/tb_rvv_cfg_flags.sv",
        begin_marker="CFG_FLAGS_JSON_BEGIN",
        end_marker="CFG_FLAGS_JSON_END",
        label="cfg_flags_c1",
        include_c031_mem=False,
        extra_vflags=["-GCTX=1"],
      )

    lsu_owner_c2 = _run_tb(
      c042,
      clean_coralnpu,
      clean_build,
      out_dir,
      top_module="tb_rvv_lsu_owner",
      tb_rel_path="unit/tb_rvv_lsu_owner.sv",
      begin_marker="LSU_OWNER_JSON_BEGIN",
      end_marker="LSU_OWNER_JSON_END",
      label="lsu_owner_c2",
      include_c031_mem=True,
    )

    owner_cancel_c2 = _run_tb(
      c042,
      clean_coralnpu,
      clean_build,
      out_dir,
      top_module="tb_rvv_owner_cancel",
      tb_rel_path="unit/tb_rvv_owner_cancel.sv",
      begin_marker="OWNER_CANCEL_JSON_BEGIN",
      end_marker="OWNER_CANCEL_JSON_END",
      label="owner_cancel_c2",
      include_c031_mem=True,
      extra_vflags=["-DC043_FULL_CANCEL"],
    )

    mutant_cancel: dict[str, Any] | None = None
    mutant_owner: dict[str, Any] | None = None
    if include_mutants:
      mc_src = tmp / "mutant_cancel_src"
      mc_build = tmp / "mutant_cancel_build"
      c042._materialize_coralnpu(mc_src, extra_patch=MUTANT_CANCEL)
      mutant_cancel = _run_tb(
        c042,
        mc_src / "coralnpu",
        mc_build,
        out_dir,
        top_module="tb_rvv_owner_cancel",
        tb_rel_path="unit/tb_rvv_owner_cancel.sv",
        begin_marker="OWNER_CANCEL_JSON_BEGIN",
        end_marker="OWNER_CANCEL_JSON_END",
        label="mutant_cancel_clear_inflight",
        include_c031_mem=True,
        extra_vflags=["-DC043_FULL_CANCEL"],
      )

      mo_src = tmp / "mutant_owner_src"
      mo_build = tmp / "mutant_owner_build"
      c042._materialize_coralnpu(mo_src, extra_patch=MUTANT_OWNER)
      mutant_owner = _run_tb(
        c042,
        mo_src / "coralnpu",
        mo_build,
        out_dir,
        top_module="tb_rvv_lsu_owner",
        tb_rel_path="unit/tb_rvv_lsu_owner.sv",
        begin_marker="LSU_OWNER_JSON_BEGIN",
        end_marker="LSU_OWNER_JSON_END",
        label="mutant_strip_lsu_rsp_owner",
        include_c031_mem=True,
      )

    mutant_parent: dict[str, Any] | None = None
    if include_mutants:
      mp_src = tmp / "mutant_parent_src"
      mp_build = tmp / "mutant_parent_build"
      c042._materialize_coralnpu(mp_src, extra_patch=MUTANT_PARENT)
      mutant_parent = _run_tb(
        c042,
        mp_src / "coralnpu",
        mp_build,
        out_dir,
        top_module="tb_rvv_lsu_owner",
        tb_rel_path="unit/tb_rvv_lsu_owner.sv",
        begin_marker="LSU_OWNER_JSON_BEGIN",
        end_marker="LSU_OWNER_JSON_END",
        label="mutant_strip_parent_key",
        include_c031_mem=True,
      )

    summary = {
      "schema": "cn_w3_c043_summary/v1",
      "patch_0202_sha256": c042._sha256_file(PATCH_0202),
      "mutant_cancel_sha256": c042._sha256_file(MUTANT_CANCEL),
      "mutant_owner_sha256": c042._sha256_file(MUTANT_OWNER),
      "mutant_parent_sha256": c042._sha256_file(MUTANT_PARENT),
      "materialize_manifest_sha256": c042._sha256_file(clean_src / "materialize_manifest.json"),
      "materialize_patches": clean_manifest.get("patches_applied", []),
      "cfg_flags_c2": cfg_flags_c2,
      "cfg_flags_c1": cfg_flags_c1,
      "lsu_owner_c2": lsu_owner_c2,
      "owner_cancel_c2": owner_cancel_c2,
      "mutant_cancel_clear_inflight": mutant_cancel,
      "mutant_strip_lsu_rsp_owner": mutant_owner,
      "mutant_strip_parent_key": mutant_parent,
      "overall_pass": (
        bool(cfg_flags_c2.get("overall_pass"))
        and (cfg_flags_c1 is None or bool(cfg_flags_c1.get("overall_pass")))
        and bool(lsu_owner_c2.get("overall_pass"))
        and bool(owner_cancel_c2.get("overall_pass"))
        and (
          mutant_cancel is None
          or (
            mutant_cancel.get("overall_pass") is False
            and mutant_cancel["cases"]["4a_cancel_inflight"]["pass"] is False
          )
        )
        and (
          mutant_owner is None
          or (
            mutant_owner.get("overall_pass") is False
            and (
              mutant_owner["cases"]["3b_bp_ooo"]["pass"] is False
              or mutant_owner["cases"]["3c_vme_lsu"]["pass"] is False
            )
          )
        )
        and (
          mutant_parent is None
          or (
            mutant_parent.get("overall_pass") is False
            and (
              mutant_parent["cases"]["3f_parent_reject"]["pass"] is False
              or mutant_parent["cases"]["3d_ctx1_parent"]["pass"] is False
            )
          )
        )
      ),
    }
    (out_dir / "c043_summary.json").write_text(json.dumps(summary, indent=2) + "\n")
    return summary


def main(argv: list[str] | None = None) -> int:
  p = argparse.ArgumentParser(description="Run C043 (W3-02) RVV cfg/flags/LSU/cancel verification")
  p.add_argument("--out", required=True, type=Path, help="Output directory for reports/logs")
  p.add_argument("--no-c1", action="store_true")
  p.add_argument("--no-mutants", action="store_true")
  args = p.parse_args(argv)
  res = run_all(args.out, include_c1=not args.no_c1, include_mutants=not args.no_mutants)
  print(json.dumps({"overall_pass": res["overall_pass"], "out": str(args.out)}, indent=2))
  return 0 if res["overall_pass"] else 1


if __name__ == "__main__":
  sys.exit(main())
