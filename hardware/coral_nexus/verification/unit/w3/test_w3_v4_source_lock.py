"""V4-11: Standalone Verilator unit suite + 6 compilable RTL mutants for cu_v4_operand_ingress."""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import pytest

W3 = Path(__file__).resolve().parent
H = W3.parents[2]
sys.path.insert(0, str(W3.parent / "w4"))
from w4_rtl_harness import Bench, Slice, check_verdicts, run_slice  # noqa: E402

V4_11_KILLS = {
  "v4-11-ordinary-vle-hijack.patch": "bypass:",
  "v4-11-local-drop-row-cov.patch": "local_cov:",
  "v4-11-local-ignore-writer-pc.patch": "local_pc:",
  "v4-11-fanout-early-release.patch": "fanout:",
  "v4-11-temporal-stale-reuse.patch": "temporal:",
  "v4-11-drop-deps-wait.patch": "deps_wait:",
}

V4_11_RTL = (
  "w6/c033_event_pkg.sv",
  "memory/cu_v4_source_lock_gate.sv",
  "memory/cu_operand_ingress.sv",
)

V4_11_BENCH = Bench(
  "tb_cu_v4_operand_ingress",
  (*V4_11_RTL, "vme/unit/tb_cu_v4_operand_ingress.sv"),
  extra_sources=(
    "+define+CN_CU_R5_EXEC",
    "+define+CN_CU_V4_EXEC",
    "-I/work/coralnpu/nexus/scalar",
    "-MAKEFLAGS",
    "OPT_FAST=-O0 OPT_SLOW=-O0",
  ),
)

V4_11_SPEC = Slice(
  "v4-11-source-lock",
  (V4_11_BENCH,),
  tuple(V4_11_KILLS),
  V4_11_BENCH,
  min_mutants=len(V4_11_KILLS),
  rtl_dir=H / "rtl",
  mutants_dir=W3 / "mutants",
  post_toolchain_steps=tuple(
    f"cmp nexus/{src} /rtl/{src}"
    for src in (*V4_11_RTL, "scalar/cu_r5_slice.svh", "scalar/cu_v4_slice.svh")
  ),
  host_sources=(
    Path(__file__),
    W3.parent / "w4/w4_rtl_harness.py",
    H / "rtl/scalar/cu_r5_slice.svh",
    H / "rtl/scalar/cu_v4_slice.svh",
  ),
  assert_markers=("V4_11_ASSERT",),
)


def test_cu_v4_source_lock_ingress(tmp_path_factory: pytest.TempPathFactory) -> None:
  evidence = run_slice(V4_11_SPEC, tmp_path_factory)
  check_verdicts(evidence, pass_marker="V4_11_PASS")
  root = evidence["path"]
  [green] = evidence["positive"]
  log = (root / f"{green['label']}.log").read_text()
  assert log.count("V4_11_PASS tb_cu_v4_operand_ingress") == 1 and "V4_11_ASSERT" not in log
  matrix = {}
  for case in evidence["negative"]:
    patch, label = case["patch"], case["label"]
    mlog = (root / f"{label}.log").read_text()
    hits = re.findall(r"%(?:Error|Fatal):[^\n]*V4_11_ASSERT ([^\n]+)", mlog)
    assert hits and hits[0].startswith(f"{V4_11_KILLS[patch]} ") and "V4_11_PASS" not in mlog, (
      patch,
      hits,
      mlog[-2000:],
    )
    matrix[patch] = {"label": label, "assertion": hits[0]}
  assert set(matrix) == set(V4_11_KILLS)
  (root / "v4_11_source_lock.json").write_text(
    json.dumps(
      {"schema": "cn_v4_11_source_lock_unit/v1", "green": green["label"], "mutants": matrix},
      indent=2,
    )
    + "\n"
  )
