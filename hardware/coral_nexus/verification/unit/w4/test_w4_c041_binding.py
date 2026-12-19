"""C041 prerequisite: the owner-keyed ``mfe_top`` binding table and its per-Task release.

The real ``rtl/memory/mfe_top.sv`` (``BINDINGS = 4``, the oneTile top's value) runs against
the real shared L1 (``mfe_l1_port`` -> ``lsu_mslot`` -> its single ``l1_bank``) and the real
C023 MemoryService: every local byte is a scalar LSU load of a window aliasing that
Context's Frame placement, every external byte is in the service transcript. The control
endpoint's matched local RETIRE is the bench's one-cycle release pulse carrying that Task's
exact (Context slot, Context generation, Arena generation).

What the bench proves at C1 and C2:

* two Contexts hold independent entries for one shared read-only view (the table is exactly
  full at C2) and an entry authorizes only its own owner and permissions;
* an exact re-presentation is idempotent; permission-widening, permission-narrowing,
  other-size and other-generation replays are refused with the table unchanged;
* the pre-C041 failure made observable: a relaunch install is refused while the previous
  generation's entry is live, and accepted right after that Task's retire;
* a retire never bypasses the drain (refused while the owner's record is in flight) and a
  stale or unmatched retire changes nothing;
* reuse without reset through two relaunches, with real bytes each time.

Behavioral mutants (``mfebind-*.patch``) restore the old failure or remove one guard and
must die on an executed assertion after a clean build.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest
from c032_mfe_peer import serve
from w4_rtl_harness import Bench, Slice, check_verdicts, run_slice, selected_target

BENCH = Bench(
  top="tb_mfe_binding_lifetime",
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
    "tb/tb_mfe_binding_lifetime.sv",
  ),
  contexts=(1, 2),
  args_by_context={1: "-CFLAGS -O0", 2: "-CFLAGS -O0"},
  run_args=("+SERVICE=/out/{label}",),
  timeout_s=300,
)

W4 = Path(__file__).resolve().parent
REPO = W4.parents[4]
HOST_SOURCES = (
  Path(__file__),
  W4 / "c032_mfe_peer.py",
  W4 / "w4_rtl_harness.py",
  REPO / "pipeline_validator/cosim/memory_service.py",
  REPO / "pipeline_validator/memory/byte_store.py",
  REPO / "pipeline_validator/memory/hbm_region.py",
)

SPEC = Slice(
  name="c041bind",
  benches=(BENCH,),
  mutant_globs=("mfebind-*.patch",),
  mutant_bench=BENCH,
  min_mutants=8,
  assert_markers=("C041_ASSERT", "C032_ASSERT"),
  service=serve,
  host_sources=HOST_SOURCES,
)

# (ctx_slot, ctx_generation, arena_generation) -> external requests of that owner.
OWNERS = {
  1: {(0, 1, 1): 4, (0, 2, 3): 2, (0, 3, 5): 1},
  2: {(0, 1, 1): 4, (1, 1, 2): 1, (0, 2, 3): 2, (0, 3, 5): 1},
}
# entries released through a matched retire: A1 2, B1 2 (C2), A2 2, A3 1
RELEASED = {1: 5, 2: 7}
# the one wire read the installed placement refused (entry of generation 2, placement moved on)
PLACEMENT_FAULT_OFFSET = 448


def _payload() -> bytes:
  """The scalar stores of A1 that its outbound write carried to HBM."""
  return b"".join((0xC041_0000 + k).to_bytes(4, "little") for k in range(16))


@pytest.fixture(scope="module")
def evidence(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
  return run_slice(SPEC, tmp_path_factory)


def test_owner_keyed_binding_table_and_per_task_release(evidence: dict[str, Any]) -> None:
  check_verdicts(evidence, pass_marker="C041_BIND_PASS")
  import gen_memory_params as memory_params

  params = memory_params.parameters()
  requested = int(selected_target()["constraints"]["context_count"])
  counts = sorted({int(params["C1_CONTEXTS"]), requested})
  pairs = {(case["top"], case["context_count"]) for case in evidence["positive"]}
  assert pairs == {(BENCH.top, count) for count in counts}
  report = json.loads((evidence["path"] / "memory-service.json").read_text())
  for case in evidence["positive"]:
    label, contexts = case["label"], case["context_count"]
    result = report[label]
    # Only green runs must close their ledger; a killed mutant dies mid-flight.
    assert result["error"] is None and result["done"] is True, (label, result)
    assert result["service"]["terminal_refs_outstanding"] == 0, (label, result)
    assert sorted(r["txn"] for r in result["requests"]) == sorted(t["txn"] for t in result["terminals"]), (
      label,
      result,
    )
    assert len({t["txn"] for t in result["terminals"]}) == len(result["terminals"]), (label, result)
    # Every external request rode the provenance of a live owner entry: no stale generation,
    # retired owner or other Context ever reached the wire.
    owners: dict[tuple[int, int, int], int] = {}
    for r in result["requests"]:
      key = (r["ctx"], r["generation"], r["arena"])
      owners[key] = owners.get(key, 0) + 1
    assert owners == OWNERS[contexts], (label, owners)
    assert all(r["binding"] in (17, 18) and r["binding_generation"] == 1 for r in result["requests"]), (
      label,
      result["requests"],
    )
    # Exactly the owner's outbound write reached HBM, carrying its scalar stores unchanged.
    assert len(result["writes"]) == 1, (label, result["writes"])
    write = result["writes"][0]
    (request,) = (r for r in result["requests"] if r["txn"] == write["txn"])
    assert (write["offset"], write["length"]) == (256, 64), (label, write)
    assert (request["op"], request["binding"], request["ctx"], request["generation"], request["arena"]) == (
      1,
      18,
      0,
      1,
      1,
    ), (label, request)
    assert bytes.fromhex(write["bytes"]) == _payload(), (label, write)
    # One wire terminal closed FAULTED: the read the installed placement refused. Everything
    # else the engine put on the wire completed.
    faulted = [r["txn"] for r in result["requests"] if r["offset"] == PLACEMENT_FAULT_OFFSET]
    assert len(faulted) == 1 and faulted[0] not in {w["txn"] for w in result["writes"]}, (label, faulted)
    terminals = result["terminals"]
    assert sorted(t["txn"] for t in terminals if t["final"] == 2) == faulted, (label, terminals)
    assert all(t["final"] == 0 for t in terminals if t["txn"] != faulted[0]), (label, terminals)
    log = (evidence["path"] / f"{label}.log").read_text()
    table = re.findall(r"^C041_BIND_TABLE live=(\d+) released=(\d+) refused=(\d+)$", log, re.MULTILINE)
    assert len(table) == 1 and table[0] == ("0000", str(RELEASED[contexts]), "1"), (label, table)
