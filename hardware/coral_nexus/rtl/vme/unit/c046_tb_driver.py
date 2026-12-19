"""C046 (W3-04) Verilator driver for VME BF16 numeric path, controlled drain & cancel settlement.

Reads the frozen C011 KAT vector file (`verification/numerics/known_vectors.json`),
generates `c046_kat_vectors.svh` directly from it (zero fabricated bit values),
materializes the pinned upstream `coralnpu` tree with the registered patch series
(including `patches/w3/0401-vme-bf16-gate-drain.patch`), and compiles/runs inside
the locked container `coral-nexus-builder:c002` with `--network=none` and caller
UID/GID:
  1. `tb_bf16_exec.sv`: all 30 C011 cell / tk_sequence / ablation KAT vectors
     bitwise 0-tolerance + `til_tail_9x11` (99 inside / 157 outside) + controlled
     drain (`FINAL -> vtmv.v.t -> vfncvtbf16.f.f.w -> vse16.v` via real C031
     `lsu_mslot` -> L1 -> `vtzero` -> C044 `vme_region_lease` -> C033 `event_table`)
     with strict T-62 cycle order assertion.
  2. `tb_bf16_narrow.sv`: all 5 C011 narrowing KAT vectors on real `vfncvtbf16.f.f.w`
     + dual-Context VME-vs-RVV flag isolation check.
  3. `tb_mode_fault.sv`: 3 mandatory mode-fault groups (A: full-FP32 / FP16 !altfmt /
     INT8 disabled; B: FP32-MAC seed/drain orthogonality; C: C011 `frm in {7,5,6}`).
  4. `tb_cancel.sv`: 3 mandatory cancel groups (G1: stop new launch in ZVT_RS;
     G2: in-flight MT/LSU isolation & EV_ERROR fail-terminal; G3: N=1 peer RVV
     continuation during cancel drain + post-fail-terminal VME handoff).
  5. 4 paired fail-first RTL mutants (each MUST FAIL its targeted testbench):
     - `0401-bypass-fsrc-fmt-gate.patch` -> MUST FAIL `tb_mode_fault`
     - `0401-t62-reorder-done-commit.patch` -> MUST FAIL `tb_bf16_exec`
     - `0401-cancel-allows-mt-write.patch` -> MUST FAIL `tb_cancel`
     - `0401-cancel-allows-new-launch.patch` -> MUST FAIL `tb_cancel`
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import shutil
import subprocess
import tempfile
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[5]
H_ROOT = REPO_ROOT / "hardware/coral_nexus"
C042_DRIVER_PATH = H_ROOT / "rtl/vme/percontext/tb_driver.py"
KNOWN_VECTORS_JSON = H_ROOT / "verification/numerics/known_vectors.json"
G0_MATRIX_MD = H_ROOT / "verification/numerics/w3_04_g0_matrix.md"
PATCH_0401 = H_ROOT / "patches/w3/0401-vme-bf16-gate-drain.patch"
CCACHE_DIR = REPO_ROOT / "out/coral_nexus/cache/c046_ccache"

MUTANT_SPECS: dict[str, tuple[str, Path]] = {
  "bypass_fsrc_fmt_gate": (
    "mode_fault",
    H_ROOT / "patches/w3/mutants/0401-bypass-fsrc-fmt-gate.patch",
  ),
  "t62_reorder_done_commit": (
    "exec",
    H_ROOT / "patches/w3/mutants/0401-t62-reorder-done-commit.patch",
  ),
  "cancel_allows_mt_write": (
    "cancel",
    H_ROOT / "patches/w3/mutants/0401-cancel-allows-mt-write.patch",
  ),
  "cancel_allows_new_launch": (
    "cancel",
    H_ROOT / "patches/w3/mutants/0401-cancel-allows-new-launch.patch",
  ),
}

TB_SPECS: dict[str, tuple[str, str, str, bool]] = {
  # kind -> (top_module, begin_marker, end_marker, needs_lease_lsu_w6)
  "exec": ("tb_bf16_exec", "C046_EXEC_JSON_BEGIN", "C046_EXEC_JSON_END", True),
  "narrow": ("tb_bf16_narrow", "C046_NARROW_JSON_BEGIN", "C046_NARROW_JSON_END", False),
  "mode_fault": (
    "tb_mode_fault",
    "C046_MODE_FAULT_JSON_BEGIN",
    "C046_MODE_FAULT_JSON_END",
    False,
  ),
  "cancel": ("tb_cancel", "C046_CANCEL_JSON_BEGIN", "C046_CANCEL_JSON_END", True),
}


def _load_c042_driver() -> Any:
  spec = importlib.util.spec_from_file_location("c042_shared_driver_c046", C042_DRIVER_PATH)
  assert spec is not None and spec.loader is not None
  mod = importlib.util.module_from_spec(spec)
  spec.loader.exec_module(mod)
  return mod


def _rvv_core_sources_bash(c042: Any) -> str:
  raw: str = c042._pcctx_sources_bash()
  lines = [ln for ln in raw.splitlines() if "/work/tb/percontext/tb_vme_pcctx.sv" not in ln]
  return "\n".join(lines).replace("PCCTX_SRCS=(", "RVV_CORE_SRCS=(")


def _sha256_file(path: Path) -> str:
  return hashlib.sha256(path.read_bytes()).hexdigest()


def _extract_json(stdout: str, begin_marker: str, end_marker: str) -> dict[str, Any]:
  b = stdout.find(begin_marker)
  e = stdout.find(end_marker)
  if b < 0 or e < 0 or e <= b:
    raise RuntimeError(f"Markers {begin_marker}..{end_marker} missing:\n{stdout[-2500:]}")
  return dict(json.loads(stdout[b + len(begin_marker) : e].strip()))


def _emit_kat_vectors_svh(dest: Path) -> dict[str, Any]:
  """Generate `c046_kat_vectors.svh` directly from C011 `known_vectors.json`."""
  raw = KNOWN_VECTORS_JSON.read_bytes()
  kv_sha = hashlib.sha256(raw).hexdigest()
  data = json.loads(raw.decode("utf-8"))
  vectors: list[dict[str, Any]] = data["vectors"]

  cell_vecs = [v for v in vectors if v["kind"] in ("cell", "tk_sequence", "ablation")]
  narrow_vecs = [v for v in vectors if v["kind"] == "narrow"]
  frm_vecs = [v for v in vectors if v["kind"] == "frm"]

  lines: list[str] = [
    "// Auto-generated from hardware/coral_nexus/verification/numerics/known_vectors.json",
    f"// Source SHA-256: {kv_sha}",
    f"localparam int C046_NUM_CELL_VECS   = {len(cell_vecs)};",
    f"localparam int C046_NUM_NARROW_VECS = {len(narrow_vecs)};",
    f"localparam int C046_NUM_FRM_VECS    = {len(frm_vecs)};",
    "",
  ]

  def _arr_str(name: str, vals: list[str]) -> str:
    body = ", ".join(f'"{v}"' for v in vals)
    return f"localparam string {name} [{len(vals)}] = '{{ {body} }};"

  def _arr_bits(name: str, width: int, vals: list[int]) -> str:
    if width == 1:
      body = ", ".join(f"1'b{v & 1}" for v in vals)
      return f"localparam logic {name} [{len(vals)}] = '{{ {body} }};"
    hex_digits = (width + 3) // 4
    body = ", ".join(f"{width}'h{v:0{hex_digits}x}" for v in vals)
    return f"localparam logic [{width - 1}:0] {name} [{len(vals)}] = '{{ {body} }};"

  lines.append(_arr_str("CELL_ID", [str(v["id"]) for v in cell_vecs]))
  lines.append(_arr_bits("CELL_TK", 3, [int(v["tk"]) for v in cell_vecs]))
  lines.append(_arr_bits("CELL_OLD", 32, [int(v["old_fp32_bits"]) for v in cell_vecs]))
  lines.append(_arr_bits("CELL_A0", 16, [int(v["pairs_bf16_bits"][0][0]) for v in cell_vecs]))
  lines.append(_arr_bits("CELL_B0", 16, [int(v["pairs_bf16_bits"][0][1]) for v in cell_vecs]))
  lines.append(_arr_bits("CELL_A1", 16, [int(v["pairs_bf16_bits"][1][0]) for v in cell_vecs]))
  lines.append(_arr_bits("CELL_B1", 16, [int(v["pairs_bf16_bits"][1][1]) for v in cell_vecs]))
  lines.append(_arr_bits("CELL_EXP_FP32", 32, [int(v["expected_fp32_bits"]) for v in cell_vecs]))
  lines.append(_arr_bits("CELL_EXP_OF", 1, [int(v["expected_flags"]["of"]) for v in cell_vecs]))
  lines.append(_arr_bits("CELL_EXP_NV", 1, [int(v["expected_flags"]["nv"]) for v in cell_vecs]))
  lines.append(
    _arr_bits("CELL_IS_TK_SEQ", 1, [1 if v["kind"] == "tk_sequence" else 0 for v in cell_vecs])
  )
  lines.append(
    _arr_bits(
      "CELL_EXP_SPLIT_FP32",
      32,
      [int(v.get("expected_split_fp32_bits", 0)) for v in cell_vecs],
    )
  )
  lines.append(
    _arr_bits("CELL_IS_ABLATION", 1, [1 if v["kind"] == "ablation" else 0 for v in cell_vecs])
  )
  lines.append(
    _arr_bits(
      "CELL_ABLATED_FP32",
      32,
      [int(v.get("ablated_fp32_bits", 0)) for v in cell_vecs],
    )
  )
  lines.append("")

  nar_flags: list[int] = []
  for v in narrow_vecs:
    fl = v["expected_flags"]
    mask = (
      (int(fl.get("nv", 0)) << 4)
      | (int(fl.get("dz", 0)) << 3)
      | (int(fl.get("of", 0)) << 2)
      | (int(fl.get("uf", 0)) << 1)
      | int(fl.get("nx", 0))
    )
    nar_flags.append(mask)

  lines.append(_arr_str("NAR_ID", [str(v["id"]) for v in narrow_vecs]))
  lines.append(_arr_bits("NAR_FRM", 3, [int(v["frm"]) for v in narrow_vecs]))
  lines.append(_arr_bits("NAR_IN_FP32", 32, [int(v["input_fp32_bits"]) for v in narrow_vecs]))
  lines.append(_arr_bits("NAR_EXP_BF16", 16, [int(v["expected_bf16_bits"]) for v in narrow_vecs]))
  lines.append(_arr_bits("NAR_EXP_FFLAGS", 5, nar_flags))
  lines.append("")

  lines.append(_arr_str("FRM_ID", [str(v["id"]) for v in frm_vecs]))
  lines.append(_arr_bits("FRM_VAL", 3, [int(v["frm"]) for v in frm_vecs]))
  lines.append("")

  dest.write_text("\n".join(lines), encoding="utf-8")
  return {
    "known_vectors_sha256": kv_sha,
    "cell_vectors": len(cell_vecs),
    "narrow_vectors": len(narrow_vecs),
    "frm_vectors": len(frm_vecs),
  }


def _run_tb(
  c042: Any,
  coralnpu_dir: Path,
  kat_svh: Path,
  out_dir: Path,
  tb_kind: str,
  label: str,
) -> dict[str, Any]:
  CCACHE_DIR.mkdir(parents=True, exist_ok=True)
  top, begin_m, end_m, needs_lease = TB_SPECS[tb_kind]
  build_dir = out_dir / f"build_{label}"
  build_dir.mkdir(parents=True, exist_ok=True)
  (build_dir / "rvv_backend_config.svh").write_text(c042.RVV_CONFIG_SVH, encoding="utf-8")
  shutil.copy2(kat_svh, build_dir / "c046_kat_vectors.svh")
  wflags = " ".join(c042.VERILATOR_WARN_FLAGS)
  mdir = f"/work/build/obj_{tb_kind}"

  if needs_lease:
    extra_srcs = f"""\
  /work/rtl/memory/c029_params_pkg.sv \\
  /work/rtl/memory/c031_lsu_pkg.sv \\
  /work/rtl/memory/l1_bank.sv \\
  /work/rtl/memory/cu_v4_cross_order_gate.sv \\
  /work/rtl/memory/lsu_mslot.sv \\
  /work/rtl/w6/c033_event_pkg.sv \\
  /work/rtl/w6/completion_bus.sv \\
  /work/rtl/w6/wait_record.sv \\
  /work/rtl/w6/event_table.sv \\
  /work/rtl/vme/vme_region_lease.sv \\
  "${{RVV_CORE_SRCS[@]}}" \\
  /work/rtl/vme/unit/{top}.sv"""
  else:
    extra_srcs = f"""\
  "${{RVV_CORE_SRCS[@]}}" \\
  /work/rtl/vme/unit/{top}.sv"""

  script = f"""
set -euo pipefail
export VERILATOR_ROOT=/opt/verilator
export CCACHE_DIR=/work/ccache
export CCACHE_COMPILERCHECK=content
export CCACHE_BASEDIR=/work
mkdir -p /tmp/ccbin
ln -sf /usr/bin/ccache /tmp/ccbin/g++
ln -sf /usr/bin/ccache /tmp/ccbin/c++
export PATH="/tmp/ccbin:$PATH"
{_rvv_core_sources_bash(c042)}
VCMD=(/opt/verilator/bin/verilator --binary --sv --timescale 1ns/1ps -j 8 -O1)
VCMD+=(-MAKEFLAGS "OPT_FAST=-O0 OPT_SLOW=-O0")
VCMD+=({wflags} --Mdir {mdir} --top-module {top})
VCMD+=(-I/work/build -I"$RVV/inc" -I"$CC/include")
VCMD+=(-y "$RVV/design/Zvt")
VCMD+=(-y "$CVFPU/vendor/openc910/C910_RTL_FACTORY/gen_rtl/vfdsu/rtl")
VCMD+=(-y "$CVFPU/vendor/opene906/E906_RTL_FACTORY/gen_rtl/clk/rtl")
"${{VCMD[@]}}" \\
{extra_srcs}
set +e
{mdir}/V{top}
sim_rc=$?
echo "SIM_EXIT_CODE=$sim_rc"
exit 0
"""
  uid, gid = os.getuid(), os.getgid()
  cname = f"c046_{label}_{uuid.uuid4().hex[:8]}"
  cmd = [
    "docker",
    "run",
    "--rm",
    "--name",
    cname,
    "--network=none",
    "-u",
    f"{uid}:{gid}",
    "-v",
    f"{coralnpu_dir.resolve()}:/work/coralnpu:ro",
    "-v",
    f"{(H_ROOT / 'rtl').resolve()}:/work/rtl:ro",
    "-v",
    f"{c042.VENDOR_DIR.resolve()}:/work/vendor:ro",
    "-v",
    f"{c042.VERILATOR_DIR.resolve()}:/opt/verilator:ro",
    "-v",
    f"{build_dir.resolve()}:/work/build:rw",
    "-v",
    f"{CCACHE_DIR.resolve()}:/work/ccache:rw",
    c042.IMAGE,
    "bash",
    "-c",
    script,
  ]
  try:
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=600, check=False)
  except subprocess.TimeoutExpired:
    subprocess.run(["docker", "rm", "-f", cname], capture_output=True, check=False)
    raise
  (out_dir / f"{label}.log").write_text(
    res.stdout + "\n--- STDERR ---\n" + res.stderr, encoding="utf-8"
  )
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
  parsed = _extract_json(res.stdout, begin_m, end_m)
  parsed["sim_exit_code"] = sim_rc
  return parsed


def run_all(out_dir: Path, include_mutants: bool = True) -> dict[str, Any]:
  c042 = _load_c042_driver()
  out_dir.mkdir(parents=True, exist_ok=True)
  kat_svh = out_dir / "c046_kat_vectors.svh"
  kat_meta = _emit_kat_vectors_svh(kat_svh)

  with tempfile.TemporaryDirectory(prefix="c046_mat_") as td:
    td_path = Path(td)
    clean_dir = td_path / "clean"
    manifest = c042._materialize_coralnpu(clean_dir)
    clean_coral = clean_dir / "coralnpu"

    # Run all 4 clean testbenches in parallel
    with ThreadPoolExecutor(max_workers=4) as pool:
      futs = {
        kind: pool.submit(_run_tb, c042, clean_coral, kat_svh, out_dir, kind, f"clean_{kind}")
        for kind in ("exec", "narrow", "mode_fault", "cancel")
      }
      clean_results = {k: f.result() for k, f in futs.items()}

    mutant_results: dict[str, Any] = {}
    mutant_kills: dict[str, bool] = {}

    if include_mutants:

      def _run_one_mutant(mname: str, tb_kind: str, patch_path: Path) -> tuple[str, dict[str, Any]]:
        mdir = td_path / f"mut_{mname}"
        c042._materialize_coralnpu(mdir, extra_patch=patch_path)
        res = _run_tb(c042, mdir / "coralnpu", kat_svh, out_dir, tb_kind, f"mut_{mname}")
        return mname, res

      with ThreadPoolExecutor(max_workers=4) as pool:
        mfuts = [
          pool.submit(_run_one_mutant, mname, tb_kind, patch_path)
          for mname, (tb_kind, patch_path) in MUTANT_SPECS.items()
        ]
        for mf in mfuts:
          mname, mres = mf.result()
          mutant_results[mname] = mres
          mutant_kills[mname] = (mres["overall_pass"] is False) and (mres["sim_exit_code"] != 0)

  clean_ok = all(
    (r["overall_pass"] is True) and (r["sim_exit_code"] == 0) for r in clean_results.values()
  )
  mutants_ok = all(mutant_kills.values()) if include_mutants else True

  summary: dict[str, Any] = {
    "schema": "cn_c046_w3_summary/v1",
    "patch_0401_sha256": _sha256_file(PATCH_0401),
    "g0_matrix_sha256": _sha256_file(G0_MATRIX_MD),
    "kat_meta": kat_meta,
    "materialize_manifest_sha256": hashlib.sha256(
      json.dumps(manifest, sort_keys=True).encode("utf-8")
    ).hexdigest(),
    "clean": clean_results,
    "mutant_results": mutant_results,
    "mutant_kills": mutant_kills,
    "overall_pass": clean_ok and mutants_ok,
  }
  (out_dir / "c046_summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
  return summary


def main() -> int:
  parser = argparse.ArgumentParser(description="C046 (W3-04) VME BF16 Verilator driver")
  parser.add_argument("--out", type=Path, required=True)
  parser.add_argument("--no-mutants", action="store_true")
  args = parser.parse_args()
  summary = run_all(args.out, include_mutants=not args.no_mutants)
  print(json.dumps(summary, indent=2))
  return 0 if summary["overall_pass"] else 1


if __name__ == "__main__":
  raise SystemExit(main())
