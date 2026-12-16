"""C048: owner-exact vector DBus -> real W4 shared SPM bridge.

The bench drives the Core vector DBus beats into ``vec_dbus_bridge`` and the
bridge into the real ``lsu_mslot``/``l1_bank`` (the same bank the scalar LSU
and the MFE use). It proves byte-exact shared-memory round trips, delayed
responses (no fixed next-cycle claim), partial masks, owner routing for two
Contexts over the same global address, same-slot generation changes, decode
faults, cross-stripe multi-compound masks and a cancelled store with no side
effect while the peer Context is untouched. Under ``+define+CN_CU_MULTI`` the
bench also drives the T043-G selection ``lsu_mslot.vec_finish_read_i``: the
default path stays off and the G section checks the early publication of the
final successful read at its last W4 release on both owners.
"""

from __future__ import annotations

import re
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
    "lsu_mslot.sv",
    "vec_dbus_bridge.sv",
    "tb/tb_vec_dbus_bridge.sv",
  ),
  contexts=(2,),
  # T043-G verification-only selection; CN_CU_EXEC_N1 stays undefined.
  extra_sources=("+define+CN_CU_MULTI",),
)

SPEC = Slice(
  name="c048vec",
  benches=(BENCH,),
  mutant_globs=("vecbus-*.patch",),
  mutant_bench=BENCH,
  min_mutants=12,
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


def test_vector_dbus_g_final_read_publication(evidence: dict[str, Any]) -> None:
  """T043-G: the G section really ran under +define+CN_CU_MULTI on both owners."""
  (green,) = (p for p in evidence["positive"] if p["top"] == "tb_vec_dbus_bridge")
  log = (evidence["path"] / f"{green['label']}.log").read_text()
  (counts,) = re.findall(r"C048_G tb_vec_dbus_bridge ctx0=(\d+) ctx1=(\d+)", log)
  assert all(int(n) > 0 for n in counts)
  # A broken early path must fail in its own scenario, not via a watchdog
  # or an unrelated error in the legacy prefix.
  expected = {
    "vecbus-07-no-finish-read.patch": "G2 split read W4 response offered",
    "vecbus-08-ignore-read-mask.patch": "G6 precondition uninitialized",
    "vecbus-09-ignore-cancel-now.patch": "G4 matching cancel empty-cursor",
    "vecbus-10-ignore-cancel-prior.patch": "G5 previously cancelled empty-cursor",
    "vecbus-11-early-store.patch": "G2 store empty-cursor",
    "vecbus-12-partial-read.patch": "G2 split read compound 1 does not publish",
  }
  for case in evidence["negative"]:
    if case["patch"] in expected:
      text = (evidence["path"] / f"{case['label']}.log").read_text()
      assert f"C048_ASSERT tb_vec_dbus_bridge {expected.pop(case['patch'])}" in text, text[-2000:]
  assert not expected
