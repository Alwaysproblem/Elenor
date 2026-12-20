"""T004 CU leaf evidence. No production core, policy install, LSU or MFE integration claim."""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parent
H = HERE.parents[2]
sys.path.insert(0, str(H / "scripts/lib"))
sys.path.insert(0, str(H / "protocol"))
sys.path.insert(0, str(HERE.parent / "w4"))

import cu_freeze  # noqa: E402
from cu_targets import validate  # noqa: E402
from w4_rtl_harness import Bench, Slice, check_verdicts, run_slice  # noqa: E402


def _n1():
  path = Path(os.environ.get("CN_UNIT_CONFIG") or H / "configs/cu_c2_n1.yaml")
  cfg = yaml.safe_load(path.read_bytes())
  assert cfg["name"] == "cu_c2_n1" and path.read_bytes() == (H / "configs/cu_c2_n1.yaml").read_bytes()
  validate(cfg)
  cu_freeze.verify_predecessors()
  return cfg, cfg["capabilities"]["context_count"]


def test_entry_class_truth_table(tmp_path_factory):
  b = Bench("tb_cu_entry_class", ("cu_entry_class_gate.sv", "tb/tb_cu_entry_class.sv"))
  spec = Slice(
    "t004-entry",
    [b],
    ("entry-*.patch",),
    b,
    min_mutants=3,
    rtl_dir=H / "rtl/top",
    mutants_dir=HERE / "mutants",
    target_contexts=_n1,
    assert_markers=("CU_ENTRY_ASSERT",),
    host_sources=(Path(__file__), H / "configs/cu_c2_n1.yaml", cu_freeze.R4_PATH),
  )
  ev = run_slice(spec, tmp_path_factory)
  check_verdicts(ev, pass_marker="T004_PASS")
  log = (ev["path"] / "green-tb_cu_entry_class.log").read_text()
  assert len(re.findall(r"^T004_PASS tb_cu_entry_class checks=256 cu=2 legacy=16$", log, re.M)) == 1, log


def test_static_dynamic_bounds_and_side_effect_before_credit(tmp_path_factory):
  top = "tb_cu_dynamic_range"
  b = Bench(top, ("cu_move_span.sv", "cu_move_submit.sv", f"tb/{top}.sv"))
  spec = Slice(
    "t004-range",
    [b],
    ("range-*.patch",),
    b,
    min_mutants=4,
    rtl_dir=H / "rtl/scalar",
    mutants_dir=HERE / "mutants",
    target_contexts=_n1,
    assert_markers=("CU_RANGE_ASSERT",),
    host_sources=(Path(__file__), cu_freeze.R4_PATH),
  )
  ev = run_slice(spec, tmp_path_factory)
  check_verdicts(ev, pass_marker="T004_PASS")
  log = (ev["path"] / f"green-{top}.log").read_text()
  counts = re.findall(rf"^T004_PASS {top} checks=(\d+) accepted=2$", log, re.M)
  assert len(counts) == 1 and int(counts[0]) > 0, log


def _remaining(
  name, sources, marker, minimum, tmp_path_factory, *, extra_sources=(), headers=(), card="T004"
):
  top = f"tb_cu_{name}"
  b = Bench(top, sources, extra_sources=extra_sources)
  spec = Slice(
    f"{card.lower()}-{name}",
    [b],
    (f"{name}-*.patch",),
    b,
    min_mutants=minimum,
    rtl_dir=H / "rtl",
    mutants_dir=HERE / "mutants",
    target_contexts=_n1,
    assert_markers=(marker,),
    host_sources=(Path(__file__), cu_freeze.R4_PATH, *headers),
  )
  ev = run_slice(spec, tmp_path_factory)
  check_verdicts(ev, pass_marker=f"{card}_PASS")
  text = (ev["path"] / f"green-{top}.log").read_text()
  counts = re.findall(rf"^{card}_PASS {top} checks=(\d+)(?: accepts=\d+)?$", text, re.M)
  assert len(counts) == 1 and int(counts[0]) > 0, text


def test_older_read_write_obligations(tmp_path_factory):
  _remaining(
    "helper_order",
    ("top/helper_mfe_order.sv", "top/tb/tb_cu_helper_order.sv"),
    "CU_ORDER_ASSERT",
    7,
    tmp_path_factory,
  )


def test_move_terminal_incarnation_and_wait_reference(tmp_path_factory):
  _remaining(
    "move_ledger",
    ("w6/c033_event_pkg.sv", "top/cu_move_ledger.sv", "top/tb/tb_cu_move_ledger.sv"),
    "CU_LEDGER_ASSERT",
    4,
    tmp_path_factory,
  )


def test_physical_table_cam_identity_and_revocation(tmp_path_factory):
  _remaining(
    "exec_tables",
    ("top/cu_exec_tables.sv", "top/tb/tb_cu_exec_tables.sv"),
    "CU_TABLE_ASSERT",
    2,
    tmp_path_factory,
  )


def test_r5_table_uses_full_counts_and_never_activates_a_prefix(tmp_path_factory):
  cu_freeze.verify_r5()
  _remaining(
    "r5_tables",
    ("top/cu_exec_tables.sv", "top/tb/tb_cu_r5_tables.sv"),
    "CU_R5_TABLE_ASSERT",
    3,
    tmp_path_factory,
    extra_sources=(
      "+define+CN_CU_EXEC_N1",
      "+define+CN_CU_R5_EXEC",
      "-I/work/coralnpu/nexus/scalar",
      "-I/rtl/scalar",
    ),
    headers=(
      cu_freeze.R5_PATH,
      H / "protocol/cu_exec_v3.json",
      H / "protocol/generated/cu_exec_carriers.svh",
      H / "rtl/scalar/cu_r5_modes.svh",
      H / "rtl/scalar/cu_r5_slice.svh",
      H / "rtl/scalar/cu_v4_slice.svh",
    ),
    card="T024",
  )


def test_v4_entry_gate_truth_table_and_mutants(tmp_path_factory):
  from pipeline_validator.package.cu_policy_contract import require_v4_interface

  require_v4_interface()
  b = Bench("tb_cu_v4_entry_gate", ("cu_v4_entry_gate.sv", "tb/tb_cu_v4_entry_gate.sv"))
  spec = Slice(
    "v4-07-entry-gate",
    [b],
    ("v4_entry-*.patch",),
    b,
    min_mutants=4,
    rtl_dir=H / "rtl/top",
    mutants_dir=HERE / "mutants",
    target_contexts=_n1,
    assert_markers=("CU_V4_ENTRY_ASSERT",),
    host_sources=(
      Path(__file__),
      H / "protocol/CU_PROTOCOL_FREEZE.v6.json",
      H / "protocol/cu_exec_v4.json",
    ),
  )
  ev = run_slice(spec, tmp_path_factory)
  check_verdicts(ev, pass_marker="V4_07_PASS")
  log = (ev["path"] / "green-tb_cu_v4_entry_gate.log").read_text()
  pat = r"^V4_07_PASS tb_cu_v4_entry_gate checks=4096 supported=256 cu=2 legacy=256$"
  assert len(re.findall(pat, log, re.M)) == 1, log


def test_v4_probe_pack_truth_table_and_mutants(tmp_path_factory):
  from pipeline_validator.package.cu_policy_contract import require_v4_interface

  require_v4_interface()
  b = Bench("tb_cu_v4_probe_pack", ("cu_v4_probe_pack.sv", "tb/tb_cu_v4_probe_pack.sv"))
  spec = Slice(
    "v4-08-probe-pack",
    [b],
    ("v4_probe-*.patch",),
    b,
    min_mutants=4,
    rtl_dir=H / "rtl/top",
    mutants_dir=HERE / "mutants",
    target_contexts=_n1,
    assert_markers=("CU_V4_PROBE_ASSERT",),
    host_sources=(
      Path(__file__),
      H / "protocol/CU_PROTOCOL_FREEZE.v6.json",
      H / "protocol/cu_v4_control_and_probe.yaml",
    ),
  )
  ev = run_slice(spec, tmp_path_factory)
  check_verdicts(ev, pass_marker="V4_08_PASS")
  log = (ev["path"] / "green-tb_cu_v4_probe_pack.log").read_text()
  pat = r"^V4_08_PASS tb_cu_v4_probe_pack checks=65536 eff=2048 preload=1024 vrf=1024 diag=30720$"
  assert len(re.findall(pat, log, re.M)) == 1, log


def test_v4_table_streaming_unwired_blocking_and_active_non_leak(tmp_path_factory):
  from pipeline_validator.package.cu_policy_contract import require_v4_interface

  require_v4_interface()
  _remaining(
    "v4_tables",
    ("top/cu_exec_tables.sv", "top/tb/tb_cu_v4_tables.sv"),
    "CU_V4_TABLE_ASSERT",
    4,
    tmp_path_factory,
    extra_sources=(
      "+define+CN_CU_EXEC_N1",
      "+define+CN_CU_R5_EXEC",
      "+define+CN_CU_V4_EXEC",
      "-I/work/coralnpu/nexus/scalar",
      "-I/rtl/scalar",
    ),
    headers=(
      H / "protocol/CU_PROTOCOL_FREEZE.v6.json",
      H / "protocol/cu_exec_v4.json",
      H / "protocol/generated/cu_exec_carriers.svh",
      H / "rtl/scalar/cu_r5_modes.svh",
      H / "rtl/scalar/cu_r5_slice.svh",
      H / "rtl/scalar/cu_v4_slice.svh",
    ),
    card="V4_07",
  )


ISSUE_SOURCES = (
  "memory/c029_params_pkg.sv",
  "w6/c033_event_pkg.sv",
  "memory/c032_mfe_pkg.sv",
  "w1/c040_endpoint_pkg.sv",
  "scalar/c038_scalar_pkg.sv",
  "scalar/cu_move_span.sv",
  "scalar/cu_move_submit.sv",
  "top/helper_mfe_order.sv",
  "top/cu_move_ledger.sv",
  "vme/vme_phase_select.sv",
  "vme/vme_phase_group.sv",
  "top/cu_tile_issue.sv",
)


def test_stale_generation_cannot_end_drained_live_chain(tmp_path_factory):
  _remaining(
    "chain_end",
    (*ISSUE_SOURCES, "top/tb/tb_cu_chain_end.sv"),
    "CU_END_ASSERT stale END",
    1,
    tmp_path_factory,
    extra_sources=(
      "+define+CN_CU_EXEC_N1",
      "-I/work/coralnpu/nexus/protocol",
      "-I/work/coralnpu/nexus/scalar",
    ),
    headers=tuple(H / "protocol/generated" / name for name in ("cu_exec_carriers.svh", "cn_offsets.svh")),
  )


def test_r5_publication_needs_live_owner_and_all_current_waits(tmp_path_factory):
  kills = {
    "publication-mask.patch": "unfinished move",
    "publication-stale.patch": "wrong generation",
    "publication-twice.patch": "duplicate publication",
    "publication-reuse.patch": "unfinished move",
    "t032-epoch.patch": "stale epoch",
    "t032-owner.patch": "foreign Task",
    "t032-redirect.patch": "redirect accepted MOVE",
    "t032-credit.patch": "snapshot identity",
    "t032-frame.patch": "wide Frame generation",
    "t033-rollover.patch": "CPU base wrap",
    "t033-unknown.patch": "unresolved bridge backing",
    "t033-generation.patch": "stale placement key",
    "t033-mixed.patch": "old stored generation",
    "t033-wait.patch": "stale WAIT epoch",
    "t035-disarm.patch": "unconfirmed disarm",
    "t035-park-owner.patch": "foreign parked owner",
    "t035-park-key.patch": "foreign parked key",
    "t035-park-offer.patch": "unapplied parked offer",
  }
  bench = Bench(
    "tb_cu_publication",
    (*ISSUE_SOURCES, "top/tb/tb_cu_publication.sv"),
    extra_sources=(
      "+define+CN_CU_EXEC_N1",
      "+define+CN_CU_R5_EXEC",
      "-I/work/coralnpu/nexus/protocol",
      "-I/work/coralnpu/nexus/scalar",
    ),
  )
  spec = Slice(
    "t028-publication",
    (bench,),
    tuple(kills),
    bench,
    min_mutants=len(kills),
    rtl_dir=H / "rtl",
    mutants_dir=HERE / "mutants",
    target_contexts=_n1,
    assert_markers=("CU_PUBLICATION_ASSERT",),
    host_sources=(
      Path(__file__),
      cu_freeze.R5_PATH,
      H / "protocol/generated/cu_exec_carriers.svh",
      H / "protocol/generated/cn_offsets.svh",
    ),
  )
  evidence = run_slice(spec, tmp_path_factory)
  check_verdicts(evidence, pass_marker="T028_PASS")
  for case in evidence["negative"]:
    log = (evidence["path"] / f"{case['label']}.log").read_text()
    assert f"CU_PUBLICATION_ASSERT {kills[case['patch']]} " in log
