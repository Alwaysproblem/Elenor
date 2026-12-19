"""AT-06 (W3): RvvCore + real C031 LSU unit bench and six matched RTL mutants.

Verifies CU-07 / AT-06 white-box RTL invariants inside the locked container
(`coral-nexus-builder:c002`, `--network=none`):
  A. Dual-FALU real parallelism (>4.0 effective FP32 elements/active-edge, both
     physical units executing and conserving results, bit-exact C047 VRF check).
  B. Tail mask (`v0.t` + `vl < VLMAX`) with sNaN sentinels, distinct per-Context
     `frm` (RTZ vs RUP) & `fflags` (OF|NX vs UF|NX), exact `BODY_ACTIVE` active-
     element accounting, and concurrent real C031 LSU masked store/load.
  C. Mid-flight `ctx_cancel[0]` excludes cancelled uops from committed effective
     elements, VRF and `fflags` while peer ctx1 finishes bit-exactly.
  D. 48-cycle held unrelated VME drain (`uop_vme2lsu_ready=0`) does NOT block
     ctx1 normal RVV FALU execution or real C031 LSU completion.
  E. Six matched RTL mutants (`at06-01..06-*.patch`), each required to fail with
     its specific `AT06_ASSERT <TAG>` and a distinct compiled binary digest.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import re
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[5]
H = REPO_ROOT / "hardware/coral_nexus"
ORACLE = H / "verification/oracle"
if str(ORACLE) not in sys.path:
  sys.path.insert(0, str(ORACLE))

import bitwise_rvv_fp32 as rvv  # noqa: E402
from bitwise_scalar import FRM_RNE  # noqa: E402

C042_DRIVER = H / "rtl/vme/percontext/tb_driver.py"
C043_DRIVER = H / "rtl/vme/unit/c043_tb_driver.py"
TB_PATH = H / "rtl/vme/unit/tb_rvv_at06.sv"
MEM_DIR = H / "rtl/memory"
MUTANTS_DIR = H / "patches/w3/mutants"

MUTANTS: dict[str, str] = {
  "at06-01-queue-only.patch": "DUAL_PATH",
  "at06-02-result-dropped.patch": "RESULT_CONSERVATION",
  "at06-03-mask-tail-leak.patch": "MASK_TAIL",
  "at06-04-flags-cross-owner.patch": "FLAGS_OWNER",
  "at06-05-cancel-leaks-commit.patch": "CANCEL_ISOLATION",
  "at06-06-vme-drain-blocks-falu.patch": "VME_DRAIN_NONBLOCK",
}


def _load(name: str, path: Path) -> Any:
  spec = importlib.util.spec_from_file_location(name, path)
  assert spec is not None and spec.loader is not None
  mod = importlib.util.module_from_spec(spec)
  spec.loader.exec_module(mod)
  return mod


def _sha(path: Path) -> str:
  return hashlib.sha256(path.read_bytes()).hexdigest()


def _write_vectors(build_dir: Path, evidence_dir: Path) -> dict[str, str]:
  """Generate independent C047 integer-oracle FP32 vectors for Subtest A."""
  # Distinct non-trivial FP32 operands per Context & lane (no host float math).
  c0_a = (
    0x3F800000,  # 1.0
    0x40000000,  # 2.0
    0x40400000,  # 3.0
    0x40800000,  # 4.0
    0xBF800000,  # -1.0
    0x3F400000,  # 0.75
    0x41200000,  # 10.0
    0x3E800000,  # 0.25
  )
  c0_b = (
    0x3F000000,  # 0.5
    0x3E800000,  # 0.25
    0xBF000000,  # -0.5
    0x3FC00000,  # 1.5
    0x40200000,  # 2.5
    0x3EC00000,  # 0.375
    0xC0400000,  # -3.0
    0x3F600000,  # 0.875
  )
  c1_a = (
    0x40A00000,  # 5.0
    0x40C00000,  # 6.0
    0x40E00000,  # 7.0
    0x41000000,  # 8.0
    0xC0000000,  # -2.0
    0x3FA00000,  # 1.25
    0x41400000,  # 12.0
    0x3F200000,  # 0.625
  )
  c1_b = (
    0x3FC00000,  # 1.5
    0xBF800000,  # -1.0
    0x3F400000,  # 0.75
    0xC0200000,  # -2.5
    0x40600000,  # 3.5
    0x3EE00000,  # 0.4375
    0xC0800000,  # -4.0
    0x3EA00000,  # 0.3125
  )
  g0 = rvv.vfadd_vv(c0_a, c0_b, frm=FRM_RNE)
  g1 = rvv.vfadd_vv(c1_a, c1_b, frm=FRM_RNE)
  assert g0.lanes != g1.lanes
  c0_words = [*c0_a, *c0_b, *g0.lanes, *g1.lanes]
  c1_words = [*c1_a, *c1_b]
  digests: dict[str, str] = {}
  for name, words in (("subA_c0.hex", c0_words), ("subA_c1.hex", c1_words)):
    text = "\n".join(f"{w:08x}" for w in words) + "\n"
    (build_dir / name).write_text(text)
    (evidence_dir / name).write_text(text)
    digests[name] = hashlib.sha256(text.encode()).hexdigest()
  return digests


def _compile_and_run(
  c042: Any,
  c043: Any,
  coralnpu_dir: Path,
  build_dir: Path,
  evidence_dir: Path,
  label: str,
  expected_assert: str | None,
  *,
  plusargs: str = "",
  reuse_binary_label: str | None = None,
) -> dict[str, Any]:
  build_dir.mkdir(parents=True, exist_ok=True)
  (build_dir / "rvv_backend_config.svh").write_text(c042.RVV_CONFIG_SVH)
  wflags = " ".join(c042.VERILATOR_WARN_FLAGS)
  bin_label = reuse_binary_label or label
  mdir = f"/work/build/obj_{bin_label}"
  mem_srcs = (
    "/work/mem/c029_params_pkg.sv /work/mem/c031_lsu_pkg.sv /work/mem/l1_bank.sv"
    " /work/mem/cu_v4_cross_order_gate.sv /work/mem/lsu_mslot.sv"
  )
  build_step = (
    ""
    if reuse_binary_label
    else f"""
{c043._rvv_core_sources_bash(c042)}
/opt/verilator/bin/verilator --binary --sv --timescale 1ns/1ps -j "$(nproc)" \\
  -O1 -MAKEFLAGS "OPT_FAST=-O0 OPT_SLOW=-O0" \\
  {wflags} \\
  --Mdir {mdir} --top-module tb_rvv_at06 \\
  -I/work/build -I"$RVV/inc" -I"$CC/include" \\
  -y "$RVV/design/Zvt" \\
  -y "$CVFPU/vendor/openc910/C910_RTL_FACTORY/gen_rtl/vfdsu/rtl" \\
  -y "$CVFPU/vendor/opene906/E906_RTL_FACTORY/gen_rtl/clk/rtl" \\
  {mem_srcs} \\
  "${{RVV_CORE_SRCS[@]}}" \\
  /work/tb/unit/tb_rvv_at06.sv
"""
  )
  script = f"""
set -euo pipefail
cd /work/build
export VERILATOR_ROOT=/opt/verilator CCACHE_DIR=/work/build/ccache CCACHE_COMPILERCHECK=content
mkdir -p /tmp/ccbin "$CCACHE_DIR"
ln -sf /usr/bin/ccache /tmp/ccbin/g++
ln -sf /usr/bin/ccache /tmp/ccbin/c++
export PATH="/tmp/ccbin:$PATH"
{build_step}
set +e
{mdir}/Vtb_rvv_at06 {plusargs}
sim_rc=$?
echo "SIM_EXIT_CODE=$sim_rc"
exit 0
"""
  res = c043._run_in_container_with_mem(c042, coralnpu_dir, build_dir, script, timeout_s=300)
  log = res.stdout + "\n--- STDERR ---\n" + res.stderr
  log_file = evidence_dir / f"{label}.log"
  log_file.write_text(log)
  if res.returncode != 0:
    raise RuntimeError(f"Verilator build failed for {label} (rc={res.returncode}):\n{log[-2500:]}")
  sim_rc = int(res.stdout.split("SIM_EXIT_CODE=")[-1].splitlines()[0].strip())
  binary = build_dir / f"obj_{bin_label}" / "Vtb_rvv_at06"
  binary_sha = _sha(binary)
  rec: dict[str, Any] = {
    "rc": sim_rc,
    "log": f"{label}.log",
    "sha256": _sha(log_file),
    "binary_sha256": binary_sha,
  }
  if expected_assert is None:
    assert sim_rc == 0, log[-2000:]
    assert "AT06_UNIT_PASS" in log and "AT06_ASSERT" not in log, log[-2000:]
    rec["report"] = c043._extract_json(res.stdout, "AT06_UNIT_JSON_BEGIN", "AT06_UNIT_JSON_END")
  else:
    hits = re.findall(r"%(?:Error|Fatal):[^\n]*AT06_ASSERT (\w+)\b", log)
    assert sim_rc != 0, (label, "mutant unexpectedly passed", log[-1500:])
    assert "AT06_UNIT_PASS" not in log, (label, log[-1500:])
    assert hits and hits[0] == expected_assert, (label, expected_assert, hits, log[-1500:])
    rec["assertion"] = hits[0]
  return rec


def run_all(out_dir: Path) -> dict[str, Any]:
  c042 = _load("at06_c042", C042_DRIVER)
  c043 = _load("at06_c043", C043_DRIVER)
  evidence_dir = out_dir / "evidence"
  evidence_dir.mkdir(parents=True, exist_ok=True)
  with tempfile.TemporaryDirectory(prefix="at06_w3_") as td:
    tmp = Path(td)
    clean_src = tmp / "clean_src"
    build_dir = tmp / "build"
    build_dir.mkdir()
    c042._materialize_coralnpu(clean_src)
    shutil.copy2(clean_src / "materialize_manifest.json", evidence_dir / "materialize_manifest.json")
    vectors = _write_vectors(build_dir, evidence_dir)

    clean = _compile_and_run(c042, c043, clean_src / "coralnpu", build_dir, evidence_dir, "clean", None)
    serial_neg = _compile_and_run(
      c042,
      c043,
      clean_src / "coralnpu",
      build_dir,
      evidence_dir,
      "serial_mem_negative",
      "CONCURRENT_MEM",
      plusargs="+AT06_SERIAL_MEM",
      reuse_binary_label="clean",
    )
    mutants_out: dict[str, Any] = {}
    for patch_name, tag in MUTANTS.items():
      patch_path = MUTANTS_DIR / patch_name
      assert patch_path.is_file(), patch_path
      m_src = tmp / f"src_{tag.lower()}"
      c042._materialize_coralnpu(m_src, extra_patch=patch_path)
      m_rec = _compile_and_run(
        c042, c043, m_src / "coralnpu", build_dir, evidence_dir, f"mutant_{tag.lower()}", tag
      )
      assert m_rec["binary_sha256"] != clean["binary_sha256"], (patch_name, "mutant binary unchanged")
      m_rec["patch"] = f"patches/w3/mutants/{patch_name}"
      m_rec["patch_sha256"] = _sha(patch_path)
      mutants_out[patch_name] = m_rec

    summary = {
      "schema": "cn_w3_rvv_at06_summary/v1",
      "sources": {
        "rtl/vme/unit/tb_rvv_at06.sv": _sha(TB_PATH),
        "verification/unit/w3/test_w3_rvv_at06.py": _sha(Path(__file__)),
      },
      "vectors": vectors,
      "clean": clean,
      "serial_mem_negative": serial_neg,
      "mutants": mutants_out,
      "overall_pass": True,
    }
    (evidence_dir / "at06_unit.json").write_text(json.dumps(summary, indent=2, sort_keys=True) + "\n")
    return summary


@pytest.fixture(scope="module")
def at06_unit_report(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
  out_dir = (
    Path(os.environ["CN_W3_AT06_OUT"])
    if "CN_W3_AT06_OUT" in os.environ
    else tmp_path_factory.mktemp("at06_w3")
  )
  return run_all(out_dir)


def test_at06_unit_artifacts_present() -> None:
  assert TB_PATH.is_file()
  for name in MUTANTS:
    assert (MUTANTS_DIR / name).is_file(), name


def test_at06_unit_clean_pass(at06_unit_report: dict[str, Any]) -> None:
  clean = at06_unit_report["clean"]
  assert clean["rc"] == 0
  r = clean["report"]
  assert r["overall_pass"] is True
  assert r["num_falu"] == 2 and r["falu_rs_depth"] == 8
  a = r["subtest_a"]
  assert a["dual_issue_cycles"] >= 8
  assert a["unit_issues"][0] > 0 and a["unit_issues"][1] > 0
  assert sum(a["unit_issues"]) == 32
  assert a["unit_transfers"] == a["unit_issues"] == a["unit_grants"]
  assert a["effective_elements"] == [64, 64]
  assert a["effective_elements_per_edge"] > 4.0
  b = r["subtest_b"]
  assert b["effective_elements"] == [3, 8]
  assert b["fflags"] == [0x05, 0x03]
  assert b["rtz_lane0"] == "0x3f800000" and b["rup_lane0"] == "0x3f800001"
  assert b["lsu_both_inflight_cycles"] > 0 and b["rvv_both_inflight_cycles"] > 0
  evs = b["lsu_events"]
  assert len(evs) == 4
  assert [(e["ctx"], e["beat"], e["addr"], e["byte_mask"]) for e in evs] == [
    (0, 0, "0x00001100", "0x0f0f"),
    (0, 1, "0x00001110", "0x000f"),
    (1, 0, "0x00002100", "0x00ff"),
    (1, 1, "0x00002110", "0x00ff"),
  ]
  for e in evs:
    assert e["accept_edge"] < e["complete_edge"]
  c0_span = (
    min(e["accept_edge"] for e in evs if e["ctx"] == 0),
    max(e["complete_edge"] for e in evs if e["ctx"] == 0),
  )
  c1_span = (
    min(e["accept_edge"] for e in evs if e["ctx"] == 1),
    max(e["complete_edge"] for e in evs if e["ctx"] == 1),
  )
  assert max(c0_span[0], c1_span[0]) < min(c0_span[1], c1_span[1]), (c0_span, c1_span)
  c = r["subtest_c"]
  assert c["effective_elements"] == [0, 8]
  assert c["fflags"] == [0x00, 0x01]
  assert c["cancelled_uops_ctx0"] >= 1
  d = r["subtest_d"]
  assert d["hold_cycles"] >= 48
  assert d["ctx1_effective_elements_during_hold"] == 64
  assert d["ctx1_falu_issues_during_hold"][0] > 0 and d["ctx1_falu_issues_during_hold"][1] > 0
  cons = r["c031_conservation"]
  assert cons["inv_err"] is False and cons["out"] == [0, 0] and cons["acc"] == cons["term"]


def test_serial_memory_negative_rejected(at06_unit_report: dict[str, Any]) -> None:
  neg = at06_unit_report["serial_mem_negative"]
  assert neg["rc"] != 0
  assert neg["assertion"] == "CONCURRENT_MEM"
  assert neg["binary_sha256"] == at06_unit_report["clean"]["binary_sha256"]


@pytest.mark.parametrize(("patch_name", "expected_tag"), list(MUTANTS.items()))
def test_at06_unit_mutant_killed(
  at06_unit_report: dict[str, Any], patch_name: str, expected_tag: str
) -> None:
  m = at06_unit_report["mutants"][patch_name]
  assert m["rc"] != 0
  assert m["assertion"] == expected_tag
  assert m["binary_sha256"] != at06_unit_report["clean"]["binary_sha256"]
