"""C048: owner-exact vector DBus -> real W4 shared SPM bridge.

The bench drives the Core vector DBus beats into ``vec_dbus_bridge`` and the
bridge into the real ``lsu_mslot``/``l1_bank`` (the same bank the scalar LSU
and the MFE use). It proves byte-exact shared-memory round trips, delayed
responses (no fixed next-cycle claim), partial masks, owner routing for two
Contexts over the same global address, same-slot generation changes, decode
faults, cross-stripe multi-compound masks and a cancelled store with no side
effect while the peer Context is untouched.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from w4_rtl_harness import Bench, Slice, check_verdicts, run_slice

BENCH = Bench(
  top="tb_vec_dbus_bridge",
  sources=(
    "c029_params_pkg.sv",
    "c031_lsu_pkg.sv",
    "l1_bank.sv",
    "cu_v4_cross_order_gate.sv",
    "lsu_mslot.sv",
    "vec_dbus_bridge.sv",
    "tb/tb_vec_dbus_bridge.sv",
  ),
  contexts=(2,),
)

SPEC = Slice(
  name="c048vec",
  benches=(BENCH,),
  mutant_globs=("vecbus-*.patch",),
  mutant_bench=BENCH,
  min_mutants=6,
  assert_markers=("C048_ASSERT", "C031_ASSERT"),
)

W4 = Path(__file__).resolve().parent


@pytest.fixture(scope="module")
def evidence(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
  return run_slice(SPEC, tmp_path_factory)


def test_vector_dbus_owner_exact_shared_l1(evidence: dict[str, Any]) -> None:
  check_verdicts(evidence, pass_marker="C048_PASS")
  (global_port,) = (m for m in evidence["negative"] if m["patch"] == "vecbus-06-global-port.patch")
  log = (evidence["path"] / f"{global_port['label']}.log").read_text()
  assert "C048_ASSERT tb_vec_dbus_bridge V13 independent bank serialized" in log
