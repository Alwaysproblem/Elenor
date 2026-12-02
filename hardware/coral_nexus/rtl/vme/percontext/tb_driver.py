"""C042 (W3-02) Verilator driver for per-Context RVV/VME unit and negative proofs.

Materializes the pinned upstream `coralnpu` tree with the registered W2/W3/W4
patch series, compiles and runs:
  1. Direct unit testbenches: `tb_rvv_rob_slice.sv` and `tb_rvv_owner_cancel.sv`.
  2. Full `RvvCore` multi-Context testbench: `tb_vme_pcctx.sv` for C2 (CTX=2)
     and C1 (CTX=1), checking exact write-event sequences and fflags bitmaps
     across all 5 directed cases (a)-(e).
  3. Paired negative proof: applies `patches/w3/mutants/0201-strip-fifo-owner.patch`
     to a fresh materialized tree and re-runs `tb_vme_pcctx.sv` (CTX=2),
     verifying cases (a) and (d) FAIL before the clean RTL PASS.

All compilation and execution run inside the locked container image
`coral-nexus-builder:c002` with `--network=none` and caller UID/GID.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

IMAGE = "coral-nexus-builder:c002"
REPO_ROOT = Path(__file__).resolve().parents[5]
H_ROOT = REPO_ROOT / "hardware/coral_nexus"
SOURCES_TOOL = H_ROOT / "scripts/lib/sources_tool.py"
SOURCES_LOCK = H_ROOT / "env/sources.lock"
MUTANT_PATCH = H_ROOT / "patches/w3/mutants/0201-strip-fifo-owner.patch"
TB_PCCTX = H_ROOT / "rtl/vme/percontext/tb_vme_pcctx.sv"
TB_ROB_SLICE = H_ROOT / "rtl/vme/unit/tb_rvv_rob_slice.sv"
TB_OWNER_CANCEL = H_ROOT / "rtl/vme/unit/tb_rvv_owner_cancel.sv"
VENDOR_DIR = REPO_ROOT / "out/coral_nexus/cache/w2_bazel/vendor"
VERILATOR_DIR = REPO_ROOT / "out/coral_nexus/cache/cn_abi_stub/verilator-5.052"

RVV_CONFIG_SVH = """\
`ifndef RVV_CONFIG_SVH
`define RVV_CONFIG_SVH
`define DISPATCH3
`define VLEN_128
`define TB_SUPPORT
`define ZVE32F_ON
`define ZVFBFWMA_ON
`define ZVT_ON
`define ZVTBF16FMM_ON
`define UNMK_USCS_LOAD_NOHANDSHAKE
`define ARBITER_ON
`endif
"""

VERILATOR_WARN_FLAGS = [
  "-Wno-WIDTH",
  "-Wno-LITENDIAN",
  "-Wno-UNOPTFLAT",
  "-Wno-DECLFILENAME",
  "-Wno-UNUSED",
  "-Wno-UNDRIVEN",
  "-Wno-PINCONNECTEMPTY",
  "-Wno-PINMISSING",
  "-Wno-BLKSEQ",
  "-Wno-CASEINCOMPLETE",
  "-Wno-CASEOVERLAP",
  "-Wno-MODDUP",
  "-Wno-IMPLICIT",
  "-Wno-ALWCOMBORDER",
  "-Wno-ASSIGNIN",
  "-Wno-MULTIDRIVEN",
  "-Wno-CMPCONST",
  "-Wno-UNSIGNED",
  "-Wno-SYNCASYNCNET",
  "-Wno-SELRANGE",
  "-Wno-VARHIDDEN",
  "-Wno-LATCH",
  "-Wno-WIDTHEXPAND",
  "-Wno-WIDTHTRUNC",
  "-Wno-CASEX",
]


def _sha256_file(path: Path) -> str:
  h = hashlib.sha256()
  with path.open("rb") as f:
    for chunk in iter(lambda: f.read(65536), b""):
      h.update(chunk)
  return h.hexdigest()


def _materialize_coralnpu(dest: Path, extra_patch: Path | None = None) -> dict[str, Any]:
  cmd = [
    sys.executable,
    str(SOURCES_TOOL),
    "materialize",
    "--lock",
    str(SOURCES_LOCK),
    "--out",
    str(dest),
    "--sources",
    "coralnpu",
  ]
  res = subprocess.run(cmd, capture_output=True, text=True, check=False)
  if res.returncode != 0:
    raise RuntimeError(f"materialize failed ({res.returncode}):\n{res.stderr}\n{res.stdout}")
  manifest = json.loads((dest / "materialize_manifest.json").read_text())
  if extra_patch is not None:
    target = dest / "coralnpu"
    git_env = {**os.environ, "GIT_CEILING_DIRECTORIES": str(target.parent)}
    ap = subprocess.run(
      ["git", "apply", "--verbose", str(extra_patch.resolve())],
      cwd=str(target),
      env=git_env,
      capture_output=True,
      text=True,
      check=False,
    )
    if ap.returncode != 0 or "Skipped patch" in (ap.stdout + ap.stderr):
      raise RuntimeError(f"mutant patch apply failed ({ap.returncode}):\n{ap.stderr}\n{ap.stdout}")
  return manifest


def _run_in_container(
  coralnpu_dir: Path, build_dir: Path, script: str, timeout_s: int = 300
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
    f"{VENDOR_DIR.resolve()}:/work/vendor:ro",
    "-v",
    f"{VERILATOR_DIR.resolve()}:/opt/verilator:ro",
    "-v",
    f"{build_dir.resolve()}:/work/build:rw",
    IMAGE,
    "bash",
    "-c",
    script,
  ]
  return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout_s, check=False)


def _extract_pcctx_json(stdout: str) -> dict[str, Any]:
  begin = stdout.find("PCCTX_JSON_BEGIN")
  end = stdout.find("PCCTX_JSON_END")
  if begin < 0 or end < 0 or end <= begin:
    raise RuntimeError(f"PCCTX_JSON markers missing from stdout:\n{stdout[-2000:]}")
  payload = stdout[begin + len("PCCTX_JSON_BEGIN") : end].strip()
  return dict(json.loads(payload))


def _pcctx_sources_bash() -> str:
  return """
RVV=/work/coralnpu/hdl/verilog/rvv
VND=/work/vendor
CVFPU="$VND/+coralnpu_deps_ext+cvfpu"
CC="$VND/+coralnpu_deps_ext+common_cells"
FMVP="$VND/+coralnpu_deps_ext+fpu_div_sqrt_mvp"
PCCTX_SRCS=(
  /work/build/rvv_backend_config.svh
  "$CC/include/common_cells/registers.svh"
  "$CC/src/cf_math_pkg.sv"
  "$CC/src/lzc.sv"
  "$CC/src/rr_arb_tree.sv"
  "$CVFPU/src/fpnew_pkg.sv"
  "$CVFPU/src/fpnew_classifier.sv"
  "$CVFPU/src/fpnew_rounding.sv"
  "$CVFPU/vendor/cvw/fma/fmalza.sv"
  "$CVFPU/src/fpnew_fma.sv"
  "$CVFPU/src/fpnew_fma_multi.sv"
  "$CVFPU/src/fpnew_cast_multi.sv"
  "$CVFPU/src/fpnew_noncomp.sv"
  "$FMVP/hdl/defs_div_sqrt_mvp.sv"
  "$FMVP/hdl/control_mvp.sv"
  "$FMVP/hdl/div_sqrt_mvp_wrapper.sv"
  "$FMVP/hdl/div_sqrt_top_mvp.sv"
  "$FMVP/hdl/iteration_div_sqrt_mvp.sv"
  "$FMVP/hdl/norm_div_sqrt_mvp.sv"
  "$FMVP/hdl/nrbd_nrsc_mvp.sv"
  "$FMVP/hdl/preprocess_mvp.sv"
  "$CVFPU/src/fpnew_divsqrt_th_64_multi.sv"
  "$RVV/inc/rvv_backend_define.svh"
  "$RVV/inc/rvv_backend.svh"
  "$RVV/common/adder.sv"
  "$RVV/common/arb_round_robin.sv"
  "$RVV/common/barrel_shifter.sv"
  "$RVV/common/brent_kung_prefix_sum_16.sv"
  "$RVV/common/cdffr.sv"
  "$RVV/common/clz.sv"
  "$RVV/common/compressor_3to2.sv"
  "$RVV/common/compressor_4to2.sv"
  "$RVV/common/compressor_tree_8to2.sv"
  "$RVV/common/compressor_tree_16to2_dadda.sv"
  "$RVV/common/dff.sv"
  "$RVV/common/edff.sv"
  "$RVV/common/handshake_ff.sv"
  "$RVV/common/handshake_multi_fifo.sv"
  "$RVV/common/handshake_multistage_ctrl.sv"
  "$RVV/common/intdivider.sv"
  "$RVV/common/multi_fifo.sv"
  "$RVV/common/prefix_adder_han_carlson_64b.sv"
  "$RVV/common/prefix_adder_han_carlson_simd32.sv"
  "$RVV/common/priority_encoder_tree.sv"
  "$RVV/common/compound_incrementer_simd32.sv"
  "$RVV/design/Aligner.sv"
  "$RVV/design/RvvFrontEnd.sv"
  "$RVV/design/rvv_backend_decode_unit_ari.sv"
  "$RVV/design/rvv_backend_decode_unit_lsu.sv"
  "$RVV/design/rvv_backend_decode_unit.sv"
  "$RVV/design/rvv_backend_decode.sv"
  "$RVV/design/rvv_backend_decode_unit_ari_de2.sv"
  "$RVV/design/rvv_backend_decode_unit_lsu_de2.sv"
  "$RVV/design/rvv_backend_decode_unit_de2.sv"
  "$RVV/design/rvv_backend_decode_ctrl.sv"
  "$RVV/design/rvv_backend_decode_de2.sv"
  "$RVV/design/rvv_backend_dispatch_raw_uop_rob.sv"
  "$RVV/design/rvv_backend_dispatch_raw_uop_uop.sv"
  "$RVV/design/rvv_backend_dispatch_structure_hazard.sv"
  "$RVV/design/rvv_backend_dispatch_operand.sv"
  "$RVV/design/rvv_backend_dispatch_bypass.sv"
  "$RVV/design/rvv_backend_dispatch_ctrl.sv"
  "$RVV/design/rvv_backend_dispatch_opr_byte_type.sv"
  "$RVV/design/rvv_backend_dispatch.sv"
  "$RVV/design/rvv_backend_alu_shift_datapath.sv"
  "$RVV/design/rvv_backend_alu_unit_addsub.sv"
  "$RVV/design/rvv_backend_alu_unit_shift.sv"
  "$RVV/design/rvv_backend_alu_unit_mask_viota.sv"
  "$RVV/design/rvv_backend_alu_unit_mask.sv"
  "$RVV/design/rvv_backend_alu_unit_other.sv"
  "$RVV/design/rvv_backend_alu_unit_execution_p1.sv"
  "$RVV/design/rvv_backend_alu_unit.sv"
  "$RVV/design/rvv_backend_alu.sv"
  "$RVV/design/rvv_backend_mac_unit.sv"
  "$RVV/design/rvv_backend_mul_unit_mul8.sv"
  "$RVV/design/rvv_backend_mulmac.sv"
  "$RVV/design/rvv_backend_div_unit_divider.sv"
  "$RVV/design/rvv_backend_div_unit.sv"
  "$RVV/design/rvv_backend_fdiv_unit.sv"
  "$RVV/design/rvv_backend_div.sv"
  "$RVV/design/rvv_backend_sqrt7_rec7.sv"
  "$RVV/design/rvv_backend_falu_unit.sv"
  "$RVV/design/rvv_backend_falu.sv"
  "$RVV/design/rvv_backend_pmtrdt_unit_reduction_alu.sv"
  "$RVV/design/rvv_backend_pmtrdt_unit_reduction.sv"
  "$RVV/design/rvv_backend_pmtrdt_unit_permutation.sv"
  "$RVV/design/rvv_backend_freduction.sv"
  "$RVV/design/rvv_backend_pmtrdt_unit.sv"
  "$RVV/design/rvv_backend_pmtrdt.sv"
  "$RVV/design/rvv_backend_lsu_remap.sv"
  "$RVV/design/rvv_backend_arb.sv"
  "$RVV/design/rvv_backend_rob.sv"
  "$RVV/design/rvv_backend_retire_waw.sv"
  "$RVV/design/rvv_backend_retire.sv"
  "$RVV/design/rvv_backend_vrf_reg.sv"
  "$RVV/design/rvv_backend_vrf.sv"
  "$RVV/design/Zvt/zvt_ctrl.sv"
  "$RVV/design/Zvt/zvt_mt.sv"
  "$RVV/design/Zvt/zvt_pe_adder.sv"
  "$RVV/design/Zvt/zvt_pe_mulbulk.sv"
  "$RVV/design/Zvt/zvt_pe_block.sv"
  "$RVV/design/Zvt/zvt_pe_array.sv"
  "$RVV/design/Zvt/zvt.sv"
  "$RVV/design/rvv_backend.sv"
  "$RVV/design/RvvCore.sv"
  /work/tb/percontext/tb_vme_pcctx.sv
)
"""


def run_unit_tbs(coralnpu_dir: Path, build_dir: Path, out_dir: Path) -> dict[str, Any]:
  build_dir.mkdir(parents=True, exist_ok=True)
  (build_dir / "rvv_backend_config.svh").write_text(RVV_CONFIG_SVH)
  wflags = " ".join(VERILATOR_WARN_FLAGS)
  script = f"""
set -euo pipefail
export VERILATOR_ROOT=/opt/verilator
RVV=/work/coralnpu/hdl/verilog/rvv
CVFPU=/work/vendor/+coralnpu_deps_ext+cvfpu
CC=/work/vendor/+coralnpu_deps_ext+common_cells
COMMON=(
  --binary --sv --timescale 1ns/1ps -j "$(nproc)"
  -O1 -MAKEFLAGS "OPT_FAST=-O0 OPT_SLOW=-O0"
  {wflags} -I/work/build -I"$RVV/inc" -I"$CC/include"
)

/opt/verilator/bin/verilator "${{COMMON[@]}}" \\
  --Mdir /work/build/obj_rob_slice --top-module tb_rvv_rob_slice \\
  /work/build/rvv_backend_config.svh \\
  "$CC/src/cf_math_pkg.sv" "$CVFPU/src/fpnew_pkg.sv" \\
  "$RVV/inc/rvv_backend_define.svh" "$RVV/inc/rvv_backend.svh" \\
  "$RVV/common/cdffr.sv" "$RVV/common/dff.sv" "$RVV/common/edff.sv" "$RVV/common/multi_fifo.sv" \\
  "$RVV/design/rvv_backend_rob.sv" \\
  /work/tb/unit/tb_rvv_rob_slice.sv
/work/build/obj_rob_slice/Vtb_rvv_rob_slice

/opt/verilator/bin/verilator "${{COMMON[@]}}" -DCN_FLUSH_GEN_WIDTH=2 \\
  --Mdir /work/build/obj_rob_slice_w2 --top-module tb_rvv_rob_slice \\
  /work/build/rvv_backend_config.svh \\
  "$CC/src/cf_math_pkg.sv" "$CVFPU/src/fpnew_pkg.sv" \\
  "$RVV/inc/rvv_backend_define.svh" "$RVV/inc/rvv_backend.svh" \\
  "$RVV/common/cdffr.sv" "$RVV/common/dff.sv" "$RVV/common/edff.sv" "$RVV/common/multi_fifo.sv" \\
  "$RVV/design/rvv_backend_rob.sv" \\
  /work/tb/unit/tb_rvv_rob_slice.sv
echo "=== ROB_SLICE_W2_BEGIN ==="
/work/build/obj_rob_slice_w2/Vtb_rvv_rob_slice
echo "=== ROB_SLICE_W2_END ==="

/opt/verilator/bin/verilator "${{COMMON[@]}}" \\
  --Mdir /work/build/obj_owner_cancel --top-module tb_rvv_owner_cancel \\
  /work/build/rvv_backend_config.svh \\
  "$CC/src/cf_math_pkg.sv" "$CVFPU/src/fpnew_pkg.sv" \\
  "$RVV/inc/rvv_backend_define.svh" "$RVV/inc/rvv_backend.svh" \\
  "$RVV/common/cdffr.sv" "$RVV/common/dff.sv" "$RVV/common/edff.sv" "$RVV/common/multi_fifo.sv" \\
  "$RVV/design/rvv_backend_rob.sv" \\
  "$RVV/design/rvv_backend_retire_waw.sv" \\
  "$RVV/design/rvv_backend_retire.sv" \\
  "$RVV/design/rvv_backend_vrf_reg.sv" \\
  "$RVV/design/rvv_backend_vrf.sv" \\
  /work/tb/unit/tb_rvv_owner_cancel.sv
/work/build/obj_owner_cancel/Vtb_rvv_owner_cancel
"""
  res = _run_in_container(coralnpu_dir, build_dir, script, timeout_s=180)
  out_dir.mkdir(parents=True, exist_ok=True)
  (out_dir / "unit_tbs.log").write_text(res.stdout + "\n--- STDERR ---\n" + res.stderr)
  w2_seg = ""
  if "=== ROB_SLICE_W2_BEGIN ===" in res.stdout and "=== ROB_SLICE_W2_END ===" in res.stdout:
    w2_seg = res.stdout.split("=== ROB_SLICE_W2_BEGIN ===", 1)[1].split("=== ROB_SLICE_W2_END ===", 1)[0]
  report = {
    "schema": "cn_w3_unit_tbs/v1",
    "exit_code": res.returncode,
    "rob_slice_pass": "TB_RVV_ROB_SLICE: PASS" in res.stdout.split("=== ROB_SLICE_W2_BEGIN ===", 1)[0],
    "rob_slice_wrap2_pass": (
      "TB_RVV_ROB_SLICE: PASS" in w2_seg and "CN_FLUSH_GEN_WIDTH=2, NUM_EPOCHS=4" in w2_seg
    ),
    "owner_cancel_pass": "TB_RVV_OWNER_CANCEL: PASS" in res.stdout,
  }
  (out_dir / "unit_tbs.json").write_text(json.dumps(report, indent=2) + "\n")
  return report


def run_pcctx(
  coralnpu_dir: Path,
  build_dir: Path,
  out_dir: Path,
  ctx_count: int,
  label: str,
  extra_vflags: list[str] | None = None,
) -> dict[str, Any]:
  build_dir.mkdir(parents=True, exist_ok=True)
  (build_dir / "rvv_backend_config.svh").write_text(RVV_CONFIG_SVH)
  wflags = " ".join(VERILATOR_WARN_FLAGS + (extra_vflags or []))
  mdir = f"/work/build/obj_pcctx_{label}_c{ctx_count}"
  json_in_build = f"/work/build/pcctx_{label}_c{ctx_count}.json"
  script = f"""
set -euo pipefail
export VERILATOR_ROOT=/opt/verilator
{_pcctx_sources_bash()}
/opt/verilator/bin/verilator --binary --sv --timescale 1ns/1ps -j "$(nproc)" \\
  -O1 -MAKEFLAGS "OPT_FAST=-O0 OPT_SLOW=-O0" \\
  {wflags} \\
  --Mdir {mdir} --top-module tb_vme_pcctx -GCTX={ctx_count} \\
  -I/work/build -I"$RVV/inc" -I"$CC/include" \\
  -y "$RVV/design/Zvt" \\
  -y "$CVFPU/vendor/openc910/C910_RTL_FACTORY/gen_rtl/vfdsu/rtl" \\
  -y "$CVFPU/vendor/opene906/E906_RTL_FACTORY/gen_rtl/clk/rtl" \\
  "${{PCCTX_SRCS[@]}}"
set +e
{mdir}/Vtb_vme_pcctx +JSON_OUT={json_in_build}
sim_rc=$?
echo "SIM_EXIT_CODE=$sim_rc"
exit 0
"""
  res = _run_in_container(coralnpu_dir, build_dir, script, timeout_s=420)
  out_dir.mkdir(parents=True, exist_ok=True)
  log_path = out_dir / f"pcctx_{label}_c{ctx_count}.log"
  log_path.write_text(res.stdout + "\n--- STDERR ---\n" + res.stderr)
  if res.returncode != 0:
    raise RuntimeError(
      f"Verilator build failed for {label} c{ctx_count} ({res.returncode}):\n{res.stderr[-2000:]}"
    )
  report = _extract_pcctx_json(res.stdout)
  report["label"] = label
  report["log"] = str(log_path)
  out_json = out_dir / f"pcctx_{label}_c{ctx_count}.json"
  out_json.write_text(json.dumps(report, indent=2) + "\n")
  return report


def run_all(out_dir: Path, include_c1: bool = True, include_mutant: bool = True) -> dict[str, Any]:
  out_dir.mkdir(parents=True, exist_ok=True)
  with tempfile.TemporaryDirectory(prefix="c042_w3_") as tmp_s:
    tmp = Path(tmp_s)
    clean_mat = tmp / "clean_src"
    clean_build = tmp / "clean_build"
    clean_manifest = _materialize_coralnpu(clean_mat)
    clean_coralnpu = clean_mat / "coralnpu"

    unit_report = run_unit_tbs(clean_coralnpu, clean_build, out_dir)
    c2_clean = run_pcctx(clean_coralnpu, clean_build, out_dir, ctx_count=2, label="clean")
    c2_rollover_w2 = run_pcctx(
      clean_coralnpu,
      clean_build,
      out_dir,
      ctx_count=2,
      label="clean_wrap_w2",
      extra_vflags=["-DCN_FLUSH_GEN_WIDTH=2"],
    )
    c1_clean: dict[str, Any] | None = None
    if include_c1:
      c1_clean = run_pcctx(clean_coralnpu, clean_build, out_dir, ctx_count=1, label="clean")

    mutant_report: dict[str, Any] | None = None
    if include_mutant:
      mut_mat = tmp / "mut_src"
      mut_build = tmp / "mut_build"
      _materialize_coralnpu(mut_mat, extra_patch=MUTANT_PATCH)
      mutant_report = run_pcctx(
        mut_mat / "coralnpu", mut_build, out_dir, ctx_count=2, label="mutant_strip_fifo_owner"
      )

  mutant_killed = False
  if mutant_report is not None:
    cases = mutant_report.get("cases", {})
    a_failed = not cases.get("a_same_rd_dual_write", {}).get("pass", True)
    d_failed = not cases.get("d_single_ctx_cancel", {}).get("pass", True)
    mutant_killed = bool(a_failed and d_failed and not mutant_report.get("all_pass", True))

  overall_pass = (
    unit_report["rob_slice_pass"]
    and unit_report["rob_slice_wrap2_pass"]
    and unit_report["owner_cancel_pass"]
    and bool(c2_clean.get("all_pass"))
    and bool(c2_rollover_w2.get("all_pass"))
    and (c1_clean is None or bool(c1_clean.get("all_pass")))
    and (not include_mutant or mutant_killed)
  )

  summary: dict[str, Any] = {
    "schema": "cn_w3_c042_driver/v1",
    "overall_pass": overall_pass,
    "work_tree_digest": clean_manifest.get("work_tree_digest"),
    "mutant_patch": str(MUTANT_PATCH.relative_to(REPO_ROOT)),
    "mutant_patch_sha256": _sha256_file(MUTANT_PATCH),
    "unit_tbs": unit_report,
    "pcctx_clean_c2": c2_clean,
    "pcctx_rollover_w2_c2": c2_rollover_w2,
    "pcctx_clean_c1": c1_clean,
    "pcctx_mutant_c2": mutant_report,
    "mutant_killed_a_and_d": mutant_killed,
  }
  (out_dir / "c042_w3_report.json").write_text(json.dumps(summary, indent=2) + "\n")
  return summary


def main(argv: list[str] | None = None) -> int:
  ap = argparse.ArgumentParser(description="C042 W3-02 Verilator per-Context & negative driver")
  ap.add_argument("--out", type=Path, required=True, help="Output directory for JSON reports and logs")
  ap.add_argument("--skip-c1", action="store_true", help="Skip C1 single-Context sanity run")
  ap.add_argument("--skip-mutant", action="store_true", help="Skip owner-strip FIFO mutant run")
  args = ap.parse_args(argv)
  summary = run_all(args.out, include_c1=not args.skip_c1, include_mutant=not args.skip_mutant)
  print(json.dumps(summary, indent=2))
  return 0 if summary["overall_pass"] else 1


if __name__ == "__main__":
  raise SystemExit(main())
