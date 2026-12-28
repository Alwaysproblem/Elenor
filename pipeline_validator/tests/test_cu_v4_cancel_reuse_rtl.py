"""Card V4-16 (AT-07) live continuous same-DUT N=1..4 RTL acceptance tests.

Covers ALL 4 traceability rows (`cancel_reset_reuse_n1`, `cancel_reset_reuse_n2`,
`cancel_reset_reuse_n3`, `cancel_reset_reuse_n4_bilateral`), ALL Plan §4.5
cancellation points as 11 distinct paired normal/passive continuous same-DUT runs
(N=1 `mid_dma_load`, `active_mac`; N=2 `drain_or_mid_rvv_tail`, `during_memory_backpressure`;
N=3 `during_matrix_last_use_hold` with partial-slot Slot-A(E+1)/Slot-B(E) reuse,
`cross_line_split_preload`, `preload_partial_write`, and `w6_backpressure`;
N=4 `ctx0_first_cancel`, `ctx1_first_cancel`, `bilateral_simultaneous_cancel_and_poison`),
and non-vacuous rejection of all 8 late old-gen echo boundaries during live Gen 2.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from pipeline_validator.cosim import native_cu
from pipeline_validator.cosim.cu_execution import compile_cu_v4
from pipeline_validator.tests.test_cu_v4_last_use_rtl import (
  _last_use_asm,
  _last_use_binding,
  _last_use_mlir,
  _make_lu_inputs,
)
from pipeline_validator.tests.test_cu_v4_source_lock_rtl import (
  _build_custom_v4_release,
  _dual_local_tail_split_asm,
  _dual_local_tail_split_binding,
  _dual_local_tail_split_mlir,
  _make_bf16_matrix,
  _matmul_bf16_ref,
  _v4_lib_and_receipt,
  requires_v4_builds,
)


def _assert_echo7_non_vacuous(rep: dict[str, Any]) -> None:
  echoes = rep["late_echoes"]
  assert echoes["group_last_use_stale_delta"] == 1
  assert echoes["group_last_use_gen_mismatch_rejected_delta"] == 1
  assert echoes["group_last_use_rejected_delta"] == 2


def _launch_inputs_for(plan: Any, raw_inputs: dict[str, bytes], pins: tuple[int, ...]) -> dict[str, bytes]:
  if len(pins) == 1:
    c = pins[0]
    if f"ctx{c}_A" in plan.bindings:
      return {f"ctx{c}_A": raw_inputs["A"], f"ctx{c}_B": raw_inputs["B"]}
    return {"A": raw_inputs["A"], "B": raw_inputs["B"]}
  out: dict[str, bytes] = {}
  for c in pins:
    src_a = f"ctx{c}_A" if f"ctx{c}_A" in raw_inputs else "A"
    src_b = f"ctx{c}_B" if f"ctx{c}_B" in raw_inputs else "B"
    dst_a = f"ctx{c}_A" if f"ctx{c}_A" in plan.bindings else "A"
    dst_b = f"ctx{c}_B" if f"ctx{c}_B" in plan.bindings else "B"
    out[dst_a] = raw_inputs[src_a]
    out[dst_b] = raw_inputs[src_b]
  return out


def _run_cancel_case(
  *,
  work: Path,
  rel_dir: Path,
  cfg_path: Path,
  cfg: dict[str, Any],
  n: int,
  g1_pins: tuple[int, ...],
  g1_slots: dict[int, str],
  g2_pins: tuple[int, ...],
  g2_slots: dict[int, str],
  g1_raw_inputs: dict[str, bytes],
  g2_raw_inputs: dict[str, bytes],
  g2_expected: dict[int, bytes],
  cancel_point: str,
  epoch: int,
  case_id: str,
) -> dict[str, Any]:
  lib, receipt_sha = _v4_lib_and_receipt(n)
  g1_plan, g1_progs, _ = compile_cu_v4(
    {"A": rel_dir, "B": rel_dir}, g1_slots, g1_pins, cfg_path, cfg, epoch=epoch
  )
  g2_plan, g2_progs, _ = compile_cu_v4(
    {"A": rel_dir, "B": rel_dir}, g2_slots, g2_pins, cfg_path, cfg, epoch=epoch
  )
  g1_inputs = _launch_inputs_for(g1_plan, g1_raw_inputs, g1_pins)
  g2_inputs = _launch_inputs_for(g2_plan, g2_raw_inputs, g2_pins)
  g2_in_dir = work / "gen2_inputs"
  g2_in_dir.mkdir(parents=True, exist_ok=True)
  for k, v in sorted(g2_inputs.items()):
    (g2_in_dir / f"{k}.bin").write_bytes(v)
  elf_shas: dict[str, str] = {}
  for sl in sorted(set(g1_slots.values()) | set(g2_slots.values())):
    ep = rel_dir / sl / "image.elf"
    if ep.is_file():
      elf_shas[sl] = hashlib.sha256(ep.read_bytes()).hexdigest()
  oracle_kind = (
    "cancel_tail_12x11x32"
    if cancel_point in ("cross_line_split_preload", "preload_partial_write")
    else "end_scope_2chain"
  )
  identity = {
    "case": case_id,
    "card": "V4-16",
    "instances": n,
    "cancel_point": cancel_point,
    "epoch": epoch,
    "library_sha256": hashlib.sha256(lib.read_bytes()).hexdigest(),
    "build_receipt_sha256": receipt_sha,
    "elf_sha256": elf_shas,
    "g1_slots": {str(k): v for k, v in sorted(g1_slots.items())},
    "g2_slots": {str(k): v for k, v in sorted(g2_slots.items())},
    "gen1_inputs_sha256": {k: hashlib.sha256(v).hexdigest() for k, v in sorted(g1_inputs.items())},
    "gen2_inputs_sha256": {k: hashlib.sha256(v).hexdigest() for k, v in sorted(g2_inputs.items())},
    "inputs_sha256": {k: hashlib.sha256(v).hexdigest() for k, v in sorted(g2_inputs.items())},
    "oracle_spec": {"kind": oracle_kind, "pins": [int(c) for c in g2_pins]},
  }
  return native_cu.run_v4_cancel_reset_reuse(
    gen1_program=g1_plan,
    gen2_program=g2_plan,
    library=lib,
    receipt_sha256=receipt_sha,
    identity=identity,
    gen1_inputs=g1_inputs,
    gen2_inputs=g2_inputs,
    gen2_expected=g2_expected,
    cancel_point=cancel_point,
    out=work,
    budget=200000,
    send_poison=True,
    gen1_programs=g1_progs,
    gen2_programs=g2_progs,
  )


@requires_v4_builds
@pytest.mark.parametrize("cancel_point", ["mid_dma_load", "active_mac"])
def test_live_v4_16_n1_cancel_reset_reuse(cancel_point: str, tmp_path: Path) -> None:
  """Traceability row cancel_reset_reuse_n1: Plan §4.5 mid_dma_load & active_mac on cu_exec_v4_n1."""
  work = tmp_path / f"n1_{cancel_point}"
  work.mkdir(parents=True)

  name = f"v4_16_n1_{cancel_point}"
  rel_dir, cfg_path, cfg = _build_custom_v4_release(
    work / "rel",
    name,
    _last_use_mlir(name),
    _last_use_asm(name, 1, two_phase=False, rvv_tail_iters=60),
    _last_use_binding(name, 1, task_pairs=1, last_use_mode="final_matrix_wait"),
    1,
  )
  inp1, _ = _make_lu_inputs(seed_base=1103)
  inp2, exp2 = _make_lu_inputs(seed_base=1151)
  rep = _run_cancel_case(
    work=work / "run",
    rel_dir=rel_dir,
    cfg_path=cfg_path,
    cfg=cfg,
    n=1,
    g1_pins=(0,),
    g1_slots={0: "A"},
    g2_pins=(0,),
    g2_slots={0: "A"},
    g1_raw_inputs=inp1,
    g2_raw_inputs=inp2,
    g2_expected={0: exp2.outputs["Y"]},
    cancel_point=cancel_point,
    epoch=(1 << 44) + 501,
    case_id=f"cancel_reset_reuse_n1_{cancel_point}",
  )
  assert rep["grade"]["verdict"] == "PASS"
  _assert_echo7_non_vacuous(rep)
  assert rep["cancel_trigger_witness"]["kind"] == cancel_point
  assert rep["slot_reuse"][0]["gen2_program_epoch"] == rep["slot_reuse"][0]["gen1_program_epoch"] + 1


@requires_v4_builds
@pytest.mark.parametrize("cancel_point", ["drain_or_mid_rvv_tail", "during_memory_backpressure"])
def test_live_v4_16_n2_cancel_reset_reuse(cancel_point: str, tmp_path: Path) -> None:
  """Traceability row cancel_reset_reuse_n2: drain_or_mid_rvv_tail & during_memory_backpressure on N=2."""
  work = tmp_path / f"n2_{cancel_point}"
  work.mkdir(parents=True)

  name = f"v4_16_n2_{cancel_point}"
  rel_dir, cfg_path, cfg = _build_custom_v4_release(
    work / "rel",
    name,
    _last_use_mlir(name),
    _last_use_asm(name, 2, two_phase=False, rvv_tail_iters=80),
    _last_use_binding(name, 2, task_pairs=1, last_use_mode="final_matrix_wait"),
    2,
  )
  inp1, _ = _make_lu_inputs(seed_base=1201)
  inp2, exp2 = _make_lu_inputs(seed_base=1249)
  rep = _run_cancel_case(
    work=work / "run",
    rel_dir=rel_dir,
    cfg_path=cfg_path,
    cfg=cfg,
    n=2,
    g1_pins=(0,),
    g1_slots={0: "A"},
    g2_pins=(0,),
    g2_slots={0: "A"},
    g1_raw_inputs=inp1,
    g2_raw_inputs=inp2,
    g2_expected={0: exp2.outputs["Y"]},
    cancel_point=cancel_point,
    epoch=(1 << 44) + 521,
    case_id=f"cancel_reset_reuse_n2_{cancel_point}",
  )
  assert rep["grade"]["verdict"] == "PASS"
  _assert_echo7_non_vacuous(rep)
  assert rep["cancel_trigger_witness"]["kind"] == cancel_point
  if cancel_point == "during_memory_backpressure":
    assert rep["cancel_trigger_witness"]["withheld"] > 0


@requires_v4_builds
def test_live_v4_16_n3_last_use_hold_and_partial_slot_reuse(tmp_path: Path) -> None:
  """Row cancel_reset_reuse_n3: during_matrix_last_use_hold + partial-slot Slot-A(E+1)/Slot-B(E)."""
  work = tmp_path / "n3_last_use_hold_partial_slot"
  work.mkdir(parents=True)

  name = "v4_16_n3_lu_hold"
  rel_dir, cfg_path, cfg = _build_custom_v4_release(
    work / "rel",
    name,
    _last_use_mlir(name),
    _last_use_asm(name, 3, two_phase=False, rvv_tail_iters=250),
    _last_use_binding(name, 3, task_pairs=2, last_use_mode="final_matrix_wait"),
    3,
  )
  inp1, _ = _make_lu_inputs(seed_base=1301)
  inp2a, exp2a = _make_lu_inputs(seed_base=1361)
  inp2b, exp2b = _make_lu_inputs(seed_base=1409)
  g2_dual_inputs = {"ctx0_A": inp2a["A"], "ctx0_B": inp2a["B"], "ctx1_A": inp2b["A"], "ctx1_B": inp2b["B"]}

  epoch0 = (1 << 44) + 541
  rep = _run_cancel_case(
    work=work / "run",
    rel_dir=rel_dir,
    cfg_path=cfg_path,
    cfg=cfg,
    n=3,
    g1_pins=(0,),
    g1_slots={0: "A"},
    g2_pins=(0, 1),
    g2_slots={0: "A", 1: "B"},
    g1_raw_inputs=inp1,
    g2_raw_inputs=g2_dual_inputs,
    g2_expected={0: exp2a.outputs["Y"], 1: exp2b.outputs["Y"]},
    cancel_point="during_matrix_last_use_hold",
    epoch=epoch0,
    case_id="cancel_reset_reuse_n3_last_use_hold_partial_slot",
  )
  assert rep["grade"]["verdict"] == "PASS"
  _assert_echo7_non_vacuous(rep)
  assert rep["grade"]["reused_slots"] == 1
  assert rep["grade"]["total_gen2_slots"] == 2
  assert rep["cancel_trigger_witness"]["kind"] == "during_matrix_last_use_hold"
  # Partial-slot proof: Phase 4 invalidated ONLY Slot A (0x1); Gen 2 loads Slot A@E+1, Slot B@E.
  inv_row = next(r for r in rep["reset_phases"] if r["phase"] == "INVALIDATE_RESIDENCY")
  assert inv_row["rtl_inv_mask"] == 0x1 and inv_row["py_inv_mask"] == 0x1
  by_slot = {row["gen2_ctx_slot"]: row for row in rep["slot_reuse"]}
  assert by_slot[0]["invalidated_in_reset"] is True
  assert by_slot[0]["gen2_program_epoch"] == epoch0 + 1
  assert by_slot[1]["invalidated_in_reset"] is False
  assert by_slot[1]["gen2_program_epoch"] == epoch0
  assert by_slot[1]["gen1_bank_base"] == [0, 0, 0, 0]
  assert by_slot[1]["gen1_bank_bytes"] == [0, 0, 0, 0]

  # Non-vacuity on w1_budget.jsonl: Gen 1 locked MATRIX_LAST_USE locally with zero commit.
  w1_path = work / "run/passive/probe/w1_budget.jsonl"
  w1_rows = [
    r
    for r in (json.loads(line) for line in w1_path.read_text(encoding="utf-8").splitlines() if line.strip())
    if "event_kind" in r
  ]
  rst_start = rep["window_edges"]["reset_start"]
  g1_w1 = [r for r in w1_rows if r.get("edge") is not None and int(r["edge"]) < rst_start]
  assert any(r["event_kind"] == "tile_phase_release" for r in g1_w1), (
    "Gen 1 never released phase before cancel"
  )
  assert any(int(r.get("last_use_locked", 0)) == 1 for r in g1_w1), "Gen 1 never reached last_use_locked=1"
  assert not any(r["event_kind"] == "tile_matrix_last_use_commit" for r in g1_w1), (
    "hold_last_use leaked a Gen 1 MATRIX_LAST_USE commit"
  )


@requires_v4_builds
@pytest.mark.parametrize("cancel_point", ["cross_line_split_preload", "preload_partial_write"])
def test_live_v4_16_n3_preload_cancel_reset_reuse(cancel_point: str, tmp_path: Path) -> None:
  """Row cancel_reset_reuse_n3: live N=3 cross-line split PRELOAD & partial operand-store write cancel."""
  work = tmp_path / f"n3_{cancel_point}"
  work.mkdir(parents=True)

  name = f"v4_16_n3_{cancel_point}"
  binding = _dual_local_tail_split_binding(name)
  binding["target"] = "cu_c2_n3"
  rel_dir, cfg_path, cfg = _build_custom_v4_release(
    work / "rel", name, _dual_local_tail_split_mlir(name), _dual_local_tail_split_asm(name), binding, 3
  )
  a1 = _make_bf16_matrix(32, 12, seed=21)
  b1 = _make_bf16_matrix(32, 11, seed=29)
  a2 = _make_bf16_matrix(32, 12, seed=37)
  b2 = _make_bf16_matrix(32, 11, seed=43)
  y2_exp, _vme_f, _rvv_f = _matmul_bf16_ref(a2, b2, m=12, n=11, k=32, a_stride=24, b_stride=22, tk=1)

  epoch0 = (1 << 44) + 551
  rep = _run_cancel_case(
    work=work / "run",
    rel_dir=rel_dir,
    cfg_path=cfg_path,
    cfg=cfg,
    n=3,
    g1_pins=(0,),
    g1_slots={0: "A"},
    g2_pins=(0,),
    g2_slots={0: "A"},
    g1_raw_inputs={"A": a1, "B": b1},
    g2_raw_inputs={"A": a2, "B": b2},
    g2_expected={0: y2_exp},
    cancel_point=cancel_point,
    epoch=epoch0,
    case_id=f"cancel_reset_reuse_n3_{cancel_point}",
  )
  assert rep["grade"]["verdict"] == "PASS"
  _assert_echo7_non_vacuous(rep)
  assert rep["cancel_trigger_witness"]["kind"] == cancel_point

  rst_start = rep["window_edges"]["reset_start"]
  g2_start = rep["window_edges"]["gen2_start"]

  w4_path = work / "run/passive/probe/w4_payload.jsonl"
  w4_rows = [
    r
    for r in (json.loads(line) for line in w4_path.read_text(encoding="utf-8").splitlines() if line.strip())
    if "path_kind" in r
  ]
  stall_path = work / "run/passive/probe/stall_and_am.jsonl"
  stall_rows = [
    r
    for r in (
      json.loads(line) for line in stall_path.read_text(encoding="utf-8").splitlines() if line.strip()
    )
    if "source_delivery_kind" in r
  ]

  g1_vec_rsp = sum(
    1
    for r in w4_rows
    if r["path_kind"] == "vec_rsp"
    and r.get("producer_kind") == "local_frame"
    and int(r["edge"]) < rst_start
  )
  g2_vec_rsp = sum(
    1
    for r in w4_rows
    if r["path_kind"] == "vec_rsp"
    and r.get("producer_kind") == "local_frame"
    and int(r["edge"]) >= g2_start
  )
  g1_preload_fill = sum(
    1
    for r in stall_rows
    if r["source_delivery_kind"] == "preload_fill"
    and r.get("producer_kind") == "local_frame"
    and int(r["edge"]) < rst_start
  )
  g2_preload_fill = sum(
    1
    for r in stall_rows
    if r["source_delivery_kind"] == "preload_fill"
    and r.get("producer_kind") == "local_frame"
    and int(r["edge"]) >= g2_start
  )
  g1_preload_l_write = sum(
    1
    for r in stall_rows
    if r["source_delivery_kind"] == "preload_l_write"
    and r.get("producer_kind") == "local_frame"
    and int(r["edge"]) < rst_start
  )
  g2_preload_l_write = sum(
    1
    for r in stall_rows
    if r["source_delivery_kind"] == "preload_l_write"
    and r.get("producer_kind") == "local_frame"
    and int(r["edge"]) >= g2_start
  )

  # Gen 2 must complete all 64 preload rows (384 operand-store writes) with split reads (> 64 beats).
  assert g2_preload_fill == 64, f"expected Gen 2 full 64 preload_fill rows, got {g2_preload_fill}"
  assert g2_preload_l_write == 384, (
    f"expected Gen 2 full 384 preload_l_write beats, got {g2_preload_l_write}"
  )
  assert g2_vec_rsp > 64, f"expected Gen 2 split cross-line vec_rsp > 64, got {g2_vec_rsp}"

  if cancel_point == "cross_line_split_preload":
    assert g1_vec_rsp > 0 and g1_vec_rsp > g1_preload_fill, (
      f"expected non-vacuous Gen 1 cross-line split reads: vec_rsp={g1_vec_rsp}, fill={g1_preload_fill}"
    )
    assert g1_preload_fill < 64, f"Gen 1 preload already finished before cancel: fill={g1_preload_fill}"
  else:
    assert 0 < g1_preload_fill < 64 and 0 < g1_preload_l_write < 384, (
      f"expected strictly partial Gen 1 operand-store writes, got fill={g1_preload_fill}, "
      f"l_write={g1_preload_l_write}"
    )


@requires_v4_builds
def test_live_v4_16_n3_w6_backpressure_cancel_reset_reuse(tmp_path: Path) -> None:
  """Row cancel_reset_reuse_n3: live N=3 cancel under real W6 T2G (CTRL+EVENT) backpressure."""
  work = tmp_path / "n3_w6_backpressure"
  work.mkdir(parents=True)

  name = "v4_16_n3_w6_bp"
  rel_dir, cfg_path, cfg = _build_custom_v4_release(
    work / "rel",
    name,
    _last_use_mlir(name),
    _last_use_asm(name, 3, two_phase=False, rvv_tail_iters=80),
    _last_use_binding(name, 3, task_pairs=1, last_use_mode="final_matrix_wait"),
    3,
  )
  inp1, _ = _make_lu_inputs(seed_base=1423)
  inp2, exp2 = _make_lu_inputs(seed_base=1451)

  epoch0 = (1 << 44) + 555
  rep = _run_cancel_case(
    work=work / "run",
    rel_dir=rel_dir,
    cfg_path=cfg_path,
    cfg=cfg,
    n=3,
    g1_pins=(0,),
    g1_slots={0: "A"},
    g2_pins=(0,),
    g2_slots={0: "A"},
    g1_raw_inputs=inp1,
    g2_raw_inputs=inp2,
    g2_expected={0: exp2.outputs["Y"]},
    cancel_point="w6_backpressure",
    epoch=epoch0,
    case_id="cancel_reset_reuse_n3_w6_backpressure",
  )
  assert rep["grade"]["verdict"] == "PASS"
  _assert_echo7_non_vacuous(rep)
  wit = rep["cancel_trigger_witness"]
  assert wit["kind"] == "w6_backpressure"
  assert wit["bp_cycles"] >= 20, f"expected >= 20 W6 T2G backpressure cycles, got {wit!r}"
  assert wit["t2g_after_release"] >= 1, f"expected T2G messages delivered after BP release, got {wit!r}"
  assert rep["paired_normal_passive_equal"] is True
  drain_row = next(r for r in rep["reset_phases"] if r["phase"] == "DRAIN")
  assert drain_row["evidence_mask"] == 0x3F
  assert all(o["outstanding"] == 0 and o["false_wake_count"] == 0 for o in rep["gen1_owners"])


@requires_v4_builds
@pytest.mark.parametrize(
  "cancel_point", ["ctx0_first_cancel", "ctx1_first_cancel", "bilateral_simultaneous_cancel_and_poison"]
)
def test_live_v4_16_n4_bilateral_cancel_reset_reuse(cancel_point: str, tmp_path: Path) -> None:
  """Traceability row cancel_reset_reuse_n4_bilateral: all 3 dual-Context cancellation points on N=4."""
  work = tmp_path / f"n4_{cancel_point}"
  work.mkdir(parents=True)

  name = f"v4_16_n4_{cancel_point}"
  rel_dir, cfg_path, cfg = _build_custom_v4_release(
    work / "rel",
    name,
    _last_use_mlir(name),
    _last_use_asm(name, 4, two_phase=False, rvv_tail_iters=120),
    _last_use_binding(name, 4, task_pairs=2, last_use_mode="final_matrix_wait"),
    4,
  )
  i1a, _ = _make_lu_inputs(seed_base=1511)
  i1b, _ = _make_lu_inputs(seed_base=1559)
  i2a, e2a = _make_lu_inputs(seed_base=1607)
  i2b, e2b = _make_lu_inputs(seed_base=1657)
  g1_dual = {"ctx0_A": i1a["A"], "ctx0_B": i1a["B"], "ctx1_A": i1b["A"], "ctx1_B": i1b["B"]}
  g2_dual = {"ctx0_A": i2a["A"], "ctx0_B": i2a["B"], "ctx1_A": i2b["A"], "ctx1_B": i2b["B"]}

  epoch0 = (1 << 44) + 561
  rep = _run_cancel_case(
    work=work / "run",
    rel_dir=rel_dir,
    cfg_path=cfg_path,
    cfg=cfg,
    n=4,
    g1_pins=(0, 1),
    g1_slots={0: "A", 1: "B"},
    g2_pins=(0, 1),
    g2_slots={0: "A", 1: "B"},
    g1_raw_inputs=g1_dual,
    g2_raw_inputs=g2_dual,
    g2_expected={0: e2a.outputs["Y"], 1: e2b.outputs["Y"]},
    cancel_point=cancel_point,
    epoch=epoch0,
    case_id=f"cancel_reset_reuse_n4_{cancel_point}",
  )
  assert rep["grade"]["verdict"] == "PASS"
  _assert_echo7_non_vacuous(rep)
  assert rep["cancel_trigger_witness"]["kind"] == cancel_point
  assert len(rep["slot_reuse"]) == 2
  inv_row = next(r for r in rep["reset_phases"] if r["phase"] == "INVALIDATE_RESIDENCY")
  assert inv_row["rtl_inv_mask"] == 0x3 and inv_row["py_inv_mask"] == 0x3
  for row in rep["slot_reuse"]:
    assert row["gen2_program_epoch"] == epoch0 + 1
    assert row["gen1_bank_base"] == row["gen2_bank_base"]
    assert row["gen1_bank_bytes"] == row["gen2_bank_bytes"]
