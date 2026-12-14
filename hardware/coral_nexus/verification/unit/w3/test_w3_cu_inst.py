"""Production CU chain issue, AM rotation, E2 routing and physical settlement."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

W3 = Path(__file__).resolve().parent
H = W3.parents[2]
sys.path.insert(0, str(W3.parent / "w4"))
from w4_rtl_harness import Bench, Slice, check_verdicts, run_slice  # noqa: E402

KILLS = {
  "t007-current-slot.patch": "mapped destination",
  "t007-early-consume.patch": "stall retained",
  "t007-table-epoch.patch": "epoch changed",
  "t007-wrong-instance.patch": "foreign instance",
  "t007-old-tag.patch": "stale generation",
  "t007-single-return.patch": "simultaneous return",
  "t007-global-busy.patch": "unrelated busy",
  "t007-last-flag.patch": "flag fold",
  "t007-tail-hold.patch": "postprocessing held grant",
  "t007-premature-end.patch": "older store",
  "t008-bank-select.patch": "AM transaction",
  "t008-terminal-borrow.patch": "W6 released wrong AM",
  "t008-no-wait-reuse.patch": "occupied AM accepted C2",
  "t008-foreign-isolation.patch": "foreign isolation",
  "t008-transport-not-storage.patch": "transport without storage",
  "t009-lost-block.patch": "operand block",
  "t009-release-occupied.patch": "occupied group released",
  "at02a-future-producer.patch": "AT02A WAIT before submit",
  "at02a-future-end.patch": "AT02A WAIT before END",
  "at02a-reject-legal.patch": "AT02A legal WAIT did not park",
}
SOURCES = (
  "memory/c029_params_pkg.sv",
  "w6/c033_event_pkg.sv",
  "w6/completion_bus.sv",
  "w6/wait_record.sv",
  "w6/event_table.sv",
  "memory/c032_mfe_pkg.sv",
  "w1/c040_endpoint_pkg.sv",
  "scalar/c038_scalar_pkg.sv",
  "scalar/cu_move_span.sv",
  "scalar/cu_move_submit.sv",
  "top/helper_mfe_order.sv",
  "top/cu_move_ledger.sv",
  "vme/vme_region_lease.sv",
  "vme/vme_policy_store.sv",
  "vme/vme_phase_select.sv",
  "vme/vme_phase_group.sv",
  "vme/cu_route_gate.sv",
  "vme/cu_parent_route.sv",
  "vme/vme_settle_tracker.sv",
  "vme/vme_flags_window.sv",
  "top/cu_tile_issue.sv",
  "vme/unit/tb_cu_inst.sv",
)


def test_cu_instance_routes(tmp_path_factory: pytest.TempPathFactory) -> None:
  _check_routes(tmp_path_factory, KILLS, r5=False)


def test_r5_selected_parent_handshake(tmp_path_factory: pytest.TempPathFactory) -> None:
  _check_routes(tmp_path_factory, {"t024-select-stalled.patch": "select"}, r5=True)


def test_r5_tail_parent_authority(tmp_path_factory: pytest.TempPathFactory) -> None:
  tables = (
    (H / "protocol/w3_vme_mode_tables_v1.json", "reference"),
    (H / "protocol/w5_c048_mode_tables_v1.json", "c048_tm12"),
  )
  kills = {
    "t027-extra-k.patch": "extra K",
    "t027-early-drain.patch": "early drain",
    "t027-wrong-tn.patch": "short TN",
    "t027-tail-mode.patch": "uncommitted MAC",
  }
  bench = Bench(
    "tb_cu_r5_parent",
    (
      "vme/vme_policy_store.sv",
      "vme/cu_r5_mode_gate.sv",
      "vme/cu_r5_parent_check.sv",
      "vme/unit/tb_cu_r5_parent.sv",
    ),
    extra_sources=("+define+CN_CU_R5_EXEC", "-I/work/coralnpu/nexus/scalar"),
  )
  spec = Slice(
    "t027-parent",
    (bench,),
    tuple(kills),
    bench,
    min_mutants=len(kills),
    rtl_dir=H / "rtl",
    mutants_dir=W3 / "mutants",
    host_sources=(Path(__file__), H / "rtl/scalar/cu_r5_modes.svh", *(p for p, _ in tables)),
    assert_markers=("CU_R5_PARENT_ASSERT",),
  )
  evidence = run_slice(spec, tmp_path_factory)
  check_verdicts(evidence, pass_marker="T027_PASS")
  for case in evidence["negative"]:
    log = (evidence["path"] / f"{case['label']}.log").read_text()
    assert f"CU_R5_PARENT_ASSERT {kills[case['patch']]} " in log
  states = ("NONE", "CLEARED", "FP32-MAC", "BF16-MAC-TK1", "BF16-MAC-TK2", "FP32-TAIL", "BF16-TAIL")
  permitted = {
    (row["from"], row["to"])
    for path, family in tables
    for row in json.loads(path.read_bytes())[family]["transitions"]
  }
  rows = (evidence["path"] / "green-tb_cu_r5_parent.log").read_text().splitlines()
  actual = {tuple(map(int, line.split()[1:])) for line in rows if line.startswith("TRANSITION ")}
  assert actual == {
    (i, j, int((prev, nxt) in permitted)) for i, prev in enumerate(states) for j, nxt in enumerate(states)
  }


def _check_routes(tmp_path_factory: pytest.TempPathFactory, kills: dict[str, str], *, r5: bool) -> None:
  corpus = H / "protocol/cu_operation_known_vectors_v2.json"
  address = json.loads(corpus.read_bytes())["address"]
  bench = Bench(
    "tb_cu_inst",
    SOURCES,
    extra_sources=(
      "+define+CN_CU_EXEC_N1",
      "+define+CN_CU_MULTI",
      *(("+define+CN_CU_R5_EXEC",) if r5 else ()),
      "+define+CN_CU_INSTANCES=3",
      f"+define+CN_SELECT_ADDRESS={address}",
      "-I/work/coralnpu/nexus/protocol",
      "-I/work/coralnpu/nexus/scalar",
      "/out/return_mux.sv",
      "-MAKEFLAGS",
      "OPT_FAST=-O0 OPT_SLOW=-O0",
    ),
  )
  spec = Slice(
    "t024-routes" if r5 else "t007-routes",
    (bench,),
    tuple(kills),
    bench,
    min_mutants=len(kills),
    rtl_dir=H / "rtl",
    mutants_dir=W3 / "mutants",
    # Compile the actual patched module, not a second arbitration model.
    post_toolchain_steps=(
      "sed -n '/^module cn_cu_return_mux /,/^endmodule/p' "
      "hdl/verilog/rvv/design/rvv_backend.sv > /out/return_mux.sv",
      "test -s /out/return_mux.sv",
    ),
    host_sources=(
      Path(__file__),
      corpus,
      H / "protocol/generated/cu_exec_carriers.svh",
      H / "patches/w3/0601-cu-zvt-pool.patch",
      H / "patches/w3/0702-cu-am-transport.patch",
      H / "patches/w3/0801-cu-operand-transport.patch",
    ),
    assert_markers=("T007_ASSERT",),
  )
  evidence = run_slice(spec, tmp_path_factory)
  check_verdicts(evidence, pass_marker="T007_PASS")
  root = evidence["path"]
  matrix = {}
  for case in evidence["negative"]:
    label, patch = case["label"], case["patch"]
    marker = f"T007_ASSERT {kills[patch]} "
    log = (root / f"{label}.log").read_text()
    lines = [s for s in log.splitlines() if ("%Error:" in s or "%Fatal:" in s) and marker in s]
    assert lines, f"{patch}: {marker} not exercised: {log[-2000:]}"
    matrix[patch] = {"label": label, "assertion": lines[0]}
  (root / "routes.json").write_text(json.dumps(matrix, indent=2, sort_keys=True) + "\n")


def test_flag_window_reuse(tmp_path_factory: pytest.TempPathFactory) -> None:
  """Cancel an owner, reuse its slot, then present old and new flags on the final edge."""
  bench = Bench(
    "tb_c048_native_units",
    (
      "w6/c033_event_pkg.sv",
      "vme/vme_region_lease.sv",
      "vme/vme_decl_carrier.sv",
      "vme/vme_flags_window.sv",
      "vme/vme_settle_tracker.sv",
      "top/c033_alloc_arbiter.sv",
      "vme/unit/tb_c048_native_units.sv",
    ),
  )
  spec = Slice(
    "t017-flags",
    (bench,),
    ("t017-stale-*.patch",),
    bench,
    min_mutants=2,
    rtl_dir=H / "rtl",
    mutants_dir=W3 / "mutants",
    host_sources=(Path(__file__),),
    assert_markers=("C048_UNIT_FAIL count=",),
  )
  evidence = run_slice(spec, tmp_path_factory)
  check_verdicts(evidence, pass_marker="C048_UNIT_PASS")
  for case in evidence["negative"]:
    engine = case["patch"].removeprefix("t017-stale-").removesuffix(".patch").upper()
    log = (evidence["path"] / f"{case['label']}.log").read_text()
    assert f"late {engine} delta reached a new generation" in log, log
