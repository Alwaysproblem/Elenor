"""V4-12: Standalone Verilator unit suite + 6 compilable RTL mutants for cu_v4_operand_store."""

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

V4_12_KILLS = {
  "v4-12-drop-fill-first-group.patch": "fg_rot:",
  "v4-12-drop-mac-lane3-fg.patch": "mac_lanes:",
  "v4-12-drop-internal-mux.patch": "fg_rot:",
  "v4-12-overwrite-before-vmert.patch": "vmert_hold:",
  "v4-12-release-with-other-refs.patch": "other_refs:",
  "v4-12-drop-sb-first-group-latch.patch": "sb_latch:",
}

V4_12_RTL = (
  "vme/cu_operand_gate.sv",
  "vme/cu_r5_slice_release_gate.sv",
  "vme/cu_v4_operand_group_gate.sv",
  "vme/cu_operand_store.sv",
)

V4_12_BENCH = Bench(
  "tb_cu_v4_operand_store",
  (*V4_12_RTL, "vme/unit/tb_cu_v4_operand_store.sv"),
  extra_sources=(
    "+define+CN_CU_R5_EXEC",
    "+define+CN_CU_V4_EXEC",
    "-I/work/coralnpu/nexus/scalar",
    "-MAKEFLAGS",
    "OPT_FAST=-O0 OPT_SLOW=-O0",
  ),
)

V4_12_SPEC = Slice(
  "v4-12-operand-group",
  (V4_12_BENCH,),
  tuple(V4_12_KILLS),
  V4_12_BENCH,
  min_mutants=len(V4_12_KILLS),
  rtl_dir=H / "rtl",
  mutants_dir=W3 / "mutants",
  post_toolchain_steps=tuple(
    f"cmp nexus/{src} /rtl/{src}"
    for src in (*V4_12_RTL, "scalar/cu_r5_slice.svh")
  ),
  host_sources=(
    Path(__file__),
    W3.parent / "w4/w4_rtl_harness.py",
    H / "rtl/scalar/cu_r5_slice.svh",
  ),
  assert_markers=("V4_12_ASSERT",),
)


def test_cu_v4_operand_store_first_group(tmp_path_factory: pytest.TempPathFactory) -> None:
  evidence = run_slice(V4_12_SPEC, tmp_path_factory)
  check_verdicts(evidence, pass_marker="V4_12_PASS")
  root = evidence["path"]
  [green] = evidence["positive"]
  log = (root / f"{green['label']}.log").read_text()
  assert log.count("V4_12_PASS tb_cu_v4_operand_store") == 1 and "V4_12_ASSERT" not in log
  matrix = {}
  for case in evidence["negative"]:
    patch, label = case["patch"], case["label"]
    mlog = (root / f"{label}.log").read_text()
    hits = re.findall(r"%(?:Error|Fatal):[^\n]*V4_12_ASSERT ([^\n]+)", mlog)
    assert hits and hits[0].startswith(f"{V4_12_KILLS[patch]} ") and "V4_12_PASS" not in mlog, (
      patch,
      hits,
      mlog[-2000:],
    )
    matrix[patch] = {"label": label, "assertion": hits[0]}
  assert set(matrix) == set(V4_12_KILLS)
  (root / "v4_12_operand_group.json").write_text(
    json.dumps(
      {"schema": "cn_v4_12_operand_group_unit/v1", "green": green["label"], "mutants": matrix},
      indent=2,
    )
    + "\n"
  )
