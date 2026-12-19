"""V4-10 standalone W4 RTL cross-path scalar <-> vector ordering & mutant kills."""

from __future__ import annotations

import re
from typing import Any

import pytest
from w4_rtl_harness import Bench, Slice, check_verdicts, run_slice

BENCH = Bench(
  top="tb_v4_cross_path_order",
  sources=(
    "c029_params_pkg.sv",
    "c031_lsu_pkg.sv",
    "l1_bank.sv",
    "cu_v4_cross_order_gate.sv",
    "lsu_mslot.sv",
    "tb/tb_v4_cross_path_order.sv",
  ),
  contexts=(2,),
)

SPEC = Slice(
  name="v4_10_cross_order",
  benches=(BENCH,),
  mutant_globs=("v4_cross-*.patch",),
  mutant_bench=BENCH,
  min_mutants=6,
  assert_markers=("V4_10_ASSERT", "C031_ASSERT"),
)


@pytest.fixture(scope="module")
def evidence(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
  return run_slice(SPEC, tmp_path_factory)


def test_v4_cross_path_ordering_and_mutants(evidence: dict[str, Any]) -> None:
  check_verdicts(evidence, pass_marker="V4_10_PASS")
  label = evidence["positive"][0]["label"]
  log = (evidence["path"] / f"{label}.log").read_text()
  m = re.search(r"^V4_10_PASS tb_v4_cross_path_order checks=(\d+)$", log, re.M)
  assert m is not None and int(m.group(1)) >= 25, log
