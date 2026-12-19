"""C032: MFE direct move, per-txn settlement and cancel isolation over the real service."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest
from c032_mfe_peer import serve
from w4_rtl_harness import Bench, Slice, check_verdicts, run_slice, selected_target

from pipeline_validator.cosim.wire import ENUMS
from pipeline_validator.memory.transfer import TransferStatus
from pipeline_validator.tests.test_w4_cancel_isolation import run_inbound_completion_race

# The MFE engine has no Context dimension; the real shared L1 behind its local
# leg (mfe_l1_port -> lsu_mslot -> l1_bank) has, so the bench elaborates at the
# sealed C1/C2 counts. No lpeek and no shadow array exists: local bytes are
# observed through scalar LSU loads of the same bank, external bytes through
# the real MemoryService.
BENCH = Bench(
  top="tb_mfe_top",
  sources=(
    "c029_params_pkg.sv",
    "c031_lsu_pkg.sv",
    "c032_mfe_pkg.sv",
    "l1_bank.sv",
    "cu_v4_cross_order_gate.sv",
    "lsu_mslot.sv",
    "mfe_l1_port.sv",
    "transfer_cancel_tracker.sv",
    "mfe_top.sv",
    "tb/tb_mfe_top.sv",
  ),
  contexts=(1, 2),
  args_by_context={1: "-CFLAGS -O0", 2: "-CFLAGS -O0"},
  run_args=("+SERVICE=/out/{label}",),
  timeout_s=600,
)

W4 = Path(__file__).resolve().parent
REPO = W4.parents[4]
HOST_SOURCES = (
  Path(__file__),
  W4 / "c032_mfe_peer.py",
  W4 / "w4_rtl_harness.py",
  REPO / "pipeline_validator/cosim/memory_service.py",
  REPO / "pipeline_validator/memory/transfer.py",
  REPO / "pipeline_validator/tests/test_w4_cancel_isolation.py",
)

SPEC = Slice(
  name="c032mfe",
  benches=(BENCH,),
  mutant_globs=("mfe-*.patch",),
  mutant_bench=BENCH,
  min_mutants=11,
  assert_markers=("C032_ASSERT", "C029_ASSERT", "C031_ASSERT", "C040_ASSERT"),
  service=serve,
  host_sources=HOST_SOURCES,
)


@pytest.fixture(scope="module")
def evidence(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
  return run_slice(SPEC, tmp_path_factory)


def test_mfe_direct_move_settlement_and_isolation(evidence: dict[str, Any]) -> None:
  check_verdicts(evidence, pass_marker="C032_PASS")
  # C1/C2 comes from the real sealed config, not from this runner
  # (scripts/lib is on sys.path through w4_rtl_harness).
  import gen_memory_params as memory_params

  params = memory_params.parameters()
  requested = int(selected_target()["constraints"]["context_count"])
  counts = sorted({int(params["C1_CONTEXTS"]), requested})
  pairs = {(case["top"], case["context_count"]) for case in evidence["positive"]}
  assert pairs == {(BENCH.top, count) for count in counts}
  report = json.loads((evidence["path"] / "memory-service.json").read_text())
  assert report, "the real service peer ran"
  # Only green runs must close their ledger; a killed mutant dies mid-flight
  # and legitimately leaves an obligation open (C031 precedent).
  for case in evidence["positive"]:
    label = case["label"]
    assert label in report, (label, sorted(report))
    result = report[label]
    assert result["error"] is None, (label, result)
    assert result["done"] is True, (label, result)
    assert result["service"]["terminal_refs_outstanding"] == 0, (label, result)
    assert sorted(r["txn"] for r in result["requests"]) == sorted(t["txn"] for t in result["terminals"])
    assert len({item["txn"] for item in result["terminals"]}) == len(result["terminals"]), (label, result)
    assert all(item["final"] in (0, 1, 2) for item in result["terminals"]), (label, result)

    log = (evidence["path"] / f"{label}.log").read_text()
    # Compare the local descriptor terminal for the one-segment inbound race
    # and its actual response bytes, not simulated cycles or a DUT-derived timer.
    rows = re.findall(
      r"^C032_INBOUND_RACE wire=(\d+) local_final=(\d+) payload=([0-9a-fA-F]+)$", log, re.MULTILINE
    )
    assert len(rows) == 1, (label, rows)
    wire, local_final, encoded = rows[0]
    assert [t["final"] for t in result["terminals"] if t["txn"] == int(wire)] == [int(local_final)]
    rtl_class = ENUMS["terminal_state"][int(local_final)]
    payload = bytes.fromhex(encoded)[::-1]  # SV %h prints the highest byte first.
    as_wire = {
      TransferStatus.DONE: "COMPLETED",
      TransferStatus.CANCELLED: "ISOLATED",
      TransferStatus.FAULTED: "FAULTED",
    }
    for ack_first in (False, True):
      state, data = run_inbound_completion_race(payload, ack_first=ack_first)
      assert (as_wire[state], data) == (rtl_class, payload), (label, ack_first, state, rtl_class)

    # Shared-L1 leg closure as the engine counted it: every accepted external
    # request was closed by exactly one engine TERMINAL_ACK, two injected stale
    # local responses were consumed and never applied, two stalled local legs
    # were retracted by a cancel and three local legs faulted (two generations
    # the installed placement no longer holds — one of them after its wire
    # read completed — and one never-written outbound read). A Context/arena
    # generation that owns no binding entry never reaches a leg at all (C041
    # owner-keyed table: AUTHORIZE fault, zero requests).
    ledgers = re.findall(
      r"^C032_LOCAL sent=(\d+) rsps=(\d+) stale=(\d+) fault=(\d+) retracted=(\d+) wire_acked=(\d+)$",
      log,
      re.MULTILINE,
    )
    assert len(ledgers) == 1, (label, ledgers)
    l_sent, l_rsps, l_stale, l_fault, l_retracted, wire_acked = (int(v) for v in ledgers[0])
    assert (l_stale, l_fault, l_retracted) == (2, 3, 2), (label, ledgers)
    assert l_rsps == l_sent + l_stale, (label, ledgers)
    assert wire_acked == len(result["requests"]), (label, ledgers)
    # C041 owner-keyed binding table: every installed entry left the table
    # through its own owner's matched retire (three of the first Task, two of
    # the generation-2 owner, three of the restored live generation); no
    # release was refused and nothing is left live.
    binds = re.findall(r"^C032_BIND released=(\d+) refused=(\d+) live=(\d+)$", log, re.MULTILINE)
    assert len(binds) == 1 and binds[0] == ("8", "0", "0"), (label, binds)

    # Bytes the scalar LSU stored in the shared bank reached the real service
    # unchanged: the bench prints what it presented to the external write, the
    # service transcript holds what it actually received for that wire txn.
    seeded = re.findall(r"^C032_LSU_WRITE wire=(\d+) offset=(\d+) bytes=([0-9a-f]+)$", log, re.MULTILINE)
    assert len(seeded) == 1, (label, seeded)
    s_wire, s_offset, s_bytes = seeded[0]
    served = [w for w in result["writes"] if w["txn"] == int(s_wire)]
    assert len(served) == 1 and served[0]["offset"] == int(s_offset), (label, served)
    assert served[0]["bytes"] == s_bytes, (label, served)
