"""C040e: GATE_NOTIFY authority over the L1 memory issue gate in the forwarded-CTRL consumer.

The real ``rtl/top/ctrl_fwd_consumer.sv`` is driven by an exact C017 ``GATE_NOTIFY`` stream:
the run-start cold-sync pair the Group emits at every launch (L1 open, then L2 open) and
unlike L1/L2 states. Only an L1-level notification may move the L1 issue gate; the open/open
oneTile smoke cannot distinguish a consumer that lets an L2 notification reopen a closed L1
gate. Behavioral mutants run RED before the green bench.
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
  top="tb_ctrl_fwd_consumer",
  sources=(
    "memory/c029_params_pkg.sv",
    "w6/c033_event_pkg.sv",
    "w6/c034_reset_pkg.sv",
    "top/ctrl_fwd_consumer.sv",
    "top/tb/tb_ctrl_fwd_consumer.sv",
  ),
  contexts=(1, 2),
  args_by_context={1: "-I/out", 2: "-I/out"},
  timeout_s=60,
)


@contextmanager
def stage_header(out: Path, _labels: Sequence[str]) -> Iterator[None]:
  (out / "cn_offsets.svh").write_bytes(SVH.read_bytes())
  yield


@pytest.fixture(scope="module")
def evidence(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
  return run_slice(
    Slice(
      name="c040egate",
      benches=(BENCH,),
      mutant_globs=("gate-*.patch",),
      mutant_bench=BENCH,
      min_mutants=3,
      assert_markers=("C040E_ASSERT",),
      rtl_dir=H / "rtl",
      mutants_dir=W2 / "mutants",
      service=stage_header,
      host_sources=(Path(__file__), SVH, H / "protocol/PROTOCOL_FREEZE.json"),
    ),
    tmp_path_factory,
  )


def test_gate_notify_l1_authority_and_mutations(evidence: dict[str, Any]) -> None:
  check_verdicts(evidence, pass_marker="C040E_PASS")
  for case in evidence["positive"]:
    text = (evidence["path"] / f"{case['label']}.log").read_text()
    # Six notifications, one gate check after each plus the post-reset check.
    assert f"C040E_PASS tb_ctrl_fwd_consumer contexts={case['context_count']} checks=7" in text, (
      text[-4000:]
    )
