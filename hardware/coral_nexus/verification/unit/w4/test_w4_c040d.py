"""C040d: the MFE local leg and the scalar LSU share one real L1 SPM bank.

The real mfe_top (no local memory) drives the real mfe_l1_port onto the
second-requester port of the real lsu_mslot and its single l1_bank, next to
the real C031 cache path. Both external legs run against the real C023
MemoryService, so MFE-in bytes are proven by LSU loads and LSU stores by the
bytes of the real external MFE write.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest
from c040d_shared_peer import seed_byte, serve
from w4_rtl_harness import Bench, Slice, check_verdicts, run_slice

BENCH = Bench(
  top="tb_c040d_shared_l1",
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
    "cache.sv",
    "mshr_table.sv",
    "transfer_outbridge.sv",
    "l1_miss_path.sv",
    "lsu_cache_path.sv",
    "tb/tb_c040d_shared_l1.sv",
  ),
  contexts=(1, 2),
  args_by_context={1: "-CFLAGS -O0", 2: "-CFLAGS -O0"},
  run_args=("+MFE=/out/{label}.mfe", "+L2=/out/{label}.l2"),
  timeout_s=300,
)
W4 = Path(__file__).resolve().parent
REPO = W4.parents[4]
HOST_SOURCES = (
  Path(__file__),
  W4 / "c040d_shared_peer.py",
  W4 / "w4_rtl_harness.py",
  REPO / "pipeline_validator/cosim/memory_service.py",
)
SPEC = Slice(
  name="c040dshared",
  benches=(BENCH,),
  mutant_globs=("sharedl1-*.patch",),
  mutant_bench=BENCH,
  min_mutants=14,
  assert_markers=("C040_ASSERT", "C031_ASSERT", "C032_ASSERT", "C029_ASSERT", "C030_ASSERT"),
  service=serve,
  host_sources=HOST_SOURCES,
)
CTX_GENERATION, ARENA, SCOPE = 5, 99, 77


def _local_bytes(binding_offset: int, patch_at: int, words: list[int]) -> bytes:
  """A 64-byte local range filled from a binding, then partly overwritten by LSU stores.

  ``patch_at`` is the offset of the stores inside that 64-byte range (the same
  Frame-local and binding-relative offset, since the move copies 1:1).
  """
  data = bytearray(seed_byte(binding_offset + k, 0) for k in range(64))
  for index, word in enumerate(words):
    start = patch_at + 4 * index
    data[start : start + 4] = word.to_bytes(4, "little")
  return bytes(data)


@pytest.fixture(scope="module")
def evidence(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
  return run_slice(SPEC, tmp_path_factory)


def test_mfe_and_scalar_lsu_share_one_bank(evidence: dict[str, Any]) -> None:
  check_verdicts(evidence, pass_marker="C040_PASS")
  report = json.loads((evidence["path"] / "memory-service.json").read_text())
  for case in evidence["positive"]:
    label, contexts = case["label"], case["context_count"]
    for endpoint in ("mfe", "l2"):
      result = report[f"{label}.{endpoint}"]
      # Only green runs must close their ledgers; a killed mutant dies mid-flight.
      assert result["error"] is None, (endpoint, result)
      assert result["done"] is True, (endpoint, result)
      assert result["service"]["terminal_refs_outstanding"] == 0, (endpoint, result)
      assert sorted(r["txn"] for r in result["requests"]) == sorted(
        t["txn"] for t in result["terminals"]
      ), (endpoint, result)
      assert len({t["txn"] for t in result["terminals"]}) == len(result["terminals"]), (endpoint, result)
    l2, mfe = report[f"{label}.l2"], report[f"{label}.mfe"]
    # The cache path only refills: LSU external stores stay forbidden and the
    # MFE never uses it as a bypass.
    assert l2["writes"] == [] and l2["requests"], l2
    assert {(r["binding"], r["binding_generation"]) for r in l2["requests"]} == {(21, 1), (22, 1)}
    assert all(
      r["generation"] == CTX_GENERATION and r["arena"] == ARENA and r["scope"] == SCOPE
      for r in l2["requests"]
    ), l2
    # Nothing stale reaches the wire: the owner-keyed binding table (C041)
    # refuses a descriptor of another Context/arena generation at AUTHORIZE
    # with zero requests, so every request rides the live placement provenance.
    assert all(r["scope"] == SCOPE for r in mfe["requests"]), mfe
    assert all(
      r["generation"] == CTX_GENERATION and r["arena"] == ARENA for r in mfe["requests"]
    ), mfe
    assert {r["ctx"] for r in mfe["requests"]} == ({0, 1} if contexts == 2 else {0}), mfe
    # Exactly the outbound moves reached HBM, carrying the real shared bytes:
    # MFE-in bytes with the LSU stores over them.
    payloads = [bytes.fromhex(w["bytes"]) for w in mfe["writes"]]
    assert [w["length"] for w in mfe["writes"]] == [64] * contexts, mfe["writes"]
    assert payloads[0] == _local_bytes(512, 8, [0x11223344, 0x55667788, 0x99AABBCC, 0xDDEEFF01])
    if contexts == 2:
      assert payloads[1] == _local_bytes(2048, 16, [0x71000000 + i for i in range(4)])
    # The two stale-generation moves never issued their external read: no wire
    # terminal is acknowledged FAULTED (their local terminal is FAULTED/ERR_BINDING).
    assert sum(t["final"] == 2 for t in mfe["terminals"]) == 0, mfe["terminals"]
    # C041 owner-keyed binding table: at C2 the peer Context held its own two
    # entries for the shared view and its matched retire released exactly
    # those; Context 0's two entries stay live, nothing was refused.
    log = (evidence["path"] / f"{label}.log").read_text()
    binds = re.findall(r"^C040_BIND live=(\d+) released=(\d+) refused=(\d+)$", log, re.MULTILINE)
    assert len(binds) == 1 and binds[0] == ("0011", "2" if contexts == 2 else "0", "0"), (
      label, binds
    )
