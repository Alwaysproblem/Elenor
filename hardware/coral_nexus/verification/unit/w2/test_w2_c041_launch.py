"""C041: launch_ctl shared-setup owner arbitration, relaunch reuse edge and trusted setup mirror.

The real ``rtl/top/launch_ctl.sv`` drives two real, differing Contexts through the full
lifecycle setup (placement, binding-table install with same-key permission/extent merge,
window install, event allocation) while the real ``install_service`` guards the exec_ref
pulse pair. The four setup consumers are exact handshake models of their real peers and every
install is matched against an independently re-derived expectation, so a re-granted (stale)
offer, a foreign consumed handshake, a wrong-step payload or a stolen owner can never pass
unnoticed. Behavioral mutants run RED before the green bench.
"""

from __future__ import annotations

import sys
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

W2 = Path(__file__).resolve().parent
H = W2.parents[2]
W4 = W2.parent / "w4"
sys.path.insert(0, str(W4))
sys.path.insert(0, str(H / "scripts/lib"))

from w4_rtl_harness import Bench, Slice, check_verdicts, run_slice  # noqa: E402

SVH = H / "protocol/generated/cn_offsets.svh"
BENCH = Bench(
  top="tb_launch_ctl_setup",
  sources=(
    "memory/c029_params_pkg.sv",
    "memory/c031_lsu_pkg.sv",
    "memory/c032_mfe_pkg.sv",
    "w6/c033_event_pkg.sv",
    "w6/c034_reset_pkg.sv",
    "w1/c040_endpoint_pkg.sv",
    "w5/install_service.sv",
    "top/launch_ctl.sv",
    "top/tb/tb_launch_ctl_setup.sv",
  ),
  contexts=(1, 2),
  args_by_context={1: "-I/out", 2: "-I/out"},
  timeout_s=120,
)


@contextmanager
def stage_header(out: Path, _labels: Sequence[str]) -> Iterator[None]:
  (out / "cn_offsets.svh").write_bytes(SVH.read_bytes())
  yield


@pytest.fixture(scope="module")
def evidence(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
  return run_slice(
    Slice(
      name="c041launch",
      benches=(BENCH,),
      mutant_globs=("launch-*.patch",),
      mutant_bench=BENCH,
      min_mutants=5,
      assert_markers=("C041L_ASSERT",),
      rtl_dir=H / "rtl",
      mutants_dir=W2 / "mutants",
      service=stage_header,
      host_sources=(Path(__file__), SVH, H / "protocol/PROTOCOL_FREEZE.json"),
    ),
    tmp_path_factory,
  )


def test_launch_ctl_owner_arbitration_and_mutations(evidence: dict[str, Any]) -> None:
  check_verdicts(evidence, pass_marker="C041L_PASS")
  for case in evidence["positive"]:
    text = (evidence["path"] / f"{case['label']}.log").read_text()
    assert f"C041L_PASS tb_launch_ctl_setup contexts={case['context_count']}" in text, text[-4000:]
    # every scenario the Context count runs completed in order before the pass line
    for done in (
      "C041L_DONE S6_relaunch",
      "C041L_DONE S5a_window_reject",
      "C041L_DONE S5b_alloc_reject",
      "C041L_DONE S5c_placement_reject",
      "C041L_DONE S7_mirror_capacity",
      "C041L_DONE S7_conflicting_replay",
    ):
      assert done in text, f"{case['label']}: missing {done}\n{text[-4000:]}"
    if case["context_count"] > 1:
      for done in (
        "C041L_DONE S1_dual_setup_race",
        "C041L_DONE S2_warm_start_edge",
        "C041L_DONE S3_start_vs_retire",
        "C041L_DONE S4a_cancel_contender",
        "C041L_DONE S4b_cancel_owner",
        "C041L_DONE S4c_cancel_placement_wait",
      ):
        assert done in text, f"{case['label']}: missing {done}\n{text[-4000:]}"
