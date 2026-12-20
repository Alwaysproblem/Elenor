"""V4-13: Standalone Verilator unit suite + 6 compilable RTL mutants for N=1 dual-bank parent check."""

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

V4_13_KILLS = {
  "v4-13-force-bank0.patch": "bank_sel:",
  "v4-13-allow-ambiguous.patch": "ambig_refuse:",
  "v4-13-allow-select.patch": "select_refuse:",
  "v4-13-allow-concurrent-drain.patch": "conc_drain:",
  "v4-13-clobber-sibling-on-open.patch": "rotate_open:",
  "v4-13-allow-closing-bank.patch": "closing_refuse:",
}

V4_13_RTL = (
  "vme/vme_policy_store.sv",
  "vme/cu_r5_mode_gate.sv",
  "vme/cu_v4_n1_select_gate.sv",
  "vme/cu_r5_parent_check.sv",
)

V4_13_BENCH = Bench(
  "tb_cu_v4_n1_parent",
  (*V4_13_RTL, "vme/unit/tb_cu_v4_n1_parent.sv"),
  extra_sources=(
    "+define+CN_CU_R5_EXEC",
    "+define+CN_CU_V4_EXEC",
    "-I/work/coralnpu/nexus/scalar",
    "-MAKEFLAGS",
    "OPT_FAST=-O0 OPT_SLOW=-O0",
  ),
)

V4_13_SPEC = Slice(
  "v4-13-n1-parent",
  (V4_13_BENCH,),
  tuple(V4_13_KILLS),
  V4_13_BENCH,
  min_mutants=len(V4_13_KILLS),
  rtl_dir=H / "rtl",
  mutants_dir=W3 / "mutants",
  post_toolchain_steps=tuple(
    f"cmp nexus/{src} /rtl/{src}"
    for src in (
      "vme/cu_r5_mode_gate.sv",
      "vme/cu_v4_n1_select_gate.sv",
      "vme/cu_r5_parent_check.sv",
      "scalar/cu_r5_modes.svh",
    )
  ),
  host_sources=(
    Path(__file__),
    W3.parent / "w4/w4_rtl_harness.py",
    H / "rtl/scalar/cu_r5_modes.svh",
  ),
  assert_markers=("V4_13_ASSERT",),
)


def test_cu_v4_n1_parent_dual_bank(tmp_path_factory: pytest.TempPathFactory) -> None:
  evidence = run_slice(V4_13_SPEC, tmp_path_factory)
  check_verdicts(evidence, pass_marker="V4_13_PASS")
  root = evidence["path"]
  [green] = evidence["positive"]
  log = (root / f"{green['label']}.log").read_text()
  assert log.count("V4_13_PASS tb_cu_v4_n1_parent") == 1 and "V4_13_ASSERT" not in log
  matrix = {}
  for case in evidence["negative"]:
    patch, label = case["patch"], case["label"]
    mlog = (root / f"{label}.log").read_text()
    hits = re.findall(r"%(?:Error|Fatal):[^\n]*V4_13_ASSERT ([^\n]+)", mlog)
    assert hits and hits[0].startswith(f"{V4_13_KILLS[patch]} ") and "V4_13_PASS" not in mlog, (
      patch,
      hits,
      mlog[-2000:],
    )
    matrix[patch] = {"label": label, "assertion": hits[0]}
  assert set(matrix) == set(V4_13_KILLS)
  (root / "v4_13_n1_parent.json").write_text(
    json.dumps(
      {"schema": "cn_v4_13_n1_parent_unit/v1", "green": green["label"], "mutants": matrix},
      indent=2,
    )
    + "\n"
  )
