"""V4-24: Standalone Verilator unit suite + 6 compilable RTL mutants for cu_v4_supply_arb."""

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

V4_24_KILLS = {
  "v4-24-drop-streak-cap.patch": "streak_cap:",
  "v4-24-drop-dir-flip.patch": "dir_flip:",
  "v4-24-drop-wrap-guard.patch": "wrap_guard:",
  "v4-24-drop-contradiction.patch": "contradiction:",
  "v4-24-drop-enable-guard.patch": "enable_guard:",
  "v4-24-drop-both-ready.patch": "both_ready_gate:",
}

V4_24_BENCH = Bench(
  "tb_cu_v4_supply_arb",
  ("vme/cu_v4_supply_arb.sv", "vme/cu_v4_supply_arb_gate.sv", "vme/unit/tb_cu_v4_supply_arb.sv"),
  extra_sources=("-MAKEFLAGS", "OPT_FAST=-O0 OPT_SLOW=-O0"),
)


def test_cu_v4_supply_arb(tmp_path_factory: pytest.TempPathFactory) -> None:
  spec = Slice(
    "v4-24-supply-arb",
    (V4_24_BENCH,),
    tuple(V4_24_KILLS),
    V4_24_BENCH,
    min_mutants=len(V4_24_KILLS),
    rtl_dir=H / "rtl",
    mutants_dir=W3 / "mutants",
    post_toolchain_steps=tuple(
      f"cmp nexus/{src} /rtl/{src}" for src in ("vme/cu_v4_supply_arb_gate.sv", "vme/cu_v4_supply_arb.sv")
    ),
    host_sources=(Path(__file__), W3.parent / "w4/w4_rtl_harness.py"),
    assert_markers=("V4_24_ASSERT",),
  )
  evidence = run_slice(spec, tmp_path_factory)
  check_verdicts(evidence, pass_marker="V4_24_PASS")
  root = evidence["path"]
  [green] = evidence["positive"]
  log = (root / f"{green['label']}.log").read_text()
  assert log.count("V4_24_PASS tb_cu_v4_supply_arb") == 1 and "V4_24_ASSERT" not in log
  matrix = {}
  for case in evidence["negative"]:
    patch, label = case["patch"], case["label"]
    mlog = (root / f"{label}.log").read_text()
    hits = re.findall(r"%(?:Error|Fatal):[^\n]*V4_24_ASSERT ([^\n]+)", mlog)
    assert hits and hits[0].startswith(f"{V4_24_KILLS[patch]} ") and "V4_24_PASS" not in mlog, (
      patch,
      hits,
      mlog[-2000:],
    )
    matrix[patch] = {"label": label, "assertion": hits[0]}
  assert set(matrix) == set(V4_24_KILLS)
  (root / "v4_24_supply_arb.json").write_text(
    json.dumps(
      {"schema": "cn_v4_24_supply_arb_unit/v1", "green": green["label"], "mutants": matrix}, indent=2
    )
    + "\n"
  )
