"""C048: native ASM range staging, slot activation and per-settling-lane PC classification."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

UNIT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(UNIT / "w4"))
from w4_rtl_harness import Bench, Slice, check_verdicts, run_slice  # noqa: E402


def test_native_asm_ranges(tmp_path_factory: pytest.TempPathFactory) -> None:
  bench = Bench("tb_native_asm_ranges", ("vme_asm_range_table.sv", "unit/tb_native_asm_ranges.sv"))
  proof = run_slice(
    Slice("c048range", (bench,), (), bench, min_mutants=0, rtl_dir=UNIT.parents[1] / "rtl/vme"),
    tmp_path_factory,
  )
  check_verdicts(proof, pass_marker="C048_PASS")
